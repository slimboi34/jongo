"""Test client: drive a Jongo app in-process without a server.

    client = app.test_client()
    assert client.get("/").status == 200
    todo = client.rpc(add_todo, "Buy milk")
"""
from __future__ import annotations

import http.cookies
import io
import json as _json
import secrets
import urllib.parse

from .errors import ServerError
from .http import CSRF_COOKIE, IN_PROCESS_HOST, SESSION_COOKIE


def _check_headers(status: str, headers: list) -> None:
    """Fail the way a real server would on a header it can't send: only Latin-1 goes on the wire.

    wsgiref (``jongo dev``/``jongo run``) raises after sending the status line, so the browser
    gets a truncated response; catching it here makes a test fail instead of passing.
    """
    for name, value in [("status", status), *headers]:
        try:
            str(name).encode("latin-1")
            str(value).encode("latin-1")
        except UnicodeEncodeError:
            raise ValueError(f"response header {name}: {value!r} isn't Latin-1, so a real server couldn't send "
                             "it; percent-encode it first") from None


class _Started:
    """A streaming response a server has started: the first chunk is already read, and is
    replayed first. ``close()`` disconnects, as a browser leaving the page does."""

    def __init__(self, chunks, first):
        self._chunks = chunks
        self._pending = [first] if first is not None else []

    def __iter__(self):
        return self

    def __next__(self):
        if self._pending:
            return self._pending.pop()
        return next(self._chunks)

    def close(self):
        close = getattr(self._chunks, "close", None)
        if close is not None:
            close()


class TestResponse:
    __test__ = False

    def __init__(self, status: str, headers: list, body: bytes):
        self.status = int(status.split()[0])
        self.header_list = headers
        self.headers = {k.lower(): v for k, v in headers}
        self.body = body

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", "replace")

    def json(self):
        return _json.loads(self.body)

    def __repr__(self):
        return f"<TestResponse {self.status}>"


