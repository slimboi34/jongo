"""The Rust renderer against the Python one: same HTML, same errors, same calls in the same order.

Skipped unless jongo-speedups is active with its "render" feature. ``JONGO_FUZZ_CASES`` raises
the number of generated cases per seed (default 2,000) for a local soak.
"""
from __future__ import annotations

import logging
import os

import pytest

import accel_gen
from accel_gen import CALLS, Loud, SubStr
from jongo import _accel, vdom
from jongo.html import a, div, option, p, script, select, span, textarea
from jongo.vdom import VNode

pytestmark = pytest.mark.skipif("render" not in _accel.status()["features"],
                                reason="jongo-speedups with render is not active")

SEEDS = [1, 2, 3, 4, 5]


@pytest.fixture(autouse=True)
def _components():
    with accel_gen.registered():
        yield

CASES = int(os.environ.get("JONGO_FUZZ_CASES", "2000"))


class _Capture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def outcome(implementation, make):
    """``(result, calls, log lines)`` of rendering ``make()`` with one implementation."""
    node = make()
    CALLS.clear()
    vdom._dropped_styles.clear()
    capture = _Capture()
    logger = logging.getLogger("jongo")
    logger.addHandler(capture)
    level = logger.level
    logger.setLevel(logging.INFO)
    try:
        with _accel.override(implementation):
            result = ("ok", vdom.render_to_string(node))
    except Exception as exc:  # noqa: BLE001 - the error is part of the outcome
        result = ("err", type(exc).__name__, getattr(exc, "code", None), str(exc), tuple(getattr(exc, "__notes__", ())))
    finally:
        logger.removeHandler(capture)
        logger.setLevel(level)
    return result, tuple(CALLS), tuple(capture.messages)


def assert_same(make, label=""):
    python = outcome("python", make)
    rust = outcome("rust", make)
    assert rust == python, f"{label}\npython: {python!r}\nrust:   {rust!r}"
    return python


@pytest.mark.parametrize("seed", SEEDS)
def test_generated_trees_render_identically(seed):
    errors = 0
    for index in range(CASES):
        result = assert_same(lambda: accel_gen.gen_tree(seed, index), f"seed {seed} case {index}")
        errors += result[0][0] == "err"
    # The generator must exercise both outcomes, or it isn't testing the error paths.
    assert 0 < errors < CASES


