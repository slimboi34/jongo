"""Agents inside the app: a help-desk assistant whose tools are server functions, and a swarm.

Run it:  jongo dev examples/patterns/17_agents_and_swarms.py --port 8786

It runs offline: with no model configured, every agent below uses a scripted stand-in
(`jongo.testing.FakeModel`), so you can read the whole flow without a key. To put a real
model behind the same code, name one and give its provider's key:

    JONGO_AGENT_MODEL=claude-opus-5-5 ANTHROPIC_API_KEY=... jongo dev examples/patterns/17_agents_and_swarms.py
    JONGO_AGENT_MODEL=openai/gpt-5.6-terra OPENAI_API_KEY=... jongo dev ...
    JONGO_AGENT_MODEL=ollama/llama3.3 jongo dev ...          # a local Ollama, no key

What to notice
--------------
* A tool is a `@server` function. `app.agent(tools=[...])` reads its name, description and
  input schema from the function, exactly as `app.mcp(tools=[...])` does.
* A tool call from the model goes through the door a browser call goes through. Ask the
  assistant to close a ticket: `close_ticket` is `login_required`, nobody is signed in, so
  the model is told `[J208]` and says so. The agent has the authority of the user it runs
  as (`request=request`), and no more.
* `assistant.run(...)` is an ordinary synchronous call inside a `@server` function, so the
  component just does `await ask(question)`. The result is a dict: `output`, `status`,
  `steps`, `usage`.
* Every run is bounded: `max_steps` model calls, a `time_budget`, a per-user `rate_limit`,
  and for the swarm one `token_budget` shared by all workers and the reducer. Guide §29 adds
  scopes, `read_only=`, `approve=` for destructive tools and `cost_budget=`. When a limit is reached you get what was produced
  and a `status` that says which limit.
* The swarm fans one worker out over every open ticket (`map`, four at a time) and hands
  the results to an editor (`reduce`). `on_error="skip"` reports a failed worker instead
  of failing the digest.
* Progress is pushed by hand: `on_step=` receives each step, and this app broadcasts it on
  a channel the page listens to. Nothing about agents is special to the browser.
* What the model writes is text. The page renders it as any string is rendered, escaped.
"""

import os

from jongo import Jongo, broadcast, component, db, live, server, state
from jongo.html import button, code, div, form, h1, h2, input_, li, p, small, ul
from jongo.testing import FakeModel

app = Jongo(__name__, title="Help desk")


class Ticket(db.Model):
    """A customer's problem."""

    subject = db.Text(max_length=120)
    body = db.Text(max_length=2000)
    status = db.Text(max_length=10, default="open", choices=["open", "closed"])


# -- the tools: plain server functions ------------------------------------------------------


@server
def list_tickets(status: str = "open") -> list:
    """List tickets with the given status ("open" or "closed")."""
    return [ticket.to_dict() for ticket in Ticket.filter(status=status)]


@server
def read_ticket(ticket: Ticket) -> dict:
    """Read one ticket. `ticket` is the ticket's id."""
    return ticket.to_dict()


@server(login_required=True)
def close_ticket(ticket: Ticket) -> dict:
    """Close a ticket. `ticket` is the ticket's id."""
    ticket.status = "closed"
    ticket.save()
    return ticket.to_dict()


# -- the models -----------------------------------------------------------------------------
# No model is built into Jongo. With JONGO_AGENT_MODEL set, model=None makes every agent
# use it; without it, each agent gets a scripted stand-in so the example runs anywhere.


def model(script):
    return None if os.environ.get("JONGO_AGENT_MODEL") else FakeModel(script)


def scripted_assistant(call):
    """What a model might do: look at the tickets, try to close one if asked, then answer."""
    results = [m for m in call["messages"] if m["role"] == "tool"]
    if not results:
        return FakeModel.tool("list_tickets", status="open")
    if "close" in call["input"].lower() and len(results) == 1:
        return FakeModel.tool("close_ticket", ticket=1)
    if results[-1]["is_error"]:
        return "I couldn't do that: " + results[-1]["content"].splitlines()[0]
    return f"I looked at the open tickets. The list has {results[0]['content'].count('subject')} of them."


