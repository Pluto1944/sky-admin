from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

import api_server.alliance_operations_routes as alliance_operations_routes
import api_server.alliance_routes as alliance_routes
import scripts.scheduler as scheduler
import modules.alliance.cwl_config as cwl_config
import modules.alliance.free_alliance as free_alliance
import modules.alliance.operations as alliance_operations
from modules.alliance.access import resolve_alliance_context
from modules.alliance.cwl_config import add_team, confirm_season, create_season
from modules.alliance.free_alliance import (
    FreeAllianceError,
    archive_free_alliance,
    create_free_alliance,
    enqueue_initialization,
    free_alliance_capability,
    page_refresh_status,
    reconcile_sync_targets,
    rename_free_alliance,
    request_manual_refresh,
    request_page_refresh,
    subscribe_free_clan,
    subscription_status,
)
from modules.alliance.migration import apply_sky_migration
from modules.alliance.operations import create_share_link


NOW = datetime(2026, 10, 11, 8, 0, tzinfo=timezone.utc)
NOW_TEXT = NOW.isoformat(timespec="seconds")
SKY_CLANS = [{"tag": "#2QQ", "name": "苍穹战营", "category": "combat", "enabled": True}]


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


def _user(db, openid: str) -> int:
    cursor = db.conn.execute(
        """INSERT INTO wechat_users (openid, role, created_at, updated_at)
           VALUES (?, 'member', ?, ?)""",
        (openid, NOW_TEXT, NOW_TEXT),
    )
    db.conn.commit()
    return int(cursor.lastrowid)


@pytest.fixture
def m5(db, monkeypatch):
    # Route calls do not accept a clock argument. Keep their expiry/month checks
    # on the same clock as the fixtures, without bypassing validation rules.
    for module in (alliance_operations, cwl_config, free_alliance):
        monkeypatch.setattr(module, "datetime", FrozenDateTime)
    apply_sky_migration(db.conn, SKY_CLANS, now=NOW_TEXT)
    monkeypatch.setenv("M5_FREE_ALLIANCE_ENABLED", "true")
    monkeypatch.setenv("M5_FREE_ALLIANCE_OPENIDS", "")
    monkeypatch.setenv("SYNC_QUEUE_WORKER_ENABLED", "true")
    monkeypatch.setenv(
        "SYNC_QUEUE_LIVE_TYPES", "clan_profile,clan_members,current_war,cwl_live",
    )
    _user(db, "owner-a")
    _user(db, "owner-b")
    db.conn.executemany(
        """INSERT INTO platform_settings
           (setting_key, value_json, updated_by_user_id, updated_at)
           VALUES (?, ?, NULL, ?)""",
        (
            ("free_registration_enabled", "true", NOW_TEXT),
            ("free_registration_limit", "20", NOW_TEXT),
        ),
    )
    db.conn.commit()
    return db


