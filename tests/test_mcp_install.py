"""`mcp config` / `mcp install`: launchers, the per-client emitters, and the merge into client files.

Every emitter has a golden file under tests/data/install/<client>.<transport>.<ext> (regenerate
with JONGO_REGEN_GOLDEN=1 and review the diff). The tests run with HOME in tmp_path, and an
audit-hook watcher fails any test whose install writes outside tmp_path. Adversarial (PLAN-shared
8.2): every entry is pinned, holds no secret value and no path under site-packages, and a second
install changes nothing.
"""
from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from jongo.errors import JongoError
from jongo.guard import _install
from jongo.mcp_config import configure, launchers

HERE = Path(__file__).parent
GOLDEN = HERE / "data" / "install"
PLANTED = "sk-planted-SECRET-value-0123456789"
PINNED = ["uvx", "--from", "acme-tools==1.2.0", "acme", "mcp", "serve"]
EXT = {"json": "json", "toml": "toml", "yaml": "yaml", "text": "txt"}
#: (client, transport) pairs each emitter supports; the golden-file test runs every one.
CASES = [("claude-code", "stdio"), ("claude-code", "http"), ("claude-desktop", "stdio"), ("cursor", "stdio"),
         ("cursor", "http"), ("codex", "stdio"), ("codex", "http"), ("vscode", "stdio"), ("vscode", "http"),
         ("gemini", "stdio"), ("gemini", "http"), ("windsurf", "stdio"), ("windsurf", "http"), ("goose", "stdio"),
         ("goose", "http"), ("agent-sdk", "stdio"), ("agent-sdk", "http"), ("json", "stdio"), ("json", "http")]
#: (client, scope) pairs whose file the install writes.
WRITTEN = [("claude-code", "project"), ("claude-desktop", "user"), ("cursor", "project"), ("cursor", "user"),
           ("codex", "user"), ("vscode", "project"), ("gemini", "project"), ("gemini", "user")]
if sys.version_info < (3, 11):  # no tomllib: Codex's TOML is printed, never merged by hand
    WRITTEN.remove(("codex", "user"))
#: Clients the install only prints (their file or format isn't settled enough to write).
PRINTED = ("windsurf", "goose", "agent-sdk", "json")


# ------------------------------------------------------------------ the write watcher --

_WATCH: dict = {"root": None, "bad": []}


def _watch(event, args):
    root = _WATCH["root"]
    if root is None:
        return
    paths = []
    if event == "open" and len(args) >= 3:
        path, mode, flags = args[0], args[1], args[2]
        writing = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
            mode is None and isinstance(flags, int)
            and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND))
        if writing:
            paths.append(path)
    elif event in ("os.rename", "os.mkdir", "os.remove", "os.chmod", "os.symlink"):
        paths += [a for a in args[:2] if isinstance(a, (str, bytes, os.PathLike))]
    for path in paths:
        if isinstance(path, int):
            continue
        try:
            real = os.path.realpath(os.fsdecode(path))
        except (TypeError, ValueError):
            continue
        if "__pycache__" in real:
            continue
        if not (real == root or real.startswith(root + os.sep)):
            _WATCH["bad"].append(real)


