"""Last small fixes after round 4: control characters in --url, and the HTML-reference pass cost."""
from __future__ import annotations

import time

import pytest

from jongo.guard import _core as core
from jongo.mcp_client import McpClient, Unreachable


@pytest.mark.parametrize("url", ["http://127.0.0.1\t:1/mcp", "http://127.0.0.1:1\n/mcp", "http://127.0.0.1:1/m\rcp",
                                 "http://127.0.0.1:1/mcp\x00", "http://127.0.0.1:1/\x7fmcp", "http://127.0.0.1\x0b:1/"])
def test_a_control_character_in_url_is_a_usage_error(url):
    """`http://127.0.0.1\\t:1/mcp` crashed with http.client.InvalidURL (exit 1, no envelope), and a
    newline after the port gave J518/exit 7: urlsplit drops tab/CR/LF, urllib sends them."""
    with pytest.raises(Unreachable) as caught:
        McpClient.http(url)
    assert caught.value.code == "J517"


def test_the_cli_answers_a_control_character_url_with_exit_2(tmp_path):
    import json
    import subprocess
    import sys

    done = subprocess.run([sys.executable, "-m", "jongo", "mcp", "list", "--url", "http://127.0.0.1\t:1/mcp"],
                          capture_output=True, text=True, timeout=60, cwd=str(tmp_path))
    assert done.returncode == 2, (done.stdout, done.stderr)
    assert "Traceback" not in done.stderr
    assert "J517" in done.stdout + done.stderr


def test_many_ampersands_dont_slow_the_html_pass():
    """WebCortex's port took 10x on text full of "&"; the Python pass runs the mixed-encoding
    matcher only where "&#" or "&name;" (or a %XX / JSON escape) is present."""
    redactor = core.Redactor()
    redactor.add("P", "registered-secret-0123456789")
    redactor.add("Q", "Zx9/kQ+v8wT2mN4pL6rB")
    timings = {}
    for label, text in (("plain", "a b " * 100_000), ("ampersands", "a&b " * 100_000), ("&r", "&r" * 200_000)):
        started = time.perf_counter()
        redactor.scrub(text)
        timings[label] = time.perf_counter() - started
    assert core._ESCAPED.search("a&b " * 10) is None
    assert timings["ampersands"] < max(3 * timings["plain"], 0.05) and timings["&r"] < max(3 * timings["plain"], 0.05)
