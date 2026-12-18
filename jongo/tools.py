"""Agent surfaces: one definition of a tool, resource or prompt, and the one pipeline that runs a tool.

    @app.tool(read_only=True, scopes=["notes:read"])
    def list_notes(status: Literal["active", "archived"] = "active") -> list[NoteOut]:
        \"\"\"List notes, newest first.\"\"\"
        ...

A function marked with ``@app.tool`` is reachable as an MCP tool (``jongo mcp serve``, or the
HTTP endpoint ``app.mcp()`` mounts) and as a command of the app's agent CLI (``jongo cli``,
or ``app.cli()``). Put ``@server`` under it as well and the browser can call it too. Whatever
the surface, a call goes through :func:`run_tool`: the same checks, in the same order, with
the same coded errors.

Nothing is exposed unless it is marked: a function without ``@app.tool`` is not a tool of the
app's own MCP server or CLI. ``@app.resource`` and ``@app.prompt`` declare the MCP resources
and prompts in the same way.
"""
from __future__ import annotations

import base64
import contextlib
import contextvars
import inspect
import json
import os
import re
import sys
import threading
import time
import traceback
import typing
import urllib.parse
from typing import Any

from .errors import HTTPError, JongoError, NotFound, app_location, classify, hint_for

__all__ = ["Tool", "Resource", "Prompt", "ToolContext", "Principal", "Outcome", "Cancelled", "run_tool",
           "RESERVED_COMMANDS", "LOCAL"]

#: Names the generated CLI keeps for itself. A tool may still be called one of them; the CLI
#: then reaches it only through ``call NAME`` (``jongo check`` says so).
RESERVED_COMMANDS = ("list", "describe", "schema", "manifest", "call", "agents_md", "help", "version", "mcp", "doctor",
                     "resource", "prompt")
SURFACES = ("mcp", "cli", "agent")
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
#: MCP's log levels, least to most severe.
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
_PY_LEVELS = {"debug": 10, "info": 20, "notice": 25, "warning": 30, "error": 40, "critical": 50, "alert": 50,
              "emergency": 50}


class Cancelled(JongoError):
    """Raised by :meth:`ToolContext.check_cancelled` once the caller has cancelled the call."""

    code = "J438"


#: Set while a tool, resource or prompt function runs (step 7 of :func:`run_tool`).
_IN_CALL: contextvars.ContextVar = contextvars.ContextVar("jongo_in_tool_call", default=None)


def in_tool_call() -> bool:
    """Whether a tool (resource, prompt) function is running in this context right now."""
    return _IN_CALL.get() is not None


@contextlib.contextmanager
def _calling(name: str):
    token = _IN_CALL.set(name)
    try:
        yield
    finally:
        _IN_CALL.reset(token)


# ------------------------------------------------------------------------------ principal --


class Principal:
    """Who is calling a tool: a name, the scopes held, and the user a call runs as.

    The local CLI and ``jongo mcp`` over stdio hold every scope (``"*"``); an MCP token holds
    the scopes it was given in ``app.mcp(tokens=...)``. ``user`` is a user object, a username
    (looked up when a call needs it), or None for anonymous.

    Example::

        Principal("ci-bot", scopes=["notes:read"], user="agent")
    """

    __slots__ = ("name", "scopes", "user", "kind")

    def __init__(self, name: str, scopes=(), user=None, *, kind: str = "token"):
        self.name = str(name)
        self.scopes = frozenset(str(s) for s in scopes)
        self.user = user
        self.kind = kind

    def holds(self, scope: str) -> bool:
        """Whether this principal holds ``scope`` (``"*"`` holds them all)."""
        return "*" in self.scopes or scope in self.scopes

    def missing(self, scopes) -> list[str]:
        """The scopes in ``scopes`` this principal doesn't hold."""
        return [s for s in scopes if not self.holds(s)]

    def __repr__(self):
        return f"<Principal {self.name} scopes={sorted(self.scopes)}>"


#: The operator on their own machine: every scope, anonymous unless a user is named.
LOCAL = Principal("local", ("*",), kind="local")


def resolve_user(user):
    """A user object for ``user``: itself, or the ``auth.User`` with that username (None if none)."""
    if user is None or not isinstance(user, str):
        return user
    from . import auth

    return auth.User.filter(username=user).first()


# --------------------------------------------------------------------------------- context --


class ToolContext:
    """What a tool sees of the call it is running in. Take it as a parameter named ``ctx``.

    ``progress()`` and ``log()`` reach an MCP client that asked for them; elsewhere they are
    no-ops (the CLI shows progress on a terminal). A cancelled call can't be stopped from
    outside a Python thread, so a long tool checks ``ctx.cancelled`` or calls
    ``ctx.check_cancelled()`` as it goes.

    Attributes:
        surface: ``"mcp"``, ``"cli"`` or ``"rpc"`` (the browser).
        request: the request the call carries (a local stand-in outside HTTP).
        principal: the :class:`Principal`, or None for a browser call.
        dry_run: True under ``--dry-run``: the tool is not called, but a tool that is asked to
            describe what it would do can read it.

    Example::

        @app.tool(read_only=True)
        def export_notes(ctx) -> dict:
            \"\"\"Export every note.\"\"\"
            notes = list(Note.all())
            for i, note in enumerate(notes):
                ctx.check_cancelled()
                ctx.progress(i + 1, len(notes), f"exported {note.title}")
            return {"notes": [n.to_dict() for n in notes]}
    """

    #: The most progress notifications sent per second for one call.
    MAX_PROGRESS_PER_SECOND = 10

    def __init__(self, *, surface: str, request=None, principal: Principal | None = None, dry_run: bool = False,
                 emit=None, progress_token=None, log_level: str | None = None, cancel: threading.Event | None = None,
                 on_progress=None):
        self.surface = surface
        self.request = request
        self.principal = principal
        self.dry_run = bool(dry_run)
        self._emit = emit
        self._token = progress_token
        self._log_level = log_level if log_level in LOG_LEVELS else None
        self._cancel = cancel if cancel is not None else threading.Event()
        self._expired = threading.Event()  # the call's deadline passed (not a cancel from the caller)
        self._on_progress = on_progress
        self._last = None          # the last progress value accepted
        self._sent_at = float("-inf")
        self._pending = None       # a progress update held back by the rate cap
        self._lock = threading.Lock()
        #: When the call must be over (a ``time.monotonic()`` instant), or None when unlimited.
        self.deadline: float | None = None
        #: How the call arrived, for the audit log: "stdio", "http" or None (in-process).
        self.transport: str | None = None

    def remaining(self) -> float | None:
        """Seconds left before the call's deadline (None when it has none). Long work checks it."""
        return None if self.deadline is None else max(self.deadline - time.monotonic(), 0.0)

    def run_in_thread(self, fn, *args, **kwargs):
        """Run ``fn`` on a new thread that carries this call's context (its deadline, strict-mode
        scope and audit trail), returning a ``concurrent.futures.Future``. A thread started any
        other way is not watched by strict mode."""
        import concurrent.futures

        future: concurrent.futures.Future = concurrent.futures.Future()
        context = contextvars.copy_context()

        def work():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(context.run(fn, *args, **kwargs))
            except BaseException as exc:  # noqa: BLE001 - handed to the caller
                future.set_exception(exc)

        threading.Thread(target=work, daemon=True, name="jongo-tool-thread").start()
        return future

    @property
    def cancelled(self) -> bool:
        """True once the caller has cancelled this call (or disconnected), or its deadline has passed."""
        return self._cancel.is_set() or self._expired.is_set()

    def check_cancelled(self) -> None:
        """Raise :class:`Cancelled` (``J438``) if the call has been cancelled, or ``J455`` if it ran
        past its deadline."""
        if self._cancel.is_set():
            raise Cancelled("the call was cancelled", code="J438")
        if self._expired.is_set():
            raise JongoError("the call ran past its time limit", code="J455", hint=hint_for("J455"))

    def progress(self, done, total=None, message: str | None = None) -> None:
        """Report progress: ``done`` of ``total`` (either may be a float), with an optional message.

        A value that doesn't increase is dropped, and at most ten updates a second are sent
        (the last one before the result always is).
        """
        if isinstance(done, bool) or not isinstance(done, (int, float)):
            return
        with self._lock:
            if self._last is not None and done <= self._last:
                return
            self._last = done
            params: dict[str, Any] = {"progress": done}
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                params["total"] = total
            if message is not None:
                from .guard import redact

                params["message"] = redact(str(message), 500)   # stripped and redacted, like a result
            now = time.monotonic()
            if now - self._sent_at < 1.0 / self.MAX_PROGRESS_PER_SECOND:
                self._pending = params
                return
            self._sent_at, self._pending = now, None
        self._send_progress(params)

    def flush(self) -> None:
        """Send a progress update the rate cap held back. Called before the result goes out."""
        with self._lock:
            params, self._pending = self._pending, None
        if params is not None:
            self._send_progress(params)

    def _send_progress(self, params: dict) -> None:
        if self._on_progress is not None:
            try:
                self._on_progress(params)
            except Exception:
                pass
        if self._emit is not None and self._token is not None and not self._cancel.is_set():
            self._emit({"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": self._token, **params}})

    def log(self, level: str, message: str, **data) -> None:
        """Write to Jongo's log and, if the MCP client asked for this level, send it as a notification.

        ``level`` is one of MCP's: debug, info, notice, warning, error, critical, alert,
        emergency. The message and data pass through the log redactor first.
        """
        from . import log as jlog
        from .monitor import redact

        level = level if level in LOG_LEVELS else "info"
        text = redact(str(message), 2000)
        safe = {str(k): redact(str(v), 500) for k, v in data.items()}
        jlog.get_logger("tools").log(_PY_LEVELS[level], text, extra=jlog.fields(surface=self.surface, **safe))
        if self._emit is None or self._log_level is None or self._cancel.is_set():
            return
        if LOG_LEVELS.index(level) < LOG_LEVELS.index(self._log_level):
            return
        payload: dict[str, Any] = {"message": text}
        if safe:
            payload["data"] = safe
        self._emit({"jsonrpc": "2.0", "method": "notifications/message",
                    "params": {"level": level, "logger": "jongo", "data": payload}})


