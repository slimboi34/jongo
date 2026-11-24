"""Review round 1, network serving (FINDINGS-jongo 1 server side and 2; FIX-DECISIONS D4).

The standalone HTTP server (``mcp serve --http``) caps its connections and gives the request a
header deadline and a body deadline, so idle, trickling or crowding clients can't exhaust its
threads or descriptors (p9, p9b, p10); ``--scopes`` bounds every caller, the bearer-token one
included (p7); a loopback bind keeps its Host check under every spelling of the address
(``::1``, ``[::1]``, ``localhost``), any other bind needs a token on every entry point, and the
unauthenticated health check says only ``{"ok": ...}``.
"""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from jongo import ToolServer
from jongo.toolserver import ServeError, serve

TOKEN = "t" * 40


def build(**limits):
    app = ToolServer("netrev", version="1.0")

    @app.tool(read_only=True, scopes=["notes:read"])
    def list_notes() -> list:
        """The notes."""
        return ["a"]

    @app.tool(destructive=True, scopes=["admin"])
    def admin_purge(target: str) -> dict:
        """Purge everything (admin only)."""
        return {"purged": target}

    for key, value in limits.items():
        setattr(app, f"http_{key}", value)
    return app


class Running:
    """serve(app, http=True, ...) on a thread, stopped at the end of the test."""

    def __init__(self, app, **options):
        self.app = app
        self.port = None
        self.error = None
        bound = threading.Event()

        def ready(port):
            self.port = port
            bound.set()

        def run():
            try:
                serve(app, http=True, port=0, ready=ready, **options)
            except BaseException as exc:  # noqa: BLE001
                self.error = exc
                bound.set()

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        assert bound.wait(10)
        if self.error is not None:
            raise self.error

    def host(self):
        return self.options_host if hasattr(self, "options_host") else "127.0.0.1"

    def request(self, method="POST", path="/mcp", body=None, headers=None, address=("127.0.0.1",), timeout=5):
        family = socket.AF_INET6 if ":" in address[0] else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((address[0], self.port))
        data = json.dumps(body).encode() if body is not None else b""
        sent = {"Host": f"127.0.0.1:{self.port}", "Content-Type": "application/json",
                "Content-Length": str(len(data)), **(headers or {})}
        sock.sendall((f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in sent.items())
                      + "\r\n").encode() + data)
        out = b""
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            out += chunk
        sock.close()
        head, _, payload = out.partition(b"\r\n\r\n")
        status = int(head.split(b" ")[1]) if head else 0
        return status, payload

    def close(self):
        httpd = getattr(self.app, "_http_server", None)
        if httpd is not None:
            httpd.shutdown()
        self.thread.join(10)


@pytest.fixture
def running():
    made = []

    def start(app, **options):
        server = Running(app, **options)
        made.append(server)
        return server

    yield start
    for server in made:
        server.close()


def rpc(method, params=None):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}


def partial(port, data=b"POST /mcp HTTP/1.1\r\nHost: x\r\n"):
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(data)
    return sock


def closed_by_server(sock, within):
    """Whether the server closes ``sock`` (or answers and closes) within ``within`` seconds."""
    sock.settimeout(within)
    try:
        while sock.recv(65536):
            pass
        return True
    except (socket.timeout, TimeoutError):
        return False
    except OSError:
        return True


# -- 1. connections: a cap, a header deadline, a body deadline ----------------------------------

def test_connections_over_the_cap_are_answered_503_at_once(running):
    """p9/p10: thousands of idle unauthenticated connections each held a thread, until the process
    couldn't start one. Now at most http_max_connections are open; the rest get 503 (J457) at once."""
    server = running(build(max_connections=4, header_timeout=30.0), no_token=True)
    held = [partial(server.port) for _ in range(4)]
    time.sleep(0.3)
    try:
        for _ in range(5):
            started = time.monotonic()
            try:
                status, body = server.request(body=rpc("tools/list"), timeout=3)
            except ConnectionResetError:   # the 503 raced the request body: a reset, still at once
                status, body = 503, b'{"error": {"code": "J457"}}'
            assert status == 503 and json.loads(body)["error"]["code"] == "J457"
            assert time.monotonic() - started < 1.0
    finally:
        for sock in held:
            sock.close()
    time.sleep(0.3)
    status, body = server.request(body=rpc("tools/list"))
    assert status == 200, body


def test_idle_connections_are_cut_at_the_header_deadline(running):
    """p9b: once the held connections were released the server still timed out for 10-20 s. Now an
    idle connection is cut at the header deadline and its slot frees."""
    server = running(build(max_connections=2, header_timeout=0.5), no_token=True)
    held = [partial(server.port) for _ in range(2)]
    try:
        assert all(closed_by_server(sock, 3.0) for sock in held)
    finally:
        for sock in held:
            sock.close()
    status, _ = server.request(body=rpc("tools/list"))
    assert status == 200


