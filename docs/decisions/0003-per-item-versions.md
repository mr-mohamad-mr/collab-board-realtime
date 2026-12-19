# ADR-0003: Per-item versions for live-edit conflicts

## Status
Accepted (recorded 2026-12-19)

## Context
Several people edit one board at once. A board-wide revision check
would reject every edit made while anyone else changed anything, even
on a different item.

## Decision
Each item has a `version`. A live `update` carries the `base_version`
it was made from; the server applies it with one conditional
`UPDATE ... WHERE version = ?` and bumps the version. A stale edit gets
a `stale` reply with the item's current state, and the client rebases
and retries. The board-wide `revision` still orders broadcasts and
snapshots for reconnects. REST edits bump the version too.

## Alternatives Considered
- **Last write wins.** Rejected: silently loses edits.
- **CRDT or operational transform.** Right for character-level text
  editing, far more machinery than moving and resizing shapes needs.
- **Board-level revision check.** Rejected: people editing different
  items would block each other.

## Consequences
- Edits to different items never conflict; only a stale edit of the
  same item is refused.
- The check-and-bump is atomic, with no locks held across messages.
