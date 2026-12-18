"""``jongo check``'s security lints for the files that hold an app's tools (J520-J533, J535, J536).

    from jongo.lint import lint_app
    report = lint_app(app)   # {"problems": [...], "warnings": [...], "allowed": [...], "files": [...]}

The rule engine is the shared, framework-neutral :mod:`jongo.guard._lint` (the same bytes as
WebCortex's); this module finds the files to read (the source file of every ``@app.tool``,
``@app.resource`` and ``@app.prompt`` function, plus the module that defines the app), builds
the engine's configuration from the live app (declared helpers, the definitions lock, the
pyproject pin, strict mode), and maps the engine's rule ids to Jongo's codes.

Problems (``jongo check`` exits 1): ``J520`` shell, ``J523`` SQL built from strings, ``J524``
eval/exec/pickle, ``J526`` stdout, ``J532`` token passthrough, ``J535`` a model's value before
``--`` in a program's arguments, ``J536`` a file the lint couldn't parse. Everything else is a
warning.
A line may carry ``# guard: allow J521 <reason>``: the finding is then listed under
``allowed`` (with the reason), not hidden. Nothing is imported or executed: the files are parsed.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

__all__ = ["lint_app", "RULE_CODES", "PROBLEM_CODES", "find_pyproject", "lock_path"]

#: The engine's neutral rule ids and Jongo's codes for them (PLAN-shared 7).
RULE_CODES = {
    "shell": "J520", "net_bypass": "J521", "path_taint": "J522", "sql_string": "J523", "unsafe_eval": "J524",
    "secret_env": "J525", "stdout": "J526", "description": "J527", "read_only_writes": "J528", "open_world": "J529",
    "lock": "J530", "pin": "J531", "passthrough": "J532", "undeclared": "J533", "program_args": "J535",
    "unparsed": "J536",
}
#: Codes that are problems (``jongo check`` fails); the rest are warnings.
PROBLEM_CODES = frozenset({"J520", "J523", "J524", "J526", "J532", "J535", "J536"})
_HINTS = {
    "J520": "declare the program (git = app.program(\"git\")) and call git.run(\"arg\", ...): a list, never a shell",
    "J521": "declare the API (acme = app.upstream(\"acme\", \"https://...\", bearer=app.secret(\"X\"))) and call "
            "acme.get(\"/path/{id}\", id=...)",
    "J522": "declare the directory (data = app.files(\"data\", \"~/data\")) and read data.read_text(name)",
    "J523": "pass values as parameters: cursor.execute(\"SELECT ... WHERE id = ?\", (value,))",
    "J524": "parse data (json.loads, yaml.safe_load); never evaluate or unpickle what a caller sent",
    "J525": "token = app.secret(\"NAME\") and token.reveal() where it is needed (redacted everywhere, listed by name)",
    "J526": "log to stderr (logging, or print(..., file=sys.stderr)): stdout is the protocol over stdio",
    "J527": "describe what the tool does in plain words; no orders to the model, no hidden characters",
    "J528": "drop read_only=True, or say why it is safe with # guard: allow J528 <reason>",
    "J529": "say open_world=True on a tool that reaches outside the server (or drop it when it doesn't)",
    "J530": "review the change, then run `<prog> mcp pin --write` and commit tools.lock",
    "J531": "pin the framework: dependencies = [\"jongo>=X.Y,<X.(Y+1)\"]",
    "J532": "use the server's own declared credential (app.secret), never the caller's token",
    "J533": "declare what the tools may reach (app.upstream, app.files, app.program) or turn strict mode on",
    "J535": "put \"--\" before the arguments a model chooses: sort.run(\"-f\", \"--\", name)",
    "J536": "split the deeply nested expression; Python can't import the file either",
}


def _source_file(fn) -> str | None:
    code = getattr(fn, "__code__", None)
    if code is None:
        return None
    name = code.co_filename
    if not name or name.startswith("<") or not os.path.exists(name):
        return None
    return os.path.realpath(name)


def _framework_file(path: str) -> bool:
    package = os.path.realpath(os.path.dirname(os.path.abspath(__file__)))
    return path == package or path.startswith(package + os.sep)


def _app_module_file(app) -> str | None:
    module = sys.modules.get(getattr(app, "name", "") or "")
    file = getattr(module, "__file__", None)
    return os.path.realpath(file) if file and os.path.exists(file) else None


def _files(app) -> list[str]:
    files: list[str] = []
    functions = [t.fn for t in getattr(app, "tools", {}).values()]
    functions += [r.fn for r in getattr(app, "resources", {}).values()]
    functions += [p.fn for p in getattr(app, "prompts", {}).values()]
    for fn in functions:
        path = _source_file(fn)
        if path and not _framework_file(path) and path not in files:
            files.append(path)
    if functions or getattr(app, "tool_server", False):
        module = _app_module_file(app)
        if module and not _framework_file(module) and module not in files:
            files.insert(0, module)
    return files


def find_pyproject(app) -> Path | None:
    """The pyproject.toml of the project that holds the app's module (None for an installed package)."""
    from ._site import inside_site_packages

    module = _app_module_file(app)
    if not module or inside_site_packages(module):
        return None
    here = Path(module).parent
    for directory in (here, *here.parents):
        candidate = directory / "pyproject.toml"
        if candidate.is_file():
            return candidate
        if (directory / ".git").exists():
            return None
    return None


