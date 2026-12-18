"""An MCP server for the app: its marked tools, resources and prompts, and the developer's own tools.

The Model Context Protocol is how agents such as Claude Code discover and call tools. Two
kinds of server come from one class:

**The app's own server**, for its users' agents. It offers what the app marks with
``@app.tool``, ``@app.resource`` and ``@app.prompt`` (nothing else: default deny)::

    jongo mcp serve app.py              # over stdio
    app.mcp(tokens={...})               # POST /_jongo/mcp on the running server (Streamable HTTP)

**The developer server**, for the coding agent working ON the app (0.6.0)::

    jongo mcp                           # stdio: the jongo_* tools, every @server function, the marked tools
    claude mcp add myapp -- jongo mcp

The ``jongo_*`` tools (context, describe, check, doctor, explain, status, openapi, get) are
the same reports as the CLI commands. Over HTTP they are offered to a token holding the
scope ``jongo:dev`` (which ``*``, the scope of ``JONGO_MCP_TOKEN``, includes).

**Protocol revisions.** The server speaks 2026-07-28 (stateless: every request carries its
version in ``_meta``, ``server/discover`` replaces the handshake) and, for clients that still
open with ``initialize``, 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05. Each message is
answered in the era it was sent in.

A failed call comes back as a tool error carrying the Jongo error code and hint, so the
agent can run ``jongo_explain`` on it (or ``jongo explain`` the code).

**Who may connect over HTTP.** The endpoint doesn't exist until ``app.mcp()`` is called.
Under ``jongo dev`` it accepts connections from this machine only, addressed as
``localhost`` or ``127.0.0.1``. Otherwise it requires a bearer token: ``JONGO_MCP_TOKEN``
(every scope) or one named in ``app.mcp(tokens=...)`` (its scopes). A request carrying a
browser ``Origin`` from another site, or (in dev) a ``Host`` that isn't this machine, is
refused (``J420``): together those stop a web page from reaching a local server, directly or
by DNS rebinding.
"""
from __future__ import annotations

import base64
import contextvars
import hashlib
import hmac
import itertools
import json
import os
import sys
import threading
import urllib.parse
from typing import Any

from .errors import HTTPError, JongoError, hint_for
from .http import _LOCAL_NAMES, _hostname, loads_bounded
from .tools import (LOCAL, Principal, ToolContext, audit_surface, failure, implicit_tool, local_request, resolve_user,
                    run_tool)

__all__ = ["McpServer", "serve_stdio", "definitions", "PROTOCOL_VERSIONS", "MODERN_VERSIONS"]

#: Revisions reached through the ``initialize`` handshake, newest first. A client asking for
#: one of them gets it; any other request is answered with the newest.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: Revisions where every request carries its own version (no handshake, no session).
MODERN_VERSIONS = ("2026-07-28",)

PV_META = "io.modelcontextprotocol/protocolVersion"
CAPS_META = "io.modelcontextprotocol/clientCapabilities"
LOG_META = "io.modelcontextprotocol/logLevel"
SERVER_META = "io.modelcontextprotocol/serverInfo"

#: The longest page body ``jongo_get`` returns, in characters.
MAX_BODY = 20_000
#: How long a production client may cache a list (``ttlMs``); 0 in dev, where a reload changes it.
LIST_TTL_MS = 300_000

_PARSE_ERROR, _INVALID_REQUEST, _METHOD_NOT_FOUND, _INVALID_PARAMS, _INTERNAL = -32700, -32600, -32601, -32602, -32603
_HEADER_MISMATCH, _UNSUPPORTED_VERSION, _RESOURCE_NOT_FOUND = -32020, -32022, -32002
#: The HTTP status for a JSON-RPC error in a 2026-07-28 exchange.
_MODERN_STATUS = {_PARSE_ERROR: 400, _INVALID_REQUEST: 400, _INVALID_PARAMS: 400, _HEADER_MISMATCH: 400,
                  _UNSUPPORTED_VERSION: 400, _METHOD_NOT_FOUND: 404}
_LISTS = ("tools/list", "resources/list", "resources/templates/list", "prompts/list")
_NAME_BEARING = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}

_NO_ARGS = {"type": "object", "properties": {}, "additionalProperties": False}
_LOOPBACK = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
#: Every configured token is compared with this, all of them on every request (no early exit).
_compare = hmac.compare_digest
#: The shortest token ever accepted; a shorter one is ignored (and ``jongo doctor`` says so, J514).
MIN_TOKEN = 16
_ENV_NAME = __import__("re").compile(r"[A-Z][A-Z0-9_]*")


class _RpcError(Exception):
    """A JSON-RPC protocol error (as opposed to a tool that ran and failed)."""

    def __init__(self, number: int, message: str, code: str | None = None, data: dict | None = None):
        super().__init__(message)
        self.number = number
        self.message = message
        self.code = code
        self.data = data


class _Call:
    """One message being handled: its era, how it arrived, who sent it and the way back."""

    __slots__ = ("era", "version", "transport", "principal", "request", "emit", "cancel", "progress_token",
                 "log_level", "headers", "dry_run", "set_level")

    def __init__(self, *, transport: str, principal: Principal, request=None, emit=None, cancel=None, headers=None):
        self.era = "legacy"
        self.version: str | None = None
        self.transport = transport
        self.principal = principal
        self.request = request
        self.emit = emit
        self.cancel = cancel if cancel is not None else threading.Event()
        self.progress_token = None
        self.log_level: str | None = None
        self.headers = headers  # lowercase name -> value, for an HTTP request
        self.dry_run = False    # tools/call with _meta["jongo/dryRun"]: validate and check, don't run
        self.set_level = None   # legacy stdio: where logging/setLevel stores the connection's level


#: The stdio connection a message arrived on (its transport, principal, writer and log level),
#: so ``serve_stdio`` can go through the public ``McpServer.handle(message)``.
_CHANNEL: contextvars.ContextVar = contextvars.ContextVar("jongo_mcp_channel", default=None)


def _decode_header(value: str | None) -> str | None:
    """An ``Mcp-Name`` value: verbatim, or the ``=?base64?...?=`` form decoded (None if malformed)."""
    if value is None or not (value.startswith("=?base64?") and value.endswith("?=")):
        return value
    payload = value[len("=?base64?"):-2]
    try:
        decoded = base64.b64decode(payload, validate=True)
        if base64.b64encode(decoded).decode("ascii") != payload:
            return None
        return decoded.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None


