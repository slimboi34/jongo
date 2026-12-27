"""Platform bugs the non-blocking macOS and Windows CI jobs were hiding before 0.9.0 shipped."""
from __future__ import annotations

import ast
import importlib
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

import jongo
from jongo.compiler import bundle

jserver = importlib.import_module("jongo.server")   # `jongo.server` is the decorator
PACKAGE = Path(jongo.__file__).resolve().parent


@pytest.fixture
def no_reverse_dns(monkeypatch):
    """The standard library's HTTPServer.server_bind calls getfqdn() after bind() and before
    listen(): with slow reverse DNS the port refuses connections until the lookup gives up."""
    def lookup(*_args):
        raise AssertionError("a reverse DNS lookup while binding")

    monkeypatch.setattr(socket, "getfqdn", lookup)
    monkeypatch.setattr(socket, "gethostbyaddr", lookup)


@pytest.mark.parametrize("host, name", [("127.0.0.1", "localhost"), ("0.0.0.0", None)])
def test_the_web_server_binds_without_reverse_dns(no_reverse_dns, host, name):
    httpd = jserver.ThreadingWSGIServer((host, 0), jserver._RequestHandler)
    try:
        assert httpd.server_name == (name or socket.gethostname())
        assert httpd.server_port == httpd.server_address[1] and httpd.base_environ["SERVER_NAME"] == httpd.server_name
        assert httpd.base_environ["SERVER_PORT"] == str(httpd.server_port)
        socket.create_connection(("127.0.0.1", httpd.server_port), 2).close()
    finally:
        httpd.server_close()


def test_a_tool_server_binds_without_reverse_dns(no_reverse_dns):
    from jongo.toolserver import _http_server_classes

    Server, Handler = _http_server_classes("127.0.0.1", max_connections=4, max_per_peer=4, header_timeout=1,
                                           body_timeout=1)
    httpd = Server(("127.0.0.1", 0), Handler)
    try:
        assert httpd.server_name == "localhost"
        socket.create_connection(("127.0.0.1", httpd.server_port), 2).close()
    finally:
        httpd.server_close()


def test_the_fake_upstream_binds_without_reverse_dns(no_reverse_dns):
    from jongo.testing import FakeUpstream

    with FakeUpstream() as fake:
        assert fake.url.startswith("http://127.0.0.1:")


def test_every_text_file_is_opened_with_an_encoding():
    """Windows' default is cp1252: pyrt.js read with it reaches the browser garbled, and writing
    the bundle (`jongo build`) or `-o FILE` can fail outright. Any text read or write in the
    package names its encoding. guard/_install.py's dist.read_text(name) is importlib.metadata's."""
    missing = []
    for path in sorted(PACKAGE.rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or any(k.arg == "encoding" for k in node.keywords):
                continue
            called = node.func.attr if isinstance(node.func, ast.Attribute) else ""
            if (called == "read_text" and not node.args) or (called == "write_text" and len(node.args) == 1):
                missing.append(f"{path.relative_to(PACKAGE)}:{node.lineno}")
    assert not missing, missing


def test_the_cli_prints_where_the_console_is_cp1252(tmp_path):
    env = {**os.environ, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0", "NO_COLOR": "1",
           "PYTHONPATH": str(PACKAGE.parent)}
    done = subprocess.run([sys.executable, "-m", "jongo", "new", "site"], cwd=tmp_path, env=env, capture_output=True,
                          timeout=60)
    assert done.returncode == 0, done.stderr.decode("cp1252", "replace")
    done = subprocess.run([sys.executable, "-m", "jongo", "check"], cwd=tmp_path / "site", env=env,
                          capture_output=True, timeout=60)
    assert done.returncode == 0 and b"UnicodeEncodeError" not in done.stderr, done.stderr.decode("cp1252", "replace")


def test_the_browser_runtime_is_read_as_utf8(monkeypatch):
    real = Path.read_text

    def windows(self, encoding=None, errors=None, **kwargs):
        return real(self, encoding=encoding or "cp1252", errors=errors, **kwargs)

    monkeypatch.setattr(Path, "read_text", windows)
    source = bundle.runtime_source()
    assert "—" in source and "â€" not in source
