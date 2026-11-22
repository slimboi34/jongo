"""Chooses between the optional Rust accelerator and pure Python, once, when jongo is imported.

The accelerator is a separate distribution, ``jongo-speedups`` (``pip install "jongo[fast]"``),
that provides faster versions of a few hot paths: rendering a tree to HTML, encoding JSON
and parsing multipart forms. Jongo works the same without it; every accelerated function
has its Python twin, and the two give identical results.

The extension is used only when all of these hold, checked in this order:

1. ``JONGO_PURE`` isn't set to 1/true/yes/on (reason ``forced``);
2. the interpreter isn't free-threaded (``free-threaded``): the extension would switch the
   GIL back on, so it isn't even imported;
3. ``import jongo_speedups`` works (``not-installed`` or ``import-error: ...``);
4. its version is this jongo's (``version-mismatch``) and its ABI number is :data:`ABI`
   (``abi-mismatch``);
5. a known-answer self-test of each feature it offers agrees with Python
   (``selftest-failed``).

The call sites read one attribute of this module per call (``render_html`` and friends,
``None`` when Python is in use), so :func:`override` can switch implementations in tests
and benchmarks.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import sys

#: The calling convention between jongo and jongo-speedups: the functions' signatures and
#: the hooks they call back. Bumped on any change to either; both sides must agree.
ABI = 1

#: feature name -> the functions it provides (attributes of this module and of the extension)
FEATURE_FUNCTIONS = {
    "render": ("render_html",),
    "json": ("dumps", "encode_json"),
    "multipart": ("parse_multipart",),
}
_FUNCTIONS = tuple(name for names in FEATURE_FUNCTIONS.values() for name in names)

# The accelerated functions, read by the call sites. None means "use Python".
render_html = None
dumps = None
encode_json = None
parse_multipart = None

_module = None  # jongo_speedups, while it is the active implementation
_status: dict = {"active": False, "implementation": "python", "reason": "not-selected", "version": None,
                 "features": frozenset(), "build": None}
#: The reasons that mean "installed, but not in use": jongo doctor warns about these (J516).
UNUSED_REASONS = ("import-error", "version-mismatch", "abi-mismatch", "selftest-failed")

log = logging.getLogger("jongo")


def status() -> dict:
    """``{"active", "implementation": "rust"|"python", "reason", "version", "features", "build"}``.

    ``reason`` is ``active`` when the extension is in use, else why not; ``version`` and
    ``build`` (``release``/``debug``) describe the installed extension, when it could be read.
    """
    return dict(_status)


def unused() -> bool:
    """True when jongo-speedups is installed but jongo isn't using it (a J516 warning)."""
    return _status["reason"].split(":", 1)[0] in UNUSED_REASONS


def describe() -> str:
    """One line for ``jongo doctor`` and the start-up log."""
    s = _status
    reason = s["reason"]
    if s["active"]:
        features = ", ".join(sorted(s["features"])) or "no features"
        return f"Rust accelerator jongo-speedups {s['version']} active ({features})"
    if reason == "forced":
        return "pure Python (JONGO_PURE is set, so jongo-speedups isn't loaded)"
    if reason == "free-threaded":
        return "pure Python (free-threaded Python: jongo-speedups would turn the GIL back on, so it isn't loaded)"
    if reason == "not-installed":
        return 'pure Python (install "jongo[fast]" for the Rust accelerator)'
    from . import __version__
    if reason == "version-mismatch":
        return (f"jongo-speedups {s['version']} is installed but not used: it must be the same version as "
                f"jongo ({__version__})")
    if reason == "abi-mismatch":
        return f"jongo-speedups {s['version']} is installed but not used: it was built for a different jongo"
    if reason == "selftest-failed":
        return f"jongo-speedups {s['version']} is installed but not used: its self-test disagreed with Python"
    if reason.startswith("import-error"):
        return f"jongo-speedups is installed but not used: importing it failed ({reason.split(': ', 1)[-1]})"
    return f"pure Python ({reason})"


def _pure(reason: str, module=None) -> None:
    global _module
    _module = None
    for name in _FUNCTIONS:
        globals()[name] = None
    _status.clear()
    _status.update(active=False, implementation="python", reason=reason, features=frozenset(),
                   version=_read(module, "__version__"), build=_read(module, "BUILD_PROFILE"))


def _read(module, name):
    value = getattr(module, name, None) if module is not None else None
    return value if isinstance(value, str) else None


def _bind(module, features) -> None:
    for name in _FUNCTIONS:
        globals()[name] = None
    for feature in features:
        for name in FEATURE_FUNCTIONS.get(feature, ()):
            globals()[name] = getattr(module, name)


