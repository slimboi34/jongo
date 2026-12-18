"""Exception types shared across Jongo, and the catalogue of stable error codes.

Every error Jongo raises or reports carries a **stable code** — ``J101``, ``J302`` — that
names the problem independently of its wording, a one-line **hint** that says what to do,
and ``to_dict()`` for tools. ``jongo explain J302`` prints the full entry from
:data:`CATALOGUE`; ``jongo explain --list`` lists them all.

Code ranges:

* ``J0xx`` — general (an exception in the app's own code)
* ``J1xx`` — components and the compiler
* ``J2xx`` — routing and HTTP
* ``J3xx`` — the database, models and migrations
* ``J4xx`` — server functions and channels
* ``J5xx`` — configuration, the CLI and deployment

Codes are never reused or renumbered; a retired code stays in the catalogue.
"""
from __future__ import annotations

import re
import traceback as _traceback
from pathlib import Path

_CODE = re.compile(r"^J\d{3}$")


class Diagnostic:
    """Mixin: a ``code``, a ``hint`` and ``to_dict()`` on an exception.

    Used by Jongo's own exceptions (and the ORM's, which keep their historical bases).
    ``code`` and ``hint`` are class-level defaults that an instance may override.
    """

    code: str | None = None
    hint: str | None = None

    def to_dict(self) -> dict:
        return error_dict(self)


class JongoError(Diagnostic, Exception):
    """Base class for framework errors.

    Accepts optional ``code=``, ``hint=``, ``file=`` and ``line=`` keywords, so a raise
    site can say which catalogue entry it is and where the problem is.
    """

    def __init__(self, *args, code: str | None = None, hint: str | None = None,
                 file: str | None = None, line: int | None = None):
        super().__init__(*args)
        if code is not None:
            self.code = code
        if hint is not None:
            self.hint = hint
        if file is not None:
            self.file = file
        if line is not None:
            self.line = line


class CompileError(JongoError):
    """Python code that can't be turned into browser JavaScript."""

    code = "J100"

    def __init__(self, message, *, filename=None, lineno=None, source_line=None, hint=None, code=None):
        super().__init__(message, code=code, hint=hint)
        self.message = message
        self.filename = filename
        self.lineno = lineno
        self.source_line = source_line
        if hint is None:
            hint = CATALOGUE.get(self.code, {}).get("fix")
        self.hint = hint

    @property
    def file(self):
        return self.filename

    @property
    def line(self):
        return self.lineno

    def __str__(self):
        parts = [f"[{self.code}] {self.message}" if self.code else self.message]
        if self.filename:
            where = f"{self.filename}:{self.lineno}" if self.lineno else self.filename
            parts.append(f"  at {where}")
        if self.source_line:
            parts.append(f"    {self.source_line.strip()}")
        if self.hint:
            parts.append(f"  hint: {self.hint}")
        return "\n".join(parts)


class HTTPError(JongoError):
    """Raise from a page, route or server function to send an error response."""

    code = "J200"

    def __init__(self, status: int = 500, message: str | None = None, *, code: str | None = None,
                 hint: str | None = None):
        from http import HTTPStatus

        self.status = status
        try:
            default = HTTPStatus(status).phrase
        except ValueError:
            default = "Error"
        self.message = message or default
        super().__init__(f"{status} {self.message}", code=code, hint=hint)


class ServerError(JongoError):
    """Raised in browser code when a @server function call fails.

    Has ``.type`` (the server exception's class name), ``.status``, ``.errors``
    (field errors from a ValidationError, if any), and ``.code``/``.hint`` from the
    error catalogue.
    """


class NotFound(HTTPError):
    code = "J205"

    def __init__(self, message: str | None = None, *, code: str | None = None, hint: str | None = None):
        super().__init__(404, message, code=code, hint=hint)


class Forbidden(HTTPError):
    code = "J210"

    def __init__(self, message: str | None = None, *, code: str | None = None, hint: str | None = None):
        super().__init__(403, message, code=code, hint=hint)


class RouteError(JongoError, ValueError):
    """A route that can't be registered (bad converter, bad path). Still a ``ValueError``."""


class URLBuildError(JongoError, KeyError):
    """``url_for`` can't build a URL. Still a ``KeyError``, for code that catches that."""

    def __str__(self):
        return str(self.args[0]) if self.args else ""


# ------------------------------------------------------------------------------ catalogue --

CATEGORIES = {
    "J0": "General",
    "J1": "Components and the compiler",
    "J2": "Routing and HTTP",
    "J3": "Database, models and migrations",
    "J4": "Server functions and channels",
    "J5": "Configuration, CLI and deployment",
}


def _e(title, explanation, fix, example=None):
    return {"title": title, "explanation": explanation, "fix": fix, "example": example}


