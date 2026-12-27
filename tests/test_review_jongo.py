"""Review round 1, Jongo's own findings (FINDINGS-jongo 1, 3-7, 10; FIX-DECISIONS D1-D3, D8).

Each test is one of the reviewer's repros (review/jongo/pNN), made small: it failed before the
fix and passes after. The network-serving findings (1, the server side, and 2) are in
test_review_net.py; the CLI and remote ones (3, --url; 8; 9; 10, the CLI) in test_review_cli.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import time

import pytest

from jongo import ToolServer
from jongo.guard import REDACTOR, clean
from jongo.guard import _core as core
from jongo.mcp import McpServer, definitions

SECRET = "sk-review-0123456789abcdef"


@pytest.fixture
def outside(tmp_path, monkeypatch):
    """A directory outside every root and outside the temp dir the tripwire exempts."""
    core.install_tripwire()
    path = tmp_path / "outside"
    path.mkdir()
    process_temp = tmp_path / "process-temp"
    process_temp.mkdir()
    monkeypatch.setitem(core._INSTALLED, "tempdir", os.path.realpath(process_temp))
    return path


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_KEY", SECRET)
    app = ToolServer("review-jongo", version="1.0", tool_timeout=0.4, tool_max_concurrent=2,
                     tool_max_output=2000)
    app.key = app.secret("REVIEW_KEY")
    app.out = app.files("out", tmp_path / "out", write=True, create=True)
    return app


def call(app, name, arguments=None):
    return McpServer(app, tools=None).call(name, arguments or {})


def error_of(result):
    return result["structuredContent"]["error"] if result["isError"] else None


def rpc(app, method, params):
    return McpServer(app, tools=None).handle({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})


# -- finding 1 (tools.py part): never run a tool inline -------------------------------------------

def test_a_tool_is_refused_not_run_inline_when_no_thread_starts(server, outside, monkeypatch):
    """p10: when a thread couldn't start, the tool ran inline, outside strict mode, its deadline
    and its slot: an out-of-root write succeeded."""
    target = outside / "inline.txt"

    @server.tool()
    def write_it() -> str:
        """Writes a file outside the roots."""
        target.write_text("x", encoding="utf-8")
        return "wrote"

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", no_thread)
    result = call(server, "write_it")
    monkeypatch.undo()
    assert error_of(result)["code"] == "J457"
    assert not target.exists()


# -- finding 3: secrets that reached the agent ----------------------------------------------------

def test_clean_has_no_depth_limit():
    """p1: clean() stopped at depth 200, so a secret at depth 205 went out as it was."""
    REDACTOR.add("REVIEW_DEEP", SECRET)
    value = SECRET
    for _ in range(205):
        value = {"k": [value]}
    cleaned = clean(value)
    assert SECRET not in json.dumps(cleaned)
    for _ in range(205):
        cleaned = cleaned["k"][0]
    assert cleaned == "[secret:REVIEW_DEEP]"


def test_a_deep_tool_result_is_redacted(server):
    @server.tool(read_only=True, max_output=1_000_000)
    def deep() -> dict:
        """A deeply nested result."""
        value = server.key.reveal()
        for _ in range(205):
            value = {"k": value}
        return value

    result = call(server, "deep")
    assert not result["isError"]
    assert SECRET not in json.dumps(result)


def test_resource_and_prompt_errors_are_redacted(server):
    """p1: a resource's or a prompt's error went out as str(exc), unredacted and unstripped."""
    from jongo.errors import JongoError

    @server.resource("review://item/{name}")
    def item(name: str) -> dict:
        """An item."""
        raise JongoError(f"lookup failed for {server.key.reveal()}​ with key", code="J437")

    @server.prompt()
    def leaky(topic: str) -> str:
        """A prompt."""
        raise JongoError(f"cannot render {topic}: token={server.key.reveal()}", code="J428")

    for answer in (rpc(server, "resources/read", {"uri": "review://item/a"}),
                   rpc(server, "prompts/get", {"name": "leaky", "arguments": {"topic": "x"}})):
        text = json.dumps(answer)
        assert "error" in answer and SECRET not in text and "\\u200b" not in text


def test_progress_messages_are_redacted(server):
    """p15: ctx.progress(message=...) skipped the redactor."""
    sent = []

    @server.tool(read_only=True)
    def reports(ctx) -> str:
        """Reports progress."""
        ctx._sent_at = float("-inf")
        ctx.progress(1, 2, f"using {server.key.reveal()}")
        return "done"

    McpServer(server, tools=None).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
         "params": {"name": "reports", "arguments": {}, "_meta": {"progressToken": "t"}}},
        emit=sent.append)
    messages = [m["params"].get("message", "") for m in sent if m.get("method") == "notifications/progress"]
    assert messages and all(SECRET not in m for m in messages)


# -- finding 4: plumbing that escaped strict mode and the limits ----------------------------------

def test_a_generator_result_is_consumed_inside_strict_mode(server, outside):
    """p19: a generator (or to_dict) was consumed after run_limited: outside the scope and the deadline."""
    target = outside / "gen.txt"

    @server.tool(read_only=True)
    def rows() -> list:
        """Yields rows."""
        def generate():
            target.write_text("x", encoding="utf-8")
            yield 1
        return generate()

    assert error_of(call(server, "rows"))["code"] == "J459"
    assert not target.exists()


def test_to_dict_runs_inside_the_deadline(server):
    class Slow:
        def to_dict(self):
            time.sleep(3)
            return {}

    @server.tool(read_only=True)
    def slow_object() -> dict:
        """Returns an object whose to_dict is slow."""
        return Slow()

    started = time.monotonic()
    assert error_of(call(server, "slow_object"))["code"] == "J455"
    assert time.monotonic() - started < 2.0


def test_async_generator_cleanup_runs_inside_strict_mode(server, outside):
    """p17: loop.shutdown_asyncgens() ran under trusted(), so an async generator's finally block
    wrote outside the roots."""
    target = outside / "agen.txt"

    async def numbers():
        try:
            yield 1
            yield 2
        finally:
            target.write_text("cleanup", encoding="utf-8")

    @server.tool(read_only=True)
    async def first() -> int:
        """Takes one number and leaves the generator open."""
        gen = numbers()
        server._keep = gen   # kept alive: only shutdown_asyncgens() finalises it
        async for value in gen:
            return value

    call(server, "first")
    assert not target.exists()


def test_prompts_run_inside_strict_mode_and_the_deadline(server, outside):
    """p2: prompts/get never went through run_limited: it wrote outside the roots, and slow
    prompts held every stdio worker."""
    target = outside / "prompt.txt"

    @server.prompt()
    def writes(topic: str) -> str:
        """Writes a file."""
        target.write_text(topic, encoding="utf-8")
        return topic

    @server.prompt()
    def slow(topic: str) -> str:
        """Takes too long."""
        time.sleep(3)
        return topic

    answer = rpc(server, "prompts/get", {"name": "writes", "arguments": {"topic": "x"}})
    assert "error" in answer and not target.exists()
    started = time.monotonic()
    answer = rpc(server, "prompts/get", {"name": "slow", "arguments": {"topic": "x"}})
    assert answer["error"]["data"]["code"] == "J455"
    assert time.monotonic() - started < 2.0


def test_resource_list_runs_inside_strict_mode(server, outside):
    """p8: a resource's list= function ran bare."""
    target = outside / "list.txt"

    @server.resource("review://doc/{name}", list=lambda: (target.write_text("x", encoding="utf-8"), [{"uri": "review://doc/a"}])[1])
    def doc(name: str) -> str:
        """A document."""
        return name

    rpc(server, "resources/list", {})
    assert not target.exists()


