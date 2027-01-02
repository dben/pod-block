"""Which Whisper makes the captions (captions.py), and asking it. Both kinds speak OpenAI's transcription API:

- Any OpenAI-compatible server (speaches, say), at `PODBLOCK_WHISPER_URL`, with
  `PODBLOCK_WHISPER_MODEL` to name the model to ask it for. Other apps can
  share it, as it is asked for a few minutes of audio at a time.
- OpenRouter, with the key on the Account page (openrouter.py). Once there is
  one it is used in place of the other, unless that page says not to.

They take a limited amount of audio at a time, so an episode goes in pieces,
split where it is quietest for a word not to be cut in two, as FLAC: small, and
exact to the sample, where MP3 can add a few hundredths of a second. What comes
back differs: words with or without their spaces and punctuation, in one list
or under each segment. `_heard` makes them the same.

Each piece's answer is kept on disk until the episode's captions are saved
(`Kept`), so a job cut short by a restart, or tried again after it failed, asks
only for the pieces it doesn't have.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np
import requests

from ..timing import Timer
from . import openrouter
from .config import Settings

log = logging.getLogger(__name__)

RATE = 16000  # samples a second, as whisper takes them
PIECE_SEC = 300  # the longest piece: OpenRouter gives a model 60 seconds to answer, and another app may be waiting
SEAM_SEC = 30  # a piece ends at the quietest moment in its last this many seconds
QUIET_SEC = 0.4  # how long a moment that is
PIECES = "caption-pieces"  # the folder, in the data folder, of answers kept until their episode is done
KEEP_SEC = 7 * 86400.0  # how long they are kept for a job that never finishes
TIMEOUT = (10, 1800)  # connect; and the longest wait for a piece, on a slow CPU another app keeps busy
TRIES = 4
WAITS = (5.0, 20.0, 60.0)  # seconds before each try after the first
BUSY = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}  # worth asking again
HOSTED = ("openai.com", "openai.azure.com", "groq.com", "mistral.ai", "openrouter.ai")  # refuse fields they don't know
PROVIDERS = ["deepinfra"]  # OpenRouter's to try first: of turbo's, the cheapest, and the best at when words are said
LONG_WORD = 1.5  # seconds; a longer one has the music or silence before it in it
DIGIT_SEC = 0.4  # but "1-800-555-0199" takes this much more for each digit
LOOK = 40  # letters of the text to look for the next word in
LANGUAGES = {"english": "en", "spanish": "es", "french": "fr", "german": "de", "italian": "it", "portuguese": "pt",
             "dutch": "nl", "swedish": "sv", "norwegian": "no", "danish": "da", "finnish": "fi", "polish": "pl",
             "russian": "ru", "ukrainian": "uk", "czech": "cs", "turkish": "tr", "greek": "el", "hebrew": "he",
             "arabic": "ar", "hindi": "hi", "japanese": "ja", "korean": "ko", "chinese": "zh", "welsh": "cy",
             "catalan": "ca", "romanian": "ro", "hungarian": "hu", "indonesian": "id", "vietnamese": "vi"}


class CaptionError(Exception):
    """Captions couldn't be made; the message says why."""


# ---- which one --------------------------------------------------------------------

def ready(settings: Settings) -> bool:
    """Whether there is anything to make captions with."""
    return bool(settings.whisper_url) or openrouter.status(settings.data_dir)["captions"]


def endpoint(settings: Settings) -> Endpoint | None:
    """The one to ask, or None when there is none."""
    found = openrouter.status(settings.data_dir)
    if found["captions"]:
        return Endpoint(openrouter.API, found["model"], openrouter.key(settings.data_dir))
    if settings.whisper_url:
        if not settings.whisper_model:
            raise CaptionError("PODBLOCK_WHISPER_MODEL isn't set: the model to ask the server at "
                               "PODBLOCK_WHISPER_URL for")
        return Endpoint(settings.whisper_url, settings.whisper_model, settings.whisper_key)
    return None


# ---- asking it ---------------------------------------------------------------------

def pause(ctx, seconds: float) -> None:
    """Wait, noticing a cancel meanwhile."""
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        time.sleep(min(left, 1.0))
        ctx.progress(None)


