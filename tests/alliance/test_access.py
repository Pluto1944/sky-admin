from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

import api_server.alliance_routes as alliance_routes
import api_server.routes as legacy_routes
from modules.alliance.access import (
    ensure_sky_admin_membership,
    list_alliance_contexts,
    resolve_alliance_context,
)
from modules.alliance.migration import SKY_ALLIANCE_KEY, apply_sky_migration
from modules.alliance.cwl_config import sync_sky_league_teams
from modules.alliance.operations import create_share_link


CLANS = [
    {"tag": "#AAA", "name": "一营", "category": "combat", "enabled": True},
]
NOW = "2026-10-10T00:00:00+00:00"


def _user(db, openid: str) -> int:
    cursor = db.conn.execute(
        """INSERT INTO wechat_users (openid, role, created_at, updated_at)
           VALUES (?, 'member', ?, ?)""",
        (openid, NOW, NOW),
    )
    db.conn.commit()
    return int(cursor.lastrowid)


def _sky_id(db) -> int:
    return int(db.conn.execute(
        "SELECT id FROM alliances WHERE alliance_key = ?", (SKY_ALLIANCE_KEY,)
    ).fetchone()[0])


def _context(db, openid: str, alliance_id: int):
    context = resolve_alliance_context(db.conn, openid, alliance_id)
    assert context is not None
    return context


def _paid_alliance(db, key: str = "paid-a", name: str = "A联盟") -> int:
    cursor = db.conn.execute(
        """INSERT INTO alliances
           (alliance_key, name, status, plan_code, created_at, updated_at)
           VALUES (?, ?, 'active', 'premium', ?, ?)""",
        (key, name, NOW, NOW),
    )
    return int(cursor.lastrowid)