def test_a_trickled_request_line_is_cut_at_the_deadline_not_per_byte(running):
    server = running(build(header_timeout=0.8), no_token=True)
    sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
    started = time.monotonic()
    cut = False
    try:
        for byte in b"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Slow: " + b"a" * 60:
            sock.send(bytes([byte]))
            time.sleep(0.1)
            if time.monotonic() - started > 4.0:
                break
    except OSError:
        cut = True
    cut = cut or closed_by_server(sock, 1.0)
    sock.close()
    assert cut and time.monotonic() - started < 4.0


def test_a_body_that_never_arrives_is_cut_at_the_body_deadline(running, monkeypatch):
    monkeypatch.setenv("NETREV_TOKEN", TOKEN)
    server = running(build(body_timeout=0.5), token_env="NETREV_TOKEN")
    sock = partial(server.port, (f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\nAuthorization: Bearer "
                                 f"{TOKEN}\r\nContent-Type: application/json\r\nContent-Length: 100\r\n\r\n").encode())
    started = time.monotonic()
    sock.settimeout(4.0)
    answer = b""
    try:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            answer += chunk
    except OSError:
        pass
    sock.close()
    assert time.monotonic() - started < 3.0
    assert answer == b"" or b" 408 " in answer.split(b"\r\n")[0]


def test_limits_can_be_set_per_server():
    from jongo import toolserver

    assert (toolserver.MAX_CONNECTIONS, toolserver.HEADER_TIMEOUT, toolserver.BODY_TIMEOUT) == (64, 5.0, 30.0)  # round 2: 5 s
    app = build(max_connections=200)
    assert app.http_max_connections == 200 and app.http_header_timeout == toolserver.HEADER_TIMEOUT


# -- 2. --scopes bounds every principal --------------------------------------------------------

def test_scopes_bound_the_token_principal(running, monkeypatch):
    """p7: `mcp serve --scopes notes:read --token-env VAR` still let the token call admin_purge."""
    monkeypatch.setenv("NETREV_TOKEN", TOKEN)
    server = running(build(), token_env="NETREV_TOKEN", scopes=["notes:read"])
    auth = {"Authorization": f"Bearer {TOKEN}"}
    status, body = server.request(body=rpc("tools/list"), headers=auth)
    assert status == 200 and [t["name"] for t in json.loads(body)["result"]["tools"]] == ["list_notes"]
    status, body = server.request(body=rpc("tools/call", {"name": "admin_purge", "arguments": {"target": "x"}}),
                                  headers=auth)
    reply = json.loads(body)
    assert "error" in reply or reply["result"].get("isError"), reply
    assert "purged" not in body.decode()
    status, body = server.request(body=rpc("tools/call", {"name": "list_notes", "arguments": {}}), headers=auth)
    assert json.loads(body)["result"]["structuredContent"] == {"result": ["a"]} or "a" in body.decode()


def test_scopes_bound_no_token_and_jongo_mcp_token_callers(running, monkeypatch):
    monkeypatch.setenv("JONGO_MCP_TOKEN", TOKEN)
    server = running(build(), scopes=["notes:read"])
    status, body = server.request(body=rpc("tools/list"), headers={"Authorization": f"Bearer {TOKEN}"})
    assert [t["name"] for t in json.loads(body)["result"]["tools"]] == ["list_notes"]


def test_the_bound_keeps_only_scopes_a_token_holds():
    from jongo.mcp import McpServer
    from jongo.tools import Principal

    server = McpServer(build(), tools=None)
    assert server._bounded(Principal("t", ["notes:read", "admin"])).scopes == {"notes:read", "admin"}
    server.scope_limit = frozenset({"notes:read", "notes:write"})
    assert server._bounded(Principal("t", ["*"])).scopes == {"notes:read", "notes:write"}
    assert server._bounded(Principal("t", ["notes:read", "admin"])).scopes == {"notes:read"}
    assert server._bounded(Principal("t", [])).scopes == frozenset()
    assert server._bounded(None) is None
    server.scope_limit = frozenset({"*"})
    assert server._bounded(Principal("t", ["admin"])).scopes == {"admin"}


# -- 3. one bind rule -----------------------------------------------------------------------

