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

``"-"`` (stderr) never blocks a call: records go to a writer thread through a bounded queue,
and when stderr isn't being read (a pipe nobody drains) further records are dropped and
counted; the count is written to stderr when the writer gets through again, and ``doctor``
reports it. For complete records, give a file path.
"""
from __future__ import annotations

import atexit
import json
import os
import queue
import sys
import threading
import time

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
        return "timeout_still_running" if error.get("still_running") else "timeout"
    if code == "J438":
        return "cancelled"
    if code in _REFUSED:
        return "refused"
    return "error"


class _StderrWriter:
    """Writes audit lines to stderr from a thread of its own, so a call never waits on stderr."""

    def __init__(self, capacity: int = 10_000):
        self.queue: queue.Queue = queue.Queue(capacity)
        self.dropped = 0          # since the last note
        self.dropped_total = 0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, daemon=True, name="jongo-audit-writer")
        self._thread.start()
        atexit.register(self.flush, 1.0)

    def put(self, line: bytes) -> bool:
        try:
            self.queue.put_nowait(line)
            return True
        except queue.Full:
            with self._lock:
                self.dropped += 1
                self.dropped_total += 1
            return False

    def _fd(self) -> int:
        stream = sys.__stderr__ or sys.stderr
        try:
            return stream.fileno()
        except (AttributeError, OSError, ValueError):
            return 2

    def _write(self, data: bytes) -> None:
        from .guard import trusted

        with trusted():  # the framework's own write, never the tool's
            fd = self._fd()
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]

    def _drain(self) -> None:
        while True:
            line = self.queue.get()
            try:
                self._write(line)
            except (OSError, ValueError):
                pass
            finally:
                self.queue.task_done()
            with self._lock:
                dropped, self.dropped = self.dropped, 0
            if dropped:
                try:
                    self._write(f"jongo: {dropped} audit record(s) dropped: stderr wasn't being read (give "
                                "--audit-log a file path for complete records)\n".encode())
                except (OSError, ValueError):
                    pass

    def flush(self, timeout: float = 1.0) -> None:
        """Wait (at most ``timeout`` seconds) for the queued records to be written."""
        deadline = time.monotonic() + timeout
        while self.queue.unfinished_tasks and time.monotonic() < deadline and self._thread.is_alive():
            time.sleep(0.005)


class AuditLog:
    """An append-only JSONL sink: a file path, ``"-"`` (stderr, through a non-blocking writer),
    or None (off)."""

    def __init__(self, path):
        self.path = None if path is None else ("-" if str(path) == "-" else os.path.abspath(os.path.expanduser(
            os.fspath(path))))
        self._fd: int | None = None
        self._lock = threading.Lock()
        #: Why the sink failed (for doctor), or None.
        self.failed: str | None = None
        self._reported = False
        self.records = 0
        self._stderr: _StderrWriter | None = None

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
        if self.path == "-":
            with self._lock:
                if self._stderr is None:
                    self._stderr = _StderrWriter()
            if self._stderr.put(line):
                self.records += 1
                return True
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
        if self._stderr is not None and self._stderr.dropped_total:
            out.append(f"{self._stderr.dropped_total} audit record(s) were dropped because stderr wasn't being read; "
                       "give --audit-log a file path for complete records")
        if self.path and self.path != "-" and os.path.exists(self.path) and os.name != "nt":
            mode = os.stat(self.path).st_mode & 0o777
            if mode & 0o077:
                out.append(f"the audit log {self.path} is readable or writable by others (mode {mode:o}; want 600)")
        return out

    @property
    def dropped(self) -> int:
        """Records dropped because stderr wasn't being read (``"-"`` only)."""
        return self._stderr.dropped_total if self._stderr is not None else 0

    def flush(self, timeout: float = 1.0) -> None:
        """Wait (at most ``timeout`` seconds) until the queued ``"-"`` records are written."""
        if self._stderr is not None:
            self._stderr.flush(timeout)

    def close(self) -> None:
        self.flush()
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
