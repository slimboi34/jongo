"""@app.tool, @app.resource and @app.prompt, and the one pipeline every tool call goes through."""
import enum
import random
import typing
from typing import Literal, Optional, TypedDict

import pytest

from agent_helpers import build_notes_app, fresh_registries
from jongo import Jongo, auth, db, ratelimit, rpc, server
from jongo.errors import JongoError
from jongo.schema import conforms, json_schema, openapi
from jongo.testing import TestClient
from jongo.tools import LOCAL, Principal, ToolContext, _template_overlap, local_request, run_tool


@pytest.fixture()
def app(monkeypatch):
    with fresh_registries(monkeypatch):
        yield build_notes_app()


def call(app, name, arguments=None, *, user=None, principal=LOCAL, surface="mcp", dry_run=False):
    request = local_request(app)
    request.user = user
    return run_tool(app, app.tools[name], arguments or {}, request=request, principal=principal, surface=surface,
                    dry_run=dry_run)


def admin():
    return auth.User.create_user("root", "pw", is_admin=True)


# ============================================================================ registration ==


def test_the_notes_app_registers_its_surfaces_on_the_app_not_globally(app):
    assert sorted(app.tools) == ["add_note", "delete_note", "export_notes", "list_notes"]
    assert sorted(app.resources) == ["notes://note/{note_id}", "notes://recent"]
    assert sorted(app.prompts) == ["summarise_notes"]
    assert app.t.list_notes.tool is app.tools["list_notes"] and app.t.delete_note.tool.name == "delete_note"
    other = Jongo("other_app", secret_key="k" * 40)
    assert other.tools == {} and other.resources == {} and other.prompts == {}


def test_annotations_are_explicit_and_unstated_means_destructive(app):
    assert app.tools["list_notes"].annotations() == {"readOnlyHint": True, "destructiveHint": False,
                                                     "idempotentHint": False, "openWorldHint": False}
    assert app.tools["delete_note"].annotations()["destructiveHint"] is True
    assert app.tools["add_note"].annotations()["destructiveHint"] is False

    @app.tool
    def touch() -> int:
        """Touch something."""
        return 1

    assert app.tools["touch"].is_destructive and not app.tools["touch"].stated


def test_a_plain_tool_has_no_browser_route_stub_or_openapi_entry(app):
    function = app.t.delete_note
    assert function.id not in rpc.SERVER_FUNCTIONS and not function.registered
    assert app.t.list_notes.id in rpc.SERVER_FUNCTIONS, "@app.tool on @server keeps the browser route"
    refused = TestClient(app).post(f"/_jongo/rpc/{function.id}", json={"args": [], "kwargs": {"note": 1}})
    assert refused.status == 404 and refused.json()["error"]["code"] == "J401"
    paths = openapi(app)["paths"]
    assert not any("delete_note" in p or "export_notes" in p for p in paths)
    assert any(p.endswith("list_notes") for p in paths)
    js, _ = app.bundle()
    assert "delete_note" not in js and "export_notes" not in js


def test_the_browser_path_is_unchanged_for_a_function_that_is_also_a_tool(app):
    client = TestClient(app)
    with pytest.raises(Exception) as refused:
        client.rpc(app.t.add_note, {"title": "x"})
    assert refused.value.code == "J208"
    client.login(admin())
    note = client.rpc(app.t.add_note, {"title": "From the browser"})
    assert note["title"] == "From the browser"
    assert client.rpc(app.t.list_notes)[0]["id"] == note["id"]


def test_ctx_is_special_only_on_tools(app):
    @server
    def plain(ctx: int) -> int:
        return ctx * 2

    assert plain.ctx_param is None
    assert TestClient(app).rpc(plain, 21) == 42, "an existing @server function with a ctx argument is unaffected"
    schema = app.tools["export_notes"].input_schema()
    assert "ctx" not in schema["properties"], "the context is supplied by the server, never by the caller"
    outcome = call(app, "export_notes", {"ctx": 1})
    assert outcome.error["code"] == "J404"


# ================================================================== the pipeline, in order ==


def test_step_1_a_tool_is_only_offered_on_its_surfaces(app):
    calls = {}

    @app.tool(read_only=True, surfaces=["cli"])
    def cli_only() -> int:
        """Only for the command line."""
        calls["n"] = calls.get("n", 0) + 1
        return 1

    assert call(app, "cli_only", surface="mcp").error["code"] == "J421"
    assert call(app, "cli_only", surface="cli").value == 1 and calls == {"n": 1}


