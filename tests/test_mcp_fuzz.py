"""Seeded raw JSON-RPC fuzz of the MCP server, both eras, in-process, over HTTP and over stdio.

Properties: never a 500, every refusal carries a code, no reply to a notification, no hang, and
the stdio loop survives every line. Seeded (CI installs only pytest, so no Hypothesis);
JONGO_FUZZ_MESSAGES raises the count for a longer campaign.
"""
import io
import json
import os
import random
import threading

import pytest

from agent_helpers import build_notes_app, fresh_registries
from jongo import auth
from jongo.mcp import CAPS_META, LOG_META, PV_META, McpServer, serve_stdio
from jongo.testing import TestClient

COUNT = int(os.environ.get("JONGO_FUZZ_MESSAGES", "300"))
METHODS = ["initialize", "ping", "server/discover", "tools/list", "tools/call", "resources/list",
           "resources/templates/list", "resources/read", "prompts/list", "prompts/get", "logging/setLevel",
           "notifications/cancelled", "notifications/initialized", "subscriptions/listen", "completion/complete",
           "nope", "", "tools/call/", "TOOLS/LIST"]
TOOLS = ["list_notes", "add_note", "delete_note", "export_notes", "jongo_check", "jongo_explain", "jongo_get", "x" * 70,
         "", None, 5]
URIS = ["notes://recent", "notes://note/1", "notes://note/abc", "notes://note/%2F", "notes://note/", "jongo://context",
        "file:///etc/passwd", "", None, ["notes://recent"]]
VERSIONS = ["2026-07-28", "2025-11-25", "2024-11-05", "2099-01-01", "", None, 20260728, ["2026-07-28"]]


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        app = build_notes_app()
        auth.User.create_user("root", "pw", is_admin=True)
        app.t.Note.create(title="seed")
        yield app


def _junk(rng, depth=0):
    kind = rng.randrange(9 if depth < 3 else 6)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False])
    if kind == 2:
        return rng.choice([0, -1, 2**63, -(2**70), 1.5, 1e308])
    if kind == 3:
        return rng.choice(["", "x", "\u0000", "é" * 50, "{", "1", "null", "\ud800" if False else "\U0001f600"])
    if kind == 4:
        return rng.choice(["notes:read", "2026-07-28", "{note}", "-1"])
    if kind == 5:
        return {}
    if kind == 6:
        return [_junk(rng, depth + 1) for _ in range(rng.randrange(3))]
    return {rng.choice(["a", "data", "note", "limit", "status", "title", "_meta", "cursor"]): _junk(rng, depth + 1)
            for _ in range(rng.randrange(4))}


REAL = ["tools/call"] * 6 + ["resources/read"] * 2 + ["prompts/get"] * 2 + ["tools/list", "resources/list",
                                                                           "prompts/list", "server/discover"]
ARGUMENTS = {
    "list_notes": lambda rng: {"status": rng.choice(["all", "active", "archived", "x", 1]),
                               "limit": rng.choice([1, 50, "3", -1, 2**70, None])},
    "add_note": lambda rng: {"data": rng.choice([{"title": "fuzz"}, {"title": ""}, {"title": "t" * 200},
                                                 {"title": "x", "body": "y" * 20}, {}, "x", None])},
    "delete_note": lambda rng: {"note": rng.choice([1, 2, 999, "1", -1, None, {"id": 1}])},
    "export_notes": lambda rng: {"fmt": rng.choice(["json", "markdown", "xml"])},
    "jongo_explain": lambda rng: {"code": rng.choice(["J403", "j302", "nope", 5])},
    "jongo_get": lambda rng: {"path": rng.choice(["/", "//evil", "x", "/nope"])},
}


def _well_formed(rng):
    """A message a real client could send, in a random era, with plausible (sometimes wrong) arguments."""
    method = rng.choice(REAL)
    params: dict = {}
    if method == "tools/call":
        name = rng.choice(list(ARGUMENTS))
        params = {"name": name, "arguments": ARGUMENTS[name](rng)}
        if rng.random() < 0.3:
            params["arguments"][rng.choice(["extra", "ctx", "request"])] = 1
    elif method == "resources/read":
        params = {"uri": rng.choice(URIS[:6])}
    elif method == "prompts/get":
        params = {"name": rng.choice(["summarise_notes", "nope"]),
                  "arguments": rng.choice([{"topic": "x"}, {"topic": "x", "tone": "dry"}, {}, {"topic": 3},
                                           {"topic": "x", "other": "y"}])}
    if rng.random() < 0.5:
        meta = {PV_META: "2026-07-28", CAPS_META: {}}
        if rng.random() < 0.3:
            meta["progressToken"] = "p"
        if rng.random() < 0.2:
            meta[LOG_META] = "debug"
        if rng.random() < 0.15:
            meta["jongo/dryRun"] = True
        params["_meta"] = meta
    return {"jsonrpc": "2.0", "id": rng.randrange(1, 10_000), "method": method, "params": params}


