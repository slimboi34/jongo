"""The virtual DOM shared by the server renderer and the browser runtime.

A page is a tree of VNodes. On the server the tree renders to an HTML string, and
the same tree is serialised to JSON so the browser can hydrate it with the
compiled components. Every rule here (prop names, class lists, style dicts) is
mirrored exactly in ``compiler/runtime.js``.
"""
from __future__ import annotations

import contextvars
import dataclasses
import datetime
import decimal
import functools
import html as _html
import inspect
import json
import logging
import math
import re
import sys
import uuid

from . import _accel
from .errors import JongoError

VOID_TAGS = frozenset("area base br col embed hr img input link meta source track wbr".split())
RAW_TEXT_TAGS = frozenset(("script", "style"))
# Tag and attribute names are written into markup unescaped, so they must be validated
# (a crafted name would otherwise inject attributes/handlers). URL attributes get their
# scheme checked so attacker-supplied values can't smuggle in javascript:.
_VALID_TAG = re.compile(r"^[A-Za-z][A-Za-z0-9-]*$")
#: tag -> lower-cased tag, for tags already checked against _VALID_TAG
# tag -> (lowercased name, "<tag", "</tag>"). Building those two strings once per
# distinct tag instead of once per node takes a concat and an f-string out of the
# inner loop. Bounded, because a tag name can reach here from serialised data.
_VALIDATED_TAGS: dict[str, tuple[str, str, str]] = {}
_CACHE_MAX = 4096
_VALID_ATTR = re.compile(r"^[A-Za-z_:][-A-Za-z0-9_:.]*$")
_URL_ATTRS = frozenset(("href", "src", "action", "formaction", "xlink:href", "poster", "cite", "data"))
# Attributes that are never safe to set from data: `on*` are inline event handlers, and
# `srcdoc` is a nested HTML document the browser runs same-origin (escaping only arms it).
_EVENT_ATTR = re.compile(r"^on", re.IGNORECASE)
_BLOCKED_ATTRS = frozenset(("srcdoc",))
_SAFE_DATA_IMAGE = re.compile(r"image/(png|jpe?g|gif|webp|avif|bmp|x-icon|vnd\.microsoft\.icon)")


def _is_dangerous_url(value) -> bool:
    s = str(value)
    if ":" not in s:
        return False
    # Browsers ignore control chars/whitespace inside the scheme, so strip them before checking.
    scheme = re.sub(r"[\x00-\x20]", "", s.split(":", 1)[0]).lower()
    if scheme in ("javascript", "vbscript"):
        return True
    if scheme == "data":
        # Allow only raster image data URLs; block text/html, svg, etc. (they can run script).
        media = re.sub(r"[\x00-\x20]", "", s.split(":", 1)[1].split(",", 1)[0]).lower()
        return not _SAFE_DATA_IMAGE.match(media)
    return False
UNITLESS_CSS = frozenset(
    "opacity z-index flex flex-grow flex-shrink font-weight line-height order zoom scale "
    "grid-row grid-column aspect-ratio".split()
)


class VNode:
    """One node of a UI tree: an element (``type`` is a tag name) or a component."""

    __slots__ = ("type", "props", "children", "key")

    def __init__(self, type, props=None, children=None, key=None):
        self.type = type
        self.props = props if props is not None else {}
        self.children = children if children is not None else []
        self.key = key

    @property
    def is_component(self) -> bool:
        return isinstance(self.type, Component)

    def __repr__(self):
        name = self.type.name if self.is_component else self.type
        return f"<VNode {name} props={dict(self.props)!r} children={len(self.children)}>"

    def __str__(self):
        return render_to_string(self)

    __html__ = __str__


# ---------------------------------------------------------------------------
# Props and children normalisation (mirrored in runtime.js)

_KEEP_PROPS = frozenset(("style", "ref", "value", "checked", "selected", "inner_html"))


_PROP_NAMES: dict[str, str] = {}


