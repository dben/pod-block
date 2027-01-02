"""The admin's OpenRouter account, for making captions with a hosted Whisper (transcriber.py).

Its API key is pasted into the Account page and kept in `openrouter.json` in
the data folder, which only the app's user can read. Nothing here logs the key
or puts it in an error. Once there is one, captions are made with it; where
`PODBLOCK_WHISPER_URL` names a server too, the Account page says which is used.
"""

from __future__ import annotations

import logging
import math
from contextlib import AbstractContextManager
from pathlib import Path

import requests

from . import locks, private_file

log = logging.getLogger(__name__)

API = "https://openrouter.ai/api/v1"
KEYS = "https://openrouter.ai/settings/keys"  # where keys are made, and limited
TIMEOUT = 30
MODELS = [{"slug": "openai/whisper-large-v3-turbo", "name": "Whisper Large V3 Turbo"},
          {"slug": "openai/whisper-large-v3", "name": "Whisper Large V3"},
          {"slug": "openai/whisper-1", "name": "Whisper 1"}]  # when they can't be listed; the first is used at first


class KeyRefused(Exception):
    """The key can't be used; the message says why, for the page."""


def _file(data_dir: Path) -> Path:
    return data_dir / "openrouter.json"


def _locked(data_dir: Path) -> AbstractContextManager[None]:
    return locks.exclusive(data_dir / "openrouter.lock")


def key(data_dir: Path) -> str | None:
    return private_file.read(_file(data_dir)).get("key")


def status(data_dir: Path) -> dict:
    """What the Account page shows, without the key: {connected, label, captions, model, models}. `label` is
    OpenRouter's name for the key, and `captions` whether captions are made with it."""
    kept = private_file.read(_file(data_dir))
    connected = bool(kept.get("key"))
    return {"connected": connected, "label": kept.get("label"), "captions": connected and kept.get("captions", True),
            "model": kept.get("model") or MODELS[0]["slug"], "models": kept.get("models") or MODELS}


def connect(data_dir: Path, new: str) -> None:
    """Check the key with OpenRouter, and keep it. Captions are made with it from now on."""
    new = new.strip()
    if not new or not new.isascii() or not new.isprintable() or " " in new:
        raise KeyRefused("That isn't an OpenRouter key.")
    try:
        resp = requests.get(f"{API}/key", headers={"Authorization": f"Bearer {new}"}, timeout=TIMEOUT,
                            allow_redirects=False)
        about = resp.json().get("data") if resp.status_code == 200 else None
    except (requests.RequestException, ValueError, AttributeError):
        raise KeyRefused("Couldn't reach OpenRouter to check the key. Try again in a moment.") from None
    if not isinstance(about, dict):
        raise KeyRefused("OpenRouter doesn't accept that key." if resp.status_code in (401, 403) else
                         f"OpenRouter couldn't check the key ({resp.status_code}). Try again in a moment.")
    models = _models()
    with _locked(data_dir):
        kept = private_file.read(_file(data_dir))
        kept.update(key=new, label=str(about.get("label") or "") or None, models=models, captions=True)
        if kept.get("model") not in [m["slug"] for m in models]:
            kept["model"] = next((m["slug"] for m in models if m["slug"] == MODELS[0]["slug"]), models[0]["slug"])
        private_file.write(_file(data_dir), kept)


def _models() -> list[dict]:
    """The Whisper models it has, with what an hour of audio costs at the cheapest: {slug, name, hour}. Others that
    transcribe are left out, as not all of them say when each word is said."""
    try:
        resp = requests.get(f"{API}/models", params={"output_modalities": "transcription"}, timeout=TIMEOUT)
        resp.raise_for_status()
        found = [{"slug": m["id"], "name": str(m.get("name") or m["id"]).removeprefix("OpenAI: "), "hour": _hour(m)}
                 for m in resp.json()["data"] if "whisper" in m["id"]]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as e:
        log.warning("couldn't list OpenRouter's models: %s", type(e).__name__)
        found = []
    return sorted(found, key=lambda m: m["hour"] or math.inf) or MODELS


def _hour(model: dict) -> float | None:
    try:
        return float(model["pricing"]["prompt"]) * 3600 or None  # priced by the second
    except (KeyError, TypeError, ValueError):
        return None


def choose(data_dir: Path, model: str | None = None, captions: bool | None = None) -> bool:
    """Use this model, and whether to make captions with it at all; what isn't given stays. Returns False, with
    nothing saved, if there is no key or no such model."""
    with _locked(data_dir):
        kept = private_file.read(_file(data_dir))
        if not kept.get("key") or (model and model not in [m["slug"] for m in kept.get("models") or MODELS]):
            return False
        kept.update({k: v for k, v in (("model", model or None), ("captions", captions)) if v is not None})
        private_file.write(_file(data_dir), kept)
    return True


def disconnect(data_dir: Path) -> None:
    """Forget the key. The model picked stays, for the next one."""
    with _locked(data_dir):
        kept = private_file.read(_file(data_dir))
        private_file.write(_file(data_dir), {k: v for k, v in kept.items() if k == "model"})