def _message(rng):
    if rng.random() < 0.6:
        return _well_formed(rng)
    method = rng.choice(METHODS)
    params = {}
    if rng.random() < 0.6:
        params["name"] = rng.choice(TOOLS)
    if rng.random() < 0.3:
        params["uri"] = rng.choice(URIS)
    if rng.random() < 0.5:
        params["arguments"] = rng.choice([{}, {"status": "all"}, {"limit": "x"}, {"note": 1},
                                          {"data": {"title": "fuzz"}}, {"path": "/"}, _junk(rng)])
    if rng.random() < 0.5:
        meta = {}
        if rng.random() < 0.8:
            meta[PV_META] = rng.choice(VERSIONS)
        if rng.random() < 0.7:
            meta[CAPS_META] = rng.choice([{}, None, []])
        if rng.random() < 0.2:
            meta["progressToken"] = rng.choice(["p", 1, True, None, {"x": 1}])
        if rng.random() < 0.2:
            meta[LOG_META] = rng.choice(["debug", "bogus", None])
        if rng.random() < 0.1:
            meta["jongo/dryRun"] = True
        params["_meta"] = meta
    if rng.random() < 0.15:
        params["cursor"] = rng.choice(["", "e30", "%%%", "eyJvIjozLCJmIjoiIn0", None, 3])
    if rng.random() < 0.1:
        params["requestId"] = rng.choice([1, "a", None])
    if method == "initialize" and rng.random() < 0.7:
        params["protocolVersion"] = rng.choice(VERSIONS)
    message = {"jsonrpc": rng.choice(["2.0"] * 9 + ["1.0", None]), "method": method}
    if rng.random() < 0.8:
        message["params"] = params if rng.random() < 0.95 else rng.choice([[], "x", 3, None])
    if rng.random() < 0.75:
        message["id"] = rng.choice([1, 2, "abc", None, 0, -5, 1.5, 2**80, {"x": 1}, [1]])
    if rng.random() < 0.05:
        message = rng.choice([[], [message], "string", 7, None, {"result": 1, "id": 1}])
    return message


def _check_reply(message, reply):
    is_request = isinstance(message, dict) and "id" in message and isinstance(message.get("method"), str) \
        and message.get("jsonrpc") == "2.0"
    is_notification = isinstance(message, dict) and "id" not in message and message.get("jsonrpc") == "2.0" \
        and isinstance(message.get("method"), str)
    if is_notification:
        assert reply is None, (message, reply)
        return
    if reply is None:
        assert not is_request, message
        return
    assert reply.get("jsonrpc") == "2.0"
    assert ("result" in reply) != ("error" in reply), reply
    if "error" in reply:
        assert isinstance(reply["error"].get("code"), int) and isinstance(reply["error"].get("message"), str)
    json.dumps(reply)


@pytest.mark.parametrize("seed", [1, 2])
def test_in_process(app, seed):
    rng = random.Random(seed)
    server = McpServer(app, tools="all", act_as=auth.User.get(username="root"))
    for _ in range(COUNT):
        message = _message(rng)
        _check_reply(message, server.handle(message))


@pytest.mark.parametrize("seed", [3, 4])
def test_over_http(app, seed):
    rng = random.Random(seed)
    app.mcp(tools="all", act_as=lambda request: auth.User.get(username="root"))
    client = TestClient(app)
    for _ in range(COUNT):
        message = _message(rng)
        headers = {"Host": "127.0.0.1:8000", "Accept": rng.choice(["application/json",
                                                                    "application/json, text/event-stream"])}
        if rng.random() < 0.5:
            headers["MCP-Protocol-Version"] = rng.choice(["2026-07-28", "2025-11-25", "garbage"])
            headers["Mcp-Method"] = rng.choice([str(message.get("method")) if isinstance(message, dict) else "x", "x"])
            headers["Mcp-Name"] = rng.choice(["list_notes", "=?base64?bGlzdF9ub3Rlcw==?=", "=?base64?%?=", "é"])
        if rng.random() < 0.1:
            headers["Authorization"] = rng.choice(["Bearer x", "Basic y", "Bearer " + "z" * 40])
        if rng.random() < 0.05:
            headers["Origin"] = "https://evil.example"
        body = json.dumps(message) if rng.random() < 0.95 else rng.choice(["{", "[" * 5000, "\xff", ""])
        response = client.request("POST", "/_jongo/mcp", data=body,
                                  headers={**{k: v for k, v in headers.items() if k != "Mcp-Name"},
                                           "Mcp-Name": headers.get("Mcp-Name", "").encode("utf-8").decode("latin-1"),
                                           "Content-Type": "application/json"})
        assert response.status in (200, 202, 400, 401, 403, 404, 405, 429), (message, response.status, response.text)
        if response.status == 202:
            assert response.body == b""
            continue
        text = response.text
        if response.headers.get("content-type", "").startswith("text/event-stream"):
            frames = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: ")]
            assert frames and "id" in frames[-1], text
            continue
        data = json.loads(text)
        if "jsonrpc" in data:
            _check_reply(message if body != "" else None, data) if isinstance(message, dict) and \
                "id" in message else None
        else:
            assert data["error"]["code"].startswith("J"), data


@pytest.mark.parametrize("seed", [5, 6])
def test_the_stdio_loop_survives_every_line(app, seed):
    rng = random.Random(seed)
    lines, requests = [], set()
    for _ in range(COUNT):
        if rng.random() < 0.08:
            lines.append(rng.choice([b"{", b"\xff\xfe", b"[" * 3000, b"   ", b"null", b"[]", b'"x"']))
            continue
        message = _message(rng)
        if isinstance(message, dict) and isinstance(message.get("method"), str) and message.get("jsonrpc") == "2.0" \
                and "id" in message:
            requests.add(json.dumps(message["id"], sort_keys=True))
        lines.append(json.dumps(message).encode())
    out = io.BytesIO()
    server = McpServer(app, tools="all", act_as=auth.User.get(username="root"))
    done = threading.Event()

    def run():
        serve_stdio(server, io.BytesIO(b"\n".join(lines) + b"\n"), out, workers=4)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    assert done.wait(60), "the stdio loop hung"
    for raw in out.getvalue().split(b"\n"):
        if not raw:
            continue
        reply = json.loads(raw)
        if "method" in reply:
            continue  # a notification the server sent (progress, a log message)
        assert reply.get("id") is None or json.dumps(reply["id"], sort_keys=True) in requests, reply
