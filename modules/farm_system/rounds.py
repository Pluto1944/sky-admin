"""互刷统一场次与参与部落快照。F3 不执行 COC 登记。"""
from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from shared.db.connection import Database, now_iso
from shared.db.core import CoreDatabaseSession, retry_postgres_deadlock
from shared.db.sql import execute_sql, executemany_sql, row_to_dict, transaction_scope

from .management import FarmPermissionError, _assert_manager


BEIJING = ZoneInfo("Asia/Shanghai")
BUSINESS_TIME_KIND = "preparation_start"
ACTIVE_ROUND_STATUSES = ("scheduled", "open", "partially_registered")
FINAL_REGISTRATION_STATUSES = ("internal_matched", "match_failed")
NON_REGISTERABLE_STATUSES = FINAL_REGISTRATION_STATUSES + ("revoked",)


def normalize_scheduled_at(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("统一时间不能为空")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("统一时间必须是带时区的 ISO 8601 时间") from exc
    if parsed.tzinfo is None:
        raise ValueError("统一时间必须包含时区")
    return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")


def public_round(row: Mapping | None) -> dict | None:
    if row is None:
        return None
    scheduled = datetime.fromisoformat(row["scheduled_at"])
    return {
        "id": int(row["id"]),
        "scheduled_at": scheduled.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "scheduled_at_beijing": scheduled.astimezone(BEIJING).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "business_time_kind": row["business_time_kind"],
        "status": row["status"],
        "time_locked_at": row["time_locked_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def public_round_clan(row: Mapping) -> dict:
    return {
        "clan_id": int(row["clan_id"]),
        "account_id": int(row["account_id_snapshot"]),
        "clan_tag": row["clan_tag_snapshot"],
        "clan_name": row["clan_name_snapshot"],
        "score_before": int(row["score_before"]),
        "current_score": int(row["current_score"]),
        "registration_status": row["registration_status"],
        "match_id": int(row["match_id"]) if row["match_id"] is not None else None,
        "opponent_tag": row["opponent_tag"],
        "opponent_name": row["opponent_name"],
        "result": row["result"],
        "score_after": row["score_after"],
        "registered_at": row["registered_at"],
        "last_attempt_at": row["last_attempt_at"],
        "last_error": row["last_error"],
    }


def public_bound_clan(row: Mapping) -> dict:
    """无当前场次时仍展示账号已绑定的启用部落。"""
    score = int(row["score"])
    return {
        "clan_id": int(row["id"]),
        "account_id": int(row["account_id"]),
        "clan_tag": row["clan_tag"],
        "clan_name": row["clan_name"],
        "score_before": score,
        "current_score": score,
        "registration_status": "not_registered",
        "match_id": None,
        "opponent_tag": None,
        "opponent_name": None,
        "result": None,
        "score_after": None,
        "registered_at": None,
        "last_attempt_at": None,
        "last_error": None,
    }


class FarmRoundService:
    def __init__(self, db: Database | CoreDatabaseSession):
        self.db = db
        self.conn = db.conn

    def current_round(self) -> dict | None:
        placeholders = ",".join(f":status_{index}" for index in range(len(ACTIVE_ROUND_STATUSES)))
        parameters = {
            f"status_{index}": status
            for index, status in enumerate(ACTIVE_ROUND_STATUSES)
        }
        active = row_to_dict(execute_sql(
            self.conn,
            f"SELECT * FROM farm_rounds WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT 1",
            parameters,
        ).fetchone())
        if active is not None:
            return active
        return row_to_dict(execute_sql(
            self.conn,
            "SELECT * FROM farm_rounds WHERE status = 'completed' ORDER BY id DESC LIMIT 1"
        ).fetchone())

    def get_round(self, round_id: int) -> dict | None:
        return row_to_dict(execute_sql(
            self.conn,
            "SELECT * FROM farm_rounds WHERE id = :round_id",
            {"round_id": int(round_id)},
        ).fetchone())

    @retry_postgres_deadlock
    def create_round(self, actor: dict, payload: dict) -> dict:
        _assert_manager(actor)
        scheduled_at = normalize_scheduled_at(payload.get("scheduled_at"))
        kind = payload.get("business_time_kind") or BUSINESS_TIME_KIND
        if kind != BUSINESS_TIME_KIND:
            raise ValueError("统一时间固定为开始搜战时间")
        candidates = [row_to_dict(row) or {} for row in execute_sql(
            self.conn,
            """SELECT c.* FROM farm_clans c
               JOIN farm_auth_accounts a ON a.id = c.account_id
               WHERE c.status = 'active' AND a.status = 'active'
               ORDER BY c.id""",
        ).fetchall()]
        if not candidates:
            raise ValueError("没有可加入场次的启用互刷部落")
        now = now_iso()
        with transaction_scope(self.conn):
            inserted = row_to_dict(execute_sql(
                self.conn,
                """INSERT INTO farm_rounds
                   (scheduled_at, business_time_kind, status, created_by, created_at, updated_at)
                   VALUES (:scheduled_at, :business_time_kind, 'scheduled',
                           :created_by, :created_at, :updated_at)
                   RETURNING id""",
                {
                    "scheduled_at": scheduled_at, "business_time_kind": kind,
                    "created_by": int(actor["id"]), "created_at": now, "updated_at": now,
                },
            ).fetchone())
            round_id = int(inserted["id"])
            executemany_sql(
                self.conn,
                """INSERT INTO farm_round_clans
                   (round_id, clan_id, account_id_snapshot, clan_tag_snapshot,
                    clan_name_snapshot, score_before, registration_status,
                    created_at, updated_at)
                   VALUES (:round_id, :clan_id, :account_id_snapshot, :clan_tag_snapshot,
                           :clan_name_snapshot, :score_before, 'not_registered',
                           :created_at, :updated_at)""",
                [
                    (
                        {
                            "round_id": round_id, "clan_id": int(clan["id"]),
                            "account_id_snapshot": int(clan["account_id"]),
                            "clan_tag_snapshot": clan["clan_tag"],
                            "clan_name_snapshot": clan["clan_name"],
                            "score_before": int(clan["score"]),
                            "created_at": now, "updated_at": now,
                        }
                    )
                    for clan in candidates
                ],
            )
            first_check_at = (
                datetime.fromisoformat(scheduled_at) + timedelta(minutes=5)
            ).isoformat(timespec="seconds")
            executemany_sql(
                self.conn,
                """INSERT INTO farm_round_monitors
                   (round_id, clan_id, war_status, next_check_at, created_at, updated_at)
                   VALUES (:round_id, :clan_id, 'unchecked', :next_check_at,
                           :created_at, :updated_at)""",
                [
                    {
                        "round_id": round_id, "clan_id": int(clan["id"]),
                        "next_check_at": first_check_at, "created_at": now,
                        "updated_at": now,
                    }
                    for clan in candidates
                ],
            )
            self._audit(
                actor_id=int(actor["id"]), action="round.created", round_id=round_id,
                before=None,
                after={"scheduled_at": scheduled_at, "business_time_kind": kind,
                       "status": "scheduled", "clan_count": len(candidates)},
                created_at=now,
            )
        return self.get_round(round_id)

    @retry_postgres_deadlock
    def update_round(self, actor: dict, round_id: int, payload: dict) -> dict:
        _assert_manager(actor)
        row = self.get_round(round_id)
        if row is None:
            raise LookupError("互刷场次不存在")
        if row["status"] not in {"scheduled", "open"}:
            raise ValueError("当前场次状态不允许修改")
        scheduled_at = row["scheduled_at"]
        if "scheduled_at" in payload:
            if row["time_locked_at"]:
                raise ValueError("首次最终登记后不能修改统一时间")
            scheduled_at = normalize_scheduled_at(payload["scheduled_at"])
        kind = payload.get("business_time_kind", row["business_time_kind"])
        if kind != BUSINESS_TIME_KIND:
            raise ValueError("统一时间固定为开始搜战时间")
        next_status = payload.get("status", row["status"])
        if next_status not in {"scheduled", "open"}:
            raise ValueError("F3 只允许把场次设为 scheduled 或 open")
        now = now_iso()
        with transaction_scope(self.conn):
            execute_sql(
                self.conn,
                """UPDATE farm_rounds
                   SET scheduled_at = :scheduled_at, business_time_kind = :business_time_kind,
                       status = :status, updated_at = :updated_at
                   WHERE id = :round_id""",
                {
                    "scheduled_at": scheduled_at, "business_time_kind": kind,
                    "status": next_status, "updated_at": now,
                    "round_id": int(round_id),
                },
            )
            if scheduled_at != row["scheduled_at"]:
                first_check_at = (
                    datetime.fromisoformat(scheduled_at) + timedelta(minutes=5)
                ).isoformat(timespec="seconds")
                execute_sql(
                    self.conn,
                    """UPDATE farm_round_monitors
                       SET next_check_at = :next_check_at, updated_at = :updated_at
                       WHERE round_id = :round_id AND war_status = 'unchecked'""",
                    {
                        "next_check_at": first_check_at, "updated_at": now,
                        "round_id": int(round_id),
                    },
                )
            self._audit(
                actor_id=int(actor["id"]), action="round.updated", round_id=int(round_id),
                before={"scheduled_at": row["scheduled_at"],
                        "business_time_kind": row["business_time_kind"], "status": row["status"]},
                after={"scheduled_at": scheduled_at, "business_time_kind": kind,
                       "status": next_status}, created_at=now,
            )
        return self.get_round(round_id)

    def dashboard(self, actor: dict) -> dict:
        round_row = self.current_round()
        if round_row is None:
            clans = [row_to_dict(row) or {} for row in execute_sql(
                self.conn,
                """SELECT * FROM farm_clans
                   WHERE account_id = :account_id AND status = 'active'
                   ORDER BY id""",
                {"account_id": int(actor["id"])},
            ).fetchall()]
            return {
                "round": None,
                "registered_count": 0,
                "total_count": len(clans),
                "clans": [public_bound_clan(row) for row in clans],
            }
        clans = self._round_clans(int(round_row["id"]), account_id=int(actor["id"]))
        registered = sum(
            row["registration_status"] in FINAL_REGISTRATION_STATUSES for row in clans
        )
        return {
            "round": public_round(round_row),
            "registered_count": registered,
            "total_count": len(clans),
            "clans": [public_round_clan(row) for row in clans],
        }

    def results(self, actor: dict, round_id: int) -> dict:
        _assert_manager(actor)
        round_row = self.get_round(round_id)
        if round_row is None:
            raise LookupError("互刷场次不存在")
        clans = self._round_clans(int(round_id))
        registered = sum(
            row["registration_status"] in FINAL_REGISTRATION_STATUSES for row in clans
        )
        return {
            "round": public_round(round_row),
            "registered_count": registered,
            "total_count": len(clans),
            "clans": [public_round_clan(row) for row in clans],
        }

    def _round_clans(self, round_id: int, account_id: int | None = None) -> list[dict]:
        sql = """SELECT rc.*, c.score AS current_score
                 FROM farm_round_clans rc
                 JOIN farm_clans c ON c.id = rc.clan_id
                 WHERE rc.round_id = :round_id"""
        params = {"round_id": int(round_id)}
        if account_id is not None:
            sql += " AND rc.account_id_snapshot = :account_id"
            params["account_id"] = int(account_id)
        sql += " ORDER BY rc.clan_id"
        return [row_to_dict(row) or {} for row in execute_sql(
            self.conn, sql, params,
        ).fetchall()]

    def _audit(
        self,
        *,
        actor_id: int,
        action: str,
        round_id: int,
        before: dict | None,
        after: dict | None,
        created_at: str,
    ) -> None:
        execute_sql(
            self.conn,
            """INSERT INTO farm_audit_logs
               (actor_account_id, action, entity_type, entity_id, before_json, after_json, created_at)
               VALUES (:actor_id, :action, 'farm_round', :round_id,
                       :before_json, :after_json, :created_at)""",
            {
                "actor_id": actor_id, "action": action, "round_id": str(round_id),
                "before_json": (
                    json.dumps(before, ensure_ascii=False, sort_keys=True)
                    if before is not None else None
                ),
                "after_json": (
                    json.dumps(after, ensure_ascii=False, sort_keys=True)
                    if after is not None else None
                ),
                "created_at": created_at,
            },
        )
