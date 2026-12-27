"""The Jongo application: routing, pages, server functions, sessions and the WSGI entry point."""
from __future__ import annotations

import collections.abc
import hashlib
import hmac
import html as _html
import inspect
import json
import logging
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import traceback
import types
import typing
import urllib.parse
from pathlib import Path

from . import live as live_module
from . import vdom
from . import log as jlog
from .errors import CompileError, HTTPError, JongoError, NotFound, app_location, classify, hint_for
from .http import (
    CSRF_COOKIE,
    IN_PROCESS_HOST,
    SESSION_COOKIE,
    Request,
    Response,
    Session,
    Signer,
    _hostname,
    host_allowed,
    json_response,
    redirect,
)
from .monitor import Monitor
from .ratelimit import check as _check_rate
from .ratelimit import parse as _parse_rate
from .routing import Route, Router
from .rpc import SERVER_FUNCTIONS, _label, coerce
from .styles import collect_css
from .vdom import VNode, compact_json, render_to_string, serialize

log = logging.getLogger("jongo")
SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS"))


class Page:
    """Return from a page function to set the title, status or extra <head> tags."""

    def __init__(self, content, *, title: str | None = None, status: int = 200, head=()):
        self.content = content
        self.title = title
        self.status = status
        self.head = list(head)


#: Hints for errors on /_jongo/rpc/ calls, where the catalogue's generic hint (about HTML
#: forms or registering routes) would point the wrong way.
_RPC_HINTS = {
    "J207": "Server calls send the CSRF token in the X-CSRF-Token header, read from the jongo_csrf cookie; "
            "the browser runtime does this for you, so reload the page (the token may have expired). "
            "From tests use client.rpc(fn, ...); from curl, GET a page first and send its jongo_csrf cookie "
            "back as both the cookie and the X-CSRF-Token header.",
    "J206": "Server functions are called with POST /_jongo/rpc/<id> and a JSON body {\"args\": [...], "
            "\"kwargs\": {...}}; browser code does this for you with await fn(...).",
}

_FRAME_ANCESTORS = {"SAMEORIGIN": "frame-ancestors 'self'", "DENY": "frame-ancestors 'none'"}
#: A scheme name as browsers parse one (after dropping control characters and spaces).
_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*")


def _redirect_allowed(location: str) -> bool:
    """Whether a server call may send the browser to ``location``: a relative URL, or http(s).

    The browser runtime navigates to whatever a server call's redirect names, so a
    ``javascript:`` (or ``data:``, ``vbscript:``...) target would run script in the page.
    """
    text = str(location)
    if vdom._is_dangerous_url(text):
        return False
    head, sep, _ = text.partition(":")
    if not sep or any(c in head for c in "/?#"):
        return True  # no scheme: a path, ?query, #fragment or //host
    scheme = "".join(c for c in head if c > " ").lower()  # browsers ignore controls and spaces here
    if not _SCHEME.fullmatch(scheme):
        return True  # not a scheme ("1x:y"), so browsers read it as a relative path
    return scheme in ("http", "https")


_QUERY_TRUE = frozenset(("true", "1", "on", "yes"))
_QUERY_FALSE = frozenset(("false", "0", "off", "no"))
_SEQUENCES = (list, tuple, set, frozenset, collections.abc.Sequence, collections.abc.Iterable)


def _query_bool(text):
    """``"true"``/``"1"``/``"on"``/``"yes"`` -> True, the opposites -> False, anything else -> None."""
    word = text.strip().lower() if isinstance(text, str) else None
    return True if word in _QUERY_TRUE else False if word in _QUERY_FALSE else None


def _hint_options(hint) -> list:
    """The non-None types a hint allows: ``Optional[bool]`` -> ``[bool]``."""
    if typing.get_origin(hint) in (typing.Union, getattr(types, "UnionType", typing.Union)):
        return [a for a in typing.get_args(hint) if a is not type(None)]
    return [hint]


def _query_argument(query, name: str, hint):
    """A page or route argument from the query string, checked against its annotation.

    ``coerce()`` checks decoded JSON, where a bool is a bool and a list is a list; a query
    string holds only text. So ``bool`` accepts true/1/on/yes and false/0/off/no (any case),
    and a list annotation collects the repeated key (``?id=1&id=2``), each item checked.
    """
    options = _hint_options(hint)
    sequence = next((o for o in options if (typing.get_origin(o) or o) in _SEQUENCES and o is not str), None)
    if sequence is not None:
        items = query.getlist(name)
        inner = typing.get_args(sequence)
        if any(bool in _hint_options(t) for t in inner):  # list[bool]: convert the words first
            items = [b if (b := _query_bool(v)) is not None else v for v in items]
        return coerce(items, hint, name)
    raw = query[name]
    try:
        return coerce(raw, hint, name)
    except HTTPError as exc:
        word = _query_bool(raw) if exc.code == "J403" and bool in options else None
        if word is None:
            raise
        return coerce(word, hint, name)


def _handler_hints(route, handler) -> dict:
    """A route handler's resolved annotations, worked out once and kept on the route.

    A failure isn't kept: an annotation naming something defined later (a forward reference)
    resolves on a later request, once that name exists.
    """
    cached = route.__dict__.get("_hints")
    if cached is not None and cached[0] is handler:
        return cached[1]
    try:
        hints = typing.get_type_hints(handler)
    except Exception:
        return {}
    route._hints = (handler, hints)
    return hints


class _LiveWatch(typing.NamedTuple):
    ids: dict = {}  # login_session= and user= for hub.subscribe(); never mutated
    alive: typing.Callable[[], bool] | None = None


def _caller_root(name: str | None) -> Path:
    """The directory of the file that called ``Jongo(...)``, for a name that isn't a loaded module."""
    try:
        caller = sys._getframe(2).f_globals.get("__file__")  # 0: here, 1: Jongo.__init__, 2: its caller
    except ValueError:
        caller = None
    if caller and not str(caller).startswith("<"):
        return Path(caller).resolve().parent
    log.warning("Jongo(%r) can't tell where the app's files are, so it uses the current directory (%s) for "
                "the database, the secret key and static/. Pass Jongo(__name__), or root=...", name, Path.cwd())
    return Path.cwd()


