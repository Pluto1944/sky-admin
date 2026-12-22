"""带联盟上下文的 M2 API。

这些接口只读现有本地缓存，不触发外部 COC 请求。旧 ``/api/clan/*`` 与
``/api/members`` 在迁移期继续可用；新接口的联盟范围和管理字段全部由后端组装。
"""
from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import replace
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, Field

from modules.alliance.access import (
    AllianceContext,
    list_alliance_contexts,
    resolve_alliance_context,
    resolve_alliance_public_context,
)
from modules.alliance.cwl_config import (
    CwlConfigError,
    add_team,
    amend_frozen_team,
    confirm_season,
    copy_previous,
    correct_frozen_tag,
    create_season,
    delete_team,
    list_seasons,
    season_payload,
    update_team,
)
from modules.alliance.free_alliance import (
    FREE_CATEGORIES,
    FREE_CATEGORY_LABELS,
    FreeAllianceError,
    create_free_alliance,
    enqueue_initialization,
    free_alliance_capability,
    page_refresh_status,
    reconcile_sync_targets,
    rename_free_alliance,
    request_page_refresh,
    request_manual_refresh,
    subscribe_free_clan,
    subscription_status,
)
from modules.alliance.operations import platform_admin_capability, require_platform_admin
from modules.alliance.plans import plan_uses_on_demand_refresh
from modules.alliance.operations import (
    AllianceOperationError,
    archive_alliance,
    rename_alliance,
    share_alliance_id,
)
from modules.coc_sync.current_war import current_war_summary
from modules.coc_sync.official.mapper import normalize_tag, tag_comparison_key
from modules.player.member_stats import member_summary_map
from modules.farm_system.external_results import list_external_results_for_clans
from shared.db.core import CoreDatabaseSession, retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict, transaction_scope
from config import CLAN_CATEGORY_LABELS

from . import routes as legacy_routes
from .auth import optional_user, require_user
from .deps import get_core_db


router = APIRouter(prefix="/api")


class CwlTeamInput(BaseModel):
    clan_tag: str
    clan_name: str | None = None
    team_alias: str | None = None
    manager_names: str | None = None
    category: str = "shell"
    sort_order: int = 0


class CwlTagCorrectionInput(BaseModel):
    clan_tag: str
    reason: str


class CwlFrozenTeamAmendInput(BaseModel):
    clan_tag: str
    clan_name: str | None = None
    team_alias: str | None = None
    manager_names: str | None = None
    category: str | None = None
    reason: str = "管理页面编辑"


class FreeAllianceCreateInput(BaseModel):
    name: str | None = None


class FreeAllianceRenameInput(BaseModel):
    name: str


class FreeClanSubscriptionInput(BaseModel):
    clan_tag: str
    category: str
    clan_name: str | None = None


class FreeRefreshInput(BaseModel):
    resource_types: list[str] = Field(default_factory=lambda: ["current_war"])


class PageRefreshInput(BaseModel):
    clan_tag: str
    resource_types: list[str]
    period: str | None = None
    trigger: str = "manual"


class AllianceVisibilityInput(BaseModel):
    hidden: bool


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dict_rows(result) -> list[dict]:
    """Normalize sqlite3.Row and SQLAlchemy Row results for route code."""
    return [row_to_dict(row) or {} for row in result.fetchall()]


def _dict_row(result) -> dict | None:
    """Normalize one sqlite3.Row or SQLAlchemy Row result."""
    return row_to_dict(result.fetchone())


def _named_in_clause(prefix: str, values: list[str]) -> tuple[str, dict[str, str]]:
    binds = {f"{prefix}_{index}": value for index, value in enumerate(values)}
    return ",".join(f":{key}" for key in binds), binds


def _clan_tag_match_sql(column: str) -> str:
    """SQL-side lookup key for COC clan tags, including historical O/0 aliases."""
    return f"REPLACE(UPPER({column}), 'O', '0')"


def _context(user: dict, alliance_id: int, db: CoreDatabaseSession) -> AllianceContext:
    context = resolve_alliance_context(db.conn, user["openid"], alliance_id)
    if context is None:
        # 统一返回 404，避免枚举其他联盟是否存在。
        raise HTTPException(status_code=404, detail="联盟不存在或当前用户无权访问")
    return context


def alliance_view_context(
    alliance_id: int,
    user: dict | None = Depends(optional_user),
    share_token: str | None = Header(default=None, alias="X-Alliance-Share"),
    db: CoreDatabaseSession = Depends(get_core_db),
) -> AllianceContext:
    """通用只读上下文：成员关系、超级管理、历史访问或有效分享任一成立即可读。"""
    if user is not None:
        context = resolve_alliance_context(db.conn, user["openid"], alliance_id)
        if context is not None:
            return context
        if platform_admin_capability(db.conn, user["openid"])["allowed"]:
            context = resolve_alliance_public_context(
                db.conn, alliance_id, management=True, openid=user["openid"],
            )
            if context is not None:
                return context
        visit = execute_sql(
            db.conn,
            """SELECT 1 FROM alliance_visits AS visits
               JOIN wechat_users AS users ON users.id=visits.user_id
               WHERE users.openid=:openid AND visits.alliance_id=:alliance_id""",
            {"openid": user["openid"], "alliance_id": int(alliance_id)},
        ).fetchone()
        if visit is not None:
            context = resolve_alliance_public_context(
                db.conn, alliance_id, openid=user["openid"],
            )
            if context is not None:
                return context
    if share_token:
        try:
            shared_alliance_id = share_alliance_id(db.conn, share_token)
        except AllianceOperationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        if int(shared_alliance_id) == int(alliance_id):
            context = resolve_alliance_public_context(db.conn, alliance_id)
            if context is not None:
                return context
    raise HTTPException(status_code=404, detail="联盟不存在或当前用户无权访问")


def _free_error(exc: FreeAllianceError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=str(exc))


def _subscribed_clan(context: AllianceContext, clan_tag: str):
    clan = context.clan(clan_tag)
    if clan is None:
        raise HTTPException(status_code=404, detail="部落不在当前联盟订阅范围内")
    return clan


def _management_required(context: AllianceContext, clan_tag: str) -> None:
    clan = _subscribed_clan(context, clan_tag)
    if not clan.management_allowed:
        raise HTTPException(status_code=403, detail="该部落未认证或当前用户没有管理权限")


