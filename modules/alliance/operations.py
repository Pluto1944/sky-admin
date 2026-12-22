"""M6-M9 alliance membership, sharing, manual verification and plan operations.

The first production version deliberately does not implement self-service clan
verification.  A platform operator verifies a clan manually; the user-facing
button remains an informational entry point.  Public COC facts are never
deleted by lifecycle operations in this module.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
import re
from contextlib import AbstractContextManager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping

from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

from modules.coc_sync.official.mapper import normalize_tag
from shared.db.core import retry_postgres_deadlock
from shared.db.sql import execute_sql, row_to_dict, transaction_scope

from .plans import (
    ACTIVE_PLAN_CODES,
    TIME_LIMITED_PLAN_SQL,
    plan_allows_user_management,
    plan_requires_expiry,
)


_TAG_RE = re.compile(r"^#[0289PYLQGRJCUV]{3,14}$")
_CATEGORIES = {"normal", "combat", "farm", "flat"}


class AllianceOperationError(RuntimeError):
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


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _effective_grant_status(status: object, expires_at: object, *, now: datetime | None = None) -> str | None:
    """Return the displayed grant state without relying on a database date dialect."""
    if status is None:
        return None
    current = _now(now)
    expiry = _parse_time(expires_at)
    if status == "active" and expiry is not None and expiry <= current:
        return "grace" if expiry > current - timedelta(days=7) else "expired"
    return str(status)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _clan_tag(value: str) -> str:
    tag = normalize_tag(str(value or "").replace("O", "0").replace("o", "0"))
    if not tag or not _TAG_RE.fullmatch(tag):
        raise AllianceOperationError("请输入有效的部落标签", status_code=422)
    return tag


def _user(conn, openid: str) -> dict:
    row = _one(conn, "SELECT * FROM wechat_users WHERE openid=:openid", {"openid": openid})
    if row is None:
        raise AllianceOperationError("微信账号不存在，请重新登录", status_code=401)
    return row


def _member(
    conn,
    openid: str,
    alliance_id: int,
    *,
    roles: set[str] | None = None,
) -> dict:
    row = _one(
        conn,
        """SELECT users.id AS user_id, members.id AS member_id, members.role,
                  members.status AS member_status, alliances.name,
                  alliances.status AS alliance_status, alliances.plan_code
           FROM wechat_users AS users
           JOIN alliance_members AS members ON members.user_id=users.id
           JOIN alliances ON alliances.id=members.alliance_id
           WHERE users.openid=:openid AND alliances.id=:alliance_id""",
        {"openid": openid, "alliance_id": int(alliance_id)},
    )
    if row is None or row["member_status"] != "active" or row["alliance_status"] != "active":
        raise AllianceOperationError("联盟不存在或当前用户无权访问", status_code=404)
    if roles and row["role"] not in roles:
        raise AllianceOperationError("当前联盟角色没有此操作权限", status_code=403)
    return row


def _alliance_audit(
    conn: Any,
    *,
    alliance_id: int,
    actor_user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: object = None,
    details: Mapping[str, object] | None = None,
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
            "event_key": f"ops-{action}-{uuid.uuid4().hex}",
            "alliance_id": int(alliance_id), "actor_user_id": actor_user_id,
            "action": action, "entity_type": entity_type,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "details_json": _json(dict(details or {})), "created_at": timestamp,
        },
    )


def _platform_audit(
    conn: Any,
    *,
    actor_user_id: int | None,
    action: str,
    entity_type: str,
    entity_id: object = None,
    details: Mapping[str, object] | None = None,
    timestamp: str,
) -> None:
    execute_sql(
        conn,
        """INSERT INTO platform_audit_events
           (event_key, actor_user_id, action, entity_type, entity_id,
            details_json, created_at)
           VALUES (:event_key, :actor_user_id, :action, :entity_type, :entity_id,
                   :details_json, :created_at)""",
        {
            "event_key": f"platform-{action}-{uuid.uuid4().hex}",
            "actor_user_id": actor_user_id, "action": action,
            "entity_type": entity_type,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "details_json": _json(dict(details or {})), "created_at": timestamp,
        },
    )


def platform_admin_capability(conn, openid: str) -> dict:
    row = _one(
        conn,
        """SELECT users.id,
                  CASE WHEN admins.status='active' THEN 1 ELSE 0 END AS db_admin
           FROM wechat_users AS users
           LEFT JOIN platform_admins AS admins ON admins.user_id=users.id
           WHERE users.openid=:openid""",
        {"openid": openid},
    )
    allowed = bool(row and row["db_admin"])
    return {"allowed": allowed}


def require_platform_admin(conn, openid: str) -> dict:
    user = _user(conn, openid)
    if not platform_admin_capability(conn, openid)["allowed"]:
        raise AllianceOperationError("仅平台管理员可以执行此操作", status_code=403)
    return user


@retry_postgres_deadlock
def create_platform_alliance(
    conn,
    openid: str,
    name: str,
    *,
    now: datetime | None = None,
) -> dict:
    """在超级管理入口创建联盟；不受个人普通创建入口的一联盟限制。"""
    actor = require_platform_admin(conn, openid)
    display_name = str(name or "").strip()
    if not display_name:
        raise AllianceOperationError("联盟名称不能为空", status_code=422)
    if len(display_name) > 30:
        raise AllianceOperationError("联盟名称不能超过 30 个字符", status_code=422)
    if _one(
        conn,
        "SELECT 1 FROM alliance_plans WHERE plan_code='free' AND status='active'",
    ) is None:
        raise AllianceOperationError("免费套餐尚未初始化", status_code=503)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        inserted = _one(
            conn,
            """INSERT INTO alliances
               (alliance_key, name, status, plan_code, creation_source,
                created_by_user_id, created_at, updated_at)
               VALUES (:alliance_key, :name, 'active', 'free', 'platform',
                       :user_id, :created_at, :updated_at)
               RETURNING id""",
            {
                "alliance_key": f"platform-{uuid.uuid4().hex}", "name": display_name,
                "user_id": int(actor["id"]), "created_at": timestamp,
                "updated_at": timestamp,
            },
        )
        alliance_id = int(inserted["id"])
        execute_sql(
            conn,
            """INSERT INTO alliance_members
               (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
               VALUES (:alliance_id, :user_id, 'leader', 'active',
                       :joined_at, :created_at, :updated_at)""",
            {
                "alliance_id": alliance_id, "user_id": int(actor["id"]),
                "joined_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
            },
        )
        details = {"name": display_name, "plan_code": "free", "source": "platform"}
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action="alliance_created_by_platform", entity_type="alliance",
            entity_id=alliance_id, details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_created",
            entity_type="alliance", entity_id=alliance_id,
            details=details, timestamp=timestamp,
        )
    return {"alliance_id": alliance_id, "name": display_name, "plan_code": "free", "status": "active"}


def _setting(conn, key: str, default: object) -> object:
    row = row_to_dict(execute_sql(
        conn,
        "SELECT value_json FROM platform_settings WHERE setting_key=:setting_key",
        {"setting_key": key},
    ).fetchone())
    if row is None:
        return default
    try:
        return json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        return default


def free_registration_policy(conn) -> dict:
    enabled = bool(_setting(conn, "free_registration_enabled", False))
    try:
        limit = max(0, min(10000, int(_setting(conn, "free_registration_limit", 20))))
    except (TypeError, ValueError):
        limit = 20
    active_row = row_to_dict(execute_sql(
        conn,
        """SELECT COUNT(*) AS active_count FROM alliances
           WHERE plan_code='free' AND status='active' AND creation_source='user'"""
    ).fetchone())
    active = int(active_row["active_count"])
    return {
        "public_open": enabled,
        "limit": limit,
        "active": active,
        "remaining": max(0, limit - active),
        "has_capacity": active < limit,
    }


@retry_postgres_deadlock
def update_platform_settings(
    conn,
    openid: str,
    *,
    free_registration_enabled: bool,
    free_registration_limit: int,
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    limit = int(free_registration_limit)
    if limit < 0 or limit > 10000:
        raise AllianceOperationError("免费联盟配额必须在 0 到 10000 之间", status_code=422)
    timestamp = _iso(now)
    values = {
        "free_registration_enabled": bool(free_registration_enabled),
        "free_registration_limit": limit,
    }
    with transaction_scope(conn, write=True):
        for key, value in values.items():
            execute_sql(
                conn,
                """INSERT INTO platform_settings
                   (setting_key, value_json, updated_by_user_id, updated_at)
                   VALUES (:setting_key, :value_json, :user_id, :updated_at)
                   ON CONFLICT(setting_key) DO UPDATE SET
                       value_json=excluded.value_json,
                       updated_by_user_id=excluded.updated_by_user_id,
                       updated_at=excluded.updated_at""",
                {
                    "setting_key": key, "value_json": _json(value),
                    "user_id": actor["id"], "updated_at": timestamp,
                },
            )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="platform_settings_updated",
            entity_type="platform_settings", details=values, timestamp=timestamp,
        )
    return free_registration_policy(conn)


def verification_entry(conn, openid: str, alliance_id: int) -> dict:
    context = _member(conn, openid, alliance_id)
    clans = _all(
        conn,
        """SELECT clan_tag, clan_name, verification_status, verified_at
           FROM alliance_clans WHERE alliance_id=:alliance_id AND status='active'
           ORDER BY sort_order, id""",
        {"alliance_id": alliance_id},
    )
    return {
        "mode": "manual",
        "self_service_available": False,
        "can_manage": context["role"] in {"admin", "leader"},
        "message": "认证暂由后台人工处理，请联系作者微信 pluto1944606",
        "clans": clans,
    }


@retry_postgres_deadlock
def rename_alliance(
    conn,
    openid: str,
    alliance_id: int,
    name: str,
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"leader"})
    display_name = str(name or "").strip()
    if not display_name:
        raise AllianceOperationError("联盟名称不能为空", status_code=422)
    if len(display_name) > 30:
        raise AllianceOperationError("联盟名称不能超过 30 个字符", status_code=422)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliances SET name=:name, updated_at=:updated_at WHERE id=:id",
            {"name": display_name, "updated_at": timestamp, "id": int(alliance_id)},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_renamed", entity_type="alliance", entity_id=int(alliance_id),
            details={"before": actor["name"], "after": display_name}, timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "name": display_name}


def _managed_clan_actor(
    conn,
    openid: str,
    alliance_id: int,
    *,
    platform: bool = False,
    leader_required: bool = False,
    now: datetime | None = None,
) -> Mapping[str, object]:
    if platform:
        user = require_platform_admin(conn, openid)
        alliance = _one(
            conn, "SELECT name, status, plan_code FROM alliances WHERE id=:id",
            {"id": int(alliance_id)},
        )
        if alliance is None or alliance["status"] == "archived":
            raise AllianceOperationError("联盟不存在", status_code=404)
        if alliance["status"] != "active":
            raise AllianceOperationError("请先恢复联盟，再管理部落", status_code=409)
        return {
            "user_id": int(user["id"]), "role": "platform_admin",
            "name": alliance["name"], "alliance_status": alliance["status"],
            "plan_code": alliance["plan_code"], "platform_admin": True,
        }
    actor = _member(
        conn, openid, alliance_id,
        roles={"leader"} if leader_required else {"admin", "leader"},
    )
    if not plan_allows_user_management(actor["plan_code"]):
        raise AllianceOperationError("当前联盟的部落由系统配置，不能在小程序内修改", status_code=409)
    if plan_requires_expiry(actor["plan_code"]):
        latest_grant = _one(
            conn,
            """SELECT status, expires_at FROM alliance_plan_grants
               WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 1""",
            {"alliance_id": int(alliance_id)},
        )
        grant_expiry = _parse_time(latest_grant["expires_at"]) if latest_grant else None
        if latest_grant is not None and (
            latest_grant["status"] != "active"
            or (grant_expiry is not None and grant_expiry <= _now(now))
        ):
            raise AllianceOperationError("会员权益已到期，请先续期", status_code=409)
    return {**dict(actor), "platform_admin": False}


def list_managed_clans(
    conn,
    openid: str,
    alliance_id: int,
    *,
    platform: bool = False,
) -> dict:
    if platform:
        user = require_platform_admin(conn, openid)
        alliance = _one(
            conn, "SELECT name, status, plan_code FROM alliances WHERE id=:id",
            {"id": int(alliance_id)},
        )
        if alliance is None or alliance["status"] == "archived":
            raise AllianceOperationError("联盟不存在", status_code=404)
        actor = {
            "user_id": int(user["id"]), "role": "platform_admin",
            "plan_code": alliance["plan_code"], "platform_admin": True,
            "alliance_status": alliance["status"],
        }
    else:
        actor = {**dict(_member(conn, openid, alliance_id)), "platform_admin": False}
    plan = _one(
        conn,
        """SELECT alliances.plan_code, plans.max_clans FROM alliances
           JOIN alliance_plans AS plans ON plans.plan_code=alliances.plan_code
           WHERE alliances.id=:alliance_id""",
        {"alliance_id": int(alliance_id)},
    )
    rows = _all(
        conn,
        """SELECT id, clan_tag, clan_name, category, sort_order, status,
                  verification_status, verified_at
           FROM alliance_clans WHERE alliance_id=:alliance_id
           ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, sort_order, id""",
        {"alliance_id": int(alliance_id)},
    )
    active_count = sum(1 for row in rows if row["status"] == "active")
    plan_allows_management = bool(
        plan and plan_allows_user_management(plan["plan_code"])
    )
    entitlement_status = "active"
    if plan and plan_requires_expiry(plan["plan_code"]):
        latest_grant = _one(
            conn,
            """SELECT status, expires_at FROM alliance_plan_grants
               WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 1""",
            {"alliance_id": int(alliance_id)},
        )
        grant_expiry = _parse_time(latest_grant["expires_at"]) if latest_grant else None
        if latest_grant is not None and (
            latest_grant["status"] != "active"
            or (grant_expiry is not None and grant_expiry <= _now())
        ):
            plan_allows_management = False
            if latest_grant["status"] == "active" and grant_expiry is not None:
                entitlement_status = (
                    "grace" if grant_expiry > _now() - timedelta(days=7) else "expired"
                )
            else:
                entitlement_status = latest_grant["status"]
        elif latest_grant is None:
            entitlement_status = "legacy"
    is_platform = bool(actor.get("platform_admin"))
    can_manage = (is_platform and actor["alliance_status"] == "active") or (
        actor["role"] in {"admin", "leader"} and plan_allows_management
    )
    can_change_membership = bool(is_platform or (
        actor["role"] == "leader" and plan_allows_management
    ))
    return {
        "alliance_id": int(alliance_id), "actor_role": actor["role"],
        "plan_code": plan["plan_code"] if plan else actor["plan_code"],
        "entitlement_status": entitlement_status,
        "max_clans": int(plan["max_clans"]) if plan else 1,
        "unlimited": is_platform,
        "active_count": active_count,
        "can_manage": bool(can_manage),
        "can_add": bool((is_platform and can_manage) or (
            can_change_membership and active_count < (int(plan["max_clans"]) if plan else 1)
        )),
        "can_remove": can_change_membership,
        "clans": rows,
    }


@retry_postgres_deadlock
def add_managed_clan(
    conn,
    openid: str,
    alliance_id: int,
    *,
    clan_tag: str,
    category: str,
    clan_name: str = "",
    platform: bool = False,
    now: datetime | None = None,
) -> dict:
    actor = _managed_clan_actor(
        conn, openid, alliance_id, platform=platform,
        leader_required=True, now=now,
    )
    tag = _clan_tag(clan_tag)
    selected_category = str(category or "").strip()
    if selected_category not in _CATEGORIES:
        raise AllianceOperationError("部落标签仅支持实战、战营、互刷或偷矿", status_code=422)
    profile = _one(
        conn, "SELECT clan_name FROM clan_profile_cache WHERE clan_tag=:clan_tag",
        {"clan_tag": tag},
    )
    display_name = str(clan_name or "").strip() or (
        profile["clan_name"] if profile and profile["clan_name"] else tag
    )
    if len(display_name) > 40:
        raise AllianceOperationError("部落名称不能超过 40 个字符", status_code=422)
    timestamp = _iso(now)
    existing = _one(
        conn, "SELECT * FROM alliance_clans WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag",
        {"alliance_id": int(alliance_id), "clan_tag": tag},
    )
    if existing is not None and existing["status"] == "active":
        raise AllianceOperationError("该部落已在当前联盟中", status_code=409)
    active_count_row = _one(
        conn,
        """SELECT COUNT(*) AS active_count FROM alliance_clans
           WHERE alliance_id=:alliance_id AND status='active'""",
        {"alliance_id": int(alliance_id)},
    )
    active_count = int(active_count_row["active_count"])
    if not actor["platform_admin"]:
        plan_limit = _one(
            conn,
            """SELECT plans.max_clans FROM alliances
               JOIN alliance_plans AS plans ON plans.plan_code=alliances.plan_code
               WHERE alliances.id=:alliance_id""",
            {"alliance_id": int(alliance_id)},
        )
        if plan_limit is None or active_count >= int(plan_limit["max_clans"]):
            raise AllianceOperationError("已达到当前套餐的部落数量上限", status_code=409)
    try:
        with transaction_scope(conn, write=True):
            if actor["platform_admin"]:
                execute_sql(
                    conn,
                    """UPDATE alliances
                       SET clan_limit_override=CASE
                               WHEN COALESCE(clan_limit_override, 0) < :new_limit
                                   THEN :new_limit
                               ELSE clan_limit_override
                           END,
                           updated_at=:updated_at
                       WHERE id=:alliance_id""",
                    {
                        "new_limit": active_count + 1, "updated_at": timestamp,
                        "alliance_id": int(alliance_id),
                    },
                )
            if existing is None:
                order_row = _one(
                    conn,
                    """SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order
                       FROM alliance_clans WHERE alliance_id=:alliance_id""",
                    {"alliance_id": int(alliance_id)},
                )
                order = int(order_row["next_order"])
                execute_sql(
                    conn,
                    """INSERT INTO alliance_clans
                       (alliance_id, clan_tag, clan_name, category, sort_order, status,
                        verification_status, source, created_at, updated_at)
                       VALUES (:alliance_id, :clan_tag, :clan_name, :category, :sort_order,
                               'active', 'unverified', 'manual', :created_at, :updated_at)""",
                    {
                        "alliance_id": int(alliance_id), "clan_tag": tag,
                        "clan_name": display_name, "category": selected_category,
                        "sort_order": order, "created_at": timestamp, "updated_at": timestamp,
                    },
                )
                action = "managed_clan_added"
            else:
                execute_sql(
                    conn,
                    """UPDATE alliance_clans SET clan_name=:clan_name, category=:category,
                              status='active',
                              verification_status='unverified', verified_by_user_id=NULL,
                              verified_at=NULL, updated_at=:updated_at WHERE id=:id""",
                    {
                        "clan_name": display_name, "category": selected_category,
                        "updated_at": timestamp, "id": existing["id"],
                    },
                )
                action = "managed_clan_reactivated"
            _alliance_audit(
                conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
                action=action, entity_type="alliance_clan", entity_id=tag,
                details={"clan_name": display_name, "category": selected_category},
                timestamp=timestamp,
            )
            if actor["platform_admin"]:
                _platform_audit(
                    conn, actor_user_id=int(actor["user_id"]), action=action,
                    entity_type="alliance_clan", entity_id=tag,
                    details={"alliance_id": int(alliance_id), "category": selected_category},
                    timestamp=timestamp,
                )
    except (sqlite3.IntegrityError, SQLAlchemyIntegrityError) as exc:
        if "active clan limit" in str(exc).lower():
            raise AllianceOperationError("已达到当前套餐的部落数量上限", status_code=409) from exc
        raise
    return {
        "clan_tag": tag, "clan_name": display_name, "category": selected_category,
        "verification_status": "unverified", "status": "active",
    }


@retry_postgres_deadlock
def update_managed_clan(
    conn,
    openid: str,
    alliance_id: int,
    clan_tag: str,
    *,
    category: str,
    clan_name: str | None = None,
    platform: bool = False,
    now: datetime | None = None,
) -> dict:
    actor = _managed_clan_actor(conn, openid, alliance_id, platform=platform, now=now)
    tag = _clan_tag(clan_tag)
    selected_category = str(category or "").strip()
    if selected_category not in _CATEGORIES:
        raise AllianceOperationError("部落标签仅支持实战、战营、互刷或偷矿", status_code=422)
    row = _one(
        conn,
        """SELECT id, clan_name, category, verification_status FROM alliance_clans
           WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag AND status='active'""",
        {"alliance_id": int(alliance_id), "clan_tag": tag},
    )
    if row is None:
        raise AllianceOperationError("部落不在当前有效订阅中", status_code=404)
    display_name = row["clan_name"]
    if clan_name is not None:
        display_name = str(clan_name).strip() or tag
        if len(display_name) > 40:
            raise AllianceOperationError("部落名称不能超过 40 个字符", status_code=422)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            """UPDATE alliance_clans SET clan_name=:clan_name, category=:category,
               updated_at=:updated_at WHERE id=:id""",
            {
                "clan_name": display_name, "category": selected_category,
                "updated_at": timestamp, "id": row["id"],
            },
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="managed_clan_category_updated", entity_type="alliance_clan", entity_id=tag,
            details={
                "before": {"clan_name": row["clan_name"], "category": row["category"]},
                "after": {"clan_name": display_name, "category": selected_category},
            }, timestamp=timestamp,
        )
        if actor["platform_admin"]:
            _platform_audit(
                conn, actor_user_id=int(actor["user_id"]),
                action="managed_clan_category_updated", entity_type="alliance_clan",
                entity_id=tag,
                details={
                    "alliance_id": int(alliance_id),
                    "before": {"clan_name": row["clan_name"], "category": row["category"]},
                    "after": {"clan_name": display_name, "category": selected_category},
                },
                timestamp=timestamp,
            )
    return {
        "clan_tag": tag, "clan_name": display_name, "category": selected_category,
        "verification_status": row["verification_status"], "status": "active",
    }


@retry_postgres_deadlock
def reorder_managed_clans(
    conn,
    openid: str,
    alliance_id: int,
    clan_tags: list[str],
    *,
    platform: bool = False,
    now: datetime | None = None,
) -> dict:
    actor = _managed_clan_actor(conn, openid, alliance_id, platform=platform, now=now)
    tags = [_clan_tag(tag) for tag in clan_tags]
    if len(tags) != len(set(tags)):
        raise AllianceOperationError("部落顺序中存在重复标签", status_code=422)
    rows = _all(
        conn,
        """SELECT clan_tag FROM alliance_clans
           WHERE alliance_id=:alliance_id AND status='active' ORDER BY sort_order, id""",
        {"alliance_id": int(alliance_id)},
    )
    current_tags = [row["clan_tag"] for row in rows]
    if len(tags) != len(current_tags) or set(tags) != set(current_tags):
        raise AllianceOperationError("部落顺序必须包含当前全部有效部落", status_code=422)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        for order, tag in enumerate(tags):
            execute_sql(
                conn,
                """UPDATE alliance_clans SET sort_order=:sort_order, updated_at=:updated_at
                   WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag AND status='active'""",
                {
                    "sort_order": order, "updated_at": timestamp,
                    "alliance_id": int(alliance_id), "clan_tag": tag,
                },
            )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="managed_clans_reordered", entity_type="alliance_clan_order",
            details={"before": current_tags, "after": tags}, timestamp=timestamp,
        )
        if actor["platform_admin"]:
            _platform_audit(
                conn, actor_user_id=int(actor["user_id"]), action="managed_clans_reordered",
                entity_type="alliance_clan_order", entity_id=int(alliance_id),
                details={"before": current_tags, "after": tags}, timestamp=timestamp,
            )
    return {"clan_tags": tags}


@retry_postgres_deadlock
def remove_managed_clan(
    conn,
    openid: str,
    alliance_id: int,
    clan_tag: str,
    *,
    platform: bool = False,
    now: datetime | None = None,
) -> dict:
    actor = _managed_clan_actor(
        conn, openid, alliance_id, platform=platform,
        leader_required=True, now=now,
    )
    tag = _clan_tag(clan_tag)
    row = _one(
        conn,
        """SELECT id, status, verification_status FROM alliance_clans
           WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag""",
        {"alliance_id": int(alliance_id), "clan_tag": tag},
    )
    if row is None or row["status"] != "active":
        raise AllianceOperationError("部落不在当前有效订阅中", status_code=404)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            """UPDATE alliance_clans SET status='removed', verification_status='revoked',
                      verified_by_user_id=NULL, verified_at=NULL, updated_at=:updated_at
               WHERE id=:id""",
            {"updated_at": timestamp, "id": row["id"]},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="managed_clan_removed", entity_type="alliance_clan", entity_id=tag,
            details={"verification_before": row["verification_status"]}, timestamp=timestamp,
        )
        if actor["platform_admin"]:
            _platform_audit(
                conn, actor_user_id=int(actor["user_id"]), action="managed_clan_removed",
                entity_type="alliance_clan", entity_id=tag,
                details={"alliance_id": int(alliance_id), "verification_before": row["verification_status"]},
                timestamp=timestamp,
            )
    return {"clan_tag": tag, "status": "removed"}


@retry_postgres_deadlock
def manual_set_clan_verification(
    conn,
    openid: str,
    alliance_id: int,
    clan_tag: str,
    status: str,
    *,
    note: str = "",
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    selected = str(status or "").strip()
    if selected not in {"verified", "unverified", "disputed", "revoked"}:
        raise AllianceOperationError("不支持的认证状态", status_code=422)
    tag = normalize_tag(clan_tag)
    row = _one(
        conn,
        """SELECT id, verification_status FROM alliance_clans
           WHERE alliance_id=:alliance_id AND clan_tag=:clan_tag AND status='active'""",
        {"alliance_id": int(alliance_id), "clan_tag": tag},
    )
    if row is None:
        raise AllianceOperationError("部落不在目标联盟订阅范围内", status_code=404)
    also_verified: list[dict] = []
    if selected == "verified":
        also_verified = _all(
            conn,
            """SELECT alliances.id AS alliance_id, alliances.name
               FROM alliance_clans AS clans
               JOIN alliances ON alliances.id=clans.alliance_id
               WHERE clans.clan_tag=:clan_tag AND clans.verification_status='verified'
                 AND clans.status='active' AND alliances.status='active'
                 AND alliances.id != :alliance_id
               ORDER BY alliances.id""",
            {"clan_tag": tag, "alliance_id": int(alliance_id)},
        )
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            """UPDATE alliance_clans
               SET verification_status=:verification_status,
                   verified_by_user_id=:verified_by_user_id,
                   verified_at=:verified_at, updated_at=:updated_at
               WHERE id=:id""",
            {
                "verification_status": selected,
                "verified_by_user_id": actor["id"] if selected == "verified" else None,
                "verified_at": timestamp if selected == "verified" else None,
                "updated_at": timestamp, "id": row["id"],
            },
        )
        details = {
            "before": row["verification_status"], "after": selected,
            "also_verified_alliances": [
                {"alliance_id": int(item["alliance_id"]), "alliance_name": item["name"]}
                for item in also_verified
            ],
            "note": note[:500],
        }
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action="manual_clan_verification_updated", entity_type="alliance_clan",
            entity_id=tag, details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="manual_clan_verification_updated",
            entity_type="alliance_clan", entity_id=f"{alliance_id}:{tag}",
            details=details, timestamp=timestamp,
        )
    return {
        "alliance_id": int(alliance_id), "clan_tag": tag,
        "verification_status": selected, "verified_at": timestamp if selected == "verified" else None,
        "also_verified_alliances": [
            {"alliance_id": int(item["alliance_id"]), "alliance_name": item["name"]}
            for item in also_verified
        ],
    }


@retry_postgres_deadlock
def create_share_link(
    conn,
    openid: str,
    alliance_id: int,
    *,
    share_type: str = "invite",
    expires_days: int = 30,
    now: datetime | None = None,
) -> dict:
    selected_type = str(share_type or "invite").strip()
    if selected_type not in {"browse", "invite"}:
        raise AllianceOperationError("不支持的分享类型", status_code=422)
    actor = _member(
        conn, openid, alliance_id,
        roles={"admin", "leader"} if selected_type == "invite" else None,
    )
    days = int(expires_days)
    if days < 1 or days > 30:
        raise AllianceOperationError("分享有效期必须在 1 到 30 天之间", status_code=422)
    current = _now(now)
    timestamp = _iso(current)
    expires_at = _iso(current + timedelta(days=days))
    active_link_row = _one(
        conn,
        """SELECT COUNT(*) AS active_count FROM alliance_share_links
           WHERE alliance_id=:alliance_id AND share_type=:share_type
             AND status='active' AND expires_at>:expires_at""",
        {"alliance_id": int(alliance_id), "share_type": selected_type, "expires_at": timestamp},
    )
    active_links = int(active_link_row["active_count"])
    if selected_type == "invite" and active_links >= 5:
        raise AllianceOperationError("当前联盟最多保留 5 个有效邀请，请先撤销旧邀请", status_code=409)
    if selected_type == "browse":
        with transaction_scope(conn, write=True):
            execute_sql(
                conn,
                """UPDATE alliance_share_links SET status='revoked', updated_at=:updated_at
                   WHERE alliance_id=:alliance_id AND created_by_user_id=:user_id
                     AND share_type='browse' AND status='active'""",
                {"updated_at": timestamp, "alliance_id": int(alliance_id),
                 "user_id": int(actor["user_id"])},
            )
    raw_token = secrets.token_urlsafe(24)
    digest = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    with transaction_scope(conn, write=True):
        inserted = _one(
            conn,
            """INSERT INTO alliance_share_links
               (token_hash, alliance_id, created_by_user_id, visibility, share_type, status,
                expires_at, created_at, updated_at)
               VALUES (:token_hash, :alliance_id, :user_id, 'member', :share_type,
                       'active', :expires_at, :created_at, :updated_at)
               RETURNING id""",
            {
                "token_hash": digest, "alliance_id": int(alliance_id),
                "user_id": actor["user_id"], "share_type": selected_type,
                "expires_at": expires_at, "created_at": timestamp, "updated_at": timestamp,
            },
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_share_created", entity_type="alliance_share_link",
            entity_id=int(inserted["id"]), details={"expires_at": expires_at, "share_type": selected_type},
            timestamp=timestamp,
        )
    return {
        "token": raw_token, "expires_at": expires_at,
        "alliance_id": int(alliance_id), "share_type": selected_type,
    }


def _share_row(conn, token: str, current: datetime) -> dict:
    digest = hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()
    row = _one(
        conn,
        """SELECT links.*, alliances.name AS alliance_name, alliances.status AS alliance_status,
                  alliances.plan_code, plans.display_name AS plan_name
           FROM alliance_share_links AS links
           JOIN alliances ON alliances.id=links.alliance_id
           JOIN alliance_plans AS plans ON plans.plan_code=alliances.plan_code
           WHERE links.token_hash=:token_hash""",
        {"token_hash": digest},
    )
    if row is None or row["status"] != "active" or row["alliance_status"] != "active":
        raise AllianceOperationError("分享链接无效或已撤销", status_code=404)
    expiry = _parse_time(row["expires_at"])
    if expiry is None or expiry <= current:
        with transaction_scope(conn, write=True):
            execute_sql(
                conn,
                """UPDATE alliance_share_links SET status='expired', updated_at=:updated_at
                   WHERE id=:id""",
                {"updated_at": _iso(current), "id": row["id"]},
            )
        raise AllianceOperationError("分享链接已过期", status_code=410)
    return row


def share_preview(conn, token: str, *, now: datetime | None = None) -> dict:
    row = _share_row(conn, token, _now(now))
    clan_count_row = _one(
        conn,
        """SELECT COUNT(*) AS clan_count FROM alliance_clans
           WHERE alliance_id=:alliance_id AND status='active'""",
        {"alliance_id": row["alliance_id"]},
    )
    clan_count = int(clan_count_row["clan_count"])
    return {
        "alliance_id": int(row["alliance_id"]), "name": row["alliance_name"],
        "plan_name": row["plan_name"], "clan_count": clan_count,
        "expires_at": row["expires_at"], "share_type": row["share_type"],
        "can_join": row["share_type"] == "invite",
    }


def share_alliance_id(
    conn,
    token: str,
    *,
    now: datetime | None = None,
) -> int:
    return int(_share_row(conn, token, _now(now))["alliance_id"])


@retry_postgres_deadlock
def record_share_visit(
    conn,
    openid: str,
    token: str,
    *,
    make_default: bool = True,
    now: datetime | None = None,
) -> dict:
    current = _now(now)
    timestamp = _iso(current)
    link = _share_row(conn, token, current)
    user = _user(conn, openid)
    alliance_id = int(link["alliance_id"])
    with transaction_scope(conn, write=True):
        if make_default:
            execute_sql(
                conn, "UPDATE alliance_visits SET is_default=0 WHERE user_id=:user_id",
                {"user_id": user["id"]},
            )
        execute_sql(
            conn,
            """INSERT INTO alliance_visits
               (alliance_id, user_id, is_default, is_hidden, hidden_at,
                first_visited_at, last_visited_at)
               VALUES (:alliance_id, :user_id, :is_default, 0, NULL,
                       :first_visited_at, :last_visited_at)
               ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                   is_default=excluded.is_default, is_hidden=0, hidden_at=NULL,
                   last_visited_at=excluded.last_visited_at""",
            {
                "alliance_id": alliance_id, "user_id": user["id"],
                "is_default": 1 if make_default else 0,
                "first_visited_at": timestamp, "last_visited_at": timestamp,
            },
        )
        stale = _all(
            conn,
            """SELECT alliance_id FROM (
                   SELECT visits.alliance_id,
                          ROW_NUMBER() OVER (
                              ORDER BY visits.last_visited_at DESC, visits.alliance_id DESC
                          ) AS visit_rank
                   FROM alliance_visits AS visits
                   LEFT JOIN alliance_members AS members
                     ON members.alliance_id=visits.alliance_id
                    AND members.user_id=visits.user_id AND members.status='active'
                   WHERE visits.user_id=:user_id AND members.id IS NULL
               ) AS ranked_visits
               WHERE visit_rank > 50""",
            {"user_id": user["id"]},
        )
        if stale:
            for row in stale:
                execute_sql(
                    conn,
                    """DELETE FROM alliance_visits
                       WHERE user_id=:user_id AND alliance_id=:alliance_id""",
                    {"user_id": user["id"], "alliance_id": row["alliance_id"]},
                )
    return {
        "alliance_id": alliance_id,
        "share_type": link["share_type"],
        "last_visited_at": timestamp,
    }


@retry_postgres_deadlock
def join_from_share(
    conn,
    openid: str,
    token: str,
    *,
    now: datetime | None = None,
) -> dict:
    current = _now(now)
    timestamp = _iso(current)
    link = _share_row(conn, token, current)
    if link["share_type"] != "invite":
        raise AllianceOperationError("普通分享不能直接加入，请先申请", status_code=409)
    user = _user(conn, openid)
    alliance_id = int(link["alliance_id"])
    membership = _one(
        conn,
        """SELECT id, role, status FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id""",
        {"alliance_id": alliance_id, "user_id": user["id"]},
    )
    if membership is not None and membership["status"] in {"removed", "blocked"}:
        raise AllianceOperationError("你已被该联盟移除，无法通过分享重新加入", status_code=403)
    joined = membership is None or membership["status"] != "active"
    if joined:
        recent_row = _one(
            conn,
            """SELECT COUNT(*) AS recent_count FROM alliance_audit_events
               WHERE actor_user_id=:user_id
                 AND action IN ('alliance_share_joined', 'alliance_page_share_joined')
                 AND created_at>=:since""",
            {"user_id": user["id"], "since": _iso(current - timedelta(days=1))},
        )
        recent_joins = int(recent_row["recent_count"])
        if recent_joins >= 20:
            raise AllianceOperationError("加入联盟过于频繁，请稍后再试", status_code=429)
    with transaction_scope(conn, write=True):
        if joined:
            claimed = execute_sql(
                conn,
                """UPDATE alliance_share_links
                   SET use_count=use_count+1, last_used_at=:timestamp, updated_at=:timestamp
                   WHERE id=:id AND status='active' AND use_count < 1000""",
                {"timestamp": timestamp, "id": link["id"]},
            )
            if claimed.rowcount != 1:
                raise AllianceOperationError(
                    "该分享已达到使用上限，请联系联盟重新生成", status_code=429,
                )
        if membership is None:
            execute_sql(
                conn,
                """INSERT INTO alliance_members
                   (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                   VALUES (:alliance_id, :user_id, 'member', 'active',
                           :joined_at, :created_at, :updated_at)""",
                {
                    "alliance_id": alliance_id, "user_id": user["id"],
                    "joined_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
                },
            )
        elif membership["status"] != "active":
            execute_sql(
                conn,
                """UPDATE alliance_members SET role='member', status='active',
                          joined_at=:timestamp, updated_at=:timestamp WHERE id=:id""",
                {"timestamp": timestamp, "id": membership["id"]},
            )
        execute_sql(
            conn, "UPDATE alliance_visits SET is_default=0 WHERE user_id=:user_id",
            {"user_id": user["id"]},
        )
        execute_sql(
            conn,
            """INSERT INTO alliance_visits
               (alliance_id, user_id, is_default, is_hidden, hidden_at,
                first_visited_at, last_visited_at)
               VALUES (:alliance_id, :user_id, 1, 0, NULL, :first_visited_at, :last_visited_at)
               ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                   is_default=1, is_hidden=0, hidden_at=NULL,
                   last_visited_at=excluded.last_visited_at""",
            {
                "alliance_id": alliance_id, "user_id": user["id"],
                "first_visited_at": timestamp, "last_visited_at": timestamp,
            },
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(user["id"]),
            action="alliance_share_joined" if joined else "alliance_share_reopened",
            entity_type="alliance_member", entity_id=int(user["id"]),
            details={"share_link_id": int(link["id"]), "role": "member"},
            timestamp=timestamp,
        )
    return {"alliance_id": alliance_id, "joined": joined, "role": "member"}


@retry_postgres_deadlock
def join_alliance_from_page_share(
    conn,
    openid: str,
    alliance_id: int,
    *,
    now: datetime | None = None,
) -> dict:
    """Join an alliance from a page link, which carries only the alliance ID.

    The operation is deliberately authenticated and never accepts a role or
    member status from the caller. Reopening a shared page is idempotent and
    makes that alliance the user's current alliance without changing an
    existing active member's role.
    """
    current = _now(now)
    timestamp = _iso(current)
    selected_alliance_id = int(alliance_id)
    if selected_alliance_id <= 0:
        raise AllianceOperationError("联盟不存在", status_code=404)

    with transaction_scope(conn, write=True):
        user = _user(conn, openid)
        user_id = int(user["id"])

        # Serialize a user's cross-alliance joins on PostgreSQL so concurrent
        # opens cannot race past the daily join limit. SQLite's BEGIN IMMEDIATE
        # in transaction_scope already serializes writers.
        dialect_name = getattr(getattr(conn, "dialect", None), "name", None)
        if dialect_name and dialect_name != "sqlite":
            execute_sql(
                conn,
                "SELECT id FROM wechat_users WHERE id=:user_id FOR UPDATE",
                {"user_id": user_id},
            )

        alliance = _one(
            conn,
            "SELECT id, name FROM alliances WHERE id=:alliance_id AND status='active'",
            {"alliance_id": selected_alliance_id},
        )
        if alliance is None:
            raise AllianceOperationError("联盟不存在或已停用", status_code=404)

        membership = _one(
            conn,
            """SELECT id, role, status FROM alliance_members
               WHERE alliance_id=:alliance_id AND user_id=:user_id""",
            {"alliance_id": selected_alliance_id, "user_id": user_id},
        )
        if membership is not None and membership["status"] == "blocked":
            raise AllianceOperationError("你已被该联盟封禁，无法通过分享加入", status_code=403)

        joined = False
        if membership is None:
            recent_row = _one(
                conn,
                """SELECT COUNT(*) AS recent_count FROM alliance_audit_events
                   WHERE actor_user_id=:user_id
                     AND action IN ('alliance_share_joined', 'alliance_page_share_joined')
                     AND created_at>=:since""",
                {"user_id": user_id, "since": _iso(current - timedelta(days=1))},
            )
            if int(recent_row["recent_count"]) >= 20:
                raise AllianceOperationError("加入联盟过于频繁，请稍后再试", status_code=429)
            inserted = execute_sql(
                conn,
                """INSERT INTO alliance_members
                   (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                   VALUES (:alliance_id, :user_id, 'member', 'active',
                           :joined_at, :created_at, :updated_at)
                   ON CONFLICT(alliance_id, user_id) DO NOTHING""",
                {
                    "alliance_id": selected_alliance_id, "user_id": user_id,
                    "joined_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
                },
            )
            joined = inserted.rowcount == 1
            if not joined:
                membership = _one(
                    conn,
                    """SELECT id, role, status FROM alliance_members
                       WHERE alliance_id=:alliance_id AND user_id=:user_id""",
                    {"alliance_id": selected_alliance_id, "user_id": user_id},
                )

        # A concurrent administrator action may have created or changed the
        # unique membership row between the initial read and the insert.
        if membership is not None and membership["status"] == "blocked":
            raise AllianceOperationError("你已被该联盟封禁，无法通过分享加入", status_code=403)
        needs_approval = membership is not None and membership["status"] == "removed"

        if membership is not None and membership["status"] in {"left", "invited"}:
            recent_row = _one(
                conn,
                """SELECT COUNT(*) AS recent_count FROM alliance_audit_events
                   WHERE actor_user_id=:user_id
                     AND action IN ('alliance_share_joined', 'alliance_page_share_joined')
                     AND created_at>=:since""",
                {"user_id": user_id, "since": _iso(current - timedelta(days=1))},
            )
            if int(recent_row["recent_count"]) >= 20:
                raise AllianceOperationError("加入联盟过于频繁，请稍后再试", status_code=429)
            restored = execute_sql(
                conn,
                """UPDATE alliance_members
                   SET role='member', status='active', joined_at=:timestamp, updated_at=:timestamp
                   WHERE id=:id AND status IN ('left', 'invited')""",
                {"timestamp": timestamp, "id": membership["id"]},
            )
            joined = restored.rowcount == 1

        if joined:
            # A direct page share replaces the old pending approval flow for
            # ordinary users; do not leave a stale pending request behind.
            execute_sql(
                conn,
                """UPDATE alliance_join_requests SET status='cancelled', updated_at=:timestamp
                   WHERE alliance_id=:alliance_id AND user_id=:user_id AND status='pending'""",
                {"timestamp": timestamp, "alliance_id": selected_alliance_id, "user_id": user_id},
            )

        execute_sql(
            conn,
            "UPDATE alliance_visits SET is_default=0 WHERE user_id=:user_id",
            {"user_id": user_id},
        )
        execute_sql(
            conn,
            """INSERT INTO alliance_visits
               (alliance_id, user_id, is_default, is_hidden, hidden_at,
                first_visited_at, last_visited_at)
               VALUES (:alliance_id, :user_id, 1, 0, NULL, :timestamp, :timestamp)
               ON CONFLICT(alliance_id, user_id) DO UPDATE SET
                   is_default=1, is_hidden=0, hidden_at=NULL,
                   last_visited_at=excluded.last_visited_at""",
            {"alliance_id": selected_alliance_id, "user_id": user_id, "timestamp": timestamp},
        )

        if joined:
            _alliance_audit(
                conn, alliance_id=selected_alliance_id, actor_user_id=user_id,
                action="alliance_page_share_joined", entity_type="alliance_member",
                entity_id=user_id, details={"role": "member", "source": "page_share"},
                timestamp=timestamp,
            )

    return {
        "alliance_id": selected_alliance_id,
        "alliance_name": alliance["name"],
        "joined": joined,
        "needs_approval": needs_approval,
        "role": "member" if joined else (
            "visitor" if needs_approval else (membership["role"] if membership else "member")
        ),
    }


@retry_postgres_deadlock
def request_alliance_join(
    conn,
    openid: str,
    alliance_id: int,
    *,
    now: datetime | None = None,
) -> dict:
    user = _user(conn, openid)
    alliance = _one(
        conn, "SELECT id FROM alliances WHERE id=:alliance_id AND status='active'",
        {"alliance_id": int(alliance_id)},
    )
    if alliance is None:
        raise AllianceOperationError("联盟不存在", status_code=404)
    membership = _one(
        conn,
        """SELECT role, status FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id""",
        {"alliance_id": int(alliance_id), "user_id": int(user["id"])},
    )
    if membership is not None and membership["status"] == "active":
        raise AllianceOperationError("你已经是该联盟成员", status_code=409)
    if membership is not None and membership["status"] == "blocked":
        raise AllianceOperationError("你已被该联盟封禁，无法申请", status_code=403)
    visit = _one(
        conn,
        "SELECT 1 FROM alliance_visits WHERE alliance_id=:alliance_id AND user_id=:user_id",
        {"alliance_id": int(alliance_id), "user_id": int(user["id"])},
    )
    if visit is None:
        raise AllianceOperationError("请先通过有效分享打开该联盟", status_code=403)
    current = _now(now)
    timestamp = _iso(current)
    existing = _one(
        conn,
        """SELECT id, status, updated_at FROM alliance_join_requests
           WHERE alliance_id=:alliance_id AND user_id=:user_id
           ORDER BY id DESC LIMIT 1""",
        {"alliance_id": int(alliance_id), "user_id": int(user["id"])},
    )
    if existing is not None and existing["status"] == "pending":
        return {"id": int(existing["id"]), "alliance_id": int(alliance_id), "status": "pending"}
    if existing is not None and existing["status"] == "rejected":
        rejected_at = _parse_time(existing["updated_at"])
        if rejected_at and rejected_at > current - timedelta(hours=24):
            raise AllianceOperationError("申请被拒绝后 24 小时内不能重复提交", status_code=429)
    with transaction_scope(conn, write=True):
        inserted = _one(
            conn,
            """INSERT INTO alliance_join_requests
               (alliance_id, user_id, status, created_at, updated_at)
               VALUES (:alliance_id, :user_id, 'pending', :created_at, :updated_at)
               RETURNING id""",
            {
                "alliance_id": int(alliance_id), "user_id": int(user["id"]),
                "created_at": timestamp, "updated_at": timestamp,
            },
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(user["id"]),
            action="alliance_join_requested", entity_type="alliance_join_request",
            entity_id=int(inserted["id"]), timestamp=timestamp,
        )
    return {"id": int(inserted["id"]), "alliance_id": int(alliance_id), "status": "pending"}


def list_join_requests(
    conn,
    openid: str,
    alliance_id: int,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"admin", "leader"})
    rows = _all(
        conn,
        """SELECT requests.id, requests.status, requests.created_at, requests.updated_at,
                  users.nickname, users.account_name, users.player_tag
           FROM alliance_join_requests AS requests
           JOIN wechat_users AS users ON users.id=requests.user_id
           WHERE requests.alliance_id=:alliance_id
           ORDER BY CASE requests.status WHEN 'pending' THEN 0 ELSE 1 END,
                    requests.created_at DESC LIMIT 100""",
        {"alliance_id": int(alliance_id)},
    )
    return {
        "alliance_id": int(alliance_id), "actor_role": actor["role"],
        "requests": [
            {
                "id": int(row["id"]), "status": row["status"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "display_name": row["nickname"] or row["account_name"] or f"微信用户{row['id']}",
                "player_tag": row["player_tag"],
            }
            for row in rows
        ],
    }


@retry_postgres_deadlock
def review_join_request(
    conn,
    openid: str,
    alliance_id: int,
    request_id: int,
    action: str,
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"admin", "leader"})
    selected = str(action or "").strip()
    if selected not in {"approve", "reject"}:
        raise AllianceOperationError("只能批准或拒绝申请", status_code=422)
    row = _one(
        conn,
        """SELECT * FROM alliance_join_requests
           WHERE id=:request_id AND alliance_id=:alliance_id AND status='pending'""",
        {"request_id": int(request_id), "alliance_id": int(alliance_id)},
    )
    if row is None:
        raise AllianceOperationError("待处理申请不存在", status_code=404)
    membership = _one(
        conn,
        """SELECT id, status FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id""",
        {"alliance_id": int(alliance_id), "user_id": int(row["user_id"])},
    )
    if membership is not None and membership["status"] == "blocked":
        raise AllianceOperationError("已封禁用户不能通过申请恢复", status_code=409)
    timestamp = _iso(now)
    status = "approved" if selected == "approve" else "rejected"
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            """UPDATE alliance_join_requests
               SET status=:status, reviewed_by_user_id=:reviewer_id,
                   reviewed_at=:reviewed_at, updated_at=:updated_at
               WHERE id=:request_id""",
            {
                "status": status, "reviewer_id": int(actor["user_id"]),
                "reviewed_at": timestamp, "updated_at": timestamp,
                "request_id": int(request_id),
            },
        )
        if selected == "approve":
            if membership is None:
                execute_sql(
                    conn,
                    """INSERT INTO alliance_members
                       (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                       VALUES (:alliance_id, :user_id, 'member', 'active',
                               :joined_at, :created_at, :updated_at)""",
                    {
                        "alliance_id": int(alliance_id), "user_id": int(row["user_id"]),
                        "joined_at": timestamp, "created_at": timestamp, "updated_at": timestamp,
                    },
                )
            else:
                execute_sql(
                    conn,
                    """UPDATE alliance_members SET role='member', status='active',
                              joined_at=:timestamp, updated_at=:timestamp WHERE id=:id""",
                    {"timestamp": timestamp, "id": int(membership["id"])},
                )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action=f"alliance_join_request_{status}", entity_type="alliance_join_request",
            entity_id=int(request_id), details={"user_id": int(row["user_id"])},
            timestamp=timestamp,
        )
    return {"id": int(request_id), "status": status}


@retry_postgres_deadlock
def delete_browsing_history(
    conn,
    openid: str,
    alliance_id: int,
) -> dict:
    user = _user(conn, openid)
    active = _one(
        conn,
        """SELECT 1 FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id AND status='active'""",
        {"alliance_id": int(alliance_id), "user_id": int(user["id"])},
    )
    if active is not None:
        raise AllianceOperationError("已加入联盟请使用退出功能", status_code=409)
    with transaction_scope(conn, write=True):
        result = execute_sql(
            conn,
            "DELETE FROM alliance_visits WHERE alliance_id=:alliance_id AND user_id=:user_id",
            {"alliance_id": int(alliance_id), "user_id": int(user["id"])},
        )
    if not result.rowcount:
        raise AllianceOperationError("浏览记录不存在", status_code=404)
    return {"alliance_id": int(alliance_id), "removed": True}


@retry_postgres_deadlock
def revoke_share_link(
    conn,
    openid: str,
    alliance_id: int,
    link_id: int,
    *,
    now: datetime | None = None,
) -> None:
    actor = _member(conn, openid, alliance_id)
    row = _one(
        conn,
        "SELECT * FROM alliance_share_links WHERE id=:id AND alliance_id=:alliance_id",
        {"id": int(link_id), "alliance_id": int(alliance_id)},
    )
    if row is None:
        raise AllianceOperationError("分享链接不存在", status_code=404)
    if actor["role"] == "member" and int(row["created_by_user_id"]) != int(actor["user_id"]):
        raise AllianceOperationError("只能撤销自己创建的分享", status_code=403)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            """UPDATE alliance_share_links SET status='revoked', updated_at=:updated_at
               WHERE id=:id""",
            {"updated_at": timestamp, "id": int(link_id)},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_share_revoked", entity_type="alliance_share_link",
            entity_id=int(link_id), timestamp=timestamp,
        )


def list_share_links(
    conn,
    openid: str,
    alliance_id: int,
) -> list[dict]:
    actor = _member(conn, openid, alliance_id)
    current = _now()
    rows = _all(
        conn,
        """SELECT id, created_by_user_id, share_type, status, expires_at, use_count,
                  last_used_at, created_at
           FROM alliance_share_links WHERE alliance_id=:alliance_id
           ORDER BY id DESC LIMIT 50""",
        {"alliance_id": int(alliance_id)},
    )
    result = []
    for row in rows:
        expiry = _parse_time(row["expires_at"])
        effective_status = row["status"]
        if effective_status == "active" and expiry is not None and expiry <= current:
            effective_status = "expired"
        result.append({
            "id": int(row["id"]), "status": effective_status,
            "share_type": row["share_type"],
            "expires_at": row["expires_at"], "use_count": int(row["use_count"]),
            "last_used_at": row["last_used_at"], "created_at": row["created_at"],
            "can_revoke": effective_status == "active" and (
                actor["role"] in {"admin", "leader"}
                or int(row["created_by_user_id"]) == int(actor["user_id"])
            ),
        })
    return result


def list_alliance_members(
    conn,
    openid: str,
    alliance_id: int,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"admin", "leader"})
    rows = _all(
        conn,
        """SELECT members.id, members.role, members.status, members.joined_at,
                  users.nickname, users.account_name, users.player_tag
           FROM alliance_members AS members
           JOIN wechat_users AS users ON users.id=members.user_id
           WHERE members.alliance_id=:alliance_id
           ORDER BY CASE members.status WHEN 'active' THEN 0 ELSE 1 END,
                    CASE members.role WHEN 'leader' THEN 0 WHEN 'admin' THEN 1 ELSE 2 END,
                    members.id""",
        {"alliance_id": int(alliance_id)},
    )
    return {
        "alliance_id": int(alliance_id), "actor_role": actor["role"],
        "members": [
            {
                "id": int(row["id"]), "role": row["role"], "status": row["status"],
                "joined_at": row["joined_at"],
                "display_name": row["nickname"] or row["account_name"] or f"微信用户{row['id']}",
                "player_tag": row["player_tag"],
            }
            for row in rows
        ],
    }


def _platform_member_target(
    conn,
    alliance_id: int,
    member_id: int,
) -> dict:
    row = _one(
        conn,
        """SELECT members.*, users.openid
           FROM alliance_members AS members
           JOIN wechat_users AS users ON users.id=members.user_id
           WHERE members.id=:member_id AND members.alliance_id=:alliance_id""",
        {"member_id": int(member_id), "alliance_id": int(alliance_id)},
    )
    if row is None:
        raise AllianceOperationError("联盟成员不存在", status_code=404)
    return row


@retry_postgres_deadlock
def platform_add_alliance_member(
    conn,
    openid: str,
    alliance_id: int,
    target_openid: str,
    role: str = "member",
    *,
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    selected = str(role or "member").strip()
    if selected not in {"member", "admin", "leader"}:
        raise AllianceOperationError("不支持的联盟角色", status_code=422)
    normalized_openid = str(target_openid or "").strip()
    target_user = _one(
        conn, "SELECT id FROM wechat_users WHERE openid=:openid", {"openid": normalized_openid},
    )
    if target_user is None:
        raise AllianceOperationError("未找到该用户，请让对方先登录小程序", status_code=404)
    alliance = _one(
        conn, "SELECT id, status FROM alliances WHERE id=:alliance_id",
        {"alliance_id": int(alliance_id)},
    )
    if alliance is None or alliance["status"] == "archived":
        raise AllianceOperationError("联盟不存在", status_code=404)
    existing = _one(
        conn,
        """SELECT id, role, status FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id""",
        {"alliance_id": int(alliance_id), "user_id": int(target_user["id"])},
    )
    if (
        existing is not None and existing["status"] == "active"
        and existing["role"] == "leader" and selected != "leader"
    ):
        raise AllianceOperationError("请先把首领移交给其他成员", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        if selected == "leader":
            execute_sql(
                conn,
                """UPDATE alliance_members SET role='admin', updated_at=:updated_at
                   WHERE alliance_id=:alliance_id AND role='leader' AND status='active'""",
                {"updated_at": timestamp, "alliance_id": int(alliance_id)},
            )
        if existing is None:
            inserted = _one(
                conn,
                """INSERT INTO alliance_members
                   (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                   VALUES (:alliance_id, :user_id, :role, 'active',
                           :joined_at, :created_at, :updated_at)
                   RETURNING id""",
                {
                    "alliance_id": int(alliance_id), "user_id": int(target_user["id"]),
                    "role": selected, "joined_at": timestamp, "created_at": timestamp,
                    "updated_at": timestamp,
                },
            )
            member_id = int(inserted["id"])
            before = None
        else:
            member_id = int(existing["id"])
            before = {"role": existing["role"], "status": existing["status"]}
            execute_sql(
                conn,
                """UPDATE alliance_members
                   SET role=:role, status='active', joined_at=COALESCE(joined_at, :joined_at),
                       updated_at=:updated_at WHERE id=:id""",
                {
                    "role": selected, "joined_at": timestamp,
                    "updated_at": timestamp, "id": member_id,
                },
            )
        details = {"member_id": member_id, "before": before, "role": selected}
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action="platform_member_added", entity_type="alliance_member",
            entity_id=member_id, details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_member_added",
            entity_type="alliance_member", entity_id=member_id,
            details={"alliance_id": int(alliance_id), **details}, timestamp=timestamp,
        )
    return {"member_id": member_id, "role": selected, "status": "active"}


@retry_postgres_deadlock
def platform_set_alliance_member_role(
    conn,
    openid: str,
    alliance_id: int,
    member_id: int,
    role: str,
    *,
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    selected = str(role or "").strip()
    if selected not in {"member", "admin", "leader"}:
        raise AllianceOperationError("不支持的联盟角色", status_code=422)
    target = _platform_member_target(conn, alliance_id, member_id)
    if target["status"] != "active":
        raise AllianceOperationError("只能调整有效成员的角色", status_code=409)
    if target["role"] == "leader" and selected != "leader":
        raise AllianceOperationError("请先把首领移交给其他成员", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        if selected == "leader":
            execute_sql(
                conn,
                """UPDATE alliance_members SET role='admin', updated_at=:updated_at
                   WHERE alliance_id=:alliance_id AND role='leader' AND status='active'
                     AND id!=:member_id""",
                {
                    "updated_at": timestamp, "alliance_id": int(alliance_id),
                    "member_id": int(member_id),
                },
            )
        execute_sql(
            conn,
            "UPDATE alliance_members SET role=:role, updated_at=:updated_at WHERE id=:id",
            {"role": selected, "updated_at": timestamp, "id": int(member_id)},
        )
        action = "platform_leader_assigned" if selected == "leader" else "platform_member_role_updated"
        details = {"before": target["role"], "after": selected}
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action=action, entity_type="alliance_member", entity_id=int(member_id),
            details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action=action,
            entity_type="alliance_member", entity_id=int(member_id),
            details={"alliance_id": int(alliance_id), **details}, timestamp=timestamp,
        )
    return {"member_id": int(member_id), "role": selected, "status": "active"}


@retry_postgres_deadlock
def platform_remove_alliance_member(
    conn,
    openid: str,
    alliance_id: int,
    member_id: int,
    *,
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    target = _platform_member_target(conn, alliance_id, member_id)
    if target["status"] != "active":
        raise AllianceOperationError("该成员已经不是有效成员", status_code=409)
    if target["role"] == "leader":
        raise AllianceOperationError("请先把首领移交给其他成员", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliance_members SET status='removed', updated_at=:updated_at WHERE id=:id",
            {"updated_at": timestamp, "id": int(member_id)},
        )
        details = {"before_role": target["role"], "status": "removed"}
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action="platform_member_removed", entity_type="alliance_member",
            entity_id=int(member_id), details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_member_removed",
            entity_type="alliance_member", entity_id=int(member_id),
            details={"alliance_id": int(alliance_id), **details}, timestamp=timestamp,
        )
    return {"member_id": int(member_id), "status": "removed"}


@retry_postgres_deadlock
def add_alliance_member_by_openid(
    conn,
    openid: str,
    alliance_id: int,
    target_openid: str,
    role: str = "member",
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"admin", "leader"})
    selected_role = str(role or "member").strip()
    if selected_role not in {"member", "admin"}:
        raise AllianceOperationError("只能添加普通成员或管理员", status_code=422)
    if actor["role"] == "admin" and selected_role != "member":
        raise AllianceOperationError("管理员只能添加普通成员", status_code=403)
    normalized_openid = str(target_openid or "").strip()
    if not normalized_openid:
        raise AllianceOperationError("请输入 OpenID", status_code=422)
    target = _one(conn, "SELECT id FROM wechat_users WHERE openid=:openid", {"openid": normalized_openid})
    if target is None:
        raise AllianceOperationError("未找到该用户，请让对方先登录小程序", status_code=404)
    existing = _one(
        conn,
        """SELECT id, role, status FROM alliance_members
           WHERE alliance_id=:alliance_id AND user_id=:user_id""",
        {"alliance_id": int(alliance_id), "user_id": int(target["id"])},
    )
    if existing is not None and existing["status"] == "blocked":
        raise AllianceOperationError("该用户已被联盟封禁，请先由后台处理", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        if existing is None:
            inserted = _one(
                conn,
                """INSERT INTO alliance_members
                   (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                   VALUES (:alliance_id, :user_id, :role, 'active',
                           :joined_at, :created_at, :updated_at)
                   RETURNING id""",
                {
                    "alliance_id": int(alliance_id), "user_id": int(target["id"]),
                    "role": selected_role, "joined_at": timestamp,
                    "created_at": timestamp, "updated_at": timestamp,
                },
            )
            member_id = int(inserted["id"])
        else:
            member_id = int(existing["id"])
            execute_sql(
                conn,
                """UPDATE alliance_members
                   SET role=:role, status='active', joined_at=COALESCE(joined_at, :joined_at),
                       updated_at=:updated_at WHERE id=:id""",
                {
                    "role": selected_role, "joined_at": timestamp,
                    "updated_at": timestamp, "id": member_id,
                },
            )
        execute_sql(
            conn,
            """DELETE FROM alliance_join_requests
               WHERE alliance_id=:alliance_id AND user_id=:user_id AND status='pending'""",
            {"alliance_id": int(alliance_id), "user_id": int(target["id"])},
        )
        execute_sql(
            conn,
            """INSERT INTO alliance_visits
               (user_id, alliance_id, is_default, first_visited_at, last_visited_at)
               VALUES (:user_id, :alliance_id, 0, :first_visited_at, :last_visited_at)
               ON CONFLICT(user_id, alliance_id) DO UPDATE SET
                   last_visited_at=excluded.last_visited_at""",
            {
                "user_id": int(target["id"]), "alliance_id": int(alliance_id),
                "first_visited_at": timestamp, "last_visited_at": timestamp,
            },
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_member_added_by_openid", entity_type="alliance_member",
            entity_id=member_id, details={"role": selected_role}, timestamp=timestamp,
        )
    return {"member_id": member_id, "role": selected_role, "status": "active"}


@retry_postgres_deadlock
def set_alliance_member_role(
    conn,
    openid: str,
    alliance_id: int,
    member_id: int,
    role: str,
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"leader"})
    selected = str(role or "").strip()
    if selected not in {"member", "admin", "leader"}:
        raise AllianceOperationError("不支持的联盟角色", status_code=422)
    target = _one(
        conn,
        """SELECT members.*, users.id AS target_user_id
           FROM alliance_members AS members
           JOIN wechat_users AS users ON users.id=members.user_id
           WHERE members.id=:member_id AND members.alliance_id=:alliance_id
             AND members.status='active'""",
        {"member_id": int(member_id), "alliance_id": int(alliance_id)},
    )
    if target is None:
        raise AllianceOperationError("联盟成员不存在", status_code=404)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        if selected == "leader":
            if int(target["user_id"]) == int(actor["user_id"]):
                return {"member_id": int(member_id), "role": "leader"}
            execute_sql(
                conn,
                """UPDATE alliance_members SET role='admin', updated_at=:updated_at
                   WHERE alliance_id=:alliance_id AND user_id=:user_id
                     AND role='leader' AND status='active'""",
                {
                    "updated_at": timestamp, "alliance_id": int(alliance_id),
                    "user_id": int(actor["user_id"]),
                },
            )
        elif int(target["user_id"]) == int(actor["user_id"]):
            raise AllianceOperationError("首领不能直接降低自己的权限，请先移交首领", status_code=409)
        execute_sql(
            conn,
            "UPDATE alliance_members SET role=:role, updated_at=:updated_at WHERE id=:id",
            {"role": selected, "updated_at": timestamp, "id": int(member_id)},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_leader_transferred" if selected == "leader" else "alliance_member_role_updated",
            entity_type="alliance_member", entity_id=int(member_id),
            details={"before": target["role"], "after": selected}, timestamp=timestamp,
        )
    return {"member_id": int(member_id), "role": selected}


@retry_postgres_deadlock
def remove_alliance_member(
    conn,
    openid: str,
    alliance_id: int,
    member_id: int,
    *,
    block: bool = False,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"admin", "leader"})
    target = _one(
        conn,
        """SELECT * FROM alliance_members
           WHERE id=:member_id AND alliance_id=:alliance_id AND status='active'""",
        {"member_id": int(member_id), "alliance_id": int(alliance_id)},
    )
    if target is None:
        raise AllianceOperationError("联盟成员不存在", status_code=404)
    if target["role"] == "leader" or int(target["user_id"]) == int(actor["user_id"]):
        raise AllianceOperationError("不能移除联盟首领或自己", status_code=409)
    if actor["role"] == "admin" and target["role"] != "member":
        raise AllianceOperationError("管理员只能移除普通成员", status_code=403)
    timestamp = _iso(now)
    selected = "blocked" if block else "removed"
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliance_members SET status=:status, updated_at=:updated_at WHERE id=:id",
            {"status": selected, "updated_at": timestamp, "id": int(member_id)},
        )
        execute_sql(
            conn,
            "DELETE FROM alliance_visits WHERE alliance_id=:alliance_id AND user_id=:user_id",
            {"alliance_id": int(alliance_id), "user_id": int(target["user_id"])},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_member_blocked" if block else "alliance_member_removed",
            entity_type="alliance_member", entity_id=int(member_id),
            details={"previous_role": target["role"]}, timestamp=timestamp,
        )
    return {"member_id": int(member_id), "status": selected}


@retry_postgres_deadlock
def leave_alliance(
    conn,
    openid: str,
    alliance_id: int,
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id)
    if actor["role"] == "leader":
        raise AllianceOperationError("联盟首领请先移交首领后再退出", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliance_members SET status='left', updated_at=:updated_at WHERE id=:id",
            {"updated_at": timestamp, "id": int(actor["member_id"])},
        )
        execute_sql(
            conn,
            "DELETE FROM alliance_visits WHERE alliance_id=:alliance_id AND user_id=:user_id",
            {"alliance_id": int(alliance_id), "user_id": int(actor["user_id"])},
        )
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_member_left", entity_type="alliance_member",
            entity_id=int(actor["member_id"]),
            details={"previous_role": actor["role"]}, timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "status": "left"}


@retry_postgres_deadlock
def archive_alliance(
    conn,
    openid: str,
    alliance_id: int,
    confirmation_name: str,
    *,
    now: datetime | None = None,
) -> dict:
    actor = _member(conn, openid, alliance_id, roles={"leader"})
    if actor["plan_code"] == "internal":
        raise AllianceOperationError("内置联盟不能在小程序中删除", status_code=403)
    if str(confirmation_name or "").strip() != actor["name"]:
        raise AllianceOperationError("请输入完整联盟名称确认删除", status_code=422)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["user_id"]),
            action="alliance_archived", entity_type="alliance",
            entity_id=int(alliance_id), details={"name": actor["name"]}, timestamp=timestamp,
        )
        execute_sql(
            conn,
            """UPDATE alliance_clans SET status='inactive', updated_at=:updated_at
               WHERE alliance_id=:alliance_id AND status='active'""",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            """UPDATE alliance_members SET status='left', updated_at=:updated_at
               WHERE alliance_id=:alliance_id AND status='active'""",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn, "DELETE FROM alliance_visits WHERE alliance_id=:alliance_id",
            {"alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliances SET status='archived', updated_at=:updated_at WHERE id=:id",
            {"updated_at": timestamp, "id": int(alliance_id)},
        )
    return {"alliance_id": int(alliance_id), "status": "archived"}


@retry_postgres_deadlock
def grant_alliance_plan(
    conn,
    openid: str,
    alliance_id: int,
    *,
    plan_code: str,
    expires_at: str | None,
    note: str = "",
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    if plan_code not in ACTIVE_PLAN_CODES:
        raise AllianceOperationError("不支持的套餐", status_code=422)
    plan = _one(
        conn,
        "SELECT max_clans FROM alliance_plans WHERE plan_code=:plan_code AND status='active'",
        {"plan_code": plan_code},
    )
    if plan is None:
        raise AllianceOperationError("套餐不存在或已停用", status_code=404)
    active_clan_count = _one(
        conn,
        "SELECT COUNT(*) AS active_count FROM alliance_clans "
        "WHERE alliance_id=:alliance_id AND status='active'",
        {"alliance_id": int(alliance_id)},
    )
    active_clans = int(active_clan_count["active_count"])
    if active_clans > int(plan["max_clans"]):
        raise AllianceOperationError("目标套餐容量小于当前有效部落数量", status_code=409)
    current = _now(now)
    timestamp = _iso(current)
    expiry = _parse_time(expires_at)
    if plan_requires_expiry(plan_code) and expiry is None:
        raise AllianceOperationError("会员权益必须设置有效期", status_code=422)
    if not plan_requires_expiry(plan_code) and expiry is not None:
        raise AllianceOperationError("仅会员权益支持设置到期时间", status_code=422)
    if expiry is not None and expiry <= current:
        raise AllianceOperationError("套餐到期时间必须晚于当前时间", status_code=422)
    with transaction_scope(conn, write=True):
        alliance = _one(
            conn, "SELECT plan_code FROM alliances WHERE id=:alliance_id",
            {"alliance_id": int(alliance_id)},
        )
        if alliance is None:
            raise AllianceOperationError("联盟不存在", status_code=404)
        execute_sql(
            conn,
            """UPDATE alliance_plan_grants SET status='revoked', updated_at=:updated_at
               WHERE alliance_id=:alliance_id AND status='active'""",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            """INSERT INTO alliance_plan_grants
               (alliance_id, plan_code, status, starts_at, expires_at,
                granted_by_user_id, note, created_at, updated_at)
               VALUES (:alliance_id, :plan_code, 'active', :starts_at, :expires_at,
                       :granted_by_user_id, :note, :created_at, :updated_at)""",
            {
                "alliance_id": int(alliance_id), "plan_code": plan_code,
                "starts_at": timestamp, "expires_at": _iso(expiry) if expiry else None,
                "granted_by_user_id": actor["id"], "note": note[:500],
                "created_at": timestamp, "updated_at": timestamp,
            },
        )
        execute_sql(
            conn,
            "UPDATE alliances SET plan_code=:plan_code, updated_at=:updated_at WHERE id=:id",
            {"plan_code": plan_code, "updated_at": timestamp, "id": int(alliance_id)},
        )
        details = {
            "before": alliance["plan_code"], "after": plan_code,
            "expires_at": _iso(expiry) if expiry else None, "note": note[:500],
        }
        _alliance_audit(
            conn, alliance_id=alliance_id, actor_user_id=int(actor["id"]),
            action="alliance_plan_granted", entity_type="alliance_plan",
            entity_id=plan_code, details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_plan_granted",
            entity_type="alliance", entity_id=int(alliance_id),
            details=details, timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "plan_code": plan_code, "expires_at": _iso(expiry) if expiry else None}


@retry_postgres_deadlock
def reconcile_expired_plan_grants(
    conn: Any,
    *,
    transaction: Callable[..., AbstractContextManager],
    now: datetime | None = None,
) -> dict:
    current = _now(now)
    timestamp = _iso(current)
    downgrade_before = current - timedelta(days=7)
    expired = 0
    deactivated = 0
    with transaction(write=True):
        rows = [row_to_dict(row) for row in execute_sql(
            conn,
            f"""SELECT grants.id, grants.alliance_id, grants.plan_code, grants.expires_at
               FROM alliance_plan_grants AS grants
               WHERE grants.status='active' AND grants.plan_code IN {TIME_LIMITED_PLAN_SQL}
                 AND grants.expires_at IS NOT NULL
               ORDER BY grants.id""",
        ).fetchall()]
        rows = [
            row for row in rows
            if (expiry := _parse_time(row["expires_at"])) is not None
            and expiry <= downgrade_before
        ]
        free_plan = row_to_dict(execute_sql(
            conn,
            "SELECT max_clans FROM alliance_plans WHERE plan_code='free' AND status='active'",
        ).fetchone())
        free_limit = int(free_plan["max_clans"]) if free_plan else 3
        for row in rows:
            execute_sql(
                conn,
                "UPDATE alliance_plan_grants SET status='expired', updated_at=:updated_at WHERE id=:id",
                {"updated_at": timestamp, "id": row["id"]},
            )
            # Keep the oldest subscribed clans within the free-plan capacity;
            # private subscription rows are retained and public facts are untouched.
            active_clans = [row_to_dict(clan) for clan in execute_sql(
                conn,
                """SELECT id FROM alliance_clans
                   WHERE alliance_id=:alliance_id AND status='active'
                   ORDER BY sort_order, id""",
                {"alliance_id": row["alliance_id"]},
            ).fetchall()]
            extras = active_clans[free_limit:]
            for extra in extras:
                execute_sql(
                    conn,
                    "UPDATE alliance_clans SET status='inactive', updated_at=:updated_at WHERE id=:id",
                    {"updated_at": timestamp, "id": extra["id"]},
                )
            deactivated += len(extras)
            execute_sql(
                conn,
                """UPDATE alliances
                   SET plan_code='free', clan_limit_override=NULL, updated_at=:updated_at
                   WHERE id=:id""",
                {"updated_at": timestamp, "id": row["alliance_id"]},
            )
            execute_sql(
                conn,
                """INSERT INTO alliance_plan_grants
                   (alliance_id, plan_code, status, starts_at, expires_at,
                    granted_by_user_id, note, created_at, updated_at)
                   VALUES (:alliance_id, 'free', 'active', :starts_at, NULL, NULL,
                           '会员权益宽限期结束后自动降级', :created_at, :updated_at)""",
                {
                    "alliance_id": row["alliance_id"], "starts_at": timestamp,
                    "created_at": timestamp, "updated_at": timestamp,
                },
            )
            _alliance_audit(
                conn, alliance_id=int(row["alliance_id"]), actor_user_id=None,
                action="alliance_plan_expired", entity_type="alliance_plan",
                entity_id=row["plan_code"],
                details={
                    "expires_at": row["expires_at"], "grace_days": 7,
                    "downgraded_to": "free", "deactivated_clans": len(extras),
                },
                timestamp=timestamp,
            )
            expired += 1
    return {"expired_grants": expired, "deactivated_clans": deactivated}


@retry_postgres_deadlock
def set_alliance_status(
    conn,
    openid: str,
    alliance_id: int,
    status: str,
    *,
    note: str = "",
    now: datetime | None = None,
) -> dict:
    actor = require_platform_admin(conn, openid)
    selected = str(status or "").strip()
    if selected not in {"active", "suspended"}:
        raise AllianceOperationError("不支持的联盟状态", status_code=422)
    row = _one(conn, "SELECT status FROM alliances WHERE id=:id", {"id": int(alliance_id)})
    if row is None:
        raise AllianceOperationError("联盟不存在", status_code=404)
    if row["status"] == "archived":
        raise AllianceOperationError("已删除联盟不能恢复", status_code=409)
    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliances SET status=:status, updated_at=:updated_at WHERE id=:id",
            {"status": selected, "updated_at": timestamp, "id": int(alliance_id)},
        )
        details = {"before": row["status"], "after": selected, "note": note[:500]}
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_status_updated",
            entity_type="alliance", entity_id=int(alliance_id), details=details,
            timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "status": selected}


@retry_postgres_deadlock
def archive_suspended_alliance(
    conn,
    openid: str,
    alliance_id: int,
    confirmation_name: str,
    *,
    now: datetime | None = None,
) -> dict:
    """由超级管理员软删除已停用联盟，保留历史事实和审计。"""
    actor = require_platform_admin(conn, openid)
    row = _one(
        conn, "SELECT name, status FROM alliances WHERE id=:id", {"id": int(alliance_id)},
    )
    if row is None:
        raise AllianceOperationError("联盟不存在", status_code=404)
    if row["status"] != "suspended":
        raise AllianceOperationError("请先停用联盟，再执行删除", status_code=409)
    if str(confirmation_name or "").strip() != row["name"]:
        raise AllianceOperationError("请输入完整联盟名称确认删除", status_code=422)

    timestamp = _iso(now)
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliance_clans SET status='inactive', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='active'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliance_members SET status='left', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='active'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliance_share_links SET status='revoked', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='active'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliance_join_requests SET status='cancelled', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='pending'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliance_plan_grants SET status='revoked', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='active'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE sync_interests SET status='inactive', updated_at=:updated_at "
            "WHERE alliance_id=:alliance_id AND status='active'",
            {"updated_at": timestamp, "alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn, "DELETE FROM alliance_visits WHERE alliance_id=:alliance_id",
            {"alliance_id": int(alliance_id)},
        )
        execute_sql(
            conn,
            "UPDATE alliances SET status='archived', updated_at=:updated_at WHERE id=:id",
            {"updated_at": timestamp, "id": int(alliance_id)},
        )
        details = {"before": "suspended", "after": "archived", "name": row["name"]}
        _alliance_audit(
            conn, alliance_id=int(alliance_id), actor_user_id=int(actor["id"]),
            action="alliance_archived_by_platform", entity_type="alliance",
            entity_id=int(alliance_id), details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_archived",
            entity_type="alliance", entity_id=int(alliance_id), details=details,
            timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "status": "archived"}


def platform_dashboard(conn, openid: str, *, search: str = "") -> dict:
    require_platform_admin(conn, openid)
    search_text = search.strip()
    keyword = f"%{search_text}%"
    rows = _all(
        conn,
        """SELECT alliances.id, alliances.alliance_key, alliances.name, alliances.status,
                  alliances.plan_code, alliances.created_at,
                  COUNT(DISTINCT CASE WHEN members.status='active' THEN members.id END) AS member_count,
                  COUNT(DISTINCT CASE WHEN clans.status='active' THEN clans.id END) AS clan_count,
                  COUNT(DISTINCT CASE
                      WHEN clans.status='active' AND clans.verification_status='verified'
                      THEN clans.id END) AS verified_count,
                  grants.status AS grant_status,
                  grants.expires_at
           FROM alliances
           LEFT JOIN alliance_members AS members ON members.alliance_id=alliances.id
           LEFT JOIN alliance_clans AS clans ON clans.alliance_id=alliances.id
           LEFT JOIN alliance_plan_grants AS grants
             ON grants.id=(SELECT MAX(g.id) FROM alliance_plan_grants AS g WHERE g.alliance_id=alliances.id)
           WHERE alliances.status != 'archived'
             AND (:search='' OR LOWER(alliances.name) LIKE LOWER(:keyword)
                  OR LOWER(alliances.alliance_key) LIKE LOWER(:keyword))
           GROUP BY alliances.id, grants.status, grants.expires_at
           ORDER BY CASE alliances.status WHEN 'active' THEN 0 ELSE 1 END, alliances.id DESC
           LIMIT 200""",
        {"search": search_text, "keyword": keyword},
    )
    current = _now()
    for row in rows:
        row["grant_status"] = _effective_grant_status(
            row["grant_status"], row["expires_at"], now=current,
        )
    queue = {
        f"{row['mode']}:{row['status']}": int(row["count"])
        for row in _all(
            conn, "SELECT mode, status, COUNT(*) AS count FROM sync_tasks GROUP BY mode, status",
        )
    }
    verification_rows = _all(
        conn,
        """SELECT clans.clan_tag, COUNT(DISTINCT clans.alliance_id) AS alliance_count,
                  clans.alliance_id, alliances.name AS alliance_name
           FROM alliance_clans AS clans
           JOIN alliances ON alliances.id=clans.alliance_id AND alliances.status='active'
           WHERE clans.status='active' AND clans.verification_status='verified'
           GROUP BY clans.clan_tag, clans.alliance_id, alliances.name
           ORDER BY clans.clan_tag, alliances.name""",
    )
    verification_groups: dict[str, dict[str, Any]] = {}
    for row in verification_rows:
        group = verification_groups.setdefault(row["clan_tag"], {
            "clan_tag": row["clan_tag"], "alliance_ids": set(), "alliance_names": [],
        })
        group["alliance_ids"].add(row["alliance_id"])
        group["alliance_names"].append(row["alliance_name"])
    multi_alliance_verifications = [
        {
            "clan_tag": tag,
            "alliance_count": len(group["alliance_ids"]),
            "alliance_names": ",".join(group["alliance_names"]),
        }
        for tag, group in verification_groups.items()
        if len(group["alliance_ids"]) > 1
    ]
    return {
        "settings": free_registration_policy(conn),
        "alliances": rows,
        "queue": queue,
        # 旧字段保留给已发布的小程序；新版使用符合当前业务语义的新字段。
        "verification_conflicts": multi_alliance_verifications,
        "multi_alliance_verifications": multi_alliance_verifications,
        "audit": _all(
            conn,
            """SELECT action, entity_type, entity_id, created_at
               FROM platform_audit_events ORDER BY id DESC LIMIT 50""",
        ),
    }


def platform_alliance_detail(
    conn,
    openid: str,
    alliance_id: int,
) -> dict:
    require_platform_admin(conn, openid)
    alliance = _one(
        conn,
        """SELECT alliances.id, alliances.alliance_key, alliances.name,
                  alliances.status, alliances.plan_code, alliances.created_at,
                  grants.status AS grant_status,
                  grants.starts_at,
                  grants.expires_at, grants.note AS grant_note
           FROM alliances
           LEFT JOIN alliance_plan_grants AS grants
             ON grants.id=(SELECT MAX(g.id) FROM alliance_plan_grants AS g
                           WHERE g.alliance_id=alliances.id)
           WHERE alliances.id=:alliance_id""",
        {"alliance_id": int(alliance_id)},
    )
    if alliance is None:
        raise AllianceOperationError("联盟不存在", status_code=404)
    alliance["grant_status"] = _effective_grant_status(
        alliance["grant_status"], alliance["expires_at"],
    )
    clans = _all(
        conn,
        """SELECT id, clan_tag, clan_name, category, status,
                  verification_status, verified_at
           FROM alliance_clans WHERE alliance_id=:alliance_id ORDER BY sort_order, id""",
        {"alliance_id": int(alliance_id)},
    )
    members = _all(
        conn,
        """SELECT members.id, members.role, members.status, members.joined_at,
                  users.openid, users.nickname, users.account_name, users.player_tag
           FROM alliance_members AS members
           JOIN wechat_users AS users ON users.id=members.user_id
           WHERE members.alliance_id=:alliance_id
           ORDER BY members.id""",
        {"alliance_id": int(alliance_id)},
    )
    audits = _all(
        conn,
        """SELECT action, entity_type, entity_id, details_json, created_at
           FROM alliance_audit_events WHERE alliance_id=:alliance_id ORDER BY id DESC LIMIT 100""",
        {"alliance_id": int(alliance_id)},
    )
    return {"alliance": alliance, "clans": clans, "members": members, "audit": audits}


@retry_postgres_deadlock
def platform_rename_alliance(
    conn,
    openid: str,
    alliance_id: int,
    name: str,
    *,
    now: datetime | None = None,
) -> dict:
    """由超级管理员修改联盟名称，并同时保留联盟与平台审计。"""
    actor = require_platform_admin(conn, openid)
    display_name = str(name or "").strip()
    if not display_name:
        raise AllianceOperationError("联盟名称不能为空", status_code=422)
    if len(display_name) > 30:
        raise AllianceOperationError("联盟名称不能超过 30 个字符", status_code=422)
    row = _one(
        conn, "SELECT name, status FROM alliances WHERE id=:id", {"id": int(alliance_id)},
    )
    if row is None:
        raise AllianceOperationError("联盟不存在", status_code=404)
    if row["status"] == "archived":
        raise AllianceOperationError("已删除联盟不能修改", status_code=409)
    timestamp = _iso(now)
    details = {"before": row["name"], "after": display_name}
    with transaction_scope(conn, write=True):
        execute_sql(
            conn,
            "UPDATE alliances SET name=:name, updated_at=:updated_at WHERE id=:id",
            {"name": display_name, "updated_at": timestamp, "id": int(alliance_id)},
        )
        _alliance_audit(
            conn, alliance_id=int(alliance_id), actor_user_id=int(actor["id"]),
            action="alliance_renamed_by_platform", entity_type="alliance",
            entity_id=int(alliance_id), details=details, timestamp=timestamp,
        )
        _platform_audit(
            conn, actor_user_id=int(actor["id"]), action="alliance_renamed",
            entity_type="alliance", entity_id=int(alliance_id), details=details,
            timestamp=timestamp,
        )
    return {"alliance_id": int(alliance_id), "name": display_name}