class Kept:
    """Answers about an episode's pieces, kept in a folder, one file each, until `forget`. Each is named by what
    was asked, the audio itself included, so another download, model or language never gets it."""

    def __init__(self, data_dir: Path):
        self.folder = data_dir / PIECES
        self._used: set[Path] = set()

    def path(self, samples: np.ndarray, *question: str | None) -> Path:
        asked = hashlib.sha256(json.dumps(question).encode())
        asked.update(samples.tobytes())
        path = self.folder / f"{asked.hexdigest()[:32]}.json"
        self._used.add(path)
        return path

    def read(self, path: Path) -> dict | None:
        try:
            answer = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # none, or the power went as it was written
            return None
        return answer if isinstance(answer, dict) else None

    def save(self, path: Path, answer: dict) -> None:
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".part")
            tmp.write_text(json.dumps(answer), encoding="utf-8")
            tmp.replace(path)
        except OSError as e:  # the episode can still be done in one go
            log.warning("couldn't keep a transcribed piece: %s", e)

    def forget(self) -> None:
        """The episode is done: delete its pieces' answers."""
        for path in self._used:
            path.unlink(missing_ok=True)


def prune(data_dir: Path, now: float | None = None) -> None:
    """Delete the answers of jobs that failed or were cancelled, and weren't tried again in KEEP_SEC."""
    for path in (data_dir / PIECES).glob("*"):
        try:
            if path.stat().st_mtime + KEEP_SEC <= (now or time.time()):
                path.unlink()
        except FileNotFoundError:  # a job finished with it meanwhile
            pass


class Endpoint:
    """An OpenAI-compatible server's /audio/transcriptions."""

    def __init__(self, url: str, model: str, key: str | None = None):
        self.url, self.model, self._key = url.rstrip("/"), model, key
        host = (urlsplit(self.url).hostname or "").lower()
        self.hosted = any(host == h or host.endswith(f".{h}") for h in HOSTED)
        self.openrouter = host == "openrouter.ai"
        self.name = "OpenRouter" if self.openrouter else f"the transcriber at {self.url}"

    def transcribe(self, ctx, audio: Path, kept: Kept, language: str | None = None, length: float | None = None,
                   timer: Timer | None = None) -> dict:
        """What is heard in the audio: {language, duration, segments}, each segment with its start, end, text and
        words, as [start, end, word]. `length` is how long the audio is, if known, to say how far through it is.
        Pieces `kept` has an answer for aren't asked for again."""
        found: dict = {"language": None, "duration": 0.0, "segments": []}
        language = language if language and len(language) == 2 else None  # all these servers take
        took = asked = 0.0  # seconds, and seconds of audio
        ctx.step("Transcribing")
        with tempfile.TemporaryDirectory(prefix="podblock-captions-") as tmp:
            piece = Path(tmp) / "piece.flac"
            for start, samples in _pieces(audio):
                seconds = len(samples) / RATE
                path = kept.path(samples, self.url, self.model, language)
                answer = kept.read(path)
                if new := answer is None:
                    _flac(samples, piece)
                    since = time.monotonic()
                    answer = self._ask(ctx, piece, language, start / length if length else None)
                    took, asked = took + time.monotonic() - since, asked + seconds
                found["segments"] += _heard(answer, start, seconds)
                if new:  # once it is known to make sense
                    kept.save(path, answer)
                found["language"] = found["language"] or language or _language(answer.get("language"))
                found["duration"] = start + seconds
                ctx.progress(min(1.0, found["duration"] / length) if length else None)
        if timer is not None and asked:
            timer.add("captions.transcribe", took, audio=asked)
        return found

    def _ask(self, ctx, piece: Path, language: str | None, done: float | None) -> dict:
        """One piece's answer, asking again when that may help."""
        for attempt in range(TRIES):
            try:
                resp = self._wait(ctx, piece, language, done)
            except requests.RequestException as e:
                why, after = f"couldn't reach {self.name} ({type(e).__name__})", None
            else:
                if resp.status_code == 200:
                    return self._read(resp)
                why, after = self._refused(resp), resp.headers.get("Retry-After", "")
                if resp.status_code not in BUSY:
                    raise CaptionError(why)
            if attempt + 1 == TRIES:
                raise CaptionError(why)
            log.warning("%s; asking again", why)
            wait = WAITS[attempt]
            pause(ctx, min(300.0, max(wait, float(after))) if after and after.isdecimal() else wait)
        raise AssertionError("unreachable")

    def _wait(self, ctx, piece: Path, language: str | None, done: float | None) -> requests.Response:
        """Post it, noticing a cancel while it is worked on. A cancelled request is left to end by itself."""
        answer: list = []

        def post() -> None:
            try:
                answer.append(self._post(piece.read_bytes(), language))
            except Exception as e:  # for the job's thread to raise
                answer.append(e)

        asking = threading.Thread(target=post, daemon=True, name="transcribe")
        asking.start()
        while asking.is_alive():
            asking.join(1.0)
            ctx.progress(done)
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    def _post(self, audio: bytes, language: str | None) -> requests.Response:
        headers = {"Authorization": f"Bearer {self._key}"} if self._key else None
        url = f"{self.url}/audio/transcriptions"
        fields = {"model": self.model, "response_format": "verbose_json", "temperature": 0,
                  **({"language": language} if language else {})}
        times = ["segment", "word"]
        if self.openrouter:  # as JSON, which can say who should do it
            return requests.post(url, headers=headers, timeout=TIMEOUT, allow_redirects=False, json={
                **fields, "timestamp_granularities": times, "provider": {"order": PROVIDERS},
                "input_audio": {"data": base64.b64encode(audio).decode(), "format": "flac"}})
        if not self.hosted:
            fields["vad_filter"] = "true"  # faster-whisper's: skip music and silence, where whisper makes things up
        return requests.post(url, headers=headers, timeout=TIMEOUT, allow_redirects=False,
                             data={**fields, "timestamp_granularities[]": times},
                             files={"file": ("episode.flac", audio, "audio/flac")})

    def _refused(self, resp: requests.Response) -> str:
        if self.openrouter and resp.status_code == 401:
            return "OpenRouter doesn't accept the key any more; the admin can add another on the Account page"
        if self.openrouter and resp.status_code == 402:
            return "the OpenRouter account, or the key's limit, is out of credit"
        try:
            said = resp.json()
            said = said.get("error") or said.get("detail") or said.get("message")
            said = said.get("message") if isinstance(said, dict) else said
        except (ValueError, AttributeError):
            said = None
        why = f": {' '.join(str(said).split())[:300]}" if said else ""
        return f"{self.name} didn't transcribe it ({resp.status_code}){why}"

    def _read(self, resp: requests.Response) -> dict:
        try:
            answer = resp.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict) or (answer.get("text") is None and answer.get("segments") is None):
            raise CaptionError(f"{self.name} sent something that isn't a transcription")
        if str(answer.get("text") or "").strip() and not (answer.get("segments") or answer.get("words")):
            raise CaptionError(f"{self.model} doesn't say when words are said, which captions need; use a Whisper")
        return answer