def test_step_2_scopes_come_before_the_guards_and_cost_nothing(app):
    reader = Principal("reader", ["notes:read"])
    outcome = call(app, "add_note", {"data": {"title": "x"}}, principal=reader)
    assert outcome.error["code"] == "J424" and outcome.error["status"] == 403, "not J208: scopes are checked first"
    assert len(ratelimit.limiter) == 0 and app.t.calls == {}
    assert call(app, "list_notes", principal=reader).ok


def test_step_3_login_and_admin_are_checked_before_the_rate_limit(app):
    assert call(app, "add_note", {"data": {"title": "x"}}).error["code"] == "J208"
    ann = auth.User.create_user("ann", "pw")
    assert call(app, "delete_note", {"note": 1}, user=ann).error["code"] == "J209"
    assert len(ratelimit.limiter) == 0, "a refused call isn't charged to the rate limit"
    assert app.t.calls == {}


def test_step_4_the_rate_limit_is_shared_with_the_browser_and_a_dry_run_only_peeks(app):
    root = admin()

    @app.tool(destructive=False)
    @server(login_required=True, rate_limit="2/minute")
    def ping(request) -> str:
        """Ping."""
        return "pong"

    for _ in range(5):
        assert call(app, "ping", user=root, dry_run=True).ok, "a dry run doesn't spend the budget"
    client = TestClient(app)
    client.login(root)
    assert client.rpc(ping) == "pong"                      # the browser spends one
    assert call(app, "ping", user=root).value == "pong"     # the agent the other
    refused = call(app, "ping", user=root)
    assert refused.error["code"] == "J213" and refused.error["retry_after"] >= 1
    assert call(app, "ping", user=root, dry_run=True).error["code"] == "J213", "a dry run reports the refusal"


def test_step_5_arguments_are_checked_before_the_function_runs(app):
    root = admin()
    assert call(app, "list_notes", {"colour": "red"}).error["code"] == "J404"
    assert call(app, "list_notes", {"limit": "many"}).error["code"] == "J403"
    assert call(app, "list_notes", {"status": "deleted"}).error["code"] == "J403"
    invalid = call(app, "add_note", {"data": {"title": ""}}, user=root)
    assert invalid.error["code"] == "J304" and "title" in invalid.error["errors"]
    assert call(app, "delete_note", {"note": 99}, user=root).error["code"] == "J411"
    assert app.t.calls == {}


def test_step_6_a_dry_run_returns_the_coerced_arguments_and_never_calls(app):
    root = admin()
    note = app.t.Note.create(title="Keep")
    outcome = call(app, "delete_note", {"note": str(note.id)}, user=root, dry_run=True)
    assert outcome.ok and outcome.dry_run and outcome.value == {"note": note.id}
    assert call(app, "list_notes", {"limit": "3"}, dry_run=True).value == {"limit": 3}
    assert app.t.calls == {} and app.t.Note.all().count() == 1


def test_step_7_the_call_gets_its_context_and_async_functions_are_awaited(app):
    seen = {}

    @app.tool(read_only=True)
    async def inspect_call(ctx, n: int) -> int:
        """Look at the call."""
        seen.update(surface=ctx.surface, principal=ctx.principal.name, dry_run=ctx.dry_run)
        return n + 1

    assert call(app, "inspect_call", {"n": 1}, surface="cli").value == 2
    assert seen == {"surface": "cli", "principal": "local", "dry_run": False}


def test_step_8_results_are_json_and_match_the_output_schema(app):
    @app.tool(read_only=True)
    def wrong_shape() -> list[int]:
        """Promises integers."""
        return [1, "two"]

    @app.tool(read_only=True)
    def not_json() -> dict:
        """Returns an object JSON can't carry."""
        return {"x": object()}

    dev = call(app, "wrong_shape")
    assert dev.error["code"] == "J425" and "$[1]" in dev.error["message"]
    app.dev = False
    production = call(app, "wrong_shape")
    assert production.error["code"] == "J425" and production.error["message"] == "Server error"
    assert call(app, "not_json").error["code"] == "J437"
    assert call(app, "export_notes").value == {"format": "json", "notes": []}


def test_an_exception_from_the_app_says_server_error_in_production(app):
    @app.tool(read_only=True)
    def explode() -> int:
        """Boom."""
        raise RuntimeError("the database password is hunter2")

    dev = call(app, "explode")
    assert dev.error["code"] == "J407" and "hunter2" in dev.error["message"] and "traceback" in dev.error
    app.dev = False
    production = call(app, "explode")
    assert production.error == {"code": "J407", "type": "RuntimeError", "message": "Server error", "status": 500,
                                "explain": "jongo explain J407"}