def test_create_rename_subscribe_and_audit_without_granting_management(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    assert free_alliance_capability(m5.conn, "owner-a")["can_create"] is False
    rename_free_alliance(m5.conn, "owner-a", alliance_id, "秋雨小队", now=NOW)
    clan = subscribe_free_clan(
        m5.conn,
        "owner-a",
        alliance_id,
        clan_tag="2qq",
        clan_name="云深不知处 战营",
        category="combat",
        now=NOW,
    )

    context = resolve_alliance_context(m5.conn, "owner-a", alliance_id)
    assert context is not None
    assert context.alliance_name == "秋雨小队"
    assert context.role == "leader"
    assert context.plan_code == "free"
    assert clan["clan_tag"] == "#2QQ"
    assert context.clan("#2QQ").effective_access == "member"
    assert m5.conn.execute(
        "SELECT COUNT(*) FROM alliance_audit_events WHERE alliance_id=?",
        (alliance_id,),
    ).fetchone()[0] == 3

    with pytest.raises(FreeAllianceError, match="只能创建一个"):
        create_free_alliance(m5.conn, "owner-a", now=NOW)


def test_subscription_rejects_unreviewed_replacement_and_invalid_category(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="normal", now=NOW,
    )
    with pytest.raises(FreeAllianceError, match="暂不支持直接更换"):
        subscribe_free_clan(
            m5.conn, "owner-a", alliance_id,
            clan_tag="#9PY", category="normal", now=NOW,
        )
    with pytest.raises(FreeAllianceError, match="仅支持"):
        subscribe_free_clan(
            m5.conn, "owner-a", alliance_id,
            clan_tag="#2QQ", category="other", now=NOW,
        )


def test_shared_clan_initialization_creates_one_target_and_deduplicates_tasks(m5):
    alliance_a = create_free_alliance(m5.conn, "owner-a", now=NOW)
    alliance_b = create_free_alliance(m5.conn, "owner-b", now=NOW)
    for openid, alliance_id in (("owner-a", alliance_a), ("owner-b", alliance_b)):
        subscribe_free_clan(
            m5.conn, openid, alliance_id,
            clan_tag="#9PY", category="combat", now=NOW,
        )
        context = resolve_alliance_context(m5.conn, openid, alliance_id)
        enqueue_initialization(
            m5.conn,
            transaction=m5.transaction,
            alliance_id=alliance_id,
            clan_tag="#9PY",
            actor_user_id=context.user_id,
            now=NOW,
        )

    targets = m5.conn.execute(
        """SELECT resource_type, interest_count, alliance_count
           FROM sync_targets WHERE resource_key='#9PY' AND status='active'
           ORDER BY resource_type"""
    ).fetchall()
    assert [(row["resource_type"], row["interest_count"], row["alliance_count"]) for row in targets] == [
        ("clan_members", 2, 2),
        ("clan_profile", 2, 2),
        ("current_war", 2, 2),
    ]
    assert m5.conn.execute(
        """SELECT COUNT(*) FROM sync_tasks
           WHERE resource_key='#9PY' AND mode='live'
             AND status IN ('pending','running','retry_wait')"""
    ).fetchone()[0] == 3


def test_initialization_reuses_fresh_cache_and_manual_refresh_has_shared_cooldown(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="combat", now=NOW,
    )
    m5.conn.execute(
        """INSERT INTO clan_profile_cache
           (clan_tag, clan_name, category, status, data_json, updated_at, attempted_at)
           VALUES ('#2QQ', '缓存部落', 'combat', 'success', '{}', ?, ?)""",
        (NOW_TEXT, NOW_TEXT),
    )
    m5.conn.commit()
    context = resolve_alliance_context(m5.conn, "owner-a", alliance_id)
    initialized = enqueue_initialization(
        m5.conn, transaction=m5.transaction,
        alliance_id=alliance_id, clan_tag="#2QQ",
        actor_user_id=context.user_id, now=NOW,
    )
    assert next(item for item in initialized if item["resource_type"] == "clan_profile")["reason"] == "cache_fresh"
    assert m5.conn.execute(
        "SELECT COUNT(*) FROM sync_tasks WHERE resource_type='clan_profile' AND resource_key='#2QQ'"
    ).fetchone()[0] == 0

    first = request_manual_refresh(
        m5.conn, "owner-a", alliance_id, "#2QQ", transaction=m5.transaction,
        now=NOW + timedelta(minutes=2),
    )
    second = request_manual_refresh(
        m5.conn, "owner-a", alliance_id, "#2QQ", transaction=m5.transaction,
        now=NOW + timedelta(minutes=3),
    )
    assert first[0]["reason"] in {"queued", "deduplicated"}
    assert second[0]["accepted"] is False
    assert second[0]["reason"] in {"deduplicated", "cooldown"}


def test_page_refresh_allows_share_visitor_and_keeps_resource_scope(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="combat", now=NOW,
    )
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)
    shared = create_share_link(
        m5.conn, "owner-a", alliance_id, share_type="browse", now=NOW,
    )
    context = alliance_routes.alliance_view_context(
        alliance_id, user=None, share_token=shared["token"], db=m5,
    )
    assert context.role == "visitor"

    response = alliance_routes.request_alliance_page_refresh(
        alliance_id,
        alliance_routes.PageRefreshInput(
            clan_tag="#2QQ", resource_types=["clan_members"],
        ),
        context=context,
        db=m5,
    )
    assert response["results"][0]["reason"] in {"queued", "deduplicated"}
    assert response["refresh"]["allowed"] is True
    assert response["refresh"]["resources"][0]["can_request"] is False
    audit = m5.conn.execute(
        """SELECT actor_user_id, details_json FROM alliance_audit_events
               WHERE alliance_id=? AND action='page_refresh_requested'
           ORDER BY id DESC LIMIT 1""",
        (alliance_id,),
    ).fetchone()
    assert audit["actor_user_id"] is None
    assert '"access_kind": "visitor"' in audit["details_json"]
    assert shared["token"] not in audit["details_json"]

    with pytest.raises(HTTPException) as exc_info:
        alliance_routes.request_alliance_page_refresh(
            alliance_id,
            alliance_routes.PageRefreshInput(
                clan_tag="#9PY", resource_types=["clan_members"],
            ),
            context=context,
            db=m5,
        )
    assert exc_info.value.status_code == 404


