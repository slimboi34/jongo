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


# ------------------------------------------------------------ to_json_data's lazy `where` --

import dataclasses
import datetime
import decimal
import math
import random
import re
import uuid

from jongo import vdom
from jongo.errors import JongoError


def _to_json_data_071(value, where="value", *, browser=False):
    """0.7.1's to_json_data, verbatim but for the names: the oracle for messages and results."""
    kind = type(value)
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        return value if math.isfinite(value) else vdom._non_finite(value, browser)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else vdom._non_finite(value, browser)
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, vdom.VNode):
        return {"$v": vdom.serialize(value)}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            key = "$" + str(k) if re.match(r"^\$+v$", str(k)) else str(k)
            if key in out:
                raise JongoError(f"{where}: dict keys collide as the JSON string {key!r}", code="J111")
            out[key] = _to_json_data_071(v, f"{where}[{k!r}]", browser=browser)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_json_data_071(v, f"{where}[{i}]", browser=browser) for i, v in enumerate(value)]
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value) if value.is_finite() else vdom._non_finite(float(value), browser)
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_json_data_071(value.to_dict(), where, browser=browser)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _to_json_data_071(dataclasses.asdict(value), where, browser=browser)
    if isinstance(value, vdom.State):
        return _to_json_data_071(value.value, where, browser=browser)
    if callable(value):
        raise JongoError(
            f"{where} is a function ({getattr(value, '__name__', value)!r}). Functions can't be sent to the "
            "browser as data; reference them inside a @component instead",
            code="J111",
        )
    if hasattr(value, "__iter__") and not isinstance(value, (bytes, bytearray)):
        return [_to_json_data_071(v, f"{where}[{i}]", browser=browser) for i, v in enumerate(value)]
    raise JongoError(f"{where} ({type(value).__name__}) can't be sent to the browser; convert it to dict/list/str",
                     code="J111")


@dataclasses.dataclass
class _Point:
    x: int
    y: object


class _HasToDict:
    def __init__(self, data):
        self.data = data

    def to_dict(self):
        return self.data


def _random_value(rng, depth=0):
    leaves = [
        lambda: rng.choice(["", "a", "$v", "$$v", "\xe9", "\ud800"]),
        lambda: rng.randint(-5, 5),
        lambda: rng.choice([0.5, -0.0, float("inf"), float("nan")]),
        lambda: rng.choice([True, False, None]),
        lambda: decimal.Decimal(rng.choice(["1.5", "NaN", "-Infinity"])),
        lambda: datetime.date(2026, 1, rng.randint(1, 28)),
        lambda: uuid.UUID(int=rng.getrandbits(128)),
        lambda: rng.choice([print, len, lambda: 1]),           # J111: a function
        lambda: rng.choice([b"x", bytearray(b"y"), object()]),  # J111: can't be sent
    ]
    if depth > 3 or rng.random() < 0.4:
        return rng.choice(leaves)()
    shape = rng.randrange(7)
    items = [_random_value(rng, depth + 1) for _ in range(rng.randrange(4))]
    if shape == 0:
        return items
    if shape == 1:
        return tuple(items)
    if shape == 2:  # keys that collide as JSON strings (1 and "1", "$v" and "$$v" escaped) are J111
        keys = [rng.choice(["a", "b", 1, "1", 2.5, None, "None", "$v", "$$v", (1, 2)]) for _ in items]
        return dict(zip(keys, items))
    if shape == 3:
        return _HasToDict({"k": items})
    if shape == 4:
        return _Point(1, items)
    if shape == 5:
        return vdom.State(items)
    return iter(items)


def _outcome(fn, value, browser):
    try:
        return ("ok", repr(fn(value, "data", browser=browser)))
    except JongoError as exc:
        return ("err", exc.code, str(exc))


@pytest.mark.parametrize("seed", range(5))
def test_to_json_data_matches_0_7_1_including_messages(seed):
    rng = random.Random(seed)
    for _ in range(400):
        state = rng.getstate()
        value = _random_value(rng)
        browser = rng.random() < 0.5
        rng.setstate(state)
        twin = _random_value(rng)  # the same value again: an iterator is consumed by the first call
        rng.random()
        assert _outcome(vdom.to_json_data, value, browser) == _outcome(_to_json_data_071, twin, browser)


def test_where_names_the_full_path():
    with pytest.raises(JongoError) as caught:
        vdom.to_json_data({"rows": [{"ok": 1}, {"fn": print}]}, "props")
    assert str(caught.value).startswith("props['rows'][1]['fn'] is a function ('print')")
    with pytest.raises(JongoError) as caught:
        vdom.to_json_data({"a": {1: 1, "1": 2}})
    assert str(caught.value) == "value['a']: dict keys collide as the JSON string '1'"


def test_keys_are_not_repr_d_unless_an_error_needs_them():
    calls = []

    class Key(str):
        def __repr__(self):
            calls.append(1)
            return "Key()"

    assert vdom.to_json_data({Key("a"): [1, 2]}) == {"a": [1, 2]}
    assert calls == []


# ------------------------------------------------------------ _escape_key's pre-check --


def test_escape_key_matches_the_regex_on_every_shape():
    """The "$" slice test only skips the regex; the answers, traps included, stay the same."""
    shapes = ["", "v", "$", "$v", "$$v", "$$$v", "$v\n", "$$v\n", "$v\n\n", "$V", "$vv", "a$v", " $v", "$\nv",
              "$v", "$v ", "$$", "key", "\xe9$v"]
    rng = random.Random(80)
    alphabet = "$v\n a"
    shapes += ["".join(rng.choice(alphabet) for _ in range(rng.randrange(6))) for _ in range(2000)]
    for key in shapes:
        expected = "$" + key if re.match(r"^\$+v$", key) else key
        assert vdom._escape_key(key) == expected, key
    assert vdom._escape_key("$v\n") == "$$v\n"  # `$` accepts one trailing newline: kept as it was
