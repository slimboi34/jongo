"""Standalone tool servers: an MCP server and an agent CLI for another system, with no web app.

    # src/acme_tools/server.py
    from jongo import ToolServer

    app = ToolServer("acme", instructions="Acme tracker tools.")
    token = app.secret("ACME_API_TOKEN")
    acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)

    @app.tool(read_only=True, open_world=True)
    def get_issue(issue_id: int) -> dict:
        \"\"\"One issue by id.\"\"\"
        return acme.get("/issues/{id}", id=issue_id).json()

    main = app.main          # [project.scripts] acme = "acme_tools.server:main"

    $ acme mcp serve                     # stdio MCP server (what a harness starts)
    $ acme get-issue --issue-id 7        # the same tool from a shell
    $ acme mcp serve --http --port 8765 --token-env ACME_MCP_TOKEN

A ToolServer is a :class:`jongo.Jongo` with no database, no secret-key file, no sessions or
pages, strict capabilities by default, and an identity of its own (``serverInfo`` is its name
and its package's version). :func:`serve` runs ``mcp serve`` for it (and for any Jongo app).
"""
from __future__ import annotations

import io
import ipaddress
import os
import secrets as _secrets
import sys
import threading
import time
from pathlib import Path

from .app import Jongo
from .errors import JongoError, hint_for

__all__ = ["ToolServer", "serve", "load_env_file", "ServeError"]

#: The standalone HTTP server's limits (``mcp serve --http``): at most ``MAX_CONNECTIONS``
#: connections at once, and at most ``MAX_PER_PEER`` from one peer address (loopback included);
#: a connection over either cap is answered 503 and closed at once, without a thread. The request
#: line and headers must arrive within ``HEADER_TIMEOUT`` seconds of the connection (before
#: anyone is authenticated), the body within ``BODY_TIMEOUT`` seconds of the headers. One slow,
#: idle or crowding peer can't hold the threads or descriptors other peers need. Set
#: ``app.http_max_connections``, ``app.http_max_per_peer``, ``app.http_header_timeout`` or
#: ``app.http_body_timeout`` to change them for one server. Many peers at once (a botnet), TLS
#: and bandwidth floods are a reverse proxy's job: put one in front of any non-loopback bind.
MAX_CONNECTIONS = 64
MAX_PER_PEER = 8
HEADER_TIMEOUT = 5.0
BODY_TIMEOUT = 30.0
#: Seconds one write of the response may block (a client that stops reading).
WRITE_TIMEOUT = 60.0

_NAME_OK = __import__("re").compile(r"[a-z][a-z0-9_-]{0,63}")


class ServeError(JongoError):
    """``mcp serve`` refused to start (exit status 8)."""


def _caller_module(depth: int = 2) -> str | None:
    try:
        return sys._getframe(depth).f_globals.get("__name__")
    except ValueError:
        return None


def _distribution_of(module: str | None) -> str | None:
    """The installed distribution that owns ``module``'s top-level package, or None."""
    if not module or module == "__main__":
        return None
    try:
        from importlib.metadata import packages_distributions

        owners = packages_distributions().get(module.split(".")[0]) or []
    except Exception:  # noqa: BLE001 - metadata can be broken in odd environments
        return None
    return owners[0] if owners else None


def _version_of(distribution: str | None) -> str | None:
    if not distribution:
        return None
    try:
        from importlib.metadata import version

        return version(distribution)
    except Exception:  # noqa: BLE001
        return None


def _console_script(distribution: str | None, module: str | None) -> str | None:
    """The console script of ``distribution`` whose entry point lives in ``module``."""
    if not distribution or not module:
        return None
    try:
        from importlib.metadata import distribution as _dist

        for entry in _dist(distribution).entry_points:
            if entry.group == "console_scripts" and entry.value.split(":")[0] == module:
                return entry.name
    except Exception:  # noqa: BLE001
        return None
    return None