def test_standard_supports_on_demand_refresh_but_premium_uses_automatic_refresh(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="combat", now=NOW,
    )
    m5.conn.execute(
        "UPDATE alliances SET plan_code='standard' WHERE id=?", (alliance_id,),
    )
    m5.conn.execute(
        """INSERT INTO alliance_plan_grants
           (alliance_id, plan_code, status, starts_at, expires_at,
            created_at, updated_at)
           VALUES (?, 'standard', 'active', ?, '2027-10-11T08:00:00+00:00', ?, ?)""",
        (alliance_id, NOW_TEXT, NOW_TEXT, NOW_TEXT),
    )
    m5.conn.commit()
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)

    result = request_manual_refresh(
        m5.conn, "owner-a", alliance_id, "#2QQ",
        transaction=m5.transaction,
        resource_types=["current_war"], now=NOW,
    )
    assert result[0]["reason"] in {"queued", "deduplicated"}
    status = page_refresh_status(
        m5.conn, alliance_id, "#2QQ", resource_types=["current_war"], now=NOW,
    )
    assert status["allowed"] is True

    m5.conn.execute(
        "UPDATE alliances SET plan_code='premium' WHERE id=?", (alliance_id,),
    )
    m5.conn.commit()
    with pytest.raises(FreeAllianceError, match="自动刷新"):
        request_manual_refresh(
            m5.conn, "owner-a", alliance_id, "#2QQ",
            transaction=m5.transaction,
            resource_types=["current_war"], now=NOW,
        )


def test_page_refresh_cooldown_is_shared_across_access_types(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="combat", now=NOW,
    )
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)
    owner_id = int(m5.conn.execute(
        "SELECT id FROM wechat_users WHERE openid='owner-a'",
    ).fetchone()[0])

    first = request_page_refresh(
        m5.conn,
        alliance_id,
        "#2QQ",
        transaction=m5.transaction,
        resource_types=["clan_profile"],
        actor_user_id=owner_id,
        access_kind="leader",
        now=NOW,
    )
    second = request_page_refresh(
        m5.conn,
        alliance_id,
        "#2QQ",
        transaction=m5.transaction,
        resource_types=["clan_profile"],
        actor_user_id=None,
        access_kind="visitor",
        now=NOW + timedelta(minutes=1),
    )
    assert first[0]["reason"] == "queued"
    assert second[0]["accepted"] is False
    assert second[0]["reason"] in {"deduplicated", "cooldown"}
    status = page_refresh_status(
        m5.conn,
        alliance_id,
        "#2QQ",
        resource_types=["clan_profile"],
        now=NOW + timedelta(minutes=1),
    )
    assert status["allowed"] is True
    assert status["resources"][0]["can_request"] is False


