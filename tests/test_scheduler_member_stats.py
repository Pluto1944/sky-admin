import json
from datetime import datetime, timedelta, timezone

import config
import modules.coc_sync.service as service_module
from scripts.scheduler import (
    JOBS,
    _run_capital_member_stats,
    _run_clan_games_stats,
    _run_farm_stats,
    _run_member_combat_stats,
    _run_player_details,
    run_one,
)
from shared.db.connection import Database
from shared.db.core import CoreDatabase
from modules.coc_sync.war_history import war_history_key


def test_capital_member_job_writes_ended_seasons(tmp_path, monkeypatch):
    db_path = str(tmp_path / "capital.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    db = Database(db_path)
    db.init_schema()
    db.close()
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#OWN", "name": "自有部落", "enabled": True},
    ])
    monkeypatch.setattr("scripts.scheduler.PLAYER_DETAIL_REQUEST_DELAY_SECONDS", 0)

    class FakeService:
        def fetch_capital_raid_seasons(self, clan_tag, limit=8):
            assert clan_tag == "#OWN"
            return [{
                "state": "ended",
                "startTime": "20261002T070000.000Z",
                "endTime": "20261005T070000.000Z",
                "members": [{
                    "tag": "#P1", "name": "甲", "attackLimit": 5,
                    "bonusAttackLimit": 1, "attacks": 6,
                    "capitalResourcesLooted": 88888,
                }],
            }]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    result = _run_capital_member_stats(
        now=datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc)
    )
    assert result["status"] == "success"
    db = Database(db_path)
    row = db.conn.execute("SELECT * FROM capital_raid_member_results").fetchone()
    assert row["player_tag"] == "#P1"
    assert row["capital_resources_looted"] == 88888
    db.close()


def test_capital_member_job_uses_injected_core_session(tmp_path, monkeypatch):
    db_path = str(tmp_path / "capital-core.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.close()
    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#OWN", "name": "自有部落", "enabled": True},
    ])
    session_ref = []

    class FakeService:
        def fetch_capital_raid_seasons(self, clan_tag, limit=8):
            assert not session_ref[0].conn.in_transaction()
            assert clan_tag == "#OWN"
            return [{
                "state": "ended",
                "startTime": "20261002T070000.000Z",
                "endTime": "20261005T070000.000Z",
                "members": [{
                    "tag": "#P1", "name": "甲", "attackLimit": 5,
                    "bonusAttackLimit": 1, "attacks": 6,
                    "capitalResourcesLooted": 88888,
                }],
            }]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    try:
        with core.session() as session:
            session_ref.append(session)
            result = _run_capital_member_stats(
                now=datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc), db=session,
            )
        assert result["status"] == "success"

        verify = Database(db_path)
        row = verify.conn.execute(
            "SELECT player_tag, capital_resources_looted FROM capital_raid_member_results"
        ).fetchone()
        assert tuple(row) == ("#P1", 88888)
        verify.close()
    finally:
        core.dispose()