# ---- the audio, in pieces -------------------------------------------------------------

def _pieces(audio: Path) -> Iterator[tuple[float, np.ndarray]]:
    """The episode as mono samples in pieces of up to PIECE_SEC: (when it starts, samples). Only one is held at
    a time."""
    command = ["ffmpeg", "-v", "error", "-nostdin", "-i", str(audio), "-map", "0:a:0", "-f", "s16le",
               "-acodec", "pcm_s16le", "-ar", str(RATE), "-ac", "1", "pipe:1"]
    size = PIECE_SEC * RATE
    with tempfile.TemporaryFile() as errors, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as ffmpeg:
        try:
            at, held = 0, np.empty(0, np.int16)
            while True:
                raw = ffmpeg.stdout.read((size - len(held)) * 2)
                held = np.concatenate([held, np.frombuffer(raw[:len(raw) // 2 * 2], np.int16)])
                end = _seam(held) if len(held) == size else len(held)
                if end:
                    yield at / RATE, held[:end]
                at, held = at + end, held[end:]
                if end < size and not len(held):
                    break
            if ffmpeg.wait() or not at:
                errors.seek(0)
                raise CaptionError("the download can't be read: "
                                   + (errors.read().decode(errors="replace").strip()[:300] or "no audio in it"))
        finally:
            ffmpeg.kill()


def _seam(samples: np.ndarray) -> int:
    """Where to end a piece: the middle of the quietest moment in its last SEAM_SEC."""
    step = RATE // 20
    tail = samples[len(samples) - SEAM_SEC * RATE:].astype(np.float32).reshape(-1, step)
    loud = np.convolve((tail ** 2).mean(axis=1), np.ones(round(QUIET_SEC * 20)), "valid")
    return len(samples) - SEAM_SEC * RATE + int(loud.argmin()) * step + round(QUIET_SEC * RATE / 2)


def _flac(samples: np.ndarray, dest: Path) -> None:
    ran = subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "s16le", "-ar", str(RATE), "-ac", "1", "-i", "pipe:0",
                          "-c:a", "flac", str(dest)], input=samples.tobytes(), capture_output=True)
    if ran.returncode:
        raise CaptionError(f"ffmpeg couldn't write a piece: {ran.stderr.decode(errors='replace').strip()[:300]}")


# ---- what came back ------------------------------------------------------------------

def _language(said: object) -> str | None:
    """OpenAI's says "english" where others say "en"."""
    said = str(said or "").strip().lower()
    return said if re.fullmatch(r"[a-z]{2,3}", said) else LANGUAGES.get(said)


def _heard(answer: dict, start: float, length: float) -> list[dict]:
    """An answer's segments as `transcribe` gives them, moved to where the piece starts in the episode. With
    words, they come as one segment for the piece: captions are split by the words alone."""
    segments = [s for s in answer.get("segments") or [] if str(s.get("text") or "").strip() and not _made_up(s)]
    words = answer.get("words") or [w for s in segments for w in s.get("words") or []]
    words = [(float(w["start"]), float(w["end"]), str(w.get("word") or "")) for w in words
             if w.get("start") is not None and w.get("end") is not None]
    if answer.get("segments"):  # not the words of those left out
        spans = [(float(s.get("start") or 0), float(s.get("end") or 0)) for s in segments]
        words = [w for w in words if any(a - 0.5 <= (w[0] + w[1]) / 2 <= b + 0.5 for a, b in spans)]
        said = [str(s["text"]) for s in segments]
    else:
        said = [str(answer.get("text") or "")]
    text = "".join(t if t[:1].isspace() else f" {t}" for t in said)

    def at(seconds: float) -> float:
        return round(start + min(max(seconds, 0.0), length), 3)

    timed = [[at(a), at(b), word] for a, b, word in map(_trim, _spelled(words, text))]
    if timed:
        return [{"start": timed[0][0], "end": timed[-1][1], "text": text, "words": timed}]
    return [{"start": at(float(s["start"])), "end": at(float(s["end"])), "text": str(s["text"]), "words": []}
            for s in segments if s.get("start") is not None and s.get("end") is not None]


def _made_up(segment: dict) -> bool:
    """Whether whisper itself doubts there was any speech, by OpenAI's own measure: it makes up words for music."""
    return (segment.get("no_speech_prob") or 0) > 0.6 and (segment.get("avg_logprob") or 0) < -1


def _trim(word: tuple[float, float, str]) -> tuple[float, float, str]:
    """A word after music or a silence can be said to start with it, whole minutes early; its end is right."""
    a, b, text = word
    longest = LONG_WORD + DIGIT_SEC * sum(c.isdigit() for c in text)
    return (b - longest / 3, b, text) if b - a > longest else word


def _spelled(words: list[tuple[float, float, str]], text: str) -> list[tuple[float, float, str]]:
    """The words as the text has them: each with its punctuation, and the space before it, where it has one (not in
    Japanese, say). Some servers' words have neither, and some run two together. Where the two don't match, the
    words as they came, with spaces."""
    letters = [(i, c.lower()[:1]) for i, c in enumerate(text) if c.isalnum()]
    stream = "".join(c for _, c in letters)
    found: list[tuple[float, float, int, int]] = []  # start, end, and where its letters are in the text
    at, missed = 0, 0
    for a, b, word in words:
        plain = "".join(c.lower()[:1] for c in word if c.isalnum())
        if not plain:
            continue
        hit = stream.find(plain, at, at + missed + len(plain) + LOOK)
        while hit > at and text[letters[hit][0] - 1].isalnum():  # the middle of another word
            hit = stream.find(plain, hit + 1, at + missed + len(plain) + LOOK)
        if hit < 0:
            missed += len(plain) + 5
            continue
        at, missed = hit + len(plain), 0
        found.append((a, b, letters[hit][0], letters[at - 1][0] + 1))
    if len(found) < 0.8 * sum(any(c.isalnum() for c in w) for _, _, w in words):
        return [(a, b, w if w[:1].isspace() else f" {w}") for a, b, w in words if w.strip()]
    starts = [0]
    for (_, _, _, before), (_, _, first, _) in zip(found, found[1:], strict=False):
        spaces = [i for i in range(before, first) if text[i].isspace()]
        starts.append(spaces[-1] if spaces else first)
    return [(a, b, text[i:j]) for (a, b, _, _), i, j in zip(found, starts, [*starts[1:], len(text)], strict=False)]