class ToolServer(Jongo):
    """A standalone MCP server and agent CLI: the tools, resources and prompts, and nothing else.

    Parameters:
        name: the server's name, as clients show it (lowercase letters, digits, ``-``, ``_``).
        version: default: the version of the installed distribution that owns the calling
            module (``importlib.metadata``), else ``"0+local"``.
        title, instructions: shown to MCP clients.
        package: the distribution name, when it can't be found from the module.
        audit: a path for the audit log (``"-"``: stderr); see :mod:`jongo.audit`.
        prog: the console script's name (default: found from the package's entry points, else
            ``name``).
        tool_timeout, tool_max_output, tool_max_concurrent: as on :class:`jongo.Jongo`.
        stuck_grace: seconds (default 60) every tool slot may be held by calls that timed out and
            are still running (a thread can't be stopped) before the server reports itself
            unhealthy (``GET /health`` answers 503) and exits with status 7 and one stderr line,
            so the harness restarts it. ``None`` or ``0`` turns the exit off.

    Capabilities default to strict (``app.capabilities(strict=False)`` to rely on the helpers
    alone). Nothing is written next to the code: no ``.jongo/secret``, no database.

    Example::

        app = ToolServer("acme", instructions="Acme tracker tools.")
        main = app.main
    """

    tool_server = True
    default_strict = True

    def healthy(self) -> bool:
        """False when every tool slot has been held for ``stuck_grace`` seconds by calls that timed
        out and are still running (see :func:`jongo.tools.stuck_report`)."""
        from .tools import stuck_report

        return stuck_report(self) is None
    http_max_connections = MAX_CONNECTIONS
    http_max_per_peer = MAX_PER_PEER
    http_header_timeout = HEADER_TIMEOUT
    http_body_timeout = BODY_TIMEOUT

    def __init__(self, name: str, *, version: str | None = None, title: str | None = None,
                 instructions: str | None = None, package: str | None = None, audit=None, prog: str | None = None,
                 tool_timeout: float | None = 60.0, tool_max_output: int | None = 1_048_576,
                 tool_max_concurrent: int | None = 8, allowed_hosts=None, stuck_grace: float | None = 60.0):
        if not isinstance(name, str) or not _NAME_OK.fullmatch(name):
            raise JongoError(f"ToolServer(name) is lowercase letters, digits, - and _ (e.g. \"acme\"), not {name!r}",
                             code="J423")
        if instructions is not None and not isinstance(instructions, str):
            raise JongoError("instructions= must be a str written in the source", code="J423")
        module = _caller_module()
        # The signing key lives in memory: a tool server has no sessions, and must never write a
        # key file next to its code (which may be inside site-packages).
        super().__init__(module, title=title or name, secret_key=_secrets.token_urlsafe(48), dev=False,
                         tool_timeout=tool_timeout, tool_max_output=tool_max_output,
                         tool_max_concurrent=tool_max_concurrent, allowed_hosts=allowed_hosts)
        self.secret_source = "memory"
        if stuck_grace is not None and (isinstance(stuck_grace, bool) or not isinstance(stuck_grace, (int, float))
                                        or stuck_grace < 0):
            raise JongoError("stuck_grace= is a number of seconds (or None to turn the exit off)", code="J423")
        self.stuck_grace = stuck_grace
        from ._stdredact import install as _redact_streams

        _redact_streams()   # D2/B4: from creation, so a module's later ERR = sys.stderr is scrubbed too
        #: The module that created the server (``acme_tools.server``); ``name`` is the server's.
        self.module_name = module or "app"
        self.name = name
        self.server_name = name
        from .tools import _clean

        self.instructions = _clean(instructions).strip() if instructions else None
        distribution = package or _distribution_of(module)
        found = _version_of(distribution)
        self.version = version or found or "0+local"
        #: The distribution that owns the command, ``{"name", "version"}``, or None (not installed).
        self.package = {"name": distribution, "version": found} if distribution and found else None
        self.prog = prog or _console_script(distribution, module) or name
        if audit is not None:
            self.set_audit_log(audit)
        from .agentcli import AgentCli

        self.cli_entry = AgentCli(self, name=self.prog, version=self.version)

    def main(self, argv=None):
        """The console-script entry: run the CLI (``<prog> mcp serve``, the tools) and exit."""
        from .agentcli import main

        raise SystemExit(main(argv, app=self, name=self.prog, version=self.version))

    def __repr__(self):
        return f"<ToolServer {self.name} {self.version}>"


