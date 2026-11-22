# Benchmarks

Three endpoints, three frameworks, one command:

```bash
python benchmarks/bench.py                          # all of them
python benchmarks/bench.py --only jongo --requests 4000 --concurrency 32
```

The apps are in [apps/](apps/) — the same three endpoints in each framework:

| Endpoint | What it does |
|---|---|
| `/json` | return `{"message": "hello"}` |
| `/page` | render a small server-side page (a heading and 20 list items) |
| `/rows` | read 100 rows from SQLite and render them |

## Method, and what is and is not fair

- **Jongo and Django both run under the same gunicorn configuration** (1 worker, 8 threads),
  so that comparison is like for like.
- **FastAPI runs under uvicorn** because it is ASGI. That is a different server model, not
  just a different framework, and a large part of the gap below is the server.
- The Django and FastAPI pages build HTML by string concatenation — no template engine, no
  ORM in FastAPI's case. That makes them a *generous* baseline, not a hobbled one.
- Load is generated in-process by `bench.py` over keep-alive connections, after a warm-up.

## Results

One laptop (Apple Silicon, Python 3.12), 3000 requests at concurrency 16, requests/second:

| | `/json` | `/page` | `/rows` |
|---|---|---|---|
| Jongo (WSGI) | 2530 | 2315 | 791 |
| Django (WSGI) | 2591 | 2508 | 856 |
| FastAPI (ASGI) | 6970 | 6835 | 1597 |

**Read these numbers with the variance in mind.** Across repeated runs on this machine the
same configuration moved by ±30% — Jongo's `/json` came out at 2333, 1826, 1496 and 2530 on
four runs, and Django's `/page` at 2225, 1737, 1062 and 2508. Anything inside that band is
noise. Because whole runs drift together, the *ratio* between two frameworks in the same run
is worth more than either number, and that is what the analysis below uses. Run it on
hardware you care about before drawing a conclusion.

What was consistent across every run:

1. **FastAPI on uvicorn is 3-4x faster on the simple endpoints.** ASGI plus a minimal
   framework is hard to beat when there is nothing to render.
2. **Jongo and Django trade places on `/json` and `/page`** - the differences there are
   inside the noise band.
3. **`/rows` is the endpoint that separates them**, and it is where Jongo has moved most.

## Why `/rows` costs Jongo more

Jongo renders the page for two audiences: HTML for the first paint, and a JSON tree so the
browser can hydrate and take over. Django's endpoint builds a string and stops. That second
audience is the whole point - it is what makes the page interactive without a second
codebase - but it is not free, and `/rows` is where you see the bill.

It used to be a much bigger bill. Two rounds of work on the render path:

| | Jongo `/rows` over Django `/rows` | in-process per request |
|---|---|---|
| Before | 0.51x (about half Django's throughput) | 0.799 ms |
| After removing the re-parse and per-node tag validation | - | 0.715 ms |
| After rendering straight from the serialised tree | **0.92x** | **0.512 ms** |

The largest win was structural. The page path used to serialise the tree to JSON, rebuild a
second VNode tree from that JSON, and render *that* to HTML - the round trip existed so the
server's HTML and the browser's hydration data could not drift apart. Rendering directly
from the serialised data keeps that guarantee in a stronger form (there is now one object,
not a copy) and removes a whole pass and a whole tree from every request.

Profiling one request today (100 rows, ~500 nodes):

| | share of request |
|---|---|
| `render_to_string` (HTML) | ~42% |
| `serialize` (the hydration tree) | ~14% |
| the page function, including the ORM | ~32% |
| the ORM query itself | ~10% |

`build` - previously ~19% on its own - no longer appears. What remains is one walk to
produce the data and one to render it, which is the cost of the model rather than a defect.
For a page that is never interactive, Django's single pass is still cheaper and Jongo has
nothing to offer it.

## The optional Rust accelerator (`jongo[fast]`)

[accel.py](accel.py) times the paths the accelerator covers, Python against Rust in one
process:

```bash
python benchmarks/accel.py            # needs jongo-speedups, built with --release
python benchmarks/accel.py --pure     # Python only
```

Each round runs every case on the Python implementation and then on the Rust one
(`jongo._accel.override`), 25 rounds, and the table shows the median per call. The
whole-request cases go through `app(environ, start_response)`: everything Jongo does for a
request, but not the HTTP server in front of it.

One run of 0.8.0 (Apple Silicon, macOS 26.1, Python 3.12.13; the machine was shared with other
work, load average about 5). A second run agreed within a few percent on every ratio.

| Function | Python | Rust | |
|---|---|---|---|
| render the rows tree (303 nodes) | 120.2 µs | 34.1 µs | 3.53x |
| render the big tree (1,412 nodes) | 1,188.2 µs | 267.5 µs | 4.44x |
| compact JSON of the rows tree | 64.9 µs | 35.3 µs | 1.84x |
| compact JSON of the big tree | 414.6 µs | 217.3 µs | 1.91x |
| compact JSON of 100 plain row dicts | 37.7 µs | 24.4 µs | 1.54x |
| `to_json_data` + JSON of 100 row dicts | 102.7 µs | 25.9 µs | 3.97x |

| Request, in-process | Python | Rust | |
|---|---|---|---|
| `GET /json` | 17.9 µs | 16.6 µs | 1.08x |
| `GET /page` (20 list items) | 56.6 µs | 44.0 µs | 1.29x |
| `GET /rows` (100 rows from SQLite) | 539.4 µs | 410.6 µs | 1.31x |
| `GET /big` (200 rows x 5 cells, attributes, two components) | 3,553.8 µs | 2,311.1 µs | 1.54x |
| `GET /big` as a navigation (JSON) | 3,963.3 µs | 2,485.6 µs | 1.59x |
| server call returning 1 small dict | 39.3 µs | 36.6 µs | 1.07x |
| server call returning 100 rows | 307.5 µs | 224.1 µs | 1.37x |
| signed-in page | 93.1 µs | 91.0 µs | 1.02x |
| urlencoded form, 11 fields | 62.5 µs | 59.6 µs | 1.05x |
| multipart, 900 fields / 4 MB file | 2,552.1 / 1,107.1 µs | 2,557.1 / 1,098.6 µs | 1.00x / 1.01x |
| login (PBKDF2) | 37.1 ms | 37.4 ms | 0.99x |

Reading it:

- The gain is in rendering and in JSON: large pages and server calls that return many rows.
  The rest of a request (routing, sessions, the ORM, your code) is unchanged, so a whole page
  gains less than its render does.
- Multipart parsing is Python in both columns. A Rust parser was built and measured (10.7x on
  900 fields) but missed its target on a 4 MB upload (2.8x, against 4x): the part-count check
  that runs first, in Python, is about 300 µs of the 1,010 µs Python parse there, so it isn't
  shipped.
- The small requests gain a little because `json_response` no longer sets up `json.dumps` per
  call. On endpoints like these the HTTP server is most of a request's time over a socket (see
  above), and it isn't touched.
- The accelerator holds the GIL while it works: it cuts CPU per request, but adds no
  parallelism. Free-threaded Python runs the pure Python.

## What is not measured here

Cold start, memory, concurrency beyond 16, PostgreSQL, real network latency, TLS, static
files, and the thing the whole framework exists for: how long it takes a person to build
and change a feature.

## Diagnostics

[diagnostics/](diagnostics/) measures something other than speed: across 19 scripted broken
apps, does the failure output carry a stable error code, a fix hint, the file and line, and
JSON? Results for 0.4.0 and 0.5.0 are in [diagnostics/RESULTS.md](diagnostics/RESULTS.md).