def test_page_refresh_accepts_only_current_configured_cwl_team(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    context = resolve_alliance_context(m5.conn, "owner-a", alliance_id)
    create_season(m5.conn, context, "2026-10")
    add_team(
        m5.conn,
        context,
        "2026-10",
        clan_tag="#2QQ",
        clan_name="联赛一队",
        team_alias="一队",
        category="combat",
    )
    confirm_season(m5.conn, context, "2026-10")
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)

    results = request_page_refresh(
        m5.conn,
        alliance_id,
        "#2QQ",
        transaction=m5.transaction,
        resource_types=["cwl_live"],
        period="2026-10",
        actor_user_id=context.user_id,
        access_kind="leader",
        now=NOW,
    )
    assert results[0]["resource_key"] == "2026-10:#2QQ"
    assert results[0]["cooldown_seconds"] == 30 * 60
    assert results[0]["reason"] == "queued"

    with pytest.raises(FreeAllianceError, match="活跃联赛队伍"):
        request_page_refresh(
            m5.conn,
            alliance_id,
            "#9PY",
            transaction=m5.transaction,
            resource_types=["cwl_live"],
            period="2026-10",
            actor_user_id=context.user_id,
            now=NOW,
        )


def test_page_refresh_uses_paid_cadence_and_records_trigger(m5):
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#2QQ", category="combat", now=NOW,
    )
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)
    m5.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, updated_at,
            attempted_at, failure_count)
           VALUES ('#2QQ', '测试部落', 'combat', 'in_war', '{}', ?, ?, 0)""",
        (NOW_TEXT, NOW_TEXT),
    )
    m5.conn.commit()

    results = request_page_refresh(
        m5.conn,
        alliance_id,
        "#2QQ",
        transaction=m5.transaction,
        resource_types=["clan_profile", "current_war"],
        access_kind="visitor",
        trigger="page_open",
        now=NOW,
    )

    by_type = {item["resource_type"]: item for item in results}
    assert by_type["clan_profile"]["cooldown_seconds"] == 6 * 60 * 60
    assert by_type["current_war"]["cooldown_seconds"] == 2 * 60
    rows = m5.conn.execute(
        """SELECT payload_json FROM sync_tasks
           WHERE resource_key='#2QQ' AND status='pending' ORDER BY id"""
    ).fetchall()
    assert rows
    assert all('"trigger": "page_open"' in row["payload_json"] for row in rows)
    audit = m5.conn.execute(
        """SELECT details_json FROM alliance_audit_events
               WHERE alliance_id=? AND action='page_refresh_requested'
           ORDER BY id DESC LIMIT 1""",
        (alliance_id,),
    ).fetchone()
    assert '"trigger": "page_open"' in audit["details_json"]


def test_archive_is_audited_and_never_deletes_shared_facts(m5):
    alliance_a = create_free_alliance(m5.conn, "owner-a", now=NOW)
    alliance_b = create_free_alliance(m5.conn, "owner-b", now=NOW)
    for openid, alliance_id in (("owner-a", alliance_a), ("owner-b", alliance_b)):
        subscribe_free_clan(
            m5.conn, openid, alliance_id,
            clan_tag="#9PY", category="combat", now=NOW,
        )
    m5.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, updated_at)
           VALUES ('#9PY', '共享部落', 'combat', 'not_in_war', '{}', ?)""",
        (NOW_TEXT,),
    )
    m5.conn.commit()
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)

    archive_free_alliance(m5.conn, "owner-a", alliance_a, now=NOW)
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)
    target = m5.conn.execute(
        """SELECT status, alliance_count FROM sync_targets
           WHERE resource_type='current_war' AND resource_key='#9PY'"""
    ).fetchone()
    assert tuple(target) == ("active", 1)
    assert m5.conn.execute(
        "SELECT COUNT(*) FROM current_war_cache WHERE clan_tag='#9PY'"
    ).fetchone()[0] == 1
    assert m5.conn.execute(
        """SELECT COUNT(*) FROM alliance_audit_events
           WHERE alliance_id=? AND action='free_alliance_archived'""",
        (alliance_a,),
    ).fetchone()[0] == 1

    archive_free_alliance(m5.conn, "owner-b", alliance_b, now=NOW)
    reconcile_sync_targets(m5.conn, transaction=m5.transaction, now=NOW)
    assert m5.conn.execute(
        """SELECT status FROM sync_targets
           WHERE resource_type='current_war' AND resource_key='#9PY'"""
    ).fetchone()[0] == "inactive"
    assert m5.conn.execute(
        "SELECT COUNT(*) FROM current_war_cache WHERE clan_tag='#9PY'"
    ).fetchone()[0] == 1


