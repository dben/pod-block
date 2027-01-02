"""The `ads` job: have a language model read an episode for ads, save what it finds, and cut the episode again.

Like a captions job, it works on no one episode (the episode is in its
payload), and runs in a thread of its own (worker.py): the episode stays ready
while the model thinks, and downloads and cuts go on. The model is asked
outside any transaction. By the time it answers the episode may have another
download, and then the answer is dropped.

Nothing waits on the model. An episode is cut with whatever else is known, and
again once it has been read. When the model can't be reached, has used up its
allowance, or answers with nonsense, the episode is put down to be tried again
(`later`), after each of BACKOFF in turn, and then given up on. `due`, called
every minute or so, queues those whose time has come, and has captions made
where they are what is missing. When it is the allowance that is gone, no
episode is tried for LIMIT_WAIT, as they would all be refused.

Cancelling the job stops the reading of that episode until someone asks again.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time

from . import ads, captions, llm, missing, reading
from .config import Settings
from .db import set_setting, transaction
from .jobs import Cancelled, Context, enqueue
from .states import ACTIVE, CANCELLED, READY

log = logging.getLogger(__name__)

MINUTE, HOUR = 60.0, 3600.0
BACKOFF = (5 * MINUTE, 30 * MINUTE, 2 * HOUR, 8 * HOUR, 24 * HOUR, 48 * HOUR)  # before each try after the first
LIMIT_WAIT = HOUR  # with the allowance used up, nothing is asked for this long
ANSWERS = "ad-answers"  # the folder, in the data folder, of the model's answers (llm.Cached)
STOPPED = "It was cancelled."


class NotRead(Exception):
    """The episode couldn't be read this time; the message says why, and what happens next."""


def _episode(db: sqlite3.Connection, episode_id: int) -> sqlite3.Row | None:
    return db.execute("SELECT e.*, p.name AS show FROM episodes e LEFT JOIN podcasts p ON p.id = e.podcast_id "
                      "WHERE e.id = ?", (episode_id,)).fetchone()


def later(db: sqlite3.Connection, ep: sqlite3.Row, why: str, at_least: float = 0.0) -> float | None:
    """Count a try that failed, and put the episode down for the next. Returns when that is, or None when it was
    the last. An episode with another download since is left alone."""
    tries = (ep["ads_tries"] or 0) + 1
    again = time.time() + max(BACKOFF[tries - 1], at_least) if tries <= len(BACKOFF) else None
    why = why[:1].upper() + why[1:].rstrip(".") + "."
    with transaction(db):
        if again is None:
            db.execute("UPDATE episodes SET ads_check = ?, ads_note = ?, ads_tries = ?, ads_next_at = NULL, "
                       "ads_hold_until = NULL WHERE id = ? AND original_sha256 IS ?",
                       (reading.FAILED, why, tries, ep["id"], ep["original_sha256"]))
        else:
            db.execute("UPDATE episodes SET ads_check = ?, ads_note = ?, ads_tries = ?, ads_next_at = ? "
                       "WHERE id = ? AND original_sha256 IS ?",
                       (reading.WAITING, why, tries, again, ep["id"], ep["original_sha256"]))
    return again


def stop(db: sqlite3.Connection, episode_id: int) -> None:
    """Stop trying to read an episode, as its job was cancelled."""
    with transaction(db):
        db.execute("UPDATE episodes SET ads_check = ?, ads_note = ?, ads_next_at = NULL, ads_hold_until = NULL "
                   "WHERE id = ? AND ads_check = ?", (reading.FAILED, STOPPED, episode_id, reading.WAITING))


def _ask(ctx: Context, settings: Settings, ep: sqlite3.Row) -> dict:
    """What the model finds in the episode, as saved on it. The show's name, the title and the words are all it
    is sent. Asked about an episode it has read, it answers afresh."""
    said = ads.lines(ads.heard(ep))
    model = llm.Cached(llm.configured(settings), settings.data_dir / ANSWERS, fresh=reading.current(ep) is not None)
    with ctx.timer("read", ep["id"], audio=ep["duration"]) as step:
        found = ads.find(said, ep["show"], ep["title"], model, progress=ctx.progress)
        step["count"] = found.usage.get("input", 0) + found.usage.get("output", 0) or None
    marked = reading.joined(found.ads)
    refused = reading.too_much(marked, ep["duration"] or said[-1].end)
    return {"sha256": ep["original_sha256"], "model": model.name, "at": time.time(), "ads": marked,
            **({"too_much": refused} if refused else {})}