def _encode_cursor(offset: int, fingerprint: str) -> str:
    raw = json.dumps({"o": offset, "f": fingerprint}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _fingerprint(names) -> str:
    return hashlib.sha256("\x00".join(names).encode("utf-8")).hexdigest()[:12]


def tool_names(functions) -> dict:
    """``@server`` functions by the tool name each gets: its own name, qualified when two share one.

    MCP and in-app agents (:mod:`jongo.agents`) name tools the same way.
    """
    chosen = list(functions)
    counts: dict[str, int] = {}
    for fn in chosen:
        counts[fn.fn.__name__] = counts.get(fn.fn.__name__, 0) + 1
    out = {}
    for fn in sorted(chosen, key=lambda f: f.id):
        name = fn.fn.__name__
        if counts[name] > 1 or name.startswith("jongo_"):  # two modules, one name: qualify both
            name = fn.id.replace(".", "_")
        out[name[:64]] = fn
    return out


def tool_description(fn) -> str:
    """What a model is told a ``@server`` function does: its docstring, then who may call it."""
    doc = (fn.fn.__doc__ or "").strip()
    notes = []
    if fn.admin_required:
        notes.append("Admins only.")
    elif fn.login_required:
        notes.append("Requires a signed-in user.")
    if fn.rate_limit is not None:
        notes.append(f"Rate limit: {fn.rate_limit}.")
    return " ".join(part for part in (doc or f"The app's server function {fn.id}.", *notes) if part)


def invoke_function(function, arguments: dict, request):
    """Call a ``@server`` function as a tool: the door a browser call goes through.

    ``request.user`` is who the call runs as. Arguments are validated against the hints,
    ``login_required``/``admin_required`` are enforced and rate limits are counted, by
    :meth:`jongo.rpc.ServerFunction.invoke`. Returns JSON-able data.
    """
    from .http import Response
    from .vdom import to_json_data

    result = function.invoke(request, [], arguments)
    if isinstance(result, Response):
        location = result.headers.get("Location")
        if location:
            return {"redirect": location}
        raise HTTPError(500, "server functions can return data or redirect(), not other responses",
                        code="J408")
    return to_json_data(result, f"{function.fn.__name__}() result")


def tool_failure(app, exc: Exception, detail: bool, *, method: str = "MCP", path: str = "/_jongo/mcp") -> dict:
    """A failed tool call as an MCP tool result: the Jongo code and hint, never a traceback in the text.

    ``detail`` says whether an exception from the app's own code may be described (dev
    mode); without it the caller is told ``Server error``, as a browser would be.
    """
    code, hint = classify(exc)
    expected = isinstance(exc, HTTPError) or type(exc).__name__ == "ValidationError"
    if code == "J000":
        code, hint = "J407", hint_for("J407")
    error: dict[str, Any] = {"code": code, "type": type(exc).__name__}
    if expected or detail:
        error["message"] = getattr(exc, "message", None) if isinstance(getattr(exc, "message", None), str) \
            else str(exc)
        error["hint"] = hint
    else:  # production, and the app's own code raised: say no more than a browser would be told
        error["message"] = "Server error"
    errors = getattr(exc, "errors", None)
    if isinstance(errors, dict):
        error["errors"] = {str(k): str(v) for k, v in errors.items()}
    if isinstance(exc, HTTPError):
        error["status"] = exc.status
    if getattr(exc, "retry_after", None):
        error["retry_after"] = exc.retry_after
    if detail and not expected:
        file, line = app_location(exc, app.root)
        if file:
            error["file"], error["line"] = file, line
        error["traceback"] = "".join(traceback.format_exception(exc))[-4000:]
    error["explain"] = f"jongo explain {code}"
    if not expected:
        try:
            app.monitor.record_error(exc, rid=None, method=method, path=path, root=app.root, code=code, hint=hint)
        except Exception:
            pass
    text = f"[{code}] {error['message']}" + (f"\nhint: {error['hint']}" if error.get("hint") else "")
    return {"content": [{"type": "text", "text": text}], "structuredContent": {"error": error}, "isError": True}


class McpServer:
    """The MCP face of one app: its tool list, and the handler for each JSON-RPC message.

    You rarely build one yourself: ``jongo mcp``, ``jongo mcp serve`` and ``app.mcp()`` do.
    It is public so a test (or another transport) can drive it directly.

    Parameters:
        app: the Jongo app.
        tools: which unmarked ``@server`` functions to expose as well, as in 0.6.0: ``"all"``,
            a list of the functions, or ``None`` for none. Functions marked with
            ``@app.tool`` are always offered (to a caller holding their scopes).
        act_as: who a tool call runs as when the caller names no user: a callable
            ``act_as(request) -> User | None``, a user, or ``None`` for anonymous.
        detail: include exception messages, file and line in tool errors when the app's own
            code raises. Defaults to dev mode (and never when ``JONGO_ENV=production``).
        principal: who a stdio or in-process caller is (default: every scope, anonymous).
        tokens: bearer tokens for HTTP, ``{ENV_VAR_NAME: {"scopes": [...], "user": name}}``:
            each key names an environment variable holding the secret, never the secret.
            ``JONGO_MCP_TOKEN`` keeps working and holds every scope.
        auth: ``auth(request, token) -> Principal | None``, for tokens kept elsewhere (the
            app's own table, RFC 7662 introspection). Called only when no configured token matches.
        rate_limit: a cap on the HTTP endpoint per caller and address, on top of each tool's own.
        dev_tools: the ``jongo_*`` tools and ``jongo://`` resources: ``None`` offers them to a
            principal holding ``jongo:dev``, ``True`` to everyone, ``False`` to nobody.
        read_only: offer only read-only tools (the ``jongo_*`` tools and tools marked
            ``read_only=True``).
        page_size: list page size (1 to 1,000).
        instructions: the server instructions sent to clients.

    Example::

        server = McpServer(app, tools="all")
        server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        server.call("add_todo", {"title": "Write docs"})    # -> {"content": [...], "isError": False, ...}
    """

    def __init__(self, app, *, tools="all", act_as=None, detail: bool | None = None, principal: Principal | None = None,
                 dev_tools: bool | None = None, read_only: bool = False, page_size: int = 100,
                 instructions: str | None = None, name: str | None = None, tokens: dict | None = None, auth=None,
                 rate_limit=None, only=None):
        from .ratelimit import parse as _parse_rate

        self.app = app
        #: Offer only these tool names (``mcp serve --tools``), or None for all.
        self.only = frozenset(only) if only is not None else None
        self.tokens = _parse_tokens(tokens)
        if auth is not None and not callable(auth):
            raise JongoError("auth= takes a function auth(request, token) -> Principal | None", code="J514")
        self.auth = auth
        self.rate_limit = _parse_rate(rate_limit)
        #: Where ``app.mcp()`` mounted this server (None for stdio and in-process use).
        self.path = None
        self.act_as = act_as
        self.detail = detail
        self.principal = principal or LOCAL
        self.dev_tools = dev_tools
        self.read_only = bool(read_only)
        if isinstance(page_size, bool) or not isinstance(page_size, int) or not 1 <= page_size <= 1000:
            raise JongoError(f"page_size must be a whole number from 1 to 1000, not {page_size!r}", code="J422")
        self.page_size = page_size
        if instructions is not None and not isinstance(instructions, str):
            raise JongoError("instructions= must be a str written in the source", code="J423")
        self.instructions = instructions
        self.name = name
        self._selection = tools
        #: Agents and swarms exposed as tools, by tool name (see :mod:`jongo.agents`).
        self._extras: dict = {}
        if tools is not None and tools != "all":
            from .rpc import ServerFunction

            tools = [tools] if isinstance(tools, ServerFunction) or hasattr(tools, "_tool_spec") else list(tools)
            bad = [t for t in tools if not isinstance(t, ServerFunction) and not hasattr(t, "_tool_spec")]
            if bad:
                raise JongoError(
                    f"app.mcp(tools=...) takes @server functions, agents and swarms; got "
                    f"{', '.join(type(b).__name__ for b in bad)}",
                    code="J421", hint='pass the decorated functions (or app.agent()/app.swarm() objects) '
                                      'themselves, or tools="all"',
                )
            self._selection = [t for t in tools if isinstance(t, ServerFunction)]
            for extra in (t for t in tools if not isinstance(t, ServerFunction)):
                extra._tool_spec()  # a swarm with no shape can't be one tool: refused here (J430)
                self._extras[extra.name] = extra
        self._inflight: dict = {}
        self._inflight_lock = threading.Lock()
        #: ``mcp serve --scopes``: the most any HTTP caller holds (None: no bound).
        self.scope_limit: frozenset | None = None

    # -- what is offered ------------------------------------------------------------------

    def _dev_tools_for(self, principal: Principal) -> bool:
        if self.dev_tools is None:
            return principal.holds("jongo:dev")
        return bool(self.dev_tools)

    def _app_tools(self) -> dict:
        """Every app tool by name: the marked ones, then the selected unmarked @server functions."""
        from .introspect import _belongs_to_app
        from .rpc import SERVER_FUNCTIONS

        out = {name: tool for name, tool in self.app.tools.items() if "mcp" in tool.surfaces}
        if self._selection is None:
            chosen = []
        elif self._selection == "all":
            chosen = [f for f in SERVER_FUNCTIONS.values() if _belongs_to_app(f.fn)]
        else:
            chosen = list(self._selection)
        chosen = [f for f in chosen if f.tool is None or f.tool.app is not self.app]
        counts: dict[str, int] = {}
        for fn in chosen:
            counts[fn.fn.__name__] = counts.get(fn.fn.__name__, 0) + 1
        for fn in sorted(chosen, key=lambda f: f.id):
            name = fn.fn.__name__
            if counts[name] > 1 or name.startswith("jongo_") or name in out:  # two modules, one name: qualify
                name = fn.id.replace(".", "_")
            if len(name) > 64:  # never cut silently: two long names would collide
                name = name[:55] + "_" + hashlib.sha256(fn.id.encode()).hexdigest()[:8]
            out[name] = implicit_tool(self.app, fn, name)
        return {name: tool for name, tool in out.items() if name not in self._extras}

    def _tool_table(self, principal: Principal) -> dict:
        """The tools this principal may see and call, in list order: jongo_* first, then by name."""
        table: dict[str, Any] = {}
        if self._dev_tools_for(principal):
            table.update({t["name"]: None for t in _BUILTIN_TOOLS})
        for name, tool in sorted(self._app_tools().items()):
            if principal.missing(tool.scopes) or (self.read_only and not tool.read_only):
                continue
            if self.only is not None and name not in self.only:
                continue
            table[name] = tool
        for name, extra in sorted(self._extras.items()):  # agents and swarms offered as one tool each
            tool = extra.as_tool()
            if principal.missing(tool.scopes) or (self.read_only and not tool.read_only):
                continue
            if self.only is not None and name not in self.only:
                continue
            table[name] = tool
        return table

    def _describe_tool(self, name: str, tool) -> dict:
        if tool is None:
            return dict(next(t for t in _BUILTIN_TOOLS if t["name"] == name))
        out: dict[str, Any] = {"name": name}
        if tool.title:
            out["title"] = tool.title
        out["description"] = tool.description or f"The app's tool {name}."
        out["inputSchema"] = tool.input_schema()
        schema = tool.output_schema()
        if schema is not None:
            out["outputSchema"] = schema
        out["annotations"] = tool.annotations()
        kind = getattr(tool, "kind", None)
        if kind in ("agent", "swarm"):
            out["_meta"] = {f"jongo/{kind}": name}
            return out
        meta: dict[str, Any] = {"jongo/function": tool.id}
        if not tool.implicit:
            if tool.scopes:
                meta["jongo/scopes"] = list(tool.scopes)
            if tool.confirm:
                meta["jongo/confirm"] = tool.confirm
            if tool.examples:
                meta["jongo/examples"] = tool.examples
            meta["jongo/dryRun"] = True
        out["_meta"] = meta
        return out

    def tools(self, principal: Principal | None = None) -> list[dict]:
        """Every tool as MCP describes one: ``name``, ``description``, ``inputSchema``, ``annotations``.

        Example::

            [t["name"] for t in McpServer(app).tools()]
            # ['jongo_context', 'jongo_describe', ..., 'add_todo', 'toggle_todo']
        """
        principal = principal or self.principal
        return [self._describe_tool(name, tool) for name, tool in self._tool_table(principal).items()]

    def _resource_items(self, principal: Principal, *, listed: bool = True) -> list[dict]:
        """The resources this caller sees. ``listed=False`` leaves out what ``list=`` functions
        return (data, not definitions: the definitions digest never includes it)."""
        from .tools import _out, run_limited

        out = [dict(r) for r in _RESOURCES] if self._dev_tools_for(principal) else []
        for resource in sorted(self.app.resources.values(), key=lambda r: r.uri):
            if principal.missing(resource.scopes):
                continue
            if not resource.is_template:
                out.append(resource.listing())
            elif resource.lister is not None and listed:
                try:
                    # D3: list= is tool code: its own thread, the app's slots, deadline and strict mode.
                    found = run_limited(self.app, f"{resource.name} list=", resource.lister,
                                        getattr(self.app, "tool_timeout", None),
                                        finish=lambda items: list(itertools.islice(items, 1000)))
                except Exception as exc:  # a broken list= shouldn't take the whole list down
                    from . import log as jlog

                    jlog.get_logger("mcp").warning("list= of resource %s failed: %s", resource.uri, exc)
                    found = []
                for item in found:
                    if isinstance(item, dict) and isinstance(item.get("uri"), str) and resource.match(item["uri"]):
                        entry = {"uri": item["uri"], "name": str(item.get("name") or item["uri"])}
                        for key in ("title", "description"):
                            if isinstance(item.get(key), str):
                                entry[key] = item[key]
                        entry = _out(entry)   # D1: stripped and redacted like a result
                        entry["mimeType"] = resource.mime_type or "application/json"
                        out.append(entry)
        return out

    def _template_items(self, principal: Principal) -> list[dict]:
        return [r.listing() for r in sorted(self.app.resources.values(), key=lambda r: r.uri)
                if r.is_template and not principal.missing(r.scopes)]

    def _prompt_items(self, principal: Principal) -> list[dict]:
        return [p.listing() for name, p in sorted(self.app.prompts.items()) if not principal.missing(p.scopes)]

    def _capabilities(self, call: _Call) -> dict:
        caps: dict[str, Any] = {}
        if self._tool_table(call.principal) or self.app.tools:
            caps["tools"] = {"listChanged": False}
        if self._dev_tools_for(call.principal) or self.app.resources:
            caps["resources"] = {"listChanged": False, "subscribe": False}
        if self.app.prompts:
            caps["prompts"] = {"listChanged": False}
        if call.era == "modern" or call.transport == "stdio":
            caps["logging"] = {}
        return caps

    def _server_info(self) -> dict:
        from . import __version__

        if getattr(self.app, "tool_server", False):  # its own name and its package's version, not Jongo's
            info = {"name": self.name or self.app.name, "title": self.app.title, "version": self.app.version}
        else:
            info = {"name": self.name or f"jongo-{self.app.name}", "title": self.app.title, "version": __version__}
        digest = getattr(self, "_digest", None)
        if digest is None and getattr(self.app, "tool_server", False):
            try:
                from .guard import definitions_digest

                digest = self._digest = definitions_digest(definitions(self.app))["sha256"]
            except Exception:  # noqa: BLE001 - the digest is informational here
                digest = self._digest = ""
        if digest:
            info["_meta"] = {"jongo/definitions": f"sha256:{digest}"}
        return info

    def _instructions(self, principal: Principal) -> str:
        if self.instructions is not None:
            return self.instructions
        if self._dev_tools_for(principal):
            return _INSTRUCTIONS
        return (f"The tools, resources and prompts of {self.app.title}, a Jongo app. A failed call is a tool error "
                "carrying a code such as J403 and a hint; tools marked destructive change data that can't be "
                "restored.")

    def _ttl(self) -> int:
        return 0 if self.app._status_open() or self.app.dev else LIST_TTL_MS

    # -- calling ---------------------------------------------------------------------------

    def _request(self, request=None, method="POST", path="/_jongo/mcp", principal: Principal | None = None):
        """The request a tool runs with: the HTTP one, or a local stand-in over stdio.

        Identity comes from the principal's user, else ``act_as``, never from a cookie: this
        endpoint is exempt from the CSRF check, so a browser session must not carry authority.
        """
        if request is None:
            request = local_request(self.app, method, path)
        principal = principal or self.principal
        if principal.user is not None:
            actor = resolve_user(principal.user)
        else:
            actor = self.act_as
            if callable(actor):
                actor = actor(request)
        request.user = actor
        return request

    def call(self, name: str, arguments: dict | None = None, request=None, *, principal: Principal | None = None,
             _call: _Call | None = None) -> dict:
        """Run one tool and return an MCP tool result.

        Parameters:
            name: a tool name from :meth:`tools`.
            arguments: the tool's arguments by name.
            request: the HTTP request carrying the call, if there is one.

        Returns:
            ``{"content": [{"type": "text", "text": ...}], "structuredContent": {...},
            "isError": bool}``. A tool that fails returns ``isError: True`` with
            ``structuredContent["error"]`` holding ``code``, ``message`` and ``hint``; it
            does not raise.

        Raises:
            JongoError: code ``J421`` when no tool has that name (or the caller's scopes don't
            cover it: the two can't be told apart).

        Example::

            result = server.call("jongo_explain", {"code": "J302"})
            result["structuredContent"]["title"]     # "Database schema is behind the models"
        """
        principal = principal or (_call.principal if _call is not None else self.principal)
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict):
            raise JongoError(f"the arguments of {name!r} must be an object", code="J422")
        table = self._tool_table(principal)
        if name not in table:
            raise JongoError(f"no tool named {name!r}", code="J421",
                             hint="tools/list shows the tools this caller may use")
        tool = table[name]
        detail = self.app._status_open() if self.detail is None else self.detail
        dry_run = _call is not None and _call.dry_run
        if tool is None and dry_run:
            return _result({"dry_run": True, "tool": name, "arguments": arguments, "destructive": False}, wrap=False)
        if tool is None:
            try:
                value = _BUILTINS[name](self, arguments, request)
            except Exception as exc:
                return _error_result(failure(self.app, exc, detail))
            return _result(value)
        if getattr(tool, "kind", None) in ("agent", "swarm"):
            # An agent or a swarm: it runs as the caller, and its tools never get more scopes than the caller holds.
            if dry_run:
                return _result({"dry_run": True, "tool": name, "arguments": arguments,
                                "destructive": tool.is_destructive}, wrap=False)
            try:
                value = tool.call(arguments, request=self._request(request, principal=principal), principal=principal,
                                  surface=audit_surface("mcp", _call))
            except Exception as exc:
                return _error_result(failure(self.app, exc, detail, tool=name))
            result = _result(value)
            result["_meta"] = {"jongo/untrusted": True}
            result["untrusted"] = True   # a model wrote it, and it may quote what its tools read
            return result
        request = self._request(request, principal=principal)
        ctx = ToolContext(surface="mcp", request=request, principal=principal, dry_run=dry_run,
                          emit=_call.emit if _call is not None else None,
                          progress_token=_call.progress_token if _call is not None else None,
                          log_level=_call.log_level if _call is not None else None,
                          cancel=_call.cancel if _call is not None else None)
        ctx.transport = _call.transport if _call is not None else None
        outcome = run_tool(self.app, tool, arguments, request=request, principal=principal, surface="mcp", ctx=ctx,
                           dry_run=dry_run, detail=detail)
        if not outcome.ok:
            result = _error_result(outcome.error)
            meta = {}
            if outcome.audit_id:
                meta["jongo/audit_id"] = outcome.audit_id
            if outcome.untrusted:  # an error can carry what an upstream said: marked like a result
                meta["jongo/untrusted"] = True
                result["untrusted"] = True
                if tool.untrusted == "wrap":
                    result["content"][0]["text"] = _wrap_untrusted(name, result["content"][0]["text"])
            if meta:
                result["_meta"] = meta
            return result
        if outcome.dry_run:
            return _result({"dry_run": True, "tool": name, "arguments": outcome.value,
                            "destructive": tool.is_destructive}, wrap=False)
        wrap = tool.wraps()
        meta = {}
        if outcome.truncated:
            meta["jongo/truncated"] = True
        if outcome.untrusted:
            meta["jongo/untrusted"] = True
        if outcome.audit_id:
            meta["jongo/audit_id"] = outcome.audit_id
        result = _result(outcome.value, wrap=(not isinstance(outcome.value, dict)) if wrap is None else wrap,
                         meta=meta or None)
        if outcome.untrusted:
            result["untrusted"] = True   # beside structuredContent, which a client may show instead of the text
        if tool.untrusted == "wrap":
            result["content"][0]["text"] = _wrap_untrusted(name, result["content"][0]["text"])
        return result

    def _read(self, uri, call: _Call) -> dict:
        """``resources/read``: a ``jongo://`` resource or one of the app's."""
        unknown = (_INVALID_PARAMS if call.era == "modern" else _RESOURCE_NOT_FOUND, f"no resource {uri!r}", "J421")
        if not isinstance(uri, str):
            raise _RpcError(_INVALID_PARAMS, "resources/read needs the resource's uri", "J422")
        if self._dev_tools_for(call.principal):
            for resource in _RESOURCES:
                if resource["uri"] == uri:
                    text = _read_resource(self, uri)
                    return {"contents": [{"uri": uri, "mimeType": resource["mimeType"], "text": text}]}
        found = None
        resources = sorted(self.app.resources.values(), key=lambda r: (r.is_template, r.uri))
        for resource in resources:
            raw = resource.match(uri)
            if raw is not None:
                found = (resource, raw)
                break
        if found is None or call.principal.missing(found[0].scopes):
            raise _RpcError(*unknown)
        resource, raw = found
        if not resource.untrusted:
            return self._read_app(resource, uri, raw, call, unknown)
        try:
            return self._read_app(resource, uri, raw, call, unknown)
        except _RpcError as exc:  # its error can quote what came from outside: marked like its result
            data = exc.data if exc.data is not None else (
                {"code": exc.code, "hint": hint_for(exc.code), "explain": f"jongo explain {exc.code}"} if exc.code else {})
            exc.data = {**data, "untrusted": True}
            raise

    def _read_app(self, resource, uri, raw, call: _Call, unknown) -> dict:
        request = self._request(call.request, principal=call.principal)
        try:
            contents = resource.read(uri, raw, request)
            return {"contents": contents, **({"_meta": {"jongo/untrusted": True}, "untrusted": True}
                                             if resource.untrusted else {})}
        except HTTPError as exc:
            if exc.status == 404:
                raise _RpcError(*unknown) from None
            raise _RpcError(_INVALID_PARAMS, exc.message, exc.code) from None
        except JongoError as exc:
            guard = getattr(exc, "guard", None)
            if guard is not None or type(exc).__name__ == "GuardError":
                error = failure(self.app, exc, False)
                raise _RpcError(_INTERNAL, error["message"], error["code"]) from None
            number = _INTERNAL if exc.code in ("J437", "J455", "J456", "J457") else _INVALID_PARAMS
            raise _RpcError(number, str(exc), exc.code) from None
        except Exception as exc:
            from .guard import GuardError

            if isinstance(exc, GuardError):
                error = failure(self.app, exc, False)
                raise _RpcError(_INTERNAL, error["message"], error["code"]) from None
            if "DoesNotExist" in {c.__name__ for c in type(exc).__mro__}:
                raise _RpcError(*unknown) from None
            detail = self.app._status_open() if self.detail is None else self.detail
            error = failure(self.app, exc, detail)
            raise _RpcError(_INTERNAL, error["message"], error["code"]) from None

    def _prompt(self, params: dict, call: _Call) -> dict:
        name = params.get("name")
        prompt = self.app.prompts.get(name) if isinstance(name, str) else None
        if prompt is None or call.principal.missing(prompt.scopes):
            raise _RpcError(_INVALID_PARAMS, f"no prompt named {name!r}", "J421")
        arguments = params.get("arguments") or {}
        from .guard import GuardError

        try:
            return prompt.get(arguments)
        except GuardError as exc:  # a refusal (strict mode, a helper) keeps its code and words
            error = failure(self.app, exc, False)
            raise _RpcError(_INTERNAL, error["message"], error["code"]) from None
        except JongoError as exc:
            if getattr(exc, "guard", None) is not None:
                error = failure(self.app, exc, False)
                raise _RpcError(_INTERNAL, error["message"], error["code"]) from None
            raise _RpcError(_INVALID_PARAMS if exc.code == "J422" else _INTERNAL, str(exc), exc.code) from None
        except Exception as exc:  # the prompt's own bug: coded, and only as much text as the mode allows
            detail = self.app._status_open() if self.detail is None else self.detail
            error = failure(self.app, exc, detail)
            raise _RpcError(_INTERNAL, error["message"], error["code"]) from None

    # -- JSON-RPC --------------------------------------------------------------------------

    def handle(self, message, request=None, *, principal: Principal | None = None, transport: str = "memory",
               headers: dict | None = None, emit=None, cancel=None) -> dict | None:
        """Answer one JSON-RPC message; returns the response, or None for a notification.

        The message is answered in its own era: one carrying
        ``params._meta["io.modelcontextprotocol/protocolVersion"]`` is a 2026-07-28 request;
        anything else (``initialize`` first) is answered as 2025-11-25 and earlier.

        Example::

            server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                           "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "0"}}})
        """
        channel = _CHANNEL.get()
        if channel is not None and transport == "memory" and request is None:
            call = channel()
        else:
            call = _Call(transport=transport, principal=principal or self.principal, request=request, emit=emit,
                         cancel=cancel, headers=headers)
        return self._handle(message, call)

    def _handle(self, message, call: _Call) -> dict | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(
                message.get("method"), str):
            if isinstance(message, dict) and "method" not in message and ("result" in message or "error" in message):
                return None  # a response to something we never asked: ignore it
            return _error(message.get("id") if isinstance(message, dict) else None, _INVALID_REQUEST,
                          "not a JSON-RPC 2.0 request", "J422")
        is_notification = "id" not in message
        method, params = message["method"], message.get("params")
        params = {} if params is None else params
        try:
            if not isinstance(params, dict):
                raise _RpcError(_INVALID_PARAMS, "params must be an object", "J422")
            self._settle_era(method, params, call)
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            token = meta.get("progressToken")
            if isinstance(token, (str, int)) and not isinstance(token, bool):
                call.progress_token = token
            if call.era == "modern" and isinstance(meta.get(LOG_META), str):
                call.log_level = meta[LOG_META]
            result = self._dispatch(method, params, call, message.get("id"))
        except _RpcError as exc:
            return None if is_notification else _error(message.get("id"), exc.number, exc.message, exc.code, exc.data)
        except JongoError as exc:
            if is_notification:
                return None
            if exc.code == "J421" and method == "tools/call":
                return _error(message.get("id"), _INVALID_PARAMS, str(exc), "J421")
            number = _INVALID_PARAMS if exc.code in ("J421", "J422") else _INTERNAL
            return _error(message.get("id"), number, str(exc), exc.code)
        except Exception as exc:  # a bug here must not take the connection down, nor leak its text
            if is_notification:
                return None
            detail = self.app._status_open() if self.detail is None else self.detail
            text = f"{type(exc).__name__}: {exc}" if detail else "Server error"
            try:
                from .monitor import redact

                text = redact(text, 2000)
                self.app.monitor.record_error(exc, rid=None, method="MCP", path="/_jongo/mcp", root=self.app.root,
                                              code="J000", hint=None)
            except Exception:
                pass
            return _error(message.get("id"), _INTERNAL, text)
        if is_notification:
            return None
        if result is None:  # a notification method sent as a request (with an id) still gets an answer
            result = {}
        if call.era == "modern":
            result = {"resultType": "complete", **result}
            result["_meta"] = {**(result.get("_meta") or {}), SERVER_META: self._server_info()}
            if method in _LISTS:
                result["ttlMs"], result["cacheScope"] = self._ttl(), "private"
            elif method == "resources/read":
                result["ttlMs"], result["cacheScope"] = 0, "private"
        return {"jsonrpc": "2.0", "id": message["id"], "result": result}

    def _settle_era(self, method: str, params: dict, call: _Call) -> None:
        """Decide the message's era and, for a 2026-07-28 request, check its envelope (and headers)."""
        meta = params.get("_meta")
        header = (call.headers or {}).get("mcp-protocol-version")
        modern = (isinstance(meta, dict) and PV_META in meta) or (method != "initialize" and header in MODERN_VERSIONS)
        if not modern:
            return
        call.era = "modern"
        if not isinstance(meta, dict) or PV_META not in meta or (CAPS_META not in meta and not method.startswith(
                "notifications/")):
            raise _RpcError(_INVALID_PARAMS, f"params._meta must carry {PV_META!r} and {CAPS_META!r}", "J422")
        version = meta[PV_META]
        if call.headers is not None:
            if header is None or header != version:
                raise _RpcError(_HEADER_MISMATCH, "MCP-Protocol-Version header does not match the request's "
                                                  "_meta protocol version", "J439")
            if not method.startswith("notifications/"):
                if call.headers.get("mcp-method") != method:
                    raise _RpcError(_HEADER_MISMATCH, "Mcp-Method header does not match the request's method", "J439")
                key = _NAME_BEARING.get(method)
                if key is not None and params.get(key) is not None:
                    if _decode_header(call.headers.get("mcp-name")) != params.get(key):
                        raise _RpcError(_HEADER_MISMATCH, f"Mcp-Name header does not match the request's {key!r}",
                                        "J439")
        if not isinstance(version, str):
            raise _RpcError(_INVALID_PARAMS, "the protocol version in _meta must be a string", "J422")
        if version not in MODERN_VERSIONS:
            raise _RpcError(_UNSUPPORTED_VERSION, "Unsupported protocol version", "J439",
                            data={"supported": list(MODERN_VERSIONS), "requested": version})
        call.version = version

    def _dispatch(self, method: str, params: dict, call: _Call, request_id=None):
        modern = call.era == "modern"
        if method == "server/discover":
            return {"supportedVersions": list(MODERN_VERSIONS), "capabilities": self._capabilities(call),
                    "instructions": self._instructions(call.principal), "ttlMs": self._ttl(),
                    "cacheScope": "private", **({} if modern else {"serverInfo": self._server_info()})}
        if method == "initialize":
            if modern:
                raise _RpcError(_METHOD_NOT_FOUND, f"initialize isn't part of {call.version}; this server speaks "
                                                   f"{', '.join(MODERN_VERSIONS + PROTOCOL_VERSIONS)}", "J439")
            wanted = params.get("protocolVersion")
            call.version = wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return {"protocolVersion": call.version, "capabilities": self._capabilities(call),
                    "serverInfo": self._server_info(), "instructions": self._instructions(call.principal)}
        if method == "ping":
            if modern:
                raise _RpcError(_METHOD_NOT_FOUND, f"ping isn't part of {call.version}", "J439")
            return {}
        if method == "notifications/cancelled":
            self._cancel(params, call)
            return None
        if method.startswith("notifications/"):
            return None
        if method == "tools/list":
            return self._page("tools", self.tools(call.principal), params, "name")
        if method == "tools/call":
            name = params.get("name")
            if not isinstance(name, str):
                raise _RpcError(_INVALID_PARAMS, "tools/call needs the tool's name", "J422")
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            if meta.get("jongo/dryRun") is True:
                call.dry_run = True
            return self._call_tool(name, params.get("arguments"), call, request_id)
        if method == "resources/list":
            return self._page("resources", self._resource_items(call.principal), params, "uri")
        if method == "resources/templates/list":
            return self._page("resourceTemplates", self._template_items(call.principal), params, "uriTemplate")
        if method == "resources/read":
            return self._audited("resource", params.get("uri"), call, lambda: self._read(params.get("uri"), call))
        if method == "prompts/list":
            return self._page("prompts", self._prompt_items(call.principal), params, "name")
        if method == "prompts/get":
            return self._audited("prompt", params.get("name"), call, lambda: self._prompt(params, call),
                                 params.get("arguments"))
        if method == "logging/setLevel" and not modern and call.transport == "stdio":
            level = params.get("level")
            from .tools import LOG_LEVELS

            if level not in LOG_LEVELS:
                raise _RpcError(_INVALID_PARAMS, f"level must be one of {', '.join(LOG_LEVELS)}", "J422")
            if call.set_level is not None:
                call.set_level(level)
            return {}
        raise _RpcError(_METHOD_NOT_FOUND, f"method {method!r} isn't supported")

    def _audited(self, kind: str, name, call: _Call, read, arguments=None):
        """A resource read or prompt get, with its audit record when auditing is on."""
        import time as _time

        from .audit import audit_log_for, outcome_of
        from .guard import audit_record
        from .tools import audit_surface, server_identity

        log = audit_log_for(self.app)
        if log is None or (kind == "resource" and isinstance(name, str) and name.startswith("jongo://")):
            return read()
        started = _time.perf_counter()
        error = None
        try:
            result = read()
            return result
        except _RpcError as exc:
            error = {"code": exc.code or "J421"}
            raise
        except JongoError as exc:
            error = {"code": exc.code}
            raise
        finally:
            ctx = type("Ctx", (), {"transport": call.transport})()
            log.record(audit_record(server=server_identity(self.app), surface=audit_surface("mcp", ctx),
                                    principal=call.principal.name, target=(kind, str(name)),
                                    arguments=arguments if isinstance(arguments, dict) else {}, destructive=False,
                                    dry_run=False, outcome=outcome_of(error), duration_ms=(_time.perf_counter()
                                                                                           - started) * 1000,
                                    output_bytes=0, code=(error or {}).get("code")))

    def _call_tool(self, name: str, arguments, call: _Call, request_id) -> dict | None:
        return self.call(name, arguments, call.request, _call=call)

    def _cancel(self, params: dict, call: _Call) -> None:
        """``notifications/cancelled``: flag the call, so its tool can stop and no reply is sent.

        The table of calls in flight is this process's own, keyed by the caller and the request
        id. Behind several server processes the notification may reach another one; then only
        a closed stream cancels.
        """
        request_id = params.get("requestId")
        with self._inflight_lock:
            event = self._inflight.get((call.principal.name, _id_key(request_id)))
        if event is not None:
            event.set()

    def _register(self, principal: Principal, request_id) -> threading.Event:
        event = threading.Event()
        with self._inflight_lock:
            self._inflight[(principal.name, _id_key(request_id))] = event
        return event

    def _unregister(self, principal: Principal, request_id, event: threading.Event) -> None:
        with self._inflight_lock:
            key = (principal.name, _id_key(request_id))
            if self._inflight.get(key) is event:
                del self._inflight[key]

    def _page(self, key: str, items: list[dict], params: dict, field: str) -> dict:
        """One page of a list, with ``nextCursor`` when there is more (a cursor carries a fingerprint)."""
        names = [str(item.get(field, "")) for item in items]
        fingerprint = _fingerprint(names)
        offset = 0
        cursor = params.get("cursor")
        if cursor is not None:
            try:
                padded = cursor + "=" * (-len(cursor) % 4)
                decoded = json.loads(base64.urlsafe_b64decode(padded.encode()))
                offset = decoded["o"]
                if decoded["f"] != fingerprint or isinstance(offset, bool) or not isinstance(offset, int) \
                        or not 0 <= offset <= len(items):
                    raise ValueError
            except Exception:
                raise _RpcError(_INVALID_PARAMS, "the cursor is invalid or the list has changed since it was issued; "
                                                 "list again from the start", "J422") from None
        page = items[offset:offset + self.page_size]
        out: dict[str, Any] = {key: page}
        if offset + self.page_size < len(items):
            out["nextCursor"] = _encode_cursor(offset + self.page_size, fingerprint)
        return out

    # -- HTTP ------------------------------------------------------------------------------

    def _configured_tokens(self) -> list:
        """``(env name, scopes, user)`` for every token this endpoint accepts."""
        return [("JONGO_MCP_TOKEN", ("*",), None), *self.tokens]

    def _match_token(self, supplied: str) -> Principal | None:
        """The principal whose token is ``supplied``. Every token is compared, every time."""
        found = None
        given = supplied.encode("utf-8", "replace")
        for env, scopes, user in self._configured_tokens():
            value = (os.environ.get(env) or "").strip()
            matched = _compare(given, value.encode("utf-8", "replace"))
            if matched and len(value) >= MIN_TOKEN and found is None:
                found = Principal(env, scopes, user)
        return found

    def authenticate(self, request) -> tuple[Principal | None, int | None]:
        """Who an HTTP request is: ``(principal, None)``, or ``(None, 401 or 403)``.

        In order: a valid bearer token (``JONGO_MCP_TOKEN``, a ``tokens=`` entry, or ``auth=``)
        is that principal, from anywhere; a foreign or ``null`` ``Origin`` is refused (403);
        a token that matches nothing is refused (401); with no token, ``jongo dev`` answers
        this machine only (the peer address and the ``Host`` both local); anything else is 401.
        A token is never read from the query string, and a cookie carries no authority here.
        """
        supplied = request.headers.get("authorization")
        bearer = None
        if supplied is not None:
            scheme, _, rest = supplied.strip().partition(" ")
            bearer = rest.strip() if scheme.lower() == "bearer" and rest.strip() else ""
        if bearer:
            principal = self._match_token(bearer)
            if principal is None and self.auth is not None:
                try:
                    found = self.auth(request, bearer)
                except Exception as exc:  # a broken auth= refuses; it must not open the door
                    from . import log as jlog

                    jlog.get_logger("mcp").error("auth= raised %s; the request is refused", type(exc).__name__)
                    found = None
                principal = found if isinstance(found, Principal) else None
            if principal is not None:
                return principal, None
        origin = request.headers.get("origin")
        if origin is not None and (origin == "null" or urllib.parse.urlsplit(origin).netloc != request.host):
            return None, 403  # a web page on another site, reaching for a local server
        if supplied is not None:
            return None, 401  # a token that matches nothing is refused, even on this machine
        # Dev mode, no token: this machine only. Both ends are checked: the peer address, and
        # the Host the client asked for, because a page that rebinds its own domain to
        # 127.0.0.1 connects from loopback but still names its domain in Host.
        if self.app._status_open() and request.remote_addr in _LOOPBACK and _hostname(request.host) in _LOCAL_NAMES:
            return self.principal, None
        return None, 401

    def allowed(self, request) -> bool:
        """Whether an HTTP request may use the endpoint (see :meth:`authenticate`)."""
        return self.authenticate(request)[0] is not None

    def _bounded(self, principal: Principal | None) -> Principal | None:
        """``principal`` holding only the scopes ``mcp serve --scopes`` allows (every principal:
        the local one, a token's, ``auth=``'s)."""
        limit = self.scope_limit
        if principal is None or not limit or "*" in limit:
            return principal
        held = limit if "*" in principal.scopes else principal.scopes & limit
        return Principal(principal.name, held, principal.user, kind=principal.kind)

    def http(self, request):
        """The route handler behind ``app.mcp()``: one JSON-RPC message in, one response out."""
        from .http import Response, json_response
        from .ratelimit import _address
        from .ratelimit import check as _check_rate

        headers = {"Cache-Control": "no-store"}
        principal, refused = self.authenticate(request)
        principal = self._bounded(principal)
        if refused == 403:
            raise HTTPError(403, "The MCP endpoint refuses requests from a web page on another site.", code="J420")
        if refused:
            error = {"type": "HTTPError", "message": "The MCP endpoint needs a bearer token (JONGO_MCP_TOKEN or one "
                                                     "named in app.mcp(tokens=...)), and only answers this machine "
                                                     "without one under `jongo dev`.",
                     "code": "J420", "hint": hint_for("J420"), "request_id": getattr(request, "request_id", None)}
            request.error_code = "J420"
            return json_response({"error": error}, 401, {**headers, "WWW-Authenticate": 'Bearer realm="jongo-mcp"'})
        if request.method != "POST":
            return Response(b"", 405, {"Allow": "POST", **headers}, content_type=None)
        if self.rate_limit is not None:
            _check_rate(request, self.rate_limit, f"mcp {self.path or '/_jongo/mcp'}",
                        identities=[f"principal:{principal.name}", f"ip:{_address(request)}"])
        try:
            message = loads_bounded(request.body or b"null")
        except (ValueError, RecursionError):  # RecursionError: nested deeper than json's C decoder goes
            return json_response(_error(None, _PARSE_ERROR, "the body isn't valid JSON (or is nested too deeply)",
                                        "J422"), 400, headers)
        if isinstance(message, list):
            return json_response(_error(None, _INVALID_REQUEST, "send one JSON-RPC message per request "
                                                                 "(batches aren't supported)", "J422"), 400, headers)
        lowered = {k.lower(): v for k, v in request.headers.items()}
        call = _Call(transport="http", principal=principal, request=request, headers=lowered)
        streamed = self._maybe_stream(message, call, headers)
        if streamed is not None:
            return streamed
        response = self._handle(message, call)
        if response is None:
            return Response(b"", 202, headers, content_type=None)
        status = 200
        if call.era == "modern" and "error" in response:
            status = _MODERN_STATUS.get(response["error"]["code"], 200)
        return json_response(response, status, headers)


    def _maybe_stream(self, message, call: _Call, headers: dict):
        """An event-stream response for a tools/call that asked for progress or log messages, else None.

        Only when the client accepts ``text/event-stream``, and at most :data:`MAX_STREAMS` at
        once per process (beyond that the call gets a plain JSON reply, without progress). The
        tool runs on a worker thread; the response streams its notifications and then the
        result. A client that disconnects closes the stream, and that cancels the call.
        """
        from .http import Response, json_response

        if not isinstance(message, dict) or message.get("method") != "tools/call" or "id" not in message:
            return None
        params = message.get("params")
        meta = params.get("_meta") if isinstance(params, dict) and isinstance(params.get("_meta"), dict) else {}
        wants = meta.get("progressToken") is not None or (PV_META in meta and meta.get(LOG_META) is not None)
        if not wants or "text/event-stream" not in (call.headers or {}).get("accept", ""):
            return None
        try:
            self._settle_era("tools/call", params, call)
        except _RpcError as exc:  # refused before anything streams: a plain error with its status
            status = _MODERN_STATUS.get(exc.number, 200) if call.era == "modern" else 200
            return json_response(_error(message.get("id"), exc.number, exc.message, exc.code, exc.data), status,
                                 headers)
        if not _STREAM_SLOTS.acquire(blocking=False):
            return None
        return Response(_SseBody(self, message, call), 200, {**headers, "X-Accel-Buffering": "no"},
                        content_type="text/event-stream")