sys.addaudithook(_watch)  # permanent, but idle unless a test sets _WATCH["root"]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """HOME (and the other per-user locations) inside tmp_path; any write elsewhere fails the test."""
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("APPDATA", str(home / "AppData" / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    real_expand = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(home) + os.fspath(p)[1:] if os.fspath(p).startswith("~") else real_expand(p))
    _WATCH["root"], _WATCH["bad"] = os.path.realpath(tmp_path), []
    yield home
    _WATCH["root"] = None
    assert _WATCH["bad"] == [], f"wrote outside tmp_path: {_WATCH['bad']}"


# ------------------------------------------------------------- a fake installed package --

SERVER = '''
from jongo import Jongo
app = Jongo(__name__, title="Acme fake tools")
app.tool_server = True          # what a ToolServer("acme") looks like to the install code
app.name, app.prog, app.version = "acme", "acmefake", "1.2.0"
app.package = {"name": "acme-fake-tools", "version": "1.2.0"}
token = app.secret("ACME_FAKE_TOKEN")

@app.tool(read_only=True)
def ping() -> str:
    """Pong."""
    return "pong"

cli = app.cli(name="acmefake", version="1.2.0")
'''


@pytest.fixture
def installed(tmp_path, monkeypatch, home):
    """acme-fake-tools 1.2.0 'installed' on sys.path with a console script acmefake, and its app."""
    import importlib

    site = tmp_path / "fake-site"
    package = site / "acme_fake_tools"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "server.py").write_text(SERVER, encoding="utf-8")
    info = site / "acme_fake_tools-1.2.0.dist-info"
    info.mkdir()
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: acme-fake-tools\nVersion: 1.2.0\n", encoding="utf-8")
    (info / "entry_points.txt").write_text("[console_scripts]\nacmefake = acme_fake_tools.server:cli\n",
                                           encoding="utf-8")
    (info / "top_level.txt").write_text("acme_fake_tools\n", encoding="utf-8")
    (info / "RECORD").write_text("acme_fake_tools/__init__.py,,\nacme_fake_tools/server.py,,\n", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "acmefake"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.syspath_prepend(str(site))
    import jongo._site as site_module

    monkeypatch.setattr(site_module, "site_packages", lambda: [site.resolve()])  # it is "installed"
    monkeypatch.setenv("ACME_FAKE_TOKEN", PLANTED)
    monkeypatch.delenv("JONGO_SECRET_KEY", raising=False)
    importlib.invalidate_caches()
    module = importlib.import_module("acme_fake_tools.server")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    yield module.app, info, project
    for name in [m for m in sys.modules if m.startswith("acme_fake_tools")]:
        del sys.modules[name]


# ------------------------------------------------------------------------ golden files --


def _emit(client, transport, scope="project"):
    return _install.emit(client, name="acme", argv=PINNED, env_refs=["ACME_API_TOKEN"], transport=transport,
                         url="https://acme.example.com/mcp", token_env="ACME_MCP_TOKEN", scope=scope,
                         project_dir="/work/acme", home="/home/dev", platform="linux", environ={})


@pytest.mark.parametrize("client, transport", CASES, ids=lambda v: v)
def test_golden(client, transport):
    emitted = _emit(client, transport)
    golden = GOLDEN / f"{client}.{transport}.{EXT[emitted['format']]}"
    if os.environ.get("JONGO_REGEN_GOLDEN") == "1":
        golden.parent.mkdir(parents=True, exist_ok=True)
        golden.write_text(emitted["text"], encoding="utf-8", newline="\n")
    text = emitted["text"].replace("\\\\", "/") if os.name == "nt" else emitted["text"]   # paths, in JSON
    assert text == golden.read_text(encoding="utf-8"), f"{golden.name} differs (JONGO_REGEN_GOLDEN=1)"
    _parse(emitted)
    assert "ACME_API_TOKEN" in emitted["text"] or transport == "http" or client == "claude-desktop"
    if emitted["command"]:
        for ref in ("${ACME_API_TOKEN}", "${ACME_MCP_TOKEN}"):
            if ref in emitted["command"]:
                assert "'" in emitted["command"].split(ref)[0], "a reference must be single-quoted"
                assert f'"{ref}' not in emitted["command"]


def _parse(emitted):
    text = emitted["text"]
    if emitted["format"] == "json":
        data = json.loads(text)
        node = data
        for key in emitted["key_path"]:
            node = node[key]
        assert node == emitted["entry"]
    elif emitted["format"] == "toml" and sys.version_info >= (3, 11):
        import tomllib

        assert tomllib.loads(text)["mcp_servers"][emitted["name"]] == emitted["entry"]
    elif emitted["format"] == "text":
        python = text.split("// TypeScript")[0]
        ast.parse(python)
    return text


def test_claude_desktop_points_at_an_env_file_and_says_how_to_make_it():
    emitted = _emit("claude-desktop", "stdio", scope="user")
    assert [a.replace(os.sep, "/") for a in emitted["entry"]["args"][-2:]] == [
        "--env-file", "/home/dev/.config/acme/acme.env"]
    assert "env" not in emitted["entry"]
    assert any("chmod 600" in n and "ACME_API_TOKEN=" in n for n in emitted["notes"])
    assert emitted["path"].replace(os.sep, "/") == "/home/dev/.config/Claude/claude_desktop_config.json"
    with pytest.raises(_install.InstallError) as caught:
        _emit("claude-desktop", "http")
    assert caught.value.reason == "unsupported"


@pytest.mark.parametrize("platform, expected", [
    ("darwin", "/home/dev/Library/Application Support/Claude/claude_desktop_config.json"),
    ("linux", "/home/dev/.config/Claude/claude_desktop_config.json"),
])
def test_desktop_location_per_platform(platform, expected):
    found = _install.user_config_path("claude-desktop", home="/home/dev", platform=platform, environ={})
    assert found.replace(os.sep, "/") == expected
    windows = _install.user_config_path("claude-desktop", home="C:\\Users\\dev", platform="win32",
                                        environ={"APPDATA": "C:\\Users\\dev\\AppData\\Roaming"})
    assert windows.startswith("C:\\Users\\dev\\AppData\\Roaming") and windows.endswith("claude_desktop_config.json")


@pytest.mark.parametrize("bad", [
    {"name": "a b"}, {"name": "../x"}, {"env_refs": ["lower"]}, {"env_refs": ["sk-live-123"]},
    {"token_env": "not a name"}, {"argv": []}, {"argv": ["a", "b\nc"]}, {"transport": "ws"}, {"scope": "global"},
])
def test_emit_refuses_bad_arguments(bad):
    options = {"name": "acme", "argv": PINNED, "env_refs": [], "transport": "stdio", "scope": "project"}
    options.update(bad)
    with pytest.raises(_install.InstallError) as caught:
        _install.emit("claude-code", **options)
    assert caught.value.reason == "invalid"


@pytest.mark.parametrize("url", ["http://user:pw@acme.example.com/mcp", "https://acme.example.com/a b", "ftp://x/",
                                 "not a url"])
def test_http_urls_are_checked(url):
    with pytest.raises(_install.InstallError):
        _install.emit("claude-code", name="acme", transport="http", url=url)


def test_unknown_client():
    with pytest.raises(_install.InstallError) as caught:
        _install.emit("not-a-client", name="acme", argv=PINNED)
    assert caught.value.reason == "unknown_client"


# --------------------------------------------------------------------------- launchers --


@pytest.mark.skipif(os.name == "nt", reason="the fixture's console script is a POSIX one (no .exe)")
def test_launchers_of_a_published_package(installed):
    app, _, _ = installed
    found = launchers(app)
    assert found["pinned"] and found["default"] == "uvx"
    assert found["uvx"] == ["uvx", "--from", "acme-fake-tools==1.2.0", "acmefake", "mcp", "serve"]
    assert found["pipx"] == ["pipx", "run", "--spec", "acme-fake-tools==1.2.0", "acmefake", "mcp", "serve"]
    assert found["path"][0].endswith(os.sep + "acmefake") and found["path"][1:] == ["mcp", "serve"]
    assert found["python"][1:] == ["-m", "jongo", "mcp", "serve", "acme_fake_tools.server"]


@pytest.mark.skipif(os.name == "nt", reason="the fixture's console script is a POSIX one (no .exe)")
def test_an_editable_install_cant_be_pinned(installed):
    app, info, _ = installed
    (info / "direct_url.json").write_text(json.dumps({"url": "file:///src/acme", "dir_info": {"editable": True}}),
                                          encoding="utf-8")
    found = launchers(app)
    assert (found["pinned"], found["default"], found["unpinned_reason"]) == (False, "path", "editable")
    done = configure(app, sub="config", clients=["claude-code"])
    assert [w["code"] for w in done["warnings"]] == ["J473"] and done["launcher"] == "path"
    asked = configure(app, sub="config", clients=["claude-code"], launcher="uvx")
    assert asked["launcher"] == "path" and "can't pin uvx" in asked["warnings"][0]["message"]


def test_a_plain_project_app_uses_the_interpreter(tmp_path, home, monkeypatch):
    from jongo import Jongo

    monkeypatch.chdir(tmp_path)
    app = Jongo("plain_install_app", root=tmp_path)
    found = launchers(app)
    assert found["default"] == "python" and not found["pinned"]
    assert configure(app, sub="config", clients=["claude-code"])["warnings"] == []


# ----------------------------------------------------------------- the adversarial pass --


def _site_dirs():
    from jongo._site import site_packages

    return [str(p) for p in site_packages()]


def test_every_entry_is_pinned_secret_free_and_outside_site_packages(installed):
    app, _, project = installed
    configs = []
    for client, transport in CASES:
        for scope in ("project", "user"):
            done = configure(app, sub="config", clients=[client], transport=transport, scope=scope,
                             url="https://acme.example.com/mcp")
            configs.append(json.dumps(done))
            if transport == "stdio":
                assert "acme-fake-tools==1.2.0" in json.dumps(done["result"][0]["entry"]), client
    for client, scope in WRITTEN:
        for _ in range(2):  # the second run changes nothing
            done = configure(app, sub="install", clients=[client], scope=scope, write=True)
            configs.append(json.dumps(done))
        assert done["result"][0]["changed"] is False and done["result"][0]["written"] is False
    blob = "\n".join(configs)
    files = [p for p in project.parent.rglob("*") if p.is_file() and "fake-site" not in p.parts]
    blob += "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)
    assert PLANTED not in blob
    for folder in _site_dirs():
        assert folder not in blob
    assert "ACME_FAKE_TOKEN" in blob  # by name, everywhere it is needed


@pytest.mark.parametrize("client, scope", WRITTEN, ids=lambda v: v)
def test_written_files_parse_back_and_user_files_are_private(installed, client, scope):
    app, _, project = installed
    done = configure(app, sub="install", clients=[client], scope=scope, write=True)
    result = done["result"][0]
    path = Path(result["file"])
    assert result["written"] and path.exists()
    text = path.read_text(encoding="utf-8")
    if client == "gemini":
        assert json.loads(text)["mcpServers"]["acme"]["env"] == {"ACME_FAKE_TOKEN": "${ACME_FAKE_TOKEN}"}
    if path.suffix == ".toml":
        if sys.version_info >= (3, 11):
            import tomllib

            assert tomllib.loads(text)["mcp_servers"]["acme"]["args"][:2] == ["--from", "acme-fake-tools==1.2.0"]
    else:
        data = json.loads(text)
        top = "servers" if client == "vscode" else "mcpServers"
        assert "acme" in data[top]
    if scope == "user" and os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stamp = path.stat().st_mtime_ns
    again = configure(app, sub="install", clients=[client], scope=scope, write=True)["result"][0]
    assert again["changed"] is False and path.stat().st_mtime_ns == stamp


def test_dry_run_and_show_write_nothing(installed):
    app, _, project = installed
    configure(app, sub="install", clients=["claude-code", "cursor"])
    configure(app, sub="install", clients=["claude-code"], write=True, dry_run=True)
    assert not (project / ".mcp.json").exists() and not (project / ".cursor").exists()


def test_a_different_entry_needs_force(installed):
    app, _, project = installed
    existing = {"mcpServers": {"acme": {"command": "something-else"}, "other": {"command": "keep"}}}
    (project / ".mcp.json").write_text(json.dumps(existing), encoding="utf-8")
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["claude-code"], write=True)
    assert caught.value.code == "J474"
    assert json.loads((project / ".mcp.json").read_text(encoding="utf-8")) == existing
    done = configure(app, sub="install", clients=["claude-code"], write=True, force=True)["result"][0]
    merged = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert merged["mcpServers"]["other"] == {"command": "keep"} and merged["mcpServers"]["acme"]["command"] == "uvx"
    assert json.loads(Path(done["backup"]).read_text(encoding="utf-8")) == existing