# ----------------------------------------------------------------------------------- tools --


def _clean(text: str) -> str:
    """Remove control characters (keeping newlines and tabs) and invisible characters (the Unicode
    tag block, bidi controls, zero-width characters) from declared text that goes to an agent."""
    from .guard import strip_invisible

    return strip_invisible(_CONTROL.sub("", text))


def _out(value):
    """What leaves a tool, resource or prompt: secrets scrubbed, invisible characters removed."""
    from .guard import clean

    return clean(value)


def _where(fn) -> tuple[str | None, int | None]:
    code = getattr(fn, "__code__", None)
    return (code.co_filename, code.co_firstlineno) if code is not None else (None, None)


def _invalid(fn, message: str, hint: str | None = None, code: str = "J423") -> JongoError:
    file, line = _where(fn)
    return JongoError(message, code=code, hint=hint, file=file, line=line)


def _text_option(fn, value, what: str, code: str = "J423") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _invalid(fn, f"{what} must be a str written in the source, not {type(value).__name__}",
                       "descriptions are source code: write the text in the decorator or the docstring, "
                       "never build it from data", code)
    return _clean(value).strip()


def _description(fn, given) -> str:
    text = _text_option(fn, given, "description=")
    if text is None:
        doc = inspect.getdoc(fn)
        text = _clean(doc).strip() if isinstance(doc, str) else ""
    return text


class Tool:
    """One function marked with ``@app.tool``: its MCP description and its CLI command.

    You get one from ``app.tools[name]`` (or ``fn.tool``); ``@app.tool`` builds it.
    """

    def __init__(self, app, function, *, name: str, title: str | None, description: str, read_only: bool,
                 destructive: bool | None, idempotent: bool, open_world: bool, scopes, surfaces, confirm: str | None,
                 examples, output, implicit: bool = False, timeout: float | None = None,
                 max_output: int | None = None, on_overflow: str = "error", untrusted=None,
                 audit_args: str = "digest"):
        self.app = app
        #: What the audit log keeps of the arguments: "digest" (a sha256 and the keys) or "redacted".
        self.audit_args = audit_args
        #: Whether results carry content from outside the server's control: True, False or "wrap"
        #: (also mark the text with boundary lines). Unstated: True for an open_world tool.
        self.untrusted = bool(open_world) if untrusted is None else untrusted
        #: Seconds the call may take (None: the app's tool_timeout), bytes its encoded result may
        #: take (None: the app's tool_max_output), and what happens past that ("error" or "truncate").
        self.timeout = timeout
        self.max_output = max_output
        self.on_overflow = on_overflow
        #: The :class:`jongo.rpc.ServerFunction` that validates and runs the call.
        self.function = function
        self.name = name
        self.title = title
        self.description = description
        self.read_only = bool(read_only)
        self.destructive = destructive
        self.idempotent = bool(idempotent)
        self.open_world = bool(open_world)
        self.scopes = tuple(scopes)
        self.surfaces = tuple(surfaces)
        self.confirm = confirm
        self.examples = [dict(e) for e in examples]
        self.output = output
        #: True for an unmarked ``@server`` function the 0.6.0 developer server exposes.
        self.implicit = implicit

    @property
    def id(self) -> str:
        return self.function.id

    @property
    def fn(self):
        return self.function.fn

    @property
    def is_destructive(self) -> bool:
        """Read-only tools aren't; a tool that doesn't say (``destructive=None``) is."""
        return not self.read_only and self.destructive is not False

    @property
    def stated(self) -> bool:
        """Whether the definition says if the tool is destructive (``jongo check`` wants it to: J426)."""
        return self.read_only or self.destructive is not None

    def annotations(self) -> dict:
        """The four MCP annotations, always explicit."""
        return {"readOnlyHint": self.read_only, "destructiveHint": self.is_destructive,
                "idempotentHint": self.idempotent, "openWorldHint": self.open_world}

    def input_schema(self) -> dict:
        from .schema import function_schema

        return function_schema(self.function)

    def value_schema(self) -> dict | None:
        """The schema of the value the function returns, unwrapped (None: no promise)."""
        if self.output is False or self.implicit:
            return None
        if isinstance(self.output, dict):
            return self.output
        from .schema import output_schema

        return output_schema(self.function)

    def wraps(self) -> bool | None:
        """Whether results go out as ``{"result": value}``: True/False by the schema, None to decide per value."""
        schema = self.value_schema()
        if schema is None:
            return None
        return not (schema.get("type") == "object" and "anyOf" not in schema)

    def output_schema(self) -> dict | None:
        """The MCP ``outputSchema``: the value's schema, wrapped when the value isn't an object."""
        schema = self.value_schema()
        if schema is None:
            return None
        if self.wraps():
            return {"type": "object", "properties": {"result": schema}, "required": ["result"]}
        return schema

    def summary(self) -> str:
        return self.description.strip().splitlines()[0] if self.description.strip() else ""

    def describe(self) -> dict:
        """Name, description, schemas, annotations and the rest, as data (for ``describe`` and the manifest)."""
        return {
            "name": self.name, "title": self.title, "description": self.description,
            "function": self.id, "scopes": list(self.scopes), "surfaces": list(self.surfaces),
            "annotations": self.annotations(), "destructive": self.is_destructive, "stated": self.stated,
            "login_required": bool(self.function.login_required),
            "admin_required": bool(self.function.admin_required),
            "rate_limit": str(self.function.rate_limit) if self.function.rate_limit is not None else None,
            "confirm": self.confirm, "examples": self.examples,
            "input_schema": self.input_schema(), "output_schema": self.output_schema(),
            "untrusted": bool(self.untrusted), "timeout": tool_timeout(self.app, self),
            "max_output": tool_max_output(self.app, self),
        }

    def __repr__(self):
        return f"<tool {self.name}>"


