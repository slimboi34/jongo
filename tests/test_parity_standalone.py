"""The standalone CLI transcript shared with WebCortex (PLAN-shared 8.5).

One script of CLI calls runs against the `jongo new --template tool-server` server with its API
faked; each envelope is normalised (its key paths, the exit status, `ok`, `untrusted`,
`error.capability`, `error.retryable`, and the error code without its prefix's numbering) and
compared with tests/data/parity/standalone_cli.json. WebCortex runs the same script against its
own template and compares with the same file, so an agent sees the same behaviour from either.
Regenerate (deliberately) with JONGO_PARITY_WRITE=1.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GOLDEN = Path(__file__).parent / "data" / "parity" / "standalone_cli.json"

SCRIPT = [
    ["list"],
    ["get-issue", "--issue-id", "7"],
    ["list-issues", "--state", "all"],
    ["delete-issue", "--issue-id", "7"],
    ["delete-issue", "--issue-id", "7", "--dry-run"],
    ["delete-issue", "--issue-id", "7", "--yes"],
    ["get-issue", "--issue-id", "404"],
    ["get-issue", "--issue-id", "500"],
    ["get-issue", "--issue-id", "429"],
    ["get-issue", "--issue-id", "abc"],
    ["read-note", "--name", "../outside.md"],
    ["read-note", "--name", "missing.md"],
    ["read-note", "--name", "standup.md"],
    ["no-such-command"],
    ["mcp", "frobnicate"],
    ["version"],
]

#: The meaning of each code a step can produce, so the transcript doesn't depend on J vs WC numbering.
MEANING = {"J429": "confirmation_required", "J446": "upstream_status", "J447": "path_refused", "J460": "not_found",
           "J517": "usage", "J403": "invalid_argument", "J404": "invalid_argument"}

RUNNER = r'''
import json, os, sys
os.environ["ACME_TOOLS_API_TOKEN"] = "test-token-0123456789abcdef"
os.environ["JONGO_TESTING"] = "1"
sys.path.insert(0, "src")
from jongo.testing import FakeUpstream, run_cli
from acme_tools.server import api, app
issue = {"id": 7, "title": "Printer on fire", "state": "open"}
routes = {"GET /issues/7": issue, "GET /issues": [issue], "DELETE /issues/7": (204, None),
          "GET /issues/404": (404, {"error": "no"}), "GET /issues/500": (500, {"error": "boom"}),
          "GET /issues/429": (429, {"error": "slow down"}, {"Retry-After": "30"})}
out = []
with FakeUpstream(routes) as fake:
    fake.attach(api)
    for argv in json.loads(sys.argv[1]):
        r = run_cli(app, argv)
        out.append({"argv": argv, "exit": r.exit_code, "envelope": r.json})
print(json.dumps(out))
'''


def _paths(value, prefix=""):
    if isinstance(value, dict):
        out = []
        for key in sorted(value):
            out.append(prefix + key)
            if key not in ("result", "arguments", "input_schema", "output_schema"):
                out += _paths(value[key], prefix + key + ".")
        return out
    return []


def normalise(step: dict) -> dict:
    envelope = step["envelope"] or {}
    error = envelope.get("error") or {}
    code = error.get("code")
    return {"argv": step["argv"], "exit": step["exit"], "ok": envelope.get("ok"),
            "untrusted": envelope.get("untrusted", False), "keys": _paths(envelope),
            "error": {"meaning": MEANING.get(code, code and "other"), "capability": error.get("capability"),
                      "retryable": error.get("retryable")} if error else None}


@pytest.fixture(scope="module")
def transcript(tmp_path_factory):
    root = tmp_path_factory.mktemp("parity")
    made = subprocess.run([sys.executable, "-m", "jongo", "new", "acme-tools", "--template", "tool-server"], cwd=root,
                          capture_output=True, timeout=120)
    assert made.returncode == 0, made.stderr
    project = root / "acme-tools"
    home = root / "home"
    (home / "acme-tools-notes").mkdir(parents=True)
    (home / "acme-tools-notes" / "standup.md").write_text("ship it", encoding="utf-8")
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    env.pop("JONGO_AUDIT_LOG", None)
    done = subprocess.run([sys.executable, "-c", RUNNER, json.dumps(SCRIPT)], cwd=project, capture_output=True,
                          timeout=120, env=env)
    assert done.returncode == 0, done.stderr
    return [normalise(step) for step in json.loads(done.stdout)]


def test_the_transcript_matches_the_shared_golden(transcript):
    if os.environ.get("JONGO_PARITY_WRITE") == "1":
        GOLDEN.parent.mkdir(parents=True, exist_ok=True)
        GOLDEN.write_text(json.dumps(transcript, indent=1) + "\n", encoding="utf-8")
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert [s["argv"] for s in golden] == SCRIPT
    for got, want in zip(transcript, golden):
        assert got == want, got["argv"]


def test_the_transcript_says_what_the_contract_says(transcript):
    by = {" ".join(s["argv"]): s for s in transcript}
    assert by["delete-issue --issue-id 7"]["exit"] == 5
    assert by["get-issue --issue-id 404"]["exit"] == 3 and by["get-issue --issue-id 429"]["exit"] == 6
    assert by["get-issue --issue-id 429"]["error"]["retryable"] is True
    assert by["read-note --name ../outside.md"]["exit"] == 4
    assert by["read-note --name ../outside.md"]["error"]["capability"] == "fs"
    assert by["get-issue --issue-id 7"]["untrusted"] is True and by["read-note --name standup.md"]["untrusted"] is False
