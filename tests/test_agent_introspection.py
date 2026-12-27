"""describe, context and check know about the agent surfaces: each row of the check table, fixed and failing."""
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_helpers import NOTES_SOURCE, build_notes_app, fresh_registries
from jongo import Jongo, describe
from jongo.http import Response
from jongo.introspect import check, context

ROOT = Path(__file__).parent.parent


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        yield build_notes_app()


def found(report, code=None, name=None, *, kind="problems"):
    return [p for p in report[kind] if (code is None or p.get("code") == code) and (name is None or p["name"] == name)]


def test_the_notes_app_is_clean_and_counted(app):
    report = check(app)
    assert report["ok"] and report["problems"] == [], report["problems"]
    assert [w["name"] for w in report["warnings"]] == ["export_notes"], "a bare dict promises no output shape"
    assert report["counts"]["tools"] == 4 and report["counts"]["resources"] == 2 and report["counts"]["prompts"] == 1


def test_j426_destructive_unstated(app):
    @app.tool
    def archive_note(note_id: int) -> bool:
        """Archive a note."""
        return True

    assert found(check(app), "J426", "archive_note") and not check(app)["ok"]
    app.tools["archive_note"].destructive = False
    assert not found(check(app), "J426")


def test_j427_no_description_on_tools_resources_and_prompts(app):
    @app.tool(read_only=True)
    def silent() -> int:
        return 1

    @app.resource("notes://silent")
    def silent_resource() -> str:
        return ""

    @app.prompt
    def silent_prompt() -> str:
        return ""

    report = check(app)
    assert {p["kind"] for p in found(report, "J427")} == {"tool", "resource", "prompt"}
    app.tools["silent"].description = "Says something now."
    app.resources["notes://silent"].description = "A resource."
    app.prompts["silent_prompt"].description = "A prompt."
    assert not found(check(app), "J427")


@pytest.mark.parametrize("annotation", [Response, Iterator[int], Jongo])
def test_j430_a_return_annotation_json_cant_carry(app, annotation):
    def make():
        def returns_something() -> int:
            """Returns something."""
            return 1
        returns_something.__annotations__["return"] = annotation
        return returns_something

    app.tool(read_only=True)(make())
    assert found(check(app), "J437", "returns_something")


def test_j430_not_for_a_class_with_to_dict(app):
    class Row:
        def to_dict(self):
            return {}

    def fine() -> Row:
        """Fine."""
        return Row()

    app.tool(read_only=True)(fine)
    assert not found(check(app), "J437")


def test_j405_an_argument_hint_that_never_resolves(app):
    namespace = {"app": app}
    # guard: allow J524 the test builds a tool from source on purpose
    exec("@app.tool(read_only=True)\ndef ghost(x: 'Nowhere') -> int:\n    'Ghost.'\n    return 1\n", namespace)
    assert found(check(app), "J405", "ghost")


def test_j423_an_example_that_doesnt_validate(app):
    @app.tool(read_only=True, examples=[{"limit": "many"}, {"nope": 1}, {}])
    def page(limit: int) -> int:
        """Page."""
        return limit

    problems = found(check(app), "J423", "page")
    assert len(problems) == 3 and "examples[0]" in problems[0]["message"]
    app.tools["page"].examples = [{"limit": 3}]
    assert not found(check(app), "J423")


def test_warnings(app):
    @app.tool(read_only=True)
    def delete_everything() -> int:
        """Sounds bad but reads."""
        return 0

    @app.tool(destructive=False, description="x" * 2100)
    def wordy() -> int:
        return 0

    @app.tool(read_only=True)
    def many(a: int, b: int, c: int, d: int, e: int, f: int) -> int:
        """Six arguments."""
        return 0

    @app.tool(read_only=True, name="list")
    def listing() -> int:
        """Named like a built-in."""
        return 0

    @app.tool(read_only=True)
    def clashes(user: str) -> str:
        """An argument named like a CLI flag."""
        return user

    @app.tool(read_only=True)
    def untyped():
        """No return annotation."""
        return 1

    app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read"]}})
    warnings = check(app)["warnings"]
    text = json.dumps(warnings)
    for needle in ("delete_everything sounds destructive", "wordy's description is 2100 characters",
                   "many has 6 arguments", "only as `call list`", "--arg-user", "untyped has no specific return",
                   "notes:delete", "notes:write"):
        assert needle in text, needle
    assert check(app)["ok"] is True, "warnings don't fail the check"


def test_describe_has_the_surfaces_and_stays_json(app):
    app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read"], "user": "agent"}})
    app.cli(name="notes", version="2.0")
    d = describe(app)
    json.dumps(d)
    assert [t["name"] for t in d["tools"]] == ["add_note", "delete_note", "export_notes", "list_notes"]
    assert d["tools"][1]["annotations"]["destructiveHint"] is True and d["tools"][1]["scopes"] == ["notes:delete"]
    assert [r["uri"] for r in d["resources"]] == ["notes://note/{note_id}", "notes://recent"]
    assert d["prompts"][0]["arguments"][0] == {"name": "topic", "required": True}
    assert d["cli"]["name"] == "notes" and [c["name"] for c in d["cli"]["commands"]][0] == "add-note"
    assert d["app"]["mcp"] == "/_jongo/mcp"
    assert d["app"]["mcp_endpoint"]["tokens"] == [
        {"env": "JONGO_MCP_TOKEN", "scopes": ["*"], "user": None, "set": False},
        {"env": "NOTES_AGENT_TOKEN", "scopes": ["notes:read"], "user": "agent", "set": False}]


def test_context_has_a_tools_for_agents_section(app):
    text = context(app)
    assert "## Tools for agents (4)" in text and "| `delete_note` | Delete a note permanently. | destructive |" in text
    assert "prompt `summarise_notes(topic, tone?)`" in text and "jongo mcp serve" in text


def _env():
    env = {**os.environ, "PYTHONPATH": str(ROOT), "JONGO_TRACEBACK": "0"}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_APP"):
        env.pop(name, None)
    return env


def test_context_update_rewrites_only_its_block_and_is_idempotent(tmp_path):
    (tmp_path / "app.py").write_text(NOTES_SOURCE, encoding="utf-8")
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# Notes\n\nKeep this.\n", encoding="utf-8")

    def update():
        done = subprocess.run([sys.executable, "-m", "jongo", "context", "--update", "AGENTS.md"], cwd=tmp_path,
                              env=_env(), capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert "updated" in update()
    first = agents.read_text(encoding="utf-8")
    assert first.startswith("# Notes\n\nKeep this.\n") and "| `delete-note` |" in first and "notes add-note" in first
    assert "unchanged" in update() and agents.read_text(encoding="utf-8") == first
    agents.write_text(first.replace("Keep this.", "Edited.") + "Tail.\n", encoding="utf-8")
    update()
    assert agents.read_text(encoding="utf-8").startswith("# Notes\n\nEdited.\n") and agents.read_text(encoding="utf-8").endswith("Tail.\n")


@pytest.mark.parametrize("target", ["examples/todo/app.py"] + sorted(
    str(p.relative_to(ROOT)) for p in (ROOT / "examples" / "patterns").glob("[0-9]*.py")))
def test_every_example_checks_clean(target, tmp_path):
    path = ROOT / target
    done = subprocess.run([sys.executable, "-m", "jongo", "check", "--json", str(path)], cwd=tmp_path, env=_env(),
                          capture_output=True, text=True, timeout=120)
    report = json.loads(done.stdout)
    assert report["ok"], report["problems"]
    assert not [w for w in report["warnings"] if w["kind"] in ("tool", "mcp")], report["warnings"]
