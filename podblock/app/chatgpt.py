"""Signing in with ChatGPT, so finding ads can use the admin's own ChatGPT plan (llm.ChatGPT).

This is OpenAI's "Sign in with ChatGPT" for open-source apps people run
themselves (https://developers.openai.com/siwc/token-sharing-open-source): an
OAuth sign-in in the browser, with no key and no secret of ours. The first
time, it registers this pod-block with the account and gives it a client id,
which every later sign-in to that account uses again.

OpenAI only sends the browser back to 127.0.0.1, which is the computer the
browser runs on. That is pod-block itself when it is opened there. Anywhere
else the browser lands on a page that can't load, and its address, which has
all we need, is pasted into the Account page (`finish`). The code in it is no
use to anyone else: exchanging it takes the verifier only we have.

Everything is kept in one file, `chatgpt.json` in the data folder, that only
the app's user can read: not in the database, whose backups get about. It
holds the tokens, so nothing here logs it or puts it in an error. The web app
and the worker both use it, one at a time (`_locked`): a refresh token works
once, so two refreshes at once would sign us out.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import AbstractContextManager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from . import locks

log = logging.getLogger(__name__)

APP = "pod-block"  # what the account calls us, until its owner picks another name
ISSUER = "https://auth.openai.com"
AUTHORIZE = f"{ISSUER}/api/accounts/authorize"
TOKEN = f"{ISSUER}/api/accounts/oauth/token"
REVOKE = f"{ISSUER}/api/accounts/oauth/revoke"
KEYS = f"{ISSUER}/.well-known/jwks.json"
API = "https://api.openai.com/v1"
USAGE = "https://chatgpt.com/settings/usage"  # where the plan's use, and ours of it, is seen and limited
NEW_CLIENT = "dynamic_agent_client"  # asks for a client id of our own
PLAN = "chatgpt.tokens.use.direct"  # the scope that lets us use the plan
SCOPES = f"openid profile email offline_access resource.invoke {PLAN}"
CALLBACK = "/auth/callback"  # the same at every sign-in; only the port may differ
ELSEWHERE = f"http://127.0.0.1:51455{CALLBACK}"  # nothing listens there: its address is pasted
PENDING_SEC = 15 * 60.0  # how long a sign-in may take
EARLY = 5 * 60.0  # refresh an access token this long before it runs out (they last an hour)
TIMEOUT = 30
LIGHT = "luna"  # in the names of the light models, which finding ads needs no more than: the newest is picked
EFFORTS = {"none": "None", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High",
           "xhigh": "Extra high", "max": "Maximum"}  # how hard a model can think; each has some of these
USUAL_EFFORTS = ["low", "medium", "high"]  # for a model that doesn't say which
EFFORT = "low"  # until another is picked: it found the ads as well as anything needs
ENDED = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
         "refresh_token_invalidated", "refresh_token_reused"}  # refreshing again won't help


class SignInError(Exception):
    """Signing in didn't work; the message says why, for the page."""


class SignedOut(Exception):
    """There is no sign-in to use, or it has ended."""


class Unreachable(Exception):
    """OpenAI couldn't be asked just now."""


# ---- the file --------------------------------------------------------------------------

def _file(data_dir: Path) -> Path:
    return data_dir / "chatgpt.json"


def _locked(data_dir: Path) -> AbstractContextManager[None]:
    return locks.exclusive(data_dir / "chatgpt.lock")