# ------------------------------------------------------------------------------------ serving --


def load_env_file(path) -> list[str]:
    """Set ``KEY=VALUE`` lines of ``path`` in the environment; returns the names set (never values).

    Refused (``J454``) when the file can be read by group or others on POSIX: it holds secrets.
    Blank lines and ``#`` comments are skipped; ``export KEY=VALUE`` and quoted values work.
    """
    import stat

    target = Path(os.path.expanduser(os.fspath(path)))
    try:
        info = target.stat()
    except OSError as exc:
        raise ServeError(f"--env-file {target}: {exc.strerror or exc}", code="J454",
                         hint="create the file (KEY=VALUE lines) and chmod 600 it") from None
    if os.name != "nt" and info.st_mode & 0o077:
        raise ServeError(f"--env-file {target} can be read by other users (mode {stat.S_IMODE(info.st_mode):o})",
                         code="J454", hint=f"chmod 600 {target}")
    names = []
    for number, raw in enumerate(target.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key.replace("_", "").isalnum() or not (key[0].isalpha() or key[0] == "_"):
            raise ServeError(f"--env-file {target}: line {number} isn't KEY=VALUE", code="J454")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ[key] = value
        names.append(key)
    return names


def _reload_secrets(app) -> None:
    for secret in list(getattr(app.policy, "secrets", {}).values()):
        secret.reload()


def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_startup(app, *, expect_digest: str | None = None) -> None:
    """Refuse to start (``ServeError``, exit 8) when a required secret is missing or unusable, or
    the definitions differ from ``expect_digest``."""
    for secret in getattr(app.policy, "secrets", {}).values():
        problem = secret.problem()
        if secret.required and problem:
            raise ServeError(f"the secret {secret.name} is {problem.replace('_', ' ')}", code="J453",
                             hint=f"set {secret.name} (or {secret.name}_FILE) where the server runs; for a client "
                                  "that passes no environment, use --env-file")
    if expect_digest:
        from .guard import definitions_digest
        from .mcp import definitions

        expected = expect_digest.split(":", 1)[1] if expect_digest.startswith("sha256:") else expect_digest
        actual = definitions_digest(definitions(app))["sha256"]
        if actual != expected:
            raise ServeError("the tool definitions differ from the ones this entry was installed with "
                             f"(sha256:{actual[:12]}..., expected sha256:{expected[:12]}...)", code="J472",
                             hint="review what changed (`mcp verify`), then install again to accept it")


def serve(app, *, http: bool = False, host: str = "127.0.0.1", port: int = 8765, token_env: str | None = None,
          no_token: bool = False, read_only: bool = False, tools=None, scopes=None, audit_log=None,
          env_file=None, expect_digest: str | None = None, user: str | None = None, out=None, ready=None,
          max_connections: int | None = None, header_timeout: float | None = None,
          body_timeout: float | None = None, max_per_peer: int | None = None) -> int:
    """``mcp serve``: stdio (default) or HTTP. Returns the exit status; refusals raise ServeError.

    Environment variables and flags only ever tighten (principle P1): --read-only, --tools,
    --scopes and --expect-digest narrow what is offered; nothing here loosens a declaration.
    ``scopes`` bounds every caller: the local one (stdio, ``--no-token``) holds exactly these,
    and an HTTP token (``--token-env``, ``JONGO_MCP_TOKEN``, ``tokens=``, ``auth=``) keeps only
    the ones it has among them.
    """
    from . import log as jlog
    from .mcp import McpServer, serve_stdio
    from .tools import Principal

    if env_file:
        load_env_file(env_file)
        _reload_secrets(app)
    if audit_log is not None:
        app.set_audit_log(audit_log)
    check_startup(app, expect_digest=expect_digest)
    if tools is not None:
        unknown = sorted(set(tools) - set(app.tools))
        if unknown:
            raise ServeError(f"--tools names no tool {', '.join(unknown)}", code="J421",
                             hint=f"tools: {', '.join(sorted(app.tools)) or 'none'}")
    principal = Principal("local", scopes or ["*"], user=user, kind="local")
    jlog.configure()
    if app.policy.enforce == "strict":
        from .guard._core import install_tripwire

        install_tripwire()
    server = McpServer(app, tools=None, principal=principal, dev_tools=False, read_only=read_only,
                       name=getattr(app, "server_name", None), instructions=getattr(app, "instructions", None),
                       only=tools)
    server.scope_limit = frozenset(scopes) if scopes else None
    if not http:
        if ready is not None:
            ready(None)
        serve_stdio(server)
        return 0
    return _serve_http(app, server, host=host, port=port, token_env=token_env, no_token=no_token, out=out,
                       ready=ready, max_connections=max_connections, header_timeout=header_timeout,
                       body_timeout=body_timeout, max_per_peer=max_per_peer)


class _Handler:
    """The WSGI app of a standalone HTTP server: the MCP endpoint and nothing else."""

    PATHS = ("/mcp", "/_jongo/mcp")
    HEALTH = "/health"

    def __init__(self, app, server, *, local_only: bool, port: int, no_token: bool):
        self.app = app
        self.server = server
        self.local_only = local_only
        self.port = port
        self.no_token = no_token

    def _host_allowed(self, host_header: str) -> bool:
        from .http import _hostname

        name = _hostname(host_header or "")
        if name in ("localhost", "127.0.0.1", "::1", "[::1]"):
            return True
        allowed = getattr(self.app, "allowed_hosts", None) or []
        return any(name == a or (a.startswith(".") and name.endswith(a)) for a in allowed)

    def _valid_bearer(self, environ) -> bool:
        """Whether the request carries a bearer token the endpoint accepts (``tokens=``,
        ``JONGO_MCP_TOKEN``, ``--token-env``); ``auth=`` is judged by the endpoint itself."""
        scheme, _, token = (environ.get("HTTP_AUTHORIZATION") or "").strip().partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return False
        match = getattr(self.server, "_match_token", None)
        try:
            return callable(match) and match(token.strip()) is not None
        except Exception:  # noqa: BLE001 - a check that fails says no
            return False

    def __call__(self, environ, start_response):
        import json

        from .http import Request

        path = environ.get("PATH_INFO") or "/"
        headers = [("Content-Type", "application/json"), ("Cache-Control", "no-store")]

        def refuse(status: str, code: str, message: str):
            body = json.dumps({"error": {"code": code, "message": message, "hint": hint_for(code)}}).encode()
            start_response(status, headers + [("Content-Length", str(len(body)))])
            return [body]

        if self.local_only and not self._host_allowed(environ.get("HTTP_HOST", "")):
            return refuse("403 Forbidden", "J471", "this server answers only to this machine's names (localhost, "
                                                   "127.0.0.1, [::1]); the Host header named another")
        origin = environ.get("HTTP_ORIGIN")
        if self.local_only and origin is not None:
            import urllib.parse

            if origin == "null" or urllib.parse.urlsplit(origin).netloc != environ.get("HTTP_HOST", ""):
                # A web page in a browser on this machine, token or not: MCP clients send no Origin.
                return refuse("403 Forbidden", "J420", "the MCP endpoint refuses requests from a web page on "
                                                       "another site")
        if path == self.HEALTH:
            # Unauthenticated, so it says nothing else: no name, version, tool count or state.
            check = getattr(self.app, "healthy", None)
            ok = bool(check()) if callable(check) else True
            body = json.dumps({"ok": ok}).encode()
            start_response("200 OK" if ok else "503 Service Unavailable",
                           headers + [("Content-Length", str(len(body)))])
            return [body]
        if path not in self.PATHS:
            return refuse("404 Not Found", "J421", f"nothing at {path}; the MCP endpoint is /mcp")
        connection = environ.get("jongo.connection")
        if connection is not None and (self.no_token or self._valid_bearer(environ)):
            connection.authenticated = True   # never evicted from now on (see _http_server_classes)
        request = Request(environ, self.app)
        try:
            response = self.server.http(request)
        except TimeoutError:
            return refuse("408 Request Timeout", "J420", "the request body didn't arrive in time")
        except Exception as exc:  # an HTTPError from the endpoint (403 Origin, 429 rate limit, 413 body)
            status = getattr(exc, "status", 500)
            code = getattr(exc, "code", None) or "J420"
            from .monitor import redact

            message = getattr(exc, "message", None) or "Server error"
            return refuse(f"{status} {'Forbidden' if status == 403 else 'Error'}", code, redact(str(message), 500))
        if connection is not None and response.status not in (401, 403):
            connection.authenticated = True   # auth= accepted it
        response.cookies = []  # an MCP response never sets a cookie
        for key in [k for k in response.headers if k.lower() == "set-cookie"]:
            del response.headers[key]
        return response(environ, start_response)


class _DeadlineReader(io.RawIOBase):
    """The socket's read side, against a deadline (``time.monotonic()``) set by the handler: each
    read may wait only for what is left, so a client that trickles one byte at a time is cut at
    the deadline, not after a timeout per byte. Writes get ``write_timeout`` per call."""

    def __init__(self, sock, write_timeout: float):
        super().__init__()
        self._sock = sock
        self._write_timeout = write_timeout
        self.deadline: float | None = None

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:
        left = None if self.deadline is None else self.deadline - time.monotonic()
        if left is not None and left <= 0:
            raise TimeoutError("the request took too long to arrive")
        self._sock.settimeout(left)
        try:
            return self._sock.recv_into(buffer)
        finally:
            self._sock.settimeout(self._write_timeout)


class _Quiet:
    """Where wsgiref's handler writes tracebacks (a client that went away mid-response)."""

    def write(self, text):
        return len(text)

    def flush(self):
        pass


_BUSY_BODY = b'{"error": {"code": "J457", "message": "the server has too many connections open; try again"}}'
_BUSY = (b"HTTP/1.1 503 Service Unavailable\r\nContent-Type: application/json\r\nRetry-After: 1\r\n"
         b"Connection: close\r\nContent-Length: " + str(len(_BUSY_BODY)).encode() + b"\r\n\r\n" + _BUSY_BODY)


def _peer_key(client_address) -> str:
    """The peer a connection counts against for the per-peer cap: an IPv4 address, or an IPv6
    address's /64 (one host usually holds a whole /64, so per-address would give it millions of
    caps). An IPv4-mapped IPv6 address counts as the IPv4 one; the port is ignored."""
    import ipaddress

    address = str(client_address[0]) if client_address else ""
    address = address.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    if ip.version == 6:
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def _refuse_connection(request) -> None:
    """A 503 written without blocking (a fresh socket's send buffer takes it), then the close."""
    try:
        request.setblocking(False)
        request.send(_BUSY)
        for _ in range(16):   # read what already arrived, so the close isn't a reset
            if not request.recv(65536):
                break
    except OSError:
        pass


def _http_server_classes(host: str, *, max_connections: int, header_timeout: float, body_timeout: float,
                         max_per_peer: int = MAX_PER_PEER):
    """The standalone server and handler classes, with the connection caps and read deadlines.

    One request per connection, so the pre-authentication deadline (``header_timeout``, from the
    accept) is per connection. When this peer's cap (``max_per_peer``) or the server's
    (``max_connections``) is full, a new connection evicts the oldest connection that hasn't
    authenticated and whose request hasn't arrived (idle, partial headers: it is closed); one that
    presented a valid credential is never evicted, nor one being answered. When there is nothing
    to evict, the new connection gets a 503 and is closed by the accept loop."""
    import socket
    import socketserver
    from wsgiref.simple_server import WSGIRequestHandler, WSGIServer

    from .server import bind_without_lookup

    class Connection:
        """One accepted connection, for the caps: its peer, when it came, whether its request has
        arrived (it is being answered) and whether it authenticated."""

        __slots__ = ("sock", "key", "accepted", "dispatched", "authenticated", "evicted")

        def __init__(self, sock, key):
            self.sock, self.key, self.accepted = sock, key, time.monotonic()
            self.dispatched = self.authenticated = self.evicted = False

    class Server(socketserver.ThreadingMixIn, WSGIServer):
        daemon_threads = True
        allow_reuse_address = True
        request_queue_size = 128
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET

        def __init__(self, *args, **kwargs):
            self.total = 0
            self.peers: dict = {}
            self.connections: dict = {}   # id(socket) -> Connection
            self.peers_lock = threading.Lock()
            super().__init__(*args, **kwargs)

        def server_bind(self):
            bind_without_lookup(self)
            self.setup_environ()

        def _release(self, connection) -> None:
            """Give back ``connection``'s place in the counts (the lock is held)."""
            self.connections.pop(id(connection.sock), None)
            held = self.peers.get(connection.key, 0) - 1
            if held > 0:
                self.peers[connection.key] = held
            else:
                self.peers.pop(connection.key, None)
            self.total -= 1

        def _admit(self, connection):
            """Count ``connection`` in, evicting (returning) the oldest connection that hasn't
            authenticated when a cap is full: this peer's own when its cap is the full one, else
            any. False when nothing can be evicted; authenticated connections never are."""
            with self.peers_lock:
                victim = None
                peer_full = self.peers.get(connection.key, 0) >= max_per_peer
                if peer_full or self.total >= max_connections:
                    # Only a connection still waiting for its request (idle, partial headers) is
                    # evicted: one being answered finishes quickly (anonymous requests are answered
                    # without reading a body), and an authenticated one is never touched.
                    waiting = [c for c in self.connections.values()
                               if not (c.authenticated or c.dispatched or c.evicted)
                               and (c.key == connection.key or not peer_full)]
                    if not waiting:
                        return False
                    victim = min(waiting, key=lambda c: c.accepted)
                    victim.evicted = True
                    self._release(victim)
                self.connections[id(connection.sock)] = connection
                self.peers[connection.key] = self.peers.get(connection.key, 0) + 1
                self.total += 1
                return victim

        def process_request(self, request, client_address):
            # Over a cap (this peer's, or the server's) with no unauthenticated connection to evict:
            # answer 503 and close at once, from the accept loop, without starting a thread.
            connection = Connection(request, _peer_key(client_address))
            admitted = self._admit(connection)
            if admitted is False:
                _refuse_connection(request)
                self.shutdown_request(request)
                return
            if admitted is not None:   # the oldest connection that hadn't authenticated makes room
                try:
                    admitted.sock.shutdown(socket.SHUT_RDWR)   # its thread's read ends; the thread closes it
                except OSError:
                    pass
            try:
                super().process_request(request, client_address)
            except BaseException:
                with self.peers_lock:  # the thread never started
                    if not connection.evicted:
                        self._release(connection)
                raise

        def process_request_thread(self, request, client_address):
            try:
                super().process_request_thread(request, client_address)
            finally:
                with self.peers_lock:
                    connection = self.connections.get(id(request))
                    if connection is not None and connection.sock is request and not connection.evicted:
                        self._release(connection)

        def handle_error(self, request, client_address):
            from . import log as jlog

            jlog.get_logger("mcp").debug("a connection ended with %s", sys.exc_info()[0].__name__)

    class Handler(WSGIRequestHandler):
        def get_environ(self):
            environ = super().get_environ()
            with self.server.peers_lock:
                connection = self.server.connections.get(id(self.connection))
            if connection is not None and connection.sock is self.connection:
                connection.dispatched = True               # its request is in: no longer evictable
                environ["jongo.connection"] = connection   # the WSGI app marks it authenticated
            return environ

        def setup(self):
            super().setup()
            self.rfile.close()
            self.reader = _DeadlineReader(self.connection, WRITE_TIMEOUT)
            self.reader.deadline = time.monotonic() + header_timeout
            self.rfile = io.BufferedReader(self.reader)

        def parse_request(self):
            ok = super().parse_request()
            self.reader.deadline = time.monotonic() + body_timeout   # the headers are in: now the body
            return ok

        def handle(self):
            try:
                super().handle()
            except (TimeoutError, ConnectionError, OSError):
                self.close_connection = True   # slow, idle or gone: drop it quietly

        def get_stderr(self):
            return _Quiet()

        def log_message(self, *args):
            pass

    return Server, Handler


def _serve_http(app, server, *, host: str, port: int, token_env: str | None, no_token: bool, out, ready,
                max_connections: int | None = None, header_timeout: float | None = None,
                body_timeout: float | None = None, max_per_peer: int | None = None) -> int:
    from .mcp import MIN_TOKEN, _LocalPrincipalServer

    loopback = _is_loopback(host)
    token = (os.environ.get(token_env) or "").strip() if token_env else ""
    has_app_tokens = bool(getattr(server, "tokens", None)) or bool(os.environ.get("JONGO_MCP_TOKEN"))
    if token_env and len(token) < MIN_TOKEN:
        raise ServeError(f"--token-env {token_env}: the variable is unset or shorter than {MIN_TOKEN} characters",
                         code="J453", hint=f"set {token_env} to a long random value (python -c \"import secrets; "
                                           "print(secrets.token_urlsafe(32))\")")
    if not loopback and not (token or has_app_tokens or getattr(server, "auth", None)):
        raise ServeError(f"--http on {host} (not this machine only) needs a token", code="J470",
                         hint="pass --token-env VAR (a variable holding a long random token), or bind 127.0.0.1")
    if not loopback and no_token:
        raise ServeError("--no-token is for a loopback bind only", code="J470")
    if not token and not has_app_tokens and not no_token:
        raise ServeError("--http needs a bearer token: --token-env VAR, or --no-token to rely on this machine's "
                         "Host and Origin checks alone (loopback only)", code="J470",
                         hint="export ACME_MCP_TOKEN=$(python -c \"import secrets; print(secrets.token_urlsafe(32))\")")
    if token_env and token_env != "JONGO_MCP_TOKEN":
        server.tokens = list(server.tokens) + [(token_env, ("*",), None)]
    if no_token and not token:
        server = _LocalPrincipalServer.adopt(server)
        sys.stderr.write("jongo: --no-token: any program on this machine that can reach the port can call the "
                         "tools; Host and Origin checks stop web pages\n")

    def limit(given, attribute, default, kind):
        value = given if given is not None else getattr(app, attribute, default)
        try:
            value = kind(value)
        except (TypeError, ValueError):
            value = default
        return value if value > 0 else default

    Server, Handler = _http_server_classes(
        host, max_connections=limit(max_connections, "http_max_connections", MAX_CONNECTIONS, int),
        max_per_peer=limit(max_per_peer, "http_max_per_peer", MAX_PER_PEER, int),
        header_timeout=limit(header_timeout, "http_header_timeout", HEADER_TIMEOUT, float),
        body_timeout=limit(body_timeout, "http_body_timeout", BODY_TIMEOUT, float))
    httpd = Server((host.strip("[]"), port), Handler)
    httpd.set_app(_Handler(app, server, local_only=loopback, port=httpd.server_port, no_token=no_token))
    app._http_server = httpd   # so an embedding (or a test) can call .shutdown()
    bound = httpd.server_port
    url = f"http://{host if ':' not in host else '[' + host.strip('[]') + ']'}:{bound}/mcp"
    sys.stderr.write(f"jongo: serving {getattr(app, 'server_name', app.name)} over HTTP at {url}\n")
    sys.stderr.flush()
    if ready is not None:
        ready(bound)
    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0
