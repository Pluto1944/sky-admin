from datetime import datetime, timezone
import os
import sqlite3
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError as SqlAlchemyOperationalError

import config
from modules.sync_queue.repository import SyncQueueRepository
from modules.sync_queue.handlers import SyncTaskExecutionError
from scripts import sync_worker
from shared.db.connection import Database
from tests.postgres_test_utils import is_local_postgres_test_url


NOW = datetime(2026, 10, 11, 0, 0, tzinfo=timezone.utc)


def test_worker_startup_retries_transient_database_lock(monkeypatch):
    attempts = {"interrupt_runs": 0, "interrupt_tasks": 0, "record_runtime": 0}
    delays = []

    def interrupt_runs(*_args, **_kwargs):
        attempts["interrupt_runs"] += 1
        if attempts["interrupt_runs"] < 3:
            raise sqlite3.OperationalError("database is locked")

    class FakeQueue:
        def __init__(self, _conn, _transaction):
            pass

        def interrupt_running_tasks(self, **_kwargs):
            attempts["interrupt_tasks"] += 1

    def record_runtime(*_args, **_kwargs):
        attempts["record_runtime"] += 1

    monkeypatch.setattr(sync_worker, "interrupt_running_job_runs", interrupt_runs)
    monkeypatch.setattr(sync_worker, "SyncQueueRepository", FakeQueue)
    monkeypatch.setattr(sync_worker, "record_service_runtime", record_runtime)

    runtime_db = SimpleNamespace(
        conn=SimpleNamespace(rollback=lambda: None),
        transaction=lambda **_kwargs: None,
    )
    identity = SimpleNamespace(started_at="2026-12-05T00:00:00+00:00")
    sync_worker._initialize_worker_database(
        runtime_db, identity, sleep=delays.append, max_attempts=4,
    )

    assert attempts == {"interrupt_runs": 3, "interrupt_tasks": 1, "record_runtime": 1}
    assert delays == [1, 2]


def test_worker_startup_keeps_retrying_sqlite_lock_with_capped_backoff(monkeypatch):
    attempts = {"interrupt_runs": 0, "interrupt_tasks": 0, "record_runtime": 0}
    delays = []

    def interrupt_runs(*_args, **_kwargs):
        attempts["interrupt_runs"] += 1
        if attempts["interrupt_runs"] < 9:
            raise sqlite3.OperationalError("database is locked")

    class FakeQueue:
        def __init__(self, _conn, _transaction):
            pass

        def interrupt_running_tasks(self, **_kwargs):
            attempts["interrupt_tasks"] += 1

    def record_runtime(*_args, **_kwargs):
        attempts["record_runtime"] += 1

    monkeypatch.setattr(sync_worker, "interrupt_running_job_runs", interrupt_runs)
    monkeypatch.setattr(sync_worker, "SyncQueueRepository", FakeQueue)
    monkeypatch.setattr(sync_worker, "record_service_runtime", record_runtime)

    runtime_db = SimpleNamespace(
        conn=SimpleNamespace(rollback=lambda: None),
        transaction=lambda **_kwargs: None,
    )
    identity = SimpleNamespace(started_at="2026-12-05T00:00:00+00:00")
    sync_worker._initialize_worker_database(runtime_db, identity, sleep=delays.append)

    assert attempts == {"interrupt_runs": 9, "interrupt_tasks": 1, "record_runtime": 1}
    assert delays == [1, 2, 4, 8, 16, 32, 60, 60]


def test_worker_rejects_live_types_when_enable_switch_is_off(monkeypatch):
    monkeypatch.setenv("SYNC_QUEUE_LIVE_TYPES", "current_war")
    monkeypatch.setenv("SYNC_QUEUE_WORKER_ENABLED", "false")
    monkeypatch.setattr(sys, "argv", ["sync_worker.py", "--once"])

    assert sync_worker.main() == 2


def _queued_database(path) -> None:
    db = Database(str(path))
    db.init_schema()
    repo = SyncQueueRepository(db.conn, db.transaction)
    repo.reconcile_interests(
        [{
            "source_type": "test",
            "source_key": "one",
            "alliance_id": None,
            "resource_type": "current_war",
            "resource_key": "#2QQ",
            "priority": "realtime",
            "desired_interval_seconds": 120,
        }],
        managed_source_types=("test",),
        now=NOW,
    )
    repo.rebuild_targets(now=NOW)
    repo.set_target_modes(("current_war",), now=NOW)
    repo.plan_due_tasks(mode="live", now=NOW)
    db.close()