def prop_name(name: str) -> str:
    """Map a Python keyword argument to its DOM name.

    ``class_`` -> ``class``, ``on_click`` -> ``on:click``, ``aria_label`` -> ``aria-label``.
    Memoised: it runs for every prop of every element built, and the answer only ever
    depends on the name.
    """
    mapped = _PROP_NAMES.get(name)
    if mapped is None:
        if name.startswith("on_"):
            mapped = "on:" + name[3:].replace("_", "").lower()
        elif name in _KEEP_PROPS:
            mapped = name
        elif name in ("class_", "cls", "className"):
            mapped = "class"
        else:
            mapped = name.rstrip("_").replace("_", "-")
        if len(_PROP_NAMES) < _CACHE_MAX:
            _PROP_NAMES[name] = mapped
    return mapped


def class_names(value) -> str:
    """``["btn", {"active": True, "big": False}]`` -> ``"btn active"``."""
    if value is None or value is False or value is True:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return " ".join(str(k) for k, v in value.items() if v)
    if isinstance(value, (list, tuple)):
        return " ".join(s for s in (class_names(v) for v in value) if s)
    return str(value)


_CAMEL = re.compile(r"(?<=[a-z0-9])([A-Z])")


def css_property(name: str) -> str:
    if name.startswith("--"):
        return name
    return _CAMEL.sub(r"-\1", name).replace("_", "-").lower()


def css_value(prop: str, value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (int, float)) and prop not in UNITLESS_CSS and not prop.startswith("--"):
        return f"{value}px" if value != 0 else "0"
    return str(value)


_CSS_NAME = re.compile(r"""^(?:--[^\s;:{}()<>\\'"!,/]+|-?[A-Za-z][A-Za-z0-9-]*)$""")
_CSS_FORBIDDEN = frozenset(';{}<\\')
_dropped_styles: set[str] = set()


def css_declaration_ok(prop: str, text: str) -> bool:
    """Whether ``prop: text`` is one declaration and nothing more.

    A value with ``;``, braces, ``<``, a backslash, or unbalanced quotes or parentheses could
    end the declaration and start others (``{"color": "red; background: url(...)"}``). The
    browser's ``style.setProperty`` rejects such values, so the server drops them too and the
    two render the same. Mirrored in compiler/dom.js ($cssOk).
    """
    if not _CSS_NAME.match(prop) or any(c in _CSS_FORBIDDEN for c in text):
        return False
    return text.count('"') % 2 == 0 and text.count("'") % 2 == 0 and text.count("(") == text.count(")")


def style_text(style) -> str:
    if style is None:
        return ""
    if isinstance(style, str):
        return style
    parts = []
    for key, value in style.items():
        if value is None or value is False:
            continue
        prop = css_property(key)
        text = css_value(prop, value)
        if not css_declaration_ok(prop, text):
            if prop not in _dropped_styles and len(_dropped_styles) < 256:
                _dropped_styles.add(prop)
                logging.getLogger("jongo").info(
                    "style: dropped %s=%r: a style value can't contain ; { } < or a backslash, or unbalanced "
                    "quotes or parentheses (the browser refuses it too)", prop, text[:80])
            continue
        parts.append(f"{prop}: {text}")
    return "; ".join(parts)


def flatten(children, out=None) -> list:
    """Flatten nested child lists, dropping ``None``/``True``/``False``."""
    if out is None:
        out = []
    for child in children:
        kind = type(child)
        if kind is VNode or kind is str:      # the common case, in one type check
            out.append(child)
            continue
        if child is None or child is True or child is False:
            continue
        if isinstance(child, (VNode, str)):
            out.append(child)
        elif isinstance(child, (int, float)):
            out.append(str(child))
        elif isinstance(child, (dict, bytes)):
            out.append(str(child))
        elif hasattr(child, "__iter__"):
            flatten(child, out)
        else:
            out.append(str(child))
    return out


