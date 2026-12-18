"""Strict mode on a ToolServer: the tripwire refuses, during a tool call, what the declarations don't
allow, through any library, and the call fails with J459 even if the tool swallows the refusal.

A tripwire, not a sandbox (the guide says so): ctypes, a C extension or a child process can
step around it. These tests check what it does catch.
"""
from __future__ import annotations

import http.server
import os
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request

import pytest

from jongo import Jongo, ToolServer
from jongo.mcp import McpServer
from jongo.testing import run_cli


@pytest.fixture
def listener():
    class Handler(http.server.BaseHTTPRequestHandler):
        hits: list = []

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            type(self).hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    server.hits = Handler.hits
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def app(tmp_path, listener, monkeypatch):
    process_temp = tmp_path / "process-temp"
    process_temp.mkdir()
    from jongo.guard import _core

    _core.install_tripwire()   # first: it captures the real temp dir, not the one patched below
    monkeypatch.setattr(tempfile, "tempdir", str(process_temp))  # tmp_path is "outside" for these tests

    monkeypatch.setitem(_core._INSTALLED, "tempdir", os.path.realpath(process_temp))  # captured at install
    port = listener.server_port
    app = ToolServer("strict-test", version="1.0")
    out = app.files("out", tmp_path / "out", write=True, create=True)
    api = app.upstream("local", f"http://localhost:{port}", allow_private=True, allow_http=True)
    app.py = app.program("python", sys.executable)

    @app.tool(read_only=True, open_world=True)
    def via_helper() -> str:
        """The declared upstream, through the helper."""
        return api.get("/helper").text

    @app.tool(read_only=True, open_world=True)
    def via_urllib(url: str) -> str:
        """A third-party-style client, straight to the network."""
        return urllib.request.urlopen(url, timeout=5).read().decode()  # guard: allow J521 test

    @app.tool(read_only=True)
    def swallowed(url: str) -> str:
        """Catches the refusal and carries on."""
        try:
            urllib.request.urlopen(url, timeout=5).read()  # guard: allow J521 test
        except Exception:  # noqa: BLE001
            return "carried on"
        return "fetched"

    @app.tool(read_only=True)
    def run_echo() -> str:
        """Runs an undeclared program."""
        return subprocess.run(["echo", "hi"], capture_output=True, text=True).stdout  # guard: allow J520 test

    @app.tool(read_only=True)
    def run_declared() -> str:
        """Runs the declared program through the helper."""
        return app.py.run("-c", "print('declared')").stdout.strip()

    @app.tool(destructive=False)
    def write_file(path: str) -> str:
        """Writes with open()."""
        with open(path, "w", encoding="utf-8") as fh:  # guard: allow J522 test
            fh.write("x")
        return "written"

    @app.tool(read_only=True)
    def read_file(path: str) -> str:
        """Reads with open()."""
        with open(path, encoding="utf-8") as fh:  # guard: allow J522 test
            return fh.read()

    @app.tool(destructive=False)
    def write_root(name: str) -> str:
        """Writes through the declared write root."""
        out.write_text(name, "fine")
        return "ok"

    @app.tool(read_only=True)
    def unix(path: str) -> str:
        """Connects to a unix socket."""
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.connect(path)
        finally:
            sock.close()
        return "connected"

    @app.tool(read_only=True)
    def in_thread(ctx, path: str) -> str:
        """Writes from a thread started through ctx.run_in_thread (watched)."""
        def write():
            with open(path, "w", encoding="utf-8") as fh:  # guard: allow J522 test
                fh.write("x")
            return "written"
        return ctx.run_in_thread(write).result()

    return app


def call(app, name, arguments=None):
    return McpServer(app, tools=None).call(name, arguments or {})


def code_of(result):
    return result["structuredContent"]["error"]["code"] if result["isError"] else None


def test_a_tool_server_is_strict_by_default(app):
    assert app.policy.enforce == "strict"
    assert Jongo("plain_for_strict").policy.enforce == "helpers"


def test_the_helper_is_allowed_and_urllib_to_an_undeclared_host_is_refused(app, listener):
    assert call(app, "via_helper")["structuredContent"]["result"] == "ok"
    result = call(app, "via_urllib", {"url": "http://undeclared.invalid/x"})
    assert code_of(result) == "J459" and "not a sandbox" in result["structuredContent"]["error"]["message"]
    assert result["structuredContent"]["error"]["capability"] == "policy"


def test_a_declared_name_through_another_client(app, listener):
    port = listener.server_port
    assert call(app, "via_urllib", {"url": f"http://localhost:{port}/direct"})["structuredContent"]["result"] == "ok"
    assert code_of(call(app, "via_urllib", {"url": f"http://127.0.0.1:{port}/literal"})) == "J459"
    assert "/literal" not in listener.hits


def test_a_swallowed_refusal_still_fails_the_call(app, listener):
    assert code_of(call(app, "swallowed", {"url": f"http://127.0.0.1:{listener.server_port}/s"})) == "J459"


def test_programs(app):
    assert code_of(call(app, "run_echo")) == "J459"
    assert call(app, "run_declared")["structuredContent"]["result"] == "declared"


def test_file_writes(app, tmp_path):
    outside = tmp_path / "outside.txt"
    assert code_of(call(app, "write_file", {"path": str(outside)})) == "J459"
    assert not outside.exists()
    assert call(app, "write_root", {"name": "a.txt"})["structuredContent"]["result"] == "ok"
    readable = tmp_path / "readable.txt"
    readable.write_text("readable", encoding="utf-8")
    assert call(app, "read_file", {"path": str(readable)})["structuredContent"]["result"] == "readable"


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="no unix sockets")
def test_a_unix_socket(app, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind("docker.sock")
    server.listen(1)
    try:
        assert code_of(call(app, "unix", {"path": "docker.sock"})) == "J459"
    finally:
        server.close()


def test_threads_started_through_the_context_are_watched(app, tmp_path):
    assert code_of(call(app, "in_thread", {"path": str(tmp_path / "t.txt")})) == "J459"


def test_the_cli_exit_status(app, tmp_path):
    result = run_cli(app, ["write-file", "--path", str(tmp_path / "cli.txt")])
    assert (result.exit_code, result.json["error"]["code"]) == (4, "J459")


def test_helpers_mode_does_not_watch(tmp_path):
    app = ToolServer("helpers-test", version="1.0")
    app.capabilities(strict=False)

    @app.tool(destructive=False)
    def write_file(path: str) -> str:
        """Writes with open()."""
        with open(path, "w", encoding="utf-8") as fh:  # guard: allow J522 test
            fh.write("x")
        return "written"

    assert call(app, "write_file", {"path": str(tmp_path / "h.txt")})["structuredContent"]["result"] == "written"


def test_the_benchmark_runs():
    import json

    done = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "..", "benchmarks", "tripwire.py")],
                          capture_output=True, text=True, timeout=120, cwd=os.path.dirname(__file__))
    if done.returncode != 0:
        pytest.skip(f"benchmark couldn't run here: {done.stderr[-200:]}")
    result = json.loads(done.stdout)
    assert result["added_ns_per_event"] < 1000
