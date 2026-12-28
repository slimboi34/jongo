"""Per-tool limits: a deadline, an output cap, a concurrency cap, and a stdio line cap.

Timings are asserted as bounds well clear of the limits (CI runners are slow), never equality.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time

import pytest

from jongo import Jongo
from jongo.mcp import McpServer
from jongo.testing import run_cli


@pytest.fixture
def app(tmp_path):
    app = Jongo("limits_app", title="Limits", root=tmp_path, tool_timeout=0.3, tool_max_output=1000,
                tool_max_concurrent=3)
    gate = threading.Event()
    app.gate = gate
    app.cancelled_seen = []

    @app.tool(read_only=True)
    def sleepy(seconds: float = 30.0) -> dict:
        """Sleeps."""
        time.sleep(seconds)
        return {"slept": seconds}

    @app.tool(read_only=True)
    def quick() -> dict:
        """Answers at once."""
        return {"ok": True}

    @app.tool(read_only=True, timeout=5)
    def cooperative(ctx) -> dict:
        """Stops when cancelled; reports the time it had."""
        start = ctx.remaining()
        while not ctx.cancelled:
            time.sleep(0.01)
        app.cancelled_seen.append(start)
        return {}

    @app.tool(read_only=True, timeout=5)
    def blocked() -> dict:
        """Waits for the gate."""
        gate.wait(10)
        return {"done": True}

    @app.tool(read_only=True)
    async def async_sleepy() -> dict:
        """Sleeps asynchronously."""
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            app.cancelled_seen.append("async")
            raise
        return {}

    @app.tool(read_only=True)
    def huge(n: int = 5000) -> str:
        """A long string."""
        return "x" * n

    @app.tool(read_only=True, on_overflow="truncate")
    def huge_cut(n: int = 5000) -> str:
        """A long string, cut to fit."""
        return "é" * n

    @app.tool(read_only=True, on_overflow="truncate")
    def rows(n: int = 500) -> list:
        """Many rows, cut to fit."""
        return [{"i": i} for i in range(n)]

    @app.tool(read_only=True, max_output=100_000, timeout=5)
    def roomy(n: int = 5000) -> str:
        """Its own, larger cap."""
        return "y" * n

    @app.resource("limits://big")
    def big_resource() -> str:
        """Too big."""
        return "z" * 5000

    return app


def call(app, name, arguments=None):
    return McpServer(app, tools=None).call(name, arguments or {})


def test_a_long_tool_is_cut_at_its_deadline_and_the_next_call_works(app):
    started = time.perf_counter()
    result = call(app, "sleepy")
    elapsed = time.perf_counter() - started
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "J455"
    assert elapsed < 2.0
    assert call(app, "quick")["structuredContent"] == {"ok": True}
    cli = run_cli(app, ["sleepy"])
    assert (cli.exit_code, cli.json["error"]["code"], cli.json["error"]["retryable"]) == (7, "J455", True)


def test_the_tool_sees_its_deadline_and_cancellation(app):
    app.tools["cooperative"].timeout = 0.3
    result = call(app, "cooperative")
    assert result["structuredContent"]["error"]["code"] == "J455"
    deadline = time.time() + 3
    while not app.cancelled_seen and time.time() < deadline:
        time.sleep(0.01)
    assert app.cancelled_seen and 0 < app.cancelled_seen[0] <= 0.3 + 1e-6


def test_an_async_tool_is_cancelled_by_asyncio(app):
    started = time.perf_counter()
    result = call(app, "async_sleepy")
    assert result["structuredContent"]["error"]["code"] == "J455" and time.perf_counter() - started < 2.0
    deadline = time.time() + 3
    while "async" not in app.cancelled_seen and time.time() < deadline:
        time.sleep(0.01)
    assert "async" in app.cancelled_seen


def test_output_over_the_cap_is_an_error_not_a_cut(app):
    result = call(app, "huge")
    error = result["structuredContent"]["error"]
    assert error["code"] == "J456" and "1000 bytes" in error["message"] and "page it" in error["hint"]
    cli = run_cli(app, ["huge"])
    assert (cli.exit_code, cli.json["error"]["code"]) == (1, "J456")
    # Round 2 (J3): the cap counts the bytes sent, the text and the structured copy: about half for the value.
    assert len(call(app, "huge", {"n": 450})["structuredContent"]["result"]) == 450
    assert call(app, "huge", {"n": 520})["isError"] is True
    assert len(call(app, "roomy")["structuredContent"]["result"]) == 5000


def test_truncation_when_the_tool_opts_in(app):
    result = call(app, "huge_cut")
    text = result["structuredContent"]["result"]
    assert result["_meta"]["jongo/truncated"] is True
    assert len(json.dumps(text, ensure_ascii=False).encode()) <= 1000 and set(text) == {"é"}
    rows = call(app, "rows")
    assert rows["_meta"]["jongo/truncated"] is True and 0 < len(rows["structuredContent"]["result"]) < 500
    cli = run_cli(app, ["rows"])
    assert cli.json["truncated"] is True and cli.exit_code == 0
    assert "truncated" not in run_cli(app, ["rows", "--n", "3"]).json


def test_a_resource_over_the_cap(app):
    reply = McpServer(app, tools=None).handle({"jsonrpc": "2.0", "id": 1, "method": "resources/read",
                                               "params": {"uri": "limits://big"}})
    assert reply["error"]["data"]["code"] == "J456"


def test_too_many_calls_at_once(app):
    threads = [threading.Thread(target=call, args=(app, "blocked")) for _ in range(3)]
    for thread in threads:
        thread.start()
    time.sleep(0.2)
    try:
        refused = call(app, "quick")
        error = refused["structuredContent"]["error"]
        assert (error["code"], error["retryable"]) == ("J457", True)
        assert run_cli(app, ["quick"]).exit_code == 6
    finally:
        app.gate.set()
        for thread in threads:
            thread.join(5)
    assert call(app, "quick")["structuredContent"] == {"ok": True}


def test_abandoned_calls_hold_their_slots_until_they_return(app):
    app.tools["blocked"].timeout = 0.2
    for _ in range(3):
        assert call(app, "blocked")["structuredContent"]["error"]["code"] == "J455"
    assert call(app, "quick")["structuredContent"]["error"]["code"] == "J457"
    app.gate.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        if not call(app, "quick")["isError"]:
            break
        time.sleep(0.05)
    else:
        pytest.fail("the slots never came back")


def test_limits_are_validated(tmp_path):
    app = Jongo("limits_bad", root=tmp_path)
    for options in ({"timeout": 0}, {"timeout": True}, {"max_output": 0}, {"max_output": 1.5},
                    {"on_overflow": "drop"}):
        with pytest.raises(Exception) as caught:
            app.tool(read_only=True, **options)(lambda: None)
        assert caught.value.code == "J423", options
    with pytest.raises(ValueError):
        Jongo("limits_bad2", root=tmp_path, tool_timeout=-1)


def test_no_limits_when_the_app_says_none(tmp_path):
    app = Jongo("limits_none", root=tmp_path, tool_timeout=None, tool_max_output=None, tool_max_concurrent=None)

    @app.tool(read_only=True)
    def big() -> str:
        """Big."""
        return "q" * 2_000_000

    assert len(call(app, "big")["structuredContent"]["result"]) == 2_000_000


# ------------------------------------------------------------------- stdio, a real process --

SERVER = '''
import time
from jongo import Jongo
app = Jongo(__name__, title="limits", tool_timeout=0.5)

@app.tool(read_only=True)
def huge(mb: int = 50) -> str:
    """Returns a very large string."""
    return "x" * (mb * 1024 * 1024)

@app.tool(read_only=True)
def sleepy() -> dict:
    """Sleeps."""
    time.sleep(30)
    return {}

@app.tool(read_only=True)
def quick() -> dict:
    """Quick."""
    return {"ok": True}
'''


def _stdio(tmp_path, payload: bytes, timeout=60):
    (tmp_path / "app.py").write_text(SERVER, encoding="utf-8")
    script = ("import json, subprocess, sys\n"
              "p = subprocess.run([sys.executable, '-m', 'jongo', 'mcp', 'serve', 'app.py'], input=sys.stdin.buffer.read(),"
              " capture_output=True)\n"
              "try:\n    import resource\n    usage = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss\n"
              "except ImportError:\n    usage = 0\n"   # Windows
              "sys.stdout.buffer.write(json.dumps({'rss': usage, 'out': p.stdout.decode('utf-8', 'replace')}).encode())\n")
    done = subprocess.run([sys.executable, "-c", script], input=payload, capture_output=True, cwd=tmp_path,
                          timeout=timeout)
    data = json.loads(done.stdout)
    rss = data["rss"] if sys.platform == "darwin" else data["rss"] * 1024
    return [json.loads(line) for line in data["out"].splitlines() if line.strip()], rss


def _msg(pid, method, params):
    return (json.dumps({"jsonrpc": "2.0", "id": pid, "method": method, "params": params}) + "\n").encode()


INIT = _msg(0, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                              "clientInfo": {"name": "t", "version": "0"}})


@pytest.mark.skipif(os.name == "nt", reason="resource.getrusage is POSIX")
def test_a_50_mb_result_is_refused_within_a_memory_bound(tmp_path):
    payload = INIT + _msg(1, "tools/call", {"name": "huge", "arguments": {"mb": 50}}) + \
        _msg(2, "tools/call", {"name": "quick", "arguments": {}})
    replies, rss = _stdio(tmp_path, payload)
    by_id = {r["id"]: r for r in replies}
    assert by_id[1]["result"]["structuredContent"]["error"]["code"] == "J456"
    assert by_id[2]["result"]["structuredContent"] == {"ok": True}
    assert max(len(json.dumps(r)) for r in replies) < 10_000  # nothing near 50 MB went out
    assert rss < 220 * 1024 * 1024, rss  # the 50 MB string itself, not 100 MB of JSON besides


def test_a_slow_tool_over_stdio_and_the_next_call(tmp_path):
    payload = INIT + _msg(1, "tools/call", {"name": "sleepy", "arguments": {}}) + \
        _msg(2, "tools/call", {"name": "quick", "arguments": {}})
    started = time.perf_counter()
    replies, _ = _stdio(tmp_path, payload)
    by_id = {r["id"]: r for r in replies}
    assert by_id[1]["result"]["structuredContent"]["error"]["code"] == "J455"
    assert by_id[2]["result"]["structuredContent"] == {"ok": True}
    assert time.perf_counter() - started < 15  # the process exits; the sleeping thread is a daemon


def test_an_over_long_stdio_line_is_refused_and_the_server_keeps_answering():
    import io

    from jongo.mcp import serve_stdio

    app = Jongo("limits_line", title="t")

    @app.tool(read_only=True)
    def quick() -> dict:
        """Quick."""
        return {"ok": True}

    long_line = b'{"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {"pad": "' + b"a" * 5000 + b'"}}\n'
    exact = _msg(3, "tools/call", {"name": "quick", "arguments": {}})
    stdin = io.BytesIO(INIT + long_line + exact)
    out = io.BytesIO()
    serve_stdio(McpServer(app, tools=None), stdin, out, workers=0, max_line=len(exact) - 1)
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    assert replies[1]["error"]["code"] == -32700 and replies[1]["error"]["data"]["code"] == "J458"
    assert replies[2]["id"] == 3 and replies[2]["result"]["structuredContent"] == {"ok": True}