# ---------------------------------------------------------------------------
# Tags and components


class Tag:
    """A callable HTML element factory: ``div("hi", class_="box")``."""

    __slots__ = ("name",)

    def __init__(self, name: str):
        self.name = name

    def __call__(self, *children, key=None, **props):
        return VNode(self.name, {prop_name(k): v for k, v in props.items()}, flatten(children), key)

    def __repr__(self):
        return f"<tag {self.name}>"


def h(tag: str, *children, key=None, **props) -> VNode:
    """Create an element by name, e.g. custom elements: ``h("my-widget", size=3)``."""
    return Tag(tag)(*children, key=key, **props)


def raw(markup: str, tag: str = "span") -> VNode:
    """Insert trusted HTML without escaping, wrapped in ``tag``."""
    return VNode(tag, {"inner_html": markup}, [])


def fragment(*children) -> list:
    return flatten(children)


COMPONENTS: dict[str, "Component"] = {}


class Component:
    """A UI function that runs on the server (SSR) and compiles to the browser."""

    def __init__(self, fn):
        if inspect.iscoroutinefunction(fn):
            raise JongoError(f"@component {fn.__name__} can't be async; load data in the page or a @server function",
                             code="J106", file=fn.__code__.co_filename, line=fn.__code__.co_firstlineno)
        functools.update_wrapper(self, fn)
        self.fn = fn
        self.name = fn.__name__
        self.id = f"{fn.__module__}.{fn.__qualname__}".replace(".<locals>", "")
        params = inspect.signature(fn).parameters
        self.takes_children = "children" in params
        self.takes_kwargs = any(p.kind is p.VAR_KEYWORD for p in params.values())
        COMPONENTS[self.id] = self

    def __call__(self, *children, key=None, **props):
        return VNode(self, props, flatten(children), key)

    def call(self, props, children):
        kwargs = dict(props)
        if self.takes_children:
            kwargs["children"] = list(children)
        elif children:
            if not self.takes_kwargs:
                raise TypeError(f"<{self.name}> was given children but has no `children` parameter")
            kwargs["children"] = list(children)
        return self.fn(**kwargs)

    def __repr__(self):
        return f"<component {self.id}>"


def component(fn) -> Component:
    """Mark a function as a UI component.

    The body is plain Python. It renders on the server for the first paint and is
    compiled to JavaScript so it can re-render in the browser when its state changes.
    """
    return Component(fn)


# ---------------------------------------------------------------------------
# Hooks (server side: render once, never re-render)

_rendering: contextvars.ContextVar = contextvars.ContextVar("jongo_rendering", default=None)


def _require_render(hook: str):
    if _rendering.get() is None:
        raise JongoError(f"{hook}() can only be called while a @component is rendering", code="J107")


class State:
    """A reactive value. Assigning ``.value`` re-renders the component in the browser."""

    __slots__ = ("_value",)

    def __init__(self, value):
        self._value = value

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, new):
        self._value = new

    def set(self, new):
        self._value = new

    def update(self, fn):
        self._value = fn(self._value)

    def __repr__(self):
        return f"State({self._value!r})"


class Ref:
    __slots__ = ("current",)

    def __init__(self, current=None):
        self.current = current


def state(initial=None) -> State:
    """Component state: ``count = state(0)`` then ``count.value += 1`` in a handler."""
    _require_render("state")
    if callable(initial) and not isinstance(initial, (Component, Tag)):
        initial = initial()
    return State(initial)


def effect(fn, deps=None) -> None:
    """Run ``fn`` in the browser after render. ``deps=[]`` runs it once on mount.

    If ``fn`` returns a function, it's called before the next run and on unmount.
    Effects never run during server rendering.
    """
    _require_render("effect")