def define_tool(app, fn, *, name=None, title=None, description=None, read_only=False, destructive=None,
                idempotent=False, open_world=False, scopes=(), login_required=False, admin_required=False,
                rate_limit=None, surfaces=SURFACES, confirm=None, examples=(), output=True, timeout=None,
                max_output=None, on_overflow="error", untrusted=None, audit_args="digest"):
    """What ``@app.tool`` does; see :meth:`jongo.Jongo.tool`."""
    from .rpc import ServerFunction

    target = fn.fn if isinstance(fn, ServerFunction) else fn
    if not callable(target) or not hasattr(target, "__code__"):
        raise JongoError(f"@app.tool decorates a function, not {type(fn).__name__}", code="J423",
                         hint="put @app.tool directly above a def (or above @server)")
    if isinstance(fn, ServerFunction):
        if fn.tool is not None:
            raise _invalid(target, f"{target.__name__}() is already a tool ({fn.tool.name})")
        given = [k for k, v in (("login_required", login_required), ("admin_required", admin_required),
                                ("rate_limit", rate_limit)) if v]
        if given and fn.registered:
            raise _invalid(target, f"{', '.join(given)} given to @app.tool on {target.__name__}(), which is "
                                   "also @server", "say it once, on @server: the browser and agents share the guards")
        function = fn
    else:
        function = ServerFunction(target, login_required=login_required, admin_required=admin_required,
                                  rate_limit=rate_limit, register=False)
    name = target.__name__ if name is None else name
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise _invalid(target, f"tool name {name!r} isn't valid: use lowercase letters, digits and _, "
                               "starting with a letter, at most 64 characters", "e.g. name=\"add_note\"")
    if name.startswith("jongo_"):
        raise _invalid(target, f"tool name {name!r} starts with jongo_, which the framework's own tools use")
    existing = app.tools.get(name)
    if existing is not None and existing.fn is not target:
        file, line = _where(existing.fn)
        raise _invalid(target, f"two tools are called {name!r} (the other is at {file}:{line})",
                       "give one of them name=\"...\"")
    if read_only and destructive:
        raise _invalid(target, f"{name}: read_only=True and destructive=True contradict each other")
    if destructive is not None and not isinstance(destructive, bool):
        raise _invalid(target, f"{name}: destructive= must be True, False or left out")
    title = _text_option(target, title, "title=")
    text = _description(target, description)
    confirm = _text_option(target, confirm, "confirm=")
    if isinstance(scopes, str):
        scopes = [scopes]
    if not all(isinstance(s, str) and s and not s.isspace() for s in scopes):
        raise _invalid(target, f"{name}: scopes= takes a list of scope names, e.g. [\"notes:read\"]")
    if isinstance(surfaces, str):
        surfaces = [surfaces]
    bad = [s for s in surfaces if s not in SURFACES]
    if bad or not surfaces:
        raise _invalid(target, f"{name}: surfaces= takes \"mcp\", \"cli\" and/or \"agent\", not {bad or 'nothing'}")
    if not all(isinstance(e, dict) for e in examples):
        raise _invalid(target, f"{name}: each of examples= is a dict of arguments, e.g. {{\"title\": \"Buy milk\"}}")
    if not (output is True or output is False or isinstance(output, dict)):
        raise _invalid(target, f"{name}: output= is True, False or a JSON Schema dict")
    if function.ctx_param is None and "ctx" in function.signature.parameters:
        function.ctx_param = "ctx"
    timeout, max_output = _limits(target, name, timeout, max_output)
    if on_overflow not in ("error", "truncate"):
        raise _invalid(target, f'{name}: on_overflow= is "error" or "truncate"')
    if untrusted not in (None, True, False, "wrap"):
        raise _invalid(target, f'{name}: untrusted= is True, False or "wrap"')
    if audit_args not in ("digest", "redacted"):
        raise _invalid(target, f'{name}: audit_args= is "digest" or "redacted"')
    tool = Tool(app, function, name=name, title=title, description=text, read_only=read_only,
                destructive=destructive, idempotent=idempotent, open_world=open_world, scopes=scopes,
                surfaces=surfaces, confirm=confirm, examples=examples, output=output, timeout=timeout,
                max_output=max_output, on_overflow=on_overflow, untrusted=untrusted, audit_args=audit_args)
    function.tool = tool
    app.tools[name] = tool
    return function


def _limits(fn, name, timeout, max_output, code: str = "J423"):
    """``timeout=`` and ``max_output=`` checked: a positive number of seconds and of bytes, or None."""
    if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0):
        raise _invalid(fn, f"{name}: timeout= is a number of seconds above 0 (or None for the app's default)",
                       code=code)
    if max_output is not None and (isinstance(max_output, bool) or not isinstance(max_output, int) or max_output < 1):
        raise _invalid(fn, f"{name}: max_output= is a number of bytes (or None for the app's default)", code=code)
    return (float(timeout) if timeout is not None else None), max_output


def implicit_tool(app, function, name: str) -> Tool:
    """A Tool for an unmarked ``@server`` function the developer server (``jongo mcp``) exposes."""
    doc = inspect.getdoc(function.fn)
    notes = []
    if function.admin_required:
        notes.append("Admins only.")
    elif function.login_required:
        notes.append("Requires a signed-in user.")
    if function.rate_limit is not None:
        notes.append(f"Rate limit: {function.rate_limit}.")
    description = " ".join(part for part in (_clean(doc).strip() if doc else f"The app's server function "
                                             f"{function.id}.", *notes) if part)
    return Tool(app, function, name=name, title=function.fn.__name__.replace("_", " ").capitalize(),
                description=description, read_only=False, destructive=None, idempotent=False, open_world=False,
                scopes=(), surfaces=SURFACES, confirm=None, examples=(), output=False, implicit=True)


# -------------------------------------------------------------------------------- pipeline --


class Outcome:
    """The result of :func:`run_tool`: ``ok`` and ``value``, or ``ok=False`` and ``error``.

    ``error`` is ``{code, type, message, hint, status, errors, retry_after, explain}`` (the keys
    that apply). Each surface renders it its own way: an MCP tool error, the CLI's envelope and
    exit status.
    """

    __slots__ = ("ok", "value", "error", "dry_run", "truncated", "output_bytes", "untrusted", "audit_id")

    def __init__(self, ok: bool, value=None, error: dict | None = None, dry_run: bool = False):
        self.ok, self.value, self.error, self.dry_run = ok, value, error, dry_run
        self.truncated = False
        self.output_bytes = 0
        self.untrusted = False
        self.audit_id = None

    def __repr__(self):
        return f"<Outcome ok {self.value!r}>" if self.ok else f"<Outcome error {self.error.get('code')}>"


def local_request(app, method: str = "POST", path: str = "/_jongo/mcp"):
    """A request standing in for one, for calls that don't come over HTTP (stdio, the CLI)."""
    import io

    from .http import IN_PROCESS_HOST, Request

    path, _, query = path.partition("?")
    environ = {
        "REQUEST_METHOD": method, "PATH_INFO": path.encode("utf-8").decode("latin-1"), "QUERY_STRING": query,
        "SERVER_NAME": "mcp.local", "SERVER_PORT": "80", "SERVER_PROTOCOL": "HTTP/1.1", "HTTP_HOST": "mcp.local",
        "REMOTE_ADDR": "127.0.0.1", "wsgi.input": io.BytesIO(b""), "wsgi.url_scheme": "http",
        "wsgi.errors": io.StringIO(), "CONTENT_LENGTH": "0", "CONTENT_TYPE": "",
        IN_PROCESS_HOST: "mcp.local",  # made up in-process: the app's Host check lets it through
    }
    request = Request(environ, app)
    app._load_session(request)
    return request


def detail_for(app, detail: bool | None) -> bool:
    """Whether errors from the app's own code show their message and location (dev mode only)."""
    return app._status_open() if detail is None else bool(detail)


def failure(app, exc: BaseException, detail: bool, *, surface: str = "mcp", tool: str | None = None) -> dict:
    """The error dict for an exception: what a browser would be told, plus the code and hint.

    In production an exception from the app's own code says only "Server error" and its code;
    in dev the message, file, line and (redacted) traceback are added. Either way an
    unexpected exception is logged at ERROR on the ``jongo.tools`` logger (stderr), redacted,
    with the tool's name, the code and the traceback: the operator can act on it even when
    the caller was told only "Server error".
    """
    from .guard import GuardError, error_fields
    from .monitor import redact

    guard = exc if isinstance(exc, GuardError) else getattr(exc, "guard", None)
    if isinstance(guard, GuardError):
        # A capability refusal: the framework's own words (already scrubbed), shown in full even
        # in production, with what it is about and whether a retry can help.
        error = error_fields(guard)
        error["explain"] = f"jongo explain {error['code']}"
        _log_refusal(error, tool, surface)
        return error
    code, hint = classify(exc)
    expected = isinstance(exc, HTTPError) or type(exc).__name__ == "ValidationError" or code in (
        "J425", "J437", "J438", "J423", "J424", "J455", "J456", "J457", "J458", "J459")
    if code == "J000":
        code, hint = "J407", hint_for("J407")
    error: dict[str, Any] = {"code": code, "type": type(exc).__name__}
    if expected or detail:
        message = getattr(exc, "message", None)
        error["message"] = message if isinstance(message, str) else str(exc)
        error["message"] = redact(error["message"], 2000)   # stripped, redacted and capped, whoever raised it
        if hint:
            # Argument hints are written for browser code; an agent reads the tool's inputSchema instead.
            error["hint"] = hint.replace(" (convert it in the browser before the call)", " (see the tool's input "
                                                                                         "schema)")
    else:  # production, and the app's own code raised: say no more than a browser would be told
        error["message"] = "Server error"
    errors = getattr(exc, "errors", None)
    if isinstance(errors, dict):
        error["errors"] = {redact(str(k), 100): redact(str(v), 500) for k, v in list(errors.items())[:100]}
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        error["status"] = status
    elif not expected:
        error["status"] = 500
    if getattr(exc, "retry_after", None):
        error["retry_after"] = exc.retry_after
    if code in _LIMIT_CODES:  # a limit (contract 10.3): which capability, and whether a retry can help
        error["capability"] = "limit"
        stated = getattr(exc, "retryable", None)
        error["retryable"] = bool(stated) if stated is not None else code in ("J455", "J457")
        if getattr(exc, "still_running", False):
            error["still_running"] = True
        error["status"] = {"J455": 504, "J456": 413, "J457": 429, "J458": 413}[code]
    if detail and not expected:
        file, line = app_location(exc, app.root)
        if file:
            error["file"], error["line"] = file, line
        error["traceback"] = redact(_trace(exc), 4100)
    error["explain"] = f"jongo explain {code}"
    if not expected:
        try:
            app.monitor.record_error(exc, rid=None, method=surface.upper(), path="/_jongo/mcp", root=app.root,
                                     code=code, hint=hint)
        except Exception:
            pass
        if surface != "cli":  # the CLI's envelope already carries it (and --debug shows the traceback)
            _log_failure(exc, code, tool, surface)
    return error


