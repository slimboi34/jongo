"""Tests written for the mutants that survived a scoped mutation run over 0.9.0's new code."""
import json

import pytest

from agent_helpers import build_notes_app, fresh_registries
from jongo import auth
from jongo.agentcli import exit_status
from jongo.errors import JongoError
from jongo.mcp import CAPS_META, PV_META, McpServer
from jongo.testing import TestClient
from jongo.tools import LOCAL, ToolContext, local_request, run_tool


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        yield build_notes_app()


# The shared contract's table, written out independently of agentcli._BY_CODE.
EXPECTED = {
    2: ["J517", "J402", "J403", "J404", "J422", "J304", "J421", "J211", "J212"],
    3: ["J411", "J205"],
    4: ["J208", "J209", "J210", "J420", "J424", "J508"],
    5: ["J429"],
    6: ["J213"],
    7: ["J518", "J300", "J301", "J302", "J303"],
    8: ["J503", "J504", "J509", "J505"],
    130: ["J431"],
    1: ["J407", "J425", "J430", "J000", "J408"],
}


@pytest.mark.parametrize("status, codes", sorted(EXPECTED.items()))
def test_every_code_maps_to_its_exit_status(status, codes):
    for code in codes:
        assert exit_status({"code": code}) == status, code
        assert exit_status({"code": code, "status": 500}) == status, "the code wins over the HTTP status"


@pytest.mark.parametrize("http, status", [(400, 2), (422, 2), (404, 3), (401, 4), (403, 4), (429, 6), (408, 7),
                                          (503, 7), (504, 7), (500, 1), (502, 1), (409, 1), (None, 1)])
def test_an_unknown_code_falls_back_to_the_http_status(http, status):
    assert exit_status({"code": "J999", "status": http}) == status


def test_progress_edge_cases():
    sent = []
    ctx = ToolContext(surface="mcp", emit=sent.append, progress_token="t")
    ctx.progress(True)                       # a bool isn't a number here
    ctx.progress("3")
    assert sent == []
    ctx.progress(1, total=True, message=None)
    assert sent[-1]["params"] == {"progressToken": "t", "progress": 1}, "a bool total and no message are left out"
    ctx._sent_at = float("-inf")
    ctx.progress(1)                          # equal to the last: dropped, even with the rate cap clear
    ctx.flush()
    assert len(sent) == 1
    ctx._sent_at = float("-inf")
    ctx.progress(2, 4, "m" * 600)
    assert sent[-1]["params"]["message"] == "m" * 499 + "…" and sent[-1]["params"]["total"] == 4


def test_an_unknown_log_level_is_info():
    sent = []
    ctx = ToolContext(surface="mcp", emit=sent.append, log_level="info")
    ctx.log("shouting", "hello")
    ctx.log("debug", "quiet")
    ctx.log("info", "exactly at the level")
    assert [m["params"]["level"] for m in sent] == ["info", "info"]


def test_a_dry_run_shows_only_the_callers_arguments(app):
    root = auth.User.create_user("root", "pw", is_admin=True)
    request = local_request(app)
    request.user = root
    for tool, arguments, shown in (("add_note", {"data": {"title": "x"}}, {"data": {"title": "x", "body": ""}}),
                                   ("export_notes", {"fmt": "markdown"}, {"fmt": "markdown"})):
        outcome = run_tool(app, app.tools[tool], arguments, request=request, principal=LOCAL, surface="mcp",
                           dry_run=True)
        assert outcome.ok and outcome.dry_run is True and outcome.value == shown, (tool, outcome.value)


def test_a_dry_run_over_mcp_has_the_dry_run_shape(app):
    server = McpServer(app, tools=None, act_as=auth.User.create_user("root", "pw", is_admin=True))
    note = app.t.Note.create(title="keep")
    reply = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "delete_note", "arguments": {"note": note.id}, "_meta": {"jongo/dryRun": True}}})
    assert reply["result"]["structuredContent"] == {"dry_run": True, "tool": "delete_note",
                                                    "arguments": {"note": note.id}, "destructive": True}
    assert app.t.Note.all().count() == 1


def test_a_token_of_exactly_sixteen_characters_is_accepted(app, monkeypatch):
    monkeypatch.setenv("NOTES_READ_TOKEN", "s" * 16)
    app.dev = False
    app.mcp(tokens={"NOTES_READ_TOKEN": {"scopes": ["notes:read"]}})
    client = TestClient(app)
    message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    assert client.post("/_jongo/mcp", json=message, headers={"Authorization": "Bearer " + "s" * 16,
                                                             "Host": "x"}).status == 200
    with pytest.raises(JongoError):
        app.mcp(path="/bad", tokens={"GOOD_NAME": {"scopes": [""]}})


def test_the_modern_header_alone_makes_a_request_modern(app):
    app.mcp()
    response = TestClient(app).post("/_jongo/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                                    headers={"Host": "127.0.0.1:8000", "MCP-Protocol-Version": "2026-07-28",
                                             "Mcp-Method": "tools/list"})
    assert response.status == 400 and response.json()["error"]["code"] == -32602, "it must carry the _meta envelope"
    initialize = TestClient(app).post("/_jongo/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                                           "params": {"protocolVersion": "2025-11-25"}},
                                      headers={"Host": "127.0.0.1:8000", "MCP-Protocol-Version": "2026-07-28"})
    assert initialize.status == 200 and initialize.json()["result"]["protocolVersion"] == "2025-11-25"


@pytest.mark.parametrize("page_size", [1, 2, 3, 4, 6, 12])
def test_pages_end_exactly_and_every_cursor_decodes(app, page_size):
    server = McpServer(app, tools=None, page_size=page_size)
    meta = {PV_META: "2026-07-28", CAPS_META: {}}
    names, cursor, pages = [], None, 0
    while True:
        params = {"_meta": meta, **({"cursor": cursor} if cursor else {})}
        result = server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": params})["result"]
        pages += 1
        names += [t["name"] for t in result["tools"]]
        assert result["tools"], "never an empty page"
        cursor = result.get("nextCursor")
        if not cursor:
            break
    assert len(names) == 12 == len(set(names)) and pages == -(-12 // page_size)
    json.dumps(names)


def test_production_keeps_the_message_of_an_error_meant_for_the_caller(app):
    app.dev = False
    request = local_request(app)
    request.user = None
    outcome = run_tool(app, app.tools["list_notes"], {"limit": "lots"}, request=request, principal=LOCAL,
                       surface="mcp")
    assert outcome.error["code"] == "J403" and "limit" in outcome.error["message"] and outcome.error["hint"]
    assert "browser" not in outcome.error["hint"], "argument hints for agents point at the input schema"


def test_a_token_without_a_user_is_counted_as_that_token(app, monkeypatch):
    from jongo import ratelimit, server
    from jongo.tools import Principal

    @app.tool(read_only=True)
    @server(rate_limit="5/minute")
    def counted() -> int:
        """Counted."""
        return 1

    request = local_request(app)
    request.user = None
    run_tool(app, app.tools["counted"], {}, request=request, principal=Principal("NOTES_BOT_TOKEN", ["*"]),
             surface="mcp")
    keys = list(ratelimit.limiter._hits)
    assert any(k.endswith("|token:NOTES_BOT_TOKEN") for k in keys) and any("|ip:" in k for k in keys), keys
