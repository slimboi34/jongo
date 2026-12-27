"""``jongo doctor``: one report on whether this app, here, is healthy — and what to do if not.

    from jongo import doctor
    report = doctor(app)            # {"ok": bool, "summary": {...}, "checks": [...]}
    report = doctor(app, production=True)   # judge it as a production deploy

    jongo doctor [--json] [--production] [--port N]

Each check is ``{id, status, message, hint}`` with ``status`` one of ``ok``, ``warn`` or
``fail`` and, where the problem has one, the catalogue ``code`` (``jongo explain CODE``)
and a ``file``/``line``. ``ok`` is false when any check fails; the CLI then exits 1.

The doctor only reads: it never creates a database file, applies a migration or writes
a key. Nothing secret is reported — database URLs are shown without their password.
"""
from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from .errors import CompileError, JongoError, hint_for

__all__ = ["doctor", "check_result", "environment_checks", "format_report", "tool_server_checks",
           "audit_log_check"]

MIN_SECRET_LENGTH = 32


def check_result(id: str, status: str, message: str, hint: str | None = None, code: str | None = None,
                 **extra) -> dict:
    out = {"id": id, "status": status, "message": message, "hint": hint}
    if code:
        out["code"] = code
        if out["hint"] is None and status != "ok":
            out["hint"] = hint_for(code)
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


# -------------------------------------------------------------------------- environment --


def environment_checks(port: int | None = None) -> list[dict]:
    """Checks that need no app: Python, Jongo, the port, node."""
    from . import __version__

    checks = []
    version = platform.python_version()
    if sys.version_info >= (3, 10):
        checks.append(check_result("python", "ok", f"Python {version} ({sys.executable})"))
    else:
        checks.append(check_result("python", "fail", f"Python {version} is older than 3.10", code="J511"))
    checks.append(check_result("jongo", "ok", f"jongo {__version__} ({Path(__file__).resolve().parent})"))
    checks.append(_accelerator_check())
    if port is not None:
        checks.append(_port_check(port))
    node = shutil.which("node")
    if node:
        try:
            out = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            out = "unknown version"
        checks.append(check_result("node", "ok", f"node {out} found: start-up and `jongo check` parse the compiled bundle with it"))
    else:
        checks.append(check_result("node", "ok", "node not found — not needed: Jongo compiles components itself (with node, the bundle is also syntax-checked)"))
    return checks


def _accelerator_check() -> dict:
    """The optional Rust accelerator: in use, not installed (fine), or installed but unused (J516)."""
    from . import _accel

    if _accel.unused():
        return check_result("accelerator", "warn", _accel.describe(), 'pip install -U "jongo[fast]"', code="J516")
    return check_result("accelerator", "ok", _accel.describe())


def _port_check(port: int) -> dict:
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        return check_result("port", "fail", f"{port!r} isn't a port number (it must be a whole number from 0 to 65535)",
                            "pass a port such as --port 8000", code="J505")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
        except (OSError, OverflowError):
            return check_result("port", "warn", f"port {port} is already in use (fine if it's this app running)",
                                f"pick another with --port {port + 1}", code="J505")
    return check_result("port", "ok", f"port {port} is free")


# -------------------------------------------------------------------------------- the app --


#: Environment variables that mean "this is a deployed server" (JONGO_ENV=production, or a platform's own).
PRODUCTION_SIGNALS = ("RAILWAY_ENVIRONMENT", "DYNO", "FLY_APP_NAME", "K_SERVICE", "RENDER", "VERCEL_ENV")


def declared_production() -> bool:
    """``JONGO_ENV=production`` (or ``prod``): the operator said this is a deployed server."""
    return os.environ.get("JONGO_ENV", "").strip().lower() in ("production", "prod")


def is_production_environment(app) -> bool:
    """Judge as production when JONGO_ENV says so or a hosting platform's variables are set.

    An explicit ``JONGO_ENV=production`` wins even over dev mode, so a stray ``JONGO_DEV=1``
    on a deployed server fails the check (J502) instead of hiding every production check.
    A platform's variables alone don't count in dev mode (``railway run jongo dev`` is local).
    """
    env = os.environ.get("JONGO_ENV", "").strip().lower()
    if env:
        return env in ("production", "prod")
    if app.dev:
        return False
    return any(os.environ.get(name) for name in PRODUCTION_SIGNALS)


