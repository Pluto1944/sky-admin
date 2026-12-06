from datetime import datetime, timezone
import os
import uuid
from urllib.error import HTTPError
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from scripts.observability_report import build_report
from scripts.scheduler import JOBS, _ensure_rows, run_one
from modules.sync_queue.repository import SyncQueueRepository
from shared.db.connection import Database
from shared.db.core import CoreDatabase
from tests.postgres_test_utils import is_local_postgres_test_url
from shared.observability import (
    capture_external_requests,
    finish_job_run,
    interrupt_running_job_runs,
    observe_external_request,
    prune_observability_history,
    start_job_run,
    start_job_run,
)


def _start(db, job_id, started_at):
    return start_job_run(
        db.conn, job_id, started_at, transaction=db.transaction,
    )


def _finish(db, **kwargs):
    return finish_job_run(db.conn, transaction=db.transaction, **kwargs)


def _interrupt(db, **kwargs):
    return interrupt_running_job_runs(
        db.conn, transaction=db.transaction, **kwargs,
    )


def _prune(db, **kwargs):
    return prune_observability_history(
        db.conn, transaction=db.transaction, **kwargs,
    )


def test_request_observation_classifies_wrapped_http_429():
    with capture_external_requests("cwl_live") as collector:
        try:
            with observe_external_request(
                "coc_official", "cwl_war", resource_key="#WAR",
            ):
                try:
                    raise HTTPError("https://example.invalid", 429, "limited", {}, None)
                except HTTPError as exc:
                    raise RuntimeError("upstream failed") from exc
        except RuntimeError:
            pass

    assert len(collector.events) == 1
    event = collector.events[0]
    assert event.job_id == "cwl_live"
    assert event.provider == "coc_official"
    assert event.operation == "cwl_war"
    assert event.resource_key == "#WAR"
    assert event.outcome == "rate_limited"
    assert event.http_status == 429


def test_expected_http_status_is_not_counted_as_external_failure():
    with capture_external_requests("cwl_live") as collector:
        try:
            with observe_external_request(
                "coc_official",
                "cwl_group",
                expected_http_statuses=(404,),
            ):
                raise HTTPError("https://example.invalid", 404, "missing", {}, None)
        except HTTPError:
            pass

    db = Database(":memory:")
    db.init_schema()
    db.conn.execute(
        "INSERT INTO sync_jobs (job_id, job_name) VALUES ('cwl_live', 'CWL')"
    )
    db.conn.commit()
    run_id = _start(db, "cwl_live", "2026-10-07T00:00:00+00:00")
    _finish(
        db,
        run_id=run_id,
        job_id="cwl_live",
        finished_at="2026-10-07T00:00:01+00:00",
        status="success",
        duration_ms=1000,
        reason="not in league",
        events=collector.events,
    )

    run = db.conn.execute(
        "SELECT * FROM sync_job_runs WHERE id = ?", (run_id,)
    ).fetchone()
    assert collector.events[0].outcome == "expected_http_status"
    assert run["external_request_count"] == 1
    assert run["external_failure_count"] == 0
    db.close()


def test_scheduler_persists_job_run_and_external_request(monkeypatch):
    def observed_job():
        with observe_external_request(
            "coc_official", "clan_profile", resource_key="#2QQ",
        ):
            pass
        return {"status": "success", "reason": "ok"}

    monkeypatch.setitem(JOBS, "observed_test", {
        "name": "观测测试",
        "interval": 60,
        "run": observed_job,
    })
    db = Database(":memory:")
    db.init_schema()
    _ensure_rows(db)

    result = run_one(db, "observed_test")

    assert result == {"status": "success", "reason": "ok"}
    run = db.conn.execute(
        "SELECT * FROM sync_job_runs WHERE job_id = 'observed_test'"
    ).fetchone()
    assert run["status"] == "success"
    assert run["external_request_count"] == 1
    assert run["external_failure_count"] == 0
    event = db.conn.execute(
        "SELECT * FROM external_request_events WHERE run_id = ?", (run["id"],)
    ).fetchone()
    assert event["provider"] == "coc_official"
    assert event["operation"] == "clan_profile"
    assert event["outcome"] == "success"
    db.close()


def test_observability_write_failure_does_not_change_job_result(monkeypatch):
    def fail_start(*_args, **_kwargs):
        raise RuntimeError("metrics down")

    monkeypatch.setitem(JOBS, "metrics_failure_test", {
        "name": "观测失败测试",
        "interval": 60,
        "run": lambda: {"status": "success", "reason": "business ok"},
    })
    monkeypatch.setattr(
        "scripts.scheduler.start_job_run",
        fail_start,
    )
    db = Database(":memory:")
    db.init_schema()
    _ensure_rows(db)

    result = run_one(db, "metrics_failure_test")

    assert result == {"status": "success", "reason": "business ok"}
    row = db.conn.execute(
        "SELECT last_status FROM sync_jobs WHERE job_id = 'metrics_failure_test'"
    ).fetchone()
    assert row["last_status"] == "success"
    db.close()


