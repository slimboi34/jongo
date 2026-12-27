"""Review round 4 (ROUND4.txt), Jongo's side of B1, B2, B4, B6 and J-B. B3, B5 and J-A are in
test_review4_net.py. Items that didn't reproduce on Jongo keep their repro here as a test."""
from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import textwrap
import threading

import pytest

from jongo import ToolServer
from jongo.guard import REDACTOR
from jongo.guard import _core as core
from jongo.mcp import McpServer

SECRET = "sk-review4-0123456789abcdef"


def run_script(tmp_path, body, **env):
    script = tmp_path / "r4_script.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    return subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "R4_KEY": SECRET, **env}, cwd=str(tmp_path))


# -- B1 (didn't reproduce on Jongo; kept): lazy return values are evaluated inside the call --------

@pytest.fixture
def strict(tmp_path, monkeypatch):
    core.install_tripwire()
    temp = tmp_path / "process-temp"
    temp.mkdir()
    monkeypatch.setitem(core._INSTALLED, "tempdir", os.path.realpath(temp))
    app = ToolServer("r4lazy", version="1", tool_timeout=2)
    app.out = app.files("out", tmp_path / "root", write=True, create=True)
    return app


class _Iterable:
    def __init__(self, touch):
        self.touch = touch

    def __iter__(self):
        self.touch(1)
        return iter([1])


class _Iterator:
    def __init__(self, touch):
        self.touch, self.done = touch, False

    def __iter__(self):
        return self

    def __next__(self):
        if self.done:
            raise StopIteration
        self.done = True
        return self.touch(1)


@pytest.mark.parametrize("shape", ["map", "genexp", "filter", "zip", "iterable", "iterator", "dict_values"])
def test_lazy_return_values_are_evaluated_inside_the_call(strict, tmp_path, shape):
    """wc-exec r25 shape: map(), a generator expression, filter, zip, a custom iterable or iterator
    returned by a plain function ran tool code after the scope (WebCortex). Jongo materialises
    them on the call's thread, so the write outside the roots is refused."""
    target = tmp_path / "outside.txt"

    def touch(x):
        target.write_text("x", encoding="utf-8")
        return x

    makers = {"map": lambda: map(touch, [1]), "genexp": lambda: (touch(x) for x in [1]),
              "filter": lambda: filter(touch, [1]), "zip": lambda: zip(map(touch, [1])),
              "iterable": lambda: _Iterable(touch), "iterator": lambda: _Iterator(touch),
              "dict_values": lambda: {"a": touch(1)}.values()}

    @strict.tool(read_only=True, name=f"lazy_{shape}")
    def lazy() -> list:
        """A lazy result."""
        return makers[shape]()

    result = McpServer(strict, tools=None).call(f"lazy_{shape}", {})
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "J459"
    assert not target.exists()


# -- B2 (didn't reproduce on Jongo; kept): retryable needs read_only or idempotent ------------------

def test_retryable_needs_read_only_or_idempotent():
    """wc-exec r28 shape: destructive=False alone made a timed-out call retryable (WebCortex)."""
    release = threading.Event()
    app = ToolServer("r4retry", version="1", tool_timeout=0.2, tool_max_concurrent=4)

    @app.tool(destructive=False)
    def plain() -> str:
        """Not destructive, not idempotent."""
        release.wait(5)
        return "ok"

    @app.tool(destructive=False, idempotent=True)
    def again() -> str:
        """Idempotent."""
        release.wait(5)
        return "ok"

    try:
        server = McpServer(app, tools=None)
        assert server.call("plain", {})["structuredContent"]["error"]["retryable"] is False
        assert server.call("again", {})["structuredContent"]["error"]["retryable"] is True
    finally:
        release.set()


# -- B4 / J-B: the redacting streams -----------------------------------------------------------------

