"""Persistent synchronization interests, targets, tasks and leases.

M4.0 uses this repository in shadow mode only.  The live-task methods are
implemented and tested now so a later worker can be introduced without
changing queue semantics while it is already holding production tasks.
"""
from __future__ import annotations

import json
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Mapping, Sequence

from shared.db.core import retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict


PRIORITY_RANK = {
    "backfill": 100,
    "scheduled": 200,
    "interactive": 300,
    "realtime": 400,
}
VALID_MODES = {"shadow", "live"}


class SyncQueueError(RuntimeError):
    """Queue state or ownership does not allow the requested operation."""


def _as_utc(value: datetime | None = None) -> datetime:
    result = value or datetime.now(timezone.utc)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return _as_utc(value).isoformat(timespec="seconds")


def _json(value: object | None) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, sort_keys=True)


def _limited(value: object | None, limit: int = 1000) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] if text else None


def _duration_ms(started_at: object, finished_at: datetime) -> int | None:
    if not started_at:
        return None
    try:
        started = datetime.fromisoformat(str(started_at).replace("Z", "+00:00"))
    except ValueError:
        return None
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)
    elapsed = _as_utc(finished_at) - started.astimezone(timezone.utc)
    return max(0, round(elapsed.total_seconds() * 1000))


def _validate_priority(priority: str) -> str:
    if priority not in PRIORITY_RANK:
        raise ValueError(f"unknown sync priority: {priority}")
    return priority