_LIMIT_CODES = ("J455", "J456", "J457", "J458")


def _trace(exc: BaseException) -> str:
    """The traceback text, its head and tail kept when it is long (the head says what it is)."""
    text = "".join(traceback.format_exception(exc))
    return text if len(text) <= 4000 else text[:1000] + "\n  ...\n" + text[-3000:]


def _log_refusal(error: dict, tool: str | None, surface: str) -> None:
    """One WARNING line for a capability refusal, so the operator sees what a tool tried."""
    from . import log as jlog

    try:
        jlog.get_logger("tools").warning("tool %s refused [%s] on %s: %s", tool or "?", error["code"], surface,
                                         error["message"], extra=jlog.fields(code=error["code"], tool=tool,
                                                                             capability=error.get("capability")))
    except Exception:
        pass


def _log_failure(exc: BaseException, code: str, tool: str | None, surface: str) -> None:
    """One ERROR line for a tool that raised, on stderr: never a secret (it is redacted), never silent."""
    from . import log as jlog
    from .monitor import redact

    try:
        trace = redact(_trace(exc), 4100)
        text = redact(f"{type(exc).__name__}: {exc}", 2000)
        jlog.get_logger("tools").error("tool %s failed [%s] on %s: %s\n%s", tool or "?", code, surface, text,
                                       trace.rstrip(), extra=jlog.fields(code=code, tool=tool, surface=surface))
    except Exception:  # logging must never turn one failure into two
        pass


def _shown_arguments(function, bound) -> dict:
    """The coerced arguments as JSON, for ``--dry-run``: a model row appears as its id."""
    from .vdom import to_json_data

    out = {}
    for name, value in bound.arguments.items():
        if (function.wants_request and name == "request") or name == function.ctx_param:
            continue
        if hasattr(value, "_meta") and hasattr(value, "pk"):
            out[name] = value.pk
            continue
        try:
            out[name] = to_json_data(value, name)
        except Exception:
            out[name] = str(value)
    return out


def run_tool(app, tool: Tool, arguments: dict, *, request, principal: Principal, surface: str,
             ctx: ToolContext | None = None, dry_run: bool = False, detail: bool | None = None,
             timeout_cap: float | None = None) -> Outcome:
    """Run one tool call through every check, in order, and return its :class:`Outcome`.

    See :func:`_run_tool` for the steps. Every call, whatever its outcome (a result, an error,
    a refusal, a cancel, a timeout), leaves one audit record when the app's audit log is on.
    """
    from .audit import audit_log_for, outcome_of
    from .guard import audit_record, upstream_log

    log = audit_log_for(app)
    started = time.perf_counter()
    record_id = os.urandom(8).hex()
    shared = dict(server=server_identity(app), principal=principal.name, target=("tool", tool.name),
                  arguments=arguments if isinstance(arguments, dict) else {}, destructive=tool.is_destructive,
                  dry_run=dry_run, record_values=tool.audit_args == "redacted", record_id=record_id)

    def late(final: str) -> None:
        """The body of a call that timed out has really ended (D3): its second record."""
        log.record(audit_record(surface=audit_surface(surface, ctx), outcome="finished_after_timeout", final=final,
                                duration_ms=(time.perf_counter() - started) * 1000, output_bytes=0, **shared))

    with upstream_log() as calls:
        outcome = _run_tool(app, tool, arguments, request=request, principal=principal, surface=surface, ctx=ctx,
                            dry_run=dry_run, detail=detail, on_late=late if log is not None else None,
                            timeout_cap=timeout_cap)
    if log is not None:
        error = outcome.error or {}
        record = audit_record(surface=audit_surface(surface, ctx), outcome=outcome_of(outcome.error),
                              duration_ms=(time.perf_counter() - started) * 1000, output_bytes=outcome.output_bytes,
                              code=error.get("code"), capability=error.get("capability"), upstream=calls, **shared)
        if log.record(record):
            outcome.audit_id = record["id"]
    return outcome


def server_identity(app) -> dict:
    """``{"name", "version"}`` of the server, for audit records."""
    version = getattr(app, "version", None)
    if not version:
        entry = getattr(app, "cli_entry", None)
        version = getattr(entry, "version", None) or "0+local"
    return {"name": str(getattr(app, "server_name", None) or app.name), "version": str(version)}


def audit_surface(surface: str, ctx=None) -> str:
    if surface == "agent":  # an in-app agent: recorded under the surface its run came in on
        origin = getattr(ctx, "transport", None)
        return origin if origin in ("mcp-stdio", "mcp-http", "cli", "http") else "http"
    if surface == "cli":
        return "cli"
    if surface == "rpc":
        return "http"
    return "mcp-http" if getattr(ctx, "transport", None) == "http" else "mcp-stdio"


def _run_tool(app, tool: Tool, arguments: dict, *, request, principal: Principal, surface: str,
              ctx: ToolContext | None = None, dry_run: bool = False, detail: bool | None = None,
              on_late=None, timeout_cap: float | None = None) -> Outcome:
    """Run one tool call through every check, in order, and return its :class:`Outcome`.

    The order (each step can refuse; none is skipped on any surface):

    1. the tool is offered on this surface;
    2. the principal holds every scope the tool needs (``J424``);
    3. ``login_required`` / ``admin_required`` against the user (``J208`` / ``J209``);
    4. the rate limit, on the same counter a browser call uses (only checked, not spent, in a dry run);
    5. the arguments: unknown names (``J404``), each value coerced (``J403``), a ``forms.Schema``
       cleaned, a model loaded (``J411``);
    6. ``dry_run``: stop here, returning the coerced arguments;
    7. the call itself, with ``ctx``, and the result made JSON (``J437``: a generator consumed, a
       ``to_dict()`` called), all on the call's thread, inside its deadline, slot and strict mode;
    8. the result stripped of invisible characters, redacted, capped as it will be sent (``J456``)
       and checked against the output schema (``J425``).

    Parameters:
        request: the request the call carries; its ``user`` must already be set.
        principal: who is calling.
        surface: ``"mcp"`` or ``"cli"``.

    Example::

        outcome = run_tool(app, app.tools["add_note"], {"data": {"title": "Buy milk"}},
                           request=local_request(app), principal=LOCAL, surface="cli")
        outcome.ok, outcome.value
    """
    from .http import Response
    from .ratelimit import check as _check_rate
    from .schema import conforms
    from .vdom import to_json_data

    function = tool.function
    detail = detail_for(app, detail)
    marked = {"untrusted": False}
    try:
        if surface not in tool.surfaces:
            raise HTTPError(404, f"no tool named {tool.name!r}", code="J421")
        missing = principal.missing(tool.scopes)
        if missing:
            raise HTTPError(403, f"{tool.name} needs the scope(s) {', '.join(missing)}, which this caller doesn't "
                                 "hold", code="J424")
        function.check_access(request)
        if function.rate_limit is not None:
            identities = None
            if principal.kind == "token" and getattr(request, "user", None) is None:
                from .ratelimit import _address

                identities = [f"token:{principal.name}", f"ip:{_address(request)}"]
            _check_rate(request, function.rate_limit, f"@server {function.id}", identities=identities,
                        peek=dry_run)
        if not isinstance(arguments, dict):
            raise HTTPError(400, f"the arguments of {tool.name} must be an object", code="J404")
        if ctx is None:
            ctx = ToolContext(surface=surface, request=request, principal=principal, dry_run=dry_run)
        bound = function.bind(request, [], arguments, ctx)
        if dry_run:
            return Outcome(True, _shown_arguments(function, bound), dry_run=True)
        from .guard import _UNTRUSTED

        token = _UNTRUSTED.set(marked)  # guard.untrusted(value) inside the call sets it
        ctx.on_late = on_late

        def materialise(result):
            # On the call's thread: a generator or to_dict() is tool code too.
            if isinstance(result, Response):
                location = result.headers.get("Location")
                if not location:
                    raise HTTPError(500, "a tool can return data or redirect(), not other responses", code="J408")
                result = {"redirect": location}
            try:
                return to_json_data(result, f"{tool.name}() result")
            except JongoError as exc:
                raise JongoError(f"{tool.name}() returned something that isn't JSON: {exc}", code="J437",
                                 hint=hint_for("J437")) from None

        retryable = (tool.read_only or tool.idempotent) and not tool.is_destructive
        try:
            timeout = tool_timeout(app, tool)
            if timeout_cap is not None:  # the caller's own deadline (an agent run's time budget) is tighter
                timeout = timeout_cap if timeout is None else min(timeout, timeout_cap)
            value = run_limited(app, tool.name, lambda: function.call_raw(bound), timeout, ctx,
                                finish=materialise, retryable=retryable)
        finally:
            _UNTRUSTED.reset(token)
        ctx.flush()
        value = _out(value)  # D2: invisible characters stripped and secrets redacted, then measured as sent
        transport = "cli" if surface == "cli" else ("http" if getattr(ctx, "transport", None) == "http" else "stdio")
        value, truncated, size = _cap_output(tool, value, tool_max_output(app, tool), transport)
        schema = tool.value_schema()
        if schema is not None:
            problems = conforms(value, schema)
            if problems:
                if detail:
                    message = f"{tool.name}() returned a value its output schema doesn't allow: {problems[0]}"
                else:
                    from . import log as jlog

                    jlog.get_logger("tools").error("tool %s returned a value its output schema doesn't allow: %s",
                                                   tool.name, problems[0], extra=jlog.fields(code="J425"))
                    message = "Server error"
                raise JongoError(message, code="J425", hint=hint_for("J425") if detail else None)
        outcome = Outcome(True, value)
        outcome.truncated, outcome.output_bytes = truncated, size
        outcome.untrusted = bool(tool.untrusted) or marked["untrusted"]
        return outcome
    except Exception as exc:  # noqa: BLE001 - every failure becomes data
        outcome = Outcome(False, error=failure(app, exc, detail, surface=surface, tool=tool.name))
        outcome.untrusted = bool(tool.untrusted) or marked["untrusted"]
        return outcome