#: code -> {title, explanation, fix, example}. ``fix`` doubles as the one-line hint.
CATALOGUE: dict[str, dict] = {
    # -- J0xx general ----------------------------------------------------------------------
    "J000": _e(
        "Unhandled exception in the app's code",
        "Code the app wrote raised an exception Jongo has no specific entry for. The traceback "
        "points at the line; the dev error page highlights the frames in your files.",
        "Read the innermost frame in your own file (it is highlighted) and fix the code there.",
    ),
    # -- J1xx components and the compiler --------------------------------------------------
    "J100": _e(
        "Code can't be compiled for the browser",
        "A @component (or a function it calls) uses Python the compiler can't turn into "
        "JavaScript. Components run twice: on the server for the first paint and in the browser.",
        "Move the unsupported code into the page function or a @server function and pass the result in as props.",
    ),
    "J101": _e(
        "Statement not supported in browser code",
        "`import`, `class`, `with`, `global`, `match` and decorators on nested functions have no "
        "browser equivalent inside a component.",
        "Import at the top of the module (the compiler resolves imported names); use dicts instead of "
        "classes; keep changing values in state().",
        "@component\ndef Clock():\n    import time          # J101\n    ...",
    ),
    "J102": _e(
        "Server-only object used in browser code",
        "A component refers to something that only exists on the server: a database model, a module "
        "that isn't available in the browser, a class, or a function from a library.",
        "Load rows in the page (or a @server function) and pass them as props; call server-only code "
        "through a @server function.",
        "@component\ndef Todos():\n    rows = Todo.all()    # J102: Todo is a database model\n",
    ),
    "J103": _e(
        "Undefined name in browser code",
        "A component uses a name that isn't defined where the compiler looks (the function, its "
        "closure, the module), or a builtin that doesn't exist in the browser.",
        "Define or import the name at module level, or check the spelling.",
    ),
    "J104": _e(
        "Expression or syntax not supported in browser code",
        "An operator, literal, assignment target or expression form has no browser translation "
        "(e.g. slice assignment, super(), async comprehensions, bytes literals).",
        "Rewrite it with a supported form (plain assignment, a loop, a helper function), or move it to the server.",
    ),
    "J105": _e(
        "Component source can't be read",
        "The compiler needs a component's source code: it must be a `def` in a .py file, not a "
        "lambda, an exec() string or an interactive session.",
        "Define the component with `def` in a module file.",
    ),
    "J106": _e(
        "Component can't be async",
        "A component renders synchronously on the server; an `async def` component has nothing to await there.",
        "Load the data in the page function or a @server function; async event handlers inside the component are fine.",
    ),
    "J107": _e(
        "Hook called outside a component render",
        "state(), effect(), ref() and live() belong to the component that is rendering. Called from a "
        "page function, a route or at import time there is no component to attach them to.",
        "Call hooks at the top level of a @component function.",
        "@app.page('/')\ndef home():\n    count = state(0)     # J107\n",
    ),
    "J108": _e(
        "Browser-only API called on the server",
        "navigate(), refresh(), form_values() and js.* exist only in the browser; calling them while the "
        "server renders has no meaning.",
        "Call it from an event handler or inside effect().",
    ),
    "J110": _e(
        "Component returned a list",
        "A component must return exactly one element (it becomes one node in the tree).",
        "Wrap the elements in div(...) or fragment(...).",
    ),
    "J111": _e(
        "Value can't be sent to the browser",
        "Props and data are sent to the browser as JSON. Functions, arbitrary objects and dicts whose "
        "keys collide as strings can't be.",
        "Convert it to dict/list/str/int/float/bool (Model rows: .to_dict()).",
    ),
    "J112": _e(
        "Invalid UI element",
        "The tree contains something that isn't UI: an object that isn't an element, an invalid tag "
        "name, or an event handler/ref outside any component.",
        "Return elements (div(...), components) from pages and components; put event handlers inside a @component.",
    ),
    "J113": _e(
        "Unknown component",
        "The tree references a component id that isn't registered — usually a stale page after the "
        "code changed, or a component defined conditionally.",
        "Reload the page; define components at module level so they register at import.",
    ),
    "J114": _e(
        "Event handler passed under the wrong name",
        "Event handlers are passed as on_<event>= (on_click, on_input, on_submit). A function passed as "
        "onclick= or onClick= is an HTML attribute name, which Jongo drops (inline handlers are never "
        "emitted), so the handler would silently never run.",
        "Rename the keyword to on_<event>: onClick= becomes on_click=, onInput= becomes on_input=.",
        "button('Save', onClick=save)   # J114: use on_click=save",
    ),
    "J115": _e(
        "Form schema can't be built",
        "A forms.Schema (or one of its rules) is contradictory or not portable: a pattern that uses syntax "
        "only Python or only JavaScript understands (named groups, inline flags like (?i), \\A/\\Z, possessive "
        "quantifiers, \\D inside [...], {,n}, an unescaped { or } that is not a repeat count, \\a, \\U, "
        "octal escapes such as \\01), bounds the wrong way round, a default that fails the field's own "
        "rules, or a same_as that names a missing field. It is raised when the schema is defined, because "
        "the same rules must run on the server and, compiled, in the browser.",
        "Fix the rule named in the message; write patterns with plain groups and character classes ([A-Za-z] instead of (?i)).",
        "forms.Text(pattern=r\"(?i)[a-z]+\")      # J115: inline flags aren't shared\n"
        "forms.Text(pattern=r\"[A-Za-z]+\")       # the portable spelling",
    ),
    # -- J2xx routing and HTTP --------------------------------------------------------------
    "J200": _e(
        "HTTP error raised by the app",
        "A page, route or server function raised HTTPError(status, message) on purpose.",
        "Nothing to fix in Jongo: this is the response the app chose. Check the condition that raised it.",
    ),
    "J201": _e(
        "Unknown route converter",
        "A route path uses `<name:param>` with a converter Jongo doesn't have. Converters: str, int, "
        "float, slug, path, uuid.",
        "Use one of str, int, float, slug, path, uuid — or annotate the parameter (id: int) and write <id>.",
        "@app.page('/posts/<integer:id>')   # J201: use <int:id>",
    ),
    "J202": _e(
        "Invalid route path",
        "Route paths must start with '/'.",
        "Write the path as '/things', not 'things'.",
    ),
    "J203": _e(
        "No route with that name",
        "url_for(name) was asked for a route that doesn't exist. A route's name defaults to its "
        "function's name.",
        "Check `jongo routes` for the names, or pass name= when registering the route.",
    ),
    "J204": _e(
        "Missing URL parameter",
        "url_for() was called without a value for one of the route's <parameters>.",
        "Pass every parameter in the route path as a keyword: url_for('post', id=3).",
    ),
    "J205": _e(
        "Not found",
        "No page or route matches the path, or the app raised NotFound.",
        "Check the URL against `jongo routes`; a typed segment (<int:id>) only matches values of that type.",
    ),
    "J206": _e(
        "Method not allowed",
        "A route matches the path but not the HTTP method (e.g. POST to a page).",
        "Register the method (methods=('GET', 'POST')) or send the request with an allowed method (see the Allow header).",
    ),
    "J207": _e(
        "CSRF check failed",
        "Unsafe requests (POST, PUT, PATCH, DELETE) must carry the CSRF token: browser server calls do "
        "this automatically; classic HTML forms need the hidden csrf_token input.",
        "Add input(type='hidden', name='csrf_token', value=request.csrf_token) to the form, or pass csrf=False "
        "for a webhook that authenticates another way.",
    ),
    "J208": _e(
        "Login required",
        "The page, route or server function was declared login_required=True and there is no signed-in user.",
        "Sign in first (client.login(user) in tests), or remove login_required if the endpoint is public.",
    ),
    "J209": _e(
        "Admins only",
        "The endpoint was declared admin_required=True and the signed-in user isn't an admin.",
        "Sign in as a user with is_admin=True (`jongo createadmin` makes one).",
    ),
    "J210": _e(
        "Forbidden",
        "The app (or a guard) raised Forbidden for this request.",
        "Check the permission condition that raised it; this is usually the app working as intended.",
    ),
    "J211": _e(
        "Query parameter has the wrong type",
        "A page or route parameter that isn't in the path is read from the query string and checked "
        "against its annotation (page: int); the value in the URL didn't match.",
        "Fix the link or form that builds the URL, or give the parameter a type that accepts the value "
        "(str, Optional[int]) and handle it in the function.",
        "@app.page('/list')\ndef listing(page: int = 1): ...\n# GET /list?page=abc  -> J211",
    ),
    "J212": _e(
        "Malformed request body",
        "The request body couldn't be read: it isn't valid JSON, the "
        "Content-Length header is invalid, it is larger than the app's limit (Request.max_body_size), or "
        "a form has more fields or multipart parts than Request.max_form_fields / Request.max_form_parts "
        "allow (1000 each). Oversized bodies and forms are refused with a 413 before they are parsed; a "
        "multipart part whose headers are over 16 KB, 64 lines or 64 parameters is a 400.",
        "Send a valid JSON body with Content-Type: application/json and a correct Content-Length; for "
        "larger uploads raise jongo.Request.max_body_size (16 MB by default), for bigger forms "
        "Request.max_form_fields / max_form_parts.",
    ),
    "J213": _e(
        "Too many requests (rate limit)",
        "The caller is over a rate limit: one set with rate_limit= on a @server function, page or route, a "
        "ratelimit.check() call, or the built-in throttle on wrong passwords in authenticate(). The response "
        "is a 429 with a Retry-After header; the handler did not run. Counters are per process and are cleared "
        "by a restart.",
        "Wait for the Retry-After seconds. If the limit is too tight, raise it where it is set "
        "(rate_limit=\"30/minute\", or jongo.auth.LOGIN_ATTEMPTS / LOGIN_WINDOW for sign-in).",
        "@server(rate_limit=\"5/minute\")\ndef send_invite(request, email: str) -> dict: ...",
    ),
    "J214": _e(
        "Host not allowed",
        "The request's Host header names a host the app doesn't answer to. Under `jongo dev` the app answers "
        "localhost, *.localhost and IP addresses only, so a web page can't reach the dev server by DNS rebinding "
        "(its own domain, pointed at 127.0.0.1); in production the check applies when Jongo(allowed_hosts=...) is set.",
        "Open the app as localhost or 127.0.0.1, or list the host: Jongo(__name__, allowed_hosts=[\"myapp.test\"]) "
        "(a leading dot, \".example.com\", also allows subdomains).",
    ),
    # -- J3xx database ------------------------------------------------------------------------
    "J300": _e(
        "Database error",
        "The database driver reported an error Jongo has no specific entry for.",
        "Read the driver's message; run `jongo doctor` to check the connection and schema.",
    ),
    "J301": _e(
        "Database unreachable",
        "Jongo can't open or connect to the configured database: the SQLite file's directory doesn't "
        "exist or isn't writable, or the PostgreSQL server refused the connection.",
        "Check Jongo(database=...) / JONGO_DATABASE: the directory must exist and be writable, or the server must be running.",
    ),
    "J302": _e(
        "Schema out of date (pending migrations)",
        "The models don't match the database: a table or column the code uses doesn't exist yet.",
        "Run `jongo migrate` (`jongo migrate --plan` shows the changes first); `jongo dev` and `jongo run --migrate` apply them on start.",
        "class Todo(db.Model):\n    title = db.Text()\n    due = db.DateTime(null=True)   # new field -> J302 until migrated",
    ),
    "J303": _e(
        "Migration failed or blocked",
        "A schema change couldn't be applied: a destructive change without --allow-destructive (dropping a "
        "column, or a SQLite type change some rows can't be converted to), two models sharing a table, "
        "a required foreign key added to a table with rows, or the database rejected the statement.",
        "Read the message: make the new field null=True or give it a default, rename the table, or run "
        "`jongo migrate --plan` to see what would change.",
    ),
    "J304": _e(
        "Validation failed",
        "A model's field validation, a forms.Schema (a @server parameter annotated with one, or "
        "schema.clean()), or the app's own db.ValidationError rejected the data. `.errors` "
        "maps field names to messages; server calls return them to the browser with status 400.",
        "Show err.errors to the user, or fix the data being saved.",
    ),
    "J305": _e(
        "Integrity constraint violated",
        "The database rejected a write: a unique value already exists, a required column is NULL, or a "
        "foreign key points at a missing row.",
        "Check for an existing row before creating (.exists()), or catch the error and report it to the user.",
    ),
    "J306": _e(
        "PostgreSQL driver missing",
        "The database URL is postgres:// but the psycopg driver isn't installed.",
        "pip install \"jongo[postgres]\"",
    ),
    "J307": _e(
        "Row does not exist",
        "Model.get(...) matched no rows.",
        "Use .filter(...).first() when the row may be missing, or catch Model.DoesNotExist (raise NotFound for a 404).",
    ),
    "J308": _e(
        "More than one row matched",
        "Model.get(...) matched several rows; get() expects exactly one.",
        "Filter on a unique field (id), or use .filter(...).first().",
    ),
    "J309": _e(
        "Invalid database URL",
        "The database setting is empty or uses a scheme Jongo doesn't support.",
        "Use a SQLite path ('app.sqlite3', 'sqlite:///path', ':memory:') or a postgres:// URL.",
    ),
    "J310": _e(
        "Unknown model or field",
        "A query or relation names a model or field that doesn't exist (a typo, or a model defined after "
        "the ForeignKey that points at it).",
        "Check the spelling against `jongo context`; define (import) the referenced model first.",
    ),
    # -- J4xx server functions and channels ---------------------------------------------------
    "J401": _e(
        "No such server function",
        "The browser called a server function id that isn't registered: the function isn't decorated "
        "with @server, was renamed, or the page is from an older build.",
        "Decorate the function with @server at module level, and reload the page after renaming it.",
    ),
    "J402": _e(
        "Malformed server function call",
        "The request body isn't the {\"args\": [...], \"kwargs\": {...}} object a server call sends.",
        "Call server functions from browser code with await fn(...), or from tests with client.rpc(fn, ...).",
    ),
    "J403": _e(
        "Server function argument has the wrong type",
        "Arguments from the browser are validated against the function's type hints before it runs, "
        "and this one didn't match (or was out of range / not one of the allowed values).",
        "Send the annotated type (convert in the browser: int(draft.value)), or change the annotation.",
        "@server\ndef add(n: int): ...\n# browser: await add('three')   -> J403",
    ),
    "J404": _e(
        "Server function arguments don't match its signature",
        "Too many, too few or unknown keyword arguments for the function's parameters.",
        "Call it with the parameters in its signature (`jongo context` lists every signature).",
    ),
    "J405": _e(
        "Server function type hint can't be resolved",
        "A parameter annotation names a type Jongo can't find, or one it doesn't know how to check. "
        "Without it the argument can't be validated, so the function refuses to run; an annotation Jongo "
        "can't check (Callable, a plain class, type[X]) is refused when the function is defined. The types "
        "it checks: str, int, float, bool, None, list/tuple/set/dict, Optional and unions, Literal, "
        "dataclasses, TypedDict, NewType, Annotated, models, forms.Schema, date/datetime/time, UUID, "
        "Decimal, bytes (base64) and Enum.",
        "Define the annotated type (e.g. the model) at module level where the function can see it, annotate "
        "with one of the checked types, or use Any to take any JSON and check it yourself.",
    ),
    "J406": _e(
        "Two server functions share an id",
        "Server functions are addressed as {module}.{qualname}; two built inside the same factory "
        "function get the same id, and the browser couldn't tell them apart.",
        "Move them to module level, or give each a distinct name.",
    ),
    "J407": _e(
        "Server function raised an exception",
        "The server function's own code raised. In production the browser only sees \"Server error\"; "
        "the traceback is in the server log (and in `jongo status`).",
        "Read the traceback in the log or `jongo status`; raise NotFound/Forbidden/ValidationError for errors the browser may read.",
    ),
    "J408": _e(
        "Server function returned an unsupported response",
        "A server function may return data or redirect(); other Response objects can't be sent back to a "
        "server call, and neither can a redirect to anything but a relative or http(s) URL (a javascript: "
        "or data: target is refused rather than handed to the browser).",
        "Return JSON-able data, or redirect(url) to a path on this site (check user-supplied targets with "
        "jongo.is_local_url) or an http(s) URL.",
    ),
    "J410": _e(
        "Channel subscription refused",
        "The page asked to subscribe to a channel that isn't declared with @app.channel, has an invalid "
        "name, or whose guard returned a falsy value. (A guard that returned nothing at all is J412.) "
        "It is also the 503 a stream gets when the process already holds jongo.live.MAX_SUBSCRIBERS "
        "open live() connections; that one carries Retry-After.",
        "Declare the channel with @app.channel('pattern') and check its guard.",
    ),
    "J411": _e(
        "Model argument names a row that doesn't exist",
        "A server function parameter annotated with a model class receives the row for the id the browser "
        "sent; there is no row with that id.",
        "Check the id the browser sends (the row may have been deleted); handle the 404 in the browser.",
    ),
    "J412": _e(
        "Channel guard gave no answer",
        "The function under @app.channel decides who may subscribe, and it returned None: it has no "
        "`return`, or one of its branches falls off the end. Before 0.6.0 that counted as permission; "
        "now only a truthy value allows a subscription, so a guard with a forgotten return fails closed. "
        "`jongo check` reports a guard that can never return a value before anyone subscribes.",
        "Return True to allow the subscription and False to refuse it, on every path through the guard.",
        "@app.channel(\"prices\")\ndef prices(request):\n    return True          # was: pass",
    ),
    "J420": _e(
        'MCP endpoint refused the request',
        'The MCP endpoint mounted with app.mcp() needs a bearer token: JONGO_MCP_TOKEN (every scope) or a token named in app.mcp(tokens=...) (its scopes), at least 16 characters. A request without one, or with one that matches nothing, is a 401 with WWW-Authenticate. Under `jongo dev` it also answers this machine without a token (reached as localhost or 127.0.0.1). A request with a browser Origin from another site is refused with a 403.',
        'Set JONGO_MCP_TOKEN (or a variable named in app.mcp(tokens=...)) on the server and give the same token to the MCP client as a bearer token; locally, use `jongo mcp serve` (stdio) or connect to 127.0.0.1 under `jongo dev`.',
    ),
    "J421": _e(
        'Unknown MCP tool, resource or prompt',
        "An MCP client (or `jongo mcp call`) named a tool, resource or prompt this server doesn't offer to it. Only what the app marks with @app.tool, @app.resource and @app.prompt is offered, and only to a caller holding its scopes; one outside the caller's scopes gets this same answer, so a token can't probe for what it may not use. The jongo_* tools need the scope jongo:dev; the developer server (`jongo mcp`) also offers every @server function.",
        'Call tools/list (or `jongo mcp list`) to see what this caller may use; mark the function with @app.tool, or give the token the scope.',
    ),
    "J422": _e(
        'Malformed MCP message',
        "The message isn't a JSON-RPC 2.0 request the MCP server understands: invalid JSON, a batch, params or arguments that aren't an object, a 2026-07-28 request without its _meta envelope, a prompt argument that is missing or isn't text, or a list cursor that is invalid or older than the list.",
        'Send one JSON-RPC object per request (or per line over stdio) with "jsonrpc": "2.0", a method and object params; list again from the start when a cursor is refused.',
    ),
    "J423": _e(
        'Tool definition invalid',
        "@app.tool was given something it can't use: a name that isn't lowercase letters, digits and _ (or starts with jongo_, or is taken by another tool), read_only=True together with destructive=True, a description or title that isn't text written in the source, login_required/admin_required/rate_limit given to both @app.tool and @server, or @server placed above @app.tool. `jongo check` also reports an examples= entry whose arguments don't validate.",
        'Fix the option named in the message; on a @server function give the guards once, on @server, and put @app.tool on top.',
        '@server\n@app.tool(read_only=True)     # J423: @app.tool goes on top\ndef list_notes(): ...',
    ),
    "J424": _e(
        'Token lacks the scope',
        "The tool, resource or prompt declares scopes=[...] and the MCP token (or the principal of an auth= function) doesn't hold all of them. Over MCP a tool outside the caller's scopes isn't listed, and calling it gets the same answer as an unknown tool, so a token can't probe for what it may not use.",
        'Give the token the scope in app.mcp(tokens={"VAR": {"scopes": [...]}}), or call with a token that holds it.',
    ),
    "J425": _e(
        "Tool result doesn't match its declared output",
        'A tool\'s return annotation (or output=) promises a shape, MCP clients rely on it (outputSchema), and the value the function returned doesn\'t fit: a missing key, a wrong type, an extra item. The result is checked before it is sent. In dev the error names the path; in production the caller sees "Server error" and the detail is logged.',
        "Return what the annotation says (e.g. note.to_dict() for a TypedDict of the note's fields), or fix the annotation.",
    ),
    "J426": _e(
        "Tool doesn't say whether it is destructive",
        "A tool that isn't read_only=True and doesn't state destructive= is treated as destructive everywhere (MCP's own default): clients warn before calling it and the CLI refuses it without --yes. That is safe, but probably not what was meant for a tool that only adds data.",
        'State it: @app.tool(read_only=True), destructive=False (adds or changes data reversibly) or destructive=True.',
    ),
    "J427": _e(
        'No description',
        'A tool, resource or prompt has no docstring and no description=. Agents choose tools by their descriptions, so one without a description is hard for a model to use correctly.',
        'Add a docstring (its first line is the summary), or description="...".',
    ),
    "J428": _e(
        'Resource or prompt definition invalid',
        "@app.resource or @app.prompt can't be used as written: a URI without a scheme or with a reserved one (jongo:, file:, http:, https:), a template variable other than a simple {name}, variables that don't match the function's parameters, two templates that can match the same URI, a prompt argument that isn't a str, or a prompt that returned something other than text or a list of messages.",
        "Fix the definition named in the message: one {name} per parameter, a scheme of the app's own (notes://), str prompt arguments.",
    ),
    "J429": _e(
        'Confirmation required',
        "The CLI command is destructive (or doesn't say it isn't) and was run without --yes where nobody can be asked: stdin or stdout isn't a terminal. Nothing ran. On a terminal the CLI asks the confirm= question instead.",
        'Run it with --dry-run first to see what it would do, then with --yes.',
    ),
    "J430": _e(
        "Agent or swarm declared or called wrongly",
        "An app.agent() or app.swarm() declaration, or the arguments of a run, can't work: a tool that isn't "
        "a @server function or an agent, a handoff to an agent that was never declared, a name used twice or "
        "not usable as a tool name, two tools with one name, a swarm shape that doesn't exist, user= and "
        "request= together. Tools are checked where the agent is declared; a handoff may name an agent "
        "declared further down, so those are checked at start-up, by `jongo check`, and before a run.",
        "Read the message: it names the agent and the argument, and suggests the nearest name when one is "
        "close. Tools must be decorated with @server; handoffs must be declared with app.agent().",
        "app.agent(\"support\", instructions=\"...\", tools=[find_order])   # find_order has no @server -> J430",
    ),
    "J431": _e(
        "Agent has no model",
        "An agent was run with no model: model= wasn't passed to app.agent() and JONGO_AGENT_MODEL isn't "
        "set, or the model string names a provider nobody registered. Jongo has no default model.",
        "Pass model=\"claude-opus-5-5\" (or openai/..., ollama/..., a registered provider's name/...), or set "
        "JONGO_AGENT_MODEL in the environment.",
    ),
    "J432": _e(
        "Model provider has no usable key",
        "The provider an agent uses needs an API key that isn't in the environment (ANTHROPIC_API_KEY, "
        "OPENAI_API_KEY), or its base URL isn't http(s), or the key would be sent over plain http to a host "
        "that isn't this machine. Keys are read from the environment only.",
        "Set the provider's key in the server's environment; use an https:// base URL for anything but localhost.",
    ),
    "J433": _e(
        "Model provider request failed",
        "A call to a model didn't produce a usable reply: the request timed out or couldn't connect, the "
        "provider answered with an error status (after the bounded retries on 429 and 5xx), the response "
        "was too large or not the expected JSON, the model declined to answer, or a custom provider raised. "
        "The run that made the call ends with status \"failed\" and this code in result.error.",
        "Read the message for the HTTP status and the provider's own words: 401/403 is the key, 404 the "
        "model id or base URL, 429 the rate limit (lower the swarm's concurrency).",
    ),
    "J434": _e(
        "Agent stopped at a limit",
        "A run ended before a final answer because it reached a bound: max_steps model calls, the token "
        "budget of the run or of the swarm above it, max_rounds of a refine loop, a reply cut off at "
        "max_output_tokens, or agents nested more than jongo.agents.MAX_DEPTH deep. The result keeps what "
        "was produced so far, with status \"step_limit\" or \"budget_exhausted\".",
        "Raise the limit that was reached if the work needs it; otherwise narrow the task or the tools.",
    ),
    "J435": _e(
        "Swarm run failed",
        "A swarm couldn't finish its job: a worker failed and on_error is \"fail\", no worker (or no voter) "
        "finished at all, the reduce or judge agent failed, a worker raised an exception, or the call has "
        "more items than jongo.agents.MAX_ITEMS. result.failures lists what each worker did.",
        "Look at result.failures for the worker's own error; pass on_error=\"skip\" to carry on without "
        "the workers that fail.",
    ),
    "J436": _e(
        "Model reply can't be used",
        "The model answered with something the run can't act on: a call to a tool the agent doesn't have, "
        "tool arguments that aren't a JSON object, a final answer that doesn't match the agent's output= "
        "type, or a plan that isn't a JSON list. In a run this goes back to the model as a tool error so it "
        "can correct itself; the run only ends on it when max_steps runs out.",
        "Nothing to fix in the app if the run recovered. If it keeps happening, say more plainly in the "
        "instructions what the tools are for and what shape the answer must have.",
    ),
    "J437": _e(
        "Return value can't be serialised",
        "A tool (or resource) returned something that can't become JSON: a Response that isn't a redirect, a generator, bytes from a tool, or an arbitrary object without to_dict(). `jongo check` reports a return annotation that can't be serialised before anyone calls it.",
        'Return dicts, lists, str, int, float, bool or None (Model rows: .to_dict()); annotate the return type to match.',
    ),
    "J438": _e(
        'Call cancelled',
        'The MCP client cancelled the call (or disconnected), or the CLI was interrupted. A tool stops where it calls ctx.check_cancelled() or reads ctx.cancelled; no response is sent for a cancelled MCP request.',
        'Nothing to fix; call it again if it was cancelled by mistake. A long tool should check ctx.cancelled as it goes.',
    ),
    "J439": _e(
        'Protocol version or request headers refused',
        "An MCP request named a protocol revision this server doesn't serve (JSON-RPC -32022, with the supported list), or its MCP-Protocol-Version, Mcp-Method or Mcp-Name header disagrees with the body (-32020), or a 2026-07-28 request used a method that revision removed (initialize, ping).",
        "Use an MCP client that speaks 2026-07-28 or 2025-11-25 and earlier; don't rewrite MCP headers in a proxy.",
    ),
    "J440": _e(
        'Capability not declared',
        'A tool server declares what its tools may reach (app.upstream, app.files, app.program, app.secret); the guard helpers refuse anything else, and strict mode watches the rest during a call. This is the generic form: a declaration made inside a tool call (declarations belong at module level), a header the tool built with a forbidden character, or another policy refusal.',
        'Declare the capability at module level (app.upstream(...), app.files(...), app.program(...), app.secret(...)) and use it through the returned helper.',
    ),
    "J441": _e(
        'Origin not declared',
        "A tool asked the guard's HTTP client for a URL whose scheme, host or port no app.upstream() declares, or the URL itself is refused: user info (https://a@b/), a backslash, a control character or space, an empty host, a host ending in a dot, a scheme other than http/https, or http where only https is declared.",
        'Declare the API with app.upstream("name", "https://api.example.com"), and call it through the returned upstream (upstream.get("/path/{id}", id=...)).',
    ),
    "J442": _e(
        'Address refused',
        'The host is (or resolves to) an address a tool may not reach: loopback, private, link-local, CGNAT, multicast, reserved, or a cloud metadata address (169.254.169.254 and the like, never allowed). Every DNS answer is checked, and one bad answer refuses the lookup, so a name that rebinds between public and private is refused. IPv4 written in decimal, octal or hex shorthand is refused outright.',
        'For a service on this machine or the local network, declare it with allow_private=True (and allow_http=True for plain http); metadata addresses are never allowed.',
    ),
    "J443": _e(
        'Redirect refused',
        "The upstream answered with a redirect. Redirects aren't followed unless the upstream is declared with redirects=N; when they are, each hop must stay within declared origins, an https-to-http hop is refused, and credentials are dropped when the scheme, host or port changes.",
        "Call the final URL directly, or declare app.upstream(..., redirects=1) (and the redirect's origin, if it is another one).",
    ),
    "J444": _e(
        'Upstream response too large',
        "The response (or its gzip/deflate-inflated body) passed the upstream's max_response_bytes (default 1 MiB). It is cut off while reading, so a huge or compressed-bomb response can't exhaust memory.",
        'Ask the API for less (a page, a filter), or raise max_response_bytes= on app.upstream() if the size is expected.',
    ),
    "J445": _e(
        'Upstream unreachable or timed out',
        "The guard's HTTP client couldn't connect (DNS failure, connection refused, TLS verification failed) or the exchange passed its time budget: the upstream's timeout, cut to what is left of the tool's own timeout. A server that trickles bytes is cut at the deadline too.",
        'Check the service is up and its certificate valid (ca_file= for a private CA); retry later, or raise timeout= on app.upstream().',
    ),
    "J446": _e(
        'Upstream answered an error status',
        'The upstream answered with a status outside 2xx. The status is in the error (upstream_status) and decides the exit status: 401/403 -> 4, 404 -> 3, 429 -> 6 (with retry_after), 400/422 -> 2, 5xx and others -> 1. upstream.get(..., check=False) returns the response instead.',
        'Read the status: fix the request (4xx), the credentials (401/403), or retry after the time given (429/5xx).',
    ),
    "J447": _e(
        'File name refused',
        "A tool asked a file root for a name the guard refuses: '..', an absolute path, '~', a backslash or ':' (drives, UNC paths, NTFS streams), a control character, an empty component, a reserved Windows device name (CON, NUL, COM1...), a component ending in a dot or space, or a name over 255 bytes. Names are relative to the root and percent-encoding is not decoded.",
        'Pass a plain relative name such as "notes/today.md"; list the root to see what is there.',
    ),
    "J448": _e(
        'Link or special file refused',
        "The name leads through a symbolic link, or to something that isn't a regular file (a directory, FIFO, socket or device), or onto another device mounted inside the root. Each component is opened with O_NOFOLLOW relative to the one before, so a link swapped in mid-call can't redirect it.",
        "Use the real file's name; declare the root with symlinks=True to follow links that stay inside it.",
    ),
    "J449": _e(
        'File too large',
        "The file is larger than the root's max_bytes (default 1 MiB), or grew past it while being read, or the data to write is.",
        'Read less, or declare app.files(..., max_bytes=...) with the size you expect.',
    ),
    "J450": _e(
        'File root is read-only',
        'A tool tried to write to a root declared without write=True. Roots are read-only unless declared otherwise.',
        'Declare the root with app.files("name", path, write=True) if the tool is meant to write there.',
    ),
    "J451": _e(
        'Program refused',
        "A tool tried to run a program that isn't declared (app.program), passed a command as one string (there is no shell), named a declared program by another path, passed an argument with NUL, or the declared program isn't installed.",
        "Declare it: git = app.program(\"git\"); then git.run(\"log\", \"-n\", \"5\"). Put user values after \"--\" (guard.after_options) so they can't be read as options.",
    ),
    "J452": _e(
        'Program timed out or wrote too much',
        "A declared program ran past its timeout (cut to what is left of the tool's own) or wrote more than max_output bytes; its whole process group was killed.",
        'Narrow what the program does, or raise timeout= / max_output= on .run().',
    ),
    "J453": _e(
        'Secret missing or unusable',
        'A secret declared with app.secret("NAME") is not set (neither NAME nor the file named by NAME_FILE), is shorter than its min_length (default 8), or holds a placeholder such as changeme or <your token>. Its value is never shown.',
        'Set NAME (or NAME_FILE) in the environment the server runs in; for Claude Desktop, use mcp serve --env-file with a file only you can read.',
    ),
    "J454": _e(
        'Secret file permissions',
        'The env file given to mcp serve --env-file (or another secret store) can be read by other users: group or other permission bits are set on POSIX.',
        'chmod 600 the file (and keep it out of the repository).',
    ),
    "J455": _e(
        'Tool timed out',
        "The tool ran past its timeout (the server default is 60 s, or timeout= on @app.tool). The caller is answered at once; the guard helpers the tool was using stop at the same deadline. A Python thread can't be killed, so a tool that ignores the deadline keeps its worker until it returns, and too many of those make the server answer J457.",
        'Make the tool faster or paginate it, or give it timeout= on @app.tool; long work should check ctx.remaining() or ctx.cancelled.',
    ),
    "J456": _e(
        'Tool output too large',
        "The encoded result passed the tool's max_output (server default 1 MiB). Nothing was sent: an agent's context is not the place for megabytes.",
        'Page it or narrow the query; or set max_output= on @app.tool, or on_overflow="truncate" to send a cut result marked truncated.',
    ),
    "J457": _e(
        'Too many calls at once',
        "The server is already running its maximum of concurrent tool calls (tool_max_concurrent, default 8), counting calls that timed out but haven't returned yet. Retryable.",
        'Retry shortly; raise tool_max_concurrent= on the app if the machine can take more.',
    ),
    "J458": _e(
        'Input too large',
        'A message or argument object passed its cap: a stdio line over 4 MiB, an HTTP body over 16 MiB, or a request body for an upstream over max_request_bytes.',
        'Send less: page the input, or pass a reference (a name, an id) instead of the content.',
    ),
    "J459": _e(
        'Strict mode tripwire',
        "In strict mode an audit hook watches each tool call, and it refused something the declarations don't allow: a connection, lookup or listening socket the upstreams don't cover, a program that isn't declared, or a file change, chdir or database outside the write roots. It is a tripwire, not a sandbox: it doesn't limit reads, and ctypes, a C extension, a function captured before it was installed or a permitted child process can step around it. Threads the tool starts carry the call's scope.",
        'Do it through the guard helper (upstream, files, program), or declare the capability it needs.',
    ),
    "J460": _e(
        'File not found',
        "The name is valid but nothing is there (or a directory on the way is missing), or the root itself doesn't exist.",
        'Check the name (list the root to see what is there); create the root, or declare it with create=True.',
    ),
    "J470": _e(
        'Non-loopback bind without a token',
        "mcp serve --http was asked to listen beyond this machine (a --host that isn't loopback) with no bearer token configured, or without a token at all: a standalone HTTP endpoint needs --token-env VAR (a variable holding a token of 16+ characters), or --no-token on a loopback bind only, where the Host and Origin checks are what stop a web page.",
        'Pass --token-env VAR with a long random token, or bind 127.0.0.1 (the default).',
    ),
    "J471": _e(
        'Host not allowed',
        'A request reached a loopback-bound MCP endpoint naming another host in its Host header. That is what a web page does after DNS rebinding a name to 127.0.0.1, so it is refused (403) whatever the token.',
        'Connect as localhost, 127.0.0.1 or [::1]; for a tunnel or proxy, add its name to allowed_hosts= on the server.',
    ),
    "J472": _e(
        'Tool definitions changed',
        "The server's tool, resource and prompt definitions (the agent-defs-v1 digest) differ from the pinned ones: mcp serve --expect-digest refuses to start, and mcp verify (or jongo check) reports the lock file stale. A changed description or schema is how a rug pull would look, so a client entry pinned to a digest stops until the user installs again.",
        'Review what changed (`<prog> mcp verify` names it), then `<prog> mcp pin --write` and install again to accept it.',
    ),
    "J473": _e(
        "Install entry can't be pinned",
        "A warning, not an error: mcp config/install wanted to start the server with a pinned launcher (uvx --from dist==version, pipx run --spec), but the command doesn't come from a published distribution with a version: the package is installed editable or from a local folder, or the app isn't a package at all. The entry uses the console script's absolute path (or the Python interpreter) instead, which runs whatever is installed there now.",
        'Publish the package and install it from the index (pip install acme-tools==1.2.0), or accept the path launcher for local development.',
    ),
    "J474": _e(
        'Install target refused',
        "mcp install would have written somewhere it mustn't: inside site-packages (an installed package's directory, shared by everyone and replaced on upgrade), over a symbolic link, into a file that isn't plain JSON or TOML, or over a different server entry of the same name (which --force replaces, keeping a .bak).",
        "Run mcp install from your project directory (or with --scope user); pass --force to replace an entry you mean to replace; fix or move aside a file it can't read.",
    ),
    "J475": _e(
        'Unknown MCP client',
        "mcp config/install was given a --client it doesn't know. The error message and `mcp config --help` list the clients it supports.",
        'Pass one or more of the clients the message lists, comma-separated (e.g. --client claude-code,cursor).',
    ),
    "J476": _e(
        "Tool call not approved",
        "An agent (or app.execute_tool_call) needed approval for a tool call, because of needs_approval= (by "
        "default every destructive tool once approve= is given), and the approve= function didn't return True: it "
        "returned False or a reason, or it raised. Nothing ran; the model is told, and the run carries on.",
        "Nothing to fix if the refusal was meant. Otherwise check what approve= decides for this tool, or narrow "
        "needs_approval= to the tools that need a person.",
    ),
    # -- J5xx configuration, CLI and deployment -----------------------------------------------
    "J501": _e(
        "Secret key not set (or too weak) for production",
        "Sessions and CSRF tokens are signed with the secret key. Without JONGO_SECRET_KEY, a production "
        "server falls back to a key file in .jongo/ that a fresh container won't have (every deploy signs "
        "everyone out) — and a short key can be guessed.",
        "Set JONGO_SECRET_KEY to a long random value: python -c \"import secrets; print(secrets.token_urlsafe(48))\"",
    ),
    "J502": _e(
        "Dev mode is on",
        "Dev mode shows tracebacks and source code on error pages and opens /_jongo/status to anyone who can reach the "
        "server (unless JONGO_ENV=production is set, which keeps the status endpoint locked).",
        "Don't set JONGO_DEV=1 or dev=True in production; run with `jongo run`.",
    ),
    "J503": _e(
        "App file not found",
        "The CLI looks for app.py (or the file/module given as an argument, or JONGO_APP).",
        "Run the command inside the project, pass the file (jongo check path/to/app.py), or create one with `jongo new`.",
    ),
    "J504": _e(
        "No Jongo app in the module",
        "The module imported but defines no Jongo instance.",
        "Add app = Jongo(__name__) to the module, or name it: jongo check module:attr.",
    ),
    "J505": _e(
        "Port in use, or the address can't be listened on",
        "The server couldn't listen on the host and port it was given: another process is already "
        "listening on the port, the host isn't an address of this machine (or doesn't resolve), or the "
        "port needs privileges (below 1024 on most systems). A --port outside 0-65535 is refused before "
        "anything starts.",
        "Use another port (--port 8001) or stop the other process; check --host (127.0.0.1 for this machine "
        "only, 0.0.0.0 for every interface).",
    ),
    "J506": _e(
        "Static directory missing",
        "The app references /static/ files but there's no static/ directory next to the app, so they will 404.",
        "Create static/ next to app.py and put the files there.",
    ),
    "J507": _e(
        "Cookies won't be marked Secure behind a proxy",
        "Session cookies get the Secure flag when the request is HTTPS. Behind a TLS-terminating proxy the "
        "app sees plain HTTP unless it trusts X-Forwarded-Proto.",
        "Behind a proxy you control, create the app with Jongo(..., trust_proxy=True).",
    ),
    "J508": _e(
        "Status endpoint refused",
        "/_jongo/status is open in dev mode only. In production it needs a signed-in admin or the "
        "JONGO_STATUS_TOKEN bearer token, so it is never exposed unauthenticated.",
        "Set JONGO_STATUS_TOKEN on the server and run `jongo status --url ... --token $JONGO_STATUS_TOKEN`.",
    ),
    "J509": _e(
        "App failed to import",
        "Importing the app module raised an exception, so nothing else can run.",
        "Fix the error at the file and line shown (it's in your code or something it imports).",
    ),
    "J510": _e(
        "Admin mounted but no admin user",
        "app.admin() is mounted but no user has is_admin=True, so nobody can sign in to it.",
        "Run `jongo createadmin`.",
    ),
    "J511": _e(
        "Unsupported Python version",
        "Jongo needs Python 3.10 or newer.",
        "Install a newer Python and recreate the virtualenv.",
    ),
    "J512": _e(
        "Can't reach the running server",
        "`jongo status` couldn't connect to the URL — the server isn't running there, or it isn't a Jongo app.",
        "Start the app (`jongo dev`) and pass its address: jongo status --url http://127.0.0.1:8000",
    ),
    "J513": _e(
        "Rate limit can't be read",
        "A rate_limit= value isn't a rate Jongo understands. It is checked when the function or route is "
        "registered, so the app fails at start rather than running without the limit.",
        "Write it as \"5/minute\", \"100/hour\", \"10 per 30 seconds\", or a (count, seconds) pair.",
    ),
    "J514": _e(
        'MCP endpoint token missing or too short',
        "app.mcp() mounts an endpoint that, outside `jongo dev`, only accepts a bearer token: JONGO_MCP_TOKEN or a variable named in app.mcp(tokens=...). A token variable that is unset or shorter than 16 characters is never accepted, and with none usable every request is refused (J420). app.mcp() also refuses a tokens= entry whose key isn't an UPPER_CASE variable name (the secret never goes in the source).",
        'Set the token variable to a long random value (python -c "import secrets; print(secrets.token_urlsafe(32))"), or remove app.mcp() from the production app.',
    ),
    "J515": _e(
        "Can't write the file or directory",
        "A CLI command couldn't create or write the path it was given: `jongo new NAME` (the project "
        "directory), `jongo context -o FILE`, `jongo openapi -o FILE` or `jongo build` (.jongo/build/). "
        "The parent directory doesn't exist or isn't writable, or the name is too long for the file system.",
        "Pass a path inside a directory that exists and that you can write to (create it first with mkdir -p), "
        "with a shorter name if the system says it is too long.",
        "jongo context -o docs/AGENTS.md     # J515 until docs/ exists: mkdir -p docs",
    ),
    "J516": _e(
        "Rust accelerator installed but not used",
        "jongo-speedups (the optional Rust accelerator, from jongo[fast]) is installed, but Jongo is running "
        "pure Python: its version isn't this jongo's (upgrading jongo alone leaves the old one behind), it was "
        "built for a different jongo, it failed to import, or its start-up self-test disagreed with Python. "
        "Nothing is wrong with the results, only the speed-up is missing.",
        "Reinstall it to match: pip install -U \"jongo[fast]\" (or pip uninstall jongo-speedups to stop the warning).",
        "pip install -U \"jongo[fast]\"    # jongo and jongo-speedups at the same version",
    ),
    "J517": _e(
        'CLI usage error',
        "A CLI command was given an unknown command or flag, a value of the wrong type, --input that isn't valid JSON (or an unreadable @file), or would have to prompt (createadmin without --username/--password) while stdin isn't a terminal. Exit status 2.",
        'Run the command with --help (or `<cli> schema COMMAND`) for its flags; pass every value as a flag off a terminal.',
    ),
    "J518": _e(
        "Can't reach the MCP endpoint",
        "--url mode couldn't connect to the MCP endpoint: nothing is listening, the name doesn't resolve, the connection timed out, or the server isn't an MCP endpoint (a non-JSON answer). Exit status 7.",
        'Check the URL (it ends in the mount path, e.g. https://example.com/_jongo/mcp) and that the app runs app.mcp().',
    ),
    "J520": _e(
        'Shell command in a tool module',
        '`jongo check` found subprocess.* with shell=True, os.system, os.popen, subprocess.getoutput or asyncio.create_subprocess_shell in a file that holds tools. Through a shell, an argument a model chose becomes part of a command: `; rm -rf ~` runs. A problem: `jongo check` exits 1.',
        'Declare the program and pass a list: git = app.program("git"); git.run("log", "-n", "5"). Put user values after "--" (jongo.guard.after_options).',
        'subprocess.run(f"grep -r {pattern} logs", shell=True)   # J520\ngrep = app.program("grep")\ngrep.run("-r", "--", pattern, "logs")',
    ),
    "J521": _e(
        'Network call around the guard',
        "A file that holds tools calls urllib.request, http.client, socket connections, or requests/httpx/aiohttp/urllib3 directly. Those check no origin, follow redirects with the Authorization header, have no size cap and may have no timeout. A warning; strict mode refuses the connection at run time when the host isn't declared.",
        'Declare the API with app.upstream("acme", "https://api.acme.com", bearer=app.secret("ACME_TOKEN")) and call acme.get("/path/{id}", id=...); or allow the line with # guard: allow J521 <reason>.',
    ),
    "J522": _e(
        'Tool argument used as a file path',
        "A tool parameter (or a name built from one) reaches open(), Path(), a '/' join, os.path.join, os.open, os.remove... or shutil.*. A model can then name any file: '../../.ssh/id_rsa', an absolute path, a link. A warning.",
        'Declare the directory with app.files("data", "~/data") and use data.read_text(name), which refuses .., absolute paths and links.',
    ),
    "J523": _e(
        'SQL built from strings',
        'A call to .execute(), .executemany() or .executescript() whose SQL is an f-string, a %-format, a .format() call or a + concatenation with a non-literal part. An argument can then change the query (UNION SELECT from another table). A problem: `jongo check` exits 1.',
        'Pass values as parameters: cursor.execute("SELECT * FROM t WHERE id = ?", (value,)); for read-only access use jongo.guard.sqlite_readonly(root, name).',
    ),
    "J524": _e(
        'Code evaluated or unpickled from data',
        'eval, exec, compile, pickle.load(s), marshal.loads, yaml.load without SafeLoader, or __import__/import_module with a computed name, in a file that holds tools. Data a model passes would run as code. A problem: `jongo check` exits 1.',
        'Parse data instead: json.loads, yaml.safe_load, ast.literal_eval for Python literals.',
    ),
    "J525": _e(
        'Secret read around the secret loader',
        "A secret is read with os.environ[...] / os.getenv(...) (a name ending KEY, TOKEN, SECRET, PASSWORD or CREDENTIAL), or a string literal looks like a credential (sk-..., ghp_..., xox..., AKIA..., a private key). A secret read that way isn't redacted from errors and results, and isn't listed by name for install and doctor. A warning.",
        'token = app.secret("ACME_API_TOKEN"), then token.reveal() where the value is needed (or pass the Secret to app.upstream(bearer=token)).',
    ),
    "J526": _e(
        'Write to stdout in a tool module',
        'print() without file=, sys.stdout.write or os.write(1, ...) in a file that holds tools. Over stdio, stdout carries the MCP protocol (Jongo moves descriptor 1 to stderr while serving, but the code is still wrong for any other host). A problem: `jongo check` exits 1.',
        'Use logging, or print(..., file=sys.stderr).',
    ),
    "J527": _e(
        'Instruction-like or hidden text in a definition',
        "A docstring, description=, title=, confirm=, instructions= or an argument's schema text reads like an order to the model (ignore previous instructions, do not tell, <system>, you must) or holds characters a reader can't see (the Unicode tag block, bidi controls, zero-width characters) or a long base64 blob. Tool definitions are read by every agent on every list: this is how tool poisoning works. A warning.",
        'Describe what the tool does, in plain words; remove the hidden characters.',
    ),
    "J528": _e(
        'Read-only tool that writes',
        'A tool declared read_only=True calls upstream.post/put/patch/delete, a write method of a file root, or program.run. Clients skip the confirmation for read-only tools, so the annotation must be true. A warning.',
        "Drop read_only=True (and say destructive=), or allow the line with # guard: allow J528 <reason> when the call doesn't change anything.",
    ),
    "J529": _e(
        "Network use and open_world disagree",
        'A tool reaches the network (an upstream, a network call, a module function that makes one) without open_world=True, or is declared open_world=True and makes no network call the lint can see. Clients use the hint, and open-world results are marked untrusted by default. A warning.',
        "Say open_world=True on a tool that reaches outside the server; drop it on one that doesn't.",
    ),
    "J530": _e(
        'Definitions lock missing or stale',
        "A tool server's project has no tools.lock beside its pyproject.toml, or the lock's agent-defs-v1 digest no longer matches the tools, resources and prompts. The lock makes a changed tool description visible in review (rug-pull protection); install entries can refuse a server whose definitions changed. A warning.",
        'Review the change, then run `<prog> mcp pin --write` and commit tools.lock.',
    ),
    "J531": _e(
        'Framework dependency not pinned',
        'pyproject.toml lists jongo without an upper or exact bound (e.g. jongo>=0.9.0). A new minor version brings new refusals and changed defaults; a published tool server should take them on purpose. A warning.',
        'Bound it: dependencies = ["jongo>=0.9.0,<0.10"] (or ~=0.9.0).',
    ),
    "J532": _e(
        "Caller's token read inside a tool",
        "A tool reads the caller's Authorization header (request.headers[\"authorization\"], HTTP_AUTHORIZATION). Forwarding it upstream is token passthrough: the MCP token becomes a credential for another system, with the audience confused. A problem: `jongo check` exits 1.",
        "Use the server's own declared credential (app.secret) for the upstream; identify the caller by its principal, not its token.",
    ),
    "J533": _e(
        'Tools-only server with nothing declared',
        'A ToolServer declares no upstream, file root or program, and strict mode is off. Nothing says what its tools may reach, and nothing watches them. A warning.',
        'Declare what the tools use (app.upstream, app.files, app.program), or leave strict mode on (the ToolServer default).',
    ),
    "J534": _e(
        'Audit log or exposure check failed',
        "`jongo doctor` found the audit log (mcp serve --audit-log, JONGO_AUDIT_LOG) readable by others or not writable, or an MCP endpoint that could be reached without a usable token in production. Audit records name tools and arguments' keys; they belong to the operator only.",
        'chmod 600 the audit log (or let Jongo create it); give the MCP endpoint a token (JONGO_MCP_TOKEN or app.mcp(tokens=...)).',
    ),
    "J535": _e(
        'A tool argument reaches a program before "--"',
        "jongo check found a value a model chooses passed to a declared program's run() with no \"--\" before it. A value that starts with \"-\" is then read as an option (sort -o<file> writes a file, git --upload-pack runs one).",
        'put "--" before the arguments a model chooses (sort.run("-f", "--", name)), or refuse values that start with "-" (refuse_options).',
    ),
    "J536": _e(
        "A tool file couldn't be checked",
        "jongo check couldn't parse this file (an expression nested too deeply for the parser), so none of its lints ran. Python can't import such a file either.",
        'split the deeply nested expression into steps.',
    ),
}


