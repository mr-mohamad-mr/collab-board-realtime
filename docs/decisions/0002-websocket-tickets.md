# ADR-0002: Single-use WebSocket tickets instead of the JWT in the URL

## Status
Accepted (recorded 2026-12-19)

## Context
Browsers cannot set an `Authorization` header on a WebSocket
handshake. The usual workaround, `?token=<jwt>`, puts a long-lived
credential in a URL, where access logs, proxies and browser history
keep it.

## Decision
The client trades its JWT for a ticket with
`POST /boards/{id}/ws-ticket`. A ticket is random, bound to one board,
valid for 30 seconds and usable once. The socket authenticates with
`?ticket=` and inherits the JWT's expiry; a watchdog closes it with
`4401` when the session ends.

## Alternatives Considered
- **JWT in the query string.** Rejected: leaks a long-lived credential
  into logs.
- **JWT in the `Sec-WebSocket-Protocol` header.** Works, but misuses a
  negotiation header and still sends the long-lived token on every
  connect.
- **Cookie session.** See ADR-0005; it would also need CSRF and Origin
  handling.

## Consequences
- A logged ticket is useless within seconds and after one use.
- Tickets live in process memory (fits ADR-0001); a restart drops them,
  and clients simply request a new one.