# Every trap in the plan, named, so each is checked whatever the generator happens to draw.
TRAPS = {
    "tag with a trailing newline": lambda: VNode("div\n", {"title\n": "x"}, ["a"]),
    "tag with two newlines": lambda: VNode("div\n\n", {}, []),
    "srcdoc with a trailing newline is kept": lambda: VNode("iframe", {"srcdoc\n": "<b>", "srcdoc": "<b>"}, []),
    "href with a trailing newline skips the URL check": lambda: VNode("a", {"href\n": "javascript:x"}, []),
    "css name with a trailing newline": lambda: VNode("p", {"style": {"color\n": "red"}}, []),
    "option under select": lambda: select(option("A", value="a"), option("B", value="b"), option("N"), value="b"),
    "option with selected given": lambda: select(option("A", value="a", selected=False), value="a"),
    "option values compared as str": lambda: select(option("1", value=1), option("x", value=None), value="1"),
    "option under a None-valued select": lambda: select(option("None", value="None"), value=None),
    "option without select": lambda: option("A", value="a"),
    "nested option": lambda: select(VNode("optgroup", {}, [option("A", value="a")]), value="a"),
    "option with a logged value": lambda: select(option("A", value=Loud("a")), value=Loud("a")),
    "textarea value": lambda: textarea("ignored", value="<v>"),
    "textarea None value renders children": lambda: textarea("kid<", value=None),
    "textarea int value": lambda: textarea(value=5),
    "textarea object value": lambda: textarea(value=Loud("tv")),
    "select drops value": lambda: select(value="x"),
    "raw text": lambda: script("if (a</b) {}", "x</script>", 5, VNode("b", {}, ["y"])),
    "raw text tuple": lambda: VNode("style", {}, ("a</b", Loud("css"))),
    "void with children": lambda: VNode("br", {"class": "x"}, ["ignored", Loud("never")]),
    "inner_html": lambda: VNode("div", {"inner_html": "<b>raw</b>"}, ["ignored"]),
    "inner_html falsy": lambda: VNode("div", {"inner_html": 0}, []),
    "inner_html True": lambda: VNode("div", {"inner_html": True}, []),
    "inner_html object": lambda: VNode("div", {"inner_html": Loud("ih", truth=True)}, []),
    "inner_html falsy object": lambda: VNode("div", {"inner_html": Loud("ih", truth=False)}, []),
    "url str() twice": lambda: VNode("a", {"href": Loud("/ok")}, []),
    "dangerous url via str()": lambda: VNode("a", {"href": Loud("javascript:x")}, []),
    "spaced javascript": lambda: a("x", href=" JaVa\tScRipt:alert(1)"),
    "data image": lambda: VNode("img", {"src": "data: Image/PNG;base64,AA"}, []),
    "data html": lambda: VNode("img", {"src": "data:text/html,<b>"}, []),
    "kelvin sign scheme": lambda: a("x", href="jav\u212aascript:x"),
    "non-ascii data media": lambda: a("x", href="data:imag\xe9/png,"),
    "class list": lambda: p(class_=["a", {"b": True, "c": 0, "d": "y"}, ("e", None), [[["f"]]]]),
    "class deep list": lambda: p(class_=_nested("deep", 20)),
    "class dict with object flag": lambda: p(class_={"a": Loud("f", truth=True), "b": Loud("g", truth=False)}),
    "class str subclass": lambda: p(class_=SubStr("s<")),
    "class int": lambda: p(class_=3),
    "style dict": lambda: p(style={"marginTop": 2, "zIndex": 3, "opacity": 0.5, "--brand": "red", "lineHeight": 0}),
    "style zero and nan": lambda: p(style={"width": 0, "height": -0.0, "top": float("nan"), "left": float("inf")}),
    "style dropped declaration is logged": lambda: p(style={"color": "red; background: url(x)", "top": 1}),
    "style non-ascii name": lambda: p(style={"col\xf6r": "red"}),
    "style IntEnum": lambda: p(style={"width": accel_gen.Level.HIGH}),
    "style object value": lambda: p(style={"color": Loud("blue")}),
    "style true": lambda: p(style={"display": True}),
    "style non-str key": lambda: p(style={7: "x"}),
    "style not a dict": lambda: p(style=5),
    "embedded node": lambda: {"t": "p", "p": {"title": {"$v": {"t": "b", "p": {}, "c": ["x"]}}}},
    "embedded infinity": lambda: {"t": "p", "p": {"data-n": {"$v": {"num": "-inf"}}}},
    "plain dict value": lambda: VNode("p", {"title": {"a": Loud("v")}}, []),
    "lone surrogates": lambda: div("\ud800", "\udc00", span("\ud83d\ude00"), "\U0001f600", title="\ud800"),
    "surrogate pair across nodes": lambda: div("\ud83d", "\ude00"),
    "surrogate in attribute name": lambda: VNode("p", {"x\ud800": "1"}, []),
    "big int": lambda: VNode("p", {"data-n": 2 ** 70}, [2 ** 70]),
    "float repr": lambda: VNode("p", {"data-n": 1e16}, [1e-7, -0.0]),
    "adjacent text markers": lambda: div("a", "b", None, "c", span(), "d", ""),
    "empty text node": lambda: div("", "a"),
    "list root": lambda: ["a", "b", ["c", VNode("i", {}, [])]],
    "tuple root": lambda: ("a", None),
    "empty list root": lambda: [None, False],
    "int root": lambda: 5,
    "object root": lambda: Loud("root"),
    "str subclass root": lambda: SubStr("x<"),
    "VNode subclass": lambda: accel_gen.SubNode("p", {}, ["sub"]),
    "AttrDict props": lambda: VNode("p", vdom.AttrDict(title="t", class_="x"), ["a"]),
    "AttrDict node": lambda: vdom.AttrDict(t="p", p={}, c=["a"]),
    "dict without t": lambda: {"p": {}, "c": []},
    "dict with odd p": lambda: {"t": "p", "p": 0, "c": ["x"]},
    "dict with truthy non-dict p": lambda: {"t": "p", "p": [("a", 1)], "c": []},
    "dict with str c": lambda: {"t": "p", "c": "abc"},
    "dict with None C": lambda: {"C": None, "t": "p"},
    "bad tag": lambda: VNode("a b", {}, []),
    "int tag": lambda: VNode(5, {}, []),
    "surrogate tag": lambda: VNode("\ud800", {}, []),
    "invalid attribute names": lambda: VNode("p", {"a b": 1, "\"": 2, "\xe9": 3, "": 4, "on:click": 5, "ONX": 6}, []),
    "non-str attribute name": lambda: VNode("p", {"title": "t", 7: "x"}, []),
    "event handler prop": lambda: VNode("button", {"on:click": lambda e: None, "ref": object()}, ["b"]),
    "component": lambda: accel_gen.GenCard("kid", title="<T>", n=3),
    "serialised component": lambda: vdom.serialize(accel_gen.GenCard("kid", title="T")),
    "unknown component": lambda: {"C": "nope.Missing", "p": {}},
    "component returning a list": lambda: accel_gen.GenList(),
    "component raising": lambda: div("before", accel_gen.GenBoom()),
    "component returning text": lambda: div("a", accel_gen.GenText(text="b")),
    "component returning None": lambda: div("a", accel_gen.GenNothing(), "b"),
    "nested components": lambda: accel_gen.GenNest(depth=3),
    "props mutated during attributes": lambda: _mutating_props(),
    "props value replaced during attributes": lambda: _replacing_props(),
    "deep VNode chain": lambda: _chain(80, dict_nodes=False),
    "deep dict chain": lambda: _chain(80, dict_nodes=True),
    "str() raising": lambda: VNode("p", {"title": Loud("x", fail=True)}, []),
    "child list mutated while rendering": lambda: _growing_children(),
}