# ---------------------------------------------------------------------------------- limits --

#: Extra time the caller waits past a deadline, so a helper that stops exactly at the deadline
#: (an upstream, a program) reports its own error instead of racing the tool's.
DEADLINE_GRACE = 0.25


def tool_timeout(app, tool) -> float | None:
    return tool.timeout if tool.timeout is not None else getattr(app, "tool_timeout", None)


def tool_max_output(app, tool) -> int | None:
    return tool.max_output if tool.max_output is not None else getattr(app, "tool_max_output", None)


def _slots(app):
    slots = getattr(app, "_tool_slots", None)
    if slots is None:
        limit = getattr(app, "tool_max_concurrent", None)
        slots = threading.BoundedSemaphore(limit) if limit else False
        app._tool_slots = slots
    return slots


def run_limited(app, name: str, call, timeout: float | None, ctx=None, *, finish=None, retryable: bool = True):
    """Step 7 of :func:`run_tool`: ``call()`` under the app's concurrency cap and the call's deadline.

    The function runs on its own thread (carrying this context), and so does ``finish(result)``
    (turning the result into data: a generator consumed, ``to_dict()`` called), inside the
    call's deadline and strict mode. The caller waits until the deadline; past it, it is
    answered ``J455`` ("timed out; it may still be running": a Python thread can't be killed),
    retryable only when ``retryable`` (a read-only or idempotent tool), and the call is marked
    cancelled. The body keeps its slot until it really returns, so the cap is never exceeded:
    when every slot is held the app answers ``J457``. ``ctx.on_late(final)``, when set, is
    called when a timed-out body ends, with "ok", "error", "refused" or "cancelled". A tool
    server whose slots have all been held by timed-out bodies for ``stuck_grace`` seconds
    reports itself unhealthy, and :data:`HEALTH_WINDOW` seconds later exits with status 7 (see
    :func:`stuck_report`). When no thread
    can be started the call is refused with ``J457``; it is never run inline. An async function
    is cancelled by asyncio's own timeout.
    """
    import concurrent.futures

    slots = _slots(app)
    if slots and not slots.acquire(blocking=False):
        raise JongoError(f"{name}: the server is already running {app.tool_max_concurrent} tool calls (including "
                         "ones that timed out and haven't returned yet)", code="J457", hint=hint_for("J457"))
    if getattr(app, "tool_server", False):
        from ._stdredact import install as redact_stderr

        redact_stderr()  # D2: what tool code prints or logs on stderr is redacted too
    deadline = time.monotonic() + timeout if timeout else None
    if ctx is not None:
        ctx.deadline = deadline
    future: concurrent.futures.Future = concurrent.futures.Future()
    context = contextvars.copy_context()
    status = {"expired": False, "done": False}
    status_lock = threading.Lock()
    on_late = getattr(ctx, "on_late", None)
    key = object()

    policy = getattr(app, "_policy", None)
    strict = policy is not None and policy.enforce == "strict"
    if strict:
        from .guard._core import install_tripwire

        install_tripwire()  # once per process; it acts only inside a strict call's scope

    def work():
        from .guard import deadline_scope, scope

        failed = None
        try:
            with worker_scope(), _calling(name), deadline_scope(deadline), \
                    (scope(policy) if strict else contextlib.nullcontext()) as state:
                result = call()
                if inspect.isawaitable(result):
                    result = _await_until(result, deadline, name)
                if finish is not None:
                    result = finish(result)
                if state is not None and state.violation is not None:
                    raise state.violation  # the tool caught the refusal and went on: the call still fails
            future.set_result(result)
        except BaseException as exc:  # noqa: BLE001 - handed to the caller
            failed = exc
            future.set_exception(exc)
        finally:
            with status_lock:
                status["done"] = True
                late = status["expired"]
            if late:
                _unstick(app, key)
                if on_late is not None:
                    with contextlib.suppress(Exception):
                        on_late(_final_outcome(failed))
            if slots:
                slots.release()

    thread = threading.Thread(target=context.run, args=(work,), daemon=True, name=f"jongo-tool-{name}")
    try:
        thread.start()
    except RuntimeError:  # no thread to be had (out of threads, or shutting down): refuse, never run it inline
        if slots:
            slots.release()
        raise JongoError(f"{name}: the server couldn't start a thread for the call, so it didn't run", code="J457",
                         hint=hint_for("J457")) from None
    try:
        return future.result(None if deadline is None else timeout + DEADLINE_GRACE)
    except concurrent.futures.TimeoutError:
        with status_lock:
            finished = status["done"]
            status["expired"] = not finished
        if finished:
            return future.result()
        if ctx is not None:
            ctx._expired.set()
        app._abandoned = getattr(app, "_abandoned", 0) + 1
        _stick(app, key)
        error = JongoError(f"{name} timed out after {timeout:g} s and may still be running (a Python thread can't be "
                           "stopped), so what it does may still happen" + ("" if retryable else "; retrying could "
                                                                            "do it twice"),
                           code="J455", hint=hint_for("J455"))
        error.retryable = retryable
        error.still_running = True
        raise error from None


#: Seconds every slot may be held by timed-out bodies before a tool server gives up (D3).
STUCK_GRACE = 60.0
#: Seconds a stuck tool server reports unhealthy (GET /health: 503) before it exits with status 7.
HEALTH_WINDOW = 2.0
_STUCK_LOCK = threading.Lock()


def _final_outcome(exc) -> str:
    if exc is None:
        return "ok"
    from .guard import GuardError

    if isinstance(exc, GuardError) or getattr(exc, "guard", None) is not None:
        return "refused"
    if isinstance(exc, Cancelled) or getattr(exc, "code", None) == "J438":
        return "cancelled"
    return "error"


def stuck_grace(app) -> float | None:
    """A tool server's ``stuck_grace`` (seconds; ``None``/0 turns the exit off); other apps: None."""
    if not getattr(app, "tool_server", False):
        return None
    value = getattr(app, "stuck_grace", STUCK_GRACE)
    return float(value) if value else None


def stuck_report(app) -> dict | None:
    """``{"stuck", "slots", "for_seconds"}`` when every tool slot has been held for ``stuck_grace``
    seconds by calls that timed out and are still running; ``None`` when the server is healthy."""
    grace = stuck_grace(app)
    limit = getattr(app, "tool_max_concurrent", None)
    if not grace or not limit:
        return None
    now = time.monotonic()
    with _STUCK_LOCK:
        ages = [now - since for since in getattr(app, "_stuck", {}).values()]
    old = [age for age in ages if age >= grace]
    if len(old) < limit:
        return None
    return {"stuck": len(old), "slots": limit, "for_seconds": round(min(old), 1)}


def _stick(app, key) -> None:
    with _STUCK_LOCK:
        if not isinstance(app.__dict__.get("_stuck"), dict):
            app._stuck = {}
        app._stuck[key] = time.monotonic()
    grace = stuck_grace(app)
    if grace:
        # /health reports 503 from stuck_grace on; the exit waits HEALTH_WINDOW more, so a probe sees it.
        timer = threading.Timer(grace + HEALTH_WINDOW + 0.05, _exit_if_stuck, args=(app,))
        timer.daemon = True
        timer.start()


def _unstick(app, key) -> None:
    with _STUCK_LOCK:
        getattr(app, "_stuck", {}).pop(key, None)


