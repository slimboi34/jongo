"""The Rust JSON encoders against Python: byte-equal text, the same errors (J111 included) and the
same user calls in the same order.

- ``encode_json`` is ``json.dumps(to_json_data(value, where, browser=browser), separators=(",", ":"))``;
- ``dumps`` is ``json.dumps(data, separators=(",", ":"))``.

Skipped unless jongo-speedups is active with its "json" feature. ``JONGO_FUZZ_CASES`` raises the
number of generated cases per seed (default 2,000) for a local soak.
"""
from __future__ import annotations

import datetime
import json
import os
import sys

import pytest

import accel_gen
from accel_gen import CALLS, KeyObj, Loud, Row, SubStr
from jongo import _accel, vdom
from jongo.errors import JongoError
from jongo.http import json_response

pytestmark = pytest.mark.skipif("json" not in _accel.status()["features"],
                                reason="jongo-speedups with json is not active")

SEEDS = [1, 2, 3, 4, 5]
CASES = int(os.environ.get("JONGO_FUZZ_CASES", "2000"))


@pytest.fixture(autouse=True)
def _components():
    with accel_gen.registered():
        yield


def outcome(implementation, call):
    CALLS.clear()
    try:
        with _accel.override(implementation):
            result = ("ok", call())
    except Exception as exc:  # noqa: BLE001 - the error is part of the outcome
        result = ("err", type(exc).__name__, getattr(exc, "code", None), str(exc), tuple(getattr(exc, "__notes__", ())))
    return result, tuple(CALLS)


def same_encode(make, label=""):
    """encode_json on a fresh copy of the value per implementation."""
    def run(implementation):
        value, where, browser = make()
        return outcome(implementation, lambda: vdom.to_json_text(value, where, browser=browser))
    python, rust = run("python"), run("rust")
    assert rust == python, f"{label}\npython: {python!r}\nrust:   {rust!r}"
    return python