def test_observability_finish_failure_does_not_change_job_result(monkeypatch):
    def fail_finish(*_args, **_kwargs):
        raise RuntimeError("metrics flush down")

    monkeypatch.setitem(JOBS, "metrics_finish_failure_test", {
        "name": "观测完成失败测试",
        "interval": 60,
        "run": lambda: {"status": "success", "reason": "business ok"},
    })
    monkeypatch.setattr("scripts.scheduler.finish_job_run", fail_finish)
    db = Database(":memory:")
    db.init_schema()
    _ensure_rows(db)

    result = run_one(db, "metrics_finish_failure_test")

    assert result == {"status": "success", "reason": "business ok"}
    row = db.conn.execute(
        "SELECT last_status FROM sync_jobs WHERE job_id = 'metrics_finish_failure_test'"
    ).fetchone()
    assert row["last_status"] == "success"
    db.close()


def test_scheduler_restart_marks_abandoned_run_interrupted():
    db = Database(":memory:")
    db.init_schema()
    db.conn.execute(
        """INSERT INTO sync_jobs
           (job_id, job_name, last_status, last_error)
           VALUES ('cwl_live', 'CWL', 'running', '')"""
    )
    db.conn.commit()
    run_id = _start(db, "cwl_live", "2026-10-08T04:54:21+00:00")

    recovered = _interrupt(db, interrupted_at="2026-10-08T04:55:07+00:00")

    assert recovered == 1
    run = db.conn.execute(
        "SELECT * FROM sync_job_runs WHERE id = ?", (run_id,)
    ).fetchone()
    assert run["status"] == "interrupted"
    assert run["finished_at"] == "2026-10-08T04:55:07+00:00"
    assert run["duration_ms"] is None
    assert run["reason"] == "调度器进程重启，上一轮未正常结束"
    job = db.conn.execute(
        "SELECT last_status, last_error FROM sync_jobs WHERE job_id = 'cwl_live'"
    ).fetchone()
    assert job["last_status"] == "interrupted"
    assert job["last_error"] == run["reason"]
    assert _interrupt(db, interrupted_at="2026-10-08T05:00:00+00:00") == 0
    db.close()


def test_interrupted_run_recovery_isolated_by_process_prefix():
    db = Database(":memory:")
    db.init_schema()
    scheduler_run = _start(db, "current_wars", "2026-10-08T00:00:00+00:00")
    worker_run = _start(db, "sync_worker:current_war", "2026-10-08T00:00:00+00:00")

    scheduler_count = _interrupt(
        db,
        interrupted_at="2026-10-08T00:01:00+00:00",
        exclude_job_prefixes=("sync_worker:",),
    )
    assert scheduler_count == 1
    assert db.conn.execute(
        "SELECT status FROM sync_job_runs WHERE id = ?", (scheduler_run,),
    ).fetchone()[0] == "interrupted"
    assert db.conn.execute(
        "SELECT status FROM sync_job_runs WHERE id = ?", (worker_run,),
    ).fetchone()[0] == "running"

    worker_count = _interrupt(
        db,
        interrupted_at="2026-10-08T00:02:00+00:00",
        job_id_prefix="sync_worker:",
    )
    assert worker_count == 1
    assert db.conn.execute(
        "SELECT status FROM sync_job_runs WHERE id = ?", (worker_run,),
    ).fetchone()[0] == "interrupted"
    db.close()


def test_prune_removes_old_runs_and_request_events():
    db = Database(":memory:")
    db.init_schema()
    db.conn.execute(
        "INSERT INTO sync_jobs (job_id, job_name) VALUES ('old_job', 'old')"
    )
    db.conn.commit()
    run_id = _start(db, "old_job", "2026-08-01T00:00:00+00:00")
    with capture_external_requests("old_job") as collector:
        with observe_external_request("coc_official", "clan_profile"):
            pass
    _finish(
        db,
        run_id=run_id,
        job_id="old_job",
        finished_at="2026-08-01T00:00:01+00:00",
        status="success",
        duration_ms=1000,
        reason="ok",
        events=collector.events,
    )

    deleted = _prune(
        db,
        retention_days=30,
        now=datetime(2026, 10, 7, tzinfo=timezone.utc),
    )

    assert deleted == 1
    assert db.conn.execute("SELECT COUNT(*) FROM sync_job_runs").fetchone()[0] == 0
    assert db.conn.execute("SELECT COUNT(*) FROM external_request_events").fetchone()[0] == 0
    db.close()