def _exit_if_stuck(app) -> None:
    """Every slot held by bodies that won't return: nothing more can run, so exit (status 7) and
    let the harness start a fresh server, with one line on stderr saying why."""
    report = stuck_report(app)
    if report is None:
        return
    try:
        from ._stdredact import drain

        drain()   # held partial lines go out (scrubbed) before the hard exit
    except Exception:  # noqa: BLE001
        pass
    try:
        stream = sys.__stderr__ or sys.stderr
        stream.write(f"jongo: every tool slot ({report['slots']}) has been held for {report['for_seconds']:g} s by "
                     f"calls that timed out and are still running; exiting with status 7 so the server is restarted "
                     f"(stuck_grace={stuck_grace(app):g} s)\n")
        stream.flush()
    finally:
        os._exit(7)


def _await_until(awaitable, deadline, name):
    import asyncio

    async def bounded():
        if deadline is None:
            return await awaitable
        try:
            return await asyncio.wait_for(awaitable, max(deadline - time.monotonic(), 0.001))
        except asyncio.TimeoutError:
            raise JongoError(f"{name} ran past its time limit", code="J455", hint=hint_for("J455")) from None

    from .guard import trusted

    with trusted():  # the loop's own plumbing (a socket pair) is the framework's, not the tool's
        loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(bounded())
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())  # an async generator's cleanup is tool code
        finally:
            with trusted():
                loop.close()


def _measure(value, limit: int, transport: str = "stdio") -> int:
    """Bytes ``value`` takes on the wire, stopping (with limit + 1) as soon as it passes ``limit``.

    ``transport`` is how it is sent. Over MCP (``"stdio"``, ``"http"``) a result is its text (JSON
    with ``indent=2``) as a JSON string, plus the structured copy, encoded as that transport
    encodes the message: UTF-8 on stdio, ASCII with ``\\u`` escapes over HTTP (a CJK character
    is 6 bytes there, an emoji 12). In the CLI (``"cli"``) it is the compact UTF-8 envelope value.
    """
    if isinstance(value, str) and len(value) > limit:
        return limit + 1
    ascii_only = transport == "http"
    total = 0
    if transport != "cli":
        text = json.JSONEncoder(ensure_ascii=False, indent=2, default=str, check_circular=False)
        for chunk in text.iterencode(value):
            escaped = json.dumps(chunk, ensure_ascii=ascii_only)   # the text, as a JSON string on the wire
            total += (len(escaped) if escaped.isascii() else len(escaped.encode("utf-8"))) - 2
            if total > limit:
                return limit + 1
        total += 2 if isinstance(value, dict) else 2 + len('{"result":}')
    copy = json.JSONEncoder(ensure_ascii=ascii_only, separators=(",", ":"), default=str, check_circular=False)
    for chunk in copy.iterencode(value):
        total += len(chunk) if chunk.isascii() else len(chunk.encode("utf-8"))
        if total > limit:
            return limit + 1
    return total


def _cap_output(tool, value, limit: int | None, transport: str = "stdio"):
    """``(value, truncated, size)``: the value within ``limit`` bytes as sent (see :func:`_measure`),
    cut when the tool allows it, else J456."""
    if not limit:
        return value, False, 0

    def measure(item, cap):  # the transport is fixed for this call
        return _measure(item, cap, transport)

    size = measure(value, limit)
    if size <= limit:
        return value, False, size
    if tool.on_overflow == "truncate":
        if isinstance(value, str):
            low, high = 0, min(len(value), limit)
            while low < high:  # the longest prefix that fits, cut on a character boundary
                mid = (low + high + 1) // 2
                if measure(value[:mid], limit) <= limit:
                    low = mid
                else:
                    high = mid - 1
            cut = value[:low]
            return cut, True, measure(cut, limit)
        if isinstance(value, list):
            low, high = 0, len(value)
            while low < high:
                mid = (low + high + 1) // 2
                if measure(value[:mid], limit) <= limit:
                    low = mid
                else:
                    high = mid - 1
            cut = value[:low]
            return cut, True, measure(cut, limit)
    raise JongoError(f"{tool.name}() returned more than {limit} bytes; nothing was sent", code="J456",
                     hint="page it or narrow the query (or set max_output= / on_overflow=\"truncate\" on @app.tool)")


# ------------------------------------------------------------------------------- resources --

_RESERVED_SCHEMES = ("jongo", "file", "http", "https")
_VARIABLE = re.compile(r"\{([^{}]*)\}")
_SCHEME = re.compile(r"([a-zA-Z][a-zA-Z0-9+.\-]*):")


class Resource:
    """One ``@app.resource``: a fixed URI, or a URI template with ``{name}`` variables."""

    def __init__(self, app, fn, uri: str, *, name: str, title, description: str, mime_type, scopes, login_required,
                 admin_required, lister, variables: list[str], timeout: float | None = None,
                 max_output: int | None = None, untrusted=True):
        self.app = app
        #: Resource contents are marked untrusted unless declared untrusted=False.
        self.untrusted = untrusted
        self.timeout = timeout
        self.max_output = max_output
        self.fn = fn
        self.uri = uri
        self.name = name
        self.title = title
        self.description = description
        self.mime_type = mime_type
        self.scopes = tuple(scopes)
        self.login_required = bool(login_required or admin_required)
        self.admin_required = bool(admin_required)
        self.lister = lister
        self.variables = variables
        parts, last = [], 0
        for match in _VARIABLE.finditer(uri):
            parts.append(re.escape(uri[last:match.start()]))
            parts.append(f"(?P<{match.group(1)}>[^/]+)")
            last = match.end()
        parts.append(re.escape(uri[last:]))
        self._pattern = re.compile("".join(parts), re.DOTALL)

    @property
    def is_template(self) -> bool:
        return bool(self.variables)

    def match(self, uri: str) -> dict | None:
        """The variables of ``uri`` (percent-decoded once), or None if it isn't this resource."""
        if not self.is_template:
            return {} if uri == self.uri else None
        found = self._pattern.fullmatch(uri)
        if found is None:
            return None
        return {k: urllib.parse.unquote(v) for k, v in found.groupdict().items()}

    def listing(self) -> dict:
        out: dict[str, Any] = {("uriTemplate" if self.is_template else "uri"): self.uri, "name": self.name}
        if self.title:
            out["title"] = self.title
        if self.description:
            out["description"] = self.description
        out["mimeType"] = self.mime_type or "application/json"
        return out

    def read(self, uri: str, raw: dict, request) -> list[dict]:
        """Run the function for ``uri`` and return MCP ``contents``. Raises coded errors."""
        from .rpc import coerce
        from .vdom import to_json_data

        if self.login_required and not getattr(request, "user", None):
            raise HTTPError(401, "Please log in first", code="J208")
        if self.admin_required and not getattr(getattr(request, "user", None), "is_admin", False):
            raise HTTPError(403, "Admins only", code="J209")
        try:
            hints = typing.get_type_hints(self.fn)
        except Exception:
            hints = {}
        kwargs = {}
        for name in self.variables:
            hint = hints.get(name, str)
            value = raw[name]
            if hint is bool:  # text from the URI; coerce() already reads digits as numbers
                value = {"true": True, "false": False}.get(value.lower(), value)
            kwargs[name] = coerce(value, hint, name)
        params = inspect.signature(self.fn).parameters
        if "request" in params and "request" not in kwargs:
            kwargs["request"] = request
        def finish(result):
            # On the call's thread, inside its deadline and strict mode: to_dict() and generators are tool code.
            if isinstance(result, (bytes, bytearray, str)):
                return result
            try:
                return to_json_data(result, f"{self.name}() result")
            except JongoError as exc:
                raise JongoError(f"resource {self.uri} returned something that isn't JSON: {exc}",
                                 code="J437") from None

        result = run_limited(self.app, self.name, lambda: self.fn(**kwargs),
                             self.timeout if self.timeout is not None else getattr(self.app, "tool_timeout", None),
                             finish=finish)
        limit = self.max_output if self.max_output is not None else getattr(self.app, "tool_max_output", None)
        if limit and isinstance(result, (bytes, bytearray, str)) and len(result) > limit:
            raise JongoError(f"resource {self.uri} is more than {limit} bytes", code="J456",
                             hint="read a narrower resource, or raise max_output= on @app.resource")
        too_large = JongoError(f"resource {self.uri} is more than {limit} bytes", code="J456",
                               hint="read a narrower resource, or raise max_output= on @app.resource")
        if isinstance(result, str):
            text = _out(result)
            if limit and _measure(text, limit) > limit:
                raise too_large
            return [{"uri": uri, "mimeType": self.mime_type or "text/plain", "text": text}]
        if isinstance(result, (bytes, bytearray)):
            # A registered secret is found in base64 at any alignment: the encoded run is masked whole.
            return [{"uri": uri, "mimeType": self.mime_type or "application/octet-stream",
                     "blob": _out(base64.b64encode(bytes(result)).decode("ascii"))}]
        data = _out(result)
        if limit and _measure(data, limit) > limit:
            raise too_large
        return [{"uri": uri, "mimeType": self.mime_type or "application/json",
                 "text": json.dumps(data, ensure_ascii=False, indent=2)}]


