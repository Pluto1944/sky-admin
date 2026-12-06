"""PlayerService 测试：昵称反查真实 Tag / COC 更新不覆盖战绩组。"""
from __future__ import annotations

import json

import pytest

from modules.player.repository import PlayerRepository
from modules.player.service import PlayerService
from shared.db.connection import Database
from shared.db.core import CoreDatabase


def test_resolve_finds_coc_account(player_service):
    player_service.update_from_coc({"player_tag": "#A", "account_name": "甲"})
    assert player_service.resolve_tag_by_name("甲") == "#A"


def test_resolve_fallback_to_tag_equals_name(player_service):
    # 账号 account_name 与查询名不同，但 tag 恰等于查询名（兼容老/测试数据）
    player_service.update_from_coc({"player_tag": "甲号", "account_name": "别名"})
    assert player_service.resolve_tag_by_name("甲号") == "甲号"


def test_resolve_none_when_absent(player_service):
    # "报名有 / COC 无"的新人本就没有账号，返回 None 属正常
    assert player_service.resolve_tag_by_name("查无此人") is None
    assert player_service.resolve_tag_by_name("") is None


def test_resolve_multiple_real_warns_and_takes_first(player_service, capsys):
    player_service.update_from_coc({"player_tag": "#A", "account_name": "重名"})
    player_service.update_from_coc({"player_tag": "#B", "account_name": "重名"})
    tag = player_service.resolve_tag_by_name("重名")
    assert tag in {"#A", "#B"}
    assert "多个 COC 账号" in capsys.readouterr().err


def test_update_from_coc_does_not_touch_score_group(player_service):
    # 先有战绩组（history_score）
    player_service.update_from_coc({"player_tag": "#A", "account_name": "甲"})
    player_service.update_history_score("#A", 42.0)
    # COC 更新只写 COC 组，不覆盖历史分（COALESCE 分组语义）
    player_service.update_from_coc({"player_tag": "#A", "account_name": "甲", "trophies": 5000})

    acc = player_service.get("#A")
    assert acc["trophies"] == 5000
    assert acc["history_score"] == 42.0          # 战绩组保留


def test_activity_observation_ignores_first_snapshot_then_tracks_increase(player_service):
    player_service.update_from_coc({
        "player_tag": "#ACT", "account_name": "活跃玩家",
        "coc_raw": {"name": "活跃玩家", "donations": 0, "donationsReceived": 0},
    })
    first = player_service.get("#ACT")
    assert first["activity_observed_since"]
    assert first["last_activity_at"] is None

    player_service.update_from_coc({
        "player_tag": "#ACT", "account_name": "活跃玩家",
        "coc_raw": {"name": "活跃玩家", "donations": 20, "donationsReceived": 0},
    })
    changed = player_service.get("#ACT")
    assert changed["last_activity_at"]
    assert json.loads(changed["last_activity_reason"]) == ["donations"]

    previous_activity = changed["last_activity_at"]
    player_service.update_from_coc({
        "player_tag": "#ACT", "account_name": "活跃玩家",
        "coc_raw": {"name": "活跃玩家", "donations": 0, "donationsReceived": 0},
    })
    assert player_service.get("#ACT")["last_activity_at"] == previous_activity


def test_player_service_rolls_back_repository_failure(player_service, player_repo, db, monkeypatch):
    original_upsert = player_repo.upsert

    def write_then_fail(account):
        original_upsert(account)
        raise RuntimeError("simulated write failure")

    monkeypatch.setattr(player_repo, "upsert", write_then_fail)
    with pytest.raises(RuntimeError, match="simulated write failure"):
        player_service.update_from_coc({"player_tag": "#ROLLBACK", "account_name": "测试"})

    assert player_repo.get("#ROLLBACK") is None
    assert not db.conn.in_transaction


def test_player_service_commits_repository_write(player_service, player_repo, db):
    player_service.update_from_coc({"player_tag": "#COMMIT", "account_name": "测试"})

    assert player_repo.get("#COMMIT") is not None
    assert not db.conn.in_transaction


def test_nested_database_transaction_uses_savepoint(db):
    db.conn.execute("INSERT INTO accounts(player_tag) VALUES (?)", ("#OUTER",))

    with pytest.raises(RuntimeError, match="rollback inner work"):
        with db.transaction():
            db.conn.execute("INSERT INTO accounts(player_tag) VALUES (?)", ("#INNER",))
            raise RuntimeError("rollback inner work")

    assert db.conn.execute(
        "SELECT 1 FROM accounts WHERE player_tag = ?", ("#OUTER",)
    ).fetchone()
    assert db.conn.execute(
        "SELECT 1 FROM accounts WHERE player_tag = ?", ("#INNER",)
    ).fetchone() is None
    db.conn.rollback()


def test_list_members_by_clan_closes_core_read_transaction(tmp_path):
    db_path = str(tmp_path / "player-members.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, clan_tag, membership_status)
           VALUES ('#P1', '玩家', '#CLAN', 'member')"""
    )
    legacy_db.conn.commit()
    legacy_db.close()

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    try:
        with core.session() as session:
            service = PlayerService(PlayerRepository(session.conn), session.transaction)
            members = service.list_members_by_clan(["#CLAN"])
            assert [member["player_tag"] for member in members] == ["#P1"]
            assert not session.conn.in_transaction()
    finally:
        core.dispose()
