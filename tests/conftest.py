"""Shared test setup.

By default every database test runs against a fresh in-memory SQLite database.
Set ``JONGO_TEST_DATABASE`` to a ``postgres://`` URL to run the same suite against
PostgreSQL — the backends are expected to behave identically:

    JONGO_TEST_DATABASE=postgres://localhost/jongo_test .venv/bin/python -m pytest
"""

from __future__ import annotations

import os

import pytest

from jongo import db
from jongo.db import connection

TEST_DATABASE = os.environ.get("JONGO_TEST_DATABASE") or ":memory:"


def on_postgres() -> bool:
    return TEST_DATABASE.split("://", 1)[0] in connection.POSTGRES_SCHEMES


def use_test_database() -> None:
    """Point Jongo at the database under test, wiped clean."""
    db.configure(TEST_DATABASE)
    if on_postgres():
        drop_all_tables()


def drop_all_tables() -> None:
    """Drop every table in the target schema, so each test starts empty."""
    with connection.locked() as conn:
        rows = conn.execute(
            "SELECT tablename AS name FROM pg_tables WHERE schemaname = ANY (current_schemas(false))"
        ).fetchall()
        for row in rows:
            conn.execute(f'DROP TABLE IF EXISTS "{row["name"]}" CASCADE')


#: Tests that poke SQLite internals (PRAGMAs, sqlite3 types, trace callbacks).
sqlite_only = pytest.mark.skipif(on_postgres(), reason="exercises SQLite-specific internals")


@pytest.fixture(autouse=True)
def _no_traceback_in_any_envelope(monkeypatch):
    """Every failure envelope any test makes the agent CLI print is checked: stdout is the agent's
    context, so it never carries a traceback (0.9.0, Tier 0)."""
    from jongo import agentcli

    original = agentcli._Io.out

    def out(self, text):
        if '"ok":false' in text.replace(" ", "")[:20]:
            import json as _json

            try:
                envelope = _json.loads(text)
            except ValueError:
                envelope = None
            if isinstance(envelope, dict) and isinstance(envelope.get("error"), dict):
                assert "traceback" not in envelope["error"], f"a failure envelope carried a traceback: {text[:300]}"
        return original(self, text)

    monkeypatch.setattr(agentcli._Io, "out", out)


@pytest.fixture(autouse=True)
def _restore_redactor():
    """The guard's redactor is process-wide: a secret a test registers is forgotten after it."""
    from jongo.guard import REDACTOR

    with REDACTOR._lock:
        entries, names = list(REDACTOR._entries), {k: set(v) for k, v in REDACTOR._names.items()}
    yield
    with REDACTOR._lock:
        REDACTOR._entries, REDACTOR._names = entries, names
