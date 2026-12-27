"""Every API the guide and README promise must actually exist and behave as written.

Documentation that describes a function signature nobody can call is worse than no
documentation, so each claim in docs/guide.md that can be checked mechanically is checked
here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import jongo
from conftest import use_test_database
from jongo import (Jongo, Response, component, css, db, fragment, global_css, h, js, live,
                   navigate, raw, redirect, ref, refresh, server, state)
from jongo.html import div, h1, input_, li, p, span, ul
from jongo.testing import TestClient

GUIDE = Path(__file__).parent.parent / "docs" / "guide.md"
README = Path(__file__).parent.parent / "README.md"


@pytest.fixture(autouse=True)
def fresh():
    saved = dict(db.models_registry)
    db.models_registry.clear()
    use_test_database()
    yield
    db.close_connections()
    db.models_registry.clear()
    db.models_registry.update(saved)


# -- the public surface ------------------------------------------------------------------


def test_everything_the_guide_imports_exists():
    for name in ("Jongo", "Page", "Request", "Response", "redirect", "json_response",
                 "component", "state", "effect", "live", "ref", "navigate", "refresh",
                 "form_values", "js", "server", "css", "global_css", "h", "raw", "fragment",
                 "broadcast", "VNode", "HTTPError", "NotFound", "Forbidden", "ServerError",
                 "CompileError", "JongoError"):
        assert hasattr(jongo, name), f"jongo.{name} is documented but missing"


def test_db_surface():
    for name in ("Model", "Text", "Int", "Float", "Bool", "DateTime", "Date", "JSON",
                 "ForeignKey", "Q", "QuerySet", "ValidationError", "DoesNotExist",
                 "MultipleObjectsReturned", "transaction", "migrate", "plan_migrations",
                 "configure", "backend", "integrity_error", "query", "execute"):
        assert hasattr(db, name), f"db.{name} is documented but missing"


def test_auth_surface():
    from jongo import auth

    for name in ("User", "authenticate", "login", "logout"):
        assert hasattr(auth, name), f"jongo.auth.{name} is documented but missing"
    assert hasattr(auth.User, "create_user")


def test_cli_commands_exist():
    from jongo import cli

    source = Path(cli.__file__).read_text(encoding="utf-8")
    for command in ("new", "dev", "run", "migrate", "createadmin", "routes", "shell", "build", "cli", "serve",
                    "call", "read", "prompt", "config", "install", "--template", "--update"):
        assert f'"{command}"' in source, f"jongo {command} is documented but not in the CLI"


# -- styles: the signature the guide shows --------------------------------------------


def test_css_takes_declaration_dicts_not_a_css_string():
    sheet = css(card={"padding": 16, "border_radius": 12,
                      ":hover": {"background": "#fafafa"},
                      "& h2": {"margin": 0},
                      "@media (max-width: 600px)": {"padding": 8}})
    assert sheet.card.startswith("card-")
    assert "padding" in sheet.css()
    with pytest.raises(TypeError):        # a raw string is *not* the API
        css(".card { padding: 16px }")


def test_global_css_takes_a_string_or_a_dict():
    assert global_css("body { margin: 0 }").css().strip() == "body { margin: 0 }"
    assert "margin" in global_css({"body": {"margin": 0}}).css()


# -- pages, layouts and routing ----------------------------------------------------------


def test_page_route_and_layout():
    app = Jongo("guide_pages", secret_key="k")

    @app.layout
    def Shell(children):
        return div(span("shell"), children)

    @app.page("/")
    def home():
        return div(h1("home"))

    @app.page("/posts/<int:id>")
    def post(id: int):
        return div(f"post {id}")

    @app.get("/plain")
    def plain(request):
        return {"ok": True}

    @app.route("/go", methods=("POST",))
    def go(request):
        return redirect("/")

    client = TestClient(app)
    body = client.get("/").text
    assert "home" in body and "shell" in body, "the layout must wrap the page"
    assert "post 7" in client.get("/posts/7").text
    assert client.get("/posts/seven").status == 404
    assert client.get("/plain").json() == {"ok": True}
    assert client.post("/go").status in (302, 303)


def test_a_layout_component_receives_the_page_as_children():
    """The guide writes `def Shell(children)`; this is what actually arrives."""
    app = Jongo("guide_layout", secret_key="k")

    @app.layout
    @component
    def Shell(children):
        return div(span("shell"), children)

    @app.page("/")
    def home():
        return div("inner")

    body = TestClient(app).get("/").text
    assert "inner" in body and "shell" in body


# -- components and hooks ------------------------------------------------------------------


def test_component_props_and_keys_and_conditionals():
    app = Jongo("guide_components", secret_key="k")

    @component
    def Row(title, tone="plain"):
        return li(title, class_=f"row row--{tone}")

    @component
    def List(rows, error=None):
        return div(
            ul([Row(title=row, key=row) for row in rows]),
            p(error) if error else None,          # None renders nothing
            fragment(span("a"), span("b")),
        )

    @app.page("/")
    def home():
        return List(rows=["x", "y"])

    body = TestClient(app).get("/").text
    assert "row--plain" in body and "<li" in body
    assert "None" not in body


def test_state_effect_ref_and_live_are_component_only():
    from jongo.errors import JongoError

    for hook in (lambda: state(0), lambda: ref(None), lambda: live("c", lambda d: None)):
        with pytest.raises(JongoError):
            hook()


def test_browser_only_helpers_raise_on_the_server():
    from jongo.errors import JongoError

    for fn in (navigate, refresh):
        with pytest.raises(JongoError):
            fn("/x")


# -- server functions ------------------------------------------------------------------------


def test_server_function_types_and_model_parameters():
    app = Jongo("guide_server", secret_key="k")

    class Note(db.Model):
        title = db.Text(max_length=50)

    @server
    def rename(request, note: Note, title: str) -> dict:
        note.title = title
        note.save()
        return note.to_dict()

    @server
    def counts(request, values: list[int], flags: dict[str, bool]) -> dict:
        return {"total": sum(values), "flags": flags}

    @app.page("/")
    def home():
        return div("ok")

    db.migrate([Note])
    note = Note.create(title="before")
    client = TestClient(app)

    assert client.rpc(rename, note.pk, "after")["title"] == "after"
    assert client.rpc(counts, [1, 2, 3], {"a": True}) == {"total": 6, "flags": {"a": True}}

    response = client.post(f"/_jongo/rpc/{rename.id}", json={"args": [999999, "x"]})
    assert response.status == 404, "a missing model row must 404 before the function runs"


def test_the_error_contract_the_guide_describes():
    """Forbidden and ValidationError reach the browser; anything else does not."""
    from jongo import Forbidden

    app = Jongo("guide_errors", secret_key="k")

    class Person(db.Model):
        email = db.Text(max_length=50, unique=True)

    @server
    def refuse(request) -> dict:
        raise Forbidden("not yours")

    @server
    def invalid(request, email: str) -> dict:
        return Person.create(email=email).to_dict()

    @server
    def surprise(request) -> dict:
        raise RuntimeError("internal detail that must not leak")

    @app.page("/")
    def home():
        return div("ok")

    db.migrate([Person])
    client = TestClient(app)

    refused = client.post(f"/_jongo/rpc/{refuse.id}", json={"args": []})
    assert refused.status == 403 and "not yours" in refused.text

    client.rpc(invalid, "a@b.c")
    duplicate = client.post(f"/_jongo/rpc/{invalid.id}", json={"args": ["a@b.c"]})
    assert duplicate.status == 400
    assert duplicate.json()["error"]["errors"]["email"]

    leaked = client.post(f"/_jongo/rpc/{surprise.id}", json={"args": []})
    assert leaked.status == 500
    assert "internal detail" not in leaked.text, "an unexpected exception must not leak"


# -- the ORM ---------------------------------------------------------------------------------


def test_every_documented_lookup_runs():
    class Book(db.Model):
        title = db.Text(max_length=100, index=True)
        pages = db.Int(default=0)
        tags = db.JSON(default=list)
        note = db.Text(null=True)

    db.migrate([Book])
    Book.create(title="The Wind", pages=300, tags=["classic"])
    Book.create(title="Dune", pages=500)

    lookups = {
        "title__exact": "Dune", "title__iexact": "dune", "title__contains": "un",
        "title__icontains": "UN", "title__startswith": "D", "title__istartswith": "d",
        "title__endswith": "e", "title__iendswith": "E", "pages__gt": 100,
        "pages__gte": 100, "pages__lt": 1000, "pages__lte": 1000,
        "pages__in": [300, 500], "note__isnull": True, "title__ne": "Nothing",
    }
    for lookup, value in lookups.items():
        Book.filter(**{lookup: value}).count()     # must compile and run on both backends

    assert Book.filter(db.Q(title__startswith="The") | db.Q(pages=500)).count() == 2
    assert Book.filter(title="missing").first() is None
    assert Book.filter(title="Dune").exists()
    assert Book.all().order_by("-pages")[:1][0].title == "Dune"
    with db.transaction():
        Book.filter(title="Dune").update(pages=501)
    assert Book.get(title="Dune").pages == 501


def test_validation_error_carries_field_errors():
    class Person(db.Model):
        email = db.Text(max_length=100, unique=True)

    db.migrate([Person])
    Person.create(email="a@b.c")
    with pytest.raises(db.ValidationError) as caught:
        Person.create(email="a@b.c")
    assert "email" in caught.value.errors


def test_relations_and_reverse_accessors():
    class Author(db.Model):
        name = db.Text(max_length=50)

    class Book(db.Model):
        title = db.Text(max_length=50)
        author = db.ForeignKey(Author, related_name="books", on_delete="CASCADE")

    db.migrate([Author, Book])
    author = Author.create(name="ann")
    author.books.create(title="one")
    assert Book.filter(author__name__iexact="ANN").count() == 1
    assert author.books.count() == 1


# -- the guide's own text ------------------------------------------------------------------


def test_the_guide_has_no_broken_internal_anchors():
    text = GUIDE.read_text(encoding="utf-8")
    anchors = {re.sub(r"[^a-z0-9]+", "-", line.lstrip("#").strip().lower()).strip("-")
               for line in text.splitlines() if line.startswith("#")}
    for target in re.findall(r"\]\(#([a-z0-9-]+)\)", text):
        assert target in anchors, f"the guide links to #{target}, which is not a heading"


def test_the_guide_links_to_files_that_exist():
    text = GUIDE.read_text(encoding="utf-8")
    root = GUIDE.parent
    for href in re.findall(r"\]\((\.\./[^)#]+)\)", text):
        assert (root / href).resolve().exists(), f"the guide links to {href}, which does not exist"


def test_the_readme_and_guide_agree_on_the_css_api():
    """Both show `css(name={...})`, never a raw CSS string."""
    for path in (README, GUIDE):
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"(?<!global_)css\(\s*\"\"\"", text), f"{path.name} shows css() taking a string"


# -- §28: every example in the agents section runs, offline, and shows what it says ---------


def _agents_section() -> str:
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index("## 28. Agents and swarms inside the app")
    return text[start:text.index("\n## ", start + 1)]


def test_the_agents_section_examples_run_and_print_what_the_guide_says(monkeypatch):
    """Each ```python block of §28 is executed in order, in one namespace.

    A top-level expression followed by ``# value`` is evaluated and compared with the
    value in the comment, so the outputs the guide shows are the outputs the code gives.
    """
    from jongo import agents

    for name in ("JONGO_AGENT_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "JONGO_ENV"):
        monkeypatch.delenv(name, raising=False)

    def refuse(url, headers, body, timeout):
        raise AssertionError(f"a guide example tried to reach {url}")

    monkeypatch.setattr(agents, "_http_post", refuse)
    blocks = re.findall(r"```python\n(.*?)```", _agents_section(), re.S)
    assert len(blocks) >= 20
    checked = _run_blocks(blocks, "guide_agents_section")
    assert checked >= 45, f"only {checked} shown values were checked"


def _run_blocks(blocks: list, module: str) -> int:
    """Run guide code blocks in order in one namespace; check every ``expr  # value``. Returns the count."""
    import ast

    from jongo import rpc

    saved_functions = dict(rpc.SERVER_FUNCTIONS)
    namespace: dict = {"__name__": module}
    checked = 0
    try:
        for block in blocks:
            lines = block.splitlines()
            for node in ast.parse(block).body:
                source = ast.get_source_segment(block, node)
                shown = re.search(r"\s{2,}# (.+)$", lines[node.end_lineno - 1][node.end_col_offset:])
                if isinstance(node, ast.Expr) and shown:
                    try:
                        expected = ast.literal_eval(shown.group(1))
                    except (ValueError, SyntaxError):
                        expected = None
                    else:
                        code = compile(ast.Expression(node.value), "<guide>", "eval", dont_inherit=True)
                        value = eval(code, namespace)  # noqa: S307 - our own docs
                        assert value == expected, f"the guide says {source} is {shown.group(1)}; it is {value!r}"
                        checked += 1
                        continue
                # The node itself, not its source segment: that would drop a decorator.
                code = compile(ast.Module([node], type_ignores=[]), "<guide>", "exec", dont_inherit=True)
                exec(code, namespace)  # noqa: S102 - our own docs
            if "Order" in namespace:
                db.migrate()
                if not namespace["Order"].all().exists():
                    namespace["Order"].create(item="lamp")  # "(Order 1 is a lamp.)"
            elif "Note" in namespace:
                db.migrate()
    finally:
        rpc.SERVER_FUNCTIONS.clear()
        rpc.SERVER_FUNCTIONS.update(saved_functions)
    return checked


def test_the_secure_agents_section_examples_run_and_print_what_the_guide_says(monkeypatch):
    """§29 too: every ```python block runs offline and shows what it says (```py blocks need a real SDK)."""
    from jongo import agents

    for name in ("JONGO_AGENT_MODEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "JONGO_ENV", "JONGO_AUDIT_LOG"):
        monkeypatch.delenv(name, raising=False)

    def refuse(url, headers, body, timeout):
        raise AssertionError(f"a guide example tried to reach {url}")

    monkeypatch.setattr(agents, "_http_post", refuse)
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index("## 29. Secure agents with your own AI API")
    section = text[start:text.index("\n## ", start + 1)]
    blocks = re.findall(r"```python\n(.*?)```", section, re.S)
    assert len(blocks) >= 6
    assert _run_blocks(blocks, "guide_secure_agents") >= 13
    for name in ("tool_schemas", "execute_tool_call", "approve", "needs_approval", "cost_budget", "time_budget",
                 "max_tool_calls", "rate_limit", "agent_prices", "read_only", "scopes", "JONGO_AUDIT_LOG"):
        assert name in section, name


def test_the_agents_section_documents_every_parameter_and_limit():
    import inspect

    from jongo import agents
    from jongo.agents import Agent, Swarm
    from jongo.testing import FakeModel

    section = _agents_section()
    for function in (Jongo.agent, Jongo.swarm, Agent.run, Swarm.map, Swarm.parallel, Swarm.vote, Swarm.refine,
                     Swarm.orchestrate, Swarm.route, FakeModel.__init__):
        for name in inspect.signature(function).parameters:
            if name in ("self", "options") or name.startswith("_"):
                continue
            assert re.search(rf"\b{name}\b", section), f"§28 never mentions {function.__qualname__}({name}=)"
    for constant in ("MAX_DEPTH", "MAX_CONCURRENCY", "MAX_ITEMS", "MAX_TOOL_RESULT", "MAX_RESPONSE"):
        value = getattr(agents, constant)
        shown = f"{value:,}" if constant == "MAX_TOOL_RESULT" else "4 MiB" if constant == "MAX_RESPONSE" else str(value)
        assert constant in section and shown in section, constant
    assert agents.MAX_RESPONSE == 4 * 1024 * 1024 and agents.ANTHROPIC_VERSION in section
    for variable in ("JONGO_AGENT_MODEL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                     "OPENAI_API_KEY", "OPENAI_BASE_URL", "OLLAMA_HOST"):
        assert variable in section and variable in Path(agents.__file__).read_text(encoding="utf-8")
    for code in ("J430", "J431", "J432", "J433", "J434", "J435", "J436", "J476"):
        assert code in section


def test_the_agents_section_signatures_match_the_code():
    import inspect

    from jongo.agents import Agent, Swarm

    section = _agents_section()

    def shown(prefix: str) -> str:
        block = re.search(r"```text\n(" + re.escape(prefix) + r".*?)```", section, re.S)
        assert block, f"no signature block for {prefix}"
        return " ".join(block.group(1).split())

    def real(function, skip=()) -> str:
        parts, star = [], False
        for name, parameter in inspect.signature(function).parameters.items():
            if name == "self" or name.startswith("_") or name in skip:
                continue
            if parameter.kind is parameter.KEYWORD_ONLY and not star:
                parts.append("*")
                star = True
            if parameter.kind is parameter.VAR_KEYWORD:
                parts.append("**" + name)
            else:
                parts.append(name if parameter.default is parameter.empty else f"{name}={parameter.default!r}")
        return ", ".join(parts).replace("'", '"')

    everywhere = ("user", "request", "on_step")
    assert shown("app.agent(") == f"app.agent({real(Jongo.agent)})"
    assert shown("app.swarm(") == f"app.swarm({real(Jongo.swarm)})"
    assert shown("agent.run(") == f"agent.run({real(Agent.run)})"
    for shape in ("map", "parallel", "vote", "refine", "orchestrate", "route"):
        assert shown(f"swarm.{shape}(") == f"swarm.{shape}({real(getattr(Swarm, shape), everywhere)})"
    text = GUIDE.read_text(encoding="utf-8")
    assert f"app.tool_schemas({real(Jongo.tool_schemas)})" in " ".join(text.split())
    assert f"app.execute_tool_call({real(Jongo.execute_tool_call)})" in " ".join(text.split())
# -- agent surfaces (§27) -------------------------------------------------------------------


def _section(title: str) -> str:
    text = GUIDE.read_text(encoding="utf-8")
    start = text.index(title)
    return text[start:text.index("\n## ", start + 1)]


def test_the_agent_surface_names_the_guide_uses_exist():
    from jongo import mcp_client, testing, tools

    for name in ("Tool", "Resource", "Prompt", "ToolContext", "Principal", "Outcome", "Cancelled", "run_tool"):
        assert hasattr(tools, name), f"jongo.tools.{name} is documented but missing"
    for name in ("McpClient", "run_cli", "CliResult"):
        assert hasattr(testing, name), f"jongo.testing.{name} is documented but missing"
    for name in ("McpClient", "McpError", "ToolError", "Unreachable"):
        assert hasattr(mcp_client, name), f"jongo.mcp_client.{name} is documented but missing"
    for method in ("tool", "resource", "prompt", "cli", "mcp"):
        assert callable(getattr(Jongo, method)), f"app.{method}() is documented but missing"
    for method in ("call", "list_tools", "tool_names", "list_resources", "list_templates", "list_prompts", "read",
                   "get_prompt", "http", "stdio"):
        assert hasattr(mcp_client.McpClient, method), f"McpClient.{method} is documented but missing"


def test_the_guide_exit_status_table_is_the_cli_s():
    from jongo.agentcli import EXIT_CODES

    rows = dict(re.findall(r"^\| (\d+) \| (.+?) \|$", _section("## 27. Tools inside a web app"), re.M))
    assert {int(k): v for k, v in rows.items()} == EXIT_CODES


def test_the_guide_notes_app_runs_as_written():
    """The first code block of §27, executed as a module: four tools, the CLI refuses an unconfirmed delete."""
    import sys
    import types

    from jongo import auth, rpc
    from jongo.testing import McpClient, run_cli

    section = _section("## 27. Tools inside a web app")
    source = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    module = types.ModuleType("guide_notes_app")
    module.__file__ = str(GUIDE)
    saved = dict(rpc.SERVER_FUNCTIONS)
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, "guide_notes_app", "exec"), module.__dict__)
        app = module.app
        db.migrate()
        db.migrate([auth.User, auth.LoginSession])
        assert sorted(app.tools) == ["add_note", "delete_note", "export_notes", "list_notes"]
        assert sorted(app.resources) == ["notes://note/{note_id}", "notes://recent"] and list(app.prompts) == [
            "summarise_notes"]
        ann = auth.User.create_user("ann", "ann-password-1")
        mcp = McpClient(app, user=ann, scopes=["notes:read", "notes:write"])
        note = mcp.call("add_note", data={"title": "Pick up the parcel"})
        assert mcp.read(f"notes://note/{note['id']}")["title"] == "Pick up the parcel"
        result = run_cli(app, ["delete-note", "--note", str(note["id"])])
        assert result.exit_code == 4 and result.json["error"]["code"] == "J208", "anonymous: signed-in admins only"
        auth.User.create_user("root", "root-password-1", is_admin=True)
        result = run_cli(app, ["delete-note", "--note", str(note["id"]), "--user", "root"])
        assert result.exit_code == 5 and result.json["error"]["code"] == "J429"
    finally:
        sys.modules.pop(module.__name__, None)
        rpc.SERVER_FUNCTIONS.clear()
        rpc.SERVER_FUNCTIONS.update(saved)



def test_the_guide_tool_server_runs_as_written(monkeypatch, tmp_path):
    """The first code block of §26, as a module: a ToolServer whose tools reach only what it declares."""
    import sys
    import types

    from jongo.testing import FakeUpstream, run_cli

    monkeypatch.setenv("ACME_API_TOKEN", "sk-guide-0123456789abcdef")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))   # Windows' ~
    (tmp_path / "acme-data").mkdir()
    (tmp_path / "acme-data" / "n.md").write_text("note", encoding="utf-8")
    section = _section("## 26. Tool servers: MCP servers and CLIs for other systems")
    source = re.search(r"```python\n(.*?)```", section, re.S).group(1)
    module = types.ModuleType("guide_tool_server")
    module.__file__ = str(GUIDE)
    sys.modules[module.__name__] = module
    try:
        exec(compile(source, "guide_tool_server", "exec"), module.__dict__)
        app = module.app
        assert app.tool_server and sorted(app.tools) == ["get_issue", "read_note"] and callable(module.main)
        with FakeUpstream({"GET /issues/7": {"id": 7, "title": "x", "state": "open"}}) as fake:
            fake.attach(module.acme)
            assert run_cli(app, ["get-issue", "--issue-id", "7"]).json["result"]["id"] == 7
        assert run_cli(app, ["read-note", "--name", "n.md"]).json["result"] == "note"
        assert run_cli(app, ["read-note", "--name", "../x"]).exit_code == 4
        capabilities = run_cli(app, ["manifest"]).json["result"]["capabilities"]
        assert capabilities["net"] == [{"origin": "https://api.acme.com", "allow_private": False}]
    finally:
        sys.modules.pop(module.__name__, None)
