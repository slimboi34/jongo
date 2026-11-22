"""Seeded generators for the accelerator's differential tests.

CI installs only pytest, so these are plain ``random.Random`` generators, not Hypothesis. Each
case is built from its own seed, twice (once per implementation), so stateful values (objects
that log their calls or mutate a dict) start fresh for each run.

The generators deliberately produce the traps both implementations must agree on:

- ``$`` in the tag, attribute and CSS name regexes accepting one trailing ``\\n``;
- ``<option>`` under a ``<select value>``, ``<textarea value>``, ``<script>``/``<style>``
  raw text, void tags with children, ``inner_html``;
- dangerous URLs (``javascript:``, spaced and mixed case, ``data:``), a non-ASCII scheme, and
  values whose ``__str__`` runs twice for a URL attribute;
- class lists and dicts, style dicts with dropped declarations, non-ASCII property names,
  unitless properties, ``--custom`` names;
- str/int/float subclasses, objects with logged ``__str__``/``__bool__``/``__repr__``, lone
  surrogates (and an adjacent high + low pair), big ints;
- components (live and serialised), unknown components, components returning a list,
  raising, or another component;
- dicts mutated while their attributes are rendered, trees deeper than the Rust walk's cap.

``CALLS`` records every user-visible call, so a test can compare the order and count of calls
as well as the result.
"""
from __future__ import annotations

import enum
import random

from jongo import vdom
from jongo.vdom import AttrDict, VNode, component

#: Every user-visible call made while rendering, in order.
CALLS: list = []


class Loud:
    """An object whose ``__str__``, ``__repr__`` and ``__bool__`` are recorded."""

    def __init__(self, text, truth=True, fail=False, mutate=None):
        self.text, self.truth, self.fail, self.mutate = text, truth, fail, mutate

    def __str__(self):
        CALLS.append(("str", self.text))
        if self.mutate is not None:
            self.mutate()
        if self.fail:
            raise ValueError(f"str of {self.text!r} failed")
        return self.text

    def __repr__(self):
        CALLS.append(("repr", self.text))
        return f"Loud({self.text!r})"

    def __bool__(self):
        CALLS.append(("bool", self.text))
        return self.truth


class SubStr(str):
    """A str subclass with nothing overridden (exact-type checks must still send it to Python)."""


class LoudStr(str):
    def __str__(self):
        CALLS.append(("LoudStr.str", str.__str__(self)))
        return str.__str__(self) + "!"

    def __bool__(self):
        CALLS.append(("LoudStr.bool", str.__str__(self)))
        return True


class Level(enum.IntEnum):
    LOW = 0
    HIGH = 3


class SubFloat(float):
    def __str__(self):
        CALLS.append(("SubFloat.str", float(self)))
        return "subfloat"


class SubNode(VNode):
    __slots__ = ()


class Kids:
    """An iterable of children that isn't a list or tuple (with a repr that has no address in it,
    since the two runs of a case build separate objects)."""

    def __init__(self, items):
        self.items = items

    def __iter__(self):
        CALLS.append(("iter", len(self.items)))
        return iter(self.items)

    def __repr__(self):
        return f"Kids({len(self.items)})"


@component
def GenCard(title="", n=0, children=None):
    CALLS.append(("GenCard", str(title)))
    return vdom.Tag("section")(vdom.Tag("h2")(title), *(children or []), class_=["card", {"big": n > 2}])


@component
def GenText(text=""):
    CALLS.append(("GenText", text))
    return text


@component
def GenNothing():
    CALLS.append(("GenNothing",))
    return None


@component
def GenList():
    return [vdom.Tag("div")("a")]  # J110


@component
def GenBoom():
    CALLS.append(("GenBoom",))
    raise ValueError("boom")


@component
def GenNest(depth=0):
    CALLS.append(("GenNest", depth))
    return vdom.Tag("i")(GenNest(depth=depth - 1)) if depth > 0 else vdom.Tag("b")("end")


@component
def GenSelect(value=None, children=None):
    return vdom.Tag("select")(*(children or []), value=value)


