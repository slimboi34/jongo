"""The official MCP SDK client against Jongo's server: stdio and Streamable HTTP, in every mode it has.

Skipped unless the `mcp` package is installed (it pulls in pydantic, starlette, httpx2 and more,
so CI runs this file in a separate job: `pip install pytest mcp -e .`). Nothing under jongo/
imports it.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

mcp = pytest.importorskip("mcp")

from agent_helpers import NOTES_SOURCE  # noqa: E402
from mcp import Client, StdioServerParameters  # noqa: E402

HERE = Path(__file__).parent
ADMIN = "admin-token-" + "i" * 20
READER = "reader-token-" + "r" * 20
MODES = ["legacy", "auto", "2026-07-28"]

INTEROP_SOURCE = NOTES_SOURCE + '''

@app.tool(read_only=True)
def slow(ctx, n: int = 30) -> dict:
    """Count slowly, reporting progress; stops when cancelled and leaves a note saying where."""
    import pathlib
    import time

    for i in range(n):
        if ctx.cancelled:
            pathlib.Path("cancelled.txt").write_text(str(i))
            return {"counted": i}
        ctx.progress(i + 1, n, f"step {i + 1}")
        time.sleep(0.1)
    return {"counted": n}


app.mcp_server.page_size = 2  # every list is longer than a page, so the client must follow cursors
mcp.tokens.append(("NOTES_READ_TOKEN", ("notes:read",), None))

if __name__ == "__main__":  # the stdio server for this test
    import os

    from jongo.mcp import McpServer, serve_stdio
    from jongo.tools import Principal

    scopes = os.environ.get("INTEROP_SCOPES", "*").split(",")
    serve_stdio(McpServer(app, tools=None, page_size=2, dev_tools=False,
                          principal=Principal("local", scopes, user="root", kind="local")))
'''
ALL_TOOLS = ["add_note", "delete_note", "export_notes", "list_notes", "slow"]


def _env(**extra):
    env = {**os.environ, "PYTHONPATH": str(HERE.parent), "JONGO_TRACEBACK": "0", "NOTES_ADMIN_TOKEN": ADMIN,
           "NOTES_READ_TOKEN": READER, **extra}
    for name in ("JONGO_DEV", "JONGO_ENV", "JONGO_MCP_TOKEN", "JONGO_APP"):
        env.pop(name, None)
    return env


@pytest.fixture()
def project(tmp_path):
    (tmp_path / "app.py").write_text(INTEROP_SOURCE, encoding="utf-8")
    setup = "import app\nfrom jongo import db, auth\ndb.migrate()\nauth.User.create_user('root', 'pw', is_admin=True)\n"
    done = subprocess.run([sys.executable, "-c", setup], cwd=tmp_path, env=_env(), capture_output=True, text=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr
    return tmp_path


def _http(url, token=None, statuses=None):
    import httpx2

    from mcp.client.streamable_http import streamable_http_client

    async def record(response):
        if statuses is not None:
            statuses.append(response.status_code)

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    client = httpx2.AsyncClient(headers=headers, timeout=30, event_hooks={"response": [record]})
    return streamable_http_client(url, http_client=client)


async def _all(fetch, key):
    items, cursor, pages = [], None, 0
    while True:
        result = await fetch(cursor=cursor)
        pages += 1
        items += getattr(result, key)
        cursor = result.next_cursor
        if not cursor:
            return items, pages


async def _scenario(target, mode, project):
    seen = []

    async def progress(value, total, message):
        seen.append(value)

    async with Client(target, mode=mode, read_timeout_seconds=20) as client:
        expected_version = "2025-11-25" if mode == "legacy" else "2026-07-28"
        assert client.protocol_version == expected_version, (mode, client.protocol_version)
        tools, pages = await _all(client.list_tools, "tools")
        assert sorted(t.name for t in tools) == ALL_TOOLS and pages == 3, "five tools, two a page"
        delete = next(t for t in tools if t.name == "delete_note")
        assert delete.annotations.destructive_hint is True and delete.annotations.read_only_hint is False
        resources, _ = await _all(client.list_resources, "resources")
        assert [str(r.uri) for r in resources] == ["notes://recent"]
        templates, _ = await _all(client.list_resource_templates, "resource_templates")
        assert [t.uri_template for t in templates] == ["notes://note/{note_id}"]
        prompts, _ = await _all(client.list_prompts, "prompts")
        assert [p.name for p in prompts] == ["summarise_notes"]

        added = await client.call_tool("add_note", {"data": {"title": f"Interop {mode}"}})
        assert not added.is_error and added.structured_content["title"] == f"Interop {mode}"
        listed = await client.call_tool("list_notes", {"status": "all"})
        assert listed.structured_content["result"][-1]["id"] == added.structured_content["id"]
        bad = await client.call_tool("list_notes", {"limit": "lots"})
        assert bad.is_error and bad.structured_content["error"]["code"] == "J403"

        counted = await client.call_tool("slow", {"n": 3}, progress_callback=progress)
        assert counted.structured_content == {"counted": 3} and seen and seen[-1] == 3

        read = await client.read_resource(f"notes://note/{added.structured_content['id']}")
        assert json.loads(read.contents[0].text)["title"] == f"Interop {mode}"
        prompt = await client.get_prompt("summarise_notes", {"topic": "interop"})
        assert "about interop" in prompt.messages[0].content.text

        marker = project / "cancelled.txt"
        marker.unlink(missing_ok=True)
        with pytest.raises(BaseException):
            await client.call_tool("slow", {"n": 300}, progress_callback=progress, read_timeout_seconds=1.0)
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        assert marker.exists(), "the server saw the cancel and the tool stopped"
        assert int(marker.read_text(encoding="utf-8")) < 300


@pytest.mark.parametrize("mode", MODES)
def test_stdio(project, mode):
    target = StdioServerParameters(command=sys.executable, args=["app.py"], cwd=str(project), env=_env())
    asyncio.run(_scenario(target, mode, project))


def _scoped_stdio_names(project, mode):
    async def go():
        target = StdioServerParameters(command=sys.executable, args=["app.py"], cwd=str(project),
                                       env=_env(INTEROP_SCOPES="notes:read"))
        async with Client(target, mode=mode, read_timeout_seconds=20) as client:
            tools, _ = await _all(client.list_tools, "tools")
            return sorted(t.name for t in tools)
    return asyncio.run(go())


@pytest.mark.parametrize("mode", MODES)
def test_stdio_with_fewer_scopes_sees_fewer_tools(project, mode):
    assert _scoped_stdio_names(project, mode) == ["export_notes", "list_notes", "slow"]


@pytest.mark.parametrize("mode", MODES)
def test_streamable_http(project, mode):
    from test_mcp_client import running

    with running(project, _env(), "run") as url:
        asyncio.run(_scenario(_http(url, ADMIN), mode, project))

        async def scoped():
            async with Client(_http(url, READER), mode=mode, read_timeout_seconds=20) as client:
                tools, _ = await _all(client.list_tools, "tools")
                return sorted(t.name for t in tools)

        assert asyncio.run(scoped()) == ["export_notes", "list_notes", "slow"]

        statuses = []

        async def anonymous():
            async with Client(_http(url, statuses=statuses), mode=mode, read_timeout_seconds=20) as client:
                await client.list_tools()

        with pytest.raises(BaseException):
            asyncio.run(anonymous())
        assert statuses and set(statuses) == {401}, statuses
