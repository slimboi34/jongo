"""In-process timings of the paths the optional Rust accelerator (jongo-speedups) covers.

    python benchmarks/accel.py                 # Python against Rust, interleaved
    python benchmarks/accel.py --pure          # Python only (no extension needed)
    python benchmarks/accel.py --json out.json --rounds 25

Method
------
One process. Every case is timed in rounds: each round runs an inner loop of the case on
the Python implementation and then on the Rust one (``jongo._accel.override``), so drift
on a busy machine hits both sides alike. The table shows the median per call over the
rounds, and the ratio Python / Rust. The inputs are fixed: the same trees, rows and
bodies every run.

The whole-request cases go through ``app(environ, start_response)``, which is everything
Jongo does for a request but not the HTTP server in front of it. On small endpoints that
server is most of the latency (see benchmarks/README.md), so these numbers are an upper
bound on what a client sees.

The comparison refuses to run against a debug build of jongo-speedups: build it with
``maturin develop --release`` (or install a wheel).
"""
from __future__ import annotations

import argparse
import io
import json
import os
import platform
import secrets
import statistics
import sys
import tempfile
import time

import jongo
from jongo import Jongo, component, db, redirect, server, state, vdom
from jongo.auth import User, authenticate, login
from jongo.html import a, button, div, form, h1, input_, li, p, span, table, td, th, tr, ul
from jongo.http import CSRF_COOKIE, Request

try:
    from jongo import _accel
except ImportError:  # before the accelerator existed: Python only
    _accel = None

live_module = sys.modules["jongo.live"]

# ---------------------------------------------------------------------------
# The app: one of each kind of request

_TMP = tempfile.mkdtemp(prefix="jongo-accel-bench-")
app = Jongo("accel_bench", title="Bench", database=os.path.join(_TMP, "bench.sqlite3"),
            secret_key="accel-bench-secret-key-0123456789", root=_TMP)


class BenchItem(db.Model):
    name = db.Text(max_length=100)
    price = db.Float(default=0.0)
    qty = db.Int(default=0)
    note = db.Text(default="")


@app.route("/json")
def json_endpoint(request):
    return {"message": "hello"}


@app.page("/page")
def page():
    return div(h1("Hello"), p("A server-rendered page."), ul([li(f"row {i}") for i in range(20)]))


@component
def BenchCounter(start=0, label_="count"):
    n = state(start)
    return div(span(label_), button("+", on_click=lambda e: n.set(n.value + 1)), span(n.value), class_="counter")


def rows_tree(items):
    return div(h1("Items"), ul([li(span(item.name), span(f"{item.price:.2f}"), key=item.pk) for item in items]))


def big_table(items):
    return table(
        tr(th("Name"), th("Price"), th("Qty"), th("Note"), th("")),
        [tr(td(i.name, class_=["cell", {"low": i.qty < 5}]), td(f"{i.price:.2f}", style={"textAlign": "right"}),
            td(i.qty), td(i.note, title="note & more"), td(a("open", href=f"/item/{i.pk}?x=1&y=2")),
            key=i.pk, data_id=i.pk) for i in items],
        class_="grid", id="stock")


@app.page("/rows")
def rows():
    return rows_tree(BenchItem.all()[:100])


@app.page("/big")
def big(request):
    """A realistic list page: 200 rows, 5 cells, attributes, a link, two components."""
    items = BenchItem.all()[:200]
    return div(
        h1("Stock", class_="title"), BenchCounter(start=3), BenchCounter(start=9, label_="other"),
        big_table(items),
        form(input_(type="hidden", name="csrf_token", value=request.csrf_token), button("Go"),
             method="post", action="/form"),
    )


@app.page("/me", login_required=True)
def me(request):
    return div(h1(f"Hello {request.user.username}"))


@server
def bench_add(a: int, b: int) -> dict:
    return {"sum": a + b}


@server
def bench_list(limit: int = 100) -> list:
    return [i.to_dict() for i in BenchItem.all()[:limit]]


@app.route("/form", methods=("POST",))
def do_form(request):
    return {"fields": len(request.form), "files": {k: v.size for k, v in request.files.items()}}


@app.route("/login", methods=("POST",))
def do_login(request):
    user = authenticate(request.form.get("username", ""), request.form.get("password", ""), request)
    if user is None:
        return redirect("/login?error=1")
    login(request, user)
    return redirect("/")


@app.channel("room:<int:id>")
def room(request, id):
    return True


@server
def bench_shout(room: int, text: str) -> int:
    return live_module.broadcast(f"room:{room}", {"text": text, "n": 1})


