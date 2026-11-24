"""``jongo mcp config`` and ``jongo mcp install``: the configuration MCP clients need for this app.

    jongo mcp config --client claude-code              # prints the .mcp.json entry and the `claude mcp add` line
    jongo mcp install --client claude-code,cursor      # shows what it would write
    jongo mcp install --client claude-code --write     # writes .mcp.json (merging, with a .bak)

A token's value is never printed or written: configurations name the environment variable
that holds it (``${NOTES_AGENT_TOKEN}``), and the client reads it from its own environment.
Nothing here runs another program.
"""
from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

from .errors import JongoError

__all__ = ["CLIENTS", "entries", "plan_install", "write_install"]

CLIENTS = ("claude-code", "claude-desktop", "cursor", "codex")


def _stdio_argv(app_file: str) -> list[str]:
    """``python -m jongo mcp serve TARGET``: TARGET is a module name (an installed app) or a file."""
    target = app_file if _is_module_name(app_file) else str(Path(app_file).resolve())
    return [sys.executable, "-m", "jongo", "mcp", "serve", target]


def _is_module_name(text: str) -> bool:
    return not text.endswith(".py") and all(part.isidentifier() for part in text.split("."))


def desktop_config_path() -> Path:
    """Where Claude Desktop keeps ``claude_desktop_config.json`` on this system."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "Claude" / \
            "claude_desktop_config.json"
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "Claude" / "claude_desktop_config.json"


def _toml_string(text: str) -> str:
    return json.dumps(text)  # a JSON string is a valid TOML basic string


def entries(*, client: str, name: str, app_file: str, root, transport: str = "stdio", url: str | None = None,
            token_env: str | None = None) -> dict:
    """The configuration for one client: ``{client, transport, file, user_file, entry, command, toml?}``.

    ``entry`` is the server object to put under ``mcpServers[name]``; ``command`` the one-line
    alternative (when the client has one). Raises ``J517`` for a combination a client doesn't support.
    """
    if client not in CLIENTS:
        raise JongoError(f"unknown client {client!r}; choose from {', '.join(CLIENTS)}", code="J517")
    if transport not in ("stdio", "http"):
        raise JongoError("--transport is stdio or http", code="J517")
    if transport == "http" and not url:
        raise JongoError("--transport http needs --url (the endpoint, e.g. https://example.com/_jongo/mcp)",
                         code="J517")
    if token_env is not None and not token_env.replace("_", "").isalnum():
        raise JongoError("--token-env is the NAME of an environment variable, not the token", code="J517")
    root = Path(root)
    argv = _stdio_argv(app_file)
    out: dict = {"client": client, "transport": transport, "name": name}
    header = f"Bearer ${{{token_env}}}" if token_env else None
    if client == "claude-code":
        if transport == "stdio":
            out["entry"] = {"type": "stdio", "command": argv[0], "args": argv[1:], "env": {}}
            out["command"] = f"claude mcp add --transport stdio {name} -- {shlex.join(argv)}"
        else:
            out["entry"] = {"type": "http", "url": url, **({"headers": {"Authorization": header}} if header else {})}
            # Single quotes: the shell must pass ${VAR} through for Claude Code to expand when it
            # connects. In double quotes the shell expands it, and the token lands in argv and in
            # the client's configuration file.
            out["command"] = f"claude mcp add --transport http {name} {shlex.quote(url)}" + (
                f" --header 'Authorization: Bearer ${{{token_env}}}'" if token_env else "")
        out["file"] = str(root / ".mcp.json")
        out["user_file"] = None  # user scope: run the command with --scope user
    elif client == "claude-desktop":
        if transport != "stdio":
            raise JongoError("Claude Desktop's config file starts local servers (stdio); use --transport stdio, or "
                             "add a remote server as a connector in the app", code="J517")
        out["entry"] = {"command": argv[0], "args": argv[1:]}
        out["file"] = None
        out["user_file"] = str(desktop_config_path())
    elif client == "cursor":
        if transport == "stdio":
            out["entry"] = {"command": argv[0], "args": argv[1:]}
        else:
            out["entry"] = {"url": url, **({"headers": {"Authorization": f"Bearer ${{env:{token_env}}}"}}
                                           if token_env else {})}
        out["file"] = str(root / ".cursor" / "mcp.json")
        out["user_file"] = str(Path.home() / ".cursor" / "mcp.json")
    else:  # codex
        table = f"[mcp_servers.{name}]\n"
        if transport == "stdio":
            table += f"command = {_toml_string(argv[0])}\nargs = [{', '.join(_toml_string(a) for a in argv[1:])}]\n"
            out["command"] = f"codex mcp add {name} -- {shlex.join(argv)}"
        else:
            table += f"url = {_toml_string(url)}\n" + (f"bearer_token_env_var = {_toml_string(token_env)}\n"
                                                       if token_env else "")
        out["toml"] = table
        out["file"] = None  # printed only: Codex's file locations weren't verified on this machine
        out["user_file"] = None
    return out


def _merge(path: Path, name: str, entry: dict) -> tuple[str, str | None]:
    """``(new text, old text or None)`` for ``path`` with ``mcpServers[name] = entry`` merged in."""
    old = None
    data: dict = {}
    if path.exists():
        old = path.read_text(encoding="utf-8")
        try:
            data = json.loads(old) if old.strip() else {}
        except ValueError as exc:
            raise JongoError(f"{path} isn't valid JSON ({exc}); fix it or move it aside first", code="J517") from None
        if not isinstance(data, dict):
            raise JongoError(f"{path} isn't a JSON object", code="J517")
    servers = data.get("mcpServers")
    if servers is None:
        servers = data["mcpServers"] = {}
    if not isinstance(servers, dict):
        raise JongoError(f"{path}: mcpServers isn't an object", code="J517")
    servers[name] = entry
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n", old


def plan_install(config: dict, *, user_scope: bool = False) -> dict:
    """What ``install`` would do for one client: ``{client, file, text, changed, note}`` (nothing written)."""
    target = config["user_file"] if user_scope else config["file"]
    if config["client"] == "claude-desktop" and not user_scope:
        return {"client": config["client"], "file": None, "changed": False,
                "note": f"Claude Desktop has only a user-level file ({config['user_file']}): pass --user-scope"}
    if target is None:
        note = ("Codex: add the table above to its config.toml yourself (or run the printed `codex mcp add`); "
                "jongo doesn't write Codex's files") if config["client"] == "codex" else \
            f"user scope: run `{config.get('command')} --scope user` instead"
        return {"client": config["client"], "file": None, "changed": False, "note": note}
    path = Path(target)
    text, old = _merge(path, config["name"], config["entry"])
    return {"client": config["client"], "file": str(path), "text": text, "changed": text != old,
            "backup": str(path) + ".bak" if old is not None and text != old else None}


def write_install(plan: dict) -> dict:
    """Carry out a :func:`plan_install`: write the file, keeping the old one as ``.bak``. Idempotent."""
    if not plan.get("file") or not plan.get("changed"):
        return {**plan, "written": False}
    path = Path(plan["file"])
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            Path(plan["backup"]).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.write_text(plan["text"], encoding="utf-8", newline="\n")
    except OSError as exc:
        raise JongoError(f"can't write {path}: {exc.strerror or exc}", code="J515") from None
    return {**plan, "written": True}