def _safe_raw(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _page_refresh(
    db: CoreDatabaseSession,
    context: AllianceContext,
    clan_tag: str,
    resource_types: list[str],
    *,
    period: str | None = None,
) -> dict:
    return page_refresh_status(
        db.conn,
        context.alliance_id,
        clan_tag,
        resource_types=resource_types,
        period=period,
    )


def _number(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _alliance_clan_overviews(db: CoreDatabaseSession, context: AllianceContext) -> list[dict]:
    tags = list(context.clan_tags)
    tag_keys = sorted({key for tag in tags if (key := tag_comparison_key(tag))})
    grouped: dict[str, list] = defaultdict(list)
    if tag_keys:
        placeholders, binds = _named_in_clause("clan_tag", tag_keys)
        rows = _dict_rows(execute_sql(
            db.conn,
            f"""SELECT account_name, town_hall_level, trophies, clan_tag,
                       clan_role, coc_raw, last_synced_at
                FROM accounts
                WHERE membership_status = 'member'
                  AND {_clan_tag_match_sql('clan_tag')} IN ({placeholders})""",
            binds,
        ))
        for row in rows:
            key = tag_comparison_key(row["clan_tag"])
            if key:
                grouped[key].append(row)

    war_status, capital_status = legacy_routes._clan_operating_status(db)
    result = []
    for clan in context.clans:
        members = grouped.get(tag_comparison_key(clan.clan_tag), [])
        th_total = 0
        th_count = 0
        trophy_total = 0
        trophy_count = 0
        donations = 0
        donations_received = 0
        leaders = []
        updated = []
        town_halls: dict[int, int] = defaultdict(int)
        roles: dict[str, int] = defaultdict(int)
        for member in members:
            town_hall = _number(member["town_hall_level"])
            trophies = _number(member["trophies"])
            if town_hall:
                th_total += town_hall
                th_count += 1
            if trophies:
                trophy_total += trophies
                trophy_count += 1
            donations += _number(_safe_raw(member["coc_raw"]).get("donations"))
            donations_received += _number(_safe_raw(member["coc_raw"]).get("donationsReceived"))
            if town_hall:
                town_halls[town_hall] += 1
            if member["clan_role"]:
                roles[member["clan_role"]] += 1
            if member["clan_role"] == "leader" and member["account_name"]:
                leaders.append(member["account_name"])
            if member["last_synced_at"]:
                updated.append(member["last_synced_at"])
        result.append({
            **clan.as_dict(),
            "category_label": CLAN_CATEGORY_LABELS.get(clan.category, clan.category),
            "config_order": clan.sort_order,
            "member_count": len(members),
            "capacity": 50,
            "leader_name": " / ".join(leaders) if leaders else None,
            "average_town_hall": round(th_total / th_count, 1) if th_count else 0,
            "average_trophies": round(trophy_total / trophy_count) if trophy_count else 0,
            "total_donations": donations,
            "total_donations_received": donations_received,
            "average_donations": round(donations / len(members), 1) if members else 0,
            "town_hall_distribution": [
                {"level": level, "count": town_halls[level]}
                for level in sorted(town_halls, reverse=True)
            ],
            "role_distribution": {
                role: roles[role]
                for role in ("leader", "coLeader", "admin", "member")
                if roles[role]
            },
            "war_status": war_status.get(clan.clan_tag),
            "capital_status": capital_status.get(clan.clan_tag),
            "updated_at": max(updated) if updated else None,
        })
    return result


@router.get("/me/alliances")
def my_alliances(user: dict = Depends(require_user), db: CoreDatabaseSession = Depends(get_core_db)):
    """按“我的联盟 / 浏览过的联盟”列出当前用户的个人列表。"""
    contexts = list_alliance_contexts(db.conn, user["openid"])
    visit_rows = _dict_rows(execute_sql(
        db.conn,
        """SELECT visits.alliance_id, visits.is_default, visits.is_hidden,
                  visits.hidden_at, visits.last_visited_at
           FROM alliance_visits AS visits
           JOIN wechat_users AS users ON users.id = visits.user_id
           WHERE users.openid = :openid""",
        {"openid": user["openid"]},
    ))
    visits = {int(row["alliance_id"]): row for row in visit_rows}
    membership_times = {
        int(row["alliance_id"]): row["membership_at"]
        for row in _dict_rows(execute_sql(
            db.conn,
            """SELECT members.alliance_id,
                      COALESCE(members.joined_at, members.created_at) AS membership_at
               FROM alliance_members AS members
               JOIN wechat_users AS users ON users.id=members.user_id
               WHERE users.openid=:openid AND members.status='active'""",
            {"openid": user["openid"]},
        ))
    }
    items = []
    for context in contexts:
        item = context.as_dict(include_clans=False)
        visit = visits.get(context.alliance_id)
        item["is_default"] = bool(visit and visit["is_default"])
        item["is_hidden"] = bool(visit and visit["is_hidden"])
        item["hidden_at"] = visit["hidden_at"] if visit else None
        item["last_visited_at"] = (
            visit["last_visited_at"] if visit else membership_times.get(context.alliance_id)
        )
        item["relationship"] = "member"
        items.append(item)
    items.sort(key=lambda item: item.get("last_visited_at") or "", reverse=True)

    active_ids = {context.alliance_id for context in contexts}
    browsed_items = []
    for row in sorted(visit_rows, key=lambda item: item["last_visited_at"] or "", reverse=True):
        alliance_id = int(row["alliance_id"])
        if alliance_id in active_ids:
            continue
        context = resolve_alliance_public_context(db.conn, alliance_id, openid=user["openid"])
        if context is None:
            continue
        item = context.as_dict(include_clans=False)
        item.update({
            "role": "visitor", "role_label": "浏览", "relationship": "visited",
            "is_default": bool(row["is_default"]),
            "last_visited_at": row["last_visited_at"],
        })
        browsed_items.append(item)
    return {
        "count": len(items),
        "alliances": items,
        "browsed_count": len(browsed_items),
        "browsed_alliances": browsed_items[:50],
        "hidden_count": 0,
        "hidden_alliances": [],
        "features": {
            "free_alliance": free_alliance_capability(db.conn, user["openid"]),
            "platform_admin": platform_admin_capability(db.conn, user["openid"]),
            "alliance_sharing": {"enabled": True},
            "self_service_verification": {"enabled": False, "mode": "manual"},
        },
    }


@router.post("/me/alliances", status_code=201)
def create_my_free_alliance(
    payload: FreeAllianceCreateInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """创建免费联盟；普通用户限一个，超级管理员不受数量限制。"""
    try:
        alliance_id = create_free_alliance(
            db.conn, user["openid"], name=payload.name,
        )
    except FreeAllianceError as exc:
        raise _free_error(exc) from exc
    context = _context(user, alliance_id, db)
    return {**context.as_dict(), "is_default": True}


@router.patch("/alliances/{alliance_id}")
def rename_my_free_alliance(
    alliance_id: int,
    payload: FreeAllianceRenameInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        if context.plan_code == "free":
            rename_free_alliance(
                db.conn, user["openid"], alliance_id, payload.name,
            )
        else:
            rename_alliance(db.conn, user["openid"], alliance_id, payload.name)
    except (FreeAllianceError, AllianceOperationError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return _context(user, alliance_id, db).as_dict()


@router.get("/alliances/{alliance_id}/subscription")
def free_subscription(
    alliance_id: int,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    if context.plan_code != "free":
        raise HTTPException(status_code=409, detail="该接口仅适用于免费联盟")
    clan = context.clans[0] if context.clans else None
    return {
        "alliance": context.as_dict(include_clans=False),
        "clan": clan.as_dict() if clan else None,
        "categories": [
            {"key": item, "label": FREE_CATEGORY_LABELS[item]}
            for item in FREE_CATEGORIES
        ],
        "sync": subscription_status(db.conn, alliance_id, clan.clan_tag) if clan else [],
    }


@router.put("/alliances/{alliance_id}/subscription")
def save_free_subscription(
    alliance_id: int,
    payload: FreeClanSubscriptionInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    try:
        clan = subscribe_free_clan(
            db.conn,
            user["openid"],
            alliance_id,
            clan_tag=payload.clan_tag,
            category=payload.category,
            clan_name=payload.clan_name,
        )
    except FreeAllianceError as exc:
        raise _free_error(exc) from exc
    context = _context(user, alliance_id, db)
    try:
        initialization = enqueue_initialization(
            db.conn,
            transaction=db.transaction,
            alliance_id=alliance_id,
            clan_tag=clan["clan_tag"],
            actor_user_id=context.user_id,
        )
    except Exception:  # noqa: BLE001 - subscription is durable; scheduler will converge
        initialization = [
            {"resource_type": item, "accepted": False, "reason": "planner_pending"}
            for item in ("clan_profile", "clan_members", "current_war")
        ]
    return {
        "alliance": _context(user, alliance_id, db).as_dict(include_clans=False),
        "clan": clan,
        "initialization": initialization,
        "sync": subscription_status(db.conn, alliance_id, clan["clan_tag"]),
    }


@router.post("/alliances/{alliance_id}/subscription/refresh", status_code=202)
def refresh_free_subscription(
    alliance_id: int,
    payload: FreeRefreshInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    if not plan_uses_on_demand_refresh(context.plan_code) or not context.clans:
        raise HTTPException(status_code=409, detail="当前联盟尚未订阅可按需刷新的部落")
    clan = context.clans[0]
    try:
        results = request_manual_refresh(
            db.conn,
            user["openid"],
            alliance_id,
            clan.clan_tag,
            transaction=db.transaction,
            resource_types=payload.resource_types,
        )
    except FreeAllianceError as exc:
        raise _free_error(exc) from exc
    return {
        "alliance_id": alliance_id,
        "clan_tag": clan.clan_tag,
        "results": results,
        "sync": subscription_status(db.conn, alliance_id, clan.clan_tag),
    }


@router.delete("/alliances/{alliance_id}")
def delete_my_free_alliance(
    alliance_id: int,
    confirmation_name: str = "",
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    try:
        archive_alliance(
            db.conn, user["openid"], alliance_id,
            confirmation_name=confirmation_name,
        )
    except AllianceOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    # Reconciliation is local-only.  If it races with the scheduler, the next
    # minute's planner will converge to the same target set.
    try:
        reconcile_sync_targets(db.conn, transaction=db.transaction)
        sync_reconcile = "complete"
    except Exception:  # noqa: BLE001 - lifecycle mutation already committed
        sync_reconcile = "pending"
    return {"success": True, "alliance_id": alliance_id, "sync_reconcile": sync_reconcile}


@router.get("/alliances/{alliance_id}")
def alliance_detail(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    member_count = execute_sql(
        db.conn,
        """SELECT COUNT(*) FROM alliance_members
           WHERE alliance_id = :alliance_id AND status = 'active'""",
        {"alliance_id": alliance_id},
    ).fetchone()[0]
    return {**context.as_dict(), "active_user_count": int(member_count)}


@router.post("/me/alliances/{alliance_id}/visit")
@retry_postgres_deadlock
def visit_alliance(
    alliance_id: int,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """记录最近选择的联盟；已有访问历史即可切换，不创建成员关系。"""
    context = resolve_alliance_context(db.conn, user["openid"], alliance_id)
    selected_user_id = context.user_id if context is not None else None
    if context is None:
        row = _dict_row(execute_sql(
            db.conn,
            """SELECT users.id AS user_id FROM alliance_visits AS visits
               JOIN wechat_users AS users ON users.id=visits.user_id
               WHERE users.openid=:openid AND visits.alliance_id=:alliance_id""",
            {"openid": user["openid"], "alliance_id": int(alliance_id)},
        ))
        if row is None:
            raise HTTPException(status_code=404, detail="联盟不存在或尚未打开过")
        selected_user_id = int(row["user_id"])
        context = resolve_alliance_public_context(db.conn, alliance_id, openid=user["openid"])
        if context is None:
            raise HTTPException(status_code=404, detail="联盟不存在或已停用")
    now = _utc_now()
    with transaction_scope(db.conn):
        execute_sql(
            db.conn,
            "UPDATE alliance_visits SET is_default = 0 WHERE user_id = :user_id",
            {"user_id": selected_user_id},
        )
        execute_sql(
            db.conn,
            """INSERT INTO alliance_visits
               (alliance_id, user_id, is_default, is_hidden, hidden_at,
                first_visited_at, last_visited_at)
               VALUES (:alliance_id, :user_id, 1, 0, NULL, :now, :now)
               ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                   is_default = 1,
                   is_hidden = 0,
                   hidden_at = NULL,
                   last_visited_at = excluded.last_visited_at""",
            {"alliance_id": alliance_id, "user_id": selected_user_id, "now": now},
        )
    item = context.as_dict(include_clans=False)
    if context.role == "visitor":
        item.update({"role": "visitor", "role_label": "浏览", "relationship": "visited"})
    else:
        item["relationship"] = "member"
    return {**item, "is_default": True, "last_visited_at": now}


@router.patch("/me/alliances/{alliance_id}/visibility")
@retry_postgres_deadlock
def set_alliance_visibility(
    alliance_id: int,
    payload: AllianceVisibilityInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """隐藏或恢复当前用户切换列表中的联盟，不改变成员关系和权限。"""
    context = _context(user, alliance_id, db)
    now = _utc_now()
    next_context = None
    with transaction_scope(db.conn):
        if payload.hidden:
            visible_rows = _dict_rows(execute_sql(
                db.conn,
                """SELECT members.alliance_id
                   FROM alliance_members AS members
                   JOIN alliances ON alliances.id=members.alliance_id
                                     AND alliances.status='active'
                   LEFT JOIN alliance_visits AS visits
                     ON visits.alliance_id=members.alliance_id
                    AND visits.user_id=members.user_id
                   WHERE members.user_id=:user_id AND members.status='active'
                     AND COALESCE(visits.is_hidden, 0)=0
                     AND members.alliance_id!=:alliance_id
                   ORDER BY COALESCE(visits.is_default, 0) DESC,
                            visits.last_visited_at DESC, members.alliance_id""",
                {"user_id": context.user_id, "alliance_id": alliance_id},
            ))
            if not visible_rows:
                raise HTTPException(status_code=409, detail="至少保留一个可见联盟")
            current_visit = _dict_row(execute_sql(
                db.conn,
                """SELECT is_default FROM alliance_visits
                   WHERE alliance_id=:alliance_id AND user_id=:user_id""",
                {"alliance_id": alliance_id, "user_id": context.user_id},
            ))
            was_default = bool(current_visit and current_visit["is_default"])
            execute_sql(
                db.conn,
                """INSERT INTO alliance_visits
                   (alliance_id, user_id, is_default, is_hidden, hidden_at,
                    first_visited_at, last_visited_at)
                   VALUES (:alliance_id, :user_id, 0, 1, :now, :now, :now)
                   ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                       is_default=0, is_hidden=1, hidden_at=excluded.hidden_at""",
                {"alliance_id": alliance_id, "user_id": context.user_id, "now": now},
            )
            if was_default:
                next_alliance_id = int(visible_rows[0]["alliance_id"])
                execute_sql(
                    db.conn,
                    "UPDATE alliance_visits SET is_default=0 WHERE user_id=:user_id",
                    {"user_id": context.user_id},
                )
                execute_sql(
                    db.conn,
                    """INSERT INTO alliance_visits
                       (alliance_id, user_id, is_default, is_hidden, hidden_at,
                        first_visited_at, last_visited_at)
                       VALUES (:alliance_id, :user_id, 1, 0, NULL, :now, :now)
                       ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                           is_default=1, is_hidden=0, hidden_at=NULL,
                           last_visited_at=excluded.last_visited_at""",
                    {"alliance_id": next_alliance_id, "user_id": context.user_id, "now": now},
                )
                next_context = resolve_alliance_context(
                    db.conn, user["openid"], next_alliance_id,
                )
        else:
            execute_sql(
                db.conn,
                """INSERT INTO alliance_visits
                   (alliance_id, user_id, is_default, is_hidden, hidden_at,
                    first_visited_at, last_visited_at)
                   VALUES (:alliance_id, :user_id, 0, 0, NULL, :now, :now)
                   ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                       is_hidden=0, hidden_at=NULL""",
                {"alliance_id": alliance_id, "user_id": context.user_id, "now": now},
            )
    return {
        "alliance_id": alliance_id,
        "hidden": bool(payload.hidden),
        "next_alliance": (
            next_context.as_dict(include_clans=False) if next_context else None
        ),
    }


@router.get("/alliances/{alliance_id}/clans")
def alliance_clans(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    clans = _alliance_clan_overviews(db, context)
    for item in clans:
        item["refresh"] = _page_refresh(
            db, context, item["clan_tag"], ["clan_profile", "clan_members"],
        )
    return {
        "alliance_id": alliance_id,
        "count": len(clans),
        "clans": clans,
        "updated_at": max(
            (item["updated_at"] for item in clans if item["updated_at"]), default=None
        ),
    }


@router.post("/alliances/{alliance_id}/sync-requests", status_code=202)
def request_alliance_page_refresh(
    alliance_id: int,
    payload: PageRefreshInput,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """提交当前可访问页面对应的按需刷新套餐公共资源任务。"""
    if context.clan(payload.clan_tag) is None and "cwl_live" not in payload.resource_types:
        raise HTTPException(status_code=404, detail="部落不在当前联盟订阅范围内")
    actor_user_id = context.user_id or None
    if actor_user_id is None and context.openid:
        row = _dict_row(execute_sql(
            db.conn,
            "SELECT id FROM wechat_users WHERE openid=:openid",
            {"openid": context.openid},
        ))
        actor_user_id = int(row["id"]) if row else None
    try:
        results = request_page_refresh(
            db.conn,
            alliance_id,
            payload.clan_tag,
            transaction=db.transaction,
            resource_types=payload.resource_types,
            period=payload.period,
            actor_user_id=actor_user_id,
            access_kind=context.role,
            trigger=payload.trigger,
        )
    except FreeAllianceError as exc:
        raise _free_error(exc) from exc
    return {
        "alliance_id": alliance_id,
        "clan_tag": normalize_tag(payload.clan_tag),
        "period": payload.period,
        "trigger": payload.trigger,
        "results": results,
        "refresh": _page_refresh(
            db,
            context,
            payload.clan_tag,
            payload.resource_types,
            period=payload.period,
        ),
    }


@router.get("/alliances/{alliance_id}/clans/{clan_tag}")
def alliance_clan_detail(
    alliance_id: int,
    clan_tag: str,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    clan = _subscribed_clan(context, clan_tag)
    item = next(
        value for value in _alliance_clan_overviews(db, context)
        if value["clan_tag"] == clan.clan_tag
    )
    profile_row = _dict_row(execute_sql(
        db.conn,
        """SELECT status, data_json, updated_at
           FROM clan_profile_cache WHERE clan_tag = :clan_tag""",
        {"clan_tag": clan.clan_tag},
    ))
    profile = None
    if profile_row and profile_row["data_json"]:
        loaded = _safe_raw(profile_row["data_json"])
        profile = loaded or None
    item["profile"] = profile
    item["profile_status"] = profile_row["status"] if profile_row else "pending"
    item["profile_updated_at"] = profile_row["updated_at"] if profile_row else None
    item["refresh"] = _page_refresh(
        db, context, clan.clan_tag, ["clan_profile", "clan_members"],
    )
    return item


@router.get("/alliances/{alliance_id}/farm-config")
def alliance_farm_config(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟中标记为 ``farm`` 的部落及其本地互刷缓存。"""
    configured_clans = [
        {
            "tag": clan.clan_tag,
            "name": clan.clan_name,
            "category": clan.category,
            "enabled": True,
        }
        for clan in context.clans
        if clan.category == "farm"
    ]
    result = legacy_routes._farm_config_for_clans(db, configured_clans)
    access_by_tag = {clan.clan_tag: clan for clan in context.clans}
    for item in result.get("clans", []):
        access = access_by_tag.get(normalize_tag(item.get("clan_tag")))
        if access is not None and not access.management_allowed:
            item["replace_candidates"] = []
            item["fill_accounts"] = []
            item["inactive_members"] = []
            item["management_hidden"] = True
    result["alliance_id"] = alliance_id
    return result


@router.get("/alliances/{alliance_id}/farm-sessions")
def alliance_farm_sessions(
    alliance_id: int,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    round_key: str | None = Query(None, pattern=r"^GLOBAL[0-9]{8}$"),
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """List one external match round for the current alliance's farm clans.

    This is an ordinary alliance read endpoint; it does not require a farm-system
    account or manager role. The shared read context scopes the returned records.
    Without round_key, the newest scheduled or registered round is selected.
    """
    result = list_external_results_for_clans(
        db.conn,
        [clan.as_dict() for clan in context.clans],
        round_key=round_key,
        limit=limit,
        offset=offset,
    )
    # Match outcomes and the date of the round are ordinary alliance-visible
    # data; precise start times stay inside the separately authenticated farm
    # system.
    for item in result["rounds"]:
        item.pop("round_time", None)
    for item in result["items"]:
        item.pop("round_time", None)
        item.pop("actual_start_at", None)
    result["alliance_id"] = alliance_id
    return result


@router.get("/alliances/{alliance_id}/members")
def alliance_members(
    alliance_id: int,
    page: int = 1,
    page_size: int = 100,
    membership_status: str = "member",
    clan_tag: str = "",
    clan_tags: str = "",
    search: str = "",
    sort_key: str = "town_hall_level",
    sort_order: str = "desc",
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回联盟订阅部落中的游戏成员，按逐部落权限白名单输出字段。"""
    if page < 1 or page_size < 1 or page_size > 100:
        raise HTTPException(status_code=422, detail="page/page_size 超出允许范围")
    if membership_status not in {"all", "member", "left"}:
        raise HTTPException(status_code=422, detail="membership_status 仅支持 all/member/left")
    if sort_key not in legacy_routes._MEMBER_SORT_KEYS:
        raise HTTPException(status_code=422, detail="不支持的成员排序字段")
    if sort_order not in {"asc", "desc"}:
        raise HTTPException(status_code=422, detail="sort_order 仅支持 asc/desc")
    requested_tags = [
        normalize_tag(value)
        for value in (clan_tags or clan_tag).split(",")
        if normalize_tag(value)
    ]
    requested_clans = [_subscribed_clan(context, requested) for requested in requested_tags]
    selected_clans = requested_clans or list(context.clans)
    selected_tags = list(dict.fromkeys(clan.clan_tag for clan in selected_clans))
    clan_options = [
        {
            "tag": clan.clan_tag,
            "name": clan.clan_name,
            "category": clan.category,
            "category_label": CLAN_CATEGORY_LABELS.get(clan.category, clan.category),
        }
        for clan in context.clans
    ]
    if not selected_tags:
        return {
            "alliance_id": alliance_id, "count": 0, "page": page,
            "page_size": page_size, "total_pages": 1, "members": [],
            "updated_at": None, "clans": clan_options,
            "refresh": {"allowed": False, "resources": []},
        }

    selected_tag_keys = sorted({key for tag in selected_tags if (key := tag_comparison_key(tag))})
    placeholders, binds = _named_in_clause("clan_tag", selected_tag_keys)
    rows = _dict_rows(execute_sql(
        db.conn,
        f"""SELECT player_tag, account_name, town_hall_level, clan_tag, clan_role,
                   trophies, league_name, coc_raw, season_attack_wins,
                   last_activity_at, last_activity_reason, activity_observed_since,
                   player_name, status, history_score, membership_status, last_synced_at
            FROM accounts
            WHERE {_clan_tag_match_sql('clan_tag')} IN ({placeholders})
            ORDER BY clan_tag, town_hall_level DESC, account_name, player_tag""",
        binds,
    ))
    summary = member_summary_map(
        db.conn,
        [row["player_tag"] for row in rows],
        clan_tags=selected_tags,
    )
    clan_by_tag = {
        tag_comparison_key(clan.clan_tag): clan for clan in context.clans
    }
    items = []
    for row in rows:
        tag = normalize_tag(row["clan_tag"])
        access = clan_by_tag[tag_comparison_key(tag)]
        raw = _safe_raw(row["coc_raw"])
        item = {
            "player_tag": row["player_tag"],
            "account_name": row["account_name"],
            "clan_tag": tag,
            "clan_name": access.clan_name,
            "town_hall_level": row["town_hall_level"],
            "clan_role": row["clan_role"],
            "trophies": row["trophies"],
            "league_name": row["league_name"],
            "donations": _number(raw.get("donations")),
            "donations_received": _number(raw.get("donationsReceived")),
            "season_attack_wins": row["season_attack_wins"],
            "membership_status": row["membership_status"],
            "last_synced_at": row["last_synced_at"],
            "data_level": access.effective_access,
        }
        if access.management_allowed:
            try:
                reasons = json.loads(row["last_activity_reason"] or "[]")
            except (TypeError, json.JSONDecodeError):
                reasons = []
            stats = summary.get(row["player_tag"], {})
            item["management"] = {
                "player_name": row["player_name"],
                "registration_status": row["status"],
                "history_score": row["history_score"],
                "last_activity_at": row["last_activity_at"],
                "last_activity_reasons": reasons if isinstance(reasons, list) else [],
                "activity_observed_since": row["activity_observed_since"],
                "war_recent_15": stats.get("war_recent_15"),
                "cwl_recent_3m": stats.get("cwl_recent_3m"),
                "capital_recent_4w": stats.get("capital_recent_4w"),
                "clan_games": stats.get("clan_games"),
                "combat_updated_at": stats.get("combat_updated_at"),
            }
            item.update(item["management"])
        items.append(item)

    keyword = search.strip().casefold()
    filtered = []
    for item in items:
        current_status = item.get("membership_status") or "member"
        if membership_status != "all" and current_status != membership_status:
            continue
        if keyword:
            searchable = (
                item.get("account_name"), item.get("player_name"), item.get("player_tag"),
                item.get("clan_tag"), item.get("clan_name"), item.get("league_name"),
            )
            if not any(keyword in str(value).casefold() for value in searchable if value):
                continue
        filtered.append(item)
    filtered = legacy_routes._sort_member_items(filtered, sort_key, sort_order)
    count = len(filtered)
    offset = (page - 1) * page_size
    return {
        "alliance_id": alliance_id,
        "count": count,
        "page": page,
        "page_size": page_size,
        "total_pages": max(1, (count + page_size - 1) // page_size),
        "members": filtered[offset:offset + page_size],
        "clans": clan_options,
        "updated_at": max(
            (item["last_synced_at"] for item in items if item["last_synced_at"]), default=None
        ),
        "refresh": _page_refresh(
            db, context, selected_tags[0], ["clan_members"],
        ) if len(selected_tags) == 1 else {"allowed": False, "resources": []},
    }


@router.get("/alliances/{alliance_id}/wars/current")
def alliance_current_wars(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    cached = legacy_routes._cached_current_wars(db)
    items = []
    categories = []
    seen_categories = set()
    updated = []
    for clan in context.clans:
        configured = {
            "tag": clan.clan_tag, "name": clan.clan_name, "category": clan.category,
        }
        item = cached.get(clan.clan_tag) or legacy_routes._pending_current_war(configured)
        item.update({
            "clan_tag": clan.clan_tag,
            "clan_name": clan.clan_name,
            "category": clan.category,
            "config_order": clan.sort_order,
        })
        summary = current_war_summary(item)
        summary["refresh"] = _page_refresh(
            db, context, clan.clan_tag, ["current_war"],
        )
        items.append(summary)
        if item.get("synced_at"):
            updated.append(item["synced_at"])
        if clan.category not in seen_categories:
            seen_categories.add(clan.category)
            categories.append({
                "key": clan.category,
                "label": CLAN_CATEGORY_LABELS.get(clan.category, clan.category),
            })
    return {
        "alliance_id": alliance_id,
        "updated_at": max(updated) if updated else None,
        "categories": categories,
        "clans": items,
    }


@router.get("/alliances/{alliance_id}/wars/current/{clan_tag}")
def alliance_current_war_detail(
    alliance_id: int,
    clan_tag: str,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    clan = _subscribed_clan(context, clan_tag)
    configured = {"tag": clan.clan_tag, "name": clan.clan_name, "category": clan.category}
    item = legacy_routes._cached_current_wars(db).get(clan.clan_tag)
    item = item or legacy_routes._pending_current_war(configured)
    item.update({
        "clan_tag": clan.clan_tag, "clan_name": clan.clan_name,
        "category": clan.category,
    })
    item["refresh"] = _page_refresh(
        db, context, clan.clan_tag, ["current_war"],
    )
    return item


def _configured_context_clans(context: AllianceContext) -> list[dict]:
    return [
        {
            "tag": clan.clan_tag,
            "name": clan.clan_name,
            "category": clan.category,
            "enabled": True,
        }
        for clan in context.clans
    ]


@router.get("/alliances/{alliance_id}/wars/history")
def alliance_war_history(
    alliance_id: int,
    clan_tag: Optional[str] = None,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟订阅部落的已结束普通战档案，不触发外部同步。"""
    if clan_tag:
        _subscribed_clan(context, clan_tag)
    result = legacy_routes._war_history_for_clans(
        db, _configured_context_clans(context), clan_tag,
    )
    result["alliance_id"] = alliance_id
    return result


@router.get("/alliances/{alliance_id}/wars/history/{clan_tag}/{war_key}")
def alliance_war_history_detail(
    alliance_id: int,
    clan_tag: str,
    war_key: str,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟订阅部落的一场已结束普通战详情。"""
    clan = _subscribed_clan(context, clan_tag)
    configured = {
        "tag": clan.clan_tag,
        "name": clan.clan_name,
        "category": clan.category,
    }
    result = legacy_routes._war_history_detail_for_clan(db, configured, war_key)
    if not clan.management_allowed:
        result["rows"] = []
        result["management_hidden"] = True
    result["alliance_id"] = alliance_id
    return result


@router.get("/alliances/{alliance_id}/war-stats")
def alliance_war_stats(
    alliance_id: int,
    clan_tag: Optional[str] = None,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """按当前联盟的战营标签返回普通战固定窗口统计。"""
    combat_clans = [clan for clan in context.clans if clan.category == "combat"]
    options = [
        {"clan_tag": clan.clan_tag, "clan_name": clan.clan_name}
        for clan in combat_clans
    ]
    if clan_tag:
        selected = _subscribed_clan(context, clan_tag)
        if selected.category != "combat":
            raise HTTPException(status_code=404, detail="部落不是当前联盟的战营部落")
    else:
        selected = combat_clans[0] if combat_clans else None
    if selected is None:
        return {
            "alliance_id": alliance_id,
            "clan_tag": None,
            "clan_name": None,
            "combat_clans": [],
            "stats": [],
            "updated_at": None,
            "history_coverage": {"available": 0, "target": 45, "complete": False},
        }
    _management_required(context, selected.clan_tag)
    result = legacy_routes._war_stats_for_clan(db, {
        "tag": selected.clan_tag,
        "name": selected.clan_name,
        "category": selected.category,
    })
    result["alliance_id"] = alliance_id
    result["combat_clans"] = options
    return result


@router.get("/alliances/{alliance_id}/league-stats")
def alliance_league_stats(
    alliance_id: int,
    period: Optional[str] = None,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前已认证战营成员在联盟实战联赛队伍中的滚动统计。"""
    if context.role not in {"admin", "leader"} or not any(
        clan.management_allowed for clan in context.clans
    ):
        raise HTTPException(status_code=403, detail="联赛历史统计需要已认证部落的管理权限")
    selected_period = period or legacy_routes._get_current_period()
    if not legacy_routes._valid_period(selected_period):
        raise HTTPException(status_code=400, detail="period 必须为 YYYY-MM")
    windows = {
        "1m": set(legacy_routes._get_window_months(selected_period, 1)),
        "3m": set(legacy_routes._get_window_months(selected_period, 3)),
        "6m": set(legacy_routes._get_window_months(selected_period, 6)),
    }
    all_months = sorted(set().union(*windows.values()))
    # The page is about today's camp roster, not everyone who ever appeared in
    # league_results. Limit this private statistic to camps this manager can
    # manage; history itself remains aggregated across the alliance's monthly
    # combat teams, so transfers between camps do not erase a player's record.
    member_clan_tags = sorted({
        clan.clan_tag for clan in context.clans
        if clan.category == "combat" and clan.management_allowed
    })
    accounts = {}
    if member_clan_tags:
        clan_placeholders, clan_binds = _named_in_clause("clan_tag", member_clan_tags)
        accounts = {
            row["player_tag"]: row
            for row in _dict_rows(execute_sql(
                db.conn,
                f"""SELECT player_tag, account_name, town_hall_level
                    FROM accounts
                    WHERE COALESCE(membership_status, 'member') = 'member'
                      AND clan_tag IN ({clan_placeholders})
                      AND player_tag IS NOT NULL""",
                clan_binds,
            ))
        }
    tags = sorted(accounts)
    rows = []
    if tags:
        month_placeholders, month_binds = _named_in_clause("period", all_months)
        clan_placeholders, clan_binds = _named_in_clause("clan_tag", member_clan_tags)
        binds = {
            "alliance_id": context.alliance_id,
            **month_binds,
            **clan_binds,
        }
        rows = _dict_rows(execute_sql(
            db.conn,
            f"""SELECT results.player_tag, results.account_name, results.period,
                       results.attacks, results.offense_3stars,
                       results.defense_3stars, results.defense_total,
                       results.fetched_at
                FROM league_results AS results
                JOIN accounts AS current_members
                  ON current_members.player_tag = results.player_tag
                JOIN alliance_cwl_seasons AS seasons
                  ON seasons.alliance_id = :alliance_id AND seasons.period = results.period
                JOIN alliance_cwl_teams AS teams
                  ON teams.season_id = seasons.id
                 AND teams.clan_tag = results.clan_tag
                 AND teams.category = 'combat'
                WHERE results.period IN ({month_placeholders})
                  AND COALESCE(current_members.membership_status, 'member') = 'member'
                  AND current_members.clan_tag IN ({clan_placeholders})""",
            binds,
        ))
    metrics: dict[str, dict[str, dict[str, int]]] = defaultdict(
        lambda: {
            key: {"offense_3stars": 0, "attacks": 0, "defense_3stars": 0, "defense_total": 0}
            for key in windows
        }
    )
    names = {}
    updated = []
    for row in rows:
        tag = row["player_tag"]
        names.setdefault(tag, row["account_name"] or tag)
        if row["fetched_at"] and str(row["fetched_at"])[:4].isdigit():
            updated.append(row["fetched_at"])
        for key, months in windows.items():
            if row["period"] not in months:
                continue
            metrics[tag][key]["offense_3stars"] += row["offense_3stars"] or 0
            metrics[tag][key]["attacks"] += row["attacks"] or 0
            metrics[tag][key]["defense_3stars"] += row["defense_3stars"] or 0
            metrics[tag][key]["defense_total"] += row["defense_total"] or 0
    result = []
    for tag in tags:
        account = accounts.get(tag, {})
        item = {
            "player_tag": tag,
            "account_name": account.get("account_name") or names.get(tag) or tag,
            "town_hall_level": account.get("town_hall_level"),
        }
        for key in windows:
            sample = metrics[tag][key]
            item[f"offense_{key}"] = legacy_routes._calc_rate(
                sample["offense_3stars"], sample["attacks"],
            )
            item[f"defense_{key}"] = legacy_routes._calc_rate(
                sample["defense_3stars"], sample["defense_total"],
            )
            item[f"offense_{key}_sample"] = {
                "three_stars": sample["offense_3stars"], "attacks": sample["attacks"],
            }
            item[f"defense_{key}_sample"] = {
                "three_stars": sample["defense_3stars"], "attacks": sample["defense_total"],
            }
        result.append(item)
    return {
        "alliance_id": alliance_id,
        "period": selected_period,
        "stats": result,
        "updated_at": max(updated) if updated else None,
    }


def _historical_cwl_allowed(context: AllianceContext, period: str) -> None:
    if period == legacy_routes._current_cwl_live_period():
        return
    if context.role not in {"admin", "leader"} or not any(
        clan.management_allowed for clan in context.clans
    ):
        raise HTTPException(status_code=403, detail="历史联赛数据需要已认证部落的管理权限")


def _cwl_config_error(exc: CwlConfigError) -> HTTPException:
    status = 403 if "权限" in str(exc) else 400
    return HTTPException(status_code=status, detail=str(exc))


def _configured_cwl_teams(
    context: AllianceContext,
    db: CoreDatabaseSession,
    period: str,
) -> tuple[dict | None, list[dict]]:
    """读取已确认的联盟月度队伍，并适配既有 CWL 展示构建器。"""
    season = season_payload(db.conn, context, period, include_draft=False)
    if season is None or season["status"] == "draft":
        return season, []
    season = _decorate_cwl_season_teams(db, season)
    legacy_by_tag = {
        normalize_tag(item.get("clan_tag")): item
        for item in legacy_routes._cwl_live_teams(db, period)
        if normalize_tag(item.get("clan_tag"))
    }
    teams = []
    for item in season["teams"]:
        legacy = legacy_by_tag.get(item["clan_tag"], {})
        teams.append({
            "period": period,
            "team_index": item["team_index"],
            "team_alias": item["team_alias"] or item["clan_name_snapshot"] or item["clan_tag"],
            "team_name": item["clan_name_snapshot"] or legacy.get("team_name") or item["clan_tag"],
            "clan_tag": item["clan_tag"],
            "category": item["category"],
            "member_count": legacy.get("member_count", 0),
            "league_level": legacy.get("league_level"),
            "leader_name": item.get("leader_name") or legacy.get("leader_name", ""),
            "manager_names": item.get("manager_names") or legacy.get("manager_names", ""),
        })
    return season, teams


def _platform_cwl_context(
    user: dict,
    alliance_id: int,
    db: CoreDatabaseSession,
) -> AllianceContext:
    """构建仅供超级管理入口使用的 CWL 管理上下文。"""
    try:
        actor = require_platform_admin(db.conn, user["openid"])
    except AllianceOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    context = resolve_alliance_public_context(
        db.conn, alliance_id, management=True, openid=user["openid"],
    )
    if context is None:
        raise HTTPException(status_code=404, detail="联盟不存在或已停用")
    entitlements = dict(context.entitlements)
    entitlements["max_cwl_teams"] = 10000
    return replace(
        context,
        user_id=int(actor["id"]),
        role="leader",
        entitlements=entitlements,
        entitlement_status="active",
        entitlement_expires_at=None,
    )


def _decorate_cwl_season_teams(db: CoreDatabaseSession, season: dict) -> dict:
    """补齐配置页需要的 COC 首领与月度联赛管理展示字段。"""
    teams = season.get("teams") or []
    if not teams:
        return season
    tags = [normalize_tag(item.get("clan_tag")) for item in teams]
    tags = [tag for tag in tags if tag]
    legacy_by_tag = {
        normalize_tag(item.get("clan_tag")): item
        for item in legacy_routes._cwl_live_teams(db, season["period"])
        if normalize_tag(item.get("clan_tag"))
    }
    leaders: dict[str, str] = {}
    if tags:
        placeholders, binds = _named_in_clause("clan_tag", tags)
        for row in _dict_rows(execute_sql(
            db.conn,
            f"""SELECT clan_tag, account_name FROM accounts
                WHERE membership_status='member' AND clan_role='leader'
                  AND clan_tag IN ({placeholders})""",
            binds,
        )):
            tag = normalize_tag(row["clan_tag"])
            if tag and row["account_name"]:
                leaders[tag] = str(row["account_name"]).strip()
        for row in _dict_rows(execute_sql(
            db.conn,
            f"SELECT clan_tag, data_json FROM clan_profile_cache WHERE clan_tag IN ({placeholders})",
            binds,
        )):
            tag = normalize_tag(row["clan_tag"])
            if not tag or leaders.get(tag):
                continue
            members = _safe_raw(row["data_json"]).get("memberList") or []
            leader = next(
                (str(item.get("name") or "").strip() for item in members if item.get("role") == "leader"),
                "",
            )
            if leader:
                leaders[tag] = leader
    for item in teams:
        tag = normalize_tag(item.get("clan_tag"))
        legacy = legacy_by_tag.get(tag, {})
        item["leader_name"] = leaders.get(tag) or legacy.get("leader_name") or ""
        item["manager_names"] = item.get("manager_names") or legacy.get("manager_names") or ""
    return season


def _alliance_cwl_available_periods(
    context: AllianceContext,
    db: CoreDatabaseSession,
) -> list[dict]:
    current = legacy_routes._current_cwl_live_period()
    items = [{"period": current, "label": f"{current[:4]}年{int(current[5:])}月", "current": True}]
    for season in list_seasons(db.conn, context):
        period = season["period"]
        if period == current or season["status"] != "complete":
            continue
        items.append({
            "period": period,
            "label": f"{period[:4]}年{int(period[5:])}月",
            "current": False,
        })
    return items


@router.get("/alliances/{alliance_id}/cwl/seasons")
def alliance_cwl_seasons_list(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    seasons = [_decorate_cwl_season_teams(db, item) for item in list_seasons(db.conn, context)]
    return {"alliance_id": alliance_id, "count": len(seasons), "seasons": seasons}


@router.get("/alliances/{alliance_id}/cwl/seasons/{period}")
def alliance_cwl_season_detail(
    alliance_id: int,
    period: str,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    try:
        season = season_payload(
            db.conn,
            context,
            period,
            include_draft=context.role in {"admin", "leader"},
        )
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc
    if season is None:
        raise HTTPException(status_code=404, detail="联赛月份配置不存在")
    season = _decorate_cwl_season_teams(db, season)
    return {"alliance_id": alliance_id, **season}


@router.post("/alliances/{alliance_id}/cwl/seasons/{period}")
def alliance_cwl_season_create(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, create_season(db.conn, context, period))
        return {"alliance_id": alliance_id, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/alliances/{alliance_id}/cwl/seasons/{period}/copy-previous")
def alliance_cwl_season_copy_previous(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, copy_previous(db.conn, context, period))
        return {"alliance_id": alliance_id, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/alliances/{alliance_id}/cwl/seasons/{period}/teams")
def alliance_cwl_team_add(
    alliance_id: int,
    period: str,
    payload: CwlTeamInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        team = add_team(
            db.conn,
            context,
            period,
            clan_tag=payload.clan_tag,
            clan_name=payload.clan_name,
            team_alias=payload.team_alias,
            category=payload.category,
            manager_names=payload.manager_names,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.put("/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}")
def alliance_cwl_team_update(
    alliance_id: int,
    period: str,
    team_id: int,
    payload: CwlTeamInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        team = update_team(
            db.conn,
            context,
            period,
            team_id,
            clan_tag=payload.clan_tag,
            clan_name=payload.clan_name,
            team_alias=payload.team_alias,
            category=payload.category,
            sort_order=payload.sort_order,
            manager_names=payload.manager_names,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.delete("/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}")
def alliance_cwl_team_delete(
    alliance_id: int,
    period: str,
    team_id: int,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        delete_team(db.conn, context, period, team_id)
        return {"alliance_id": alliance_id, "period": period, "deleted": True}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}/correct-tag")
def alliance_cwl_team_correct_tag(
    alliance_id: int,
    period: str,
    team_id: int,
    payload: CwlTagCorrectionInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        team = correct_frozen_tag(
            db.conn,
            context,
            period,
            team_id,
            clan_tag=payload.clan_tag,
            reason=payload.reason,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.put("/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}/amend")
def alliance_cwl_team_amend(
    alliance_id: int,
    period: str,
    team_id: int,
    payload: CwlFrozenTeamAmendInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        team = amend_frozen_team(
            db.conn,
            context,
            period,
            team_id,
            clan_tag=payload.clan_tag,
            clan_name=payload.clan_name,
            team_alias=payload.team_alias,
            manager_names=payload.manager_names,
            category=payload.category,
            reason=payload.reason,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/alliances/{alliance_id}/cwl/seasons/{period}/confirm")
def alliance_cwl_season_confirm(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, confirm_season(db.conn, context, period))
        return {"alliance_id": alliance_id, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.get("/platform/alliances/{alliance_id}/cwl/seasons/{period}")
def platform_cwl_season_detail(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        season = season_payload(db.conn, context, period, include_draft=True)
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc
    if season is None:
        raise HTTPException(status_code=404, detail="联赛月份配置不存在")
    season = _decorate_cwl_season_teams(db, season)
    return {"alliance_id": alliance_id, "platform_admin": True, **season}


@router.post("/platform/alliances/{alliance_id}/cwl/seasons/{period}")
def platform_cwl_season_create(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, create_season(db.conn, context, period))
        return {"alliance_id": alliance_id, "platform_admin": True, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/platform/alliances/{alliance_id}/cwl/seasons/{period}/copy-previous")
def platform_cwl_season_copy_previous(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, copy_previous(db.conn, context, period))
        return {"alliance_id": alliance_id, "platform_admin": True, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/platform/alliances/{alliance_id}/cwl/seasons/{period}/teams")
def platform_cwl_team_add(
    alliance_id: int,
    period: str,
    payload: CwlTeamInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        team = add_team(
            db.conn, context, period,
            clan_tag=payload.clan_tag, clan_name=payload.clan_name,
            team_alias=payload.team_alias, category=payload.category,
            manager_names=payload.manager_names,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.put("/platform/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}")
def platform_cwl_team_update(
    alliance_id: int,
    period: str,
    team_id: int,
    payload: CwlTeamInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        team = update_team(
            db.conn, context, period, team_id,
            clan_tag=payload.clan_tag, clan_name=payload.clan_name,
            team_alias=payload.team_alias, category=payload.category,
            sort_order=payload.sort_order, manager_names=payload.manager_names,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.delete("/platform/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}")
def platform_cwl_team_delete(
    alliance_id: int,
    period: str,
    team_id: int,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        delete_team(db.conn, context, period, team_id)
        return {"alliance_id": alliance_id, "period": period, "deleted": True}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.put("/platform/alliances/{alliance_id}/cwl/seasons/{period}/teams/{team_id}/amend")
def platform_cwl_team_amend(
    alliance_id: int,
    period: str,
    team_id: int,
    payload: CwlFrozenTeamAmendInput,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        team = amend_frozen_team(
            db.conn, context, period, team_id,
            clan_tag=payload.clan_tag, clan_name=payload.clan_name,
            team_alias=payload.team_alias, manager_names=payload.manager_names,
            category=payload.category, reason=payload.reason,
        )
        return {"alliance_id": alliance_id, "period": period, "team": team}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.post("/platform/alliances/{alliance_id}/cwl/seasons/{period}/confirm")
def platform_cwl_season_confirm(
    alliance_id: int,
    period: str,
    user: dict = Depends(require_user),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    context = _platform_cwl_context(user, alliance_id, db)
    try:
        season = _decorate_cwl_season_teams(db, confirm_season(db.conn, context, period))
        return {"alliance_id": alliance_id, "platform_admin": True, **season}
    except CwlConfigError as exc:
        raise _cwl_config_error(exc) from exc


@router.get("/alliances/{alliance_id}/cwl/live")
def alliance_cwl_live(
    alliance_id: int,
    period: Optional[str] = None,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    selected_period = period or legacy_routes._current_cwl_live_period()
    if not legacy_routes._valid_period(selected_period):
        raise HTTPException(status_code=400, detail="period 必须为 YYYY-MM")
    _historical_cwl_allowed(context, selected_period)
    season, teams = _configured_cwl_teams(context, db, selected_period)
    result = legacy_routes._build_cwl_live_summary(db, selected_period, teams=teams)
    result["alliance_id"] = alliance_id
    result["available_periods"] = _alliance_cwl_available_periods(context, db)
    result["season_status"] = season.get("status") if season else None
    result["configured_team_count"] = len(teams)
    result["empty_reason"] = "no_config" if not teams else None
    result["updated_at"] = max(
        (item.get("synced_at") for item in result["clans"] if item.get("synced_at")),
        default=None,
    )
    for item in result["clans"]:
        item["refresh"] = _page_refresh(
            db,
            context,
            item["clan_tag"],
            ["cwl_live"],
            period=selected_period,
        )
    return result


@router.get("/alliances/{alliance_id}/cwl/live/{clan_tag}")
def alliance_cwl_live_detail(
    alliance_id: int,
    clan_tag: str,
    period: Optional[str] = None,
    round: Optional[int] = None,
    view: Optional[str] = None,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    selected_period = period or legacy_routes._current_cwl_live_period()
    normalized = normalize_tag(clan_tag)
    if not legacy_routes._valid_period(selected_period):
        raise HTTPException(status_code=400, detail="period 必须为 YYYY-MM")
    _historical_cwl_allowed(context, selected_period)
    _season, teams = _configured_cwl_teams(context, db, selected_period)
    if normalized not in {item["clan_tag"] for item in teams}:
        raise HTTPException(status_code=404, detail="部落不在当前联盟联赛队伍范围内")
    result = legacy_routes._build_cwl_live_detail(
        db,
        normalized,
        selected_period,
        round=round,
        view=view,
        teams=teams,
    )
    result["alliance_id"] = alliance_id
    result["refresh"] = _page_refresh(
        db, context, normalized, ["cwl_live"], period=selected_period,
    )
    return result


@router.get("/alliances/{alliance_id}/cwl/check-in")
def alliance_cwl_check_in(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟本月联赛队伍的出刀点名；只读共享 Tag 缓存。"""
    period = legacy_routes._current_cwl_live_period()
    season, teams = _configured_cwl_teams(context, db, period)
    result = legacy_routes._build_cwl_check_in(db, period, teams)
    result.update({
        "alliance_id": alliance_id,
        "season_status": season.get("status") if season else None,
        "configured_team_count": len(teams),
        "empty_reason": "no_config" if not teams else None,
    })
    return result


@router.get("/alliances/{alliance_id}/cwl/assembly")
def alliance_cwl_assembly(
    alliance_id: int,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟本月联赛队伍的集结检查；只读共享 Tag 缓存。"""
    period = legacy_routes._current_cwl_live_period()
    season, teams = _configured_cwl_teams(context, db, period)
    result = legacy_routes._build_cwl_assembly(db, period, teams)
    result.update({
        "alliance_id": alliance_id,
        "season_status": season.get("status") if season else None,
        "configured_team_count": len(teams),
        "empty_reason": "no_config" if not teams else None,
    })
    return result


@router.get("/alliances/{alliance_id}/cwl/assembly/{clan_tag}")
def alliance_cwl_assembly_detail(
    alliance_id: int,
    clan_tag: str,
    context: AllianceContext = Depends(alliance_view_context),
    db: CoreDatabaseSession = Depends(get_core_db),
):
    """返回当前联盟本月指定联赛部落的集结详情。"""
    period = legacy_routes._current_cwl_live_period()
    _season, teams = _configured_cwl_teams(context, db, period)
    result = legacy_routes._build_cwl_assembly_detail(
        db, period, clan_tag, teams,
    )
    result["alliance_id"] = alliance_id
    return result
