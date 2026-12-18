"""Which implementation runs: the Rust accelerator (jongo-speedups) or pure Python.

Each reason jongo._accel can give is produced with a stub module standing in for the
extension, so this file needs no Rust. ``JONGO_EXPECT_ACCEL=1`` (or ``0``) makes the first test
assert which implementation the suite is really running, so an accelerated CI job can't pass
by silently running pure Python.
"""
from __future__ import annotations

import importlib.abc
import json
import logging
import os
import subprocess
import sys
import types

import pytest

import jongo
from jongo import _accel, vdom
from jongo.diagnostics import environment_checks


def test_the_expected_implementation_is_active():
    expected = os.environ.get("JONGO_EXPECT_ACCEL")
    if expected not in ("0", "1"):
        pytest.skip("set JONGO_EXPECT_ACCEL=1 or 0 to check which implementation the suite runs")
    assert _accel.status()["active"] is (expected == "1"), _accel.status()


@pytest.fixture
def reselect(monkeypatch):
    """Lets a test change what select() sees; afterwards the real environment is selected again."""
    monkeypatch.delenv("JONGO_PURE", raising=False)
    # Each test describes a GIL build unless it says otherwise (on 3.14t every other reason would
    # be shadowed by "free-threaded").
    monkeypatch.setattr(sys, "_is_gil_enabled", lambda: True, raising=False)
    yield monkeypatch
    monkeypatch.undo()
    _accel.select()


class _Recorder(types.ModuleType):
    """A module that records every attribute read: proof that select() looked at it."""

    def __init__(self):
        super().__init__("jongo_speedups")
        object.__setattr__(self, "reads", [])

    def __getattr__(self, name):
        self.reads.append(name)
        raise AttributeError(name)


def _stub(version=None, abi=_accel.ABI, features=frozenset(), build="release", **functions):
    module = types.ModuleType("jongo_speedups")
    module.__version__ = jongo.__version__ if version is None else version
    module.ABI = abi
    module.FEATURES = features
    module.BUILD_PROFILE = build
    for name, fn in functions.items():
        setattr(module, name, fn)
    return module


def _install(monkeypatch, module):
    monkeypatch.setitem(sys.modules, "jongo_speedups", module)


class _Failing(importlib.abc.MetaPathFinder):
    """Makes ``import jongo_speedups`` raise ``exc``, as a broken install would."""

    def __init__(self, exc):
        self.exc = exc

    def find_spec(self, name, path=None, target=None):
        if name == "jongo_speedups":
            raise self.exc
        return None


def _fail_import(monkeypatch, exc):
    monkeypatch.delitem(sys.modules, "jongo_speedups", raising=False)
    monkeypatch.setattr(sys, "meta_path", [_Failing(exc), *sys.meta_path])


# ----------------------------------------------------------------------------- reasons --


@pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
def test_jongo_pure_forces_python_without_importing_the_extension(reselect, value):
    recorder = _Recorder()
    _install(reselect, recorder)
    reselect.setenv("JONGO_PURE", value)
    status = _accel.select()
    assert status["reason"] == "forced" and not status["active"] and status["implementation"] == "python"
    assert recorder.reads == []
    assert _accel.render_html is None and not _accel.unused()


@pytest.mark.parametrize("value", ["0", "", "false", "no"])
def test_other_jongo_pure_values_dont_force(reselect, value):
    _install(reselect, None)
    reselect.setenv("JONGO_PURE", value)
    assert _accel.select()["reason"] == "not-installed"


def test_free_threaded_python_never_imports_the_extension(reselect):
    recorder = _Recorder()
    _install(reselect, recorder)
    reselect.setattr(sys, "_is_gil_enabled", lambda: False, raising=False)
    assert _accel.select()["reason"] == "free-threaded"
    assert recorder.reads == []
    reselect.setattr(sys, "_is_gil_enabled", lambda: True, raising=False)
    _install(reselect, _stub())
    assert _accel.select()["active"]  # a GIL build (3.13+ has the function too) is fine


def test_not_installed(reselect):
    _install(reselect, None)  # None in sys.modules: the import raises ModuleNotFoundError for this name
    status = _accel.select()
    assert status["reason"] == "not-installed" and status["version"] is None and not _accel.unused()


@pytest.mark.parametrize("exc, shown", [
    (ImportError("dlopen(jongo_speedups.so): symbol not found\nReferenced from: ..."),
     "dlopen(jongo_speedups.so): symbol not found"),
    (ModuleNotFoundError("No module named 'missing_dep'", name="missing_dep"), "No module named 'missing_dep'"),
    (RuntimeError("boom"), "boom"),
])
def test_an_import_error_is_reported_with_its_first_line(reselect, exc, shown):
    _fail_import(reselect, exc)
    status = _accel.select()
    assert status["reason"] == f"import-error: {shown}" and not status["active"]
    assert _accel.unused()


def test_version_mismatch(reselect):
    _install(reselect, _stub(version="0.0.1"))
    status = _accel.select()
    assert status["reason"] == "version-mismatch" and status["version"] == "0.0.1" and _accel.unused()


def test_abi_mismatch(reselect):
    _install(reselect, _stub(abi=_accel.ABI + 1))
    assert _accel.select()["reason"] == "abi-mismatch"
    _install(reselect, _stub(abi=None))
    assert _accel.select()["reason"] == "abi-mismatch"


def _render_ok(node, hooks):
    return vdom._render_to_string_py(node)


