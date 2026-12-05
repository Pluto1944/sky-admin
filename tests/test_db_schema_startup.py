from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from api_server import deps
from shared.db.connection import (
    Database,
    _ALLIANCE_TRIGGER_STATEMENTS,
    _normalize_trigger_sql,
)


def test_repeated_schema_initialization_does_not_rewrite_schema(tmp_path):
    db = Database(str(tmp_path / "league.db"))
    try:
        db.init_schema()
        schema_version = db.conn.execute("PRAGMA schema_version").fetchone()[0]
        total_changes = db.conn.total_changes

        db.init_schema()

        assert db.conn.execute("PRAGMA schema_version").fetchone()[0] == schema_version
        assert db.conn.total_changes == total_changes
    finally:
        db.close()


def test_write_transaction_uses_shared_manager_and_nested_savepoint():
    db = Database(":memory:")
    statements = []
    db.conn.set_trace_callback(statements.append)
    try:
        with db.transaction(write=True):
            with db.transaction(write=False):
                db.conn.execute("SELECT 1")

        assert "BEGIN IMMEDIATE" in statements
        assert any(statement.startswith("SAVEPOINT uow_") for statement in statements)
        assert any(statement.startswith("RELEASE SAVEPOINT uow_") for statement in statements)
    finally:
        db.close()


def test_concurrent_schema_initialization_is_serialized(tmp_path):
    db_path = str(tmp_path / "concurrent.sqlite3")
    startup_barrier = Barrier(6)

    def initialize_schema():
        db = Database(db_path)
        try:
            startup_barrier.wait(timeout=10)
            db.init_schema()
            return {
                row[0]
                for row in db.conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                )
            }
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        trigger_sets = list(pool.map(lambda _: initialize_schema(), range(6)))

    expected_names = set(_ALLIANCE_TRIGGER_STATEMENTS)
    assert trigger_sets
    assert all(expected_names <= names for names in trigger_sets)


def test_schema_initialization_repairs_only_drifted_triggers(tmp_path):
    db = Database(str(tmp_path / "trigger-repair.sqlite3"))
    try:
        db.init_schema()
        name = "trg_alliance_clans_active_limit_insert"
        db.conn.execute(f'DROP TRIGGER "{name}"')
        db.conn.execute(
            f"CREATE TRIGGER {name} BEFORE INSERT ON alliance_clans "
            "BEGIN SELECT 1; END"
        )
        db.conn.commit()

        db.init_schema()

        actual = db.conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
        ).fetchone()[0]
        assert _normalize_trigger_sql(actual) == _normalize_trigger_sql(
            _ALLIANCE_TRIGGER_STATEMENTS[name]
        )
    finally:
        db.close()


def test_api_does_not_cache_schema_state_when_init_fails(monkeypatch):
    instances = []

    class FakeDatabase:
        def __init__(self, _db_path):
            self.closed = False
            instances.append(self)

        def init_schema(self):
            if len(instances) == 1:
                raise RuntimeError("temporary schema lock")

        def close(self):
            self.closed = True

    monkeypatch.setattr(deps, "Database", FakeDatabase)
    monkeypatch.setattr(deps, "_get_db_path", lambda: "unused.sqlite3")
    monkeypatch.setattr(deps, "_db", None)
    monkeypatch.setattr(deps, "_initialized_paths", set())

    with pytest.raises(RuntimeError, match="temporary schema lock"):
        next(deps.get_db())
    assert deps._initialized_paths == set()
    assert instances[0].closed

    request = deps.get_db()
    assert next(request) is instances[2]
    assert deps._initialized_paths
    request.close()
    assert instances[2].closed


def test_api_uses_distinct_file_connections_per_request(tmp_path, monkeypatch):
    db_path = str(tmp_path / "request-scoped.sqlite3")
    monkeypatch.setattr(deps, "_get_db_path", lambda: db_path)
    monkeypatch.setattr(deps, "_initialized_paths", set())

    first_request = deps.get_db()
    first_db = next(first_request)
    second_request = deps.get_db()
    second_db = next(second_request)
    try:
        assert first_db is not second_db
        assert first_db.conn is not second_db.conn
        assert deps.get_repo(first_db).conn is first_db.conn
        assert first_db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='accounts'"
        ).fetchone()
        assert second_db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='accounts'"
        ).fetchone()
    finally:
        first_request.close()
        second_request.close()