def test_worker_completes_claimed_task_and_attempt(monkeypatch, tmp_path):
    path = tmp_path / "worker.db"
    _queued_database(path)
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(
        sync_worker,
        "execute_resource_task",
        lambda resource_type, resource_key, *, db: {
            "status": "success", "reason": f"{resource_type}:{resource_key}",
        },
    )
    monkeypatch.setattr(
        Database,
        "init_schema",
        lambda *_: pytest.fail("Worker must consume the shared bootstrapped schema"),
    )
    worker = sync_worker.SyncWorker(
        resource_types=("current_war",), concurrency=1, poll_seconds=0.01,
        worker_id="test-worker",
    )
    try:
        result = worker.run(once=True)
    finally:
        worker.close()

    check = Database(str(path))
    task = check.conn.execute("SELECT * FROM sync_tasks WHERE mode = 'live'").fetchone()
    attempt = check.conn.execute("SELECT * FROM sync_attempts").fetchone()
    run = check.conn.execute(
        "SELECT * FROM sync_job_runs WHERE job_id = 'sync_worker:current_war'"
    ).fetchone()
    check.close()
    assert result == {"claimed": 1, "settled": 1}
    assert task["status"] == "succeeded"
    assert attempt["status"] == "succeeded"
    assert run["status"] == "success"


def test_worker_marks_non_retryable_handler_error_failed(monkeypatch, tmp_path):
    path = tmp_path / "worker-failure.db"
    _queued_database(path)
    monkeypatch.setattr(config, "DB_PATH", str(path))

    def fail(_resource_type, _resource_key, *, db):
        raise SyncTaskExecutionError("invalid target", retryable=False)

    monkeypatch.setattr(sync_worker, "execute_resource_task", fail)
    worker = sync_worker.SyncWorker(
        resource_types=("current_war",), concurrency=1, poll_seconds=0.01,
        worker_id="test-worker",
    )
    try:
        worker.run(once=True)
    finally:
        worker.close()

    check = Database(str(path))
    task = check.conn.execute("SELECT status, attempt_count FROM sync_tasks").fetchone()
    check.close()
    assert dict(task) == {"status": "failed", "attempt_count": 1}


def test_worker_defers_claim_on_write_lock_and_recovers(monkeypatch, tmp_path):
    path = tmp_path / "worker-contention.db"
    _queued_database(path)
    monkeypatch.setattr(config, "DB_PATH", str(path))
    monkeypatch.setattr(
        sync_worker, "execute_resource_task",
        lambda *_, **__: {"status": "success"},
    )
    worker = sync_worker.SyncWorker(resource_types=("current_war",), poll_seconds=0.01)
    blocker = sqlite3.connect(str(path))
    try:
        worker.db.conn.exec_driver_sql("PRAGMA busy_timeout = 1")
        blocker.execute("BEGIN IMMEDIATE")
        assert worker._claim() == 0
        assert not worker.active
        assert not worker.db.conn.in_transaction()
        assert worker.db.conn.exec_driver_sql(
            "SELECT COUNT(*) FROM sync_attempts"
        ).fetchone()[0] == 0
        blocker.rollback()
        assert worker.run(once=True) == {"claimed": 1, "settled": 1}
        assert worker.db.conn.exec_driver_sql(
            "SELECT status FROM sync_tasks"
        ).fetchone()[0] == "succeeded"
    finally:
        blocker.close()
        worker.close()


def test_worker_releases_runtime_session_transaction_before_poll_sleep(monkeypatch, tmp_path):
    path = tmp_path / "worker-session-rotation.db"
    _queued_database(path)
    monkeypatch.setattr(config, "DB_PATH", str(path))
    worker = sync_worker.SyncWorker(resource_types=("current_war",), poll_seconds=0.01)

    class StopPolling(Exception):
        pass

    def leave_transaction_open():
        worker.db.conn.exec_driver_sql(
            "UPDATE sync_tasks SET updated_at = '2026-10-11T00:00:00+00:00' WHERE id = 1"
        )
        assert worker.db.conn.in_transaction()
        return 0

    def verify_session_closed(_seconds):
        assert not worker.db.conn.in_transaction()
        contender = sqlite3.connect(str(path), timeout=0.1)
        try:
            contender.execute("BEGIN IMMEDIATE")
            contender.rollback()
        finally:
            contender.close()
        raise StopPolling()

    monkeypatch.setattr(worker, "_claim", leave_transaction_open)
    monkeypatch.setattr(sync_worker.time, "sleep", verify_session_closed)
    try:
        with pytest.raises(StopPolling):
            worker.run()
    finally:
        worker.close()


