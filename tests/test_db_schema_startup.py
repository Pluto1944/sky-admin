from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from api_server import deps
from shared.db.connection import (
    Database,
    _ALLIANCE_TRIGGER_STATEMENTS,
    _normalize_trigger_sql,
)
from shared.db.core import validate_legacy_sqlite_target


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


def test_legacy_api_dependency_refuses_postgresql_fallback(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://user:password@localhost/test_skyadmin",
    )

    with pytest.raises(RuntimeError, match="拒绝回退到 SQLite"):
        next(deps.get_db())


def test_scheduler_and_worker_open_core_postgresql_engines(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://user:password@localhost/test_skyadmin",
    )

    from scripts.scheduler import _open_db
    from scripts.sync_worker import _open_worker_database
    from shared.db.core import CoreDatabase

    for open_database in (_open_db, _open_worker_database):
        database = open_database()
        try:
            assert isinstance(database, CoreDatabase)
            assert database.engine.dialect.name == "postgresql"
        finally:
            database.dispose()


def test_scheduler_core_sqlite_engine_uses_bootstrapped_legacy_file(tmp_path, monkeypatch):
    database_path = tmp_path / "scheduler-core.sqlite3"
    monkeypatch.setattr("config.DB_PATH", str(database_path))
    monkeypatch.delenv("DATABASE_URL", raising=False)

    from scripts.scheduler import _ensure_rows, _open_db
    from shared.db.core import CoreDatabase

    database = _open_db()
    try:
        assert isinstance(database, CoreDatabase)
        with database.session() as session:
            _ensure_rows(session)
            assert session.conn.exec_driver_sql(
                "SELECT COUNT(*) FROM sync_jobs"
            ).scalar_one() > 0
    finally:
        database.dispose()

    verify = Database(str(database_path))
    try:
        assert verify.conn.execute("SELECT COUNT(*) FROM sync_jobs").fetchone()[0] > 0
    finally:
        verify.close()


def test_scheduler_retries_transient_sqlite_schema_lock(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace

    from scripts import scheduler

    attempts = []
    delays = []
    rollbacks = []

    class FakeDatabase:
        conn = SimpleNamespace(rollback=lambda: rollbacks.append("rollback"))

        def init_schema(self):
            attempts.append("init")
            if len(attempts) < 3:
                raise sqlite3.OperationalError("database is locked")

    scheduler._initialize_scheduler_schema(
        FakeDatabase(), sleep=delays.append, max_attempts=4,
    )

    assert attempts == ["init", "init", "init"]
    assert rollbacks == ["rollback", "rollback"]
    assert delays == [1, 2]


def test_legacy_database_guard_refuses_a_different_sqlite_path(tmp_path, monkeypatch):
    other_path = tmp_path / "other.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+pysqlite:///{other_path}")

    with pytest.raises(RuntimeError, match="数据路径不一致"):
        validate_legacy_sqlite_target(str(tmp_path / "legacy.db"), component="test runtime")


def test_core_api_dependency_scopes_sqlalchemy_connections(tmp_path, monkeypatch):
    database_path = tmp_path / "core-request-scoped.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+pysqlite:///{database_path}")
    deps.dispose_core_database()

    first_request = deps.get_core_db()
    first_session = next(first_request)
    second_request = deps.get_core_db()
    second_session = next(second_request)
    try:
        assert first_session is not second_session
        assert first_session.conn is not second_session.conn
        with first_session.transaction(write=True) as connection:
            connection.exec_driver_sql(
                "CREATE TABLE core_dependency_probe (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO core_dependency_probe (id, value) VALUES (1, 'persisted')"
            )
        assert second_session.conn.exec_driver_sql(
            "SELECT value FROM core_dependency_probe"
        ).scalar_one() == "persisted"
    finally:
        first_request.close()
        second_request.close()
        deps.dispose_core_database()


def test_api_lifespan_disposes_core_database_on_shutdown(monkeypatch):
    from fastapi.testclient import TestClient

    import api_server.app as app_module

    calls = []
    monkeypatch.setattr(app_module, "dispose_core_database", lambda: calls.append("disposed"))
    app = app_module.create_app()

    with TestClient(app):
        assert calls == []

    assert calls == ["disposed"]