def doctor(app=None, *, production: bool | None = None, port: int | None = None, load_error: dict | None = None) -> dict:
    """Run every check and return the report.

    ``production`` (judge secrets, cookies and dev mode as a deploy) defaults to
    :func:`is_production_environment`: ``JONGO_ENV=production`` or a hosting platform's
    variables, and never while the app is in dev mode.
    """
    from . import __version__

    checks = environment_checks(port)
    if load_error is not None:
        checks.append(check_result("app", "fail", load_error["message"], load_error.get("hint"),
                                   code=load_error.get("code"), file=load_error.get("file"),
                                   line=load_error.get("line")))
    elif app is None:
        checks.append(check_result("app", "fail", "no app given", code="J503"))
    elif getattr(app, "tool_server", False):
        # A tool server has no pages, sessions, components or database: judge what it does have.
        if production is None:
            production = is_production_environment(app)
        checks = [c for c in checks if c["id"] != "node"]
        checks += tool_server_checks(app)
    else:
        if production is None:
            production = is_production_environment(app)
        checks += _app_checks(app, production)
    summary = {s: sum(1 for c in checks if c["status"] == s) for s in ("ok", "warn", "fail")}
    return {
        "jongo": __version__,
        "app": getattr(app, "name", None),
        "production": bool(production),
        "ok": summary["fail"] == 0,
        "summary": summary,
        "checks": checks,
    }


def _app_checks(app, production: bool) -> list[dict]:
    from .introspect import describe

    checks = [check_result("app", "ok", f"loaded {app.name!r} from {app.root}")]

    # -- mode, secret, cookies, status endpoint -------------------------------------------
    if app.dev:
        if production:
            checks.append(check_result("dev_mode", "fail", "dev mode is on, and this is being checked as production",
                                       code="J502"))
        else:
            checks.append(check_result("dev_mode", "ok",
                                       "dev mode (production checks are skipped; run `jongo doctor --production`)"))
    elif production:
        checks.append(check_result("dev_mode", "ok", "production: dev mode is off"))
    else:
        checks.append(check_result("dev_mode", "ok", "local: dev mode is off and no production environment detected "
                                   "(production checks: `jongo doctor --production` or JONGO_ENV=production)"))

    source = getattr(app, "secret_source", None) or "unknown"
    length = getattr(app, "secret_length", None)
    if not production:
        checks.append(check_result("secret_key", "ok", f"secret key from {source} (not judged as production)"))
    elif source == "ephemeral":
        checks.append(check_result("secret_key", "fail",
                                   "no secret key: a random one is used, so sessions reset on every restart",
                                   code="J501"))
    elif source == "file":
        checks.append(check_result("secret_key", "warn",
                                   "secret key read from .jongo/secret; a fresh container or a second machine "
                                   "gets a different one (everyone is signed out on deploy)", code="J501"))
    elif length is not None and length < MIN_SECRET_LENGTH:
        checks.append(check_result("secret_key", "fail",
                                   f"secret key from {source} is only {length} characters (use {MIN_SECRET_LENGTH}+)",
                                   code="J501"))
    else:
        checks.append(check_result("secret_key", "ok", f"secret key from {source}"
                                   + (f" ({length} characters)" if length else "")))

    if not production:
        checks.append(check_result("cookies", "ok", "cookie security checks are for production"))
    elif app.trust_proxy:
        checks.append(check_result("cookies", "ok",
                                   "trust_proxy=True: cookies are Secure when the proxy says the request was HTTPS"))
    else:
        checks.append(check_result("cookies", "warn",
                                   "session cookies are marked Secure only when the app itself sees HTTPS; behind "
                                   "a TLS-terminating proxy they won't be", code="J507"))

    token = (os.environ.get("JONGO_STATUS_TOKEN") or "").strip()
    if app.dev and not declared_production():
        checks.append(check_result("status_endpoint", "ok", "/_jongo/status is open (dev mode)"))
    elif token and len(token) < 16:
        checks.append(check_result("status_endpoint", "warn",
                                   "JONGO_STATUS_TOKEN is shorter than 16 characters, so it is ignored",
                                   "use a long random token", code="J508"))
    else:
        how = "an admin session or the JONGO_STATUS_TOKEN bearer token" if token else "an admin session"
        checks.append(check_result("status_endpoint", "ok", f"/_jongo/status needs {how}"))

    if getattr(app, "mcp_server", None) is not None:
        checks.extend(_mcp_checks(app, production))

    # -- code: compile + server functions ------------------------------------------------------
    try:
        app.check()
        from .vdom import COMPONENTS

        checks.append(check_result("components", "ok", f"{len(COMPONENTS)} components compile"))
    except CompileError as exc:
        file = exc.filename
        if file:
            try:
                file = str(Path(file).resolve().relative_to(app.root))
            except (ValueError, OSError):
                pass
        checks.append(check_result("components", "fail", exc.message, exc.hint, code=exc.code,
                                   file=file, line=exc.lineno))
    except Exception as exc:  # a component that fails in some other way still gets reported
        from .errors import error_dict

        d = error_dict(exc, app.root)
        checks.append(check_result("components", "fail", d["message"], d["hint"], code=d["code"],
                                   file=d.get("file"), line=d.get("line")))

    d = describe(app)
    broken = [s for s in d["server_functions"] if s.get("error")]
    for s in broken:
        checks.append(check_result("server_functions", "fail", s["error"], code="J405", file=s["file"], line=s["line"]))
    if not broken:
        checks.append(check_result("server_functions", "ok",
                                   f"{len(d['server_functions'])} server functions; every type hint resolves"))

    # -- agents ----------------------------------------------------------------------------------
    if d["agents"] or d["swarms"]:
        checks += _agent_checks(app, d)

    # -- database --------------------------------------------------------------------------------
    checks += _database_checks(app, d)

    # -- static ----------------------------------------------------------------------------------
    static = app.root / "static"
    if static.is_dir():
        checks.append(check_result("static", "ok", f"{app.static_url}/ serves {static}"))
    elif _mentions_static(app):
        checks.append(check_result("static", "warn",
                                   f"the app references {app.static_url}/ but {static} doesn't exist", code="J506"))
    else:
        checks.append(check_result("static", "ok", "no static/ directory (only needed for static files)"))
    return checks


