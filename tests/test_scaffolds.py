"""jongo new --template app|mcp|cli: each starting point checks clean, passes its own tests, and works."""
import fnmatch
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
PACKAGE = ROOT / "jongo"


def _env():
    env = {**os.environ, "PYTHONPATH": str(ROOT), "JONGO_TRACEBACK": "0"}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_APP", "JONGO_DATABASE"):
        env.pop(name, None)
    return env


def run(cwd, *args):
    return subprocess.run([sys.executable, *args], cwd=cwd, env=_env(), capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("template", ["app", "mcp", "cli"])
def test_each_template_checks_clean_and_passes_its_tests(tmp_path, template):
    made = run(tmp_path, "-m", "jongo", "new", "site", "--template", template)
    assert made.returncode == 0, made.stderr
    site = tmp_path / "site"
    report = json.loads(run(site, "-m", "jongo", "check", "--json").stdout)
    assert report["ok"] and report["problems"] == [] and report["warnings"] == [], report
    tests = run(site, "-m", "pytest", "-q", "-p", "no:cacheprovider")
    assert tests.returncode == 0, tests.stdout + tests.stderr
    assert not (site / "db.sqlite3").exists(), "the scaffold's tests wrote to the app's real database"
    assert (site / "CLAUDE.md").read_text(encoding="utf-8") == "@AGENTS.md\n"
    if template == "app":
        return
    assert run(site, "-m", "jongo", "migrate").returncode == 0
    listed = json.loads(run(site, "-m", "jongo", "mcp", "list").stdout)["result"]
    assert [t["name"] for t in listed["tools"]] == ["add_bookmark", "delete_bookmark", "list_bookmarks"]
    pyproject = (site / "pyproject.toml").read_text(encoding="utf-8")
    assert 'py-modules = ["app"]' in pyproject
    if template == "mcp":
        assert json.loads((site / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["site"]["args"] == ["mcp", "serve", "app.py"]
    else:
        assert '[project.scripts]\nsite = "app:cli"' in pyproject
        entry = run(site, "-c", "import sys, app; sys.exit(app.cli(['add-bookmark', '--link', 'https://x.example', "
                                "'--title', 'X']))")
        assert entry.returncode == 0 and json.loads(entry.stdout)["result"]["title"] == "X"


def test_every_scaffolds_file_is_shipped_in_the_wheel():
    """pyproject's package-data globs must cover every template file, or `jongo new --template` breaks once installed."""
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if line.startswith("jongo = ["))
    globs = json.loads(line.split("=", 1)[1])
    for path in (PACKAGE / "scaffolds").rglob("*"):
        if path.is_dir() or "__pycache__" in path.parts:
            continue
        relative = str(path.relative_to(PACKAGE)).replace(os.sep, "/")
        assert any(fnmatch.fnmatchcase(relative, g) and relative.count("/") == g.count("/") for g in globs), relative


def test_the_tool_server_template(tmp_path):
    """`jongo new --template tool-server`: an installable package with its own command that checks clean,
    passes its tests against a fake API, serves over stdio through its console script, installs a
    pinned entry for Claude Code in a temporary HOME, and verifies its lock."""
    sys.path.insert(0, str(Path(__file__).parent))
    from standalone_helpers import init, stdio_session

    made = run(tmp_path, "-m", "jongo", "new", "acme-tools", "--template", "tool-server")
    assert made.returncode == 0, made.stderr
    project = tmp_path / "acme-tools"
    pyproject = (project / "pyproject.toml").read_text(encoding="utf-8")
    assert 'acme-tools = "acme_tools.server:main"' in pyproject and "py-modules" not in pyproject
    assert '"jongo>=' in pyproject and ",<0." in pyproject or ",<1." in pyproject
    assert not (project / ".mcp.json").exists() and (project / "tools.lock").exists()
    assert not list(project.rglob("__pycache__"))
    workflow = (project / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    assert all("@" in line and "#" in line for line in workflow.splitlines() if "uses:" in line)  # pinned by SHA
    env = {**_env(), "PYTHONPATH": os.pathsep.join([str(project / "src"), str(ROOT)]),
           "ACME_TOOLS_API_TOKEN": "sk-fake-0123456789abcdef", "HOME": str(tmp_path / "home"),
           "USERPROFILE": str(tmp_path / "home")}
    (tmp_path / "home").mkdir()
    tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=project, env=env,
                           capture_output=True, text=True, timeout=120)
    assert tests.returncode == 0, tests.stdout + tests.stderr
    check = subprocess.run([sys.executable, "-m", "jongo", "check", "--json", "acme_tools.server"], cwd=project,
                           env=env, capture_output=True, text=True, timeout=120)
    report = json.loads(check.stdout)
    assert check.returncode == 0 and report["problems"] == [], report
    # "installed": a dist-info and a console script, as pip would lay them out
    site = tmp_path / "site"
    info = site / "acme_tools-0.1.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-tools\nVersion: 0.1.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[console_scripts]\nacme-tools = acme_tools.server:main\n",
                                           encoding="utf-8")
    (info / "top_level.txt").write_text("acme_tools\n", encoding="utf-8")
    (tmp_path / "bin").mkdir()
    script = tmp_path / "bin" / "acme-tools"
    script.write_text(f"#!{sys.executable}\nimport sys\nfrom acme_tools.server import main\nsys.exit(main())\n",
                      encoding="utf-8")
    env["PYTHONPATH"] = os.pathsep.join([str(site), env["PYTHONPATH"]])
    argv = [sys.executable, str(script)]
    (tmp_path / "home" / "acme-tools-notes").mkdir()  # the declared root; doctor fails a missing one (J460)
    doctor = subprocess.run([*argv, "doctor", "--json"], cwd=project, env=env, capture_output=True, text=True,
                            timeout=60)
    assert json.loads(doctor.stdout)["result"]["summary"]["fail"] == 0, doctor.stdout
    lines, stderr, _ = stdio_session([*argv, "mcp", "serve"], [init()], env=env, cwd=project)
    info_ = json.loads(lines[0])["result"]["serverInfo"]
    assert (info_["name"], info_["version"]) == ("acme-tools", "0.1.0"), stderr
    installed = subprocess.run([*argv, "mcp", "install", "--client", "claude-code", "--write", "--json"],
                               cwd=project, env=env, capture_output=True, text=True, timeout=60)
    assert installed.returncode == 0, installed.stdout + installed.stderr
    entry = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["acme-tools"]
    assert entry["command"] == "uvx" and entry["args"][:2] == ["--from", "acme-tools==0.1.0"]
    assert "sk-fake" not in (project / ".mcp.json").read_text(encoding="utf-8")
    assert subprocess.run([*argv, "mcp", "verify"], cwd=project, env=env, capture_output=True,
                          timeout=60).returncode == 0


def test_fake_upstream_attaches_only_in_tests(monkeypatch):
    from jongo import ToolServer
    from jongo.testing import FakeUpstream

    app = ToolServer("fake-test", version="1")
    api = app.upstream("api", "https://api.example.com/v1")
    with FakeUpstream({"GET /x": {"ok": True}, "POST /y": (201, {"made": 1}, {"X-Id": "9"})}) as fake:
        fake.attach(api)
        assert api.get("/x").json() == {"ok": True}
        response = api.post("/y", json={"a": 1})
        assert (response.status, response.headers["x-id"]) == (201, "9")
        assert [r["path"] for r in fake.requests] == ["/x", "/y"]
        monkeypatch.delitem(sys.modules, "pytest")
        monkeypatch.delenv("JONGO_TESTING", raising=False)
        with pytest.raises(Exception) as caught:
            fake.attach(api)
        assert caught.value.code == "J440"
    assert api.base_url == "https://api.example.com/v1"  # restored after the block