def test_prune_deletes_expired_runs_in_bounded_transactions():
    db = Database(":memory:")
    db.init_schema()
    for index in range(5):
        db.conn.execute(
            """INSERT INTO sync_job_runs (job_id, started_at, finished_at, status)
               VALUES (?, ?, ?, 'success')""",
            (f"expired_{index}", "2026-08-01T00:00:00+00:00", "2026-08-01T00:00:01+00:00"),
        )
    db.conn.execute(
        """INSERT INTO sync_job_runs (job_id, started_at, finished_at, status)
           VALUES ('fresh_job', '2026-10-06T00:00:00+00:00', '2026-10-06T00:00:01+00:00', 'success')"""
    )
    db.conn.commit()

    transaction_calls = []

    def tracked_transaction(*, write=True):
        transaction_calls.append(write)
        return db.transaction(write=write)

    deleted = prune_observability_history(
        db.conn,
        retention_days=30,
        now=datetime(2026, 10, 7, tzinfo=timezone.utc),
        transaction=tracked_transaction,
        batch_size=2,
    )

    assert deleted == 5
    assert transaction_calls == [True, True, True]
    assert db.conn.execute("SELECT job_id FROM sync_job_runs").fetchall()[0][0] == "fresh_job"
    db.close()


def test_observability_retention_indexes_exist_after_sqlite_bootstrap():
    db = Database(":memory:")
    db.init_schema()

    run_indexes = {row[1] for row in db.conn.execute("PRAGMA index_list(sync_job_runs)")}
    event_indexes = {row[1] for row in db.conn.execute("PRAGMA index_list(external_request_events)")}

    assert "idx_sync_job_runs_started_at" in run_indexes
    assert "idx_external_requests_run_id" in event_indexes
    db.close()


