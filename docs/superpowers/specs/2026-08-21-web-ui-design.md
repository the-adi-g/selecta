# Web UI — design

**Status:** approved, not yet implemented
**Date:** 2026-08-21

A minimal browser front-end for selecta, usable interchangeably with the CLI.

## Goal and non-goals

Give selecta a barebones button UI in the browser: see pipeline state, trigger
the pipeline steps, watch the log stream, and edit the watchlist and queue —
without a build step, an npm tree, or an Electron shell.

**Non-goals for this iteration.** No library browser (BPM/key/genre tables) —
that overlaps with what rekordbox already does well. No multi-user access, no
remote hosting, no authentication beyond a local token. No config editing:
`settings.yaml` stays the source of truth and is read-only from the browser.

## Why this is small

`cli.py` is already a thin renderer over `pipeline.py`. Every step is a plain
function of `(db, ctx)` returning a result object:

```python
_render_sync(sync_step(db, pipeline_ctx), pipeline_ctx)
_render_dedup(dedup_step(db))
```

The web UI is a **second renderer over the same functions**. No business logic
moves and none is duplicated. Both front-ends resolve paths through
`resolve_paths`, load the same `settings.yaml`, and open the same
`pipeline.db`, so "interchangeable with the CLI" is a property of the
architecture rather than something kept in sync by hand.

Every number the status panel needs already exists as a `Database` method —
`status_counts`, `last_sync_run`, `queue_status_counts`, `queue_by_status`,
`stale_memberships`. `/api/status` serialises those; it computes nothing.

## Dependencies

**None.** The server is `http.server` from the standard library and the page is
one HTML file with inline CSS and JS. This keeps golden rule 5 (license
discipline) a no-op — no new entry in `LICENSES.md`, no AGPL-compatibility
review — and keeps the core install unchanged.

The cost is roughly 200 lines instead of 80: routing, SSE framing, and query
parsing are hand-rolled. That is a deliberate trade of code we own against
dependencies we would have to vet and carry.

## Module layout

```
src/selecta/locking.py          cross-process pipeline lock (no web dependency)
src/selecta/web/__init__.py
src/selecta/web/server.py       routing, SSE, auth — HTTP only, no pipeline logic
src/selecta/web/runner.py       background job thread, state machine, log buffer
src/selecta/web/static/index.html
```

`server.py` stays deliberately dumb: parse the request, call a `pipeline.py`
step or a `Database` method, serialise the result. Any logic that starts
accumulating there belongs in `pipeline.py`, where the CLI can reach it too.

## The pipeline lock

**This is a pre-existing bug, and it is fixed first, in its own commit, before
any web code.** Nothing today prevents two concurrent `selecta run`s: the
result is two sockseek processes writing into one library and two writers on
one SQLite file. Today that requires the user to do it by accident. Once a
GUI exists it is a certainty — someone clicks **Run** while a terminal sync is
in flight.

`locking.py` exposes:

```python
@contextmanager
def pipeline_lock(paths: AppPaths) -> Iterator[None]:
    """Exclusive, cross-process. Raises AlreadyRunning(pid) if held."""
```

Implemented with `fcntl.flock(fd, LOCK_EX | LOCK_NB)` over
`<data_dir>/pipeline.lock`, which holds the owning PID so the error message can
name it. `flock` is released by the OS when the process dies, so a crashed run
never strands the lock — the failure mode that makes lockfile-by-existence
unusable.

Both front-ends take it. The CLI's mutating commands (`run`, `sync`, `scan`,
`analyze`, `tag`, `dedup`, `import`) wrap their body in it and exit non-zero
with `a run is already in progress (pid 1234)`. The web runner takes it before
starting a job and returns HTTP 409 with the same message.

POSIX-only. That matches the project's stated Linux-first, macOS-supported
scope; no Windows support is claimed anywhere else either.

Read-only commands (`status`, `history`) do **not** take the lock — inspecting
state while a run proceeds is legitimate and useful.

## Security

The server binds `127.0.0.1` only, never `0.0.0.0`.

Loopback binding alone is **not** sufficient once the API can mutate state. Any
page open in the same browser can issue `POST http://127.0.0.1:8765/api/watchlist`
or start a run, and the user would never see it. This is ordinary CSRF, and
"it's only localhost" is precisely the reasoning that makes it exploitable.

Two mitigations, neither of which needs a dependency:

1. **Token.** `serve` generates a `secrets.token_urlsafe(32)` at startup and
   prints `http://127.0.0.1:8765/?token=…`. The page keeps it in memory and
   sends it as `X-Selecta-Token`. Every mutating endpoint requires it and
   compares with `secrets.compare_digest`. The token lives in memory only — it
   is never written to disk or to the log.
2. **Origin/Host check.** Requests whose `Origin` or `Host` header is not our
   own loopback address are rejected before routing. This blocks the
   cross-origin form post that the token alone would still permit if the token
   ever leaked into a URL bar or shell history.

If either mitigation were dropped, the write endpoints would have to go with
them and the first iteration would ship read-only.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/` | — | the single HTML page |
| GET | `/api/status` | — | counts by status, last sync, queue depth, stale memberships |
| GET | `/api/events` | — | SSE: log lines and job-state transitions |
| POST | `/api/jobs/{step}` | token | start `run`\|`sync`\|`scan`\|`analyze`\|`tag`\|`dedup`; 409 if busy |
| GET | `/api/watchlist` | — | watched sources |
| POST | `/api/watchlist` | token | add a source (same validation as `selecta add`) |
| DELETE | `/api/watchlist/{source}` | token | unwatch (same as `selecta unwatch`) |
| GET | `/api/queue` | — | pending and failed queue rows |
| POST | `/api/queue` | token | enqueue a query or Spotify URL |

Unknown paths return 404 as JSON. Method mismatches return 405. Errors are
`{"error": "..."}` with a real status code, never a 200 carrying a failure.

Watchlist and queue writes call the **same functions** the CLI commands call,
so validation, normalisation, and history events are identical by construction.

## Job execution and log streaming

`runner.py` owns at most one job. Its state is
`idle | running | finished | failed`, plus the step name and start time.

Starting a job: acquire `pipeline_lock`, spawn a daemon thread running the
pipeline steps, return immediately. The thread holds the lock for its whole
life and releases it in a `finally`.

Log streaming attaches a `logging.Handler` to the existing `APP_NAME` logger
that appends formatted records to a bounded `collections.deque` (cap ~2000
lines, so an hour-long sync cannot exhaust memory) and wakes SSE subscribers.
Subscribers receive the buffered backlog on connect, then live lines. This is
the same logger the terminal renders — there is no second logging path to
drift.

SSE is chosen over WebSockets because the traffic is one-directional and SSE is
a few lines of framing over plain HTTP, whereas WebSockets would mean
implementing the handshake and frame protocol by hand.

## The page

One file, inline CSS and JS, no framework, no build. Three regions:

- **Status** — the `/api/status` payload. Refreshed on every job-state
  transition received over SSE, plus a 10-second poll so that changes made by a
  *CLI* invocation (which the server has no way to observe) still surface
  without a manual reload.
- **Actions** — one button per step. All disabled while a job runs, with the
  active step marked.
- **Log** — an auto-scrolling `<pre>` fed by the SSE stream.

Below those, two small forms for adding/removing a watchlist source and
enqueuing a track, each listing current entries with a remove control.

Plain, legible, unstyled beyond what makes it readable. The point of this
iteration is proving the concept, not the visual design.

## Testing

Golden rule 3 says no real network in tests. Loopback to a server this test
started in-process is not external network, and the suite still passes fully
offline; the distinction is worth stating explicitly since a reviewer will
reasonably pause at "the web tests bind a socket".

- **Handlers** — exercised directly with fake request objects. The bulk of the
  coverage, and fast.
- **Integration** — a handful of tests start the server on port 0 and drive it
  with `http.client`: status round-trip, 409 while busy, 403 without a token,
  403 on a foreign `Origin`.
- **Lock** — acquire twice in one process and across a subprocess; assert the
  second raises `AlreadyRunning` carrying the first PID; assert the lock frees
  when the holder dies.
- **Runner** — with the pipeline steps stubbed, assert state transitions and
  that log lines reach a subscriber.

No test performs a real sync, download, or Spotify call.

## Risks

**A hand-rolled server is a security surface.** Mitigated by binding loopback,
requiring a token on writes, checking Origin, and serving exactly one static
file from a fixed path — no user-controlled path is ever joined to the
filesystem, so there is no directory-traversal vector.

**`http.server` is single-threaded by default.** An SSE connection would block
every other request. `ThreadingHTTPServer` is required, not optional.

**Scope creep toward a rekordbox replacement.** The library browser was
deliberately excluded. If it returns, it should be a separate decision with its
own justification.
