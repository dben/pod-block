"""Asking a language model for an answer in a fixed JSON shape, for finding ads (ads.py).

Two ways to reach one, each with `name`, which says what answers, and `ask`:

- `Codex` runs the Codex CLI (`codex exec`), signed in as whoever runs it. It
  is a coding agent, and a transcript is anyone's text, so it is given nothing
  to act with: a read-only sandbox, an empty folder, its shell, web search,
  apps and plugins turned off, none of the user's own settings, and only the
  environment it needs to run. An answer that used a tool anyway is refused.
- `Endpoint` posts to any OpenAI-compatible server's /chat/completions.

Another way needs only the same two, and a name in `BACKENDS`. `configured`
makes the one the settings name.

Neither reads or keeps a login: Codex finds its own, and the endpoint's key
comes from the environment.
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

from .config import BACKENDS, Settings

__all__ = ["BACKENDS", "Answer", "Cached", "Codex", "Endpoint", "LimitReached", "ModelError", "backend", "configured"]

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
    def __init__(self, url: str, model: str, key: str | None = None):
        self.url, self.model, self._key = url.rstrip("/"), model, key
        self.name = f"{self.url} {model}"

    @classmethod
    def from_env(cls, model: str | None = None) -> Endpoint:
        url, model = os.environ.get("PODBLOCK_LLM_URL"), model or os.environ.get("PODBLOCK_LLM_MODEL")
        if not url or not model:
            raise ModelError("set PODBLOCK_LLM_URL and PODBLOCK_LLM_MODEL (and PODBLOCK_LLM_KEY, if it needs a key)")
        return cls(url, model, os.environ.get("PODBLOCK_LLM_KEY") or None)

    def ask(self, instructions: str, text: str, schema: dict) -> Answer:
        body = {"model": self.model,
                "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": "answer", "strict": True, "schema": schema}}}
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


def backend(name: str, model: str | None = None, effort: str | None = None) -> Codex | Endpoint:
    """The one a command names."""
    return Codex(model, effort) if name == "codex" else Endpoint.from_env(model)


def configured(settings: Settings) -> Codex | Endpoint:
    """The one the app's settings name (`PODBLOCK_LLM`)."""
    if settings.llm == "codex":
        return Codex(settings.llm_model, settings.llm_effort)
    if settings.llm == "endpoint" and settings.llm_url and settings.llm_model:
        return Endpoint(settings.llm_url, settings.llm_model, settings.llm_key)
    raise ModelError("no language model is set (PODBLOCK_LLM)")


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
