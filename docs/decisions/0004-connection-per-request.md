# ADR-0004: A fresh SQLite connection per request and per op

## Status
Accepted (recorded 2026-12-19)

## Context
Sync endpoints run in FastAPI's threadpool and WebSocket ops run in
worker threads (`anyio.to_thread`). A `sqlite3.Connection` must not be
used by two threads at the same time.

## Decision
Open one connection per HTTP request (the `get_db` dependency) and one
per WebSocket op, never shared between them.

Two refinements found in December 2026:
- FastAPI may run a dependency's setup, the endpoint and the teardown
  on different worker threads, so `get_db` opens its connection with
  `check_same_thread=False`. It is still used by one request at a time,
  one step after another. Before this, `close()` landing on another
  worker caused an intermittent 500.
- The schema script, WAL switch and migrations run once per database
  file per process instead of on every connect. Measured in-process,
  1000 connect+close: median 203 us before, 26 us after.

## Alternatives Considered
- **One shared connection with a lock.** Serialises every request
  behind one lock and makes long reads block writes.
- **A connection pool.** More code for little gain: opening a SQLite
  connection now costs about 26 us.
- **An async driver (aiosqlite).** Runs its own thread per connection
  anyway, and would mean rewriting every query path.

## Consequences
- No connection state leaks between requests.
- A database file replaced while the app runs is set up again on the
  next connect (keyed by device and inode, empty files always).
