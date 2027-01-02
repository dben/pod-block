"""Asking a language model for an answer in a fixed JSON shape, for finding ads (ads.py).

Three ways to reach one, each with `name`, which says what answers, and `ask`:

- `Codex` runs the Codex CLI (`codex exec`), signed in as whoever runs it. It
  is a coding agent, and a transcript is anyone's text, so it is given nothing
  to act with: a read-only sandbox, an empty folder, its shell, web search,
  apps and plugins turned off, none of the user's own settings, and only the
  environment it needs to run. An answer that used a tool anyway is refused.
- `Endpoint` posts to any OpenAI-compatible server's /chat/completions.
- `ChatGPT` asks OpenAI on the plan of whoever signed in (chatgpt.py). It is
  given no tools at all.

Another way needs only the same two, and a name in `BACKENDS`. `configured`
makes the one the settings name.

None of them keeps a login: Codex finds its own, the endpoint's key comes from
the environment, and chatgpt.py looks after ChatGPT's.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path

import requests

from . import chatgpt
from .config import BACKENDS, Settings

__all__ = ["BACKENDS", "Answer", "Cached", "ChatGPT", "Codex", "Endpoint", "LimitReached", "ModelError", "backend",
           "configured", "ready"]

TIMEOUT = 900  # seconds to wait for an answer
CODEX_OFF = ("shell_tool", "view_image", "apps", "plugins", "hooks", "goals", "multi_agent", "image_generation",
             "browser_use", "computer_use", "tool_suggest", "sleep_tool")  # Codex features a transcript has no use for
CODEX_ENV = ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "CODEX_HOME", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
             "SSL_CERT_FILE", "SSL_CERT_DIR")
TALK = {"agent_message", "reasoning", "error"}  # what Codex may do on the way to an answer; the rest are tools
LIMIT = ("usage limit", "rate limit", "usagelimitexceeded", "usage_limit_reached", "quota")


class ModelError(Exception):
    """The model couldn't be asked, or didn't answer."""


class LimitReached(ModelError):
    """The account's allowance is used up: asking again won't help for now."""


@dataclass
class Answer:
    text: str  # JSON, as far as the model kept to the schema
    usage: dict[str, int] = field(default_factory=dict)  # input, cached (part of input), output, reasoning (of output)


def _error(message: str) -> ModelError:
    message = " ".join(message.split())[:500] or "no reason given"
    return (LimitReached if any(s in message.lower() for s in LIMIT) else ModelError)(message)


class Codex:
    def __init__(self, model: str | None = None, effort: str | None = None, program: str = "codex"):
        self.model, self.effort, self.program = model, effort, program
        self.name = f"codex {model or 'default'} {effort or 'default'}"

    def _command(self, work: Path, schema: Path, out: Path) -> list[str]:
        command = [self.program, "exec", "--json", "--color", "never", "--sandbox", "read-only", "--ephemeral",
                   "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules", "--web-search", "disabled",
                   "--cd", str(work), "--output-schema", str(schema), "--output-last-message", str(out)]
        for feature in CODEX_OFF:
            command += ["--disable", feature]
        if self.model:
            command += ["--model", self.model]
        if self.effort:
            command += ["--effort", self.effort]
        return [*command, "-"]

    def ask(self, instructions: str, text: str, schema: dict) -> Answer:
        with tempfile.TemporaryDirectory(prefix="podblock-codex-") as tmp:
            work, shape, out = Path(tmp) / "empty", Path(tmp) / "schema.json", Path(tmp) / "answer.json"
            work.mkdir()
            shape.write_text(json.dumps(schema), encoding="utf-8")
            try:
                ran = subprocess.run(self._command(work, shape, out), input=f"{instructions}\n\n{text}", cwd=work,
                                     env={k: os.environ[k] for k in CODEX_ENV if k in os.environ},
                                     capture_output=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
            except FileNotFoundError:
                raise ModelError(f"{self.program} isn't installed, or isn't on the PATH") from None
            except subprocess.TimeoutExpired:
                raise ModelError(f"codex gave no answer in {TIMEOUT} seconds") from None
            usage, failed = self._events(ran.stdout)
            if ran.returncode or failed:
                raise _error(failed or ran.stderr)
            if not out.exists():
                raise ModelError("codex finished without an answer")
            return Answer(out.read_text(encoding="utf-8"), usage)

    @staticmethod
    def _events(lines: str) -> tuple[dict[str, int], str | None]:
        """What `--json` printed comes to: the tokens used, and why it failed, if it did."""
        usage: dict[str, int] = {}
        failed = None
        for line in lines.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind == "turn.completed":
                used, failed = event.get("usage") or {}, None  # an error before it was one it got over
                usage = {"input": used.get("input_tokens", 0), "cached": used.get("cached_input_tokens", 0),
                         "output": used.get("output_tokens", 0), "reasoning": used.get("reasoning_output_tokens", 0)}
            elif kind == "turn.failed":
                failed = str((event.get("error") or {}).get("message") or "the turn failed")
            elif kind == "error":
                failed = str(event.get("message") or "codex failed")
            elif kind == "item.completed" and (item := event.get("item") or {}).get("type") not in TALK:
                raise ModelError(f"codex used a tool ({item.get('type')}) where it should only have answered")
        return usage, failed


class Endpoint:
    def __init__(self, url: str, model: str, key: str | None = None, effort: str | None = None):
        self.url, self.model, self._key, self.effort = url.rstrip("/"), model, key, effort
        self.name = f"{self.url} {model}" + (f" {effort}" if effort else "")

    @classmethod
    def from_env(cls, model: str | None = None, effort: str | None = None) -> Endpoint:
        url, model = os.environ.get("PODBLOCK_LLM_URL"), model or os.environ.get("PODBLOCK_LLM_MODEL")
        if not url or not model:
            raise ModelError("set PODBLOCK_LLM_URL and PODBLOCK_LLM_MODEL (and PODBLOCK_LLM_KEY, if it needs a key)")
        return cls(url, model, os.environ.get("PODBLOCK_LLM_KEY") or None,
                   effort or os.environ.get("PODBLOCK_LLM_EFFORT") or None)

    def ask(self, instructions: str, text: str, schema: dict) -> Answer:
        body = {"model": self.model,
                "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "answer", "strict": True, "schema": schema}}}
        if self.effort:  # only when asked for, as not every server knows it
            body["reasoning_effort"] = self.effort
        try:
            resp = requests.post(f"{self.url}/chat/completions", json=body, timeout=TIMEOUT,
                                 headers={"Authorization": f"Bearer {self._key}"} if self._key else None)
            if resp.status_code == 429:
                raise LimitReached("the model's server says its limit is reached (429)")
            resp.raise_for_status()
            found = resp.json()
            message = found["choices"][0]["message"]
        except requests.RequestException as e:
            status = f" ({e.response.status_code})" if e.response is not None else ""
            raise ModelError(f"couldn't ask the model: {type(e).__name__}{status}") from None
        except (ValueError, KeyError, IndexError, TypeError):
            raise ModelError("the model's server sent something that isn't a chat completion") from None
        if not message.get("content"):
            raise ModelError("the model gave no answer" + (": it refused" if message.get("refusal") else ""))
        used = found.get("usage") or {}
        return Answer(message["content"], {
            "input": used.get("prompt_tokens", 0), "output": used.get("completion_tokens", 0),
            "cached": (used.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
            "reasoning": (used.get("completion_tokens_details") or {}).get("reasoning_tokens", 0)} if used else {})


class ChatGPT:
    """The Responses API, on the plan of the ChatGPT account signed in to."""

    def __init__(self, data_dir: Path, model: str | None = None, effort: str | None = None):
        picked = chatgpt.status(data_dir, model)  # on the Account page, where they aren't given
        self.data_dir, self.model, self.effort = data_dir, picked["model"], effort or picked["effort"]
        self._fixed = effort
        self.name = f"chatgpt {self.model} {self.effort}"

    def ask(self, instructions: str, text: str, schema: dict) -> Answer:
        try:
            token = chatgpt.access_token(self.data_dir)
            if not self.model:
                chatgpt.refresh_models(self.data_dir)  # they couldn't be listed at sign-in
                picked = chatgpt.status(self.data_dir)
                self.model, self.effort = picked["model"], self._fixed or picked["effort"]
                if not self.model:
                    raise ModelError("the ChatGPT account has no model to ask")
            body = {"model": self.model, "instructions": instructions, "input": [{"role": "user", "content": text}],
                    "text": {"format": {"type": "json_schema", "name": "answer", "strict": True, "schema": schema}},
                    "reasoning": {"effort": self.effort}, "store": False, "stream": True}
            resp = self._post(body, token)
            if resp.status_code == 401:  # ended sooner than it said: once more, with a new one
                resp.close()
                resp = self._post(body, chatgpt.access_token(self.data_dir, refused=token))
            with resp:
                if resp.status_code != 200:
                    raise self._refused(resp)
                return self._read(resp)
        except (chatgpt.SignedOut, chatgpt.Unreachable) as e:
            raise ModelError(str(e)) from None
        except requests.RequestException as e:
            raise ModelError(f"couldn't ask ChatGPT: {type(e).__name__}") from None

    @staticmethod
    def _post(body: dict, token: str) -> requests.Response:
        return requests.post(f"{chatgpt.API}/responses", json=body, stream=True, timeout=(10, TIMEOUT),
                             allow_redirects=False, headers={"Authorization": f"Bearer {token}"})

    @staticmethod
    def _failed(error: dict, status: int | None = None) -> ModelError:
        code = str(error.get("code") or "")
        if status == 429 or code == "subscription_sharing_usage_limit_exceeded":
            return LimitReached("the ChatGPT plan's usage limit, or pod-block's share of it, is reached")
        if code == "subscription_sharing_user_not_eligible":
            return ModelError("this ChatGPT account can't be used by other apps")
        why = " ".join(str(error.get("message") or code or "no reason given").split())[:300]
        return ModelError(f"ChatGPT didn't answer: {why}" + (f" ({status})" if status else ""))

    def _refused(self, resp: requests.Response) -> ModelError:
        try:
            said = resp.json()
        except ValueError:
            said = {}
        said = said if isinstance(said, dict) else {}
        error = said.get("error")
        return self._failed(error if isinstance(error, dict) else {"message": error or said.get("detail")},
                            resp.status_code)

    def _read(self, resp: requests.Response) -> Answer:
        """The answer, from the stream of events it comes as. Only `response.completed` says it is whole."""
        said, parts, started = "", [], time.monotonic()
        for line in resp.iter_lines():
            if time.monotonic() - started > TIMEOUT:
                raise ModelError(f"ChatGPT gave no answer in {TIMEOUT} seconds")
            if not line.startswith(b"data:") or line[5:].strip() == b"[DONE]":
                continue
            try:
                event = json.loads(line[5:])
            except ValueError:
                continue
            kind, about = event.get("type"), event.get("response") or {}
            if kind == "response.output_text.delta":
                parts.append(event.get("delta") or "")
            elif kind == "response.output_text.done":
                said, parts = event.get("text") or "".join(parts), []  # the last is the answer, if it said more first
            elif kind in ("response.refusal.delta", "response.refusal.done"):
                raise ModelError("the model gave no answer: it refused")
            elif kind == "error":
                raise self._failed(event.get("error") or event)
            elif kind == "response.failed":
                raise self._failed(about.get("error") or {})
            elif kind == "response.incomplete":
                why = (about.get("incomplete_details") or {}).get("reason") or "no reason given"
                raise ModelError(f"ChatGPT stopped part way through its answer ({why})")
            elif kind == "response.completed":
                text = said or "".join(parts)
                if not text:
                    raise ModelError("the model gave no answer")
                used = about.get("usage") or {}
                return Answer(text, {
                    "input": used.get("input_tokens", 0), "output": used.get("output_tokens", 0),
                    "cached": (used.get("input_tokens_details") or {}).get("cached_tokens", 0),
                    "reasoning": (used.get("output_tokens_details") or {}).get("reasoning_tokens", 0)} if used else {})
        raise ModelError("ChatGPT stopped part way through its answer")


def backend(name: str, model: str | None = None, effort: str | None = None,
            data_dir: Path | None = None) -> Codex | Endpoint | ChatGPT:
    """The one a command names. `data_dir` is where the ChatGPT sign-in is."""
    if name == "chatgpt":
        if data_dir is None or not chatgpt.connected(data_dir):
            raise ModelError("nobody is signed in to ChatGPT; the admin can on the web app's Account page")
        return ChatGPT(data_dir, model, effort)
    return Codex(model, effort) if name == "codex" else Endpoint.from_env(model, effort)


def ready(settings: Settings) -> bool:
    """Whether there is a model to ask: one is set, and signed in to if it is ChatGPT."""
    return bool(settings.llm) and (settings.llm != "chatgpt" or chatgpt.connected(settings.data_dir))


def configured(settings: Settings) -> Codex | Endpoint | ChatGPT:
    """The one the app's settings name (`PODBLOCK_LLM`)."""
    if settings.llm == "chatgpt" and ready(settings):
        return ChatGPT(settings.data_dir, settings.llm_model, settings.llm_effort)
    if settings.llm == "codex":
        return Codex(settings.llm_model, settings.llm_effort)
    if settings.llm == "endpoint" and settings.llm_url and settings.llm_model:
        return Endpoint(settings.llm_url, settings.llm_model, settings.llm_key, settings.llm_effort)
    raise ModelError("no language model is set (PODBLOCK_LLM, or ChatGPT on the Account page)")


