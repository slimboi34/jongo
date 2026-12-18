"""Agents and swarms that run inside the app, with the app's ``@server`` functions as their tools.

:mod:`jongo.mcp` hands the app to an agent *outside* it. This module is the other
direction: a model-driven loop that runs in the server process and calls the app::

    support = app.agent(
        "support",
        instructions="Answer questions about orders. Look the order up before you answer.",
        tools=[find_order, refund_order],
        model="claude-opus-5-5",
    )

    @server(login_required=True)
    def ask(request, question: str) -> dict:
        result = support.run(question, request=request)
        return {"answer": result.output, "status": result.status}

**One door.** A tool is a ``@server`` function, and the model's call goes through the door a
browser call goes through (:func:`jongo.mcp.invoke_function`): arguments are validated
against the type hints, ``login_required``/``admin_required`` are enforced for the user the
run acts as, rate limits are counted. A call that fails goes back to the model as a tool
error carrying the Jongo code and hint, never a traceback, and the run continues. An agent
therefore never has more authority than the user it runs as.

**Bounded.** Every run ends: ``max_steps`` caps the model calls of a run, ``token_budget``
caps the tokens of the whole tree under it (agents used as tools, handoffs, every worker
of a swarm), and agents-as-tools nest at most :data:`MAX_DEPTH` deep. A run that stops at
a limit returns what it has, with ``status`` saying which limit.

**Swarms** (:class:`Swarm`, ``app.swarm()``) run several agents under one shared budget and
a concurrency cap: ``map`` (one worker over many items), ``parallel`` (several agents, one
input), ``vote``, ``refine`` (a worker and a critic) and ``orchestrate`` (a planner, workers,
a reducer).

**Providers** speak HTTP with the standard library only: the Anthropic Messages API
(``claude-*`` or ``anthropic/...``), OpenAI-compatible chat completions (``gpt-*`` or
``openai/...``; ``ollama/...`` for a local Ollama), or anything registered with
``app.agent_provider()``. No model is built in: ``model=None`` reads ``JONGO_AGENT_MODEL``.
Keys come from the environment only and never appear in a log, an error or a result.

What this is not: there is no streaming, no memory beyond the ``session=`` list you keep,
no persistence, no background queue and no async. A run holds its thread until it ends.
"""
from __future__ import annotations

import concurrent.futures
import difflib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from typing import Any

from .errors import JongoError, classify, hint_for

__all__ = ["Agent", "Swarm", "AgentTool", "RunResult", "ModelReply", "AnthropicProvider", "OpenAIProvider",
           "tool_schemas", "execute_tool_call", "MAX_DEPTH", "MAX_CONCURRENCY", "MAX_ITEMS", "MAX_TOOL_RESULT", "MAX_RESPONSE"]

#: How deep agents-as-tools (and swarms-as-tools) may nest. The run you start is depth 1.
MAX_DEPTH = 4
#: The most worker threads one swarm call uses, whatever ``concurrency=`` asks for.
MAX_CONCURRENCY = 16
#: The most items one ``map`` (or subtasks one ``orchestrate`` plan) may hold.
MAX_ITEMS = 200
#: The longest tool result handed back to a model, in characters; longer ones are cut and marked.
MAX_TOOL_RESULT = 20_000
#: The largest provider response read, in bytes.
MAX_RESPONSE = 4 * 1024 * 1024

ANTHROPIC_VERSION = "2023-06-01"

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}\Z")
_STATUSES = ("completed", "step_limit", "budget_exhausted", "failed")
_SECRET_HEADER = re.compile(r"auth|key|token|secret|pass|cookie|signature|credential|session", re.I)


def _log():
    from .log import get_logger

    return get_logger("agents")


# ----------------------------------------------------------------------------- results --


class RunResult(dict):
    """What a run returns: a dict (so a ``@server`` function can return it) with attribute access.

    An agent run has ``output``, ``status`` (``completed``, ``step_limit``,
    ``budget_exhausted`` or ``failed``), ``agent`` (the one that answered), ``path`` (the
    handoff chain), ``steps``, ``usage`` and ``ms``; a failed run also has ``error``
    (``code``, ``message``, ``hint``). A swarm run adds ``swarm``, ``shape``, ``results``
    and ``failures`` (see :class:`Swarm`).

    Example::

        result = agent.run("Where is order 12?")
        if result.ok:
            print(result.output, result.usage["tree_tokens"])
    """

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    @property
    def ok(self) -> bool:
        """True when the run completed (it did not stop at a limit and did not fail)."""
        return self.get("status") == "completed"


class ModelReply:
    """One reply from a model, as a provider returns it.

    Parameters:
        text: the assistant's text ("" when it only called tools).
        tool_calls: ``[{"id": str, "name": str, "arguments": dict}, ...]``.
        input_tokens, output_tokens: what the provider billed; ``None`` when it didn't say
            (the run then estimates four characters per token, so a budget still bounds it).
        stop: ``"end"``, ``"tool_use"``, ``"max_tokens"`` or ``"refusal"``.
        raw: the provider's own assistant message, replayed to the same model unchanged.
        detail: a short explanation for ``max_tokens``/``refusal``.

    A custom provider may return one of these, a dict with the same keys, or a plain
    string (a text reply).
    """

    __slots__ = ("text", "tool_calls", "input_tokens", "output_tokens", "stop", "raw", "detail")

    def __init__(self, text: str = "", tool_calls=None, *, input_tokens: int | None = None,
                 output_tokens: int | None = None, stop: str | None = None, raw=None, detail: str | None = None):
        self.text = text or ""
        self.tool_calls = list(tool_calls or [])
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.stop = stop or ("tool_use" if self.tool_calls else "end")
        self.raw = raw
        self.detail = detail


def _as_reply(value) -> ModelReply:
    """Normalise what a provider returned; anything unusable is a provider failure (J433)."""
    if isinstance(value, ModelReply):
        reply = value
    elif isinstance(value, str):
        reply = ModelReply(value)
    elif isinstance(value, dict):
        usage = value.get("usage") if isinstance(value.get("usage"), dict) else {}
        reply = ModelReply(value.get("text") or "", value.get("tool_calls"),
                           input_tokens=value.get("input_tokens", usage.get("input_tokens")),
                           output_tokens=value.get("output_tokens", usage.get("output_tokens")),
                           stop=value.get("stop"), raw=value.get("raw"), detail=value.get("detail"))
    else:
        raise JongoError(f"the model provider returned {type(value).__name__}, not a reply", code="J433",
                         hint="a provider returns a ModelReply, a dict with text/tool_calls, or a string")
    calls = []
    for n, call in enumerate(reply.tool_calls):
        if not isinstance(call, dict) or not isinstance(call.get("name"), str):
            raise JongoError("the model provider returned a tool call without a name", code="J433",
                             hint='each tool call is {"id": ..., "name": ..., "arguments": {...}}')
        calls.append({"id": str(call.get("id") or f"call_{n}"), "name": call["name"],
                      "arguments": call.get("arguments")})
    reply.tool_calls = calls
    for field in ("input_tokens", "output_tokens"):  # a provider's count is never trusted to refund a budget
        value = getattr(reply, field)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            setattr(reply, field, None)
    if not isinstance(reply.text, str):
        reply.text = str(reply.text)
    if reply.stop not in ("end", "tool_use", "max_tokens", "refusal"):
        reply.stop = "tool_use" if calls else "end"
    return reply


