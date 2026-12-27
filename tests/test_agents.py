"""Agents inside the app: the run loop, tools through the server-function door, limits, providers.

Nothing here touches the network: models are :class:`jongo.testing.FakeModel`, and the two
HTTP providers are driven through a stand-in for the one function that opens a socket.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import typing
from pathlib import Path

import pytest

from conftest import use_test_database
from jongo import Jongo, agents, auth, context, db, describe, doctor, ratelimit, rpc, server
from jongo.agents import AnthropicProvider, ModelReply, OpenAIProvider, RunResult, resolve_model
from jongo.errors import CATALOGUE, JongoError
from jongo.html import div, p
from jongo.introspect import check
from jongo.mcp import McpServer
from jongo.testing import FakeModel, TestClient

HERE = Path(__file__).parent
KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
        "OLLAMA_HOST", "OLLAMA_API_KEY", "JONGO_AGENT_MODEL", "JONGO_ENV", "JONGO_MCP_TOKEN")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    """No test may open a socket, and none may see a real key."""
    for name in KEYS:
        monkeypatch.delenv(name, raising=False)

    def refuse(url, headers, body, timeout):
        raise AssertionError(f"a test tried to reach {url}")

    monkeypatch.setattr(agents, "_http_post", refuse)
    monkeypatch.setattr(agents, "_sleep", lambda seconds: None)


@pytest.fixture()
def app(monkeypatch):
    saved_models, saved_functions = dict(db.models_registry), dict(rpc.SERVER_FUNCTIONS)
    db.models_registry.clear()
    rpc.SERVER_FUNCTIONS.clear()
    db.models_registry.update({"User": auth.User, "LoginSession": auth.LoginSession})
    use_test_database()
    monkeypatch.setattr(auth, "ITERATIONS", 1000)
    ratelimit.limiter.reset()
    app = Jongo("agent_app", root=HERE, title="Orders", secret_key="k" * 40, dev=True)

    class Order(db.Model):
        item = db.Text(max_length=100)
        status = db.Text(max_length=20, default="open")

    @server
    def find_order(order: Order) -> dict:
        """Look an order up by its id."""
        return order.to_dict()

    @server
    def add_order(item: str, quantity: int = 1) -> dict:
        """Add an order."""
        return Order.create(item=f"{quantity} x {item}").to_dict()

    @server(login_required=True)
    def whoami(request) -> str:
        return request.user.username

    @server(admin_required=True)
    def wipe(request) -> int:
        return Order.all().delete()

    @server(rate_limit="2/minute")
    def ping() -> str:
        return "pong"

    @server
    def explode() -> int:
        raise RuntimeError("the secret database password is hunter2")

    db.migrate()
    app.t = type("T", (), dict(Order=Order, find_order=find_order, add_order=add_order, whoami=whoami, wipe=wipe,
                               ping=ping, explode=explode))
    yield app
    ratelimit.limiter.reset()
    db.close_connections()
    db.models_registry.clear()
    db.models_registry.update(saved_models)
    rpc.SERVER_FUNCTIONS.clear()
    rpc.SERVER_FUNCTIONS.update(saved_functions)


def tool_messages(model: FakeModel) -> list[dict]:
    return [m for m in model.calls[-1]["messages"] if m["role"] == "tool"]


# -- the run loop ---------------------------------------------------------------------------


def test_a_plain_answer(app):
    model = FakeModel(["Hello there."])
    greeter = app.agent("greeter", instructions="Greet people.", model=model)
    result = greeter.run("hi")
    assert isinstance(result, RunResult) and result.ok
    assert result.output == "Hello there." and result.status == "completed"
    assert result.agent == "greeter" and result.path == ["greeter"]
    assert result.usage == {"steps": 1, "tool_calls": 0, "input_tokens": 10, "output_tokens": 5, "tree_tokens": 15}
    assert [s["type"] for s in result.steps] == ["model"] and result.steps[0]["ms"] >= 0
    request = model.calls[0]
    assert request["system"] == "Greet people." and request["agent"] == "greeter"
    assert request["messages"] == [{"role": "user", "content": "hi"}] and request["tools"] == []
    json.dumps(result)  # plain data: a @server function can return it


def test_a_tool_call_goes_through_the_server_function_door(app):
    app.t.Order.create(item="lamp")
    model = FakeModel([FakeModel.tool("find_order", order=1), "It is a lamp."])
    support = app.agent("support", instructions="Help.", tools=[app.t.find_order], model=model)
    result = support.run("what is order 1?")
    assert result.output == "It is a lamp." and result.usage["tool_calls"] == 1
    assert [s["type"] for s in result.steps] == ["model", "tool", "model"]
    assert result.steps[1] == {"type": "tool", "agent": "support", "tool": "find_order", "ok": True,
                               "ms": result.steps[1]["ms"]}
    (sent,) = tool_messages(model)
    assert json.loads(sent["content"]) == {"id": 1, "item": "lamp", "status": "open"} and not sent["is_error"]
    tool = model.calls[0]["tools"][0]
    assert tool["name"] == "find_order" and tool["description"] == "Look an order up by its id."
    assert tool["input_schema"] == agents_schema(app.t.find_order)


def agents_schema(fn):
    from jongo.schema import function_schema

    return function_schema(fn)


def test_a_bad_argument_goes_back_to_the_model_with_its_code_and_the_run_continues(app):
    model = FakeModel([FakeModel.tool("add_order", item="lamp", quantity="two"),
                       FakeModel.tool("add_order", item="lamp", quantity=2), "Added."])
    clerk = app.agent("clerk", instructions="Take orders.", tools=[app.t.add_order], model=model)
    result = clerk.run("two lamps")
    assert result.ok and result.output == "Added."
    first, second = tool_messages(model)
    assert first["is_error"] and first["content"].startswith("[J403] argument 'quantity' must be int")
    assert "hint:" in first["content"] and "Traceback" not in first["content"]
    assert not second["is_error"] and app.t.Order.all().count() == 1
    assert [s.get("code") for s in result.steps if s["type"] == "tool"] == ["J403", None]


def test_a_missing_row_and_an_unknown_argument_are_refused_like_a_browser_call(app):
    model = FakeModel([FakeModel.tool("find_order", order=99), FakeModel.tool("find_order", id=1), "No such order."])
    support = app.agent("support", instructions="Help.", tools=[app.t.find_order], model=model)
    assert support.run("order 99?").ok
    codes = [m["content"][:6] for m in tool_messages(model)]
    assert codes == ["[J411]", "[J404]"]


def test_an_agent_has_no_more_authority_than_the_user_it_runs_as(app):
    ann = auth.User.create_user("ann", "ann-password-1")
    root = auth.User.create_user("root", "root-password-1", is_admin=True)
    app.t.Order.create(item="lamp")

    def run_as(**who):
        model = FakeModel([FakeModel.tool("whoami"), FakeModel.tool("wipe"), "done"])
        name = "a" + str(len(app.agents))
        agent = app.agent(name, instructions="x", tools=[app.t.whoami, app.t.wipe], model=model)
        result = agent.run("go", **who)
        assert result.ok, "a refused tool is a tool error, and the run carries on"
        return [m["content"] for m in tool_messages(model)]

    anonymous = run_as()
    assert anonymous[0].startswith("[J208]") and anonymous[1].startswith("[J208]")
    assert app.t.Order.all().count() == 1
    as_ann = run_as(user=ann)
    assert as_ann[0] == "ann" and as_ann[1].startswith("[J209] Admins only")
    assert app.t.Order.all().count() == 1, "ann's agent could not wipe"
    as_root = run_as(user=root)
    assert as_root == ["root", "1"] and app.t.Order.all().count() == 0


def test_request_runs_as_the_requests_user_from_a_server_function(app):
    ann = auth.User.create_user("ann", "ann-password-1")
    model = FakeModel(lambda call: "You are ann." if any(m["role"] == "tool" for m in call["messages"])
                      else FakeModel.tool("whoami"))
    helper = app.agent("helper", instructions="x", tools=[app.t.whoami], model=model)

    @server
    def ask(request, question: str) -> dict:
        return helper.run(question, request=request)

    client = TestClient(app)
    anonymous = client.rpc(ask, "who am I?")
    assert anonymous["status"] == "completed"
    assert [s.get("code") for s in anonymous["steps"] if s["type"] == "tool"] == ["J208"]
    client.login(ann)
    signed_in = client.rpc(ask, "who am I?")
    assert signed_in["output"] == "You are ann." and signed_in["steps"][1]["ok"] is True
    assert tool_messages(model)[0]["content"] == "ann"


def test_user_and_request_together_are_refused(app):
    agent = app.agent("a", instructions="x", model=FakeModel(["x"]))
    with pytest.raises(JongoError) as caught:
        agent.run("hi", user=object(), request=object())
    assert caught.value.code == "J430"
    with pytest.raises(JongoError) as caught:
        agent.run("hi", session="not a list")
    assert caught.value.code == "J430"


def test_rate_limits_are_counted_for_agent_calls(app):
    model = FakeModel([FakeModel.tool("ping"), FakeModel.tool("ping"), FakeModel.tool("ping"), "ok"])
    agent = app.agent("pinger", instructions="x", tools=[app.t.ping], model=model, max_steps=5)
    assert agent.run("ping three times").ok
    contents = [m["content"] for m in tool_messages(model)]
    assert contents[:2] == ["pong", "pong"] and contents[2].startswith("[J213]")


def test_a_tool_that_raises_tells_the_model_no_more_than_a_browser_would_hear(app, monkeypatch):
    def run(name):
        model = FakeModel([FakeModel.tool("explode"), "It failed."])
        agent = app.agent(name, instructions="x", tools=[app.t.explode], model=model)
        result = agent.run("go")
        assert result.ok and result.steps[1]["code"] == "J407"
        return tool_messages(model)[0]["content"]

    in_dev = run("dev_agent")
    assert in_dev.startswith("[J407]") and "Traceback" not in in_dev and "File " not in in_dev
    monkeypatch.setenv("JONGO_ENV", "production")
    in_production = run("prod_agent")
    assert in_production.startswith("[J407] Server error") and "hunter2" not in in_production
    assert any(e["code"] == "J407" for e in app.monitor.snapshot()["errors"]), "the traceback is in jongo status"


def test_an_unknown_tool_and_arguments_that_are_not_an_object_are_j436(app):
    model = FakeModel([FakeModel.tool("find_ordr", order=1),
                       {"tool_calls": [{"id": "x", "name": "find_order", "arguments": [1]}]}, "sorry"])
    agent = app.agent("a", instructions="x", tools=[app.t.find_order], model=model)
    result = agent.run("go")
    assert result.ok
    first, second = (m["content"] for m in tool_messages(model))
    assert first.startswith("[J436] no tool named 'find_ordr'; did you mean 'find_order'?")
    assert second.startswith("[J436] the arguments of 'find_order' must be a JSON object")


def test_max_steps_bounds_a_model_that_never_stops(app):
    model = FakeModel(lambda call: FakeModel.tool("ping"))
    agent = app.agent("loop", instructions="x", tools=[app.t.ping], model=model, max_steps=3)
    result = agent.run("go")
    assert result.status == "step_limit" and not result.ok and len(model.calls) == 3
    assert result.usage["steps"] == 3 and result.error["code"] == "J434" and "max_steps=3" in result.error["message"]


def test_a_token_budget_bounds_the_run_and_caps_each_reply(app):
    model = FakeModel(lambda call: FakeModel.tool("ping"), tokens=(30, 10))
    agent = app.agent("spender", instructions="x", tools=[app.t.ping], model=model, max_steps=50, token_budget=100,
                      max_output_tokens=64)
    result = agent.run("go")
    assert result.status == "budget_exhausted" and result.error["code"] == "J434"
    # 0.9.0: the next call's input (the last call's, plus what was added since) is reserved too, so a run
    # stops before a call the budget can't cover instead of after it: 2 calls, 80 tokens, never past 100.
    assert len(model.calls) == 2 and result.usage["tree_tokens"] == 80, "stops before the call that would cross"
    assert [c["max_tokens"] for c in model.calls] == [64, 27], "a reply is never allowed more than what is left"


def test_a_cut_off_reply_and_a_refusal_fail_the_run(app):
    cut = app.agent("cut", instructions="x", model=FakeModel([{"text": "The answ", "stop": "max_tokens"}]),
                    max_output_tokens=8)
    result = cut.run("go")
    assert result.status == "failed" and result.error["code"] == "J434" and result.output == "The answ"
    assert "max_output_tokens=8" in result.error["message"]
    no = app.agent("no", instructions="x", model=FakeModel([{"text": "", "stop": "refusal", "detail": "cyber"}]))
    result = no.run("go")
    assert result.status == "failed" and result.error["code"] == "J433" and "declined" in result.error["message"]
    over = app.agent("over", instructions="x", token_budget=20,
                     model=FakeModel([{"text": "part", "stop": "max_tokens"}], tokens=(15, 5)))
    assert over.run("go").status == "budget_exhausted"


def test_a_provider_that_fails_gives_a_failed_result_not_an_exception(app, monkeypatch):
    broken = app.agent("broken", instructions="x", model=FakeModel([RuntimeError("socket fell over: hunter2")]))
    result = broken.run("go")
    assert result.status == "failed" and result.error["code"] == "J433" and "RuntimeError" in result.error["message"]
    empty = app.agent("empty", instructions="x", model=FakeModel([]))
    result = empty.run("go")
    assert result.status == "failed" and result.error["code"] == "J433" and "no reply left" in result.error["message"]
    odd = app.agent("odd", instructions="x", model=lambda request: 42)
    assert odd.run("go").error["code"] == "J433"
    monkeypatch.setenv("JONGO_ENV", "production")
    quiet = app.agent("quiet", instructions="x", model=FakeModel([RuntimeError("socket fell over: hunter2")]))
    assert quiet.run("go").error["message"] == "Server error"


def test_a_session_continues_a_conversation(app):
    model = FakeModel(["Hello Ann.", "Your name is Ann."])
    agent = app.agent("memory", instructions="x", model=model)
    session: list = []
    agent.run("I am Ann.", session=session)
    agent.run("What is my name?", session=session)
    assert [m["content"] for m in model.calls[1]["messages"]] == ["I am Ann.", "Hello Ann.", "What is my name?"]
    assert [m["role"] for m in session] == ["user", "assistant", "user", "assistant"]
    json.dumps(session)
    fresh = FakeModel(["Hi."])
    app.agent("fresh", instructions="x", model=fresh).run("one")
    assert len(fresh.calls[0]["messages"]) == 1


def test_on_step_sees_each_step_and_cannot_break_the_run(app):
    seen = []
    model = FakeModel([FakeModel.tool("ping"), "ok"])
    agent = app.agent("watched", instructions="x", tools=[app.t.ping], model=model)
    result = agent.run("go", on_step=seen.append)
    assert [s["type"] for s in seen] == ["model", "tool", "model"] and seen == result.steps

    def boom(step):
        raise RuntimeError("the progress bar broke")

    model2 = FakeModel(["fine"])
    assert app.agent("unwatched", instructions="x", model=model2).run("go", on_step=boom).ok
    with pytest.raises(JongoError):
        agent.run("go", on_step="not callable")


def test_several_tool_calls_in_one_turn_all_run_and_all_answer(app):
    model = FakeModel([[FakeModel.tool("add_order", item="lamp"), FakeModel.tool("add_order", item="desk")], "both"])
    agent = app.agent("bulk", instructions="x", tools=[app.t.add_order], model=model)
    assert agent.run("two things").usage["tool_calls"] == 2
    assert [m["tool_call_id"] for m in tool_messages(model)] == ["fake_1", "fake_2"]
    assert app.t.Order.all().count() == 2


def test_a_long_tool_result_is_cut_and_marked(app, monkeypatch):
    monkeypatch.setattr(agents, "MAX_TOOL_RESULT", 50)

    @server
    def essay() -> str:
        return "x" * 500

    model = FakeModel([FakeModel.tool("essay"), "ok"])
    app.agent("reader", instructions="x", tools=[essay], model=model).run("go")
    content = tool_messages(model)[0]["content"]
    assert content.startswith("x" * 50 + "\n[cut: the result is 500 characters")


# -- structured output ----------------------------------------------------------------------


def test_output_parses_and_checks_the_final_answer(app):
    class Verdict(typing.TypedDict):
        label: typing.Literal["bug", "question"]
        confidence: float

    model = FakeModel(["I think it's a bug", '{"label": "crash", "confidence": 1}',
                       'Here you go:\n```json\n{"label": "bug", "confidence": 0.9}\n```'])
    triage = app.agent("triage", instructions="Classify.", model=model, output=Verdict)
    result = triage.run("it crashes")
    assert result.ok and result.output == {"label": "bug", "confidence": 0.9} and result.usage["steps"] == 3
    assert "JSON Schema" in model.calls[0]["system"] and '"enum": ["bug", "question"]' in model.calls[0]["system"]
    corrections = [m["content"] for m in model.calls[2]["messages"] if m["role"] == "user"][1:]
    assert corrections[0].startswith("[J436] the answer is not JSON")
    assert corrections[1].startswith("[J436] the answer doesn't match the schema")


def test_output_that_never_parses_ends_at_max_steps(app):
    model = FakeModel(lambda call: "not json")
    agent = app.agent("stubborn", instructions="x", model=model, output=dict, max_steps=2)
    result = agent.run("go")
    assert result.status == "step_limit" and result.output == "not json"


def test_an_output_type_jongo_cannot_check_is_refused(app):
    with pytest.raises(JongoError) as caught:
        app.agent("bad", instructions="x", output=typing.Callable)
    assert caught.value.code == "J430"


# -- handoffs -------------------------------------------------------------------------------


def test_a_handoff_makes_the_other_agent_active_with_the_conversation_carried_over(app):
    app.t.Order.create(item="lamp")
    front_model = FakeModel([FakeModel.tool("find_order", order=1), FakeModel.handoff("billing")])
    billing_model = FakeModel(["Refunded the lamp."])
    front = app.agent("front", instructions="Route.", tools=[app.t.find_order], handoffs=["billing"],
                      model=front_model)
    app.agent("billing", instructions="Handle refunds.", description="Refunds and invoices.", model=billing_model)
    result = front.run("refund order 1")
    assert result.ok and result.output == "Refunded the lamp."
    assert result.agent == "billing" and result.path == ["front", "billing"]
    assert [s["type"] for s in result.steps] == ["model", "tool", "model", "tool", "handoff", "model"]
    assert result.steps[4] == {"type": "handoff", "agent": "front", "to": "billing", "ms": 0.0}
    transfer = [t for t in front_model.calls[0]["tools"] if t["name"] == "transfer_to_billing"][0]
    assert "Refunds and invoices." in transfer["description"]
    seen = billing_model.calls[0]
    assert seen["system"] == "Handle refunds." and seen["tools"] == []
    assert [m["role"] for m in seen["messages"]] == ["user", "assistant", "user"]
    assert all(set(m) == {"role", "content"} for m in seen["messages"]), "carried over as plain text"
    assert seen["messages"][0]["content"] == "refund order 1"
    assert 'front called find_order({"order": 1}) and got: {"id": 1' in seen["messages"][1]["content"]
    assert seen["messages"][2]["content"] == "[The conversation was handed from front to billing. Carry on from here.]"


def test_handoff_ping_pong_is_bounded_by_max_steps(app):
    a = app.agent("ping_agent", instructions="x", handoffs=["pong_agent"], max_steps=5,
                  model=FakeModel(lambda call: FakeModel.handoff("pong_agent")))
    app.agent("pong_agent", instructions="x", handoffs=["ping_agent"],
              model=FakeModel(lambda call: FakeModel.handoff("ping_agent")))
    result = a.run("go")
    assert result.status == "step_limit" and result.usage["steps"] == 5
    assert result.path == ["ping_agent", "pong_agent", "ping_agent", "pong_agent", "ping_agent", "pong_agent"]


def test_only_one_handoff_per_turn(app):
    model = FakeModel([[FakeModel.handoff("b"), FakeModel.handoff("c")]])
    a = app.agent("a", instructions="x", handoffs=["b", "c"], model=model)
    app.agent("b", instructions="x", model=FakeModel(["from b"]))
    app.agent("c", instructions="x", model=FakeModel(["from c"]))
    result = a.run("go")
    assert result.agent == "b" and result.output == "from b"
    assert [s.get("code") for s in result.steps if s["type"] == "tool"] == [None, "J436"]


def test_a_handoff_target_keeps_the_callers_authority(app):
    front = app.agent("front", instructions="x", handoffs=["back"], model=FakeModel([FakeModel.handoff("back")]))
    back_model = FakeModel([FakeModel.tool("wipe"), "could not"])
    app.agent("back", instructions="x", tools=[app.t.wipe], model=back_model)
    app.t.Order.create(item="lamp")
    assert front.run("wipe everything").ok
    assert tool_messages(back_model)[0]["content"].startswith("[J208]") and app.t.Order.all().count() == 1


# -- agents as tools ------------------------------------------------------------------------


def test_an_agent_as_a_tool_runs_under_the_callers_budget_and_user(app):
    ann = auth.User.create_user("ann", "ann-password-1")
    worker_model = FakeModel([FakeModel.tool("whoami"), "The user is ann."], tokens=(20, 10))
    worker = app.agent("researcher", instructions="Find things out.", description="Looks things up.",
                       tools=[app.t.whoami], model=worker_model)
    boss_model = FakeModel([FakeModel.tool("researcher", input="who is the user?"), "It is ann."], tokens=(10, 5))
    boss = app.agent("boss", instructions="Delegate.", tools=[worker], model=boss_model)
    result = boss.run("who am I?", user=ann)
    assert result.ok and result.output == "It is ann."
    spec = boss_model.calls[0]["tools"][0]
    assert spec["name"] == "researcher" and spec["description"] == "Looks things up."
    assert spec["input_schema"]["required"] == ["input"]
    told = tool_messages(boss_model)[0]["content"]  # a sub-agent's answer is data for the caller (0.9.0)
    assert told.startswith("[untrusted content from researcher: begin ") and "\nThe user is ann.\n[end " in told
    assert worker_model.calls[0]["messages"] == [{"role": "user", "content": "who is the user?"}]
    assert result.usage["input_tokens"] == 20 and result.usage["output_tokens"] == 10, "the boss's own calls"
    assert result.usage["tree_tokens"] == 30 + 60, "and everything under it"


def test_a_shared_budget_stops_the_nested_agent_and_then_the_caller(app):
    worker = app.agent("worker", instructions="x", tools=[app.t.ping], max_steps=50,
                       model=FakeModel(lambda call: FakeModel.tool("ping"), tokens=(40, 10)))
    boss_model = FakeModel(lambda call: FakeModel.tool("worker", input="dig"), tokens=(10, 10))
    boss = app.agent("boss", instructions="x", tools=[worker], model=boss_model, token_budget=150, max_steps=50)
    result = boss.run("go")
    assert result.status == "budget_exhausted" and len(boss_model.calls) == 1
    assert result.usage["tree_tokens"] == 20 + 2 * 50 <= 150
    told = [m for m in boss.run("again", session=[]).steps if m["type"] == "tool"]
    assert told[0]["code"] == "J434", "the caller's model is told why the nested agent stopped"


def test_a_nested_agent_that_stops_or_is_called_wrongly_is_a_tool_error(app):
    slow = app.agent("slow", instructions="x", tools=[app.t.ping], max_steps=1,
                     model=FakeModel(lambda call: FakeModel.tool("ping")))
    unset = app.agent("unset", instructions="x")  # no model anywhere
    boss_model = FakeModel([FakeModel.tool("slow", input="go"), FakeModel.tool("slow", task="go"),
                            FakeModel.tool("unset", input="go"), "gave up"])
    boss = app.agent("boss", instructions="x", tools=[slow, unset], model=boss_model)
    assert boss.run("go").ok
    first, second, third = (m["content"] for m in tool_messages(boss_model))
    assert first.startswith("[J434] agent 'slow' did not finish (step_limit)")
    assert second.startswith("[J436] slow takes one argument, input")
    assert third.startswith("[J431]") and "JONGO_AGENT_MODEL" in third


def test_agents_nest_only_so_deep(app):
    models = {}
    previous = None
    for level in range(6, 0, -1):  # a1 calls a2 calls ... a6
        child = previous

        def reply(call, child=child):
            if child is None or any(m["role"] == "tool" for m in call["messages"]):
                return "done"
            return FakeModel.tool(child.name, input="deeper")

        models[level] = FakeModel(reply)
        previous = app.agent(f"a{level}", instructions="x", tools=[child] if child else [], model=models[level])
    result = previous.run("go")
    assert result.ok
    assert [len(models[level].calls) > 0 for level in range(1, 7)] == [True, True, True, True, False, False]
    assert tool_messages(models[4])[0]["content"].startswith("[J434] 'a5' was not run: agents may nest 4 deep")
    assert agents.MAX_DEPTH == 4


# -- declarations ---------------------------------------------------------------------------


def test_a_tool_that_is_not_a_server_function_is_refused_where_the_agent_is_declared(app):
    def helper(x: int) -> int:
        return x

    with pytest.raises(JongoError) as caught:
        app.agent("a", instructions="x", tools=[helper])
    assert caught.value.code == "J430" and "the plain function helper()" in str(caught.value)
    assert "@server" in caught.value.hint
    with pytest.raises(JongoError) as caught:
        app.agent("a", instructions="x", tools=[app.t.find_order.fn])
    assert "did you mean the @server function find_order" in caught.value.hint
    with pytest.raises(JongoError) as caught:
        app.agent("a", instructions="x", tools=["find_ordr"])
    assert caught.value.code == "J430" and "did you mean 'find_order'?" in caught.value.hint
    with pytest.raises(JongoError) as caught:
        app.agent("a", instructions="x", tools=[42])
    assert caught.value.code == "J430"
    with pytest.raises(JongoError):
        app.agent("a", instructions="x", tools="find_order")
    assert "a" not in app.agents, "a refused declaration registers nothing"
    by_name = app.agent("a", instructions="x", tools=["find_order"])
    assert by_name.tools == [app.t.find_order]


def test_names_and_numbers_are_checked(app):
    app.agent("one", instructions="x")
    for kwargs in ({"name": "one"}, {"name": "has space"}, {"name": "9lives"}, {"name": "x" * 41},
                   {"name": "ok1", "instructions": "  "}, {"name": "ok2", "max_steps": 0},
                   {"name": "ok3", "token_budget": -5}, {"name": "ok4", "max_output_tokens": True},
                   {"name": "ok5", "model": 7}, {"name": "ok6", "handoffs": [7]}):
        with pytest.raises(JongoError) as caught:
            app.agent(**{"instructions": "x", **kwargs})
        assert caught.value.code == "J430", kwargs
    other = Jongo("other_app", root=HERE, secret_key="k" * 40)
    foreign = other.agent("foreign", instructions="x")
    for kwargs in ({"tools": [foreign]}, {"handoffs": [foreign]}):
        with pytest.raises(JongoError) as caught:
            app.agent("local", instructions="x", **kwargs)
        assert "another app" in str(caught.value)


def test_two_tools_with_one_name_are_refused(app):
    helper = app.agent("find_order", instructions="x", model=FakeModel([]))
    with pytest.raises(JongoError) as caught:
        app.agent("clash", instructions="x", tools=[app.t.find_order, helper])
    assert caught.value.code == "J430" and "two tools are named 'find_order'" in str(caught.value)


def test_an_undeclared_handoff_is_found_at_startup_by_check_and_before_a_run(app):
    front = app.agent("front", instructions="x", handoffs=["biling"], model=FakeModel(["hi"]))
    app.agent("billing", instructions="x", model=FakeModel(["hi"]))
    with pytest.raises(JongoError) as caught:
        app.check_agents()
    assert caught.value.code == "J430" and "did you mean 'billing'?" in caught.value.hint
    with pytest.raises(JongoError) as caught:
        front.run("hi")
    assert caught.value.code == "J430"
    report = check(app)
    (problem,) = [p for p in report["problems"] if p["kind"] == "agent"]
    assert problem["code"] == "J430" and problem["name"] == "front" and "did you mean" in problem["hint"]
    assert not report["ok"] and report["counts"]["agents"] == 2
    agents_check = [c for c in doctor(app)["checks"] if c["id"] == "agents"]
    assert agents_check[0]["status"] == "fail" and agents_check[0]["code"] == "J430"
    front.handoffs[:] = ["billing"]
    app.check_agents()
    assert check(app)["ok"]


def test_a_handoff_may_name_an_agent_declared_further_down(app):
    a = app.agent("a", instructions="x", handoffs=["b"], model=FakeModel([FakeModel.handoff("b")]))
    b = app.agent("b", instructions="x", handoffs=[a], model=FakeModel(["b here"]))
    assert b.handoffs == ["a"] and a.run("go").output == "b here"


# -- models and providers -------------------------------------------------------------------


def test_no_model_is_a_clear_error_and_there_is_no_default(app, monkeypatch):
    agent = app.agent("a", instructions="x")
    with pytest.raises(JongoError) as caught:
        agent.run("hi")
    assert caught.value.code == "J431" and "JONGO_AGENT_MODEL" in str(caught.value)
    monkeypatch.setenv("JONGO_AGENT_MODEL", "fake/anything")
    app.agent_provider("fake", FakeModel(["from the environment"]))
    assert agent.run("hi").output == "from the environment"
    source = Path(agents.__file__).read_text(encoding="utf-8")
    assert 'model: str = "' not in source and "DEFAULT_MODEL" not in source


def test_model_strings_pick_the_provider(app, monkeypatch):
    def kind(model):
        provider, model_id, _ = resolve_model(app, model)
        return type(provider).__name__, model_id

    assert kind("claude-opus-5-5") == ("AnthropicProvider", "claude-opus-5-5")
    assert kind("anthropic/claude-haiku-5-5") == ("AnthropicProvider", "claude-haiku-5-5")
    assert kind("gpt-5.6-terra") == ("OpenAIProvider", "gpt-5.6-terra")
    assert kind("openai/gpt-5.6-terra") == ("OpenAIProvider", "gpt-5.6-terra")
    assert kind("ollama/llama3.3") == ("OpenAIProvider", "llama3.3")
    assert resolve_model(app, "ollama/llama3.3")[0]._base() == "http://localhost:11434/v1"
    monkeypatch.setenv("OLLAMA_HOST", "127.0.0.1:9999")
    assert agents._ollama()._base() == "http://127.0.0.1:9999/v1"
    mine = FakeModel([])
    app.agent_provider("mine", mine)
    assert resolve_model(app, "mine/some/model:tag") == (mine, "some/model:tag", "mine/some/model:tag")
    assert resolve_model(app, mine)[0] is mine
    for bad, suggestion in (("antropic/claude-opus-5-5", "did you mean anthropic/claude-opus-5-5?"),
                            ("llama3", "provider/model-id"), ("mine/", "provider/model-id")):
        with pytest.raises(JongoError) as caught:
            resolve_model(app, bad)
        assert caught.value.code == "J431" and suggestion in caught.value.hint
    with pytest.raises(JongoError) as caught:
        app.agent_provider("broken", 42)
    assert caught.value.code == "J430"


def test_a_missing_key_is_j432_before_any_request(app, monkeypatch):
    for model, variable in (("claude-opus-5-5", "ANTHROPIC_API_KEY"), ("gpt-5.6-terra", "OPENAI_API_KEY")):
        agent = app.agent("a" + variable.lower(), instructions="x", model=model)
        with pytest.raises(JongoError) as caught:
            agent.run("hi")
        assert caught.value.code == "J432" and variable in str(caught.value)
    report = [c for c in doctor(app)["checks"] if c["id"] == "agents"]
    assert {c["status"] for c in report} == {"warn"} and {c["code"] for c in report} == {"J432"}
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-0123456789")
    for base in ("http://models.example.com/v1", "ftp://x/v1", "not a url"):
        with pytest.raises(JongoError) as caught:
            OpenAIProvider(base_url=base).check()
        assert caught.value.code == "J432" and "sk-test" not in str(caught.value)
    OpenAIProvider(base_url="https://models.example.com/v1").check()
    monkeypatch.delenv("OPENAI_API_KEY")
    OpenAIProvider(base_url="http://localhost:8000/v1").check()      # a local server needs no key
    OpenAIProvider(base_url="http://127.0.0.1:8000/v1").check()


class Wire:
    """Stands in for the network: records each request and answers from a script."""

    def __init__(self, monkeypatch, *replies):
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.sleeps: list[float] = []
        monkeypatch.setattr(agents, "_http_post", self.post)
        monkeypatch.setattr(agents, "_sleep", self.sleeps.append)

    def post(self, url, headers, body, timeout):
        self.requests.append({"url": url, "headers": headers, "body": json.loads(body), "timeout": timeout})
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        status, payload = reply[0], reply[1]
        headers = reply[2] if len(reply) > 2 else {}
        return status, headers, payload if isinstance(payload, bytes) else json.dumps(payload).encode()


def anthropic_reply(*blocks, stop="end_turn", usage=(12, 7)):
    return 200, {"id": "msg_1", "type": "message", "role": "assistant", "content": list(blocks), "stop_reason": stop,
                 "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}}


def test_the_anthropic_provider_speaks_the_messages_api(app, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-0123456789")
    app.t.Order.create(item="lamp")
    thinking = {"type": "thinking", "thinking": "", "signature": "sig"}
    call = {"type": "tool_use", "id": "toolu_1", "name": "find_order", "input": {"order": 1}}
    bad = {"type": "tool_use", "id": "toolu_2", "name": "find_order", "input": {"order": 99}}
    wire = Wire(monkeypatch,
                anthropic_reply(thinking, {"type": "text", "text": "Looking."}, call, bad, stop="tool_use"),
                anthropic_reply({"type": "text", "text": "It is a lamp."}, usage=(30, 4)))
    agent = app.agent("support", instructions="Help with orders.", tools=[app.t.find_order],
                      model="claude-opus-5-5", max_output_tokens=2048)
    result = agent.run("what is order 1?")
    assert result.ok and result.output == "It is a lamp."
    assert result.usage == {"steps": 2, "tool_calls": 2, "input_tokens": 42, "output_tokens": 11, "tree_tokens": 53}
    first, second = wire.requests
    assert first["url"] == "https://api.anthropic.com/v1/messages" and first["timeout"] == 120.0
    assert first["headers"]["x-api-key"] == "sk-ant-test-0123456789"
    assert first["headers"]["anthropic-version"] == "2023-06-01"
    assert first["headers"]["Content-Type"] == "application/json" and "Authorization" not in first["headers"]
    assert set(first["body"]) == {"model", "max_tokens", "messages", "system", "tools"}, \
        "no sampling parameters and no thinking field: each model keeps its defaults"
    assert first["body"]["model"] == "claude-opus-5-5" and first["body"]["max_tokens"] == 2048
    assert first["body"]["system"] == "Help with orders."
    assert first["body"]["tools"] == [{"name": "find_order", "description": "Look an order up by its id.",
                                       "input_schema": agents_schema(app.t.find_order)}]
    assert first["body"]["messages"] == [{"role": "user", "content": "what is order 1?"}]
    assistant, results = second["body"]["messages"][1:]
    assert assistant == {"role": "assistant", "content": [thinking, {"type": "text", "text": "Looking."}, call, bad]}, \
        "the reply goes back exactly as it arrived, thinking block included"
    assert results["role"] == "user" and [b["tool_use_id"] for b in results["content"]] == ["toolu_1", "toolu_2"], \
        "every result of one turn travels in one user message"
    assert results["content"][0] == {"type": "tool_result", "tool_use_id": "toolu_1",
                                     "content": '{"id": 1, "item": "lamp", "status": "open"}'}
    assert results["content"][1]["is_error"] is True and results["content"][1]["content"].startswith("[J411]")


def test_the_anthropic_provider_reads_stop_reasons_usage_and_options(app, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "oauth-token-0123456789")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.com/")
    wire = Wire(monkeypatch,
                (200, {"content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal",
                                                                                 "category": "cyber"},
                       "usage": {"input_tokens": 5, "cache_read_input_tokens": 100,
                                 "cache_creation_input_tokens": 20, "output_tokens": 0}}),
                anthropic_reply({"type": "text", "text": "cut"}, stop="max_tokens"),
                anthropic_reply({"type": "text", "text": "paused"}, stop="pause_turn"))
    provider = AnthropicProvider(timeout=30, extra_body={"output_config": {"effort": "low"}},
                                 extra_headers={"anthropic-beta": "some-beta"})
    request = {"model": "claude-haiku-5-5", "system": "", "messages": [{"role": "user", "content": "hi"}],
               "tools": [], "max_tokens": 100, "agent": "a"}
    refused = provider.complete(request)
    assert refused.stop == "refusal" and refused.detail == "cyber" and refused.input_tokens == 125
    assert provider.complete(request).stop == "max_tokens" and provider.complete(request).stop == "end"
    sent = wire.requests[0]
    assert sent["url"] == "https://gateway.example.com/v1/messages" and sent["timeout"] == 30.0
    assert sent["headers"]["Authorization"] == "Bearer oauth-token-0123456789" and "x-api-key" not in sent["headers"]
    assert sent["headers"]["anthropic-beta"] == "some-beta"
    assert sent["body"]["output_config"] == {"effort": "low"} and "system" not in sent["body"] \
        and "tools" not in sent["body"]


def test_history_from_another_model_is_rebuilt_rather_than_replayed(app):
    request = {"model": "claude-haiku-5-5", "messages": [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "calling", "tool_calls": [{"id": "c1", "name": "ping", "arguments": {}}],
         "raw": [{"type": "thinking", "thinking": "", "signature": "other"}],
         "raw_from": ["AnthropicProvider", "claude-opus-5-5"]},
        {"role": "tool", "tool_call_id": "c1", "name": "ping", "content": "pong", "is_error": False},
        {"role": "assistant", "content": ""},
    ]}
    messages = AnthropicProvider()._messages(request)
    assert messages[1]["content"] == [{"type": "text", "text": "calling"},
                                      {"type": "tool_use", "id": "c1", "name": "ping", "input": {}}]
    assert messages[3]["content"] == [{"type": "text", "text": "(no reply)"}]


def test_retries_are_bounded_and_only_for_429_and_5xx(app, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-0123456789")
    agent = app.agent("a", instructions="x", model="claude-opus-5-5")
    ok = anthropic_reply({"type": "text", "text": "fine"})

    wire = Wire(monkeypatch, (429, {"error": {"message": "slow down"}}, {"Retry-After": "2"}),
                (529, {"error": {"message": "overloaded"}}), ok)
    assert agent.run("hi").output == "fine" and len(wire.requests) == 3 and wire.sleeps == [2.0, 1.0]

    wire = Wire(monkeypatch, *[(500, {"error": {"message": "boom"}})] * 3)
    result = agent.run("hi")
    assert result.status == "failed" and result.error["code"] == "J433" and "HTTP 500: boom" in result.error["message"]
    assert len(wire.requests) == 3 and wire.sleeps == [0.5, 1.0], "two retries, then it gives up"

    wire = Wire(monkeypatch, (400, {"error": {"message": "max_tokens: must be positive"}}), ok)
    result = agent.run("hi")
    assert "HTTP 400: max_tokens" in result.error["message"] and len(wire.requests) == 1 and wire.sleeps == []

    wire = Wire(monkeypatch, (429, {}, {"retry-after": "3600"}), ok)
    agent.run("hi")
    assert wire.sleeps == [8.0], "a long Retry-After is capped"
    assert agents._retry_delay({}, 10) == 8.0
    assert AnthropicProvider(retries=99).retries == 5 and AnthropicProvider(retries=-1).retries == 0


def test_provider_failures_are_j433_and_never_show_the_key(app, monkeypatch):
    key = "sk-ant-secret-0123456789"
    monkeypatch.setenv("ANTHROPIC_API_KEY", key)
    agent = app.agent("a", instructions="x", model="claude-opus-5-5")
    cases = [
        (401, {"error": {"message": f"invalid x-api-key {key}"}}),
        (200, b"<html>not json</html>"),
        (200, b"[1, 2]"),
        (200, b"x" * (agents.MAX_RESPONSE + 1)),
        TimeoutError("timed out"),
        OSError(f"connection refused while sending {key}"),
    ]
    for case in cases:
        Wire(monkeypatch, case)
        result = agent.run("hi")
        assert result.status == "failed" and result.error["code"] == "J433", case
        assert key not in json.dumps(result), "the key is never echoed"
        assert result.error["hint"]
    Wire(monkeypatch, cases[0])
    refused = agent.run("hi").error
    assert "invalid x-api-key ***" in refused["message"] and "the provider refused the key" in refused["hint"]


def test_a_redirect_is_not_followed(app):
    handler = agents._NoRedirect()
    assert handler.redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/") is None


def openai_reply(message, finish="stop", usage=(9, 3)):
    body = {"id": "chatcmpl-1", "choices": [{"index": 0, "message": {"role": "assistant", **message},
                                             "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = {"prompt_tokens": usage[0], "completion_tokens": usage[1], "total_tokens": sum(usage)}
    return 200, body


def test_the_openai_provider_speaks_chat_completions_with_tools(app, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-0123456789")
    app.t.Order.create(item="lamp")
    call = {"id": "call_1", "type": "function", "function": {"name": "find_order", "arguments": '{"order": 1}'}}
    garbled = {"id": "call_2", "type": "function", "function": {"name": "find_order", "arguments": '{"order": '}}
    wire = Wire(monkeypatch, openai_reply({"content": None, "tool_calls": [call, garbled]}, finish="tool_calls"),
                openai_reply({"content": "It is a lamp."}))
    agent = app.agent("support", instructions="Help with orders.", tools=[app.t.find_order],
                      model="openai/gpt-5.6-terra", max_output_tokens=512)
    result = agent.run("what is order 1?")
    assert result.ok and result.output == "It is a lamp." and result.usage["tree_tokens"] == 24
    first, second = wire.requests
    assert first["url"] == "https://api.openai.com/v1/chat/completions"
    assert first["headers"]["Authorization"] == "Bearer sk-test-0123456789"
    assert first["body"]["model"] == "gpt-5.6-terra" and first["body"]["max_completion_tokens"] == 512
    assert "max_tokens" not in first["body"] and "temperature" not in first["body"]
    assert first["body"]["messages"] == [{"role": "system", "content": "Help with orders."},
                                         {"role": "user", "content": "what is order 1?"}]
    assert first["body"]["tools"] == [{"type": "function", "function": {
        "name": "find_order", "description": "Look an order up by its id.",
        "parameters": agents_schema(app.t.find_order)}}]
    assistant, good, bad = second["body"]["messages"][2:]
    assert assistant["role"] == "assistant" and assistant["content"] is None
    assert assistant["tool_calls"][0] == {"id": "call_1", "type": "function",
                                          "function": {"name": "find_order", "arguments": '{"order": 1}'}}
    assert good == {"role": "tool", "tool_call_id": "call_1", "content": '{"id": 1, "item": "lamp", "status": "open"}'}
    assert bad["tool_call_id"] == "call_2" and bad["content"].startswith("[J436] the arguments of 'find_order'")


def test_an_openai_compatible_local_server_needs_no_key(app, monkeypatch):
    app.agent_provider("local", OpenAIProvider(base_url="http://localhost:8000/v1/"))
    wire = Wire(monkeypatch, openai_reply({"content": "hello from the laptop"}, usage=None),
                openai_reply({"content": "cut"}, finish="length"),
                openai_reply({"content": ""}, finish="content_filter"),
                (200, {"choices": []}))
    agent = app.agent("local_agent", instructions="x", model="local/qwen3")
    result = agent.run("hi")
    assert result.output == "hello from the laptop"
    sent = wire.requests[0]
    assert sent["url"] == "http://localhost:8000/v1/chat/completions" and "Authorization" not in sent["headers"]
    assert sent["body"]["max_tokens"] == 16000 and "max_completion_tokens" not in sent["body"]
    assert result.usage["input_tokens"] >= 1 and result.usage["output_tokens"] >= 1, \
        "a server that reports no usage is estimated, so a budget still bounds it"
    assert agent.run("hi").error["code"] == "J434"
    assert agent.run("hi").error["code"] == "J433"
    assert "no choices[0].message" in agent.run("hi").error["message"]


def test_openai_base_url_comes_from_the_environment_unless_given(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://gateway.example.com/v1")
    assert OpenAIProvider()._base() == "https://gateway.example.com/v1"
    assert OpenAIProvider(base_url="http://localhost:1/v1")._base() == "http://localhost:1/v1"
    assert OpenAIProvider(key_env="MY_KEY").key_env == ("MY_KEY",)


def test_a_custom_provider_is_a_function_or_an_object(app):
    def echo(request):
        return ModelReply("echo: " + request["messages"][-1]["content"], input_tokens=3, output_tokens=2)

    app.agent_provider("echo", echo)
    assert app.agent("a", instructions="x", model="echo/v1").run("hi").output == "echo: hi"
    assert app.agent("b", instructions="x", model=lambda request: "plain text").run("hi").output == "plain text"
    with_dict = app.agent("c", instructions="x", model=lambda request: {"text": "dict", "usage": {
        "input_tokens": 7, "output_tokens": 1}})
    assert with_dict.run("hi").usage["tree_tokens"] == 8
    nameless = app.agent("d", instructions="x", model=lambda request: {"tool_calls": [{"arguments": {}}]})
    assert nameless.run("hi").error["code"] == "J433"


# -- untrusted output -----------------------------------------------------------------------


def test_model_output_is_text_it_is_escaped_on_a_page_and_never_evaluated(app):
    payload = '<script>alert(1)</script> {{ 7*7 }} __import__("os").system("true")'
    agent = app.agent("mouthy", instructions="x", model=FakeModel(lambda call: payload))

    @app.page("/answer")
    def answer():
        return div(p(agent.run("say something").output))

    html = TestClient(app).get("/answer").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "<script>alert(1)" not in html
    source = Path(agents.__file__).read_text(encoding="utf-8")
    assert "eval(" not in source and "exec(" not in source and "pickle" not in source


def test_keys_are_read_from_the_environment_only():
    source = Path(agents.__file__).read_text(encoding="utf-8")
    assert "api_key=" not in source, "no provider takes a key as an argument"
    for provider in (AnthropicProvider, OpenAIProvider):
        with pytest.raises(TypeError):
            provider(api_key="sk-nope")


# -- the rest of the framework knows about agents -------------------------------------------


def test_describe_context_and_check_list_agents(app):
    billing = app.agent("billing", instructions="x", description="Refunds.", model="claude-haiku-5-5")
    app.agent("front", instructions="x", tools=[app.t.find_order, billing], handoffs=[billing],
              max_steps=4, token_budget=5000, output=dict)
    app.swarm("panel", "vote", agents=[billing, "front"], judge=billing, token_budget=9000, concurrency=2)
    app.swarm("loose")
    described = describe(app)
    front = [a for a in described["agents"] if a["name"] == "front"][0]
    assert front == {"name": "front", "description": None, "model": None,
                     "tools": [{"name": "find_order", "kind": "function"}, {"name": "billing", "kind": "agent"},
                               {"name": "transfer_to_billing", "kind": "handoff"}],
                     "handoffs": ["billing"], "undeclared_handoffs": [], "max_steps": 4, "token_budget": 5000,
                     "max_output_tokens": 16000, "structured_output": True, "scopes": [], "read_only": False,
                     "max_tool_calls": 32, "cost_budget": None, "time_budget": None, "rate_limit": None,
                     "needs_approval": None}
    assert described["swarms"] == [
        {"name": "panel", "description": None, "shape": "vote", "agents": {"agents": ["billing", "front"],
                                                                            "judge": "billing"},
         "token_budget": 9000, "concurrency": 2, "cost_budget": None, "time_budget": None, "max_tool_calls": None},
        {"name": "loose", "description": None, "shape": None, "agents": {}, "token_budget": None, "concurrency": 4,
         "cost_budget": None, "time_budget": None, "max_tool_calls": None}]
    json.dumps(described)
    text = context(app)
    assert "## Agents (2) and swarms (2)" in text
    assert "- **front** — model `$JONGO_AGENT_MODEL`; tools: `find_order`, `billing`, `transfer_to_billing`; " \
           "max_steps 4, budget 5000 tokens" in text
    assert "- **billing** — model `claude-haiku-5-5`; tools: none; max_steps 8 — Refunds." in text
    assert "- **panel** (swarm) — shape `vote`; concurrency 2, budget 9000 tokens" in text
    report = check(app)
    assert report["ok"] and report["counts"]["agents"] == 2 and report["counts"]["swarms"] == 2
    plain = Jongo("plain_app", root=HERE, secret_key="k" * 40)
    assert "## Agents" not in context(plain) and describe(plain)["agents"] == []
    assert not [c for c in doctor(plain)["checks"] if c["id"] == "agents"]


def test_doctor_says_when_agents_are_ready(app, monkeypatch):
    app.agent("a", instructions="x", model=FakeModel([]))
    (report,) = [c for c in doctor(app)["checks"] if c["id"] == "agents"]
    assert report["status"] == "ok" and report["message"].startswith("1 agent, 0 swarms")
    app.agent("b", instructions="x")
    (report,) = [c for c in doctor(app)["checks"] if c["id"] == "agents"]
    assert report["status"] == "warn" and report["code"] == "J431" and report["message"].startswith("b: ")


def test_an_agent_is_an_mcp_tool(app):
    ann = auth.User.create_user("ann", "ann-password-1")
    model = FakeModel(lambda call: "You are ann." if any(m["role"] == "tool" for m in call["messages"])
                      else FakeModel.tool("whoami"))
    helper = app.agent("helper", instructions="x", description="Answers questions about the account.",
                       tools=[app.t.whoami], model=model)
    mcp = McpServer(app, tools=[app.t.find_order, helper], act_as=ann)
    listed = {t["name"]: t for t in mcp.tools()}
    assert listed["helper"]["description"] == "Answers questions about the account."
    assert listed["helper"]["inputSchema"]["required"] == ["input"]
    assert listed["helper"]["annotations"]["openWorldHint"] is True and "find_order" in listed
    result = mcp.call("helper", {"input": "who am I?"})
    assert result["isError"] is False
    assert result["structuredContent"]["output"] == "You are ann." and result["structuredContent"]["agent"] == "helper"
    assert tool_messages(model)[0]["content"] == "ann", "the agent acts as the user MCP calls act as"
    wrong = mcp.call("helper", {"question": "who am I?"})
    assert wrong["isError"] and wrong["structuredContent"]["error"]["code"] == "J436"
    failing = app.agent("failing", instructions="x", model=FakeModel([]))
    failed = McpServer(app, tools=[failing]).call("failing", {"input": "go"})
    assert failed["isError"] and failed["structuredContent"]["error"]["code"] == "J433"
    assert failed["content"][0]["text"].startswith("[J433] FakeModel has no reply left")
    sections = mcp.call("jongo_describe", {"section": "agents"})["structuredContent"]
    assert [a["name"] for a in sections["agents"]] == ["helper", "failing"]
    assert "helper" not in {t["name"] for t in McpServer(app, tools="all").tools()}, \
        'tools="all" is the server functions; an agent is exposed only by name'
    mounted = app.mcp(tools=[helper])
    assert [t["name"] for t in mounted.tools() if not t["name"].startswith("jongo_")] == ["helper"]


def test_the_new_codes_are_in_the_catalogue_with_examples_of_use():
    for code in ("J430", "J431", "J432", "J433", "J434", "J435", "J436"):
        assert CATALOGUE[code]["title"] and CATALOGUE[code]["fix"]


def test_importing_jongo_does_not_import_the_agents_module_or_urllib_request():
    code = ("import sys, jongo; from jongo import Jongo; app = Jongo('x', secret_key='k' * 40); "
            "print('jongo.agents' in sys.modules)")
    env = {**os.environ, "PYTHONPATH": str(HERE.parent)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=HERE, timeout=60)
    assert out.stdout.strip() == "False", out.stdout + out.stderr