def _agent_checks(app, d: dict) -> list[dict]:
    """Agents: every handoff is declared, and each agent has a model and a key to call it with."""
    from .agents import check_declarations, resolve_model

    checks = [check_result("agents", "fail", p["message"], p["hint"], code=p["code"])
              for p in check_declarations(app)]
    unusable: dict[tuple, list] = {}
    for agent in app.agents.values():
        try:
            provider, _, _ = resolve_model(app, agent.model)
            ready = getattr(provider, "check", None)
            if callable(ready):
                ready()
        except JongoError as exc:
            unusable.setdefault((exc.code, str(exc)), []).append(agent.name)
    for (code, message), names in unusable.items():
        checks.append(check_result("agents", "warn", f"{', '.join(names)}: {message}", code=code))
    if not checks:
        checks.append(check_result(
            "agents", "ok", f"{len(d['agents'])} agent{'' if len(d['agents']) == 1 else 's'}, "
                            f"{len(d['swarms'])} swarm{'' if len(d['swarms']) == 1 else 's'}; every handoff is "
                            "declared and every model has its key"))
    return checks
def _mcp_checks(app, production: bool) -> list[dict]:
    """The MCP endpoint: who can reach it, which tokens are usable, and what it exposes."""
    from .mcp import MIN_TOKEN

    server, out = app.mcp_server, []
    tools = server._app_tools()
    functions = sum(1 for t in tools.values() if t.implicit)
    marked = len(tools) - functions
    what = f"{app.mcp_path} (MCP, {functions} server function{'' if functions == 1 else 's'} exposed" \
        + (f", {marked} marked tool{'' if marked == 1 else 's'}" if marked else "") + ")"
    usable = []
    for env, scopes, _user in server._configured_tokens():
        value = (os.environ.get(env) or "").strip()
        if len(value) >= MIN_TOKEN:
            usable.append(env)
        elif env != "JONGO_MCP_TOKEN" or value:
            # The value itself is never reported, only whether it is there and long enough.
            out.append(check_result(f"mcp_token_{env.lower()}", "warn",
                                    f"{env} is {'shorter than 16 characters, so it is never accepted' if value else 'not set'}"
                                    f" (an MCP token for scopes {', '.join(scopes) or 'none'})",
                                    f"set {env} to a long random value on the server", code="J514"))
    if usable:
        out.insert(0, check_result("mcp_endpoint", "ok", f"{what} needs a bearer token ({', '.join(usable)})"))
    elif not production and app.dev and not declared_production():
        out.insert(0, check_result("mcp_endpoint", "ok", f"{what} answers this machine only (dev mode)"))
    else:
        out.insert(0, check_result("mcp_endpoint", "warn",
                                   f"{what} refuses every request: JONGO_MCP_TOKEN is "
                                   + ("shorter than 16 characters" if (os.environ.get("JONGO_MCP_TOKEN") or "").strip()
                                      else "not set") + (" and no tokens= variable is usable" if server.tokens else ""),
                                   code="J514"))
    if production and not usable:
        out.append(check_result("mcp_exposure", "warn", f"{app.mcp_path} is mounted in production with no usable "
                                                        "token: it refuses every request (it fails closed), and a "
                                                        "token set later opens it to whoever holds it",
                                "set JONGO_MCP_TOKEN or a tokens= variable, or remove app.mcp()", code="J534"))
    if production and server._selection == "all":
        out.append(check_result("mcp_all_functions", "warn",
                                f"app.mcp(tools=\"all\") offers every @server function to agents in production",
                                "mark the functions agents may call with @app.tool instead (nothing else is exposed)"))
    actor = server.act_as
    if production and actor is not None and not callable(actor) and getattr(actor, "is_admin", False):
        open_destructive = [n for n, t in tools.items() if t.is_destructive and not t.scopes]
        if open_destructive:
            out.append(check_result("mcp_admin_destructive", "warn",
                                    f"destructive tools run as an admin (act_as) and need no scope: "
                                    f"{', '.join(sorted(open_destructive)[:5])}",
                                    "give them scopes=[...] that only some tokens hold, or act as a lesser user"))
    return out