def lock_path(app) -> Path | None:
    """Where the app's definitions lock lives: tools.lock beside its pyproject.toml."""
    pyproject = find_pyproject(app)
    return pyproject.parent / "tools.lock" if pyproject is not None else None


def _current_digest(app) -> str | None:
    try:
        from .guard import definitions_digest
        from .mcp import definitions

        return definitions_digest(definitions(app))["sha256"]
    except Exception:
        return None


def _prog(app) -> str:
    entry = getattr(app, "cli_entry", None)
    return getattr(entry, "name", None) or getattr(app, "prog", None) or "jongo"


def _texts(app) -> list[dict]:
    """Runtime text the source can't show: argument descriptions in the tools' input schemas."""
    out = []
    for name, tool in sorted(getattr(app, "tools", {}).items()):
        try:
            properties = (tool.input_schema() or {}).get("properties") or {}
        except Exception:
            continue
        file = _source_file(tool.fn)
        line = getattr(getattr(tool.fn, "__code__", None), "co_firstlineno", None)
        for arg, schema in properties.items():
            text = schema.get("description") if isinstance(schema, dict) else None
            if isinstance(text, str):
                out.append({"text": text, "where": f"the description of {name}'s argument {arg}", "file": file,
                            "line": line})
    return out


def config_for(app) -> dict:
    """The engine's configuration for ``app`` (see :mod:`jongo.guard._lint`)."""
    config: dict = {"codes": dict(RULE_CODES), "texts": _texts(app)}
    tool_server = bool(getattr(app, "tool_server", False))
    pyproject = find_pyproject(app)
    module = _app_module_file(app)
    if tool_server and pyproject is not None:
        config["lock"] = {"path": str(pyproject.parent / "tools.lock"), "current": _current_digest(app),
                          "required": True, "file": module, "line": 1, "command": f"{_prog(app)} mcp pin --write"}
    if pyproject is not None and (tool_server or getattr(app, "cli_entry", None) is not None):
        config["pin"] = {"pyproject": str(pyproject), "package": "jongo"}
    if tool_server:
        policy = getattr(app, "policy", None)
        declared = bool(policy is not None and (policy.net or policy.roots or policy.programs))
        strict = getattr(policy, "enforce", "helpers") == "strict"
        config["server"] = {"undeclared": not declared and not strict, "file": module, "line": 1}
    return config


def _relative(path, root) -> str | None:
    if not path:
        return None
    try:
        return str(Path(path).resolve().relative_to(Path(root).resolve()))
    except (ValueError, OSError):
        return str(path)


def lint_app(app) -> dict:
    """The security lints for ``app``: ``{"problems", "warnings", "allowed", "files"}``, plus
    ``"note"`` (:data:`jongo.guard._lint.NOTICE`: the lint is a best-effort aid, not a proof)
    whenever files were linted.

    Each entry is ``{kind: "security", code, rule, message, file, line, hint}`` (allowed ones
    also carry ``reason``). An app with no tools, resources or prompts (and not a tool server)
    is not linted: its files aren't a tool module.

    Example::

        report = lint_app(app)
        [p["code"] for p in report["problems"]]       # e.g. ["J520", "J526"]
    """
    from .guard._lint import NOTICE, lint

    files = _files(app)
    config = config_for(app)
    findings = lint(files, config) if files or config.get("lock") or config.get("pin") or config.get("server") else []
    root = getattr(app, "root", ".")
    report: dict = {"problems": [], "warnings": [], "allowed": [], "files": [_relative(f, root) for f in files]}
    if files:
        report["note"] = NOTICE
    for finding in findings:
        code = RULE_CODES.get(finding["rule"], "J527")
        entry = {"kind": "security", "code": code, "rule": finding["rule"], "message": finding["message"],
                 "file": _relative(finding.get("file"), root), "line": finding.get("line"),
                 "hint": _HINTS.get(code, "").replace("<prog>", _prog(app)) or None}
        if finding.get("allowed"):
            entry["reason"] = finding.get("reason")
            report["allowed"].append(entry)
        elif code in PROBLEM_CODES:
            report["problems"].append(entry)
        else:
            report["warnings"].append(entry)
    for name, upstream in sorted(getattr(app, "upstreams", {}).items()):
        flags = [flag for flag in ("allow_http", "allow_private") if getattr(upstream, flag, False)]
        if flags:
            why = []
            if "allow_http" in flags:
                why.append("plain http sends its credentials unencrypted")
            if "allow_private" in flags:
                why.append("it may reach loopback and private addresses")
            report["warnings"].append({
                "kind": "capability", "name": name, "file": None, "line": None,
                "message": f"the upstream {name} ({upstream.base_url}) sets "
                           f"{' and '.join(f + '=True' for f in flags)}: {'; '.join(why)}",
                "hint": "fine for a local service or a test; an API on the internet wants https and neither flag"})
    return report


def write_lock(app, path=None) -> dict:
    """Write the definitions lock for ``app`` where ``check`` looks for it (the same document as
    ``<prog> mcp pin --write``, from :mod:`jongo.lockfile`)."""
    from .lockfile import pin

    target = Path(path) if path is not None else lock_path(app)
    return pin(app, target, write=True)["lock"]