def _read(data_dir: Path) -> dict:
    try:
        return json.loads(_file(data_dir).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except ValueError:
        log.error("%s can't be read; signing in to ChatGPT again makes a new one", _file(data_dir))
        return {}


def _write(data_dir: Path, kept: dict) -> None:
    path = _file(data_dir)
    tmp = path.with_name(path.name + ".part")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(kept, f)
        f.flush()
        os.fsync(f.fileno())  # a refresh token lost is a sign-in lost
    tmp.replace(path)


def connected(data_dir: Path) -> bool:
    """Whether someone signed in and hasn't signed out. One that ended by itself counts: what waits for it is tried
    again, and says it needs signing in to."""
    kept = _read(data_dir)
    return bool(kept.get("tokens") or kept.get("ended"))


def status(data_dir: Path, model: str | None = None) -> dict:
    """How the sign-in stands, for the Account page, with no tokens in it: {signed_in, ended, email, model, models,
    efforts, effort, problem}. `email` is also that of an account signed out of, to sign in to again. `efforts` are
    those the model has, and `effort` the one to use: `model`'s, if given, in place of the one picked."""
    kept = _read(data_dir)
    model = model or kept.get("model")
    models = [{**m, "efforts": m.get("efforts") or USUAL_EFFORTS} for m in kept.get("models") or []]
    efforts = next((m["efforts"] for m in models if m["slug"] == model), USUAL_EFFORTS)
    effort = next((e for e in (kept.get("effort"), EFFORT) if e in efforts), efforts[0])
    return {"signed_in": bool(kept.get("tokens")), "ended": bool(kept.get("ended")),
            "email": (kept.get("account") or {}).get("email"), "model": model,
            "models": models, "efforts": efforts, "effort": effort, "problem": kept.get("problem")}


# ---- signing in ------------------------------------------------------------------------

def start(data_dir: Path, redirect_uri: str, back: str = "", other: bool = False) -> str:
    """Begin a sign-in, and return the address to open in the browser. `back` is where pod-block is, for after.
    The account signed in to before is asked for again, unless `other`."""
    verifier, state, nonce = (secrets.token_urlsafe(48) for _ in range(3))
    with _locked(data_dir):
        kept = _read(data_dir)
        kept.setdefault("host_id", f"urn:uuid:{uuid.uuid4()}")  # this installation's, whoever signs in
        account = {} if other else kept.get("account") or {}
        kept["pending"] = {"state": state, "nonce": nonce, "verifier": verifier, "redirect_uri": redirect_uri,
                           "back": back, "client_id": account.get("client_id"), "sub": account.get("sub"),
                           "at": time.time()}
        kept.pop("problem", None)
        _write(data_dir, kept)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    asked = {"client_id": account.get("client_id") or NEW_CLIENT, "ext_agent_host_id": kept["host_id"],
             "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPES, "resource": API,
             "state": state, "nonce": nonce, "code_challenge_method": "S256",
             "code_challenge": challenge}
    if not account.get("client_id"):
        asked["agent_name_hint"] = APP
    elif account.get("email"):
        asked["login_hint"] = account["email"]
    if account.get("declined"):
        asked["prompt"] = "consent"  # or it would be declined again without asking
    return f"{AUTHORIZE}?{urlencode(asked)}"


def finish(data_dir: Path, address: str) -> str:
    """Complete the sign-in from the address the browser was sent back to. Returns where pod-block is (`back`).
    An address that isn't from the sign-in under way changes nothing; any other failure ends it, and is kept for
    the page."""
    got = {k: v[0] for k, v in parse_qs(urlsplit(address.strip()).query).items()}
    with _locked(data_dir):
        kept = _read(data_dir)
        pending = kept.get("pending") or {}
        if not got.get("state"):
            raise SignInError("That isn't the address ChatGPT sent you to. It starts with "
                              f"{ELSEWHERE} and has a code in it.")
        if (time.time() - pending.get("at", 0) > PENDING_SEC
                or not hmac.compare_digest(got["state"].encode(), pending["state"].encode())):
            raise SignInError("That sign-in was started too long ago, or isn't the last one started here. "
                              "Start again.")
        del kept["pending"]
        try:
            _complete(kept, pending, got)
        except (SignInError, Unreachable) as e:
            kept["problem"] = str(e)
            _write(data_dir, kept)
            raise SignInError(str(e)) from None
        _write(data_dir, kept)
    log.info("signed in to ChatGPT")
    try:
        refresh_models(data_dir)
    except (Unreachable, SignedOut) as e:
        log.warning("couldn't list ChatGPT's models: %s", e)
    return pending.get("back") or ""


def _complete(kept: dict, pending: dict, got: dict[str, str]) -> None:
    """Exchange the code, check who signed in and what they allowed, and put it all in `kept`."""
    if got.get("iss", ISSUER) != ISSUER:
        raise SignInError("The answer didn't come from OpenAI.")
    if got.get("error"):
        raise SignInError("You didn't allow it." if got["error"] == "access_denied"
                          else f"ChatGPT said no ({got['error'][:60]}).")
    client_id = pending["client_id"] or got.get("client_id")
    if not client_id or client_id == NEW_CLIENT or not got.get("code"):
        raise SignInError("ChatGPT's answer was incomplete. Start again.")
    if got.get("client_id", client_id) != client_id:
        raise SignInError("ChatGPT answered for another app. Start again.")
    reply = _post(TOKEN, {"grant_type": "authorization_code", "client_id": client_id, "code": got["code"],
                          "code_verifier": pending["verifier"], "redirect_uri": pending["redirect_uri"],
                          "resource": API})
    if "error" in reply:
        raise SignInError(f"ChatGPT didn't accept the sign-in ({reply['error']}). Start again.")
    who = _identity(reply.get("id_token"), client_id, pending["nonce"])
    if pending["sub"] and who["sub"] != pending["sub"]:
        raise SignInError("That's a different ChatGPT account. To change to it, use “Use another account”.")
    allowed = PLAN in str(reply.get("scope") or "").split()
    kept["account"] = {"client_id": client_id, "sub": who["sub"], "email": who.get("email"),
                       **({} if allowed else {"declined": True})}
    if not allowed:
        raise SignInError("You signed in, but didn't let pod-block use your ChatGPT plan. Without that it can't ask "
                          "the model anything.")
    kept["tokens"] = _tokens(reply)
    for key in ("ended", "problem", "models", "models_at"):
        kept.pop(key, None)


def _tokens(reply: dict) -> dict:
    if not reply.get("access_token") or not reply.get("refresh_token"):
        raise SignInError("ChatGPT's answer had no tokens in it. Start again.")
    return {"access": reply["access_token"], "refresh": reply["refresh_token"],
            "expires_at": time.time() + float(reply.get("expires_in") or 3600)}


def _identity(token: str | None, client_id: str, nonce: str) -> dict:
    """Who an ID token says signed in, once it is known to be OpenAI's, for us, and for this sign-in."""
    import jwt  # only signing in needs it, so the worker runs without

    try:
        keys = jwt.PyJWKSet.from_dict(_get(KEYS))
        key = keys[jwt.get_unverified_header(token or "")["kid"]]
        who = jwt.decode(token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER, leeway=60,
                         options={"require": ["exp", "iss", "aud", "sub"]})
    except (jwt.PyJWTError, KeyError):
        raise SignInError("ChatGPT's answer about who you are didn't check out. Start again.") from None
    if not hmac.compare_digest(str(who.get("nonce", "")).encode(), nonce.encode()):
        raise SignInError("ChatGPT's answer was for another sign-in. Start again.")
    return who


def sign_out(data_dir: Path) -> bool:
    """Forget the tokens, having OpenAI end them first. Returns whether it confirmed that. Which account it was, and
    our client id there, stay for signing in again."""
    with _locked(data_dir):
        kept = _read(data_dir)
        tokens, account = kept.get("tokens"), kept.get("account") or {}
        for key in ("tokens", "ended", "problem", "pending", "models", "models_at"):
            kept.pop(key, None)
        ended = True
        if tokens:
            try:
                ended = "error" not in _post(REVOKE, {"token": tokens["refresh"], "token_type_hint": "refresh_token",
                                                      "client_id": account.get("client_id", "")})
            except Unreachable:
                ended = False
        _write(data_dir, kept)
    return ended


# ---- using it --------------------------------------------------------------------------

def access_token(data_dir: Path, refused: str | None = None) -> str:
    """A token to ask the API with, refreshed if it is about to run out, or if it is the one the API `refused`."""
    with _locked(data_dir):
        kept = _read(data_dir)
        tokens, account = kept.get("tokens"), kept.get("account") or {}
        if not tokens:
            raise SignedOut("ChatGPT needs signing in to again (Account page)")
        if tokens["expires_at"] - time.time() > EARLY and tokens["access"] != refused:
            return tokens["access"]
        reply = _post(TOKEN, {"grant_type": "refresh_token", "client_id": account["client_id"],
                              "refresh_token": tokens["refresh"], "resource": API})
        if reply.get("error") in ENDED:
            del kept["tokens"]
            kept["ended"] = True
            _write(data_dir, kept)
            log.warning("the ChatGPT sign-in has ended (%s)", reply["error"])
            raise SignedOut("the ChatGPT sign-in has ended; sign in again on the Account page")
        if "error" in reply or not reply.get("access_token"):
            raise Unreachable(f"the ChatGPT sign-in couldn't be refreshed ({reply.get('error', 'no token')})")
        kept["tokens"] = _tokens({"refresh_token": tokens["refresh"], **reply})
        _write(data_dir, kept)
        return kept["tokens"]["access"]


def _efforts(model: dict) -> list[str]:
    """How hard it can think, of `EFFORTS`. Codex's list of models says, and OpenAI's has its shape, but its
    documentation doesn't promise this part. Empty if it isn't there."""
    levels = model.get("supported_reasoning_levels")
    has = [level.get("effort") for level in levels if isinstance(level, dict)] if isinstance(levels, list) else []
    return [e for e in EFFORTS if e in has]


def refresh_models(data_dir: Path) -> None:
    """Save which models the account has, and pick one if none of them is picked."""
    reply = _get(f"{API}/models", access_token(data_dir))
    found = [{"slug": m["slug"], "name": m.get("display_name") or m["slug"], "efforts": _efforts(m)}
             for m in reply.get("models") or [] if m.get("slug") and m.get("visibility") == "list"]
    slugs = [m["slug"] for m in found]
    with _locked(data_dir):
        kept = _read(data_dir)
        kept["models"] = found
        if slugs and kept.get("model") not in slugs:
            kept["model"] = next((s for s in slugs if LIGHT in s), slugs[0])  # they come newest first
        _write(data_dir, kept)


def choose(data_dir: Path, model: str | None = None, effort: str | None = None) -> bool:
    """Ask this model, and have it think this hard, from now on; what isn't given stays. Returns False, with nothing
    saved, if the account doesn't have the model or there is no such effort. One that only this model lacks is
    saved, for a model that has it: `status` says which is used."""
    with _locked(data_dir):
        kept = _read(data_dir)
        if model and model not in [m["slug"] for m in kept.get("models") or []] or effort and effort not in EFFORTS:
            return False
        kept.update({k: v for k, v in (("model", model), ("effort", effort)) if v})
        _write(data_dir, kept)
    return True


def _get(url: str, token: str | None = None) -> dict:
    return _json(lambda: requests.get(url, timeout=TIMEOUT, allow_redirects=False,
                                      headers={"Authorization": f"Bearer {token}"} if token else None))


def _post(url: str, form: dict) -> dict:
    """What an OAuth address answers, `error` in it when that is a refusal: its code, and nothing else of it."""
    return _json(lambda: requests.post(url, data=form, timeout=TIMEOUT, allow_redirects=False), refusals=True)


def _json(ask, refusals: bool = False) -> dict:
    try:
        resp = ask()
    except requests.RequestException as e:
        raise Unreachable(f"OpenAI couldn't be reached ({type(e).__name__})") from None
    try:
        reply = resp.json() if resp.content else {}
    except ValueError:
        reply = {}
    if resp.status_code == 200 and isinstance(reply, dict):
        return reply
    code = reply.get("error") if isinstance(reply, dict) else None
    code = code.get("code") if isinstance(code, dict) else code
    if refusals and 400 <= resp.status_code < 500 and resp.status_code != 429:
        return {"error": str(code or resp.status_code)[:60]}
    raise Unreachable(f"OpenAI answered with an error ({resp.status_code})")
