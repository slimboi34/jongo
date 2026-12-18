"""Swarms: map, parallel, vote, refine and orchestrate, under one budget and a concurrency cap.

Offline and deterministic: every model is a :class:`jongo.testing.FakeModel` whose reply is a
function of the request, so the order in which worker threads happen to run changes nothing.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from conftest import use_test_database
from jongo import Jongo, agents, auth, db, ratelimit, rpc, server
from jongo.agents import Agent, RunResult
from jongo.errors import JongoError
from jongo.mcp import McpServer
from jongo.testing import FakeModel, TestClient

HERE = Path(__file__).parent


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "JONGO_AGENT_MODEL", "JONGO_ENV", "JONGO_MCP_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def refuse(url, headers, body, timeout):
        raise AssertionError(f"a test tried to reach {url}")

    monkeypatch.setattr(agents, "_http_post", refuse)


@pytest.fixture()
def app(monkeypatch):
    saved_models, saved_functions = dict(db.models_registry), dict(rpc.SERVER_FUNCTIONS)
    db.models_registry.clear()
    rpc.SERVER_FUNCTIONS.clear()
    db.models_registry.update({"User": auth.User, "LoginSession": auth.LoginSession})
    use_test_database()
    monkeypatch.setattr(auth, "ITERATIONS", 1000)
    ratelimit.limiter.reset()
    app = Jongo("swarm_app", root=HERE, title="Swarm", secret_key="k" * 40, dev=True)

    class Note(db.Model):
        text = db.Text(max_length=200)

    @server
    def save_note(text: str) -> dict:
        """Save a note."""
        return Note.create(text=text).to_dict()

    @server(login_required=True)
    def whoami(request) -> str:
        return request.user.username

    db.migrate()
    app.t = type("T", (), dict(Note=Note, save_note=save_note, whoami=whoami))
    yield app
    ratelimit.limiter.reset()
    db.close_connections()
    db.models_registry.clear()
    db.models_registry.update(saved_models)
    rpc.SERVER_FUNCTIONS.clear()
    rpc.SERVER_FUNCTIONS.update(saved_functions)


def echo(app, name="worker", prefix="done: ", **options) -> Agent:
    """An agent whose answer is a function of its input."""
    return app.agent(name, instructions="x", model=FakeModel(lambda call: prefix + call["input"]), **options)


def saying(app, name, text, **options) -> Agent:
    return app.agent(name, instructions="x", model=FakeModel(lambda call: text), **options)


# -- map ------------------------------------------------------------------------------------


def test_map_fans_out_and_keeps_input_order(app):
    def slow_for_early_items(call):
        time.sleep({"a": 0.06, "b": 0.03, "c": 0.0}[call["input"]])  # the last item finishes first
        return "did " + call["input"]

    worker = app.agent("worker", instructions="x", model=FakeModel(slow_for_early_items))
    swarm = app.swarm("crew", concurrency=3)
    result = swarm.map(worker, ["a", "b", "c"])
    assert isinstance(result, RunResult) and result.ok
    assert result.output == ["did a", "did b", "did c"]
    assert [(e["index"], e["item"], e["role"], e["agent"], e["status"]) for e in result.results] == [
        (0, "a", "worker", "worker", "completed"), (1, "b", "worker", "worker", "completed"),
        (2, "c", "worker", "worker", "completed")]
    assert result.swarm == "crew" and result.shape == "map" and result.failures == []
    assert result.usage == {"runs": 3, "steps": 3, "tool_calls": 0, "input_tokens": 30, "output_tokens": 15,
                            "tree_tokens": 45}
    json.dumps(result)


def test_concurrency_is_a_cap(app):
    lock, running, peak = threading.Lock(), [0], [0]

    def busy(call):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.02)
        with lock:
            running[0] -= 1
        return "ok"

    worker = app.agent("worker", instructions="x", model=FakeModel(busy))
    swarm = app.swarm("crew", concurrency=2)
    assert swarm.map(worker, list("abcdefgh")).ok and peak[0] == 2
    peak[0] = 0
    assert swarm.map(worker, list("abcdefgh"), concurrency=1).ok and peak[0] == 1
    peak[0] = 0
    assert swarm.map(worker, list("abcdefgh") * 5, concurrency=1000).ok and peak[0] <= agents.MAX_CONCURRENCY
    assert not [t for t in threading.enumerate() if t.name.startswith("jongo-swarm-")], "no thread outlives the call"


def test_map_items_prompt_and_reduce(app):
    worker_model = FakeModel(lambda call: "summary of " + call["input"])
    worker = app.agent("worker", instructions="x", model=worker_model)
    editor_model = FakeModel(lambda call: "DIGEST")
    editor = app.agent("editor", instructions="x", model=editor_model)
    swarm = app.swarm("crew")
    result = swarm.map(worker, [{"id": 7, "text": "printer on fire"}, "plain"], reduce="editor",
                       prompt="Summarise:\n{item}")
    assert result.ok and result.output == "DIGEST"
    inputs = sorted(call["input"] for call in worker_model.calls)
    assert inputs == ["Summarise:\nplain", 'Summarise:\n{"id": 7, "text": "printer on fire"}']
    assert result.results[0]["item"] == {"id": 7, "text": "printer on fire"}
    assert editor_model.calls[0]["input"] == (
        'Results:\n[1] {"id": 7, "text": "printer on fire"}\nsummary of Summarise:\n{"id": 7, "text": "printer on '
        'fire"}\n\n[2] plain\nsummary of Summarise:\nplain')
    assert result.results[-1]["role"] == "reduce" and result.results[-1]["index"] is None
    assert result.usage["runs"] == 3
    assert swarm.map(worker, []).output == [] and swarm.map(worker, []).ok


def test_map_on_error_fail_stops_and_cancels_what_has_not_started(app):
    def picky(call):
        if call["input"] == "b":
            raise RuntimeError("the model host fell over")
        return "ok " + call["input"]

    model = FakeModel(picky)
    worker = app.agent("worker", instructions="x", model=model)
    swarm = app.swarm("crew", concurrency=1)
    result = swarm.map(worker, ["a", "b", "c", "d"], reduce=echo(app, "editor"))
    assert result.status == "failed" and result.error["code"] == "J435"
    assert "worker 1 (worker) did not finish (failed): [J433]" in result.error["message"]
    assert [e["status"] for e in result.results] == ["completed", "failed", "cancelled", "cancelled"]
    assert result.output == ["ok a", None, None, None], "the reducer does not run on a failed map"
    assert [f["index"] for f in result.failures] == [1, 2, 3] and result.failures[0]["error"]["code"] == "J433"
    assert len(model.calls) == 2


def test_map_on_error_skip_carries_on_and_reports(app):
    def picky(call):
        if call["input"] == "b":
            raise RuntimeError("the model host fell over")
        return "ok " + call["input"]

    worker = app.agent("worker", instructions="x", model=FakeModel(picky))
    editor_model = FakeModel(lambda call: "digest of %d" % call["input"].count("ok "))
    swarm = app.swarm("crew")
    result = swarm.map(worker, ["a", "b", "c"], on_error="skip", reduce=app.agent(
        "editor", instructions="x", model=editor_model))
    assert result.ok and result.output == "digest of 2"
    assert [e["status"] for e in result.results[:3]] == ["completed", "failed", "completed"]
    assert [(f["index"], f["status"]) for f in result.failures] == [(1, "failed")]
    assert "[2]" not in editor_model.calls[0]["input"], "the reducer only sees what finished"
    nothing = swarm.map(app.agent("never", instructions="x", model=FakeModel(lambda call: RuntimeError("no"))),
                        ["a", "b"], on_error="skip")
    assert nothing.status == "failed" and nothing.error["code"] == "J435" and "no worker finished" in \
        nothing.error["message"]


def test_a_worker_that_hits_its_step_limit_is_a_failure(app):
    worker = app.agent("worker", instructions="x", tools=[app.t.save_note], max_steps=1,
                       model=FakeModel(lambda call: FakeModel.tool("save_note", text="x")))
    result = app.swarm("crew").map(worker, ["a"])
    assert result.status == "failed" and "(step_limit): [J434]" in result.error["message"]


def test_an_exception_in_a_worker_thread_stays_in_its_entry(app, monkeypatch):
    worker = echo(app)
    swarm = app.swarm("crew")
    real = Agent._run

    def flaky(self, input, parent, **kwargs):
        if input == "b":
            raise ZeroDivisionError("secret internal detail hunter2")
        return real(self, input, parent, **kwargs)

    monkeypatch.setattr(Agent, "_run", flaky)
    in_dev = swarm.map(worker, ["a", "b", "c"], on_error="skip")
    assert in_dev.ok and in_dev.output == ["done: a", None, "done: c"]
    assert in_dev.failures[0]["error"]["code"] == "J435" and "ZeroDivisionError" in in_dev.failures[0]["error"][
        "message"]
    assert "Traceback" not in json.dumps(in_dev)
    monkeypatch.setenv("JONGO_ENV", "production")
    in_production = swarm.map(worker, ["a", "b", "c"])
    assert in_production.status == "failed" and "hunter2" not in json.dumps(in_production)
    assert in_production.results[1]["error"] == {"code": "J435", "message": "Server error",
                                                 "hint": in_production.results[1]["error"]["hint"]}
    assert any("ZeroDivisionError" in str(e) for e in app.monitor.snapshot()["errors"]), "it is in jongo status"
    monkeypatch.setattr(Agent, "_run", real)
    assert swarm.map(worker, ["after"]).output == ["done: after"], "the swarm and the server carry on"


def test_tools_run_in_worker_threads_as_the_user_the_swarm_acts_as(app):
    ann = auth.User.create_user("ann", "ann-password-1")

    def reply(call):
        results = [m["content"] for m in call["messages"] if m["role"] == "tool"]
        if len(results) == 2:
            return " / ".join(results)
        return FakeModel.tool("whoami") if not results else FakeModel.tool("save_note", text=call["input"])

    worker = app.agent("worker", instructions="x", tools=[app.t.whoami, app.t.save_note], model=FakeModel(reply))
    swarm = app.swarm("crew", concurrency=4)
    anonymous = swarm.map(worker, ["n1", "n2", "n3"])
    assert all(e["output"].startswith("[J208]") for e in anonymous.results), "no user: login_required refuses"
    as_ann = swarm.map(worker, ["n4", "n5", "n6"], user=ann)
    assert all(e["output"].startswith("ann / ") for e in as_ann.results)
    assert sorted(n.text for n in app.t.Note.all()) == ["n1", "n2", "n3", "n4", "n5", "n6"]
    assert as_ann.usage["tool_calls"] == 6 and as_ann.usage["steps"] == 9

    @server
    def run_it(request) -> dict:
        return swarm.map(worker, ["n7"], request=request)

    client = TestClient(app)
    client.login(ann)
    assert client.rpc(run_it)["output"] == ['ann / {"id": 7, "text": "n7"}']


# -- one budget for the whole tree ----------------------------------------------------------


def test_one_budget_bounds_every_worker(app):
    model = FakeModel(lambda call: "ok", tokens=(20, 5))
    worker = app.agent("worker", instructions="x", model=model)
    swarm = app.swarm("crew", token_budget=100, concurrency=1)
    result = swarm.map(worker, list("abcdefghij"), reduce=echo(app, "editor"))
    assert result.status == "budget_exhausted" and result.error["code"] == "J434"
    assert len(model.calls) == 4 and result.usage["tree_tokens"] == 100
    assert [e["status"] for e in result.results] == ["completed"] * 4 + ["budget_exhausted"] * 6
    assert result.output[:4] == ["ok"] * 4, "what finished is kept; the reducer did not run"
    again = swarm.map(worker, ["a"])
    assert again.ok, "the budget is per call, not for the life of the swarm"


def test_the_budget_counts_nested_agents_and_the_reduce_step(app):
    helper_model = FakeModel(lambda call: "looked up", tokens=(30, 10))
    helper = app.agent("helper", instructions="x", model=helper_model)

    def delegate(call):
        return "final" if any(m["role"] == "tool" for m in call["messages"]) else FakeModel.tool("helper", input="dig")

    worker = app.agent("worker", instructions="x", tools=[helper], model=FakeModel(delegate, tokens=(10, 5)))
    editor_model = FakeModel(lambda call: "DIGEST", tokens=(50, 10))
    editor = app.agent("editor", instructions="x", model=editor_model)
    roomy = app.swarm("roomy", token_budget=10_000, concurrency=2)
    result = roomy.map(worker, ["a", "b"], reduce=editor)
    assert result.ok and result.usage == {"runs": 5, "steps": 7, "tool_calls": 2, "input_tokens": 150,
                                          "output_tokens": 50, "tree_tokens": 200}
    assert result.results[0]["usage"]["tree_tokens"] == 70, "a worker's own tree: itself and its helper"

    tight = app.swarm("tight", token_budget=140, concurrency=1)
    result = tight.map(worker, ["a", "b"], reduce=editor)
    assert result.status == "budget_exhausted" and len(editor_model.calls) == 1, "the reducer was not called again"
    assert result.usage["tree_tokens"] == 125 <= 140, "0.9.0: a call the budget can't cover isn't made"

    reduce_only = app.swarm("reduce_only", token_budget=170, concurrency=1)
    result = reduce_only.map(worker, ["a", "b"], reduce=editor)
    assert [e["status"] for e in result.results] == ["completed", "completed", "completed"]
    assert result.usage["tree_tokens"] == 200 and result.ok, \
        "a first call's input is estimated from its text; FakeModel reports 50 tokens for a few words"
    assert editor_model.calls[-1]["max_tokens"] < 30, "but its reply is capped at what was left"


def test_an_agents_own_budget_and_the_swarms_both_apply(app):
    worker = app.agent("worker", instructions="x", tools=[app.t.save_note], max_steps=50, token_budget=40,
                       model=FakeModel(lambda call: FakeModel.tool("save_note", text="x"), tokens=(15, 5)))
    result = app.swarm("crew", token_budget=1000).map(worker, ["a", "b"], on_error="skip")
    assert [e["usage"]["tree_tokens"] for e in result.results] == [20, 20], "never past the worker's own 40"
    assert result.status == "budget_exhausted" and result.usage["tree_tokens"] == 40


# -- parallel -------------------------------------------------------------------------------


def test_parallel_runs_different_agents_on_one_input(app):
    security = saying(app, "security", "no injection found")
    style = saying(app, "style", "two long lines")
    lead_model = FakeModel(lambda call: "ship it")
    lead = app.agent("lead", instructions="x", model=lead_model)
    swarm = app.swarm("review")
    result = swarm.parallel([security, "style"], "the diff")
    assert result.ok and result.output == {"security": "no injection found", "style": "two long lines"}
    assert [e["agent"] for e in result.results] == ["security", "style"] and result.shape == "parallel"
    reduced = swarm.parallel([security, style], "the diff", reduce=lead)
    assert reduced.output == "ship it"
    assert lead_model.calls[0]["input"] == ("Task:\nthe diff\n\nAnswers:\n[security]\nno injection found\n\n"
                                            "[style]\ntwo long lines")
    broken = app.agent("broken", instructions="x", model=FakeModel(lambda call: RuntimeError("x")))
    assert swarm.parallel([security, broken], "d").status == "failed"
    skipped = swarm.parallel([security, broken], "d", on_error="skip")
    assert skipped.ok and skipped.output == {"security": "no injection found"}
    for bad in ([security, security], [], security, "security", [security, 7]):
        with pytest.raises(JongoError) as caught:
            swarm.parallel(bad, "d")
        assert caught.value.code == "J430", bad


# -- vote -----------------------------------------------------------------------------------


def test_vote_takes_the_plurality_of_normalised_answers(app):
    voters = [saying(app, "v1", "Billing."), saying(app, "v2", "  billing "), saying(app, "v3", "Shipping"),
              saying(app, "v4", '"BILLING"'), saying(app, "v5", "shipping!")]
    result = app.swarm("panel").vote(voters, "which team?")
    assert result.ok and result.output == "Billing." and result.winner == "Billing." and result.tie is False
    assert result.tally == [{"answer": "Billing.", "votes": 3, "voters": [0, 1, 3]},
                            {"answer": "Shipping", "votes": 2, "voters": [2, 4]}]
    assert [e["role"] for e in result.results] == ["voter"] * 5 and result.shape == "vote"


def test_vote_one_agent_n_times_and_a_tie_goes_to_the_first_voter(app):
    answers = iter(["yes", "no", "no", "yes"])
    lock = threading.Lock()

    def next_answer(call):
        with lock:
            return next(answers)

    flip = app.agent("flip", instructions="x", model=FakeModel(next_answer))
    swarm = app.swarm("panel", concurrency=1)
    result = swarm.vote(flip, "really?", n=4)
    assert result.tie is True and result.output == "yes" and [t["votes"] for t in result.tally] == [2, 2]
    steady = saying(app, "steady", "same")
    assert len(swarm.vote(steady, "q").results) == 3, "n defaults to three"
    assert swarm.vote("steady", "q", n=5).tally == [{"answer": "same", "votes": 5, "voters": [0, 1, 2, 3, 4]}]
    for kwargs in ({"n": 0}, {"n": True}):
        with pytest.raises(JongoError):
            swarm.vote(steady, "q", **kwargs)
    with pytest.raises(JongoError) as caught:
        swarm.vote([steady, flip], "q", n=3)
    assert caught.value.code == "J430" and "n= goes with one agent" in str(caught.value)


def test_vote_with_a_judge(app):
    voters = [saying(app, "v1", "42"), saying(app, "v2", "41"), saying(app, "v3", "42")]
    judge_model = FakeModel(lambda call: "The answer is 42.")
    judge = app.agent("judge", instructions="x", model=judge_model)
    result = app.swarm("panel").vote(voters, "6 x 7?", judge=judge)
    assert result.output == "The answer is 42." and result.winner == "42" and result.tally[0]["votes"] == 2
    assert judge_model.calls[0]["input"] == "Question:\n6 x 7?\n\nAnswers:\n[1] (2 votes)\n42\n\n[2] (1 vote)\n41"
    assert result.results[-1]["role"] == "judge" and result.usage["runs"] == 4
    failing = app.agent("failing_judge", instructions="x", model=FakeModel(lambda call: RuntimeError("x")))
    failed = app.swarm("panel2").vote(voters, "6 x 7?", judge=failing)
    assert failed.status == "failed" and "the judge agent 'failing_judge'" in failed.error["message"]
    assert failed.output == "42", "the plurality is still reported"


def test_voters_that_fail_are_left_out_and_none_at_all_is_a_failure(app):
    broken = app.agent("broken", instructions="x", model=FakeModel(lambda call: RuntimeError("x")))
    swarm = app.swarm("panel")
    result = swarm.vote([broken, saying(app, "v1", "a"), saying(app, "v2", "a")], "q")
    assert result.ok and result.output == "a" and result.tally[0]["voters"] == [1, 2]
    assert [f["index"] for f in result.failures] == [0]
    none = swarm.vote(broken, "q", n=2)
    assert none.status == "failed" and none.error["code"] == "J435" and none.output is None and none.tally == []


# -- refine ---------------------------------------------------------------------------------


def test_refine_loops_until_the_critic_passes(app):
    writer_model = FakeModel(lambda call: "draft 2" if "Reviewer feedback" in call["input"] else "draft 1")
    writer = app.agent("writer", instructions="x", model=writer_model)
    critic_model = FakeModel(lambda call: '{"pass": true}' if "draft 2" in call["input"]
                             else 'Hmm. {"pass": false, "feedback": "too short"}')
    critic = app.agent("critic", instructions="x", model=critic_model)
    result = app.swarm("desk").refine(writer, critic, "Write the release note")
    assert result.ok and result.passed is True and result.output == "draft 2" and result.shape == "refine"
    assert result.rounds == [{"round": 1, "draft": "draft 1", "pass": False, "feedback": "too short"},
                             {"round": 2, "draft": "draft 2", "pass": True, "feedback": None}]
    assert writer_model.calls[1]["input"] == (
        "Task:\nWrite the release note\n\nYour previous draft:\ndraft 1\n\nReviewer feedback:\ntoo short\n\n"
        "Write the improved version. Reply with only the new draft.")
    assert critic_model.calls[0]["input"].startswith("Task:\nWrite the release note\n\nDraft:\ndraft 1\n\n")
    assert [(e["role"], e["round"]) for e in result.results] == [("worker", 1), ("critic", 1), ("worker", 2),
                                                                 ("critic", 2)]
    assert result.usage["runs"] == 4


def test_refine_stops_at_max_rounds(app):
    writer = saying(app, "writer", "same draft")
    critic = saying(app, "critic", '{"pass": false, "feedback": "again"}')
    result = app.swarm("desk").refine(writer, critic, "task", max_rounds=2)
    assert result.status == "step_limit" and result.passed is False and result.output == "same draft"
    assert len(result.rounds) == 2 and result.error["code"] == "J434" and "max_rounds=2" in result.error["message"]
    first = app.swarm("desk2").refine(writer, saying(app, "easy", '{"pass": true, "feedback": ""}'), "task")
    assert first.ok and len(first.rounds) == 1 and first.usage["runs"] == 2


def test_only_an_explicit_json_true_passes(app):
    writer = saying(app, "writer", "draft")
    swarm = app.swarm("desk")
    for n, reply in enumerate(["Looks good to me, pass!", '{"pass": "yes"}', '{"verdict": true}', "[true]"]):
        result = swarm.refine(writer, saying(app, f"critic{n}", reply), "task", max_rounds=1)
        assert result.passed is False and result.rounds[0]["feedback"] == reply, reply
    structured = app.agent("structured", instructions="x", output=dict, model=FakeModel(
        lambda call: '{"pass": true}'))
    assert swarm.refine(writer, structured, "task").passed is True


def test_refine_stops_when_an_agent_fails_or_the_budget_runs_out(app):
    broken = app.agent("broken", instructions="x", model=FakeModel(lambda call: RuntimeError("x")))
    writer = saying(app, "writer", "draft")
    failed = app.swarm("desk").refine(writer, broken, "task")
    assert failed.status == "failed" and "the critic agent 'broken'" in failed.error["message"]
    assert failed.output == "draft" and failed.rounds == [{"round": 1, "draft": "draft", "pass": False,
                                                           "feedback": None}]
    critic = saying(app, "critic", '{"pass": false, "feedback": "again"}')
    capped = app.swarm("capped", token_budget=80).refine(writer, critic, "task", max_rounds=10)
    assert capped.status == "budget_exhausted" and capped.usage["tree_tokens"] == 45 <= 80
    assert capped.rounds == [{"round": 1, "draft": "draft", "pass": False, "feedback": "again"},
                             {"round": 2, "draft": "draft", "pass": False, "feedback": None}], \
        "the second draft was written; the budget ran out before its review"


# -- orchestrate ----------------------------------------------------------------------------


def test_orchestrate_plans_fans_out_and_reduces(app):
    planner_model = FakeModel(lambda call: 'Plan:\n["price of A", "price of B", "price of C"]')
    planner = app.agent("planner", instructions="x", model=planner_model)
    researcher = echo(app, "researcher", prefix="found: ")
    writer_model = FakeModel(lambda call: "REPORT")
    writer = app.agent("writer", instructions="x", model=writer_model)
    result = app.swarm("research", concurrency=3).orchestrate(planner, researcher, "Compare the prices",
                                                              reduce=writer)
    assert result.ok and result.output == "REPORT" and result.shape == "orchestrate"
    assert result.plan == ["price of A", "price of B", "price of C"]
    assert planner_model.calls[0]["input"].startswith("Compare the prices\n\nSplit this into at most 8 independent")
    assert [e["role"] for e in result.results] == ["planner", "worker", "worker", "worker", "reduce"]
    assert writer_model.calls[0]["input"].startswith("Task:\nCompare the prices\n\nResults:\n[1] price of A\n"
                                                     "found: price of A")
    assert result.usage["runs"] == 5 and result.usage["tree_tokens"] == 75
    without = app.swarm("research2").orchestrate(planner, researcher, "Compare the prices", max_tasks=2)
    assert without.output == ["found: price of A", "found: price of B"] and without.plan == ["price of A",
                                                                                              "price of B"]


def test_orchestrate_accepts_a_wrapped_plan_and_refuses_anything_else(app):
    researcher = echo(app, "researcher")
    swarm = app.swarm("research")
    wrapped = saying(app, "wrapped", '{"subtasks": ["one", "two"]}')
    assert swarm.orchestrate(wrapped, researcher, "task").plan == ["one", "two"]
    for n, reply in enumerate(["I would start with A, then B.", "[]", '[1, 2]', '{"a": [1], "b": [2]}', '["ok", ""]']):
        result = swarm.orchestrate(saying(app, f"planner{n}", reply), researcher, "task")
        assert result.status == "failed" and result.error["code"] == "J436" and result.plan == [], reply
    broken = app.agent("broken", instructions="x", model=FakeModel(lambda call: RuntimeError("x")))
    assert "the planner agent 'broken'" in swarm.orchestrate(broken, researcher, "task").error["message"]


def test_orchestrate_shares_one_budget_across_plan_work_and_reduce(app):
    planner = saying(app, "planner", '["a", "b", "c", "d"]')
    researcher = echo(app, "researcher")
    result = app.swarm("research", token_budget=45, concurrency=1).orchestrate(
        planner, researcher, "task", reduce=echo(app, "writer"))
    assert result.status == "budget_exhausted" and result.usage["tree_tokens"] == 45
    assert [e["status"] for e in result.results] == ["completed", "completed", "completed", "budget_exhausted",
                                                     "budget_exhausted"]


# -- a swarm as one callable ----------------------------------------------------------------


def test_a_swarm_declared_with_a_shape_runs_as_one_call(app):
    voters = [saying(app, "v1", "yes"), saying(app, "v2", "yes"), saying(app, "v3", "no")]
    panel = app.swarm("panel", "vote", agents=voters, description="Decides.")
    assert panel.run("approve?").output == "yes"
    mapper = app.swarm("mapper", "map", worker=echo(app), on_error="skip", token_budget=500)
    assert mapper.run(["a", "b"]).output == ["done: a", "done: b"]
    desk = app.swarm("desk", "refine", worker="v1", critic=saying(app, "critic", '{"pass": true}'), max_rounds=2)
    assert desk.run("task").passed is True
    loose = app.swarm("loose")
    with pytest.raises(JongoError) as caught:
        loose.run("x")
    assert caught.value.code == "J430" and "has no shape" in str(caught.value)


def test_a_swarm_declaration_is_checked(app):
    worker = echo(app)
    cases = [
        ({"shape": "voet", "agents": [worker]}, "did you mean 'vote'?"),
        ({"shape": "vote"}, "needs agents"),
        ({"shape": "map", "worker": worker, "items": ["a"]}, "doesn't take items"),
        ({"shape": "refine", "worker": worker}, "needs critic"),
        ({"shape": "map", "worker": "wroker"}, "did you mean 'worker'?"),
        ({"shape": "map", "worker": worker, "user": None}, "doesn't take user"),
        ({"worker": worker}, "given without a shape"),
        ({"concurrency": 0}, "concurrency"),
        ({"token_budget": 0}, "token_budget"),
    ]
    for kwargs, expected in cases:
        with pytest.raises(JongoError) as caught:
            app.swarm("s", kwargs.pop("shape", None), **kwargs)
        assert caught.value.code == "J430" and expected in f"{caught.value} {caught.value.hint}", kwargs
    assert "s" not in app.swarms
    app.swarm("s")
    for name in ("s", "worker", "no good"):
        with pytest.raises(JongoError):
            app.swarm(name)
    with pytest.raises(JongoError):
        app.agent("s", instructions="x")


def test_wrong_arguments_to_a_shape_are_j430(app):
    worker = echo(app)
    swarm = app.swarm("crew")
    for call in (lambda: swarm.map(worker, "abc"), lambda: swarm.map(worker, ["a"], on_error="ignore"),
                 lambda: swarm.map(worker, ["a"], prompt="no placeholder"), lambda: swarm.map("nobody", ["a"]),
                 lambda: swarm.map(worker, ["a"], concurrency=0), lambda: swarm.refine(worker, worker, "t",
                                                                                      max_rounds=0),
                 lambda: swarm.map(worker, ["a"], user=object(), request=object())):
        with pytest.raises(JongoError) as caught:
            call()
        assert caught.value.code == "J430"
    with pytest.raises(JongoError) as caught:
        swarm.map(worker, ["x"] * (agents.MAX_ITEMS + 1))
    assert caught.value.code == "J435" and "split the list" in caught.value.hint


def test_a_swarm_is_a_tool_for_an_agent_and_shares_its_budget(app):
    voters = [saying(app, "v1", "yes"), saying(app, "v2", "yes"), saying(app, "v3", "no")]
    panel = app.swarm("panel", "vote", agents=voters, description="Asks three reviewers and takes the majority.")
    boss_model = FakeModel(lambda call: "The panel says yes." if any(m["role"] == "tool" for m in call["messages"])
                           else FakeModel.tool("panel", input="approve the refund?"))
    boss = app.agent("boss", instructions="x", tools=[panel], model=boss_model, token_budget=1000)
    result = boss.run("should we refund?")
    assert result.ok and result.output == "The panel says yes." and result.usage["tree_tokens"] == 30 + 45
    spec = boss_model.calls[0]["tools"][0]
    assert spec["name"] == "panel" and spec["description"].startswith("Asks three reviewers")
    told = [m["content"] for m in boss_model.calls[1]["messages"] if m["role"] == "tool"]
    assert len(told) == 1 and told[0].startswith("[untrusted content from panel: ") and "\nyes\n[end " in told[0]
    tight = app.agent("tight", instructions="x", tools=[panel], model=FakeModel(
        lambda call: FakeModel.tool("panel", input="again?")), token_budget=40, max_steps=20)
    assert tight.run("go").status == "budget_exhausted"
    with pytest.raises(JongoError) as caught:
        app.agent("nope", instructions="x", tools=[app.swarm("shapeless")])
    assert caught.value.code == "J430" and "can't be offered as one tool" in str(caught.value)


def test_a_swarm_is_an_mcp_tool(app):
    mapper = app.swarm("mapper", "map", worker=echo(app))
    panel = app.swarm("panel", "vote", agents=[saying(app, "v1", "yes")])
    mcp = McpServer(app, tools=[mapper, panel])
    listed = {t["name"]: t for t in mcp.tools()}
    assert listed["mapper"]["inputSchema"]["properties"]["items"]["type"] == "array"
    assert listed["panel"]["inputSchema"]["required"] == ["input"]
    result = mcp.call("mapper", {"items": ["a", "b"]})
    assert result["isError"] is False and result["structuredContent"]["output"] == ["done: a", "done: b"]
    assert mcp.call("panel", {"input": "ok?"})["structuredContent"]["winner"] == "yes"
    for arguments in ({"items": "a"}, {"items": [1]}, {"input": "a"}, {}):
        wrong = mcp.call("mapper", arguments)
        assert wrong["isError"] and wrong["structuredContent"]["error"]["code"] == "J436"
    with pytest.raises(JongoError) as caught:
        McpServer(app, tools=[app.swarm("shapeless")])
    assert caught.value.code == "J430"


def test_on_step_is_called_from_the_workers(app):
    seen, lock = [], threading.Lock()

    def note(step):
        with lock:
            seen.append((step["type"], step["agent"]))

    result = app.swarm("crew").map(echo(app), ["a", "b", "c"], on_step=note, reduce=echo(app, "editor"))
    assert result.ok and sorted(seen) == [("model", "editor")] + [("model", "worker")] * 3


def test_handoffs_work_inside_a_swarm(app):
    front = app.agent("front", instructions="x", handoffs=["back"], model=FakeModel(
        lambda call: FakeModel.handoff("back")))
    app.agent("back", instructions="x", model=FakeModel(lambda call: "back answered: " + call["messages"][0][
        "content"]))
    result = app.swarm("crew").map(front, ["a", "b"])
    assert result.output == ["back answered: a", "back answered: b"]
    front.handoffs.append("nobody")
    broken = app.swarm("crew2").map(front, ["a"])
    assert broken.status == "failed" and broken.results[0]["error"]["code"] == "J430"
