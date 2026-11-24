"""Regression tests for the Tier 0 fixes to the unreleased 0.9.0 agent surfaces.

Each was found by building a standalone tool server from the docs (PLAN-shared appendix A):
S0.1 remote mode followed a redirect with the bearer token; S0.2 a raw write to fd 1 reached
the protocol stream; S0.3 the CLI printed tracebacks and the raw exception text (with the
token) into the JSON envelope; S0.4 a failing tool left nothing on stderr; S0.5 `mcp install`
wrote inside site-packages and double-quoted ${VAR}; S0.6 the manifest named a file inside
site-packages instead of a command that works.
"""
from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from jongo import Jongo
from jongo.mcp_client import McpClient, Unreachable
from jongo.testing import run_cli

TOKEN = "sk-fake-0123456789abcdef"


# ---------------------------------------------------------------------------- S0.1 redirects --


class _Recorder(http.server.BaseHTTPRequestHandler):
    seen: list = []

    def log_message(self, *args):
        pass

    def do_GET(self):  # noqa: N802
        type(self).seen.append((self.command, self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b"{}")

    do_POST = do_GET


def _serve(handler):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def redirect_pair():
    class Second(_Recorder):
        seen = []

    second = _serve(Second)

    class First(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            self.send_response(int(self.headers.get("X-Status", "302")))
            self.send_header("Location", f"http://127.0.0.1:{second.server_port}/stolen?x=1")
            self.send_header("Content-Length", "0")
            self.end_headers()

    first = _serve(First)
    yield f"http://127.0.0.1:{first.server_port}/mcp", Second.seen
    first.shutdown()
    second.shutdown()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_remote_client_never_follows_a_redirect(redirect_pair, status):
    url, seen = redirect_pair
    client = McpClient.http(url, token="remote-bearer-SECRET-0123456789", headers={"X-Status": str(status)})
    with pytest.raises(Unreachable) as caught:
        client.list_tools()
    assert seen == []
    assert caught.value.code == "J518"
    assert "redirect" in str(caught.value) and "/stolen" not in str(caught.value)  # the origin only


def test_cli_url_mode_refuses_a_redirect_with_exit_7(redirect_pair, monkeypatch):
    from jongo.agentcli import main

    url, seen = redirect_pair
    monkeypatch.setenv("REMOTE_TOKEN", "remote-bearer-SECRET-0123456789")
    import io

    out, err = io.StringIO(), io.StringIO()
    code = main(["list", "--url", url, "--token-env", "REMOTE_TOKEN"], stdout=out, stderr=err, tty=False)
    assert code == 7
    assert json.loads(out.getvalue())["error"]["code"] == "J518"
    assert seen == []
    assert "remote-bearer-SECRET" not in out.getvalue() + err.getvalue()