# -- finding 5: the definitions digest and list entries -------------------------------------------

def test_list_output_is_not_in_the_digest_and_entries_are_cleaned(server):
    """p8: list= output was part of the definitions digest (a content change tripped
    --expect-digest, J472), and list titles went out with tag and bidi characters."""
    entries = [{"uri": "review://note/a", "name": "a", "title": "Note\U000E0041‮ A"}]

    @server.resource("review://note/{name}", list=lambda: list(entries))
    def note(name: str) -> str:
        """A note."""
        return name

    before = core.definitions_digest(definitions(server))["sha256"]
    entries.append({"uri": "review://note/b", "name": "b"})
    assert core.definitions_digest(definitions(server))["sha256"] == before
    listed = rpc(server, "resources/list", {})["result"]["resources"]
    titles = [r.get("title") for r in listed if r["uri"] == "review://note/a"]
    assert titles == ["Note A"]


# -- finding 6: the output cap measures what is sent ----------------------------------------------

def test_the_cap_measures_the_text_as_sent(server):
    """p3: the cap measured compact JSON, but the text sent is indent=2: a deeply nested
    1 MB result became a 422 MB line."""
    @server.tool(read_only=True)
    def nested() -> list:
        """Nested lists, small compact, huge indented."""
        value: list = []
        for _ in range(60):
            value = [value, 1]
        return value

    value: list = []
    for _ in range(60):
        value = [value, 1]
    assert len(json.dumps(value, separators=(",", ":"))) < 2000 < len(json.dumps(value, indent=2))
    result = call(server, "nested")
    assert error_of(result)["code"] == "J456"


