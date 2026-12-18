"""Who may use the MCP endpoint: bearer tokens with scopes, auth=, 401s, the endpoint rate limit, headers."""
import base64
import json
import logging

import pytest

import jongo.mcp as mcp_module
from agent_helpers import build_notes_app, fresh_registries
from jongo import auth, doctor
from jongo.errors import JongoError
from jongo.mcp import CAPS_META, PV_META
from jongo.monitor import status
from jongo.testing import TestClient
from jongo.tools import Principal

READ = "r" * 24 + "-read-secret"
AGENT = "a" * 24 + "-agent-secret"
ROOT = "j" * 24 + "-root-secret"


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        app = build_notes_app(dev=False)
        auth.User.create_user("agent", "pw")
        monkeypatch.setenv("NOTES_READ_TOKEN", READ)
        monkeypatch.setenv("NOTES_AGENT_TOKEN", AGENT)
        monkeypatch.setenv("JONGO_MCP_TOKEN", ROOT)
        app.mcp(tokens={"NOTES_READ_TOKEN": {"scopes": ["notes:read"]},
                        "NOTES_AGENT_TOKEN": {"scopes": ["notes:read", "notes:write"], "user": "agent"}})
        yield app


def post(app, message, token=None, path="/_jongo/mcp", **headers):
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    headers.setdefault("Host", "notes.example.com")
    return TestClient(app).post(path, json=message, headers=headers)


def rpc(method, params=None, id_=1):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}}


def names(app, token):
    return [t["name"] for t in post(app, rpc("tools/list"), token).json()["result"]["tools"]]


def test_a_token_sees_and_calls_exactly_what_its_scopes_allow(app):
    assert names(app, READ) == ["export_notes", "list_notes"], "no jongo_* without jongo:dev"
    assert names(app, AGENT) == ["add_note", "export_notes", "list_notes"]
    assert names(app, ROOT)[:2] == ["jongo_context", "jongo_describe"], "JONGO_MCP_TOKEN holds every scope"
    refused = post(app, rpc("tools/call", {"name": "add_note", "arguments": {"data": {"title": "x"}}}), READ).json()
    assert refused["error"]["code"] == -32602
    added = post(app, rpc("tools/call", {"name": "add_note", "arguments": {"data": {"title": "Milk"}}}), AGENT).json()
    assert added["result"]["structuredContent"]["title"] == "Milk", "the token's user signs the call in"
    assert [r["uri"] for r in post(app, rpc("resources/list"), READ).json()["result"]["resources"]] == \
        ["notes://recent"]
    assert post(app, rpc("resources/read", {"uri": "jongo://context"}), READ).json()["error"]["code"] == -32002


def test_a_call_outside_scope_is_byte_identical_to_an_unknown_tool(app):
    message = rpc("tools/call", {"name": "delete_note", "arguments": {"note": 1}}, id_=9)
    outside = post(app, message, READ)
    del app.tools["delete_note"]
    unknown = post(app, message, ROOT)
    assert outside.status == unknown.status and outside.body == unknown.body


def test_no_token_or_a_wrong_one_is_401_with_www_authenticate(app):
    for token in (None, "nope", READ + "x", READ[:-1], "x" * 15):
        refused = post(app, rpc("tools/list"), token)
        assert refused.status == 401, token
        assert refused.headers["www-authenticate"] == 'Bearer realm="jongo-mcp"'
        assert refused.json()["error"]["code"] == "J420"
    assert post(app, rpc("tools/list"), path=f"/_jongo/mcp?token={READ}").status == 401, "never from the query"
    assert post(app, rpc("tools/list"), Authorization=f"Basic {READ}").status == 401
    assert post(app, rpc("tools/list"), READ, Origin="https://evil.example").status == 200, \
        "a caller holding a token may come from anywhere"
    assert post(app, rpc("tools/list"), Origin="https://evil.example").status == 403


def test_a_short_token_is_never_accepted_and_doctor_says_so(app, monkeypatch):
    monkeypatch.setenv("NOTES_READ_TOKEN", "x" * 15)
    assert post(app, rpc("tools/list"), "x" * 15).status == 401
    report = doctor(app, production=True)
    check = next(c for c in report["checks"] if c["id"] == "mcp_token_notes_read_token")
    assert check["status"] == "warn" and check["code"] == "J514" and "shorter than 16" in check["message"]
    monkeypatch.delenv("NOTES_AGENT_TOKEN")
    report = json.dumps(doctor(app, production=True))
    assert "NOTES_AGENT_TOKEN is not set" in report and "x" * 15 not in report and ROOT not in report


def test_every_token_is_compared_every_time(app, monkeypatch):
    seen = []

    def counting(a, b):
        seen.append(1)
        return a == b

    monkeypatch.setattr(mcp_module, "_compare", counting)
    for token in (ROOT, AGENT, "wrong-but-long-enough-token"):
        seen.clear()
        post(app, rpc("tools/list"), token)
        assert len(seen) == 3, f"{token[:4]}: compared {len(seen)} of 3 (no early exit)"


def test_the_endpoint_rate_limit(app):
    app.mcp(path="/limited", rate_limit="2/minute", tokens={"NOTES_READ_TOKEN": {"scopes": ["notes:read"]},
                                                            "NOTES_AGENT_TOKEN": {"scopes": ["notes:read"]}})
    assert post(app, rpc("tools/list"), READ, path="/limited").status == 200
    assert post(app, rpc("tools/list"), READ, path="/limited").status == 200
    over = post(app, rpc("tools/list"), READ, path="/limited")
    assert over.status == 429 and int(over.headers["retry-after"]) >= 1 and over.json()["error"]["code"] == "J213"
    assert post(app, rpc("tools/list"), AGENT, path="/limited").status == 429, \
        "the address is counted too, so switching tokens doesn't buy a fresh window"


