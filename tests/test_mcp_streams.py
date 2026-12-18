"""Progress, log messages and cancellation: stdio with a worker pool, HTTP with event streams."""
import json
import logging
import os
import threading
import time

import pytest

from agent_helpers import build_notes_app, fresh_registries
from jongo import auth, db
from jongo import log as jlog
from jongo.db import connection
from jongo.mcp import CAPS_META, LOG_META, PV_META, McpServer, serve_stdio
from jongo.testing import TestClient


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        app = build_notes_app()
        app.slow = {"started": threading.Event(), "stopped": threading.Event(), "steps": 0, "cancelled_at": None}

        @app.tool(read_only=True)
        def slow(ctx, n: int = 200, pause: float = 0.02) -> dict:
            """Count slowly, reporting progress."""
            app.slow["started"].set()
            try:
                for i in range(n):
                    if ctx.cancelled:
                        app.slow["cancelled_at"] = i
                        ctx.check_cancelled()
                    app.slow["steps"] = i + 1
                    ctx.progress(i + 1, n, f"step {i + 1}")
                    ctx.log("info", f"step {i + 1}")
                    time.sleep(pause)
                return {"counted": n}
            finally:
                app.slow["stopped"].set()

        yield app


class Pipe:
    """A stdio connection driven line by line: stdin is a real pipe, stdout a collector."""

    def __init__(self, server_):
        read_fd, self._write_fd = os.pipe()
        self._stdin = os.fdopen(read_fd, "rb")
        self.lines, self._cond = [], threading.Condition()
        outer = self

        class Out:
            def write(self, data):
                with outer._cond:
                    outer.lines.extend(json.loads(line) for line in data.decode().splitlines())
                    outer._cond.notify_all()

            def flush(self):
                pass

        self.thread = threading.Thread(target=serve_stdio, args=(server_, self._stdin, Out()), daemon=True)
        self.thread.start()

    def send(self, message):
        os.write(self._write_fd, (json.dumps(message) + "\n").encode())

    def wait_for(self, predicate, timeout=10.0):
        deadline = time.monotonic() + timeout
        with self._cond:
            while not any(predicate(m) for m in self.lines):
                left = deadline - time.monotonic()
                assert left > 0, f"timed out; saw {self.lines}"
                self._cond.wait(left)
        return next(m for m in self.lines if predicate(m))

    def close(self):
        os.close(self._write_fd)
        self.thread.join(10)
        assert not self.thread.is_alive()


def call_message(id_, name, arguments=None, *, token=None, modern=False, level=None):
    params = {"name": name, "arguments": arguments or {}}
    meta = {}
    if token is not None:
        meta["progressToken"] = token
    if modern:
        meta.update({PV_META: "2026-07-28", CAPS_META: {}})
        if level:
            meta[LOG_META] = level
    if meta:
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": id_, "method": "tools/call", "params": params}


# ==================================================================================== stdio ==


def test_stdio_cancel_stops_the_tool_sends_no_response_and_keeps_answering(app):
    pipe = Pipe(McpServer(app, tools=None))
    pipe.send(call_message(1, "slow", {"n": 500}, token="p"))
    assert app.slow["started"].wait(10)
    pipe.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    listed = pipe.wait_for(lambda m: m.get("id") == 2)
    assert "slow" in [t["name"] for t in listed["result"]["tools"]], "the reader kept reading while slow ran"
    assert not app.slow["stopped"].is_set()
    steps_at_cancel = app.slow["steps"]
    pipe.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    assert app.slow["stopped"].wait(10)
    assert app.slow["cancelled_at"] is not None and app.slow["cancelled_at"] - steps_at_cancel <= 2, \
        "the tool stops at its next check"
    pipe.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    pipe.wait_for(lambda m: m.get("id") == 3)
    pipe.close()
    assert not [m for m in pipe.lines if m.get("id") == 1], "a cancelled request gets no response"
    progress = [m["params"]["progress"] for m in pipe.lines if m.get("method") == "notifications/progress"]
    assert progress == sorted(set(progress)) and progress, "progress strictly increases"


