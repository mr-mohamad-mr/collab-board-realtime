# ADR-0001: One process: in-memory rooms + one SQLite file

## Status
Accepted (recorded 2026-12-19)

## Context
Boards are edited live by a handful of people at a time. Presence,
cursors and op broadcasts need a "room" per board that knows which
sockets are connected. The project should run with one command and no
external services.

## Decision
Keep rooms in process memory (`app/rooms.py`) and all data in one
SQLite file in WAL mode. Run exactly one process: one uvicorn worker,
one container replica.

## Alternatives Considered
- **Redis pub/sub for rooms + PostgreSQL.** Scales horizontally, but
  adds two services to run and operate for a workload that one process
  handles. Rejected for now; it is the documented path if one process
  stops being enough.
- **Several uvicorn workers with in-memory rooms.** Rejected: two
  people on the same board could land on different workers and never
  see each other's edits.

## Consequences
- `docker compose up` is the whole stack; backups are one file.
- Do not scale the `api` service past one replica or add workers.
- SQLite allows one writer at a time; writes are short transactions,
  and the activity feed is capped at 500 rows per board.