def test_worker_does_not_hide_other_claim_errors(monkeypatch, tmp_path):
    path = tmp_path / "worker-sql-error.db"
    _queued_database(path)
    monkeypatch.setattr(config, "DB_PATH", str(path))
    worker = sync_worker.SyncWorker(resource_types=("current_war",))

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: sync_tasks")

    monkeypatch.setattr(worker.queue, "claim_tasks", fail)
    try:
        with pytest.raises(
            (sqlite3.OperationalError, SqlAlchemyOperationalError), match="no such table",
        ):
            worker._claim()
    finally:
        worker.close()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_worker_claims_executes_and_settles_with_postgres_sessions(monkeypatch):
    import uuid
    from pathlib import Path

    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from shared.db.core import CoreDatabase

    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("worker PostgreSQL integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for worker integration")
    monkeypatch.setenv("DATABASE_URL", database_url)

    schema_name = f"sync_worker_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    base_engine = create_engine(database_url)
    scoped_query = dict(parsed_url.query)
    search_path_option = f"-csearch_path={schema_name}"
    existing_options = scoped_query.get("options")
    scoped_query["options"] = (
        f"{existing_options} {search_path_option}"
        if existing_options
        else search_path_option
    )
    scoped_url = parsed_url.set(query=scoped_query)
    setup_database = CoreDatabase(scoped_url)
    try:
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        with setup_database.connect() as connection:
            alembic_config = Config(
                str(Path(__file__).resolve().parents[2] / "alembic.ini")
            )
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")
            connection.commit()

        with setup_database.session() as session:
            repository = SyncQueueRepository(session.conn, session.transaction)
            repository.reconcile_interests(
                [{
                    "source_type": "test",
                    "source_key": "postgres-worker-one",
                    "alliance_id": None,
                    "resource_type": "current_war",
                    "resource_key": "#2QQ",
                    "priority": "realtime",
                    "desired_interval_seconds": 120,
                }],
                managed_source_types=("test",),
                now=NOW,
            )
            repository.rebuild_targets(now=NOW)
            repository.set_target_modes(("current_war",), now=NOW)
            tasks = repository.plan_due_tasks(mode="live", now=NOW)
            assert len(tasks) == 1

        observed = {}

        def fake_execute(resource_type, resource_key, *, db):
            observed["session"] = db
            return {
                "status": "success",
                "reason": f"{resource_type}:{resource_key}",
            }

        monkeypatch.setattr(sync_worker, "execute_resource_task", fake_execute)
        monkeypatch.setattr(
            sync_worker, "_open_worker_database",
            lambda: CoreDatabase(scoped_url),
        )
        worker = sync_worker.SyncWorker(
            resource_types=("current_war",), concurrency=1, poll_seconds=0.01,
            worker_id="postgres-test-worker",
        )
        try:
            assert worker.database.engine.dialect.name == "postgresql"
            result = worker.run(once=True)
            assert observed["session"] is not worker.db
        finally:
            worker.close()

        with setup_database.session() as session:
            task = session.conn.exec_driver_sql(
                "SELECT status, result_json FROM sync_tasks WHERE mode = 'live'"
            ).mappings().one()
            attempt = session.conn.exec_driver_sql(
                "SELECT status FROM sync_attempts"
            ).mappings().one()
            run = session.conn.exec_driver_sql(
                "SELECT status FROM sync_job_runs WHERE job_id = 'sync_worker:current_war'"
            ).mappings().one()
        assert result == {"claimed": 1, "settled": 1}
        assert task["status"] == "succeeded"
        assert '"reason": "current_war:#2QQ"' in task["result_json"]
        assert attempt["status"] == "succeeded"
        assert run["status"] == "success"
    finally:
        setup_database.dispose()
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        base_engine.dispose()
