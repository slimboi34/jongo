"""The audit log (contract 10.6): one valid record per call, whatever the outcome, and never a secret."""
from __future__ import annotations

import http.server
import json
import os
import stat
import threading
import time

import pytest

from jongo import Jongo
from jongo.guard import validate_audit
from jongo.mcp import McpServer
from jongo.testing import run_cli

SECRET = "sk-audit-0123456789abcdefgh"


@pytest.fixture
def upstream_server():
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            body = b'{"ok": true}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def app(tmp_path, monkeypatch, upstream_server):
    monkeypatch.setenv("AUDIT_TEST_TOKEN", SECRET)
    app = Jongo("audit_app", title="Audited", root=tmp_path, tool_timeout=0.3)
    token = app.secret("AUDIT_TEST_TOKEN")
    api = app.upstream("api", f"http://127.0.0.1:{upstream_server.server_port}", bearer=token, allow_http=True,
                       allow_private=True)
    data = app.files("data", tmp_path)
    app.set_audit_log(tmp_path / "logs" / "audit.jsonl")

    @app.tool(read_only=True, open_world=True)
    def fetch() -> dict:
        """Calls the upstream."""
        return api.get("/x").json()

    @app.tool(destructive=False, audit_args="redacted")
    def remember(note: str, password: str = "") -> dict:
        """Keeps its arguments in the audit log (redacted)."""
        return {"len": len(note)}

    @app.tool(read_only=True)
    def digest_only(note: str) -> dict:
        """Only a digest of its arguments is kept."""
        return {"len": len(note)}

    @app.tool(read_only=True)
    def boom() -> dict:
        """Fails."""
        raise RuntimeError(f"failed with {SECRET}")

    @app.tool(read_only=True)
    def escape(name: str) -> str:
        """Refused by the root."""
        return data.read_text(name)

    @app.tool(read_only=True)
    def slow() -> dict:
        """Times out."""
        time.sleep(3)
        return {}

    @app.tool(read_only=True, scopes=["admin"])
    def scoped() -> dict:
        """Needs a scope."""
        return {}

    @app.resource("audit://doc")
    def doc() -> str:
        """A document."""
        return "doc"

    @app.prompt
    def ask(topic: str) -> str:
        """A prompt."""
        return f"About {topic}"

    return app


def records(app):
    path = app.audit_path
    lines = open(path, encoding="utf-8").read().splitlines() if os.path.exists(path) else []
    return [json.loads(line) for line in lines]


def test_every_outcome_is_recorded_and_valid(app):
    from jongo.tools import LOCAL, Principal

    server = McpServer(app, tools=None)
    server.call("fetch", {})
    server.call("digest_only", {"note": "hello"})
    server.call("boom", {})
    server.call("escape", {"name": "../x"})
    server.call("slow", {})
    McpServer(app, tools=None, principal=Principal("limited", ["notes"])).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "scoped", "arguments": {}}})
    found = records(app)
    assert all(validate_audit(r) == [] for r in found), [validate_audit(r) for r in found]
    outcomes = {r["tool"]: (r["outcome"], r.get("code")) for r in found if r["outcome"] != "finished_after_timeout"}
    assert outcomes["fetch"] == ("ok", None)
    assert outcomes["boom"] == ("error", "J407")
    assert outcomes["escape"] == ("refused", "J447")
    assert outcomes["slow"] == ("timeout_still_running", "J455")   # review round 1, D3
    assert found[0]["upstream"][0]["method"] == "GET" and found[0]["upstream"][0]["status"] == 200
    assert found[0]["surface"] == "mcp-stdio" and found[0]["principal"] == LOCAL.name
    escaped = next(r for r in found if r["tool"] == "escape")
    assert escaped["capability"] == "fs"


def test_values_only_when_redacted_and_never_a_secret(app):
    server = McpServer(app, tools=None)
    server.call("digest_only", {"note": "private words"})
    server.call("remember", {"note": "visible note", "password": SECRET})
    server.call("boom", {})
    text = open(app.audit_path, encoding="utf-8").read()
    assert SECRET not in text and "private words" not in text
    found = records(app)
    assert "arguments" not in found[0] and found[0]["argument_keys"] == ["note"]
    assert found[1]["arguments"]["note"] == "visible note"
    assert found[1]["arguments"]["password"] == "[secret:AUDIT_TEST_TOKEN]"
    assert all("result" not in r for r in found)