class TestClient:
    __test__ = False

    def __init__(self, app):
        self.app = app
        self.cookies: dict[str, str] = {}

    def _environ(self, method, path, *, data=None, json=None, headers=None) -> dict:
        method = method.upper()
        path, _, query = path.partition("?")
        headers = dict(headers or {})
        body = b""
        content_type = ""
        if json is not None:
            body = _json.dumps(json).encode()
            content_type = "application/json"
        elif isinstance(data, (bytes, str)):  # a raw body, e.g. malformed JSON; set Content-Type in headers
            body = data.encode() if isinstance(data, str) else data
        elif data is not None:
            body = urllib.parse.urlencode(data, doseq=True).encode()
            content_type = "application/x-www-form-urlencoded"
        if method not in ("GET", "HEAD", "OPTIONS"):
            token = self.cookies.get(CSRF_COOKIE)
            if not token or self.app.signer.loads(token) is None:  # mint a signed token like a browser gets
                token = self.app.signer.dumps(secrets.token_urlsafe(16))
                self.cookies[CSRF_COOKIE] = token
            headers.setdefault("X-CSRF-Token", token)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path.encode("utf-8").decode("latin-1"),
            "QUERY_STRING": query,
            "SERVER_NAME": "testserver",
            "SERVER_PORT": "80",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_HOST": "testserver",
            IN_PROCESS_HOST: "testserver",  # lets the made-up name past the app's Host check (J214)
            "REMOTE_ADDR": "127.0.0.1",
            "wsgi.input": io.BytesIO(body),
            "wsgi.url_scheme": "http",
            "wsgi.errors": io.StringIO(),
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": content_type,
        }
        if self.cookies:
            environ["HTTP_COOKIE"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        for key, value in headers.items():
            name = key.upper().replace("-", "_")
            environ[name if name in ("CONTENT_TYPE", "CONTENT_LENGTH") else f"HTTP_{name}"] = value
        return environ

    def stream(self, path, *, headers=None):
        """Open a streaming response without consuming it — for ``text/event-stream``.

        Returns ``(response, chunks)``; ``response.body`` is empty and ``chunks`` is the
        live iterator. Close it (``chunks.close()``) to disconnect, as a browser would.

        Like a real server, this starts the response: the body runs up to its first chunk
        (for a live stream, that is when it subscribes). ``chunks`` still yields that chunk
        first.
        """
        environ = self._environ("GET", path, headers=headers)
        captured = {}

        def start_response(status, response_headers, exc_info=None):
            _check_headers(status, response_headers)
            captured["status"], captured["headers"] = status, response_headers

        chunks = iter(self.app(environ, start_response))
        deferred = "status" not in captured  # a WSGI app may not call start_response until the first chunk
        first = next(chunks, None)
        if deferred:
            return TestResponse(captured["status"], captured["headers"], first or b""), chunks
        return TestResponse(captured["status"], captured["headers"], b""), _Started(chunks, first)

    def request(self, method, path, *, data=None, json=None, headers=None, follow_redirects=False) -> TestResponse:
        environ = self._environ(method, path, data=data, json=json, headers=headers)
        captured = {}

        def start_response(status, response_headers, exc_info=None):
            _check_headers(status, response_headers)
            captured["status"], captured["headers"] = status, response_headers

        chunks = self.app(environ, start_response)
        body_out = b"".join(chunks)
        response = TestResponse(captured["status"], captured["headers"], body_out)
        for name, value in captured["headers"]:
            if name.lower() == "set-cookie":
                jar = http.cookies.SimpleCookie()
                jar.load(value)
                for key, morsel in jar.items():
                    if morsel["max-age"] == "0":
                        self.cookies.pop(key, None)
                    else:
                        self.cookies[key] = morsel.value
        if follow_redirects and response.status in (301, 302, 303, 307, 308):
            return self.get(response.headers["location"], follow_redirects=True)
        return response

    def get(self, path, **kwargs) -> TestResponse:
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs) -> TestResponse:
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs) -> TestResponse:
        return self.request("PUT", path, **kwargs)

    def delete(self, path, **kwargs) -> TestResponse:
        return self.request("DELETE", path, **kwargs)

    def navigate(self, path) -> dict:
        """Fetch a page the way the browser router does (JSON tree)."""
        response = self.get(path, headers={"X-Jongo-Nav": "1"})
        assert response.headers.get("x-jongo-page") == "1", f"{path} is not a page ({response.status})"
        return response.json()

    def rpc(self, fn, *args, **kwargs):
        """Call a @server function over HTTP, like browser code does."""
        response = self.post(f"/_jongo/rpc/{fn.id}", json={"args": list(args), "kwargs": kwargs})
        data = response.json()
        if "error" in data:
            error = ServerError(data["error"]["message"])
            error.type = data["error"]["type"]
            error.status = response.status
            error.errors = data["error"].get("errors")
            error.code = data["error"].get("code") or error.code
            error.hint = data["error"].get("hint")
            error.request_id = data["error"].get("request_id")
            raise error
        return data.get("redirect") and {"redirect": data["redirect"]} or data.get("ok")

    def login(self, user) -> None:
        """Sign ``user`` in on this client (records the sign-in, as ``auth.login`` does)."""
        from .auth import session_data_for

        self.cookies[SESSION_COOKIE] = self.app.signer.dumps(session_data_for(user))

    def logout(self) -> None:
        self.cookies.pop(SESSION_COOKIE, None)