class Cached:
    """A model whose answers are kept in a folder, one file each, so the same question is only asked once. Only
    answers the caller found good (`keep`) are kept. A file holds the answer and its usage, not the question."""

    def __init__(self, model, folder: Path, fresh: bool = False):
        self.model, self.folder, self.name = model, folder, model.name
        self.fresh = fresh  # ask again even where there is an answer, and keep the new one
        self.asked = 0  # questions that went to the model

    def _path(self, *question) -> Path:
        return self.folder / (hashlib.sha256(json.dumps([self.name, *question]).encode()).hexdigest()[:32] + ".json")

    def ask(self, instructions: str, text: str, schema: dict) -> Answer:
        path = self._path(instructions, text, schema)
        if path.exists() and not self.fresh:
            kept = json.loads(path.read_text(encoding="utf-8"))
            return Answer(kept["answer"], kept["usage"])
        self.asked += 1
        return self.model.ask(instructions, text, schema)

    def keep(self, answer: Answer, instructions: str, text: str, schema: dict) -> None:
        path = self._path(instructions, text, schema)
        if path.exists() and not self.fresh:
            return
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".part")
        tmp.write_text(json.dumps({"model": self.name, "at": time.time(), "answer": answer.text,
                                   "usage": answer.usage}), encoding="utf-8")
        tmp.replace(path)
