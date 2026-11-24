"""A standalone tool server: an MCP server and agent CLI for another system, with no web app.

Run it (any token works against the fake API the test starts; a real one goes in the env):

    ACME_API_TOKEN=... jongo cli --app examples/patterns/18_tool_server.py list
    ACME_API_TOKEN=... jongo mcp serve examples/patterns/18_tool_server.py          # stdio
    ACME_API_TOKEN=... jongo cli --app examples/patterns/18_tool_server.py manifest  # what it may reach

Packaged (`jongo new acme-tools --template tool-server` writes the whole package), the same
file is `acme mcp serve`, `acme get-issue --issue-id 7` and `acme mcp install --client
claude-code --write`.

What to notice
--------------
* `ToolServer` instead of `Jongo`: no database, no pages, no secret-key file, strict mode on,
  and serverInfo is the package's own name and version.
* Everything the tools may reach is declared at the top: one secret, one API, one folder.
  `acme.get("/issues/{id}", id=...)` can't reach another host, follow a redirect, or have its
  path changed by the id; `notes.read_text(name)` can't leave the folder or follow a link.
* `open_world=True` tools return text written by other people: their results are marked
  untrusted, and invisible characters are removed from every result.
* The token is read once, never printed: a result, error, log line or audit record that
  contains it shows `[secret:ACME_API_TOKEN]`.
"""
import os
from typing import Literal, TypedDict

from jongo import ToolServer

app = ToolServer("acme", version="1.0.0", instructions="Tools for the Acme issue tracker.")
token = app.secret("ACME_API_TOKEN", required=False)
acme = app.upstream("acme", "https://api.acme.example/v1", bearer=token)
notes = app.files("notes", os.path.join(os.path.dirname(os.path.abspath(__file__)), "notes"), create=True)


class Issue(TypedDict):
    id: int
    title: str
    state: str


class Deleted(TypedDict):
    deleted: int


@app.tool(read_only=True, open_world=True)
def list_issues(state: Literal["open", "closed", "all"] = "open") -> list[Issue]:
    """List issues, newest first."""
    return acme.get("/issues", params={"state": state}).json()


@app.tool(read_only=True, open_world=True)
def get_issue(issue_id: int) -> Issue:
    """One issue by id."""
    return acme.get("/issues/{id}", id=issue_id).json()


@app.tool(destructive=True, idempotent=True, open_world=True, confirm="Delete issue {issue_id}?")
def delete_issue(issue_id: int) -> Deleted:
    """Delete an issue permanently."""
    acme.delete("/issues/{id}", id=issue_id)
    return {"deleted": issue_id}


@app.tool(read_only=True)
def read_note(name: str) -> str:
    """Read a note from the notes folder."""
    return notes.read_text(name)


main = app.main
