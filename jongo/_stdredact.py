"""Redacted stderr for tool servers (review round 1, D2).

A tool server's results, errors and notifications already pass through the redactor. What tool
code writes itself (``print()``, ``print(..., file=sys.stderr)``, a library's warning, a logging
call) went out as written: a secret in it reached the harness's log. :func:`install` (called
once, by the first tool call of a tool server) closes that:

* ``sys.stderr`` and ``sys.stdout`` (and ``sys.__stderr__``/``sys.__stdout__``) become
  :class:`RedactingStream` objects: each complete line is scrubbed (registered secrets,
  credential patterns, invisible characters) before it is written; ANSI colour codes are kept.
  On stdio and in the CLI, where ``sys.stdout`` already points at stderr, it points at the
  scrubbing stderr; the protocol and the CLI envelope use descriptors of their own.
* every logging record is scrubbed when it is made: its message (formatted then), its traceback
  and stack text, and its string ``extra`` fields.

Not covered, and documented as such: a C extension or a subprocess writing to file descriptor
2 directly, and ``sys.stderr.buffer`` (bytes written below the text layer).
"""
from __future__ import annotations

import logging
import re
import sys
import threading

__all__ = ["install", "RedactingStream"]

_INSTALLED = {"done": False}
_LOCK = threading.Lock()
_ANSI = re.compile(r"\x1b\[[0-9;]{0,32}[A-Za-z]")
_STANDARD = set(vars(logging.LogRecord("x", 0, "x", 0, "x", None, None))) | {"message", "asctime"}


def _scrub(text: str) -> str:
    from .guard import REDACTOR

    if "\x1b" not in text:
        return REDACTOR.scrub(text)
    out, last = [], 0
    for match in _ANSI.finditer(text):  # colour codes survive; the text between them is scrubbed
        out.append(REDACTOR.scrub(text[last:match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(REDACTOR.scrub(text[last:]))
    return "".join(out)


class RedactingStream:
    """A text stream that scrubs each line before passing it on (a partial line waits for its
    newline, a flush, or 64 KiB). Everything else is the wrapped stream's."""

    def __init__(self, stream):
        self._stream = stream
        self._pending = ""
        self._lock = threading.Lock()

    def write(self, text):
        if not isinstance(text, str):
            return self._stream.write(text)
        with self._lock:
            self._pending += text
            if "\n" not in self._pending and len(self._pending) < 65536:
                return len(text)
            head, newline, tail = self._pending.rpartition("\n")
            if newline:
                ready, self._pending = head + newline, tail
            else:
                ready, self._pending = self._pending, ""
        self._stream.write(_scrub(ready))
        return len(text)

    def flush(self):
        with self._lock:
            ready, self._pending = self._pending, ""
        if ready:
            self._stream.write(_scrub(ready))
        self._stream.flush()

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    @property
    def wrapped(self):
        return self._stream

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _redacting_factory(previous):
    def factory(*args, **kwargs):
        record = previous(*args, **kwargs)
        try:
            record.msg = _scrub(record.getMessage())
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = _scrub(record.exc_text)
            if record.stack_info:
                record.stack_info = _scrub(record.stack_info)
            for key, value in list(vars(record).items()):
                if key not in _STANDARD and isinstance(value, str):
                    setattr(record, key, _scrub(value))
        except Exception:  # a record that can't be formatted is logging's problem, not a leak
            pass
        return record
    factory._jongo_redacting = True
    return factory


def install() -> None:
    """Scrub stderr and every logging record from now on (idempotent; for tool servers)."""
    if _INSTALLED["done"]:
        return
    with _LOCK:
        if _INSTALLED["done"]:
            return
        original = sys.stderr
        if not isinstance(sys.stderr, RedactingStream) and sys.stderr is not None:
            sys.stderr = RedactingStream(sys.stderr)
        # print() goes to sys.stdout: on stdio and in the CLI that is (a name for) stderr, set before
        # this ran; over HTTP it is the real stdout. Either way it is scrubbed from now on.
        if sys.stdout is original and original is not None:
            sys.stdout = sys.stderr
        elif sys.stdout is not None and not isinstance(sys.stdout, RedactingStream):
            sys.stdout = RedactingStream(sys.stdout)
        for name, current in (("__stderr__", sys.stderr), ("__stdout__", sys.stdout)):
            raw = getattr(sys, name, None)
            if raw is not None and not isinstance(raw, RedactingStream):
                setattr(sys, name, current if getattr(current, "wrapped", None) is raw else RedactingStream(raw))
        previous = logging.getLogRecordFactory()
        if not getattr(previous, "_jongo_redacting", False):
            logging.setLogRecordFactory(_redacting_factory(previous))
        _INSTALLED["done"] = True
