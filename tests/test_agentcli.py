"""The agent CLI: the shared contract (envelope, exit statuses, flags, --dry-run, --yes, --url) end to end."""
import contextlib
import io
import json
import os
import random
import subprocess
import sys
import typing
from pathlib import Path
from typing import Literal, Optional, TypedDict

import pytest

from agent_helpers import NOTES_SOURCE, build_notes_app, fresh_registries
from jongo import auth, db, server
from jongo.agentcli import EXIT_CODES, MARK_END, MARK_START, main
from jongo.mcp import McpServer
from jongo.testing import run_cli

HERE = Path(__file__).parent


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        app = build_notes_app()
        app.cli(name="notes", version="1.0.0")
        auth.User.create_user("root", "pw", is_admin=True)
        auth.User.create_user("ann", "pw")
        yield app


def note(app, title="Keep"):
    return app.t.Note.create(title=title)


# ============================================================== one test per exit status ==


def test_exit_0_success_and_the_envelope(app):
    result = run_cli(app, ["add-note", "--data", '{"title": "Buy milk"}', "--user", "ann"])
    assert result.exit_code == 0
    assert result.json == {"ok": True, "tool": "add_note",
                           "result": {"id": 1, "title": "Buy milk", "body": "", "archived": False}}
    assert result.stdout.count("\n") == 1 and result.stdout.endswith("}\n"), "one document, one line"


def test_exit_1_the_tool_failed(app):
    @app.tool(read_only=True)
    def explode() -> int:
        """Boom."""
        raise RuntimeError("kaput")

    result = run_cli(app, ["explode"])
    assert result.exit_code == 1 and result.json["error"]["code"] == "J407"


@pytest.mark.parametrize("argv, code", [
    (["nope"], "J517"),                                        # unknown command
    (["list-notes", "--colour", "red"], "J517"),               # unknown flag
    (["list-notes", "--limit", "many"], "J517"),               # a value of the wrong type
    (["list-notes", "--status", "deleted"], "J517"),           # not one of the choices
    (["add-note", "--data", "{bad", "--user", "ann"], "J517"),  # bad JSON
    (["list-notes", "--input", "[1]"], "J517"),                # --input isn't an object
    (["add-note", "--data", '{"title": ""}', "--user", "ann"], "J304"),   # field errors
    (["call", "list_notes", '{"limit": "x"}'], "J403"),        # J403 from the pipeline
    (["list-notes", "stray"], "J517"),                         # a positional word
])
def test_exit_2_usage_and_invalid_arguments(app, argv, code):
    result = run_cli(app, argv)
    assert result.exit_code == 2 and result.json["ok"] is False and result.json["error"]["code"] == code, \
        result.stdout


def test_exit_3_not_found(app):
    result = run_cli(app, ["delete-note", "--note", "99", "--user", "root", "--yes"])
    assert result.exit_code == 3 and result.json["error"]["code"] == "J411"


def test_exit_4_not_permitted(app):
    anonymous = run_cli(app, ["add-note", "--data", '{"title": "x"}'])
    assert anonymous.exit_code == 4 and anonymous.json["error"]["code"] == "J208"
    assert "--user" in anonymous.json["error"]["hint"] or "Sign in" in anonymous.json["error"]["hint"]
    not_admin = run_cli(app, ["delete-note", "--note", str(note(app).id), "--user", "ann", "--yes"])
    assert not_admin.exit_code == 4 and not_admin.json["error"]["code"] == "J209"


def test_exit_5_confirmation_required_off_a_terminal(app):
    target = note(app)
    result = run_cli(app, ["delete-note", "--note", str(target.id), "--user", "root"])
    assert result.exit_code == 5 and result.json["error"]["code"] == "J429"
    assert "--dry-run" in result.json["error"]["hint"]
    assert app.t.calls.get("delete_note") is None and app.t.Note.all().count() == 1


def test_exit_6_rate_limited(app):
    @app.tool(read_only=True)
    @server(rate_limit="1/minute")
    def once() -> int:
        """Only once a minute."""
        return 1

    assert run_cli(app, ["once"]).exit_code == 0
    limited = run_cli(app, ["once"])
    assert limited.exit_code == 6 and limited.json["error"]["code"] == "J213"
    assert limited.json["error"]["retry_after"] >= 1


