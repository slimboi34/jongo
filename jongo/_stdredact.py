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

A ToolServer installs this when it is created, so a module that keeps ``ERR = sys.stderr``
after ``app = ToolServer(...)`` holds the scrubbing stream. A partial line is held until "\n",
"\r", :data:`HOLD` characters (cut at a blank, keeping the last secret's length held) or exit;
on SIGTERM (POSIX, when nothing else handles it) the held text is written, masked, first.

Not covered, and documented as such (anything below the text streams, or taken before this
ran): ``os.write(1, ...)`` and ``os.write(2, ...)``; ``sys.stdout.buffer`` and
``sys.stderr.buffer``; a duplicate of the descriptors (``os.fdopen(sys.stderr.fileno())``,
``os.dup``); a stream object kept before the ToolServer was created (``ERR = sys.stderr`` above
``app = ToolServer(...)``); C extensions; child processes; a held line of 8 KiB with no blank in
it (released whole: a secret straddling that cut can show in part); and output lost to
``os._exit`` or SIGKILL (Jongo's own exit 7 drains first).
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

    if "\r" in text:  # a carriage return is kept (progress bars); each segment is scrubbed
        return "\r".join(_scrub(part) for part in text.split("\r"))
    if "\x1b" not in text:
        return REDACTOR.scrub(text)
    out, last = [], 0
    for match in _ANSI.finditer(text):  # colour codes survive; the text between them is scrubbed
        out.append(REDACTOR.scrub(text[last:match.start()]))
        out.append(match.group(0))
        last = match.end()
    out.append(REDACTOR.scrub(text[last:]))
    return "".join(out)


_STREAMS: list = []
#: A partial line is held until its newline, this many characters, or exit.
HOLD = 8192


def _hold_cut(pending: str) -> int:
    """Where to cut a held line that reached :data:`HOLD` with no line end: at the last blank
    before its final ``longest secret`` characters, so a secret that is still arriving stays held
    whole. A run of :data:`HOLD` characters with no blank at all is released whole (a secret that
    straddles that cut can show in part: documented)."""
    from .guard import REDACTOR

    keep = min(max(REDACTOR.longest(), 64), HOLD // 2)
    limit = len(pending) - keep
    blank = max(pending.rfind(" ", 0, limit), pending.rfind("\t", 0, limit))
    return blank + 1 if blank >= 0 else len(pending)


class RedactingStream:
    """A text stream that scrubs each line before passing it on. A partial line is held until its
    newline, :data:`HOLD` characters, or exit, and an explicit ``flush()`` doesn't release it: a
    secret written in two pieces with a flush between them is still one line when it is
    scrubbed. Everything else is the wrapped stream's."""

    def __init__(self, stream):
        self._stream = stream
        self._pending = ""
        self._closing = False
        self._lock = threading.Lock()
        _STREAMS.append(self)

    def write(self, text):
        if not isinstance(text, str):
            return self._stream.write(text)
        with self._lock:
            self._pending += text
            if self._closing:
                ready, self._pending = self._pending, ""
            else:
                # A line ends at "\n" or "\r" (a progress bar redraws with "\r": it updates live).
                end = max(self._pending.rfind("\n"), self._pending.rfind("\r")) + 1
                if end:
                    ready, self._pending = self._pending[:end], self._pending[end:]
                else:
                    ready = ""
                if len(self._pending) >= HOLD:
                    cut = _hold_cut(self._pending)
                    ready, self._pending = ready + self._pending[:cut], self._pending[cut:]
                if not ready:
                    return len(text)
        self._stream.write(_scrub(ready))
        return len(text)

    def flush(self):
        """Flush what has been written below; a held partial line stays held (see the class)."""
        with self._lock:
            ready = ""
            if self._closing:
                ready, self._pending = self._pending, ""
        if ready:
            self._stream.write(_scrub(ready))
        self._stream.flush()

    def drain(self):
        """Write the held partial line (scrubbed) and stop holding: called at exit."""
        with self._lock:
            self._closing = True
            ready, self._pending = self._pending, ""
        try:
            if ready:
                self._stream.write(_scrub(ready))
            self._stream.flush()
        except (OSError, ValueError):
            pass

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
                if key in _STANDARD:
                    continue
                if isinstance(value, str):
                    setattr(record, key, _scrub(value))
                elif isinstance(value, (dict, list, tuple)):
                    from .guard import clean

                    setattr(record, key, clean(value))   # extra= fields holding structures
        except Exception:  # a record that can't be formatted is logging's problem, not a leak
            pass
        return record
    factory._jongo_redacting = True
    return factory


def drain() -> None:
    """Release every held partial line, scrubbed (atexit runs this; so does a hard exit)."""
    for stream in list(_STREAMS):
        stream.drain()


def _on_sigterm() -> None:
    """On SIGTERM (a harness stopping the server), write the held text, masked, then die of the
    signal as before. Only when it can be done safely: on POSIX, from the main thread, and when
    nothing else has claimed SIGTERM."""
    import os
    import signal

    if os.name != "posix" or threading.current_thread() is not threading.main_thread():
        return
    try:
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return

        def handler(signum, frame):
            drain()
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGTERM)

        signal.signal(signal.SIGTERM, handler)
    except (ValueError, OSError):
        pass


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
        import atexit

        atexit.register(drain)   # nothing held is lost at exit (and later writes go straight through)
        _on_sigterm()
        previous = logging.getLogRecordFactory()
        if not getattr(previous, "_jongo_redacting", False):
            logging.setLogRecordFactory(_redacting_factory(previous))
        _INSTALLED["done"] = True