# The registry is global by id, and every app's browser bundle compiles every registered
# component; these exist only for rendering on the server, so they are registered only while a
# test uses them (see registered()).
GEN_COMPONENTS = {cid: comp for cid, comp in vdom.COMPONENTS.items() if cid.startswith(f"{__name__}.")}
for _cid in GEN_COMPONENTS:
    del vdom.COMPONENTS[_cid]


class registered:
    """``with registered():`` puts this module's components in the registry for the duration."""

    def __enter__(self):
        vdom.COMPONENTS.update(GEN_COMPONENTS)
        return self

    def __exit__(self, *exc):
        for cid in GEN_COMPONENTS:
            vdom.COMPONENTS.pop(cid, None)


TAGS = ["div", "span", "p", "a", "ul", "li", "b", "section", "td"]
SPECIAL_TAGS = ["option", "select", "optgroup", "textarea", "script", "style", "br", "img", "input", "hr", "Option",
                "SCRIPT", "TextArea"]
TRAP_TAGS = ["div\n", "DIV", "my-el", "x1", "br\n", "script\n"]
BAD_TAGS = ["1a", "a b", "", "div\n\n", "dív", "\ud800", "a>b", 5, None, b"div"]

NAMES = ["id", "title", "class", "style", "href", "src", "value", "selected", "checked", "data-x", "aria-label",
         "xlink:href", "formaction", "poster", "Data", "HREF", "name", "for"]
TRAP_NAMES = ["on:click", "onclick", "ONLOAD", "oN", "ref", "inner_html", "srcdoc", "SRCDOC", "srcdoc\n", "title\n",
              "href\n", "a b", "\"q", "é", "", "x\ud800", "_x", ":y", "-z", "a\n\n"]
URLS = ["/ok?a=1&b=2", "https://x.test/p", "javascript:alert(1)", " JaVa\tScRipt:x", "vbscript:x",
        "data:image/png;base64,AA", "data:text/html,<b>", "data: Image/GIF,x", "data:image/svg+xml,<svg>",
        "jav\u212aascript:x", "data:imagé/png,", "mailto:x@y", "\x01javascript:x", "java\nscript:x", "data:",
        "data:image/pngx,", ":", "x:\ud800"]
STRINGS = ["", "plain", "<&>\"'", "\ud800x", "é€", "a\nb", "\ud83d", "\ude00", "</script>", "a</b", "   "]
STYLE_KEYS = ["color", "marginTop", "zIndex", "opacity", "--brand", "--Brand_X", "font_size", "backgroundColor",
              "colör", "color\n", "WebkitX", "a1B", "lineHeight", "-moz-x", "--a b", "1x", "Z"]


def _text(rng):
    return rng.choice(STRINGS + ["hello", "world", "x"])


def _scalar(rng):
    return rng.choice([None, False, True, 0, 7, -3, 2 ** 70, 1.5, -0.0, 0.0, float("nan"), float("inf"), 1e16, 1e-7])


def _odd(rng):
    """Values that must go to Python: subclasses and objects."""
    return rng.choice([
        lambda: Loud("odd"), lambda: Loud("", truth=False), lambda: Loud("javascript:x"), lambda: SubStr("sub<"),
        lambda: LoudStr("ls"), lambda: Level.HIGH, lambda: Level.LOW, lambda: SubFloat(2.5),
        lambda: Loud("boom", fail=rng.random() < 0.3), lambda: [1, "a"], lambda: {"a": 1}, lambda: (1,), lambda: b"bytes",
        lambda: AttrDict(a=1), lambda: {"$v": {"num": "inf"}}, lambda: {"$v": {"num": "nan"}},
        lambda: {"$v": {"t": "em", "p": {}, "c": ["x"]}}, lambda: {"$v": {"C": "nope.Missing"}},
        lambda: {"$v": 1, "b": 2}, lambda: VNode("u", {}, ["v"]),
    ])()


def gen_value(rng, name=""):
    if name == "class" and rng.random() < 0.8:
        return gen_class(rng, 0)
    if name == "style" and rng.random() < 0.8:
        return gen_style(rng)
    r = rng.random()
    if r < 0.3:
        return _text(rng)
    if r < 0.5:
        return rng.choice(URLS)
    if r < 0.75:
        return _scalar(rng)
    return _odd(rng)


