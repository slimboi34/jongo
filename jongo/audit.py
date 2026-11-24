"""The audit log: one JSON line per tool call, resource read and prompt, for "what did the agent do
with my credentials" (contract 10.6).

    acme mcp serve --audit-log ~/.local/state/acme/audit.jsonl     # or JONGO_AUDIT_LOG, or "-" for stderr
    ToolServer("acme", audit="~/.local/state/acme/audit.jsonl")

Each record carries the tool, who called it and over which surface, a sha256 of the arguments
and their keys (their values only for a tool declared ``audit_args="redacted"``, redacted and
cut), the outcome and its code, the duration, the size of the output and the upstream requests
made during the call. Never a secret value, never a result body. The file is created 0600 and
appended with O_APPEND, one write per record, so records from concurrent calls never interleave
(on POSIX; on Windows give each process its own log). A sink that fails never fails the call: it
is reported once on stderr, and by ``doctor``.
"""
from __future__ import annotations

import json
import os
import sys
import threading

__all__ = ["AuditLog", "audit_log_for", "outcome_of"]

#: Codes that mean "refused before or by a guard" rather than "ran and failed".
_REFUSED = {"J208", "J209", "J213", "J403", "J404", "J411", "J421", "J424", "J429", "J440", "J441", "J442", "J443",
            "J447", "J448", "J450", "J451", "J453", "J454", "J457", "J458", "J459", "J460", "J470", "J471", "J472"}


def outcome_of(error: dict | None) -> str:
    """The audit outcome for a call's error dict (None: ``"ok"``)."""
    if not error:
        return "ok"
    code = error.get("code")
    if code == "J455":
        return "timeout"
    if code == "J431":
        return "cancelled"
    if code in _REFUSED:
        return "refused"
    return "error"


class AuditLog:
    """An append-only JSONL sink: a file path, ``"-"`` (stderr), or None (off)."""

    def __init__(self, path):
        self.path = None if path is None else ("-" if str(path) == "-" else os.path.abspath(os.path.expanduser(
            os.fspath(path))))
        self._fd: int | None = None
        self._lock = threading.Lock()
        #: Why the sink failed (for doctor), or None.
        self.failed: str | None = None
        self._reported = False
        self.records = 0

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def _open(self) -> int:
        if self._fd is not None:
            return self._fd
        if self.path == "-":
            self._fd = sys.stderr.fileno() if hasattr(sys.stderr, "fileno") else 2
            return self._fd
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, mode=0o700, exist_ok=True)
        self._fd = os.open(self.path, flags, 0o600)
        return self._fd

    def record(self, record: dict) -> bool:
        """Append one record. Returns whether it was written; never raises."""
        if self.path is None:
            return False
        try:
            line = (json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str) + "\n").encode("utf-8")
        except (TypeError, ValueError) as exc:
            self._fail(f"a record couldn't be encoded: {type(exc).__name__}")
            return False
        try:
            from .guard import trusted

            with self._lock, trusted():  # the log is the framework's own write, never the tool's
                fd = self._open()
                written = os.write(fd, line)
                if written != len(line):  # a short write: finish it (rare, and not atomic any more)
                    view = memoryview(line)[written:]
                    while view:
                        view = view[os.write(fd, view):]
            self.records += 1
            return True
        except (OSError, ValueError) as exc:
            self._fail(f"{type(exc).__name__}: {getattr(exc, 'strerror', None) or exc}")
            return False

    def _fail(self, reason: str) -> None:
        self.failed = reason
        if not self._reported:
            self._reported = True
            try:
                sys.stderr.write(f"jongo: the audit log {self.path} is failing ({reason}); calls go on unrecorded\n")
                sys.stderr.flush()
            except (OSError, ValueError):
                pass

    def problems(self) -> list[str]:
        """What doctor reports: a failing sink, a file that others can read."""
        out = []
        if self.failed:
            out.append(f"the audit log is failing: {self.failed}")
        if self.path and self.path != "-" and os.path.exists(self.path) and os.name != "nt":
            mode = os.stat(self.path).st_mode & 0o777
            if mode & 0o077:
                out.append(f"the audit log {self.path} is readable or writable by others (mode {mode:o}; want 600)")
        return out

    def close(self) -> None:
        with self._lock:
            if self._fd is not None and self.path != "-":
                try:
                    os.close(self._fd)
                except OSError:
                    pass
            self._fd = None


def audit_log_for(app) -> AuditLog | None:
    """The app's audit log: set by ``mcp serve --audit-log``, ``ToolServer(audit=...)``, or
    ``JONGO_AUDIT_LOG`` (read once). None when auditing is off."""
    log = getattr(app, "_audit_log", None)
    if log is None:
        path = os.environ.get("JONGO_AUDIT_LOG")
        log = AuditLog(path or None)
        app._audit_log = log
    return log if log.enabled else None
