"""Ads found by reading, and what is done with them: the show's settings, each episode's finds, and the cuts.

With `podcasts.read_ads` on, each new download of the show is read for ads: a
language model is asked which lines of its captions are ads (ads.py), in a job
of its own (ad_job.py), and the episode is cut again without them. This module
is the part of that the rest of the app asks about; it never asks the model.

An episode's finds (`episodes.ads_found`) say which download they were timed
to, and count for nothing once it has another (`current`). They are kept, so
every later cut uses them again and asks nothing. What is cut from them
(`cuts`) leaves out:

- the kinds the show leaves in (`podcasts.leave_promos`): promos for other
  shows, and the show's plugs for itself;
- what was kept on the timeline (`episodes.ads_kept`), as spans, so a later
  answer that puts an edge a little elsewhere doesn't undo a Keep;
- everything, when an answer marked more than one could believe (`too_much`).
  The model is mostly right about ads, and one bad answer mustn't take the
  show with them.

`episodes.ads_check` says how far the reading is: `waiting` to be read, or to
be tried again; `done`; `too much`, as above; or `failed`, given up on. It is
empty for an episode nobody asked to have read: turning the setting on reads
what is downloaded from then on, and older episodes only when told to.

A new episode is in the private feeds as soon as it is first cut, so an app
can have it before its ads are out. With `podcasts.hold_for_ads`, the feeds
leave it out until they are, or until HOLD_SEC is up, whatever went wrong
(`HELD_BACK`).
"""

from __future__ import annotations

import json
import sqlite3
import time

from . import llm, missing, transcriber
from .ads import KINDS, PROMO, SELF, Ad
from .config import Settings
from .db import setting, transaction
from .jobs import enqueue, enqueue_task
from .states import ACTIVE, READY, sql

KIND = "ads"  # the job's
WAITING, DONE, TOO_MUCH, FAILED = "waiting", "done", "too much", "failed"
AD = "ad"
OWN_PLUGS = (PROMO, SELF)
MAX_SHARE = 0.25  # of the episode marked as ads. In ten episodes read as a test, 12% was the most
MAX_AD = 300.0  # seconds in one ad; there, the longest was 143
JOIN = 10.0  # seconds with nobody speaking between two ads that go with them; there, 6 was the most
KEPT_SHARE = 0.5  # an ad this much inside a stretch kept by hand is kept whole; of any other, the rest is cut
SCRAP = 3.0  # seconds of an ad left beside a kept stretch that aren't worth cutting
HOLD_SEC = 3 * 3600.0  # the longest a new episode is held out of the feeds
PAUSED = "ads_paused_until"  # in settings: the model's limit was reached, so nothing is asked until then
# An episode held out of the feeds, with `p` its podcast and `:now` the time.
HELD_BACK = "(p.read_ads = 1 AND p.hold_for_ads = 1 AND COALESCE(e.ads_hold_until, 0) > :now)"
LABELS = {"inserted": "Inserted ad", "host-read": "Host's ad", PROMO: "Promo", SELF: "Own plug"}
assert set(LABELS) == set(KINDS)


# ---- the setting ----------------------------------------------------------------------

def available(settings: Settings) -> bool:
    """Whether anything can be read: there is a model to ask, and the transcriber that makes what it reads."""
    return transcriber.ready(settings) and llm.ready(settings)


def _podcast(db: sqlite3.Connection, podcast_id: int | None) -> sqlite3.Row | None:
    return db.execute("SELECT read_ads, leave_promos, hold_for_ads FROM podcasts WHERE id = ?",
                      (podcast_id,)).fetchone()


def enabled(db: sqlite3.Connection, settings: Settings, podcast_id: int | None) -> bool:
    """Whether the show's new downloads are read."""
    pod = _podcast(db, podcast_id)
    return available(settings) and pod is not None and bool(pod["read_ads"])


def save_settings(db: sqlite3.Connection, podcast_id: int, on: bool, leave_promos: bool, hold: bool) -> None:
    """Save the show's settings for it. Turned off, nothing of the show's waits to be read."""
    with transaction(db):
        db.execute("UPDATE podcasts SET read_ads = ?, leave_promos = ?, hold_for_ads = ? WHERE id = ?",
                   (int(on), int(leave_promos), int(hold), podcast_id))
        if not on:
            db.execute("UPDATE episodes SET ads_check = NULL, ads_note = NULL, ads_next_at = NULL, "
                       "ads_hold_until = NULL WHERE podcast_id = ? AND ads_check = ?", (podcast_id, WAITING))


# ---- an episode's finds ---------------------------------------------------------------

def joined(found: list[Ad]) -> list[dict]:
    """The ads as saved on the episode. Where one follows another with no word between them, what plays between
    them (a few notes, a silence) goes with the first."""
    out = []
    for n, ad in enumerate(found, start=1):
        then = found[n] if n < len(found) else None
        next_to = then is not None and then.first == ad.last + 1 and 0 <= then.start - ad.end <= JOIN
        out.append({"kind": ad.kind, "reason": ad.reason, "start": round(ad.start, 2),
                    "end": round(then.start if next_to else ad.end, 2)})
    return out


