"""Find podcasts in Apple's podcast directory, by name or in its charts. It gives each show's RSS feed address."""

from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass

import requests

from ..feed import USER_AGENT

SEARCH_URL = "https://itunes.apple.com/search"
LOOKUP_URL = "https://itunes.apple.com/lookup"
CHART_URL = "https://rss.marketingtools.apple.com/api/v2/{country}/podcasts/top/{limit}/podcasts.json"
GENRE_CHART_URL = "https://itunes.apple.com/{country}/rss/toppodcasts/limit={limit}/genre={genre}/json"
LIMIT = 24
CHART_LIMIT = 50
CHART_AGE = 3 * 3600  # seconds a chart is kept before asking Apple again
TIMEOUT = 15
RETRY_WAITS = (1, 3)  # seconds to wait after Apple answers 403 or 429, its way of saying "slow down"
COUNTRY = "us"  # whose directory and charts, as a two-letter code

# The charts by key: a title, and Apple's genre number, or None for every genre.
CHARTS: dict[str, tuple[str, int | None]] = {
    "top": ("Popular Podcasts", None),
    "news": ("News", 1489),
    "comedy": ("Comedy", 1303),
    "true-crime": ("True Crime", 1488),
    "society": ("Society & Culture", 1324),
    "history": ("History", 1487),
    "science": ("Science", 1533),
    "technology": ("Technology", 1318),
    "business": ("Business", 1321),
    "sports": ("Sports", 1545),
}

_APPLE_PAGE = re.compile(r"https?://(?:podcasts|itunes)\.apple\.com/.*?\bid(\d+)", re.I)
_BARE_ADDRESS = re.compile(r"[\w-]+(\.[\w-]+)+/\S*")  # example.com/feed, with no scheme


class DirectoryError(Exception):
    pass


@dataclass
class Show:
    name: str
    author: str
    feed_url: str
    image_url: str | None = None
    genre: str | None = None
    episodes: int | None = None
    apple_id: int | None = None


def as_address(text: str) -> str | None:
    """The web address in what someone typed, or None when it reads as a search.

    Takes `feed://` and the like, which podcast apps use, and a host and path with no scheme.
    """
    text = text.strip()
    if re.match(r"(https?|feed|itpc|pcast|podcast)://\S+$", text, re.I):
        return re.sub(r"^(feed|itpc|pcast|podcast)://", "https://", text, flags=re.I)
    if _BARE_ADDRESS.fullmatch(text):
        return "https://" + text
    return None


def _json(url: str, **params) -> dict:
    try:
        for wait in (*RETRY_WAITS, None):
            resp = requests.get(url, params=params, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
            if wait is None or resp.status_code not in (403, 429):
                break
            time.sleep(wait)
        resp.raise_for_status()
        return resp.json()
    except requests.HTTPError as e:
        raise DirectoryError(f"the podcast directory answered {e.response.status_code}") from None
    except ValueError:  # before RequestException: requests' own JSON error is both
        raise DirectoryError("the podcast directory sent back something we couldn't read") from None
    except requests.RequestException as e:
        raise DirectoryError(f"couldn't reach the podcast directory ({type(e).__name__})") from None


def _get(url: str, **params) -> list[dict]:
    return _json(url, **params).get("results", [])


def _show(r: dict) -> Show | None:
    if not r.get("feedUrl"):
        return None  # Apple lists some shows it hosts no feed for
    return Show(name=r.get("collectionName") or r.get("trackName") or "Untitled", author=r.get("artistName") or "",
                feed_url=r["feedUrl"], image_url=r.get("artworkUrl600") or r.get("artworkUrl100"),
                genre=r.get("primaryGenreName"), episodes=r.get("trackCount"), apple_id=r.get("collectionId"))


def search(term: str, limit: int = LIMIT, country: str = COUNTRY) -> list[Show]:
    results = _get(SEARCH_URL, term=term, media="podcast", entity="podcast", limit=limit, country=country)
    return [s for s in map(_show, results) if s]


def apple_id(url: str) -> int | None:
    """The show an Apple Podcasts page is about, or None when `url` isn't one."""
    m = _APPLE_PAGE.match(url)
    return int(m.group(1)) if m else None


def lookup(ids: list[int], country: str = COUNTRY) -> list[Show]:
    """The shows with these Apple ids, in the same order. Those with no feed are left out."""
    if not ids:
        return []
    results = _get(LOOKUP_URL, id=",".join(map(str, ids)), entity="podcast", country=country)
    found = {s.apple_id: s for s in map(_show, results) if s}
    return [found[i] for i in ids if i in found]


def show_feed(show: int, country: str = COUNTRY) -> str:
    """The feed of the show with this Apple id."""
    shows = lookup([show], country)
    if not shows:
        raise DirectoryError("Apple Podcasts has no feed for that show")
    return shows[0].feed_url


def apple_feed(url: str) -> str | None:
    """The feed behind an Apple Podcasts page, or None when `url` isn't one."""
    show = apple_id(url)
    return None if show is None else show_feed(show)


_charts: dict[tuple[str, str], tuple[float, list[Show]]] = {}
_chart_lock = threading.Lock()  # Apple refuses charts asked for at the same time, and a page shows them all


def chart(key: str, country: str = COUNTRY) -> list[Show]:
    """One of CHARTS, the most popular show first. It's kept for a while, and for longer when Apple doesn't answer."""
    at = (key, country)
    if fresh := _fresh_chart(at):
        return fresh
    with _chart_lock:
        if fresh := _fresh_chart(at):  # someone else just asked for it
            return fresh
        kept = _charts.get(at)
        try:
            shows = lookup(_chart_ids(CHARTS[key][1], country), country)
        except DirectoryError:
            if kept is None:
                raise
            shows = kept[1]
        _charts[at] = (time.monotonic(), shows)
        return shows


def _fresh_chart(at: tuple[str, str]) -> list[Show] | None:
    kept = _charts.get(at)
    return kept[1] if kept and time.monotonic() - kept[0] < CHART_AGE else None


def _chart_ids(genre: int | None, country: str) -> list[int]:
    try:
        if genre is None:
            feed = _json(CHART_URL.format(country=country, limit=CHART_LIMIT))["feed"]
            return [int(r["id"]) for r in feed["results"]]
        feed = _json(GENRE_CHART_URL.format(country=country, limit=CHART_LIMIT, genre=genre))["feed"]
        entries = feed.get("entry", [])
        return [int(e["id"]["attributes"]["im:id"]) for e in (entries if isinstance(entries, list) else [entries])]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DirectoryError("the podcast directory sent back something we couldn't read") from None
