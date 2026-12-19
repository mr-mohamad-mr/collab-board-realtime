# ADR-0005: JWT in localStorage, guarded by a strict CSP

## Status
Accepted (recorded 2026-12-19), with an open question below

## Context
The frontend is plain same-origin JavaScript. It keeps the JWT in
`localStorage` and sends it as a Bearer header. Any script that runs
on the page can read `localStorage`, so an XSS bug would expose the
token.

## Decision
Keep the token in `localStorage` for now, and make script injection
as hard as possible:
- A Content-Security-Policy on every response with `script-src 'self'`
  and no `'unsafe-inline'`. The frontend has no inline scripts or
  styles and never builds HTML from data.
- `frame-ancestors 'none'`, `nosniff`, `Referrer-Policy: no-referrer`,
  and `Cache-Control: no-store` on `/auth/` and `/boards` responses.
- A real-browser audit in CI fails on any CSP violation.

## Alternatives Considered
- **httpOnly, Secure, SameSite cookie.** Scripts could not read the
  token at all. It needs CSRF protection on every mutating route, the
  WebSocket ticket endpoint and the Origin check (ADR-0006) to stay in
  step, and it changes how every client signs in. Not done yet: it
  changes the auth model, so it waits for the owner's decision.
- **Keeping the token only in memory.** Every reload would sign the
  user out.

## Consequences
- With the strict CSP, injected markup cannot run script, which is
  what would read the token.
- Open question: move to an httpOnly cookie session. If accepted, a new
  ADR supersedes this one.
