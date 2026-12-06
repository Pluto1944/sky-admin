"""Best-effort observability for scheduler jobs and external requests.

The request timer is deliberately independent from SQLite.  Network clients
only append sanitized events to the active in-process collector; the scheduler
flushes them after the business job has finished.  Metrics failures must never
change a synchronization result.
"""
from __future__ import annotations

import json
import subprocess
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterator
from urllib.error import HTTPError, URLError

from shared.db.sql import execute_sql, executemany_sql, row_to_dict


DEFAULT_RETENTION_DAYS = 30
_MAX_TEXT_LENGTH = 500
DEFAULT_INTERRUPTED_REASON = "调度器进程重启，上一轮未正常结束"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _limited(value: object | None, limit: int = _MAX_TEXT_LENGTH) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


@dataclass(frozen=True)
class ExternalRequestEvent:
    job_id: str
    provider: str
    operation: str
    resource_key: str | None
    outcome: str
    http_status: int | None
    duration_ms: int
    error_type: str | None
    started_at: str


@dataclass
class RequestCollector:
    job_id: str
    events: list[ExternalRequestEvent]


_collector: ContextVar[RequestCollector | None] = ContextVar(
    "external_request_collector", default=None,
)


class ExternalRequestObservation:
    """Mutable result used when a client handles an error without raising it."""

    def __init__(self) -> None:
        self.outcome = "success"
        self.http_status: int | None = None
        self.error_type: str | None = None

    def mark_failed(
        self,
        outcome: str = "error",
        *,
        http_status: int | None = None,
        error_type: str | None = None,
    ) -> None:
        self.outcome = outcome
        self.http_status = http_status
        self.error_type = _limited(error_type, 120)

    def set_http_status(self, status: object) -> None:
        if isinstance(status, int) and 100 <= status <= 599:
            self.http_status = status


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _classify_exception(exc: BaseException) -> tuple[str, int | None, str]:
    chain = list(_exception_chain(exc))
    http_status: int | None = None
    for item in chain:
        code = getattr(item, "code", None)
        if isinstance(code, int) and 100 <= code <= 599:
            http_status = code
            break
        response = getattr(item, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and 100 <= status_code <= 599:
            http_status = status_code
            break

    error_type = type(chain[0]).__name__
    if http_status == 429:
        return "rate_limited", http_status, error_type
    if http_status is not None:
        return "http_error", http_status, error_type
    if any(
        isinstance(item, (TimeoutError, subprocess.TimeoutExpired))
        or "timeout" in type(item).__name__.lower()
        for item in chain
    ):
        return "timeout", None, error_type
    if any(isinstance(item, URLError) for item in chain):
        return "network_error", None, error_type
    if any(isinstance(item, json.JSONDecodeError) for item in chain):
        return "invalid_response", None, error_type
    return "error", None, error_type


@contextmanager
def capture_external_requests(job_id: str) -> Iterator[RequestCollector]:
    """Collect instrumented network calls made inside one scheduler job."""
    collector = RequestCollector(job_id=job_id, events=[])
    token = _collector.set(collector)
    try:
        yield collector
    finally:
        _collector.reset(token)


@contextmanager
def observe_external_request(
    provider: str,
    operation: str,
    *,
    resource_key: str | None = None,
    expected_http_statuses: tuple[int, ...] = (),
) -> Iterator[ExternalRequestObservation]:
    """Time one external request when a scheduler collector is active.

    Callers may use ``mark_failed`` for failures represented by return values.
    Raised exceptions are classified automatically, including wrapped causes.
    No event is persisted here and no credentials or response bodies are kept.
    """
    collector = _collector.get()
    observation = ExternalRequestObservation()
    if collector is None:
        yield observation
        return

    started_at = _utc_now_iso()
    started = time.monotonic()
    try:
        yield observation
    except BaseException as exc:
        if observation.outcome == "success":
            outcome, status, error_type = _classify_exception(exc)
            if status in expected_http_statuses:
                outcome = "expected_http_status"
            observation.mark_failed(
                outcome, http_status=status, error_type=error_type,
            )
        raise
    finally:
        collector.events.append(
            ExternalRequestEvent(
                job_id=collector.job_id,
                provider=_limited(provider, 80) or "unknown",
                operation=_limited(operation, 120) or "request",
                resource_key=_limited(resource_key, 180),
                outcome=observation.outcome,
                http_status=observation.http_status,
                duration_ms=max(0, round((time.monotonic() - started) * 1000)),
                error_type=observation.error_type,
                started_at=started_at,
            )
        )


def start_job_run(conn, job_id: str, started_at: str, *, transaction) -> int:
    """Start a run in a caller-owned short transaction; both backends return its ID."""
    with transaction(write=True):
        row = execute_sql(
            conn,
            """INSERT INTO sync_job_runs (job_id, started_at, status)
               VALUES (:job_id, :started_at, 'running') RETURNING id""",
            {"job_id": job_id, "started_at": started_at},
        ).fetchone()
        return int(row[0])


def finish_job_run(
    conn,
    *,
    run_id: int,
    job_id: str,
    finished_at: str,
    status: str,
    duration_ms: int,
    reason: str,
    events: list[ExternalRequestEvent],
    transaction,
) -> None:
    successful_outcomes = {"success", "expected_http_status"}
    failures = sum(event.outcome not in successful_outcomes for event in events)
    rate_limited = sum(
        event.outcome == "rate_limited" or event.http_status == 429
        for event in events
    )
    with transaction(write=True):
        if events:
            executemany_sql(
                conn,
                """INSERT INTO external_request_events
                   (run_id, job_id, provider, operation, resource_key, outcome,
                    http_status, duration_ms, error_type, started_at)
                   VALUES (:run_id, :job_id, :provider, :operation, :resource_key,
                           :outcome, :http_status, :duration_ms, :error_type, :started_at)""",
                [
                    {
                        "run_id": run_id,
                        "job_id": event.job_id,
                        "provider": event.provider,
                        "operation": event.operation,
                        "resource_key": event.resource_key,
                        "outcome": event.outcome,
                        "http_status": event.http_status,
                        "duration_ms": event.duration_ms,
                        "error_type": event.error_type,
                        "started_at": event.started_at,
                    }
                    for event in events
                ],
            )
        execute_sql(
            conn,
            """UPDATE sync_job_runs
               SET finished_at = :finished_at, status = :status,
                   duration_ms = :duration_ms, reason = :reason,
                   external_request_count = :external_request_count,
                   external_failure_count = :external_failure_count,
                   rate_limited_count = :rate_limited_count
               WHERE id = :id AND job_id = :job_id""",
            {
                "finished_at": finished_at,
                "status": status,
                "duration_ms": max(0, int(duration_ms)),
                "reason": _limited(reason, 1000),
                "external_request_count": len(events),
                "external_failure_count": failures,
                "rate_limited_count": rate_limited,
                "id": run_id,
                "job_id": job_id,
            },
        )


def interrupt_running_job_runs(
    conn,
    *,
    interrupted_at: str,
    reason: str = DEFAULT_INTERRUPTED_REASON,
    job_id_prefix: str | None = None,
    exclude_job_prefixes: tuple[str, ...] = (),
    transaction,
) -> int:
    """Close runs abandoned by a previous scheduler process.

    The production scheduler is a singleton.  Therefore any ``running`` row
    that still exists when a new daemon process starts belongs to the previous
    process and can no longer finish normally.  Keep its duration and request
    counters unknown instead of fabricating a completed measurement.
    """
    filters = ["status = 'running'"]
    params: dict[str, str] = {}
    if job_id_prefix:
        filters.append("job_id LIKE :job_id_prefix")
        params["job_id_prefix"] = f"{job_id_prefix}%"
    for index, prefix in enumerate(exclude_job_prefixes):
        key = f"excluded_prefix_{index}"
        filters.append(f"job_id NOT LIKE :{key}")
        params[key] = f"{prefix}%"
    where = " AND ".join(filters)
    rows = execute_sql(
        conn, f"SELECT DISTINCT job_id FROM sync_job_runs WHERE {where}", params,
    ).fetchall()
    job_ids = [row_to_dict(row)["job_id"] for row in rows]
    if not job_ids:
        return 0

    message = _limited(reason, 1000) or DEFAULT_INTERRUPTED_REASON
    with transaction(write=True):
        cursor = execute_sql(
            conn,
            f"""UPDATE sync_job_runs
               SET finished_at = :interrupted_at, status = 'interrupted', reason = :reason
               WHERE {where}""",
            {**params, "interrupted_at": interrupted_at, "reason": message},
        )
        executemany_sql(
            conn,
            """UPDATE sync_jobs
               SET last_status = 'interrupted', last_error = :reason
               WHERE job_id = :job_id AND last_status = 'running'""",
            [{"reason": message, "job_id": job_id} for job_id in job_ids],
        )
    return max(0, int(cursor.rowcount))


def prune_observability_history(
    conn,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
    transaction,
    batch_size: int = 250,
) -> int:
    """Delete old runs in short transactions; request events cascade by indexed run_id."""
    if retention_days <= 0:
        raise ValueError("retention_days must be positive")
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    cutoff = (current.astimezone(timezone.utc) - timedelta(days=retention_days)).isoformat(
        timespec="seconds"
    )
    deleted = 0
    while True:
        with transaction(write=True):
            expired = execute_sql(
                conn,
                """SELECT id FROM sync_job_runs
                   WHERE started_at < :cutoff
                   ORDER BY started_at
                   LIMIT :batch_size""",
                {"batch_size": batch_size, "cutoff": cutoff},
            ).fetchall()
            run_ids = [row[0] for row in expired]
            if not run_ids:
                break

            params = {
                f"run_id_{index}": run_id
                for index, run_id in enumerate(run_ids)
            }
            placeholders = ", ".join(
                f":run_id_{index}" for index in range(len(run_ids))
            )
            removed = execute_sql(
                conn,
                f"DELETE FROM sync_job_runs WHERE id IN ({placeholders}) RETURNING id",
                params,
            ).fetchall()
            deleted += len(removed)
        if len(run_ids) < batch_size:
            break
    return deleted
