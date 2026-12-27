"""jongo.mcp_client and jongo.testing.McpClient: in-process, over HTTP, against a live server, over stdio."""
import contextlib
import json
import os
import random
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_helpers import NOTES_SOURCE, build_notes_app, fresh_registries
from jongo import auth
from jongo.mcp_client import McpClient as RawClient
from jongo.mcp_client import McpError, SseParser, Unreachable
from jongo.testing import McpClient

HERE = Path(__file__).parent
AGENT = "agent-token-" + "x" * 20
ADMIN = "admin-token-" + "y" * 20


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        yield build_notes_app()


def exercise(client, *, writes=True):
    """The scenarios every transport and era must pass."""
    names = client.tool_names()
    assert {"add_note", "list_notes", "export_notes"} <= set(names)
    if writes:
        note = client.call("add_note", data={"title": "Pick up parcel 7"})
        assert note["title"] == "Pick up parcel 7"
        with pytest.raises(McpClient.ToolError) as failed:
            client.call("add_note", data={"title": ""})
        assert failed.value.code == "J304" and "title" in failed.value.errors
        assert client.read(f"notes://note/{note['id']}")["title"] == "Pick up parcel 7"
        assert client.call("list_notes", status="all")[0]["id"] == note["id"], "a list result is unwrapped"
    assert "Pick up parcel 7" not in json.dumps(client.list_tools()), "descriptions never carry rows"
    with pytest.raises(McpClient.ToolError) as wrong:
        client.call("list_notes", limit="lots")
    assert wrong.value.code == "J403"
    assert [t["uriTemplate"] for t in client.list_templates()] == ["notes://note/{note_id}"]
    prompt = client.get_prompt("summarise_notes", topic="milk")
    assert "milk" in prompt["messages"][0]["content"]["text"]
    client.notifications.clear()
    exported = client.call("export_notes", progress=True)
    assert exported["format"] == "json"
    progress = [n for n in client.notifications if n.get("method") == "notifications/progress"]
    assert progress and progress[-1]["params"]["progress"] == len(exported["notes"])
    with pytest.raises(McpError) as unknown:
        client.call("no_such_tool")
    assert unknown.value.number == -32602


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_the_plan_example_in_process(app, era):
    ann = auth.User.create_user("ann", "pw")
    mcp = McpClient(app, user=ann, scopes=["notes:read", "notes:write"], era=era)
    assert "add_note" in mcp.tool_names() and "delete_note" not in mcp.tool_names()
    exercise(mcp)


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_over_http_through_the_test_client(app, era):
    auth.User.create_user("ann", "pw")
    app.mcp(act_as=lambda request: auth.User.get(username="ann"))
    exercise(McpClient(app, transport="http", era=era))


def test_http_refusals_come_back_as_mcp_errors(app):
    app.mcp()
    app.dev = False
    with pytest.raises(McpError) as refused:
        McpClient(app, transport="http").tool_names()
    assert refused.value.status == 401 and refused.value.code == "J420"


def test_sse_frames_split_anywhere_parse_the_same():
    frames = [{"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": i, "text": "é" * i}}
              for i in range(1, 6)] + [{"jsonrpc": "2.0", "id": 1, "result": {"ok": True}}]
    body = b"".join(b": ping\r\n\r\nevent: message\r\ndata: " + json.dumps(f).encode() + b"\r\n\r\n" for f in frames)
    body += b"event: message\ndata: {\"a\":\ndata: 1}\n\n"
    rng = random.Random(5)
    for _ in range(200):
        cuts = sorted(rng.sample(range(1, len(body)), rng.randrange(1, 40)))
        parser, out, last = SseParser(), [], 0
        for cut in cuts + [len(body)]:
            out += parser.feed(body[last:cut])
            last = cut
        assert out == frames + [{"a": 1}]


def test_an_unreachable_endpoint_is_j518():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with pytest.raises(Unreachable) as caught:
        RawClient.http(f"http://127.0.0.1:{port}/_jongo/mcp", timeout=2).tool_names()
    assert caught.value.code == "J518"


# ====================================================================== real processes ==


def free_port() -> int:
    for port in random.Random(os.getpid()).sample(range(12600, 12700), 100):
        with socket.socket() as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    pytest.skip("no free port in 12600-12699")


def project(tmp_path) -> dict:
    (tmp_path / "app.py").write_text(NOTES_SOURCE.replace('cli = app.cli(name="notes", version="1.0.0")\n', ""), encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(HERE.parent), "JONGO_TRACEBACK": "0", "NOTES_AGENT_TOKEN": AGENT,
           "NOTES_ADMIN_TOKEN": ADMIN}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_MCP_TOKEN"):
        env.pop(name, None)
    run = [sys.executable, "-c", "import app\nfrom jongo import db, auth\ndb.migrate()\n"
           "auth.User.create_user('agent', 'pw')\nauth.User.create_user('root', 'pw', is_admin=True)\n"]
    done = subprocess.run(run, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return env


@contextlib.contextmanager
def running(tmp_path, env, *args):
    port = free_port()
    log = open(tmp_path / "server.log", "wb")
    process = subprocess.Popen([sys.executable, "-m", "jongo", *args, "--port", str(port), "app.py"],
                               cwd=tmp_path, env=env, stdout=log, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", port)) == 0:
                    break
            assert process.poll() is None, (tmp_path / "server.log").read_text(encoding="utf-8")
            time.sleep(0.1)
        yield f"http://127.0.0.1:{port}/_jongo/mcp"
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        log.close()


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_against_a_live_jongo_dev(tmp_path, era):
    env = project(tmp_path)
    with running(tmp_path, env, "dev", "--no-reload") as url:
        exercise(RawClient.http(url, token=AGENT, era=era))
        local = RawClient.http(url, era=era)  # this machine, no token, dev mode: every scope
        assert "jongo_context" in local.tool_names() and "delete_note" in local.tool_names()
        with pytest.raises(McpError) as wrong:
            RawClient.http(url, token="not-the-token-at-all", era=era).tool_names()
        assert wrong.value.status == 401


def test_against_a_production_server_needs_the_token(tmp_path):
    env = project(tmp_path)
    with running(tmp_path, env, "run") as url:
        with pytest.raises(McpError) as refused:
            RawClient.http(url).tool_names()
        assert refused.value.status == 401
        admin = RawClient.http(url, token=ADMIN)
        assert admin.tool_names() == ["add_note", "delete_note", "export_notes", "list_notes"]
        note = admin.call("add_note", data={"title": "Temporary"})
        assert admin.call("delete_note", note=note["id"]) is True


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_over_stdio_against_jongo_mcp(tmp_path, era):
    env = project(tmp_path)
    with RawClient.stdio([sys.executable, "-m", "jongo", "mcp", "--user", "agent", "app.py"], cwd=tmp_path,
                         env=env, era=era) as client:
        exercise(client)
        if era == "legacy":
            assert client.server_info["title"] == "Notes"
        else:
            assert client.discover()["supportedVersions"] == ["2026-07-28"]