def explain(code: str) -> dict | None:
    """The catalogue entry for ``code`` (case-insensitive), with the code and its category."""
    code = (code or "").strip().upper()
    if code.isdigit():  # `jongo explain 302` means J302
        code = "J" + code.zfill(3)
    entry = CATALOGUE.get(code)
    if entry is None:
        return None
    return {"code": code, "category": CATEGORIES.get(code[:2], "General"), **entry}


def hint_for(code: str | None) -> str | None:
    entry = CATALOGUE.get(code or "")
    return entry["fix"] if entry else None


def format_explain(code: str) -> str | None:
    """``jongo explain CODE`` as text."""
    entry = explain(code)
    if entry is None:
        return None
    lines = [f"{entry['code']}  {entry['title']}", f"({entry['category']})", "", entry["explanation"], "",
             f"Fix: {entry['fix']}"]
    if entry.get("example"):
        lines += ["", "Example:", *("    " + line for line in entry["example"].splitlines())]
    return "\n".join(lines)


# ------------------------------------------------------------------------- classification --

_DB_SCHEMA = re.compile(
    r"no such table|no such column|has no column named|relation \S+ does not exist|"
    r"column \S+ (?:of relation \S+ )?does not exist|UndefinedTable|UndefinedColumn", re.I)
_DB_CONNECT = re.compile(
    r"unable to open database|could not connect|connection refused|connection to server|"
    r"no such host|could not translate host|database \S+ does not exist|authentication failed|"
    r"readonly database|disk I/O error", re.I)