def _template_overlap(a: str, b: str) -> bool:
    """Whether two URI templates can match one URI (a variable is one or more non-/ characters)."""
    def tokens(template):
        out, last = [], 0
        for match in _VARIABLE.finditer(template):
            out.extend(template[last:match.start()])
            out += [ANY, STAR]
            last = match.end()
        out.extend(template[last:])
        return out

    ANY, STAR = object(), object()  # noqa: N806 - sentinels: one non-/ character; zero or more of them
    p, q = tokens(a), tokens(b)
    alphabet = {t for t in p + q if isinstance(t, str)} | {"/", "\x00"}

    def closure(tokens_, states):
        out, todo = set(states), list(states)
        while todo:
            i = todo.pop()
            if i < len(tokens_) and tokens_[i] is STAR and i + 1 not in out:
                out.add(i + 1)
                todo.append(i + 1)
        return frozenset(out)

    def step(tokens_, states, char):
        nxt = set()
        for i in states:
            if i >= len(tokens_):
                continue
            t = tokens_[i]
            if t is ANY and char != "/":
                nxt.add(i + 1)
            elif t is STAR and char != "/":
                nxt.add(i)
            elif isinstance(t, str) and t == char:
                nxt.add(i + 1)
        return closure(tokens_, nxt)

    start = (closure(p, {0}), closure(q, {0}))
    seen, todo = {start}, [start]
    while todo:
        sp, sq = todo.pop()
        if len(p) in sp and len(q) in sq:
            return True
        for char in alphabet:
            pair = (step(p, sp, char), step(q, sq, char))
            if pair[0] and pair[1] and pair not in seen:
                seen.add(pair)
                todo.append(pair)
    return False


def define_resource(app, fn, uri, *, name=None, title=None, description=None, mime_type=None, scopes=(),
                    login_required=False, admin_required=False, list=None, timeout=None,  # noqa: A002
                    max_output=None, untrusted=True):
    """What ``@app.resource`` does; see :meth:`jongo.Jongo.resource`."""
    def bad(message, hint=None):
        return _invalid(fn, message, hint, code="J428")

    if not callable(fn) or not hasattr(fn, "__code__"):
        raise JongoError("@app.resource decorates a function", code="J428")
    if not isinstance(uri, str) or not uri:
        raise bad("@app.resource needs a URI, e.g. @app.resource(\"notes://recent\")")
    scheme = _SCHEME.match(uri)
    if scheme is None:
        raise bad(f"resource URI {uri!r} has no scheme", "name app data with a scheme of its own: notes://recent")
    if scheme.group(1).lower() in _RESERVED_SCHEMES:
        raise bad(f"resource URI {uri!r} uses the scheme {scheme.group(1)}:, which is reserved",
                  "a resource names app data, not a path or URL to fetch: use a scheme such as notes://")
    variables = []
    for match in _VARIABLE.finditer(uri):
        var = match.group(1)
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var):
            raise bad(f"resource URI {uri!r}: {{{var}}} isn't supported; only simple {{name}} variables are",
                      "RFC 6570 level 1 only: {note_id}, not {+path} or {?query}")
        if var in variables:
            raise bad(f"resource URI {uri!r} uses {{{var}}} twice")
        variables.append(var)
    if _VARIABLE.sub("", uri).count("{") or _VARIABLE.sub("", uri).count("}"):
        raise bad(f"resource URI {uri!r} has a stray brace")
    params = [p for p in inspect.signature(fn).parameters.values() if p.name != "request"]
    names = [p.name for p in params]
    if any(p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD) for p in params):
        raise bad(f"{fn.__name__}(): a resource function takes the URI's variables by name, not *args/**kwargs")
    if sorted(names) != sorted(variables):
        raise bad(f"{fn.__name__}() takes {names or 'no parameters'} but {uri!r} has the variables "
                  f"{variables or 'none'}", "each {variable} is a parameter, and each parameter a {variable}")
    if list is not None and not variables:
        raise bad(f"list= is for a template (a URI with {{variables}}); {uri!r} is a fixed resource")
    if list is not None and not callable(list):
        raise bad("list= takes a function returning the concrete resources")
    name = fn.__name__ if name is None else name
    if not isinstance(name, str) or not name:
        raise bad("name= must be a non-empty str")
    if isinstance(scopes, str):
        scopes = [scopes]
    if mime_type is not None and not isinstance(mime_type, str):
        raise bad("mime_type= must be a str such as \"application/json\"")
    if uri in app.resources and app.resources[uri].fn is not fn:
        raise bad(f"two resources have the URI {uri!r}")
    if variables:
        for other in app.resources.values():
            if other.is_template and other.fn is not fn and _template_overlap(uri, other.uri):
                raise bad(f"the templates {uri!r} and {other.uri!r} can match the same URI",
                          "make the fixed text differ, e.g. notes://note/{id} and notes://tag/{name}")
    timeout, max_output = _limits(fn, uri, timeout, max_output, "J428")
    if untrusted not in (True, False):
        raise bad("untrusted= is True or False on a resource")
    resource = Resource(app, fn, uri, name=_clean(name), title=_text_option(fn, title, "title=", "J428"),
                        description=_description_for(fn, description, "J428"), mime_type=mime_type, scopes=scopes,
                        login_required=login_required, admin_required=admin_required, lister=list,
                        variables=variables, timeout=timeout, max_output=max_output, untrusted=untrusted)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    from .rpc import _uncheckable

    for var in variables:
        problem = _uncheckable(hints.get(var, str), deferred_ok=True)
        if problem:
            raise bad(f"{fn.__name__}(): can't check the variable {var} of type {problem}",
                      "annotate it with str, int, float, bool, a Literal, an Enum or another type Jongo checks")
    app.resources[uri] = resource
    return fn


def _description_for(fn, given, code: str) -> str:
    text = _text_option(fn, given, "description=", code)
    if text is None:
        doc = inspect.getdoc(fn)
        text = _clean(doc).strip() if isinstance(doc, str) else ""
    return text


# --------------------------------------------------------------------------------- prompts --


class Prompt:
    """One ``@app.prompt``: a named message template with string arguments."""

    def __init__(self, app, fn, *, name: str, title, description: str, scopes, arguments: list[dict]):
        self.app = app
        self.fn = fn
        self.name = name
        self.title = title
        self.description = description
        self.scopes = tuple(scopes)
        self.arguments = arguments

    def listing(self) -> dict:
        out: dict[str, Any] = {"name": self.name}
        if self.title:
            out["title"] = self.title
        if self.description:
            out["description"] = self.description
        out["arguments"] = [dict(a) for a in self.arguments]
        return out

    def get(self, arguments: dict) -> dict:
        """Render the prompt: ``{"description", "messages": [...]}``. Raises J422 for bad arguments."""
        if not isinstance(arguments, dict):
            raise JongoError(f"the arguments of prompt {self.name!r} must be an object", code="J422")
        known = {a["name"] for a in self.arguments}
        unknown = sorted(set(arguments) - known)
        if unknown:
            raise JongoError(f"prompt {self.name!r} has no argument(s) {', '.join(map(repr, unknown))}", code="J422")
        missing = [a["name"] for a in self.arguments if a["required"] and a["name"] not in arguments]
        if missing:
            raise JongoError(f"prompt {self.name!r} needs the argument(s) {', '.join(missing)}", code="J422")
        if not all(isinstance(v, str) for v in arguments.values()):
            raise JongoError(f"prompt arguments are text; {self.name!r} was sent another type", code="J422")

        def finish(result):
            if isinstance(result, str):
                return [{"role": "user", "content": result}]
            if isinstance(result, (list, tuple)) or inspect.isgenerator(result):
                return list(result)   # a generator is consumed on the call's thread
            raise JongoError(f"prompt {self.name!r} must return a str or a list of messages", code="J428")

        # D3: a prompt runs like a tool call: its own thread, the app's slots, deadline and strict mode.
        messages = run_limited(self.app, self.name, lambda: self.fn(**arguments),
                               getattr(self.app, "tool_timeout", None), finish=finish)
        out = []
        for message in messages:
            if not (isinstance(message, dict) and message.get("role") in ("user", "assistant")
                    and isinstance(message.get("content"), str)):
                raise JongoError(f"prompt {self.name!r} returned a message that isn't "
                                 "{\"role\": \"user\" | \"assistant\", \"content\": str}", code="J428")
            out.append({"role": message["role"], "content": {"type": "text", "text": _out(message["content"])}})
        result_out: dict[str, Any] = {"messages": out}
        if self.description:
            result_out["description"] = self.description
        return result_out