def _ipv6_loopback() -> bool:
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.bind(("::1", 0))
        sock.close()
        return True
    except OSError:
        return False


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]"])
def test_every_spelling_of_loopback_starts_and_keeps_the_host_check(running, host):
    """wc-net t01: WebCortex dropped its Host check for --host [::1] (and refused ::1). Jongo
    recognises every spelling and keeps the check (DNS rebinding: a page naming its own domain)."""
    if ":" in host and not _ipv6_loopback():
        pytest.skip("no IPv6 loopback here")
    server = running(build(), host=host, no_token=True)
    address = ("::1",) if ":" in host else ("127.0.0.1",)
    shown = f"[::1]:{server.port}" if ":" in host else f"{'localhost' if host == 'localhost' else '127.0.0.1'}:" \
                                                     f"{server.port}"
    status, _ = server.request(body=rpc("tools/list"), headers={"Host": shown}, address=address)
    assert status == 200
    status, body = server.request(body=rpc("tools/list"), headers={"Host": f"rebound.example:{server.port}"},
                                  address=address)
    assert status == 403 and json.loads(body)["error"]["code"] == "J471"
    status, body = server.request(body=rpc("tools/list"), headers={"Host": shown, "Origin": "https://evil.example"},
                                  address=address)
    assert status == 403


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.0.2.10", "[::]", "127.0.0.1.nip.io"])
def test_a_bind_beyond_loopback_needs_a_token(host, monkeypatch):
    monkeypatch.delenv("JONGO_MCP_TOKEN", raising=False)
    for options in ({}, {"no_token": True}):
        with pytest.raises(ServeError) as caught:
            serve(build(), http=True, host=host, port=0, **options)
        assert caught.value.code == "J470"


def test_the_web_app_run_path_needs_a_token_or_dev_on_this_machine(monkeypatch):
    """wc-net t18: WebCortex's `run` path served MCP on 0.0.0.0 with no token. In Jongo, `jongo run`
    and app.run() serve a ToolServer's tools on no route, and app.mcp() on a web app needs a token
    except under `jongo dev` from this machine (peer address and Host both local)."""
    import io

    monkeypatch.delenv("JONGO_MCP_TOKEN", raising=False)

    def call(app, path, *, remote="127.0.0.1", host="localhost:8000", token=None):
        body = json.dumps(rpc("tools/list")).encode()
        environ = {"REQUEST_METHOD": "POST", "PATH_INFO": path, "QUERY_STRING": "", "SERVER_NAME": "localhost",
                   "SERVER_PORT": "8000", "SERVER_PROTOCOL": "HTTP/1.1", "HTTP_HOST": host, "REMOTE_ADDR": remote,
                   "wsgi.input": io.BytesIO(body), "wsgi.url_scheme": "http", "wsgi.errors": io.StringIO(),
                   "CONTENT_LENGTH": str(len(body)), "CONTENT_TYPE": "application/json"}
        if token:
            environ["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        seen = {}

        def start_response(status, headers, exc_info=None):
            seen["status"] = int(status.split()[0])

        b"".join(app(environ, start_response))
        return seen["status"]

    tools = build()
    assert call(tools, "/mcp") == 404 and call(tools, "/_jongo/mcp") == 404, "no tools on the web routes"
    from jongo import Jongo

    web = Jongo("netrev_web", dev=False)

    @web.tool(read_only=True)
    def ping() -> str:
        """Pong."""
        return "pong"

    web.mcp()
    assert call(web, "/_jongo/mcp") == 401, "production: a token or nothing"
    monkeypatch.setenv("JONGO_MCP_TOKEN", TOKEN)
    assert call(web, "/_jongo/mcp", remote="192.0.2.7", host="netrev.example", token=TOKEN) == 200
    monkeypatch.delenv("JONGO_MCP_TOKEN")
    dev = Jongo("netrev_dev", dev=True)

    @dev.tool(read_only=True)
    def pong() -> str:
        """Ping."""
        return "ping"

    dev.mcp()
    assert call(dev, "/_jongo/mcp") == 200, "dev, this machine"
    assert call(dev, "/_jongo/mcp", remote="192.168.1.20") == 401, "dev on 0.0.0.0: another machine"
    assert call(dev, "/_jongo/mcp", host="rebound.example") in (400, 401), "dev: a rebinding page"


# -- 4. health --------------------------------------------------------------------------------

def test_unauthenticated_health_says_only_ok(running, monkeypatch):
    """wc-net t15: an unauthenticated health check showed name, version, tool count and pending
    approvals. Jongo's standalone server answers /health with {"ok": true} and nothing else."""
    monkeypatch.setenv("NETREV_TOKEN", TOKEN)
    app = build()
    server = running(app, token_env="NETREV_TOKEN")
    status, body = server.request("GET", "/health")
    assert (status, json.loads(body)) == (200, {"ok": True})
    status, _ = server.request(body=rpc("tools/list"))
    assert status == 401, "the endpoint itself still needs the token"
    app.healthy = lambda: False
    status, body = server.request("GET", "/health")
    assert (status, json.loads(body)) == (503, {"ok": False})
    status, _ = server.request("GET", "/health", headers={"Host": "rebound.example"})
    assert status == 403