def test_clan_games_job_uses_previous_month_baseline(tmp_path, monkeypatch):
    db_path = str(tmp_path / "games.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "ALLIANCE_CLAN_TAGS", ["#OWN"])
    monkeypatch.setattr("scripts.scheduler.PLAYER_DETAIL_REQUEST_DELAY_SECONDS", 0)
    db = Database(db_path)
    db.init_schema()
    db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, clan_tag, membership_status, activity_observed_since)
           VALUES ('#P1', '甲', '#OWN', 'member', '2026-09-01T00:00:00+00:00')"""
    )
    db.conn.execute(
        """INSERT INTO clan_games_member_snapshots
           (period, player_tag, cumulative_value, points, complete, fetched_at)
           VALUES ('2026-09', '#P1', 4000, NULL, 0, '2026-09-29T00:00:00+00:00')"""
    )
    db.conn.commit()
    db.close()

    class FakeService:
        def fetch_player(self, player_tag):
            return {
                "tag": player_tag, "name": "甲", "role": "member",
                "clan": {"tag": "#OWN", "name": "自有部落"},
                "attackWins": 12,
                "achievements": [{"name": "Games Champion", "value": 7500}],
            }

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    result = _run_clan_games_stats(
        now=datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc)
    )
    assert result["status"] == "success"
    db = Database(db_path)
    row = db.conn.execute(
        "SELECT points, complete FROM clan_games_member_snapshots WHERE period='2026-10'"
    ).fetchone()
    assert row["points"] == 3500
    assert row["complete"] == 1
    assert db.conn.execute(
        "SELECT season_attack_wins FROM accounts WHERE player_tag='#P1'"
    ).fetchone()["season_attack_wins"] == 12
    db.close()


def test_clan_games_job_uses_injected_core_session(tmp_path, monkeypatch):
    db_path = str(tmp_path / "games-core.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.conn.execute(
        """INSERT INTO accounts
           (player_tag, account_name, clan_tag, membership_status)
           VALUES ('#P1', '甲', '#OWN', 'member')"""
    )
    legacy_db.conn.execute(
        """INSERT INTO clan_games_member_snapshots
           (period, player_tag, cumulative_value, points, complete, fetched_at)
           VALUES ('2026-09', '#P1', 4000, NULL, 0, '2026-09-29T00:00:00+00:00')"""
    )
    legacy_db.conn.commit()
    legacy_db.close()

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setattr(config, "ALLIANCE_CLAN_TAGS", ["#OWN"])
    monkeypatch.setattr("scripts.scheduler.PLAYER_DETAIL_REQUEST_DELAY_SECONDS", 0)
    session_ref = []

    class FakeService:
        def fetch_player(self, player_tag):
            assert not session_ref[0].conn.in_transaction()
            assert player_tag == "#P1"
            return {
                "tag": player_tag, "name": "甲", "role": "member",
                "clan": {"tag": "#OWN", "name": "自有部落"},
                "attackWins": 12,
                "achievements": [{"name": "Games Champion", "value": 7500}],
            }

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    try:
        with core.session() as session:
            session_ref.append(session)
            result = _run_clan_games_stats(
                now=datetime(2026, 10, 28, 20, 0, tzinfo=timezone.utc), db=session,
            )
        assert result["status"] == "success"

        verify = Database(db_path)
        row = verify.conn.execute(
            "SELECT points, complete FROM clan_games_member_snapshots WHERE period='2026-10'"
        ).fetchone()
        assert (row["points"], row["complete"]) == (3500, 1)
        verify.close()
    finally:
        core.dispose()


def test_clan_games_force_before_event_creates_previous_month_baseline(tmp_path, monkeypatch):
    db_path = str(tmp_path / "games-baseline.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "ALLIANCE_CLAN_TAGS", ["#OWN"])
    monkeypatch.setattr("scripts.scheduler.PLAYER_DETAIL_REQUEST_DELAY_SECONDS", 0)
    db = Database(db_path)
    db.init_schema()
    db.conn.execute(
        """INSERT INTO accounts (player_tag, account_name, clan_tag, membership_status)
           VALUES ('#P1', '甲', '#OWN', 'member')"""
    )
    db.conn.commit()
    db.close()

    class FakeService:
        def fetch_player(self, player_tag):
            return {
                "tag": player_tag, "name": "甲", "role": "member",
                "clan": {"tag": "#OWN"},
                "achievements": [{"name": "Games Champion", "value": 4000}],
            }

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    result = _run_clan_games_stats(
        force=True, now=datetime(2026, 10, 2, 0, 0, tzinfo=timezone.utc)
    )
    assert result["status"] == "success"
    db = Database(db_path)
    row = db.conn.execute("SELECT * FROM clan_games_member_snapshots").fetchone()
    assert row["period"] == "2026-09"
    assert row["points"] is None
    assert row["complete"] == 0
    db.close()


def test_member_combat_stats_job_uses_injected_core_session(tmp_path):
    db_path = str(tmp_path / "member-facts.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    war = {
        "clan_tag": "#AAA",
        "clan_name": "测试部落",
        "category": "combat",
        "status": "war_ended",
        "war_type": "regular",
        "team_size": 1,
        "attacks_per_member": 2,
        "preparation_start_time": "20261012T030000.000Z",
        "start_time": "20261013T030000.000Z",
        "end_time": "20261014T030000.000Z",
        "opponent": {"tag": "#BBB", "name": "对手部落"},
        "rows": [{
            "clan_member": {
                "player_tag": "#P1",
                "town_hall_level": 18,
                "position": 1,
                "attacks": [{
                    "attacker_tag": "#P1",
                    "defender_tag": "#TARGET",
                    "target_position": 1,
                    "order": 1,
                    "stars": 3,
                }],
            },
        }],
    }
    legacy_db.conn.execute(
        """INSERT INTO war_history_cache
           (clan_tag, war_key, clan_name, category, opponent_tag, opponent_name,
            status, result, preparation_start_time, start_time, end_time,
            data_json, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "#AAA", war_history_key(war), "测试部落", "combat", "#BBB", "对手部落",
            "war_ended", "win", war["preparation_start_time"], war["start_time"],
            war["end_time"], json.dumps(war), "2026-10-14T03:00:00+00:00",
        ),
    )
    legacy_db.conn.commit()
    legacy_db.close()

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    try:
        with core.session() as session:
            result = _run_member_combat_stats(session)
        assert result["status"] == "success"
        assert "物化 1 场" in result["reason"]

        verify = Database(db_path)
        fact = verify.conn.execute(
            "SELECT actual_attacks, three_stars FROM member_war_facts "
            "WHERE clan_tag='#AAA' AND player_tag='#P1'"
        ).fetchone()
        assert tuple(fact) == (1, 1)
        verify.close()
    finally:
        core.dispose()


