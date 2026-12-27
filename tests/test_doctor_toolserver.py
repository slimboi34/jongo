"""`jongo doctor` for a standalone tool server: what it declares, never a secret's value."""
from __future__ import annotations

import json
import os
import stat
import sys

import pytest

from jongo import Jongo
from jongo.diagnostics import audit_log_check, doctor

VALUE = "sk-doctor-0123456789abcdefgh"


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCTOR_API_TOKEN", VALUE)
    monkeypatch.delenv("DOCTOR_OPTIONAL_TOKEN", raising=False)
    monkeypatch.delenv("JONGO_AUDIT_LOG", raising=False)
    (tmp_path / "data").mkdir()
    app = Jongo("doctor_tool_server", title="Doctor", root=tmp_path)
    app.tool_server = True  # what jongo.ToolServer sets
    app.policy.enforce = "strict"
    app.secret("DOCTOR_API_TOKEN")
    app.secret("DOCTOR_OPTIONAL_TOKEN", required=False)
    app.upstream("acme", "https://api.acme.com/v1", bearer=app.policy.secrets["DOCTOR_API_TOKEN"])
    app.upstream("local", "http://127.0.0.1:8931", allow_http=True, allow_private=True,
                 bearer=app.policy.secrets["DOCTOR_API_TOKEN"])
    app.files("data", tmp_path / "data")
    app.files("outbox", tmp_path / "data", write=True)
    app.program("python", sys.executable)

    @app.tool(read_only=True)
    def ping() -> str:
        """Ping."""
        return "pong"

    return app


def by_id(report):
    return {c["id"]: c for c in report["checks"]}


def test_a_tool_server_gets_its_own_checks(server):
    report = doctor(server)
    checks = by_id(report)
    for web_only in ("secret_key", "cookies", "components", "static", "database", "node", "status_endpoint"):
        assert web_only not in checks, web_only
    assert checks["secret_doctor_api_token"]["status"] == "ok"
    assert checks["secret_doctor_optional_token"]["status"] == "warn"
    assert checks["root_data"]["status"] == "ok" and "read-only" in checks["root_data"]["message"]
    assert "read-write" in checks["root_outbox"]["message"]
    program = checks["program_python"]   # a CI interpreter may live in a world-writable tool cache
    assert program["status"] == "ok" or (program["status"] == "warn" and "writable by every user" in program["message"])
    assert checks["upstream_acme"]["status"] == "ok"
    assert checks["upstream_local"]["status"] == "warn" and "unencrypted" in checks["upstream_local"]["message"]
    assert checks["strict_mode"]["status"] == "ok" and "not a sandbox" in checks["strict_mode"]["message"]
    assert checks["audit_log"]["status"] == "ok"
    assert report["ok"] is True
    assert VALUE not in json.dumps(report)


def test_a_missing_required_secret_fails(server, monkeypatch):
    monkeypatch.delenv("DOCTOR_API_TOKEN")
    server.policy.secrets["DOCTOR_API_TOKEN"].reload()
    report = doctor(server)
    check = by_id(report)["secret_doctor_api_token"]
    assert (check["status"], check["code"]) == ("fail", "J453") and report["ok"] is False


@pytest.mark.parametrize("value, why", [("q7z9", "shorter"), ("changeme", "placeholder")])
def test_unusable_secret_values_are_named_not_shown(server, monkeypatch, value, why):
    monkeypatch.setenv("DOCTOR_API_TOKEN", value)
    server.policy.secrets["DOCTOR_API_TOKEN"].reload()
    check = by_id(doctor(server))["secret_doctor_api_token"]
    assert check["status"] == "fail" and why in check["message"] and value not in check["message"]


def test_roots_and_programs(server, tmp_path, monkeypatch):
    import shutil

    shutil.rmtree(tmp_path / "data")
    checks = by_id(doctor(server))
    assert (checks["root_data"]["status"], checks["root_data"]["code"]) == ("fail", "J460")
    server.programs["python"].path = None
    assert by_id(doctor(server))["program_python"]["code"] == "J451"


def test_a_root_that_is_the_home_directory_warns(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))   # Windows' ~
    app = Jongo("doctor_home_root", root=tmp_path)
    app.tool_server = True
    app.files("everything", home)
    assert by_id(doctor(app))["root_everything"]["status"] == "warn"


def test_strict_mode_off(server):
    server.policy.enforce = "helpers"
    assert by_id(doctor(server))["strict_mode"]["status"] == "warn"
    bare = Jongo("doctor_bare_server")
    bare.tool_server = True
    bare.policy.enforce = "helpers"
    assert by_id(doctor(bare))["strict_mode"]["code"] == "J533"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_audit_log_permissions(tmp_path, server, monkeypatch):
    log = tmp_path / "audit.jsonl"
    log.write_text("", encoding="utf-8")
    os.chmod(log, 0o644)
    monkeypatch.setenv("JONGO_AUDIT_LOG", str(log))
    check = by_id(doctor(server))["audit_log"]
    assert (check["status"], check["code"]) == ("warn", "J534")
    os.chmod(log, 0o600)
    assert by_id(doctor(server))["audit_log"]["status"] == "ok"
    server.set_audit_log(str(tmp_path / "missing-dir" / "a.jsonl"))
    assert by_id(doctor(server))["audit_log"]["code"] == "J534"
    os.chmod(log, stat.S_IRUSR)
    assert audit_log_check(str(log))["status"] == "fail"
    assert audit_log_check("-")["status"] == "ok" and audit_log_check(None)["status"] == "ok"


def test_lock_and_pin_in_a_project(tmp_path, monkeypatch):
    import importlib

    project = tmp_path / "proj"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "doc-tools"\nversion = "1"\n'
                                            'dependencies = ["jongo>=0.9.0"]\n', encoding="utf-8")
    (project / "doctor_project_mod.py").write_text(
        "from jongo import Jongo\napp = Jongo(__name__)\napp.tool_server = True\n\n"
        "@app.tool(read_only=True)\ndef one() -> int:\n    \"\"\"One.\"\"\"\n    return 1\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(project))
    monkeypatch.setenv("JONGO_SECRET_KEY", "k" * 48)
    module = importlib.import_module("doctor_project_mod")
    try:
        checks = by_id(doctor(module.app))
        assert checks["lock"]["code"] == "J530" and checks["pin"]["code"] == "J531"
        from jongo.lint import write_lock

        write_lock(module.app)
        (project / "pyproject.toml").write_text('[project]\nname = "doc-tools"\nversion = "1"\n'
                                                'dependencies = ["jongo>=0.9.0,<0.10"]\n', encoding="utf-8")
        checks = by_id(doctor(module.app))
        assert checks["lock"]["status"] == "ok" and checks["pin"]["status"] == "ok"
    finally:
        sys.modules.pop("doctor_project_mod", None)


def test_production_mcp_endpoint_without_a_token(tmp_path, monkeypatch):
    monkeypatch.delenv("JONGO_MCP_TOKEN", raising=False)
    app = Jongo("doctor_mcp_exposure", root=tmp_path, secret_key="s" * 48)
    app.mcp()
    checks = by_id(doctor(app, production=True))
    assert checks["mcp_exposure"]["code"] == "J534" and checks["mcp_exposure"]["status"] == "warn"
    monkeypatch.setenv("JONGO_MCP_TOKEN", "t" * 32)
    assert "mcp_exposure" not in by_id(doctor(app, production=True))
    assert "mcp_exposure" not in by_id(doctor(app, production=False))
