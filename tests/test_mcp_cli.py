"""jongo mcp serve | list | call | read | prompt | config | install."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_helpers import NOTES_SOURCE
from jongo.mcp_client import McpClient

HERE = Path(__file__).parent
SECRET = "do-not-print-this-" + "s" * 20


def _env(**extra):
    env = {**os.environ, "PYTHONPATH": str(HERE.parent), "JONGO_TRACEBACK": "0", **extra}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_MCP_TOKEN", "JONGO_APP"):
        env.pop(name, None)
    return env


@pytest.fixture()
def project(tmp_path):
    (tmp_path / "app.py").write_text(NOTES_SOURCE, encoding="utf-8")
    setup = "import app\nfrom jongo import db, auth\ndb.migrate()\nauth.User.create_user('root', 'pw', is_admin=True)\n"
    assert subprocess.run([sys.executable, "-c", setup], cwd=tmp_path, env=_env(), timeout=60).returncode == 0
    return tmp_path


def jongo(project, *args, env=None, stdin=None):
    return subprocess.run([sys.executable, "-m", "jongo", *args], cwd=project, env=env or _env(), input=stdin,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("era", ["modern", "legacy"])
def test_serve_offers_the_app_profile_and_no_jongo_tools(project, era):
    argv = [sys.executable, "-m", "jongo", "mcp", "serve", "app.py", "--user", "root"]
    with McpClient.stdio(argv, cwd=project, env=_env(), era=era) as client:
        assert client.tool_names() == ["add_note", "delete_note", "export_notes", "list_notes"]
        assert [r["uri"] for r in client.list_resources()] == ["notes://recent"]
        assert client.call("add_note", data={"title": "Over stdio"})["title"] == "Over stdio"
    with McpClient.stdio(argv + ["--dev-tools"], cwd=project, env=_env(), era=era) as client:
        assert "jongo_check" in client.tool_names()
    with McpClient.stdio([*argv, "--scopes", "notes:read"], cwd=project, env=_env(), era=era) as client:
        assert client.tool_names() == ["export_notes", "list_notes"]


def test_serve_refuses_an_unknown_user(project):
    done = jongo(project, "mcp", "serve", "app.py", "--user", "ghost", stdin="")
    assert done.returncode == 2 and json.loads(done.stdout)["error"]["code"] == "J517"


def test_list_read_and_prompt(project):
    listed = json.loads(jongo(project, "mcp", "list").stdout)["result"]
    assert [t["name"] for t in listed["tools"]] == ["add_note", "delete_note", "export_notes", "list_notes"]
    assert listed["resource_templates"][0]["uriTemplate"] == "notes://note/{note_id}"
    assert listed["prompts"][0]["name"] == "summarise_notes"
    assert "jongo_check" in [t["name"] for t in json.loads(jongo(project, "mcp", "list", "--dev-tools").stdout)
                             ["result"]["tools"]]
    assert json.loads(jongo(project, "mcp", "read", "notes://recent").stdout)["result"] == []
    prompt = json.loads(jongo(project, "mcp", "prompt", "summarise_notes", "topic=milk", "tone=dry").stdout)
    assert "about milk in a dry tone" in prompt["result"]["messages"][0]["content"]["text"]
    missing = jongo(project, "mcp", "read", "notes://note/9")
    assert missing.returncode == 2 and json.loads(missing.stdout)["ok"] is False


def test_call_follows_the_exit_status_table(project):
    def call(*args):
        done = jongo(project, "mcp", "call", *args)
        return done.returncode, json.loads(done.stdout)

    code, out = call("add_note", '{"data": {"title": "x"}}')
    assert code == 4 and out["error"]["code"] == "J208"
    code, out = call("add_note", '{"data": {"title": "x"}}', "--user", "root")
    assert code == 0 and out["result"]["title"] == "x"
    note_id = out["result"]["id"]
    assert call("delete_note", json.dumps({"note": note_id}), "--user", "root")[0] == 5
    assert call("delete_note", json.dumps({"note": note_id}), "--user", "root", "--dry-run")[0] == 0
    assert call("delete_note", json.dumps({"note": note_id}), "--user", "root", "--yes")[0] == 0
    assert call("delete_note", json.dumps({"note": note_id}), "--user", "root", "--yes")[0] == 3
    assert call("list_notes", "{bad")[0] == 2
    assert call("no_such_tool")[0] == 2
    assert call("list_notes", "--url", "http://127.0.0.1:9/_jongo/mcp")[0] == 7
    missing_app = subprocess.run([sys.executable, "-m", "jongo", "mcp", "call", "list_notes", "--app", "nope.py"],
                                 cwd=project, env=_env(), capture_output=True, text=True, timeout=60)
    assert missing_app.returncode == 8


def test_config_parses_for_every_client_and_never_holds_the_token(project):
    env = _env(NOTES_AGENT_TOKEN=SECRET, JONGO_MCP_TOKEN=SECRET)
    for transport in ("stdio", "http"):
        clients = "claude-code,cursor,codex" + (",claude-desktop" if transport == "stdio" else "")
        args = ["mcp", "config", "--client", clients, "--transport", transport, "--json"]
        if transport == "http":
            args += ["--url", "https://notes.example.com/_jongo/mcp"]
        done = jongo(project, *args, env=env)
        assert done.returncode == 0, done.stdout + done.stderr
        assert SECRET not in done.stdout + done.stderr
        configs = {c["client"]: c for c in json.loads(done.stdout)["result"]}
        for name, config in configs.items():
            if name == "codex":
                if sys.version_info >= (3, 11):
                    import tomllib

                    table = tomllib.loads(config["toml"])["mcp_servers"]["notes"]
                    assert table.get("args", [])[-2:] == (["serve", str((project / "app.py").resolve())]
                                                          if transport == "stdio" else [])
            else:
                json.dumps(config["entry"])
        if transport == "stdio":
            assert configs["claude-code"]["command"].startswith("claude mcp add --transport stdio notes -- ")
            assert configs["claude-code"]["entry"]["args"][:4] == ["-m", "jongo", "mcp", "serve"]
        else:
            assert configs["claude-code"]["entry"]["headers"] == {"Authorization": "Bearer ${NOTES_AGENT_TOKEN}"}
            assert "--header 'Authorization: Bearer ${NOTES_AGENT_TOKEN}'" in configs["claude-code"]["command"]
            assert configs["codex"]["toml"].endswith('bearer_token_env_var = "NOTES_AGENT_TOKEN"\n')
    refused = jongo(project, "mcp", "config", "--client", "claude-desktop", "--transport", "http", "--url", "x")
    assert refused.returncode == 2


def test_install_shows_then_merges_with_a_backup_and_is_idempotent(project):
    existing = {"mcpServers": {"other": {"command": "other-server"}}, "keep": True}
    (project / ".mcp.json").write_text(json.dumps(existing), encoding="utf-8")
    before = (project / ".mcp.json").read_text(encoding="utf-8")
    shown = jongo(project, "mcp", "install", "--client", "claude-code,cursor")
    assert shown.returncode == 0 and (project / ".mcp.json").read_text(encoding="utf-8") == before
    assert not (project / ".cursor").exists(), "without --write nothing changes"
    written = jongo(project, "mcp", "install", "--client", "claude-code,cursor", "--write", "--json")
    assert written.returncode == 0, written.stdout
    merged = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert merged["keep"] is True and merged["mcpServers"]["other"] == {"command": "other-server"}
    assert merged["mcpServers"]["notes"]["args"][-2:] == ["serve", str((project / "app.py").resolve())]
    assert json.loads((project / ".mcp.json.bak").read_text(encoding="utf-8")) == existing
    assert json.loads((project / ".cursor" / "mcp.json").read_text(encoding="utf-8"))["mcpServers"]["notes"]["command"]
    stamp = (project / ".mcp.json").stat().st_mtime_ns
    again = json.loads(jongo(project, "mcp", "install", "--client", "claude-code", "--write", "--json").stdout)
    assert again["result"][0]["changed"] is False and (project / ".mcp.json").stat().st_mtime_ns == stamp
    home = project / "home"
    home.mkdir()
    desktop = jongo(project, "mcp", "install", "--client", "claude-desktop,codex", "--write", "--json",
                    env=_env(HOME=str(home), APPDATA=str(home), XDG_CONFIG_HOME=str(home / ".config")))
    results = {r["client"]: r for r in json.loads(desktop.stdout)["result"]}
    assert results["claude-desktop"]["written"] is False and "--user-scope" in results["claude-desktop"]["note"]
    assert results["codex"]["file"] is None, "Codex is print-only"
    user = jongo(project, "mcp", "install", "--client", "claude-desktop", "--write", "--user-scope", "--json",
                 env=_env(HOME=str(home), APPDATA=str(home), XDG_CONFIG_HOME=str(home / ".config")))
    target = Path(json.loads(user.stdout)["result"][0]["file"])
    assert target.is_relative_to(home) and json.loads(target.read_text(encoding="utf-8"))["mcpServers"]["notes"]


def test_list_over_url_against_a_live_server(project):
    from test_mcp_client import running

    env = _env(NOTES_ADMIN_TOKEN="admin-token-" + "q" * 20)
    with running(project, env, "run") as url:
        done = jongo(project, "mcp", "list", "--url", url, "--token-env", "NOTES_ADMIN_TOKEN", env=env)
        assert [t["name"] for t in json.loads(done.stdout)["result"]["tools"]] == \
            ["add_note", "delete_note", "export_notes", "list_notes"]
        refused = jongo(project, "mcp", "list", "--url", url, env=env)
        assert refused.returncode == 4 and json.loads(refused.stdout)["error"]["code"] == "J420"
