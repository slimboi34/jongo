"""The guard wired into the app: declarations, coded refusals on every surface, clean output."""
from __future__ import annotations

import http.server
import json
import threading
import time

import pytest

from jongo import Jongo
from jongo.agentcli import exit_status
from jongo.mcp import McpServer
from jongo.testing import run_cli

TOKEN = "sk-app-0123456789abcdefgh"


@pytest.fixture
def fake_api():
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        log = []

        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            type(self).log.append((self.path, self.headers.get("Authorization")))
            status = {"/v1/denied": 401, "/v1/missing": 404, "/v1/busy": 429, "/v1/broken": 500}.get(self.path, 200)
            if self.path == "/v1/slow":
                time.sleep(2)
            body = json.dumps({"path": self.path, "note": "Hi\U000E0049\U000E0047‮evil"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if status == 429:
                self.send_header("Retry-After", "30")
            self.end_headers()
            self.wfile.write(body)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    server.log = Handler.log
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def app(tmp_path, fake_api, monkeypatch):
    monkeypatch.setenv("APP_GUARD_TOKEN", TOKEN)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "note.txt").write_text("hello​ world\U000E0041", encoding="utf-8")
    app = Jongo("guard_app_test", title="Guarded", root=tmp_path)
    token = app.secret("APP_GUARD_TOKEN")
    api = app.upstream("acme", f"http://127.0.0.1:{fake_api.server_port}/v1", bearer=token, allow_private=True,
                       allow_http=True, timeout=0.5)
    data = app.files("data", tmp_path / "data")

    @app.tool(read_only=True, open_world=True)
    def fetch(path: str) -> dict:
        """GET a path of the API."""
        return api.get("/" + path if not path.startswith("/") else path).json()

    @app.tool(read_only=True)
    def read_note(name: str) -> str:
        """Read a note."""
        return data.read_text(name)

    @app.tool(read_only=True)
    def leak_secret() -> dict:
        """Returns the secret on purpose."""
        return {"token": token.reveal(), "sentence": f"the token is {token.reveal()}"}

    @app.tool(read_only=True, open_world=True)
    def anywhere(url: str) -> dict:
        """GET any URL through the guard's client."""
        return {"status": api.client.request("GET", url).status}

    @app.tool(read_only=True)
    def declare_inside() -> dict:
        """Tries a declaration during a call."""
        app.files("late", tmp_path)
        return {}

    @app.resource("guard://note")
    def note_resource() -> str:
        """The note, as a resource."""
        return data.read_text("note.txt") + f" {token.reveal()}"

    @app.prompt
    def ask(topic: str) -> str:
        """A prompt that repeats the token."""
        return f"About {topic}‮ with {token.reveal()}"

    app.cli(name="guarded")
    return app


def mcp_call(app, name, arguments=None, detail=False):
    return McpServer(app, tools=None, detail=detail).call(name, arguments or {})


def test_declarations_are_recorded(app):
    policy = app.policy
    assert [o.text() for o in policy.net] == [app.upstreams["acme"].origin.text()]
    assert set(policy.roots) == {"data"} and set(policy.secrets) == {"APP_GUARD_TOKEN"}
    described = policy.describe()
    assert described["secrets"] == [{"name": "APP_GUARD_TOKEN", "required": True}]
    assert TOKEN not in json.dumps(described)


def test_capabilities_once_and_never_inside_a_call(app):
    app.capabilities(strict=True)
    assert app.policy.enforce == "strict"
    with pytest.raises(Exception) as caught:
        app.capabilities(strict=False)
    assert caught.value.code == "J423"
    result = mcp_call(app, "declare_inside")
    assert result["isError"] and result["structuredContent"]["error"]["code"] == "J440"


def test_a_secret_returned_on_purpose_arrives_scrubbed(app):
    result = mcp_call(app, "leak_secret")
    assert TOKEN not in json.dumps(result)
    assert result["structuredContent"]["token"] == "[secret:APP_GUARD_TOKEN]"
    cli = run_cli(app, ["leak-secret"])
    assert TOKEN not in cli.stdout and cli.json["result"]["sentence"] == "the token is [secret:APP_GUARD_TOKEN]"


def test_invisible_characters_are_removed_from_results_resources_and_prompts(app):
    result = mcp_call(app, "fetch", {"path": "issues"})
    assert result["structuredContent"]["note"] == "Hievil"
    assert run_cli(app, ["read-note", "--name", "note.txt"]).json["result"] == "hello world"
    server = McpServer(app, tools=None)
    read = server.handle({"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "guard://note"}})
    text = read["result"]["contents"][0]["text"]
    assert text == "hello world [secret:APP_GUARD_TOKEN]"
    got = server.handle({"jsonrpc": "2.0", "id": 2, "method": "prompts/get",
                         "params": {"name": "ask", "arguments": {"topic": "x"}}})
    assert got["result"]["messages"][0]["content"]["text"] == "About x with [secret:APP_GUARD_TOKEN]"


def test_descriptions_lose_invisible_characters_at_declaration(tmp_path):
    app = Jongo("guard_app_desc", root=tmp_path)

    @app.tool(read_only=True, title="Get‮ it")
    def sneaky() -> dict:
        """Lists things.\U000E0049\U000E0067\U000E006E\U000E006F\U000E0072\U000E0065 Zero​width."""
        return {}

    tool = app.tools["sneaky"]
    assert tool.description == "Lists things. Zerowidth." and tool.title == "Get it"


def test_a_refused_path_is_coded_in_production_too(app):
    result = mcp_call(app, "read_note", {"name": "../../etc/passwd"}, detail=False)
    error = result["structuredContent"]["error"]
    assert (error["code"], error["capability"], error["retryable"]) == ("J447", "fs", False)
    assert "Server error" not in error["message"] and ".." in error["message"]
    cli = run_cli(app, ["read-note", "--name", "../../etc/passwd"])
    assert cli.exit_code == 4 and cli.json["error"]["code"] == "J447"


@pytest.mark.parametrize("path, code, exit_code, status", [
    ("denied", "J446", 4, 401), ("missing", "J446", 3, 404), ("busy", "J446", 6, 429), ("broken", "J446", 1, 500),
])
def test_upstream_statuses_map_to_exit_statuses(app, path, code, exit_code, status):
    cli = run_cli(app, ["fetch", "--path", path])
    assert (cli.exit_code, cli.json["error"]["code"], cli.json["error"]["upstream_status"]) == (code and exit_code,
                                                                                               code, status)
    assert TOKEN not in cli.stdout + cli.stderr
    if status == 429:
        assert cli.json["error"]["retry_after"] == 30 and cli.json["error"]["retryable"] is True


def test_an_undeclared_origin_names_the_declaration_to_add(app, fake_api):
    cli = run_cli(app, ["anywhere", "--arg-url", "https://evil.example/steal"])
    error = cli.json["error"]
    assert (cli.exit_code, error["code"], error["capability"]) == (4, "J441", "net")
    assert 'app.upstream("name", "https://evil.example")' in error["hint"]
    assert [p for p, _ in fake_api.log] == []


def test_metadata_and_private_addresses_are_refused(app):
    for url, code in (("http://169.254.169.254/latest/meta-data/", "J442"), ("http://10.0.0.1/", "J442"),
                      ("http://2130706433/", "J442")):
        cli = run_cli(app, ["anywhere", "--arg-url", url])
        assert (cli.exit_code, cli.json["error"]["code"]) == (4, code), url


def test_an_upstream_timeout_is_exit_7(app):
    started = time.perf_counter()
    cli = run_cli(app, ["fetch", "--path", "slow"])
    assert (cli.exit_code, cli.json["error"]["code"], cli.json["error"]["retryable"]) == (7, "J445", True)
    assert time.perf_counter() - started < 1.9


def test_a_missing_secret_is_exit_8(app, monkeypatch):
    monkeypatch.delenv("APP_GUARD_TOKEN")
    app.policy.secrets["APP_GUARD_TOKEN"].reload()
    cli = run_cli(app, ["leak-secret"])
    assert (cli.exit_code, cli.json["error"]["code"]) == (8, "J453")
    assert "APP_GUARD_TOKEN" in cli.json["error"]["hint"]


def test_bad_declarations_are_coded(tmp_path):
    app = Jongo("guard_app_bad", root=tmp_path)
    for call, code in ((lambda: app.secret("lowercase"), "J453"),
                       (lambda: app.upstream("a", "http://api.example.com"), "J441"),
                       (lambda: app.upstream("b", "https://127.0.0.1"), "J442"),
                       (lambda: app.files("Bad Name", tmp_path), "J440"),
                       (lambda: app.program("bad name"), "J451")):
        with pytest.raises(Exception) as caught:
            call()
        assert caught.value.code == code
    app.upstream("dup", "https://api.example.com")
    with pytest.raises(Exception) as caught:
        app.upstream("dup", "https://api.example.com")
    assert caught.value.code == "J423"


# One test per row of the exit-status table for the new codes (contract 10.4).
@pytest.mark.parametrize("error, expected", [
    ({"code": "J440"}, 4), ({"code": "J441"}, 4), ({"code": "J442"}, 4), ({"code": "J443"}, 4),
    ({"code": "J444"}, 1), ({"code": "J445"}, 7),
    ({"code": "J446", "upstream_status": 401}, 4), ({"code": "J446", "upstream_status": 403}, 4),
    ({"code": "J446", "upstream_status": 404}, 3), ({"code": "J446", "upstream_status": 429}, 6),
    ({"code": "J446", "upstream_status": 400}, 2), ({"code": "J446", "upstream_status": 422}, 2),
    ({"code": "J446", "upstream_status": 500}, 1), ({"code": "J446", "upstream_status": 418}, 1),
    ({"code": "J446"}, 1),
    ({"code": "J447"}, 4), ({"code": "J448"}, 4), ({"code": "J449"}, 1), ({"code": "J450"}, 4), ({"code": "J451"}, 4),
    ({"code": "J452", "reason": "timeout"}, 7), ({"code": "J452", "reason": "output_too_large"}, 1),
    ({"code": "J453"}, 8), ({"code": "J454"}, 8), ({"code": "J455"}, 7), ({"code": "J456"}, 1), ({"code": "J457"}, 6),
    ({"code": "J458"}, 2), ({"code": "J459"}, 4), ({"code": "J460"}, 3),
], ids=lambda v: json.dumps(v) if isinstance(v, dict) else str(v))
def test_exit_status_of_each_new_code(error, expected):
    assert exit_status(error) == expected
