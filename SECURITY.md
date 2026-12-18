# Security policy

## Supported versions

Only the latest release of Jongo on PyPI gets security fixes. Upgrade with
`pip install -U jongo`.

## Reporting a vulnerability

Please report it privately. Do not open a public issue.

Use GitHub's private vulnerability reporting:
<https://github.com/slimboi34/jongo/security/advisories/new>
(the **Security** tab, then **Report a vulnerability**).

Include the Jongo version, a minimal reproduction, and what an attacker gains.
You should get a reply within a week. Once a fix is released, the advisory is
published and you are credited unless you ask not to be.

## Trust model of the MCP endpoint and the agent CLI

What Jongo promises about the agent surfaces (guide §27), so a report can say which promise
broke.

**Nothing is exposed by default.** A function is an MCP tool or a CLI command only if it is
marked with `@app.tool` (or passed to `app.mcp(tools=[...])`, the 0.6.0 form). There is no
HTTP endpoint until `app.mcp()` is called. `jongo mcp`, the developer server, runs on the
developer's machine as the developer and offers every `@server` function; it has no network
listener.

**Who may call over HTTP**, checked on every request in this order:

1. A bearer token that matches `JONGO_MCP_TOKEN` (every scope), an entry of
   `app.mcp(tokens=...)` (its scopes), or what `auth=` returns. The keys of `tokens=` are the
   names of environment variables; the secrets are never in the source. Every configured token
   is compared on every request with `hmac.compare_digest`, all of them (no early exit), and a
   token shorter than 16 characters is never accepted (`jongo doctor` reports it, `J514`). An
   exception from `auth=` refuses the request.
2. A request carrying a browser `Origin` from another site, or `null`, is refused with 403.
3. Any other `Authorization` header (a wrong token, another scheme) is refused with 401.
4. Without a token, only under `jongo dev` (and not when `JONGO_ENV=production`), a request
   whose peer is loopback and whose `Host` is `localhost` or `127.0.0.1` is the local operator.
   Checking both the peer and the `Host` stops a web page from reaching a local server by DNS
   rebinding.
5. Everything else is 401 with `WWW-Authenticate: Bearer realm="jongo-mcp"`.

A token is never read from the query string. Cookies carry no authority on the endpoint (it is
exempt from the CSRF check): a call runs as the token's user, else `act_as`, else anonymously.

**Scopes.** Lists of tools, resources and prompts are filtered by the caller's scopes, and a
call to a tool outside them gets exactly the answer a call to a nonexistent tool gets, so a
token can't learn what it may not use. The `jongo_*` developer tools need the scope
`jongo:dev`.

**Every call is checked the same way** on every surface (MCP, CLI, browser): scopes, then
`login_required`/`admin_required`, then the rate limit, then each argument coerced to its type
hint (unknown arguments refused), then the call, then the result against the declared output
schema. A resource template variable is one percent-decoded path segment, coerced to its type.

**No secrets in output.** The `Authorization` header is never logged, recorded in
`jongo status` or echoed in an error. `jongo mcp config`/`install`, `describe`, the CLI
manifest and the generated AGENTS.md name token variables, never their values. In production a
tool error from the app's own code says `Server error` and its code; tracebacks and log
messages pass through the redactor.

**Descriptions are source code.** Tool, resource and prompt descriptions come from the
decorators and docstrings only (a non-`str` description is refused at definition; control
characters are removed), so data in the database can't inject instructions into a tool list.
Tool results do carry data, and so do the `list=` entries of a resource template, which the
app chooses to publish.

**The agent CLI** never reads stdin unless given `-`, never prompts unless stdin and stdout
are both a terminal, and refuses a destructive command without `--yes` off a terminal (exit
status 5). There is no environment variable that implies `--yes`. Run locally it is the
operator's own access (every scope); `--url` mode is a token holder like any other.

**Known limits.** OAuth isn't supported (static bearer tokens, or your own `auth=`). Rate
limits and the table that matches a separate cancel notification to a running call are kept
per process.


## Standalone tool servers (guide §26)