# ---------------------------------------------------------------------------- tool servers --

_PLACEHOLDER_HINT = "set it to the real value where the server runs (never in the source)"


def tool_server_checks(app) -> list[dict]:
    """What a standalone tool server needs: its secrets, roots, programs and upstreams as declared,
    strict mode, the audit log, the definitions lock and the framework pin. No value of a secret
    is ever reported, only whether it is there and usable."""
    tools, resources, prompts = len(app.tools), len(app.resources), len(app.prompts)
    package = getattr(app, "package", None)
    label = f"{package['name']} {package['version']}" if isinstance(package, dict) and package.get("name") else \
        f"{app.name!r} (not installed from a distribution)"
    checks = [check_result("app", "ok", f"tool server {label}: {tools} tool{'s' if tools != 1 else ''}, "
                                        f"{resources} resource{'s' if resources != 1 else ''}, "
                                        f"{prompts} prompt{'s' if prompts != 1 else ''}")]
    policy = getattr(app, "policy", None)
    for name, secret in sorted((getattr(policy, "secrets", None) or {}).items()):
        checks.append(_secret_check(name, secret))
    for name, root in sorted((getattr(app, "file_roots", None) or {}).items()):
        checks.append(_root_check(name, root))
    for name, program in sorted((getattr(app, "programs", None) or {}).items()):
        checks.append(_program_check(name, program))
    for name, upstream in sorted((getattr(app, "upstreams", None) or {}).items()):
        checks.append(_upstream_check(name, upstream))
    strict = getattr(policy, "enforce", "helpers") == "strict"
    declared = bool(policy is not None and (policy.net or policy.roots or policy.programs))
    if strict:
        checks.append(check_result("strict_mode", "ok", "strict mode on: during a tool call, connections, programs "
                                                        "and file writes nothing declares are refused (a tripwire, "
                                                        "not a sandbox)"))
    elif not declared:
        checks.append(check_result("strict_mode", "warn", "strict mode is off and nothing is declared: nothing says or "
                                                          "checks what the tools may reach", code="J533"))
    else:
        checks.append(check_result("strict_mode", "warn", "strict mode is off: only the guard helpers enforce the "
                                                          "declarations; code around them is not watched",
                                   "app.capabilities(strict=True)"))
    checks.append(audit_log_check(getattr(app, "audit_path", None) or os.environ.get("JONGO_AUDIT_LOG")))
    checks += _project_checks(app)
    return checks