def select() -> dict:
    """Work out which implementation to use and bind it. Runs once when jongo is imported;
    tests call it again after changing the environment. Returns :func:`status`."""
    global _module
    from . import __version__

    if os.environ.get("JONGO_PURE", "").strip().lower() in ("1", "true", "yes", "on"):
        _pure("forced")
        return status()
    gil_enabled = getattr(sys, "_is_gil_enabled", None)
    if gil_enabled is not None and not gil_enabled():
        _pure("free-threaded")
        return status()
    try:
        import jongo_speedups as module
    except ModuleNotFoundError as exc:
        if exc.name == "jongo_speedups":
            _pure("not-installed")
        else:
            _pure(f"import-error: {_first_line(exc)}")
        _warn_if_unused()
        return status()
    except Exception as exc:  # noqa: BLE001 - a broken install must never stop jongo importing
        _pure(f"import-error: {_first_line(exc)}")
        _warn_if_unused()
        return status()
    if getattr(module, "__version__", None) != __version__:
        _pure("version-mismatch", module)
    elif getattr(module, "ABI", None) != ABI:
        _pure("abi-mismatch", module)
    else:
        features = getattr(module, "FEATURES", None)
        features = frozenset(features) if isinstance(features, (set, frozenset)) else None
        failed = features is None or not _selftest(module, features)
        if failed:
            _pure("selftest-failed", module)
        else:
            _module = module
            _bind(module, features)
            _status.clear()
            _status.update(active=True, implementation="rust", reason="active", features=features,
                           version=module.__version__, build=_read(module, "BUILD_PROFILE"))
    _warn_if_unused()
    return status()


def _first_line(exc: BaseException) -> str:
    text = str(exc).strip()
    return (text.splitlines() or [type(exc).__name__])[0][:200]


def _warn_if_unused() -> None:
    if unused():
        log.warning("[J516] %s; reinstall it to match: pip install -U \"jongo[fast]\"", describe())


# -- the known-answer self-test ---------------------------------------------------------------
# About 10 microseconds, once per process: one call per feature, compared with the Python twin. It catches
# a mis-built or mismatched extension before it renders a single page.

_SELFTEST_BODY = (b"preamble\r\n--b\r\nContent-Disposition: form-data; name=\"a\"\r\n\r\n1 & \xc3\xa9\r\n"
                  b"--b\r\nContent-Disposition: form-data; name=\"f\"; filename=\"x.txt\"\r\n"
                  b"Content-Type: text/plain\r\n\r\nhi\r\n--b--\r\n")
_SELFTEST_PARTS = [(0, "a", "1 & \xe9"), (1, "f", "x.txt", "text/plain", b"hi")]


def _selftest(module, features) -> bool:
    from . import vdom

    try:
        for feature in features:
            if feature == "render":
                node = {"t": "p", "p": {"class": ["a", {"b": True}], "title": "<\"'&>", "href": "javascript:x",
                                        "style": {"marginTop": 2}},
                        "c": ["x<y", "z", vdom.VNode("b", {}, ["!"])]}
                if module.render_html(node, vdom.HOOKS) != vdom._render_to_string_py(node):
                    return False
            elif feature == "json":
                data = {"a": [1, 2.5, None, True, "\xe9\u2028\ud800"], "$v": 1, "n": float("inf")}
                if module.encode_json(data, "value", True, vdom.HOOKS) != json.dumps(
                        vdom.to_json_data(data, browser=True), separators=(",", ":")):
                    return False
                plain = {"k": [1, "x", -0.0, float("nan")]}
                if module.dumps(plain, vdom._dumps_fallback) != json.dumps(plain, separators=(",", ":")):
                    return False
            elif feature == "multipart":
                if list(module.parse_multipart(_SELFTEST_BODY, b"--b", 16 * 1024)) != _SELFTEST_PARTS:
                    return False
            else:
                return False  # a feature this jongo doesn't know: the extension is newer than this file
    except Exception:  # noqa: BLE001 - any error is a failed self-test, never a failed import
        return False
    return True


@contextlib.contextmanager
def override(implementation: str):
    """Use ``"python"`` or ``"rust"`` for the duration (tests and benchmarks only; not thread-safe).

    ``"rust"`` needs the extension active (:func:`status`), else RuntimeError.
    """
    if implementation not in ("python", "rust"):
        raise ValueError(f"implementation must be 'python' or 'rust', not {implementation!r}")
    saved = {name: globals()[name] for name in _FUNCTIONS}
    if implementation == "rust":
        if _module is None:
            raise RuntimeError(f"jongo-speedups isn't active ({_status['reason']})")
        _bind(_module, _status["features"])
    else:
        for name in _FUNCTIONS:
            globals()[name] = None
    try:
        yield
    finally:
        globals().update(saved)