assistant = app.agent(
    "assistant",
    instructions="You help the support team. Use the tools to read tickets before you answer. "
                 "If a tool refuses, tell the user why in one sentence.",
    tools=[list_tickets, read_ticket, close_ticket],
    model=model(scripted_assistant),
    max_steps=6,
    token_budget=20_000,
    time_budget=60,          # seconds for the whole run, model and tool calls included
    rate_limit="30/hour",    # runs per signed-in user (or address)
)

summariser = app.agent(
    "summariser",
    instructions="Summarise the ticket you are given in one short line.",
    model=model(lambda call: "One line: " + call["input"][:60]),
    max_steps=2,
)

editor = app.agent(
    "editor",
    instructions="Turn the ticket summaries you are given into a short digest for the team lead.",
    model=model(lambda call: f"Digest of {call['input'].count('One line:')} tickets, most urgent first."),
    max_steps=2,
)

digest_swarm = app.swarm("digest", token_budget=50_000, time_budget=120, concurrency=4)


# -- calling them from the browser ----------------------------------------------------------


@app.channel("desk-progress")
def desk_progress(request):
    """Who may watch agents work. Everyone, in this example."""
    return True


def announce(step):
    """Push one step to the page. `on_step` hands us every model call, tool call and handoff."""
    what = step.get("tool") or step.get("to") or step.get("model", "")
    broadcast("desk-progress", {"line": f"{step['agent']}: {step['type']} {what}".strip()})


@server(rate_limit="20/minute")
def ask(request, question: str) -> dict:
    """Ask the assistant. It acts as the signed-in user: here, nobody."""
    result = assistant.run(question[:500], request=request, on_step=announce)
    return {"answer": result.output, "status": result.status, "tokens": result.usage["tree_tokens"]}


@server(rate_limit="5/minute")
def digest(request) -> dict:
    """Summarise every open ticket in parallel, then combine the summaries."""
    tickets = [f"{t.subject}: {t.body}" for t in Ticket.filter(status="open")[:50]]
    result = digest_swarm.map(summariser, tickets, reduce=editor, on_error="skip", request=request,
                              on_step=announce)
    return {"digest": result.output, "status": result.status, "workers": len(tickets),
            "failed": len(result.failures), "tokens": result.usage["tree_tokens"]}


@component
def Desk():
    question = state("")
    answer = state("")
    note = state("")
    busy = state(False)
    progress = state([])

    live("desk-progress", lambda update: progress.set([*progress.value, update["line"]][-8:]))

    async def send(event):
        if not question.value.strip() or busy.value:
            return
        busy.set(True)
        progress.set([])
        reply = await ask(question.value)
        answer.set(reply["answer"])
        note.set(f"{reply['status']} · {reply['tokens']} tokens")
        busy.set(False)

    async def run_digest(event):
        busy.set(True)
        progress.set([])
        reply = await digest()
        answer.set(reply["digest"])
        note.set(f"{reply['status']} · {reply['workers']} workers, {reply['failed']} failed · "
                 f"{reply['tokens']} tokens")
        busy.set(False)

    return div(
        form(input_(value=question.value, placeholder='Try "what is open?" or "close ticket 1"',
                    on_input=lambda e: question.set(e.target.value)),
             button("Ask", disabled=busy.value), on_submit=send),
        button("Digest the open tickets (a swarm)", on_click=run_digest, disabled=busy.value),
        p(answer.value) if answer.value else None,
        small(note.value) if note.value else None,
        ul([li(code(line), key=str(i)) for i, line in enumerate(progress.value)]),
    )


@app.page("/")
def home():
    if not Ticket.all().exists():
        Ticket.create(subject="Printer on fire", body="The third-floor printer is smoking again.")
        Ticket.create(subject="Password reset", body="I never get the reset email.")
        Ticket.create(subject="Invoice total", body="March's invoice counts the same order twice.")
    return div(
        h1("Help desk"),
        p("Model: ", code(os.environ.get("JONGO_AGENT_MODEL") or "scripted stand-in (FakeModel)")),
        Desk(),
        h2("Open tickets"),
        ul([li(f"#{t.id} {t.subject}", key=t.id) for t in Ticket.filter(status="open")]),
    )
