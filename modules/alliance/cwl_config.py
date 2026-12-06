"""联盟月度 CWL 队伍配置与苍穹兼容迁移。"""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from functools import wraps
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError as SqlAlchemyIntegrityError

from modules.coc_sync.official.mapper import normalize_tag
from shared.db.core import retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict, transaction_scope

from .access import AllianceContext
from .migration import SKY_ALLIANCE_KEY
from .plans import plan_requires_expiry


PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
VALID_CATEGORIES = {"combat", "shell"}
EDITABLE_STATUSES = {"draft", "active"}


def _write_operation(function):
    @retry_postgres_deadlock
    @wraps(function)
    def wrapped(conn, *args, **kwargs):
        with transaction_scope(conn, write=True):
            return function(conn, *args, **kwargs)

    return wrapped


class CwlConfigError(ValueError):
    """可安全返回给客户端的配置错误。"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def current_period() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")


def next_period(period: str) -> str:
    year, month = (int(value) for value in period.split("-"))
    if month == 12:
        return f"{year + 1:04d}-01"
    return f"{year:04d}-{month + 1:02d}"


def validate_period(period: str) -> str:
    if not PERIOD_RE.fullmatch(period or ""):
        raise CwlConfigError("period 必须为 YYYY-MM")
    return period


def editable_period(period: str) -> bool:
    selected = validate_period(period)
    current = current_period()
    return selected in {current, next_period(current)}


def require_manager(context: AllianceContext) -> None:
    if context.role not in {"admin", "leader"}:
        raise CwlConfigError("联赛配置需要联盟管理权限")
    if plan_requires_expiry(context.plan_code) and context.entitlement_status in {"grace", "expired", "revoked"}:
        raise CwlConfigError("会员权益处于宽限期或已到期，联赛配置暂时只读")


def max_cwl_teams(context: AllianceContext) -> int:
    value = context.entitlements.get("max_cwl_teams")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = {
            "free": 3,
            "standard": 10,
            "premium": 10,
            "paid": 10,
            "internal": 100,
        }.get(context.plan_code, 3)
    return max(1, parsed)


def _audit(
    conn,
    context: AllianceContext,
    action: str,
    entity_type: str,
    entity_id: int,
    details: dict,
    now: str,
) -> None:
    execute_sql(
        conn,
        """INSERT INTO alliance_audit_events
           (alliance_id, actor_user_id, action, entity_type, entity_id,
            details_json, created_at)
           VALUES (:alliance_id, :actor_user_id, :action, :entity_type, :entity_id,
                   :details_json, :created_at)""",
        {
            "alliance_id": context.alliance_id,
            "actor_user_id": context.user_id,
            "action": action,
            "entity_type": entity_type,
            "entity_id": str(entity_id),
            "details_json": json.dumps(details, ensure_ascii=False, sort_keys=True),
            "created_at": now,
        },
    )


def _season_row(conn, alliance_id: int, period: str):
    return row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_seasons "
        "WHERE alliance_id = :alliance_id AND period = :period",
        {"alliance_id": alliance_id, "period": period},
    ).fetchone())


def _refresh_status(conn, season_id: int) -> str:
    season = row_to_dict(execute_sql(
        conn,
        "SELECT id, period, status FROM alliance_cwl_seasons WHERE id = :id",
        {"id": season_id},
    ).fetchone())
    if season is None:
        raise CwlConfigError("联赛月份配置不存在")
    status = season["status"]
    if status == "draft":
        return status

    rows = execute_sql(
        conn,
        """SELECT groups.raw_status
           FROM alliance_cwl_teams AS teams
           JOIN cwl_live_group_cache AS groups
             ON groups.period = :period AND groups.clan_tag = teams.clan_tag
           WHERE teams.season_id = :season_id""",
        {"period": season["period"], "season_id": season_id},
    ).fetchall()
    if not rows:
        target = "active"
    elif all(row_to_dict(row)["raw_status"] == "complete" for row in rows):
        target = "complete"
    else:
        target = "frozen"
    # 官方分组一旦被发现，配置不得因为纠正 Tag 后的新缓存尚未到达而退回可自由编辑状态。
    if status == "complete":
        target = "complete"
    elif status == "frozen" and target == "active":
        target = "frozen"
    if target != status:
        execute_sql(
            conn,
            "UPDATE alliance_cwl_seasons SET status = :status, updated_at = :updated_at "
            "WHERE id = :id",
            {"status": target, "updated_at": utc_now(), "id": season_id},
        )
    return target


@_write_operation
def refresh_season_statuses(conn, period: str) -> dict[str, int]:
    """根据公共分组缓存刷新指定月份的联盟配置状态。"""
    counts = {"active": 0, "frozen": 0, "complete": 0, "draft": 0}
    with transaction_scope(conn):
        rows = execute_sql(
            conn,
            "SELECT id FROM alliance_cwl_seasons WHERE period = :period",
            {"period": validate_period(period)},
        ).fetchall()
        for row in rows:
            status = _refresh_status(conn, int(row_to_dict(row)["id"]))
            counts[status] = counts.get(status, 0) + 1
    return counts


def _teams(conn, season_id: int) -> list[dict]:
    return [
        row_to_dict(row)
        for row in execute_sql(
            conn,
            """SELECT id, team_index, clan_tag, clan_name_snapshot, team_alias,
                      manager_names, category, sort_order, source, created_at, updated_at
               FROM alliance_cwl_teams
               WHERE season_id = :season_id
               ORDER BY sort_order, team_index, id""",
            {"season_id": season_id},
        ).fetchall()
    ]


def _season_payload_body(
    conn,
    context: AllianceContext,
    period: str,
    *,
    include_draft: bool = False,
) -> dict | None:
    selected = validate_period(period)
    row = _season_row(conn, context.alliance_id, selected)
    if row is None:
        return None
    status = _refresh_status(conn, int(row["id"]))
    if status == "draft" and not include_draft and context.role not in {"admin", "leader"}:
        return None
    result = dict(row)
    result["status"] = status
    result["teams"] = _teams(conn, int(row["id"]))
    result["team_count"] = len(result["teams"])
    result["max_teams"] = max_cwl_teams(context)
    result["can_edit"] = (
        context.role in {"admin", "leader"}
        and not (
            plan_requires_expiry(context.plan_code)
            and context.entitlement_status in {"grace", "expired", "revoked"}
        )
        and editable_period(selected)
        and status in EDITABLE_STATUSES
    )
    return result


def season_payload(
    conn,
    context: AllianceContext,
    period: str,
    *,
    include_draft: bool = False,
) -> dict | None:
    with transaction_scope(conn):
        return _season_payload_body(conn, context, period, include_draft=include_draft)


def _list_seasons_body(conn, context: AllianceContext) -> list[dict]:
    periods = [
        row[0]
        for row in execute_sql(
            conn,
            """SELECT period FROM alliance_cwl_seasons
               WHERE alliance_id = :alliance_id ORDER BY period DESC""",
            {"alliance_id": context.alliance_id},
        ).fetchall()
    ]
    return [
        payload
        for period in periods
        if (
            payload := season_payload(
                conn,
                context,
                period,
                include_draft=context.role in {"admin", "leader"},
            )
        ) is not None
    ]


def list_seasons(conn, context: AllianceContext) -> list[dict]:
    with transaction_scope(conn):
        return _list_seasons_body(conn, context)


@_write_operation
def create_season(
    conn,
    context: AllianceContext,
    period: str,
) -> dict:
    require_manager(context)
    selected = validate_period(period)
    if not editable_period(selected):
        raise CwlConfigError("只能配置当前月和下月联赛")
    now = utc_now()
    with transaction_scope(conn):
        cursor = execute_sql(
            conn,
            """INSERT INTO alliance_cwl_seasons
               (alliance_id, period, status, created_by_user_id, created_at, updated_at)
               VALUES (:alliance_id, :period, 'draft', :user_id, :created_at, :updated_at)
               ON CONFLICT(alliance_id, period) DO NOTHING""",
            {
                "alliance_id": context.alliance_id, "period": selected,
                "user_id": context.user_id, "created_at": now, "updated_at": now,
            },
        )
        if cursor.rowcount:
            season = _season_row(conn, context.alliance_id, selected)
            _audit(
                conn, context, "cwl_season_created", "alliance_cwl_season",
                int(season["id"]), {"period": selected}, now,
            )
    return season_payload(conn, context, selected, include_draft=True) or {}


def _editable_season(
    conn,
    context: AllianceContext,
    period: str,
) -> dict:
    require_manager(context)
    selected = validate_period(period)
    if not editable_period(selected):
        raise CwlConfigError("只能修改当前月和下月联赛")
    row = _season_row(conn, context.alliance_id, selected)
    if row is None:
        create_season(conn, context, selected)
        row = _season_row(conn, context.alliance_id, selected)
    status = _refresh_status(conn, int(row["id"]))
    if status not in EDITABLE_STATUSES:
        raise CwlConfigError("官方联赛组已发现，本月配置已冻结")
    return row


@_write_operation
def add_team(
    conn,
    context: AllianceContext,
    period: str,
    *,
    clan_tag: str,
    clan_name: str | None,
    team_alias: str | None,
    category: str,
    manager_names: str | None = None,
) -> dict:
    season = _editable_season(conn, context, period)
    normalized = normalize_tag(clan_tag)
    if not normalized:
        raise CwlConfigError("请输入有效的部落标签")
    if category not in VALID_CATEGORIES:
        raise CwlConfigError("category 仅支持 combat/shell")
    count = execute_sql(
        conn,
        "SELECT COUNT(*) FROM alliance_cwl_teams WHERE season_id = :season_id",
        {"season_id": season["id"]},
    ).fetchone()[0]
    if int(count) >= max_cwl_teams(context):
        raise CwlConfigError(f"当前套餐每月最多配置 {max_cwl_teams(context)} 支联赛队伍")
    next_index = execute_sql(
        conn,
        "SELECT COALESCE(MAX(team_index), -1) + 1 FROM alliance_cwl_teams "
        "WHERE season_id = :season_id",
        {"season_id": season["id"]},
    ).fetchone()[0]
    now = utc_now()
    try:
        cursor = execute_sql(
            conn,
            """INSERT INTO alliance_cwl_teams
               (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
                manager_names, category, sort_order, source, created_at, updated_at)
               VALUES (:season_id, :team_index, :clan_tag, :clan_name_snapshot, :team_alias,
                       :manager_names, :category, :sort_order, 'manual', :created_at, :updated_at)
               RETURNING id""",
            {
                "season_id": season["id"], "team_index": next_index,
                "clan_tag": normalized, "clan_name_snapshot": clan_name or normalized,
                "team_alias": team_alias or clan_name or normalized,
                "manager_names": (manager_names or "").strip() or None,
                "category": category, "sort_order": next_index,
                "created_at": now, "updated_at": now,
            },
        )
        team_id = int(cursor.fetchone()[0])
        execute_sql(
            conn,
            "UPDATE alliance_cwl_seasons SET updated_at = :updated_at WHERE id = :id",
            {"updated_at": now, "id": season["id"]},
        )
        _audit(
            conn, context, "cwl_team_added", "alliance_cwl_team", team_id,
            {"period": period, "clan_tag": normalized, "category": category}, now,
        )
    except (sqlite3.IntegrityError, SqlAlchemyIntegrityError) as exc:
        raise CwlConfigError("该部落已在本月联赛队伍中") from exc
    return row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id",
        {"id": team_id},
    ).fetchone())


@_write_operation
def update_team(
    conn,
    context: AllianceContext,
    period: str,
    team_id: int,
    *,
    clan_tag: str,
    clan_name: str | None,
    team_alias: str | None,
    category: str,
    sort_order: int,
    manager_names: str | None = None,
) -> dict:
    season = _editable_season(conn, context, period)
    normalized = normalize_tag(clan_tag)
    if not normalized:
        raise CwlConfigError("请输入有效的部落标签")
    if category not in VALID_CATEGORIES:
        raise CwlConfigError("category 仅支持 combat/shell")
    if sort_order < 0:
        raise CwlConfigError("sort_order 不能小于 0")
    now = utc_now()
    before = row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id AND season_id = :season_id",
        {"id": team_id, "season_id": season["id"]},
    ).fetchone())
    selected_managers = (
        before["manager_names"]
        if manager_names is None and before is not None
        else (manager_names or "").strip() or None
    )
    try:
        cursor = execute_sql(
            conn,
            """UPDATE alliance_cwl_teams
               SET clan_tag = :clan_tag, clan_name_snapshot = :clan_name_snapshot,
                   team_alias = :team_alias, manager_names = :manager_names,
                   category = :category, sort_order = :sort_order, updated_at = :updated_at
               WHERE id = :id AND season_id = :season_id""",
            {
                "clan_tag": normalized, "clan_name_snapshot": clan_name or normalized,
                "team_alias": team_alias or clan_name or normalized,
                "manager_names": selected_managers, "category": category,
                "sort_order": sort_order, "updated_at": now,
                "id": team_id, "season_id": season["id"],
            },
        )
        if cursor.rowcount != 1:
            raise CwlConfigError("联赛队伍不存在")
        execute_sql(
            conn,
            "UPDATE alliance_cwl_seasons SET updated_at = :updated_at WHERE id = :id",
            {"updated_at": now, "id": season["id"]},
        )
        _audit(
            conn, context, "cwl_team_updated", "alliance_cwl_team", team_id,
            {
                "period": period,
                "before": before,
                "after": {
                    "clan_tag": normalized, "clan_name": clan_name or normalized,
                    "team_alias": team_alias or clan_name or normalized,
                    "manager_names": selected_managers,
                    "category": category, "sort_order": sort_order,
                },
            },
            now,
        )
    except (sqlite3.IntegrityError, SqlAlchemyIntegrityError) as exc:
        raise CwlConfigError("该部落或队伍序号与现有配置冲突") from exc
    return row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id",
        {"id": team_id},
    ).fetchone())


@_write_operation
def delete_team(
    conn,
    context: AllianceContext,
    period: str,
    team_id: int,
) -> None:
    season = _editable_season(conn, context, period)
    team = row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id AND season_id = :season_id",
        {"id": team_id, "season_id": season["id"]},
    ).fetchone())
    cursor = execute_sql(
        conn,
        "DELETE FROM alliance_cwl_teams WHERE id = :id AND season_id = :season_id",
        {"id": team_id, "season_id": season["id"]},
    )
    if cursor.rowcount != 1:
        raise CwlConfigError("联赛队伍不存在")
    now = utc_now()
    execute_sql(
        conn,
        "UPDATE alliance_cwl_seasons SET updated_at = :updated_at WHERE id = :id",
        {"updated_at": now, "id": season["id"]},
    )
    _audit(
        conn, context, "cwl_team_deleted", "alliance_cwl_team", team_id,
        {"period": period, "team": team}, now,
    )


@_write_operation
def copy_previous(
    conn,
    context: AllianceContext,
    period: str,
) -> dict:
    target = _editable_season(conn, context, period)
    existing = execute_sql(
        conn,
        "SELECT COUNT(*) FROM alliance_cwl_teams WHERE season_id = :season_id",
        {"season_id": target["id"]},
    ).fetchone()[0]
    if existing:
        raise CwlConfigError("当前月份已有队伍，不能复制上月")
    year, month = (int(value) for value in period.split("-"))
    previous = f"{year - 1:04d}-12" if month == 1 else f"{year:04d}-{month - 1:02d}"
    source = _season_row(conn, context.alliance_id, previous)
    if source is None:
        raise CwlConfigError("上月没有可复制的联赛配置")
    rows = _teams(conn, int(source["id"]))
    if len(rows) > max_cwl_teams(context):
        raise CwlConfigError("上月队伍数量超过当前套餐额度")
    now = utc_now()
    for row in rows:
        execute_sql(
            conn,
            """INSERT INTO alliance_cwl_teams
               (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
                manager_names, category, sort_order, source, created_at, updated_at)
               VALUES (:season_id, :team_index, :clan_tag, :clan_name_snapshot, :team_alias,
                       :manager_names, :category, :sort_order, 'copied', :created_at, :updated_at)""",
            {
                "season_id": target["id"], "team_index": row["team_index"],
                "clan_tag": row["clan_tag"],
                "clan_name_snapshot": row["clan_name_snapshot"],
                "team_alias": row["team_alias"], "manager_names": row["manager_names"],
                "category": row["category"], "sort_order": row["sort_order"],
                "created_at": now, "updated_at": now,
            },
        )
    _audit(
        conn, context, "cwl_teams_copied", "alliance_cwl_season", int(target["id"]),
        {"period": period, "source_period": previous, "team_count": len(rows)}, now,
    )
    return season_payload(conn, context, period, include_draft=True) or {}


@_write_operation
def confirm_season(
    conn,
    context: AllianceContext,
    period: str,
) -> dict:
    season = _editable_season(conn, context, period)
    count = execute_sql(
        conn,
        "SELECT COUNT(*) FROM alliance_cwl_teams WHERE season_id = :season_id",
        {"season_id": season["id"]},
    ).fetchone()[0]
    if not count:
        raise CwlConfigError("至少添加一支联赛队伍后才能确认")
    now = utc_now()
    execute_sql(
        conn,
        """UPDATE alliance_cwl_seasons
           SET status = 'active', confirmed_by_user_id = :user_id,
               confirmed_at = :confirmed_at, updated_at = :updated_at
           WHERE id = :id""",
        {
            "user_id": context.user_id, "confirmed_at": now,
            "updated_at": now, "id": season["id"],
        },
    )
    _audit(
        conn, context, "confirm_cwl_season", "alliance_cwl_season", int(season["id"]),
        {"period": period, "team_count": int(count)}, now,
    )
    return season_payload(conn, context, period, include_draft=True) or {}


def correct_frozen_tag(
    conn,
    context: AllianceContext,
    period: str,
    team_id: int,
    *,
    clan_tag: str,
    reason: str,
) -> dict:
    """兼容旧客户端的冻结月份 Tag 纠正入口。"""
    return amend_frozen_team(
        conn,
        context,
        period,
        team_id,
        clan_tag=clan_tag,
        reason=reason,
    )


@_write_operation
def amend_frozen_team(
    conn,
    context: AllianceContext,
    period: str,
    team_id: int,
    *,
    clan_tag: str,
    clan_name: str | None = None,
    team_alias: str | None = None,
    category: str | None = None,
    manager_names: str | None = None,
    reason: str = "管理页面编辑",
) -> dict:
    """审计化编辑已经冻结或结束的月度联赛队伍配置。"""
    require_manager(context)
    season = _season_row(conn, context.alliance_id, validate_period(period))
    if season is None or _refresh_status(conn, int(season["id"])) not in {"frozen", "complete"}:
        raise CwlConfigError("仅冻结或结束的月份使用留痕编辑")
    row = row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id AND season_id = :season_id",
        {"id": team_id, "season_id": season["id"]},
    ).fetchone())
    if row is None:
        raise CwlConfigError("联赛队伍不存在")
    normalized = normalize_tag(clan_tag)
    if not normalized:
        raise CwlConfigError("请输入有效的部落标签")
    selected_category = category or row["category"]
    if selected_category not in VALID_CATEGORIES:
        raise CwlConfigError("category 仅支持 combat/shell")
    selected_name = (
        row["clan_name_snapshot"]
        if clan_name is None
        else clan_name.strip() or normalized
    )
    selected_alias = (
        row["team_alias"]
        if team_alias is None
        else team_alias.strip() or selected_name or normalized
    )
    selected_managers = (
        row["manager_names"]
        if manager_names is None
        else manager_names.strip() or None
    )
    now = utc_now()
    try:
        execute_sql(
            conn,
            """UPDATE alliance_cwl_teams
               SET clan_tag = :clan_tag, clan_name_snapshot = :clan_name_snapshot,
                   team_alias = :team_alias, manager_names = :manager_names,
                   category = :category, source = 'corrected', updated_at = :updated_at
               WHERE id = :id""",
            {
                "clan_tag": normalized, "clan_name_snapshot": selected_name,
                "team_alias": selected_alias, "manager_names": selected_managers,
                "category": selected_category, "updated_at": now, "id": team_id,
            },
        )
        _audit(
            conn,
            context,
            "amend_frozen_cwl_team",
            "alliance_cwl_team",
            team_id,
            {
                "period": period,
                "before": row,
                "after": {
                    "clan_tag": normalized,
                    "clan_name": selected_name,
                    "team_alias": selected_alias,
                    "manager_names": selected_managers,
                    "category": selected_category,
                },
                "reason": reason.strip() or "管理页面编辑",
            },
            now,
        )
    except (sqlite3.IntegrityError, SqlAlchemyIntegrityError) as exc:
        raise CwlConfigError("修改后的部落已在本月配置中") from exc
    return row_to_dict(execute_sql(
        conn,
        "SELECT * FROM alliance_cwl_teams WHERE id = :id",
        {"id": team_id},
    ).fetchone())


@_write_operation
def sync_sky_league_teams(
    conn,
    period: str | None = None,
    *,
    source: str = "migrated",
) -> dict:
    """把苍穹 ``league_teams`` 幂等映射到联盟月度配置。

    已冻结/完成月份绝不被普通编排静默覆盖。
    """
    alliance = row_to_dict(execute_sql(
        conn,
        "SELECT id FROM alliances WHERE alliance_key = :alliance_key",
        {"alliance_key": SKY_ALLIANCE_KEY},
    ).fetchone())
    if alliance is None:
        return {"periods": 0, "teams": 0, "skipped_frozen": 0}
    if period is not None:
        periods_result = execute_sql(
            conn,
            "SELECT DISTINCT period FROM league_teams WHERE period = :period ORDER BY period",
            {"period": validate_period(period)},
        ).fetchall()
    else:
        periods_result = execute_sql(
            conn,
            "SELECT DISTINCT period FROM league_teams ORDER BY period",
        ).fetchall()
    periods = [row_to_dict(row)["period"] for row in periods_result]
    now = utc_now()
    team_count = 0
    skipped = 0
    for selected in periods:
        season = _season_row(conn, int(alliance["id"]), selected)
        if season is None:
            inserted = execute_sql(
                conn,
                """INSERT INTO alliance_cwl_seasons
                   (alliance_id, period, status, created_at, updated_at, confirmed_at)
                   VALUES (:alliance_id, :period, 'active', :created_at, :updated_at, :confirmed_at)
                   ON CONFLICT(alliance_id, period) DO NOTHING
                   RETURNING id""",
                {
                    "alliance_id": alliance["id"], "period": selected,
                    "created_at": now, "updated_at": now, "confirmed_at": now,
                },
            ).fetchone()
            season = _season_row(conn, int(alliance["id"]), selected)
            if season is None:
                raise RuntimeError(f"无法建立联赛月份配置：{selected}")
            season_id = int(season["id"])
            # A concurrent synchronizer may have won the unique-key race. In that case,
            # apply the usual frozen-state guard before replacing its snapshot.
            if inserted is None:
                status = _refresh_status(conn, season_id)
                if status in {"frozen", "complete"}:
                    skipped += 1
                    continue
                execute_sql(
                    conn,
                    """UPDATE alliance_cwl_seasons
                       SET status = 'active', confirmed_at = COALESCE(confirmed_at, :confirmed_at),
                           updated_at = :updated_at WHERE id = :id""",
                    {"confirmed_at": now, "updated_at": now, "id": season_id},
                )
                execute_sql(
                    conn,
                    "DELETE FROM alliance_cwl_teams WHERE season_id = :season_id",
                    {"season_id": season_id},
                )
        else:
            season_id = int(season["id"])
            status = _refresh_status(conn, season_id)
            if status in {"frozen", "complete"}:
                skipped += 1
                continue
            execute_sql(
                conn,
                """UPDATE alliance_cwl_seasons
                   SET status = 'active', confirmed_at = COALESCE(confirmed_at, :confirmed_at),
                       updated_at = :updated_at WHERE id = :id""",
                {"confirmed_at": now, "updated_at": now, "id": season_id},
            )
            execute_sql(
                conn,
                "DELETE FROM alliance_cwl_teams WHERE season_id = :season_id",
                {"season_id": season_id},
            )
        rows = execute_sql(
            conn,
            """SELECT team_index, team_alias, team_name, clan_tag, category
               FROM league_teams WHERE period = :period ORDER BY team_index""",
            {"period": selected},
        ).fetchall()
        for raw_row in rows:
            row = row_to_dict(raw_row)
            tag = normalize_tag(row["clan_tag"])
            if not tag:
                continue
            category = row["category"] if row["category"] in VALID_CATEGORIES else "shell"
            execute_sql(
                conn,
                """INSERT INTO alliance_cwl_teams
                   (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
                    category, sort_order, source, created_at, updated_at)
                   VALUES (:season_id, :team_index, :clan_tag, :clan_name_snapshot, :team_alias,
                           :category, :sort_order, :source, :created_at, :updated_at)""",
                {
                    "season_id": season_id, "team_index": row["team_index"],
                    "clan_tag": tag, "clan_name_snapshot": row["team_name"] or tag,
                    "team_alias": row["team_alias"] or row["team_name"] or tag,
                    "category": category, "sort_order": row["team_index"],
                    "source": source, "created_at": now, "updated_at": now,
                },
            )
            team_count += 1
        _refresh_status(conn, season_id)
    return {"periods": len(periods) - skipped, "teams": team_count, "skipped_frozen": skipped}