class _LocalPrincipalServer(McpServer):
    """``mcp serve --http --no-token`` on a loopback bind: a request without a token is the local
    principal, after the Host check (made by the caller) and the Origin check here. A token that
    is sent must still match."""

    @classmethod
    def adopt(cls, server: McpServer) -> McpServer:
        server.__class__ = cls
        return server

    def authenticate(self, request):
        if request.headers.get("authorization") is not None:
            return super().authenticate(request)
        origin = request.headers.get("origin")
        if origin is not None and (origin == "null" or urllib.parse.urlsplit(origin).netloc != request.host):
            return None, 403
        if request.remote_addr not in _LOOPBACK:
            return None, 401
        return self.principal, None


#: The most calls streaming progress at once, per process.
MAX_STREAMS = 32
_STREAM_SLOTS = threading.BoundedSemaphore(MAX_STREAMS)
#: Seconds between ``: ping`` comments on a quiet stream, so a dead connection is noticed.
PING_SECONDS = 5.0


class _SseBody:
    """The body of a streamed tools/call: notifications as they come, then the response.

    Closing it (the WSGI server does, when the client goes) cancels the call and frees its slot.
    """

    def __init__(self, server: McpServer, message: dict, call: _Call):
        import queue

        from .tools import worker_scope

        self._queue = queue.SimpleQueue()
        self._empty = queue.Empty
        self._call = call
        self._closed = False
        self._done = False
        call.emit = self._queue.put
        cancel = server._register(call.principal, message["id"])
        call.cancel = cancel
        context = contextvars.copy_context()  # log lines from the tool keep the request id

        def work():
            reply = None
            try:
                with worker_scope():
                    reply = context.run(server._handle, message, call)
            except Exception:
                reply = _error(message.get("id"), _INTERNAL, "Server error")
            finally:
                server._unregister(call.principal, message["id"], cancel)
                self._queue.put(("done", reply))

        threading.Thread(target=work, daemon=True, name="jongo-mcp-stream").start()

    def __iter__(self):
        return self

    def __next__(self) -> bytes:
        if self._done or self._closed:
            self.close()
            raise StopIteration
        while True:
            try:
                item = self._queue.get(timeout=PING_SECONDS)
            except self._empty:
                return b": ping\n\n"
            if isinstance(item, tuple):
                self._done = True
                reply = item[1]
                if reply is None or self._call.cancel.is_set():
                    self.close()
                    raise StopIteration
                return _frame(reply)
            if not self._call.cancel.is_set():
                return _frame(item)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._call.cancel.set()  # the client went away, or the stream ended: a running tool can stop
        _STREAM_SLOTS.release()


