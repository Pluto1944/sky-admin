"""互刷超级管理员纠错操作：反向流水撤销与整场取消。"""
from __future__ import annotations

import json

from shared.db.connection import Database, now_iso
from shared.db.core import CoreDatabaseSession, retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict, transaction_scope

from .registration import _SETTLEMENT_LOCK


class CreatorPermissionError(PermissionError):
    pass


def _assert_creator(actor: dict) -> None:
    if actor.get("role") != "creator":
        raise CreatorPermissionError("仅互刷系统超级管理员可以执行该操作")


def _reason(value: str) -> str:
    reason = str(value or "").strip()
    if len(reason) < 3 or len(reason) > 500:
        raise ValueError("撤销原因必须为 3-500 个字符")
    return reason


class FarmCreatorOperations:
    def __init__(self, db: Database | CoreDatabaseSession, *, before_match_revoke=None):
        self.conn = db.conn
        self.before_match_revoke = before_match_revoke

    @retry_postgres_deadlock
    def revoke_match(self, actor: dict, match_id: int, reason: str) -> dict:
        _assert_creator(actor)
        clean_reason = _reason(reason)
        with _SETTLEMENT_LOCK:
            with transaction_scope(self.conn):
                match = self._match(match_id, for_update=True)
                if match["status"] == "revoked":
                    return self._public_match(match, reused=True)
                now = now_iso()
                self._revoke_match_sql(match, actor, clean_reason, now)
                self._audit(
                    actor, "match.revoked", "farm_match", str(match_id),
                    {"status": "settled"},
                    {"status": "revoked", "reason": clean_reason}, now,
                )
        return self._public_match(self._match(match_id), reused=False)

    @retry_postgres_deadlock
    def cancel_round(self, actor: dict, round_id: int, reason: str) -> dict:
        _assert_creator(actor)
        clean_reason = _reason(reason)
        with _SETTLEMENT_LOCK:
            with transaction_scope(self.conn):
                round_row = self._round(round_id, for_update=True)
                if round_row is None:
                    raise LookupError("互刷场次不存在")
                if round_row["status"] == "cancelled":
                    return {"round_id": int(round_id), "status": "cancelled", "reused": True}
                now = now_iso()
                matches = [row_to_dict(row) or {} for row in execute_sql(
                    self.conn,
                    """SELECT * FROM farm_matches
                       WHERE round_id = :round_id AND status = 'settled' ORDER BY id"""
                    + self._for_update_clause(),
                    {"round_id": int(round_id)},
                ).fetchall()]
                for index, match in enumerate(matches):
                    if self.before_match_revoke:
                        self.before_match_revoke(index, match)
                    self._revoke_match_sql(match, actor, clean_reason, now)
                execute_sql(
                    self.conn,
                    """UPDATE farm_rounds
                       SET status = 'cancelled', cancelled_at = :cancelled_at,
                           cancelled_by = :cancelled_by, cancel_reason = :cancel_reason,
                           updated_at = :updated_at WHERE id = :round_id""",
                    {
                        "cancelled_at": now, "cancelled_by": int(actor["id"]),
                        "cancel_reason": clean_reason, "updated_at": now,
                        "round_id": int(round_id),
                    },
                )
                self._audit(
                    actor, "round.cancelled", "farm_round", str(round_id),
                    {"status": round_row["status"]},
                    {"status": "cancelled", "reason": clean_reason,
                     "revoked_match_count": len(matches)}, now,
                )
        return {"round_id": int(round_id), "status": "cancelled", "reused": False}

    @retry_postgres_deadlock
    def reopen_match(self, actor: dict, match_id: int) -> dict:
        """Explicitly make both sides of a revoked match registerable again."""
        _assert_creator(actor)
        with _SETTLEMENT_LOCK:
            with transaction_scope(self.conn):
                candidate = self._match(match_id)
                round_row = self._round(int(candidate["round_id"]), for_update=True)
                match = self._match(match_id, for_update=True)
                if match["status"] != "revoked":
                    raise ValueError("只有已撤销的匹配可以重新开放")
                if round_row is None:
                    raise LookupError("互刷场次不存在")
                if round_row["status"] == "cancelled":
                    raise ValueError("已撤销整场不能重新开放单个匹配")
                affected = [row_to_dict(row) or {} for row in execute_sql(
                    self.conn,
                    """SELECT clan_id FROM farm_round_clans
                       WHERE round_id = :round_id AND match_id = :match_id
                         AND registration_status = 'revoked'
                       ORDER BY clan_id""",
                    {"round_id": int(match["round_id"]), "match_id": int(match_id)},
                ).fetchall()]
                if not affected:
                    reopened = execute_sql(
                        self.conn,
                        """SELECT 1 FROM farm_audit_logs
                           WHERE action='match.reopened' AND entity_type='farm_match'
                             AND entity_id=:entity_id LIMIT 1""",
                        {"entity_id": str(match_id)},
                    ).fetchone()
                    if reopened:
                        return {
                            "match_id": int(match_id),
                            "round_id": int(match["round_id"]),
                            "status": "reopened",
                            "round_status": round_row["status"],
                            "clan_ids": [],
                            "reused": True,
                        }
                    raise ValueError("已撤销匹配没有可重新开放的部落")
                now = now_iso()
                clan_ids = [int(row["clan_id"]) for row in affected]
                execute_sql(
                    self.conn,
                    """UPDATE farm_round_clans
                       SET registration_status='not_registered', match_id=NULL,
                           opponent_tag=NULL, opponent_name=NULL, result=NULL,
                           score_after=NULL, registered_at=NULL, registered_by=NULL,
                           last_error='已由超级管理员重新开放', updated_at=:updated_at
                       WHERE round_id=:round_id AND match_id=:match_id
                         AND registration_status='revoked'""",
                    {
                        "updated_at": now, "round_id": int(match["round_id"]),
                        "match_id": int(match_id),
                    },
                )
                counts = execute_sql(
                    self.conn,
                    """SELECT COUNT(*), SUM(CASE WHEN registration_status IN
                           ('internal_matched', 'match_failed') THEN 1 ELSE 0 END)
                       FROM farm_round_clans WHERE round_id=:round_id""",
                    {"round_id": int(match["round_id"])},
                ).fetchone()
                total, settled = counts[0], counts[1]
                next_status = (
                    "completed" if total and int(settled or 0) == int(total)
                    else "partially_registered" if int(settled or 0) > 0
                    else "open"
                )
                execute_sql(
                    self.conn,
                    "UPDATE farm_rounds SET status=:status, updated_at=:updated_at WHERE id=:round_id",
                    {
                        "status": next_status, "updated_at": now,
                        "round_id": int(match["round_id"]),
                    },
                )
                self._audit(
                    actor, "match.reopened", "farm_match", str(match_id),
                    {"status": "revoked"},
                    {"status": "reopened", "clan_ids": clan_ids,
                     "round_status": next_status}, now,
                )
        return {
            "match_id": int(match_id),
            "round_id": int(match["round_id"]),
            "status": "reopened",
            "round_status": next_status,
            "clan_ids": clan_ids,
            "reused": False,
        }

    def _revoke_match_sql(self, match, actor, reason: str, now: str) -> None:
        base_entries = [row_to_dict(row) or {} for row in execute_sql(
            self.conn,
            """SELECT * FROM farm_score_ledger
               WHERE match_id = :match_id AND entry_type IN ('win', 'loss')
               ORDER BY clan_id, id"""
            + self._for_update_clause(),
            {"match_id": int(match["id"])},
        ).fetchall()]
        for entry in base_entries:
            existing = execute_sql(
                self.conn,
                """SELECT id FROM farm_score_ledger
                   WHERE entry_type = 'reversal' AND reverses_entry_id = :entry_id""",
                {"entry_id": int(entry["id"])},
            ).fetchone()
            if existing is not None:
                continue
            clan = row_to_dict(execute_sql(
                self.conn,
                "SELECT score FROM farm_clans WHERE id = :clan_id" + self._for_update_clause(),
                {"clan_id": int(entry["clan_id"])},
            ).fetchone())
            if clan is None:
                raise LookupError("积分部落不存在")
            before = int(clan["score"])
            delta = -int(entry["delta"])
            after = before + delta
            execute_sql(
                self.conn,
                """INSERT INTO farm_score_ledger
                   (clan_id, round_id, match_id, entry_type, delta,
                    balance_before, balance_after, reason, created_by, created_at,
                    reverses_entry_id)
                   VALUES (:clan_id, :round_id, :match_id, 'reversal', :delta,
                           :balance_before, :balance_after, :reason, :created_by,
                           :created_at, :reverses_entry_id)""",
                {
                    "clan_id": int(entry["clan_id"]), "round_id": int(entry["round_id"]),
                    "match_id": int(entry["match_id"]), "delta": delta,
                    "balance_before": before, "balance_after": after, "reason": reason,
                    "created_by": int(actor["id"]), "created_at": now,
                    "reverses_entry_id": int(entry["id"]),
                },
            )
            execute_sql(
                self.conn,
                "UPDATE farm_clans SET score = :score, updated_at = :updated_at WHERE id = :clan_id",
                {"score": after, "updated_at": now, "clan_id": int(entry["clan_id"])},
            )
        execute_sql(
            self.conn,
            """UPDATE farm_round_clans
               SET registration_status = 'revoked', score_after = score_before,
                   last_error = :last_error, updated_at = :updated_at
               WHERE round_id = :round_id AND match_id = :match_id""",
            {
                "last_error": f"已撤销：{reason}", "updated_at": now,
                "round_id": int(match["round_id"]), "match_id": int(match["id"]),
            },
        )
        execute_sql(
            self.conn,
            """UPDATE farm_matches
               SET status = 'revoked', revoked_at = :revoked_at,
                   revoked_by = :revoked_by, revoke_reason = :revoke_reason
               WHERE id = :match_id""",
            {
                "revoked_at": now, "revoked_by": int(actor["id"]),
                "revoke_reason": reason, "match_id": int(match["id"]),
            },
        )

    def _match(self, match_id: int, *, for_update: bool = False) -> dict:
        row = row_to_dict(execute_sql(
            self.conn,
            "SELECT * FROM farm_matches WHERE id = :match_id"
            + (self._for_update_clause() if for_update else ""),
            {"match_id": int(match_id)},
        ).fetchone())
        if row is None:
            raise LookupError("互刷匹配不存在")
        return row

    def _round(self, round_id: int, *, for_update: bool = False) -> dict | None:
        return row_to_dict(execute_sql(
            self.conn,
            "SELECT * FROM farm_rounds WHERE id = :round_id"
            + (self._for_update_clause() if for_update else ""),
            {"round_id": int(round_id)},
        ).fetchone())

    def _for_update_clause(self) -> str:
        if getattr(getattr(self.conn, "dialect", None), "name", None) == "postgresql":
            return " FOR UPDATE"
        return ""

    @staticmethod
    def _public_match(row, *, reused: bool) -> dict:
        return {
            "match_id": int(row["id"]),
            "round_id": int(row["round_id"]),
            "match_type": row["match_type"],
            "status": row["status"],
            "revoke_reason": row["revoke_reason"],
            "reused": reused,
        }

    def _audit(self, actor, action, entity_type, entity_id, before, after, now) -> None:
        execute_sql(
            self.conn,
            """INSERT INTO farm_audit_logs
               (actor_account_id, action, entity_type, entity_id,
                before_json, after_json, created_at)
               VALUES (:actor_id, :action, :entity_type, :entity_id,
                       :before_json, :after_json, :created_at)""",
            {
                "actor_id": int(actor["id"]), "action": action,
                "entity_type": entity_type, "entity_id": entity_id,
                "before_json": json.dumps(before, ensure_ascii=False, sort_keys=True),
                "after_json": json.dumps(after, ensure_ascii=False, sort_keys=True),
                "created_at": now,
            },
        )
