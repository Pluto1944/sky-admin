"""Free-alliance lifecycle and on-demand asynchronous synchronization.

All mutations in this module are alliance-private.  Public COC facts remain
keyed by clan/player/war identifiers and synchronization is submitted through
the globally deduplicated M4 queue; no request handler calls an external API.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Mapping
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

from modules.coc_sync.official.mapper import normalize_tag
from modules.sync_queue.config import active_live_resource_types
from modules.sync_queue.planner import SyncPlanner
from modules.sync_queue.refresh_policy import (
    PROFILE_INTERVAL_SECONDS,
    cwl_page_interval_seconds,
    paid_current_war_interval_seconds,
)
from modules.sync_queue.repository import SyncQueueError, SyncQueueRepository
from shared.db.core import retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict, transaction_scope

from .operations import free_registration_policy
from .plans import plan_requires_expiry, plan_uses_on_demand_refresh


FREE_CATEGORIES = ("normal", "combat", "farm", "flat")
FREE_CATEGORY_LABELS = {
    "normal": "实战",
    "combat": "战营",
    "farm": "互刷",
    "flat": "偷矿",
}
INITIAL_RESOURCE_TYPES = ("clan_profile", "clan_members", "current_war")
PAGE_REFRESH_RESOURCE_TYPES = (*INITIAL_RESOURCE_TYPES, "cwl_live")
PAGE_REFRESH_TRIGGERS = ("manual", "page_open", "pull_down")
_TAG_RE = re.compile(r"^#[0289PYLQGRJCUV]{3,14}$")


class FreeAllianceError(RuntimeError):
    def __init__(self, message: str, *, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _one(conn, statement: str, parameters: Mapping[str, object] | None = None) -> dict | None:
    return row_to_dict(execute_sql(conn, statement, parameters).fetchone())


def _all(conn, statement: str, parameters: Mapping[str, object] | None = None) -> list[dict]:
    return [row_to_dict(row) for row in execute_sql(conn, statement, parameters).fetchall()]


def _now(value: datetime | None = None) -> datetime:
    result = value or datetime.now(timezone.utc)
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _iso(value: datetime | None = None) -> str:
    return _now(value).isoformat(timespec="seconds")


def _enabled() -> bool:
    raw = os.getenv(
        "ALLIANCE_FREE_ENABLED",
        os.getenv("M5_FREE_ALLIANCE_ENABLED", "false"),
    )
    return raw.strip().lower() in {
        "1", "true", "yes", "on",
    }


def _allowlist() -> set[str]:
    return {
        item.strip()
        for item in os.getenv("M5_FREE_ALLIANCE_OPENIDS", "").split(",")
        if item.strip()
    }


def free_alliance_capability(conn, openid: str) -> dict:
    """Return gray/public free registration capability without exposing allowlists."""
    user = _one(conn, "SELECT id FROM wechat_users WHERE openid = :openid", {"openid": openid})
    existing = None
    active_existing = None
    if user is not None:
        existing = _one(
            conn,
            """SELECT id, name, status FROM alliances
               WHERE created_by_user_id = :user_id AND plan_code = 'free'
                 AND creation_source = 'user'
               ORDER BY id DESC LIMIT 1""",
            {"user_id": user["id"]},
        )
        active_existing = _one(
            conn,
            """SELECT id FROM alliances
               WHERE created_by_user_id = :user_id AND plan_code = 'free' AND status = 'active'
                 AND creation_source = 'user'
               ORDER BY id DESC LIMIT 1""",
            {"user_id": user["id"]},
        )
    enabled = _enabled()
    policy = free_registration_policy(conn)
    internal_allowed = openid in _allowlist()
    public_allowed = policy["public_open"] and policy["has_capacity"]
    allowed = enabled and (internal_allowed or public_allowed or bool(
        active_existing is not None
    ))
    return {
        "enabled": enabled,
        "allowed": allowed,
        "mode": "internal" if internal_allowed else (
            "public" if policy["public_open"] else "closed"
        ),
        "unlimited": False,
        "public_open": policy["public_open"],
        "registration_limit": policy["limit"],
        "registration_remaining": policy["remaining"],
        "can_create": bool(
            allowed and user is not None and active_existing is None
        ),
        "existing_alliance_id": int(existing["id"]) if existing else None,
        "existing_status": existing["status"] if existing else None,
    }


def _clean_name(value: str | None) -> str:
    name = (value or "我的部落").strip()
    if not name:
        name = "我的部落"
    if len(name) > 30:
        raise FreeAllianceError("联盟名称不能超过 30 个字符", status_code=422)
    return name


def _tag(value: str) -> str:
    normalized = normalize_tag(value.replace("O", "0").replace("o", "0"))
    if not normalized or not _TAG_RE.fullmatch(normalized):
        raise FreeAllianceError("请输入有效的部落标签", status_code=422)
    return normalized


def _category(value: str) -> str:
    result = str(value or "").strip()
    if result not in FREE_CATEGORIES:
        raise FreeAllianceError("部落标签仅支持实战、战营、互刷或偷矿", status_code=422)
    return result


def _audit(
    conn,
    *,
    alliance_id: int,
    actor_user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: str | int | None,
    details: Mapping[str, object] | None,
    timestamp: str,
) -> None:
    execute_sql(
        conn,
        """INSERT INTO alliance_audit_events
           (event_key, alliance_id, actor_user_id, action, entity_type,
            entity_id, details_json, created_at)
           VALUES (:event_key, :alliance_id, :actor_user_id, :action, :entity_type,
                   :entity_id, :details_json, :created_at)""",
        {
            "event_key": f"m5-{action}-{uuid.uuid4().hex}",
            "alliance_id": alliance_id,
            "actor_user_id": actor_user_id,
            "action": action,
            "entity_type": entity_type,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "details_json": json.dumps(dict(details or {}), ensure_ascii=False, sort_keys=True),
            "created_at": timestamp,
        },
    )


def _free_member(
    conn,
    openid: str,
    alliance_id: int,
    *,
    leader_required: bool = False,
) -> dict:
    row = _one(
        conn,
        """SELECT users.id AS user_id, alliances.id, alliances.name,
                  alliances.status, alliances.plan_code, members.role
           FROM wechat_users AS users
           JOIN alliance_members AS members
             ON members.user_id = users.id AND members.status = 'active'
           JOIN alliances ON alliances.id = members.alliance_id
           WHERE users.openid = :openid AND alliances.id = :alliance_id""",
        {"openid": openid, "alliance_id": int(alliance_id)},
    )
    if row is None:
        raise FreeAllianceError("联盟不存在或当前用户无权访问", status_code=404)
    if row["plan_code"] != "free":
        raise FreeAllianceError("该操作仅适用于免费联盟", status_code=409)
    if row["status"] != "active":
        raise FreeAllianceError("联盟已停用", status_code=409)
    if leader_required and row["role"] != "leader":
        raise FreeAllianceError("只有联盟首领可以执行此操作", status_code=403)
    return row


def _on_demand_member(
    conn,
    openid: str,
    alliance_id: int,
) -> dict:
    row = _one(
        conn,
        """SELECT users.id AS user_id, alliances.id, alliances.name,
                  alliances.status, alliances.plan_code, members.role
           FROM wechat_users AS users
           JOIN alliance_members AS members
             ON members.user_id = users.id AND members.status = 'active'
           JOIN alliances ON alliances.id = members.alliance_id
           WHERE users.openid = :openid AND alliances.id = :alliance_id""",
        {"openid": openid, "alliance_id": int(alliance_id)},
    )
    if row is None:
        raise FreeAllianceError("联盟不存在或当前用户无权访问", status_code=404)
    if not plan_uses_on_demand_refresh(row["plan_code"]):
        raise FreeAllianceError("当前套餐使用自动刷新，无需手动提交", status_code=409)
    if row["status"] != "active":
        raise FreeAllianceError("联盟已停用", status_code=409)
    if plan_requires_expiry(row["plan_code"]):
        grant = _one(
            conn,
            """SELECT status, expires_at FROM alliance_plan_grants
               WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 1""",
            {"alliance_id": int(alliance_id)},
        )
        expiry = _parse_time(grant["expires_at"]) if grant else None
        if grant is not None and (
            grant["status"] != "active"
            or (expiry is not None and expiry <= _now())
        ):
            raise FreeAllianceError("会员权益已到期，请先续期", status_code=409)
    return row


def _owner(conn, openid: str, alliance_id: int) -> dict:
    return _free_member(conn, openid, alliance_id, leader_required=True)


@retry_postgres_deadlock
def create_free_alliance(
    conn,
    openid: str,
    *,
    name: str | None = None,
    now: datetime | None = None,
) -> int:
    capability = free_alliance_capability(conn, openid)
    if not capability["allowed"]:
        raise FreeAllianceError("免费联盟注册暂未开放或当前名额已满", status_code=403)
    if not capability["can_create"]:
        raise FreeAllianceError("每个用户只能创建一个有效的免费联盟", status_code=409)
    user = _one(conn, "SELECT id FROM wechat_users WHERE openid = :openid", {"openid": openid})
    if user is None:
        raise FreeAllianceError("微信账号不存在，请重新登录", status_code=401)
    plan = _one(
        conn,
        "SELECT 1 FROM alliance_plans WHERE plan_code='free' AND status='active'",
    )
    if plan is None:
        raise FreeAllianceError("免费套餐尚未初始化", status_code=503)
    timestamp = _iso(now)
    display_name = _clean_name(name)
    with transaction_scope(conn, write=True):
        try:
            inserted = _one(
                conn,
                """INSERT INTO alliances
                   (alliance_key, name, status, plan_code, creation_source,
                    created_by_user_id, created_at, updated_at)
                   VALUES (:alliance_key, :name, 'active', 'free', 'user',
                           :user_id, :created_at, :updated_at)
                   RETURNING id""",
                {
                    "alliance_key": f"free-{uuid.uuid4().hex}",
                    "name": display_name,
                    "user_id": user["id"],
                    "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
        except (sqlite3.IntegrityError, SQLAlchemyIntegrityError) as exc:
            constraint_name = getattr(
                getattr(getattr(exc, "orig", None), "diag", None),
                "constraint_name", None,
            )
            if (
                "alliances.created_by_user_id" in str(exc)
                or constraint_name == "idx_alliances_one_active_user_free"
            ):
                raise FreeAllianceError(
                    "每个用户只能创建一个有效的免费联盟", status_code=409,
                ) from exc
            raise
        alliance_id = int(inserted["id"])
        execute_sql(
            conn,
            """INSERT INTO alliance_members
               (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
               VALUES (:alliance_id, :user_id, 'leader', 'active',
                       :joined_at, :created_at, :updated_at)""",
            {
                "alliance_id": alliance_id, "user_id": user["id"],
                "joined_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
            },
        )
        execute_sql(
            conn, "UPDATE alliance_visits SET is_default=0 WHERE user_id=:user_id",
            {"user_id": user["id"]},
        )
        execute_sql(
            conn,
            """INSERT INTO alliance_visits
               (alliance_id, user_id, is_default, first_visited_at, last_visited_at)
               VALUES (:alliance_id, :user_id, 1, :first_visited_at, :last_visited_at)""",
            {
                "alliance_id": alliance_id, "user_id": user["id"],
                "first_visited_at": timestamp, "last_visited_at": timestamp,
            },
        )
        _audit(
            conn, alliance_id=alliance_id, actor_user_id=int(user["id"]),
            action="free_alliance_created", entity_type="alliance",
            entity_id=alliance_id, details={"name": display_name}, timestamp=timestamp,
        )
    return alliance_id


@retry_postgres_deadlock
def rename_free_alliance(
    conn,
    openid: str,
    alliance_id: int,
    name: str,
    *,
    now: datetime | None = None,
) -> None:
    owner = _owner(conn, openid, alliance_id)
    display_name = _clean_name(name)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliances SET name=:name, updated_at=:updated_at WHERE id=:id",
            {"name": display_name, "updated_at": timestamp, "id": alliance_id},
        )
        _audit(
            conn, alliance_id=alliance_id, actor_user_id=int(owner["user_id"]),
            action="free_alliance_renamed", entity_type="alliance",
            entity_id=alliance_id,
            details={"before": owner["name"], "after": display_name},
            timestamp=timestamp,
        )


@retry_postgres_deadlock
def subscribe_free_clan(
    conn,
    openid: str,
    alliance_id: int,
    *,
    clan_tag: str,
    category: str,
    clan_name: str | None = None,
    now: datetime | None = None,
) -> dict:
    owner = _owner(conn, openid, alliance_id)
    tag = _tag(clan_tag)
    selected_category = _category(category)
    timestamp = _iso(now)
    existing = _one(
        conn,
        """SELECT * FROM alliance_clans
           WHERE alliance_id=:alliance_id AND status='active' ORDER BY id LIMIT 1""",
        {"alliance_id": alliance_id},
    )
    if existing is not None and normalize_tag(existing["clan_tag"]) != tag:
        raise FreeAllianceError(
            "免费联盟暂不支持直接更换部落，请停用当前联盟后重新创建",
            status_code=409,
        )
    profile = _one(
        conn, "SELECT clan_name FROM clan_profile_cache WHERE clan_tag=:clan_tag",
        {"clan_tag": tag},
    )
    display_name = (clan_name or "").strip() or (
        profile["clan_name"] if profile and profile["clan_name"] else tag
    )
    if len(display_name) > 40:
        raise FreeAllianceError("部落名称不能超过 40 个字符", status_code=422)

    with transaction_scope(conn, write=True):
        if existing is None:
            previous = _one(
                conn,
                """SELECT clan_tag FROM alliance_clans
                   WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 1""",
                {"alliance_id": alliance_id},
            )
            if previous is not None and normalize_tag(previous["clan_tag"]) != tag:
                raise FreeAllianceError("免费联盟更换部落规则尚未开放", status_code=409)
            execute_sql(
                conn,
                """INSERT INTO alliance_clans
                   (alliance_id, clan_tag, clan_name, category, sort_order, status,
                    verification_status, source, created_at, updated_at)
                   VALUES (:alliance_id, :clan_tag, :clan_name, :category, 0,
                           'active', 'unverified', 'manual', :created_at, :updated_at)
                   ON CONFLICT(alliance_id, clan_tag) DO UPDATE SET
                       clan_name=excluded.clan_name, category=excluded.category,
                       status='active', verification_status='unverified',
                       verified_by_user_id=NULL, verified_at=NULL,
                       updated_at=excluded.updated_at""",
                {
                    "alliance_id": alliance_id, "clan_tag": tag, "clan_name": display_name,
                    "category": selected_category, "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
            action = "free_clan_subscribed"
        else:
            execute_sql(
                conn,
                """UPDATE alliance_clans
                   SET clan_name=:clan_name, category=:category, updated_at=:updated_at
                   WHERE id=:id""",
                {
                    "clan_name": display_name, "category": selected_category,
                    "updated_at": timestamp, "id": existing["id"],
                },
            )
            action = "free_clan_updated"
        _audit(
            conn, alliance_id=alliance_id, actor_user_id=int(owner["user_id"]),
            action=action, entity_type="alliance_clan", entity_id=tag,
            details={
                "clan_tag": tag,
                "clan_name": display_name,
                "category": selected_category,
            },
            timestamp=timestamp,
        )
    return {
        "clan_tag": tag,
        "clan_name": display_name,
        "category": selected_category,
        "category_label": FREE_CATEGORY_LABELS[selected_category],
        "verification_status": "unverified",
    }


@retry_postgres_deadlock
def archive_free_alliance(
    conn,
    openid: str,
    alliance_id: int,
    *,
    now: datetime | None = None,
) -> None:
    owner = _owner(conn, openid, alliance_id)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        _audit(
            conn, alliance_id=alliance_id, actor_user_id=int(owner["user_id"]),
            action="free_alliance_archived", entity_type="alliance",
            entity_id=alliance_id, details={"name": owner["name"]}, timestamp=timestamp,
        )
        execute_sql(
            conn,
            """UPDATE alliance_clans SET status='inactive', updated_at=:updated_at
               WHERE alliance_id=:alliance_id AND status='active'""",
            {"updated_at": timestamp, "alliance_id": alliance_id},
        )
        execute_sql(
            conn,
            """UPDATE alliance_members SET status='left', updated_at=:updated_at
               WHERE alliance_id=:alliance_id AND status='active'""",
            {"updated_at": timestamp, "alliance_id": alliance_id},
        )
        execute_sql(
            conn, "UPDATE alliance_visits SET is_default=0 WHERE alliance_id=:alliance_id",
            {"alliance_id": alliance_id},
        )
        replacement = _one(
            conn,
            """SELECT visits.alliance_id
               FROM alliance_visits AS visits
               JOIN alliances ON alliances.id=visits.alliance_id AND alliances.status='active'
               JOIN alliance_members AS members
                 ON members.alliance_id=visits.alliance_id
                AND members.user_id=:user_id AND members.status='active'
               WHERE visits.user_id=:user_id AND visits.alliance_id != :alliance_id
               ORDER BY visits.last_visited_at DESC LIMIT 1""",
            {"user_id": owner["user_id"], "alliance_id": alliance_id},
        )
        if replacement is not None:
            execute_sql(
                conn,
                """UPDATE alliance_visits SET is_default=1
                   WHERE user_id=:user_id AND alliance_id=:alliance_id""",
                {"user_id": owner["user_id"], "alliance_id": replacement["alliance_id"]},
            )
        execute_sql(
            conn,
            "UPDATE alliances SET status='archived', updated_at=:updated_at WHERE id=:id",
            {"updated_at": timestamp, "id": alliance_id},
        )


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value)
    for fmt in ("%Y%m%dT%H%M%S.%fZ", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return _now(parsed)


def _cache_time(conn, resource_type: str, clan_tag: str) -> str | None:
    if resource_type == "clan_profile":
        row = _one(
            conn,
            "SELECT updated_at FROM clan_profile_cache WHERE clan_tag=:clan_tag AND data_json IS NOT NULL",
            {"clan_tag": clan_tag},
        )
    elif resource_type == "clan_members":
        row = _one(
            conn, "SELECT MAX(last_synced_at) AS updated_at FROM accounts WHERE clan_tag=:clan_tag",
            {"clan_tag": clan_tag},
        )
    else:
        row = _one(
            conn,
            "SELECT updated_at FROM current_war_cache WHERE clan_tag=:clan_tag AND data_json IS NOT NULL",
            {"clan_tag": clan_tag},
        )
    return row["updated_at"] if row and row["updated_at"] else None


def _resource_cache_time(
    conn,
    resource_type: str,
    resource_key: str,
) -> str | None:
    if resource_type != "cwl_live":
        return _cache_time(conn, resource_type, resource_key)
    period, separator, raw_tag = resource_key.partition(":")
    tag = normalize_tag(raw_tag)
    if not separator or not tag:
        return None
    row = _one(
        conn,
        """SELECT updated_at FROM cwl_live_group_cache
           WHERE period=:period AND clan_tag=:clan_tag AND data_json IS NOT NULL""",
        {"period": period, "clan_tag": tag},
    )
    return row["updated_at"] if row and row["updated_at"] else None


def _active_live_types(conn) -> tuple[str, ...]:
    configured = set(active_live_resource_types())
    configured.update(
        row["resource_type"]
        for row in _all(
            conn,
            "SELECT DISTINCT resource_type FROM sync_targets WHERE planning_mode='live'"
        )
    )
    return tuple(
        item for item in ("clan_profile", "clan_members", "current_war", "cwl_live")
        if item in configured
    )


@retry_postgres_deadlock
def reconcile_sync_targets(
    conn,
    *,
    transaction: Callable[..., AbstractContextManager],
    now: datetime | None = None,
) -> dict:
    return SyncPlanner(conn, transaction).reconcile_targets(
        now=_now(now),
        live_resource_types=_active_live_types(conn),
    )


def _initial_cache_fresh(
    conn,
    resource_type: str,
    clan_tag: str,
    current: datetime,
) -> bool:
    updated = _parse_time(_cache_time(conn, resource_type, clan_tag))
    if updated is None:
        return False
    max_age = 10 * 60 if resource_type == "current_war" else 6 * 60 * 60
    return updated >= current - timedelta(seconds=max_age)


def _queue_response(value: Mapping[str, object]) -> dict:
    task = value.get("task")
    safe = {key: item for key, item in value.items() if key != "task"}
    if isinstance(task, Mapping):
        safe.update({
            "task_id": int(task["id"]) if task.get("id") is not None else None,
            "task_status": task.get("status"),
            "task_created_at": task.get("created_at"),
        })
    return safe


def _page_refresh_resource_key(
    resource_type: str,
    clan_tag: str,
    period: str | None,
) -> str:
    return f"{period}:{clan_tag}" if resource_type == "cwl_live" else clan_tag


def _cwl_cooldown(conn, period: str, clan_tag: str) -> int:
    return cwl_page_interval_seconds(conn, period, clan_tag)


def _page_refresh_cooldown(
    conn,
    resource_type: str,
    clan_tag: str,
    period: str | None,
    current: datetime,
) -> int:
    if resource_type == "current_war":
        return _war_cooldown(conn, clan_tag, current)
    if resource_type == "cwl_live" and period:
        return _cwl_cooldown(conn, period, clan_tag)
    return PROFILE_INTERVAL_SECONDS


def _validate_page_refresh_scope(
    conn,
    alliance_id: int,
    clan_tag: str,
    resource_types: Iterable[str],
    period: str | None,
) -> tuple[str, tuple[str, ...], str | None]:
    alliance = _one(
        conn, "SELECT plan_code, status FROM alliances WHERE id=:alliance_id",
        {"alliance_id": int(alliance_id)},
    )
    if alliance is None or alliance["status"] != "active":
        raise FreeAllianceError("联盟不存在或已停用", status_code=404)
    if not plan_uses_on_demand_refresh(alliance["plan_code"]):
        raise FreeAllianceError("页面主动刷新仅适用于免费版和普通会员", status_code=409)
    if plan_requires_expiry(alliance["plan_code"]):
        grant = _one(
            conn,
            """SELECT status, expires_at FROM alliance_plan_grants
               WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 1""",
            {"alliance_id": int(alliance_id)},
        )
        expiry = _parse_time(grant["expires_at"]) if grant else None
        if grant is not None and (
            grant["status"] != "active"
            or (expiry is not None and expiry <= _now())
        ):
            raise FreeAllianceError("会员权益已到期，请先续期", status_code=409)

    tag = _tag(clan_tag)
    selected = tuple(dict.fromkeys(str(item) for item in resource_types))
    if not selected or any(item not in PAGE_REFRESH_RESOURCE_TYPES for item in selected):
        raise FreeAllianceError("不支持的刷新资源类型", status_code=422)
    has_cwl = "cwl_live" in selected
    if has_cwl and len(selected) != 1:
        raise FreeAllianceError("联赛实况需要单独提交刷新", status_code=422)
    if has_cwl:
        current_period = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        if period != current_period:
            raise FreeAllianceError("仅支持刷新当前月份的联赛实况", status_code=409)
        season = _one(
            conn,
            """SELECT seasons.status FROM alliance_cwl_teams AS teams
               JOIN alliance_cwl_seasons AS seasons ON seasons.id=teams.season_id
               WHERE seasons.alliance_id=:alliance_id AND seasons.period=:period
                 AND teams.clan_tag=:clan_tag AND seasons.status IN ('active','frozen')""",
            {"alliance_id": int(alliance_id), "period": period, "clan_tag": tag},
        )
        if season is None:
            raise FreeAllianceError("部落不在当前联盟的活跃联赛队伍中", status_code=404)
        return tag, selected, period

    if period:
        raise FreeAllianceError("该刷新资源不接受 period", status_code=422)
    subscribed = _one(
        conn,
        """SELECT 1 FROM alliance_clans
           WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag AND status='active'""",
        {"alliance_id": int(alliance_id), "clan_tag": tag},
    )
    if subscribed is None:
        raise FreeAllianceError("部落不在当前联盟订阅范围内", status_code=404)
    return tag, selected, None


@retry_postgres_deadlock
def request_page_refresh(
    conn,
    alliance_id: int,
    clan_tag: str,
    *,
    transaction: Callable[..., AbstractContextManager],
    resource_types: Iterable[str],
    period: str | None = None,
    actor_user_id: int | None = None,
    access_kind: str = "visitor",
    trigger: str = "manual",
    now: datetime | None = None,
) -> list[dict]:
    """Queue refreshes authorized by an already-resolved read context.

    Callers must resolve the same alliance view context used by page GETs.  This
    service then enforces on-demand-plan and resource scope without requiring an
    alliance membership, so valid share visitors use the same public queue.
    """
    tag, selected, selected_period = _validate_page_refresh_scope(
        conn, alliance_id, clan_tag, resource_types, period,
    )
    selected_trigger = str(trigger or "manual")
    if selected_trigger not in PAGE_REFRESH_TRIGGERS:
        raise FreeAllianceError("不支持的页面刷新触发方式", status_code=422)
    current = _now(now)
    reconcile_sync_targets(conn, transaction=transaction, now=current)
    queue = SyncQueueRepository(conn, transaction)
    results = []
    for resource_type in selected:
        resource_key = _page_refresh_resource_key(
            resource_type, tag, selected_period,
        )
        cooldown = _page_refresh_cooldown(
            conn, resource_type, tag, selected_period, current,
        )
        try:
            queued = queue.enqueue_interactive_task(
                resource_type,
                resource_key,
                cooldown_seconds=cooldown,
                now=current,
                payload={
                    "alliance_id": int(alliance_id),
                    "actor_user_id": actor_user_id,
                    "access_kind": access_kind,
                    "trigger": selected_trigger,
                },
            )
        except SyncQueueError as exc:
            queued = {
                "accepted": False,
                "reason": "planner_pending",
                "message": str(exc),
            }
        safe = _queue_response(queued)
        task_created = _parse_time(safe.get("task_created_at"))
        safe["next_allowed_at"] = _iso(task_created + timedelta(seconds=cooldown)) if task_created else None
        results.append({
            "resource_type": resource_type,
            "resource_key": resource_key,
            "cooldown_seconds": cooldown,
            **safe,
        })

    timestamp = _iso(current)
    with transaction_scope(conn, write=True):
        _audit(
            conn,
            alliance_id=int(alliance_id),
            actor_user_id=actor_user_id if actor_user_id else None,
            action="page_refresh_requested",
            entity_type="alliance_clan",
            entity_id=tag,
            details={
                "access_kind": access_kind,
                "trigger": selected_trigger,
                "period": selected_period,
                "resource_types": list(selected),
                "results": [
                    {
                        "resource_type": item["resource_type"],
                        "accepted": item["accepted"],
                        "reason": item["reason"],
                    }
                    for item in results
                ],
            },
            timestamp=timestamp,
        )
    return results


def page_refresh_status(
    conn,
    alliance_id: int,
    clan_tag: str,
    *,
    resource_types: Iterable[str],
    period: str | None = None,
    now: datetime | None = None,
) -> dict:
    """Return button state for resources already validated by a page context."""
    try:
        tag, selected, selected_period = _validate_page_refresh_scope(
            conn, alliance_id, clan_tag, resource_types, period,
        )
    except FreeAllianceError:
        return {"allowed": False, "resources": []}
    current = _now(now)
    resources = []
    for resource_type in selected:
        resource_key = _page_refresh_resource_key(resource_type, tag, selected_period)
        cooldown = _page_refresh_cooldown(
            conn, resource_type, tag, selected_period, current,
        )
        target = _one(
            conn,
            """SELECT id, planning_mode FROM sync_targets
               WHERE resource_type=:resource_type AND resource_key=:resource_key
                 AND status='active'""",
            {"resource_type": resource_type, "resource_key": resource_key},
        )
        task = None
        if target is not None:
            task = _one(
                conn,
                """SELECT id, status, created_at, updated_at, finished_at, last_error
                   FROM sync_tasks WHERE target_id=:target_id AND mode='live'
                   ORDER BY created_at DESC, id DESC LIMIT 1""",
                {"target_id": target["id"]},
            )
        task_status = task["status"] if task else None
        created = _parse_time(task["created_at"]) if task else None
        next_allowed = created + timedelta(seconds=cooldown) if created else None
        open_task = task_status in {"pending", "running", "retry_wait"}
        cooling = bool(next_allowed and next_allowed > current)
        resources.append({
            "resource_type": resource_type,
            "resource_key": resource_key,
            "state": task_status if open_task else (
                "failed" if task_status in {"failed", "dead"} else "ready"
            ),
            "cache_updated_at": _resource_cache_time(conn, resource_type, resource_key),
            "task_id": int(task["id"]) if task else None,
            "task_status": task_status,
            "task_updated_at": task["updated_at"] if task else None,
            "cooldown_seconds": cooldown,
            "next_allowed_at": _iso(next_allowed) if cooling else None,
            "can_request": bool(
                target is not None
                and target["planning_mode"] == "live"
                and not open_task
                and not cooling
            ),
            "error": task["last_error"] if task_status in {"failed", "dead"} else None,
        })
    return {"allowed": True, "resources": resources}


def enqueue_initialization(
    conn,
    *,
    transaction: Callable[..., AbstractContextManager],
    alliance_id: int,
    clan_tag: str,
    actor_user_id: int,
    now: datetime | None = None,
) -> list[dict]:
    current = _now(now)
    reconcile_sync_targets(conn, transaction=transaction, now=current)
    queue = SyncQueueRepository(conn, transaction)
    results = []
    for resource_type in INITIAL_RESOURCE_TYPES:
        if _initial_cache_fresh(conn, resource_type, clan_tag, current):
            results.append({"resource_type": resource_type, "accepted": False, "reason": "cache_fresh"})
            continue
        try:
            queued = queue.enqueue_interactive_task(
                resource_type,
                clan_tag,
                cooldown_seconds=60,
                now=current,
                payload={"alliance_id": alliance_id, "actor_user_id": actor_user_id, "trigger": "initialization"},
            )
        except SyncQueueError as exc:
            queued = {"accepted": False, "reason": "planner_pending", "message": str(exc)}
        results.append({"resource_type": resource_type, **_queue_response(queued)})
    return results


def _war_cooldown(conn, clan_tag: str, current: datetime) -> int:
    row = _one(
        conn, "SELECT * FROM current_war_cache WHERE clan_tag=:clan_tag",
        {"clan_tag": clan_tag},
    )
    return paid_current_war_interval_seconds(row, current)


@retry_postgres_deadlock
def request_manual_refresh(
    conn,
    openid: str,
    alliance_id: int,
    clan_tag: str,
    *,
    transaction: Callable[..., AbstractContextManager],
    resource_types: Iterable[str] = ("current_war",),
    now: datetime | None = None,
) -> list[dict]:
    member = _on_demand_member(conn, openid, alliance_id)
    tag = _tag(clan_tag)
    subscribed = _one(
        conn,
        """SELECT 1 FROM alliance_clans
           WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag AND status='active'""",
        {"alliance_id": alliance_id, "clan_tag": tag},
    )
    if subscribed is None:
        raise FreeAllianceError("部落不在当前联盟订阅范围内", status_code=404)
    selected = tuple(dict.fromkeys(str(item) for item in resource_types))
    if not selected or any(item not in INITIAL_RESOURCE_TYPES for item in selected):
        raise FreeAllianceError("不支持的刷新资源类型", status_code=422)
    current = _now(now)
    reconcile_sync_targets(conn, transaction=transaction, now=current)
    queue = SyncQueueRepository(conn, transaction)
    results = []
    for resource_type in selected:
        cooldown = (
            _war_cooldown(conn, tag, current)
            if resource_type == "current_war" else PROFILE_INTERVAL_SECONDS
        )
        try:
            queued = queue.enqueue_interactive_task(
                resource_type, tag, cooldown_seconds=cooldown, now=current,
                payload={"alliance_id": alliance_id, "actor_user_id": int(member["user_id"]), "trigger": "manual"},
            )
        except SyncQueueError as exc:
            queued = {"accepted": False, "reason": "planner_pending", "message": str(exc)}
        results.append({
            "resource_type": resource_type,
            "cooldown_seconds": cooldown,
            **_queue_response(queued),
        })
    timestamp = _iso(current)
    with transaction_scope(conn, write=True):
        _audit(
            conn, alliance_id=alliance_id, actor_user_id=int(member["user_id"]),
            action="manual_refresh_requested", entity_type="alliance_clan",
            entity_id=tag,
            details={
                "resource_types": list(selected),
                "results": [
                    {"resource_type": item["resource_type"], "accepted": item["accepted"], "reason": item["reason"]}
                    for item in results
                ],
            },
            timestamp=timestamp,
        )
    return results


def subscription_status(
    conn,
    alliance_id: int,
    clan_tag: str,
) -> list[dict]:
    tag = _tag(clan_tag)
    result = []
    for resource_type in INITIAL_RESOURCE_TYPES:
        target = _one(
            conn,
            """SELECT id, planning_mode, priority, next_due_at
               FROM sync_targets WHERE resource_type=:resource_type AND resource_key=:resource_key""",
            {"resource_type": resource_type, "resource_key": tag},
        )
        task = None
        if target is not None:
            task = _one(
                conn,
                """SELECT id, status, created_at, updated_at, finished_at, last_error
                   FROM sync_tasks WHERE target_id=:target_id AND mode='live'
                   ORDER BY id DESC LIMIT 1""",
                {"target_id": target["id"]},
            )
        cache_updated_at = _cache_time(conn, resource_type, tag)
        task_status = task["status"] if task else None
        if task_status in {"pending", "running", "retry_wait"}:
            state = task_status
        elif cache_updated_at:
            state = "partial" if task_status in {"failed", "dead"} else "ready"
        elif task_status in {"failed", "dead"}:
            state = "failed"
        else:
            state = "pending"
        result.append({
            "resource_type": resource_type,
            "state": state,
            "cache_updated_at": cache_updated_at,
            "target_mode": target["planning_mode"] if target else None,
            "target_priority": target["priority"] if target else None,
            "next_due_at": target["next_due_at"] if target else None,
            "task_id": int(task["id"]) if task else None,
            "task_status": task_status,
            "task_updated_at": task["updated_at"] if task else None,
            "error": task["last_error"] if task_status in {"failed", "dead"} else None,
        })
    return result