def _secret_check(name: str, secret) -> dict:
    problem = secret.problem() if hasattr(secret, "problem") else None
    source = getattr(secret, "source", None)
    required = getattr(secret, "required", True)
    if problem is None:
        return check_result(f"secret_{name.lower()}", "ok", f"{name} is set ({'from ' + name + '_FILE' if source == 'file' else 'environment'})")
    if problem == "missing":
        where = f"{name}_FILE names a file that can't be read" if source == "file_unreadable" else f"{name} is not set"
        return check_result(f"secret_{name.lower()}", "fail" if required else "warn",
                            f"{where}" + ("" if required else " (optional)"),
                            f"set {name} (or {name}_FILE) where the server runs; for Claude Desktop use "
                            "`mcp serve --env-file FILE` with a file only you can read", code="J453")
    if problem == "too_short":
        return check_result(f"secret_{name.lower()}", "fail", f"{name} is shorter than "
                                                             f"{getattr(secret, 'min_length', 8)} characters",
                            _PLACEHOLDER_HINT, code="J453")
    return check_result(f"secret_{name.lower()}", "fail", f"{name} holds a placeholder value", _PLACEHOLDER_HINT,
                        code="J453")


def _root_check(name: str, root) -> dict:
    path = Path(getattr(root, "path", ""))
    shown = getattr(root, "display", str(path))
    write = bool(getattr(root, "write", False))
    if not path.is_dir():
        return check_result(f"root_{name}", "fail", f"file root {name} ({shown}) doesn't exist or isn't a directory",
                            "create it, or declare it with create=True", code="J460")
    if write and not os.access(path, os.W_OK):
        return check_result(f"root_{name}", "fail", f"file root {name} ({shown}) is declared write=True but isn't "
                                                    "writable by this user", code="J450")
    home = Path.home().resolve() if Path.home().exists() else None
    if path == Path(path.anchor) or (home is not None and path == home):
        return check_result(f"root_{name}", "warn", f"file root {name} is {path} itself: tools may read everything "
                                                    "under it", "declare the one directory the tools need")
    return check_result(f"root_{name}", "ok", f"file root {name}: {shown} ({'read-write' if write else 'read-only'}"
                                              f"{', follows links inside' if getattr(root, 'symlinks', False) else ''})")


def _program_check(name: str, program) -> dict:
    path = getattr(program, "path", None)
    problem = program.problem() if hasattr(program, "problem") else None
    if problem or not path:
        return check_result(f"program_{name}", "fail", f"program {name} isn't installed or executable here",
                            f"install {name}, or declare it with its absolute path", code="J451")
    if not os.path.isabs(path):
        return check_result(f"program_{name}", "fail", f"program {name} resolves to a relative path ({path})",
                            code="J451")
    if os.name != "nt":
        writable = [p for p in (path, os.path.dirname(path)) if _world_writable(p)]
        if writable:
            return check_result(f"program_{name}", "warn", f"program {name} ({path}): {writable[0]} is writable by "
                                                           "every user, so anyone could replace what the tools run",
                                "install it somewhere only an administrator can write", code="J451")
    return check_result(f"program_{name}", "ok", f"program {name}: {path}")


def _world_writable(path: str) -> bool:
    try:
        mode = os.stat(path).st_mode
    except OSError:
        return False
    import stat

    return bool(mode & stat.S_IWOTH) and not (os.path.isdir(path) and mode & stat.S_ISVTX)