def test_progress_only_increases_and_is_capped_at_ten_a_second():
    sent = []
    ctx = ToolContext(surface="mcp", emit=sent.append, progress_token="t")
    for i in range(1, 200):
        ctx.progress(i, 199)
    ctx.progress(5)                        # doesn't increase: dropped
    ctx.flush()
    values = [m["params"]["progress"] for m in sent]
    assert values == sorted(set(values)) and values[-1] == 199, "strictly increasing, and the last is sent"
    assert len(values) <= 3, "a tight loop of 199 updates sends the first, maybe one more, and the last"
    silent = ToolContext(surface="mcp", emit=sent.append)   # no progress token: nothing is sent
    count = len(sent)
    silent.progress(1)
    silent.flush()
    assert len(sent) == count


# ======================================================================== definition errors ==


def _definition_error(make, code):
    with pytest.raises(JongoError) as caught:
        make()
    assert caught.value.code == code, caught.value
    assert str(caught.value.file).endswith("test_tools.py") and isinstance(caught.value.line, int), \
        "a definition error points at the definition"
    return caught.value


def test_every_tool_definition_error_is_j423_with_file_and_line(app):
    def tool(**options):
        def make():
            @app.tool(**options)
            def candidate() -> int:
                """A candidate."""
                return 1
        return make

    _definition_error(tool(name="Bad-Name"), "J423")
    _definition_error(tool(name="x" * 65), "J423")
    _definition_error(tool(name="jongo_mine"), "J423")
    _definition_error(tool(name="list_notes"), "J423")
    _definition_error(tool(read_only=True, destructive=True), "J423")
    _definition_error(tool(description=lambda: "built at run time"), "J423")
    _definition_error(tool(title=42), "J423")
    _definition_error(tool(surfaces=["browser"]), "J423")
    _definition_error(tool(examples=["title=x"]), "J423")
    _definition_error(tool(output="yes"), "J423")
    _definition_error(tool(scopes=[""]), "J423")

    def guards_twice():
        @app.tool(rate_limit="5/minute")
        @server(login_required=True)
        def twice() -> int:
            """Twice."""
            return 1

    assert "say it once, on @server" in _definition_error(guards_twice, "J423").hint

    def wrong_order():
        @server
        @app.tool(read_only=True)
        def upside_down() -> int:
            """Upside down."""
            return 1

    assert "@app.tool on top" in _definition_error(wrong_order, "J423").hint


def test_every_resource_and_prompt_definition_error_is_j428_with_file_and_line(app):
    def resource(uri, **options):
        def make():
            @app.resource(uri, **options)
            def candidate(note_id: int) -> dict:
                """A candidate."""
                return {}
        return make

    for uri in ("jongo://x/{note_id}", "file:///etc/{note_id}", "https://example.com/{note_id}", "no-scheme/{note_id}",
                "notes://x/{+note_id}", "notes://x/{note_id}/{other}", "notes://x/plain", "notes://x/{note_id}}",
                "notes://note/{note_id}"):
        _definition_error(resource(uri), "J428")
    assert "same URI" in str(_definition_error(resource("notes://{note_id}/1"), "J428"))

    def overlap():
        @app.resource("notes://note/{slug}")
        def by_slug(slug: str) -> dict:
            """By slug."""
            return {}

    assert "can match the same URI" in str(_definition_error(overlap, "J428"))
    _definition_error(resource("notes://fixed", list=lambda: []), "J428")

    def prompt(fn_source):
        def make():
            namespace = {"app": app}
            exec(compile(fn_source, __file__, "exec"), namespace)
        return make

    _definition_error(prompt("@app.prompt\ndef p(n: int) -> str:\n    'P.'\n    return ''\n"), "J428")
    _definition_error(prompt("@app.prompt\ndef p(t: str = 3) -> str:\n    'P.'\n    return ''\n"), "J428")
    _definition_error(prompt("@app.prompt\ndef p(*parts: str) -> str:\n    'P.'\n    return ''\n"), "J428")
    _definition_error(prompt("@app.prompt(name='Bad Name')\ndef p() -> str:\n    'P.'\n    return ''\n"), "J428")


def test_templates_match_one_segment_and_decode_once(app):
    resource = app.resources["notes://note/{note_id}"]
    assert resource.match("notes://note/12") == {"note_id": "12"}
    assert resource.match("notes://note/1%2F2") == {"note_id": "1/2"}
    assert resource.match("notes://note/1/2") is None and resource.match("notes://note/") is None
    assert _template_overlap("a://{x}/b", "a://c/{y}") and not _template_overlap("a://{x}/b", "a://{x}/c")
    assert not _template_overlap("a://x/{id}", "a://y/{id}") and _template_overlap("a://{x}", "a://p{y}")
    assert not _template_overlap("a://{x}", "a://{x}/{y}")


