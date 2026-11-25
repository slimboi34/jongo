"""A small MCP client with no dependencies: in-process, over HTTP (Streamable HTTP) or over stdio.

It is what ``jongo mcp list/call --url``, the agent CLI's ``--url`` mode and the tests use to
talk to an MCP server, Jongo's or any other.

    client = McpClient.http("https://notes.example.com/_jongo/mcp", token=os.environ["NOTES_AGENT_TOKEN"])
    client.tool_names()                      # ['add_note', 'list_notes', ...]
    client.call("add_note", data={"title": "Buy milk"})
    client.read("notes://recent")

Every request is sent in the client's era: ``"modern"`` (2026-07-28, the default: no
handshake, the version in each request's ``_meta`` and in the ``MCP-Protocol-Version``,
``Mcp-Method`` and ``Mcp-Name`` headers) or ``"legacy"`` (an ``initialize`` handshake first).
"""
from __future__ import annotations

import base64
import itertools
import http.client
import json
import os
import queue
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from .errors import JongoError

__all__ = ["McpClient", "McpError", "ToolError", "Unreachable", "SseParser"]

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
_PV, _CAPS, _INFO = ("io.modelcontextprotocol/protocolVersion", "io.modelcontextprotocol/clientCapabilities",
                     "io.modelcontextprotocol/clientInfo")


