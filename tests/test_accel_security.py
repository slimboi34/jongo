"""Security properties that must hold whichever implementation runs.

Each test runs under ``_accel.override("python")`` and, when jongo-speedups is active,
``_accel.override("rust")``. The renderer and the JSON encoders differ between the two; form
parsing stays in Python on both (the accelerator's multipart step missed its speed gate and was
dropped), and its caps and linear cost are checked under both overrides anyway, so a future
change to that can't slip through. The XSS, CSRF and session tests in the rest of the suite run
in both suite passes (accelerated, and with ``JONGO_PURE=1``).
"""
from __future__ import annotations

import io
import time

import pytest

from jongo import Jongo, _accel, vdom
from jongo.errors import HTTPError, JongoError
from jongo.html import a, div, p, script
from jongo.http import Request
from jongo.vdom import VNode

IMPLEMENTATIONS = ["python", pytest.param("rust", marks=pytest.mark.skipif(
    not _accel.status()["active"], reason="jongo-speedups is not active"))]


@pytest.fixture(params=IMPLEMENTATIONS)
def implementation(request):
    with _accel.override(request.param):
        yield request.param


# ------------------------------------------------------------------------------ rendering --


@pytest.mark.parametrize("url", ["javascript:alert(1)", " JaVa\tScRipt:alert(1)", "\x01javascript:x",
                                 "java\nscript:x", "vbscript:msgbox(1)", "data:text/html,<script>x</script>",
                                 "data:image/svg+xml,<svg onload=x>", "DATA:text/html;base64,PHNjcmlwdD4="])
def test_dangerous_urls_are_dropped(implementation, url):
    html = vdom.render_to_string(div(a("x", href=url), VNode("img", {"src": url}, []),
                                     VNode("form", {"action": url, "formaction": url}, [])))
    assert "href" not in html and "src" not in html and "action" not in html, html


@pytest.mark.parametrize("url", ["/ok?a=1&b=2", "https://example.test/", "mailto:x@example.test",
                                 "data:image/png;base64,AAAA"])
def test_safe_urls_are_kept_and_escaped(implementation, url):
    html = vdom.render_to_string(a("x", href=url))
    assert html == f'<a href="{url.replace("&", "&amp;")}">x</a>'


def test_handlers_and_injected_names_are_dropped(implementation):
    props = {"onclick": "steal()", "ONLOAD": "x", "on:click": "x", "srcdoc": "<script>", "SrcDoc": "x",
             "a b": "1", "\"><script>alert(1)</script>": "1", "x onmouseover=alert(1)": "1", "é": "1"}
    assert vdom.render_to_string(VNode("p", props, ["t"])) == "<p>t</p>"


def test_text_and_attribute_values_are_escaped(implementation):
    html = vdom.render_to_string(div("<script>alert(1)</script>", title='"><img src=x onerror=alert(1)>',
                                     data_x="a'b"))
    assert html == ('<div title="&quot;&gt;&lt;img src=x onerror=alert(1)&gt;" data-x="a&#x27;b">'
                    "&lt;script&gt;alert(1)&lt;/script&gt;</div>")


def test_raw_text_cannot_close_its_element(implementation):
    assert vdom.render_to_string(script("a</script><img src=x onerror=alert(1)>")) == \
        "<script>a<\\/script><img src=x onerror=alert(1)></script>"


def test_style_values_cannot_add_declarations(implementation):
    html = vdom.render_to_string(p("x", style={"color": "red; background: url(javascript:x)", "top": "1px"}))
    assert html == '<p style="top: 1px">x</p>'


def test_invalid_tags_are_refused(implementation):
    with pytest.raises(JongoError) as caught:
        vdom.render_to_string(VNode("img src=x onerror=alert(1)", {}, []))
    assert caught.value.code == "J112"


def test_page_data_cannot_end_its_script_block(implementation, tmp_path):
    app = Jongo("accel_security", root=tmp_path, secret_key="k" * 40)

    @app.page("/")
    def home():
        return div("</script><!-- <script>alert(1)</script>", title="</script>")

    page = app.test_client().get("/").text
    boot = page.split('<script id="jongo-data" type="application/json">', 1)[1].split("</script>", 1)[0]
    assert "<" not in boot and "\\u003c/script>" in boot


# ------------------------------------------------------------------------------------ JSON --