def _upstream_check(name: str, upstream) -> dict:
    base = getattr(upstream, "base_url", "?")
    flags = [f for f in ("allow_http", "allow_private") if getattr(upstream, f, False)]
    secrets = [s.name for s in upstream.secrets()] if hasattr(upstream, "secrets") else []
    creds = f", credentials {', '.join(secrets)}" if secrets else ""
    if flags:
        unencrypted = "allow_http" in flags and secrets
        return check_result(f"upstream_{name}", "warn", f"upstream {name}: {base} with {' and '.join(flags)}{creds}"
                            + (" (the credentials travel unencrypted)" if unencrypted else ""),
                            "fine for a local service or a test; an API on the internet wants https and neither flag")
    redirects = getattr(upstream, "redirects", 0)
    return check_result(f"upstream_{name}", "ok", f"upstream {name}: {base}{creds}"
                        + (f", follows up to {redirects} redirect{'s' if redirects != 1 else ''}" if redirects else ""))


def audit_log_check(path) -> dict:
    """The audit log (``mcp serve --audit-log``, ``JONGO_AUDIT_LOG``): off, stderr, or a file only its
    owner can read and that this user can append to (``J534``)."""
    if not path:
        return check_result("audit_log", "ok", "audit log off (`mcp serve --audit-log PATH`, or JONGO_AUDIT_LOG, "
                                               "records every call)")
    if path == "-":
        return check_result("audit_log", "ok", "audit log on stderr")
    target = Path(path).expanduser()
    if target.exists():
        if not target.is_file():
            return check_result("audit_log", "fail", f"audit log {target} isn't a regular file", code="J534")
        if not os.access(target, os.W_OK):
            return check_result("audit_log", "fail", f"audit log {target} isn't writable by this user", code="J534")
        if os.name != "nt" and target.stat().st_mode & 0o077:
            return check_result("audit_log", "warn", f"audit log {target} can be read by other users "
                                                     f"(mode {oct(target.stat().st_mode & 0o777)})",
                                f"chmod 600 {target}", code="J534")
        return check_result("audit_log", "ok", f"audit log {target} (owner only)")
    parent = target.parent
    if not parent.is_dir() or not os.access(parent, os.W_OK):
        return check_result("audit_log", "fail", f"audit log {target} can't be created: {parent} doesn't exist or "
                                                 "isn't writable", code="J534")
    return check_result("audit_log", "ok", f"audit log {target} (created owner-only on the first call)")


def _project_checks(app) -> list[dict]:
    """The definitions lock (J530) and the framework pin (J531), for a tool server in a project."""
    from .lint import config_for

    config = config_for(app)
    out = []
    lock = config.get("lock")
    if lock:
        from .guard._lint import lint

        found = lint([], {"lock": lock, "rules": ["lock"]})
        if found:
            out.append(check_result("lock", "warn", found[0]["message"], code="J530"))
        else:
            out.append(check_result("lock", "ok", f"{Path(lock['path']).name} matches the definitions"))
    pin = config.get("pin")
    if pin:
        from .guard._lint import pin_problem

        problem = pin_problem(pin["pyproject"], pin["package"])
        out.append(check_result("pin", "warn", problem, code="J531") if problem else
                   check_result("pin", "ok", "the jongo dependency has an upper bound"))
    return out


def _mentions_static(app) -> bool:
    needle = app.static_url + "/"
    if any(needle in str(item) for item in app.head):
        return True
    for path in app.root.glob("*.py"):
        try:
            if needle in path.read_text(encoding="utf-8", errors="ignore"):
                return True
        except OSError:
            continue
    return False


def sqlite_location_problem(path: Path) -> str | None:
    """Why a SQLite file that doesn't exist yet couldn't be created there, or None if it could."""
    if path.parent.is_dir():
        if os.access(path.parent, os.W_OK):
            return None
        return f"the directory {path.parent} exists but isn't writable, so the database file can't be created"
    existing = path.parent
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    if not existing.is_dir():
        return f"{path.parent} can't be created: {existing} is a file, not a directory"
    if not os.access(existing, os.W_OK):
        return f"{path.parent} doesn't exist and can't be created ({existing} isn't writable)"
    return None