A tool server holds credentials for another system and acts with them on behalf of a model
that can be steered by anything it reads. The controls, by threat:

| threat | control | where |
|---|---|---|
| indirect prompt injection in results | `untrusted` marking, invisible characters removed; capabilities bound what an obeying model reaches | `tools.run_tool`, `guard.clean` |
| a tool wider than its purpose | declarations; helpers refuse the rest (`J441`-`J451`); strict-mode tripwire (`J459`); lints (`J520`-`J533`) | `jongo/guard/_core.py`, `jongo/lint.py` |
| secrets reaching the model, logs, argv, configs | `app.secret` + the redactor (values, base64, URL-encoded); install entries name variables only | `_core.Secret`, `_core.Redactor`, `_install.py` |
| SSRF, metadata, DNS rebinding, redirects | resolve once, classify every address, connect to the vetted address, no redirects unless declared, credentials dropped on origin change | `_core.HttpClient` |
| path traversal, links, special files, TOCTOU | `O_NOFOLLOW` + `dir_fd` walk, regular files only, same device | `_core.Root` |
| command injection | argument lists only, declared programs pinned to absolute paths, `--` | `_core.run_program` |
| local HTTP: browser, rebinding, LAN | 127.0.0.1 by default, Host check (`J471`) for every loopback spelling, Origin check, tokens (`J470` beyond loopback), `--scopes` bounding every principal, unauthenticated `/health` says only `{"ok": ...}` | `jongo/toolserver.py`, `McpServer._bounded` |
| connection exhaustion (idle, trickling, crowding clients) | 64 connections at most and 8 per peer address (IPv6 by /64); one request per connection; a new connection over a cap evicts the oldest unauthenticated one (503 and close from the accept loop when there is none; authenticated connections are never evicted); header deadline 5 s (before authentication) and body deadline 30 s measured from the start, not per byte; many peers, bandwidth floods and TLS are a reverse proxy's job | `toolserver._http_server_classes` |
| rug pull across versions | definitions digest, `tools.lock`, `--expect-digest` (`J472`) | `jongo/lockfile.py` |
| exhaustion | per-tool timeout, output cap, concurrency cap, stdio line cap | `tools.run_limited` |
| no record | the audit log (0600, O_APPEND, no values unless declared, never secrets) | `jongo/audit.py` |

**Residual risks.** A malicious dependency runs with the server's rights. The tripwire is not
a sandbox: it doesn't limit reads, and `ctypes`, a C extension, a function captured before the
tripwire was installed or a permitted child process can step around it (threads the tool starts
carry the call's scope; a raw `_thread.start_new_thread` escapes on Python 3.10 and 3.11). A
timed-out tool body can't be stopped: it keeps its slot and may still finish what it started.
A descendant of a declared program that starts its own session escapes the group kill. A C
extension or child process writing to descriptor 2 bypasses stderr redaction. A model can still
obey injected text within what the server allows. On Windows the file checks are best effort.
For untrusted servers, add a container or an OS sandbox.

**Fixed before 0.9.0 shipped:** `--url` mode followed redirects with the bearer token; stdio
let raw writes to fd 1 into the protocol; the CLI printed tracebacks (and an upstream token) in
its JSON envelope; failing tools left nothing on stderr; `mcp install` wrote inside
site-packages and double-quoted `${VAR}`; the manifest named a file inside site-packages.

**Review round 1, the agent CLI and `--url`:** the CLI's envelope has descriptor 1 to itself (a
tool's `os.write(1, ...)`, C extension or child process writes to stderr, so it can't put a
forged envelope in front of the real one); `--url` ignores proxy variables, refuses plain http
to another machine without `--insecure-http`, refuses credentials in the URL, never repeats the
URL's path or query in an error, and caps the response at 64 MiB; untrusted marking covers the
CLI's errors, `--text` and `--raw`; `--audit-log -` writes through a non-blocking queue (records
dropped and counted when stderr isn't read: use a file path for complete records); the
scaffold's publish workflow builds with a pinned `uv build` in a job without `id-token`, and
only the publish job can request the PyPI token.

