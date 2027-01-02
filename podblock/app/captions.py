"""The `captions` job: a transcript of an episode, made by a Whisper.

Which one, and how it is asked, is transcriber.py's to say. When there is one,
each episode that is downloaded and cut, and has no timed transcript from its
feed, gets a `captions` job. The job has the download (the uncut audio)
transcribed, with a time for each word. The words are split into captions of
at most two short lines, and saved as WebVTT beside the feed's transcripts, as
one of them (`episodes.transcripts`, with `rel` "captions").
From there it is served like a feed's own: its times are moved to fit the cut
as it is served (`chapters.py`), so a re-cut needs no new transcript.

The job works on no one episode (`jobs.enqueue_task`, the episode in its
payload), so the episode stays ready, and in the feeds, while it runs, and an
edit can be saved meanwhile. Captions jobs run in a thread of their own
(worker.py), so a long transcription doesn't hold up downloads;
`PODBLOCK_CAPTION_WORKERS` runs several at once.

Each word's time is saved beside the captions too, for the show's intro and
outro phrases (`phrases.py`); hearing one queues the episode to be cut again.

Captions outlast a clean-up (retention.py), but the next download keeps them
only if it is the very file they were made from (`processing.py`'s
`_new_download`): a show that puts its ads in as each download is made moves
everything after an ad, so a different file is transcribed again.

An episode can also be transcribed again on purpose (`queue(force=True)`, the
downloads page's Transcribe again): the new captions then replace whatever it
had, its feed's transcripts included.

For a show whose feed transcripts are checked for missing ads (missing.py),
an episode with a feed transcript is transcribed too, and its captions are
served in place of the feed's: those were timed before the ads went in, so
they run behind the download after each ad. The feed's transcripts stay on
the episode, unserved (`reference`), for the check, and the episode is cut
again with what it finds.

An episode waiting to be read for ads (reading.py) is transcribed too, whatever
its feed gives: only captions made from the download say what was heard in it,
and when. Once they are saved, the reading is queued.

A new episode is in the private feeds as soon as it is first cut, before its
captions. With `podcasts.hold_for_captions`, the feeds leave it out until they
are done (`HELD_BACK`), and until any re-cut they bring about is too. Captions
that fail or are cancelled let it in without them.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import textwrap
import time
from pathlib import Path

from . import chapters, missing, phrases, reading, transcriber
from .config import Settings
from .db import transaction
from .jobs import Context, enqueue, enqueue_task
from .states import ACTIVE, READY, sql
from .transcriber import CaptionError

log = logging.getLogger(__name__)

KIND = "captions"
LINE = 42  # characters in a caption line; two lines at most
MAX_SEC = 7.0  # the longest a caption stays up
PAUSE = 1.5  # seconds of silence that end a caption
SENTENCE_END = re.compile(r"[.?!…。？！]['\")\]]*$")
CLAUSE_END = re.compile(r"[,;:，、；：]['\")\]]*$")
MIN_SENTENCE = 24  # characters a caption has before a sentence's end closes it; a clause's needs a line (LINE)


HOLD_SEC = 24 * 3600.0  # the longest a new episode is held for them: a CPU may be hours behind, but not for ever
# An episode held out of the feeds for its captions, with `p` its podcast and `:now` the time.
HELD_BACK = "(p.hold_for_captions = 1 AND COALESCE(e.captions_hold_until, 0) > :now)"


def wanted(ep: sqlite3.Row, settings: Settings, force: bool = False, check: bool = False) -> bool:
    """Whether an episode should get captions: there is a transcriber, it has a download, and no timed transcript
    (or, with `force` or `check`, whatever it has)."""
    return bool(transcriber.ready(settings) and ep["original_path"] and Path(ep["original_path"]).exists()
                and (force or not json.loads(ep["transcripts"] or "[]") or check))


def _checking(db: sqlite3.Connection, settings: Settings, ep: sqlite3.Row) -> bool:
    """Whether what is heard in the download is wanted beside the feed's transcript: to check that against it
    (missing.py), or to read for ads (reading.py)."""
    return ((missing.needs_words(ep) and missing.enabled(db, settings, ep["podcast_id"]))
            or reading.needs_words(db, settings, ep))


def queue(db: sqlite3.Connection, settings: Settings, episode_ids: list[int], user_id: int | None,
          force: bool = False) -> list[int]:
    """Queue captions for the episodes that want them and don't have a captions job already. Returns those.
    With `force`, the captions replace any transcript the episode has: its feed's, or earlier captions."""
    queued = []
    for ep_id in dict.fromkeys(episode_ids):
        ep = db.execute("SELECT * FROM episodes WHERE id = ?", (ep_id,)).fetchone()
        if ep is None or not wanted(ep, settings, force, check=_checking(db, settings, ep)):
            continue
        with transaction(db):
            if _active(db, ep_id):
                continue
            payload = {"episode": ep_id, **({"force": True} if force else {})}
            enqueue_task(db, KIND, user_id, json.dumps(payload))
        queued.append(ep_id)
    return queued