class FakeModel:
    """A scripted model for tests and examples: an agent runs offline, and says what you wrote.

    Pass it as an agent's ``model=`` (or register it with ``app.agent_provider()``).

    Parameters:
        replies: what the model says. A list is consumed one reply per model call, in
            order; a function is called with each request (the dict a provider receives,
            plus ``input``: the text of the latest user message) and returns a reply, which
            is what a swarm needs, since its workers call the model in no fixed order. A
            reply is a string (a final answer), ``FakeModel.tool(name, **arguments)``,
            ``FakeModel.handoff(agent_name)``, a list of those (several calls in one turn),
            a dict as :class:`jongo.agents.ModelReply` takes, or an exception to raise.
        tokens: ``(input, output)`` tokens reported for each call (default ``(10, 5)``).

    Attributes:
        calls: every request received, in order, each a deep copy: ``calls[0]["system"]``,
            ``calls[1]["messages"]``, ``calls[0]["tools"]``.

    When a list runs out, the next call fails the run (``J433``), so a test that makes
    more model calls than it scripted says so.

    Example::

        model = FakeModel([FakeModel.tool("add_task", title="Write docs"), "Added it."])
        helper = app.agent("helper", instructions="Manage tasks.", tools=[add_task], model=model)
        result = helper.run("add a task to write docs")
        assert result.output == "Added it." and model.calls[0]["tools"][0]["name"] == "add_task"
    """

    __test__ = False

    def __init__(self, replies=(), *, tokens: tuple = (10, 5)):
        import threading

        self._script = replies if callable(replies) else list(replies)
        self.tokens = tokens
        self.calls: list[dict] = []
        self._lock = threading.Lock()
        self._ids = 0

    @staticmethod
    def tool(name: str, **arguments) -> dict:
        """A reply that calls the tool ``name`` with ``arguments``."""
        return {"tool": name, "arguments": arguments}

    @staticmethod
    def handoff(agent: str) -> dict:
        """A reply that hands the conversation to the agent named ``agent``."""
        return {"tool": f"transfer_to_{agent}", "arguments": {}}

    def complete(self, request: dict):
        import copy

        from .errors import JongoError

        users = [m["content"] for m in request["messages"] if m["role"] == "user"]
        with self._lock:
            call = copy.deepcopy(request)
            call["input"] = users[-1] if users else ""
            self.calls.append(call)
            if callable(self._script):
                scripted = None
            elif self._script:
                scripted = self._script.pop(0)
            else:
                raise JongoError(f"FakeModel has no reply left for call {len(self.calls)}", code="J433",
                                 hint="script one reply per model call the run makes (model.calls shows them)")
        reply = self._script(call) if callable(self._script) else scripted
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, str):
            reply = {"text": reply}
        elif isinstance(reply, list) or (isinstance(reply, dict) and "tool" in reply):
            wanted = reply if isinstance(reply, list) else [reply]
            calls = []
            for one in wanted:
                with self._lock:
                    self._ids += 1
                    calls.append({"id": f"fake_{self._ids}", "name": one["tool"], "arguments": one.get("arguments")})
            reply = {"text": "", "tool_calls": calls}
        if isinstance(reply, dict):
            reply = dict(reply)
            reply.setdefault("input_tokens", self.tokens[0])
            reply.setdefault("output_tokens", self.tokens[1])
        return reply
# ------------------------------------------------------------------------- agent surfaces --

from . import mcp_client as _mcp_client  # noqa: E402 - after TestClient, which the HTTP transport uses


class McpClient(_mcp_client.McpClient):
    """An MCP client wired to an app, for tests: in-process, or over HTTP through :class:`TestClient`.

    ``transport="memory"`` calls the app's MCP server directly as a caller holding ``scopes``
    and signed in as ``user`` (a user or a username). ``transport="http"`` posts to the
    endpoint ``app.mcp()`` mounted, so the real headers, authentication and event streams run
    (pass ``token=`` outside dev mode). ``era`` is ``"modern"`` (2026-07-28) or ``"legacy"``.

    Example::

        mcp = McpClient(app, user=ann, scopes=["notes:read", "notes:write"])
        note = mcp.call("add_note", data={"title": "Buy milk"})
        with pytest.raises(McpClient.ToolError):
            mcp.call("add_note", data={"title": ""})
    """

    def __init__(self, app, *, transport: str = "memory", era: str = "modern", user=None, scopes=("*",),
                 token: str | None = None, dev_tools: bool | None = None):
        self.app = app
        if transport == "memory":
            from .mcp import McpServer
            from .tools import Principal

            principal = Principal("test", scopes, user=user, kind="local" if "*" in scopes else "token")
            server = app.mcp_server if app.mcp_server is not None and dev_tools is None else None
            server = server or McpServer(app, tools=None, principal=principal, dev_tools=dev_tools)

            def send(message, headers, on_note):
                return server.handle(message, principal=principal, emit=on_note)

            super().__init__(send, era=era)
            self.server = server
            return
        if transport != "http":
            raise ValueError("transport is 'memory' or 'http'")
        if app.mcp_path is None:
            raise ValueError("transport='http' needs the endpoint: call app.mcp() first")
        client = TestClient(app)

        def post(body, headers):
            hdrs = {"Host": "localhost", **headers}
            environ = client._environ("POST", app.mcp_path, data=body, headers=hdrs)
            environ["CONTENT_TYPE"] = "application/json"
            seen = {}

            def start_response(status, response_headers, exc_info=None):
                seen["status"], seen["headers"] = int(status.split()[0]), dict(response_headers)

            chunks = app(environ, start_response)
            return seen["status"], seen["headers"], iter(chunks)

        http = _mcp_client.McpClient.http("http://localhost" + app.mcp_path, token=token, era=era, post=post)
        super().__init__(http._send, era=era)