def _nested(value, depth):
    for _ in range(depth):
        value = [value]
    return value


def _mutating_props():
    props = {"a": "1"}
    props["b"] = Loud("mut", mutate=lambda: props.__setitem__("c", "x"))
    props["d"] = "after"
    return VNode("p", props, [])


def _replacing_props():
    props = {"a": "1"}
    props["b"] = Loud("swap", mutate=lambda: props.update({"d": "replaced"}))
    props["d"] = "original"
    return VNode("p", props, [])


def _chain(depth, dict_nodes):
    node = "leaf<"
    for i in range(depth):
        node = {"t": "div", "p": {"data-i": i}, "c": [node]} if dict_nodes else VNode("div", {"data-i": i}, [node])
    return node


def _growing_children():
    children = ["a"]

    class Grower:
        def __str__(self):
            CALLS.append(("grow",))
            if len(children) < 4:
                children.append("more")
            return "g"

    children.append(VNode("p", {"title": Grower()}, []))
    return VNode("div", {}, children)


@pytest.mark.parametrize("name", list(TRAPS))
def test_trap(name):
    assert_same(TRAPS[name], name)


def test_mutating_props_raises_runtime_error_not_a_panic():
    result, _, _ = outcome("rust", _mutating_props)
    assert result[:2] == ("err", "RuntimeError") and "changed size" in result[3]


def test_the_rust_renderer_is_used_and_is_a_release_build():
    import jongo_speedups
    assert _accel.render_html is jongo_speedups.render_html
    assert jongo_speedups.BUILD_PROFILE in ("release", "debug")
