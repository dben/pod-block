"""Templates, the filters they use, and one-off messages carried across a redirect."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Request
from fastapi.responses import Response
from fastapi.templating import Jinja2Templates

from ..app import captions, jobs, reading, retention, states
from ..app.text import html_to_text, plural, web_url

HERE = Path(__file__).parent
STATIC = HERE / "static"

templates = Jinja2Templates(directory=HERE / "templates")


def _static_versions(root: Path) -> dict[str, str]:
    """A short content hash per static file, so browsers drop old copies when one changes."""
    return {str(p.relative_to(root)): hashlib.sha1(p.read_bytes()).hexdigest()[:10]
            for p in root.rglob("*") if p.is_file()}


_versions = _static_versions(STATIC)


def static(name: str) -> str:
    return f"/static/{name}?v={_versions.get(name, '0')}"


def page(request: Request, name: str, status_code: int = 200, **context) -> Response:
    return templates.TemplateResponse(request, name, context, status_code=status_code)


def flash(request: Request, text: str, kind: str = "ok") -> None:
    """A message for the next page shown, e.g. after a redirect."""
    request.session["flash"] = [*request.session.get("flash", []), [kind, text]]


def take_flashes(request: Request) -> list[list[str]]:
    return request.session.pop("flash", [])


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    secs = time.time() - ts
    if secs < 60:
        return "just now"
    if secs < 3600:
        return f"{int(secs // 60)} min ago"
    if secs < 86400:
        return f"{int(secs // 3600)} hr ago"
    if secs < 7 * 86400:
        days = int(secs // 86400)
        return f"{plural(days, 'day')} ago"
    return day(ts)


def day(ts: float | None) -> str:
    if not ts:
        return ""
    when = datetime.fromtimestamp(ts, timezone.utc)
    this_year = when.year == datetime.now(timezone.utc).year
    return f"{when:%b} {when.day}" + ("" if this_year else f", {when.year}")


def duration(secs: float | None) -> str:
    if not secs:
        return ""
    mins = round(secs / 60)
    if mins < 60:
        return f"{max(mins, 1)} min"
    return f"{mins // 60} hr {mins % 60} min" if mins % 60 else f"{mins // 60} hr"


def took(secs: float | None) -> str:
    """A step's time, to a precision that suits it: 0.42 s, 12.3 s, 4 min 3 s, 1 hr 4 min."""
    secs = secs or 0.0
    if secs < 1:
        return f"{secs:.2f} s"
    if secs < 60:
        return f"{secs:.1f} s"
    if secs < 3600:
        mins, rest = divmod(round(secs), 60)
        return f"{mins} min {rest} s" if rest else f"{mins} min"
    return duration(secs)


def clock(secs: float | None) -> str:
    secs = int(round(secs or 0))
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def active_jobs(request: Request) -> int:
    """Jobs queued or running, for the nav. Pages with a nav have a connection (`deps.get_db`)."""
    db = getattr(request.state, "db", None)
    return jobs.active_count(db) if db is not None else 0


def expires(ep, podcast=None) -> float | None:
    """When a ready episode will be cleaned up, or None if it won't (kept, or the podcast keeps everything)."""
    days = podcast["retention_days"] if podcast is not None else ep["retention_days"]
    if ep["state"] != states.READY or ep["kept_any"]:
        return None
    return retention.expires_at(ep, days)


def until(ts: float | None) -> str:
    """How long until a time: "in 3 days", "in 5 hr", "soon"."""
    if not ts:
        return ""
    secs = ts - time.time()
    if secs < 3600:
        return "soon"
    if secs < 86400:
        return f"in {int(secs // 3600)} hr"
    days = round(secs / 86400)
    return f"in {plural(days, 'day')}"


def filesize(n: int | None) -> str:
    """Bytes in KB, MB, GB or TB, whichever keeps the number under 1,024."""
    n = n or 0
    if n < 1024:
        return f"{n:,} bytes"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1024
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if n < 100 else f"{n:,.0f} {unit}"


templates.env.globals.update(static=static, flashes=take_flashes, active_jobs=active_jobs, expires=expires,
                             held_until=reading.held_until, held_for_captions=captions.held_until, states=states)
templates.env.filters.update(until=until, filesize=filesize, ago=ago, day=day, duration=duration, took=took,
                             clock=clock, web_url=web_url, plural=plural, text=html_to_text,
                             fromjson=lambda text: json.loads(text) if text else [])
