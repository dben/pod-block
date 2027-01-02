"""Podcasts other apps add through the API, and who asked for each there.

A request needs no approval: the podcast is followed at once, and put on the
admin's home page. What is kept is who asked, so the app can show people
their own requests, and the podcast's page here can name them.
"""

from __future__ import annotations

import sqlite3
import time

from . import accounts, directory, following, library
from .db import in_list, transaction
from .states import ACTIVE, sql

# What an app shows of a podcast, by what its episodes are up to.
AVAILABLE = "available"  # at least one episode is cut and ready
PROCESSING = "processing"  # none yet, and one is being worked on
ADDED = "added"  # followed, with nothing downloaded
REMOVED = "removed"  # the admin took it off


def _rows(db: sqlite3.Connection, where: str, args: dict, columns: str = "", join: str = "",
          order: str = "p.id") -> list[sqlite3.Row]:
    return db.execute(
        f"""
        SELECT p.id, p.name, p.author, p.image_url, p.feed_url, p.apple_id, p.followed{columns},
               (SELECT COUNT(*) FROM episodes e WHERE e.podcast_id = p.id) AS episodes,
               (SELECT COUNT(*) FROM episodes e WHERE e.podcast_id = p.id AND e.state = 'ready') AS ready,
               EXISTS (SELECT 1 FROM episodes e WHERE e.podcast_id = p.id AND e.state IN ({sql(ACTIVE)})) AS busy
        FROM podcasts p {join} WHERE {where} ORDER BY {order}
        """, args).fetchall()


def status(row: sqlite3.Row) -> str:
    if not row["followed"]:
        return REMOVED
    return AVAILABLE if row["ready"] else PROCESSING if row["busy"] else ADDED


def _podcast(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "apple_id": row["apple_id"], "name": row["name"], "author": row["author"] or "",
            "image_url": row["image_url"], "feed_url": row["feed_url"], "episodes": row["episodes"],
            "ready": row["ready"], "status": status(row)}


def podcast(db: sqlite3.Connection, podcast_id: int) -> dict:
    return _podcast(_rows(db, "p.id = :id", {"id": podcast_id})[0])


def podcasts(db: sqlite3.Connection) -> list[dict]:
    """Every followed podcast."""
    return [_podcast(r) for r in _rows(db, "p.followed = 1", {}, order="p.name COLLATE NOCASE")]


def requested(db: sqlite3.Connection, requester: str) -> list[dict]:
    """What one person asked for, latest first."""
    rows = _rows(db, "r.requester = :who", {"who": requester}, ", r.requested_at",
                 "JOIN podcast_requests r ON r.podcast_id = p.id", "r.requested_at DESC, p.id DESC")
    return [{**_podcast(r), "requested_at": r["requested_at"]} for r in rows]


def requesters(db: sqlite3.Connection, podcast_id: int) -> list[str]:
    """The names of who asked for a podcast, in the order they did."""
    return [r["name"] for r in db.execute("SELECT name FROM podcast_requests WHERE podcast_id = ? AND name IS NOT NULL "
                                          "ORDER BY requested_at", (podcast_id,))]


def found(db: sqlite3.Connection, shows: list[directory.Show]) -> list[dict]:
    """Shows from the directory, each with its `status` here: None for one that isn't followed."""
    ids, id_args = in_list("apple", [s.apple_id for s in shows if s.apple_id])
    urls, url_args = in_list("url", [s.feed_url for s in shows])
    rows = _rows(db, f"p.followed = 1 AND (p.apple_id IN ({ids}) OR p.feed_url IN ({urls}))", {**id_args, **url_args})
    known = {r["feed_url"]: r for r in rows} | {r["apple_id"]: r for r in rows if r["apple_id"]}
    out = []
    for s in shows:
        row = known.get(s.apple_id) or known.get(s.feed_url)
        out.append({"apple_id": s.apple_id, "name": s.name, "author": s.author, "image_url": s.image_url,
                    "genre": s.genre, "episodes": s.episodes, "status": status(row) if row else None})
    return out


def _by(db: sqlite3.Connection, column: str, value) -> sqlite3.Row | None:
    return db.execute(f"SELECT id, feed_url, followed FROM podcasts WHERE {column} = ? ORDER BY followed DESC, id",
                      (value,)).fetchone()


def add(db: sqlite3.Connection, apple_id: int | None = None, url: str | None = None,
        country: str = directory.COUNTRY, requester: str | None = None, name: str | None = None) -> tuple[dict, bool]:
    """Follow the show with this Apple id, or the feed at this address, and note who asked.

    Returns the podcast, and whether it's new here. One already followed is left as it is. Raises
    DirectoryError or RefreshError when it can't be found or read.
    """
    if apple_id is None:
        apple_id = directory.apple_id(url)
    # by its number first, as a feed that moved since no longer has the address Apple gives
    row = _by(db, "apple_id", apple_id) if apple_id is not None else None
    if row is None:
        url = url if apple_id is None else directory.show_feed(apple_id, country)
        row = _by(db, "feed_url", url)
    new = row is None or not row["followed"]
    if new:
        podcast_id = _follow(db, row["feed_url"] if row else url)
    else:
        podcast_id = row["id"]
    with transaction(db):
        if apple_id is not None:
            db.execute("UPDATE podcasts SET apple_id = ? WHERE id = ? AND apple_id IS NULL", (apple_id, podcast_id))
        if new:
            library.subscribe(db, accounts.admin_id(db), podcast_id)
        if requester:
            db.execute("""INSERT INTO podcast_requests (requester, podcast_id, name, requested_at) VALUES (?, ?, ?, ?)
                          ON CONFLICT (requester, podcast_id) DO UPDATE SET name = excluded.name""",
                       (requester, podcast_id, name, time.time()))
    return podcast(db, podcast_id), new


def _follow(db: sqlite3.Connection, url: str) -> int:
    try:
        return following.add_podcast(db, url).podcast_id
    except sqlite3.IntegrityError:  # someone else added it while we fetched it
        row = _by(db, "feed_url", url)
        if row is None:
            raise
        return row["id"]