class Jongo:
    """A Jongo application.

    Parameters (the less obvious ones):
        name: pass ``__name__``. It locates the app's directory (``root``), where a relative
            ``database`` path, ``.jongo/secret`` and ``static/`` live. If it isn't the name of
            an imported module, the directory of the file that created the app is used.
        allowed_hosts: the ``Host`` names the app answers to, e.g. ``["example.com",
            ".example.com"]`` (a leading dot or ``*.`` also allows subdomains; ``"*"`` allows any).
            Under ``jongo dev`` the app always answers ``localhost``, ``*.localhost`` and IP
            addresses, and refuses other names with a 400 (``J214``) unless they are listed
            here, so a web page can't reach the dev server by DNS rebinding. In production the
            check applies only when this is set.
        frame_options: ``"SAMEORIGIN"`` (the default) lets only the app's own pages frame it;
            ``"DENY"`` forbids framing; ``None`` sends no framing headers (for an app meant to
            be embedded elsewhere). Sent as ``X-Frame-Options`` and, unless the response
            already has a ``Content-Security-Policy``, as ``frame-ancestors``.
        trust_proxy: trust ``X-Forwarded-Proto``/``X-Forwarded-For`` (only behind a proxy you
            control).
        tool_timeout, tool_max_output, tool_max_concurrent: limits on every ``@app.tool`` call:
            60 seconds, 1 MiB of encoded result and 8 calls at once by default (``J455``,
            ``J456``, ``J457``). A tool may set its own ``timeout=`` and ``max_output=``; ``None``
            here means no limit.
    """

    def __init__(
        self,
        name: str | None = None,
        *,
        title: str = "Jongo",
        database: str | None = None,
        secret_key: str | None = None,
        dev: bool | None = None,
        lang: str = "en",
        head=(),
        root: str | os.PathLike | None = None,
        login_url: str = "/login",
        session_max_age: int = 14 * 24 * 3600,
        static_url: str = "/static",
        trust_proxy: bool = False,
        allowed_hosts=None,
        frame_options: str | None = "SAMEORIGIN",
        tool_timeout: float | None = 60.0,
        tool_max_output: int | None = 1_048_576,
        tool_max_concurrent: int | None = 8,
    ):
        self.name = name or "app"
        #: The module that defines the app (a ToolServer's ``name`` is the server's own name instead).
        self.module_name = self.name
        #: Limits on every @app.tool call (each tool may set its own timeout= and max_output=):
        #: seconds, bytes of the encoded result, and calls at once (None: no limit).
        for label, value in (("tool_timeout", tool_timeout), ("tool_max_output", tool_max_output),
                             ("tool_max_concurrent", tool_max_concurrent)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0):
                raise ValueError(f"{label} is a number above 0, or None for no limit")
        self.tool_timeout = float(tool_timeout) if tool_timeout is not None else None
        self.tool_max_output = int(tool_max_output) if tool_max_output is not None else None
        self.tool_max_concurrent = int(tool_max_concurrent) if tool_max_concurrent is not None else None
        module = sys.modules.get(name) if name else None
        if root is not None:
            self.root = Path(root).resolve()
        elif module is not None and getattr(module, "__file__", None):
            self.root = Path(module.__file__).resolve().parent
        else:
            self.root = _caller_root(name)
        if frame_options is not None:
            frame_options = str(frame_options).upper()
            if frame_options not in _FRAME_ANCESTORS:
                raise ValueError(f"frame_options must be 'SAMEORIGIN', 'DENY' or None, not {frame_options!r}")
        #: Sent as X-Frame-Options (and CSP frame-ancestors) on every response; None sends neither.
        self.frame_options = frame_options
        if isinstance(allowed_hosts, str):
            allowed_hosts = [allowed_hosts]
        #: The Host names this app answers to beyond this machine's (see the class docstring), or None.
        self.allowed_hosts = [str(h) for h in allowed_hosts] if allowed_hosts is not None else None
        self.title = title
        self.dev = dev if dev is not None else os.environ.get("JONGO_DEV") == "1"
        self.lang = lang
        self.head = list(head)
        self.login_url = login_url
        self.session_max_age = session_max_age
        self.static_url = static_url.rstrip("/")
        self.trust_proxy = trust_proxy  # trust X-Forwarded-Proto only when behind a known proxy
        self.router = Router()
        self.boot_id = secrets.token_hex(8)
        self.before_request_hooks: list = []
        self.after_request_hooks: list = []
        self.error_handlers: dict[int, typing.Callable] = {}
        self.channels: list[live_module.Channel] = []
        self.layout_component = None
        self.layout_props = None
        #: The mounted MCP endpoint (a jongo.mcp.McpServer) and its path, once app.mcp() is called.
        self.mcp_server = None
        self.mcp_path = None
        #: Agents and swarms declared with app.agent()/app.swarm(), by name, and the model
        #: providers registered with app.agent_provider() (see jongo.agents).
        self.agents: dict = {}
        self.swarms: dict = {}
        self.agent_providers: dict = {}
        #: Prices for cost budgets: ``{model: (input, output)}`` in dollars per million tokens.
        #: Jongo ships none (they change); a run with a cost budget refuses a model with no price.
        self.agent_prices: dict = {}
        #: Agent surfaces, per app: ``@app.tool`` functions by name, ``@app.resource`` by URI
        #: (template), ``@app.prompt`` by name. See :mod:`jongo.tools`.
        self.tools: dict = {}
        self.resources: dict = {}
        self.prompts: dict = {}
        self.cli_entry = None
        #: What the app's tools may reach (see :meth:`capabilities`): a jongo.guard.Policy, made on first use.
        self._policy = None
        self._capabilities_declared = False
        #: ``app.upstream()`` / ``app.files()`` / ``app.program()`` declarations by name.
        self.upstreams: dict = {}
        self.file_roots: dict = {}
        self.programs: dict = {}
        self._bundle: tuple[str, str] | None = None
        self._bundle_lock = threading.Lock()
        self.monitor = Monitor()
        #: Where the signing key came from: "argument", "env", "file" or "ephemeral" (for `jongo doctor`).
        self.secret_source = "argument" if secret_key else ("env" if os.environ.get("JONGO_SECRET_KEY") else None)
        secret = secret_key or os.environ.get("JONGO_SECRET_KEY") or self._local_secret()
        self.secret_length = len(secret)  # for `jongo doctor`; the secret itself is never kept or reported
        self.signer = Signer(secret)
        if database is not None:
            from . import db

            path = database if database == ":memory:" or "://" in database else str(self.root / database)
            db.configure(path)
        self._install_internal_routes()

    # -- registration ------------------------------------------------------------------

    def page(self, path: str, *, title=None, layout: bool = True, name=None, login_required=False,
             admin_required=False, rate_limit=None):
        """Register a page. The function returns UI (a component or elements), a Page, or a Response.

        ``rate_limit="30/minute"`` caps how often one caller may load it. Each request counts
        against the client address and, when someone is signed in, against that user too;
        over either limit they get a 429 (``J213``). See :mod:`jongo.ratelimit`.
        """

        def decorator(fn):
            self.router.add(
                Route(path, fn, methods=("GET",), kind="page", name=name, options={
                    "title": title, "layout": layout,
                    "login_required": login_required or admin_required, "admin_required": admin_required,
                    "rate_limit": _parse_rate(rate_limit),
                })
            )
            return fn

        return decorator

    def route(self, path: str, *, methods=("GET",), name=None, csrf=True, login_required=False,
              admin_required=False, rate_limit=None):
        """Register a plain handler. Return a Response, str (HTML), dict/list (JSON) or UI.

        ``rate_limit="5/minute"`` caps how often one caller may call it. Each request counts
        against the client address and, when someone is signed in, against that user too;
        over either limit they get a 429 with ``Retry-After`` (``J213``) and the handler
        doesn't run. See :mod:`jongo.ratelimit`.
        """

        def decorator(fn):
            self.router.add(
                Route(path, fn, methods=methods, kind="route", name=name, options={
                    "csrf": csrf, "login_required": login_required or admin_required, "admin_required": admin_required,
                    "rate_limit": _parse_rate(rate_limit),
                })
            )
            return fn

        return decorator

    def get(self, path: str, **options):
        return self.route(path, methods=("GET",), **options)

    def post(self, path: str, **options):
        return self.route(path, methods=("POST",), **options)

    def channel(self, pattern: str):
        """Declare a channel components may subscribe to with ``live()``.

        The decorated function authorises each subscription: return True to allow it and
        False (or raise Forbidden) to refuse it. Returning nothing refuses too (``J412``),
        so a guard that forgets its ``return`` fails closed. Pattern parameters work as
        they do in routes::

            @app.channel("room:<int:id>")
            def room(request, id):
                return id in request.session.get("rooms", [])

        A channel that is not declared cannot be subscribed to at all — the same rule
        that keeps undecorated functions off the RPC boundary.
        """

        def decorator(fn):
            self.channels.append(live_module.Channel(pattern, fn))
            return fn

        return decorator

    def layout(self, component=None, *, props=None):
        """Wrap every page in ``component``. ``props(request)`` may supply extra props."""

        def decorator(comp):
            self.layout_component = comp
            self.layout_props = props
            return comp

        return decorator(component) if component is not None else decorator

    def before_request(self, fn):
        self.before_request_hooks.append(fn)
        return fn

    def after_request(self, fn):
        self.after_request_hooks.append(fn)
        return fn

    def errorhandler(self, status: int):
        def decorator(fn):
            self.error_handlers[status] = fn
            return fn

        return decorator

    def url_for(self, name: str, **params) -> str:
        return self.router.url_for(name, **params)

    # -- WSGI ------------------------------------------------------------------------------

    def __call__(self, environ, start_response):
        request = Request(environ, self)
        response = self.handle(request)
        return response(environ, start_response)

    def handle(self, request: Request) -> Response:
        started = time.perf_counter()
        with jlog.request_scope() as rid:
            request.request_id = rid
            try:
                self._check_host(request)
                self._load_session(request)
                response = None
                for hook in self.before_request_hooks:
                    result = hook(request)
                    if result is not None:
                        response = self.to_response(result, request)
                        break
                if response is None:
                    response = self._dispatch(request)
            except HTTPError as exc:
                response = self.http_error(request, exc)
            except Exception as exc:
                response = self.server_error(request, exc)
            try:
                for hook in self.after_request_hooks:
                    response = hook(request, response) or response
                self._finish(request, response)
            except Exception as exc:
                # A failing after_request hook or _finish (e.g. a non-serialisable session)
                # must still yield a proper 500 instead of escaping to the WSGI server.
                response = self.server_error(request, exc)
                try:
                    self._finish(request, response)
                except Exception:
                    jlog.get_logger("http").error("failed to finalise error response", exc_info=True)
            path = request.path
            if not path.startswith("/_jongo/") or path.startswith("/_jongo/rpc/"):
                # Recorded for the live system view: no query string, headers or bodies.
                elapsed = (time.perf_counter() - started) * 1000
                route = getattr(request, "route", None)
                key = None
                if route is not None:
                    key = route.path
                    if route.name == "_jongo_rpc":  # one counter per server function, not one for all
                        fid = request.path_params.get("function_id")
                        key = f"@server {fid}" if fid in SERVER_FUNCTIONS else "@server (unknown)"
                stats = jlog.current_stats()
                self.monitor.record_request(
                    request.method, path[:200], response.status, elapsed, rid,
                    key, stats["sql"], stats["sql_ms"],
                    jlog.n_plus_one() if stats["sql"] else None, getattr(request, "error_code", None),
                )
                if self.dev:
                    jlog.request_done(request.method, request.full_path, response.status, elapsed,
                                      route=route.name if route is not None else None)
            return response

    def _check_host(self, request: Request) -> None:
        """Refuse a Host header that doesn't name this app (J214); see ``allowed_hosts``."""
        host = request.headers.get("host")
        if host is None or host == request.environ.get(IN_PROCESS_HOST):
            return  # no Host to rebind (HTTP/1.0), or an in-process client's made-up name
        if not self.dev and not self.allowed_hosts:
            return
        if host_allowed(host, self.allowed_hosts or (), dev=self.dev):
            return
        shown = host if len(host) <= 100 else host[:100] + "…"
        if self.dev:
            hint = ("under jongo dev the app answers localhost, *.localhost and IP addresses only, so a web page "
                    f"can't reach it by DNS rebinding; to use this name, list it: Jongo(__name__, "
                    f"allowed_hosts=[{_hostname(shown)!r}])")
        else:
            hint = "add the host to Jongo(allowed_hosts=[...]) if this app should answer it"
        raise HTTPError(400, f"This app doesn't answer to the host {shown!r}", code="J214", hint=hint)

    def _dispatch(self, request: Request) -> Response:
        route, params = self.router.match(request.method, request.path)
        request.route = route
        request.path_params = params
        options = route.options
        if request.method not in SAFE_METHODS and options.get("csrf", True) and not request.csrf_ok():
            raise HTTPError(403, "The form expired (CSRF check failed). Reload the page and try again.", code="J207")
        if options.get("login_required") and not request.user:
            if route.kind == "page":
                return redirect(f"{self.login_url}?next={urllib.parse.quote(request.full_path, safe='')}", 302)
            raise HTTPError(401, "Please log in first", code="J208")
        if options.get("admin_required") and not getattr(request.user, "is_admin", False):
            raise HTTPError(403, "Admins only", code="J209")
        if options.get("rate_limit") is not None:
            _check_rate(request, options["rate_limit"], f"{route.kind} {route.path}")
        if route.kind == "page":
            return self.render_page(request, self.call_handler(route, request, params), route)
        return self.to_response(self.call_handler(route, request, params), request)

    def call_handler(self, route: Route, request: Request, params: dict):
        handler = route.handler
        # inspect.signature cost about 8 µs of a 20 µs request when it ran every time. The
        # parameters only change if the handler does, so they are read once per handler.
        plan = route.__dict__.get("_call_plan")
        if plan is None or plan[0] is not handler:
            parameters = inspect.signature(handler).parameters.values()
            plan = (
                handler,
                tuple(p.name for p in parameters if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)),
                any(p.kind is p.VAR_KEYWORD for p in parameters),
            )
            route._call_plan = plan
        _, names, takes_kwargs = plan
        hints = None
        kwargs = {}
        for name in names:
            if name == "request":
                kwargs[name] = request
            elif name in params:
                kwargs[name] = params[name]
            elif name in request.query:
                raw = request.query[name]
                if hints is None:
                    hints = _handler_hints(route, handler)
                try:
                    kwargs[name] = _query_argument(request.query, name, hints.get(name, typing.Any))
                except HTTPError as exc:
                    if exc.code != "J403":
                        raise
                    shown = raw if len(str(raw)) <= 40 else str(raw)[:40] + "…"
                    hint = hints.get(name)
                    raise HTTPError(
                        400, f"query parameter {name!r} must be {_label(hint)}, "
                             f"got {shown!r}", code="J211",
                        hint=f"fix the link or form that builds ?{name}=…, or annotate {name} with a type that "
                             "accepts it and handle the value in the function",
                    ) from None
        if takes_kwargs:
            for name, value in params.items():
                kwargs.setdefault(name, value)
        return handler(**kwargs)

    # -- pages -------------------------------------------------------------------------------

    def render_page(self, request: Request, result, route: Route | None = None) -> Response:
        if isinstance(result, Response):
            return result
        page = result if isinstance(result, Page) else Page(result)
        options = route.options if route else {}
        title = page.title or options.get("title") or self.title
        tree = page.content
        if isinstance(tree, (list, tuple)):
            tree = vdom.Tag("div")(*tree)
        elif isinstance(tree, str):
            tree = vdom.Tag("div")(tree)
        if options.get("layout", True) and self.layout_component is not None:
            extra = self.layout_props(request) if self.layout_props else {}
            tree = self.layout_component(tree, **extra)

        # Render the HTML from the *serialised* tree, not the original one, so the server
        # and the browser start from identical data and cannot diverge. The renderer walks
        # that data directly: rebuilding a second VNode tree to render from was a full
        # extra pass and an extra tree per request, and reading the data itself is the
        # stronger guarantee anyway.
        data = serialize(tree)
        encoded = compact_json(data)
        body_html = render_to_string(data)
        _, build_hash = self.bundle()
        headers = {"Vary": "X-Jongo-Nav", "Cache-Control": "no-store"}
        if request.is_navigation:
            payload = compact_json({"title": title, "tree": data, "build": build_hash})
            return Response(payload, page.status, {**headers, "X-Jongo-Page": "1"}, content_type="application/json")
        return Response(self.document(request, title, body_html, encoded, page), page.status, headers)

    def document(self, request: Request, title: str, body_html: str, tree_json: str, page: Page) -> str:
        _, build_hash = self.bundle()
        boot = (
            '{"tree":' + tree_json
            + f',"build":{json.dumps(build_hash)},"boot":{json.dumps(self.boot_id)}'
            + f',"dev":{json.dumps(self.dev)},"csrf":{json.dumps(request.csrf_token)}}}'
        ).replace("<", "\\u003c")  # no </script> or <!-- can end or derail this <script> block
        head = "".join(
            render_to_string(item) if isinstance(item, VNode) else str(item) for item in [*self.head, *page.head]
        )
        css_hash = hashlib.sha1(collect_css().encode(), usedforsecurity=False).hexdigest()[:10]
        return (
            f'<!doctype html>\n<html lang="{_html.escape(self.lang)}">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{_html.escape(title)}</title>\n"
            '<link rel="icon" href="data:,">\n'
            f'<link rel="stylesheet" href="/_jongo/app.css?v={css_hash}">\n{head}\n</head>\n<body>\n'
            f'<div id="jongo-root">{body_html}</div>\n'
            f'<script id="jongo-data" type="application/json">{boot}</script>\n'
            f'<script src="/_jongo/app.js?v={build_hash}" defer></script>\n</body>\n</html>\n'
        )

    def bundle(self) -> tuple[str, str]:
        """The compiled browser bundle and its hash (built once per process)."""
        if self._bundle is None:
            with self._bundle_lock:
                if self._bundle is None:
                    from .compiler import build_bundle

                    self._bundle = build_bundle(roots=[self.root])
        return self._bundle

    def to_response(self, result, request: Request) -> Response:
        if isinstance(result, Response):
            return result
        if isinstance(result, (VNode, Page)):
            return self.render_page(request, result)
        if result is None:
            return Response(b"", 204, content_type=None)
        if isinstance(result, str):
            return Response(result)
        if isinstance(result, bytes):
            return Response(result, content_type="application/octet-stream")
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[1], int):
            response = self.to_response(result[0], request)
            response.status = result[1]
            return response
        return json_response(result)

    # -- sessions and auth ---------------------------------------------------------------------

    def _local_secret(self) -> str:
        from ._site import inside_site_packages

        path = self.root / ".jongo" / "secret"
        if inside_site_packages(self.root):
            # An installed package (site-packages/acme_tools): never write there. The key lives
            # in memory, so sessions reset on restart, and `jongo doctor` says so (J501).
            self.secret_source = "ephemeral"
            return secrets.token_urlsafe(48)
        self.secret_source = "file"
        try:
            if path.exists():
                existing = path.read_text(encoding="utf-8").strip()
                if existing:
                    return existing
                # An empty file (e.g. a crash mid-write) must never become an empty HMAC
                # key: anyone could then forge session cookies. Replace it.
                path.unlink()
            path.parent.mkdir(parents=True, exist_ok=True)
            secret = secrets.token_urlsafe(48)
            # Create it owner-only from the start: write-then-chmod left a window where the
            # key was readable by other local users (umask 022).
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:  # another process (e.g. a worker) created it just now
                time.sleep(0.05)
                return path.read_text(encoding="utf-8").strip() or secret
            with os.fdopen(fd, "w") as fh:
                fh.write(secret)
            return secret
        except OSError:
            log.warning("couldn't persist a secret key; sessions will reset on restart (set JONGO_SECRET_KEY)")
            self.secret_source = "ephemeral"
            return secrets.token_urlsafe(48)

    def _load_session(self, request: Request):
        token = request.cookies.get(SESSION_COOKIE)
        data = self.signer.loads(token, self.session_max_age) if token else None
        request.session = Session(data if isinstance(data, dict) else {})
        # Snapshot the loaded state so in-place nested mutation (session["x"].append(...))
        # is detected in _finish even though it doesn't set Session.modified.
        request._session_loaded = json.dumps(dict(request.session), sort_keys=True, default=str)

    def _session_changed(self, request: Request) -> bool:
        if request.session.modified:
            return True
        current = json.dumps(dict(request.session), sort_keys=True, default=str)
        return current != getattr(request, "_session_loaded", "{}")

    def _finish(self, request: Request, response: Response):
        # Stop browsers from sniffing a response into a different (executable) type,
        # e.g. an uploaded .txt served from /static rendered as HTML.
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        if self.frame_options:
            # Clickjacking: only the app's own pages may frame it. A header the response set
            # itself (the admin's DENY, an app's own CSP) is kept.
            present = {name.lower() for name in response.headers}
            if "x-frame-options" not in present:
                response.headers["X-Frame-Options"] = self.frame_options
            if "content-security-policy" not in present:
                response.headers["Content-Security-Policy"] = _FRAME_ANCESTORS[self.frame_options]
        if self._session_changed(request):
            if request.session:
                value = self.signer.dumps(dict(request.session))
                if len(value) > 3800:
                    log.warning("session cookie is %d bytes; browsers may drop cookies over 4KB", len(value))
                response.set_cookie(
                    SESSION_COOKIE, value, max_age=self.session_max_age, secure=request.scheme == "https"
                )
            else:
                response.delete_cookie(SESSION_COOKIE)
        mcp_endpoint = self.mcp_path is not None and request.path == self.mcp_path
        if request.cookies.get(CSRF_COOKIE) != request.csrf_token and not mcp_endpoint:  # MCP: no cookies, ever
            response.set_cookie(
                CSRF_COOKIE, request.csrf_token, max_age=365 * 24 * 3600, httponly=False,
                secure=request.scheme == "https",
            )
        # A header value the server can't send would fail after the status line has gone out
        # (a truncated response). Fail here instead, as a proper 500 that names the header.
        response.wsgi_headers()

    def load_user(self, request: Request):
        auth = sys.modules.get("jongo.auth")
        return auth.get_user(request) if auth else None

    def _live_watch(self, request: Request) -> "_LiveWatch":
        """Who a live stream belongs to, and (when a user is signed in) a check that the
        sign-in still holds. The stream re-runs the check as it goes and ends once the
        session is revoked, has expired or the password changed (see ``live.SESSION_CHECK_SECONDS``)."""
        if not request.session.get("_sid"):
            return _LiveWatch()
        try:
            user = request.user  # usually loaded already, by the channel guard
        except Exception:
            log.warning("couldn't load the user for a live stream; it won't be ended on sign-out", exc_info=True)
            return _LiveWatch()
        if user is None:
            return _LiveWatch()
        uid = getattr(user, "pk", None)

        def alive() -> bool:
            current = self.load_user(request)  # the same lookup every request makes
            return current is not None and getattr(current, "pk", None) == uid

        return _LiveWatch({"login_session": getattr(request.login_session, "pk", None), "user": uid}, alive)

    # -- errors ------------------------------------------------------------------------------------

    def http_error(self, request: Request, exc: HTTPError) -> Response:
        headers = {"Allow": ", ".join(exc.allowed)} if getattr(exc, "allowed", None) else {}
        if getattr(exc, "retry_after", None):  # a rate limit: tell well-behaved clients when to come back
            headers["Retry-After"] = str(exc.retry_after)
        route = getattr(request, "route", None)
        # also /_jongo/status/ and //_jongo/status; the other machine-facing endpoints answer in JSON too
        # (the live stream's refusals included, so the browser runtime can read why it was refused)
        is_status = route is not None and route.name in ("_jongo_status", "_jongo_mcp", "_jongo_openapi",
                                                         "_jongo_live")
        if request.path.startswith("/_jongo/rpc/") or is_status:
            code, hint = classify(exc)
            if request.path.startswith("/_jongo/rpc/") and code in _RPC_HINTS and not getattr(exc, "hint", None):
                hint = _RPC_HINTS[code]  # the generic hints are about forms and routes, not server calls
            request.error_code = code
            error = {"type": type(exc).__name__, "message": exc.message, "code": code, "hint": hint,
                     "request_id": getattr(request, "request_id", None)}
            return json_response({"error": error}, exc.status, headers)
        request.error_code = exc.code
        handler = self.error_handlers.get(exc.status)
        if handler is not None:
            try:
                accepts = inspect.signature(handler).parameters
                result = handler(**{k: v for k, v in (("request", request), ("error", exc)) if k in accepts})
                response = self.render_page(request, result) if not isinstance(result, Response) else result
                response.status = exc.status
                response.headers.update(headers)
                return response
            except Exception as inner:  # a broken error handler shouldn't hide the original error
                log.exception("error handler for %s failed", exc.status)
                if self.dev:
                    return self.server_error(request, inner)
        from .errors_page import http_error_page

        if self.dev:  # the code and the hint help the developer; production pages stay plain
            code, hint = classify(exc)
            return Response(http_error_page(exc, request_id=getattr(request, "request_id", None), code=code,
                                            hint=hint), exc.status, headers)
        return Response(http_error_page(exc), exc.status, headers)

    def server_error(self, request: Request, exc: Exception) -> Response:
        rid = getattr(request, "request_id", None)
        is_rpc = request.path.startswith("/_jongo/rpc/")
        code, hint = classify(exc)
        if code == "J000" and is_rpc:
            code, hint = "J407", hint or "the server function's own code raised; see the traceback"
        request.error_code = code
        try:
            self.monitor.record_error(exc, rid=rid, method=request.method, path=request.path, root=self.root,
                                      code=code, hint=hint)
        except Exception:  # the recorder must never turn one error into two
            pass
        jlog.get_logger("http").error("error handling %s %s", request.method, request.full_path, exc_info=exc,
                                      extra=jlog.fields(code=code))
        if is_rpc:
            if self.dev:
                error = {"type": type(exc).__name__, "message": str(exc), "code": code, "hint": hint,
                         "request_id": rid}
                file, line = app_location(exc, self.root)
                if file:
                    error["file"], error["line"] = file, line
                error["traceback"] = "".join(traceback.format_exception(exc))
            else:  # production: no message, no hint, no location — just enough to find it in the log
                error = {"type": type(exc).__name__, "message": "Server error", "code": code, "request_id": rid}
            return json_response({"error": error}, 500)
        handler = self.error_handlers.get(500)
        if handler is not None and not self.dev:
            try:
                return self.to_response(handler(), request)
            except Exception:
                log.exception("500 handler failed")
        from .errors_page import debug_page, http_error_page

        if self.dev:
            return Response(debug_page(exc, request, self.root, code=code, hint=hint, request_id=rid), 500)
        return Response(http_error_page(HTTPError(500), request_id=rid), 500)

    # -- built-in routes -------------------------------------------------------------------------------

    def _install_internal_routes(self):
        app = self

        def asset(content: str, content_type: str, version: str, request: Request) -> Response:
            fresh = request.query.get("v") == version and not app.dev
            cache = "public, max-age=31536000, immutable" if fresh else "no-cache"
            etag = f'"{version}"'
            if request.headers.get("if-none-match") == etag:
                return Response(b"", 304, {"ETag": etag, "Cache-Control": cache}, content_type=None)
            return Response(content, 200, {"ETag": etag, "Cache-Control": cache}, content_type=content_type)

        def app_js(request):
            js, build_hash = app.bundle()
            return asset(js, "application/javascript; charset=utf-8", build_hash, request)

        def app_css(request):
            css = collect_css()
            return asset(css, "text/css; charset=utf-8", hashlib.sha1(css.encode(), usedforsecurity=False).hexdigest()[:10], request)

        def rpc(request, function_id: str):
            fn = SERVER_FUNCTIONS.get(function_id)
            if fn is None:
                raise NotFound(f"no server function {function_id!r}", code="J401")
            try:
                # Only an empty body means "no arguments": `[]`, `null` or `0` is a malformed call (J402).
                payload = request.json if request.body.strip() else {}
            except HTTPError as exc:
                if exc.status != 400:  # too large stays J212
                    raise
                raise HTTPError(400, f"malformed server function call: {exc.message}", code="J402") from None
            if not isinstance(payload, dict):
                raise HTTPError(400, 'malformed server function call: the body must be a JSON object '
                                     '{"args": [...], "kwargs": {...}}', code="J402")
            try:
                result = fn.invoke(request, payload.get("args", []), payload.get("kwargs", {}))
            except HTTPError:
                raise
            except Exception as exc:
                errors = getattr(exc, "errors", None)
                if type(exc).__name__ == "ValidationError" and isinstance(errors, dict):
                    message = "; ".join(str(v) for v in errors.values()) or str(exc)
                    return json_response(
                        {"error": {"type": "ValidationError", "message": message, "errors": errors,
                                   "code": "J304", "hint": exc.hint or hint_for("J304"),
                                   "request_id": request.request_id}}, 400
                    )
                raise
            if isinstance(result, Response):
                location = result.headers.get("Location")
                if location:
                    if not _redirect_allowed(location):
                        shown = location if len(location) <= 60 else location[:60] + "…"
                        raise HTTPError(
                            500, f"server function {function_id} returned redirect({shown!r}); a server call "
                                 "may only redirect to a relative URL or an http(s) one", code="J408",
                            hint="the browser would run a javascript: (or data:) target as script; check a "
                                 "target taken from the request with is_local_url() before redirecting to it",
                        )
                    response = json_response({"redirect": location})
                    response.cookies.extend(result.cookies)
                    return response
                raise HTTPError(500, "server functions can return data or redirect(), not other responses",
                                code="J408")
            return json_response({"ok": result})

        def live(request):
            """Two streams on one route: dev live-reload, and declared channels."""
            channels = live_module.parse_channels(request.query.get("channels"))
            if channels:
                allowed = live_module.authorize(channels, app.channels, request)  # eager: a refusal is a 403
                headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
                if request.method != "GET":  # HEAD: the headers a GET would get, and nothing to subscribe
                    return Response(b"", headers=headers, content_type="text/event-stream")
                live_module.hub.check_capacity()
                watch = app._live_watch(request)

                def stream():
                    # Subscribed only once the server starts sending, so a response that is
                    # never sent (or sent without a body) can't leave a subscriber behind.
                    try:
                        subscriber = live_module.hub.subscribe(allowed, **watch.ids)
                    except live_module.HubFull:
                        yield f"retry: {live_module.FULL_RETRY_MS}\n\n"
                        return
                    try:
                        yield from live_module.event_stream(subscriber, alive=watch.alive)
                    finally:  # the WSGI server closes the iterator when the client goes
                        live_module.hub.unsubscribe(subscriber)

                return Response(stream(), headers=headers, content_type="text/event-stream")

            if not app.dev:
                raise NotFound()

            def reload_stream():
                yield f"retry: 400\ndata: {app.boot_id}\n\n"
                while True:
                    time.sleep(15)
                    yield ": ping\n\n"

            return Response(reload_stream(), headers={"Cache-Control": "no-cache"},
                            content_type="text/event-stream")

        def static(request, path: str):
            if "\x00" in path:
                raise NotFound()
            try:  # an over-long name (ENAMETOOLONG) or an unreadable file is "not found", not a 500
                base = (app.root / "static").resolve()
                target = (base / path).resolve()
                if not target.is_relative_to(base) or not target.is_file():
                    raise NotFound()
                stat = target.stat()
                etag = f'"{int(stat.st_mtime)}-{stat.st_size}"'
                if request.headers.get("if-none-match") == etag:
                    return Response(b"", 304, {"ETag": etag}, content_type=None)
                data = target.read_bytes()
            except (ValueError, OSError):
                raise NotFound() from None
            content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return Response(data, 200, {"ETag": etag, "Cache-Control": "public, max-age=3600"}, content_type)

        self.router.add(Route("/_jongo/app.js", app_js, name="_jongo_js", kind="internal"))
        self.router.add(Route("/_jongo/app.css", app_css, name="_jongo_css", kind="internal"))
        self.router.add(Route("/_jongo/rpc/<path:function_id>", rpc, methods=("POST",), name="_jongo_rpc", kind="internal"))
        self.router.add(Route("/_jongo/live", live, name="_jongo_live", kind="internal"))
        def status_view(request):
            """The live system view as JSON. Open in dev; an admin or the status token in production."""
            from .monitor import status

            if os.environ.get("JONGO_STATUS", "").lower() in ("0", "off", "false", "no"):
                raise NotFound()
            if not app._status_open() and not app._status_allowed(request):
                raise HTTPError(
                    403, "The status endpoint needs a signed-in admin or the status token in production.",
                    code="J508",
                )
            return json_response(status(app), headers={"Cache-Control": "no-store"})

        def openapi_view(request):
            """The OpenAPI document. Open in dev; an admin or the status token in production."""
            from .schema import openapi

            if os.environ.get("JONGO_STATUS", "").lower() in ("0", "off", "false", "no"):
                raise NotFound()
            if not app._status_open() and not app._status_allowed(request):
                raise HTTPError(
                    403, "The OpenAPI document needs a signed-in admin or the status token in production.",
                    code="J508",
                )
            return json_response(openapi(app), headers={"Cache-Control": "no-store"})

        self.router.add(Route(f"{self.static_url}/<path:path>", static, name="static", kind="internal"))
        self.router.add(Route("/_jongo/status", status_view, name="_jongo_status", kind="internal"))
        self.router.add(Route("/_jongo/openapi.json", openapi_view, name="_jongo_openapi", kind="internal"))

    def _status_open(self) -> bool:
        """/_jongo/status needs no credentials in dev mode, unless JONGO_ENV says this is production."""
        from .diagnostics import declared_production

        return self.dev and not declared_production()

    def _status_allowed(self, request: Request) -> bool:
        """Production access to /_jongo/status: an admin session, or ``Bearer $JONGO_STATUS_TOKEN``.

        The token must be at least 16 characters, so an empty or toy value never opens it.
        """
        token = (os.environ.get("JONGO_STATUS_TOKEN") or "").strip()
        supplied = request.headers.get("authorization") or ""
        if len(token) >= 16 and hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
            return True
        try:
            return bool(getattr(request.user, "is_admin", False))
        except Exception:
            return False

    def admin(self, path: str = "/admin", *, models=None, title: str = "Jongo admin"):
        """Mount the generated admin site. Sign in with a user that has ``is_admin=True``."""
        from .admin import Admin

        return Admin(self, path, models=models, title=title)

    def tool(self, fn=None, *, name=None, title=None, description=None, read_only=False, destructive=None,
             idempotent=False, open_world=False, scopes=(), login_required=False, admin_required=False,
             rate_limit=None, surfaces=("mcp", "cli", "agent"), confirm=None, examples=(), output=True, timeout=None,
             max_output=None, on_overflow="error", untrusted=None, audit_args="digest"):
        """Mark a function as a tool for AI agents: an MCP tool and a command of the app's CLI.

        Nothing is a tool unless it is marked. On a ``@server`` function (put ``@app.tool``
        on top) the browser, MCP and the CLI share the one function and its guards; on a
        plain function it is reachable by agents and the CLI only. Every call goes through
        :func:`jongo.tools.run_tool`: scopes, guards, rate limit, argument checks, output check.

        Parameters:
            name: the tool's name (default: the function's): lowercase, digits and ``_``.
            title, description: shown to agents (default description: the docstring). Both
                must be text written in the source, never built from data.
            read_only: the tool changes nothing (implies not destructive).
            destructive: whether it destroys data. Unstated on a tool that isn't read-only
                counts as destructive (MCP's own default) and ``jongo check`` reports ``J426``.
                The CLI refuses a destructive command without ``--yes`` off a terminal.
            idempotent, open_world: the other two MCP annotations.
            scopes: what an MCP token must hold to see and call it (all of them).
            login_required, admin_required, rate_limit: as on ``@server``, for a plain
                function. On a ``@server`` function say them once, on ``@server`` (``J423``).
            surfaces: ``"mcp"``, ``"cli"`` and/or ``"agent"`` (an in-app agent, and :meth:`tool_schemas`).
            confirm: the CLI's question before a destructive call; ``{param}`` is filled in.
            examples: argument dicts, shown in help and the manifest and checked by ``jongo check``.
            output: True derives ``outputSchema`` from the return annotation, False omits it,
                a dict is used as given. Results are checked against it (``J425``).
            timeout: seconds the call may take (default: the app's ``tool_timeout``, 60). Past
                it the caller gets ``J455`` and ``ctx.cancelled`` turns true.
            max_output: bytes the encoded result may take (default: the app's
                ``tool_max_output``, 1 MiB); more is ``J456``, or with ``on_overflow="truncate"``
                a str is cut (a list loses its last items) and the result is marked truncated.
            untrusted: whether results carry content from outside the server's control (an
                issue's text, a web page): marked ``_meta["jongo/untrusted"]`` over MCP and
                ``"untrusted": true`` in the CLI envelope, so a client can treat it as data, not
                instructions. Default: True for ``open_world=True`` tools. ``"wrap"`` also puts
                boundary lines around the text. ``jongo.guard.untrusted(value)`` marks one
                result at run time. A marker is advice to the model, not a guarantee.
            audit_args: what the audit log keeps of the arguments: ``"digest"`` (a sha256 and the
                keys, the default) or ``"redacted"`` (the values too, redacted and cut to 500
                characters each).

        A parameter named ``ctx`` receives a :class:`jongo.tools.ToolContext` (progress,
        logging, cancellation, ``dry_run``); one named ``request`` receives the request.

        Example::

            @app.tool(destructive=True, idempotent=True, scopes=["notes:delete"],
                      confirm="Delete note {note}?")
            def delete_note(note: Note) -> bool:
                \"\"\"Delete a note permanently.\"\"\"
                note.delete()
                return True
        """
        from .tools import define_tool

        def decorator(f):
            return define_tool(self, f, name=name, title=title, description=description, read_only=read_only,
                               destructive=destructive, idempotent=idempotent, open_world=open_world, scopes=scopes,
                               login_required=login_required, admin_required=admin_required, rate_limit=rate_limit,
                               surfaces=surfaces, confirm=confirm, examples=examples, output=output, timeout=timeout,
                               max_output=max_output, on_overflow=on_overflow, untrusted=untrusted,
                               audit_args=audit_args)

        return decorator(fn) if fn is not None else decorator

    def resource(self, uri: str, *, name=None, title=None, description=None, mime_type=None, scopes=(),
                 login_required=False, admin_required=False, list=None, timeout=None,  # noqa: A002
                 max_output=None, untrusted=True):
        """Declare an MCP resource: app data an agent can read by URI.

        A URI without braces is a fixed resource (``resources/list``); ``{name}`` variables
        make a template (``resources/templates/list``), each variable one path segment,
        percent-decoded and checked against the parameter's type hint. The function returns
        text (``str``), bytes (sent as base64) or JSON-able data.

        Parameters:
            uri: e.g. ``"notes://recent"`` or ``"notes://note/{note_id}"``. The schemes
                ``jongo``, ``file``, ``http`` and ``https`` are refused (``J428``).
            mime_type: default ``application/json`` for data, ``text/plain`` for text.
            scopes: what an MCP token must hold to see and read it.
            list: for a template, a function returning the concrete resources (dicts with
                ``uri``, ``name`` and optionally ``title``/``description``) to list.
            timeout, max_output: as on ``@app.tool`` (default: the app's tool limits).
            untrusted: resource contents are marked untrusted (``_meta["jongo/untrusted"]``)
                unless this is False.

        Example::

            @app.resource("notes://note/{note_id}", scopes=["notes:read"])
            def note_resource(note_id: int) -> dict:
                \"\"\"One note by id.\"\"\"
                return Note.get(id=note_id).to_dict()
        """
        from .tools import define_resource

        def decorator(f):
            return define_resource(self, f, uri, name=name, title=title, description=description,
                                   mime_type=mime_type, scopes=scopes, login_required=login_required,
                                   admin_required=admin_required, list=list, timeout=timeout, max_output=max_output,
                                   untrusted=untrusted)

        return decorator

    def prompt(self, fn=None, *, name=None, title=None, description=None, scopes=()):
        """Declare an MCP prompt: a message template an agent's user can pick.

        Every parameter is a ``str`` (MCP prompt arguments are text), optionally with a
        default. Return a ``str`` (one user message) or a list of ``{"role": "user" |
        "assistant", "content": str}``.

        Example::

            @app.prompt
            def summarise_notes(topic: str, tone: str = "neutral") -> str:
                \"\"\"Summarise the notes about a topic.\"\"\"
                return f"Read notes://recent, then summarise what they say about {topic}."
        """
        from .tools import define_prompt

        def decorator(f):
            return define_prompt(self, f, name=name, title=title, description=description, scopes=scopes)

        return decorator(fn) if fn is not None else decorator

    # -- capabilities: what tools may reach ------------------------------------------------------------

    #: Strict mode by default: False on an ordinary app (its tools are not watched); True on a ToolServer.
    default_strict = False
    #: True on a :class:`jongo.ToolServer` (a standalone MCP server and CLI, no web app).
    tool_server = False

    @property
    def policy(self):
        """The :class:`jongo.guard.Policy` built from this app's declarations."""
        if self._policy is None:
            from .guard import Policy

            self._policy = Policy(enforce="strict" if self.default_strict else "helpers")
        return self._policy

    def _declaring(self, what: str) -> None:
        from .tools import in_tool_call

        if in_tool_call():
            raise JongoError(f"app.{what}() is a declaration: call it at module level, not inside a tool call",
                             code="J440", hint="declare upstreams, files, programs and secrets once, when the module "
                                               "loads, and use the returned helper inside the tool")

    def capabilities(self, *, strict: bool | None = None) -> None:
        """Say how the app's tools are held to their declarations.

        ``strict=True`` installs the tripwire when a surface starts (an audit hook that refuses,
        during a tool call, connections, programs and file writes nothing declares; a tripwire,
        not a sandbox). ``strict=False`` relies on the guard helpers alone. The default is
        strict on a :class:`jongo.ToolServer` and not on an ordinary app. Call it once (J423).

        Example::

            app.capabilities(strict=True)
        """
        self._declaring("capabilities")
        if self._capabilities_declared:
            raise JongoError("app.capabilities() was called twice", code="J423",
                             hint="say it once, next to the other declarations")
        self._capabilities_declared = True
        if strict is not None:
            self.policy.enforce = "strict" if strict else "helpers"

    def secret(self, name: str, *, required: bool = True, min_length: int = 8):
        """A secret the tools need, read from the environment variable ``name`` (or the file named
        by ``NAME_FILE``). Returns a :class:`jongo.guard.Secret`: ``.reveal()`` gives the value;
        it never prints, and its value is scrubbed from every result, error, log and audit
        record (``[secret:NAME]``). The name (never the value) is listed in the manifest, so
        ``mcp install`` and ``doctor`` know about it. A missing required secret is ``J453``.

        Example::

            token = app.secret("ACME_API_TOKEN")
        """
        from .guard import GuardError, Secret, to_error

        self._declaring("secret")
        try:
            secret = Secret(name, required=required, min_length=min_length)
        except GuardError as exc:
            raise to_error(exc) from None
        self.policy.secrets[name] = secret
        return secret

    def upstream(self, name: str, base_url: str, *, bearer=None, headers: dict | None = None, basic=None,
                 timeout: float = 30.0, max_response_bytes: int = 1_048_576, max_request_bytes: int = 1_048_576,
                 redirects: int = 0, allow_private: bool = False, allow_http: bool = False,
                 ca_file: str | None = None):
        """Declare an HTTP API the tools call, and get the client for it (a :class:`jongo.guard.Upstream`).

        Its origin becomes the only one the guard lets the tools reach (plus any other
        ``app.upstream``). Credentials are injected by name (``bearer=app.secret("X")``,
        ``headers={"X-Api-Key": secret}``, ``basic=(user, secret)``) and sent only to this
        origin. ``upstream.get("/issues/{id}", id=7)`` encodes each path variable as one
        segment. Not followed unless ``redirects=N``; private and loopback addresses need
        ``allow_private=True``, plain http ``allow_http=True`` (``jongo check`` lists both).

        Example::

            acme = app.upstream("acme", "https://api.acme.com/v1", bearer=app.secret("ACME_API_TOKEN"))
            acme.get("/issues/{id}", id=7).json()
        """
        from .guard import GuardError, Upstream, to_error

        self._declaring("upstream")
        if name in self.upstreams:
            raise JongoError(f"two upstreams are called {name!r}", code="J423")
        try:
            client = Upstream(self.policy, name, base_url, bearer=bearer, headers=headers, basic=basic,
                              timeout=timeout, max_response_bytes=max_response_bytes,
                              max_request_bytes=max_request_bytes, redirects=redirects, allow_private=allow_private,
                              allow_http=allow_http, ca_file=ca_file)
        except GuardError as exc:
            raise to_error(exc) from None
        self.upstreams[name] = client
        return client

    def files(self, name: str, path, *, write: bool = False, max_bytes: int = 1_048_576, symlinks: bool = False,
              create: bool = False):
        """Declare a directory the tools may use, and get it (a :class:`jongo.guard.Root`).

        Read-only unless ``write=True``. Names are relative (``data.read_text("notes/a.md")``);
        ``..``, absolute paths, links (unless ``symlinks=True``) and special files are refused.

        Example::

            data = app.files("data", "~/acme-data")
            data.read_text("notes/today.md")
        """
        from .guard import GuardError, Root, to_error

        self._declaring("files")
        if name in self.file_roots:
            raise JongoError(f"two file roots are called {name!r}", code="J423")
        try:
            root = Root(name, path, write=write, max_bytes=max_bytes, symlinks=symlinks, create=create)
        except GuardError as exc:
            raise to_error(exc) from None
        self.file_roots[name] = root
        self.policy.roots[name] = root
        return root

    def program(self, name: str, path: str | None = None):
        """Declare a program the tools may run, and get it (a :class:`jongo.guard.Program`).

        It is found once (``shutil.which``, or the absolute ``path``) and pinned to that path.
        ``.run(*args)`` takes a list (never a shell), with a timeout, capped output and a
        rebuilt environment.

        Example::

            git = app.program("git")
            git.run("log", "-n", "5").stdout
        """
        from .guard import GuardError, Program, to_error

        self._declaring("program")
        try:
            program = Program(self.policy, name, path)
        except GuardError as exc:
            raise to_error(exc) from None
        self.programs[name] = program
        return program

    # -- the audit log -----------------------------------------------------------------------------

    @property
    def audit_log(self):
        """The :class:`jongo.audit.AuditLog` tool calls are recorded in, or None when auditing is off."""
        from .audit import audit_log_for

        return audit_log_for(self)

    @property
    def audit_path(self) -> str | None:
        """Where audit records go (a path, ``"-"`` for stderr), or None."""
        log = self.audit_log
        return log.path if log is not None else None

    def set_audit_log(self, path) -> None:
        """Record every tool call, resource read and prompt in ``path`` (``"-"``: stderr; None: off)."""
        from .audit import AuditLog

        previous = getattr(self, "_audit_log", None)
        if previous is not None:
            previous.close()
        self._audit_log = AuditLog(path)

    def cli(self, name: str | None = None, *, tools=None, version: str | None = None):
        """The app's agent CLI: every tool marked with ``@app.tool`` as a command.

        The returned object is the console-script entry point: put it in a module variable
        and name it in ``pyproject.toml``. ``jongo cli`` runs the same commands for any app
        without installing anything. The conventions (JSON on a pipe, the exit statuses,
        ``--dry-run``, ``--yes``, ``--url``) are described in :mod:`jongo.agentcli`.

        Parameters:
            name: the program's name, used in help and examples (default: the app's name).
            tools: narrow which marked tools become commands (functions or names).
            version: the program's version, for ``version`` and the manifest.

        Example::

            cli = app.cli(name="notes", version="1.0.0")
            # pyproject.toml:
            #   [project.scripts]
            #   notes = "app:cli"
            # then:  notes list-notes --status all
        """
        from .agentcli import AgentCli

        entry = AgentCli(self, name=name, tools=tools, version=version)
        #: The CLI ``app.cli()`` made (``jongo.testing.run_cli`` and ``describe`` use it).
        self.cli_entry = entry
        return entry

    def mcp(self, path: str = "/_jongo/mcp", *, tools=None, act_as=None, tokens=None, auth=None, dev_tools=None,
            rate_limit=None, page_size: int = 100, instructions: str | None = None, name: str | None = None):
        """Mount an MCP endpoint (Streamable HTTP), so AI agents can use the running app.

        Until this is called the app has no MCP endpoint. It offers the app's marked tools,
        resources and prompts (``@app.tool``, ``@app.resource``, ``@app.prompt``) to callers
        holding their scopes; see :mod:`jongo.mcp`. ``jongo mcp serve`` serves the same over
        stdio without touching the app's code.

        Parameters:
            path: where to mount it.
            tools: unmarked ``@server`` functions to offer as well (0.6.0): a list of the
                functions, or ``"all"``. ``None`` (the default) offers the marked tools only.
            act_as: who a call runs as when the token names no user: a user, or
                ``act_as(request) -> User | None``. Default anonymous, so ``login_required``
                tools refuse (``J208``). A cookie never decides it.
            tokens: ``{ENV_VAR_NAME: {"scopes": [...], "user": username}}``. The key is the
                NAME of an environment variable that holds the token (16+ characters); the
                secret never goes in the source. ``JONGO_MCP_TOKEN`` keeps working, with every scope.
            auth: ``auth(request, token) -> jongo.tools.Principal | None`` for tokens kept
                elsewhere (the app's own table, OAuth introspection).
            dev_tools: the ``jongo_*`` tools: ``None`` offers them to a token holding
                ``jongo:dev`` (``JONGO_MCP_TOKEN`` does), ``True`` to everyone, ``False`` never.
            rate_limit: a cap on the endpoint per caller and address, e.g. ``"120/minute"``.
            page_size: list page size; instructions: the server instructions for clients.

        Access: under ``jongo dev``, this machine only (as ``localhost``/``127.0.0.1``) without a
        token. Otherwise a bearer token is required: no token, or a wrong one, is a 401 with
        ``WWW-Authenticate`` (``J420``); a browser ``Origin`` from another site is a 403.

        Returns:
            The :class:`jongo.mcp.McpServer`.

        Example::

            app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read", "notes:write"], "user": "agent"}},
                    rate_limit="120/minute")
            # then:  claude mcp add --transport http notes https://example.com/_jongo/mcp \\
            #            --header "Authorization: Bearer ${NOTES_AGENT_TOKEN}"
        """
        from .mcp import McpServer

        server = McpServer(self, tools=tools, act_as=act_as, tokens=tokens, auth=auth, dev_tools=dev_tools,
                           rate_limit=rate_limit, page_size=page_size, instructions=instructions, name=name)
        server.path = path
        self.mcp_server = server
        self.mcp_path = path
        self.router.add(Route(path, server.http, methods=("GET", "POST", "DELETE"), name="_jongo_mcp",
                              kind="internal", options={"csrf": False}))
        return server

    def agent(self, name: str, *, instructions: str, tools=(), model=None, handoffs=(), max_steps: int = 8,
              token_budget: int | None = None, description: str = "", output=None,
              max_output_tokens: int = 16000, scopes=None, read_only: bool = False, approve=None,
              needs_approval=None, max_tool_calls: int = 32, cost_budget: float | None = None,
              time_budget: float | None = None, rate_limit=None):
        """Declare an agent that runs inside the app, with ``@server`` functions as its tools.

        Parameters:
            name: letters, digits and underscores; it names the agent as a tool and in results.
            instructions: the system prompt.
            tools: the allowlist: ``@app.tool`` and ``@server`` functions (the objects, or
                their names) and other agents or swarms. A tool call goes through the pipeline
                an MCP or CLI call goes through (scopes, guards, rate limit, typed arguments,
                time and output limits, the audit log); an agent in the list becomes a tool
                that takes ``input``.
            model: ``"claude-opus-5-5"``, ``"openai/gpt-5.6-terra"``, ``"ollama/llama3"``,
                ``"<registered provider>/<id>"``, or a provider object. ``None`` reads
                ``JONGO_AGENT_MODEL``; with neither, a run raises ``J431``.
            handoffs: agents (or their names) this one may hand the conversation to; each
                becomes a tool ``transfer_to_<name>``.
            max_steps: the most model calls one run makes, handoffs included.
            token_budget: the most tokens (input plus output) a run and everything under
                it may use. ``None`` is no limit of its own; a caller's budget still applies.
            description: what the agent is for, shown to an agent that can call or hand
                off to it.
            output: a type the final answer must match (``dict``, a dataclass, a
                ``TypedDict``...). The answer is parsed as JSON and checked as a ``@server``
                argument is; ``result.output`` is then data, not text.
            max_output_tokens: the cap on one model reply.
            scopes: the scopes its tool calls hold. ``None``: those its ``@app.tool`` tools
                need. A run started by an MCP client holds no scope the client doesn't.
            read_only: refuse (``J430``) any tool that isn't ``@app.tool(read_only=True)``.
            approve: ``fn(call) -> True`` asked before a call that needs approval runs;
                ``call`` has ``agent``, ``tool``, ``arguments`` (validated), ``destructive``
                and ``user``. Anything but ``True`` refuses it (``J476``, told to the model).
            needs_approval: ``"destructive"`` (the default when ``approve`` is given),
                ``"all"``, or a list of tool names.
            max_tool_calls: the most tool calls one run makes.
            cost_budget: the most dollars a run and everything under it may spend, priced
                from ``app.agent_prices``.
            time_budget: the most seconds a run may take, model calls included.
            rate_limit: runs per user (or address), e.g. ``"10/minute"``.

        Returns:
            The :class:`jongo.agents.Agent`. ``agent.run(input, request=request)`` runs it.

        Raises:
            JongoError: ``J430`` for a tool that isn't a ``@server`` function or an agent,
                a name already used, or a parameter out of range.

        Example::

            support = app.agent("support", instructions="Answer questions about orders.",
                                tools=[find_order], model="claude-opus-5-5")
            result = support.run("Where is order 12?", request=request)
        """
        from .agents import Agent

        return Agent(self, name, instructions=instructions, tools=tools, model=model, handoffs=handoffs,
                     max_steps=max_steps, token_budget=token_budget, description=description, output=output,
                     max_output_tokens=max_output_tokens, scopes=scopes, read_only=read_only, approve=approve,
                     needs_approval=needs_approval, max_tool_calls=max_tool_calls, cost_budget=cost_budget,
                     time_budget=time_budget, rate_limit=rate_limit)

    def swarm(self, name: str, shape: str | None = None, *, token_budget: int | None = None, concurrency: int = 4,
              description: str = "", cost_budget: float | None = None, time_budget: float | None = None,
              max_tool_calls: int | None = None, **options):
        """Declare a swarm: several agents on one job, under one token budget and a concurrency cap.

        Parameters:
            name: as for :meth:`agent`.
            shape: optional. ``"map"``, ``"parallel"``, ``"vote"``, ``"refine"``,
                ``"orchestrate"`` or ``"route"``, with that method's agents as keyword arguments, makes
                the swarm one callable: ``swarm.run(input)``, a tool for an agent, a tool
                for ``app.mcp(tools=[swarm])``. Without it, call the methods yourself.
            token_budget: the most tokens one call of the swarm may use, across every
                worker, every agent they call, and the reduce/judge/critic steps.
            concurrency: how many workers run at once (at most 16).
            cost_budget, time_budget, max_tool_calls: bounds on the whole call, shared by
                every worker as ``token_budget`` is (see :meth:`agent`).
            description: what the swarm is for, when it is offered as a tool.

        Returns:
            The :class:`jongo.agents.Swarm`.

        Example::

            digest = app.swarm("digest", token_budget=200_000, concurrency=4)
            result = digest.map(summariser, tickets, reduce=editor)

            panel = app.swarm("panel", "vote", agents=[a, b, c], judge=chair)
            panel.run("Is this refund request valid? ...")
        """
        from .agents import Swarm

        return Swarm(self, name, shape, token_budget=token_budget, concurrency=concurrency,
                     description=description, cost_budget=cost_budget, time_budget=time_budget,
                     max_tool_calls=max_tool_calls, **options)

    def tool_schemas(self, tools=None, *, format: str = "anthropic", scopes=None) -> list[dict]:
        """The app's tools for a model loop you run with your own SDK client.

        ``format`` is ``"anthropic"``, ``"openai"`` or ``"mcp"``. See
        :func:`jongo.agents.tool_schemas`; run what the model asks for with
        :meth:`execute_tool_call`.

        Example::

            tools = app.tool_schemas(format="openai")
        """
        from .agents import tool_schemas

        return tool_schemas(self, tools, format=format, scopes=scopes)

    def execute_tool_call(self, call, *, tools=None, user=None, request=None, scopes=None, approve=None,
                          needs_approval=None, format: str | None = None) -> dict:
        """Run one tool call from your own model loop through the checks every tool call gets.

        Returns the provider's tool-result shape; never raises for what the model did. See
        :func:`jongo.agents.execute_tool_call`.

        Example::

            result = app.execute_tool_call(block, user=request.user)   # an Anthropic tool_use block
        """
        from .agents import execute_tool_call

        return execute_tool_call(self, call, tools=tools, user=user, request=request, scopes=scopes,
                                 approve=approve, needs_approval=needs_approval, format=format)

    def agent_provider(self, name: str, provider):
        """Register a model provider under ``name``; agents then use ``model="name/model-id"``.

        ``provider`` is an object with ``complete(request)`` or a function taking the
        request: a dict with ``model``, ``system``, ``messages``, ``tools``, ``max_tokens``
        and ``agent``. It returns a :class:`jongo.agents.ModelReply`, a dict with
        ``text``/``tool_calls``/``input_tokens``/``output_tokens``, or a string. Registering
        ``"anthropic"``, ``"openai"`` or ``"ollama"`` replaces the built-in one.

        Example::

            from jongo.agents import OpenAIProvider

            app.agent_provider("local", OpenAIProvider(base_url="http://localhost:8000/v1"))
            app.agent("helper", instructions="...", model="local/qwen3")
        """
        from .agents import _as_provider, _check_name

        self.agent_providers[_check_name("provider", name)] = _as_provider(provider, f"app.agent_provider({name!r})")
        return provider

    # -- running ----------------------------------------------------------------------------------------

    def check(self) -> None:
        """Compile every component now so errors surface at startup instead of first request."""
        from .compiler.bundle import check_syntax

        self._bundle = None
        check_syntax(self.bundle()[0])  # node --check, when node is installed

    def check_agents(self) -> None:
        """Raise ``J430`` if an agent hands off to an agent that was never declared.

        Tools are checked where an agent is declared; a handoff may name an agent declared
        further down the file, so it can only be checked once the module has loaded.
        ``jongo dev`` and ``jongo run`` call this at start-up, and ``jongo check`` reports
        the same problem as data.
        """
        for agent in self.agents.values():
            agent._toolset(strict=True)

    def run(self, host: str = "127.0.0.1", port: int = 8000, **kwargs):
        from .server import serve

        serve(self, host=host, port=port, **kwargs)

    def test_client(self):
        from .testing import TestClient

        return TestClient(self)