def multipart(fields, files):
    boundary = "----bench" + "x" * 24
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    for k, (filename, data) in files.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{filename}"\r\n'
                   'Content-Type: application/octet-stream\r\n\r\n'.encode() + data + b"\r\n")
    out.append(f"--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def _bytes(n: int, seed: int) -> bytes:
    """Fixed, incompressible-looking bytes (no os.urandom: the inputs are the same every run)."""
    import random
    return random.Random(seed).randbytes(n)


# ---------------------------------------------------------------------------
# Timing


def interleaved(cases: dict, impls: list, rounds: int, inner: int, after=None) -> dict:
    """``{case: {impl: median µs per call}}``; each round runs every case on every impl.

    ``after`` (per case) runs between calls, outside the timed region: cleanup such as
    draining the broadcast subscribers' queues, which isn't part of the request.
    """
    after = after or {}
    results = {name: {impl: [] for impl in impls} for name in cases}
    for _ in range(rounds):
        for name, fn in cases.items():
            cleanup = after.get(name)
            for impl in impls:
                with _use(impl):
                    if cleanup is None:
                        t0 = time.perf_counter()
                        for _ in range(inner):
                            fn()
                        elapsed = time.perf_counter() - t0
                    else:
                        elapsed = 0.0
                        for _ in range(inner):
                            t0 = time.perf_counter()
                            fn()
                            elapsed += time.perf_counter() - t0
                            cleanup()
                    results[name][impl].append(elapsed / inner * 1e6)
    return {name: {impl: statistics.median(ts) for impl, ts in per.items()} for name, per in results.items()}


class _use:
    """Run with one implementation forced (a no-op when only Python exists)."""

    def __init__(self, impl):
        self.cm = _accel.override(impl) if _accel is not None else None

    def __enter__(self):
        if self.cm is not None:
            self.cm.__enter__()

    def __exit__(self, *exc):
        if self.cm is not None:
            self.cm.__exit__(*exc)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--pure", action="store_true", help="time the Python implementation only")
    parser.add_argument("--rounds", type=int, default=25)
    parser.add_argument("--scale", type=float, default=1.0, help="multiply every inner loop (0.2 for a quick look)")
    parser.add_argument("--only", help="run only cases whose name contains this text")
    parser.add_argument("--json", help="also write the results to this file")
    args = parser.parse_args(argv)

    impls = ["python"]
    build = None
    if not args.pure:
        status = _accel.status() if _accel is not None else {"active": False, "reason": "no jongo._accel"}
        if not status["active"]:
            print(f"jongo-speedups is not active ({status['reason']}); run with --pure for Python-only numbers.")
            return 2
        import jongo_speedups
        if jongo_speedups.BUILD_PROFILE != "release":
            print(f"jongo-speedups is a {jongo_speedups.BUILD_PROFILE} build; timings would mislead. "
                  "Rebuild with `maturin develop --release`.")
            return 2
        impls.append("rust")
        build = status

    # Data and fixtures
    db.migrate()
    if BenchItem.count() == 0:
        with db.transaction():
            for i in range(500):
                BenchItem.create(name=f"Item <{i}> & co", price=i * 1.5, qty=i, note="n" * 40)
    if User.count() == 0:
        User.create_user("alice", "correct horse battery")
    client = app.test_client()
    client.get("/json")
    csrf = app.signer.dumps(secrets.token_urlsafe(16))
    client.cookies[CSRF_COOKIE] = csrf
    auth_client = app.test_client()
    auth_client.cookies[CSRF_COOKIE] = csrf
    response = auth_client.post("/login", data={"username": "alice", "password": "correct horse battery"})
    assert response.status == 303, response.status
    import jongo.auth as jauth
    jauth.limiter.reset()

    items = list(BenchItem.all()[:200])
    rows_data = vdom.serialize(rows_tree(items[:100]))
    big_data = vdom.serialize(div(h1("Stock", class_="title"), big_table(items)))
    row_dicts = [i.to_dict() for i in items[:100]]
    plain_rows = vdom.to_json_data(row_dicts)

    form10 = {f"field{i}": f"value number {i} with spaces & symbols=ok" for i in range(10)}
    form10["csrf_token"] = csrf
    mp_small, mp_ct = multipart(form10, {"upload": ("a.bin", _bytes(100 * 1024, 1))})
    mp_big, _ = multipart(form10, {"upload": ("a.bin", _bytes(4 * 1024 * 1024, 2))})
    mp_many, _ = multipart({f"f{i}": "v" * 20 for i in range(900)} | {"csrf_token": csrf}, {})

    def parse(body):
        def run():
            request = Request({"REQUEST_METHOD": "POST", "CONTENT_TYPE": mp_ct, "CONTENT_LENGTH": str(len(body)),
                               "wsgi.input": io.BytesIO(body)})
            return request.form, request.files
        return run

    functions = {
        "render rows tree (303 nodes)": lambda: vdom.render_to_string(rows_data),
        "render big tree (1,412 nodes)": lambda: vdom.render_to_string(big_data),
        "dumps rows tree": lambda: vdom.compact_json(rows_data),
        "dumps big tree": lambda: vdom.compact_json(big_data),
        "dumps 100 plain row dicts": lambda: vdom.compact_json(plain_rows),
        "encode_json 100 row dicts": lambda: vdom.to_json_text(row_dicts),
        "multipart 10 fields + 100 KB file": parse(mp_small),
        "multipart 10 fields + 4 MB file": parse(mp_big),
        "multipart 900 fields": parse(mp_many),
    }
    function_inner = {"render big tree (1,412 nodes)": 4, "dumps big tree": 8, "multipart 10 fields + 4 MB file": 4,
                      "multipart 900 fields": 4}

    def environ(c, method, path, **kw):
        return lambda: c._environ(method, path, **kw)

    requests = {
        "GET /json": environ(client, "GET", "/json"),
        "GET /page (20 li)": environ(client, "GET", "/page"),
        "GET /rows (100 rows)": environ(client, "GET", "/rows"),
        "GET /big (200 rows x 5)": environ(client, "GET", "/big"),
        "GET /big, navigation": environ(client, "GET", "/big", headers={"X-Jongo-Nav": "1"}),
        "rpc add": environ(client, "POST", f"/_jongo/rpc/{bench_add.id}", json={"args": [1, 2], "kwargs": {}}),
        "rpc list (100 rows)": environ(client, "POST", f"/_jongo/rpc/{bench_list.id}",
                                       json={"args": [100], "kwargs": {}}),
        "POST urlencoded (11 fields)": environ(client, "POST", "/form", data=form10),
        "POST multipart 100 KB": environ(client, "POST", "/form", data=mp_small, headers={"Content-Type": mp_ct}),
        "POST multipart 4 MB": environ(client, "POST", "/form", data=mp_big, headers={"Content-Type": mp_ct}),
        "POST multipart 900 fields": environ(client, "POST", "/form", data=mp_many, headers={"Content-Type": mp_ct}),
        "GET signed-in page": environ(auth_client, "GET", "/me"),
        "rpc broadcast to 1,000": environ(client, "POST", f"/_jongo/rpc/{bench_shout.id}",
                                          json={"args": [1, "hello there"], "kwargs": {}}),
        "POST login (PBKDF2)": environ(client, "POST", "/login",
                                       data={"username": "alice", "password": "correct horse battery",
                                             "csrf_token": csrf}),
    }
    request_inner = {"GET /big (200 rows x 5)": 4, "GET /big, navigation": 4, "POST multipart 4 MB": 4,
                     "POST multipart 900 fields": 4, "POST login (PBKDF2)": 1, "GET /rows (100 rows)": 10,
                     "rpc list (100 rows)": 10, "rpc broadcast to 1,000": 10}

    def call(make):
        def run():
            return b"".join(app(make(), _start_response))
        return run

    live_module.MAX_SUBSCRIBERS = max(live_module.MAX_SUBSCRIBERS, 5000)
    subscribers = [live_module.hub.subscribe(["room:1"]) for _ in range(1000)]

    def drain():
        for subscriber in subscribers:
            queue = subscriber.queue
            while not queue.empty():
                queue.get_nowait()

    after = {"POST login (PBKDF2)": jauth.limiter.reset, "rpc broadcast to 1,000": drain}
    request_cases = {name: call(make) for name, make in requests.items()}
    for name, run in request_cases.items():  # every request answers 2xx/3xx before it is timed
        captured = {}
        b"".join(app(requests[name](), lambda status, headers, exc_info=None: captured.setdefault("s", status)))
        assert captured["s"][:1] in "23", (name, captured["s"])
        after.get(name, lambda: None)()

    if args.only:
        functions = {k: v for k, v in functions.items() if args.only in k}
        request_cases = {k: v for k, v in request_cases.items() if args.only in k}

    def inner_for(table, name, default):
        return max(1, round(table.get(name, default) * args.scale))

    print(f"Python {platform.python_version()} ({platform.python_implementation()}), {platform.platform()}")
    print(f"jongo {jongo.__version__}", end="")
    if build:
        print(f", jongo-speedups {build['version']} ({build['build']}, features: {', '.join(sorted(build['features']))})")
    else:
        print(", Python only")
    print(f"{args.rounds} rounds, interleaved; medians in µs per call\n")

    results = {"python": platform.python_version(), "platform": platform.platform(), "jongo": jongo.__version__,
               "speedups": build and {k: (sorted(v) if isinstance(v, frozenset) else v) for k, v in build.items()},
               "rounds": args.rounds, "functions": {}, "requests": {}}
    for title, table_, inner, key in (("Functions", functions, function_inner, "functions"),
                                      ("Whole requests, in-process", request_cases, request_inner, "requests")):
        if not table_:
            continue
        print(title)
        print(f"  {'case':36} {'python':>10}" + (f" {'rust':>10} {'ratio':>7}" if len(impls) > 1 else ""))
        for name, fn in table_.items():
            default = 20 if key == "functions" else 25
            measured = interleaved({name: fn}, impls, args.rounds, inner_for(inner, name, default),
                                   after if key == "requests" else None)[name]
            results[key][name] = {k: round(v, 1) for k, v in measured.items()}
            line = f"  {name:36} {measured['python']:10.1f}"
            if "rust" in measured:
                ratio = measured["python"] / measured["rust"]
                results[key][name]["ratio"] = round(ratio, 2)
                line += f" {measured['rust']:10.1f} {ratio:6.2f}x"
            print(line, flush=True)
        print()
    for subscriber in subscribers:
        live_module.hub.unsubscribe(subscriber)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(results, fh, indent=1)
    return 0


def _start_response(status, headers, exc_info=None):
    return None


if __name__ == "__main__":
    raise SystemExit(main())