def classify(exc: BaseException) -> tuple[str, str | None]:
    """``(code, hint)`` for any exception — Jongo's own carry theirs; others are recognised."""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and _CODE.match(code) and code in CATALOGUE:
        return code, getattr(exc, "hint", None) or hint_for(code)
    names = {cls.__name__ for cls in type(exc).__mro__}
    module = type(exc).__module__ or ""
    message = str(exc)
    if "IntegrityError" in names or "UniqueViolation" in names or "NotNullViolation" in names:
        return "J305", hint_for("J305")
    if isinstance(exc, ModuleNotFoundError) and "psycopg" in message:
        return "J306", hint_for("J306")
    is_db = module.startswith(("sqlite3", "psycopg")) or "OperationalError" in names or "DatabaseError" in names
    if is_db or "ProgrammingError" in names:
        if _DB_SCHEMA.search(message) or {"UndefinedTable", "UndefinedColumn"} & names:
            return "J302", hint_for("J302")
        if _DB_CONNECT.search(message):
            return "J301", hint_for("J301")
        if is_db:
            return "J300", hint_for("J300")
    return "J000", None


def app_location(exc: BaseException, root: str | Path | None = None) -> tuple[str | None, int | None]:
    """The innermost traceback frame in the app's own files (not Jongo, not site-packages)."""
    file = getattr(exc, "file", None) or getattr(exc, "filename", None)
    line = getattr(exc, "line", None) or getattr(exc, "lineno", None)
    if file and isinstance(file, str) and not isinstance(exc, (OSError,)):
        return _relative(file, root), line
    framework = str(Path(__file__).resolve().parent)
    found = (None, None)
    for frame in _traceback.extract_tb(exc.__traceback__):
        name = frame.filename
        if name.startswith("<") or "site-packages" in name or name.startswith(framework):
            continue
        if root is not None:
            try:
                if not Path(name).resolve().is_relative_to(Path(root).resolve()):
                    continue
            except OSError:
                continue
        found = (name, frame.lineno)
    return (_relative(found[0], root), found[1]) if found[0] else found