# ================================================================ conforms against jsonschema ==


class Colour(enum.Enum):
    RED = "red"
    BLUE = "blue"


_FORM = None


def _form():
    global _FORM
    if _FORM is None:
        from jongo import forms

        _FORM = forms.Schema("Bounded", name=forms.Text(min_length=2, max_length=5, pattern="[a-z]+"),
                             age=forms.Int(min=1, max=9), score=forms.Float(required=False, min=0.5))
    return _FORM


def _random_hint(rng: random.Random, depth: int = 0):
    leaves = [int, float, str, bool, type(None), Literal["a", "b", 3], Colour, bytes]
    if depth >= 3 or rng.random() < 0.4:
        return rng.choice(leaves)
    kind = rng.randrange(9)
    if kind == 7:
        return _form()
    if kind == 8:
        return dict[int, _random_hint(rng, depth + 1)]
    inner = _random_hint(rng, depth + 1)
    if kind == 0:
        return list[inner]
    if kind == 1:
        return dict[str, inner]
    if kind == 2:
        return tuple[inner, _random_hint(rng, depth + 1)]
    if kind == 3:
        return Optional[inner]
    if kind == 4:
        return typing.Union[inner, _random_hint(rng, depth + 1)]
    if kind == 5:
        return set[rng.choice([int, str])]
    fields = {f"f{i}": _random_hint(rng, depth + 1) for i in range(rng.randrange(1, 4))}
    return TypedDict(f"TD{rng.randrange(1000)}", fields)


def _random_value(rng: random.Random, schema: dict, depth: int = 0):
    """Mostly a value that fits, sometimes one that doesn't, sometimes anything at all."""
    if depth > 4 or rng.random() < 0.08:
        return rng.choice([None, True, 0, 1.5, 2.0, "x", "", [], {}, [1, 1], {"f0": 1}, "red", 3, "a"])
    if "anyOf" in schema:
        return _random_value(rng, rng.choice(schema["anyOf"]), depth + 1)
    if "enum" in schema:
        return rng.choice(schema["enum"] + [rng.choice(["c", 4, True])])
    kind = schema.get("type")
    if kind == "null":
        return None
    if kind == "boolean":
        return rng.random() < 0.5
    if kind == "integer":
        return rng.choice([0, -3, 7, 2.0, 2**40, 1, 9, 10])
    if kind == "number":
        return rng.choice([0, 1.25, -7, 1e10, 0.5, 0.25])
    if kind == "string":
        return rng.choice(["", "hello", "ünï", "42", "ab", "abcdef", "AAAA", "AB==", "a1", " 7 "])
    if kind == "array":
        if "prefixItems" in schema:
            items = [_random_value(rng, s, depth + 1) for s in schema["prefixItems"]]
            return items + ([1] if rng.random() < 0.1 else [])
        return [_random_value(rng, schema.get("items", {}), depth + 1) for _ in range(rng.randrange(4))]
    if kind == "object":
        properties = schema.get("properties", {})
        out = {k: _random_value(rng, s, depth + 1) for k, s in properties.items() if rng.random() < 0.9}
        if "additionalProperties" in schema and isinstance(schema["additionalProperties"], dict):
            for i in range(rng.randrange(3)):
                key = rng.choice([f"k{i}", str(i), f"-{i}", f" {i} "])
                out[key] = _random_value(rng, schema["additionalProperties"], depth + 1)
        if rng.random() < 0.1:
            out["extra"] = 1
        return out
    return rng.choice([1, "x", None])


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_conforms_agrees_with_jsonschema(seed):
    jsonschema = pytest.importorskip("jsonschema")
    rng = random.Random(seed)
    disagreements = []
    for _ in range(2000):
        schema = json_schema(_random_hint(rng), output=True)
        value = _random_value(rng, schema)
        ours = not conforms(value, schema)
        theirs = jsonschema.Draft202012Validator(schema).is_valid(value)
        if ours != theirs:
            disagreements.append((schema, value, ours, theirs))
    assert not disagreements, disagreements[:3]


def test_conforms_reports_the_path():
    schema = json_schema(list[dict[str, int]])
    assert conforms([{"a": 1}, {"b": "2"}], schema) == ["$[1].b: expected integer, got string"]
    assert conforms([], schema) == []
