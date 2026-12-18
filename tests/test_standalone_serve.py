"""`<prog> mcp serve`: a standalone tool server run through its own console script, as a harness runs it.

Every server runs as a subprocess with cwd=tmp_path (never the checkout), from a package laid
out as installed (a real .dist-info), so serverInfo's name and version come from the package.
"""
from __future__ import annotations

import json
import os
import subprocess

import pytest

from standalone_helpers import FakeUpstream, HttpServe, init, install_fake, stdio_session, tool_call

TOKEN = "sk-fake-0123456789abcdef"
MCP_TOKEN = "mcp-bearer-0123456789abcdefghij"


@pytest.fixture(scope="module")
def upstream():
    fake = FakeUpstream()
    yield fake
    fake.close()


@pytest.fixture(scope="module")
def installed(tmp_path_factory, upstream):
    root = tmp_path_factory.mktemp("acme-install")
    found = install_fake(root)
    data = root / "data"
    data.mkdir()
    (data / "note.txt").write_text("a note", encoding="utf-8")
    found["env"].update({"ACME_API_TOKEN": TOKEN, "ACME_API_URL": upstream.url, "ACME_DATA": str(data),
                         "ACME_MCP_TOKEN": MCP_TOKEN})
    found["env"].pop("JONGO_AUDIT_LOG", None)
    return found


def run(installed, args, tmp_path, env=None, input_=b""):
    return subprocess.run([*installed["argv"], *args], input=input_, capture_output=True, cwd=tmp_path,
                          env={**installed["env"], **(env or {})}, timeout=60)


def test_stdio_server_info_is_the_package(installed, tmp_path):
    lines, stderr, code = stdio_session([*installed["argv"], "mcp", "serve"],
                                        [init(), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
                                        env=installed["env"], cwd=tmp_path)
    replies = {r["id"]: r for r in map(json.loads, lines)}
    info = replies[0]["result"]["serverInfo"]
    assert (info["name"], info["version"]) == ("acme", "1.2.0")
    assert info["_meta"]["jongo/definitions"].startswith("sha256:")
    assert replies[0]["result"]["instructions"] == "Acme tracker tools."
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert {"get_issue", "delete_issue", "read_note"} <= names and not any(n.startswith("jongo_") for n in names)


def test_modern_era_over_stdio(installed, tmp_path):
    modern = {"io.modelcontextprotocol/protocolVersion": "2026-07-28", "io.modelcontextprotocol/clientCapabilities": {}}
    lines, _, _ = stdio_session([*installed["argv"], "mcp", "serve", "--stdio"],
                                [{"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": modern}},
                                 {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                                  "params": {"name": "get_issue", "arguments": {"issue_id": 7}, "_meta": modern}}],
                                env=installed["env"], cwd=tmp_path)
    replies = {r["id"]: r for r in map(json.loads, lines)}
    assert replies[1]["result"]["_meta"]["io.modelcontextprotocol/serverInfo"]["version"] == "1.2.0"
    assert replies[2]["result"]["structuredContent"]["id"] == 7


def test_read_only_hides_and_refuses(installed, tmp_path):
    lines, _, _ = stdio_session([*installed["argv"], "mcp", "serve", "--read-only"],
                                [init(), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                 tool_call(2, "delete_issue", {"issue_id": 1})], env=installed["env"], cwd=tmp_path)
    replies = {r["id"]: r for r in map(json.loads, lines)}
    names = {t["name"] for t in replies[1]["result"]["tools"]}
    assert "delete_issue" not in names and "get_issue" in names
    assert replies[2]["error"]["data"]["code"] == "J421"


