"""Settings for the web app and the worker, read from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .media import Media

JOBS = ("process", "threads", "none")
BACKENDS = ("codex", "endpoint", "chatgpt")  # the ways to reach a language model (llm.py)


def _choice(name: str, choices: tuple[str, ...]) -> str:
    value = os.environ.get(name, "").strip().lower() or choices[0]
    if value not in choices:
        raise ValueError(f"{name} should be one of {', '.join(choices)}, not {value!r}")
    return value


def _llm() -> str | None:
    """Which language model to ask, if any: as named, else an endpoint when one is all set up, else ChatGPT, which
    does nothing until the admin signs in to it."""
    if os.environ.get("PODBLOCK_LLM", "").strip():
        found = _choice("PODBLOCK_LLM", (*BACKENDS, "none"))
        return None if found == "none" else found
    return "endpoint" if os.environ.get("PODBLOCK_LLM_URL") and os.environ.get("PODBLOCK_LLM_MODEL") else "chatgpt"


def _flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    data_dir: Path  # podblock.sqlite and fingerprints
    media_dir: Path  # original and cut episode audio
    public_url: str | None = None  # base for links in the private feed; else the request's host
    api_key: str | None = None  # fixed login key; else one is made on first start
    secret_key: str | None = None  # signs session cookies; else one is made and stored
    secure_cookies: bool = False  # send the session cookie over HTTPS only
    background: bool = True  # refresh feeds, clean up and run jobs at all
    jobs: str = "process"  # where: a child process (`podblock worker`), threads of this one, or "none" (run
    #                        `podblock worker` yourself)
    workers: int = 1  # threads running jobs
    caption_workers: int = 1  # threads running captions jobs: as many as the transcription service has replicas
    whisper_url: str | None = None  # the transcription service (whisper/); when set, downloads get captions
    whisper_model: str | None = None  # set when that is an OpenAI-compatible server instead: the model to ask for
    whisper_key: str | None = field(default=None, repr=False)
    llm: str | None = None  # the language model that reads captions for ads (reading.py): one of BACKENDS, or none
    llm_model: str | None = None  # its name; Codex has one of its own, and ChatGPT's is picked on the Account page
    llm_effort: str | None = None  # how hard it thinks; ChatGPT's is picked on the Account page too
    llm_url: str | None = None  # an endpoint's address
    llm_key: str | None = field(default=None, repr=False)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "podblock.sqlite"

    @property
    def media(self) -> Media:
        """Where each episode's files go under `media_dir`."""
        return Media(self.media_dir)

    @classmethod
    def from_env(cls, data_dir: Path | None = None, media_dir: Path | None = None) -> Settings:
        data_dir = data_dir or Path(os.environ.get("PODBLOCK_DATA_DIR", "podblock-data"))
        media_dir = media_dir or Path(os.environ.get("PODBLOCK_MEDIA_DIR") or data_dir / "media")
        return cls(
            data_dir=data_dir,
            media_dir=media_dir,
            public_url=(os.environ.get("PODBLOCK_PUBLIC_URL") or "").rstrip("/") or None,
            api_key=os.environ.get("PODBLOCK_API_KEY") or None,
            secret_key=os.environ.get("PODBLOCK_SECRET_KEY") or None,
            secure_cookies=_flag("PODBLOCK_SECURE_COOKIES"),
            workers=int(os.environ.get("PODBLOCK_WORKERS") or 1),
            caption_workers=int(os.environ.get("PODBLOCK_CAPTION_WORKERS") or 1),
            jobs=_choice("PODBLOCK_JOBS", JOBS),
            whisper_url=(os.environ.get("PODBLOCK_WHISPER_URL") or "").rstrip("/") or None,
            whisper_model=os.environ.get("PODBLOCK_WHISPER_MODEL") or None,
            whisper_key=os.environ.get("PODBLOCK_WHISPER_KEY") or None,
            llm=_llm(),
            llm_model=os.environ.get("PODBLOCK_LLM_MODEL") or None,
            llm_effort=os.environ.get("PODBLOCK_LLM_EFFORT") or None,
            llm_url=os.environ.get("PODBLOCK_LLM_URL") or None,
            llm_key=os.environ.get("PODBLOCK_LLM_KEY") or None,
        )