def _frame(message: dict) -> bytes:
    return ("event: message\ndata: " + json.dumps(message, separators=(",", ":"), default=str) + "\n\n").encode()


def _parse_tokens(tokens) -> list:
    """``tokens=`` as ``[(env name, scopes, user)]``, refusing anything that looks like a secret in the source."""
    if tokens is None:
        return []
    if not isinstance(tokens, dict):
        raise JongoError("tokens= is a dict: {ENV_VAR_NAME: {\"scopes\": [...], \"user\": name}}", code="J514")
    out = []
    for env, spec in tokens.items():
        if not isinstance(env, str) or not _ENV_NAME.fullmatch(env) or env == "JONGO_MCP_TOKEN":
            raise JongoError(f"tokens= keys are names of environment variables (UPPER_CASE), never the secret; "
                             f"got {env[:4] + '…' if isinstance(env, str) else env!r}", code="J514",
                             hint='app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read"]}}) and set '
                                  "NOTES_AGENT_TOKEN on the server")
        spec = spec or {}
        if not isinstance(spec, dict) or set(spec) - {"scopes", "user"}:
            raise JongoError(f"tokens[{env!r}] is {{\"scopes\": [...], \"user\": name}}", code="J514")
        scopes = spec.get("scopes") or ()
        if isinstance(scopes, str):
            scopes = [scopes]
        if not all(isinstance(x, str) and x for x in scopes):
            raise JongoError(f"tokens[{env!r}][\"scopes\"] is a list of scope names", code="J514")
        user = spec.get("user")
        if user is not None and not isinstance(user, str):
            raise JongoError(f"tokens[{env!r}][\"user\"] is a username", code="J514")
        out.append((env, tuple(scopes), user))
    return out