def test_tools_flag_narrows_and_unknown_names_refuse(installed, tmp_path):
    lines, _, _ = stdio_session([*installed["argv"], "mcp", "serve", "--tools", "get_issue,read_note"],
                                [init(), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
                                env=installed["env"], cwd=tmp_path)
    assert {t["name"] for t in json.loads(lines[1])["result"]["tools"]} == {"get_issue", "read_note"}
    done = run(installed, ["mcp", "serve", "--tools", "nope"], tmp_path)
    assert done.returncode == 2 and b"J421" in done.stderr


def test_a_missing_secret_refuses_to_start(installed, tmp_path):
    done = run(installed, ["mcp", "serve"], tmp_path, env={"ACME_API_TOKEN": ""})
    assert done.returncode == 8 and b"J453" in done.stderr and b"ACME_API_TOKEN" in done.stderr
    assert done.stdout == b""


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_env_file_modes(installed, tmp_path):
    env_file = tmp_path / "acme.env"
    env_file.write_text(f"# acme\nexport ACME_API_TOKEN='{TOKEN}'\n", encoding="utf-8")
    env_file.chmod(0o644)
    done = run(installed, ["mcp", "serve", "--env-file", str(env_file)], tmp_path, env={"ACME_API_TOKEN": ""})
    assert done.returncode == 8 and b"J454" in done.stderr and TOKEN.encode() not in done.stderr
    env_file.chmod(0o600)
    lines, stderr, code = stdio_session([*installed["argv"], "mcp", "serve", "--env-file", str(env_file)],
                                        [init(), tool_call(1, "get_issue", {"issue_id": 3})],
                                        env={**installed["env"], "ACME_API_TOKEN": ""}, cwd=tmp_path)
    assert json.loads(lines[1])["result"]["structuredContent"]["id"] == 3


def test_expect_digest(installed, tmp_path):
    done = run(installed, ["mcp", "serve", "--expect-digest", "sha256:" + "0" * 64], tmp_path)
    assert done.returncode == 8 and b"J472" in done.stderr
    pin = run(installed, ["mcp", "pin", "--json"], tmp_path)
    digest = json.loads(pin.stdout)["result"]["sha256"]
    lines, _, _ = stdio_session([*installed["argv"], "mcp", "serve", "--expect-digest", f"sha256:{digest}"],
                                [init()], env=installed["env"], cwd=tmp_path)
    assert json.loads(lines[0])["result"]["serverInfo"]["name"] == "acme"


def test_audit_log_flag(installed, tmp_path):
    log = tmp_path / "audit.jsonl"
    stdio_session([*installed["argv"], "mcp", "serve", "--audit-log", str(log)],
                  [init(), tool_call(1, "get_issue", {"issue_id": 2})], env=installed["env"], cwd=tmp_path)
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[0])
    assert (record["tool"], record["server"], record["surface"]) == ("get_issue", {"name": "acme", "version": "1.2.0"},
                                                                     "mcp-stdio")


# ------------------------------------------------------------------------------------- HTTP --


@pytest.fixture
def http_server(installed, tmp_path):
    servers = []

    def start(*extra, env=None):
        server = HttpServe(installed["argv"], env={**installed["env"], **(env or {})}, cwd=tmp_path, extra=extra)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}


def test_http_needs_the_token_and_sets_no_cookie(http_server):
    server = http_server("--token-env", "ACME_MCP_TOKEN")
    assert server.port, "".join(server.stderr)
    status, headers, body = server.post(LIST, {"Authorization": f"Bearer {MCP_TOKEN}"})
    assert status == 200 and "get_issue" in body.decode()
    for auth in (None, "Bearer wrong-token-0123456789", f"Basic {MCP_TOKEN}"):
        status, headers, _ = server.post(LIST, {"Authorization": auth} if auth else {})
        assert status == 401
        assert not any(k.lower() == "set-cookie" for k in headers)
    status, headers, _ = server.post(LIST, {"Authorization": f"Bearer {MCP_TOKEN}"}, path="/_jongo/status")
    assert status == 404
    assert not any(k.lower() == "set-cookie" for k in headers)


@pytest.mark.parametrize("host, origin, expected", [
    ("127.0.0.1:{port}", None, 200), ("localhost:{port}", None, 200),
    ("evil.example:{port}", None, 403), ("evil.example:{port}", "http://evil.example:{port}", 403),
    ("127.0.0.1:{port}", "https://evil.example", 403), ("127.0.0.1:{port}", "null", 403),
    ("127.0.0.1:{port}", "http://127.0.0.1:{port}", 200),
])
def test_http_host_and_origin_matrix(http_server, host, origin, expected):
    server = http_server("--token-env", "ACME_MCP_TOKEN")
    headers = {"Authorization": f"Bearer {MCP_TOKEN}", "Host": host.format(port=server.port)}
    if origin:
        headers["Origin"] = origin.format(port=server.port)
    status, _, body = server.post(LIST, headers)
    assert status == expected, body
    if expected == 403 and "evil.example:" in host:
        assert b"J471" in body


