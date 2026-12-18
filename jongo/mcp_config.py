"""``mcp config`` and ``mcp install``: the configuration MCP clients need to start this server.

    jongo mcp config --client claude-code              # prints the entry and the `claude mcp add` line
    jongo mcp install --client claude-code,cursor      # shows what it would write
    jongo mcp install --client claude-code --write     # merges into .mcp.json (with a .bak)
    acme mcp install --client claude-desktop --scope user --write    # a ToolServer's own command

The emitters, the launchers and the merge live in :mod:`jongo.guard._install`, which is
framework-neutral and byte-identical in WebCortex; this module supplies Jongo's side (which
argv starts the server, which secrets it declares) and maps refusals to Jongo's codes:
``J473`` (a warning: the install can't be pinned), ``J474`` (a target refused: inside
site-packages, a different entry of the same name without ``--force``, a symbolic link) and
``J475`` (an unknown client).

A secret's value is never printed or written: entries name the environment variable
(``${ACME_API_TOKEN}``, ``${env:...}``, ``${input:...}``) and the client reads it from its own
environment. Nothing here runs another program.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from .errors import JongoError, hint_for
from .guard import _install

__all__ = ["CLIENTS", "LAUNCHERS", "launchers", "configure", "server_name"]

CLIENTS = _install.CLIENTS
LAUNCHERS = _install.LAUNCHERS
_REASON_CODES = {"unknown_client": "J475", "conflict": "J474", "target_refused": "J474", "unsupported": "J517",
                 "invalid": "J517", "unreadable": "J474"}


def _error(exc: _install.InstallError) -> JongoError:
    code = _REASON_CODES.get(exc.reason, "J517")
    hint = {"conflict": "pass --force to replace it (the old file is kept as .bak)",
            "unknown_client": f"choose from {', '.join(CLIENTS)}"}.get(exc.reason) or hint_for(code)
    return JongoError(exc.message, code=code, hint=hint)


def _module_and_file(app):
    """``(module name, file)`` of the module that defines ``app`` (None, None when there is none).

    An ordinary app is named after its module (``Jongo(__name__)``); a ToolServer is named after
    the server, so its module is the one that holds it."""
    named = sys.modules.get(app.name) if isinstance(getattr(app, "name", None), str) else None
    if named is not None and app.name != "__main__" and (
            not getattr(app, "tool_server", False) or any(v is app for v in vars(named).values())):
        return app.name, getattr(named, "__file__", None)
    explicit = getattr(app, "module", None)
    if isinstance(explicit, str) and explicit in sys.modules:
        return explicit, getattr(sys.modules[explicit], "__file__", None)
    for name, module in list(sys.modules.items()):
        if name == "__main__" or module is None:
            continue
        try:
            if any(value is app for value in vars(module).values()):
                return name, getattr(module, "__file__", None)
        except TypeError:
            continue
    main = sys.modules.get("__main__")
    holds = main is not None and any(v is app for v in vars(main).values())
    return None, (getattr(main, "__file__", None) if holds else None)


def server_name(app, app_file=None) -> str:
    """The server's name in a client: the ToolServer's name, the CLI's, or the app's folder."""
    if getattr(app, "tool_server", False):
        name = app.name
    else:
        entry = getattr(app, "cli_entry", None)
        name = entry.name if entry is not None else (Path(app_file).parent.name if app_file else app.name)
    name = re.sub(r"[^a-z0-9_.-]+", "-", str(name).lower()).strip("-.")
    return name[:64] or "app"


def _prog(app, prog=None):
    if prog:
        return prog
    if getattr(app, "prog", None):
        return app.prog
    entry = getattr(app, "cli_entry", None)
    return entry.name if entry is not None else None


def launchers(app, prog: str | None = None) -> dict:
    """Ways a client can start this app's MCP server over stdio.

    Returns ``{"uvx", "pipx", "path", "python"}`` (argv lists; None where not available),
    ``"pinned"``, ``"default"``, ``"dist"``, ``"version"``, ``"script"`` and ``"unpinned_reason"``.
    ``uvx``/``pipx`` pin the distribution that owns the app's console script
    (``uvx --from acme-tools==1.2.0 acme mcp serve``); ``path`` is that script's absolute
    path; ``python`` is ``<this python> -m jongo mcp serve <module or file>``. A local or
    editable install can't be pinned (``default`` is then ``path``).

    Example::

        launchers(app)["uvx"]     # ['uvx', '--from', 'acme-tools==1.2.0', 'acme', 'mcp', 'serve']
    """
    from ._site import inside_site_packages

    module, app_file = _module_and_file(app)
    if module and app_file and inside_site_packages(app_file):
        target = module  # an installed package: a path inside site-packages is no command to keep
    elif app_file:
        target = str(Path(app_file).resolve())
    else:
        target = module or "app.py"
    python = [sys.executable, "-m", "jongo", "mcp", "serve", target]
    if module is None:
        return {"uvx": None, "pipx": None, "path": None, "python": python, "pinned": False, "default": "python",
                "dist": None, "version": None, "script": None, "unpinned_reason": "no_distribution"}
    return _install.resolve_launchers(module, python_argv=python, prog=_prog(app, prog))


def _lock_digest(lock) -> str:
    try:
        data = json.loads(Path(lock).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise JongoError(f"--lock {lock}: can't read the lock file ({getattr(exc, 'strerror', None) or exc})",
                         code="J517", hint="write it with `<prog> mcp pin --write`") from None
    digest = data.get("sha256") if isinstance(data, dict) else None
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise JongoError(f"--lock {lock}: no sha256 in the lock file", code="J517",
                         hint="write it with `<prog> mcp pin --write`")
    return digest


def configure(app, *, sub: str, clients, launcher: str | None = None, scope: str = "project",
              transport: str = "stdio", url: str | None = None, token_env: str | None = None, write: bool = False,
              dry_run: bool = False, force: bool = False, lock=None, env_file: str | None = None,
              name: str | None = None, prog: str | None = None, cwd=None, home=None) -> dict:
    """``mcp config`` (``sub="config"``: show each client's entry) or ``mcp install``
    (``sub="install"``: plan the merge, and with ``write`` carry it out).

    Returns ``{"result": [one dict per client], "warnings": [...], "launcher": NAME, "argv":
    [...]}``. Nothing is written unless ``write`` (and not ``dry_run``); every client is
    planned before anything is written, so one refusal writes nothing. Raises
    :class:`jongo.errors.JongoError`: ``J475`` unknown client, ``J474`` a target refused,
    ``J517`` a usage problem.

    Example::

        configure(app, sub="install", clients=["claude-code"], write=True)["result"][0]["written"]
    """
    from ._site import site_packages

    if sub not in ("config", "install"):
        raise JongoError("sub is config or install", code="J517")
    if isinstance(clients, str):
        clients = [c.strip() for c in clients.split(",") if c.strip()]
    clients = list(dict.fromkeys(clients))
    if not clients:
        raise JongoError("--client names at least one client", code="J517", hint=f"choose from {', '.join(CLIENTS)}")
    unknown = [c for c in clients if c not in CLIENTS]
    if unknown:
        raise JongoError(f"unknown client {unknown[0]!r}; choose from {', '.join(CLIENTS)}", code="J475",
                         hint=hint_for("J475"))
    if launcher is not None and launcher not in LAUNCHERS:
        raise JongoError(f"--launcher is one of {', '.join(LAUNCHERS)}", code="J517")
    if scope not in ("project", "user"):
        raise JongoError("--scope is project or user", code="J517")
    if transport not in ("stdio", "http"):
        raise JongoError("--transport is stdio or http", code="J517")
    if token_env is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]*", token_env):
        raise JongoError("--token-env is the NAME of an environment variable (UPPER_CASE), not the token",
                         code="J517")
    cwd = str(Path(cwd) if cwd is not None else Path.cwd())
    home = str(Path(home) if home is not None else Path.home())
    module, app_file = _module_and_file(app)
    name = name or server_name(app, app_file)
    warnings: list[dict] = []

    found = launchers(app, prog)
    chosen = launcher or found["default"]
    if found.get(chosen) is None:
        fallback = "path" if found.get("path") else "python"
        if chosen in ("uvx", "pipx"):
            warnings.append({"code": "J473", "message": f"can't pin {chosen}: this install "
                                                        f"({found.get('unpinned_reason') or 'no distribution'}) has no "
                                                        f"published version; using {fallback}",
                             "hint": hint_for("J473")})
        chosen = fallback
    elif not found["pinned"] and (getattr(app, "tool_server", False) or launcher in ("uvx", "pipx")):
        warnings.append({"code": "J473", "message": "the entry can't be pinned to a version (" +
                                                    (found.get("unpinned_reason") or "no distribution") +
                                                    f"): using {chosen}", "hint": hint_for("J473")})
    argv = list(found[chosen])
    if lock is not None:
        argv += ["--expect-digest", f"sha256:{_lock_digest(lock)}"]

    policy = getattr(app, "_policy", None)
    env_refs = sorted(policy.secrets) if policy is not None else []
    if transport == "http":
        if not url:
            raise JongoError("--transport http needs --url (the endpoint, e.g. https://example.com/_jongo/mcp)",
                             code="J517")
        if token_env is None:
            server = getattr(app, "mcp_server", None)
            token_env = server.tokens[0][0] if server is not None and server.tokens else "JONGO_MCP_TOKEN"

    forbidden = [str(p) for p in site_packages()]
    results = []
    planned = []
    for client in clients:
        try:
            emitted = _install.emit(client, name=name, argv=argv, env_refs=env_refs, env_file=env_file,
                                    transport=transport, url=url, token_env=token_env, scope=scope, project_dir=cwd,
                                    home=home)
        except _install.InstallError as exc:
            raise _error(exc) from None
        if sub == "config":
            results.append(_config_view(emitted, cwd=cwd, home=home, launcher=chosen))
            continue
        try:
            planned.append((emitted, _install.plan(emitted, force=force, forbidden=forbidden)))
        except _install.InstallError as exc:
            raise _error(exc) from None
    if sub == "install":
        for emitted, plan in planned:
            if write and not dry_run:
                try:
                    plan = _install.write(plan, forbidden=forbidden)
                except _install.InstallError as exc:
                    raise _error(exc) from None
                except OSError as exc:
                    raise JongoError(f"can't write {plan['path']}: {exc.strerror or exc}", code="J474") from None
            else:
                plan = {**plan, "written": False}
            results.append({"client": plan["client"], "scope": scope, "file": plan["path"],
                            "changed": plan["changed"], "written": plan["written"], "backup": plan["backup"],
                            "note": plan["note"], "notes": emitted["notes"], "command": emitted["command"],
                            "text": plan["text"] if plan["path"] else emitted["text"], "launcher": chosen})
    return {"result": results, "warnings": warnings, "launcher": chosen, "argv": argv if transport == "stdio" else None}


def _config_view(emitted: dict, *, cwd: str, home: str, launcher: str) -> dict:
    view = {"client": emitted["client"], "transport": emitted["transport"], "name": emitted["name"],
            "scope": emitted["scope"], "entry": emitted["entry"], "command": emitted["command"],
            "format": emitted["format"], "path": emitted["path"],
            "file": _install.target_path(emitted["client"], "project", project_dir=cwd, home=home),
            "user_file": _install.target_path(emitted["client"], "user", project_dir=cwd, home=home),
            "notes": emitted["notes"], "launcher": launcher, "text": emitted["text"]}
    if emitted["format"] == "toml":
        view["toml"] = emitted["text"]
    if emitted.get("extra"):
        view["extra"] = emitted["extra"]
    return view