**Review round 1, the guard core and the tool pipeline** (each finding has a regression test that
failed before its fix): `sqlite_readonly` refuses writes, ATTACH, VACUUM INTO, schema changes and
every PRAGMA outside a read-only list (an authorizer), and checks the file it opened; a declared
program runs with its declared name as `argv[0]` (`xzcat` ran as `xz`, `rvim` as unrestricted
`vim`), a string `cwd` is refused; Upstream path variables refuse dot segments; a redirect to
another origin drops every header carrying a secret; a root is held open (a replaced root no
longer moves), hard links are refused unless declared, streams are capped, an overwrite keeps
the mode; the HTTP client refuses superscript digits, non-Latin-1 header values (without echo)
and a Host header, decodes only safe charsets and keeps its deadline on `Connection: close`;
more metadata addresses; redaction covers case, hex, partial percent-encoding, JSON escapes,
base64 at any alignment, zero-width interleaving and overlapping secrets, and keeps JSON valid;
one canonical invisible-character set (variation selectors included); the tripwire's bypasses
(`dir_fd`, `chdir`, the temp dir, planted bytecode, sqlite, FIFOs, multiprocessing, raw
`fork_exec`, listeners, reverse lookups, executor threads) are closed; the lint follows aliases,
`getattr`, `__import__` and comprehensions and flags option injection (`J535`); `mcp install`
writes through no symlinked directory. In the tool pipeline: clean() has no depth limit;
resource, prompt and progress texts are redacted; generators, `to_dict()`, prompts and `list=`
run inside the call's deadline, slot and strict mode, and no call runs inline; `list=` output is
out of the definitions digest; the output cap measures the text as sent and errors are capped;
a timeout says the call may still be running (not retryable for destructive tools) and is
audited twice; a stuck server exits 7; untrusted marking covers errors and sits beside
`structuredContent`; stderr and logging from tool code are redacted.

**Review round 2, serving and the CLI:** one peer address may hold at most 8 of the standalone
HTTP server's 64 connections (round 1's total cap let one unauthenticated client hold all 64 and
starve a token holder), refused connections are closed by the accept loop at once, and the
pre-authentication header deadline is 5 s. The built-in server is not meant to face the internet
alone: put a reverse proxy in front of any non-loopback bind. The agent CLI no longer points
descriptor 1 back at the original stdout when a command ends, so an `atexit` handler can't write
a second, forged envelope after the real one.

**Review round 2:** the tripwire refuses `ATTACH` of an expression and guards `_sqlite3`; every
Unicode default-ignorable character is invisible (and masked when it splits a secret); a
cross-origin redirect keeps only Accept, Accept-Language, Content-Type and User-Agent; trimmed dot
segments are refused; Root streams can't seek or truncate past `max_bytes`; `argv[0]` is the path
found and the group dies with the program; wrapped base64, HTML references and double
percent-encoding are redacted; more lint evasions are caught; `print()` from a tool is redacted
on every transport; the output cap measures the bytes each transport sends; a prompt's refusal
keeps its code and an untrusted resource's errors are marked.

**Review round 3:** strict-mode `ATTACH`/`VACUUM INTO`/`sqlite3.connect` accept only plain paths
inside the write roots (every URI form refused, no URI parsing); a cross-origin 307/308 with a
body is refused; the wrapped-base64 redaction pass is linear; the lint catches keyword and
aliased `execute` and says it is best-effort. The per-peer cap keys IPv6 by /64; a secret split
by `flush()` is still masked. Not redacted: `os.write(1/2)`, `sys.stdout.buffer`/`sys.stderr.buffer`,
duplicated descriptors, C extensions, child processes.

**Review round 4, serving and the CLI:** idle or anonymous connections from the same address as a
real client (8 sockets from `127.0.0.1`) no longer lock it out: a new connection over a cap evicts
the oldest connection that hasn't authenticated. The CLI's saved stdout is close-on-exec at
descriptor 1024 or above, so a tool writing a forged envelope to descriptors 3-255 can't reach
it (code that scans every descriptor still could). A malformed `--url` is `J517` (exit 2), not a
traceback.