def test_one_refusal_writes_nothing(installed):
    app, _, project = installed
    (project / ".cursor").mkdir()
    (project / ".cursor" / "mcp.json").write_text('{"mcpServers": {"acme": {"command": "x"}}}', encoding="utf-8")
    with pytest.raises(JongoError):
        configure(app, sub="install", clients=["claude-code", "cursor"], write=True)
    assert not (project / ".mcp.json").exists()


@pytest.mark.skipif(os.name == "nt", reason="symbolic links need privileges on Windows")
def test_a_symbolic_link_target_is_refused(installed, tmp_path):
    app, _, project = installed
    elsewhere = tmp_path / "dotfiles.json"
    elsewhere.write_text("{}", encoding="utf-8")
    (project / ".mcp.json").symlink_to(elsewhere)
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["claude-code"], write=True)
    assert caught.value.code == "J474" and elsewhere.read_text(encoding="utf-8") == "{}"


def test_never_inside_site_packages(installed, monkeypatch):
    import jongo._site as site_module

    app, _, project = installed
    monkeypatch.setattr(site_module, "site_packages", lambda: [project.resolve()])
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["claude-code"], write=True)
    assert caught.value.code == "J474" and not (project / ".mcp.json").exists()


def test_a_json_file_that_cant_be_read_is_left_alone(installed):
    app, _, project = installed
    (project / ".mcp.json").write_text('{"mcpServers": {} // a comment\n}', encoding="utf-8")
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["claude-code"], write=True)
    assert caught.value.code == "J474"


