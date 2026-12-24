"""init_db() is atomic: safe under concurrent starts and interrupted upgrades.

Covers:
    - CAP-T126: schema migration runs as one locked transaction
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import hub
import pytest


@pytest.fixture
def db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "beaconry.db"
    monkeypatch.setattr(hub, "DB_PATH", path)
    return path


def _hook_execute(monkeypatch: pytest.MonkeyPatch, after: Callable[[str], None]) -> None:
    """Call `after(sql)` once each statement on a new hub connection has run."""

    class HookedConnection(sqlite3.Connection):
        def execute(self, sql: str, *args: object) -> sqlite3.Cursor:  # type: ignore[override]
            cursor = super().execute(sql, *args)  # type: ignore[arg-type]
            after(sql)
            return cursor

    real_connect = sqlite3.connect
    monkeypatch.setattr(
        hub.sqlite3, "connect", lambda path: real_connect(path, factory=HookedConnection)
    )


def test_concurrent_init_db_does_not_race(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hold both starters right after they read the column list. Unlocked, both
    get there and both add the same column. Locked, only one can, so the
    barrier times out and the two run one after the other."""
    both_have_read = threading.Barrier(2)

    def after(sql: str) -> None:
        if "table_info(scouts)" in sql:
            with contextlib.suppress(threading.BrokenBarrierError):
                both_have_read.wait(timeout=0.5)

    _hook_execute(monkeypatch, after)
    errors: list[Exception] = []

    def start() -> None:
        try:
            hub.init_db()
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=start) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert not any(t.is_alive() for t in threads)
    assert errors == []


def test_interrupted_migration_leaves_database_untouched(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def after(sql: str) -> None:
        if "CREATE TABLE IF NOT EXISTS findings" in sql:
            raise RuntimeError("killed mid-migration")

    with monkeypatch.context() as m:
        _hook_execute(m, after)
        with pytest.raises(RuntimeError, match="mid-migration"):
            hub.init_db()

    with contextlib.closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT name FROM sqlite_master").fetchall() == []

    hub.init_db()
    with contextlib.closing(sqlite3.connect(db)) as con:
        version = con.execute("PRAGMA user_version").fetchone()[0]
    assert version == hub.EXPECTED_SCHEMA_VERSION


def test_each_xdist_worker_has_its_own_data_dir() -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if worker is None:
        pytest.skip("needs pytest-xdist workers")
    from poc.tests import conftest

    assert conftest.TEST_DATA_DIR.name == worker
