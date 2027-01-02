"""The admin's OpenRouter key, for captions: the card on the Account page (openrouter.py in the app keeps it)."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response

from ...app import openrouter
from ..deps import admin_user
from ..templating import flash

router = APIRouter()
CARD = "/account#openrouter"


@router.post("/openrouter/connect")
def connect(request: Request, key: str = Form("", max_length=500), user=Depends(admin_user)) -> Response:
    try:
        openrouter.connect(request.app.state.settings.data_dir, key)
    except openrouter.KeyRefused as e:
        flash(request, str(e), "error")
    else:
        flash(request, "Connected. Captions are made with OpenRouter now.")
    return RedirectResponse(CARD, status_code=303)


@router.post("/openrouter/settings")
def settings(request: Request, model: str = Form(""), use: str = Form(""), user=Depends(admin_user)) -> Response:
    """Which model to use, and whether captions are made with it or the Whisper server (`use`), if there is one."""
    if openrouter.choose(request.app.state.settings.data_dir, model, use == "openrouter" if use else None):
        flash(request, "Saved.")
    else:
        flash(request, "OpenRouter doesn't have that model.", "error")
    return RedirectResponse(CARD, status_code=303)


@router.post("/openrouter/disconnect")
def disconnect(request: Request, user=Depends(admin_user)) -> Response:
    openrouter.disconnect(request.app.state.settings.data_dir)
    flash(request, "Key removed.")
    return RedirectResponse(CARD, status_code=303)


def card(request: Request, user: sqlite3.Row) -> dict | None:
    """What the Account page's card shows. None for anyone but the admin."""
    if not user["is_admin"]:
        return None
    settings = request.app.state.settings
    return {**openrouter.status(settings.data_dir), "keys": openrouter.KEYS, "server": settings.whisper_url}