def test_unknown_clients_and_bad_options(installed):
    app, _, _ = installed
    with pytest.raises(JongoError) as caught:
        configure(app, sub="config", clients="claude-code,zed")
    assert caught.value.code == "J475"
    for options in ({"launcher": "npx"}, {"scope": "system"}, {"token_env": "lower"}, {"transport": "http"}):
        with pytest.raises(JongoError) as caught:
            configure(app, sub="config", clients=["claude-code"], **options)
        assert caught.value.code == "J517", options


def test_a_lock_file_adds_the_expected_digest(installed, tmp_path):
    app, _, project = installed
    lock = tmp_path / "tools.lock"
    lock.write_text(json.dumps({"algorithm": "agent-defs-v1", "sha256": "ab" * 32}), encoding="utf-8")
    done = configure(app, sub="config", clients=["claude-code"], lock=str(lock))
    assert done["argv"][-2:] == ["--expect-digest", "sha256:" + "ab" * 32]
    lock.write_text("{}", encoding="utf-8")
    with pytest.raises(JongoError) as caught:
        configure(app, sub="config", clients=["claude-code"], lock=str(lock))
    assert caught.value.code == "J517"


def test_vscode_asks_for_secrets_with_password_prompts(installed):
    app, _, project = installed
    configure(app, sub="install", clients=["vscode"], write=True)
    data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert data["servers"]["acme"]["env"] == {"ACME_FAKE_TOKEN": "${input:ACME_FAKE_TOKEN}"}
    assert data["inputs"] == [{"type": "promptString", "id": "ACME_FAKE_TOKEN",
                               "description": "ACME_FAKE_TOKEN for the acme MCP server", "password": True}]


