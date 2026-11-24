"""A server whose stderr nobody reads keeps answering (the "stderr pipe" DoS WebCortex's HTTP fuzz found).

Before: `jongo dev` logged every request to stderr with a blocking write; once a pipe nobody
drained was full (about 64 KB), every request that logged blocked, and the server stopped
answering. Now log records go through a bounded queue to a writer thread (dropped and counted
when the stream isn't read), and lines a stranger can cause are rate-limited per kind.
"""
from __future__ import annotations

import http.client
import json
import logging
import socket
import subprocess
import sys
import threading
import time

import pytest

from jongo import log as jlog
from standalone_helpers import install_fake

TOKEN = "mcp-bearer-0123456789abcdefghij"
FLOOD = 3000


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_listening(port: int, seconds: float = 20) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            socket.create_connection(("127.0.0.1", port), 0.2).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError("the server never listened")


def _flood(port: int, requests: list, threads: int = 8) -> None:
    def worker(chunk):
        for method, path, headers, body in chunk:
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
                connection.request(method, path, body=body, headers=headers)
                connection.getresponse().read()
                connection.close()
            except OSError:
                pass
    pool = [threading.Thread(target=worker, args=(requests[i::threads],), daemon=True) for i in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join(120)


def _timed(port, method, path, headers=None, body=None):
    started = time.perf_counter()
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    status = connection.getresponse().status
    connection.close()
    return status, time.perf_counter() - started


APP = '''
from jongo import Jongo
from jongo.html import p
app = Jongo(__name__, title="web")

@app.page("/")
def home():
    return p("hi")

@app.tool(read_only=True)
def ping() -> str:
    """Ping."""
    return "pong"

app.mcp()
'''

LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
JSON = {"Content-Type": "application/json", "Accept": "application/json"}


@pytest.mark.parametrize("command", ["dev", "run"])
def test_a_web_server_with_an_unread_stderr_keeps_answering(tmp_path, command):
    (tmp_path / "app.py").write_text(APP, encoding="utf-8")
    port = _free_port()
    argv = [sys.executable, "-m", "jongo", command, "app.py", "--port", str(port)]
    if command == "dev":
        argv.append("--no-reload")
    import os

    process = subprocess.Popen(argv, cwd=tmp_path, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env={**os.environ, "JONGO_MCP_TOKEN": TOKEN})
    try:
        _wait_listening(port)
        _flood(port, [("GET", f"/missing-{i}", {}, None) if i % 3 == 0 else
                      ("POST", "/_jongo/mcp", JSON, LIST) if i % 3 == 1 else
                      ("POST", "/_jongo/mcp", {**JSON, "Authorization": "Bearer wrong-token-0123456789"}, LIST)
                      for i in range(FLOOD)])
        status, took = _timed(port, "GET", "/")
        assert status == 200 and took < 5
        status, took = _timed(port, "POST", "/_jongo/mcp", {**JSON, "Authorization": f"Bearer {TOKEN}"}, LIST)
        assert status == 200 and took < 5
    finally:
        process.kill()
        process.wait()


def test_a_tool_server_with_an_unread_stderr_keeps_answering(tmp_path):
    found = install_fake(tmp_path / "acme")
    env = {**found["env"], "ACME_API_TOKEN": "sk-fake-0123456789abcdef", "ACME_DATA": str(tmp_path),
           "ACME_MCP_TOKEN": TOKEN}
    port = _free_port()
    process = subprocess.Popen([*found["argv"], "mcp", "serve", "--http", "--port", str(port), "--token-env",
                                "ACME_MCP_TOKEN"], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_listening(port)
        auth = {**JSON, "Authorization": f"Bearer {TOKEN}"}
        _flood(port, [("POST", "/mcp", JSON, LIST) if i % 5 == 0 else
                      ("POST", "/mcp", {**JSON, "Host": "evil.example"}, LIST) if i % 5 == 1 else
                      ("POST", "/mcp", {**auth, "Origin": "https://evil.example"}, LIST) if i % 5 == 2 else
                      ("GET", "/nope", {}, None) if i % 5 == 3 else
                      ("POST", "/mcp", auth, json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                         "params": {"name": "leak", "arguments": {}}}))
                      for i in range(FLOOD)])
        status, took = _timed(port, "POST", "/mcp", auth, LIST)
        assert status == 200 and took < 5
    finally:
        process.kill()
        process.wait()


def test_stdio_with_an_unread_stderr_keeps_answering(tmp_path):
    found = install_fake(tmp_path / "acme")
    env = {**found["env"], "ACME_API_TOKEN": "sk-fake-0123456789abcdef", "ACME_DATA": str(tmp_path)}
    process = subprocess.Popen([*found["argv"], "mcp", "serve"], cwd=tmp_path, env=env, stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    answered = threading.Event()

    def read():
        for line in process.stdout:
            if b'"id":"last"' in line:
                answered.set()
                return

    threading.Thread(target=read, daemon=True).start()
    try:
        modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                  "io.modelcontextprotocol/clientCapabilities": {}}
        lines = []
        for i in range(FLOOD):  # garbage, and failing tools (each failure logs on stderr)
            lines.append(b"not json\n" if i % 2 else (json.dumps({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                                                                  "params": {"name": "leak", "arguments": {},
                                                                             "_meta": modern}}) + "\n").encode())
        lines.append((json.dumps({"jsonrpc": "2.0", "id": "last", "method": "tools/list",
                                  "params": {"_meta": modern}}) + "\n").encode())
        writer = threading.Thread(target=lambda: (process.stdin.write(b"".join(lines)), process.stdin.flush()),
                                  daemon=True)
        writer.start()
        assert answered.wait(30), "the server stopped answering"
    finally:
        process.kill()
        process.wait()


# ------------------------------------------------------------------------------------- units --


def test_the_refusal_limit_bursts_then_counts():
    limit = jlog._RefusalLimit()

    def record(level=logging.WARNING, status=None, code="J420"):
        rec = logging.LogRecord("jongo.mcp", level, __file__, 1, "refused", None, None)
        rec._kv = {"code": code, **({"status": status} if status else {})}
        return rec

    passed = [limit.filter(record()) for _ in range(50)]
    assert passed[:limit.BURST] == [True] * limit.BURST and not any(passed[limit.BURST:])
    assert limit.filter(record(code="J471"))                      # another kind has its own budget
    assert all(limit.filter(record(level=logging.INFO, status=200, code=None)) for _ in range(100))  # never limited
    limit._kinds[("jongo.mcp", logging.WARNING, "J420")] = (1.0, time.monotonic(), 30)
    late = record()
    assert limit.filter(late) and "30 similar lines suppressed" in late.getMessage()


def test_the_backlog_never_blocks_and_counts_what_it_drops():
    gate = threading.Event()
    written = []

    class Stuck(logging.Handler):
        def emit(self, record):
            gate.wait(10)       # a stream nobody reads
            written.append(record.getMessage())

    backlog = jlog._Backlog(Stuck(), capacity=10)
    started = time.perf_counter()
    for i in range(1000):
        backlog.handle(logging.LogRecord("jongo", logging.WARNING, __file__, 1, "line %d", (i,), None))
    assert time.perf_counter() - started < 1.0
    assert backlog.dropped > 900
    gate.set()
    deadline = time.time() + 5
    while time.time() < deadline and not any("dropped" in w for w in written):
        time.sleep(0.01)
    assert any("log line(s) dropped" in w for w in written)
    assert written[0] == "line 0"