def too_much(ads: list[dict], duration: float) -> str | None:
    """Why an answer is past belief, or None when it isn't."""
    marked = sum(a["end"] - a["start"] for a in ads)
    if duration and marked > MAX_SHARE * duration:
        return f"{marked / duration:.0%} of the episode was marked as ads, and over {MAX_SHARE:.0%} is never cut"
    longest = max((a["end"] - a["start"] for a in ads), default=0)
    if longest > MAX_AD:
        return f"{longest / 60:.0f} minutes were marked as one ad, and over {MAX_AD / 60:.0f} is never cut"
    return None


def current(ep: sqlite3.Row) -> dict | None:
    """What was found in the episode's present download; None when it, or this file of it, hasn't been read."""
    found = json.loads(ep["ads_found"]) if ep["ads_found"] else None
    return found if found and found["sha256"] == ep["original_sha256"] else None


def kept(ep: sqlite3.Row) -> list[tuple[float, float]]:
    """The stretches kept on the episode's timeline."""
    return [tuple(k) for k in json.loads(ep["ads_kept"] or "[]")]


def _overlap(a: float, b: float, span) -> float:
    return max(0.0, min(b, span[1]) - max(a, span[0]))


def keep(spans: list[tuple[float, float]], start: float, end: float, on: bool) -> list[tuple[float, float]]:
    """`spans` (kept stretches) with start-end kept, or no longer kept. One that only touches it is another ad's."""
    others = [k for k in spans if _overlap(start, end, k) < KEPT_SHARE * min(end - start, k[1] - k[0])]
    return sorted([*others, (start, end)]) if on else others