def test_the_printed_commands_single_quote_references(installed):
    app, _, _ = installed
    stdio = configure(app, sub="config", clients=["claude-code"])["result"][0]["command"]
    assert "-e 'ACME_FAKE_TOKEN=${ACME_FAKE_TOKEN}'" in stdio
    http = configure(app, sub="config", clients=["claude-code"], transport="http", url="https://a.example/mcp",
                     token_env="ACME_MCP_TOKEN")["result"][0]["command"]
    assert "--header 'Authorization: Bearer ${ACME_MCP_TOKEN}'" in http
    import shlex

    assert "${ACME_MCP_TOKEN}" in " ".join(shlex.split(http))  # a shell passes it on unexpanded


# ----------------------------------------------------------------------------- codex TOML --

needs_tomllib = pytest.mark.skipif(sys.version_info < (3, 11), reason="tomllib is 3.11+")


@needs_tomllib
def test_codex_merges_into_an_existing_config_and_keeps_everything_else(installed, home):
    import tomllib

    app, _, _ = installed
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()
    original = ('# my settings\nmodel = "gpt-5"\n\n[mcp_servers.other]\ncommand = "other"\nargs = ["a"]\n\n'
                '[profiles.fast]\nmodel = "small"  # trailing comment\n')
    config.write_text(original, encoding="utf-8")
    done = configure(app, sub="install", clients=["codex"], scope="user", write=True)["result"][0]
    text = config.read_text(encoding="utf-8")
    assert text.startswith(original) and done["backup"]
    parsed = tomllib.loads(text)
    assert parsed["mcp_servers"]["other"] == {"command": "other", "args": ["a"]}
    assert parsed["mcp_servers"]["acme"]["env_vars"] == ["ACME_FAKE_TOKEN"]
    assert parsed["profiles"] == {"fast": {"model": "small"}} and parsed["model"] == "gpt-5"
    assert configure(app, sub="install", clients=["codex"], scope="user", write=True)["result"][0]["changed"] is False


