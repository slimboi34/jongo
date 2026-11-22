"""Regression tests for 0.8.0's pure-Python speed fixes, found while profiling for the accelerator.

- ``call_handler`` read the handler's signature and annotations on every request;
- ``to_json_data`` built a ``where`` string for every element and ran a regex for every key.

Each must keep the behaviour, including the error messages, exactly.
"""
from __future__ import annotations

from pathlib import Path

import pytest

import jongo.app
from jongo import Jongo

HERE = Path(__file__).parent


# ------------------------------------------------------------ call_handler caching --


def _query_app():
    app = Jongo("fixes_080", root=HERE, secret_key="k" * 40)

    @app.route("/plain")
    def plain(request):
        return {"ok": True}

    @app.route("/typed")
    def typed(n: int = 0):
        return {"n": n, "type": type(n).__name__}

    @app.route("/later")
    def later(n: "LaterType080" = 0):  # noqa: F821 - defined by the test, after the first request
        return {"n": n, "type": type(n).__name__}

    return app


def _counting(monkeypatch, module, name):
    calls = []
    real = getattr(module, name)

    def counted(*args, **kwargs):
        calls.append(args[0] if args else None)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return calls


def test_the_signature_is_read_once_per_handler(monkeypatch):
    app = _query_app()
    client = app.test_client()
    signatures = _counting(monkeypatch, jongo.app.inspect, "signature")
    hints = _counting(monkeypatch, jongo.app.typing, "get_type_hints")
    for _ in range(3):
        assert client.get("/plain").json() == {"ok": True}
    assert len(signatures) == 1
    assert hints == []  # no query parameter to convert, so the annotations aren't needed
    for value in ("1", "2", "3"):
        assert client.get(f"/typed?n={value}").json() == {"n": int(value), "type": "int"}
    assert len(signatures) == 2 and len(hints) == 1


def test_a_replaced_handler_is_read_again():
    app = _query_app()
    client = app.test_client()
    assert client.get("/typed?n=4").json() == {"n": 4, "type": "int"}
    route = next(r for r in app.router.routes if r.path == "/typed")

    def replacement(n: float = 0.0):
        return {"n": n, "type": type(n).__name__}

    route.handler = replacement
    assert client.get("/typed?n=4").json() == {"n": 4.0, "type": "float"}


def test_an_annotation_that_fails_to_resolve_is_tried_again():
    app = _query_app()
    client = app.test_client()
    globals().pop("LaterType080", None)
    try:
        # Unresolvable, so the value arrives unconverted (as before 0.8.0)...
        assert client.get("/later?n=5").json() == {"n": "5", "type": "str"}
        globals()["LaterType080"] = int
        # ...and once the name exists, the annotation applies.
        assert client.get("/later?n=5").json() == {"n": 5, "type": "int"}
    finally:
        globals().pop("LaterType080", None)


def test_the_query_type_error_message_is_unchanged():
    app = _query_app()
    response = app.test_client().get("/typed?n=abc", headers={"Accept": "application/json"})
    assert response.status == 400
    error = response.json()["error"] if response.headers["content-type"].startswith("application/json") else None
    text = error["message"] if error else response.text
    assert "query parameter 'n' must be" in text.replace("&#x27;", "'") and "abc" in text