def test_exit_7_unavailable(app, tmp_path):
    unreachable = run_cli(app, ["list", "--url", "http://127.0.0.1:9/_jongo/mcp"])
    assert unreachable.exit_code == 7 and unreachable.json["error"]["code"] == "J518"
    (tmp_path / "dir.sqlite3").mkdir()
    db.close_connections()
    db.configure(str(tmp_path / "dir.sqlite3"))
    down = run_cli(app, ["list-notes"])
    assert down.exit_code == 7 and down.json["error"]["code"] in ("J300", "J301", "J303")


def test_exit_8_the_app_could_not_be_loaded(tmp_path):
    missing = subprocess.run([sys.executable, "-m", "jongo", "cli", "--app", "missing.py", "list"], cwd=tmp_path,
                             capture_output=True, text=True, timeout=60, env=_env())
    assert missing.returncode == 8 and json.loads(missing.stdout)["error"]["code"] == "J503"
    (tmp_path / "app.py").write_text("raise RuntimeError('broken at import')\n", encoding="utf-8")
    broken = subprocess.run([sys.executable, "-m", "jongo", "cli", "list"], cwd=tmp_path, capture_output=True,
                            text=True, timeout=60, env=_env())
    assert broken.returncode == 8 and json.loads(broken.stdout)["error"]["code"] == "J509"


def test_exit_130_interrupted(app):
    @app.tool(read_only=True)
    def stuck() -> int:
        """Never finishes."""
        raise KeyboardInterrupt

    result = run_cli(app, ["stuck"])
    assert result.exit_code == 130 and result.json["error"]["code"] == "J438"


def test_the_exit_table_is_the_shared_one():
    assert sorted(EXIT_CODES) == [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 130]
    assert "reserved" in EXIT_CODES[9] and "reserved" in EXIT_CODES[10]


# ======================================================================= the conventions ==


def test_dry_run_never_calls_and_has_the_shared_shape(app):
    target = note(app)
    result = run_cli(app, ["delete-note", "--note", str(target.id), "--user", "root", "--dry-run"])
    assert result.exit_code == 0 and result.json == {"ok": True, "dry_run": True, "command": "delete-note",
                                                     "arguments": {"note": target.id}, "destructive": True,
                                                     "would_run": True}
    refused = run_cli(app, ["delete-note", "--note", str(target.id), "--user", "ann", "--dry-run"])
    assert refused.exit_code == 4 and refused.json["would_run"] is False
    assert refused.json["refusal"]["code"] == "J209" and refused.json["ok"] is True
    for argv in (["list-notes", "--dry-run"], ["export-notes", "--dry-run"],
                 ["add-note", "--data", '{"title": "x"}', "--user", "ann", "--dry-run"]):
        assert run_cli(app, argv).exit_code == 0
    assert app.t.calls == {}, "--dry-run never calls the function"
    assert app.t.Note.all().count() == 1


def test_yes_runs_and_a_terminal_is_asked(app):
    first, second = note(app, "one"), note(app, "two")
    declined = run_cli(app, ["delete-note", "--note", str(first.id), "--user", "root", "--text"], tty=True,
                       input="n\n")
    assert declined.exit_code == 5 and f"Delete note {first.id}?" in declined.stderr
    accepted = run_cli(app, ["delete-note", "--note", str(first.id), "--user", "root", "--text"], tty=True,
                       input="y\n")
    assert accepted.exit_code == 0 and app.t.Note.filter(id=first.id).count() == 0
    assert run_cli(app, ["delete-note", "--note", str(second.id), "--user", "root", "-y"]).exit_code == 0


def test_json_off_a_terminal_text_on_one(app):
    note(app, "Café")
    piped = run_cli(app, ["list-notes"])
    assert piped.json["result"][0]["title"] == "Café" and "Café" in piped.stdout, "UTF-8, not \\u escapes"
    tty = run_cli(app, ["list-notes"], tty=True)
    assert tty.json is None or not isinstance(tty.json, dict) or "ok" not in tty.json
    assert '"title": "Café"' in tty.stdout
    assert run_cli(app, ["list-notes", "--json"], tty=True).json["ok"] is True
    assert run_cli(app, ["list-notes", "--text"]).stdout.startswith("[\n")
    raw = run_cli(app, ["list-notes", "--raw"])
    assert json.loads(raw.stdout)[0]["title"] == "Café"
    failing = run_cli(app, ["nope", "--raw"])
    assert failing.json["ok"] is False, "--raw still prints the envelope for a failure"
    text_error = run_cli(app, ["nope"], tty=True, env={"NO_COLOR": "1"})
    assert text_error.stdout == "" and "error: [J517]" in text_error.stderr