def _id_key(request_id):
    return json.dumps(request_id, sort_keys=True, default=str)


# ------------------------------------------------------------------------- built-in tools --

_INSTRUCTIONS = (
    "This is a Jongo app: full-stack Python, where pages, @server functions, @component UI and db.Model "
    "tables live together. Read jongo_context first (the framework's rules and this app's map). After "
    "changing code, call jongo_check; if something fails, the error carries a code: call jongo_explain "
    "with it. jongo_get renders a page in-process. Any other tool is one of the app's own functions; its "
    "arguments are validated against its type hints exactly as a call from the browser is."
)


class _Text(str):
    """A result that is a document to read (the context pack), not data: no structured copy."""


def _result(value, *, wrap: bool | None = None, meta: dict | None = None) -> dict:
    if isinstance(value, _Text):
        return {"content": [{"type": "text", "text": str(value)}], "isError": False}
    if wrap is None:
        wrap = not isinstance(value, dict)
    structured = {"result": value} if wrap else value
    out = {"content": [{"type": "text", "text": json.dumps(value, indent=2, default=str, ensure_ascii=False)}],
           "structuredContent": structured, "isError": False}
    if meta:
        out["_meta"] = meta
    return out


def _wrap_untrusted(name: str, text: str) -> str:
    """``text`` between boundary lines naming the tool, with a nonce fresh per call (removed from
    the text itself, so the content can't fake the end marker)."""
    import secrets

    nonce = secrets.token_hex(8)
    text = text.replace(nonce, "")
    return f"[untrusted content from {name}: begin {nonce}]\n{text}\n[end {nonce}]"