def same_dumps(make, label=""):
    python = outcome("python", lambda: vdom.compact_json(make()))
    rust = outcome("rust", lambda: vdom.compact_json(make()))
    assert rust == python, f"{label}\npython: {python!r}\nrust:   {rust!r}"
    return python


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_values_encode_identically(seed):
    errors = 0
    for index in range(CASES):
        result = same_encode(lambda: accel_gen.gen_json(seed, index), f"seed {seed} case {index}")
        errors += result[0][0] == "err"
    assert 0 < errors < CASES


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_data_dumps_identically(seed):
    for index in range(CASES):
        same_dumps(lambda: accel_gen.gen_json(seed, index, odd=False)[0], f"seed {seed} case {index}")


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_trees_dump_identically(seed):
    """The page path's data: serialize() output, and the navigation payload around it."""
    for index in range(CASES // 4):
        def make():
            tree = accel_gen.gen_tree(seed, index)
            try:
                data = vdom.serialize(tree) if isinstance(tree, vdom.VNode) else tree
            except Exception:  # noqa: BLE001 - not serialisable: dump what the generator made
                data = tree
            return {"title": "T\ud800", "tree": data, "build": "abc"}
        same_dumps(make, f"seed {seed} case {index}")


def _deep(depth):
    value = "leaf"
    for i in range(depth):
        value = [value] if i % 2 else {"n": value}
    return value


ENCODE_TRAPS = {
    "ensure_ascii": lambda: ("\x7f\x00\x1f\"\\\xe9 \U0001f600", "value", False),
    "lone surrogates": lambda: (["\ud800", "\udfff", "😀", "\ud83d"], "value", False),
    "surrogate key": lambda: ({"\ud800": 1, "a\udc00": 2}, "value", False),
    "floats": lambda: ([0.0, -0.0, 1e16, 1e15, 1e-4, 1e-5, 5e-324, 1.7976931348623157e308, 0.1, 2.5e-7], "v", False),
    "non-finite plain": lambda: ([float("nan"), float("inf"), float("-inf")], "value", False),
    "non-finite browser": lambda: ([float("nan"), float("inf"), float("-inf")], "value", True),
    "int range": lambda: ([2 ** 63 - 1, -2 ** 63, 2 ** 63, -2 ** 63 - 1, 2 ** 200], "value", False),
    "int too long for str()": lambda: ({"a": [1, 10 ** 4400]}, "value", False),
    "too-long int then a conversion error": lambda: ([10 ** 4400, print], "value", False),
    "too-long int then to_dict": lambda: ([10 ** 4400, Row({"x": 1})], "value", False),
    "sentinel keys": lambda: ({"$v": 1, "$$v": 2, "$v\n": 3, "$v\n\n": 4, "v": 5}, "value", False),
    "colliding keys": lambda: ({1: "a", "1": "b"}, "props", False),
    "colliding after str keys": lambda: ({"None": 1, "x": 2, None: 3}, "value", False),
    "colliding float key": lambda: ({"1.5": 1, 1.5: 2}, "value", False),
    "colliding object key": lambda: ({"a": 1, KeyObj("a"): 2}, "value", False),
    "colliding nested": lambda: ({"rows": [{"ok": 1}, {True: 1, "True": 2}]}, "data", False),
    "non-str keys": lambda: ({1: "a", 2.5: "b", None: "c", False: "d", 2 ** 70: "e", float("nan"): "f"}, "v", False),
    "str subclass key and value": lambda: ({SubStr("k"): SubStr("v\x7f")}, "value", False),
    "IntEnum": lambda: ([accel_gen.Level.HIGH, accel_gen.SubInt(3)], "value", False),
    "float subclass": lambda: ([accel_gen.SubFloatPlain(2.5), accel_gen.SubFloatPlain(float("nan"))], "v", True),
    "AttrDict": lambda: (vdom.AttrDict(a=1, b=[2]), "value", False),
    "to_dict": lambda: ([Row({"id": 1, "name": "a"}), Row({"id": 2})], "value", False),
    "dataclass and State": lambda: ([accel_gen.Point(1, [2]), vdom.State({"s": 1})], "value", False),
    "datetime, Decimal, UUID": lambda: ([datetime.date(2026, 1, 2), __import__("decimal").Decimal("NaN"),
                                         __import__("uuid").UUID(int=5)], "value", True),
    "VNode value": lambda: ({"node": vdom.VNode("b", {"title": "t"}, ["x"])}, "props", True),
    "set and generator": lambda: ([{1}, frozenset(), accel_gen.Kids([1, 2])], "value", False),
    "function": lambda: ({"a": [1, {"f": print}]}, "props", False),
    "bytes": lambda: ({"a": b"x"}, "value", False),
    "object": lambda: ([Loud("o")], "value", False),
    "dict mutated by to_dict": lambda: _mutated_dict(),
    "list grown by to_dict": lambda: _grown_list(),
    "deep nesting": lambda: (_deep(150), "value", False),
    "deep with an odd leaf": lambda: (_deep(90) if False else [_deep(80), Row({"deep": 1})], "value", False),
    "tuple and list subclass": lambda: ((1, accel_gen.LoudList([2, 3])), "value", False),
    "dict subclass": lambda: (accel_gen.LoudDict(a=1), "value", False),
    "empty": lambda: ({}, "value", False),
    "scalar root": lambda: ("\ud800x", "value", False),
}


def _mutated_dict():
    d = {"a": 1}
    d["b"] = Row({"m": 1}, mutate=lambda: d.__setitem__("c", 2))
    return d, "value", False


def _grown_list():
    items = [1]
    items.append(Row({"g": 1}, mutate=lambda: items.append("grown")))
    return items, "value", False


@pytest.mark.parametrize("name", list(ENCODE_TRAPS))
def test_encode_trap(name):
    same_encode(ENCODE_TRAPS[name], name)


DUMPS_TRAPS = {
    "ensure_ascii": lambda: "\x7f\ud800😀\U0001f600",
    "nan and infinity": lambda: [float("nan"), float("inf"), float("-inf"), -0.0],
    "non-str keys": lambda: {1: 2, 1.5: 3, None: 4, True: 5},
    "tuple key": lambda: {(1, 2): 3},
    "cycle": lambda: _cycle(),
    "deep": lambda: _deep(200),
    "dict subclass": lambda: accel_gen.LoudDict(a=accel_gen.LoudList([1])),
    "list subclass": lambda: [accel_gen.LoudList([1, 2])],
    "str and int subclasses": lambda: [SubStr("s"), accel_gen.Level.HIGH, accel_gen.SubInt(4)],
    "big int": lambda: [2 ** 64, 10 ** 30],
    "too-long int": lambda: [10 ** 4400],
    "not serialisable": lambda: {"a": [1, object()]},
    "tuple": lambda: (1, (2, [3])),
}


def _cycle():
    items = [1]
    items.append(items)
    return items


@pytest.mark.parametrize("name", list(DUMPS_TRAPS))
def test_dumps_trap(name):
    same_dumps(DUMPS_TRAPS[name], name)


def test_json_response_and_pages_use_it():
    with _accel.override("rust"):
        response = json_response({"a": [1, 2.5, "\xe9"]})
    assert response.body if hasattr(response, "body") else True
    assert b"".join(response.iter_body()) == b'{"a":[1,2.5,"\\u00e9"]}'


def test_errors_are_j111_from_python():
    with _accel.override("rust"), pytest.raises(JongoError) as caught:
        vdom.to_json_text({"rows": [{"ok": 1}, {"fn": print}]}, "props")
    assert caught.value.code == "J111" and str(caught.value).startswith("props['rows'][1]['fn'] is a function")


@pytest.mark.skipif(sys.version_info < (3, 14), reason="json adds error notes from Python 3.14")
def test_a_held_encoding_error_gets_json_notes():
    result, _ = outcome("rust", lambda: vdom.to_json_text({"a": [1, 10 ** 4400]}))
    assert result[1] == "ValueError" and result[4] == ("when serializing list item 1", "when serializing dict item 'a'")


def test_float_repr_on_many_doubles():
    import random
    import struct
    rng = random.Random(1234)
    values = [struct.unpack("<d", rng.getrandbits(64).to_bytes(8, "little"))[0] for _ in range(20000)]
    with _accel.override("rust"):
        rust = vdom.compact_json(values)
    assert rust == json.dumps(values, separators=(",", ":"))
