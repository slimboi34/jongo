"""Capability guards for tool servers: the helpers that do the dangerous parts.

    from jongo import ToolServer
    app = ToolServer("acme")
    token = app.secret("ACME_API_TOKEN")
    acme = app.upstream("acme", "https://api.acme.com/v1", bearer=token)
    data = app.files("data", "~/acme-data")

The checks live in :mod:`jongo.guard._core`, which is framework-neutral and byte-identical in
WebCortex (a test pins its sha256). This package re-exports it and maps its refusals, which
carry a ``(kind, reason)``, to Jongo's codes (:data:`CODES`) with a hint that names the
declaration to add.
"""
from __future__ import annotations

import contextvars

from ._core import (  # noqa: F401
    CORE_VERSION, KINDS, REDACTOR, Completed, GuardError, HttpClient, Origin, Policy, Program, Redactor, Response,
    Root, Secret, Upstream, after_options, audit_record, canonical_json, classify_ip, deadline_scope,
    definitions_digest, redact, refuse_options, remaining, run_program, scope, sqlite_readonly, strip_invisible,
    trusted, upstream_log, validate_audit, vet_url,
)

__all__ = ["GuardError", "Secret", "Upstream", "Root", "Program", "Completed", "Response", "Policy", "Origin",
           "strip_invisible", "redact", "sqlite_readonly", "untrusted", "scope", "trusted", "after_options",
           "refuse_options", "CODES", "to_error", "error_fields", "clean"]

#: ``(kind, reason)`` -> Jongo code. A pair not listed falls back to its kind's generic code.
CODES = {
    ("net", "origin_not_allowed"): "J441", ("net", "scheme_not_allowed"): "J441", ("net", "userinfo"): "J441",
    ("net", "url_invalid"): "J441", ("net", "host_invalid"): "J441", ("net", "control_character"): "J441",
    ("net", "backslash"): "J441", ("net", "origin_invalid"): "J441",
    ("net", "ip_shorthand"): "J442", ("net", "address_refused"): "J442",
    ("net", "redirect_refused"): "J443",
    ("net", "response_too_large"): "J444",
    ("net", "unreachable"): "J445", ("net", "timeout"): "J445", ("net", "tls_failed"): "J445",
    ("net", "upstream_status"): "J446", ("net", "upstream_invalid"): "J446",
    ("fs", "path_refused"): "J447", ("policy", "path_invalid"): "J447", ("fs", "root_invalid"): "J440",
    ("fs", "symlink"): "J448", ("fs", "special_file"): "J448",
    ("fs", "too_large"): "J449",
    ("fs", "read_only"): "J450",
    ("fs", "not_found"): "J460",
    ("proc", "shell_string"): "J451", ("proc", "not_declared"): "J451", ("proc", "not_found"): "J451",
    ("proc", "argument_invalid"): "J451",
    ("proc", "timeout"): "J452", ("proc", "output_too_large"): "J452",
    ("secret", "missing"): "J453", ("secret", "too_short"): "J453", ("secret", "placeholder"): "J453",
    ("secret", "name_invalid"): "J453", ("secret", "not_a_secret"): "J453",
    ("secret", "file_permissions"): "J454",
    ("limit", "timeout"): "J455",
    ("limit", "output_too_large"): "J456",
    ("limit", "concurrency"): "J457",
    ("limit", "input_too_large"): "J458",
    ("policy", "tripwire"): "J459",
}
_GENERIC = {"net": "J441", "fs": "J447", "proc": "J451", "secret": "J453", "limit": "J458", "policy": "J440"}

#: The HTTP-style status each code carries (the CLI's exit status follows from the code).
STATUS = {"J440": 403, "J441": 403, "J442": 403, "J443": 403, "J444": 502, "J445": 504, "J446": 502, "J447": 403,
          "J448": 403, "J449": 413, "J450": 403, "J451": 403, "J452": 504, "J453": 500, "J454": 500, "J455": 504,
          "J456": 413, "J457": 429, "J458": 413, "J459": 403, "J460": 404}


def code_for(error: GuardError) -> str:
    """The Jongo code for a guard refusal."""
    return CODES.get((error.kind, error.reason)) or _GENERIC.get(error.kind, "J440")


