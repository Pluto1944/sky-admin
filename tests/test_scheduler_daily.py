from datetime import datetime, timezone
from types import SimpleNamespace

import requests

from scripts.scheduler import (
    JOBS,
    _count_job_runs_today,
    _ensure_rows,
    _next_daily_retry_at,
    _next_run_iso,
    _parse_next_run_at,
    _resume_war_layout_retry_for_today,
    _war_layout_failure_is_retryable,
    run_one,
)
from shared.observability import capture_external_requests, observe_external_request


def test_war_layout_runs_at_next_0900_shanghai():
    before = datetime(2026, 9, 22, 0, 30, tzinfo=timezone.utc)  # 08:30 CST
    after = datetime(2026, 9, 22, 2, 0, tzinfo=timezone.utc)  # 10:00 CST
    assert _next_run_iso(JOBS["war_layout"], before) == "2026-09-22T01:00:00+00:00"
    assert _next_run_iso(JOBS["war_layout"], after) == "2026-09-23T01:00:00+00:00"


def test_war_layout_is_excluded_from_broad_manual_all():
    assert JOBS["war_layout"]["include_in_all"] is False


def test_current_wars_refreshes_every_two_minutes():
    assert JOBS["current_wars"]["interval"] == 2


def test_sync_shadow_planner_is_inert_by_default():
    job = JOBS["sync_shadow_plan"]
    assert job["enabled_default"] is False
    assert job["include_in_all"] is False


def test_sync_queue_planner_is_inert_by_default():
    job = JOBS["sync_queue_plan"]
    assert job["enabled_default"] is False
    assert job["include_in_all"] is False


def test_next_run_parser_honors_persisted_timestamp():
    expected = datetime(2026, 9, 23, 1, 0, tzinfo=timezone.utc).timestamp()
    assert _parse_next_run_at({"next_run_at": "2026-09-23T01:00:00+00:00"}) == expected
    assert _parse_next_run_at({"next_run_at": "invalid"}) is None


def test_war_layout_retries_transient_source_and_image_errors_only():
    transient_500 = SimpleNamespace(
        provider="socialdata", outcome="http_error", http_status=500,
    )
    network_error = SimpleNamespace(
        provider="x_api", outcome="network_error", http_status=None,
    )
    rate_limited = SimpleNamespace(
        provider="socialdata", outcome="rate_limited", http_status=429,
    )
    billing_error = SimpleNamespace(
        provider="socialdata", outcome="http_error", http_status=402,
    )
    wechat_error = SimpleNamespace(
        provider="wechat_official", outcome="http_error", http_status=500,
    )
    image_ssl_error = SimpleNamespace(
        provider="layout_image", outcome="error", http_status=None,
        error_type="SSLError",
    )
    image_transient_500 = SimpleNamespace(
        provider="layout_image", outcome="http_error", http_status=503,
    )
    image_auth_error = SimpleNamespace(
        provider="layout_image", outcome="http_error", http_status=403,
    )
    image_rate_limited = SimpleNamespace(
        provider="layout_image", outcome="rate_limited", http_status=429,
    )

    assert _war_layout_failure_is_retryable("failed", [transient_500])
    assert _war_layout_failure_is_retryable("failed", [network_error])
    assert _war_layout_failure_is_retryable("failed", [image_ssl_error])
    assert _war_layout_failure_is_retryable("failed", [image_transient_500])
    assert not _war_layout_failure_is_retryable("failed", [rate_limited])
    assert not _war_layout_failure_is_retryable("failed", [billing_error])
    assert not _war_layout_failure_is_retryable("failed", [wechat_error])
    assert not _war_layout_failure_is_retryable("failed", [image_auth_error])
    assert not _war_layout_failure_is_retryable("failed", [image_rate_limited])
    assert not _war_layout_failure_is_retryable("success", [transient_500])
    assert not _war_layout_failure_is_retryable("failed", [])


def test_image_ssl_failure_is_recorded_as_retryable_layout_event():
    with capture_external_requests("war_layout") as collector:
        try:
            with observe_external_request("layout_image", "download"):
                raise requests.exceptions.SSLError("certificate handshake failed")
        except requests.RequestException:
            pass

    assert len(collector.events) == 1
    event = collector.events[0]
    assert event.provider == "layout_image"
    assert event.outcome == "error"
    assert event.error_type == "SSLError"
    assert _war_layout_failure_is_retryable("failed", collector.events)