def gen_class(rng, depth):
    r = rng.random()
    if depth > 3 or r < 0.3:
        return rng.choice(["btn", "", "a b", "x<y", None, True, False, 3, 1.5, "\ud800"] + [SubStr("s"), Loud("lc")])
    if r < 0.55:
        items = [gen_class(rng, depth + 1) for _ in range(rng.randrange(4))]
        return items if rng.random() < 0.7 else tuple(items)
    if r < 0.85:
        keys = ["on", "off", "", "x<", "é"] + ([5] if rng.random() < 0.1 else [])
        flags = [True, False, None, 0, 1, "", "y", 0.0, Loud("flag", truth=rng.random() < 0.5)]
        d = {rng.choice(keys): rng.choice(flags) for _ in range(rng.randrange(4))}
        return AttrDict(d) if rng.random() < 0.15 else d
    if r < 0.9:  # nested past the Rust walk's class depth
        value = "deep"
        for _ in range(rng.randrange(15, 22)):
            value = [value]
        return value
    return _odd(rng)


def gen_style(rng):
    r = rng.random()
    if r < 0.2:
        return rng.choice(["color: red", "", "a;b", "\ud800"])
    if r < 0.9:
        values = [None, False, True, "red", "red; x", "url(a)", "'q", "é", "a(b", "{", 0, 3, -2, 1.5, 0.0, -0.0,
                  float("nan"), float("inf"), Level.HIGH, Loud("blue"), "\ud800", "x\\y", 2 ** 70]
        d = {rng.choice(STYLE_KEYS): rng.choice(values) for _ in range(rng.randrange(5))}
        if rng.random() < 0.02:
            d[7] = "x"  # a non-str key: Python's css_property raises
        return AttrDict(d) if rng.random() < 0.15 else d
    return _odd(rng)


def gen_props(rng, tag):
    props = {}
    for _ in range(rng.randrange(5)):
        name = rng.choice(NAMES) if rng.random() < 0.75 else rng.choice(TRAP_NAMES)
        props[name] = gen_value(rng, name)
    if isinstance(tag, str) and tag.lower() in ("select", "option", "textarea") and rng.random() < 0.7:
        props["value"] = rng.choice(["a", "b", 1, "1", None, 1.0, True, "True", Loud("a"), "\ud800", 2 ** 70])
    if rng.random() < 0.03:
        props["inner_html"] = rng.choice(["<b>raw</b>", "", None, False, True, 0, 2.5, Loud("ih"), "\ud800"])
    if rng.random() < 0.01:
        props[7] = "int key"  # Python's _attr_verdict raises on a non-str name
    if rng.random() < 0.015:
        # A value whose __str__ adds a key to this very dict: RuntimeError on the next step.
        props["zz"] = Loud("mutator", mutate=lambda: props.__setitem__(f"k{len(props)}", "x"))
    if rng.random() < 0.02:
        props["zz"] = Loud("swapper", mutate=lambda: props.update({"id": "changed"}))  # same size: no error
    return props


def gen_leaf(rng):
    r = rng.random()
    if r < 0.55:
        return _text(rng)
    if r < 0.7:
        return rng.choice([None, True, False])
    if r < 0.85:
        return _scalar(rng)
    return rng.choice([lambda: Loud("leaf"), lambda: SubStr("sub&"), lambda: LoudStr("lsl"), lambda: Level.HIGH,
                       lambda: SubFloat(1.0), lambda: Loud("bad", fail=True), lambda: b"b"])()


def gen_children(rng, depth, tag):
    count = rng.randrange(5)
    if isinstance(tag, str) and tag.lower() == "select":
        kids = [VNode("option", {"value": rng.choice(["a", "b", 1, "1", None])}, [rng.choice(["A", "B"])])
                for _ in range(count)]
        if rng.random() < 0.3:
            kids.append(VNode("optgroup", {}, [VNode("option", {"value": "a"}, ["deep"])]))
        return kids
    kids = [gen_node(rng, depth + 1) for _ in range(count)]
    r = rng.random()
    if r < 0.1:
        return tuple(kids)
    if r < 0.13:
        return rng.choice([None, "abc", Loud("kids"), [[kids]], Kids(kids)])
    return kids