def _hint(error: GuardError, code: str) -> str | None:
    """One line naming the declaration that would allow it (principle P2), where one exists."""
    detail = error.detail
    if code == "J441":
        origin = detail.get("origin")
        if error.reason == "origin_not_allowed" and origin:
            scheme, _, rest = origin.partition("://")
            host, _, port = rest.rpartition(":")
            default = "443" if scheme == "https" else "80"
            shown = f"{scheme}://{host}" + ("" if port == default else f":{port}")
            return f'declare it: app.upstream("name", "{shown}") and call it through the returned upstream'
        if error.reason == "scheme_not_allowed":
            return "use https, or declare the upstream with allow_http=True"
    if code == "J442" and detail.get("class") not in (None, "metadata", "multicast", "reserved"):
        return "for a local service, declare the upstream with allow_private=True"
    if code == "J450":
        root = detail.get("root")
        return f'declare the root with write=True: app.files("{root}", ..., write=True)' if root else None
    if code == "J451" and error.reason == "not_declared":
        program = detail.get("program") or "name"
        return f'declare it: {program.replace("-", "_")} = app.program("{program}"), then .run(...) with a list'
    if code == "J451" and error.reason == "shell_string":
        return "pass a list of arguments: program.run(\"log\", \"-n\", \"5\"); there is no shell"
    if code == "J453":
        name = detail.get("secret")
        return f"set {name} (or {name}_FILE) where the server runs" if name else None
    if code == "J448" and error.reason == "symlink":
        return "use the real file, or declare the root with symlinks=True to follow links that stay inside"
    return None


def error_fields(error: GuardError) -> dict:
    """The error dict fields for a guard refusal: code, message, hint, status, capability, retryable."""
    from ..errors import hint_for

    code = code_for(error)
    out = {"code": code, "type": "GuardError", "message": error.message,
           "hint": _hint(error, code) or hint_for(code), "status": STATUS.get(code, 403), "capability": error.kind,
           "reason": error.reason}
    retryable = error.retryable
    if retryable is None:
        retryable = code in ("J445", "J455", "J457") or (code == "J452" and error.reason == "timeout")
    out["retryable"] = bool(retryable)
    status = error.detail.get("status")
    if code == "J446" and isinstance(status, int):
        out["upstream_status"] = status
    retry_after = error.detail.get("retry_after")
    if isinstance(retry_after, int) and retry_after > 0:
        out["retry_after"] = retry_after
    return out


def to_error(error: GuardError):
    """A :class:`jongo.errors.JongoError` carrying the guard refusal's code and hint."""
    from ..errors import JongoError

    fields = error_fields(error)
    converted = JongoError(fields["message"], code=fields["code"], hint=fields["hint"])
    converted.guard = error
    return converted


# ------------------------------------------------------------------------ outgoing text --

_UNTRUSTED = contextvars.ContextVar("jongo_untrusted", default=None)


def clean(value):
    """``value`` with every string stripped of invisible characters and redacted (registered
    secrets, credential patterns): what every text leaving a tool, resource or prompt passes
    through. Containers (dict, list, tuple) are copied at any depth: the walk is iterative, so
    no nesting is too deep to clean (a depth cut-off once let a secret through)."""
    scrub = REDACTOR.scrub
    if isinstance(value, str):
        return scrub(value)
    if not isinstance(value, (dict, list, tuple)):
        return value
    holder: list = [None]
    tuples: list = []
    stack: list = [(value, holder, 0)]
    while stack:
        node, parent, key = stack.pop()
        if isinstance(node, str):
            parent[key] = scrub(node)
        elif isinstance(node, dict):
            copy: dict = {}
            parent[key] = copy
            for k, v in node.items():
                k = scrub(k) if isinstance(k, str) else k
                copy[k] = None
                stack.append((v, copy, k))
        elif isinstance(node, (list, tuple)):
            items = [None] * len(node)
            parent[key] = items
            stack.extend((v, items, i) for i, v in enumerate(node))
            if isinstance(node, tuple):
                tuples.append((parent, key, items))
        else:
            parent[key] = node
    for parent, key, items in reversed(tuples):  # innermost first: a tuple holds its finished items
        parent[key] = tuple(items)
    return holder[0]


def untrusted(value):
    """Mark this call's result as untrusted (content from outside the server's control), at run
    time, for a tool that isn't declared ``untrusted=True``. Returns ``value``."""
    box = _UNTRUSTED.get()
    if box is not None:
        box["untrusted"] = True
    return value