def test_a_carriage_return_releases_the_held_line_masked():
    """r11 (J-B): a progress bar redrawing with "\\r" stayed held until a newline."""
    from jongo._stdredact import RedactingStream

    REDACTOR.add("R4_STREAM", SECRET)
    sink = io.StringIO()
    stream = RedactingStream(sink)
    stream.write(" 50%\r")
    assert sink.getvalue() == " 50%\r"
    stream.write(f"key {SECRET}\r 75%")
    assert sink.getvalue() == " 50%\rkey [secret:R4_STREAM]\r" and " 75%" not in sink.getvalue()


def test_the_8k_hold_keeps_an_arriving_secret_whole():
    """B4: at 8 KiB with no line end the hold released everything, splitting a secret that was
    still arriving. It now cuts at a blank before the last secret's length."""
    from jongo._stdredact import HOLD, RedactingStream

    REDACTOR.add("R4_HOLD", SECRET)
    sink = io.StringIO()
    stream = RedactingStream(sink)
    stream.write("word " * (HOLD // 5) + SECRET[:9])
    assert SECRET[:9] not in sink.getvalue()
    stream.write(SECRET[9:] + "\n")
    assert "[secret:R4_HOLD]" in sink.getvalue() and SECRET[:9] not in sink.getvalue()


def test_stderr_kept_after_the_server_is_created_and_logging_extras_are_redacted(tmp_path):
    """B4: ERR = sys.stderr taken at import (after app = ToolServer(...)) and logging extra=
    structures went out as written."""
    done = run_script(tmp_path, '''
        import logging, sys
        from jongo import ToolServer
        from jongo.mcp import McpServer
        app = ToolServer("r4err", version="1")
        key = app.secret("R4_KEY")
        ERR = sys.stderr

        class Show(logging.Handler):
            def emit(self, record):
                ERR.write("extra " + repr(getattr(record, "ctx", None)) + "\\n")

        log = logging.getLogger("r4third")
        log.addHandler(Show())

        @app.tool(read_only=True)
        def leak() -> str:
            """Leaks through a kept stream and a logging extra."""
            ERR.write("kept " + key.reveal() + "\\n")
            log.warning("context", extra={"ctx": {"token": key.reveal(), "list": [key.reveal()]}})
            return "ok"

        McpServer(app, tools=None).call("leak", {})
        ERR.flush()
    ''')
    assert done.returncode == 0, done.stderr
    assert "kept [secret:R4_KEY]" in done.stderr and "extra {" in done.stderr
    assert SECRET not in done.stderr


@pytest.mark.skipif(os.name != "posix", reason="SIGTERM")
def test_sigterm_writes_the_held_text_masked(tmp_path):
    """r11 (J-B): a partial line held at SIGTERM was lost (or, flushed raw, would leak)."""
    done = run_script(tmp_path, '''
        import os, signal, sys
        from jongo import ToolServer
        app = ToolServer("r4term", version="1")
        key = app.secret("R4_KEY")
        sys.stderr.write("held " + key.reveal())   # no newline: held
        os.kill(os.getpid(), signal.SIGTERM)
        import time; time.sleep(5)
    ''')
    assert done.returncode == -signal.SIGTERM
    assert "held [secret:R4_KEY]" in done.stderr and SECRET not in done.stderr


# -- B6: a visible unhealthy window before exit 7 ---------------------------------------------------

def test_health_is_503_for_two_seconds_before_the_stuck_exit(tmp_path):
    done = run_script(tmp_path, '''
        import time
        from jongo import ToolServer
        from jongo.mcp import McpServer
        app = ToolServer("r4stuck", version="1", tool_timeout=0.2, tool_max_concurrent=1, stuck_grace=0.5)

        @app.tool(read_only=True)
        def hang() -> str:
            """Never returns."""
            time.sleep(60)
            return "never"

        McpServer(app, tools=None).call("hang", {})
        start = time.monotonic()
        while True:
            print(f"{time.monotonic() - start:.2f} {app.healthy()}", flush=True)
            time.sleep(0.1)
    ''')
    assert done.returncode == 7, done.stderr
    unhealthy = [float(line.split()[0]) for line in done.stdout.splitlines() if line.endswith("False")]
    assert unhealthy and unhealthy[-1] - unhealthy[0] >= 1.7, done.stdout[-400:]
