"""database.connect sets the schema up once per file, not per connection."""

from __future__ import annotations

from app import database


def _tables(conn):
    return {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_schema_runs_once_per_file(tmp_path, monkeypatch):
    db = tmp_path / "once.db"
    calls = []
    real = database._migrate
    monkeypatch.setattr(database, "_migrate", lambda c: (calls.append(1), real(c)))
    for _ in range(5):
        conn = database.connect(db)
        assert {"users", "boards", "items", "activity"} <= _tables(conn)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        conn.close()
    assert len(calls) == 1


def test_replaced_file_gets_schema_again(tmp_path):
    db = tmp_path / "swap.db"
    database.connect(db).close()
    for suffix in ("", "-wal", "-shm"):
        p = tmp_path / f"swap.db{suffix}"
        if p.exists():
            p.unlink()
    conn = database.connect(db)  # new empty file, maybe on a reused inode
    try:
        assert "items" in _tables(conn)
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_memory_database_always_gets_schema():
    conn = database.connect(":memory:")
    try:
        assert "boards" in _tables(conn)
    finally:
        conn.close()