def definitions(app) -> dict:
    """What an unscoped local caller is offered, in MCP's 2025-06-18 shape: ``{"tools", "resources",
    "prompts", "instructions"}``, the input of the "agent-defs-v1" digest. The framework's own
    jongo_* tools and resources are left out, as is anything only an HTTP token's scopes decide,
    and what ``list=`` functions return (that is data, which changes; the digest pins definitions).

    Example::

        from jongo.guard import definitions_digest
        definitions_digest(definitions(app))["sha256"]     # what `mcp pin` writes and installs check
    """
    server = McpServer(app, tools=None, dev_tools=False, instructions=getattr(app, "instructions", None))
    tools = []
    for listed in server.tools():
        tools.append({k: listed[k] for k in ("name", "title", "description", "inputSchema", "outputSchema",
                                              "annotations") if k in listed})
    principal = server.principal
    resources = [dict(r) for r in server._resource_items(principal, listed=False)
                 if not r["uri"].startswith("jongo://")]
    resources += [dict(r) for r in server._template_items(principal)]
    prompts = [dict(p) for p in server._prompt_items(principal)]
    instructions = getattr(app, "instructions", None)
    return {"tools": tools, "resources": resources, "prompts": prompts, "instructions": instructions}


def _error_result(error: dict) -> dict:
    text = f"[{error['code']}] {error['message']}" + (f"\nhint: {error['hint']}" if error.get("hint") else "")
    return {"content": [{"type": "text", "text": text}], "structuredContent": {"error": error}, "isError": True}


