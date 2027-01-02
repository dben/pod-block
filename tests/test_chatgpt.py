"""Signing in with ChatGPT, and asking on its plan, against a stand-in for OpenAI that signs real tokens."""

import base64
import hashlib
import json
import os
import stat
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

pytest.importorskip("fastapi")
jwt = pytest.importorskip("jwt")

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from podblock.app import accounts, chatgpt, llm, reading
from podblock.app.chatgpt import PLAN, SignInError
from podblock.app.config import Settings
from podblock.app.db import connect
from podblock.web.app import create_app

KEY, OTHER_KEY = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
LUNA = "gpt-6-luna"
SECRETS = ("access-", "refresh-", "verifier")


class Reply:
    def __init__(self, body=None, status=200, lines=()):
        self.status_code, self._body, self._lines = status, body, lines
        self.content = b"" if body is None else json.dumps(body).encode()

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body

    def iter_lines(self):
        yield from self._lines

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


def events(*found):
    return [line for e in found for line in (b"event: x", b"data: " + json.dumps(e).encode(), b"")]


def done(text="{}", **usage):
    return events({"type": "response.output_text.delta", "delta": text[:3]},
                  {"type": "response.output_text.done", "text": text},
                  {"type": "response.completed", "response": {"usage": usage}})


class OpenAI:
    """OpenAI's side of it: `authorize` is the person in the browser; the rest answers requests."""

    def __init__(self, monkeypatch):
        self.sub, self.scope, self.key, self.claims = "user-1", chatgpt.SCOPES, KEY, {}
        self.n, self.forms, self.asked, self.codes = 0, [], [], {}
        self.errors = {}  # what an address answers instead
        self.answers = []  # to /responses, in turn
        self.models = [{"slug": "big", "display_name": "Big", "visibility": "list"},
                       {"slug": LUNA, "display_name": "Luna", "visibility": "list"},
                       {"slug": "secret", "display_name": "Secret", "visibility": "hide"}]
        monkeypatch.setattr(chatgpt.requests, "get", self.get)
        monkeypatch.setattr(chatgpt.requests, "post", self.post)

    def authorize(self, url, **extra):
        """Sign in and allow it: returns the address the browser is sent back to."""
        assert url.startswith(chatgpt.AUTHORIZE + "?")
        asked = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        new = asked["client_id"] == chatgpt.NEW_CLIENT
        client = f"oaiapp_{self.sub}" if new else asked["client_id"]
        self.codes["code-1"] = (client, asked)
        self.asked.append(asked)
        back = {"code": "code-1", "state": asked["state"], "iss": chatgpt.ISSUER, "client_id": client if new else "",
                **extra}
        return f"{asked['redirect_uri']}?{urlencode({k: v for k, v in back.items() if v})}"

    def tokens(self):
        self.n += 1
        return {"access_token": f"access-{self.n}", "refresh_token": f"refresh-{self.n}", "expires_in": 3600,
                "token_type": "Bearer", "scope": self.scope}

    def get(self, url, headers=None, **how):
        if error := self.errors.get(url):
            return error
        if url == chatgpt.KEYS:
            return Reply({"keys": [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key())), "kid": "k"}]})
        assert url == f"{chatgpt.API}/models" and headers == {"Authorization": f"Bearer access-{self.n}"}
        return Reply({"models": self.models})

    def post(self, url, data=None, json=None, headers=None, **how):
        assert how["timeout"] and how["allow_redirects"] is False
        if url == f"{chatgpt.API}/responses":
            self.forms.append((headers["Authorization"], json))
            return self.answers.pop(0)
        self.forms.append((url, data))
        if error := self.errors.get(url):
            if isinstance(error, Exception):
                raise error
            return error
        if url == chatgpt.REVOKE:
            return Reply()
        if data["grant_type"] == "refresh_token":
            assert data["refresh_token"] == f"refresh-{self.n}" and data["client_id"] == f"oaiapp_{self.sub}"
            return Reply(self.tokens())
        client, asked = self.codes.pop(data["code"])
        assert data["client_id"] == client and data["redirect_uri"] == asked["redirect_uri"]
        assert data["resource"] == chatgpt.API
        digest = hashlib.sha256(data["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == asked["code_challenge"]
        who = {"iss": chatgpt.ISSUER, "aud": client, "sub": self.sub, "email": f"{self.sub}@example.com",
               "nonce": asked["nonce"], "exp": time.time() + 600, **self.claims}
        return Reply({**self.tokens(), "id_token": jwt.encode(who, self.key, "RS256", headers={"kid": "k"})})


@pytest.fixture
def openai(monkeypatch):
    return OpenAI(monkeypatch)


def sign_in(openai, data_dir, other=False):
    return chatgpt.finish(data_dir, openai.authorize(chatgpt.start(data_dir, chatgpt.ELSEWHERE, "http://pod", other)))


def expire(data_dir):
    kept = json.loads((data_dir / "chatgpt.json").read_text())
    kept["tokens"]["expires_at"] = time.time() + 60
    (data_dir / "chatgpt.json").write_text(json.dumps(kept))


# ---- signing in ----------------------------------------------------------------------------------

def test_signing_in_registers_once_and_keeps_the_tokens_in_a_file_of_its_own(openai, tmp_path):
    assert not chatgpt.connected(tmp_path)
    assert sign_in(openai, tmp_path) == "http://pod"

    first = openai.asked[0]
    assert (first["client_id"], first["agent_name_hint"]) == (chatgpt.NEW_CLIENT, "pod-block")
    assert first["ext_agent_host_id"].startswith("urn:uuid:") and first["code_challenge_method"] == "S256"
    assert PLAN in first["scope"] and first["resource"] == chatgpt.API
    found = chatgpt.status(tmp_path)
    assert found == {"signed_in": True, "ended": False, "email": "user-1@example.com", "model": LUNA,
                     "models": [{"slug": "big", "name": "Big", "efforts": ["low", "medium", "high"]},
                                {"slug": LUNA, "name": "Luna", "efforts": ["low", "medium", "high"]}],
                     "efforts": ["low", "medium", "high"], "effort": "low", "problem": None}
    assert chatgpt.access_token(tmp_path) == "access-1"
    if os.name == "posix":
        assert stat.S_IMODE((tmp_path / "chatgpt.json").stat().st_mode) == 0o600

    assert chatgpt.sign_out(tmp_path) and not chatgpt.connected(tmp_path)
    assert openai.forms[-1] == (chatgpt.REVOKE, {"token": "refresh-1", "token_type_hint": "refresh_token",
                                                 "client_id": "oaiapp_user-1"})
    assert not any(s in (tmp_path / "chatgpt.json").read_text() for s in SECRETS)

    sign_in(openai, tmp_path)  # the same account, so the same client and installation
    again = openai.asked[1]
    assert again["client_id"] == "oaiapp_user-1" and "agent_name_hint" not in again
    assert again["ext_agent_host_id"] == first["ext_agent_host_id"] and again["login_hint"] == "user-1@example.com"
    assert again["state"] != first["state"] and again["nonce"] != first["nonce"]


def test_the_newest_light_model_is_picked_until_another_is(openai, tmp_path):
    openai.models.append({"slug": "gpt-5.6-luna", "visibility": "list"})
    sign_in(openai, tmp_path)
    assert chatgpt.status(tmp_path)["model"] == LUNA
    assert chatgpt.choose(tmp_path, "big")
    sign_in(openai, tmp_path)
    assert chatgpt.status(tmp_path)["model"] == "big"  # signing in again leaves it be
    openai.models = [{"slug": "other", "visibility": "list"}, {"slug": "another", "visibility": "list"}]
    sign_in(openai, tmp_path)
    assert chatgpt.status(tmp_path)["model"] == "other"  # no light one, nor the one picked


def levels(*efforts):
    return [{"effort": e, "description": "x"} for e in efforts]


def test_how_hard_to_think_is_one_of_the_levels_the_model_has(openai, tmp_path):
    openai.models[0]["supported_reasoning_levels"] = levels("xhigh", "high", "medium", "ultra")  # ultra isn't ours
    sign_in(openai, tmp_path)

    def used(model=None):
        found = chatgpt.status(tmp_path, model)
        return found["efforts"], found["effort"]

    assert used() == (["low", "medium", "high"], "low")  # Luna doesn't say
    assert used("big") == (["medium", "high", "xhigh"], "medium")  # no low
    assert used("unlisted") == (["low", "medium", "high"], "low")

    assert chatgpt.choose(tmp_path, "big", "xhigh") and llm.ChatGPT(tmp_path).name == "chatgpt big xhigh"
    assert llm.ChatGPT(tmp_path, effort="high").name == "chatgpt big high"
    assert chatgpt.choose(tmp_path, LUNA) and used()[1] == "low"  # which hasn't the one picked
    assert chatgpt.choose(tmp_path, effort="high") and llm.ChatGPT(tmp_path).name == f"chatgpt {LUNA} high"
    assert not chatgpt.choose(tmp_path, "big", "ultra") and chatgpt.status(tmp_path)["model"] == LUNA
    sign_in(openai, tmp_path)
    assert used()[1] == "high"  # signing in again leaves it be


def test_another_account_has_to_be_asked_for(openai, tmp_path):
    sign_in(openai, tmp_path)
    chatgpt.sign_out(tmp_path)
    url = chatgpt.start(tmp_path, chatgpt.ELSEWHERE)
    openai.sub = "user-2"
    with pytest.raises(SignInError, match="different ChatGPT account"):
        chatgpt.finish(tmp_path, openai.authorize(url))
    assert not chatgpt.connected(tmp_path) and "different" in chatgpt.status(tmp_path)["problem"]
    sign_in(openai, tmp_path, other=True)
    assert chatgpt.status(tmp_path)["email"] == "user-2@example.com"


@pytest.mark.parametrize("change", [{"state": "wrong"}, {"state": ""}])
def test_an_address_from_elsewhere_changes_nothing(openai, tmp_path, change):
    url = chatgpt.start(tmp_path, chatgpt.ELSEWHERE)
    before = (tmp_path / "chatgpt.json").read_text()
    with pytest.raises(SignInError):
        chatgpt.finish(tmp_path, openai.authorize(url, **change))
    assert (tmp_path / "chatgpt.json").read_text() == before and not openai.forms
    chatgpt.finish(tmp_path, openai.authorize(url))  # and the sign-in under way goes on
    assert chatgpt.connected(tmp_path)
    with pytest.raises(SignInError, match="Start again"):
        chatgpt.finish(tmp_path, openai.authorize(url))  # once


def test_a_sign_in_has_to_be_finished_in_time(openai, tmp_path, monkeypatch):
    back = openai.authorize(chatgpt.start(tmp_path, chatgpt.ELSEWHERE))
    now = time.time()
    monkeypatch.setattr(chatgpt.time, "time", lambda: now + chatgpt.PENDING_SEC + 1)
    with pytest.raises(SignInError, match="too long ago"):
        chatgpt.finish(tmp_path, back)
    with pytest.raises(SignInError, match="isn't the address"):
        chatgpt.finish(tmp_path, "https://example.com/")


@pytest.mark.parametrize("claims", [{"nonce": "another"}, {"aud": "another"}, {"iss": "https://example.com"},
                                    {"exp": 1}, "key"])
def test_an_identity_that_doesnt_check_out_is_refused(openai, tmp_path, claims):
    if claims == "key":
        openai.key = OTHER_KEY  # signed by someone else
    else:
        openai.claims = claims
    with pytest.raises(SignInError):
        sign_in(openai, tmp_path)
    assert not chatgpt.connected(tmp_path)


def test_saying_no_is_said_plainly_and_asked_again_next_time(openai, tmp_path):
    with pytest.raises(SignInError, match="You didn't allow it"):
        chatgpt.finish(tmp_path, openai.authorize(chatgpt.start(tmp_path, chatgpt.ELSEWHERE), code="",
                                                  error="access_denied"))
    assert not openai.forms  # no code was exchanged

    openai.scope = "openid profile email"  # signed in, without the plan
    with pytest.raises(SignInError, match="didn't let pod-block use your ChatGPT plan"):
        sign_in(openai, tmp_path)
    assert not chatgpt.connected(tmp_path)
    openai.scope = chatgpt.SCOPES
    sign_in(openai, tmp_path)
    assert openai.asked[-1]["prompt"] == "consent" and openai.asked[-1]["client_id"] == "oaiapp_user-1"
    sign_in(openai, tmp_path)
    assert "prompt" not in openai.asked[-1]


# ---- keeping it ----------------------------------------------------------------------------------

def test_a_token_about_to_run_out_is_refreshed_once(openai, tmp_path):
    sign_in(openai, tmp_path)
    expire(tmp_path)
    assert [chatgpt.access_token(tmp_path) for _ in range(3)] == ["access-2"] * 3
    assert chatgpt.access_token(tmp_path, refused="access-1") == "access-2"  # someone refreshed it already
    assert chatgpt.access_token(tmp_path, refused="access-2") == "access-3"


def test_a_sign_in_that_ends_says_so_and_a_bad_moment_doesnt_end_it(openai, tmp_path):
    sign_in(openai, tmp_path)
    expire(tmp_path)
    for error in (Reply(None, 503), chatgpt.requests.ConnectionError("x"), Reply({"error": "slow_down"}, 429),
                  Reply({"error": "invalid_client"}, 401)):
        openai.errors[chatgpt.TOKEN] = error
        with pytest.raises(chatgpt.Unreachable):
            chatgpt.access_token(tmp_path)
        assert chatgpt.status(tmp_path)["signed_in"]
    openai.errors[chatgpt.TOKEN] = Reply({"error": {"code": "refresh_token_expired"}}, 401)
    with pytest.raises(chatgpt.SignedOut, match="has ended"):
        chatgpt.access_token(tmp_path)
    found = chatgpt.status(tmp_path)
    assert found["ended"] and not found["signed_in"] and found["email"] and chatgpt.connected(tmp_path)
    with pytest.raises(llm.ModelError, match="Account page"):
        llm.ChatGPT(tmp_path).ask("", "", {})


def test_signing_out_without_openai_says_it_wasnt_confirmed(openai, tmp_path):
    sign_in(openai, tmp_path)
    openai.errors[chatgpt.REVOKE] = chatgpt.requests.ConnectionError("x")
    assert chatgpt.sign_out(tmp_path) is False
    assert not chatgpt.connected(tmp_path)


# ---- asking --------------------------------------------------------------------------------------

def test_a_question_is_asked_with_no_tools_and_nothing_stored(openai, tmp_path):
    sign_in(openai, tmp_path)
    openai.answers = [Reply(lines=events({"type": "response.output_text.done", "text": "Let me see."}) + done(
        '{"ads": []}', input_tokens=10, output_tokens=5, output_tokens_details={"reasoning_tokens": 2}))]
    model = llm.ChatGPT(tmp_path)
    assert model.name == f"chatgpt {LUNA} low"
    found = model.ask("Find ads", "the words", {"type": "object"})
    assert found.text == '{"ads": []}'  # the last thing it said
    assert found.usage == {"input": 10, "output": 5, "cached": 0, "reasoning": 2}
    token, body = openai.forms[-1]
    assert token == "Bearer access-1" and body == {
        "model": LUNA, "instructions": "Find ads", "input": [{"role": "user", "content": "the words"}],
        "text": {"format": {"type": "json_schema", "name": "answer", "strict": True, "schema": {"type": "object"}}},
        "reasoning": {"effort": "low"}, "store": False, "stream": True}


def test_a_refused_token_is_refreshed_and_asked_with_once_more(openai, tmp_path):
    sign_in(openai, tmp_path)
    openai.answers = [Reply({"error": {"code": "subscription_sharing_invalid_user"}}, 401), Reply(lines=done("{}"))]
    assert llm.ChatGPT(tmp_path).ask("", "", {}).text == "{}"
    openai.answers = [Reply({"detail": "no"}, 401), Reply({"detail": "no"}, 401)]
    with pytest.raises(llm.ModelError, match=r"no \(401\)"):
        llm.ChatGPT(tmp_path).ask("", "", {})
    assert chatgpt.status(tmp_path)["signed_in"]


LIMIT = {"code": "subscription_sharing_usage_limit_exceeded", "message": "limit"}


@pytest.mark.parametrize("reply, error, says", [
    (Reply({"error": LIMIT}, 429), llm.LimitReached, "usage limit"),
    (Reply(lines=events({"type": "response.failed", "response": {"error": LIMIT}})), llm.LimitReached, "usage limit"),
    (Reply({"error": {"code": "subscription_sharing_usage_unavailable"}}, 503), llm.ModelError, "503"),
    (Reply({"error": {"code": "subscription_sharing_user_not_eligible"}}, 403), llm.ModelError, "can't be used"),
    (Reply({"detail": "not here"}, 403), llm.ModelError, "not here"),
    (Reply(None, 500), llm.ModelError, "500"),
    (Reply(lines=events({"type": "error", "message": "oops"})), llm.ModelError, "oops"),
    (Reply(lines=events({"type": "response.refusal.done"})), llm.ModelError, "refused"),
    (Reply(lines=events({"type": "response.incomplete"})), llm.ModelError, "part way"),
    (Reply(lines=done("{}")[:-3]), llm.ModelError, "part way"),  # cut off before it was complete
    (Reply(lines=events({"type": "response.completed", "response": {}})), llm.ModelError, "no answer"),
])
def test_an_answer_that_fails_says_why(openai, tmp_path, reply, error, says):
    sign_in(openai, tmp_path)
    openai.answers = [reply]
    with pytest.raises(llm.ModelError, match=says) as failed:
        llm.ChatGPT(tmp_path).ask("", "", {})
    assert type(failed.value) is error


def test_it_is_the_model_to_ask_only_once_signed_in(openai, tmp_path):
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path, whisper_url="http://w", llm="chatgpt")
    assert not reading.available(settings)
    with pytest.raises(llm.ModelError):
        llm.configured(settings)
    with pytest.raises(llm.ModelError, match="signed in"):
        llm.backend("chatgpt", data_dir=tmp_path)
    sign_in(openai, tmp_path)
    assert reading.available(settings) and llm.configured(settings).name == f"chatgpt {LUNA} low"
    settings.llm_model, settings.llm_effort = "big", "high"
    assert llm.configured(settings).name == "chatgpt big high"
    settings.llm = None
    assert not reading.available(settings)


# ---- the Account page ----------------------------------------------------------------------------

@pytest.fixture
def site(openai, tmp_path):
    settings = Settings(data_dir=tmp_path, media_dir=tmp_path / "media", api_key="k", background=False, llm="chatgpt",
                        whisper_url="http://w")
    app = create_app(settings)

    def client(base="https://pods.example.com"):
        made = TestClient(app, base_url=base, follow_redirects=False)
        made.post("/login", data={"username": "admin", "password": "k", "key": "k"})
        return made

    return type("Site", (), dict(settings=settings, app=app, client=staticmethod(client)))


def test_signing_in_from_another_computer_takes_the_address_pasted(openai, site):
    admin = site.client()
    page = admin.get("/account").text
    assert "Continue with ChatGPT" in page and "Finish signing in" in page
    gone = admin.post("/chatgpt/start")
    assert gone.status_code == 303 and gone.headers["cache-control"] == "no-store"
    back = openai.authorize(gone.headers["location"])
    assert back.startswith(chatgpt.ELSEWHERE)

    admin.post("/chatgpt/finish", data={"address": "nonsense"})
    assert "isn&#39;t the address" in admin.get("/account").text
    assert admin.post("/chatgpt/finish", data={"address": f"  {back}\n"}).status_code == 303
    page = admin.get("/account").text
    assert "Using the ChatGPT plan of <strong>user-1@example.com</strong>" in page and chatgpt.USAGE in page
    assert not any(s in page for s in SECRETS)

    admin.post("/chatgpt/model", data={"model": "big"})
    assert '<option value="big" data-efforts="low medium high" selected>' in admin.get("/account").text
    admin.post("/chatgpt/model", data={"model": "secret"})
    assert chatgpt.status(site.settings.data_dir)["model"] == "big"
    admin.post("/chatgpt/sign-out")
    assert "Continue with ChatGPT" in admin.get("/account").text


def test_the_reasoning_level_is_picked_on_the_account_page(openai, site):
    openai.models[0]["supported_reasoning_levels"] = levels("low", "xhigh")
    sign_in(openai, site.settings.data_dir)
    admin = site.client()
    page = admin.get("/account").text
    assert '<option value="low" selected>Low' in page and '<option value="high" >High' in page
    assert 'value="big" data-efforts="low xhigh"' in page  # for the script that swaps them with the model
    assert f'value="{LUNA}" data-efforts="low medium high" selected' in page

    admin.post("/chatgpt/model", data={"model": LUNA, "effort": "high"})
    assert '<option value="high" selected>High' in admin.get("/account").text
    admin.post("/chatgpt/model", data={"model": "big", "effort": "high"})
    page = admin.get("/account").text
    assert "have High reasoning, so it uses Low." in page and '<option value="low" selected>' in page
    assert '<option value="xhigh" >Extra high' in page and 'value="medium"' not in page
    admin.post("/chatgpt/model", data={"model": LUNA, "effort": "silly"})
    assert "that model or reasoning level" in admin.get("/account").text
    assert chatgpt.status(site.settings.data_dir)["model"] == "big"

    site.settings.llm_model = LUNA  # the level can still be picked
    admin.post("/chatgpt/model", data={"effort": "medium"})
    page = admin.get("/account").text
    assert 'name="model"' not in page and '<option value="medium" selected>' in page
    assert llm.configured(site.settings).name == f"chatgpt {LUNA} medium"
    site.settings.llm_effort = "high"
    page = admin.get("/account").text
    assert "as set by PODBLOCK_LLM_EFFORT" in page and "/chatgpt/model" not in page
    site.settings.llm_model = None
    page = admin.get("/account").text
    assert 'name="model"' in page and 'name="effort"' not in page


def test_opened_on_its_own_computer_it_is_sent_straight_back(openai, site):
    admin = site.client("http://localhost:8000")
    assert "Finish signing in" not in admin.get("/account").text
    back = openai.authorize(admin.post("/chatgpt/start").headers["location"])
    assert back.startswith("http://127.0.0.1:8000/auth/callback?")
    stranger = TestClient(site.app, base_url="http://127.0.0.1:8000", follow_redirects=False)  # without the cookie
    wrong = stranger.get("/auth/callback?state=x&code=y")
    assert wrong.status_code == 400 and not chatgpt.status(site.settings.data_dir)["problem"]
    done = stranger.get(back)
    assert done.status_code == 303 and done.headers["location"] == "http://localhost:8000/account#chatgpt"
    assert chatgpt.connected(site.settings.data_dir)


def test_only_the_admin_can_sign_in(openai, site):
    db = connect(site.settings.db_path)
    accounts.create_user(db, "ann", "password1")
    db.close()
    ann = TestClient(site.app, follow_redirects=False)
    ann.post("/login", data={"username": "ann", "password": "password1"})
    assert ann.get("/account").status_code == 200 and "ChatGPT" not in ann.get("/account").text
    for path in ("start", "finish", "model", "sign-out"):
        assert ann.post(f"/chatgpt/{path}").status_code == 403
        assert TestClient(site.app, follow_redirects=False).post(f"/chatgpt/{path}").status_code == 401


def test_with_another_model_set_it_isnt_offered(openai, site):
    site.settings.llm = "endpoint"
    admin = site.client()
    assert "Continue with ChatGPT" not in admin.get("/account").text
    assert admin.post("/chatgpt/start").status_code == 404 and admin.get("/auth/callback").status_code == 404


def test_signing_in_tries_what_was_waiting_at_once(openai, site):
    db = connect(site.settings.db_path)
    db.execute("INSERT INTO podcasts (id, name, read_ads) VALUES (1, 'Show', 1)")
    db.executemany("INSERT INTO episodes (id, guid, podcast_id, ads_check, ads_next_at) VALUES (?, ?, 1, ?, ?)",
                   [(1, "a", "waiting", 9e9), (2, "b", "waiting", None), (3, "c", "done", None)])
    db.execute("INSERT INTO settings VALUES (?, '9e9')", (reading.PAUSED,))
    db.commit()
    admin = site.client()
    admin.post("/chatgpt/finish", data={"address": openai.authorize(admin.post("/chatgpt/start").headers["location"])})
    assert [r[0] for r in db.execute("SELECT ads_next_at FROM episodes ORDER BY id")] == [0, None, None]
    assert reading.paused(db) is None
    db.close()
