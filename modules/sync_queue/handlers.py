"""Live queue handlers that reuse the established business write paths."""
from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone

import config
from modules.coc_sync.official.mapper import normalize_tag
from shared.db.connection import Database
from shared.db.core import validate_legacy_sqlite_target
from shared.db.sql import execute_sql, row_to_dict


class SyncTaskExecutionError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = True):
        super().__init__(message)
        self.retryable = retryable


@contextmanager
def _handler_database(db=None):
    """Use a Worker-injected session, retaining a guarded SQLite fallback for callers."""
    if db is not None:
        yield db
        return
    validate_legacy_sqlite_target(config.DB_PATH, component="Sync Worker handler")
    legacy = Database(config.DB_PATH)
    try:
        yield legacy
    finally:
        legacy.close()


def _clan_context(resource_key: str, db) -> dict:
    tag = normalize_tag(resource_key)
    if not tag:
        raise SyncTaskExecutionError("同步任务缺少有效部落 Tag", retryable=False)
    with db.transaction(write=False):
        row = execute_sql(
            db.conn,
            """SELECT clan_tag, clan_name, category
               FROM alliance_clans
               WHERE clan_tag = :tag AND status = 'active'
               ORDER BY CASE category
                          WHEN 'combat' THEN 0 WHEN 'normal' THEN 1
                          WHEN 'farm' THEN 2 WHEN 'flat' THEN 3 ELSE 4 END,
                        sort_order, id
               LIMIT 1""",
            {"tag": tag},
        ).fetchone()
    row = row_to_dict(row)
    if row:
        return {"tag": tag, "name": row["clan_name"], "category": row["category"]}
    configured = next(
        (item for item in config.CLANS if normalize_tag(item.get("tag")) == tag),
        None,
    )
    if configured:
        return {
            "tag": tag,
            "name": configured.get("name"),
            "category": configured.get("category", "normal"),
        }
    with db.transaction(write=False):
        pending = row_to_dict(execute_sql(
            db.conn,
            """SELECT metadata_json FROM sync_interests
               WHERE source_type='farm_clan_request'
                 AND resource_type='clan_profile' AND resource_key=:tag
                 AND status='active'
                 AND (expires_at IS NULL OR expires_at > :now)
               ORDER BY id DESC LIMIT 1""",
            {
                "tag": tag,
                "now": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
        ).fetchone())
    if pending:
        metadata = json.loads(pending["metadata_json"] or "{}")
        return {"tag": tag, "name": tag, "category": metadata.get("category", "farm")}
    raise SyncTaskExecutionError("同步目标已不在有效联盟订阅中", retryable=False)


def _cwl_team(resource_key: str, db) -> tuple[str, dict]:
    period, separator, raw_tag = resource_key.partition(":")
    tag = normalize_tag(raw_tag)
    if not separator or not tag:
        raise SyncTaskExecutionError("CWL 任务资源键无效", retryable=False)
    from scripts.scheduler import _cwl_live_teams_for_period

    with db.transaction(write=False):
        team = next(
            (
                item for item in _cwl_live_teams_for_period(db, period)
                if normalize_tag(item.get("clan_tag")) == tag
            ),
            None,
        )
    if team is None:
        raise SyncTaskExecutionError("CWL 月度队伍配置已失效", retryable=False)
    return period, team


def _raise_on_failure(result: dict) -> dict:
    if result.get("status") == "failed":
        reason = result.get("reason") or "同步处理失败"
        non_retryable = any(code in str(reason) for code in (" 400", " 401", " 403"))
        raise SyncTaskExecutionError(str(reason), retryable=not non_retryable)
    return result


def _refresh_subscription_names(clan_tag: str, db) -> None:
    """Replace the temporary Tag display name after profile initialization."""
    tag = normalize_tag(clan_tag)
    if not tag:
        return
    with db.transaction(write=False):
        profile = row_to_dict(execute_sql(
            db.conn,
            """SELECT clan_name, updated_at FROM clan_profile_cache
               WHERE clan_tag=:tag AND data_json IS NOT NULL""",
            {"tag": tag},
        ).fetchone())
    if profile and profile["clan_name"]:
        with db.transaction():
            execute_sql(
                db.conn,
                """UPDATE alliance_clans SET clan_name=:clan_name, updated_at=:updated_at
                   WHERE clan_tag=:tag AND status='active'
                     AND (clan_name IS NULL OR clan_name='' OR clan_name=clan_tag)""",
                {
                    "clan_name": profile["clan_name"],
                    "updated_at": profile["updated_at"], "tag": tag,
                },
            )


def execute_resource_task(resource_type: str, resource_key: str, *, db=None) -> dict:
    """Execute exactly one globally deduplicated resource target."""
    from scripts.scheduler import _run_coc_sync, _run_current_wars, _run_cwl_live

    with _handler_database(db) as active_db:
        if resource_type == "clan_profile":
            clan = _clan_context(resource_key, active_db)
            result = _raise_on_failure(_run_coc_sync(
                db=active_db, clans=[clan], sync_members=False, sync_profiles=True,
            ))
            _refresh_subscription_names(resource_key, active_db)
            return result
        if resource_type == "clan_members":
            clan = _clan_context(resource_key, active_db)
            return _raise_on_failure(_run_coc_sync(
                db=active_db, clans=[clan], sync_members=True, sync_profiles=False,
            ))
        if resource_type == "current_war":
            return _raise_on_failure(_run_current_wars(
                force=True, clans=[_clan_context(resource_key, active_db)], db=active_db,
            ))
        if resource_type == "cwl_live":
            period, team = _cwl_team(resource_key, active_db)
            return _raise_on_failure(_run_cwl_live(
                # The queue wakes high-quality CWL targets every two minutes, but
                # the established per-group/per-war policy still decides whether
                # an external request is due.  Forcing here would refetch every
                # preparation war and defeat M4's pressure reduction.
                force=False, teams=[team], period_override=period, db=active_db,
            ))
        raise SyncTaskExecutionError(
            f"unsupported resource type: {resource_type}", retryable=False,
        )