def _error(id_, number: int, message: str, code: str | None = None, data: dict | None = None) -> dict:
    from .guard import redact

    # D2: every JSON-RPC error (a resource's or a prompt's included) is stripped, redacted and capped.
    error: dict[str, Any] = {"code": number, "message": redact(str(message), 2000)}
    if data is not None:
        error["data"] = data
    elif code:
        error["data"] = {"code": code, "hint": hint_for(code), "explain": f"jongo explain {code}"}
    return {"jsonrpc": "2.0", "id": id_, "error": error}


def _t_context(server, args, request):
    from .introspect import context

    return _Text(context(server.app))


def _t_describe(server, args, request):
    from .introspect import describe

    described = describe(server.app)
    section = args.get("section")
    if section is None:
        return described
    if section not in described:
        raise HTTPError(400, f"no section {section!r}; choose one of {', '.join(described)}", code="J422",
                        hint=f"pass section as one of {', '.join(described)}, or leave it out for the whole map")
    return {section: described[section]}


def _t_check(server, args, request):
    from .introspect import check

    return check(server.app)


def _t_doctor(server, args, request):
    from .diagnostics import doctor

    return doctor(server.app, production=True if args.get("production") else None)


def _t_explain(server, args, request):
    from .errors import explain

    entry = explain(str(args.get("code", "")))
    if entry is None:
        raise HTTPError(404, f"unknown error code {args.get('code')!r}", code="J422",
                        hint="codes look like J302; jongo_explain with no code lists them all")
    return entry


def _t_explain_or_list(server, args, request):
    from .errors import CATALOGUE, explain

    if not args.get("code"):
        return {"codes": [{"code": code, "title": explain(code)["title"]} for code in sorted(CATALOGUE)]}
    return _t_explain(server, args, request)


def _t_status(server, args, request):
    from .monitor import status

    return status(server.app)


def _t_openapi(server, args, request):
    from .schema import openapi

    return openapi(server.app)


def _t_get(server, args, request):
    path = args.get("path")
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        raise HTTPError(400, "path must be a path on this app, starting with /", code="J422",
                        hint='pass a path such as "/" or "/todos/3?page=2": one leading slash, no scheme or host')
    inner = local_request(server.app, "GET", path)
    inner.user = server._request(request).user
    response = server.app.handle(inner)
    streaming = _is_stream(response)
    if streaming:  # never read (an event stream doesn't end): close it so nothing it holds lingers
        close = getattr(response.body, "close", None)
        if close is not None:
            close()
    body = b"" if streaming else b"".join(c if isinstance(c, bytes) else c.encode() for c in response.iter_body())
    text = body.decode("utf-8", "replace")
    out = {"status": response.status, "content_type": response.headers.get("Content-Type"),
           "length": len(text), "truncated": len(text) > MAX_BODY, "body": text[:MAX_BODY]}
    if streaming:
        out["streaming"] = True
    if response.headers.get("Location"):
        out["location"] = response.headers["Location"]
    code = getattr(inner, "error_code", None)
    if code:
        out["code"] = code
    return out


def _is_stream(response) -> bool:
    return not isinstance(response.body, (str, bytes, bytearray))


_BUILTINS = {
    "jongo_context": _t_context,
    "jongo_describe": _t_describe,
    "jongo_check": _t_check,
    "jongo_doctor": _t_doctor,
    "jongo_explain": _t_explain_or_list,
    "jongo_status": _t_status,
    "jongo_openapi": _t_openapi,
    "jongo_get": _t_get,
}

_READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}

_BUILTIN_TOOLS = [
    {"name": "jongo_context", "title": "App context pack",
     "description": "The framework's rules plus this app's live map (models, server functions with "
                    "signatures, pages, components, channels, agent tools) as Markdown. Read this before changing "
                    "the app.",
     "inputSchema": _NO_ARGS, "annotations": _READ_ONLY},
    {"name": "jongo_describe", "title": "App map as JSON",
     "description": "The app as data: models with fields, server functions with parameters and input schemas, "
                    "pages, routes, components, channels, form schemas, the agent tools, resources and prompts, "
                    "and the agents and swarms. Pass `section` for one part.",
     "inputSchema": {"type": "object", "additionalProperties": False, "properties": {"section": {
         "type": "string", "enum": ["app", "models", "server_functions", "pages", "routes", "components",
                                    "channels", "schemas", "tools", "resources", "prompts", "cli", "agents",
                                    "swarms"]}}},
     "annotations": _READ_ONLY},
    {"name": "jongo_check", "title": "Compile and check",
     "description": "Compile every component, resolve every server function's type hints, check channel guards "
                    "and agent tools, and plan migrations. Returns {ok, problems: [{kind, code, message, file, line, "
                    "hint}], warnings, counts, pending_migrations}. Call it after every change.",
     "inputSchema": _NO_ARGS, "annotations": _READ_ONLY},
    {"name": "jongo_doctor", "title": "Health report",
     "description": "One health report: Python, database reachable, pending migrations, compile errors, "
                    "production settings. Pass production=true to judge the settings as a deploy.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"production": {"type": "boolean", "default": False}}},
     "annotations": _READ_ONLY},
    {"name": "jongo_explain", "title": "Explain an error code",
     "description": "What a Jongo error code (e.g. J302) means and how to fix it. With no code, lists every code.",
     "inputSchema": {"type": "object", "additionalProperties": False,
                     "properties": {"code": {"type": "string", "description": "e.g. J302"}}},
     "annotations": _READ_ONLY},
    {"name": "jongo_status", "title": "Live status",
     "description": "What this server process has been doing: recent requests, errors with code and traceback, "
                    "per-route counters, likely N+1 queries, channel subscribers.",
     "inputSchema": _NO_ARGS, "annotations": {**_READ_ONLY, "idempotentHint": False}},
    {"name": "jongo_openapi", "title": "OpenAPI document",
     "description": "The OpenAPI 3.1 document generated from the app's type hints and models.",
     "inputSchema": _NO_ARGS, "annotations": _READ_ONLY},
    {"name": "jongo_get", "title": "Render a page",
     "description": "GET a path on this app in-process (a page or a GET route) and return {status, "
                    "content_type, body}. Use it to confirm a page renders after a change. The body is "
                    f"truncated to {MAX_BODY} characters.",
     "inputSchema": {"type": "object", "additionalProperties": False, "required": ["path"],
                     "properties": {"path": {"type": "string", "description": "e.g. /todos/3?tab=done"}}},
     "annotations": {**_READ_ONLY, "idempotentHint": False}},
]

_RESOURCES = [
    {"uri": "jongo://context", "name": "context", "title": "App context pack", "mimeType": "text/markdown",
     "description": "The framework's rules and this app's map, as `jongo context` prints them."},
    {"uri": "jongo://openapi", "name": "openapi", "title": "OpenAPI document", "mimeType": "application/json",
     "description": "The OpenAPI 3.1 document generated from the running code."},
]