@needs_tomllib
def test_codex_conflict_and_force_replace_only_that_table(installed, home):
    import tomllib

    app, _, _ = installed
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()
    config.write_text('[mcp_servers.acme]\ncommand = "old"\n\n[mcp_servers.acme.env]\nX = "1"\n\n'
                      '[mcp_servers.other]\ncommand = "keep"\n', encoding="utf-8")
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["codex"], scope="user", write=True)
    assert caught.value.code == "J474"
    configure(app, sub="install", clients=["codex"], scope="user", write=True, force=True)
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["other"] == {"command": "keep"}
    assert parsed["mcp_servers"]["acme"]["command"] == "uvx" and "env" not in parsed["mcp_servers"]["acme"]


@needs_tomllib
def test_codex_refuses_a_form_it_cant_replace(installed, home):
    app, _, _ = installed
    config = home / ".codex" / "config.toml"
    config.parent.mkdir()
    before = 'mcp_servers = { acme = { command = "inline" } }\n'
    config.write_text(before, encoding="utf-8")
    with pytest.raises(JongoError) as caught:
        configure(app, sub="install", clients=["codex"], scope="user", write=True, force=True)
    assert caught.value.code == "J474" and config.read_text(encoding="utf-8") == before


def test_codex_at_project_scope_is_printed_only(installed):
    app, _, project = installed
    result = configure(app, sub="install", clients=["codex"], write=True)["result"][0]
    assert result["file"] is None and "--scope" in result["note"] and "[mcp_servers.acme]" in result["text"]


# ------------------------------------------------------------------------------------ CLI --


def _jongo(*args, cwd, env):
    return subprocess.run([sys.executable, "-m", "jongo", "mcp", *args], cwd=cwd, env=env, capture_output=True,
                          text=True, timeout=60)