def run(ctx: Context, settings: Settings) -> None:
    db, payload = ctx.db, json.loads(ctx.job["payload"] or "{}")
    episode_id = payload.get("episode")
    ep = _episode(db, episode_id)
    if ep is None:
        raise NotRead("The episode is gone.")
    if not reading.enabled(db, settings, ep["podcast_id"]):
        if reading.available(settings):
            return  # turned off for the show since
        raise NotRead("There is no language model to ask, or nothing to make captions with (PODBLOCK_WHISPER_URL, "
                      "or OpenRouter on the Account page).")
    if ep["ads_check"] in (reading.WAITING, reading.FAILED):  # failed: Retry, on the jobs page
        if until := reading.paused(db):
            with transaction(db):
                db.execute("UPDATE episodes SET ads_next_at = ? WHERE id = ? AND ads_check = ?",
                           (until, episode_id, reading.WAITING))
            return  # another episode's job found the allowance used up; `due` queues this one again
        ctx.step("Reading it for ads")
        try:
            found = _ask(ctx, settings, ep)
            ctx.check()
        except Cancelled:
            stop(db, episode_id)
            raise
        except (ads.AdError, llm.ModelError) as e:
            limit = isinstance(e, llm.LimitReached)
            if limit:
                set_setting(db, reading.PAUSED, str(time.time() + LIMIT_WAIT))
            next_at = later(db, ep, str(e), at_least=LIMIT_WAIT if limit else 0.0)
            then = f"It's tried again in {_about(next_at - time.time())}." if next_at else "That was the last try."
            raise NotRead(f"{str(e).rstrip('.')}. {then}") from None
        except Exception:  # a try like any other, or `due` would queue it again every minute
            later(db, ep, "something went wrong while reading it")
            raise
        if not _save(db, ep, found):
            log.info("episode %d: it has another download since it was read; dropping what was found", episode_id)
            return
        log.info("episode %d: %d ads found by reading%s", episode_id, len(found["ads"]),
                 f"; not cut, as {found['too_much']}" if found.get("too_much") else "")
    _cut_again(db, episode_id, ctx.job["requested_by"])


def _about(seconds: float) -> str:
    return f"{seconds / HOUR:.0f} hr" if seconds >= 1.5 * HOUR else f"{seconds / MINUTE:.0f} min"


def _save(db: sqlite3.Connection, ep: sqlite3.Row, found: dict) -> bool:
    """Save what was found, unless the episode has another download by now."""
    refused = found.get("too_much")
    with transaction(db):
        saved = db.execute(
            "UPDATE episodes SET ads_found = ?, ads_check = ?, ads_note = ?, ads_tries = 0, ads_next_at = NULL "
            "WHERE id = ? AND original_sha256 IS ?",
            (json.dumps(found), reading.TOO_MUCH if refused else reading.DONE,
             refused[:1].upper() + refused[1:] + "." if refused else None, ep["id"], ep["original_sha256"]))
    return saved.rowcount > 0


def _cut_again(db: sqlite3.Connection, episode_id: int, user_id: int | None) -> None:
    """Queue the episode to be cut without its ads, or when there is nothing to cut, let it into the feeds. One
    being worked on is queued too: that job may have looked for finds before these were saved."""
    ep = _episode(db, episode_id)
    if reading.for_episode(db, ep) != reading.saved(ep) and ep["state"] in (READY, *ACTIVE):
        enqueue(db, "process", [episode_id], user_id, skip_ready=False, payload=json.dumps({"recut": True}),
                note="Waiting to be cut again: ads were found by reading")
        return  # cutting it ends the hold (processing.py)
    with transaction(db):
        db.execute("UPDATE episodes SET ads_hold_until = NULL WHERE id = ?", (episode_id,))


def start(db: sqlite3.Connection, settings: Settings, episode_ids: list[int], user_id: int | None) -> list[int]:
    """Read these episodes because someone asked, even ones read before. Only downloaded ones of shows that have
    it on. Returns those."""
    wanted = []
    for ep_id in dict.fromkeys(episode_ids):
        ep = _episode(db, ep_id)
        if ep is None or ep["state"] != READY or not reading.enabled(db, settings, ep["podcast_id"]):
            continue
        if (job := reading.last_job(db, ep_id, (reading.KIND,))) is not None and job["state"] in ACTIVE:
            continue
        wanted.append(ep_id)
    reading.wait(db, wanted)
    captions.queue(db, settings, wanted, user_id)
    reading.queue(db, settings, wanted, user_id)
    return wanted


def due(db: sqlite3.Connection, settings: Settings, now: float | None = None) -> list[int]:
    """Queue what is needed for each ready episode that waits to be read and whose time has come. Returns those."""
    now = now or time.time()
    if not reading.available(settings) or reading.paused(db, now):
        return []
    rows = db.execute("SELECT e.* FROM episodes e JOIN podcasts p ON p.id = e.podcast_id AND p.followed = 1 "
                      "WHERE p.read_ads = 1 AND e.ads_check = 'waiting' AND e.state = 'ready' "
                      "AND COALESCE(e.ads_next_at, 0) <= ?", (now,)).fetchall()
    queued = []
    for ep in rows:
        job = reading.last_job(db, ep["id"], (reading.KIND, captions.KIND))
        if job is not None and job["state"] in ACTIVE:
            continue
        if job is not None and job["state"] == CANCELLED and ep["ads_next_at"] is None:
            stop(db, ep["id"])
        elif missing.heard(ep):
            queued += reading.queue(db, settings, [ep["id"]], None, now=now)
        elif later(db, ep, "it has no captions to read") is not None:  # each time they're asked for counts as a try
            queued += captions.queue(db, settings, [ep["id"]], None)
    return queued