def test_auth_callable_principals(app):
    calls = []

    def lookup(request, token):
        calls.append(token)
        if token == "opaque-1234567890":
            return Principal("ci", ["notes:read"], user="agent")
        if token == "explode":
            raise RuntimeError("introspection endpoint down")
        return {"not": "a principal"}

    app.mcp(path="/custom", auth=lookup)
    assert [t["name"] for t in post(app, rpc("tools/list"), "opaque-1234567890", path="/custom").json()
            ["result"]["tools"]] == ["export_notes", "list_notes"]
    assert post(app, rpc("tools/list"), "explode", path="/custom").status == 401
    assert post(app, rpc("tools/list"), "something", path="/custom").status == 401
    assert post(app, rpc("tools/list"), ROOT, path="/custom").status == 200 and ROOT not in calls, \
        "a configured token matches first; auth= sees only the others"


def modern_post(app, message, token, **headers):
    params = message["params"]
    params["_meta"] = {PV_META: "2026-07-28", CAPS_META: {}}
    base = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": message["method"]}
    if "name" in params or "uri" in params:
        base["Mcp-Name"] = params.get("name") or params.get("uri")
    base.update(headers)
    return post(app, message, token, **base)


def test_modern_headers_must_agree_with_the_body(app):
    assert modern_post(app, rpc("tools/list"), READ).status == 200
    ok = modern_post(app, rpc("tools/call", {"name": "list_notes", "arguments": {}}), READ)
    assert ok.status == 200 and ok.json()["result"]["resultType"] == "complete"
    for header, value in (("MCP-Protocol-Version", "2025-11-25"), ("Mcp-Method", "tools/list"), ("Mcp-Name", "other")):
        refused = modern_post(app, rpc("tools/call", {"name": "list_notes", "arguments": {}}), READ, **{header: value})
        assert refused.status == 400 and refused.json()["error"]["code"] == -32020, header
        assert refused.json()["error"]["data"]["code"] == "J439"
    missing = modern_post(app, rpc("tools/list"), READ)
    assert missing.status == 200
    unknown = modern_post(app, rpc("no/such"), READ)
    assert unknown.status == 404 and unknown.json()["error"]["code"] == -32601


def test_mcp_name_may_be_base64(app):
    @app.prompt(name="resume_notes")
    def resume(topic: str) -> str:
        """Résumé."""
        return f"Résumé of {topic}"

    uri = "notes://note/1"
    app.t.Note.create(title="Café")
    encoded = "=?base64?" + base64.b64encode(uri.encode()).decode() + "?="
    read = modern_post(app, rpc("resources/read", {"uri": uri}), READ, **{"Mcp-Name": encoded})
    assert read.status == 200 and "Café" in read.json()["result"]["contents"][0]["text"]
    bad = "=?base64?" + base64.b64encode(b"notes://note/2").decode() + "?="
    assert modern_post(app, rpc("resources/read", {"uri": uri}), READ, **{"Mcp-Name": bad}).status == 400
    assert modern_post(app, rpc("resources/read", {"uri": uri}), READ, **{"Mcp-Name": "=?base64?%%%?="}).status == 400


def test_the_token_never_reaches_a_log_status_or_error(app, monkeypatch):
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(self.format(record) + json.dumps(getattr(record, "_kv", {}), default=str))

    logger = logging.getLogger("jongo")
    handler, level = Capture(), logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        bodies = [post(app, rpc("tools/list"), token).text for token in (READ, READ + "x", AGENT)]
        bodies.append(post(app, rpc("tools/call", {"name": "list_notes", "arguments": {"limit": "x"}}), READ).text)
        bodies.append(post(app, rpc("tools/call", {"name": "delete_note", "arguments": {"note": 1}}), AGENT).text)
        bodies.append(post(app, {"broken": True}, READ).text)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    seen = "\n".join(records + bodies + [json.dumps(status(app), default=str),
                                         json.dumps(doctor(app, production=True), default=str)])
    for secret in (READ, AGENT, ROOT, READ[:20]):
        assert secret not in seen


def test_token_names_not_secrets_in_the_source(app):
    with pytest.raises(JongoError) as caught:
        app.mcp(path="/x", tokens={"s3cr3t-value-pasted-in": {"scopes": []}})
    assert caught.value.code == "J514" and "s3cr3t-value" not in str(caught.value)
    with pytest.raises(JongoError):
        app.mcp(path="/y", tokens={"GOOD_NAME": {"scope": ["typo"]}})


def test_doctor_warns_about_all_functions_and_admin_destructive_tools(app):
    root = auth.User.create_user("boss", "pw", is_admin=True)
    app.mcp(path="/everything", tools="all", act_as=root)
    ids = {c["id"] for c in doctor(app, production=True)["checks"]}
    assert "mcp_all_functions" in ids and "mcp_admin_destructive" not in ids, "delete_note has a scope"

    @app.tool(destructive=True)
    def purge() -> int:
        """Purge everything."""
        return 0

    assert "mcp_admin_destructive" in {c["id"] for c in doctor(app, production=True)["checks"]}