def _relative(file: str, root) -> str:
    if root is None:
        return file
    try:
        return str(Path(file).resolve().relative_to(Path(root).resolve()))
    except (ValueError, OSError):
        return file


def short_traceback(exc: BaseException, limit: int = 6, root=None) -> list[str]:
    """The last ``limit`` frames as ``file:line in function`` strings (no locals, no source).

    App files are shown relative to ``root``, Jongo's own as ``jongo/...``, others by name.
    """
    framework = Path(__file__).resolve().parent
    out = []
    for f in _traceback.extract_tb(exc.__traceback__)[-limit:]:
        path = Path(f.filename)
        try:
            resolved = path.resolve()
            if resolved.is_relative_to(framework):
                name = "jongo/" + str(resolved.relative_to(framework))
            elif root is not None and resolved.is_relative_to(Path(root).resolve()):
                name = str(resolved.relative_to(Path(root).resolve()))
            else:
                name = path.name
        except (OSError, ValueError):
            name = path.name
        out.append(f"{name}:{f.lineno} in {f.name}")
    return out


def error_dict(exc: BaseException, root=None, *, message: str | None = None) -> dict:
    """``{code, type, message, hint, file, line, explain}`` for any exception."""
    code, hint = classify(exc)
    file, line = app_location(exc, root)
    if message is None:
        message = getattr(exc, "message", None)
        if not isinstance(message, str):
            message = str(exc)
    out = {"code": code, "type": type(exc).__name__, "message": message, "hint": hint}
    if file:
        out["file"] = file
        out["line"] = line
    out["explain"] = f"jongo explain {code}"
    return out


def codes() -> list[str]:
    return sorted(CATALOGUE)


def coded(exc: BaseException, code: str, hint: str | None = None) -> BaseException:
    """Attach a catalogue ``code`` (and ``hint``) to an exception of a standard type.

    For raise sites that keep their historical type (``ValueError``, ``LookupError``…)
    so existing ``except`` clauses still work.
    """
    exc.code = code
    exc.hint = hint or hint_for(code)
    return exc