# --------------------------------------------------------------------------- providers --


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would resend the API key to wherever it points, so none is followed."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_capped(stream, deadline: float) -> bytes:
    """At most ``MAX_RESPONSE + 1`` bytes, read in pieces so a server that drips them can't outlast ``deadline``."""
    chunks, size = [], 0
    while size <= MAX_RESPONSE:
        if time.perf_counter() > deadline:
            raise TimeoutError("the response took longer than the timeout to arrive")
        chunk = stream.read(min(65536, MAX_RESPONSE + 1 - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
    return b"".join(chunks)


def _http_post(url: str, headers: dict, body: bytes, timeout: float) -> tuple[int, dict, bytes]:
    """POST and return ``(status, headers, body)``; the one place this module touches the network.

    ``timeout`` bounds the whole exchange, not only each socket read; at most
    :data:`MAX_RESPONSE` + 1 bytes are read; redirects are never followed.
    """
    deadline = time.perf_counter() + timeout
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    handlers = [_NoRedirect]
    if _is_loopback(urllib.parse.urlsplit(url).hostname or ""):
        handlers.append(urllib.request.ProxyHandler({}))  # plain http to this machine never goes via a proxy
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), _read_capped(response, deadline)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, dict(exc.headers.items() if exc.headers else {}), _read_capped(exc, deadline)
        finally:
            exc.close()


_sleep = time.sleep


class _HttpProvider:
    """What the two built-in providers share: the key, the bounded retry, the size cap."""

    label = "model provider"
    key_env: tuple[str, ...] = ()
    base_env = ""
    default_base = ""

    def __init__(self, *, base_url: str | None = None, timeout: float = 120.0, retries: int = 2,
                 extra_body: dict | None = None, extra_headers: dict | None = None):
        self.base_url = base_url
        self.timeout = float(timeout)
        self.retries = max(0, min(int(retries), 5))
        self.extra_body = dict(extra_body or {})
        self.extra_headers = dict(extra_headers or {})
        #: header values that may carry a credential (by name, or by length): scrubbed like the key,
        #: and so is the token after a scheme ("Bearer abc" also masks "abc")
        self._header_secrets: list[str] = []
        for k, v in self.extra_headers.items():
            value = v.decode("latin-1") if isinstance(v, (bytes, bytearray)) else str(v)
            if not (_SECRET_HEADER.search(str(k)) and len(value) >= 8) and len(value) < 16:
                continue
            for part in {value.strip(), value.strip().split()[-1] if value.strip() else ""}:
                if len(part) >= 8:
                    self._header_secrets.append(part)
                    _register_secret(str(k).upper().replace("-", "_"), part)
        self._header_secrets.sort(key=len, reverse=True)

    def _scrub(self, text: str, key: str | None) -> str:
        for value in self._header_secrets:
            text = text.replace(value, "***")
        return _scrub(text, key)

    def __repr__(self):
        # never the key, the headers or the body extras: only where it talks to
        return f"<{type(self).__name__} {self._shown_base()}>"

    def _base(self) -> str:
        return (self.base_url or (os.environ.get(self.base_env) or "").strip() or self.default_base).rstrip("/")

    def _shown_base(self) -> str:
        """The base URL as it may be shown: no user, password, query or fragment."""
        try:
            parts = urllib.parse.urlsplit(self._base())
            host = parts.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            port = f":{parts.port}" if parts.port else ""
            return f"{parts.scheme}://{host}{port}{parts.path}"
        except ValueError:
            return "(a base URL that can't be read)"

    def _key(self) -> str | None:
        for name in self.key_env:
            value = (os.environ.get(name) or "").strip()
            if value:
                _register_secret(name, value)
                return value
        return None

    def _is_local(self) -> bool:
        return _is_loopback(urllib.parse.urlsplit(self._base()).hostname or "")

    def check(self) -> None:
        """Raise ``J432`` when a call could not be made: no key, or a key that would travel in the clear."""
        try:
            base = urllib.parse.urlsplit(self._base())
            base.port  # noqa: B018 - a port that isn't a number raises here
        except ValueError:
            base = None
        if base is None or base.scheme not in ("http", "https") or not base.hostname:
            raise JongoError(f"{self.label}: the base URL {self._shown_base()!r} isn't an http(s) URL", code="J432",
                             hint=f"set {self.base_env or 'base_url'} to something like {self.default_base}")
        if base.username is not None or base.password is not None:
            raise JongoError(f"{self.label}: the base URL carries a user name or password", code="J432",
                             hint="take the credentials out of the URL; the key goes in the environment variable "
                                  f"{self.key_env[0] if self.key_env else ''}")
        if self._is_local():
            return
        if self._key() is None:
            raise JongoError(f"{self.label}: {self.key_env[0]} is not set", code="J432",
                             hint=f"set {self.key_env[0]} in the server's environment (never in the code)")
        if base.scheme != "https":
            raise JongoError(f"{self.label}: refusing to send an API key over plain http to {base.hostname}",
                             code="J432", hint="use an https:// base URL (plain http is for localhost only)")

    def _post(self, path: str, headers: dict, payload: dict, *, timeout: float | None = None) -> dict:
        self.check()
        key = self._key()
        body = json.dumps({**payload, **self.extra_body}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json", **headers, **self.extra_headers}
        url = self._base() + path
        # the run's time budget, when it has one, bounds every attempt and every wait between them
        deadline = time.perf_counter() + (min(self.timeout, timeout) if timeout is not None else self.timeout
                                          * (self.retries + 1) + 8 * self.retries)
        attempt = 0
        while True:
            left = deadline - time.perf_counter()
            try:
                if left <= 0:
                    raise TimeoutError("the time allowed for the call ran out")
                status, reply_headers, raw = _http_post(url, headers, body, min(self.timeout, left))
            except Exception as exc:  # timeout, refused connection, DNS, TLS
                reason = getattr(exc, "reason", None) or exc
                raise JongoError(f"{self.label}: the request did not complete "
                                 f"({type(reason).__name__}: {self._scrub(str(reason), key)[:200]})", code="J433",
                                 hint=f"check the network and the base URL ({self._shown_base()}); a slow model may "
                                      f"need a longer timeout than {self.timeout:g}s") from None
            if (status == 429 or status >= 500) and attempt < self.retries:
                wait = _retry_delay(reply_headers, attempt + 1)
                if time.perf_counter() + wait < deadline:
                    attempt += 1
                    _sleep(wait)
                    continue
            break
        if len(raw) > MAX_RESPONSE:
            raise JongoError(f"{self.label}: the response is larger than {MAX_RESPONSE} bytes", code="J433",
                             hint="lower max_output_tokens, or ask the model for a shorter answer")
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, RecursionError):
            data = None
        if status != 200 or not isinstance(data, dict):
            message = _provider_message(data) or raw[:200].decode("utf-8", "replace")
            raise JongoError(f"{self.label}: HTTP {status}: {self._scrub(message, key)[:300]}", code="J433",
                             hint=_status_hint(status, attempt))
        return data


def _scrub(text: str, secret: str | None) -> str:
    """Text from a provider, safe to show: the key (in any encoding the redactor knows) and credential-shaped text masked."""
    from .monitor import redact

    if secret:
        text = text.replace(secret, "***")
    return redact(text, 2000)


def _register_secret(name: str, value: str) -> None:
    """Teach the redactor the key, so logs, errors and tool output mask it wherever it turns up."""
    try:
        from .guard import REDACTOR

        REDACTOR.add(name, value)
    except Exception:  # noqa: BLE001 - redaction is a second line; the key is never put in text anyway
        pass


def _is_loopback(host: str) -> bool:
    """``localhost``, 127.0.0.0/8 or ::1: where plain http (and no key) is acceptable."""
    import ipaddress

    if host.rstrip(".").lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _retry_delay(headers: dict, attempt: int) -> float:
    """Seconds to wait before retry ``attempt`` (1-based): Retry-After if short, else 0.5s doubling; at most 8s."""
    for name, value in headers.items():
        if name.lower() == "retry-after":
            try:
                return max(0.0, min(float(value), 8.0))
            except (TypeError, ValueError):
                break
    return min(0.5 * 2 ** (attempt - 1), 8.0)


def _provider_message(data) -> str | None:
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    return error if isinstance(error, str) else None


def _status_hint(status: int, retried: int) -> str:
    if status in (401, 403):
        return "the provider refused the key: check it is the right key for this provider and still valid"
    if status == 404:
        return "the provider doesn't know this model (or path): check the model id and the base URL"
    if status == 429:
        return f"rate limited after {retried} retr{'y' if retried == 1 else 'ies'}: slow down or lower concurrency"
    if status >= 500:
        return f"the provider failed after {retried} retr{'y' if retried == 1 else 'ies'}: try again later"
    return "the provider rejected the request: the message above says which part"


class AnthropicProvider(_HttpProvider):
    """The Anthropic Messages API, over ``urllib``.

    Reads ``ANTHROPIC_API_KEY`` (or ``ANTHROPIC_AUTH_TOKEN``, sent as a bearer token) and
    ``ANTHROPIC_BASE_URL``. Sends ``anthropic-version`` as ``ANTHROPIC_VERSION`` (2023-06-01); it sets no sampling
    parameters and no ``thinking`` field, so each model runs with its own defaults. A reply
    is replayed to the same model exactly as it arrived (thinking blocks included).

    Parameters:
        base_url: instead of ``ANTHROPIC_BASE_URL`` / ``https://api.anthropic.com``.
        timeout: seconds for one request (default 120).
        retries: extra attempts on 429 and 5xx, with a short backoff (default 2, at most 5).
        extra_body: merged into every request body, e.g. ``{"output_config": {"effort": "low"}}``.
        extra_headers: merged into every request's headers, e.g. an ``anthropic-beta`` value.

    Example::

        app.agent_provider("claude_low", AnthropicProvider(extra_body={"output_config": {"effort": "low"}}))
        app.agent("triage", instructions="...", model="claude_low/claude-haiku-5-5")
    """

    label = "Anthropic"
    key_env = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    base_env = "ANTHROPIC_BASE_URL"
    default_base = "https://api.anthropic.com"

    def complete(self, request: dict) -> ModelReply:
        headers = {"anthropic-version": ANTHROPIC_VERSION}
        if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
            headers["x-api-key"] = self._key()
        elif self._key():
            headers["Authorization"] = f"Bearer {self._key()}"
        payload: dict[str, Any] = {"model": request["model"], "max_tokens": request["max_tokens"],
                                   "messages": self._messages(request)}
        if request.get("system"):
            payload["system"] = request["system"]
        if request.get("tools"):
            payload["tools"] = [{"name": t["name"], "description": t["description"],
                                 "input_schema": t["input_schema"]} for t in request["tools"]]
        data = self._post("/v1/messages", headers, payload, timeout=request.get("timeout"))
        blocks = data.get("content") if isinstance(data.get("content"), list) else []
        stop_reason = data.get("stop_reason")
        text = "".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        calls = [{"id": b.get("id"), "name": b.get("name"), "arguments": b.get("input")}
                 for b in blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tokens_in = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_creation_input_tokens",
                                                         "cache_read_input_tokens"))
        stop = {"tool_use": "tool_use", "max_tokens": "max_tokens", "refusal": "refusal"}.get(stop_reason, "end")
        detail = None
        if stop == "refusal":
            details = data.get("stop_details") if isinstance(data.get("stop_details"), dict) else {}
            detail = details.get("explanation") or details.get("category")
        return ModelReply(text, calls, input_tokens=tokens_in if usage else None,
                          output_tokens=int(usage.get("output_tokens") or 0) if usage else None,
                          stop=stop, raw=blocks, detail=detail)

    def _messages(self, request: dict) -> list:
        """The neutral history as Messages API turns; tool results of one turn share one user message."""
        out: list[dict] = []
        mine = [type(self).__name__, request["model"]]
        for message in request["messages"]:
            role = message["role"]
            if role == "user":
                out.append({"role": "user", "content": message["content"]})
            elif role == "assistant":
                if message.get("raw") and message.get("raw_from") == mine:
                    content = message["raw"]
                else:
                    content = [{"type": "text", "text": message["content"]}] if message.get("content") else []
                    content += [{"type": "tool_use", "id": c["id"], "name": c["name"],
                                 "input": c["arguments"] if isinstance(c["arguments"], dict) else {}}
                                for c in message.get("tool_calls") or []]
                out.append({"role": "assistant", "content": content or [{"type": "text", "text": "(no reply)"}]})
            else:  # a tool result
                block = {"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]}
                if message.get("is_error"):
                    block["is_error"] = True
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return out


class OpenAIProvider(_HttpProvider):
    """OpenAI-compatible chat completions with tool calling, over ``urllib``.

    With no arguments it talks to OpenAI: ``OPENAI_API_KEY``, and ``OPENAI_BASE_URL`` or
    ``https://api.openai.com/v1``. With ``base_url=`` it talks to anything that serves
    ``POST {base_url}/chat/completions`` (Ollama, vLLM, llama.cpp, a gateway). A base URL
    on ``localhost``/``127.0.0.1`` needs no key; any other host needs one, over https.

    Parameters:
        base_url: e.g. ``"http://localhost:8000/v1"``.
        key_env: the environment variable holding the key (default ``OPENAI_API_KEY``).
        timeout, retries, extra_body, extra_headers: as for :class:`AnthropicProvider`.

    Example::

        app.agent_provider("local", OpenAIProvider(base_url="http://localhost:8000/v1"))
        app.agent("helper", instructions="...", model="local/qwen3")
    """

    label = "OpenAI-compatible provider"
    base_env = "OPENAI_BASE_URL"
    default_base = "https://api.openai.com/v1"

    def __init__(self, *, base_url: str | None = None, key_env: str | None = None, **options):
        super().__init__(base_url=base_url, **options)
        #: Whether the key variable was named: a loopback server gets a key only then.
        self._key_named = key_env is not None
        self.key_env = (key_env or "OPENAI_API_KEY",)

    def _key(self) -> str | None:
        if not self._key_named and self.base_url is not None and self._is_local():
            return None  # OPENAI_API_KEY is OpenAI's; a model on this machine doesn't get it unless key_env= says so
        return super()._key()

    def complete(self, request: dict) -> ModelReply:
        key = self._key()
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        messages: list[dict] = []
        if request.get("system"):
            messages.append({"role": "system", "content": request["system"]})
        for message in request["messages"]:
            role = message["role"]
            if role == "user":
                messages.append({"role": "user", "content": message["content"]})
            elif role == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": message.get("content") or None}
                if message.get("tool_calls"):
                    entry["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": json.dumps(
                             c["arguments"] if isinstance(c["arguments"], dict) else {})}}
                        for c in message["tool_calls"]]
                elif entry["content"] is None:
                    entry["content"] = "(no reply)"
                messages.append(entry)
            else:
                messages.append({"role": "tool", "tool_call_id": message["tool_call_id"],
                                 "content": message["content"]})
        payload: dict[str, Any] = {"model": request["model"], "messages": messages}
        # OpenAI's own API names the cap max_completion_tokens; compatible servers know max_tokens.
        official = urllib.parse.urlsplit(self._base()).hostname == "api.openai.com"
        payload["max_completion_tokens" if official else "max_tokens"] = request["max_tokens"]
        if request.get("tools"):
            payload["tools"] = [{"type": "function", "function": {
                "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
                for t in request["tools"]]
        data = self._post("/chat/completions", headers, payload, timeout=request.get("timeout"))
        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        message = choice.get("message") if choice else None
        if not isinstance(message, dict):
            raise JongoError(f"{self.label}: the response has no choices[0].message", code="J433",
                             hint="the server must answer in the chat completions format")
        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            try:
                arguments = json.loads(function.get("arguments") or "{}")
            except (ValueError, RecursionError):
                arguments = None  # refused in the run as J436, so the model can send it again
            calls.append({"id": call.get("id"), "name": function.get("name") or "", "arguments": arguments})
        finish = choice.get("finish_reason")
        stop = "max_tokens" if finish == "length" else "refusal" if finish == "content_filter" else None
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        text = message.get("content") if isinstance(message.get("content"), str) else ""
        return ModelReply(text, calls,
                          input_tokens=usage.get("prompt_tokens") if usage else None,
                          output_tokens=usage.get("completion_tokens") if usage else None,
                          stop=stop, detail=message.get("refusal") if isinstance(message.get("refusal"), str) else None)


class _CallableProvider:
    """A provider given as a plain function ``complete(request) -> reply``."""

    def __init__(self, fn):
        self.complete = fn


def _openrouter() -> OpenAIProvider:
    provider = OpenAIProvider(base_url="https://openrouter.ai/api/v1", key_env="OPENROUTER_API_KEY")
    provider.label = "OpenRouter"
    return provider


def _ollama() -> OpenAIProvider:
    host = (os.environ.get("OLLAMA_HOST") or "http://localhost:11434").strip().rstrip("/")
    if "://" not in host:
        host = "http://" + host
    provider = OpenAIProvider(base_url=host + "/v1", key_env="OLLAMA_API_KEY")
    provider.label = "Ollama"
    return provider


#: The providers every app has, by model-string prefix.
_BUILTIN = {"anthropic": AnthropicProvider, "openai": OpenAIProvider, "ollama": _ollama, "openrouter": _openrouter}
#: Bare model ids that pick a provider without a prefix.
_BARE = (("claude-", "anthropic"), ("gpt-", "openai"))


def _as_provider(value, what: str):
    if hasattr(value, "complete") and callable(value.complete):
        return value
    if callable(value) and not isinstance(value, type):
        return _CallableProvider(value)
    raise JongoError(f"{what} must be a provider: an object with complete(request), or a function "
                     f"taking the request; got {type(value).__name__}", code="J430",
                     hint="see jongo.agents.ModelReply for what complete() returns; jongo.testing.FakeModel is "
                          "a provider for tests")


def resolve_model(app, model) -> tuple[Any, str, str]:
    """``(provider, model id, label)`` for an agent's ``model=``.

    A string picks the provider by prefix (``anthropic/``, ``openai/``, ``ollama/``, or a
    name registered with ``app.agent_provider()``); a bare ``claude-*`` or ``gpt-*`` id
    works too. ``None`` reads ``JONGO_AGENT_MODEL``. A provider object is used as it is.

    Raises:
        JongoError: ``J431`` when there is no model, or no provider answers to its prefix.
    """
    if model is not None and not isinstance(model, str):
        return _as_provider(model, "model="), type(model).__name__, type(model).__name__
    name = model if model is not None else (os.environ.get("JONGO_AGENT_MODEL") or "").strip()
    if not name:
        raise JongoError("this agent has no model: model= was not given and JONGO_AGENT_MODEL is not set",
                         code="J431", hint='pass model="claude-opus-5-5" (or another model id) to app.agent(), '
                                           "or set JONGO_AGENT_MODEL in the environment")
    registered = getattr(app, "agent_providers", {})
    prefix, slash, rest = name.partition("/")
    if slash and rest:
        if prefix in registered:
            return registered[prefix], rest, name
        if prefix in _BUILTIN:
            return _builtin(app, prefix), rest, name
    else:
        for start, provider in _BARE:
            if name.startswith(start):
                return (registered.get(provider) or _builtin(app, provider)), name, name
    known = sorted({*registered, *_BUILTIN})
    close = difflib.get_close_matches(prefix, known, n=1) if slash else []
    raise JongoError(f"no model provider for {name!r}", code="J431",
                     hint=(f"did you mean {close[0]}/{rest}? " if close else "")
                          + f"write the model as provider/model-id with one of: {', '.join(known)}; a bare "
                            "claude-* or gpt-* id also works; app.agent_provider(name, provider) adds one")


def _builtin(app, name: str):
    cache = app.__dict__.setdefault("_agent_builtin_providers", {})
    if name not in cache:
        cache[name] = _BUILTIN[name]()
    return cache[name]


# ------------------------------------------------------------------- budget and context --


#: Workers waiting for budget room wait here; any call that settles wakes them.
_BUDGET_CV = threading.Condition()


class _Budget:
    """What one run tree may spend, shared by every thread under it: tokens, dollars, seconds, tool calls.

    Tokens are reserved before a model call (its ``max_tokens``) and settled after, so workers
    running at once can't all spend the same remainder.
    """

    def __init__(self, tokens: int | None = None, *, cost: float | None = None, seconds: float | None = None,
                 tool_calls: int | None = None):
        self.limit = tokens
        self.spent = 0
        self.reserved = 0
        self.cost_limit = cost
        self.cost = 0.0
        self.cost_reserved = 0.0
        self.deadline = time.perf_counter() + seconds if seconds is not None else None
        self.tool_limit = tool_calls
        self.tools = 0
        self.lock = threading.Lock()


class _Tally:
    """What one run (and everything under it) used."""

    def __init__(self):
        self.lock = threading.Lock()
        self.runs = self.steps = self.tool_calls = self.input_tokens = self.output_tokens = 0
        self.cost = 0.0
        self.priced = False   # cost_usd is reported once the app has prices

    def usage(self) -> dict:
        return {"runs": self.runs, "steps": self.steps, "tool_calls": self.tool_calls,
                "input_tokens": self.input_tokens, "output_tokens": self.output_tokens,
                "tree_tokens": self.input_tokens + self.output_tokens,
                **({"cost_usd": round(self.cost, 6)} if self.priced else {})}


class _Context:
    """Where a run is: who it acts as, the budgets above it, how deep it is, who is counting.

    ``ceiling`` is the most the caller holds (None: every scope, for a run the app's own code
    starts); every agent's tools run with the agent's scopes cut down to it, so a run started
    by an MCP client never does more than that client may.
    """

    def __init__(self, app, request, *, budgets=(), tallies=(), depth=0, on_step=None, cancel=None,
                 ceiling=None, surface: str = "http", approvers=()):
        #: The callers above this run whose approval rules also apply to its tool calls.
        self.approvers = approvers
        self.app = app
        self.request = request
        self.budgets = budgets
        self.tallies = tallies
        self.depth = depth
        self.on_step = on_step
        self.cancel = cancel
        self.ceiling = ceiling
        self.surface = surface

    def enter(self, token_budget=None, *, deeper: bool = True, cancel=None, cost=None, seconds=None,
              tool_calls=None) -> "_Context":
        budgets = self.budgets
        tally = _Tally()
        tally.priced = bool(getattr(self.app, "agent_prices", None))
        if any(v is not None for v in (token_budget, cost, seconds, tool_calls)):
            budgets = budgets + (_Budget(token_budget, cost=cost, seconds=seconds, tool_calls=tool_calls),)
        return _Context(self.app, self.request, budgets=budgets, tallies=self.tallies + (tally,),
                        depth=self.depth + (1 if deeper else 0), on_step=self.on_step,
                        cancel=cancel if cancel is not None else self.cancel, ceiling=self.ceiling,
                        surface=self.surface, approvers=self.approvers)

    def under(self, caller) -> "_Context":
        """This context with ``caller``'s approval rule added: what a nested agent or swarm runs under."""
        if getattr(caller, "needs_approval", None) is None:
            return self
        copy = _Context(self.app, self.request, budgets=self.budgets, tallies=self.tallies, depth=self.depth,
                        on_step=self.on_step, cancel=self.cancel, ceiling=self.ceiling, surface=self.surface,
                        approvers=self.approvers + (caller,))
        return copy

    def add_bounds(self, agent) -> None:
        """A handoff target's own bounds join the run's (the tightest of each applies from here on)."""
        if any(v is not None for v in (agent.token_budget, agent.cost_budget, agent.time_budget)):
            self.budgets = self.budgets + (_Budget(agent.token_budget, cost=agent.cost_budget,
                                                   seconds=agent.time_budget),)

    def reserve_cost(self, amount: float) -> None:
        for budget in self.budgets:
            with budget.lock:
                budget.cost_reserved += amount

    def cost_left(self) -> float | None:
        left = [b.cost_limit - b.cost - b.cost_reserved for b in self.budgets if b.cost_limit is not None]
        return min(left) if left else None

    @property
    def tally(self) -> _Tally:
        return self.tallies[-1]

    def count(self, field: str, amount=1) -> None:
        for tally in self.tallies:
            with tally.lock:
                setattr(tally, field, getattr(tally, field) + amount)

    def claim(self, estimate: int, max_out: int, in_price: float, out_price: float):
        """Reserve a model call: ``(max_tokens, tokens reserved, dollars reserved)``, or ``(None, limit, 0)``.

        When the room left is taken by calls still in flight, wait for them to settle rather than
        give up: the run ends only when nothing is in flight and the call still doesn't fit.
        """
        with _BUDGET_CV:
            while True:
                left, money, granted, limited = self.available(), self.cost_left(), max_out, None
                if left is not None:
                    if left - estimate < 1:
                        limited = "tokens"
                    else:
                        granted = min(granted, left - estimate)
                if limited is None and money is not None and out_price > 0:
                    affordable = int((money - estimate * in_price / 1e6) * 1e6 / out_price)
                    if affordable < 1:
                        limited = "cost"
                    else:
                        granted = min(granted, affordable)
                if limited is None:
                    tokens = estimate + granted if left is not None else 0
                    dollars = (estimate * in_price + granted * out_price) / 1e6
                    self.reserve(tokens)
                    self.reserve_cost(dollars)
                    return granted, tokens, dollars
                pending = any(b.reserved > 0 or b.cost_reserved > 1e-12 for b in self.budgets)
                seconds = self.seconds_left()
                if not pending or self.cancelled() or (seconds is not None and seconds <= 0):
                    return None, limited, 0.0
                _BUDGET_CV.wait(0.25 if seconds is None else max(0.001, min(0.25, seconds)))

    def reserve(self, tokens: int) -> None:
        for budget in self.budgets:
            with budget.lock:
                budget.reserved += tokens

    def spend(self, tokens_in: int, tokens_out: int, cost: float = 0.0, *, reserved: int = 0,
              cost_reserved: float = 0.0) -> None:
        with _BUDGET_CV:  # settled as one step, so a claim never sees the release without the spend
            for budget in self.budgets:
                with budget.lock:
                    budget.reserved -= reserved
                    budget.cost_reserved -= cost_reserved
                    budget.spent += tokens_in + tokens_out
                    budget.cost += cost
            if reserved or cost_reserved:
                _BUDGET_CV.notify_all()  # a worker waiting for room can look again
        self.count("input_tokens", tokens_in)
        self.count("output_tokens", tokens_out)
        if cost:
            self.count("cost", cost)

    def remaining(self) -> int | None:
        """Tokens not yet spent under the tightest budget (None: no token budget)."""
        left = [b.limit - b.spent for b in self.budgets if b.limit is not None]
        return min(left) if left else None

    def available(self) -> int | None:
        """Tokens neither spent nor reserved by a call in flight: what the next call may ask for."""
        left = [b.limit - b.spent - b.reserved for b in self.budgets if b.limit is not None]
        return min(left) if left else None

    def seconds_left(self) -> float | None:
        now = time.perf_counter()
        left = [b.deadline - now for b in self.budgets if b.deadline is not None]
        return min(left) if left else None

    def exhausted(self) -> str | None:
        """Which bound is used up (``"tokens"``, ``"cost"``, ``"time"``), or None."""
        left = self.remaining()
        if left is not None and left <= 0:
            return "tokens"
        if any(b.cost_limit is not None and b.cost >= b.cost_limit for b in self.budgets):
            return "cost"
        seconds = self.seconds_left()
        if seconds is not None and seconds <= 0:
            return "time"
        return None

    def needs_prices(self) -> bool:
        return any(b.cost_limit is not None for b in self.budgets)

    def take_tool_call(self) -> bool:
        """Count one tool call against every tool-call cap above; False (nothing counted) if one is full."""
        capped = [b for b in self.budgets if b.tool_limit is not None]
        for budget in capped:
            budget.lock.acquire()
        try:
            if any(b.tools >= b.tool_limit for b in capped):
                return False
            for budget in capped:
                budget.tools += 1
            return True
        finally:
            for budget in capped:
                budget.lock.release()

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def principal_for(self, agent):
        """The principal ``agent``'s tool calls run as: its scopes, cut down to the caller's."""
        from .tools import Principal

        scopes = set(agent.scopes)
        if self.ceiling is not None:
            scopes = set(self.ceiling) if "*" in scopes else {
                s for s in scopes if "*" in self.ceiling or s in self.ceiling}
        return Principal(f"agent:{agent.name}", scopes, user=getattr(self.request, "user", None), kind="agent")

    def emit(self, step: dict) -> None:
        if self.on_step is None:
            return
        try:
            self.on_step(dict(step))
        except Exception as exc:  # a progress callback must not end the run it is watching
            _log().warning("on_step raised %s; the run continues", type(exc).__name__)


def _ceiling(principal) -> frozenset | None:
    """The scopes a caller holds, as a ceiling for the agents it starts (None: no ceiling)."""
    if principal is None:
        return None
    scopes = frozenset(getattr(principal, "scopes", ()) or ())
    return None if "*" in scopes else scopes


def _stand_in_request(app, user):
    """A request for a run nobody's browser started: this machine, acting as ``user``."""
    from .tools import local_request

    request = local_request(app, "POST", "/_jongo/agent")
    request.user = user
    return request


def _root_context(app, user, request, on_step, what: str, *, principal=None, surface: str | None = None) -> _Context:
    if user is not None and request is not None:
        raise JongoError(f"{what}: pass user= or request=, not both", code="J430",
                         hint="request= runs as request.user; user= runs as that user with no browser request")
    if on_step is not None and not callable(on_step):
        raise JongoError(f"{what}: on_step= must be a function taking one step dict", code="J430",
                         hint="e.g. on_step=lambda step: broadcast('job:7', step)")
    if request is None:
        from .tools import resolve_user

        request = _stand_in_request(app, resolve_user(user))
    return _Context(app, request, on_step=on_step, ceiling=_ceiling(principal), surface=surface or "http")


def _error(code: str, message: str, hint: str | None = None) -> dict:
    return {"code": code, "message": message, "hint": hint if hint is not None else hint_for(code)}


def _exception_error(app, exc: BaseException, fallback: str) -> dict:
    """An exception as ``{code, message, hint}``, saying no more than a browser would be told."""
    from .monitor import redact

    if isinstance(exc, JongoError):
        code, hint = classify(exc)
        return _error(code if code != "J000" else fallback, redact(getattr(exc, "message", None) or str(exc), 2000),
                      hint)
    try:
        app.monitor.record_error(exc, rid=None, method="AGENT", path="/_jongo/agent", root=app.root)
    except Exception:
        pass
    detail = app._status_open()
    return _error(fallback, redact(f"{type(exc).__name__}: {exc}", 2000) if detail else "Server error")


# ------------------------------------------------------------------------- declarations --


def _check_name(kind: str, name) -> str:
    if not isinstance(name, str) or not _NAME.match(name):
        raise JongoError(f"{kind} name {name!r} isn't usable as a tool name", code="J430",
                         hint="use letters, digits and underscores, starting with a letter, at most 40 characters")
    return name


def _positive(what: str, value, *, optional: bool = False):
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise JongoError(f"{what} must be a whole number of at least 1, got {value!r}", code="J430",
                         hint=f"e.g. {what.split('=')[0].split()[-1]}=8")
    return value


def _seconds(what: str, value, *, money: bool = False):
    """A positive number (seconds, or dollars with ``money``), or None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0 or value != value \
            or value == float("inf"):
        raise JongoError(f"{what} must be a number above 0, got {value!r}", code="J430",
                         hint=f"e.g. {what.split('=')[0].split()[-1]}={'0.50' if money else '60'}")
    return float(value)


def _resolve_tool(app, owner: str, tool):
    """A ``tools=`` entry as a Tool (``@app.tool``), a ``@server`` function, an Agent or a Swarm.

    Anything else is ``J430``. A name is looked up among the app's tools, then its agents and
    swarms, then the ``@server`` functions.
    """
    from .rpc import SERVER_FUNCTIONS, ServerFunction
    from .tools import Tool

    def own(found):
        if isinstance(found, ServerFunction) and found.tool is not None and found.tool.app is app:
            found = found.tool
        if isinstance(found, Tool):
            if found.app is not app:
                raise JongoError(f"agent {owner!r}: tool {found.name!r} belongs to another app", code="J430",
                                 hint="declare both on the same Jongo app")
            if "agent" not in found.surfaces:
                raise JongoError(f"agent {owner!r}: tool {found.name!r} isn't offered to agents "
                                 f"(surfaces={list(found.surfaces)})", code="J430",
                                 hint='add "agent" to its surfaces=, or leave surfaces= out')
        return found

    if isinstance(tool, (ServerFunction, Tool)):
        return own(tool)
    if isinstance(tool, (Agent, Swarm)):
        if tool.app is not app:
            raise JongoError(f"agent {owner!r}: {tool.kind} {tool.name!r} belongs to another app", code="J430",
                             hint="declare both on the same Jongo app")
        return tool
    marked = getattr(tool, "tool", None)
    if callable(tool) and isinstance(marked, Tool) and marked.fn is getattr(tool, "fn", tool):
        return own(marked)
    by_name: dict[str, Any] = {}
    for fn in SERVER_FUNCTIONS.values():
        by_name.setdefault(fn.fn.__name__, fn)
        by_name.setdefault(fn.id, fn)
    by_name.update({**getattr(app, "swarms", {}), **getattr(app, "agents", {})})
    by_name.update(getattr(app, "tools", {}))
    if isinstance(tool, str):
        if tool in by_name:
            return own(by_name[tool])
        close = difflib.get_close_matches(tool, list(by_name), n=1)
        raise JongoError(f"agent {owner!r}: no tool, @server function or agent named {tool!r}", code="J430",
                         hint=(f"did you mean {close[0]!r}? " if close else "")
                              + "a tool is an @app.tool or @server function (decorate it, and define it before "
                                "the agent) or an agent declared with app.agent()")
    name = getattr(tool, "__name__", None)
    registered = name is not None and isinstance(by_name.get(name), (ServerFunction, Tool))
    raise JongoError(
        f"agent {owner!r}: tools= takes @app.tool and @server functions and agents; got "
        + (f"the plain function {name}()" if callable(tool) and name else type(tool).__name__), code="J430",
        hint=(f"did you mean the {'@server' if isinstance(by_name.get(name), ServerFunction) else '@app.tool'} "
              f"function {name}? Pass the decorated function itself"
              if registered and callable(tool)
              else "decorate it with @app.tool or @server: an agent's tool call goes through the same checks as "
                   "any other caller's"))


_APPROVAL = ("destructive", "all")


class _ToolCaller:
    """What an agent and a bring-your-own-client caller share: approval and the one tool pipeline."""

    def _needs_approval(self, tool_name: str, target) -> bool:
        rule = self.needs_approval
        if rule is None:
            return False
        if rule == "all":
            return True
        if rule == "destructive":
            return bool(getattr(target, "is_destructive", True))
        return tool_name in rule

    def _run_app_tool(self, name: str, tool, arguments: dict, context: _Context) -> tuple[str, str | None]:
        from .mcp import _wrap_untrusted
        from .tools import ToolContext, run_tool

        principal = context.principal_for(self)
        detail = self.app._status_open()
        if any(o._needs_approval(name, tool) for o in (self, *getattr(context, "approvers", ()))):
            checked = run_tool(self.app, tool, arguments, request=context.request, principal=principal,
                               surface="agent", dry_run=True, detail=detail)
            if not checked.ok:
                return _error_text(checked.error, name, checked.untrusted), checked.error.get("code")
            refused = self._approval(name, tool, checked.value, context)
            if refused:
                return refused, "J476"
        ctx = ToolContext(surface="agent", request=context.request, principal=principal)
        ctx.transport = context.surface
        seconds = context.seconds_left()
        outcome = run_tool(self.app, tool, arguments, request=context.request, principal=principal, surface="agent",
                           ctx=ctx, detail=detail, timeout_cap=max(0.001, seconds) if seconds is not None else None)
        if not outcome.ok:
            return _error_text(outcome.error, name, outcome.untrusted), outcome.error.get("code") or "J407"
        value = outcome.value
        text = _clip(value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False))
        return (_wrap_untrusted(name, text) if outcome.untrusted else text), None

    def _approval(self, name: str, target, arguments, context: _Context) -> str | None:
        """None when the call may go ahead; otherwise the text the model gets (``J476``).

        The rule of this caller applies, and so does the rule of every caller above it (an agent
        that used this one as a tool, a client that started it): a tool that needs approval
        up there needs it down here too.
        """
        call = {"agent": self.name, "tool": name, "arguments": arguments,
                "destructive": bool(getattr(target, "is_destructive", True)),
                "user": getattr(context.request, "user", None)}
        for owner in (self, *reversed(getattr(context, "approvers", ()))):
            if not owner._needs_approval(name, target):
                continue
            try:
                verdict = owner.approve(call)
            except Exception as exc:  # noqa: BLE001 - a broken hook refuses, it never lets a call through
                _log().warning("approve= of %s raised %s; the call is refused", owner.name, type(exc).__name__)
                verdict = False
            if verdict is not True:
                reason = verdict if isinstance(verdict, str) and verdict.strip() else "it was not approved"
                return f"[J476] {name} was not run: {reason[:500]}. Don't try it again in this run."
        return None


class Agent(_ToolCaller):
    """A model, its instructions and the tools it may call. Declare one with ``app.agent()``.

    Attributes: ``name``, ``instructions``, ``description``, ``model``, ``tools`` (the
    resolved tools, ``@server`` functions, agents and swarms), ``handoffs``, ``scopes``,
    ``read_only``, ``max_steps``, ``max_tool_calls``, ``token_budget``, ``cost_budget``,
    ``time_budget``, ``rate_limit``, ``max_output_tokens``, ``output``.
    """

    kind = "agent"

    def __init__(self, app, name: str, *, instructions: str, tools=(), model=None, handoffs=(),
                 max_steps: int = 8, token_budget: int | None = None, description: str = "", output=None,
                 max_output_tokens: int = 16000, scopes=None, read_only: bool = False, approve=None,
                 needs_approval=None, max_tool_calls: int = 32, cost_budget: float | None = None,
                 time_budget: float | None = None, rate_limit=None):
        self.app = app
        self.name = _check_name("agent", name)
        if name in app.agents or name in app.swarms:
            raise JongoError(f"an agent or swarm named {name!r} is already declared on this app", code="J430",
                             hint="give each agent and swarm its own name")
        if not isinstance(instructions, str) or not instructions.strip():
            raise JongoError(f"agent {name!r}: instructions= must be a non-empty string", code="J430",
                             hint="say what the agent is for and when it should use each tool")
        self.instructions = instructions
        self.description = str(description or "")
        if model is not None and not isinstance(model, str):
            _as_provider(model, f"agent {name!r}: model=")
        self.model = model
        self.max_steps = _positive(f"agent {name!r}: max_steps", max_steps)
        self.max_tool_calls = _positive(f"agent {name!r}: max_tool_calls", max_tool_calls)
        self.token_budget = _positive(f"agent {name!r}: token_budget", token_budget, optional=True)
        self.cost_budget = _seconds(f"agent {name!r}: cost_budget", cost_budget, money=True)
        self.time_budget = _seconds(f"agent {name!r}: time_budget", time_budget)
        self.max_output_tokens = _positive(f"agent {name!r}: max_output_tokens", max_output_tokens)
        from .ratelimit import parse as _parse_rate

        try:
            self.rate_limit = _parse_rate(rate_limit)
        except JongoError as exc:
            raise JongoError(f"agent {name!r}: rate_limit= {exc}", code="J430", hint=exc.hint) from None
        self.output = output
        self._output_schema = None
        if output is not None:
            from .rpc import _uncheckable
            from .schema import json_schema

            problem = _uncheckable(output, deferred_ok=False)
            if problem is not None:
                raise JongoError(f"agent {name!r}: output= is a type Jongo can't check ({problem})", code="J430",
                                 hint="use a type a @server parameter may have: dict, list[str], a dataclass, "
                                      "a TypedDict, a Literal...")
            self._output_schema = json_schema(output)
        if isinstance(tools, (str, bytes)) or isinstance(handoffs, (str, bytes)):
            raise JongoError(f"agent {name!r}: tools= and handoffs= take lists", code="J430",
                             hint="e.g. tools=[find_order], handoffs=[billing]")
        self.tools = [_resolve_tool(app, name, tool) for tool in tools]
        self.read_only = bool(read_only)
        if approve is not None and not callable(approve):
            raise JongoError(f"agent {name!r}: approve= must be a function taking the call and returning True "
                             "to let it run", code="J430", hint="e.g. approve=lambda call: call['tool'] != 'delete_all'")
        if needs_approval is None and approve is not None:
            needs_approval = "destructive"
        if needs_approval is not None:
            if isinstance(needs_approval, str) and needs_approval not in _APPROVAL:
                raise JongoError(f'agent {name!r}: needs_approval= is "destructive", "all" or a list of tool names, '
                                 f"not {needs_approval!r}", code="J430", hint='e.g. needs_approval=["refund_order"]')
            if not isinstance(needs_approval, str):
                needs_approval = frozenset(needs_approval)
            if approve is None:
                raise JongoError(f"agent {name!r}: needs_approval= is set but approve= isn't, so no call that needs "
                                 "approval could ever run", code="J430",
                                 hint="pass approve=fn: it gets the call and returns True to let it run")
        self.approve = approve
        self.needs_approval = needs_approval
        self.handoffs: list = []
        for target in handoffs:
            if isinstance(target, Agent):
                if target.app is not app:
                    raise JongoError(f"agent {name!r}: handoff target {target.name!r} belongs to another app",
                                     code="J430", hint="declare both on the same Jongo app")
                self.handoffs.append(target.name)
            elif isinstance(target, str):
                self.handoffs.append(target)  # may be declared further down: checked by check_declarations()
            else:
                raise JongoError(f"agent {name!r}: handoffs= takes agents or their names; got "
                                 f"{type(target).__name__}", code="J430",
                                 hint="e.g. handoffs=[billing] or handoffs=['billing']")
        toolset = self._toolset()  # two tools with one name are refused now, not on the first run
        if self.read_only:
            writes = [n for n, (kind, target, _) in toolset.items()
                      if kind in ("tool", "agent", "swarm", "handoff") and not getattr(target, "read_only", False)]
            if writes:
                raise JongoError(f"agent {name!r} is read_only, but {', '.join(sorted(writes))} can change data",
                                 code="J430", hint="give it only tools marked @app.tool(read_only=True) (and "
                                                   "read-only agents), or drop read_only=True")
        if isinstance(needs_approval, frozenset):
            unknown = sorted(needs_approval - set(toolset))
            if unknown:
                raise JongoError(f"agent {name!r}: needs_approval= names {', '.join(unknown)}, which it has no tool "
                                 "called", code="J430", hint=f"its tools are {', '.join(toolset) or 'none'}")
        if scopes is None:
            derived: set = set()
            for kind, target, _ in toolset.values():
                if kind == "tool":
                    derived.update(target.scopes)
            scopes = sorted(derived)
        elif isinstance(scopes, str):
            scopes = [scopes]
        if not all(isinstance(s, str) and s.strip() for s in scopes):
            raise JongoError(f"agent {name!r}: scopes= takes a list of scope names", code="J430",
                             hint='e.g. scopes=["notes:read"]')
        #: The scopes its tool calls hold (cut down to the caller's when a client starts the run).
        self.scopes = tuple(scopes)
        #: What a client must hold to call this agent as an MCP tool (none: the ceiling does the bounding).
        self.caller_scopes: tuple = ()
        app.agents[name] = self

    def __repr__(self):
        return f"<agent {self.name}>"

    # -- the tools a model is offered ------------------------------------------------------

    def _toolset(self, *, strict: bool = False) -> dict:
        """``{tool name: (kind, target, spec)}``. ``strict`` refuses an undeclared handoff (``J430``).

        ``kind`` is ``"tool"`` (a :class:`jongo.tools.Tool`: an ``@app.tool``, or a ``@server``
        function wrapped as one), ``"agent"``, ``"swarm"`` or ``"handoff"``.
        """
        from .mcp import tool_names
        from .rpc import ServerFunction
        from .tools import Tool, implicit_tool

        out: dict[str, tuple] = {}

        def add(tool_name, kind, target, spec):
            if tool_name in out:
                raise JongoError(f"agent {self.name!r}: two tools are named {tool_name!r}", code="J430",
                                 hint="a tool is named after its function or agent; rename one of them")
            out[tool_name] = (kind, target, spec)

        functions = [t for t in self.tools if isinstance(t, ServerFunction)]
        for tool_name, fn in tool_names(functions).items():
            tool = implicit_tool(self.app, fn, tool_name)
            add(tool_name, "tool", tool, _spec(tool))
        for tool in self.tools:
            if isinstance(tool, Tool):
                add(tool.name, "tool", tool, _spec(tool))
            elif not isinstance(tool, ServerFunction):
                add(tool.name, tool.kind, tool, tool._tool_spec())
        for target_name in self.handoffs:
            target = self.app.agents.get(target_name)
            if target is None:
                if strict:
                    close = difflib.get_close_matches(target_name, list(self.app.agents), n=1)
                    raise JongoError(
                        f"agent {self.name!r} hands off to {target_name!r}, which is not declared", code="J430",
                        hint=(f"did you mean {close[0]!r}? " if close else "")
                             + f"declare it with app.agent({target_name!r}, ...), or remove it from handoffs=")
                continue
            add(f"transfer_to_{target_name}", "handoff", target, {
                "name": f"transfer_to_{target_name}",
                "description": f"Hand this conversation over to the agent {target_name!r}"
                               + (f": {target.description}" if target.description else "")
                               + ". It takes over from here; you will not get the conversation back "
                                 "unless it hands it over.",
                "input_schema": {"type": "object", "properties": {}, "additionalProperties": False}})
        return out

    def _tool_spec(self) -> dict:
        """This agent as one tool: what a supervisor (or an MCP client) is offered."""
        return {"name": self.name,
                "description": self.description or f"Give a task to the agent {self.name!r} and get its answer.",
                "input_schema": {"type": "object", "additionalProperties": False, "required": ["input"],
                                 "properties": {"input": {"type": "string", "description":
                                                          "The task, with everything needed to do it: the "
                                                          "agent sees nothing else of this conversation."}}}}

    def as_tool(self) -> "AgentTool":
        """This agent as one tool, for ``app.mcp(tools=[agent])`` and :func:`tool_schemas`."""
        return AgentTool(self)

    def _system(self) -> str:
        if self._output_schema is None:
            return self.instructions
        return (self.instructions + "\n\nYour final answer must be only JSON matching this JSON Schema, "
                "with no text around it:\n" + json.dumps(self._output_schema))

    # -- running ---------------------------------------------------------------------------

    def run(self, input: str, *, user=None, request=None, session: list | None = None, on_step=None) -> RunResult:
        """Run the agent on ``input`` until it answers or reaches a limit. Synchronous.

        Parameters:
            input: the user's message.
            user: who the run acts as (a user, or a username). Tools marked
                ``login_required``/``admin_required`` are checked against this user; the
                default is anonymous.
            request: the current request, instead of ``user``: the run acts as
                ``request.user``, and tools that take ``request`` receive it.
            session: a list to keep the conversation in. Pass the same list again to
                continue it; it holds plain JSON-able dicts. Keep it on the server: what is in
                it is replayed to the model as the conversation so far.
            on_step: called with each step dict as it finishes (from the run's thread).

        Returns:
            A :class:`RunResult`: ``output`` (text, or data when the agent has
            ``output=``), ``status``, ``agent``, ``path``, ``steps`` (``model``, ``tool``
            and ``handoff`` steps, each with ``ms``), ``usage`` (``steps``, ``tool_calls``,
            ``input_tokens``, ``output_tokens`` for this run's own model calls, and
            ``tree_tokens`` and ``cost_usd`` for everything under it) and ``ms``. ``status``
            is ``completed``, ``step_limit``, ``budget_exhausted`` or ``failed`` (then
            ``error`` holds ``code``, ``message`` and ``hint``); a run that stopped at a
            bound says which in ``limit``.

        Raises:
            JongoError: ``J431``/``J432`` when the agent (or one it can hand off to) has no
                usable model or key, ``J430`` for a wrong argument or an undeclared
                handoff, and the rate limit's own error when ``rate_limit=`` is reached.
                What a model or provider does during the run never raises; it is reported
                in the result.

        Example::

            result = support.run("Where is order 12?", request=request)
            result.output      # "Order 12 shipped on Tuesday."
            result.status      # "completed"
        """
        return self._start(input, user=user, request=request, session=session, on_step=on_step)

    def _start(self, input, *, user=None, request=None, session=None, on_step=None, principal=None,
               surface=None) -> RunResult:
        context = _root_context(self.app, user, request, on_step, f"{self.name}.run()", principal=principal,
                                surface=surface)
        if session is not None:
            _check_session(self.name, session)
        self._preflight(context)
        return self._run(input, context, session=session)

    def _preflight(self, context: _Context) -> None:
        """Before anything is spent: every reachable agent can run, and the caller is within the rate limit."""
        for agent in self._reachable():
            agent._toolset(strict=True)
            if self.read_only and not agent.read_only:
                raise JongoError(f"agent {self.name!r} is read_only, but it can hand off to {agent.name!r}, which "
                                 "isn't", code="J430", hint="hand off only to read-only agents, or drop read_only=True")
            provider, model_id, label = resolve_model(self.app, agent.model)
            check = getattr(provider, "check", None)
            if callable(check):
                check()
            if self.cost_budget is not None or context.needs_prices():
                _price(self.app, label, model_id)

    def _check_rate(self, context: _Context) -> None:
        """Count one run of this agent against its ``rate_limit=``, however the run was started."""
        if self.rate_limit is not None:
            from .ratelimit import check as _check_rate

            _check_rate(context.request, self.rate_limit, f"agent {self.name}")

    def _reachable(self) -> list["Agent"]:
        """This agent and every agent a chain of handoffs can reach."""
        seen: dict[str, Agent] = {}
        queue = [self]
        while queue:
            agent = queue.pop()
            if agent.name in seen:
                continue
            seen[agent.name] = agent
            queue.extend(a for a in (self.app.agents.get(n) for n in agent.handoffs) if a is not None)
        return list(seen.values())

    def _run(self, input, parent: _Context, *, session: list | None = None) -> RunResult:
        started = time.perf_counter()
        self._check_rate(parent)  # every run counts: direct, nested, a swarm worker, a follow-up
        context = parent.enter(self.token_budget, cost=self.cost_budget, seconds=self.time_budget)
        context.count("runs")
        text = input if isinstance(input, str) else json.dumps(input, default=str)
        messages = session if session is not None else []
        messages.append({"role": "user", "content": text})
        active, path, steps = self, [self.name], []
        visited = [self]  # every agent the conversation has been with: the tightest tool-call cap applies
        last_in, seen = None, 0
        own = {"steps": 0, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0}
        status, output, error, limit = None, "", None, None

        def record(step: dict) -> None:
            steps.append(step)
            context.emit(step)

        while status is None:
            if context.cancelled():
                status, error = "failed", _error("J435", "stopped because another worker of the swarm failed")
                break
            limit = context.exhausted()
            if limit:
                status = "budget_exhausted"
                break
            if own["steps"] >= self.max_steps:
                status, limit = "step_limit", "steps"
                break
            reserved, cost_reserved = 0, 0.0
            try:
                toolset = active._toolset(strict=True)
                provider, model_id, label = resolve_model(self.app, active.model)
                if context.needs_prices():
                    _price(self.app, label, model_id)  # a cost budget with no price would bound nothing
                request = {"model": model_id, "system": active._system(), "messages": messages,
                           "tools": [spec for _, _, spec in toolset.values()], "agent": active.name,
                           "max_tokens": active.max_output_tokens}
                # Reserve what the call can cost before it is made: its input (estimated) and its output
                # cap, in tokens and dollars, so neither one huge prompt nor workers at once can overshoot.
                # The input is the last call's (as the provider counted it) plus what was added since,
                # estimated at four characters a token; a run's first call is estimated from its text.
                estimate = (_estimate_text(messages) + len(request["system"] or "") // 4) if last_in is None \
                    else last_in + _estimate_text(messages[seen:])
                in_price, out_price = _cost_rates(self.app, label, model_id)
                granted, reserved, cost_reserved = context.claim(estimate, request["max_tokens"], in_price, out_price)
                if granted is None:
                    limit, status = reserved, "budget_exhausted"
                    reserved, cost_reserved = 0, 0.0
                    break
                request["max_tokens"] = granted
                seconds = context.seconds_left()
                if seconds is not None:
                    request["timeout"] = max(0.001, seconds)
                began = time.perf_counter()
                reply = _as_reply(provider.complete(request))
            except Exception as exc:
                context.spend(0, 0, reserved=reserved, cost_reserved=locals().get("cost_reserved", 0.0))
                status, error = "failed", _exception_error(self.app, exc, "J433")
                _audit_model(context, active, locals().get("label", "?"), 0, 0, 0.0, error["code"],
                             locals().get("began", started))
                break
            tokens_in = reply.input_tokens if isinstance(reply.input_tokens, int) else _estimate(request)
            last_in, seen = tokens_in, len(messages)
            tokens_out = reply.output_tokens if isinstance(reply.output_tokens, int) else _estimate(
                [reply.text, reply.tool_calls])
            cost = _cost(self.app, label, model_id, tokens_in, tokens_out)
            context.spend(tokens_in, tokens_out, cost, reserved=reserved, cost_reserved=cost_reserved)
            context.count("steps")
            own["steps"] += 1
            own["input_tokens"] += tokens_in
            own["output_tokens"] += tokens_out
            _audit_model(context, active, label, tokens_in, tokens_out, cost, None, began,
                         tool_calls=len(reply.tool_calls), stop=reply.stop)
            record({"type": "model", "agent": active.name, "model": label, "input_tokens": tokens_in,
                    "output_tokens": tokens_out, "tool_calls": len(reply.tool_calls), "stop": reply.stop,
                    "ms": round((time.perf_counter() - began) * 1000, 1)})
            usable = reply.stop in ("end", "tool_use")
            message: dict[str, Any] = {"role": "assistant", "content": reply.text}
            if usable and reply.tool_calls:
                message["tool_calls"] = reply.tool_calls
            if usable and reply.raw is not None:  # replayed only to the provider and model it came from
                message["raw"], message["raw_from"] = reply.raw, [type(provider).__name__, model_id]
            messages.append(message)
            output = reply.text
            if reply.stop == "refusal":
                status = "failed"
                error = _error("J433", "the model declined to answer" + (f": {reply.detail}" if reply.detail else ""),
                               "rephrase the request, or use another model for it")
                break
            if reply.stop == "max_tokens":
                limit = context.exhausted()
                if limit:
                    status = "budget_exhausted"
                else:
                    status, error = "failed", _error(
                        "J434", f"the model's reply was cut off at max_output_tokens={request['max_tokens']}",
                        "raise max_output_tokens on the agent, or ask for a shorter answer")
                break
            if not reply.tool_calls:
                if active._output_schema is None:
                    status = "completed"
                    break
                try:
                    output = _parse_output(active, reply.text)
                    status = "completed"
                except JongoError as exc:  # tell the model what was wrong; max_steps bounds the retries
                    output = reply.text
                    messages.append({"role": "user", "content": f"[J436] {exc}\nReply again with only the JSON."})
                continue
            handoff = None
            for call in reply.tool_calls:
                began = time.perf_counter()
                context.count("tool_calls")
                own["tool_calls"] += 1
                entry = toolset.get(call["name"])
                if own["tool_calls"] > min(a.max_tool_calls for a in visited) or not context.take_tool_call():
                    result_text, code = (f"[J434] {call['name']!r} was not run: the run has made as many tool calls "
                                         "as it may. Answer with what you have."), "J434"
                elif entry is not None and entry[0] == "handoff" and isinstance(call["arguments"], dict):
                    refused = None if handoff is not None else active._handoff_refusal(call["name"], entry[1], context)
                    if refused:
                        result_text, code = refused
                    elif handoff is None:
                        handoff = entry[1]
                        result_text, code = f"Transferred to {handoff.name}.", None
                    else:
                        result_text, code = (f"[J436] the conversation is already being handed to {handoff.name}; "
                                             "one handoff per turn"), "J436"
                else:
                    result_text, code = active._call_tool(toolset, call, context)
                messages.append({"role": "tool", "tool_call_id": call["id"], "name": call["name"],
                                 "content": result_text, "is_error": code is not None})
                record({"type": "tool", "agent": active.name, "tool": call["name"], "ok": code is None,
                        **({"code": code} if code else {}),
                        "ms": round((time.perf_counter() - began) * 1000, 1)})
            if handoff is not None:
                record({"type": "handoff", "agent": active.name, "to": handoff.name, "ms": 0.0})
                _carry_over(messages, active.name, handoff.name)
                context = context.under(active)  # the approval rule of whoever handed off keeps applying
                active = handoff
                path.append(handoff.name)
                visited.append(handoff)
                context.add_bounds(handoff)

        result = RunResult(output=output, status=status, agent=active.name, path=path, steps=steps,
                           usage={**own, "tree_tokens": context.tally.input_tokens + context.tally.output_tokens,
                                  **({"cost_usd": round(context.tally.cost, 6)} if context.tally.priced else {})},
                           ms=round((time.perf_counter() - started) * 1000, 1))
        if status == "step_limit":
            result["error"] = _error("J434", f"agent {self.name!r} reached max_steps={self.max_steps} "
                                             "before it gave a final answer")
        elif status == "budget_exhausted":
            result["error"] = _error("J434", _LIMIT_TEXT.get(limit, _LIMIT_TEXT["tokens"]))
        elif error is not None:
            result["error"] = error
        if status in ("step_limit", "budget_exhausted"):
            result["limit"] = limit
        _log().debug("agent run", extra={"agent": self.name, "status": status, "steps": own["steps"],
                                         "tokens": result["usage"]["tree_tokens"]})
        return result

    def _call_tool(self, toolset: dict, call: dict, context: _Context) -> tuple[str, str | None]:
        """Run one tool call; returns ``(text for the model, error code or None)``. Never raises.

        A tool goes through :func:`jongo.tools.run_tool`, the pipeline every MCP and CLI call
        goes through: scopes, ``login_required``/``admin_required``, the rate limit, typed
        arguments, the time and output limits, redaction, the audit log. Its result is marked
        as untrusted data when the tool says it carries outside content.
        """
        entry = toolset.get(call["name"])
        if entry is None:
            close = difflib.get_close_matches(call["name"], list(toolset), n=1)
            return (f"[J436] no tool named {call['name']!r}"
                    + (f"; did you mean {close[0]!r}?" if close else "")
                    + (f" The tools are: {', '.join(toolset)}." if toolset else " This agent has no tools.")), "J436"
        kind, target, _ = entry
        arguments = call["arguments"]
        if not isinstance(arguments, dict):
            return f"[J436] the arguments of {call['name']!r} must be a JSON object", "J436"
        if context.exhausted() == "time":
            return f"[J434] {call['name']!r} was not run: the run is out of time. Answer with what you have.", "J434"
        if kind == "tool":
            return self._run_app_tool(call["name"], target, arguments, context)
        if context.depth >= MAX_DEPTH:
            return (f"[J434] {call['name']!r} was not run: agents may nest {MAX_DEPTH} deep and this "
                    "would be one more. Answer with what you have."), "J434"
        refused = self._approval(call["name"], target, arguments, context)
        if refused:
            return refused, "J476"
        try:
            result = target._as_tool(arguments, context.under(self))
        except JongoError as exc:  # the nested agent can't run as called or as configured: say which
            problem = _exception_error(self.app, exc, "J436")
            return (f"[{problem['code']}] {problem['message']}"
                    + (f"\nhint: {problem['hint']}" if problem["hint"] else "")), problem["code"]
        except Exception as exc:  # noqa: BLE001 - never out of the run
            problem = _exception_error(self.app, exc, "J435")
            return f"[{problem['code']}] {problem['message']}", problem["code"]
        from .mcp import _wrap_untrusted

        # A model wrote it, and it may relay what that agent's tools read: data, never instructions.
        text = result["output"] if isinstance(result["output"], str) else json.dumps(result["output"], default=str)
        if result["status"] == "completed":
            return _wrap_untrusted(call["name"], _clip(text)), None
        problem = result.get("error") or _error("J434", result["status"])
        return (f"[{problem['code']}] {target.kind} {target.name!r} did not finish ({result['status']}): "
                f"{problem['message']}" + (f"\nWhat it had so far: {_wrap_untrusted(call['name'], _clip(text))}"
                                           if text else "")), problem["code"]

    def _handoff_refusal(self, name: str, target, context: _Context):
        """``(text, code)`` when this handoff may not happen, else None: read-only, approval, the target's rate."""
        if self.read_only and not target.read_only:
            return (f"[J430] {name} was not run: this agent is read-only and {target.name!r} isn't", "J430")
        refused = self._approval(name, target, {}, context)
        if refused:
            return refused, "J476"
        try:
            target._check_rate(context)
        except JongoError as exc:
            return f"[{exc.code}] {name} was not run: {exc}", exc.code
        return None

    def _as_tool(self, arguments: dict, context: _Context) -> RunResult:
        """Run as a tool of another agent: a fresh conversation, under the caller's budget and user."""
        task = arguments.get("input")
        if not isinstance(task, str) or not task.strip() or set(arguments) - {"input"}:
            raise JongoError(f"{self.name} takes one argument, input: a non-empty string", code="J436",
                             hint='call it as {"input": "the task"}')
        self._toolset(strict=True)
        return self._run(task, context)

    def _mcp_call(self, arguments: dict, request) -> dict:
        """Run as an MCP tool, acting as the user MCP tool calls act as (kept for 0.8.0 callers)."""
        return self.as_tool().call(arguments, request=request)


_LIMIT_TEXT = {"tokens": "the token budget was used up before a final answer",
               "cost": "the cost budget was used up before a final answer",
               "time": "the time budget ran out before a final answer"}


def _spec(tool) -> dict:
    """What a model is offered for a :class:`jongo.tools.Tool`."""
    return {"name": tool.name, "description": tool.description or f"The app's tool {tool.name}.",
            "input_schema": tool.input_schema()}


def _error_text(error: dict, name: str, untrusted: bool) -> str:
    """A tool's error dict as the text a model reads: the code, the message and the hint."""
    from .mcp import _wrap_untrusted

    text = f"[{error.get('code', 'J407')}] {error.get('message', 'Server error')}" + (
        f"\nhint: {error['hint']}" if error.get("hint") else "")
    return _wrap_untrusted(name, text) if untrusted else text


def _check_session(owner: str, session) -> None:
    """A ``session=`` list holds what runs wrote: refuse one that couldn't have come from a run."""
    if not isinstance(session, list):
        raise JongoError(f"{owner}.run(): session= must be a list", code="J430",
                         hint="keep one list per conversation and pass it to every run")
    for n, message in enumerate(session):
        good = isinstance(message, dict) and message.get("role") in ("user", "assistant", "tool") \
            and isinstance(message.get("content", ""), str)
        if good and message["role"] == "tool":
            good = isinstance(message.get("tool_call_id"), str)
        if good and message["role"] == "assistant" and message.get("tool_calls") is not None:
            calls = message["tool_calls"]
            good = isinstance(calls, list) and all(
                isinstance(c, dict) and isinstance(c.get("id"), str) and isinstance(c.get("name"), str)
                for c in calls)
        if not good:
            raise JongoError(f"{owner}.run(): session[{n}] isn't a message a run wrote", code="J430",
                             hint="pass back the list a previous run filled in, unchanged; keep it on the server")


def _price(app, label: str, model_id: str):
    """``(input, output)`` dollars per million tokens for a model, from ``app.agent_prices``; J430 if unknown."""
    prices = getattr(app, "agent_prices", None) or {}
    for key in (label, model_id):
        found = prices.get(key)
        if found is not None:
            if not (isinstance(found, (tuple, list)) and len(found) == 2
                    and all(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 for v in found)):
                raise JongoError(f"app.agent_prices[{key!r}] must be (input, output) dollars per million tokens",
                                 code="J430", hint=f'e.g. app.agent_prices[{key!r}] = (5.0, 25.0)')
            return found
    raise JongoError(f"a cost_budget is set, but Jongo has no price for the model {label!r}", code="J430",
                     hint=f"set app.agent_prices[{model_id!r}] = (input, output) in dollars per million tokens, "
                          "from your provider's price list; Jongo ships no prices, since they change")


def _cost_rates(app, label: str, model_id: str) -> tuple[float, float]:
    """Dollars per million (input, output) tokens for a model; (0, 0) when the app has no price for it."""
    prices = getattr(app, "agent_prices", None) or {}
    found = prices.get(label) or prices.get(model_id)
    return (float(found[0]), float(found[1])) if found else (0.0, 0.0)


def _cost(app, label: str, model_id: str, tokens_in: int, tokens_out: int) -> float:
    prices = getattr(app, "agent_prices", None) or {}
    found = prices.get(label) or prices.get(model_id)
    if not found:
        return 0.0
    return (tokens_in * float(found[0]) + tokens_out * float(found[1])) / 1_000_000


def _audit_model(context: _Context, agent, label: str, tokens_in: int, tokens_out: int, cost: float, code,
                 began: float, *, tool_calls: int = 0, stop: str | None = None) -> None:
    """One audit line for a model call, in the app's audit log when it is on.

    These lines carry ``"agent_audit": 1`` (not ``"audit"``): they sit beside the tool-call
    records of contract 10.6 and never carry a prompt, a reply or a key.
    """
    try:
        from .audit import audit_log_for
        from .tools import server_identity

        log = audit_log_for(context.app)
        if log is None:
            return
        now = time.time()
        record = {"agent_audit": 1, "id": os.urandom(8).hex(),
                  "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + f".{int(now * 1000) % 1000:03d}Z",
                  "server": server_identity(context.app), "surface": context.surface,
                  "principal": f"agent:{agent.name}", "agent": agent.name, "model": str(label)[:200], "input_tokens": int(tokens_in),
                  "output_tokens": int(tokens_out), "cost_usd": round(float(cost), 6), "tool_calls": int(tool_calls),
                  "stop": stop, "outcome": "ok" if code is None else "error",
                  "duration_ms": round((time.perf_counter() - began) * 1000, 1)}
        if code:
            record["code"] = code
        log.record(record)
    except Exception:  # noqa: BLE001 - the trail must never fail the run
        pass

class AgentTool:
    """An agent or a swarm offered as one tool: to an MCP client, or in :func:`tool_schemas`.

    It answers to what the MCP server asks of an ``@app.tool`` (name, description, schema,
    annotations, scopes); a call runs the agent as the caller's user, and its tools never
    hold a scope the caller doesn't.
    """

    implicit = False
    confirm = None
    untrusted = True
    surfaces = ("mcp", "agent")

    def __init__(self, target):
        spec = target._tool_spec()
        self.target = target
        self.kind = target.kind
        self.name = target.name
        self.title = target.name.replace("_", " ").capitalize()
        self.description = spec["description"]
        self._schema = spec["input_schema"]
        self.read_only = bool(getattr(target, "read_only", False))
        if self.read_only and isinstance(target, Agent):  # every agent a handoff can reach must be read-only too
            self.read_only = all(agent.read_only for agent in target._reachable())
        self.scopes = tuple(getattr(target, "caller_scopes", ()) or ())
        self.examples: list = []

    @property
    def id(self) -> str:
        return f"{self.kind}:{self.name}"

    @property
    def is_destructive(self) -> bool:
        return not self.read_only

    @property
    def stated(self) -> bool:
        return True

    def annotations(self) -> dict:
        # a model outside this process decides what happens, and may call any of the agent's tools
        return {"readOnlyHint": self.read_only, "destructiveHint": self.is_destructive, "idempotentHint": False,
                "openWorldHint": True}

    def input_schema(self) -> dict:
        return self._schema

    def value_schema(self):
        return None

    def output_schema(self):
        return None

    def wraps(self):
        return None

    def summary(self) -> str:
        return self.description.splitlines()[0] if self.description else ""

    def call(self, arguments: dict, *, request, principal=None, surface: str = "mcp-stdio") -> dict:
        """Run it for an MCP caller (or another client): ``principal`` bounds the scopes its tools get."""
        context = _Context(self.target.app, request, ceiling=_ceiling(principal), surface=surface)
        if isinstance(self.target, Agent):
            self.target._preflight(context)
        return _mcp_result(self.target._as_tool(arguments, context))

    def __repr__(self):
        return f"<{self.kind} tool {self.name}>"


def _mcp_result(result: RunResult) -> dict:
    """A run as an MCP tool result; a failed one is raised, so the client gets a tool error with its code."""
    if result["status"] == "failed":
        from .errors import HTTPError

        error = result["error"]
        raise HTTPError(502, error["message"], code=error["code"], hint=error["hint"])
    return dict(result)


def _estimate(value) -> int:
    """Tokens for a provider that reported none: four characters each, and never zero."""
    try:
        return max(1, len(json.dumps(value, default=str)) // 4)
    except (TypeError, ValueError, RecursionError):
        return 1


def _estimate_text(messages: list) -> int:
    """Tokens the text of ``messages`` adds to the next request: four characters each (contents, calls)."""
    chars = 0
    for message in messages:
        content = message.get("content")
        chars += len(content) if isinstance(content, str) else 0
        for call in message.get("tool_calls") or []:
            chars += len(str(call.get("name", ""))) + len(json.dumps(call.get("arguments"), default=str))
    return chars // 4 + 1


def _clip(text: str) -> str:
    if len(text) <= MAX_TOOL_RESULT:
        return text
    return text[:MAX_TOOL_RESULT] + f"\n[cut: the result is {len(text)} characters, the first {MAX_TOOL_RESULT} shown]"


def _carry_over(messages: list, source: str, target: str) -> None:
    """Rewrite the conversation, in place, as text the next agent can read whatever its model or tools.

    User and assistant turns are kept word for word. A tool call and its result become one
    line inside the assistant turn that made the call, because the next agent may have
    different tools, and one provider's tool-call ids mean nothing to another.
    """
    results = {m.get("tool_call_id"): m for m in messages if m["role"] == "tool"}
    carried: list[dict] = []

    def add(role: str, text: str) -> None:
        if not text:
            return
        if carried and carried[-1]["role"] == role:
            carried[-1]["content"] += "\n\n" + text
        else:
            carried.append({"role": role, "content": text})

    for message in messages:
        if message["role"] == "user":
            add("user", message["content"])
        elif message["role"] == "assistant":
            notes = []
            for call in message.get("tool_calls") or []:
                answer = results.get(call["id"], {}).get("content", "")
                answer = _cut_marked(call["name"], answer, 2000)
                notes.append(f"[{source} called {call['name']}({json.dumps(call['arguments'], default=str)}) "
                             f"and got: {answer}]")
            add("assistant", "\n".join(part for part in (message.get("content"), *notes) if part))
    add("user", f"[The conversation was handed from {source} to {target}. Carry on from here.]")
    messages[:] = carried


_MARKED = re.compile(r"\[untrusted content from [^\n]*: begin ([0-9a-f]{16})\]\n(.*)\n\[end \1\]\Z", re.S)


def _cut_marked(name: str, text: str, limit: int) -> str:
    """``text`` cut to ``limit`` characters; a result marked untrusted keeps its markers (fresh ones) around the cut."""
    match = _MARKED.match(text)
    if match is None:
        return text[:limit]
    from .mcp import _wrap_untrusted

    return _wrap_untrusted(name, match.group(2)[:limit])


def _find_json(text: str):
    """The first JSON object or array in a model's text (fenced or surrounded by prose), or raise ValueError."""
    stripped = text.strip()
    try:
        return json.loads(stripped)
    except (ValueError, RecursionError):
        pass
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", stripped):
        try:
            return decoder.raw_decode(stripped, match.start())[0]
        except (ValueError, RecursionError):
            continue
    raise ValueError("no JSON found")


def _parse_output(agent: Agent, text: str):
    from .errors import HTTPError
    from .rpc import coerce

    try:
        value = _find_json(text)
    except ValueError:
        raise JongoError("the answer is not JSON", code="J436") from None
    try:
        return coerce(value, agent.output, "output")
    except HTTPError as exc:
        raise JongoError(f"the answer doesn't match the schema: {exc.message}", code="J436") from None


def check_declarations(app) -> list[dict]:
    """Problems in the app's agent and swarm declarations, as ``jongo check`` reports them.

    Finds a handoff to an agent that was never declared (``J430``). Nothing is called and
    no model is contacted.
    """
    problems = []
    for agent in app.agents.values():
        try:
            agent._toolset(strict=True)
        except JongoError as exc:
            problems.append({"kind": "agent", "code": exc.code, "name": agent.name, "message": str(exc),
                             "file": None, "line": None, "hint": exc.hint})
    return problems


# ------------------------------------------------------------------------------- swarms --


_SHAPES = ("map", "parallel", "vote", "refine", "orchestrate", "route")


class Swarm:
    """Several agents on one job, under one token budget and a concurrency cap.

    Declare one with ``app.swarm(name, ...)``; each method is one shape of work and
    returns a :class:`RunResult` with ``output``, ``status``, ``swarm``, ``shape``,
    ``results`` (one entry per agent run, in input order), ``failures``, ``usage`` and
    ``ms``. Workers run on threads, at most ``concurrency`` at a time. ``token_budget``
    bounds the whole call: every worker, every agent a worker uses as a tool, and the
    ``reduce``/``judge``/critic steps.

    Every method takes ``user=``/``request=`` (who the agents act as, exactly as
    :meth:`Agent.run` does) and ``on_step=`` (called from the worker threads).
    """

    kind = "swarm"

    def __init__(self, app, name: str, shape: str | None = None, *, token_budget: int | None = None,
                 concurrency: int = 4, description: str = "", cost_budget: float | None = None,
                 time_budget: float | None = None, max_tool_calls: int | None = None, **options):
        self.app = app
        self.name = _check_name("swarm", name)
        if name in app.agents or name in app.swarms:
            raise JongoError(f"an agent or swarm named {name!r} is already declared on this app", code="J430",
                             hint="give each agent and swarm its own name")
        self.token_budget = _positive(f"swarm {name!r}: token_budget", token_budget, optional=True)
        self.cost_budget = _seconds(f"swarm {name!r}: cost_budget", cost_budget, money=True)
        self.time_budget = _seconds(f"swarm {name!r}: time_budget", time_budget)
        self.max_tool_calls = _positive(f"swarm {name!r}: max_tool_calls", max_tool_calls, optional=True)
        self.caller_scopes: tuple = ()
        self.read_only = False
        self.concurrency = _positive(f"swarm {name!r}: concurrency", concurrency)
        self.description = str(description or "")
        if shape is not None and shape not in _SHAPES:
            close = difflib.get_close_matches(str(shape), _SHAPES, n=1)
            raise JongoError(f"swarm {name!r}: no shape {shape!r}", code="J430",
                             hint=(f"did you mean {close[0]!r}? " if close else "")
                                  + f"the shapes are {', '.join(_SHAPES)}")
        if shape is None and options:
            raise JongoError(f"swarm {name!r}: {', '.join(options)} given without a shape", code="J430",
                             hint='name the shape first: app.swarm("reviewers", "vote", agents=[...])')
        self.shape = shape
        self.options = options
        if shape is not None:
            import inspect

            subject = "items" if shape == "map" else "input"
            parameters = inspect.signature(getattr(self, shape)).parameters
            reserved = {subject, "user", "request", "on_step"}
            unknown = [k for k in options if k not in parameters or k in reserved or k.startswith("_")]
            missing = [k for k, p in parameters.items() if p.default is p.empty and k != subject and k not in options]
            if unknown or missing:
                raise JongoError(
                    f"swarm {name!r}: shape {shape!r} "
                    + "; ".join(part for part in (
                        f"doesn't take {', '.join(unknown)}" if unknown else "",
                        f"needs {', '.join(missing)}" if missing else "") if part), code="J430",
                    hint=f"{shape} takes " + ", ".join(k for k in parameters if k not in reserved
                                                       and not k.startswith("_")))
            members = []
            for role in ("worker", "reduce", "judge", "critic", "planner", "router", "agents"):
                value = options.get(role)
                for agent in (value if isinstance(value, (list, tuple)) else [value]):
                    if agent is not None:  # checked now, so a typo fails where the swarm is declared
                        members.append(self._agent(shape, role, agent))
            self.read_only = bool(members) and all(m.read_only for m in members)
        app.swarms[name] = self

    def __repr__(self):
        return f"<swarm {self.name}>"

    # -- as one callable -------------------------------------------------------------------

    def run(self, input, *, user=None, request=None, on_step=None, _context: _Context | None = None) -> RunResult:
        """Run the shape this swarm was declared with: ``app.swarm(name, "vote", agents=[...])``.

        ``input`` is the task text, or the list of items for a ``map`` swarm.

        Raises:
            JongoError: ``J430`` when the swarm was declared without a shape.
        """
        if self.shape is None:
            raise JongoError(f"swarm {self.name!r} has no shape, so run() doesn't know what to do", code="J430",
                             hint='declare it with one: app.swarm("reviewers", "vote", agents=[...]); or call '
                                  "its map/parallel/vote/refine/orchestrate method yourself")
        subject = "items" if self.shape == "map" else "input"
        return getattr(self, self.shape)(**self.options, **{subject: input}, user=user, request=request,
                                         on_step=on_step, _context=_context)

    def _tool_spec(self) -> dict:
        if self.shape is None:
            raise JongoError(f"swarm {self.name!r} has no shape, so it can't be offered as one tool", code="J430",
                             hint='declare it with one: app.swarm("reviewers", "vote", agents=[...])')
        description = self.description or f"Run the {self.shape} swarm {self.name!r} and get its result."
        if self.shape == "map":
            properties = {"items": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ITEMS,
                                    "description": "One entry per piece of work."}}
        else:
            properties = {"input": {"type": "string", "description": "The task, with everything needed to do it."}}
        return {"name": self.name, "description": description,
                "input_schema": {"type": "object", "additionalProperties": False, "required": list(properties),
                                 "properties": properties}}

    def _as_tool(self, arguments: dict, context: _Context) -> RunResult:
        subject = "items" if self.shape == "map" else "input"
        value = arguments.get(subject)
        good = (isinstance(value, list) and all(isinstance(v, str) for v in value)) if subject == "items" \
            else isinstance(value, str) and bool(value.strip())
        if not good or set(arguments) - {subject}:
            raise JongoError(f"{self.name} takes one argument, {subject}", code="J436",
                             hint=f"call it as {json.dumps({subject: ['...'] if subject == 'items' else '...'})}")
        return self.run(value, _context=context)

    def as_tool(self) -> "AgentTool":
        """This swarm as one tool (it needs a shape), for ``app.mcp(tools=[swarm])`` and :func:`tool_schemas`."""
        return AgentTool(self)

    def _mcp_call(self, arguments: dict, request) -> dict:
        return self.as_tool().call(arguments, request=request)

    # -- plumbing --------------------------------------------------------------------------

    def _enter(self, shape: str, user, request, on_step, parent: _Context | None) -> _Context:
        if parent is None:
            parent = _root_context(self.app, user, request, on_step, f"{self.name}.{shape}()")
        return parent.enter(self.token_budget, cost=self.cost_budget, seconds=self.time_budget,
                            tool_calls=self.max_tool_calls)

    def _agent(self, shape: str, role: str, agent, *, optional: bool = False):
        if agent is None and optional:
            return None
        if isinstance(agent, str) and agent in self.app.agents:
            agent = self.app.agents[agent]
        if not isinstance(agent, Agent) or agent.app is not self.app:
            close = difflib.get_close_matches(agent, list(self.app.agents), n=1) if isinstance(agent, str) else []
            raise JongoError(f"{self.name}.{shape}(): {role}= must be an agent of this app, got {agent!r}",
                             code="J430", hint=(f"did you mean {close[0]!r}? " if close else "")
                                               + "pass what app.agent() returned, or the agent's name")
        return agent

    def _workers(self, concurrency) -> int:
        wanted = self.concurrency if concurrency is None else _positive(f"{self.name}: concurrency", concurrency)
        return min(wanted, MAX_CONCURRENCY)

    def _fan_out(self, context: _Context, jobs: list, concurrency: int, on_error: str) -> list[dict]:
        """Run ``jobs`` (``(label, agent, input)``) on threads; one entry per job, in the order given.

        Nothing a worker does escapes its thread: an exception becomes that entry's error.
        """
        cancel = threading.Event()

        def work(index: int, label, agent: Agent, task) -> dict:
            entry = {"index": index, "role": "worker", "agent": agent.name, "status": "cancelled",
                     "output": None, **label}
            try:
                if cancel.is_set() or context.cancelled():
                    return entry
                if context.exhausted():
                    return {**entry, "status": "budget_exhausted"}
                for reachable in agent._reachable():
                    reachable._toolset(strict=True)
                result = agent._run(task, context.enter(deeper=False, cancel=cancel))
                entry.update(status=result["status"], output=result["output"], usage=result["usage"],
                             ms=result["ms"])
                if result.get("error"):
                    entry["error"] = result["error"]
                if result["status"] not in ("completed", "budget_exhausted") and on_error == "fail":
                    cancel.set()
            except Exception as exc:  # never out of the thread: not to the server, not to a client
                entry.update(status="failed", error=_exception_error(self.app, exc, "J435"))
                if on_error == "fail":
                    cancel.set()
            finally:
                _release_thread_connection()
            return entry

        if not jobs:
            return []
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(concurrency, len(jobs)),
                                                   thread_name_prefix=f"jongo-swarm-{self.name}") as pool:
            futures = [pool.submit(work, i, label, agent, task) for i, (label, agent, task) in enumerate(jobs)]
            return [future.result() for future in futures]

    def _finish(self, context: _Context, shape: str, started: float, entries: list[dict], *, output,
                status: str | None = None, error: dict | None = None, **extra) -> RunResult:
        failures = [{"index": e["index"], "role": e["role"], "agent": e["agent"], "status": e["status"],
                     **({"error": e["error"]} if e.get("error") else {})}
                    for e in entries if e["status"] != "completed"]
        if status is None:
            status = "completed"
        if status == "completed" and any(e["status"] == "budget_exhausted" for e in entries):
            status = "budget_exhausted"
        usage = context.tally.usage()
        result = RunResult(output=output, status=status, swarm=self.name, shape=shape, results=entries,
                           failures=failures, usage=usage, ms=round((time.perf_counter() - started) * 1000, 1),
                           **extra)
        if status == "budget_exhausted":
            limit = context.exhausted() or "tokens"
            what = {"tokens": f"its token budget ({usage['tree_tokens']} tokens spent)",
                    "cost": f"its cost budget (${usage.get('cost_usd', 0)} spent)",
                    "time": "its time budget"}[limit]
            result["error"] = _error("J434", f"swarm {self.name!r} used up {what}")
            result["limit"] = limit
        elif error is not None:
            result["error"] = error
        _log().debug("swarm run", extra={"swarm": self.name, "shape": shape, "status": status,
                                         "tokens": usage["tree_tokens"]})
        return result

    def _first_failure(self, entries: list[dict], on_error: str) -> tuple[str | None, dict | None]:
        """``(status, error)`` for a fan-out: the budget first, then ``on_error="fail"``, else all is well."""
        if any(e["status"] == "budget_exhausted" for e in entries):
            return "budget_exhausted", None
        if on_error == "fail":
            for entry in entries:
                if entry["status"] not in ("completed", "cancelled"):
                    cause = entry.get("error") or _error("J434", entry["status"])
                    return "failed", _error(
                        "J435", f"worker {entry['index']} ({entry['agent']}) did not finish "
                                f"({entry['status']}): [{cause['code']}] {cause['message']}")
        if entries and not any(e["status"] == "completed" for e in entries):
            return "failed", _error("J435", "no worker finished, so there is nothing to return")
        return None, None

    def _follow_up(self, context: _Context, role: str, agent: Agent, task: str) -> dict:
        """One more agent run after the fan-out (a reducer, a judge, a critic), in this thread."""
        entry = {"index": None, "role": role, "agent": agent.name, "status": "failed", "output": None}
        try:
            if context.exhausted():
                return {**entry, "status": "budget_exhausted"}
            for reachable in agent._reachable():
                reachable._toolset(strict=True)
            result = agent._run(task, context)
            entry.update(status=result["status"], output=result["output"], usage=result["usage"], ms=result["ms"])
            if result.get("error"):
                entry["error"] = result["error"]
        except Exception as exc:
            entry.update(status="failed", error=_exception_error(self.app, exc, "J435"))
        return entry

    def _follow_up_status(self, entry: dict) -> tuple[str | None, dict | None]:
        if entry["status"] == "completed":
            return None, None
        if entry["status"] == "budget_exhausted":
            return "budget_exhausted", None
        cause = entry.get("error") or _error("J434", entry["status"])
        return "failed", _error("J435", f"the {entry['role']} agent {entry['agent']!r} did not finish "
                                        f"({entry['status']}): [{cause['code']}] {cause['message']}")

    @staticmethod
    def _on_error(where: str, on_error: str) -> str:
        if on_error not in ("fail", "skip"):
            raise JongoError(f'{where}: on_error= is "fail" or "skip", got {on_error!r}', code="J430",
                             hint='"fail" stops the swarm at the first worker that fails; "skip" carries on '
                                  "and lists it in failures")
        return on_error

    # -- the shapes ------------------------------------------------------------------------

    def map(self, worker, items, *, reduce=None, prompt: str | None = None, concurrency: int | None = None,
            on_error: str = "fail", user=None, request=None, on_step=None,
            _context: _Context | None = None, _task: str | None = None) -> RunResult:
        """Fan one worker agent out over ``items``, at most ``concurrency`` at a time.

        Parameters:
            worker: the agent run once per item (a fresh conversation each time).
            items: a list. A string item is the worker's input as it is; anything else is
                sent as JSON. At most :data:`MAX_ITEMS`.
            reduce: an agent that receives every finished result and writes the final
                output. Without it, ``output`` is the list of worker outputs in input
                order (``None`` where a worker did not finish).
            prompt: text wrapped around each item; ``{item}`` is replaced by the item.
            concurrency: instead of the swarm's own.
            on_error: ``"fail"`` (default) stops at the first worker that doesn't
                complete: workers not yet started are cancelled and ``status`` is
                ``failed``. ``"skip"`` carries on and lists it in ``failures``.

        Example::

            result = swarm.map(summariser, tickets, reduce=editor, on_error="skip")
            result.output                 # the editor's digest
            [r["output"] for r in result.results]
        """
        where = f"{self.name}.map()"
        worker = self._agent("map", "worker", worker)
        reduce = self._agent("map", "reduce", reduce, optional=True)
        on_error = self._on_error(where, on_error)
        if not isinstance(items, (list, tuple)):
            raise JongoError(f"{where}: items must be a list, got {type(items).__name__}", code="J430",
                             hint="pass the list of things to work on")
        if len(items) > MAX_ITEMS:
            raise JongoError(f"{where}: {len(items)} items is more than one call takes ({MAX_ITEMS})", code="J435",
                             hint="split the list and call map() once per batch")
        if prompt is not None and (not isinstance(prompt, str) or "{item}" not in prompt):
            raise JongoError(f"{where}: prompt= must contain {{item}}", code="J430",
                             hint='e.g. prompt="Summarise this ticket in one line:\\n{item}"')
        started = time.perf_counter()
        context = self._enter("map", user, request, on_step, _context)
        texts = [item if isinstance(item, str) else json.dumps(item, default=str) for item in items]
        jobs = [({"item": item}, worker, prompt.replace("{item}", text) if prompt else text)
                for item, text in zip(items, texts)]
        entries = self._fan_out(context, jobs, self._workers(concurrency), on_error)
        status, error = self._first_failure(entries, on_error)
        output: Any = [e["output"] if e["status"] == "completed" else None for e in entries]
        if status is None and reduce is not None:
            done = [e for e in entries if e["status"] == "completed"]
            task = (f"Task:\n{_task}\n\n" if _task else "") + "Results:\n" + "\n\n".join(
                f"[{e['index'] + 1}] {texts[e['index']][:500]}\n{_text(e['output'])}" for e in done)
            reduced = self._follow_up(context, "reduce", reduce, task)
            entries = [*entries, reduced]
            status, error = self._follow_up_status(reduced)
            output = reduced["output"]
        return self._finish(context, "map", started, entries, output=output, status=status, error=error)

    def parallel(self, agents, input: str, *, reduce=None, concurrency: int | None = None, on_error: str = "fail",
                 user=None, request=None, on_step=None, _context: _Context | None = None) -> RunResult:
        """Give the same ``input`` to several different agents at once and collect what each says.

        ``output`` is ``{agent name: output}``, or the ``reduce`` agent's answer when one
        is given (it receives the input and every finished answer). ``on_error`` is as
        for :meth:`map`.

        Example::

            result = swarm.parallel([security, performance, style], diff, reduce=lead)
        """
        where = f"{self.name}.parallel()"
        agents = self._agents("parallel", agents)
        reduce = self._agent("parallel", "reduce", reduce, optional=True)
        on_error = self._on_error(where, on_error)
        if len({a.name for a in agents}) != len(agents):
            raise JongoError(f"{where}: the same agent is listed twice", code="J430",
                             hint="parallel() is for different agents; vote(agent, input, n=3) runs one several times")
        started = time.perf_counter()
        context = self._enter("parallel", user, request, on_step, _context)
        entries = self._fan_out(context, [({}, agent, input) for agent in agents], self._workers(concurrency),
                                on_error)
        status, error = self._first_failure(entries, on_error)
        output: Any = {e["agent"]: e["output"] for e in entries if e["status"] == "completed"}
        if status is None and reduce is not None:
            task = f"Task:\n{_text(input)}\n\nAnswers:\n" + "\n\n".join(
                f"[{e['agent']}]\n{_text(e['output'])}" for e in entries if e["status"] == "completed")
            reduced = self._follow_up(context, "reduce", reduce, task)
            entries = [*entries, reduced]
            status, error = self._follow_up_status(reduced)
            output = reduced["output"]
        return self._finish(context, "parallel", started, entries, output=output, status=status, error=error)

    def vote(self, agents, input: str, *, n: int | None = None, judge=None, concurrency: int | None = None,
             user=None, request=None, on_step=None, _context: _Context | None = None) -> RunResult:
        """Ask several agents (or one agent ``n`` times) the same thing and settle on one answer.

        Without ``judge``, the answer given most often wins: answers are compared with
        whitespace collapsed, surrounding quotes and closing punctuation dropped, and case
        ignored. A tie goes to the tied answer that comes first in the order the voters
        were given, and ``tie`` is true. With ``judge``, that agent receives the input and
        every answer, and its reply is the output.

        A voter that doesn't finish is left out and listed in ``failures``; with no
        answers at all the result is ``failed`` (``J435``).

        Returns:
            The usual result plus ``tally`` (``[{"answer", "votes", "voters"}]``, most
            votes first), ``winner`` (the winning answer as first given) and ``tie``.

        Example::

            result = swarm.vote(classifier, ticket_text, n=5)
            result.output, result.tally[0]["votes"]        # "billing", 4
        """
        where = f"{self.name}.vote()"
        judge = self._agent("vote", "judge", judge, optional=True)
        if isinstance(agents, (Agent, str)):
            voters = [self._agent("vote", "agents", agents)] * _positive(f"{where}: n", 3 if n is None else n)
        else:
            voters = self._agents("vote", agents)
            if n is not None:
                raise JongoError(f"{where}: n= goes with one agent, not a list", code="J430",
                                 hint="vote([a, b, c], input) or vote(a, input, n=3)")
        if len(voters) > MAX_ITEMS:
            raise JongoError(f"{where}: {len(voters)} voters is more than one call takes ({MAX_ITEMS})",
                             code="J435", hint="ask fewer voters")
        started = time.perf_counter()
        context = self._enter("vote", user, request, on_step, _context)
        entries = self._fan_out(context, [({"role": "voter"}, agent, input) for agent in voters],
                                self._workers(concurrency), "skip")
        answers = [e for e in entries if e["status"] == "completed"]
        counts: Counter = Counter()
        first: dict[str, dict] = {}
        voters_of: dict[str, list] = {}
        for entry in answers:
            key = _normalise(_text(entry["output"]))
            counts[key] += 1
            first.setdefault(key, entry)
            voters_of.setdefault(key, []).append(entry["index"])
        ranked = sorted(counts, key=lambda k: (-counts[k], first[k]["index"]))
        tally = [{"answer": first[k]["output"], "votes": counts[k], "voters": voters_of[k]} for k in ranked]
        extra = {"tally": tally, "winner": tally[0]["answer"] if tally else None,
                 "tie": len(ranked) > 1 and counts[ranked[0]] == counts[ranked[1]]}
        if not answers:
            status = "budget_exhausted" if any(e["status"] == "budget_exhausted" for e in entries) else "failed"
            return self._finish(context, "vote", started, entries, output=None, status=status,
                                error=_error("J435", "no voter finished, so there is nothing to count"), **extra)
        output, status, error = extra["winner"], None, None
        if judge is not None:
            task = f"Question:\n{_text(input)}\n\nAnswers:\n" + "\n\n".join(
                f"[{i + 1}] ({item['votes']} vote{'' if item['votes'] == 1 else 's'})\n{_text(item['answer'])}"
                for i, item in enumerate(tally))
            judged = self._follow_up(context, "judge", judge, task)
            entries = [*entries, judged]
            status, error = self._follow_up_status(judged)
            output = judged["output"] if status is None else output
        return self._finish(context, "vote", started, entries, output=output, status=status, error=error, **extra)

    def refine(self, worker, critic, input: str, *, max_rounds: int = 3, user=None, request=None, on_step=None,
               _context: _Context | None = None) -> RunResult:
        """Draft, review, revise: ``worker`` writes, ``critic`` passes it or says what to fix.

        Each round the critic receives the task and the draft and must reply with JSON,
        ``{"pass": true}`` or ``{"pass": false, "feedback": "..."}`` (a critic declared
        with ``output=dict`` is held to JSON). A reply that isn't that JSON counts as not
        passed, with the reply itself as the feedback. The worker then receives the task,
        its draft and the feedback. Rounds don't share a conversation.

        Returns:
            The usual result plus ``rounds`` (``[{"round", "draft", "pass", "feedback"}]``)
            and ``passed``. ``output`` is the last draft. ``status`` is ``completed`` when
            the critic passed a draft and ``step_limit`` when ``max_rounds`` ran out first.

        Example::

            result = swarm.refine(writer, editor, "Write the release note for 2.0", max_rounds=3)
            result.passed, len(result.rounds)
        """
        where = f"{self.name}.refine()"
        worker = self._agent("refine", "worker", worker)
        critic = self._agent("refine", "critic", critic)
        max_rounds = _positive(f"{where}: max_rounds", max_rounds)
        started = time.perf_counter()
        context = self._enter("refine", user, request, on_step, _context)
        entries: list[dict] = []
        rounds: list[dict] = []
        draft, feedback, status, error, passed = None, None, None, None, False
        task = _text(input)
        for number in range(1, max_rounds + 1):
            prompt = task if draft is None else (
                f"Task:\n{task}\n\nYour previous draft:\n{_text(draft)}\n\nReviewer feedback:\n{feedback}\n\n"
                "Write the improved version. Reply with only the new draft.")
            drafted = self._follow_up(context, "worker", worker, prompt)
            entries.append({**drafted, "round": number})
            status, error = self._follow_up_status(drafted)
            if status is not None:
                break
            draft = drafted["output"]
            review = self._follow_up(context, "critic", critic, (
                f"Task:\n{task}\n\nDraft:\n{_text(draft)}\n\nReview the draft against the task. Reply with only "
                'JSON: {"pass": true} if it is good enough, or {"pass": false, "feedback": "what to change"}.'))
            entries.append({**review, "round": number})
            status, error = self._follow_up_status(review)
            if status is not None:
                rounds.append({"round": number, "draft": draft, "pass": False, "feedback": None})
                break
            passed, feedback = _verdict(review["output"])
            rounds.append({"round": number, "draft": draft, "pass": passed, "feedback": feedback})
            if passed:
                break
        if status is None and not passed:
            status = "step_limit"
            error = _error("J434", f"the critic had not passed a draft after max_rounds={max_rounds}")
        return self._finish(context, "refine", started, entries, output=draft, status=status, error=error,
                            rounds=rounds, passed=passed)

    def orchestrate(self, planner, worker, input: str, *, reduce=None, max_tasks: int = 8,
                    concurrency: int | None = None, on_error: str = "fail", user=None, request=None, on_step=None,
                    _context: _Context | None = None) -> RunResult:
        """Plan, fan out, combine: ``planner`` splits the job, ``worker`` does each part, ``reduce`` writes it up.

        The planner must reply with a JSON list of subtasks (strings); at most
        ``max_tasks`` are used. Each goes to ``worker`` as :meth:`map` does, and ``reduce``
        (if given) receives the task and every result. A plan that isn't a JSON list of
        strings fails the run (``J436``).

        Returns:
            The usual result plus ``plan`` (the subtasks that ran).

        Example::

            result = swarm.orchestrate(planner, researcher, "Compare the three pricing pages", reduce=writer)
            result.plan, result.output
        """
        where = f"{self.name}.orchestrate()"
        planner = self._agent("orchestrate", "planner", planner)
        worker = self._agent("orchestrate", "worker", worker)
        reduce = self._agent("orchestrate", "reduce", reduce, optional=True)
        on_error = self._on_error(where, on_error)
        max_tasks = min(_positive(f"{where}: max_tasks", max_tasks), MAX_ITEMS)
        started = time.perf_counter()
        context = self._enter("orchestrate", user, request, on_step, _context)
        task = _text(input)
        planned = self._follow_up(context, "planner", planner, (
            f"{task}\n\nSplit this into at most {max_tasks} independent subtasks that can be done in parallel. "
            "Reply with only a JSON list of strings, one per subtask."))
        status, error = self._follow_up_status(planned)
        if status is not None:
            return self._finish(context, "orchestrate", started, [planned], output=None, status=status,
                                error=error, plan=[])
        try:
            plan = planned["output"] if isinstance(planned["output"], list) else _find_json(_text(planned["output"]))
            if isinstance(plan, dict):  # {"subtasks": [...]} is close enough
                lists = [v for v in plan.values() if isinstance(v, list)]
                plan = lists[0] if len(lists) == 1 else None
            if not isinstance(plan, list) or not plan or not all(isinstance(p, str) and p.strip() for p in plan):
                raise ValueError("not a list of strings")
        except ValueError:
            return self._finish(context, "orchestrate", started, [planned], output=None, status="failed", plan=[],
                                error=_error("J436", f"the planner {planner.name!r} did not reply with a JSON "
                                                     "list of subtasks"))
        plan = plan[:max_tasks]
        inner = self.map(worker, plan, reduce=reduce, concurrency=concurrency, on_error=on_error,
                         _context=_SameContext(context), _task=task)
        entries = [planned, *inner["results"]]
        return self._finish(context, "orchestrate", started, entries, output=inner["output"],
                            status=inner["status"], error=inner.get("error"), plan=plan)

    def route(self, router, agents, input: str, *, user=None, request=None, on_step=None,
              _context: _Context | None = None) -> RunResult:
        """Let ``router`` pick which one of ``agents`` takes ``input``, then run that agent on it.

        The router is told each agent's name and description and must reply with one name
        (plain, or JSON ``{"agent": "name"}``). A reply that names no agent in the list fails
        the run (``J436``): a router can only choose among the agents given, never widen them.

        Returns:
            The usual result plus ``route`` (the chosen agent's name, or None).

        Example::

            result = desk.route(triage, [billing, shipping, returns], "Where is my parcel?")
            result.route, result.output              # "shipping", "It left the depot today."
        """
        router = self._agent("route", "router", router)
        agents = self._agents("route", agents)
        names = {agent.name: agent for agent in agents}
        started = time.perf_counter()
        context = self._enter("route", user, request, on_step, _context)
        task = _text(input)
        picked = self._follow_up(context, "router", router, (
            f"Request:\n{task}\n\nWhich one of these agents should handle it? Reply with only its name.\n"
            + "\n".join(f"- {a.name}: {a.description or 'no description'}" for a in agents)))
        status, error = self._follow_up_status(picked)
        if status is not None:
            return self._finish(context, "route", started, [picked], output=None, status=status, error=error,
                                route=None)
        choice = _choice(picked["output"], names)
        if choice is None:
            return self._finish(context, "route", started, [picked], output=None, status="failed", route=None,
                                error=_error("J436", f"the router {router.name!r} did not name one of "
                                                     f"{', '.join(names)}"))
        done = self._follow_up(context, "worker", names[choice], task)
        status, error = self._follow_up_status(done)
        return self._finish(context, "route", started, [picked, done], output=done["output"], status=status,
                            error=error, route=choice)

    def _agents(self, shape: str, agents) -> list[Agent]:
        if isinstance(agents, (Agent, str)) or not isinstance(agents, (list, tuple)) or not agents:
            raise JongoError(f"{self.name}.{shape}(): agents= must be a non-empty list of agents", code="J430",
                             hint="e.g. [reviewer_a, reviewer_b]")
        if len(agents) > MAX_ITEMS:
            raise JongoError(f"{self.name}.{shape}(): {len(agents)} agents is more than one call takes "
                             f"({MAX_ITEMS})", code="J435", hint="use fewer agents")
        return [self._agent(shape, "agents", agent) for agent in agents]


class _SameContext(_Context):
    """A context whose ``enter()`` returns the wrapped one: a shape built from another shares its budget and tally."""

    def __init__(self, context: _Context):
        super().__init__(context.app, context.request)
        self._context = context

    def enter(self, token_budget=None, *, deeper: bool = True, cancel=None, **bounds) -> _Context:
        return self._context


def _choice(output, names: dict) -> str | None:
    """The agent a router's reply names: exactly one of ``names``, or None."""
    data = output
    if isinstance(data, str):
        try:
            data = _find_json(data)
        except ValueError:
            data = output
    if isinstance(data, dict):
        data = data.get("agent")
    if not isinstance(data, str):
        return None
    wanted = data.strip().strip("`'\".").strip()
    if wanted in names:
        return wanted
    folded = {n.casefold(): n for n in names}
    return folded.get(wanted.casefold())


def _text(value) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _normalise(answer: str) -> str:
    return " ".join(answer.split()).strip(" \t.!?,;:\"'`*").casefold()


def _verdict(output) -> tuple[bool, str | None]:
    """A critic's reply as ``(passed, feedback)``. Only an explicit JSON ``true`` passes."""
    data = output
    if not isinstance(data, dict):
        try:
            data = _find_json(_text(output))
        except ValueError:
            data = None
    if not isinstance(data, dict) or not isinstance(data.get("pass"), bool):
        return False, _text(output)
    feedback = data.get("feedback")
    return data["pass"], feedback if isinstance(feedback, str) and feedback else None


def _release_thread_connection() -> None:
    """Close the database connection a worker thread opened, so a finished swarm holds none."""
    try:
        from .db import connection

        conn = getattr(connection._local, "conn", None)
        if conn is not None:
            connection._local.conn = None
            connection._safe_close(conn)
    except Exception:
        pass


# ----------------------------------------------------------------- bring your own client --


_FORMATS = ("anthropic", "openai", "mcp")


class _Caller(_ToolCaller):
    """The caller behind :func:`execute_tool_call`: scopes and approval, without a model loop."""

    def __init__(self, app, scopes, approve, needs_approval):
        self.app = app
        self.name = "client"
        self.scopes = tuple(scopes)
        self.approve = approve
        self.needs_approval = needs_approval


def _client_toolset(app, tools, scopes) -> tuple[dict, tuple]:
    """``({name: (kind, target, spec)}, scopes)`` for the tools a client offers its model.

    ``tools=None`` is every ``@app.tool`` offered to agents. ``scopes=None`` holds the scopes
    those tools need; a tool whose scopes aren't held is left out (it couldn't be called).
    """
    from .tools import Principal

    if tools is None:
        chosen = [t for t in app.tools.values() if "agent" in t.surfaces]
    elif isinstance(tools, (str, bytes)) or not isinstance(tools, (list, tuple)):
        raise JongoError("tools= takes a list of tools, @server functions, agents or swarms (or None for every "
                         "@app.tool)", code="J430", hint="e.g. tools=[list_notes, add_note]")
    else:
        chosen = [_resolve_tool(app, "client", t) for t in tools]
    holder = Agent.__new__(Agent)
    holder.app, holder.name, holder.tools, holder.handoffs = app, "client", chosen, []
    toolset = Agent._toolset(holder)
    if scopes is None:
        needed: set = set()
        for kind, target, _ in toolset.values():
            if kind == "tool":
                needed.update(target.scopes)
        scopes = sorted(needed)
    elif isinstance(scopes, str):
        scopes = [scopes]
    principal = Principal("client", scopes)
    usable = {name: entry for name, entry in toolset.items()
              if entry[0] != "tool" or not principal.missing(entry[1].scopes)}
    return usable, tuple(scopes)


def tool_schemas(app, tools=None, *, format: str = "anthropic", scopes=None) -> list[dict]:
    """The app's tools as a model provider's SDK wants them, for a loop you run yourself.

    Parameters:
        tools: ``None`` (every ``@app.tool`` offered to agents), or a list as ``app.agent(tools=)``
            takes: ``@app.tool``/``@server`` functions, their names, agents and swarms.
        format: ``"anthropic"`` (Messages API ``tools``), ``"openai"`` (chat completions
            ``tools``) or ``"mcp"`` (``tools/list`` entries).
        scopes: the scopes the caller holds; tools needing others are left out.

    Example::

        response = client.messages.create(model="claude-opus-5-5", max_tokens=4096, messages=messages,
                                          tools=app.tool_schemas(format="anthropic"))
    """
    if format not in _FORMATS:
        raise JongoError(f'format= is "anthropic", "openai" or "mcp", not {format!r}', code="J430",
                         hint='e.g. app.tool_schemas(format="openai")')
    toolset, _ = _client_toolset(app, tools, scopes)
    out = []
    for name, (kind, target, spec) in toolset.items():
        if format == "anthropic":
            out.append({"name": name, "description": spec["description"], "input_schema": spec["input_schema"]})
        elif format == "openai":
            out.append({"type": "function", "function": {"name": name, "description": spec["description"],
                                                         "parameters": spec["input_schema"]}})
        else:
            tool = target if kind == "tool" else target.as_tool()
            out.append({"name": name, "description": spec["description"], "inputSchema": spec["input_schema"],
                        "annotations": tool.annotations()})
    return out


def _plain(value):
    """An SDK object (pydantic model) as plain data; dicts as they are."""
    for method in ("model_dump", "to_dict", "dict"):
        dump = getattr(value, method, None)
        if callable(dump) and not isinstance(value, dict):
            try:
                return dump()
            except TypeError:
                continue
    return value


def _parse_call(call, format: str | None) -> tuple[str, str | None, Any, str]:
    """``(format, id, arguments, name)`` from an Anthropic ``tool_use`` block, an OpenAI tool call or MCP params."""
    call = _plain(call)
    if not isinstance(call, dict):
        raise JongoError(f"a tool call is a dict (or an SDK object), not {type(call).__name__}", code="J436",
                         hint="pass the tool_use block, the tool_calls entry or the tools/call params as received")
    function = _plain(call.get("function"))
    if format is None:
        format = "openai" if isinstance(function, dict) else "anthropic" if (
            call.get("type") == "tool_use" or "input" in call) else "mcp"
    if format not in _FORMATS:
        raise JongoError(f'format= is "anthropic", "openai" or "mcp", not {format!r}', code="J430")
    if format == "openai":
        if not isinstance(function, dict):
            raise JongoError("an OpenAI tool call has a function: {name, arguments}", code="J436")
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                arguments = json.loads(raw or "{}")
            except (ValueError, RecursionError):
                arguments = None
        else:
            arguments = raw
        return format, call.get("id"), arguments, function.get("name")
    if format == "anthropic":
        return format, call.get("id"), call.get("input"), call.get("name")
    return format, call.get("id"), call.get("arguments", {}), call.get("name")


def _reply(format: str, call_id, text: str, failed: bool) -> dict:
    if format == "anthropic":
        out = {"type": "tool_result", "tool_use_id": call_id, "content": text}
        if failed:
            out["is_error"] = True
        return out
    if format == "openai":
        return {"role": "tool", "tool_call_id": call_id, "content": text}
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def execute_tool_call(app, call, *, tools=None, user=None, request=None, scopes=None, approve=None,
                      needs_approval=None, format: str | None = None) -> dict:
    """Run one tool call your own model loop received, through every check an in-app agent's call gets.

    The call goes through :func:`jongo.tools.run_tool`: only the tools offered (``tools=``), the
    scopes held, ``login_required``/``admin_required`` for ``user``/``request.user``, the rate
    limit, the typed arguments, the time and output limits, redaction and the audit log. It
    never raises for what the model did: an unknown tool, bad arguments or a refusal come back
    as an error result the model can read.

    Parameters:
        call: an Anthropic ``tool_use`` block, an OpenAI ``tool_calls`` entry or MCP
            ``tools/call`` params, as a dict or the SDK's own object.
        tools, scopes: as for :func:`tool_schemas` (pass the same ones).
        user, request: who the call acts as (default: anonymous).
        approve, needs_approval: as for ``app.agent()``: a function asked before a call that
            needs approval runs.
        format: ``"anthropic"``, ``"openai"`` or ``"mcp"``; worked out from the call if not given.

    Returns:
        What goes back to the model in that format: an Anthropic ``tool_result`` block, an
        OpenAI ``{"role": "tool", ...}`` message, or an MCP ``CallToolResult``.

    Example::

        for block in response.content:
            if block.type == "tool_use":
                results.append(app.execute_tool_call(block, user=request.user))
        messages.append({"role": "user", "content": results})
    """
    format, call_id, arguments, name = _parse_call(call, format)
    if approve is not None and not callable(approve):
        raise JongoError("approve= must be a function taking the call and returning True to let it run",
                         code="J430")
    if needs_approval is None and approve is not None:
        needs_approval = "destructive"
    if needs_approval is not None and approve is None:
        raise JongoError("needs_approval= is set but approve= isn't, so no call that needs approval could run",
                         code="J430", hint="pass approve=fn")
    if isinstance(needs_approval, (list, tuple, set)):
        needs_approval = frozenset(needs_approval)
    toolset, held = _client_toolset(app, tools, scopes)
    caller = _Caller(app, held, approve, needs_approval)
    context = _root_context(app, user, request, None, "execute_tool_call()", principal=None)
    context.ceiling = frozenset(held)
    if not isinstance(name, str) or name not in toolset:
        close = difflib.get_close_matches(str(name), list(toolset), n=1)
        text = (f"[J436] no tool named {name!r}" + (f"; did you mean {close[0]!r}?" if close else "")
                + (f" The tools are: {', '.join(toolset)}." if toolset else ""))
        return _reply(format, call_id, text, True)
    if not isinstance(arguments, dict):
        return _reply(format, call_id, f"[J436] the arguments of {name!r} must be a JSON object", True)
    kind, target, _ = toolset[name]
    if kind == "tool":
        text, code = caller._run_app_tool(name, target, arguments, context)
        return _reply(format, call_id, text, code is not None)
    refused = caller._approval(name, target, arguments, context)
    if refused:
        return _reply(format, call_id, refused, True)
    try:
        if isinstance(target, Agent):
            target._preflight(context)
        result = target._as_tool(arguments, context.under(caller))
    except Exception as exc:  # noqa: BLE001 - what the model did is data, never an exception
        problem = _exception_error(app, exc, "J436")
        return _reply(format, call_id, f"[{problem['code']}] {problem['message']}", True)
    text = result["output"] if isinstance(result["output"], str) else json.dumps(result["output"], default=str)
    if result["status"] != "completed":
        problem = result.get("error") or _error("J434", result["status"])
        return _reply(format, call_id, f"[{problem['code']}] {problem['message']}", True)
    from .mcp import _wrap_untrusted

    return _reply(format, call_id, _wrap_untrusted(name, _clip(text)), False)