def define_prompt(app, fn, *, name=None, title=None, description=None, scopes=()):
    """What ``@app.prompt`` does; see :meth:`jongo.Jongo.prompt`."""
    def bad(message, hint=None):
        return _invalid(fn, message, hint, code="J428")

    if not callable(fn) or not hasattr(fn, "__code__"):
        raise JongoError("@app.prompt decorates a function", code="J428")
    name = fn.__name__ if name is None else name
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise bad(f"prompt name {name!r} isn't valid: lowercase letters, digits and _, starting with a letter")
    if name in app.prompts and app.prompts[name].fn is not fn:
        raise bad(f"two prompts are called {name!r}")
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    arguments = []
    for param in inspect.signature(fn).parameters.values():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD, param.POSITIONAL_ONLY):
            raise bad(f"{fn.__name__}(): a prompt's arguments are named strings, not *args, **kwargs or "
                      "positional-only parameters")
        hint = hints.get(param.name, str)
        if hint is not str:
            raise bad(f"{fn.__name__}(): prompt argument {param.name} must be a str (MCP prompt arguments are text)")
        if param.default is not param.empty and not isinstance(param.default, str):
            raise bad(f"{fn.__name__}(): the default of {param.name} must be a str")
        arguments.append({"name": param.name, "required": param.default is param.empty})
    if isinstance(scopes, str):
        scopes = [scopes]
    prompt = Prompt(app, fn, name=name, title=_text_option(fn, title, "title=", "J428"),
                    description=_description_for(fn, description, "J428"), scopes=scopes, arguments=arguments)
    app.prompts[name] = prompt
    return fn


@contextlib.contextmanager
def worker_scope():
    """Around a call on a worker thread: close the thread's database connection when it ends."""
    try:
        yield
    finally:
        from .db import connection

        connection.close_thread_connection()


# ------------------------------------------------------------------------------ jongo check --

_DESTRUCTIVE_WORDS = ("delete", "remove", "drop", "destroy", "purge", "wipe", "reset", "revoke")
#: Longer descriptions are a ``jongo check`` warning: agents read every one on every list.
MAX_DESCRIPTION = 2000


def _place(fn, root) -> tuple[str | None, int | None]:
    from .introspect import _where

    return _where(fn, root)


def _return_problem(function) -> str | None:
    """Why a return annotation can't be sent as JSON (J437), or None."""
    import collections.abc

    from .http import Response

    try:
        hint = typing.get_type_hints(function.fn).get("return")
    except Exception:
        return None
    if hint is None:
        return None
    origin = typing.get_origin(hint) or hint
    if isinstance(origin, type) and issubclass(origin, Response):
        return "a Response"
    if origin in (collections.abc.Generator, collections.abc.Iterator, collections.abc.AsyncGenerator,
                  collections.abc.AsyncIterator, collections.abc.Callable):
        return f"a {getattr(origin, '__name__', origin)}"
    from .schema import _specific

    if isinstance(hint, type) and not _specific(hint) and hint not in (dict, list, tuple, set, frozenset, object) \
            and not hasattr(hint, "to_dict") and not issubclass(hint, (str, int, float, bool)):
        return f"{hint.__name__}, a class JSON can't carry"
    return None


def _example_problem(function, example: dict) -> str | None:
    """Why an ``examples=`` entry wouldn't pass the argument checks, or None."""
    from .rpc import _is_model, coerce

    names = dict(function.client_params())
    unknown = [k for k in example if k not in names]
    if unknown and not any(p.kind is p.VAR_KEYWORD for p in names.values()):
        return f"unknown argument(s) {', '.join(map(repr, unknown))}"
    missing = [n for n, p in names.items() if p.default is p.empty and p.kind not in (p.VAR_POSITIONAL,
                                                                                         p.VAR_KEYWORD)
               and n not in example]
    if missing:
        return f"missing {', '.join(map(repr, missing))}"
    try:
        hints = function.hints
        for name, value in example.items():
            hint = hints.get(name, typing.Any)
            coerce(value, int if _is_model(hint) else hint, name)
    except Exception as exc:
        errors = getattr(exc, "errors", None)
        return "; ".join(f"{k}: {v}" for k, v in errors.items()) if isinstance(errors, dict) else str(
            getattr(exc, "message", exc))
    return None


def surface_report(app) -> tuple[list[dict], list[dict]]:
    """``(problems, warnings)`` for the app's tools, resources, prompts and MCP setup (``jongo check``)."""
    from .agentcli import GLOBAL_NAMES

    problems: list[dict] = []
    warnings: list[dict] = []
    root = app.root

    def add(target, kind, name, message, *, code=None, hint=None, fn=None):
        file, line = _place(fn, root) if fn is not None else (None, None)
        entry = {"kind": kind, "name": name, "message": message, "file": file, "line": line}
        if code:
            entry["code"] = code
        if hint:
            entry["hint"] = hint
        target.append(entry)

    for name, tool in sorted(app.tools.items()):
        fn = tool.fn
        if not tool.stated:
            add(problems, "tool", name, f"{name} doesn't say whether it is destructive, so it is treated as "
                                        "destructive everywhere (agents are warned, the CLI needs --yes)",
                code="J426", hint="say read_only=True, destructive=False or destructive=True", fn=fn)
        if not tool.description:
            add(problems, "tool", name, f"{name} has no description (no docstring, no description=)", code="J427",
                hint="agents choose tools by their descriptions: add a docstring", fn=fn)
        try:
            tool.function.hints
        except JongoError as exc:
            add(problems, "tool", name, str(exc), code="J405", hint=exc.hint, fn=fn)
        returned = _return_problem(tool.function)
        if returned:
            add(problems, "tool", name, f"{name}() is annotated to return {returned}, which can't be sent as JSON",
                code="J437", hint=hint_for("J437"), fn=fn)
        for i, example in enumerate(tool.examples):
            problem = _example_problem(tool.function, example)
            if problem:
                add(problems, "tool", name, f"examples[{i}] of {name} doesn't validate: {problem}", code="J423",
                    hint="fix the example so it is a call that would pass the argument checks", fn=fn)
        if tool.output is True and tool.value_schema() is None and not returned:
            add(warnings, "tool", name, f"{name} has no specific return annotation, so it has no outputSchema",
                hint="annotate the return type (a TypedDict, a dataclass, list[...], a model, a scalar)", fn=fn)
        lowered = name.lower()
        if lowered.startswith(_DESTRUCTIVE_WORDS) and (tool.read_only or tool.destructive is False):
            add(warnings, "tool", name, f"{name} sounds destructive but is declared "
                                        f"{'read_only' if tool.read_only else 'destructive=False'}",
                hint="check the annotation: clients use it to decide whether to ask before calling", fn=fn)
        if len(tool.description) > MAX_DESCRIPTION:
            add(warnings, "tool", name, f"{name}'s description is {len(tool.description)} characters (over "
                                        f"{MAX_DESCRIPTION}); every agent reads it on every list", fn=fn)
        params = tool.input_schema().get("properties") or {}
        if len(params) > 5:
            bare = [p for p, s in params.items() if not s.get("description")]
            if bare:
                add(warnings, "tool", name, f"{name} has {len(params)} arguments and these have no description: "
                                            f"{', '.join(bare)}", hint="use a forms.Schema with help= text, or "
                                                                       "fewer arguments", fn=fn)
        if name in RESERVED_COMMANDS and "cli" in tool.surfaces:
            add(warnings, "tool", name, f"{name} is also a built-in command of the CLI, so there it is reachable "
                                        f"only as `call {name}`", hint="rename it with name=... if that matters", fn=fn)
        clashes = [p for p in params if p in GLOBAL_NAMES]
        if clashes and "cli" in tool.surfaces:
            add(warnings, "tool", name, f"{name}'s argument(s) {', '.join(clashes)} share a name with a CLI flag, so "
                                        f"their flags are {', '.join('--arg-' + c.replace('_', '-') for c in clashes)}",
                fn=fn)
    for uri, resource in sorted(app.resources.items()):
        if not resource.description:
            add(problems, "resource", uri, f"resource {uri} has no description", code="J427",
                hint="add a docstring to its function", fn=resource.fn)
    for name, prompt in sorted(app.prompts.items()):
        if not prompt.description:
            add(problems, "prompt", name, f"prompt {name} has no description", code="J427",
                hint="add a docstring to its function", fn=prompt.fn)
    server = getattr(app, "mcp_server", None)
    if server is not None and server.tokens:
        held: set = set()
        for _env, scopes, _user in server.tokens:
            held |= set(scopes)
        lacking = sorted({s for t in app.tools.values() for s in t.scopes if s not in held})
        if lacking:
            add(warnings, "mcp", server.path or "/_jongo/mcp",
                f"no token in app.mcp(tokens=...) holds the scope(s) {', '.join(lacking)} (only JONGO_MCP_TOKEN can "
                "use those tools)", hint="give a token the scope, or drop it from the tools")
    return problems, warnings
