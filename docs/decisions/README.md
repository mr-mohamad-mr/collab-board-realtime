# Architecture Decision Records

Why the board is built the way it is. Each record keeps the context,
the decision, the alternatives that were turned down and what follows
from it. A changed decision gets a new record that supersedes the old
one; old records are not rewritten.

| # | Decision | Status |
| --- | --- | --- |
| [0001](0001-single-process-rooms-and-sqlite.md) | One process: in-memory rooms + one SQLite file | Accepted |
| [0002](0002-websocket-tickets.md) | Single-use WebSocket tickets instead of the JWT in the URL | Accepted |
| [0003](0003-per-item-versions.md) | Per-item versions for live-edit conflicts | Accepted |
| [0004](0004-connection-per-request.md) | A fresh SQLite connection per request and per op | Accepted |
| [0005](0005-token-storage-and-csp.md) | JWT in localStorage, guarded by a strict CSP | Accepted, open question |
| [0006](0006-websocket-origin-check.md) | Check Origin on WebSocket handshakes | Accepted |