class McpError(Exception):
    """A request the server refused: a JSON-RPC error, or an HTTP refusal (401, 403, 429).

    Attributes: ``number`` (the JSON-RPC code, or None), ``message``, ``data``, ``code`` (the
    Jongo code when the server sent one), ``status`` (the HTTP status), ``retry_after``.
    """

    def __init__(self, message: str, *, number: int | None = None, data=None, code: str | None = None,
                 status: int | None = None, hint: str | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.message, self.number, self.data, self.code = message, number, data, code
        self.status, self.hint, self.retry_after = status, hint, retry_after

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        for key in ("hint", "status", "retry_after"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        if self.number is not None:
            out["jsonrpc_code"] = self.number
        return out


class ToolError(Exception):
    """A tool that ran and failed (``isError``): ``error`` is the server's error dict."""

    def __init__(self, error: dict):
        super().__init__(f"[{error.get('code')}] {error.get('message')}")
        self.error = error
        self.code = error.get("code")
        self.message = error.get("message")
        self.hint = error.get("hint")
        self.errors = error.get("errors")
        self.status = error.get("status")
        self.retry_after = error.get("retry_after")


class Unreachable(JongoError):
    """The MCP endpoint couldn't be reached at all (``J518``)."""

    code = "J518"


def _reason(exc) -> str:
    """Why a request failed, without the URL's path, query or credentials (they may hold secrets)."""
    from .guard import redact

    reason = getattr(exc, "reason", None)
    text = str(reason if reason is not None else exc)
    if isinstance(reason, OSError) and reason.strerror:
        text = reason.strerror
    elif isinstance(exc, OSError) and exc.strerror:
        text = exc.strerror
    return redact(text, 200) if "/" not in text and "@" not in text and "?" not in text else type(exc).__name__


def _origin(url: str) -> str:
    """``scheme://host[:port]`` of a URL: never its path or query, which may carry a secret."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or "?"
    except ValueError:   # an unclosed or invalid [IPv6] literal
        return "?"
    if ":" in host:
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    return f"{parts.scheme or '?'}://{host}" + (f":{port}" if port else "")


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect from the MCP endpoint is an error, never followed: following it would send the
    bearer token (and the request) to whatever the ``Location`` names (``--url`` mode, 0.9.0)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = _origin(urllib.parse.urljoin(req.full_url, newurl))
        raise Unreachable(f"the MCP endpoint answered with a redirect ({code}) to {target}; --url must name the "
                          "endpoint itself (redirects are never followed, so the token goes only to the URL given)",
                          code="J518", hint="use the final URL of the endpoint, e.g. https://example.com/_jongo/mcp")


# An empty ProxyHandler: HTTP_PROXY / HTTPS_PROXY / ALL_PROXY never apply, so the bearer token
# goes only to the endpoint named (urllib reads them otherwise, even for 127.0.0.1 on some systems).
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())

#: The largest response ``McpClient.http`` reads (``max_bytes=`` changes it).
MAX_RESPONSE = 64 * 1024 * 1024


def _loopback(host: str | None) -> bool:
    """Whether ``host`` is this machine: ``localhost`` or a loopback address literal."""
    if not host:
        return False
    host = host.lower().rstrip(".")
    if host == "localhost":
        return True
    import ipaddress

    try:
        return ipaddress.ip_address(host.strip("[]").split("%")[0]).is_loopback
    except ValueError:
        return False


def _check_url(url: str, insecure_http: bool) -> None:
    """Refuse a URL that would leak: credentials in it, a scheme other than http(s), or plain
    http to another machine without ``insecure_http``. The message names only the origin."""
    if not isinstance(url, str) or not url:
        raise Unreachable("--url is empty", code="J517", hint="give the endpoint, e.g. https://example.com/_jongo/mcp")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        # urlsplit quietly drops tab, CR and LF, but urllib sends the raw URL (http.client.InvalidURL).
        raise Unreachable("--url holds a control character (a tab, a line break, ...)", code="J517",
                          hint="e.g. https://example.com/_jongo/mcp")
    try:
        parts = urllib.parse.urlsplit(url)
        parts.hostname, parts.port   # noqa: B018 - both raise ValueError on a malformed URL
    except ValueError:
        raise Unreachable("--url isn't a valid URL (an unclosed or invalid [IPv6] literal, or a port that isn't a "
                          "number from 1 to 65535)", code="J517", hint="e.g. https://example.com/_jongo/mcp") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise Unreachable(f"--url must be an http(s) URL of an MCP endpoint, not {_origin(url)}", code="J517",
                          hint="e.g. https://example.com/_jongo/mcp")
    if "@" in parts.netloc:
        raise Unreachable(f"--url for {_origin(url)} carries credentials (user:password@); they would be sent and "
                          "shown", code="J517", hint="put the token in an environment variable and pass --token-env")
    if parts.scheme == "http" and not _loopback(parts.hostname) and not insecure_http:
        raise Unreachable(f"{_origin(url)} is plain http to another machine: the token and every argument would cross "
                          "the network unencrypted", code="J517",
                          hint="use https, or pass --insecure-http on a network you trust")


def encode_header(value: str) -> str:
    """A value for ``Mcp-Name``: as is when it is plain printable ASCII, else ``=?base64?...?=``."""
    printable = all(" " <= c <= "~" for c in value)
    if printable and value == value.strip() and not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


class SseParser:
    """Turns a ``text/event-stream`` body, fed in chunks split anywhere, into JSON messages.

    Example::

        parser = SseParser()
        parser.feed(b'event: message\\ndata: {"a"') + parser.feed(b': 1}\\n\\n')   # [{"a": 1}]
    """

    def __init__(self):
        self._buffer = b""
        self._data: list[bytes] = []

    def feed(self, chunk: bytes) -> list:
        self._buffer += chunk
        out = []
        while True:
            cut = self._buffer.find(b"\n")
            if cut == -1:
                return out
            line, self._buffer = self._buffer[:cut], self._buffer[cut + 1:]
            if line.endswith(b"\r"):
                line = line[:-1]
            if not line:  # a blank line ends the event
                if self._data:
                    text = b"\n".join(self._data)
                    self._data = []
                    try:
                        out.append(json.loads(text))
                    except ValueError:
                        pass
                continue
            if line.startswith(b":"):
                continue  # a comment (: ping)
            field, _, value = line.partition(b":")
            if field == b"data":
                self._data.append(value[1:] if value.startswith(b" ") else value)


class McpClient:
    """One connection to an MCP server. Build it with :meth:`memory`, :meth:`http` or :meth:`stdio`.

    Example::

        with McpClient.stdio([sys.executable, "-m", "jongo", "mcp", "serve", "app.py"]) as client:
            print(client.call("list_notes", status="all"))
    """

    ToolError = ToolError
    McpError = McpError

    def __init__(self, send: Callable, *, era: str = "modern", name: str = "jongo-mcp-client", close=None):
        if era not in ("modern", "legacy"):
            raise ValueError("era is 'modern' or 'legacy'")
        self._send = send            # send(message: dict, headers: dict, on_note) -> reply dict | None
        self._close = close
        self.era = era
        self.name = name
        self.version = MODERN if era == "modern" else None
        self.server_info: dict | None = None
        self.capabilities: dict | None = None
        self.instructions: str | None = None
        #: Notifications received (progress, log messages), in order.
        self.notifications: list[dict] = []
        self._ids = itertools.count(1)
        self._connected = False
        self._tools: dict | None = None

    # -- construction ---------------------------------------------------------------------

    @classmethod
    def memory(cls, server, *, principal=None, era: str = "modern") -> McpClient:
        """A client calling ``server.handle()`` in this process (an :class:`jongo.mcp.McpServer`)."""
        def send(message, headers, on_note):
            return server.handle(message, principal=principal, emit=on_note)

        return cls(send, era=era)

    @classmethod
    def http(cls, url: str, *, token: str | None = None, era: str = "modern", timeout: float = 30.0,
             headers: dict | None = None, post: Callable | None = None, insecure_http: bool = False,
             max_bytes: int = MAX_RESPONSE, warn: Callable | None = None) -> McpClient:
        """A client for a Streamable HTTP endpoint (``.../_jongo/mcp``).

        The URL may not carry credentials (``user:pass@``: use ``token``), and plain ``http`` is
        refused for any host but this machine unless ``insecure_http=True`` (then ``warn`` is
        called with one line). Proxy environment variables are ignored, redirects are never
        followed, a response over ``max_bytes`` is refused, and no error repeats the URL's path
        or query (they may hold a secret): only its origin.

        ``post(body: bytes, headers: dict) -> (status, headers, chunks)`` replaces urllib, for
        tests that go through ``TestClient``.
        """
        if post is None:
            _check_url(url, insecure_http)
            parts = urllib.parse.urlsplit(url)
            if parts.scheme == "http" and not _loopback(parts.hostname) and warn is not None:
                warn(f"warning: {_origin(url)} is plain http: the token and the arguments cross the network unencrypted")
        where = _origin(url)
        extra = dict(headers or {})
        if token:
            extra["Authorization"] = f"Bearer {token}"

        def default_post(body, hdrs):
            request = urllib.request.Request(url, data=body, method="POST", headers=hdrs)
            try:
                response = _OPENER.open(request, timeout=timeout)  # noqa: S310 - the URL is the user's
            except Unreachable:
                raise
            except http.client.InvalidURL:
                raise Unreachable("--url isn't a valid URL", code="J517", hint="e.g. https://example.com/_jongo/mcp") from None
            except urllib.error.HTTPError as exc:
                if 300 <= exc.code < 400:  # a redirect urllib didn't handle (308 before Python 3.11): never followed
                    location = exc.headers.get("Location") or ""
                    target = _origin(urllib.parse.urljoin(url, location)) if location else "elsewhere"
                    raise Unreachable(f"the MCP endpoint answered with a redirect ({exc.code}) to {target}; --url must "
                                      "name the endpoint itself (redirects are never followed)", code="J518",
                                      hint="use the final URL of the endpoint") from None
                return exc.code, dict(exc.headers.items()), iter([exc.read()])
            except (urllib.error.URLError, OSError, ValueError) as exc:
                raise Unreachable(f"can't reach {where}: {_reason(exc)}", code="J518",
                                  hint="check the URL (it ends in the mount path, e.g. /_jongo/mcp) and that the "
                                       "server is running") from None
            length = response.headers.get("Content-Length")
            if length and length.isascii() and length.isdigit() and int(length) > max_bytes:
                response.close()
                raise Unreachable(f"the response from {where} is {length} bytes, over the {max_bytes}-byte cap",
                                  code="J518")

            def chunks():
                total = 0
                try:
                    while True:
                        chunk = response.read1(65536) if hasattr(response, "read1") else response.read(65536)
                        if not chunk:
                            return
                        total += len(chunk)
                        if total > max_bytes:
                            raise Unreachable(f"the response from {where} is over the {max_bytes}-byte cap",
                                              code="J518")
                        yield chunk
                finally:
                    response.close()

            return response.status, dict(response.headers.items()), chunks()

        transport = post or default_post

        def send(message, hdrs, on_note):
            body = json.dumps(message).encode("utf-8")
            all_headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                           **extra, **hdrs}
            try:
                status, response_headers, chunks = transport(body, all_headers)
            except Unreachable:
                raise
            except OSError as exc:
                raise Unreachable(f"can't reach {where}: {_reason(exc)}", code="J518") from None
            lowered = {k.lower(): v for k, v in response_headers.items()}
            kind = lowered.get("content-type", "")
            if status == 202 or ("id" not in message and status < 300):
                for _ in chunks:
                    pass
                return None
            if kind.startswith("text/event-stream"):
                parser = SseParser()
                try:
                    for chunk in chunks:
                        for item in parser.feed(chunk):
                            if "method" in item and "id" not in item:
                                on_note(item)
                            elif item.get("id") == message.get("id"):
                                return item
                finally:
                    close = getattr(chunks, "close", None)
                    if close is not None:
                        close()
                raise McpError("the event stream ended without a response", status=status, code="J518")
            raw = b"".join(chunks)
            try:
                data = json.loads(raw or b"null")
            except ValueError:
                raise Unreachable(f"{where} didn't answer with JSON (HTTP {status}); is it an MCP endpoint?",
                                  code="J518") from None
            if isinstance(data, dict) and "jsonrpc" in data:
                if "error" in data and status >= 400:
                    data["error"].setdefault("_status", status)
                return data
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):  # a refusal before JSON-RPC: 401, 403, 429
                raise McpError(error.get("message") or f"HTTP {status}", code=error.get("code"), status=status,
                               hint=error.get("hint"), retry_after=_retry_after(lowered))
            raise McpError(f"HTTP {status} from {where}", status=status,
                           code="J420" if status in (401, 403) else ("J213" if status == 429 else None),
                           retry_after=_retry_after(lowered))

        return cls(send, era=era)

    @classmethod
    def stdio(cls, argv: list[str], *, cwd=None, env=None, era: str = "modern", timeout: float = 60.0) -> McpClient:
        """A client for a server it starts as a subprocess, speaking one JSON message per line."""
        process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE)
        waiting: dict = {}
        lock = threading.Lock()
        notes: queue.SimpleQueue = queue.SimpleQueue()
        stderr_tail: list[bytes] = []

        def read_stdout():
            for line in process.stdout:
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, dict) and "id" in item and "method" not in item:
                    with lock:
                        box = waiting.get(json.dumps(item["id"]))
                    if box is not None:
                        box.put(item)
                elif isinstance(item, dict):
                    notes.put(item)
            with lock:
                for box in waiting.values():
                    box.put(None)

        def read_stderr():
            for line in process.stderr:
                stderr_tail.append(line)
                del stderr_tail[:-50]

        threading.Thread(target=read_stdout, daemon=True).start()
        threading.Thread(target=read_stderr, daemon=True).start()

        def send(message, headers, on_note):
            key = json.dumps(message.get("id"))
            box: queue.SimpleQueue = queue.SimpleQueue()
            if "id" in message:
                with lock:
                    waiting[key] = box
            try:
                process.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
                process.stdin.flush()
            except (BrokenPipeError, OSError):
                raise Unreachable("the MCP server process has exited: "
                                  + b"".join(stderr_tail[-5:]).decode("utf-8", "replace"), code="J518") from None
            if "id" not in message:
                return None
            try:
                while True:
                    try:
                        reply = box.get(timeout=0.05)
                    except queue.Empty:
                        while not notes.empty():
                            on_note(notes.get())
                        if process.poll() is not None and box.empty():
                            raise Unreachable("the MCP server process exited: "
                                              + b"".join(stderr_tail[-5:]).decode("utf-8", "replace"), code="J518")
                        continue
                    while not notes.empty():
                        on_note(notes.get())
                    if reply is None:
                        raise Unreachable("the MCP server closed its output", code="J518")
                    return reply
            finally:
                with lock:
                    waiting.pop(key, None)

        def close():
            try:
                process.stdin.close()
            except OSError:
                pass
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

        client = cls(send, era=era, close=close)
        client.process = process
        return client

    # -- protocol -------------------------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        if self._close is not None:
            self._close()
            self._close = None

    def _headers(self, method: str, params: dict) -> dict:
        headers = {}
        if self.version:
            headers["MCP-Protocol-Version"] = self.version
        if self.era == "modern":
            headers["Mcp-Method"] = method
            key = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}.get(method)
            if key and isinstance(params.get(key), str):
                headers["Mcp-Name"] = encode_header(params[key])
        return headers

    def _connect(self) -> None:
        if self._connected or self.era == "modern":
            self._connected = True
            return
        self._connected = True
        result = self.request("initialize", {"protocolVersion": LEGACY, "capabilities": {},
                                             "clientInfo": {"name": self.name, "version": "0"}})
        self.version = result.get("protocolVersion")
        self.server_info = result.get("serverInfo")
        self.capabilities = result.get("capabilities")
        self.instructions = result.get("instructions")
        self.notify("notifications/initialized")

    def notify(self, method: str, params: dict | None = None) -> None:
        """Send a notification (no reply)."""
        params = dict(params or {})
        if self.era == "modern":
            params["_meta"] = {**params.get("_meta", {}), _PV: MODERN, _CAPS: {}}
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        self._send(message, self._headers(method, params), self.notifications.append)

    def request(self, method: str, params: dict | None = None, *, progress=None, meta: dict | None = None) -> dict:
        """Send one request and return its result; raises :class:`McpError` for a protocol error.

        ``progress``: True (or a callback taking the notification params) asks for progress.
        """
        if method != "initialize":
            self._connect()
        params = dict(params or {})
        msg_id = next(self._ids)
        envelope = dict(meta or {})
        if self.era == "modern":
            envelope.update({_PV: MODERN, _CAPS: {}, _INFO: {"name": self.name, "version": "0"}})
        if progress:
            envelope["progressToken"] = f"p{msg_id}"
        if envelope:
            params["_meta"] = {**params.get("_meta", {}), **envelope}
        message = {"jsonrpc": "2.0", "id": msg_id, "method": method, "params": params}

        def on_note(note):
            self.notifications.append(note)
            if callable(progress) and note.get("method") == "notifications/progress":
                progress(note.get("params") or {})

        reply = self._send(message, self._headers(method, params), on_note)
        if reply is None:
            raise McpError(f"no reply to {method}", code="J518")
        if "error" in reply:
            error = reply["error"]
            data = error.get("data") if isinstance(error.get("data"), dict) else {}
            raise McpError(error.get("message", "error"), number=error.get("code"), data=error.get("data"),
                           code=data.get("code"), hint=data.get("hint"), status=error.get("_status"))
        return reply.get("result") or {}

    def discover(self) -> dict:
        """``server/discover`` (2026-07-28): versions, capabilities and server info."""
        result = self.request("server/discover")
        self.server_info = (result.get("_meta") or {}).get("io.modelcontextprotocol/serverInfo") \
            or result.get("serverInfo")
        self.capabilities = result.get("capabilities")
        self.instructions = result.get("instructions")
        return result

    def _all(self, method: str, key: str) -> list[dict]:
        items, cursor = [], None
        for _ in range(10_000):
            result = self.request(method, {"cursor": cursor} if cursor else {})
            items += result.get(key) or []
            cursor = result.get("nextCursor")
            if not cursor:
                return items
        raise McpError(f"{method} never ended", code="J422")

    def list_tools(self) -> list[dict]:
        """Every tool, following ``nextCursor``."""
        tools = self._all("tools/list", "tools")
        self._tools = {t["name"]: t for t in tools}
        return tools

    def tool_names(self) -> list[str]:
        return [t["name"] for t in self.list_tools()]

    def list_resources(self) -> list[dict]:
        return self._all("resources/list", "resources")

    def list_templates(self) -> list[dict]:
        return self._all("resources/templates/list", "resourceTemplates")

    def list_prompts(self) -> list[dict]:
        return self._all("prompts/list", "prompts")

    def call_raw(self, name: str, arguments: dict | None = None, *, progress=None, dry_run: bool = False) -> dict:
        """``tools/call``: the whole result (``content``, ``structuredContent``, ``isError``)."""
        meta = {"jongo/dryRun": True} if dry_run else None
        return self.request("tools/call", {"name": name, "arguments": arguments or {}}, progress=progress, meta=meta)

    def call(self, name: str, arguments: dict | None = None, *, progress=None, dry_run: bool = False, **kwargs):
        """Call a tool and return its value (unwrapped from ``{"result": ...}``); raises :class:`ToolError`.

        Example::

            note = client.call("add_note", data={"title": "Buy milk"})
        """
        result = self.call_raw(name, {**(arguments or {}), **kwargs}, progress=progress, dry_run=dry_run)
        return unwrap(result)

    def read(self, uri: str):
        """``resources/read``: JSON is decoded, text returned as text, a blob as bytes."""
        contents = self.request("resources/read", {"uri": uri}).get("contents") or []
        if not contents:
            return None
        first = contents[0]
        if "blob" in first:
            return base64.b64decode(first["blob"])
        text = first.get("text", "")
        if (first.get("mimeType") or "").endswith("json"):
            try:
                return json.loads(text)
            except ValueError:
                return text
        return text

    def get_prompt(self, name: str, **arguments) -> dict:
        return self.request("prompts/get", {"name": name, "arguments": arguments})


def unwrap(result: dict):
    """A tool result's value: ``structuredContent`` (unwrapped), else the text. Raises :class:`ToolError`."""
    structured = result.get("structuredContent")
    if result.get("isError"):
        error = structured.get("error") if isinstance(structured, dict) else None
        if not isinstance(error, dict):
            text = " ".join(c.get("text", "") for c in result.get("content") or [] if isinstance(c, dict))
            error = {"code": None, "message": text or "the tool failed"}
        raise ToolError(error)
    text = next((c.get("text") for c in result.get("content") or [] if isinstance(c, dict)
                 and c.get("type") == "text"), None)
    if structured is not None:
        if isinstance(structured, dict) and set(structured) == {"result"} and text is not None:
            try:
                if json.loads(text) == structured["result"]:
                    return structured["result"]
            except ValueError:
                pass
        return structured
    if text is not None:
        try:
            return json.loads(text)
        except ValueError:
            return text
    return None


def _retry_after(headers: dict) -> int | None:
    value = headers.get("retry-after")
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def token_from_env(name: str | None) -> str | None:
    """The bearer token held in environment variable ``name`` (the CLI's ``--token-env``)."""
    if not name:
        return None
    value = os.environ.get(name)
    return value.strip() if value else None