def gen_element(rng, depth, as_dict):
    r = rng.random()
    if r < 0.6:
        tag = rng.choice(TAGS)
    elif r < 0.85:
        tag = rng.choice(SPECIAL_TAGS)
    elif r < 0.98:
        tag = rng.choice(TRAP_TAGS)
    else:
        tag = rng.choice(BAD_TAGS)
    props = gen_props(rng, tag)
    children = gen_children(rng, depth, tag)
    if not as_dict:
        node_type = SubNode if rng.random() < 0.03 else VNode
        node = node_type(tag, props, children)
        if rng.random() < 0.02:
            node.props = rng.choice([None, AttrDict(props), [("a", 1)]])
        return node
    node = {"t": tag, "p": props, "c": children}
    r = rng.random()
    if r < 0.015:
        del node["t"]  # KeyError
    elif r < 0.06:
        del node["p"]
    elif r < 0.09:
        del node["c"]
    elif r < 0.12:
        node["p"] = rng.choice([None, 0, [], "", AttrDict(props), [("a", 1)]])
    elif r < 0.14:
        node["C"] = None  # a None component id renders as an element
    if rng.random() < 0.03:
        node = AttrDict(node)
    return node


def gen_component(rng, depth, as_dict):
    name, props = rng.choice([
        ("GenCard", {"title": rng.choice(["T", "<t>", "\ud800"]), "n": rng.randrange(5)}),
        ("GenText", {"text": rng.choice(["txt", "<x>", ""])}),
        ("GenNothing", {}),
        ("GenList", {}),
        ("GenBoom", {}),
        ("GenNest", {"depth": rng.randrange(4)}),
        ("GenSelect", {"value": rng.choice(["a", 1, None])}),
    ])
    comp = GEN_COMPONENTS[f"{__name__}.{name}"]
    children = [gen_node(rng, depth + 1) for _ in range(rng.randrange(3))] if name in ("GenCard", "GenSelect") else []
    if name == "GenSelect":
        children = [VNode("option", {"value": v}, [str(v)]) for v in ("a", 1, "b")]
    if not as_dict:
        return VNode(comp, props, children)
    try:
        data = vdom.serialize(VNode(comp, props, children))
    except Exception:  # noqa: BLE001 - children the wire can't carry: fall back to a live node
        return VNode(comp, props, children)
    if rng.random() < 0.05:
        data["C"] = "nope.Missing"  # J113
    return data


def gen_node(rng, depth=0):
    if depth > 5 or rng.random() < 0.25:
        return gen_leaf(rng)
    r = rng.random()
    if r < 0.45:
        return gen_element(rng, depth, as_dict=False)
    if r < 0.8:
        return gen_element(rng, depth, as_dict=True)
    if r < 0.88:
        return gen_component(rng, depth, as_dict=rng.random() < 0.5)
    if r < 0.93:
        kids = [gen_node(rng, depth + 1) for _ in range(rng.randrange(4))]
        return kids if rng.random() < 0.6 else tuple(kids)
    if r < 0.97:  # a chain past the Rust walk's depth cap
        node = gen_leaf(rng)
        dict_chain = rng.random() < 0.5
        for _ in range(rng.randrange(60, 75)):
            node = {"t": "div", "p": {}, "c": [node]} if dict_chain else VNode("div", {}, [node])
        return node
    return gen_leaf(rng)


def gen_tree(seed, index):
    """The root of render case ``index`` under ``seed``: a live tree, or the data serialize() makes
    of one, or raw data with anything in it."""
    rng = random.Random(f"render:{seed}:{index}")
    root = gen_node(rng)
    if rng.random() < 0.3 and isinstance(root, VNode):
        try:
            return vdom.serialize(root)
        except Exception:  # noqa: BLE001 - handlers and refs can't be serialised; keep the live tree
            return root
    return root
