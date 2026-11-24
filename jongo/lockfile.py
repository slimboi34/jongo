"""The definitions lock: ``tools.lock``, the "agent-defs-v1" digest of what the server offers.

    acme mcp pin --write            # writes tools.lock (commit it; review its diff in pull requests)
    acme mcp verify                 # exit 0, or 8 (J472) naming what changed
    acme mcp install --client claude-code --lock tools.lock --write   # the entry refuses to start on a change

A client that pins the digest (``mcp serve --expect-digest sha256:...``, which ``install --lock``
writes into the entry) won't start a server whose tool descriptions, schemas or annotations
have changed since the user installed it: a rug pull needs the user to install again. The lock
holds a hash per tool, resource and prompt, and per hashed field, so ``verify`` can say what
changed; never a secret, never a value.
"""
from __future__ import annotations

import json
from pathlib import Path

from .guard import definitions_digest
from .guard._core import _sha

__all__ = ["lock_document", "pin", "verify"]

_FIELDS = {"tools": ("name", "title", "description", "inputSchema", "outputSchema", "annotations"),
           "resources": ("uri", "uriTemplate", "name", "title", "description", "mimeType"),
           "prompts": ("name", "title", "description", "arguments")}


def _key(kind: str, item: dict) -> str:
    return item.get("uri") or item.get("uriTemplate") if kind == "resources" else item["name"]


def lock_document(app) -> dict:
    """The lock for ``app``: the digest, a hash per item and per hashed field, and the package."""
    from .mcp import definitions

    definitions_ = definitions(app)
    digest = definitions_digest(definitions_)
    fields: dict = {}
    for kind, keys in _FIELDS.items():
        fields[kind] = {_key(kind, item): {k: _sha(item[k]) for k in keys if item.get(k) is not None}
                        for item in definitions_.get(kind) or []}
    package = getattr(app, "package", None) or {"name": getattr(app, "name", None),
                                                "version": getattr(app, "version", None)}
    return {"algorithm": digest["algorithm"], "sha256": digest["sha256"], "tools": digest["tools"],
            "resources": digest["resources"], "prompts": digest["prompts"], "fields": fields,
            "instructions": _sha(definitions_.get("instructions")) if definitions_.get("instructions") else None,
            "package": package}


def pin(app, file="tools.lock", *, write: bool = False) -> dict:
    """``mcp pin``: the lock document, written to ``file`` when ``write``."""
    document = lock_document(app)
    if write:
        Path(file).write_text(json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n",
                              encoding="utf-8", newline="\n")
    return {"file": str(file), "written": bool(write), "sha256": document["sha256"], "lock": document}


def verify(app, file="tools.lock") -> dict:
    """``mcp verify``: ``{"ok": True}``, or ``{"ok": False, "code": "J472", "message", "changed"}``."""
    path = Path(file)
    try:
        locked = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"ok": False, "code": "J472", "message": f"{file} doesn't exist; write it with `mcp pin --write`",
                "changed": None}
    except (OSError, ValueError) as exc:
        return {"ok": False, "code": "J472", "message": f"{file} can't be read: {exc}", "changed": None}
    current = lock_document(app)
    if locked.get("sha256") == current["sha256"]:
        return {"ok": True, "sha256": current["sha256"]}
    changed: dict = {}
    for kind in _FIELDS:
        old, new = locked.get(kind) or {}, current[kind]
        entry = {"added": sorted(set(new) - set(old)), "removed": sorted(set(old) - set(new)), "changed": {}}
        old_fields = (locked.get("fields") or {}).get(kind) or {}
        for key in sorted(set(old) & set(new)):
            if old[key] != new[key]:
                before, after = old_fields.get(key) or {}, current["fields"][kind].get(key) or {}
                entry["changed"][key] = sorted(f for f in set(before) | set(after) if before.get(f) != after.get(f)) \
                    or ["(fields unknown: the lock has no per-field hashes)"]
        if entry["added"] or entry["removed"] or entry["changed"]:
            changed[kind] = entry
    if locked.get("instructions") != current["instructions"]:
        changed["instructions"] = True
    parts = []
    for kind, entry in changed.items():
        if kind == "instructions":
            parts.append("the instructions")
            continue
        parts += [f"{kind[:-1]} {k} added" for k in entry["added"]]
        parts += [f"{kind[:-1]} {k} removed" for k in entry["removed"]]
        parts += [f"{kind[:-1]} {k}: {', '.join(v)}" for k, v in entry["changed"].items()]
    return {"ok": False, "code": "J472", "message": f"the definitions differ from {file}: " + ("; ".join(parts)
                                                                                           or "the digest"),
            "changed": changed, "sha256": current["sha256"], "locked": locked.get("sha256")}