def _database_checks(app, d: dict) -> list[dict]:
    from . import db
    from .db import connection

    checks = []
    try:
        backend = connection.backend()
        target = connection.database_path()
    except Exception as exc:
        from .errors import classify

        code, hint = classify(exc)
        return [check_result("database", "fail", str(exc), hint, code=code if code != "J000" else "J309")]

    shown = connection._redact(target) if backend == "postgres" else target
    if backend == "sqlite" and target != ":memory:":
        path = Path(target)
        if not path.exists():
            problem = sqlite_location_problem(path)
            if problem:
                return [check_result("database", "fail", f"SQLite {shown}: {problem}", code="J301")]
            return [check_result("database", "ok", f"SQLite {shown} doesn't exist yet; the first migrate creates it"),
                    check_result("migrations", "ok" if not db.models_registry else "warn",
                                 "no database yet" + (": `jongo migrate` will create the tables"
                                                      if db.models_registry else ""),
                                 code="J302" if db.models_registry else None)]
    try:
        db.query("SELECT 1 AS one")
    except Exception as exc:
        from .errors import classify
        from .monitor import redact

        code, hint = classify(exc)
        return [check_result("database", "fail", f"{backend} {shown}: {redact(str(exc))}", hint,
                             code=code if code != "J000" else "J301")]
    checks.append(check_result("database", "ok", f"{backend} {shown} is reachable"))

    try:
        plan = db.plan_migrations()
    except Exception as exc:
        from .errors import classify

        code, hint = classify(exc)
        checks.append(check_result("migrations", "fail", f"could not plan migrations: {exc}", hint,
                                   code=code if code != "J000" else "J303"))
        return checks
    if plan:
        listed = "; ".join(op.describe() for op in plan[:3]) + (f"; +{len(plan) - 3} more" if len(plan) > 3 else "")
        destructive = sum(1 for op in plan if op.destructive)
        checks.append(check_result(
            "migrations", "warn", f"{len(plan)} pending migration(s): {listed}"
            + (f" ({destructive} destructive)" if destructive else ""),
            "run `jongo migrate` (`--plan` to preview); `jongo dev` and `jongo run --migrate` apply them on start",
            code="J302", pending=[op.describe() for op in plan]))
    else:
        checks.append(check_result("migrations", "ok", "the schema matches the models"))

    if d["app"].get("admin"):
        auth = sys.modules.get("jongo.auth")  # never import it here: that would register its model
        try:
            admins = auth.User.filter(is_admin=True).count() if auth else None
        except Exception:
            admins = None
        if admins == 0:
            checks.append(check_result("admin", "warn", f"the admin is mounted at {d['app']['admin']} but no user "
                                       "has is_admin=True", code="J510"))
        elif admins:
            checks.append(check_result("admin", "ok", f"{admins} admin user(s) for {d['app']['admin']}"))
    return checks


# ---------------------------------------------------------------------------------- output --

_MARK = {"ok": ("✓", "32"), "warn": ("!", "33"), "fail": ("✗", "31;1")}


def format_report(report: dict, color: bool = False) -> str:
    def c(text, style):
        return f"\033[{style}m{text}\033[0m" if color else text

    lines = []
    for check in report["checks"]:
        mark, style = _MARK[check["status"]]
        code = f" [{check['code']}]" if check.get("code") and check["status"] != "ok" else ""
        where = f" ({check['file']}:{check['line']})" if check.get("file") else ""
        lines.append(f"  {c(mark, style)} {check['id']:<17}{check['message']}{where}{c(code, style)}")
        if check["status"] != "ok" and check.get("hint"):
            lines.append(c(f"      hint: {check['hint']}", "2"))
    s = report["summary"]
    verdict = c("healthy", "32;1") if report["ok"] and not s["warn"] else (
        c("healthy, with warnings", "33;1") if report["ok"] else c("problems found", "31;1"))
    lines.append("")
    lines.append(f"  {verdict}: {s['ok']} ok, {s['warn']} warning(s), {s['fail']} failure(s)"
                 + ("   · `jongo explain CODE` explains a code" if s["warn"] or s["fail"] else ""))
    return "\n".join(lines)