def test_stdio_progress_is_capped_and_nothing_follows_the_response(app):
    pipe = Pipe(McpServer(app, tools=None))
    started = time.monotonic()
    pipe.send(call_message(1, "slow", {"n": 40, "pause": 0.01}, token=7))
    pipe.wait_for(lambda m: m.get("id") == 1)
    elapsed = time.monotonic() - started
    pipe.close()
    mine = [i for i, m in enumerate(pipe.lines) if m.get("id") == 1 or (m.get("params") or {}).get("progressToken") == 7]
    notes = [pipe.lines[i] for i in mine if "method" in pipe.lines[i]]
    assert pipe.lines[mine[-1]].get("id") == 1, "no notification follows the response"
    assert notes[-1]["params"]["progress"] == 40, "the last value before the result is always sent"
    assert len(notes) <= elapsed * 10 + 2, f"{len(notes)} updates in {elapsed:.2f}s: at most ten a second"
    assert not any(m.get("method") == "notifications/message" for m in pipe.lines), "no log messages without opt-in"


def test_stdio_log_messages_need_the_level(app):
    pipe = Pipe(McpServer(app, tools=None))
    pipe.send({"jsonrpc": "2.0", "id": 1, "method": "logging/setLevel", "params": {"level": "info"}})
    pipe.wait_for(lambda m: m.get("id") == 1)
    pipe.send(call_message(2, "slow", {"n": 2, "pause": 0}))
    pipe.wait_for(lambda m: m.get("id") == 2)
    pipe.send(call_message(3, "slow", {"n": 2, "pause": 0}, modern=True, level="error"))
    pipe.wait_for(lambda m: m.get("id") == 3)
    pipe.close()
    logged = [m["params"] for m in pipe.lines if m.get("method") == "notifications/message"]
    assert [entry["data"]["message"] for entry in logged] == ["step 1", "step 2"], \
        "the legacy level reaches call 2; call 3 asked for errors only"
    assert logged[0]["level"] == "info" and logged[0]["logger"] == "jongo"


def test_stdio_reads_and_writes_utf8_bytes(app):
    import io

    out = io.BytesIO()
    line = json.dumps(call_message(1, "list_notes"), ensure_ascii=False).encode() + b"\n"
    serve_stdio(McpServer(app, tools=None), io.BytesIO(line + "\xff\n".encode("latin-1")), out, workers=0)
    replies = [json.loads(x) for x in out.getvalue().decode("utf-8").split("\n") if x]
    assert replies[0]["id"] == 1 and replies[1]["error"]["code"] == -32700
    assert b"\r\n" not in out.getvalue()


# ===================================================================================== HTTP ==


def post_raw(app, message, accept="application/json, text/event-stream", **headers):
    """POST to the endpoint and return (status, headers, body iterator) without reading the body."""
    client = TestClient(app)
    hdrs = {"Host": "127.0.0.1:8000", "Accept": accept}
    params = message.get("params") or {}
    meta = params.get("_meta") or {}
    if PV_META in meta:
        hdrs.update({"MCP-Protocol-Version": meta[PV_META], "Mcp-Method": message["method"],
                     "Mcp-Name": params.get("name", "")})
    hdrs.update(headers)
    environ = client._environ("POST", "/_jongo/mcp", json=message, headers=hdrs)
    seen = {}
    body = app(environ, lambda status, h, exc=None: seen.update(status=int(status.split()[0]), headers=dict(h)))
    return seen["status"], seen["headers"], body


def frames(body, *, stop=None):
    """Parse SSE frames as they come; ``stop(message)`` ends early (the client hanging up)."""
    out, buffer = [], b""
    for chunk in body:
        buffer += chunk
        while b"\n\n" in buffer:
            frame, buffer = buffer.split(b"\n\n", 1)
            data = [line[6:] for line in frame.split(b"\n") if line.startswith(b"data: ")]
            if data:
                out.append(json.loads(b"".join(data)))
                if stop and stop(out[-1]):
                    return out
    return out


@pytest.mark.parametrize("modern", [False, True])
def test_a_progress_token_gets_an_event_stream_ending_with_the_response(app, modern):
    app.mcp()
    status, headers, body = post_raw(app, call_message(9, "slow", {"n": 5, "pause": 0.01}, token="tok",
                                                       modern=modern))
    assert status == 200 and headers["Content-Type"] == "text/event-stream"
    assert headers["X-Accel-Buffering"] == "no" and headers["Cache-Control"] == "no-store"
    messages = frames(body)
    assert messages[-1]["id"] == 9 and messages[-1]["result"]["structuredContent"] == {"counted": 5}
    progress = [m["params"]["progress"] for m in messages[:-1]]
    assert progress and progress == sorted(progress) and progress[-1] == 5
    assert ("resultType" in messages[-1]["result"]) is modern