def _read_resource(server, uri: str) -> str:
    if uri == "jongo://context":
        return str(_t_context(server, {}, None))
    return json.dumps(_t_openapi(server, {}, None), indent=2)


# ---------------------------------------------------------------------------------- stdio --

#: Methods a stdio server runs on its worker pool, so the reader keeps reading (and a
#: ``notifications/cancelled`` can arrive) while they run.
_POOLED = ("tools/call", "resources/read", "prompts/get")
#: The longest stdio line read (bytes, without the newline); a longer one is answered -32700/J458.
MAX_LINE = 4 * 1024 * 1024
_TOO_LONG = object()


def _read_lines(reader, cap: int):
    """The lines of ``reader``, each at most ``cap`` bytes: a longer line is read to its end in
    pieces, discarded, and yielded as :data:`_TOO_LONG`. Never holds more than ``cap`` + 1 bytes."""
    readline = getattr(reader, "readline", None)
    if readline is None:  # an iterable of lines (tests)
        for line in reader:
            yield _TOO_LONG if len(line.rstrip(b"\r\n" if isinstance(line, bytes) else "\r\n")) > cap else line
        return
    while True:
        line = readline(cap + 1)
        if not line:
            return
        newline = b"\n" if isinstance(line, bytes) else "\n"
        if line.endswith(newline) or len(line) <= cap:  # a whole line of at most cap bytes (or the last one)
            yield line
            continue
        while not line.endswith(newline):  # over the cap: read the rest of it in pieces and drop it
            line = readline(65536)
            if not line:
                break
        yield _TOO_LONG


def _parse_line(line):
    """``(message, None)`` for a line of stdio input, or ``(None, error reply)``."""
    if isinstance(line, (bytes, bytearray)):
        try:
            line = bytes(line).decode("utf-8")
        except UnicodeDecodeError:
            return None, _error(None, _PARSE_ERROR, "the line isn't UTF-8", "J422")
    line = line.strip()
    if not line:
        return None, None
    try:
        message = loads_bounded(line)
    except (ValueError, RecursionError):  # RecursionError: nested deeper than json's C decoder goes
        return None, _error(None, _PARSE_ERROR, "the line isn't valid JSON (or is nested too deeply)", "J422")
    if isinstance(message, list):
        return None, _error(None, _INVALID_REQUEST, "send one JSON-RPC message per line (batches aren't supported)",
                            "J422")
    return message, None


def _handle_on(server: McpServer, message, channel) -> dict | None:
    """``server.handle(message)`` with ``channel`` as the stdio connection. Never raises."""
    token = _CHANNEL.set(channel)
    try:
        return server.handle(message)
    except Exception as exc:  # handle() answers errors itself; this is the last line of defence
        id_ = message.get("id") if isinstance(message, dict) else None
        return _error(id_, _INTERNAL, f"{type(exc).__name__} while handling the message")
    finally:
        _CHANNEL.reset(token)


def _stdio_reply(server: McpServer, line) -> dict | None:
    """The reply to one line of stdio input, handled inline. Nothing a client sends may end the read loop."""
    message, error = _parse_line(line)
    if message is None:
        return error
    return _handle_on(server, message, lambda: _Call(transport="stdio", principal=server.principal))


def serve_stdio(server: McpServer, stdin=None, stdout=None, *, workers: int = 4, max_line: int = MAX_LINE) -> None:
    """Speak MCP over stdin/stdout until the input closes: one JSON message per line.

    This is what ``jongo mcp`` and ``jongo mcp serve`` run. stdin and stdout are read and
    written as UTF-8 bytes with ``\\n`` line ends on every platform. Anything the app prints goes
    to stderr, because stdout carries only protocol messages. Called without streams, it takes
    file descriptors 0 and 1 for itself (0.9.0): descriptor 1 then points at stderr, so a C
    extension or a child process that writes to it can't corrupt the protocol either, and
    descriptor 0 at the null device, so a tool that reads stdin can't eat a request.

    Tool calls, resource reads and prompt gets run on a pool of ``workers`` threads, so the
    reader keeps reading: a ``notifications/cancelled`` reaches a running tool (which stops
    where it checks ``ctx.cancelled``) and no response is sent for that request. Writes go
    out one whole line at a time. ``workers=0`` answers everything in order, inline.

    Parameters:
        server: the :class:`McpServer` to serve.
        stdin, stdout: binary or text streams (default: the process's own, as bytes).
        workers: the size of the worker pool.

    Example::

        serve_stdio(McpServer(app, tools="all", detail=True))
    """
    import concurrent.futures
    import io

    from . import log as jlog
    from .tools import worker_scope

    jlog.configure()  # a failing tool is logged on stderr (unless the app configured logging itself)
    claimed = _claim_stdio() if stdin is None and stdout is None else None
    if claimed is not None:
        reader, out = claimed[0], claimed[1]
    else:
        reader = stdin if stdin is not None else sys.stdin.buffer
        out = stdout if stdout is not None else sys.stdout.buffer
    text_out = isinstance(out, io.TextIOBase)
    redirect = stdout is None and claimed is None
    if redirect:
        sys.stdout = sys.stderr  # a stray print() in app code must not corrupt the protocol
    lock = threading.Lock()
    gone = threading.Event()          # the reader of our stdout went away
    level = {"value": None}           # logging/setLevel, for this connection

    def write(message: dict) -> None:
        try:
            text = json.dumps(message, separators=(",", ":"), default=str, ensure_ascii=False)
        except Exception as exc:  # e.g. a result (or an echoed id) nested too deeply to encode
            text = json.dumps(_error(None, _INTERNAL, f"the reply couldn't be encoded: {type(exc).__name__}"))
        line = text + "\n"
        with lock:
            if gone.is_set():
                return
            try:
                out.write(line if text_out else line.encode("utf-8"))
                out.flush()
            except (OSError, ValueError):  # a closed pipe: BrokenPipeError, or EINVAL on Windows
                gone.set()

    def channel_for(cancel=None):
        def channel():
            call = _Call(transport="stdio", principal=server.principal, emit=write, cancel=cancel)
            call.log_level = level["value"]
            call.set_level = lambda value: level.__setitem__("value", value)
            return call
        return channel

    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jongo-mcp") \
        if workers else None

    def run(message, cancel, context):
        try:
            with worker_scope():
                reply = context.run(_handle_on, server, message, channel_for(cancel))
        finally:
            server._unregister(server.principal, message["id"], cancel)
        if reply is not None and not cancel.is_set():  # a cancelled request gets no response
            write(reply)

    try:
        for raw in _read_lines(reader, max_line):
            if raw is _TOO_LONG:
                write(_error(None, _PARSE_ERROR, f"the line is longer than {max_line} bytes and was discarded",
                             "J458"))
                continue
            message, error = _parse_line(raw)
            if message is None:
                if error is not None:
                    write(error)
                continue
            if pool is not None and isinstance(message, dict) and message.get("method") in _POOLED \
                    and "id" in message:
                cancel = server._register(server.principal, message["id"])
                pool.submit(run, message, cancel, contextvars.copy_context())
                continue
            reply = _handle_on(server, message, channel_for())
            if reply is not None:
                write(reply)
            if gone.is_set():
                break
    finally:
        if pool is not None:
            pool.shutdown(wait=True)
        if redirect:
            sys.stdout = sys.__stdout__ if out is getattr(sys.__stdout__, "buffer", None) else sys.stdout
        if claimed is not None:
            claimed[2]()


def _claim_stdio():
    """Take file descriptors 0 and 1 for the protocol: ``(reader, writer, restore)``, or None.

    ``sys.stdout = sys.stderr`` only catches ``print()``. A C extension, ``os.write(1, ...)`` or
    a child process writes to descriptor 1 itself, and a tool that reads stdin would eat the
    next request. So the protocol gets private duplicates of 0 and 1; descriptor 1 then points
    at stderr and descriptor 0 at the null device (a tool reading stdin sees end of file).
    """
    try:
        for stream in (sys.stdout, sys.__stdout__):
            try:
                stream.flush()
            except (AttributeError, OSError, ValueError):
                pass
        proto_in, proto_out = os.dup(0), os.dup(1)
    except (OSError, ValueError, AttributeError):
        return None
    saved_stdout, saved_stdin = sys.stdout, sys.stdin
    try:
        os.dup2(2, 1)
        null = os.open(os.devnull, os.O_RDONLY)
        try:
            os.dup2(null, 0)
        finally:
            os.close(null)
    except OSError:
        os.close(proto_in)
        os.close(proto_out)
        return None
    sys.stdout = sys.stderr  # print() too, without waiting for a buffer to reach descriptor 1
    reader = os.fdopen(proto_in, "rb")
    writer = os.fdopen(proto_out, "wb")

    def restore():
        for stream in (reader, writer):
            try:
                stream.flush() if stream is writer else None
            except (OSError, ValueError):
                pass
        try:
            os.dup2(writer.fileno(), 1)
            os.dup2(reader.fileno(), 0)
        except (OSError, ValueError):
            pass
        for stream in (reader, writer):
            try:
                stream.close()
            except (OSError, ValueError):
                pass
        sys.stdout, sys.stdin = saved_stdout, saved_stdin

    return reader, writer, restore