def test_data_cannot_smuggle_a_node(implementation):
    text = vdom.to_json_text({"$v": {"t": "script", "c": ["alert(1)"]}, "$$v": 1}, browser=True)
    assert text.startswith('{"$$v":') and '"$$$v":1' in text


def test_functions_are_refused(implementation):
    with pytest.raises(JongoError) as caught:
        vdom.to_json_text({"handler": print})
    assert caught.value.code == "J111"


# ------------------------------------------------------------------------------- multipart --


def _request(body: bytes, boundary: bytes = b"B") -> Request:
    return Request({"REQUEST_METHOD": "POST", "PATH_INFO": "/form",
                    "CONTENT_TYPE": "multipart/form-data; boundary=" + boundary.decode(),
                    "CONTENT_LENGTH": str(len(body)), "wsgi.input": io.BytesIO(body)})


def _body(heads, data=b"value") -> bytes:
    return b"".join(b"--B\r\n" + head + b"\r\n\r\n" + data + b"\r\n" for head in heads) + b"--B--\r\n"


CD = b'Content-Disposition: form-data; name="f"'


def _refusal(body):
    with pytest.raises(HTTPError) as caught:
        _request(body).form
    return caught.value.status, caught.value.code, caught.value.message


def test_part_count_cap(implementation):
    assert _refusal(_body([CD] * 1001)) == (413, "J212", "The form has more than 1000 parts")
    assert len(_request(_body([b'Content-Disposition: form-data; name="f%d"' % i for i in range(1000)])).form) \
        == 1000


def test_header_line_and_parameter_caps(implementation):
    lines = _refusal(_body([b"\r\n".join([CD] + [b"X-A: 1"] * 64)]))
    assert lines == (400, "J212", "Malformed multipart form: a part has more than 64 header lines")
    params = _refusal(_body([CD + b"".join(b"; x%d=1" % i for i in range(64))]))
    assert params == (400, "J212", "Malformed multipart form: a part's header has more than 64 parameters")


def test_unending_or_oversized_headers(implementation):
    expected = (400, "J212", "Malformed multipart form: a part's headers don't end (or are over 16 KB)")
    assert _refusal(b"--B\r\n" + CD + b"\r\nvalue\r\n--B--\r\n") == expected
    assert _refusal(b"--B\r\n" + CD + b"; x=\"" + b"a" * 17000 + b"\"\r\n\r\nvalue\r\n--B--\r\n") == expected


def _seconds(body: bytes, boundary: bytes, repeats: int = 5) -> float:
    best = float("inf")
    for _ in range(repeats):
        request = _request(body, boundary)
        start = time.perf_counter()
        try:
            request.form
        except HTTPError:  # a quick refusal is a fine outcome; only the cost matters
            pass
        best = min(best, time.perf_counter() - start)
    return best


LONG = b"BOUNDARY"


def _long_body(heads, data=b"value") -> bytes:
    return b"".join(b"--" + LONG + b"\r\n" + head + b"\r\n\r\n" + data + b"\r\n" for head in heads) \
        + b"--" + LONG + b"--\r\n"


# Each shape at n and 2n. Look-alikes are one byte short of the delimiter, so they are scanned
# past rather than counted against the part cap.
SCALING = {
    "many semicolons in a header": lambda n: _long_body([CD + b";" * 60 + b' x="' + b";" * (n // 8) + b'"']),
    "boundary look-alikes mid-line": lambda n: _long_body([CD], data=b"x--BOUNDAR" * n),
    "look-alikes at line starts": lambda n: _long_body([CD], data=b"\r\n--BOUNDARx" * n),
    "long CR runs": lambda n: _long_body([CD], data=b"\r" * (n * 8)),
    "CR runs in headers": lambda n: _long_body([CD + b"\r" * 15000] * (n // 4000)),
    "16 KB headers": lambda n: _long_body([CD + b'; x="' + b"a" * 16000 + b'"'] * (n // 4000)),
    "many small parts": lambda n: _long_body([b'Content-Disposition: form-data; name="f%d"' % i
                                              for i in range(n // 100)]),
}


@pytest.mark.parametrize("shape", list(SCALING))
def test_parse_cost_is_linear(implementation, shape):
    make = SCALING[shape]
    small, large = _seconds(make(40000), LONG), _seconds(make(80000), LONG)
    # Twice the input, at most three times the time (best of five, with a floor for timer noise).
    assert large <= 3 * small + 0.002, (shape, small, large)