def test_route_payload_exposes_capability_and_async_status(m5):
    response = alliance_routes.my_alliances(user={"openid": "owner-a"}, db=m5)
    assert response["features"]["free_alliance"]["can_create"] is True
    created = alliance_routes.create_my_free_alliance(
        alliance_routes.FreeAllianceCreateInput(name=None),
        user={"openid": "owner-a"}, db=m5,
    )
    alliance_id = created["id"]
    saved = alliance_routes.save_free_subscription(
        alliance_id,
        alliance_routes.FreeClanSubscriptionInput(
            clan_tag="#2QQ", category="combat", clan_name=None,
        ),
        user={"openid": "owner-a"}, db=m5,
    )
    assert saved["clan"]["clan_tag"] == "#2QQ"
    assert {item["state"] for item in saved["sync"]} <= {
        "pending", "running", "retry_wait", "ready", "partial", "failed",
    }
    assert len(subscription_status(m5.conn, alliance_id, "#2QQ")) == 3

    managed = alliance_operations_routes.alliance_managed_clans(
        alliance_id, user={"openid": "owner-a"}, db=m5,
    )
    assert managed["manual_refresh_available"] is True
    assert len(managed["clans"][0]["sync"]) == 3

    refreshed = alliance_operations_routes.refresh_alliance_managed_clan(
        alliance_id,
        "#2QQ",
        alliance_operations_routes.ManagedClanRefreshInput(),
        user={"openid": "owner-a"},
        db=m5,
    )
    assert refreshed["clan_tag"] == "#2QQ"
    assert len(refreshed["sync"]) == 3

    member_id = int(m5.conn.execute(
        "SELECT id FROM wechat_users WHERE openid='owner-b'",
    ).fetchone()[0])
    m5.conn.execute(
        """INSERT INTO alliance_members
           (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
           VALUES (?, ?, 'member', 'active', ?, ?, ?)""",
        (alliance_id, member_id, NOW_TEXT, NOW_TEXT, NOW_TEXT),
    )
    m5.conn.commit()
    with pytest.raises(HTTPException) as exc_info:
        alliance_operations_routes.refresh_alliance_managed_clan(
            alliance_id,
            "#2QQ",
            alliance_operations_routes.ManagedClanRefreshInput(),
            user={"openid": "owner-b"},
            db=m5,
        )
    assert exc_info.value.status_code == 403


def test_free_only_clan_is_excluded_from_daily_player_detail_scan(m5, monkeypatch):
    monkeypatch.setattr(scheduler.config, "CLANS", [])
    alliance_id = create_free_alliance(m5.conn, "owner-a", now=NOW)
    subscribe_free_clan(
        m5.conn, "owner-a", alliance_id,
        clan_tag="#9PY", category="normal", now=NOW,
    )
    assert "#9PY" not in scheduler._player_detail_clan_tags(m5)

    m5.conn.execute(
        "UPDATE alliances SET plan_code='premium' WHERE id=?", (alliance_id,),
    )
    m5.conn.commit()
    assert "#9PY" in scheduler._player_detail_clan_tags(m5)
