"""Small JSON files that only the app's user can read, for other services' keys and tokens (chatgpt.py,
openrouter.py). They are kept out of the database, whose backups get about. The web app and the worker both use
them: read and write inside `locks.exclusive` where one depends on the other."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)


def read(path: Path) -> dict:
    """What is kept there; nothing if it is missing or can't be made out."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        log.error("%s can't be read; signing in again on the Account page makes a new one", path)
        return {}


def write(path: Path, kept: dict) -> None:
    tmp = path.with_name(path.name + ".part")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(kept, f)
        f.flush()
        os.fsync(f.fileno())  # a refresh token lost is a sign-in lost
    tmp.replace(path)
