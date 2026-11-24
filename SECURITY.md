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

What Jongo promises about the agent surfaces (guide §26), so a report can say which promise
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