class SyncQueueRepository:
    """Synchronization queue SQL with transaction lifecycle supplied by shared DB."""

    def __init__(
        self,
        conn: Any,
        transaction: Callable[..., AbstractContextManager],
    ):
        self.conn = conn
        self.transaction = transaction

    def _execute(self, statement: str, parameters: Mapping[str, object] | None = None):
        return execute_sql(self.conn, statement, parameters)

    def _fetchone(
        self, statement: str, parameters: Mapping[str, object] | None = None
    ) -> dict | None:
        return row_to_dict(self._execute(statement, parameters).fetchone())

    def _fetchall(
        self, statement: str, parameters: Mapping[str, object] | None = None
    ) -> list[dict]:
        return [row_to_dict(row) for row in self._execute(statement, parameters).fetchall()]

    def _uses_row_locks(self) -> bool:
        return getattr(getattr(self.conn, "dialect", None), "name", None) == "postgresql"

    @retry_postgres_deadlock
    def upsert_interest(
        self,
        *,
        source_type: str,
        source_key: str,
        resource_type: str,
        resource_key: str,
        priority: str,
        desired_interval_seconds: int,
        alliance_id: int | None = None,
        expires_at: str | None = None,
        metadata: Mapping[str, object] | None = None,
        now: datetime | None = None,
    ) -> dict:
        """Create or refresh one independently managed synchronization interest."""
        selected_priority = _validate_priority(str(priority))
        interval = int(desired_interval_seconds)
        if interval <= 0:
            raise ValueError("desired_interval_seconds must be positive")
        keys = tuple(str(value or "").strip() for value in (
            source_type, source_key, resource_type, resource_key,
        ))
        if any(not value for value in keys):
            raise ValueError("sync interest keys must not be empty")
        timestamp = _iso(now)
        with self.transaction(write=True):
            self._execute(
                """INSERT INTO sync_interests
                   (source_type, source_key, alliance_id, resource_type, resource_key,
                    priority, desired_interval_seconds, status, expires_at,
                    metadata_json, created_at, updated_at)
                   VALUES (:source_type, :source_key, :alliance_id, :resource_type,
                           :resource_key, :priority, :desired_interval_seconds, 'active',
                           :expires_at, :metadata_json, :created_at, :updated_at)
                   ON CONFLICT(source_type, source_key, resource_type, resource_key)
                   DO UPDATE SET alliance_id=excluded.alliance_id,
                       priority=excluded.priority,
                       desired_interval_seconds=excluded.desired_interval_seconds,
                       status='active', expires_at=excluded.expires_at,
                       metadata_json=excluded.metadata_json,
                       updated_at=excluded.updated_at""",
                {
                    "source_type": keys[0], "source_key": keys[1],
                    "alliance_id": alliance_id, "resource_type": keys[2],
                    "resource_key": keys[3], "priority": selected_priority,
                    "desired_interval_seconds": interval, "expires_at": expires_at,
                    "metadata_json": _json(metadata), "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
            row = self._fetchone(
                """SELECT * FROM sync_interests
                   WHERE source_type=:source_type AND source_key=:source_key
                     AND resource_type=:resource_type AND resource_key=:resource_key""",
                dict(zip(("source_type", "source_key", "resource_type", "resource_key"), keys)),
            )
            result = row
        return result

    @retry_postgres_deadlock
    def reconcile_interests(
        self,
        interests: Iterable[Mapping[str, object]],
        *,
        managed_source_types: Sequence[str],
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Upsert one planner's complete interest set and deactivate stale rows."""
        source_types = tuple(dict.fromkeys(str(item) for item in managed_source_types))
        if not source_types:
            raise ValueError("managed_source_types must not be empty")
        timestamp = _iso(now)
        source_binds = {f"source_type_{index}": item for index, item in enumerate(source_types)}
        placeholders = ",".join(f":{key}" for key in source_binds)
        desired: dict[tuple[str, str, str, str], dict[str, object]] = {}
        for raw in interests:
            source_type = str(raw["source_type"]).strip()
            source_key = str(raw["source_key"]).strip()
            resource_type = str(raw["resource_type"]).strip()
            resource_key = str(raw["resource_key"]).strip()
            if source_type not in source_types:
                raise ValueError(f"unmanaged source_type: {source_type}")
            if not source_key or not resource_type or not resource_key:
                raise ValueError("sync interest keys must not be empty")
            priority = _validate_priority(str(raw["priority"]))
            interval = int(raw["desired_interval_seconds"])
            if interval <= 0:
                raise ValueError("desired_interval_seconds must be positive")
            key = (source_type, source_key, resource_type, resource_key)
            desired[key] = {
                "alliance_id": raw.get("alliance_id"),
                "priority": priority,
                "desired_interval_seconds": interval,
                "expires_at": raw.get("expires_at"),
                "metadata_json": _json(raw.get("metadata")),
            }

        inserted = updated = deactivated = unchanged = 0
        with self.transaction(write=True):
            existing_rows = self._fetchall(
                f"""SELECT * FROM sync_interests
                    WHERE source_type IN ({placeholders})""",
                source_binds,
            )
            existing = {
                (row["source_type"], row["source_key"], row["resource_type"], row["resource_key"]): row
                for row in existing_rows
            }
            for key, item in desired.items():
                row = existing.get(key)
                values = (
                    item["alliance_id"], item["priority"], item["desired_interval_seconds"],
                    item["expires_at"], item["metadata_json"],
                )
                if row is None:
                    self._execute(
                        """INSERT INTO sync_interests
                           (source_type, source_key, alliance_id, resource_type, resource_key,
                            priority, desired_interval_seconds, status, expires_at,
                            metadata_json, created_at, updated_at)
                           VALUES (:source_type, :source_key, :alliance_id, :resource_type,
                                   :resource_key, :priority, :desired_interval_seconds,
                                   'active', :expires_at, :metadata_json, :created_at, :updated_at)""",
                        {
                            "source_type": key[0], "source_key": key[1],
                            "alliance_id": values[0], "resource_type": key[2],
                            "resource_key": key[3], "priority": values[1],
                            "desired_interval_seconds": values[2], "expires_at": values[3],
                            "metadata_json": values[4], "created_at": timestamp,
                            "updated_at": timestamp,
                        },
                    )
                    inserted += 1
                    continue
                current = (
                    row["alliance_id"], row["priority"], row["desired_interval_seconds"],
                    row["expires_at"], row["metadata_json"],
                )
                if current == values and row["status"] == "active":
                    unchanged += 1
                    continue
                self._execute(
                    """UPDATE sync_interests
                       SET alliance_id = :alliance_id, priority = :priority,
                           desired_interval_seconds = :desired_interval_seconds,
                           status = 'active', expires_at = :expires_at,
                           metadata_json = :metadata_json, updated_at = :updated_at
                       WHERE id = :id""",
                    {
                        "alliance_id": values[0], "priority": values[1],
                        "desired_interval_seconds": values[2], "expires_at": values[3],
                        "metadata_json": values[4], "updated_at": timestamp, "id": row["id"],
                    },
                )
                updated += 1

            stale = set(existing) - set(desired)
            for key in stale:
                row = existing[key]
                if row["status"] == "inactive":
                    unchanged += 1
                    continue
                self._execute(
                    "UPDATE sync_interests SET status = 'inactive', updated_at = :updated_at "
                    "WHERE id = :id",
                    {"updated_at": timestamp, "id": row["id"]},
                )
                deactivated += 1
        return {
            "inserted": inserted,
            "updated": updated,
            "deactivated": deactivated,
            "unchanged": unchanged,
            "active": len(desired),
        }

    @retry_postgres_deadlock
    def rebuild_targets(self, *, now: datetime | None = None) -> dict[str, int]:
        """Aggregate active interests into one target per public resource."""
        current = _as_utc(now)
        timestamp = _iso(current)
        inserted = updated = deactivated = unchanged = 0
        with self.transaction(write=True):
            rows = self._fetchall(
                """SELECT * FROM sync_interests
                   WHERE status = 'active' AND (expires_at IS NULL OR expires_at > :timestamp)""",
                {"timestamp": timestamp},
            )
            grouped: dict[tuple[str, str], list[dict]] = {}
            for row in rows:
                grouped.setdefault((row["resource_type"], row["resource_key"]), []).append(row)

            existing = {
                (row["resource_type"], row["resource_key"]): row
                for row in self._fetchall("SELECT * FROM sync_targets")
            }
            for key, interests in grouped.items():
                priority = max(interests, key=lambda row: PRIORITY_RANK[row["priority"]])["priority"]
                interval = min(int(row["desired_interval_seconds"]) for row in interests)
                alliance_ids = sorted({
                    int(row["alliance_id"])
                    for row in interests
                    if row["alliance_id"] is not None
                })
                metadata = _json({
                    "interest_ids": sorted(int(row["id"]) for row in interests),
                    "source_types": sorted({row["source_type"] for row in interests}),
                })
                row = existing.get(key)
                policy = (
                    priority, PRIORITY_RANK[priority], interval, len(interests),
                    len(alliance_ids), metadata,
                )
                if row is None:
                    self._execute(
                        """INSERT INTO sync_targets
                           (resource_type, resource_key, priority, priority_rank,
                            desired_interval_seconds, interest_count, alliance_count,
                            status, metadata_json, next_due_at, created_at, updated_at)
                           VALUES (:resource_type, :resource_key, :priority, :priority_rank,
                                   :desired_interval_seconds, :interest_count, :alliance_count,
                                   'active', :metadata_json, :next_due_at, :created_at, :updated_at)""",
                        {
                            "resource_type": key[0], "resource_key": key[1],
                            "priority": policy[0], "priority_rank": policy[1],
                            "desired_interval_seconds": policy[2],
                            "interest_count": policy[3], "alliance_count": policy[4],
                            "metadata_json": metadata, "next_due_at": timestamp,
                            "created_at": timestamp, "updated_at": timestamp,
                        },
                    )
                    inserted += 1
                    continue
                current_policy = (
                    row["priority"], row["priority_rank"], row["desired_interval_seconds"],
                    row["interest_count"], row["alliance_count"], row["metadata_json"],
                )
                if current_policy == policy and row["status"] == "active":
                    unchanged += 1
                    continue
                accelerate = (
                    row["status"] != "active"
                    or PRIORITY_RANK[priority] > int(row["priority_rank"])
                    or interval < int(row["desired_interval_seconds"])
                )
                self._execute(
                    """UPDATE sync_targets
                       SET priority = :priority, priority_rank = :priority_rank,
                           desired_interval_seconds = :desired_interval_seconds,
                           interest_count = :interest_count, alliance_count = :alliance_count,
                           status = 'active', metadata_json = :metadata_json,
                           next_due_at = CASE WHEN :accelerate THEN :timestamp ELSE next_due_at END,
                           updated_at = :updated_at
                       WHERE id = :id""",
                    {
                        "priority": policy[0], "priority_rank": policy[1],
                        "desired_interval_seconds": policy[2], "interest_count": policy[3],
                        "alliance_count": policy[4], "metadata_json": metadata,
                        "accelerate": bool(accelerate), "timestamp": timestamp,
                        "updated_at": timestamp, "id": row["id"],
                    },
                )
                updated += 1

            stale = set(existing) - set(grouped)
            for key in stale:
                row = existing[key]
                if row["status"] == "inactive":
                    unchanged += 1
                    continue
                self._execute(
                    """UPDATE sync_targets
                       SET status = 'inactive', next_due_at = NULL, updated_at = :updated_at
                       WHERE id = :id""",
                    {"updated_at": timestamp, "id": row["id"]},
                )
                self._execute(
                    """UPDATE sync_tasks
                       SET status = 'cancelled', finished_at = :finished_at,
                           updated_at = :updated_at,
                           last_error = '同步目标已失效'
                       WHERE target_id = :target_id AND mode = 'live'
                         AND status IN ('pending', 'retry_wait')""",
                    {"finished_at": timestamp, "updated_at": timestamp, "target_id": row["id"]},
                )
                deactivated += 1
        return {
            "inserted": inserted,
            "updated": updated,
            "deactivated": deactivated,
            "unchanged": unchanged,
            "active": len(grouped),
        }

    @retry_postgres_deadlock
    def plan_due_tasks(
        self,
        *,
        mode: str = "shadow",
        now: datetime | None = None,
        limit: int = 1000,
        max_attempts: int = 3,
        resource_types: Sequence[str] | None = None,
    ) -> list[dict]:
        """Create at most one task per due target and advance its schedule."""
        if mode not in VALID_MODES:
            raise ValueError(f"unknown task mode: {mode}")
        if limit <= 0 or max_attempts <= 0:
            raise ValueError("limit and max_attempts must be positive")
        current = _as_utc(now)
        timestamp = _iso(current)
        selected_types = tuple(dict.fromkeys(str(item).strip() for item in (resource_types or ())))
        filters = [
            "status = 'active'",
            "planning_mode = :planning_mode",
            "(next_due_at IS NULL OR next_due_at <= :timestamp)",
        ]
        params: dict[str, object] = {"planning_mode": mode, "timestamp": timestamp}
        if selected_types:
            type_binds = {
                f"resource_type_{index}": item for index, item in enumerate(selected_types)
            }
            placeholders = ",".join(f":{key}" for key in type_binds)
            filters.append(f"resource_type IN ({placeholders})")
            params.update(type_binds)
        created: list[dict] = []
        task_status = "shadowed" if mode == "shadow" else "pending"
        with self.transaction(write=True):
            lock_clause = " FOR UPDATE SKIP LOCKED" if self._uses_row_locks() else ""
            rows = self._fetchall(
                f"""SELECT * FROM sync_targets
                    WHERE {' AND '.join(filters)}
                    ORDER BY priority_rank DESC, COALESCE(next_due_at, ''), id
                    LIMIT :limit{lock_clause}""",
                {**params, "limit": int(limit)},
            )
            for row in rows:
                slot = row["next_due_at"] or timestamp
                idempotency_key = (
                    f"{mode}:{row['resource_type']}:{row['resource_key']}:{slot}"
                )
                payload = {
                    "target_id": int(row["id"]),
                    "target_metadata": json.loads(row["metadata_json"] or "{}"),
                }
                cursor = self._execute(
                    """INSERT INTO sync_tasks
                       (target_id, task_type, resource_type, resource_key, priority,
                        priority_rank, mode, status, idempotency_key, due_at,
                        available_at, max_attempts, payload_json, result_json,
                        created_at, updated_at, finished_at)
                       VALUES (:target_id, :task_type, :resource_type, :resource_key,
                               :priority, :priority_rank, :mode, :status, :idempotency_key,
                               :due_at, :available_at, :max_attempts, :payload_json,
                               :result_json, :created_at, :updated_at, :finished_at)
                       ON CONFLICT(idempotency_key) DO NOTHING""",
                    {
                        "target_id": row["id"], "task_type": row["resource_type"],
                        "resource_type": row["resource_type"],
                        "resource_key": row["resource_key"], "priority": row["priority"],
                        "priority_rank": row["priority_rank"], "mode": mode,
                        "status": task_status, "idempotency_key": idempotency_key,
                        "due_at": timestamp, "available_at": timestamp,
                        "max_attempts": max_attempts, "payload_json": _json(payload),
                        "result_json": _json({"shadow": True}) if mode == "shadow" else None,
                        "created_at": timestamp, "updated_at": timestamp,
                        "finished_at": timestamp if mode == "shadow" else None,
                    },
                )
                next_due = _iso(current + timedelta(seconds=int(row["desired_interval_seconds"])))
                self._execute(
                    """UPDATE sync_targets
                       SET last_planned_at = :last_planned_at, next_due_at = :next_due_at,
                           updated_at = :updated_at WHERE id = :id""",
                    {
                        "last_planned_at": timestamp, "next_due_at": next_due,
                        "updated_at": timestamp, "id": row["id"],
                    },
                )
                if cursor.rowcount:
                    task = self._fetchone(
                        "SELECT * FROM sync_tasks WHERE idempotency_key = :idempotency_key",
                        {"idempotency_key": idempotency_key},
                    )
                    if task is not None:
                        created.append(task)
        return created

    @retry_postgres_deadlock
    def enqueue_interactive_task(
        self,
        resource_type: str,
        resource_key: str,
        *,
        cooldown_seconds: int,
        now: datetime | None = None,
        max_attempts: int = 3,
        payload: Mapping[str, object] | None = None,
    ) -> dict:
        """Queue one user-triggered live task with global dedupe and cooldown.

        The cooldown is resource-scoped rather than user-scoped, so multiple
        alliances subscribing to the same clan cannot multiply official API
        traffic.  Existing open work always wins.  A realtime target keeps its
        higher priority; a low-tier scheduled target is temporarily promoted
        only for this one task.
        """
        if cooldown_seconds <= 0 or max_attempts <= 0:
            raise ValueError("cooldown_seconds and max_attempts must be positive")
        current = _as_utc(now)
        timestamp = _iso(current)
        cutoff = _iso(current - timedelta(seconds=cooldown_seconds))
        with self.transaction(write=True):
            target = self._fetchone(
                """SELECT * FROM sync_targets
                   WHERE resource_type = :resource_type AND resource_key = :resource_key
                     AND status = 'active'""",
                {"resource_type": str(resource_type), "resource_key": str(resource_key)},
            )
            if target is None:
                raise SyncQueueError("同步目标尚未建立")
            if target["planning_mode"] != "live":
                raise SyncQueueError("同步目标尚未进入 live 模式")

            open_task = self._fetchone(
                """SELECT * FROM sync_tasks
                   WHERE target_id = :target_id AND mode = 'live'
                     AND status IN ('pending', 'running', 'retry_wait')
                   ORDER BY id DESC LIMIT 1""",
                {"target_id": target["id"]},
            )
            if open_task is not None:
                return {"accepted": False, "reason": "deduplicated", "task": open_task}

            recent = self._fetchone(
                """SELECT * FROM sync_tasks
                   WHERE target_id = :target_id AND mode = 'live' AND created_at > :cutoff
                   ORDER BY created_at DESC, id DESC LIMIT 1""",
                {"target_id": target["id"], "cutoff": cutoff},
            )
            if recent is not None:
                return {"accepted": False, "reason": "cooldown", "task": recent}

            priority = (
                target["priority"]
                if int(target["priority_rank"]) >= PRIORITY_RANK["interactive"]
                else "interactive"
            )
            priority_rank = PRIORITY_RANK[priority]
            bucket = int(current.timestamp()) // cooldown_seconds
            idempotency_key = (
                f"live:interactive:{resource_type}:{resource_key}:{bucket}"
            )
            task_payload = {
                "target_id": int(target["id"]),
                "target_metadata": json.loads(target["metadata_json"] or "{}"),
                "trigger": "interactive",
                **dict(payload or {}),
            }
            cursor = self._execute(
                """INSERT INTO sync_tasks
                   (target_id, task_type, resource_type, resource_key, priority,
                    priority_rank, mode, status, idempotency_key, due_at,
                    available_at, max_attempts, payload_json, created_at, updated_at)
                   VALUES (:target_id, :task_type, :resource_type, :resource_key,
                           :priority, :priority_rank, 'live', 'pending', :idempotency_key,
                           :due_at, :available_at, :max_attempts, :payload_json,
                           :created_at, :updated_at)
                   ON CONFLICT(idempotency_key) DO NOTHING""",
                {
                    "target_id": target["id"], "task_type": resource_type,
                    "resource_type": resource_type, "resource_key": resource_key,
                    "priority": priority, "priority_rank": priority_rank,
                    "idempotency_key": idempotency_key, "due_at": timestamp,
                    "available_at": timestamp, "max_attempts": max_attempts,
                    "payload_json": _json(task_payload), "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
            row = self._fetchone(
                "SELECT * FROM sync_tasks WHERE idempotency_key = :idempotency_key",
                {"idempotency_key": idempotency_key},
            )
            next_due = _iso(
                current + timedelta(seconds=int(target["desired_interval_seconds"]))
            )
            self._execute(
                """UPDATE sync_targets
                   SET last_planned_at = :last_planned_at, next_due_at = :next_due_at,
                       updated_at = :updated_at WHERE id = :id""",
                {
                    "last_planned_at": timestamp, "next_due_at": next_due,
                    "updated_at": timestamp, "id": target["id"],
                },
            )
            return {
                "accepted": bool(cursor.rowcount),
                "reason": "queued" if cursor.rowcount else "deduplicated",
                "task": row,
            }

    @retry_postgres_deadlock
    def set_target_modes(
        self,
        live_resource_types: Sequence[str],
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Apply the cut-over set and make every mode transition immediately due.

        Pending live work is cancelled on rollback.  A task already running may
        finish under its lease; legacy writers are only re-enabled after the
        same configuration change and process restart, so no new duplicate is
        introduced by this transaction.
        """
        live_types = {
            str(item).strip() for item in live_resource_types if str(item).strip()
        }
        timestamp = _iso(now)
        changed_to_live = changed_to_shadow = unchanged = 0
        with self.transaction(write=True):
            rows = self._fetchall(
                "SELECT id, resource_type, planning_mode FROM sync_targets"
            )
            for row in rows:
                desired = "live" if row["resource_type"] in live_types else "shadow"
                if row["planning_mode"] == desired:
                    unchanged += 1
                    continue
                self._execute(
                    """UPDATE sync_targets
                       SET planning_mode = :planning_mode, next_due_at = NULL,
                           updated_at = :updated_at WHERE id = :id""",
                    {"planning_mode": desired, "updated_at": timestamp, "id": row["id"]},
                )
                if desired == "live":
                    changed_to_live += 1
                else:
                    changed_to_shadow += 1
                    self._execute(
                        """UPDATE sync_tasks
                           SET status = 'cancelled', finished_at = :finished_at,
                               updated_at = :updated_at,
                               last_error = '资源类型已回滚到旧调度路径'
                           WHERE target_id = :target_id AND mode = 'live'
                             AND status IN ('pending', 'retry_wait')""",
                        {
                            "finished_at": timestamp, "updated_at": timestamp,
                            "target_id": row["id"],
                        },
                    )
        return {
            "live": changed_to_live,
            "shadow": changed_to_shadow,
            "unchanged": unchanged,
        }

    @retry_postgres_deadlock
    def prune_shadow_tasks(
        self,
        *,
        retention_days: int = 7,
        now: datetime | None = None,
    ) -> int:
        if retention_days <= 0:
            raise ValueError("retention_days must be positive")
        cutoff = _iso(_as_utc(now) - timedelta(days=retention_days))
        with self.transaction(write=True):
            cursor = self._execute(
                "DELETE FROM sync_tasks WHERE mode = 'shadow' AND created_at < :cutoff",
                {"cutoff": cutoff},
            )
        return max(0, int(cursor.rowcount))

    def _recover_expired_leases_locked(self, timestamp: str) -> int:
        rows = self._fetchall(
            """SELECT * FROM sync_tasks
               WHERE mode = 'live' AND status = 'running'
                 AND lease_expires_at IS NOT NULL AND lease_expires_at <= :timestamp""",
            {"timestamp": timestamp},
        )
        for row in rows:
            exhausted = int(row["attempt_count"]) >= int(row["max_attempts"])
            status = "dead" if exhausted else "retry_wait"
            self._execute(
                """UPDATE sync_tasks
                   SET status = :status, available_at = :available_at, lease_owner = NULL,
                       lease_expires_at = NULL, last_error = 'Worker 租约过期',
                       updated_at = :updated_at,
                       finished_at = CASE WHEN :exhausted THEN :timestamp ELSE NULL END
                   WHERE id = :id AND status = 'running'""",
                {
                    "status": status, "available_at": timestamp, "updated_at": timestamp,
                    "exhausted": bool(exhausted), "timestamp": timestamp, "id": row["id"],
                },
            )
            self._execute(
                """UPDATE sync_attempts
                   SET status = 'interrupted', finished_at = :finished_at,
                       error_type = 'LeaseExpired',
                       error_message = 'Worker 租约过期'
                   WHERE task_id = :task_id AND attempt_no = :attempt_no
                     AND status = 'running'""",
                {
                    "finished_at": timestamp, "task_id": row["id"],
                    "attempt_no": row["attempt_count"],
                },
            )
        return len(rows)

    @retry_postgres_deadlock
    def recover_expired_leases(self, *, now: datetime | None = None) -> int:
        timestamp = _iso(now)
        with self.transaction(write=True):
            recovered = self._recover_expired_leases_locked(timestamp)
            return recovered

    @retry_postgres_deadlock
    def interrupt_running_tasks(
        self,
        *,
        reason: str = "Worker 进程重启",
        now: datetime | None = None,
    ) -> int:
        """Release all leases owned by the previous singleton worker process."""
        timestamp = _iso(now)
        message = _limited(reason) or "Worker 进程重启"
        with self.transaction(write=True):
            rows = self._fetchall(
                "SELECT * FROM sync_tasks WHERE mode = 'live' AND status = 'running'"
            )
            for row in rows:
                exhausted = int(row["attempt_count"]) >= int(row["max_attempts"])
                status = "dead" if exhausted else "retry_wait"
                self._execute(
                    """UPDATE sync_tasks
                       SET status = :status, available_at = :available_at, lease_owner = NULL,
                           lease_expires_at = NULL, last_error = :last_error,
                           updated_at = :updated_at,
                           finished_at = CASE WHEN :exhausted THEN :timestamp ELSE NULL END
                       WHERE id = :id AND status = 'running'""",
                    {
                        "status": status, "available_at": timestamp, "last_error": message,
                        "updated_at": timestamp, "exhausted": bool(exhausted),
                        "timestamp": timestamp, "id": row["id"],
                    },
                )
                self._execute(
                    """UPDATE sync_attempts
                       SET status = 'interrupted', finished_at = :finished_at,
                           error_type = 'WorkerRestarted', error_message = :error_message
                       WHERE task_id = :task_id AND attempt_no = :attempt_no
                         AND status = 'running'""",
                    {
                        "finished_at": timestamp, "error_message": message,
                        "task_id": row["id"], "attempt_no": row["attempt_count"],
                    },
                )
            return len(rows)

    @retry_postgres_deadlock
    def claim_tasks(
        self,
        worker_id: str,
        *,
        limit: int = 1,
        lease_seconds: int = 120,
        priorities: Sequence[str] | None = None,
        resource_types: Sequence[str] | None = None,
        now: datetime | None = None,
    ) -> list[dict]:
        """Atomically claim a bounded live-task batch for one worker."""
        worker = worker_id.strip()
        if not worker:
            raise ValueError("worker_id must not be empty")
        if limit <= 0 or lease_seconds <= 0:
            raise ValueError("limit and lease_seconds must be positive")
        selected_priorities = tuple(priorities or PRIORITY_RANK.keys())
        for priority in selected_priorities:
            _validate_priority(priority)
        current = _as_utc(now)
        timestamp = _iso(current)
        lease_expires = _iso(current + timedelta(seconds=lease_seconds))
        priority_binds = {
            f"priority_{index}": priority
            for index, priority in enumerate(selected_priorities)
        }
        placeholders = ",".join(f":{key}" for key in priority_binds)
        selected_types = tuple(dict.fromkeys(str(item).strip() for item in (resource_types or ())))
        type_filter = ""
        type_binds: dict[str, object] = {}
        if selected_types:
            type_binds = {
                f"resource_type_{index}": item for index, item in enumerate(selected_types)
            }
            type_placeholders = ",".join(f":{key}" for key in type_binds)
            type_filter = f" AND resource_type IN ({type_placeholders})"
        with self.transaction(write=True):
            self._recover_expired_leases_locked(timestamp)
            lock_clause = " FOR UPDATE SKIP LOCKED" if self._uses_row_locks() else ""
            rows = self._fetchall(
                f"""SELECT * FROM sync_tasks
                    WHERE mode = 'live' AND status IN ('pending', 'retry_wait')
                      AND available_at <= :timestamp AND due_at <= :timestamp
                      AND priority IN ({placeholders}){type_filter}
                    ORDER BY priority_rank DESC, due_at, id
                    LIMIT :limit{lock_clause}""",
                {
                    "timestamp": timestamp, **priority_binds, **type_binds,
                    "limit": int(limit),
                },
            )
            claimed: list[dict] = []
            for row in rows:
                attempt_no = int(row["attempt_count"]) + 1
                cursor = self._execute(
                    """UPDATE sync_tasks
                       SET status = 'running', attempt_count = :attempt_count,
                           lease_owner = :lease_owner, lease_expires_at = :lease_expires_at,
                           started_at = COALESCE(started_at, :started_at), updated_at = :updated_at
                       WHERE id = :id AND status IN ('pending', 'retry_wait')""",
                    {
                        "attempt_count": attempt_no, "lease_owner": worker,
                        "lease_expires_at": lease_expires, "started_at": timestamp,
                        "updated_at": timestamp, "id": row["id"],
                    },
                )
                if cursor.rowcount != 1:
                    continue
                self._execute(
                    """INSERT INTO sync_attempts
                       (task_id, attempt_no, worker_id, status, started_at)
                       VALUES (:task_id, :attempt_no, :worker_id, 'running', :started_at)""",
                    {
                        "task_id": row["id"], "attempt_no": attempt_no,
                        "worker_id": worker, "started_at": timestamp,
                    },
                )
                claimed_row = self._fetchone(
                    "SELECT * FROM sync_tasks WHERE id = :id", {"id": row["id"]}
                )
                if claimed_row is not None:
                    claimed.append(claimed_row)
            return claimed

    @retry_postgres_deadlock
    def heartbeat(
        self,
        task_id: int,
        worker_id: str,
        *,
        lease_seconds: int = 120,
        now: datetime | None = None,
    ) -> str:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        current = _as_utc(now)
        timestamp = _iso(current)
        expires = _iso(current + timedelta(seconds=lease_seconds))
        with self.transaction(write=True):
            cursor = self._execute(
                """UPDATE sync_tasks SET lease_expires_at = :lease_expires_at,
                       updated_at = :updated_at
                   WHERE id = :id AND mode = 'live' AND status = 'running'
                     AND lease_owner = :lease_owner""",
                {
                    "lease_expires_at": expires, "updated_at": timestamp,
                    "id": int(task_id), "lease_owner": worker_id,
                },
            )
        if cursor.rowcount != 1:
            raise SyncQueueError("task is not leased by this worker")
        return expires

    @retry_postgres_deadlock
    def complete_task(
        self,
        task_id: int,
        worker_id: str,
        *,
        result: object | None = None,
        external_request_count: int = 0,
        now: datetime | None = None,
    ) -> None:
        if external_request_count < 0:
            raise ValueError("external_request_count must not be negative")
        current = _as_utc(now)
        timestamp = _iso(current)
        with self.transaction(write=True):
            row = self._fetchone(
                "SELECT * FROM sync_tasks WHERE id = :id", {"id": int(task_id)}
            )
            if row is None or row["status"] != "running" or row["lease_owner"] != worker_id:
                raise SyncQueueError("task is not leased by this worker")
            attempt = self._fetchone(
                """SELECT started_at FROM sync_attempts
                   WHERE task_id = :task_id AND attempt_no = :attempt_no
                     AND status = 'running'""",
                {"task_id": row["id"], "attempt_no": row["attempt_count"]},
            )
            duration_ms = _duration_ms(attempt["started_at"], current) if attempt else None
            result_json = _json(result)
            self._execute(
                """UPDATE sync_tasks
                   SET status = 'succeeded', lease_owner = NULL, lease_expires_at = NULL,
                       result_json = :result_json, last_error = NULL,
                       updated_at = :updated_at, finished_at = :finished_at
                   WHERE id = :id""",
                {
                    "result_json": result_json, "updated_at": timestamp,
                    "finished_at": timestamp, "id": row["id"],
                },
            )
            self._execute(
                """UPDATE sync_attempts
                   SET status = 'succeeded', finished_at = :finished_at,
                       external_request_count = :external_request_count,
                       duration_ms = :duration_ms, result_json = :result_json
                   WHERE task_id = :task_id AND attempt_no = :attempt_no
                     AND status = 'running'""",
                {
                    "finished_at": timestamp,
                    "external_request_count": external_request_count,
                    "duration_ms": duration_ms, "result_json": result_json,
                    "task_id": row["id"], "attempt_no": row["attempt_count"],
                },
            )

    @retry_postgres_deadlock
    def fail_task(
        self,
        task_id: int,
        worker_id: str,
        *,
        error: object,
        error_type: str | None = None,
        retryable: bool = True,
        base_backoff_seconds: int = 60,
        max_backoff_seconds: int = 3600,
        external_request_count: int = 0,
        now: datetime | None = None,
    ) -> str:
        """Finish an attempt and return the task's new status."""
        if base_backoff_seconds <= 0 or max_backoff_seconds <= 0:
            raise ValueError("backoff values must be positive")
        if external_request_count < 0:
            raise ValueError("external_request_count must not be negative")
        current = _as_utc(now)
        timestamp = _iso(current)
        with self.transaction(write=True):
            row = self._fetchone(
                "SELECT * FROM sync_tasks WHERE id = :id", {"id": int(task_id)}
            )
            if row is None or row["status"] != "running" or row["lease_owner"] != worker_id:
                raise SyncQueueError("task is not leased by this worker")
            attempt_count = int(row["attempt_count"])
            attempt = self._fetchone(
                """SELECT started_at FROM sync_attempts
                   WHERE task_id = :task_id AND attempt_no = :attempt_no
                     AND status = 'running'""",
                {"task_id": row["id"], "attempt_no": attempt_count},
            )
            duration_ms = _duration_ms(attempt["started_at"], current) if attempt else None
            can_retry = retryable and attempt_count < int(row["max_attempts"])
            if can_retry:
                new_status = "retry_wait"
                delay = min(
                    max_backoff_seconds,
                    base_backoff_seconds * (2 ** max(0, attempt_count - 1)),
                )
                available_at = _iso(current + timedelta(seconds=delay))
                finished_at = None
            else:
                new_status = "dead" if retryable else "failed"
                available_at = timestamp
                finished_at = timestamp
            message = _limited(error) or "unknown sync error"
            normalized_type = _limited(error_type, 120) or type(error).__name__
            self._execute(
                """UPDATE sync_tasks
                   SET status = :status, available_at = :available_at, lease_owner = NULL,
                       lease_expires_at = NULL, last_error = :last_error,
                       updated_at = :updated_at, finished_at = :finished_at
                   WHERE id = :id""",
                {
                    "status": new_status, "available_at": available_at,
                    "last_error": message, "updated_at": timestamp,
                    "finished_at": finished_at, "id": row["id"],
                },
            )
            self._execute(
                """UPDATE sync_attempts
                   SET status = 'failed', finished_at = :finished_at,
                       error_type = :error_type, error_message = :error_message,
                       external_request_count = :external_request_count,
                       duration_ms = :duration_ms
                   WHERE task_id = :task_id AND attempt_no = :attempt_no
                     AND status = 'running'""",
                {
                    "finished_at": timestamp, "error_type": normalized_type,
                    "error_message": message,
                    "external_request_count": external_request_count,
                    "duration_ms": duration_ms, "task_id": row["id"],
                    "attempt_no": attempt_count,
                },
            )
            return new_status

    def summary(self) -> dict:
        """Return sanitized queue counts for diagnostics."""
        targets = {
            row["status"]: int(row["count"])
            for row in self._fetchall(
                "SELECT status, COUNT(*) AS count FROM sync_targets GROUP BY status"
            )
        }
        tasks = {
            f"{row['mode']}:{row['status']}": int(row["count"])
            for row in self._fetchall(
                "SELECT mode, status, COUNT(*) AS count FROM sync_tasks GROUP BY mode, status"
            )
        }
        priorities = {
            row["priority"]: int(row["count"])
            for row in self._fetchall(
                """SELECT priority, COUNT(*) AS count FROM sync_targets
                   WHERE status = 'active' GROUP BY priority"""
            )
        }
        return {"targets": targets, "tasks": tasks, "active_priorities": priorities}