class CliResult:
    """What :func:`run_cli` saw: ``exit_code``, ``stdout``, ``stderr`` and ``json`` (stdout parsed, or None)."""

    def __init__(self, exit_code: int, stdout: str, stderr: str):
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr
        try:
            self.json = _json.loads(stdout) if stdout.strip() else None
        except ValueError:
            self.json = None

    def __repr__(self):
        return f"<CliResult exit {self.exit_code}>"


def run_cli(app, argv, *, input: str | None = None, tty: bool = False, env: dict | None = None) -> CliResult:  # noqa: A002
    """Run the app's agent CLI in this process, as an agent would: stdout is a pipe unless ``tty=True``.

    Uses ``app.cli()``'s name and version when the app made one. ``input`` is what stdin holds
    (read only for ``--input -``); ``env`` sets environment variables for the run.

    Example::

        result = run_cli(app, ["delete-note", "--note", "1"])     # not a terminal
        assert result.exit_code == 5 and result.json["error"]["code"] == "J429"
    """
    from .agentcli import run_cli as _run

    code, out, err = _run(app, argv, input=input, tty=tty, env=env)
    return CliResult(code, out, err)


class FakeUpstream:
    """A stand-in for the API a tool server wraps: a 127.0.0.1 HTTP server with canned routes.

    ``routes`` maps ``"METHOD /path"`` (relative to the upstream's base URL) to a JSON value
    (200), a ``(status, body)`` or ``(status, body, headers)`` tuple, or ``fn(request) -> one of
    those``. ``requests`` records each request: method, path, query, headers, body.
    :meth:`attach` points a declared upstream at the fake for the ``with`` block (tests only:
    refused outside pytest unless ``JONGO_TESTING=1``).

    Example::

        with FakeUpstream({"GET /issues/7": {"id": 7}}) as fake:
            fake.attach(api)                      # api = app.upstream("api", "https://...")
            assert run_cli(app, ["get-issue", "--issue-id", "7"]).json["result"] == {"id": 7}
            fake.requests[0]["headers"]["Authorization"]   # "Bearer <the test token>"
    """

    def __init__(self, routes: dict | None = None):
        self.routes = dict(routes or {})
        self.requests: list = []
        self._server = None
        self._attached: list = []

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def __enter__(self):
        import http.server
        import threading
        import urllib.parse

        from .server import bind_without_lookup

        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _any(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                path, _, query = self.path.partition("?")
                request = {"method": self.command, "path": path, "query": urllib.parse.parse_qs(query),
                           "headers": dict(self.headers.items()), "body": body}
                fake.requests.append(request)
                answer = fake.routes.get(f"{self.command} {path}")
                if callable(answer):
                    answer = answer(request)
                if answer is None and f"{self.command} {path}" not in fake.routes:
                    status, payload, headers = 404, {"error": f"no fake route {self.command} {path}"}, {}
                elif isinstance(answer, tuple):
                    status, payload, headers = (answer + ({},))[:3] if len(answer) == 2 else answer
                else:
                    status, payload, headers = 200, answer, {}
                data = b"" if payload is None else (payload if isinstance(payload, bytes) else _json.dumps(
                    payload).encode("utf-8"))
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = _any

        class Server(http.server.ThreadingHTTPServer):
            server_bind = bind_without_lookup

        self._server = Server(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def attach(self, upstream) -> None:
        """Point ``upstream`` (an ``app.upstream(...)``) at this fake until the block ends."""
        import os as _os
        import sys as _sys

        from .errors import JongoError
        from .guard import Origin

        if "pytest" not in _sys.modules and _os.environ.get("JONGO_TESTING") != "1":
            raise JongoError("FakeUpstream.attach() is for tests: it points a declared upstream at 127.0.0.1",
                             code="J440", hint="run it under pytest, or set JONGO_TESTING=1")
        origin = Origin.parse(self.url, allow_private=True)
        self._attached.append((upstream, upstream.origin, upstream.base_path, upstream.policy.net))
        upstream.policy.add_origin(origin)
        upstream.origin, upstream.base_path = origin, ""

    def __exit__(self, *exc):
        for upstream, origin, base_path, net in reversed(self._attached):
            upstream.origin, upstream.base_path, upstream.policy.net = origin, base_path, net
        self._attached.clear()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