def _active(db: sqlite3.Connection, episode_id: int) -> bool:
    """Whether a captions job for the episode is queued or running."""
    return db.execute(f"SELECT 1 FROM jobs WHERE kind = ? AND state IN ({sql(ACTIVE)}) "
                      "AND json_extract(payload, '$.episode') = ?", (KIND, episode_id)).fetchone() is not None


# ---- holding new episodes for them ------------------------------------------------

def save_hold(db: sqlite3.Connection, podcast_id: int, on: bool) -> None:
    """Whether the show's new episodes wait for their captions. Turned off, the ones waiting are let in."""
    with transaction(db):
        db.execute("UPDATE podcasts SET hold_for_captions = ? WHERE id = ?", (on, podcast_id))
        if not on:
            db.execute("UPDATE episodes SET captions_hold_until = NULL WHERE podcast_id = ?", (podcast_id,))


def coming(db: sqlite3.Connection, settings: Settings, ep: sqlite3.Row) -> bool:
    """Whether the episode's captions are still to be made."""
    return _active(db, ep["id"]) or wanted(ep, settings, check=_checking(db, settings, ep))


def held_until(ep: sqlite3.Row, pod: sqlite3.Row, now: float | None = None) -> float | None:
    """Until when, at the latest, the episode is held out of the feeds for them; None when it isn't (as HELD_BACK)."""
    until = ep["captions_hold_until"] if pod["hold_for_captions"] else None
    return until if until and until > (now or time.time()) else None


def let_in(db: sqlite3.Connection) -> None:
    """End the holds with no captions job behind them any more, however it went: done, failed, or cancelled. One
    being cut, or about to be, is left to that (processing.py)."""
    with transaction(db):
        db.execute(f"""UPDATE episodes SET captions_hold_until = NULL
                       WHERE captions_hold_until IS NOT NULL AND state NOT IN ({sql(ACTIVE)}) AND held_by IS NULL
                         AND id NOT IN (SELECT json_extract(payload, '$.episode') FROM jobs
                                        WHERE kind = ? AND state IN ({sql(ACTIVE)}))""", (KIND,))


# ---- splitting what was heard into captions -------------------------------------

def _words(segment: dict) -> list[tuple[float, float, str]]:
    """A segment's words, with their times; a segment without them is one long word."""
    words = [(float(a), float(b), str(w)) for a, b, w in segment.get("words") or [] if str(w).strip()]
    if words:
        return words
    text = str(segment.get("text") or "")
    return [(float(segment["start"]), float(segment["end"]), text)] if text.strip() else []


def _fits(text: str) -> bool:
    return len(textwrap.wrap(text, LINE)) <= 2


def _wrap(text: str) -> str:
    """Split a caption over two lines when it won't fit on one: at the space nearest the middle that leaves both
    short enough."""
    if len(text) <= LINE:
        return text
    middle = len(text) // 2
    spaces = [i for i, ch in enumerate(text) if ch == " " and i <= LINE and len(text) - i - 1 <= LINE]
    if not spaces:
        return "\n".join(textwrap.wrap(text, LINE))
    at = min(spaces, key=lambda i: abs(i - middle))
    return f"{text[:at]}\n{text[at + 1:]}"


def cues(segments: list[dict]) -> list[tuple[float, float, str]]:
    """Captions from whisper's segments: each is (start, end, text). Whisper's segments often end mid-sentence,
    so captions run across them. A caption ends at a pause, at a sentence's end once it has a few words, or at a
    clause's once it fills a line, and before it would outgrow two lines or MAX_SEC."""
    out: list[tuple[float, float, str]] = []
    start = end = None
    text = ""
    for a, b, word in (w for seg in segments for w in _words(seg)):
        joined = (text + word).strip()
        if start is not None and (not _fits(joined) or b - start > MAX_SEC or a - end > PAUSE):
            out.append((start, end, text.strip()))
            start, text, joined = None, "", word.strip()
        if start is None:
            start = a
        text, end = text + word, max(b, start)
        if ((SENTENCE_END.search(word.strip()) and len(joined) >= MIN_SENTENCE)
                or (CLAUSE_END.search(word.strip()) and len(joined) >= LINE)):
            out.append((start, end, text.strip()))
            start, text = None, ""
    if start is not None and text.strip():
        out.append((start, end, text.strip()))
    fixed = []
    for i, (a, b, text) in enumerate(out):
        nxt = out[i + 1][0] if i + 1 < len(out) else None
        b = min(b, nxt) if nxt is not None and nxt > a else b  # captions don't overlap
        if b - a >= 0.05:
            fixed.append((a, b, _wrap(text)))
    return fixed


