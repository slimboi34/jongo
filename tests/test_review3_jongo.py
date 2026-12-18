"""Review round 3, Jongo's items K1-K3 (ROUND3.txt). Each failed on the round-2 code."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from jongo import toolserver

SECRET = "sk-review3-0123456789abcdef"


@pytest.mark.parametrize("address, key", [
    ("2001:db8:66::1", "2001:db8:66::/64"), ("2001:db8:66::8", "2001:db8:66::/64"),
    ("2001:db8:66:0:ffff:ffff:ffff:ffff", "2001:db8:66::/64"), ("2001:db8:67::1", "2001:db8:67::/64"),
    ("fe80::1%en0", "fe80::/64"), ("::ffff:203.0.113.66", "203.0.113.66"), ("203.0.113.66", "203.0.113.66"),
    ("::1", "::/64"), ("127.0.0.1", "127.0.0.1"),
])
def test_ipv6_peers_are_keyed_by_their_64(address, key):
    """r9 (K1): one IPv6 host using 8 addresses of its /64 got 8 x 8 slots."""
    assert toolserver._peer_key((address, 1234)) == key


NOISY = '''
    import sys
    from jongo import ToolServer
    app = ToolServer("noisy3", version="1")
    key = app.secret("NOISY3_KEY")

    @app.tool(read_only=True)
    def split() -> str:
        """Writes its key in two pieces with a flush between."""
        value = key.reveal()
        print("<out>" + value[:10], end="", flush=True)
        print(value[10:])
        sys.stderr.write("<err>" + value[:7]); sys.stderr.flush()
        sys.stderr.write(value[7:] + "\\n")
        sys.stderr.write("<tail>" + value)   # no newline: held until exit
        return "ok"
'''


def test_a_secret_split_by_a_flush_is_still_masked(tmp_path):
    """r10 (K2): flush() released a partial line, so a secret written in two pieces went out."""
    script = tmp_path / "noisy3.py"
    script.write_text(textwrap.dedent(NOISY) + textwrap.dedent('''
        from jongo.mcp import McpServer
        McpServer(app, tools=None).call("split", {})
    '''), encoding="utf-8")
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60,
                          env={**os.environ, "NOISY3_KEY": SECRET}, cwd=str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert "<out>[secret:NOISY3_KEY]" in done.stdout
    assert "<err>[secret:NOISY3_KEY]" in done.stderr and "<tail>[secret:NOISY3_KEY]" in done.stderr
    assert SECRET[:10] not in done.stdout + done.stderr


def test_the_not_redacted_list_is_complete():
    """K3: the docs name every way around the text streams."""
    guide = (Path(__file__).parent.parent / "docs" / "guide.md").read_text(encoding="utf-8")
    for item in ("os.write(1, ...)", "os.write(2, ...)", "sys.stdout.buffer", "sys.stderr.buffer", "os.fdopen",
                 "C extensions", "child processes"):
        assert item in guide, item