def test_report_summarizes_requests_jobs_and_freshness():
    db = Database(":memory:")
    db.init_schema()
    db.conn.execute(
        "INSERT INTO sync_jobs (job_id, job_name) VALUES ('report_job', 'report')"
    )
    db.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, updated_at,
            attempted_at, failure_count, last_success_at)
           VALUES ('#2QQ', '云深', 'combat', 'in_war', '{}', ?, ?, 0, ?)""",
        (
            "2026-10-07T00:00:00+00:00",
            "2026-10-07T00:00:00+00:00",
            "2026-10-07T00:00:00+00:00",
        ),
    )
    db.conn.commit()
    run_id = _start(db, "report_job", "2026-10-07T00:00:00+00:00")
    with capture_external_requests("report_job") as collector:
        with observe_external_request("coc_official", "current_war"):
            pass
    _finish(
        db,
        run_id=run_id,
        job_id="report_job",
        finished_at="2026-10-07T00:00:01+00:00",
        status="success",
        duration_ms=1000,
        reason="ok",
        events=collector.events,
    )

    report = build_report(
        db.conn,
        hours=24,
        now=datetime(2026, 10, 7, 1, tzinfo=timezone.utc),
    )

    assert report["requests"][0]["requests"] == 1
    assert report["requests"][0]["success_rate"] == 1.0
    assert report["jobs"][0]["external_requests"] == 1
    assert report["jobs"][0]["interrupted_runs"] == 0
    assert report["freshness"]["current_wars"][0]["clan_tag"] == "#2QQ"
    assert report["sync_queue"] == {
        "available": True,
        "interests": {},
        "targets": {},
        "tasks": {},
        "overdue_targets": 0,
        "expired_leases": 0,
        "recent_attempts": {},
    }
    db.close()


def test_report_summarizes_shadow_queue_without_resource_keys():
    db = Database(":memory:")
    db.init_schema()
    repo = SyncQueueRepository(db.conn, db.transaction)
    now = datetime(2026, 10, 7, 1, tzinfo=timezone.utc)
    repo.reconcile_interests(
        [{
            "source_type": "test",
            "source_key": "one",
            "alliance_id": None,
            "resource_type": "current_war",
            "resource_key": "#SECRET",
            "priority": "realtime",
            "desired_interval_seconds": 120,
        }],
        managed_source_types=("test",),
        now=now,
    )
    repo.rebuild_targets(now=now)
    repo.plan_due_tasks(mode="shadow", now=now)

    report = build_report(db.conn, hours=24, now=now)

    assert report["sync_queue"]["interests"] == {"active": 1}
    assert report["sync_queue"]["targets"] == {"realtime:active": 1}
    assert report["sync_queue"]["tasks"] == {"shadow:shadowed": 1}
    assert "#SECRET" not in str(report["sync_queue"])
    db.close()


def test_report_distinguishes_interrupted_and_running_runs():
    db = Database(":memory:")
    db.init_schema()
    db.conn.execute(
        "INSERT INTO sync_jobs (job_id, job_name) VALUES ('cwl_live', 'CWL')"
    )
    db.conn.commit()
    _start(db, "cwl_live", "2026-10-08T00:00:00+00:00")
    _interrupt(db, interrupted_at="2026-10-08T00:01:00+00:00")
    _start(db, "cwl_live", "2026-10-08T00:02:00+00:00")

    report = build_report(
        db.conn,
        hours=24,
        now=datetime(2026, 10, 8, 1, tzinfo=timezone.utc),
    )

    assert report["jobs"] == [{
        "job_id": "cwl_live",
        "runs": 2,
        "failed_runs": 0,
        "interrupted_runs": 1,
        "running_runs": 1,
        "external_requests": 0,
        "external_failures": 0,
        "rate_limited": 0,
        "avg_duration_ms": None,
        "p95_duration_ms": None,
        "max_duration_ms": None,
        "last_started_at": "2026-10-08T00:02:00+00:00",
    }]
    db.close()


def test_report_runs_on_core_database_connection(tmp_path):
    path = tmp_path / "observability-core.sqlite"
    legacy = Database(str(path))
    legacy.init_schema()
    legacy.conn.execute(
        "INSERT INTO sync_jobs (job_id, job_name) VALUES ('core_report', 'Core 报告')"
    )
    legacy.conn.commit()
    legacy.close()

    database = CoreDatabase(f"sqlite+pysqlite:///{path}")
    try:
        with database.session() as session:
            start_job_run(
                session.conn,
                "core_report",
                "2026-10-08T00:00:00+00:00",
                transaction=session.transaction,
            )
            report = build_report(
                session.conn,
                hours=24,
                now=datetime(2026, 10, 8, 1, tzinfo=timezone.utc),
            )
    finally:
        database.dispose()

    assert report["sync_queue"]["available"] is True
    assert report["jobs"][0]["job_id"] == "core_report"


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_report_runs_on_postgres_core_connection(monkeypatch):
    from shared.db.core import CoreDatabase

    url = make_url(os.environ["TEST_POSTGRES_URL"])
    if not is_local_postgres_test_url(url):
        pytest.skip("observability integration test is restricted to local PostgreSQL")
    if not (url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for observability checks")

    schema = f"observability_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema}"'
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_POSTGRES_URL"])
    engine = create_engine(
        url,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    database = None
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")
            connection.commit()
            connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            connection.commit()
            migration_config = AlembicConfig(
                str(Path(__file__).resolve().parents[1] / "alembic.ini")
            )
            migration_config.attributes["connection"] = connection
            command.upgrade(migration_config, "head")
            connection.commit()

        database = CoreDatabase(engine=engine)
        with database.session() as session:
            start_job_run(
                session.conn,
                "postgres_report",
                "2026-10-08T00:00:00+00:00",
                transaction=session.transaction,
            )
            report = build_report(
                session.conn,
                hours=24,
                now=datetime(2026, 10, 8, 1, tzinfo=timezone.utc),
            )
            for index in range(2):
                job_id = f"postgres_expired_{index}"
                run_id = start_job_run(
                    session.conn,
                    job_id,
                    "2026-08-01T00:00:00+00:00",
                    transaction=session.transaction,
                )
                with capture_external_requests(job_id) as collector:
                    with observe_external_request("coc_official", "clan_profile"):
                        pass
                finish_job_run(
                    session.conn,
                    run_id=run_id,
                    job_id=job_id,
                    finished_at="2026-08-01T00:00:01+00:00",
                    status="success",
                    duration_ms=1000,
                    reason="ok",
                    events=collector.events,
                    transaction=session.transaction,
                )

            start_job_run(
                session.conn,
                "postgres_fresh",
                "2026-10-07T00:00:00+00:00",
                transaction=session.transaction,
            )
            deleted = prune_observability_history(
                session.conn,
                retention_days=30,
                now=datetime(2026, 10, 8, 1, tzinfo=timezone.utc),
                transaction=session.transaction,
                batch_size=1,
            )
            remaining_expired = session.conn.exec_driver_sql(
                "SELECT COUNT(*) FROM sync_job_runs WHERE substr(job_id, 1, 17) = 'postgres_expired_'"
            ).scalar_one()
            remaining_expired_events = session.conn.exec_driver_sql(
                "SELECT COUNT(*) FROM external_request_events WHERE substr(job_id, 1, 17) = 'postgres_expired_'"
            ).scalar_one()
            fresh_runs = session.conn.exec_driver_sql(
                "SELECT COUNT(*) FROM sync_job_runs WHERE job_id = 'postgres_fresh'"
            ).scalar_one()
        assert report["jobs"][0]["job_id"] == "postgres_report"
        assert report["sync_queue"]["available"] is True
        assert deleted == 2
        assert remaining_expired == 0
        assert remaining_expired_events == 0
        assert fresh_runs == 1
    finally:
        if database is not None:
            database.dispose()
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()
