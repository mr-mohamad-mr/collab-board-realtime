# ADR-0006: Check Origin on WebSocket handshakes

## Status
Accepted (recorded 2026-12-19)

## Context
Browsers send `Origin` on every WebSocket handshake but do not apply
CORS to WebSockets, so a page on any site can try to open a socket to
the board server (cross-site WebSocket hijacking). Today the
single-use ticket (ADR-0002) already needs a JWT, which another site
cannot read, but that would no longer hold with cookie auth (ADR-0005).

## Decision
Before redeeming the ticket, refuse a handshake whose `Origin` is not
the host the request was sent to and not listed in
`COLLAB_ALLOWED_ORIGINS`, with close code `4403`. A handshake with no
`Origin` (not a browser) passes and relies on the ticket. `null` and
non-http(s) origins are refused.

## Alternatives Considered
- **Ticket only.** Safe today, but leaves no defence if auth moves to
  cookies.
- **A fixed allow-list only.** Breaks local runs and any deploy host
  that was not configured. Same-host is the safe default, and the
  environment variable covers a separate frontend host.

## Consequences
- A refused handshake does not use up the ticket.
- `collab_ws_handshakes_total{outcome="bad_origin"}` counts refusals.
- A deployment behind a proxy that rewrites `Host` must list its public
  origin in `COLLAB_ALLOWED_ORIGINS`.