def _membership(db, alliance_id: int, user_id: int, role: str, status: str = "active"):
    db.conn.execute(
        """INSERT INTO alliance_members
           (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (alliance_id, user_id, role, status, NOW, NOW, NOW),
    )


def _clan(
    db, alliance_id: int, tag: str, *, category: str = "combat",
    verification: str = "unverified", order: int = 0,
):
    db.conn.execute(
        """INSERT INTO alliance_clans
           (alliance_id, clan_tag, clan_name, category, sort_order, status,
            verification_status, source, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, 'active', ?, 'manual', ?, ?)""",
        (alliance_id, tag, f"部落{tag}", category, order, verification, NOW, NOW),
    )


def _war_archive(db, clan_tag: str, war_key: str, *, player_tag: str | None = None):
    item = {
        "clan_tag": clan_tag,
        "clan_name": f"部落{clan_tag}",
        "category": "combat",
        "status": "war_ended",
        "state": "warEnded",
        "war_type": "random",
        "result": "win",
        "team_size": 15,
        "attacks_per_member": 2,
        "end_time": "20261009T230000.000Z",
        "opponent": {"tag": "#ENEMY", "name": "对手"},
        "rows": [{"player_tag": "#SENSITIVE", "missed_attacks": 1}],
        "synced_at": NOW,
    }
    db.conn.execute(
        """INSERT INTO war_history_cache
           (clan_tag, war_key, clan_name, category, opponent_tag, opponent_name,
            status, result, end_time, data_json, updated_at)
           VALUES (?, ?, ?, 'combat', '#ENEMY', '对手', 'war_ended', 'win', ?, ?, ?)""",
        (clan_tag, war_key, f"部落{clan_tag}", item["end_time"], json.dumps(item), NOW),
    )
    if player_tag:
        db.conn.execute(
            """INSERT INTO member_war_facts
               (clan_tag, war_key, player_tag, end_time, status, category,
                offense_effective_attacks, offense_effective_3stars,
                defense_effective_attacks, defense_effective_3stars, updated_at)
               VALUES (?, ?, ?, ?, 'war_ended', 'combat', 2, 1, 2, 1, ?)""",
            (clan_tag, war_key, player_tag, item["end_time"], NOW),
        )


def test_sky_join_grants_admin_once_but_never_repromotes_or_restores(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "new-sky-user")

    assert ensure_sky_admin_membership(db.conn, "new-sky-user", now=NOW) is True
    row = db.conn.execute(
        "SELECT role, status FROM alliance_members WHERE user_id = ?", (user_id,)
    ).fetchone()
    assert tuple(row) == ("admin", "active")
    assert ensure_sky_admin_membership(db.conn, "new-sky-user", now=NOW) is False
    assert db.conn.execute(
        "SELECT COUNT(*) FROM alliance_audit_events WHERE action='sky_auto_admin_join'"
    ).fetchone()[0] == 1

    db.conn.execute(
        "UPDATE alliance_members SET role='member' WHERE user_id = ?", (user_id,)
    )
    db.conn.commit()
    ensure_sky_admin_membership(db.conn, "new-sky-user", now=NOW)
    assert db.conn.execute(
        "SELECT role FROM alliance_members WHERE user_id = ?", (user_id,)
    ).fetchone()[0] == "member"

    db.conn.execute(
        "UPDATE alliance_members SET status='removed' WHERE user_id = ?", (user_id,)
    )
    db.conn.commit()
    ensure_sky_admin_membership(db.conn, "new-sky-user", now=NOW)
    assert resolve_alliance_context(db.conn, "new-sky-user", _sky_id(db)) is None


def test_wechat_login_does_not_auto_join_sky_alliance(db, monkeypatch):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "login-user")
    db.conn.execute(
        "UPDATE wechat_users SET nickname='旧微信昵称', avatar_url='legacy-avatar' WHERE id=?",
        (user_id,),
    )
    db.conn.commit()
    monkeypatch.setattr(legacy_routes, "_wechat_code2openid", lambda _code: "login-user")

    response = legacy_routes.wechat_login({"code": "test-code"}, db)
    membership = db.conn.execute(
        "SELECT role FROM alliance_members WHERE user_id = ?", (user_id,)
    ).fetchone()
    assert response["token"]
    assert "nickname" not in response["user"]
    assert "avatar_url" not in response["user"]
    assert membership is None
    legacy_routes.wechat_login({"code": "test-code"}, db)
    assert db.conn.execute(
        "SELECT role FROM alliance_members WHERE user_id = ?", (user_id,)
    ).fetchone() is None

    profile = legacy_routes.wechat_me({"openid": "login-user"}, db)
    assert "nickname" not in profile
    assert "avatar_url" not in profile

    bound = legacy_routes.wechat_bind(
        {"account_name": "COC 游戏昵称"}, user={"openid": "login-user"}, db=db,
    )
    assert "nickname" not in bound["user"]
    assert "avatar_url" not in bound["user"]


def test_legacy_wechat_nickname_endpoint_is_gone(db):
    user_id = _user(db, "profile-user")
    db.conn.execute(
        "UPDATE wechat_users SET nickname='旧微信昵称' WHERE id=?", (user_id,),
    )
    db.conn.commit()

    with pytest.raises(HTTPException) as error:
        legacy_routes.update_wechat_profile()

    assert error.value.status_code == 410
    assert "已停用" in error.value.detail
    assert db.conn.execute(
        "SELECT nickname FROM wechat_users WHERE id=?", (user_id,),
    ).fetchone()[0] == "旧微信昵称"


def test_context_uses_per_alliance_roles_and_caps_unverified_admin(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "multi")
    sky_id = _sky_id(db)
    paid_id = _paid_alliance(db)
    _membership(db, sky_id, user_id, "member")
    _membership(db, paid_id, user_id, "admin")
    _clan(db, paid_id, "#BBB", verification="unverified")
    db.conn.commit()

    contexts = list_alliance_contexts(db.conn, "multi")
    assert {item.alliance_id: item.role for item in contexts} == {
        sky_id: "member", paid_id: "admin",
    }
    paid = resolve_alliance_context(db.conn, "multi", paid_id)
    assert paid is not None
    assert paid.clan("#BBB").effective_access == "member"

    db.conn.execute(
        """UPDATE alliance_clans SET verification_status='verified'
           WHERE alliance_id = ? AND clan_tag = '#BBB'""",
        (paid_id,),
    )
    db.conn.commit()
    assert resolve_alliance_context(db.conn, "multi", paid_id).clan("#BBB").effective_access == "management"


def test_visit_without_active_membership_does_not_grant_access(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "visitor")
    sky_id = _sky_id(db)
    db.conn.execute(
        """INSERT INTO alliance_visits
           (alliance_id, user_id, is_default, first_visited_at, last_visited_at)
           VALUES (?, ?, 1, ?, ?)""",
        (sky_id, user_id, NOW, NOW),
    )
    db.conn.commit()

    assert list_alliance_contexts(db.conn, "visitor") == []
    assert resolve_alliance_context(db.conn, "visitor", sky_id) is None


def test_visit_switches_default_only_for_active_membership(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "switcher")
    sky_id = _sky_id(db)
    ensure_sky_admin_membership(db.conn, "switcher", now=NOW)
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    db.conn.commit()

    result = alliance_routes.visit_alliance(
        paid_id, user={"openid": "switcher"}, db=db,
    )
    defaults = db.conn.execute(
        "SELECT alliance_id FROM alliance_visits WHERE user_id=? AND is_default=1",
        (user_id,),
    ).fetchall()
    assert result["id"] == paid_id
    assert result["is_default"] is True
    assert [row["alliance_id"] for row in defaults] == [paid_id]

    outsider_id = _paid_alliance(db, key="paid-b", name="B联盟")
    with pytest.raises(HTTPException) as exc:
        alliance_routes.visit_alliance(
            outsider_id, user={"openid": "switcher"}, db=db,
        )
    assert exc.value.status_code == 404


def test_legacy_hide_flag_does_not_remove_active_membership_from_my_alliances(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "visibility-user")
    sky_id = _sky_id(db)
    ensure_sky_admin_membership(db.conn, "visibility-user", now=NOW)
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "admin")
    db.conn.commit()
    alliance_routes.visit_alliance(
        paid_id, user={"openid": "visibility-user"}, db=db,
    )

    hidden = alliance_routes.set_alliance_visibility(
        paid_id,
        alliance_routes.AllianceVisibilityInput(hidden=True),
        user={"openid": "visibility-user"}, db=db,
    )
    listing = alliance_routes.my_alliances(
        user={"openid": "visibility-user"}, db=db,
    )
    assert hidden["hidden"] is True
    assert hidden["next_alliance"]["id"] == sky_id
    assert {item["id"] for item in listing["alliances"]} == {sky_id, paid_id}
    assert listing["hidden_alliances"] == []
    membership = db.conn.execute(
        "SELECT role, status FROM alliance_members WHERE alliance_id=? AND user_id=?",
        (paid_id, user_id),
    ).fetchone()
    assert tuple(membership) == ("admin", "active")

    alliance_routes.set_alliance_visibility(
        paid_id,
        alliance_routes.AllianceVisibilityInput(hidden=False),
        user={"openid": "visibility-user"}, db=db,
    )
    restored = alliance_routes.my_alliances(
        user={"openid": "visibility-user"}, db=db,
    )
    assert {item["id"] for item in restored["alliances"]} == {sky_id, paid_id}
    assert restored["hidden_alliances"] == []


def test_cannot_hide_last_visible_alliance(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    _user(db, "single-alliance-user")
    ensure_sky_admin_membership(db.conn, "single-alliance-user", now=NOW)

    with pytest.raises(HTTPException) as exc:
        alliance_routes.set_alliance_visibility(
            _sky_id(db),
            alliance_routes.AllianceVisibilityInput(hidden=True),
            user={"openid": "single-alliance-user"}, db=db,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == "至少保留一个可见联盟"


def test_members_endpoint_whitelists_management_fields_per_clan(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    admin_id = _user(db, "admin")
    member_id = _user(db, "member")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, admin_id, "admin")
    _membership(db, paid_id, member_id, "member")
    _clan(db, paid_id, "#BBB", verification="verified")
    db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, town_hall_level, clan_tag, clan_role,
            trophies, coc_raw, last_activity_at, player_name, history_score,
            membership_status, last_synced_at)
           VALUES ('#P1', '玩家一', 18, '#BBB', 'member', 5000,
                   '{"donations": 50, "donationsReceived": 25}',
                   ?, '归属人', 12, 'member', ?)""",
        (NOW, NOW),
    )
    db.conn.commit()

    admin = alliance_routes.alliance_members(
        paid_id, context=_context(db, "admin", paid_id), db=db,
    )["members"][0]
    ordinary = alliance_routes.alliance_members(
        paid_id, context=_context(db, "member", paid_id), db=db,
    )["members"][0]

    assert admin["data_level"] == "management"
    assert admin["management"]["player_name"] == "归属人"
    assert admin["player_name"] == "归属人"
    assert ordinary["data_level"] == "member"
    assert "management" not in ordinary
    assert "player_name" not in ordinary
    assert ordinary["donations"] == 50


