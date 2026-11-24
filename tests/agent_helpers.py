"""The notes app of the agent-surfaces guide (§26), built fresh for each test.

No ``from __future__ import annotations`` here on purpose: the app is built inside a function,
so its annotations must be real objects for the output schemas to resolve.
"""
import contextlib
import types
from pathlib import Path
from typing import Literal, TypedDict

from conftest import use_test_database
from jongo import Jongo, auth, db, forms, ratelimit, rpc, server

HERE = Path(__file__).parent


class NoteOut(TypedDict):
    id: int
    title: str
    body: str
    archived: bool


@contextlib.contextmanager
def fresh_registries(monkeypatch=None):
    """Clear the global registries (other test modules fill them) and restore them afterwards."""
    saved_models, saved_functions = dict(db.models_registry), dict(rpc.SERVER_FUNCTIONS)
    db.models_registry.clear()
    rpc.SERVER_FUNCTIONS.clear()
    db.models_registry.update({"User": auth.User, "LoginSession": auth.LoginSession})
    use_test_database()
    ratelimit.limiter.reset()
    auth.limiter.reset()
    if monkeypatch is not None:
        monkeypatch.setattr(auth, "ITERATIONS", 1000)
        for name in ("JONGO_MCP_TOKEN", "JONGO_ENV", "NOTES_AGENT_TOKEN", "NOTES_READ_TOKEN", "JONGO_CLI_USER"):
            monkeypatch.delenv(name, raising=False)
    try:
        yield
    finally:
        ratelimit.limiter.reset()
        auth.limiter.reset()
        db.close_connections()
        db.models_registry.clear()
        db.models_registry.update(saved_models)
        rpc.SERVER_FUNCTIONS.clear()
        rpc.SERVER_FUNCTIONS.update(saved_functions)


def build_notes_app(*, dev=True, name="notes_app", mount=True, calls=None):
    """The notes app: four tools, two resources, one prompt. ``calls`` counts each tool's runs."""
    calls = {} if calls is None else calls
    app = Jongo(name, root=HERE, title="Notes", secret_key="k" * 40, dev=dev)

    class Note(db.Model):
        title = db.Text(max_length=120)
        body = db.Text(default="", blank=True)
        archived = db.Bool(default=False)

    note_in = forms.Schema("NoteIn", title=forms.Text(min_length=1, max_length=120),
                           body=forms.Text(required=False, max_length=10_000))

    def count(tool):
        calls[tool] = calls.get(tool, 0) + 1

    @app.tool(read_only=True, scopes=["notes:read"])
    @server
    def list_notes(status: Literal["active", "archived", "all"] = "active", limit: int = 50) -> list[NoteOut]:
        """List notes, newest first."""
        count("list_notes")
        found = Note.all() if status == "all" else Note.filter(archived=(status == "archived"))
        return [n.to_dict() for n in found][:limit]

    @app.tool(destructive=False, scopes=["notes:write"], examples=[{"data": {"title": "Buy milk"}}])
    @server(login_required=True, rate_limit="30/minute")
    def add_note(request, data: note_in) -> NoteOut:
        """Create a note and return it."""
        count("add_note")
        return Note.create(**data).to_dict()

    @app.tool(destructive=True, idempotent=True, scopes=["notes:delete"], admin_required=True,
              confirm="Delete note {note}? This can't be undone.")
    def delete_note(note: Note) -> bool:
        """Delete a note permanently."""
        count("delete_note")
        note.delete()
        return True

    @app.tool(read_only=True, scopes=["notes:read"])
    def export_notes(ctx, fmt: Literal["json", "markdown"] = "json") -> dict:
        """Export every note. Reports progress and stops when cancelled."""
        count("export_notes")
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

    db.migrate()
    app.t = types.SimpleNamespace(Note=Note, NoteIn=note_in, list_notes=list_notes, add_note=add_note,
                                  delete_note=delete_note, export_notes=export_notes, calls=calls)
    return app


#: The same notes app as a file, for tests that start a server process (``jongo dev``,
#: ``jongo mcp serve``, the generated CLI).
NOTES_SOURCE = '''
from typing import Literal, TypedDict
from jongo import Jongo, db, forms, server
from jongo.html import div, h1, li, ul

app = Jongo(__name__, title="Notes", database="notes.sqlite3")


class Note(db.Model):
    title = db.Text(max_length=120)
    body = db.Text(default="", blank=True)
    archived = db.Bool(default=False)


class NoteOut(TypedDict):
    id: int
    title: str
    body: str
    archived: bool


NoteIn = forms.Schema("NoteIn", title=forms.Text(min_length=1, max_length=120),
                      body=forms.Text(required=False, max_length=10_000))


@app.tool(read_only=True, scopes=["notes:read"])
@server
def list_notes(status: Literal["active", "archived", "all"] = "active", limit: int = 50) -> list[NoteOut]:
    """List notes, newest first."""
    found = Note.all() if status == "all" else Note.filter(archived=(status == "archived"))
    return [n.to_dict() for n in found][:limit]


@app.tool(destructive=False, scopes=["notes:write"], examples=[{"data": {"title": "Buy milk"}}])
@server(login_required=True, rate_limit="30/minute")
def add_note(request, data: NoteIn) -> NoteOut:
    """Create a note and return it."""
    return Note.create(**data).to_dict()


@app.tool(destructive=True, idempotent=True, scopes=["notes:delete"], admin_required=True,
          confirm="Delete note {note}? This can't be undone.")
def delete_note(note: Note) -> bool:
    """Delete a note permanently."""
    note.delete()
    return True


@app.tool(read_only=True, scopes=["notes:read"])
def export_notes(ctx, fmt: Literal["json", "markdown"] = "json", pause: float = 0.0) -> dict:
    """Export every note. Reports progress and stops when cancelled."""
    import time

    notes, out = list(Note.all()), []
    for i, note in enumerate(notes):
        ctx.check_cancelled()
        out.append(note.to_dict())
        ctx.progress(i + 1, len(notes), f"exported {note.title}")
        time.sleep(pause)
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


@app.page("/")
def home():
    return div(h1("Notes"), ul(*[li(n.title) for n in Note.all()]))


mcp = app.mcp(tokens={"NOTES_AGENT_TOKEN": {"scopes": ["notes:read", "notes:write"], "user": "agent"},
                      "NOTES_ADMIN_TOKEN": {"scopes": ["notes:read", "notes:write", "notes:delete"], "user": "root"}},
              rate_limit="120/minute")
cli = app.cli(name="notes", version="1.0.0")
'''