def live(channel, handler) -> None:
    """Subscribe this component to a channel; ``handler(data)`` runs in the browser.

        live(f"room:{room}", lambda message: messages.set([*messages.value, message]))

    The subscription follows the component: it opens when the component mounts, moves
    when ``channel`` changes, and closes when it unmounts. The channel must be declared
    with ``@app.channel(...)``. Nothing happens during server rendering.
    """
    _require_render("live")


def ref(initial=None) -> Ref:
    """A mutable box; pass as ``ref=`` to an element to get its DOM node in ``.current``."""
    _require_render("ref")
    return Ref(initial)


def _browser_only(name):
    def fn(*args, **kwargs):
        raise JongoError(f"{name}() only runs in the browser: call it from an event handler or effect()", code="J108")

    fn.__name__ = name
    return fn


navigate = _browser_only("navigate")
refresh = _browser_only("refresh")
form_values = _browser_only("form_values")


class _BrowserGlobals:
    """``js.window``, ``js.localStorage``... compile to the browser's globals."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        raise JongoError(f"js.{name} only exists in the browser; use it in an event handler or effect()", code="J108")

    def __repr__(self):
        return "<browser globals>"


js = _BrowserGlobals()


# ---------------------------------------------------------------------------
# Server rendering


def render_component(comp: Component, props, children):
    token = _rendering.set(comp)
    try:
        result = comp.call(props, children)
    except Exception as exc:
        if hasattr(exc, "add_note"):
            exc.add_note(f"  while rendering <{comp.name}> ({comp.id})")
        raise
    finally:
        _rendering.reset(token)
    if isinstance(result, (list, tuple)):
        raise JongoError(f"<{comp.name}> returned a list; components must return a single element (wrap it in div())",
                         code="J110", file=comp.fn.__code__.co_filename, line=comp.fn.__code__.co_firstlineno)
    return result


# What a node put in the output. _render_children needs to tell "emitted nothing" from
# "emitted an element" to know where an adjacent-text marker belongs, and returning it is
# cheaper than measuring the output list before and after every child.
NOTHING, TEXT, ELEMENT = 0, 1, 2


def _escape_text(text: str) -> str:
    """``html.escape`` does three passes over the string. Most text has nothing to
    escape, and the membership tests are cheaper than the replaces they skip."""
    if "&" in text or "<" in text or ">" in text:
        return _html.escape(text, quote=False)
    return text


def _escape_attr(value: str) -> str:
    if "&" in value or "<" in value or ">" in value or '"' in value or "'" in value:
        return _html.escape(value, quote=True)
    return value


def _attr_verdict(name: str) -> int:
    """0 = drop the attribute, 1 = safe, 2 = safe but the value is a URL.

    The answer depends only on the name, so it is worked out once per distinct name
    rather than running two regexes and two set lookups on every node.
    """
    verdict = _ATTR_VERDICT.get(name)
    if verdict is None:
        if name.startswith("on:") or name == "ref" or name == "inner_html":
            verdict = 0                      # handled elsewhere, never emitted as an attribute
        elif not _VALID_ATTR.match(name):
            verdict = 0                      # names that would inject markup/handlers
        elif _EVENT_ATTR.match(name) or name.lower() in _BLOCKED_ATTRS:
            verdict = 0                      # inline on* handlers and srcdoc
        else:
            verdict = 2 if name.lower() in _URL_ATTRS else 1   # HTML attribute names are case-insensitive
        if len(_ATTR_VERDICT) < _CACHE_MAX:  # prop names can come from data: stay bounded
            _ATTR_VERDICT[name] = verdict
    return verdict


_ATTR_VERDICT: dict[str, int] = {}


def render_to_string(node) -> str:
    """HTML for a VNode tree, or for the data :func:`serialize` made from one.

    With jongo-speedups active this runs in Rust (see :mod:`jongo._accel`); the result is
    the same either way.
    """
    fast = _accel.render_html
    if fast is not None:
        return fast(node, HOOKS)
    return _render_to_string_py(node)


def _render_to_string_py(node) -> str:
    out: list[str] = []
    _render(node, out, None)
    return "".join(out)


def _render(node, out, select_value) -> int:
    """Append HTML for ``node``; returns NOTHING / TEXT / ELEMENT for what it emitted.

    ``node`` is either a live VNode or a node from :func:`serialize`. Accepting both
    lets the page path render straight from the serialised tree, so the HTML and the
    data the browser hydrates from are one object, with no rebuilt tree in between.
    """
    if isinstance(node, str):
        out.append(_escape_text(node))
        return TEXT
    if isinstance(node, VNode):
        if isinstance(node.type, Component):
            return _render(render_component(node.type, node.props, node.children), out, select_value)
        tag, props, children = node.type, node.props, node.children
    elif node is None or node is True or node is False:
        return NOTHING
    elif isinstance(node, dict):
        component_id = node.get("C")
        if component_id is not None:
            # Component output is live UI (it can hold event handlers and refs, which
            # serialize() rejects), so it renders through the VNode path from here down.
            return _render(_component_from_data(component_id, node), out, select_value)
        tag, props, children = node["t"], node.get("p") or {}, node.get("c", ())
    elif isinstance(node, (list, tuple)):
        start = len(out)
        _render_children(flatten(node), out, select_value)
        return ELEMENT if len(out) > start else NOTHING
    else:
        out.append(_escape_text(str(node)))
        return TEXT

    parts = _VALIDATED_TAGS.get(tag)
    if parts is None:
        if not _VALID_TAG.match(tag):
            _bad_tag(tag)
        parts = (tag.lower(), "<" + tag, "</" + tag + ">")   # once per distinct tag, not per node
        if len(_VALIDATED_TAGS) < _CACHE_MAX:
            _VALIDATED_TAGS[tag] = parts
    tl, open_tag, close_tag = parts
    if tl == "option" and select_value is not None and "selected" not in props:
        props = {**props, "selected": _option_selected(props.get("value"), select_value)}
    out.append(open_tag)
    _render_attrs(tl, props, out)
    out.append(">")
    if tl in VOID_TAGS:
        return ELEMENT
    if "inner_html" in props:
        out.append(_inner_html(props["inner_html"]))
    elif tl == "textarea" and props.get("value") is not None:
        out.append(_textarea_text(props["value"]))
    elif tl in RAW_TEXT_TAGS:
        for child in children:
            out.append(_raw_text(child))
    else:
        child_select = props.get("value") if tl == "select" else select_value
        _render_children(children, out, child_select)
    out.append(close_tag)
    return ELEMENT


def _render_children(children, out, select_value):
    previous_text = False
    for child in children:
        if previous_text and isinstance(child, str):
            out.append("<!---->")  # keeps adjacent text nodes separate for hydration
        emitted = _render(child, out, select_value)
        if emitted:                # NOTHING leaves the flag alone, as an empty child should
            previous_text = emitted is TEXT


def _render_attrs(tag, props, out):
    value_is_content = tag == "textarea" or tag == "select"   # once per node, not per prop
    for name, value in props.items():
        verdict = _attr_verdict(name)
        if verdict == 0:
            continue  # on:* handlers, ref, inner_html, invalid names and srcdoc
        if value is None or value is False:
            continue
        if value_is_content and name == "value":
            continue
        if name == "class":
            value = class_names(value)
            if not value:
                continue
        elif name == "style":
            value = style_text(value)
            if not value:
                continue
        elif type(value) is dict and len(value) == 1 and "$v" in value:
            value = _revive_wrapped(value["$v"])   # an embedded node (or inf/nan) from serialised data
        if value is True:
            out.append(" " + name)
            continue
        if verdict == 2 and _is_dangerous_url(value):
            continue  # neutralize javascript:/vbscript:/data:text/html URLs
        out.append(' ' + name + '="'
                   + _escape_attr(value if type(value) is str else str(value)) + '"')


# ---------------------------------------------------------------------------
# JSON bridge between server and browser


class AttrDict(dict):
    """Dict with attribute access, so ``todo.title`` and ``todo["title"]`` both work
    on the server exactly like they do on browser objects."""

    __slots__ = ()

    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None

    def __setattr__(self, name, value):
        self[name] = value

    def __delattr__(self, name):
        try:
            del self[name]
        except KeyError:
            raise AttributeError(name) from None


# The wire wraps a VNode embedded in data as the single-key dict {"$v": ...}. To keep
# ordinary data that happens to use that key from being revived into live UT (a stored-XSS
# vector), any user key in the "$v" / "$$v" / ... family is escaped with one extra "$" on
# the way out and stripped back on the way in. Mirrored in compiler/dom.js ($escKey/$unescKey).
_SENTINEL_KEY = re.compile(r"^\$+v$")


def _escape_key(k: str) -> str:
    # The slice test first: almost no key starts with "$", and it is far cheaper than the regex.
    return "$" + k if k[:1] == "$" and _SENTINEL_KEY.match(k) else k


def _unescape_key(k: str) -> str:
    return k[1:] if k.startswith("$$") and _SENTINEL_KEY.match(k) else k


_MISSING = object()
_PROP_KEYS: dict[str, "str | None"] = {}


def _prop_key(name: str):
    """The serialised name for an element prop, or None for the props that cannot cross
    the wire (``on:*`` handlers and ``ref``).

    Memoised: this ran a ``startswith`` and a regex for every prop of every node, and the
    answer only ever depends on the name.
    """
    key = _PROP_KEYS.get(name, _MISSING)
    if key is _MISSING:
        # Escape the $v-family in element prop NAMES too, so div(**{"$v": nodeData})
        # can't be revived into a live VNode (component prop names go through to_json_data).
        key = None if (name.startswith("on:") or name == "ref") else _escape_key(name)
        if len(_PROP_KEYS) < _CACHE_MAX:
            _PROP_KEYS[name] = key
    return key


def _non_finite(value: float, browser: bool):
    """NaN/Infinity aren't valid JSON. Plain JSON (APIs, broadcasts) gets null; data for the
    browser runtime gets the ``{"$v": {"num": "inf"}}`` wrapper, which dom.js and
    :func:`revive` turn back into the float, so a prop of ``float("inf")`` stays infinite."""
    if not browser:
        return None
    return {"$v": {"num": "nan" if value != value else ("inf" if value > 0 else "-inf")}}


def to_json_data(value, where: str = "value", *, browser: bool = False):
    """Convert ``value`` to plain JSON data the browser can receive.

    ``browser=True`` (props and bundle constants, read by the browser runtime) keeps
    non-finite floats as a wrapped value instead of ``None``.
    """
    return _to_json(value, where, None, browser)


def _where_text(where: str, path) -> str:
    """The place an error names, e.g. ``value['rows'][3]``, from the linked ``(parent, key)``
    path. Built only when an error is raised: formatting it for every element was a third of
    the cost of converting a list of rows."""
    keys = []
    while path is not None:
        path, key = path
        keys.append(key)
    return where + "".join(f"[{key!r}]" for key in reversed(keys))


def _to_json(value, where: str, path, browser: bool):
    kind = type(value)                       # exact-type fast path for the common scalars
    if kind is str or kind is int or kind is bool or value is None:
        return value
    if kind is float:
        return value if math.isfinite(value) else _non_finite(value, browser)
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else _non_finite(value, browser)
    if isinstance(value, (int, str)):
        return value
    if isinstance(value, VNode):
        return {"$v": serialize(value)}
    if isinstance(value, dict):
        out: dict = {}
        for k, v in value.items():
            key = _escape_key(str(k))
            if key in out:  # distinct keys must not silently collide as JSON strings
                _key_collision(where, path, key)
            out[key] = _to_json(v, where, (path, k), browser)
        return out
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_json(v, where, (path, i), browser) for i, v in enumerate(value)]
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value) if value.is_finite() else _non_finite(float(value), browser)
    if isinstance(value, uuid.UUID):
        return str(value)
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_json(value.to_dict(), where, path, browser)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return _to_json(dataclasses.asdict(value), where, path, browser)
    if isinstance(value, State):
        return _to_json(value.value, where, path, browser)
    if callable(value):
        raise JongoError(
            f"{_where_text(where, path)} is a function ({getattr(value, '__name__', value)!r}). Functions can't "
            "be sent to the browser as data; reference them inside a @component instead",
            code="J111",
        )
    if hasattr(value, "__iter__") and not isinstance(value, (bytes, bytearray)):
        return [_to_json(v, where, (path, i), browser) for i, v in enumerate(value)]
    raise JongoError(f"{_where_text(where, path)} ({type(value).__name__}) can't be sent to the browser; convert "
                     "it to dict/list/str", code="J111")


def to_json_text(value, where: str = "value", *, browser: bool = False) -> str:
    """``json.dumps(to_json_data(value, where, browser=browser), separators=(",", ":"))``.

    With jongo-speedups active the conversion and the encoding are one walk in Rust; the text,
    and any error, are the same either way.
    """
    fast = _accel.encode_json
    if fast is not None:
        return fast(value, where, browser, HOOKS)
    return json.dumps(to_json_data(value, where, browser=browser), separators=(",", ":"))


def compact_json(data) -> str:
    """``json.dumps(data, separators=(",", ":"))``, in Rust when jongo-speedups is active."""
    fast = _accel.dumps
    if fast is not None:
        return fast(data, _dumps_fallback)
    return json.dumps(data, separators=(",", ":"))


def serialize(node):
    """VNode tree -> JSON-able data: ``{"t": tag, "p": props, "c": children, "k": key}``
    for elements and ``{"C": component_id, ...}`` for components."""
    if isinstance(node, str):
        return node
    if not isinstance(node, VNode):
        raise JongoError(f"can't render {type(node).__name__} as UI", code="J112")
    if isinstance(node.type, Component):
        data = {"C": node.type.id, "p": to_json_data(node.props, f"<{node.type.name}> props", browser=True)}
    else:
        props = {}
        for name, value in node.props.items():
            key = _prop_key(name)
            if key is None:
                if value is None:
                    continue
                raise JongoError(
                    f"<{node.type} {name.replace('on:', 'on_')}=...> is outside any @component. Event handlers "
                    "and refs run in the browser, so move this markup into a @component function",
                    code="J112",
                )
            try:
                props[key] = to_json_data(value, browser=True)
            except JongoError as exc:   # the context costs an f-string per prop if built up front
                raise JongoError(f"<{node.type}> {name}: {exc}", code=exc.code, hint=exc.hint) from None
        data = {"t": node.type, "p": props}
    if node.children:
        data["c"] = [serialize(c) for c in node.children]
    if node.key is not None:
        data["k"] = node.key
    return data


def build(data):
    """JSON tree (from :func:`serialize`) -> VNode tree with AttrDict props."""
    if isinstance(data, str):
        return data
    children = [build(c) for c in data.get("c", ())]
    props = revive(data.get("p") or {})
    if "C" in data:
        comp = COMPONENTS.get(data["C"])
        if comp is None:
            raise JongoError(f"unknown component {data['C']!r}", code="J113")
        return VNode(comp, props, children, data.get("k"))
    return VNode(data["t"], props, children, data.get("k"))


def _revive_wrapped(inner):
    """The content of a ``{"$v": ...}`` wrapper: a serialised node, or a non-finite float."""
    if isinstance(inner, dict) and len(inner) == 1 and "num" in inner:
        return float(inner["num"])
    return build(inner)


def revive(value):
    if isinstance(value, dict):
        if len(value) == 1 and "$v" in value:
            return _revive_wrapped(value["$v"])
        return AttrDict({_unescape_key(k): revive(v) for k, v in value.items()})
    if isinstance(value, list):
        return [revive(v) for v in value]
    return value


# ---------------------------------------------------------------------------
# Pieces of the renderer the Rust accelerator calls back into (see jongo/_accel.py). The
# Python renderer uses the same functions, so each rule has one copy.


def _component_from_data(component_id, node):
    """The output of a serialised component node (``{"C": id, "p": props, "c": children}``)."""
    component = COMPONENTS.get(component_id)
    if component is None:
        raise JongoError(f"unknown component {component_id!r}", code="J113")
    return render_component(component, revive(node.get("p") or {}), [build(child) for child in node.get("c", ())])


def _bad_tag(tag):
    raise JongoError(f"invalid tag name {tag!r}: tag names must be letters, digits and hyphens", code="J112")


def _option_selected(value, select_value):
    return str(value) == str(select_value)


def _inner_html(value) -> str:
    return str(value or "")


def _textarea_text(value) -> str:
    return _escape_text(str(value))


def _raw_text(child) -> str:
    return str(child).replace("</", "<\\/")


def _render_py(node, select_value):
    """``(html, emitted)`` for one node by the Python renderer: the Rust renderer hands over
    any node it doesn't model exactly (a subclass, an unusual child), or nested past its
    depth cap."""
    out: list[str] = []
    emitted = _render(node, out, select_value)
    return "".join(out), emitted


def _render_attr(tag, name, value) -> str:
    """One attribute, by the Python renderer, for a value the Rust renderer doesn't model."""
    out: list[str] = []
    _render_attrs(tag, {name: value}, out)
    return "".join(out)