def test_unverified_admin_and_cross_alliance_url_cannot_read_management(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    admin_id = _user(db, "admin")
    outsider_id = _user(db, "outsider")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, admin_id, "admin")
    _clan(db, paid_id, "#BBB", verification="unverified")
    db.conn.commit()

    response = alliance_routes.alliance_members(
        paid_id, context=_context(db, "admin", paid_id), db=db,
    )
    assert response["members"] == []

    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_view_context(
            paid_id, user={"openid": "outsider"}, share_token=None, db=db,
        )
    assert exc.value.status_code == 404


def test_share_token_grants_visitor_read_without_management_fields(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    leader_id = _user(db, "share-leader")
    paid_id = _paid_alliance(db, key="shared", name="分享联盟")
    _membership(db, paid_id, leader_id, "leader")
    _clan(db, paid_id, "#BBB", verification="verified")
    db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, town_hall_level, clan_tag, player_name,
            membership_status, last_synced_at)
           VALUES ('#P1', '访客可见成员', 18, '#BBB', '内部归属人', 'member', ?)""",
        (NOW,),
    )
    db.conn.commit()
    shared = create_share_link(
        db.conn, "share-leader", paid_id, share_type="browse",
    )

    context = alliance_routes.alliance_view_context(
        paid_id, user=None, share_token=shared["token"], db=db,
    )
    assert context.role == "visitor"
    member = alliance_routes.alliance_members(
        paid_id, context=context, db=db,
    )["members"][0]
    assert member["account_name"] == "访客可见成员"
    assert member["data_level"] == "member"
    assert "management" not in member
    assert "player_name" not in member


def test_current_wars_are_scoped_to_subscribed_clans(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "paid-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    _clan(db, paid_id, "#BBB")
    db.conn.commit()

    result = alliance_routes.alliance_current_wars(
        paid_id, context=_context(db, "paid-user", paid_id), db=db,
    )
    assert [item["clan_tag"] for item in result["clans"]] == ["#BBB"]
    assert result["clans"][0]["status"] == "sync_pending"

    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_current_war_detail(
            paid_id, "#AAA", context=_context(db, "paid-user", paid_id), db=db,
        )
    assert exc.value.status_code == 404


def test_clan_overview_and_member_list_match_coc_o_zero_aliases(db):
    alliance_id = _paid_alliance(db, key="tag-alias", name="标签别名联盟")
    user_id = _user(db, "tag-alias-user")
    _membership(db, alliance_id, user_id, "admin")
    _clan(db, alliance_id, "#YCOC", category="combat")
    db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, town_hall_level, trophies, clan_tag, clan_role,
            coc_raw, last_synced_at, membership_status)
           VALUES ('#ALIASPLAYER', '标签测试成员', 18, 5000, '#YC0C', 'member',
                   '{}', ?, 'member')""",
        (NOW,),
    )
    db.conn.commit()
    context = _context(db, "tag-alias-user", alliance_id)

    overviews = alliance_routes._alliance_clan_overviews(db, context)
    assert overviews[0]["clan_tag"] == "#YCOC"
    assert overviews[0]["member_count"] == 1

    members = alliance_routes.alliance_members(
        alliance_id, clan_tags="#YC0C", context=context, db=db,
    )
    assert members["count"] == 1
    assert members["members"][0]["player_tag"] == "#ALIASPLAYER"
    assert members["members"][0]["clan_name"] == "部落#YCOC"