def test_cli_exit_statuses_and_user_files(tmp_path):
    (tmp_path / "app.py").write_text("from jongo import Jongo\napp = Jongo(__name__, title='cli')\n"
                                     "token = app.secret('CLI_INSTALL_TOKEN')\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = {**os.environ, "HOME": str(home), "APPDATA": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
           "CLI_INSTALL_TOKEN": PLANTED, "PYTHONPATH": str(HERE.parent)}
    unknown = _jongo("config", "--client", "zed", "--json", cwd=tmp_path, env=env)
    assert unknown.returncode == 2 and json.loads(unknown.stdout)["error"]["code"] == "J475"
    written = _jongo("install", "--client", "claude-desktop", "--scope", "user", "--yes", "--json", cwd=tmp_path,
                     env=env)
    assert written.returncode == 0, written.stdout + written.stderr
    result = json.loads(written.stdout)["result"][0]
    target = Path(result["file"])
    assert target.is_relative_to(home) and PLANTED not in written.stdout + target.read_text(encoding="utf-8")
    entry = json.loads(target.read_text(encoding="utf-8"))["mcpServers"][next(iter(
        json.loads(target.read_text(encoding="utf-8"))["mcpServers"]))]
    assert "--env-file" in entry["args"]
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
    shown = _jongo("config", "--client", "claude-code", "--text", cwd=tmp_path, env=env)
    assert "'CLI_INSTALL_TOKEN=${CLI_INSTALL_TOKEN}'" in shown.stdout


# --------------------------------------------------------------- the print-only clients --


@pytest.mark.parametrize("client", PRINTED)
def test_print_only_clients_write_nothing_and_say_where(installed, client):
    app, _, project = installed
    for scope in ("project", "user"):
        result = configure(app, sub="install", clients=[client], scope=scope, write=True)["result"][0]
        assert result["file"] is None and result["written"] is False and result["note"]
        assert "acme" in result["text"] and PLANTED not in json.dumps(result)
    assert sorted(p.name for p in project.iterdir()) == []


def test_goose_yaml_shape():
    text = _emit("goose", "stdio")["text"]
    lines = text.splitlines()
    assert lines[:2] == ["extensions:", '  "acme":']
    assert '    env_keys: ["ACME_API_TOKEN"]' in lines and '    cmd: "uvx"' in lines and "    enabled: true" in lines
    http = _emit("goose", "http")
    assert '    type: "streamable_http"' in http["text"].splitlines() and "Authorization" not in http["text"]
    assert any("goose configure" in n for n in http["notes"])


def test_agent_sdk_snippets_read_secrets_from_the_environment():
    text = _emit("agent-sdk", "stdio")["text"]
    python, typescript = text.split("// TypeScript")
    tree = ast.parse(python)
    assert any(isinstance(n, ast.Subscript) and ast.unparse(n) == "os.environ['ACME_API_TOKEN']"
               for n in ast.walk(tree))
    assert "process.env.ACME_API_TOKEN!" in typescript
    http = _emit("agent-sdk", "http")["text"]
    assert 'os.environ["ACME_MCP_TOKEN"]' in http and "process.env.ACME_MCP_TOKEN" in http


def test_gemini_http_uses_httpurl_and_windsurf_serverurl():
    assert _emit("gemini", "http")["entry"]["httpUrl"] == "https://acme.example.com/mcp"
    assert _emit("windsurf", "http")["entry"]["serverUrl"] == "https://acme.example.com/mcp"
    assert _emit("gemini", "stdio", scope="user")["path"].replace(os.sep, "/") == "/home/dev/.gemini/settings.json"
    assert _emit("gemini", "stdio")["path"].replace(os.sep, "/") == "/work/acme/.gemini/settings.json"
    command = _emit("gemini", "http")["command"]
    assert "-H 'Authorization: Bearer ${ACME_MCP_TOKEN}'" in command


def test_every_client_is_covered():
    assert sorted({c for c, _ in CASES}) == sorted(_install.CLIENTS)


@pytest.mark.skipif(sys.version_info >= (3, 11), reason="Python 3.10 only: no tomllib")
def test_codex_is_printed_on_python_3_10(installed):
    app, _, project = installed
    done = configure(app, sub="install", clients=["codex"], scope="user", write=True)
    result = done["result"][0]
    assert not result.get("written") and "printed only" in json.dumps(result)
