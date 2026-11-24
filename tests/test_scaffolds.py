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
    assert (site / "CLAUDE.md").read_text() == "@AGENTS.md\n"
    if template == "app":
        return
    assert run(site, "-m", "jongo", "migrate").returncode == 0
    listed = json.loads(run(site, "-m", "jongo", "mcp", "list").stdout)["result"]
    assert [t["name"] for t in listed["tools"]] == ["add_bookmark", "delete_bookmark", "list_bookmarks"]
    pyproject = (site / "pyproject.toml").read_text()
    assert 'py-modules = ["app"]' in pyproject
    if template == "mcp":
        assert json.loads((site / ".mcp.json").read_text())["mcpServers"]["site"]["args"] == ["mcp", "serve", "app.py"]
    else:
        assert '[project.scripts]\nsite = "app:cli"' in pyproject
        entry = run(site, "-c", "import sys, app; sys.exit(app.cli(['add-bookmark', '--link', 'https://x.example', "
                                "'--title', 'X']))")
        assert entry.returncode == 0 and json.loads(entry.stdout)["result"]["title"] == "X"


def test_every_scaffolds_file_is_shipped_in_the_wheel():
    """pyproject's package-data globs must cover every template file, or `jongo new --template` breaks once installed."""
    text = (ROOT / "pyproject.toml").read_text()
    line = next(line for line in text.splitlines() if line.startswith("jongo = ["))
    globs = json.loads(line.split("=", 1)[1])
    for path in (PACKAGE / "scaffolds").rglob("*"):
        if path.is_dir() or "__pycache__" in path.parts:
            continue
        relative = str(path.relative_to(PACKAGE)).replace(os.sep, "/")
        assert any(fnmatch.fnmatchcase(relative, g) and relative.count("/") == g.count("/") for g in globs), relative
