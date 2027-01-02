"""Signing in with ChatGPT, for the admin: the card on the Account page (chatgpt.py in the app says how it works)."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ...app import chatgpt, reading, transcriber
from ..deps import admin_user, get_db, wake_worker
from ..templating import flash

router = APIRouter()
LOCAL = {"127.0.0.1", "localhost"}
CARD = "/account#chatgpt"


def here(request: Request) -> bool:
    """Whether pod-block is opened on the computer it runs on (or through a port forwarded to it), so that ChatGPT
    can send the browser straight back to it."""
    return request.url.scheme == "http" and request.url.hostname in LOCAL


def _check(request: Request) -> None:
    if request.app.state.settings.llm != "chatgpt":
        raise HTTPException(404, "PODBLOCK_LLM is set to something else.")


def _signed_in(request: Request, db: sqlite3.Connection) -> None:
    reading.sooner(db)  # what was waiting for a sign-in
    wake_worker(request)


@router.post("/chatgpt/start")
def start(request: Request, other: bool = Form(False), user=Depends(admin_user)) -> Response:
    """Off to ChatGPT, to sign in and allow it."""
    _check(request)
    back = f"{request.url.scheme}://{request.url.netloc}" if here(request) else ""
    redirect = f"http://127.0.0.1:{request.url.port or 80}{chatgpt.CALLBACK}" if here(request) else chatgpt.ELSEWHERE
    return RedirectResponse(chatgpt.start(request.app.state.settings.data_dir, redirect, back, other),
                            status_code=303, headers={"Cache-Control": "no-store"})


@router.get(chatgpt.CALLBACK)
def callback(request: Request, db: sqlite3.Connection = Depends(get_db)) -> Response:
    """Back from ChatGPT, when it can send the browser here. There is no login to ask for, as the browser may have
    left from `localhost`, whose cookies 127.0.0.1 doesn't get: the secret `state` says whose sign-in it is, and
    nothing of it is shown."""
    _check(request)
    data_dir = request.app.state.settings.data_dir
    try:
        back = chatgpt.finish(data_dir, str(request.url))
        _signed_in(request, db)
    except chatgpt.SignInError:  # the card says what went wrong
        return HTMLResponse('<!doctype html><title>pod-block</title><p>Signing in to ChatGPT didn\'t work. '
                            f'<a href="{CARD}">Back to pod-block</a></p>', status_code=400)
    return RedirectResponse(f"{back}{CARD}", status_code=303)


@router.post("/chatgpt/finish")
def finish(request: Request, address: str = Form("", max_length=8000), user=Depends(admin_user),
           db: sqlite3.Connection = Depends(get_db)) -> Response:
    """Back from ChatGPT by hand: the address it sent the browser to, pasted."""
    _check(request)
    try:
        chatgpt.finish(request.app.state.settings.data_dir, address)
    except chatgpt.SignInError as e:
        flash(request, str(e), "error")
    else:
        _signed_in(request, db)
        flash(request, "Signed in. Reading captions for ads uses your ChatGPT plan now.")
    return RedirectResponse(CARD, status_code=303)


@router.post("/chatgpt/model")
def model(request: Request, model: str = Form(""), effort: str = Form(""), user=Depends(admin_user)) -> Response:
    """Which model to ask, and how hard it should think. Either can be left out, as one the environment sets is."""
    _check(request)
    settings = request.app.state.settings
    if not chatgpt.choose(settings.data_dir, model, effort):
        flash(request, "Your ChatGPT account doesn't have that model or reasoning level.", "error")
    elif effort and (used := chatgpt.status(settings.data_dir, settings.llm_model)["effort"]) != effort:
        flash(request, f"Saved. This model doesn't have {chatgpt.EFFORTS[effort]} reasoning, so it uses "
                       f"{chatgpt.EFFORTS[used]}.")
    else:
        flash(request, "Saved.")
    return RedirectResponse(CARD, status_code=303)


@router.post("/chatgpt/sign-out")
def sign_out(request: Request, user=Depends(admin_user)) -> Response:
    _check(request)
    if chatgpt.sign_out(request.app.state.settings.data_dir):
        flash(request, "Signed out of ChatGPT.")
    else:
        flash(request, "Signed out here, but ChatGPT didn't confirm it. To be sure, disconnect pod-block in "
                       "ChatGPT's settings.", "error")
    return RedirectResponse(CARD, status_code=303)


def card(request: Request, user: sqlite3.Row) -> dict | None:
    """What the Account page's card shows. None for anyone but the admin, and where another model is set."""
    settings = request.app.state.settings
    if not user["is_admin"] or settings.llm != "chatgpt":
        return None
    return {**chatgpt.status(settings.data_dir, settings.llm_model), "here": here(request),
            "elsewhere": chatgpt.ELSEWHERE, "usage": chatgpt.USAGE, "fixed": settings.llm_model,
            "fixed_effort": settings.llm_effort, "effort_names": chatgpt.EFFORTS,
            "transcriber": transcriber.ready(settings)}