def test_war_history_is_scoped_to_current_alliance(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "history-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    _clan(db, paid_id, "#BBB", category="combat")
    _war_archive(db, "#BBB", "war-bbb")
    _war_archive(db, "#AAA", "war-aaa")
    db.conn.commit()

    result = alliance_routes.alliance_war_history(
        paid_id, context=_context(db, "history-user", paid_id), db=db,
    )
    assert [item["clan_tag"] for item in result["wars"]] == ["#BBB"]
    assert result["alliance_id"] == paid_id

    detail = alliance_routes.alliance_war_history_detail(
        paid_id, "#BBB", "war-bbb", context=_context(db, "history-user", paid_id), db=db,
    )
    assert detail["clan_tag"] == "#BBB"
    assert detail["is_history"] is True
    assert detail["management_hidden"] is True
    assert detail["rows"] == []

    manager_id = _user(db, "history-manager")
    _membership(db, paid_id, manager_id, "admin")
    db.conn.execute(
        """UPDATE alliance_clans
           SET verification_status='verified', updated_at=?
           WHERE alliance_id=? AND clan_tag='#BBB'""",
        (NOW, paid_id),
    )
    db.conn.commit()
    managed_detail = alliance_routes.alliance_war_history_detail(
        paid_id, "#BBB", "war-bbb", context=_context(db, "history-manager", paid_id), db=db,
    )
    assert managed_detail["rows"] == [
        {"player_tag": "#SENSITIVE", "missed_attacks": 1},
    ]
    assert "management_hidden" not in managed_detail

    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_war_history_detail(
            paid_id, "#AAA", "war-aaa", context=_context(db, "history-user", paid_id), db=db,
        )
    assert exc.value.status_code == 404


def test_war_stats_selects_current_alliance_combat_clan_without_sky_special_case(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "stats-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "admin")
    _clan(db, paid_id, "#NORMAL", category="normal", order=0)
    _clan(
        db, paid_id, "#CAMP", category="combat", verification="verified", order=1,
    )
    db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, town_hall_level, clan_tag, membership_status)
           VALUES ('#P1', '战营玩家', 18, '#CAMP', 'member')"""
    )
    _war_archive(db, "#CAMP", "war-camp", player_tag="#P1")
    db.conn.commit()

    result = alliance_routes.alliance_war_stats(
        paid_id, context=_context(db, "stats-user", paid_id), db=db,
    )
    assert result["alliance_id"] == paid_id
    assert result["clan_tag"] == "#CAMP"
    assert result["combat_clans"] == [
        {"clan_tag": "#CAMP", "clan_name": "部落#CAMP"},
    ]
    assert result["stats"][0]["offense_5_sample"] == {"three_stars": 1, "attacks": 2}

    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_war_stats(
            paid_id, clan_tag="#NORMAL", context=_context(db, "stats-user", paid_id), db=db,
        )
    assert exc.value.status_code == 404


def test_war_stats_returns_empty_when_current_alliance_has_no_combat_clan(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "no-camp-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    _clan(db, paid_id, "#NORMAL", category="normal")
    db.conn.commit()

    result = alliance_routes.alliance_war_stats(
        paid_id, context=_context(db, "no-camp-user", paid_id), db=db,
    )
    assert result["clan_tag"] is None
    assert result["combat_clans"] == []
    assert result["stats"] == []


def test_war_stats_rejects_member_or_unverified_management_access(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "restricted-stats-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "admin")
    _clan(db, paid_id, "#CAMP", category="combat", verification="unverified")
    db.conn.commit()

    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_war_stats(
            paid_id, context=_context(db, "restricted-stats-user", paid_id), db=db,
        )
    assert exc.value.status_code == 403


def test_farm_config_only_returns_current_alliance_farm_clans(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "farm-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "admin")
    _clan(db, paid_id, "#FARM", category="farm", verification="verified", order=1)
    _clan(db, paid_id, "#COMBAT", category="combat", order=2)
    db.conn.executemany(
        """INSERT INTO farm_stats
           (clan_tag, clan_name, category, member_count, stats_json, updated_at)
           VALUES (?, ?, 'farm', ?, ?, ?)""",
        [
            ("#FARM", "联盟互刷部落", 40, '{"member_count": 40}', NOW),
            ("#OUTSIDE", "联盟外部落", 50, '{"member_count": 50}', NOW),
        ],
    )
    db.conn.commit()

    result = alliance_routes.alliance_farm_config(
        paid_id, context=_context(db, "farm-user", paid_id), db=db,
    )

    assert result["alliance_id"] == paid_id
    assert [item["clan_tag"] for item in result["clans"]] == ["#FARM"]
    assert result["clans"][0]["clan_name"] == "部落#FARM"
    assert "management_hidden" not in result["clans"][0]


def test_farm_config_returns_empty_when_alliance_has_no_farm_clan(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "no-farm-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    _clan(db, paid_id, "#COMBAT")
    db.conn.commit()

    result = alliance_routes.alliance_farm_config(
        paid_id, context=_context(db, "no-farm-user", paid_id), db=db,
    )

    assert result["clans"] == []


def test_farm_config_hides_management_lists_from_unverified_member_access(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "farm-restricted-user")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, user_id, "member")
    _clan(db, paid_id, "#FARM", category="farm")
    db.conn.execute(
        """INSERT INTO farm_stats
           (clan_tag, clan_name, category, member_count, stats_json, updated_at)
           VALUES ('#FARM', '互刷部落', 'farm', 40,
                   '{"replace_candidates":[{"player_tag":"#P1"}]}', ?)""",
        (NOW,),
    )
    db.conn.commit()

    result = alliance_routes.alliance_farm_config(
        paid_id, context=_context(db, "farm-restricted-user", paid_id), db=db,
    )
    clan = result["clans"][0]
    assert clan["replace_candidates"] == []
    assert clan["fill_accounts"] == []
    assert clan["inactive_members"] == []
    assert clan["management_hidden"] is True


def test_farm_sessions_are_visible_to_regular_alliance_members_and_scoped(db):
    from modules.farm_system.external_results import import_external_results

    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "farm-session-member")
    alliance_id = _paid_alliance(db, key="farm-session-a", name="场次可见联盟")
    _membership(db, alliance_id, user_id, "member")
    _clan(db, alliance_id, "#FARM1", category="farm", verification="verified", order=1)
    _clan(db, alliance_id, "#FARM2", category="farm", verification="verified", order=2)
    _clan(db, alliance_id, "#CAMP", category="combat", verification="verified", order=3)
    db.conn.commit()

    matches = [
        {
            "source": "CFA", "source_round": "GLOBAL20261220", "round_key": "GLOBAL20261220",
            "clans": [{"tag": "#FARM1", "name": "一营记录名"}, {"tag": "#ENEMY", "name": "外部对手"}],
            "source_type": "Internal", "winner_tag": "#FARM1",
        },
        {
            "source": "CFA", "source_round": "GLOBAL20261219", "round_key": "GLOBAL20261219",
            "clans": [{"tag": "#FARM1", "name": "一营记录名"}, {"tag": "#ENEMY4", "name": "外部对手四"}],
            "source_type": "Alliance", "winner_tag": "#FARM1",
            "registered_at": "2026-12-19T08:01:00+08:00",
        },
        {
            "source": "CFA", "source_round": "GLOBAL20261219", "round_key": "GLOBAL20261219",
            "clans": [{"tag": "#FARM2", "name": "二营记录名"}, {"tag": "#ENEMY5", "name": "外部对手五"}],
            "source_type": "Alliance", "winner_tag": "#FARM2",
            # Deliberately newer than FARM1's record: alliance order must win.
            "registered_at": "2026-12-19T12:01:00+08:00",
        },
        {
            "source": "BZLM", "source_round": "1883", "round_key": "GLOBAL20261218",
            "clans": [{"tag": "#FARM1", "name": "一营记录名"}, {"tag": "#ENEMY2", "name": "外部对手二"}],
            "source_type": "External", "winner_tag": None,
        },
        {
            "source": "CFA", "source_round": "GLOBAL20261217", "round_key": "GLOBAL20261217",
            "clans": [{"tag": "#CAMP", "name": "战营"}, {"tag": "#ENEMY3", "name": "无关对手"}],
            "source_type": "Internal", "winner_tag": "#CAMP",
        },
    ]
    import_external_results(db.conn, {
        "version": 1,
        "matches": matches,
        "rounds": [{
            "round_key": "GLOBAL20261221",
            "round_time": "2026-12-21T18:05:00+08:00",
            "observed_at": "2026-12-21T08:00:00+00:00",
        }],
    })

    # A plain alliance member receives the normal read context; the endpoint does
    # not require the separate farm-system administrator permission.
    context = _context(db, "farm-session-member", alliance_id)
    current_round = alliance_routes.alliance_farm_sessions(
        alliance_id, limit=2, offset=0, context=context, db=db,
    )

    assert current_round["current_round_key"] == "GLOBAL20261221"
    assert current_round["selected_round_key"] == "GLOBAL20261221"
    assert current_round["total"] == 0
    assert current_round["items"] == []
    assert current_round["rounds"][0] == {
        "round_key": "GLOBAL20261221",
        "round_date": "2026-12-21",
        "total": 0,
    }
    assert "round_time" not in current_round["rounds"][0]

    latest_registered_round = alliance_routes.alliance_farm_sessions(
        alliance_id, limit=2, offset=0, round_key="GLOBAL20261220",
        context=context, db=db,
    )
    assert latest_registered_round["total"] == 1
    assert latest_registered_round["items"][0]["match_category_label"] == "内部"
    assert latest_registered_round["items"][0]["round_date"] == "2026-12-20"
    assert "round_time" not in latest_registered_round["items"][0]
    assert "actual_start_at" not in latest_registered_round["items"][0]
    assert [(item["clan_tag"], item["outcome"]) for item in latest_registered_round["items"]] == [
        ("#FARM1", "win"),
    ]

    first_history_page = alliance_routes.alliance_farm_sessions(
        alliance_id, limit=1, offset=0, round_key="GLOBAL20261219",
        context=context, db=db,
    )
    assert first_history_page["total"] == 2
    assert first_history_page["has_more"] is True
    assert [(item["clan_tag"], item["outcome"]) for item in first_history_page["items"]] == [
        ("#FARM1", "win"),
    ]

    second_history_page = alliance_routes.alliance_farm_sessions(
        alliance_id, limit=1, offset=1, round_key="GLOBAL20261219",
        context=context, db=db,
    )
    assert second_history_page["has_more"] is False
    assert [(item["clan_tag"], item["outcome"]) for item in second_history_page["items"]] == [
        ("#FARM2", "win"),
    ]

    bzl_round = alliance_routes.alliance_farm_sessions(
        alliance_id, limit=2, offset=0, round_key="GLOBAL20261218",
        context=context, db=db,
    )
    assert [(item["clan_tag"], item["outcome"]) for item in bzl_round["items"]] == [
        ("#FARM1", "failed"),
    ]
    assert bzl_round["items"][0]["match_category_label"] == "外部"


def test_alliance_cwl_uses_monthly_config_instead_of_daily_clan_scope(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    sky_user = _user(db, "sky-cwl")
    ensure_sky_admin_membership(db.conn, "sky-cwl", now=NOW)
    sky_id = _sky_id(db)
    paid_user = _user(db, "paid-cwl")
    paid_id = _paid_alliance(db)
    _membership(db, paid_id, paid_user, "member")
    _clan(db, paid_id, "#BBB")
    period = legacy_routes._current_cwl_live_period()
    db.conn.executemany(
        """INSERT INTO league_teams
           (period, team_index, team_alias, team_name, clan_tag, category, member_count)
           VALUES (?, ?, ?, ?, ?, ?, 15)""",
        [
            (period, 0, "苍穹壳", "苍穹临时壳", "#CWLX", "shell"),
            (period, 1, "外部队", "外部队", "#BBB", "combat"),
        ],
    )
    db.conn.commit()
    sync_sky_league_teams(db.conn, period)
    paid_season = db.conn.execute(
        """INSERT INTO alliance_cwl_seasons
           (alliance_id, period, status, created_at, updated_at, confirmed_at)
           VALUES (?, ?, 'active', ?, ?, ?)""",
        (paid_id, period, NOW, NOW, NOW),
    ).lastrowid
    db.conn.execute(
        """INSERT INTO alliance_cwl_teams
           (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
            category, sort_order, source, created_at, updated_at)
           VALUES (?, 0, '#BBB', '外部队', '外部队', 'combat', 0, 'manual', ?, ?)""",
        (paid_season, NOW, NOW),
    )
    db.conn.commit()

    sky = alliance_routes.alliance_cwl_live(
        sky_id, context=_context(db, "sky-cwl", sky_id), db=db,
    )
    assert {item["clan_tag"] for item in sky["clans"]} == {"#CWLX", "#BBB"}
    detail = alliance_routes.alliance_cwl_live_detail(
        sky_id, "#CWLX", context=_context(db, "sky-cwl", sky_id), db=db,
    )
    assert detail["summary"]["clan_tag"] == "#CWLX"

    paid = alliance_routes.alliance_cwl_live(
        paid_id, context=_context(db, "paid-cwl", paid_id), db=db,
    )
    assert [item["clan_tag"] for item in paid["clans"]] == ["#BBB"]
    sky_shared = next(item for item in sky["clans"] if item["clan_tag"] == "#BBB")
    paid_shared = paid["clans"][0]
    for field in (
        "clan_tag", "team_alias", "team_name", "category", "status",
        "wins", "losses", "ties", "attack_stars", "league_stars",
        "average_destruction", "synced_at", "error",
    ):
        assert sky_shared[field] == paid_shared[field]
    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_cwl_live_detail(
            paid_id, "#CWLX", context=_context(db, "paid-cwl", paid_id), db=db,
        )
    assert exc.value.status_code == 404


def test_alliance_cwl_check_in_and_assembly_use_monthly_team_scope(db, monkeypatch):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "paid-check-in")
    alliance_id = _paid_alliance(db, key="paid-check-in", name="点名联盟")
    _membership(db, alliance_id, user_id, "member")
    period = "2026-10"
    monkeypatch.setattr(legacy_routes, "_current_cwl_live_period", lambda: period)
    season_id = db.conn.execute(
        """INSERT INTO alliance_cwl_seasons
           (alliance_id, period, status, created_at, updated_at, confirmed_at)
           VALUES (?, ?, 'active', ?, ?, ?)""",
        (alliance_id, period, NOW, NOW, NOW),
    ).lastrowid
    db.conn.execute(
        """INSERT INTO alliance_cwl_teams
           (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
            category, sort_order, source, created_at, updated_at)
           VALUES (?, 0, '#AAA', '联盟队伍', '冠三', 'combat', 0, 'manual', ?, ?)""",
        (season_id, NOW, NOW),
    )
    db.conn.executemany(
        """INSERT INTO league_teams
           (period, team_index, team_alias, team_name, clan_tag, category, member_count)
           VALUES (?, ?, ?, ?, ?, ?, 15)""",
        [
            (period, 0, "冠三", "联盟队伍", "#AAA", "combat"),
            (period, 1, "外部", "其他队伍", "#OUT", "shell"),
        ],
    )
    snapshot_id = db.conn.execute(
        """INSERT INTO cwl_roster_snapshots
           (period, revision, is_active, source_sheet, content_hash, data_json, created_at)
           VALUES (?, 1, 1, 'sheet', 'hash', '{}', ?)""",
        (period, NOW),
    ).lastrowid
    db.conn.executemany(
        """INSERT INTO cwl_assembly_cache
           (period, clan_tag, roster_snapshot_id, team_index, team_alias, team_name,
            category, status, data_json, updated_at, attempted_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'checking', ?, ?, ?)""",
        [
            (period, "#AAA", snapshot_id, 0, "冠三", "联盟队伍", "combat", '{"official_count":15}', NOW, NOW),
            (period, "#OUT", snapshot_id, 1, "外部", "其他队伍", "shell", '{"official_count":15}', NOW, NOW),
        ],
    )
    db.conn.commit()
    context = _context(db, "paid-check-in", alliance_id)

    check_in = alliance_routes.alliance_cwl_check_in(
        alliance_id, context=context, db=db,
    )
    assembly = alliance_routes.alliance_cwl_assembly(
        alliance_id, context=context, db=db,
    )
    detail = alliance_routes.alliance_cwl_assembly_detail(
        alliance_id, "#aaa", context=context, db=db,
    )

    assert [item["clan_tag"] for item in check_in["teams"]] == ["#AAA"]
    assert [item["clan_tag"] for item in assembly["teams"]] == ["#AAA"]
    assert detail["clan_tag"] == "#AAA"
    assert detail["alliance_id"] == alliance_id
    with pytest.raises(HTTPException) as exc:
        alliance_routes.alliance_cwl_assembly_detail(
            alliance_id, "#OUT", context=context, db=db,
        )
    assert exc.value.status_code == 404


def test_platform_cwl_management_bypasses_plan_team_limit(db, monkeypatch):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    operator_id = _user(db, "platform-cwl")
    outsider_id = _user(db, "not-platform-cwl")
    db.conn.execute(
        """INSERT INTO platform_admins
           (user_id, status, note, created_at, updated_at)
           VALUES (?, 'active', 'test', ?, ?)""",
        (operator_id, NOW, NOW),
    )
    alliance_id = _paid_alliance(db, key="platform-cwl-target", name="平台联赛")
    db.conn.execute(
        "UPDATE alliances SET plan_code='free' WHERE id=?", (alliance_id,),
    )
    db.conn.commit()
    monkeypatch.setattr("modules.alliance.cwl_config.current_period", lambda: "2026-10")

    created = alliance_routes.platform_cwl_season_create(
        alliance_id, "2026-10", user={"openid": "platform-cwl"}, db=db,
    )
    alliance_routes.platform_cwl_team_add(
        alliance_id,
        "2026-10",
        alliance_routes.CwlTeamInput(clan_tag="#AAA", category="combat"),
        user={"openid": "platform-cwl"},
        db=db,
    )
    alliance_routes.platform_cwl_team_add(
        alliance_id,
        "2026-10",
        alliance_routes.CwlTeamInput(clan_tag="#BBB", category="shell"),
        user={"openid": "platform-cwl"},
        db=db,
    )
    detail = alliance_routes.platform_cwl_season_detail(
        alliance_id, "2026-10", user={"openid": "platform-cwl"}, db=db,
    )

    assert created["max_teams"] == 10000
    assert detail["platform_admin"] is True
    assert [item["clan_tag"] for item in detail["teams"]] == ["#AAA", "#BBB"]
    with pytest.raises(HTTPException) as exc:
        alliance_routes.platform_cwl_season_detail(
            alliance_id, "2026-10", user={"openid": "not-platform-cwl"}, db=db,
        )
    assert exc.value.status_code == 403


def test_alliance_league_stats_uses_current_combat_members_and_all_monthly_combat_teams(db):
    apply_sky_migration(db.conn, CLANS, now=NOW)
    user_id = _user(db, "paid-stats")
    alliance_id = _paid_alliance(db, key="paid-stats", name="统计联盟")
    _membership(db, alliance_id, user_id, "admin")
    _clan(db, alliance_id, "#BBB", category="combat", verification="verified")
    _clan(db, alliance_id, "#BAD", category="combat", verification="unverified")
    season_id = db.conn.execute(
        """INSERT INTO alliance_cwl_seasons
           (alliance_id, period, status, created_at, updated_at, confirmed_at)
           VALUES (?, '2026-09', 'complete', ?, ?, ?)""",
        (alliance_id, NOW, NOW, NOW),
    ).lastrowid
    db.conn.executemany(
        """INSERT INTO alliance_cwl_teams
           (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
            category, sort_order, source, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?, ?)""",
        [
            (season_id, 0, "#BBB", "统计队", "统计队", "combat", 0, NOW, NOW),
            (season_id, 1, "#CCC", "另一战营", "另一战营", "combat", 1, NOW, NOW),
            (season_id, 2, "#OTHER", "壳子队", "壳子队", "shell", 2, NOW, NOW),
        ],
    )
    db.conn.executemany(
        """INSERT INTO accounts
           (player_tag, account_name, town_hall_level, clan_tag, membership_status)
           VALUES (?, ?, 18, ?, ?)""",
        [
            ("#P1", "当前战营成员", "#BBB", "member"),
            ("#P2", "已离开成员", "#BBB", "left"),
            ("#P3", "无历史的新成员", "#BBB", "member"),
            ("#P4", "未认证战营成员", "#BAD", "member"),
        ],
    )
    db.conn.executemany(
        """INSERT INTO league_results
           (period, team_index, team_alias, clan_tag, category, player_tag,
            account_name, attacks, offense_3stars, defense_3stars, defense_total, fetched_at)
           VALUES ('2026-09', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            (0, "统计队", "#BBB", "combat", "#P1", "历史昵称", 4, 3, 1, 2, NOW),
            (1, "另一战营", "#CCC", "combat", "#P1", "历史昵称", 2, 1, 0, 1, NOW),
            (0, "统计队", "#BBB", "combat", "#P2", "已离开成员", 4, 4, 1, 2, NOW),
            (0, "统计队", "#BBB", "combat", "#P4", "未认证成员", 4, 4, 1, 2, NOW),
            (2, "壳子队", "#OTHER", "shell", "#P1", "错误队伍", 9, 9, 1, 2, NOW),
        ],
    )
    db.conn.commit()

    result = alliance_routes.alliance_league_stats(
        alliance_id,
        period="2026-09",
        context=_context(db, "paid-stats", alliance_id),
        db=db,
    )

    assert [item["player_tag"] for item in result["stats"]] == ["#P1", "#P3"]
    assert result["stats"][0]["account_name"] == "当前战营成员"
    assert result["stats"][0]["offense_1m"] == 0.667
    assert result["stats"][0]["offense_1m_sample"] == {"three_stars": 4, "attacks": 6}
    assert result["stats"][1]["account_name"] == "无历史的新成员"
    assert result["stats"][1]["offense_1m"] is None
    assert result["stats"][1]["offense_1m_sample"] == {"three_stars": 0, "attacks": 0}