def test_input_dash_reads_stdin_and_flags_override(app):
    result = run_cli(app, ["list-notes", "--input", "-", "--limit", "1"], input='{"status": "all", "limit": 9}')
    assert result.exit_code == 0
    shown = run_cli(app, ["list-notes", "--input", "-", "--limit", "1", "--dry-run"],
                    input='{"status": "all", "limit": 9}')
    assert shown.json["arguments"] == {"status": "all", "limit": 1}


def test_nothing_reads_stdin_without_a_dash(tmp_path):
    (tmp_path / "app.py").write_text(NOTES_SOURCE, encoding="utf-8")
    assert subprocess.run([sys.executable, "-m", "jongo", "migrate"], cwd=tmp_path, env=_env(),
                          capture_output=True, timeout=60).returncode == 0
    process = subprocess.Popen([sys.executable, "-m", "jongo", "cli", "list-notes"], cwd=tmp_path, env=_env(),
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        assert process.wait(timeout=5) == 0, "an open, empty stdin must not hang the CLI"
        out = process.stdout.read()
    finally:
        process.stdin.close()
        if process.poll() is None:
            process.kill()
    assert json.loads(out)["ok"] is True


def test_a_reserved_name_is_reachable_through_call(app):
    @app.tool(read_only=True, name="list")
    def list_everything() -> int:
        """A tool called list."""
        return 7

    assert run_cli(app, ["list"]).json["result"][0]["name"] in ("add-note", "list"), "list is the built-in"
    assert run_cli(app, ["call", "list"]).json["result"] == 7


def test_schema_and_describe_match_tools_list(app):
    listed = {t["name"]: t for t in McpServer(app, tools=None).tools()}
    for command, tool in (("add-note", "add_note"), ("delete-note", "delete_note"), ("export-notes", "export_notes")):
        schema = run_cli(app, ["schema", command]).json["result"]
        assert schema["input_schema"] == listed[tool]["inputSchema"]
        assert schema["output_schema"] == listed[tool].get("outputSchema")
        assert schema["annotations"] == listed[tool]["annotations"]
        assert run_cli(app, ["describe", command]).json["result"] == schema
    manifest = run_cli(app, ["manifest"]).json["result"]
    assert manifest["manifest"] == 1 and manifest["name"] == "notes" and manifest["version"] == "1.0.0"
    assert manifest["framework"]["name"] == "jongo" and set(manifest["exit_codes"]) >= {"0", "8", "130"}
    assert [c["name"] for c in manifest["commands"]] == ["add-note", "delete-note", "export-notes", "list-notes"]
    command = manifest["commands"][0]
    assert {"name", "title", "description", "input_schema", "output_schema", "annotations", "destructive",
            "needs_yes", "examples"} <= set(command)
    assert command["examples"][0]["command"] == "notes add-note --data '{\"title\": \"Buy milk\"}'"
    assert manifest["mcp"]["stdio"][-3:-1] == ["mcp", "serve"]
    assert run_cli(app, ["describe"]).json["result"] == manifest, "bare describe is the manifest"


def test_help_and_version(app):
    help_text = run_cli(app, ["delete-note", "--help"]).stdout
    for needle in ("--note INTEGER", "destructive: needs --yes", "exit status:", "  5  confirmation required"):
        assert needle in help_text, needle
    assert "notes add-note --data" in run_cli(app, ["add-note", "--help"]).stdout
    overview = run_cli(app, [])
    assert overview.exit_code == 0 and "delete-note" in overview.stdout and "agents-md" in overview.stdout
    assert run_cli(app, ["version"]).json["result"] == {"name": "notes", "version": "1.0.0",
                                                         "jongo": __import__("jongo").__version__}


def test_agents_md_writes_only_its_block_and_is_idempotent(app, tmp_path):
    target = tmp_path / "AGENTS.md"
    target.write_text("# My project\n\nHand-written notes.\n", encoding="utf-8")
    first = run_cli(app, ["agents-md", "--write", str(target)])
    assert first.exit_code == 0 and first.json["result"]["changed"] is True
    text = target.read_text(encoding="utf-8")
    assert text.startswith("# My project\n\nHand-written notes.\n") and MARK_START in text and MARK_END in text
    assert "| `delete-note` | Delete a note permanently. | yes |" in text
    assert run_cli(app, ["agents-md", "--write", str(target)]).json["result"]["changed"] is False
    target.write_text(text.replace("Hand-written notes.", "Edited by hand.") + "\nAfter the block.\n", encoding="utf-8")
    run_cli(app, ["agents-md", "--write", str(target)])
    again = target.read_text(encoding="utf-8")
    assert "Edited by hand." in again and again.endswith("After the block.\n") and again.count(MARK_START) == 1
    assert MARK_START in run_cli(app, ["agents-md"]).json["result"]


def test_a_closed_pipe_exits_quietly(app):
    class Closed(io.StringIO):
        def write(self, text):
            raise BrokenPipeError

    stderr = io.StringIO()
    assert main(["list-notes"], app=app, stdout=Closed(), stderr=stderr, tty=False) == 1
    assert "Traceback" not in stderr.getvalue()


def test_createadmin_refuses_to_prompt_off_a_terminal(tmp_path):
    (tmp_path / "app.py").write_text("from jongo import Jongo\napp = Jongo(__name__, database='x.sqlite3')\n", encoding="utf-8")
    done = subprocess.run([sys.executable, "-m", "jongo", "createadmin"], cwd=tmp_path, env=_env(),
                          stdin=subprocess.PIPE, capture_output=True, text=True, timeout=30)
    assert done.returncode == 2 and "J517" in done.stderr


# ================================================================ flags round-trip property ==


class Point(TypedDict):
    x: int
    y: int


def _value(rng, schema):
    if "anyOf" in schema:
        return _value(rng, rng.choice(schema["anyOf"]))
    if "enum" in schema:
        return rng.choice(schema["enum"])
    kind = schema.get("type")
    if kind == "null":
        return None
    if kind == "boolean":
        return rng.random() < 0.5
    if kind == "integer":
        return rng.randrange(-50, 50)
    if kind == "number":
        return rng.choice([0.5, -2.25, 10.0])
    if kind == "string":
        return rng.choice(["plain", "two words", "-dash", "quote's", "ünï", "{braces}", "@at", "--flagish", ""])
    if kind == "array":
        return [_value(rng, schema.get("items", {})) for _ in range(rng.randrange(0, 4))]
    if kind == "object":
        if "properties" in schema:
            return {k: _value(rng, s) for k, s in schema["properties"].items()}
        return {f"k{i}": rng.randrange(9) for i in range(rng.randrange(3))}
    return rng.choice([1, "x", [1, 2], {"a": 1}])


def _argv(rng, command, arguments):
    argv = [command.name]
    for flag in command.flags():
        if flag["name"] not in arguments:
            continue
        value = arguments[flag["name"]]
        kind = flag["type"]
        if kind == "boolean":
            argv.append(flag["flag"] if value else "--no-" + flag["flag"][2:])
        elif value is None:
            argv += [flag["flag"], "null"]
        elif kind == "array" and rng.random() < 0.5 and value:
            for item in value:
                argv.append(f"{flag['flag']}={item}" if str(item).startswith("-") else flag["flag"])
                if not str(item).startswith("-"):
                    argv.append(str(item))
        elif kind in ("array", "json"):
            argv += [flag["flag"], json.dumps(value)]
        else:
            text = str(value)
            argv.append(f"{flag['flag']}={text}" if text.startswith("-") else flag["flag"])
            if not text.startswith("-"):
                argv.append(text)
    return argv


@pytest.mark.parametrize("seed", [11, 12, 13])
def test_every_flag_type_round_trips(app, seed):
    @app.tool(read_only=True)
    def every_kind(text: str, user: str, count: int, ratio: float, flag: bool, mode: Literal["a", "b", "c"],
                   level: Literal[1, 2, 3], ids: list[int], tags: list[str], point: Point, extra: dict,
                   maybe: Optional[int] = None, mixed: typing.Union[int, str] = 0) -> int:
        """Takes one of everything."""
        return 0

    from jongo.agentcli import Command

    command = Command.from_tool(app.tools["every_kind"])
    rng = random.Random(seed)
    for _ in range(60):
        arguments = {name: _value(rng, schema) for name, schema in command.input_schema["properties"].items()}
        if rng.random() < 0.3:
            arguments.pop("maybe")
        argv = _argv(rng, command, arguments) + ["--dry-run"]
        result = run_cli(app, argv)
        assert result.exit_code == 0, (argv, result.stdout)
        assert result.json["arguments"] == {**arguments}, argv
        piped = run_cli(app, ["every-kind", "--input", "-", "--dry-run"], input=json.dumps(arguments))
        assert piped.json["arguments"] == arguments


# ================================================================== in-process vs --url ==


def _env(**extra):
    env = {**os.environ, "PYTHONPATH": str(HERE.parent), "JONGO_TRACEBACK": "0", **extra}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_MCP_TOKEN", "JONGO_APP"):
        env.pop(name, None)
    return env


SCRIPT = [
    ["list"],
    ["add-note", "--data", '{"title": "Parity"}'],
    ["add-note", "--data", '{"title": ""}'],
    ["list-notes", "--status", "all", "--limit", "5"],
    ["list-notes", "--limit", "lots"],
    ["delete-note", "--note", "{id}"],
    ["delete-note", "--note", "{id}", "--dry-run"],
    ["delete-note", "--note", "999", "--dry-run"],
    ["delete-note", "--note", "{id}", "--yes"],
    ["delete-note", "--note", "{id}", "--yes"],
    ["export-notes", "--raw"],
    ["nope"],
]


def _normalise(result):
    data = json.loads(result.stdout) if result.stdout.strip() else None
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        data["error"] = {k: data["error"][k] for k in ("code",) if k in data["error"]}
    if isinstance(data, dict) and isinstance(data.get("refusal"), dict):
        data["refusal"] = {"code": data["refusal"]["code"]}
    return result.exit_code, data


@pytest.mark.skipif(os.name == "nt", reason="replaces the database under a running server: Windows locks it")
def test_the_same_script_gives_the_same_answers_in_process_and_over_url(tmp_path):
    from test_mcp_client import running  # the live-server helper

    (tmp_path / "app.py").write_text(NOTES_SOURCE, encoding="utf-8")
    env = _env(NOTES_ADMIN_TOKEN="admin-token-" + "z" * 20)
    setup = "import app\nfrom jongo import db, auth\ndb.migrate()\nauth.User.create_user('root', 'pw', is_admin=True)\n"

    def run(argv, url=None):
        extra = ["--url", url, "--token-env", "NOTES_ADMIN_TOKEN"] if url else ["--user", "root"]
        done = subprocess.run([sys.executable, "-m", "jongo", "cli", *argv, *extra], cwd=tmp_path, env=env,
                              capture_output=True, text=True, timeout=60)
        return type("R", (), {"exit_code": done.returncode, "stdout": done.stdout})()

    def play(url=None):
        for leftover in tmp_path.glob("notes.sqlite3*"):
            leftover.unlink()
        assert subprocess.run([sys.executable, "-c", setup], cwd=tmp_path, env=env, timeout=60).returncode == 0
        answers, note_id = [], None
        for argv in SCRIPT:
            argv = [a.replace("{id}", str(note_id)) for a in argv]
            code, data = _normalise(run(argv, url))
            if argv[0] == "add-note" and code == 0:
                note_id = data["result"]["id"]
                data["result"]["id"] = "ID"
            if isinstance(data, dict) and isinstance(data.get("arguments"), dict) and data["arguments"].get("note") \
                    == note_id:
                data["arguments"]["note"] = "ID"
            answers.append((argv[0], code, data))
        return answers

    local = play()
    with running(tmp_path, env, "run") as url:
        remote = play(url)
    assert [a[1] for a in local] == [0, 0, 2, 0, 2, 5, 0, 3, 0, 3, 0, 2]
    for one, other in zip(local, remote):
        assert one == other, (one, other)


@pytest.mark.skipif(os.name == "nt", reason="pty is POSIX only")
def test_a_real_terminal_gets_text_and_a_pipe_gets_json(tmp_path):
    import pty
    import select

    (tmp_path / "app.py").write_text(NOTES_SOURCE, encoding="utf-8")
    assert subprocess.run([sys.executable, "-m", "jongo", "migrate"], cwd=tmp_path, env=_env(),
                          capture_output=True, timeout=60).returncode == 0
    piped = subprocess.run([sys.executable, "-m", "jongo", "cli", "list"], cwd=tmp_path, env=_env(),
                           capture_output=True, text=True, timeout=60)
    assert json.loads(piped.stdout)["ok"] is True
    leader, follower = pty.openpty()
    process = subprocess.Popen([sys.executable, "-m", "jongo", "cli", "list"], cwd=tmp_path,
                               env={**_env(), "NO_COLOR": "1"}, stdin=follower, stdout=follower, stderr=follower)
    os.close(follower)
    out = b""
    try:
        while True:
            ready, _, _ = select.select([leader], [], [], 30)
            if not ready:
                break
            try:
                chunk = os.read(leader, 65536)
            except OSError:  # EIO once the child has closed the terminal
                break
            if not chunk:
                break
            out += chunk
    finally:
        assert process.wait(timeout=30) == 0
        os.close(leader)
    text = out.decode()
    assert "delete-note" in text and "[destructive: needs --yes]" in text and not text.lstrip().startswith("{")