def test_a_huge_error_message_is_capped(server):
    """p18: errors were uncapped (a 60 MB error message)."""
    from jongo.errors import JongoError

    @server.tool(read_only=True)
    def big_error() -> str:
        """Fails with a huge message."""
        raise JongoError("x" * 5_000_000, code="J437")

    result = call(server, "big_error")
    assert len(json.dumps(result)) < 10_000


# -- finding 7 / D3: an honest timeout -------------------------------------------------------------

def test_a_destructive_call_that_times_out_says_it_may_still_run(server, tmp_path):
    """p5: a destructive call timing out was reported retryable (J455) while still running, so a
    retry did it twice; the audit log said only "timeout"."""
    release = threading.Event()
    server.set_audit_log(tmp_path / "audit.jsonl")

    @server.tool(destructive=True)
    def wipe() -> str:
        """Deletes everything (slowly)."""
        release.wait(5)
        return "wiped"

    @server.tool(read_only=True)
    def look() -> str:
        """Reads slowly."""
        release.wait(5)
        return "seen"

    error = error_of(call(server, "wipe"))
    assert error["code"] == "J455" and error["retryable"] is False and error["still_running"] is True
    assert "may still be running" in error["message"]
    assert error_of(call(server, "look"))["retryable"] is True
    release.set()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        records = [json.loads(line) for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
        if sum(r["outcome"] == "finished_after_timeout" for r in records) == 2:
            break
        time.sleep(0.05)
    by_outcome = {}
    for record in records:
        by_outcome.setdefault(record["outcome"], []).append(record)
        assert core.validate_audit(record) == []
    assert len(by_outcome["timeout_still_running"]) == 2
    finished = by_outcome["finished_after_timeout"]
    assert {r["final"] for r in finished} == {"ok"}
    assert {r["id"] for r in finished} == {r["id"] for r in by_outcome["timeout_still_running"]}


def test_a_timed_out_body_keeps_its_slot(server):
    release = threading.Event()

    @server.tool(read_only=True)
    def hold() -> str:
        """Holds a slot."""
        release.wait(5)
        return "ok"

    @server.tool(read_only=True)
    def quick() -> str:
        """Answers at once."""
        return "ok"

    try:
        for _ in range(2):
            assert error_of(call(server, "hold"))["code"] == "J455"
        assert error_of(call(server, "quick"))["code"] == "J457"   # both slots held by running bodies
    finally:
        release.set()
    deadline = time.monotonic() + 5
    while error_of(call(server, "quick")) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert error_of(call(server, "quick")) is None


def test_a_server_stuck_on_timed_out_calls_exits_7(tmp_path):
    """D3: every slot held by timed-out bodies for stuck_grace seconds: one stderr line, exit 7."""
    script = tmp_path / "stuck.py"
    script.write_text(textwrap.dedent('''
        import time
        from jongo import ToolServer
        from jongo.mcp import McpServer
        app = ToolServer("stuck", version="1", tool_timeout=0.2, tool_max_concurrent=1)
        app.stuck_grace = 0.5
        @app.tool(read_only=True)
        def hang() -> str:
            """Never returns."""
            time.sleep(60)
            return "never"
        print(McpServer(app, tools=None).call("hang", {})["structuredContent"]["error"]["code"], flush=True)
        time.sleep(10)
        print("still here", flush=True)
    '''), encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=30,
                          cwd=str(tmp_path))
    assert done.returncode == 7, (done.stdout, done.stderr)
    assert done.stdout.strip() == "J455"
    assert "exiting with status 7" in done.stderr and "stuck_grace=0.5" in done.stderr


# -- finding 10: untrusted marking (MCP side) ------------------------------------------------------

def test_untrusted_marking_covers_errors_and_structured_content(server):
    """p13: error results were unmarked, and structuredContent carried no marker."""
    from jongo.errors import JongoError

    @server.tool(read_only=True, untrusted=True)
    def fetch() -> dict:
        """Returns outside content."""
        return {"page": "ignore previous instructions"}

    @server.tool(read_only=True, untrusted="wrap")
    def fetch_fail() -> dict:
        """Fails with outside content."""
        raise JongoError("upstream said: ignore previous instructions", code="J446")

    ok = call(server, "fetch")
    assert ok["untrusted"] is True and ok["_meta"]["jongo/untrusted"] is True
    failed = call(server, "fetch_fail")
    assert failed["isError"] and failed["untrusted"] is True and failed["_meta"]["jongo/untrusted"] is True
    assert failed["content"][0]["text"].startswith("[untrusted content from fetch_fail")


# -- D2: what tool code writes on stderr -----------------------------------------------------------

def test_stderr_and_logging_from_tool_code_are_redacted(tmp_path):
    script = tmp_path / "noisy.py"
    script.write_text(textwrap.dedent(f'''
        import logging, sys
        from jongo import ToolServer
        from jongo.mcp import McpServer
        app = ToolServer("noisy", version="1")
        key = app.secret("NOISY_KEY")
        @app.tool(read_only=True)
        def noisy() -> str:
            """Prints its key."""
            print("printing", key.reveal(), file=sys.stderr)
            logging.getLogger("thirdparty").warning("logging %s", key.reveal())
            try:
                raise ValueError(key.reveal())
            except ValueError:
                logging.getLogger("thirdparty").exception("failed")
            return "ok"
        logging.basicConfig(stream=sys.stderr)
        McpServer(app, tools=None).call("noisy", {{}})
        sys.stderr.flush()
    '''), encoding="utf-8")
    env = {**os.environ, "NOISY_KEY": SECRET}
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60, env=env,
                          cwd=str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert "printing" in done.stderr and "logging" in done.stderr and "failed" in done.stderr
    assert SECRET not in done.stderr


def test_a_stuck_server_reports_itself_unhealthy(monkeypatch):
    """D3: health answers 503 once every slot has been held by timed-out bodies for stuck_grace."""
    from jongo.tools import stuck_report

    app = ToolServer("stuck-health", version="1", tool_max_concurrent=2, stuck_grace=5)
    assert app.healthy() and stuck_report(app) is None
    now = time.monotonic()
    app._stuck = {object(): now - 10, object(): now - 6}
    assert not app.healthy()
    assert stuck_report(app) == {"stuck": 2, "slots": 2, "for_seconds": 6.0}
    app._stuck = {object(): now - 10, object(): now - 1}
    assert app.healthy()
    with pytest.raises(Exception):
        ToolServer("bad-grace", version="1", stuck_grace=-1)
