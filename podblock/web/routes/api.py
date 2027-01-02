"""The JSON API other apps use, such as the Silo plugin (silo-plugin/): find podcasts, and add them.

It takes the key the admin makes on the Account page, and nothing else here does. Errors are `{"error": "..."}`,
written for the person using the app.
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ...app import accounts, directory, following, podcast_requests
from ..deps import get_db

COUNTRY = r"^[a-z]{2}$"


class ApiError(Exception):
    """An answer other than 200, made by the app's handler (web/app.py)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def app_key(request: Request, db: sqlite3.Connection = Depends(get_db)) -> None:
    kind, _, key = request.headers.get("authorization", "").partition(" ")
    if kind.lower() != "bearer" or not accounts.check_app_key(db, key.strip()):
        raise ApiError(401, "That API key isn't right.")


router = APIRouter(prefix="/api/v1", dependencies=[Depends(app_key)])


class Requester(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    name: str | None = Field(None, max_length=200)


class NewPodcast(BaseModel):
    apple_id: int | None = Field(None, gt=0, lt=2 ** 63)
    url: str | None = Field(None, max_length=2000)
    country: str = Field(directory.COUNTRY, pattern=COUNTRY)
    requested_by: Requester | None = None


@router.get("/status")
def status() -> dict:
    return {"app": "pod-block", "api": 1}


@router.get("/charts")
def charts() -> dict:
    return {"charts": [{"key": key, "title": title} for key, (title, _) in directory.CHARTS.items()]}


@router.get("/charts/{key}")
def chart(key: str, country: str = Query(directory.COUNTRY, pattern=COUNTRY),
          limit: int = Query(directory.CHART_LIMIT, ge=1, le=directory.CHART_LIMIT),
          db: sqlite3.Connection = Depends(get_db)) -> dict:
    if key not in directory.CHARTS:
        raise ApiError(404, "There is no such chart.")
    try:
        shows = directory.chart(key, country)
    except directory.DirectoryError as e:
        raise ApiError(502, f"Couldn't load the chart: {e}.") from None
    return {"key": key, "title": directory.CHARTS[key][0], "results": podcast_requests.found(db, shows[:limit])}


@router.get("/search")
def search(q: str = Query(min_length=1, max_length=200), country: str = Query(directory.COUNTRY, pattern=COUNTRY),
           db: sqlite3.Connection = Depends(get_db)) -> dict:
    try:
        shows = directory.search(q, country=country)
    except directory.DirectoryError as e:
        raise ApiError(502, f"Couldn't search: {e}.") from None
    return {"results": podcast_requests.found(db, shows)}


@router.get("/podcasts")
def podcasts(requester: str | None = Query(None, max_length=200), db: sqlite3.Connection = Depends(get_db)) -> dict:
    """Every podcast here, or with `requester`, those that person asked for."""
    return {"podcasts": podcast_requests.podcasts(db) if requester is None
            else podcast_requests.requested(db, requester)}


@router.post("/podcasts")
def add_podcast(new: NewPodcast, db: sqlite3.Connection = Depends(get_db)) -> JSONResponse:
    """Follow a podcast. 201 when it's new here, 200 when it was already followed."""
    if (new.apple_id is None) == (new.url is None):
        raise ApiError(422, "Send either apple_id or url.")
    url = directory.as_address(new.url) if new.url is not None else None
    if new.url is not None and url is None:
        raise ApiError(422, "That isn't a web address.")
    who = new.requested_by
    try:
        podcast, added = podcast_requests.add(db, new.apple_id, url, new.country, who.id if who else None,
                                              who.name if who else None)
    except (directory.DirectoryError, following.RefreshError) as e:
        raise ApiError(502, f"Couldn't add that podcast: {e}.") from None
    return JSONResponse({"podcast": podcast}, status_code=201 if added else 200)