def _less(start: float, end: float, spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """What to cut of an ad, with these stretches kept."""
    if any(_overlap(start, end, k) >= KEPT_SHARE * (end - start) for k in spans):
        return []
    left = [(start, end)]
    for k in spans:
        if _overlap(start, end, k):
            left = [p for a, b in left for p in ((a, min(b, k[0])), (max(a, k[1]), b)) if p[1] - p[0] >= SCRAP]
    return left


def cuts(ep: sqlite3.Row, pod: sqlite3.Row | None) -> list[dict]:
    """What to cut of an episode's ads, as saved on it: {type: "ad", kind, reason, start, end}."""
    found = current(ep)
    if pod is None or not pod["read_ads"] or found is None or found.get("too_much"):
        return []
    return [{"type": AD, "kind": ad["kind"], "reason": ad["reason"], "start": a, "end": b} for ad in found["ads"]
            if not (pod["leave_promos"] and ad["kind"] in OWN_PLUGS)
            for a, b in _less(ad["start"], ad["end"], kept(ep))]


def for_episode(db: sqlite3.Connection, ep: sqlite3.Row) -> list[dict]:
    return cuts(ep, _podcast(db, ep["podcast_id"]))


def saved(ep: sqlite3.Row) -> list[dict]:
    """What was cut when the episode was last cut."""
    return json.loads(ep["ads_cut"] or "[]")


def listing(db: sqlite3.Connection, ep: sqlite3.Row) -> list[dict]:
    """The episode's ads for its timeline: those cut; those `kept` there; and, of an answer that was past belief,
    all of them, `refused`."""
    pod, found = _podcast(db, ep["podcast_id"]), current(ep)
    if pod is None or not pod["read_ads"]:
        return []
    out = [{**c, "kept": False, "refused": False} for c in saved(ep)]
    ads = found["ads"] if found else []
    if found and found.get("too_much"):
        out += [{"type": AD, **ad, "kept": False, "refused": True} for ad in ads]
    for a, b in kept(ep):
        was = max(ads, key=lambda ad: _overlap(a, b, (ad["start"], ad["end"])), default=None)
        about = was if was and _overlap(a, b, (was["start"], was["end"])) else {"kind": None, "reason": ""}
        out.append({"type": AD, "kind": about["kind"], "reason": about["reason"], "start": a, "end": b,
                    "kept": True, "refused": False})
    return sorted(({**x, "title": LABELS.get(x["kind"], "Ad")} for x in out), key=lambda x: x["start"])


# ---- having them read -----------------------------------------------------------------

def downloaded(db: sqlite3.Connection, settings: Settings, episode_id: int) -> None:
    """A file was just downloaded for the episode: have it read, unless this very file was."""
    ep = db.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
    if current(ep) is None and enabled(db, settings, ep["podcast_id"]):
        wait(db, [episode_id])


def wait(db: sqlite3.Connection, episode_ids: list[int]) -> None:
    """Put episodes down to be read, afresh."""
    with transaction(db):
        db.executemany("UPDATE episodes SET ads_check = ?, ads_note = NULL, ads_tries = 0, ads_next_at = NULL "
                       "WHERE id = ?", [(WAITING, ep_id) for ep_id in episode_ids])


def forget(db: sqlite3.Connection, episode_id: int) -> None:
    """The episode's download is another file now: nothing timed to the last one fits."""
    with transaction(db):
        db.execute("UPDATE episodes SET ads_found = NULL, ads_cut = NULL, ads_kept = NULL, ads_check = NULL, "
                   "ads_note = NULL, ads_tries = 0, ads_next_at = NULL, ads_hold_until = NULL WHERE id = ?",
                   (episode_id,))


def needs_words(db: sqlite3.Connection, settings: Settings, ep: sqlite3.Row) -> bool:
    """Whether the episode waits to be read, and has no captions made from its download to read."""
    return ep["ads_check"] == WAITING and not missing.heard(ep) and enabled(db, settings, ep["podcast_id"])


def paused(db: sqlite3.Connection, now: float | None = None) -> float | None:
    """When the model may be asked again, after its limit was reached; None when it may be now."""
    until = float(setting(db, PAUSED) or 0)
    return until if until > (now or time.time()) else None


def sooner(db: sqlite3.Connection) -> None:
    """Try what waits to be tried again at the next chance: the model was just signed in to."""
    with transaction(db):
        db.execute("DELETE FROM settings WHERE key = ?", (PAUSED,))
        db.execute("UPDATE episodes SET ads_next_at = 0 WHERE ads_check = ? AND ads_next_at IS NOT NULL", (WAITING,))


def last_job(db: sqlite3.Connection, episode_id: int, kinds: tuple[str, ...]) -> sqlite3.Row | None:
    """The newest job of these kinds, which name their episode in their payload."""
    return db.execute(f"SELECT * FROM jobs WHERE kind IN ({', '.join('?' * len(kinds))}) "
                      "AND json_extract(payload, '$.episode') = ? ORDER BY id DESC LIMIT 1",
                      (*kinds, episode_id)).fetchone()


def queue(db: sqlite3.Connection, settings: Settings, episode_ids: list[int], user_id: int | None,
          *, now: float | None = None) -> list[int]:
    """Queue an `ads` job for each of these that waits to be read and has the captions for it, unless one is
    queued already. Returns those. While the model's limit is reached, they wait for that instead."""
    now = time.time() if now is None else now
    queued = []
    for ep_id in dict.fromkeys(episode_ids):
        ep = db.execute("SELECT * FROM episodes WHERE id = ?", (ep_id,)).fetchone()
        if (ep is None or ep["ads_check"] != WAITING or (ep["ads_next_at"] or 0) > now
                or not missing.heard(ep)
                or not enabled(db, settings, ep["podcast_id"])):
            continue
        if until := paused(db):
            with transaction(db):
                db.execute("UPDATE episodes SET ads_next_at = ? WHERE id = ?", (until, ep_id))
            continue
        with transaction(db):
            if db.execute(f"SELECT 1 FROM jobs WHERE kind = ? AND state IN ({sql(ACTIVE)}) "
                          "AND json_extract(payload, '$.episode') = ?", (KIND, ep_id)).fetchone():
                continue
            enqueue_task(db, KIND, user_id, json.dumps({"episode": ep_id}))
            db.execute("UPDATE episodes SET ads_next_at = NULL WHERE id = ?", (ep_id,))
        queued.append(ep_id)
    return queued


def unread(db: sqlite3.Connection, podcast_id: int) -> list[sqlite3.Row]:
    """The show's downloaded episodes that were never read, newest first: those from before it was turned on."""
    rows = db.execute("SELECT * FROM episodes WHERE podcast_id = ? AND state = ? AND ads_check IS NULL "
                      "ORDER BY pub_ts DESC, id DESC", (podcast_id, READY)).fetchall()
    return [ep for ep in rows if current(ep) is None]


def requeue(db: sqlite3.Connection, podcast_id: int, user_id: int | None, note: str) -> int:
    """Queue the show's ready episodes to be cut again where its settings now cut their finds differently.
    Returns how many were queued. Nothing is read again."""
    rows = db.execute("SELECT * FROM episodes WHERE podcast_id = ? AND state = ? AND "
                      "(ads_found IS NOT NULL OR ads_cut IS NOT NULL)", (podcast_id, READY)).fetchall()
    pod = _podcast(db, podcast_id)
    stale = [ep["id"] for ep in rows if cuts(ep, pod) != saved(ep)]
    return len(enqueue(db, "render", stale, user_id, skip_ready=False, payload=json.dumps({"recut": True}),
                       note=note))


# ---- what pages say about it ----------------------------------------------------------

def held_until(ep: sqlite3.Row, pod: sqlite3.Row, now: float | None = None) -> float | None:
    """Until when, at the latest, the episode is held out of the feeds; None when it isn't (as HELD_BACK)."""
    until = ep["ads_hold_until"] if pod["read_ads"] and pod["hold_for_ads"] else None
    return until if until and until > (now or time.time()) else None


def status(ep: sqlite3.Row, pod: sqlite3.Row) -> dict | None:
    """How the episode's reading stands, for its page: {check, note, next_at, held, found}. None for a show that
    doesn't have it on."""
    if not pod["read_ads"]:
        return None
    found = current(ep)
    return {"check": ep["ads_check"], "note": ep["ads_note"], "next_at": ep["ads_next_at"],
            "held": held_until(ep, pod), "found": len(found["ads"]) if found else None}
