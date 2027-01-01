# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
Commits follow [Conventional Commits](https://www.conventionalcommits.org/).

## [Unreleased]

### Security
- Login and register rate limits key IPv6 clients by their /64 (and IPv4-mapped addresses as IPv4), so one client can no longer dodge the per-IP limit by rotating addresses inside its own prefix.

## [1.1.0] - 2026-12-19

### Added
- Keyboard editing of the board canvas: `N` / `Shift+N` select the
  next / previous item, arrow keys move it (`Shift` for bigger steps)
  or pan, `Delete` removes, `Escape` clears. Changes are announced to
  screen readers, and held arrow keys send one update instead of many.
- Strict Content-Security-Policy and security headers on every
  response; `Cache-Control: no-store` on auth and board data.
- Prometheus `/metrics` endpoint (RED metrics, WebSocket handshakes,
  ops and connections), optionally behind `COLLAB_METRICS_TOKEN`.
- `COLLAB_ALLOWED_ORIGINS` for extra origins allowed to open the
  WebSocket from a browser.
- Architecture Decision Records in `docs/decisions/`.
- Animated architecture diagram.
- `scripts/browser_audit.py` (axe-core WCAG A/AA, CSP, console errors,
  keyboard flow in headless Chromium) and `scripts/bench.py` (latency
  benchmark against a real server).
- CI jobs: browser audit, Docker build-and-run check, and `pip-audit`
  over the full resolved dependency tree.
- Hypothesis property-based tests; unit tests for password hashing,
  JWT expiry, WebSocket tickets and the sync engine.
- MIT licence file.

### Changed
- WebSocket handshakes from a foreign `Origin` are refused with close
  code `4403`. Same-host pages and clients that send no `Origin` are
  unaffected; a deployment behind a proxy that rewrites `Host` must
  list its public origin in `COLLAB_ALLOWED_ORIGINS`.
- Request bodies over 128 KiB are refused with `413`.
- Visible keyboard focus is a solid 3 px ring (about 11:1 contrast);
  toasts respect `prefers-reduced-motion`.
- Docker image: multi-stage build, base image pinned by digest, fixed
  non-root uid 10001, read-only application code.
- CI: actions pinned to commit SHAs, read-only token per job, no
  persisted checkout credentials.
- Database schema setup runs once per database file instead of on
  every connection (connect+close: median 203 us before, 26 us after).

### Fixed
- Toolbar clicks and `Escape` on the canvas crashed with "Maximum call
  stack size exceeded" (tool sync called itself).
- Intermittent `500` when a request's SQLite connection was closed on a
  different threadpool worker than the one that opened it.
- Integers outside SQLite's range, explicit `null`s in patches and
  colours with a trailing newline now get `422` instead of a `500` or a
  stored bad value.
- Malformed token signatures and corrupt password hashes raise an auth
  error instead of `TypeError`.
- Smoke tests could talk to a stray server on a fixed port, and every
  keep-alive request in them waited about 40 ms (Nagle); each run now
  serves on its own pre-bound socket with `TCP_NODELAY`.

### Dependencies
- fastapi 0.165.0 → 0.166.0, uvicorn 0.54.0 → 0.57.0, httpx 0.28.1 →
  0.29.0, pyyaml 6.0.4 → 6.0.5, ruff 0.17.6 → 0.17.7; GitHub Actions
  checkout, setup-python and setup-node to v7.

## [1.0.0] - 2026-11-28

### Added
- Real-time collaborative boards: FastAPI REST API and WebSocket live
  sync with presence, cursors and per-item conflict handling.
- Roles (owner, editor, viewer) with membership checks on every
  endpoint and socket.
- Activity feed recorded in the same transaction as each change.
- Vanilla-JS canvas frontend.
- Single-use WebSocket tickets, auth rate limits and session expiry
  for open sockets.
- Bounded per-socket send queues so one slow client cannot stall a
  room.
- Docker and docker compose (localhost-bound, secret required).
- CI with ruff, pytest and three live smoke tests; pinned
  dependencies; Dependabot; issue and pull request templates.

[Unreleased]: https://github.com/mr-mohamad-mr/collab-board-realtime/compare/v1.1.0...HEAD
[1.1.0]: https://github.com/mr-mohamad-mr/collab-board-realtime/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/mr-mohamad-mr/collab-board-realtime/releases/tag/v1.0.0
