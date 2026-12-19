# Collab Board — Real-time Collaborative Boards

[![CI](https://github.com/mr-mohamad-mr/collab-board-realtime/actions/workflows/ci.yml/badge.svg)](https://github.com/mr-mohamad-mr/collab-board-realtime/actions/workflows/ci.yml)

Multi-user whiteboard app: live multi-user editing over WebSockets,
presence and live cursors, per-item conflict handling,
roles/permissions, and an activity feed. FastAPI + SQLite backend,
vanilla-JS canvas frontend, no build step.

![Two browser windows editing the same board live](docs/live-edit.gif)

*Two real browser windows (headless Chromium) on one board: Alice
drags a note while Bob sees her cursor, then Bob adds a note and moves
another. Recorded with `scripts/record_demo_gif.py` (Playwright +
ImageMagick + ffmpeg).*

## Architecture

![Architecture: browsers, FastAPI REST + WebSocket endpoint, sync engine, board rooms and SQLite, with packets showing one live edit moving through the system](docs/architecture/architecture-animated.svg)

*One live edit, animated: Alice's op goes over the WebSocket to the
sync engine, which commits it to SQLite (bumping the board revision)
and fans it out through the board room to Bob; a REST edit takes the
REST API → SQLite path (and is broadcast to the room the same way).
Source: [`docs/architecture/architecture.json`](docs/architecture/architecture.json),
rendered and checked with fireworks-tech-graph (collision, marker,
geometry and composition checks all pass), then animated with
[`docs/architecture/animate.py`](docs/architecture/animate.py)
(SVG SMIL, no JS). Static version:
[`architecture.svg`](docs/architecture/architecture.svg).*

```
app/
  main.py      FastAPI app: auth, boards, members, items, snapshot,
               activity feed (+ REST→WS broadcast of every mutation)
               + GET / app shell and /static/* assets
  database.py  SQLite schema + per-board revision counter + activity table
  security.py  PBKDF2 passwords + stdlib HS256 JWTs (no extra deps)
  schemas.py   Pydantic models incl. canvas geometry validation
  activity.py  feed recording (same transaction as the mutation),
               cursor pagination, 500-per-board retention
  rooms.py     in-memory board rooms: sockets, presence, per-socket
               bounded outbound queues (slow clients are dropped)
  sync.py      WS op protocol, per-item conflict rule, rate limits
  websocket.py WS /ws/boards/{id}?ticket=<single-use ticket>, session expiry
  ratelimit.py in-memory sliding-window limits for login/register
  metrics.py   stdlib Prometheus metrics: HTTP RED by route template,
               WS op outcomes, live sockets/rooms (GET /metrics)
  static/      vanilla-JS frontend: index.html, css/app.css,
               js/api.js (REST client), js/sync.js (WS client),
               js/board.js (canvas view), js/app.js (view glue)
tests/         pytest suite (TestClient, throwaway DB per test)
scripts/
  seed_demo.py  Seeds 3 users + a shared demo board via the public API
  _smokeutil.py Smoke harness: own listening socket, fail-fast health wait
  ws_smoke.py   Live smoke test with real WS clients
  frontend_smoke.py  Live smoke test: shell + assets + WS round-trip
  stage4_smoke.py    Live smoke test: activity feed + Docker files
  record_demo_gif.py Records docs/live-edit.gif (optional, needs Playwright)
.github/workflows/ci.yml  ruff + pytest + the three smoke tests
Dockerfile, docker-compose.yml, .dockerignore
```

**Domain model**

- `users` — username (unique), display name, password hash.
- `boards` — title, description, owner, monotonic `revision`.
- `board_members` — `(board_id, user_id)` with a role:
  `owner` (exactly one, the creator), `editor`, `viewer`.
- `items` — canvas objects: `note` / `rect` / `text` / `circle` with
  `x, y, w, h` (clamped to a 0–10,000 canvas), text, `#rrggbb` color,
  `z` order, creator, and a per-item `version` used for conflict checks.
- `activity` — one row per board mutation: actor, kind
  (`board_created` / `board_updated` / `member_added` /
  `member_role_changed` / `member_removed` / `item_created` /
  `item_updated` / `item_deleted`), a small detail object (ids,
  usernames, item type, ≤80-char text snippet — never secrets),
  the board `revision` at the time. Kept to the newest 500 rows
  per board; deleting a board deletes its feed with it.

**Access rules** (enforced on every endpoint; a non-member gets 404,
never 403, so board existence is not leaked):

- Reads need membership (any role); edits need `editor` or `owner`.
- Membership changes and board deletion need `owner`.
- The owner can never be demoted or removed.

**Two counters.** The board `revision` bumps on every board/item
mutation and orders snapshots: `GET /boards/{id}/snapshot` returns the
full board state at one revision, so a client that reconnects fetches
the snapshot and then applies only newer ops — it can never miss an
edit or apply one twice. Each item's `version` bumps on every edit of
that item and is what conflict detection uses (see below).

## API

| Method | Endpoint | Role |
| --- | --- | --- |
| GET | `/health` | — |
| GET | `/metrics` (Prometheus) | — or `COLLAB_METRICS_TOKEN` |
| POST | `/auth/register`, `/auth/login` | — |
| GET | `/auth/me` | auth |
| POST / GET | `/boards` | auth / member |
| GET / PATCH / DELETE | `/boards/{id}` | member / owner / owner |
| GET / POST | `/boards/{id}/members` | member / owner |
| PATCH / DELETE | `/boards/{id}/members/{user_id}` | owner |
| POST / GET | `/boards/{id}/items` | editor+ / member |
| PATCH / DELETE | `/boards/{id}/items/{item_id}` | editor+ |
| GET | `/boards/{id}/snapshot` | member |
| POST | `/boards/{id}/ws-ticket` | member |
| GET | `/boards/{id}/activity?limit=&before_id=` | member |

The activity feed is newest-first; `limit` is clamped to 1–100
(default 50) and `before_id` pages backwards (pass the oldest id
you have). Auth is a `Bearer` JWT (`Authorization: Bearer <token>`),
24 h expiry. The token carries only the user identity; board roles
are looked up per request from `board_members`, so a role change
takes effect immediately without re-issuing tokens.

`/auth/login` and `/auth/register` are rate-limited in memory (login:
20 attempts / min per IP and 10 / min per username; register: 10 / min
per IP). Over the limit they return `429` with `Retry-After`. Behind a
reverse proxy, run uvicorn with `--proxy-headers` so limits apply to
the real client IP.

## WebSocket live sync

Browsers cannot set headers on a WebSocket handshake, and a JWT in a
URL ends up in access and proxy logs for its whole 24 h life. So the
client first trades its JWT (as a normal `Bearer` header) for a
**short-lived, single-use ticket** bound to one board, then connects
with it:

```
POST /boards/{board_id}/ws-ticket   ->  {"ticket": "…", "expires_in": 30}
WS   /ws/boards/{board_id}?ticket=<ticket>
```

A browser handshake from a foreign `Origin` is refused first with
`4403` (cross-site WebSocket hijacking defence; browsers do not apply
CORS to WebSockets). Same-host origins pass, extra ones can be listed in
`COLLAB_ALLOWED_ORIGINS`, and clients that send no `Origin` (CLI,
scripts) rely on the ticket alone. A refused handshake does not use up
the ticket.

Auth is checked **before** the socket is accepted: a bad, missing,
used, expired or other-board ticket closes with `4401`; a non-member
(or a board that does not exist — same code, so existence is never
leaked) with `4404`. The socket inherits the JWT's expiry: when the
session ends the server sends `session_expired` and closes with
`4401`, even if the socket is idle.

**Client → server** (JSON text frames):

| Message | Meaning |
| --- | --- |
| `{"type":"op","op_id":"…","op":{…}}` | Apply an op. `op` is `{"kind":"create","item":{…}}`, `{"kind":"update","item_id":7,"base_version":3,"patch":{…}}` or `{"kind":"delete","item_id":7,"base_version":3}`. `base_version` is the item version the edit is based on. |
| `{"type":"cursor","x":123.5,"y":456}` | Ephemeral pointer position, relayed to the other members, never stored. |
| `{"type":"ping"}` | → `{"type":"pong"}` |

**Server → client:**

| Message | Meaning |
| --- | --- |
| `welcome` | On join: `board_id`, current `revision`, your `role`, full `presence` list. |
| `op` | A committed op, broadcast to the whole room **including the sender** (match on `op_id`); carries the new board `revision`, `by` (the author), and for create/update the item with its new `version`. |
| `activity` | The feed entry recorded with the just-committed op or REST mutation — same entry `GET /boards/{id}/activity` returns, so a client that missed it refetches. |
| `stale` | Someone else edited the same item first: your `base_version` is behind. The reply carries the current `item` (and `current_version`); rebase on it and retry — nothing was overwritten. |
| `error` | Validation/permission failure (`op_id` echoed when known); the socket stays open. |
| `presence` | `join`/`leave` event + the full presence list. A second tab from the same user does not re-announce them. |
| `cursor` | Another member's pointer (`user_id`, `username`, `x`, `y`). |
| `role_changed` | Your role on this board changed (sent to your sockets). |
| `member_removed` | You were removed from the board; the socket then closes (`4404`). |
| `board_deleted` | The board was deleted; all sockets then close. |
| `board_updated` | The board's title/description changed (new `revision`). |
| `session_expired` | Your session (JWT) expired; the socket then closes (`4401`). Sign in again. |

**Conflict rule (per item):**

- Creates never conflict.
- An update or delete applies only when its `base_version` equals the
  item's current `version`, and bumps it. A concurrent edit of the
  **same** item from the old version is rejected as `stale`.
- Edits of **different** items never conflict, however many people
  are editing — the board revision moving on is not a conflict.

The check-and-bump is one conditional `UPDATE … WHERE version = ?`,
so it is atomic. REST mutations broadcast the same `op` message
(`op_id` tagged `rest-*`) and also bump the item version, so a live
client holding an old version cannot blindly overwrite a REST edit.

**Reconnect flow:** fetch `GET /boards/{id}/snapshot` (full state at
one revision), open the socket, compare the `welcome` revision with
the snapshot's — if it moved, fetch the snapshot again. Then apply
only ops with a higher revision.

**Limits:** 64 KB max message, 30 ops / 10 s per socket (over that:
`error` + close `1008`), 20 cursors / s (excess dropped silently).
Viewers can join and watch, but their ops are rejected. Rooms are
in-memory and single-process by design — a multi-worker deploy
would move room state to Redis pub/sub.

**Slow clients:** every socket has its own bounded outbound queue
(256 messages) drained by its own sender task, with a 5 s timeout per
send. Broadcasting only enqueues, so one slow or stalled client can
never delay ops or cursors for the rest of the room. A socket whose
queue overflows or whose send times out is dropped and closed with
`1013` (try again later); its client reconnects and resyncs from the
snapshot.

## Frontend

Open `http://127.0.0.1:8000/` — the same server serves the app shell
and the API (no separate dev server, no build step, no external
assets). Register or log in, create a board, and open it in two
browser windows (two users) to see live editing.

- **Boards list:** create, open, delete (owner only), role badge per board.
- **Canvas:** pan (drag empty space or Pan tool), zoom (wheel, +/−,
  Fit), drag items to move, drag the corner handle to resize,
  double-click empty space to add a note, click-to-place tools for
  note / rectangle / text / circle, Delete removes the selection.
- **Live:** presence chips show who is on the board; other members'
  cursors appear with name labels; every edit broadcasts to all open
  clients. The status pill shows Live / Reconnecting / Offline and
  the current revision.
- **Members:** owner adds members by username, changes roles, or
  removes them — live sockets learn immediately (`role_changed`,
  `member_removed`). Viewers see a read-only canvas.
- **Activity:** the side panel lists who did what
  ("Alice added a note", "Bob changed Carol's role to editor"),
  newest first, with a "Load older activity" button; new entries
  appear live as they happen.
- **Sync safety:** edits carry the item's `base_version`; if your edit
  races with another member's edit of the same item, the client shows
  their version and reapplies your change on top once, automatically.
  Edits to different items never block each other. A dropped connection reconnects
  with backoff and resyncs — no edit is lost or applied twice.

## Run

Local (venv):

```bash
python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
COLLAB_ENV=dev .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
.venv/bin/python scripts/seed_demo.py         # in another shell, while running
.venv/bin/ruff check .                        # lint
.venv/bin/python -m pytest tests/ -q          # test suite
.venv/bin/python scripts/ws_smoke.py          # live WS smoke test, SMOKE OK
.venv/bin/python scripts/frontend_smoke.py    # live frontend smoke test, SMOKE OK
.venv/bin/python scripts/stage4_smoke.py      # live activity/Docker smoke test, SMOKE OK
```

`requirements.txt` holds the pinned runtime dependencies (what the
Docker image installs); `requirements-dev.txt` adds the pinned test,
lint and smoke-test tools. The smoke scripts start their own server
on a throwaway DB with a random secret and talk to it directly, never
through `HTTP(S)_PROXY`. Each run binds a free port itself and hands
the listening socket to uvicorn (`--fd`), so runs can go in parallel and
a leftover server on some port can never answer for the test (set
`SMOKE_PORT` to pin one; a taken port fails fast).

CI (GitHub Actions, `ubuntu-latest`) runs ruff, the test suite and all
three smoke tests on every push and pull request.

Docker (one service — the app is single-process by design):

```bash
# a real signing secret is required (compose and the app both refuse to start without one)
echo "COLLAB_SECRET=$(python -c 'import secrets; print(secrets.token_urlsafe(48))')" > .env
docker compose up --build
# open http://localhost:8000 (or $COLLAB_PORT)
.venv/bin/python scripts/seed_demo.py --base-url http://127.0.0.1:8000   # optional demo data, from the host
docker compose down        # keeps board data in the collab-data volume
```

Environment:

- `COLLAB_SECRET` — JWT signing secret, **required**, at least 32
  characters. The app refuses to start when it is missing, too short,
  or the old public default, unless `COLLAB_ENV=dev` is set.
- `COLLAB_ENV=dev` — explicit local-development mode (allows the
  built-in dev secret; never use it on a reachable server).
- `COLLAB_DB_PATH` — SQLite file (default `collab.db` next to the project).
- `COLLAB_PORT` / `COLLAB_BIND` — compose host port (default 8000) and
  bind address (default `127.0.0.1`, so the app is not exposed on
  your network unless you opt in).
- `COLLAB_METRICS_TOKEN` — optional; when set, `GET /metrics` requires
  `Authorization: Bearer <token>` (constant-time compare).
- `COLLAB_ALLOWED_ORIGINS` — optional, comma-separated extra origins
  (e.g. `https://board.example.org`) allowed to open the WebSocket from
  a browser; the app's own host is always allowed.

## Observability

`GET /metrics` serves Prometheus text format (stdlib only, no client
library). Every series answers an operator question:

| Question | Series |
| --- | --- |
| Is the API healthy? (RED) | `collab_http_requests_total{method,route,status_class}`, `collab_http_request_duration_seconds` (histogram) |
| Are edits landing? | `collab_ws_ops_total{kind,outcome}` — `applied` / `stale` / `error` / `not_member` / `rate_limited`; `collab_ws_op_apply_seconds` (validate + commit time) |
| Are clients keeping up? | `collab_ws_connections`, `collab_board_rooms_active`, `collab_ws_slow_client_drops_total`, `collab_ws_malformed_messages_total`, `collab_ws_handshakes_total{outcome}` |

Labels come only from small fixed sets: `route` is the route
*template* (`/boards/{board_id}/items`), never a raw path, id or
username, so the series count stays bounded however many boards
exist; unmatched paths share one `<unmatched>` series. A useful
first alert is the stale ratio,
`rate(collab_ws_ops_total{outcome="stale"}[5m]) / rate(collab_ws_ops_total[5m])`:
a jump means clients are editing from old state (a sync bug or a
broadcast backlog), not just that traffic went up.

## Dependencies

All requirements are pinned. Dependabot proposes updates weekly for pip,
GitHub Actions (pinned by commit SHA) and the Docker base image (pinned
by digest), and CI runs `pip-audit` over the full resolved tree of
`requirements.txt`, `requirements-dev.txt` and
`requirements-browser.txt`, transitive packages included.

## Design decisions

The reasoning behind the main choices (single process, WebSocket
tickets, per-item versions, connection per request, token storage and
CSP, the WebSocket Origin check) is kept as Architecture Decision
Records in [`docs/decisions/`](docs/decisions/README.md).

## Scaling

- **Single process, single replica** — rooms live in memory and the
  DB is one SQLite file, so run exactly one `api` container (or one
  uvicorn worker). Scaling past that needs Redis pub/sub for rooms
  and a shared database.
- **SQLite** is the right call at this size: one file, WAL mode,
  board-first indexes; the feed is capped at 500 rows per board.
- **Activity feed** is the audit trail: same-transaction recording
  means it can never disagree with the board, and the 500-row cap
  bounds storage on busy boards.

## Built with skills

Agent skills used for the December 2026 upgrades. Third-party skill
text was used as reference only; every change was verified with tests,
the smoke scripts, the browser audit or a measurement.

| Skill | Source | What it changed |
| --- | --- | --- |
| fireworks-tech-graph | [yizhiyanhua-ai/fireworks-tech-graph](https://github.com/yizhiyanhua-ai/fireworks-tech-graph) | The architecture diagram: JSON spec, rendering and its collision / marker / geometry checks, PNG export for visual review. |
| property-based-testing | [trailofbits/skills](https://github.com/trailofbits/skills) | The Hypothesis suite (model oracle for the sync engine, domain oracle for validation, round-trip for tokens), which found the three input bugs fixed in `fix(api)`. |
| observability-and-instrumentation | [addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) | `/metrics`: RED metrics with histograms, labels with bounded cardinality (route templates, no ids). |
| systematic-debugging | [obra/superpowers](https://github.com/obra/superpowers) | Root cause before fix for the smoke-test port flake, the toolbar "Maximum call stack size exceeded" loop, the intermittent SQLite cross-thread `500` and the 40 ms Nagle delay in the smoke harness, each with a regression test. |
| security-and-hardening | [addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) | Strict CSP and security headers on every response, `no-store` on auth and board data, the 128 KiB body cap. |
| accessibility | [addyosmani/web-quality-skills](https://github.com/addyosmani/web-quality-skills) | Keyboard editing of the canvas (WCAG 2.1.1 / 2.5.7), live-region announcements, the axe-core browser audit. |
| web-design-guidelines | [vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills) | High-contrast `:focus-visible` ring, `prefers-reduced-motion`, keyboard help as visible text outside the clipped canvas frame. |
| fastapi | [fastapi/fastapi](https://github.com/fastapi/fastapi) | `max_body_size` request cap; the dependency-threading behaviour behind the `get_db` fix. |
| websocket-engineer | [jeffallan/claude-skills](https://github.com/jeffallan/claude-skills) | `Origin` check on WebSocket handshakes (close `4403`, `COLLAB_ALLOWED_ORIGINS`). |
| performance-optimization | [addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) | Measure first: `scripts/bench.py`, then schema setup once per database file (connect+close median 203 us to 26 us, measured). |
| docker-build-strategies | [docker/skills](https://github.com/docker/skills) | Multi-stage Dockerfile, base pinned by digest, cache and bind mounts, fixed non-root uid, tighter `.dockerignore`, Docker build-and-run CI job. |
| ci-cd-security | [superagent-ai/skills](https://github.com/superagent-ai/skills) | Workflow scan: actions pinned to commit SHAs, `permissions: {}` plus read-only per job, no persisted checkout credentials. |
| supply-chain-risk-auditor | [trailofbits/skills](https://github.com/trailofbits/skills) | Dependency audit (no advisories, no abandoned upstreams); closed its transitive-dependency gap with a `pip-audit` CI job. |
| documentation-and-adrs | [addyosmani/agent-skills](https://github.com/addyosmani/agent-skills) | Six Architecture Decision Records in `docs/decisions/`. |
| changelog-automation | [wshobson/agents](https://github.com/wshobson/agents) | `CHANGELOG.md` in Keep a Changelog format and the 1.1.0 release notes. |

## License

MIT — see [LICENSE](LICENSE).
