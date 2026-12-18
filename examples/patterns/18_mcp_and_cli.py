"""Give the app to its users' AI agents: one definition, an MCP server and a command-line tool.

Run it:  jongo dev examples/patterns/18_mcp_and_cli.py --port 8785

Then, from the same machine (no token needed under `jongo dev`):

    claude mcp add --transport http notes http://127.0.0.1:8785/_jongo/mcp

or let the agent start it over stdio, with no server running:

    jongo mcp config --client claude-code examples/patterns/18_mcp_and_cli.py   # prints the command
    jongo mcp serve examples/patterns/18_mcp_and_cli.py

and the same tools as shell commands, the way an agent runs them (JSON on a pipe):

    jongo cli --app examples/patterns/18_mcp_and_cli.py list
    jongo cli --app examples/patterns/18_mcp_and_cli.py list-notes --status all
    jongo cli --app examples/patterns/18_mcp_and_cli.py delete-note --note 1 --dry-run

In a packaged app, `cli = app.cli(name="notes")` plus `[project.scripts] notes = "app:cli"`
makes that `notes list-notes`.

What to notice
--------------
* Nothing is a tool until it is marked. `@app.tool` on top of `@server` gives the browser, MCP
  and the CLI one function; `@app.tool` alone (`delete_note`, `export_notes`) is for agents and
  the command line only, with no browser route.
* Every tool says what it does to data: `read_only=True`, `destructive=False` or
  `destructive=True`. A tool that doesn't say is treated as destructive (`jongo check` reports
  `J426`), so MCP clients warn before calling it and the CLI refuses it without `--yes`.
* Guards are said once, on `@server` (`login_required`, `rate_limit`); a plain tool takes them
  on `@app.tool`. Every surface runs the same checks in the same order: scopes, guards, rate
  limit, arguments, then the call, then the result against its declared output.
* `scopes=` decides which MCP tokens see a tool. `app.mcp(tokens=...)` names the environment
  variables that hold the tokens, never the tokens themselves.
* The return annotations (`list[NoteOut]`, `NoteOut`, `bool`, `ExportOut`) become each tool's
  `outputSchema`, and every result is checked against it before it leaves (`J425`).
* `ctx` gives a long tool progress reports and cancellation.
* The page lists the tools from `app.tools`, the same registry the MCP server and the CLI read.
"""

from typing import Literal, TypedDict

from jongo import Jongo, component, db, forms, server, state
from jongo.html import button, code, div, h1, h2, li, p, pre, span, ul

app = Jongo(__name__, title="Notes")


class Note(db.Model):
    """A note."""

    title = db.Text(max_length=120)
    body = db.Text(default="", blank=True)
    archived = db.Bool(default=False)


class NoteOut(TypedDict):
    id: int
    title: str
    body: str
    archived: bool


class ExportOut(TypedDict):
    format: str
    notes: list[NoteOut]


NoteIn = forms.Schema("NoteIn", title=forms.Text(min_length=1, max_length=120),
                      body=forms.Text(required=False, max_length=10_000))


@app.tool(read_only=True, scopes=["notes:read"])
@server                                       # also callable from the browser
def list_notes(status: Literal["active", "archived", "all"] = "active", limit: int = 50) -> list[NoteOut]:
    """List notes, newest first."""
    found = Note.all() if status == "all" else Note.filter(archived=(status == "archived"))
    return [n.to_dict() for n in found][:limit]


@app.tool(destructive=False, scopes=["notes:write"], examples=[{"data": {"title": "Buy milk"}}])
@server(login_required=True, rate_limit="30/minute")   # guards are said once, on @server
def add_note(request, data: NoteIn) -> NoteOut:
    """Create a note and return it."""
    return Note.create(**data).to_dict()


@app.tool(destructive=True, idempotent=True, scopes=["notes:delete"], admin_required=True,
          confirm="Delete note {note}? This can't be undone.")
def delete_note(note: Note) -> bool:          # no @server: agents and the CLI only, never the browser
    """Delete a note permanently."""
    note.delete()
    return True


@app.tool(read_only=True, scopes=["notes:read"])
def export_notes(ctx, fmt: Literal["json", "markdown"] = "json") -> ExportOut:
    """Export every note. Reports progress and stops when cancelled."""
    notes, out = list(Note.all()), []
    for i, note in enumerate(notes):
        ctx.check_cancelled()
        out.append(note.to_dict())
        ctx.progress(i + 1, len(notes), f"exported {note.title}")
    return {"format": fmt, "notes": out}


@app.resource("notes://recent", mime_type="application/json", scopes=["notes:read"])
def recent_notes() -> list:
    """The ten newest notes."""
    return [n.to_dict() for n in Note.all()][:10]


@app.resource("notes://note/{note_id}", mime_type="application/json", scopes=["notes:read"])
def note_resource(note_id: int) -> dict:
    """One note by id."""
    return Note.get(id=note_id).to_dict()


@app.prompt
def summarise_notes(topic: str, tone: str = "neutral") -> str:
    """Summarise the notes about a topic."""
    return f"Read notes://recent, then summarise what they say about {topic} in a {tone} tone."


# The HTTP endpoint (POST /_jongo/mcp). Each key is the NAME of an environment variable that
# holds a token of 16 characters or more; the scopes say which tools that token sees.
mcp = app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read", "notes:write"], "user": "agent"},
                      "NOTES_ADMIN_TOKEN": {"scopes": ["notes:read", "notes:write", "notes:delete"],
                                            "user": "admin"}},
              rate_limit="120/minute")

# The console-script entry point: [project.scripts] notes = "app:cli"
cli = app.cli(name="notes", version="1.0.0")


@component
def Notes(initial):
    notes = state(initial)

    async def reload(event):
        notes.set(await list_notes("all"))

    return div(
        ul([li(n["title"], key=n["id"]) for n in notes.value]) if notes.value else p("No notes yet."),
        button("Reload (after an agent changed something)", on_click=reload),
    )


@app.page("/")
def home():
    rows = []
    for name, tool in sorted(app.tools.items()):
        effect = "read-only" if tool.read_only else ("destructive: needs --yes" if tool.is_destructive
                                                     else "changes data")
        rows.append(li(code(name), " — ", tool.summary(), " ",
                       span(f"({effect}; scopes {', '.join(tool.scopes) or 'none'})")))
    return div(
        h1("Notes"),
        Notes(initial=[n.to_dict() for n in Note.all()]),
        h2("What an agent sees"),
        p("MCP: POST ", code("/_jongo/mcp"), " · stdio: ", code("jongo mcp serve 18_mcp_and_cli.py")),
        ul(rows),
        h2("The same tools on the command line"),
        pre("jongo cli --app 18_mcp_and_cli.py list-notes --status all\n"
            "jongo cli --app 18_mcp_and_cli.py delete-note --note 1 --dry-run"),
    )