def test_war_layout_retry_is_one_hour_later_and_stays_within_business_day():
    after_morning_run = datetime(2026, 12, 8, 1, 5, tzinfo=timezone.utc)  # 09:05 CST
    late_night = datetime(2026, 12, 8, 15, 30, tzinfo=timezone.utc)  # 23:30 CST

    assert _next_daily_retry_at(JOBS["war_layout"], after_morning_run, 60) == (
        "2026-12-08T02:05:00+00:00"
    )
    assert _next_daily_retry_at(JOBS["war_layout"], late_night, 60) is None


def test_daily_attempt_count_uses_beijing_calendar_day(db):
    db.conn.executemany(
        "INSERT INTO sync_job_runs (job_id, started_at, status) VALUES (?, ?, 'failed')",
        [
            ("war_layout", "2026-12-07T15:59:59+00:00"),
            ("war_layout", "2026-12-07T16:00:00+00:00"),
            ("war_layout", "2026-12-08T01:00:00+00:00"),
            ("farm_stats", "2026-12-08T01:00:00+00:00"),
        ],
    )
    assert _count_job_runs_today(
        db, "war_layout", datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc),
    ) == 2


def test_scheduled_war_layout_makes_three_persistent_retries(db, monkeypatch):
    _ensure_rows(db)
    real_datetime = datetime

    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = real_datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr("scripts.scheduler.datetime", _FixedDateTime)
    monkeypatch.setattr(
        "scripts.scheduler.now_iso",
        lambda: "2026-12-08T01:00:00+00:00",
    )
    monkeypatch.setattr(
        "scripts.scheduler._next_run_iso",
        lambda job, now=None: "next-daily-run",
    )
    monkeypatch.setattr(
        "scripts.scheduler._next_daily_retry_at",
        lambda job, now, delay: "one-hour-retry",
    )

    attempts = []

    def fail_with_socialdata_500(**kwargs):
        attempts.append(kwargs)
        response = requests.Response()
        response.status_code = 500
        error = requests.HTTPError("provider failure", response=response)
        with observe_external_request("socialdata", "search") as observation:
            observation.set_http_status(500)
            raise error

    monkeypatch.setitem(JOBS["war_layout"], "run", fail_with_socialdata_500)

    for expected_next_run in (
        "one-hour-retry",
        "one-hour-retry",
        "one-hour-retry",
        "next-daily-run",
    ):
        result = run_one(db, "war_layout", scheduled=True)
        assert result["status"] == "failed"
        row = db.conn.execute(
            "SELECT next_run_at FROM sync_jobs WHERE job_id='war_layout'"
        ).fetchone()
        assert row[0] == expected_next_run

    assert _count_job_runs_today(
        db, "war_layout", datetime(2026, 12, 8, 1, 30, tzinfo=timezone.utc),
    ) == 4
    assert [attempt["defer_partial_draft"] for attempt in attempts] == [
        True, True, True, False,
    ]
    assert {attempt["collection_batch_id"] for attempt in attempts} == {
        "scheduled:2026-12-08",
    }


def test_scheduler_restart_recovers_retry_for_a_failed_run_today(db):
    _ensure_rows(db)
    with db.transaction():
        run = db.conn.execute(
            """INSERT INTO sync_job_runs
               (job_id, started_at, finished_at, status)
               VALUES ('war_layout', '2026-12-08T04:05:00+00:00',
                       '2026-12-08T04:05:45+00:00', 'failed')""",
        )
        run_id = run.lastrowid
        db.conn.execute(
            """INSERT INTO external_request_events
               (run_id, job_id, provider, operation, outcome, http_status,
                duration_ms, started_at)
               VALUES (?, 'war_layout', 'socialdata', 'search', 'http_error',
                       500, 300, '2026-12-08T04:05:20+00:00')""",
            (run_id,),
        )
        db.conn.execute(
            "UPDATE sync_jobs SET next_run_at='2026-12-09T01:00:00+00:00' "
            "WHERE job_id='war_layout'"
        )

    recovered = _resume_war_layout_retry_for_today(
        db, datetime(2026, 12, 8, 4, 42, tzinfo=timezone.utc),
    )

    assert recovered is True
    next_run = db.conn.execute(
        "SELECT next_run_at FROM sync_jobs WHERE job_id='war_layout'"
    ).fetchone()[0]
    assert next_run == "2026-12-08T05:05:45+00:00"