@pytest.mark.parametrize("module", [
    _stub(features=frozenset({"render"}), render_html=lambda node, hooks: "<p>wrong</p>"),
    _stub(features=frozenset({"render"}), render_html=lambda node, hooks: 1 / 0),
    _stub(features=frozenset({"render"})),                       # says it renders, has no function
    _stub(features=frozenset({"teleport"})),                     # a feature this jongo doesn't know
    _stub(features=["render"], render_html=_render_ok),          # FEATURES must be a set
    _stub(features=frozenset({"json"}), encode_json=lambda *a: "{}", dumps=lambda *a: "{}"),
    _stub(features=frozenset({"multipart"}), parse_multipart=lambda *a: []),  # not a feature this jongo uses
], ids=["wrong-html", "raises", "missing-function", "unknown-feature", "not-a-set", "wrong-json",
        "unknown-multipart"])
def test_a_failed_self_test_keeps_python(reselect, module):
    _install(reselect, module)
    status = _accel.select()
    assert status["reason"] == "selftest-failed" and not status["active"] and _accel.unused()
    assert _accel.render_html is None and _accel.encode_json is None and _accel.dumps is None


def test_active_with_no_features(reselect):
    _install(reselect, _stub())
    status = _accel.select()
    assert status == {"active": True, "implementation": "rust", "reason": "active", "version": jongo.__version__,
                      "features": frozenset(), "build": "release"}
    assert _accel.render_html is None  # nothing to bind yet
    assert _accel.describe() == f"Rust accelerator jongo-speedups {jongo.__version__} active (no features)"


def _good_json(value, where, browser, hooks):
    return json.dumps(vdom.to_json_data(value, where, browser=browser), separators=(",", ":"))


def _good_dumps(data, fallback):
    return json.dumps(data, separators=(",", ":"))


def test_active_features_are_bound_and_used(reselect):
    calls = []

    def render(node, hooks):
        calls.append(node)
        assert hooks is vdom.HOOKS
        return vdom._render_to_string_py(node)

    _install(reselect, _stub(features=frozenset({"render", "json"}), render_html=render,
                             encode_json=_good_json, dumps=_good_dumps))
    status = _accel.select()
    assert status["active"] and status["features"] == {"render", "json"}
    assert _accel.render_html is render and _accel.dumps is _good_dumps
    assert _accel.encode_json is _good_json
    calls.clear()
    assert vdom.render_to_string(vdom.VNode("p", {}, ["hi"])) == "<p>hi</p>" and len(calls) == 1
    with _accel.override("python"):
        assert _accel.render_html is None
        assert vdom.render_to_string(vdom.VNode("p", {}, ["hi"])) == "<p>hi</p>" and len(calls) == 1
        with _accel.override("rust"):
            assert vdom.render_to_string("x") == "x" and len(calls) == 2
        assert _accel.render_html is None
    assert _accel.render_html is render


def test_override_refuses_unknown_names_and_an_inactive_extension(reselect):
    with pytest.raises(ValueError):
        with _accel.override("c"):
            pass
    _install(reselect, None)
    _accel.select()
    with pytest.raises(RuntimeError, match="not-installed"):
        with _accel.override("rust"):
            pass
    with _accel.override("python"):
        assert vdom.render_to_string("a&b") == "a&amp;b"


# ----------------------------------------------------------------- doctor and the log --


def _accelerator_check():
    return next(c for c in environment_checks() if c["id"] == "accelerator")


def test_doctor_says_pure_python_when_not_installed(reselect):
    _install(reselect, None)
    _accel.select()
    check = _accelerator_check()
    assert check["status"] == "ok" and check["message"].startswith("pure Python (install \"jongo[fast]\"")
    reselect.setenv("JONGO_PURE", "1")
    _accel.select()
    check = _accelerator_check()
    assert check["status"] == "ok" and "JONGO_PURE" in check["message"]


def test_doctor_names_the_active_features(reselect):
    _install(reselect, _stub(features=frozenset({"render", "json"}), render_html=_render_ok, encode_json=_good_json,
                             dumps=_good_dumps))
    _accel.select()
    check = _accelerator_check()
    assert check["status"] == "ok"
    assert check["message"] == f"Rust accelerator jongo-speedups {jongo.__version__} active (json, render)"


@pytest.mark.parametrize("module, words", [
    (_stub(version="0.0.1"), "0.0.1 is installed but not used"),
    (_stub(abi=99), "built for a different jongo"),
    (_stub(features=frozenset({"render"}), render_html=lambda n, h: ""), "self-test"),
])
def test_doctor_warns_j516_when_installed_but_unused(reselect, caplog, module, words):
    _install(reselect, module)
    with caplog.at_level(logging.WARNING, logger="jongo"):
        _accel.select()
    check = _accelerator_check()
    assert check["status"] == "warn" and check["code"] == "J516" and words in check["message"]
    assert check["hint"] == 'pip install -U "jongo[fast]"'
    warnings = [r for r in caplog.records if "J516" in r.getMessage()]
    assert len(warnings) == 1 and words in warnings[0].getMessage()


def test_no_warning_when_pure_by_choice(reselect, caplog):
    _install(reselect, None)
    with caplog.at_level(logging.WARNING, logger="jongo"):
        _accel.select()
        reselect.setenv("JONGO_PURE", "1")
        _accel.select()
    assert not [r for r in caplog.records if "J516" in r.getMessage()]


def test_import_time_selection_honours_jongo_pure(tmp_path):
    code = "import jongo, jongo._accel as a; print(a.status()['reason'])"
    env = {**os.environ, "JONGO_PURE": "1"}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=tmp_path, env=env,
                         timeout=60)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "forced"