def test_farm_stats_job_upserts_through_injected_core_session(tmp_path, monkeypatch):
    db_path = str(tmp_path / "farm-stats.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.close()
    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setattr(config, "get_farm_clans", lambda: [{"tag": "#FARM"}])

    stats = [{
        "clan_tag": "#FARM",
        "clan_name": "互刷营",
        "category": "farm",
        "member_count": 47,
        "matching_value": 123,
    }]
    monkeypatch.setattr(
        "modules.coc_sync.clashking.farm_stats.get_all_farm_stats",
        lambda clans, delay: stats,
    )
    try:
        with core.session() as session:
            result = _run_farm_stats(session)
        assert result["status"] == "success"

        stats[0] = {**stats[0], "member_count": 48, "matching_value": 124}
        with core.session() as session:
            _run_farm_stats(session)

        verify = Database(db_path)
        row = verify.conn.execute(
            "SELECT member_count, stats_json FROM farm_stats WHERE clan_tag='#FARM'"
        ).fetchone()
        assert row["member_count"] == 48
        assert json.loads(row["stats_json"])["matching_value"] == 124
        verify.close()
    finally:
        core.dispose()


def test_player_details_uses_injected_core_session_and_short_read_transaction(
    tmp_path, monkeypatch,
):
    db_path = str(tmp_path / "player-details.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    alliance_ids = {}
    for key, plan in (("eligible", "premium"), ("expired", "premium"), ("free", "free")):
        legacy_db.conn.execute(
            """INSERT INTO alliances
               (alliance_key, name, status, plan_code, created_at, updated_at)
               VALUES (?, ?, 'active', ?, ?, ?)""",
            (key, key, plan, now, now),
        )
        alliance_ids[key] = legacy_db.conn.execute(
            "SELECT id FROM alliances WHERE alliance_key=?", (key,),
        ).fetchone()["id"]
    for key, clan_tag in (("eligible", "#HIGH"), ("expired", "#EXPIRED"), ("free", "#FREE")):
        legacy_db.conn.execute(
            """INSERT INTO alliance_clans
               (alliance_id, clan_tag, category, sort_order, status, created_at, updated_at)
               VALUES (?, ?, 'normal', 0, 'active', ?, ?)""",
            (alliance_ids[key], clan_tag, now, now),
        )
    legacy_db.conn.execute(
        """INSERT INTO alliance_plan_grants
           (alliance_id, plan_code, status, starts_at, expires_at, created_at, updated_at)
           VALUES (?, 'premium', 'active', ?, ?, ?, ?)""",
        (
            alliance_ids["expired"], now,
            (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(timespec="seconds"),
            now, now,
        ),
    )
    for player_tag, clan_tag in (("#P1", "#HIGH"), ("#P2", "#EXPIRED"), ("#P3", "#FREE")):
        legacy_db.conn.execute(
            """INSERT INTO accounts
               (player_tag, account_name, clan_tag, membership_status)
               VALUES (?, ?, ?, 'member')""",
            (player_tag, player_tag, clan_tag),
        )
    legacy_db.conn.commit()
    legacy_db.close()

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setattr(config, "CLANS", [])
    monkeypatch.setattr(config, "ALLIANCE_CLAN_TAGS", ["#HIGH"])
    monkeypatch.setattr("scripts.scheduler.PLAYER_DETAIL_REQUEST_DELAY_SECONDS", 0)
    fetched = []
    session_ref = []

    class FakeService:
        def __init__(self, api_client=None):
            assert api_client is None

        def fetch_player(self, player_tag):
            # The selection read must finish before the external API call begins.
            assert not session_ref[0].conn.in_transaction()
            fetched.append(player_tag)
            return {
                "tag": player_tag,
                "name": "玩家",
                "clan": {"tag": "#HIGH", "name": "高级部落"},
                "attackWins": 17,
            }

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    try:
        with core.session() as session:
            session_ref.append(session)
            result = _run_player_details(session)
        assert result["status"] == "success"
        assert fetched == ["#P1"]

        verify = Database(db_path)
        assert verify.conn.execute(
            "SELECT season_attack_wins FROM accounts WHERE player_tag='#P1'"
        ).fetchone()[0] == 17
        verify.close()
    finally:
        core.dispose()


def test_scheduler_injects_its_database_for_migrated_jobs(monkeypatch):
    db = Database(":memory:")
    db.init_schema()
    received = []
    for job_id in ("farm_stats", "player_details", "coc_sync"):
        monkeypatch.setitem(JOBS[job_id], "run", lambda task_db: (
            received.append(task_db) or {"status": "success", "reason": "test"}
        ))
    try:
        for job_id in ("farm_stats", "player_details", "coc_sync"):
            result = run_one(db, job_id)
            assert result["status"] == "success"
        assert received == [db, db, db]
    finally:
        db.close()


def test_scheduler_injects_database_and_force_for_migrated_force_job(monkeypatch):
    db = Database(":memory:")
    db.init_schema()
    received = []
    for job_id in (
        "current_wars", "cwl_live", "cwl", "capital_raid_status", "capital_member_stats",
        "clan_games_stats",
    ):
        monkeypatch.setitem(
            JOBS[job_id],
            "run",
            lambda force=False, db=None: (
                received.append((db, force))
                or {"status": "success", "reason": "test"}
            ),
        )
    try:
        for job_id in (
            "current_wars", "cwl_live", "cwl", "capital_raid_status", "capital_member_stats",
            "clan_games_stats",
        ):
            result = run_one(db, job_id, force=True)
            assert result["status"] == "success"
        assert received == [
            (db, True), (db, True), (db, True), (db, True), (db, True), (db, True),
        ]
    finally:
        db.close()


def test_scheduler_control_plane_persists_through_core_session(tmp_path, monkeypatch):
    from scripts.scheduler import _ensure_rows

    db_path = tmp_path / "scheduler-core.sqlite3"
    legacy = Database(str(db_path))
    legacy.init_schema()
    legacy.close()
    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    monkeypatch.setitem(
        JOBS["farm_stats"],
        "run",
        lambda db: {"status": "success", "reason": "core scheduler probe"},
    )

    try:
        with core.session() as session:
            _ensure_rows(session)
            result = run_one(session, "farm_stats")
            assert result == {"status": "success", "reason": "core scheduler probe"}
            assert not session.conn.in_transaction()

        check = Database(str(db_path))
        row = check.conn.execute(
            "SELECT last_status, run_count, fail_count FROM sync_jobs WHERE job_id='farm_stats'"
        ).fetchone()
        observed_run = check.conn.execute(
            "SELECT status, reason FROM sync_job_runs WHERE job_id='farm_stats'"
        ).fetchone()
        assert tuple(row) == ("success", 1, 0)
        assert tuple(observed_run) == ("success", "core scheduler probe")
        check.close()
    finally:
        core.dispose()


def test_member_jobs_are_registered_with_bounded_intervals():
    assert JOBS["player_details"]["interval"] == 1440
    assert JOBS["member_combat_stats"]["interval"] == 1440
    assert JOBS["capital_raid_status"]["interval"] == 10
    assert JOBS["capital_raid_status"]["use_scheduler_db"] is True
    assert JOBS["capital_member_stats"]["use_scheduler_db"] is True
    assert JOBS["clan_games_stats"]["use_scheduler_db"] is True
    assert JOBS["capital_member_stats"]["interval"] == 360
    assert JOBS["clan_games_stats"]["interval"] == 360
