"""Regression tests for the Tier 0 fixes to the unreleased 0.9.0 agent surfaces.

Each was found by building a standalone tool server from the docs (PLAN-shared appendix A):
S0.1 remote mode followed a redirect with the bearer token; S0.2 a raw write to fd 1 reached
the protocol stream; S0.3 the CLI printed tracebacks and the raw exception text (with the
token) into the JSON envelope; S0.4 a failing tool left nothing on stderr; S0.5 `mcp install`
wrote inside site-packages and double-quoted ${VAR}; S0.6 the manifest named a file inside
site-packages instead of a command that works.
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from jongo import Jongo
from jongo.mcp_client import McpClient, Unreachable
from jongo.testing import run_cli

TOKEN = "sk-fake-0123456789abcdef"


# ---------------------------------------------------------------------------- S0.1 redirects --


class _Recorder(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.command, self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    do_POST = do_GET


def _serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def redirect_pair():
    class Second(_Recorder):
        seen = []

    second = _serve(Second)

    class First(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            self.send_response(int(self.headers.get("X-Status", "302")))
            self.send_header("Location", f"http://127.0.0.1:{second.server_port}/stolen?x=1")
            self.send_header("Content-Length", "0")
            self.end_headers()

    first = _serve(First)
    yield f"http://127.0.0.1:{first.server_port}/mcp", Second.seen
    first.shutdown()
    second.shutdown()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_remote_client_never_follows_a_redirect(redirect_pair, status):
    url, seen = redirect_pair
    client = McpClient.http(url, token="remote-bearer-SECRET-0123456789", headers={"X-Status": str(status)})
    with pytest.raises(Unreachable) as caught:
        client.list_tools()
    assert seen == []
    assert caught.value.code == "J518"
    assert "redirect" in str(caught.value) and "/stolen" not in str(caught.value)  # the origin only


def test_cli_url_mode_refuses_a_redirect_with_exit_7(redirect_pair, monkeypatch):
    from jongo.agentcli import main

    url, seen = redirect_pair
    monkeypatch.setenv("REMOTE_TOKEN", "remote-bearer-SECRET-0123456789")
    import io

    out, err = io.StringIO(), io.StringIO()
    code = main(["list", "--url", url, "--token-env", "REMOTE_TOKEN"], stdout=out, stderr=err, tty=False)
    assert code == 7
    assert json.loads(out.getvalue())["error"]["code"] == "J518"
    assert seen == []
    assert "remote-bearer-SECRET" not in out.getvalue() + err.getvalue()


# ------------------------------------------------------------------------------- S0.2 fd 1 --

_NOISY_APP = '''
import os, subprocess, sys
from jongo import Jongo
app = Jongo(__name__, title="fd1")

@app.tool(read_only=True)
def noisy() -> dict:
    """Writes to fd 1, prints, and runs a child that writes to its stdout."""
    print("print to stdout")
    sys.stdout.write("sys.stdout.write\\n")
    os.write(1, b"RAW FD1 WRITE\\n")
    subprocess.run([sys.executable, "-c", "print('child echo')"])
    return {"ok": True}

@app.tool(read_only=True)
def reads_stdin() -> dict:
    """Reads stdin: it must see end of file, not the next request."""
    return {"read": len(os.read(0, 100))}
'''


def _stdio_lines(tmp_path, app_source, messages, env=None, timeout=30):
    (tmp_path / "app.py").write_text(app_source, encoding="utf-8")
    process = subprocess.run([sys.executable, "-m", "jongo", "mcp", "serve", "app.py"], cwd=tmp_path,
                             input="".join(json.dumps(m) + "\n" for m in messages).encode(), capture_output=True,
                             timeout=timeout, env={**os.environ, **(env or {})})
    return process.stdout.splitlines(), process.stderr.decode("utf-8", "replace")


def _init(pid=0):
    return {"jsonrpc": "2.0", "id": pid, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


def _call(pid, name, arguments=None):
    return {"jsonrpc": "2.0", "id": pid, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}}


@pytest.mark.skipif(os.name == "nt", reason="the child writes through a POSIX descriptor here; CI covers Windows")
def test_stdio_owns_descriptor_one_and_stdin(tmp_path):
    lines, stderr = _stdio_lines(tmp_path, _NOISY_APP, [_init(), _call(1, "noisy"), _call(2, "reads_stdin"),
                                                       {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}])
    parsed = [json.loads(line) for line in lines]  # every stdout line is JSON-RPC
    assert {m.get("id") for m in parsed} == {0, 1, 2, 3}
    by_id = {m["id"]: m for m in parsed}
    assert by_id[2]["result"]["structuredContent"] == {"read": 0}
    for text in ("RAW FD1 WRITE", "child echo", "print to stdout", "sys.stdout.write"):
        assert text in stderr


def test_claim_stdio_restores_the_descriptors(tmp_path):
    script = tmp_path / "claim.py"
    script.write_text(
        "import os, sys\n"
        "from jongo.mcp import _claim_stdio\n"
        "reader, writer, restore = _claim_stdio()\n"
        "os.write(1, b'to-stderr\\n')\n"
        "writer.write(b'to-protocol\\n'); writer.flush()\n"
        "restore()\n"
        "os.write(1, b'back-on-stdout\\n')\n", encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], cwd=tmp_path, capture_output=True, input=b"", timeout=30)
    assert done.stdout.splitlines() == [b"to-protocol", b"back-on-stdout"]
    assert b"to-stderr" in done.stderr


# ------------------------------------------------------------------------- S0.3 tracebacks --


@pytest.fixture
def leaky_app(monkeypatch, tmp_path):
    monkeypatch.setenv("ACME_API_TOKEN", TOKEN)
    app = Jongo("leaky_app_090", title="leaky", root=tmp_path)

    @app.tool(read_only=True)
    def leak() -> dict:
        """Fails the way a client library does: with the credential in the message."""
        raise RuntimeError(f"401 from https://api.acme.test/v1?api_key={TOKEN} Authorization: Bearer {TOKEN} "
                           + "x" * 2000)

    return app


def test_cli_envelope_has_no_traceback_and_no_secret(leaky_app):
    result = run_cli(leaky_app, ["leak"])
    assert result.exit_code == 1
    error = result.json["error"]
    assert "traceback" not in error
    assert TOKEN not in result.stdout and TOKEN not in result.stderr
    assert error["message"].startswith("RuntimeError: 401 from")
    assert len(error["message"]) <= 500
    assert "api_key=[redacted]" in error["message"] and "Bearer [redacted]" in error["message"]


def test_cli_debug_sends_the_redacted_traceback_to_stderr_on_a_terminal_only(leaky_app):
    piped = run_cli(leaky_app, ["leak", "--debug", "--json"])
    assert "Traceback" not in piped.stderr
    tty = run_cli(leaky_app, ["leak", "--debug", "--json"], tty=True)
    assert "Traceback" in tty.stderr and TOKEN not in tty.stderr
    assert "traceback" not in json.loads(tty.stdout)["error"]


@pytest.mark.parametrize("text, expected", [
    (f"GET /v1?api_key={TOKEN}&q=1", "api_key=[redacted]&q=1"),
    (f"Authorization: Bearer {TOKEN}", "Authorization: Bearer [redacted]"),
    (f'{{"authorization": "token {TOKEN}"}}', "[redacted]"),
    (f"password={TOKEN}", "password=[redacted]"),
    (f"x-api-key: {TOKEN}", "x-api-key: [redacted]"),
    (f"bearer {TOKEN}", "bearer [redacted]"),
    ("postgres://user:hunter2@db/app", "postgres://user:***@db/app"),
])
def test_monitor_redact_masks_credentials(text, expected):
    from jongo.monitor import redact

    shown = redact(text, 500)
    assert expected in shown
    assert TOKEN not in shown and "hunter2" not in shown


def test_monitor_redact_leaves_ordinary_text_alone():
    from jongo.monitor import redact

    for text in ("the token expired", "Basic auth is off", "keyboard=us", "a b c"):
        assert redact(text, 500) == text


# ------------------------------------------------------------------------------ S0.4 logging --


def test_a_failing_tool_is_logged_on_stderr_redacted(tmp_path):
    app = '''
from jongo import Jongo
app = Jongo(__name__, title="t")

@app.tool(read_only=True)
def boom() -> dict:
    """Fails."""
    raise RuntimeError("kaboom token=sk-live-SHOULD-NOT-SHOW-123456")
'''
    lines, stderr = _stdio_lines(tmp_path, app, [_init(), _call(1, "boom")])
    reply = json.loads(lines[-1])
    assert reply["result"]["isError"] is True
    assert "boom" in stderr and "kaboom" in stderr and "J407" in stderr
    assert "SHOULD-NOT-SHOW" not in stderr and "SHOULD-NOT-SHOW" not in b"".join(lines).decode()


def test_failure_logs_through_the_tools_logger(leaky_app, caplog):
    from jongo.mcp import McpServer

    caplog.set_level("ERROR", logger="jongo.tools")
    result = McpServer(leaky_app, tools=None, detail=False).call("leak", {})
    assert result["isError"] is True
    records = [r for r in caplog.records if r.name == "jongo.tools"]
    assert records and "leak" in records[0].getMessage() and TOKEN not in records[0].getMessage()


# ------------------------------------------------------------------- an installed package --


@pytest.fixture
def fake_site_packages(tmp_path, monkeypatch):
    """A directory Jongo treats as site-packages, holding an installed app package."""
    import jongo._site as site_module

    site_dir = tmp_path / "site-packages"
    package = site_dir / "pkg_090_installed"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "server.py").write_text(
        "from jongo import Jongo\n"
        "app = Jongo(__name__, title='installed')\n"
        "@app.tool(read_only=True)\n"
        "def hello() -> str:\n"
        "    \"\"\"Says hello.\"\"\"\n"
        "    return 'hi'\n"
        "cli = app.cli(name='installed', version='1.0')\n", encoding="utf-8")
    monkeypatch.setattr(site_module, "site_packages", lambda: [site_dir.resolve()])
    monkeypatch.syspath_prepend(str(site_dir))
    yield site_dir, package
    for name in [m for m in sys.modules if m.startswith("pkg_090_installed")]:
        del sys.modules[name]


# ------------------------------------------------------------------------ S0.5 site-packages --


def test_an_installed_app_writes_no_secret_file(fake_site_packages, monkeypatch):
    site_dir, package = fake_site_packages
    monkeypatch.delenv("JONGO_SECRET_KEY", raising=False)
    import importlib

    module = importlib.import_module("pkg_090_installed.server")
    assert module.app.secret_source == "ephemeral"
    assert not (package / ".jongo").exists()


def test_install_writes_in_the_current_directory_never_site_packages(fake_site_packages, monkeypatch, tmp_path,
                                                                     capsys):
    from jongo.cli import cmd_mcp_sub

    site_dir, package = fake_site_packages
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    code = cmd_mcp_sub("install", ["--client", "claude-code,cursor", "--write", "--json",
                                   "--app", "pkg_090_installed.server"])
    assert code == 0
    assert (project / ".mcp.json").exists() and (project / ".cursor" / "mcp.json").exists()
    assert sorted(p.name for p in package.iterdir() if p.name != "__pycache__") == ["__init__.py", "server.py"]
    entry = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    (args,) = [e["args"] for e in entry.values()]
    assert args[-1] == "pkg_090_installed.server"  # the module, not a file inside site-packages


def test_install_refuses_to_write_from_inside_site_packages(fake_site_packages, monkeypatch, capsys):
    from jongo.cli import cmd_mcp_sub

    site_dir, package = fake_site_packages
    monkeypatch.chdir(package)
    code = cmd_mcp_sub("install", ["--client", "claude-code", "--write", "--json", "--app",
                                   "pkg_090_installed.server"])
    out = capsys.readouterr().out
    assert code == 8 and json.loads(out)["error"]["code"] == "J474"  # J515 until S9 (PLAN-jongo S0.5)
    assert not (package / ".mcp.json").exists()


# ---------------------------------------------------------------------------- S0.6 manifest --


def test_manifest_and_agents_md_name_the_module_of_an_installed_app(fake_site_packages):
    import importlib

    module = importlib.import_module("pkg_090_installed.server")
    result = run_cli(module.app, ["manifest"])
    stdio = result.json["result"]["mcp"]["stdio"]
    assert stdio[-5:] == ["-m", "jongo", "mcp", "serve", "pkg_090_installed.server"]
    block = run_cli(module.app, ["agents-md"]).json["result"]
    (line,) = [x for x in block.splitlines() if x.startswith("- stdio:")]
    assert "pkg_090_installed.server" in line and "server.py" not in line


def test_manifest_of_a_project_app_still_names_its_file(tmp_path):
    from jongo.agentcli import stdio_target

    app = Jongo("project_app_090", title="p", root=tmp_path)
    assert stdio_target(app, str(tmp_path / "app.py")) == str(tmp_path / "app.py")


def test_json_depth_is_bounded_the_same_on_every_python():
    """0.9.0 CI: Python 3.14 on Linux parsed 100,000 levels; the limit is now explicit (512)."""
    import pytest as _pytest

    from jongo.http import MAX_JSON_DEPTH, loads_bounded

    ok = "[" * MAX_JSON_DEPTH + "]" * MAX_JSON_DEPTH
    assert loads_bounded(ok) is not None and loads_bounded(ok.encode()) is not None
    with _pytest.raises(RecursionError):
        loads_bounded("[" * (MAX_JSON_DEPTH + 1) + "]" * (MAX_JSON_DEPTH + 1))
    text = '{"a": "' + "[" * 2000 + '"}'   # brackets inside a string don't nest
    assert loads_bounded(text) == {"a": "[" * 2000}
    assert loads_bounded('["\\\\", "\\"[[["]') == ["\\", '"[[[']