def _stamp(secs: float) -> str:
    ms = int(round(secs * 1000))
    h, rem = divmod(ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def webvtt(captions: list[tuple[float, float, str]]) -> str:
    text = ["WEBVTT", "NOTE Made by pod-block with Whisper."]
    for a, b, words in captions:
        words = words.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        text.append(f"{_stamp(a)} --> {_stamp(b)}\n{words}")
    return "\n\n".join(text) + "\n"


# ---- the job ---------------------------------------------------------------------

def _language(db: sqlite3.Connection, podcast_id: int | None) -> str | None:
    """The show's language, as whisper names it: "en" of "en-us"."""
    row = db.execute("SELECT language FROM podcasts WHERE id = ?", (podcast_id,)).fetchone()
    code = (row["language"] or "").strip().lower().split("-")[0] if row else ""
    return code if re.fullmatch(r"[a-z]{2,3}", code) else None


def run(ctx: Context, settings: Settings) -> None:
    payload = json.loads(ctx.job["payload"] or "{}")
    episode_id, force = payload.get("episode"), bool(payload.get("force"))
    if (whisper := transcriber.endpoint(settings)) is None:
        raise CaptionError("there is no transcriber (PODBLOCK_WHISPER_URL, or OpenRouter on the Account page)")
    ep = ctx.db.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
    if ep is None:
        raise CaptionError("the episode is gone")
    check = not force and _checking(ctx.db, settings, ep)
    if json.loads(ep["transcripts"] or "[]") and not force and not check:
        return  # it has one already: from its feed, or an earlier captions job
    if not ep["original_path"] or not Path(ep["original_path"]).exists():
        raise CaptionError("its download is gone; download it again for captions")
    kept = transcriber.Kept(settings.data_dir)
    heard = whisper.transcribe(ctx, Path(ep["original_path"]), kept, _language(ctx.db, ep["podcast_id"]),
                               ep["duration"], ctx.timer)
    stem = settings.media.transcripts(ep)
    path = stem.with_name(stem.name + ".captions.vtt")
    _write(path, webvtt(cues(heard["segments"])))
    timed = stem.with_name(stem.name + ".words.json")  # each word's time, for finding intro and outro phrases
    _write(timed, json.dumps([w for seg in heard["segments"] for w in _words(seg)], separators=(",", ":")))
    saved = {"format": "vtt", "path": str(path), "rel": "captions", "made": "whisper", "words": str(timed),
             **({"language": heard["language"]} if heard["language"] else {})}
    before = json.loads(ep["transcripts"] or "[]")
    # A checked show's feed transcripts stay, unserved, to check what was heard against (missing.py).
    compare = missing.enabled(ctx.db, settings, ep["podcast_id"])
    reference = [{**t, "reference": True} for t in before if not t.get("made")] if check or compare else []
    with transaction(ctx.db):
        now = ctx.db.execute("SELECT state, original_path, transcripts FROM episodes WHERE id = ?",
                             (episode_id,)).fetchone()
        if (now is None or now["original_path"] != ep["original_path"]
                or json.loads(now["transcripts"] or "[]") != before):  # cleaned up meanwhile, or the feed's were read
            _forget([saved], keep=json.loads(now["transcripts"] or "[]") if now else [])
            kept.forget()
            return
        ctx.db.execute("UPDATE episodes SET transcripts = ? WHERE id = ?",
                       (json.dumps([saved, *reference]), episode_id))
    kept.forget()
    _forget(before, keep=[saved, *reference])  # what these replace
    log.info("captions for episode %d: %d segments, %s%s", episode_id, len(heard["segments"]),
             heard["language"] or "language unknown",
             ", checked against the feed's transcript" if reference and compare else "")
    if reference and compare and now["state"] in (READY, *ACTIVE):
        enqueue(ctx.db, "rescan", [episode_id], ctx.job["requested_by"], skip_ready=False,
                payload=json.dumps({"recut": True}), note="Waiting to be cut again: its transcript was checked")
    else:
        phrases.requeue(ctx.db, ep["podcast_id"], ctx.job["requested_by"], [episode_id],
                        note="Waiting to be cut again: an intro or outro phrase was heard")
    reading.queue(ctx.db, settings, [episode_id], ctx.job["requested_by"])


def forget(db: sqlite3.Connection, episode_id: int) -> None:
    """Delete an episode's captions, and what was saved with them; its feed's transcripts stay, and are served
    again."""
    ep = db.execute("SELECT transcripts FROM episodes WHERE id = ?", (episode_id,)).fetchone()
    saved = json.loads(ep["transcripts"] or "[]") if ep else []
    rest = [{k: v for k, v in t.items() if k != "reference"} for t in saved if not t.get("made")]
    if len(rest) == len(saved):
        return
    with transaction(db):
        db.execute("UPDATE episodes SET transcripts = ? WHERE id = ?", (json.dumps(rest) if rest else None,
                                                                        episode_id))
    _forget(saved, keep=rest)


def _forget(transcripts: list[dict], keep: list[dict]) -> None:
    """Delete these transcripts' files, but not the ones `keep` names: new captions are written over old ones."""
    kept = {t.get(k) for t in keep for k in chapters.FILES}
    gone = [{k: (t.get(k) if t.get(k) not in kept else None) for k in chapters.FILES}
            for t in transcripts]
    chapters.forget({"transcripts": json.dumps(gone)})


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