def test_http_server_info_and_a_call(http_server):
    server = http_server("--token-env", "ACME_MCP_TOKEN")
    auth = {"Authorization": f"Bearer {MCP_TOKEN}"}
    status, _, body = server.post(init(), auth)
    assert json.loads(body)["result"]["serverInfo"]["version"] == "1.2.0"
    status, _, body = server.post(tool_call(2, "get_issue", {"issue_id": 5}), auth)
    assert json.loads(body)["result"]["structuredContent"]["id"] == 5


def test_http_refuses_to_start_without_a_token(installed, tmp_path):
    for args, code in ((["--host", "0.0.0.0", "--port", "0"], b"J470"),
                       (["--host", "0.0.0.0", "--port", "0", "--no-token"], b"J470"),
                       (["--port", "0"], b"J470"),
                       (["--port", "0", "--token-env", "UNSET_TOKEN_VAR"], b"J453")):
        done = run(installed, ["mcp", "serve", "--http", *args], tmp_path)
        assert done.returncode == 8 and code in done.stderr, (args, done.stderr)


def test_no_token_on_loopback_still_checks_host(http_server):
    server = http_server("--no-token")
    status, _, body = server.post(LIST)
    assert status == 200 and b"get_issue" in body
    status, _, body = server.post(LIST, {"Host": f"evil.example:{server.port}"})
    assert status == 403
    status, _, _ = server.post(LIST, {"Origin": "https://evil.example"})
    assert status == 403
    status, _, _ = server.post(LIST, {"Authorization": "Bearer not-the-token-123456789"})
    assert status == 401
    assert any("--no-token" in line for line in server.stderr)


def test_the_cli_and_its_builtins(installed, tmp_path):
    listed = run(installed, ["list"], tmp_path)
    assert listed.returncode == 0 and "get-issue" in listed.stdout.decode()
    call = run(installed, ["get-issue", "--issue-id", "9"], tmp_path)
    assert json.loads(call.stdout)["result"]["id"] == 9 and json.loads(call.stdout)["untrusted"] is True
    resources = run(installed, ["resource", "list"], tmp_path)
    assert resources.returncode == 0 and json.loads(resources.stdout)["ok"] is True
    prompts = run(installed, ["prompt", "list"], tmp_path)
    assert json.loads(prompts.stdout)["result"] == []
    version = run(installed, ["version"], tmp_path)
    assert json.loads(version.stdout)["result"]["version"] == "1.2.0"
    usage = run(installed, ["mcp", "frobnicate"], tmp_path)
    assert usage.returncode == 2 and json.loads(usage.stdout)["error"]["code"] == "J517"
    helped = run(installed, ["mcp", "serve", "--help"], tmp_path)
    assert helped.returncode == 0 and b"--expect-digest" in helped.stdout


def test_jongo_mcp_serve_accepts_the_same_flags(installed, tmp_path):
    import sys

    argv = [sys.executable, "-m", "jongo", "mcp", "serve", "--read-only", "acme_tools.server"]
    lines, stderr, _ = stdio_session(argv, [init(), {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}],
                                     env=installed["env"], cwd=tmp_path)
    replies = {r["id"]: r for r in map(json.loads, lines)}
    assert replies[0]["result"]["serverInfo"]["name"] == "acme"
    assert "delete_issue" not in {t["name"] for t in replies[1]["result"]["tools"]}


def test_pin_and_verify(installed, tmp_path):
    written = run(installed, ["mcp", "pin", "--write", "tools.lock"], tmp_path)
    assert written.returncode == 0 and (tmp_path / "tools.lock").exists()
    assert run(installed, ["mcp", "verify", "tools.lock"], tmp_path).returncode == 0
    lock = json.loads((tmp_path / "tools.lock").read_text(encoding="utf-8"))
    lock["sha256"] = "0" * 64
    lock["tools"]["get_issue"] = "0" * 64
    lock["fields"]["tools"]["get_issue"]["description"] = "0" * 64
    (tmp_path / "tools.lock").write_text(json.dumps(lock), encoding="utf-8")
    verified = run(installed, ["mcp", "verify", "tools.lock"], tmp_path)
    error = json.loads(verified.stdout)["error"]
    assert verified.returncode == 8 and error["code"] == "J472"
    assert "get_issue: description" in error["message"]
    assert run(installed, ["mcp", "verify", "missing.lock"], tmp_path).returncode == 8