def test_the_file_is_0600_and_appended(app):
    McpServer(app, tools=None).call("digest_only", {"note": "x"})
    if os.name != "nt":
        assert stat.S_IMODE(os.stat(app.audit_path).st_mode) == 0o600
    threads = [threading.Thread(target=McpServer(app, tools=None).call, args=("digest_only", {"note": "y" * 3000}))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    found = records(app)
    assert len(found) == 9 and all(validate_audit(r) == [] for r in found)
    assert app.audit_log.problems() == []


def test_the_audit_id_reaches_the_caller(app):
    result = McpServer(app, tools=None).call("digest_only", {"note": "x"})
    assert result["_meta"]["jongo/audit_id"] == records(app)[-1]["id"]
    cli = run_cli(app, ["digest-only", "--note", "x"])
    assert cli.json["audit_id"] == records(app)[-1]["id"]
    assert records(app)[-1]["surface"] == "cli"


def test_resources_and_prompts_are_recorded(app):
    server = McpServer(app, tools=None)
    server.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "audit://doc"}})
    server.handle({"jsonrpc": "2.0", "id": 2, "method": "resources/read", "params": {"uri": "audit://nope"}})
    server.handle({"jsonrpc": "2.0", "id": 3, "method": "prompts/get", "params": {"name": "ask",
                                                                                 "arguments": {"topic": "x"}}})
    found = records(app)
    assert [(r.get("resource") or r.get("prompt"), r["outcome"]) for r in found] == [
        ("audit://doc", "ok"), ("audit://nope", "refused"), ("ask", "ok")]
    assert all(validate_audit(r) == [] for r in found)


def test_a_failing_sink_never_fails_the_call(app, tmp_path, capsys):
    (tmp_path / "is-a-dir").mkdir()
    app.set_audit_log(tmp_path / "is-a-dir")
    for _ in range(3):
        assert McpServer(app, tools=None).call("digest_only", {"note": "x"})["isError"] is False
    err = capsys.readouterr().err
    assert err.count("audit log") == 1
    assert app.audit_log.problems()[0].startswith("the audit log is failing")


def test_stderr_sink_and_the_environment(tmp_path, monkeypatch, capfd):
    monkeypatch.setenv("JONGO_AUDIT_LOG", str(tmp_path / "env.jsonl"))
    app = Jongo("audit_env", root=tmp_path)

    @app.tool(read_only=True)
    def ping() -> str:
        """Ping."""
        return "pong"

    McpServer(app, tools=None).call("ping", {})
    assert json.loads((tmp_path / "env.jsonl").read_text(encoding="utf-8"))["tool"] == "ping"
    app.set_audit_log("-")
    McpServer(app, tools=None).call("ping", {})
    app.audit_log.flush()  # "-" goes through a writer thread (it never blocks a call)
    line = [x for x in capfd.readouterr().err.splitlines() if x.startswith('{"audit"')][-1]
    assert json.loads(line)["tool"] == "ping"


def test_off_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("JONGO_AUDIT_LOG", raising=False)
    app = Jongo("audit_off", root=tmp_path)

    @app.tool(read_only=True)
    def ping() -> str:
        """Ping."""
        return "pong"

    result = McpServer(app, tools=None).call("ping", {})
    assert "jongo/audit_id" not in (result.get("_meta") or {}) and app.audit_path is None


def test_permissive_existing_log_is_reported(app):
    McpServer(app, tools=None).call("digest_only", {"note": "x"})
    if os.name == "nt":
        pytest.skip("no POSIX modes")
    os.chmod(app.audit_path, 0o644)
    assert "readable or writable by others" in app.audit_log.problems()[0]


def test_invalid_audit_args(tmp_path):
    app = Jongo("audit_bad", root=tmp_path)
    with pytest.raises(Exception) as caught:
        app.tool(read_only=True, audit_args="values")(lambda: None)
    assert caught.value.code == "J423"


def test_a_timed_out_call_is_recorded_twice_with_the_same_id():
    """Review round 1 (D3): "timeout_still_running" when the caller is answered, then
    "finished_after_timeout" with the body's final outcome, under the same id."""
    from jongo.guard import _core as core

    common = dict(server={"name": "s", "version": "1"}, surface="cli", principal="local", target=("tool", "t"),
                  arguments={}, destructive=True, dry_run=False, duration_ms=1, output_bytes=0, record_id="abc123")
    first = core.audit_record(outcome="timeout_still_running", **common)
    second = core.audit_record(outcome="finished_after_timeout", final="ok", **common)
    assert core.validate_audit(first) == [] and core.validate_audit(second) == []
    assert first["id"] == second["id"] == "abc123" and second["final"] == "ok" and "final" not in first
