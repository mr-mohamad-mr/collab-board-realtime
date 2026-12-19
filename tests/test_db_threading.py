"""Regression: a request's DB connection may cross threadpool workers.

FastAPI runs a sync generator dependency's setup and teardown (and the
sync endpoint between them) through the threadpool, and nothing pins
them to the same worker. The browser audit caught an intermittent 500
on ``GET /boards/{id}/activity`` from ``conn.close()`` running on a
different thread than ``connect()``.
"""

from __future__ import annotations

import threading

from app import main


def _in_thread(fn):
    box: dict = {}

    def run():
        try:
            box["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    t.join()
    if "error" in box:
        raise box["error"]
    return box.get("value")


def test_get_db_survives_setup_use_and_teardown_on_different_threads(tmp_path, monkeypatch):
    monkeypatch.setattr(main.app.state, "db_path", tmp_path / "t.db")
    gen = main.get_db()
    conn = _in_thread(lambda: next(gen))            # setup on worker A
    assert _in_thread(lambda: conn.execute("SELECT 1").fetchone()[0]) == 1  # endpoint on B
    _in_thread(lambda: gen.close())                 # teardown on C: must not raise


def test_plain_connect_keeps_sqlite_default_thread_check(tmp_path):
    import sqlite3

    from app import database

    conn = database.connect(tmp_path / "t.db")
    try:
        try:
            _in_thread(lambda: conn.execute("SELECT 1"))
        except sqlite3.ProgrammingError:
            pass
        else:  # pragma: no cover
            raise AssertionError("default connect() should keep check_same_thread")
    finally:
        conn.close()