def test_without_a_token_or_the_accept_header_the_reply_is_json(app):
    app.mcp()
    status, headers, body = post_raw(app, call_message(1, "slow", {"n": 2, "pause": 0}))
    assert headers["Content-Type"] == "application/json"
    status, headers, body = post_raw(app, call_message(1, "slow", {"n": 2, "pause": 0}, token="t"),
                                     accept="application/json")
    assert headers["Content-Type"] == "application/json"
    assert json.loads(b"".join(body))["result"]["structuredContent"] == {"counted": 2}


def test_closing_the_stream_cancels_the_call(app):
    app.mcp()
    status, headers, body = post_raw(app, call_message(1, "slow", {"n": 1000, "pause": 0.01}, token="t",
                                                       modern=True))
    seen = frames(body, stop=lambda m: m.get("params", {}).get("progress", 0) >= 3)
    assert seen and app.slow["steps"] < 1000
    body.close()
    assert app.slow["stopped"].wait(10), "the tool saw ctx.cancelled and stopped"
    assert app.slow["cancelled_at"] is not None and app.slow["steps"] < 1000


def test_a_legacy_cancel_notification_reaches_a_streaming_call(app):
    app.mcp()
    status, headers, body = post_raw(app, call_message(41, "slow", {"n": 1000, "pause": 0.01}, token="t"))
    frames(body, stop=lambda m: m.get("params", {}).get("progress", 0) >= 2)
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 41}}
    assert post_raw(app, cancel)[0] == 202
    assert app.slow["stopped"].wait(10) and app.slow["cancelled_at"] is not None
    assert not [m for m in frames(body) if m.get("id") == 41], "no response after a cancel"


def test_modern_log_messages_stream_and_carry_the_request_id(app):
    app.mcp()
    seen_rid, records = {}, []
    app.before_request(lambda request: seen_rid.setdefault("rid", request.request_id) and None)

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(jlog._request_id.get())

    logger = jlog.get_logger("tools")
    handler, level = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        status, headers, body = post_raw(app, call_message(5, "slow", {"n": 3, "pause": 0}, modern=True,
                                                           level="debug"))
        messages = frames(body)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    assert headers["Content-Type"] == "text/event-stream", "a log level alone asks for a stream"
    assert [m["params"]["data"]["message"] for m in messages if m.get("method") == "notifications/message"] == \
        ["step 1", "step 2", "step 3"]
    assert records and set(records) == {seen_rid["rid"]}, "log lines from the worker keep the request id"


def test_streamed_calls_close_their_database_connections(app, tmp_path):
    db.close_connections()
    db.configure(str(tmp_path / "streams.sqlite3"))
    db.migrate()
    app.mcp()
    before = len(connection._open_connections)
    for i in range(50):
        status, headers, body = post_raw(app, call_message(i, "list_notes", token=i))
        assert frames(body)[-1]["id"] == i
    time.sleep(0.05)
    assert len(connection._open_connections) <= before + 1, "each worker closed its own connection"


def test_the_stream_cap_falls_back_to_json(app, monkeypatch):
    import jongo.mcp as mcp_module

    monkeypatch.setattr(mcp_module, "_STREAM_SLOTS", threading.BoundedSemaphore(1))
    app.mcp()
    first = post_raw(app, call_message(1, "slow", {"n": 200, "pause": 0.01}, token="a"))
    second = post_raw(app, call_message(2, "list_notes", token="b"))
    assert first[1]["Content-Type"] == "text/event-stream"
    assert second[1]["Content-Type"] == "application/json", "over the cap: a plain reply, never a queue"
    first[2].close()
    third = post_raw(app, call_message(3, "list_notes", token="c"))
    assert third[1]["Content-Type"] == "text/event-stream", "closing a stream frees its slot"
    frames(third[2])


def test_header_problems_are_refused_before_a_stream_starts(app):
    app.mcp()
    message = call_message(1, "slow", {"n": 2}, token="t", modern=True)
    status, headers, body = post_raw(app, message, **{"Mcp-Name": "other"})
    assert status == 400 and json.loads(b"".join(body))["error"]["code"] == -32020
    assert auth.User.all().count() == 0