def _dict_changed(what):
    raise RuntimeError(f"dictionary {what} during iteration")


def _key_text(key) -> str:
    return _escape_key(str(key))


def _key_collision(where, path, key):
    raise JongoError(f"{_where_text(where, path)}: dict keys collide as the JSON string {key!r}", code="J111")


def _json_notes(exc, steps):
    """The notes Python 3.14's json encoder adds to an error as it unwinds (``when serializing
    dict item 'a'``), for an error the Rust encoder held until the conversion finished.
    ``steps`` run from the innermost container out."""
    if sys.version_info >= (3, 14):
        for kind, key in steps:
            exc.add_note(f"when serializing {kind} item {key!r}")


def _dumps_fallback(value) -> str:
    """Compact JSON for one value the Rust encoder doesn't model (a dict subclass, a non-str
    key, an int subclass...): the standard library's answer, spliced into the output."""
    return json.dumps(value, separators=(",", ":"))


class _Hooks:
    """What the Rust functions call back: Python's own types, and the Python functions they
    hand over to for anything they don't model exactly. Errors are raised by these functions,
    never built in Rust, so a J-code and its message have one source."""

    __slots__ = ("VNode", "Component", "AttrDict", "render_component", "component_from_data", "flatten",
                 "render_py", "render_attr", "option_selected", "inner_html", "textarea_text", "raw_text",
                 "escape_text", "bad_tag", "dict_changed", "to_json_at", "key_text", "key_collision",
                 "json_notes", "dumps_fallback")

    def __init__(self, **hooks):
        for name, value in hooks.items():
            setattr(self, name, value)


HOOKS = _Hooks(
    VNode=VNode, Component=Component, AttrDict=AttrDict, render_component=render_component,
    component_from_data=_component_from_data, flatten=flatten, render_py=_render_py, render_attr=_render_attr,
    option_selected=_option_selected, inner_html=_inner_html, textarea_text=_textarea_text, raw_text=_raw_text,
    escape_text=_escape_text, bad_tag=_bad_tag, dict_changed=_dict_changed, to_json_at=_to_json,
    key_text=_key_text, key_collision=_key_collision, json_notes=_json_notes, dumps_fallback=_dumps_fallback,
)
