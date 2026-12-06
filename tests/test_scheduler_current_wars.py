import json
from datetime import datetime, timezone

import config
import modules.coc_sync.service as service_module
from scripts.scheduler import _archive_current_war, _current_war_refresh_minutes, _run_current_wars
from shared.db.connection import Database
from shared.db.core import CoreDatabase
from tests.postgres_test_utils import is_local_postgres_test_url


def test_scheduler_writes_success_and_error_cache(tmp_path, monkeypatch):
    db_path = str(tmp_path / "current-war.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    db = Database(db_path)
    db.init_schema()
    db.close()

    class FakeService:
        def fetch_current_wars(self, clans):
            assert [clan["tag"] for clan in clans] == ["#OK", "#BAD"]
            return [
                {
                    "clan_tag": "#OK", "clan_name": "成功部落", "category": "combat",
                    "status": "not_in_war", "rows": [], "error": None,
                    "synced_at": "2026-09-27T01:00:00+00:00",
                },
                {
                    "clan_tag": "#BAD", "clan_name": "失败部落", "category": "farm",
                    "status": "error", "rows": [], "error": "模拟失败",
                    "synced_at": "2026-09-27T01:00:00+00:00",
                },
            ]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#OK", "name": "成功部落", "category": "combat", "enabled": True},
        {"tag": "#BAD", "name": "失败部落", "category": "farm", "enabled": True},
    ])

    result = _run_current_wars()

    assert result == {"status": "success", "reason": "同步 1 个部落，失败 1"}
    db = Database(db_path)
    rows = db.conn.execute(
        "SELECT clan_tag, status, data_json FROM current_war_cache ORDER BY clan_tag"
    ).fetchall()
    assert [(row["clan_tag"], row["status"]) for row in rows] == [
        ("#BAD", "error"), ("#OK", "not_in_war")
    ]
    assert json.loads(rows[0]["data_json"])["error"] == "模拟失败"
    db.close()


def _scheduler_war(status="in_war"):
    return {
        "clan_tag": "#OK", "clan_name": "成功部落", "category": "combat",
        "status": status, "state": "warEnded" if status == "war_ended" else "inWar",
        "war_type": "random", "team_size": 2, "attacks_per_member": 2,
        "preparation_start_time": "20260927T000000.000Z",
        "start_time": "20260927T230000.000Z", "end_time": "20260928T230000.000Z",
        "opponent": {"tag": "#ENEMY", "name": "对手"},
        "rows": [{"clan_member": {"player_tag": "#P1", "attacks": [
            {"order": 1, "stars": 3, "target_position": 1},
        ]}}],
        "error": None, "synced_at": "2026-09-28T01:00:00+00:00",
    }


def test_current_war_ignores_nonfinal_snapshots_for_history(tmp_path, monkeypatch):
    db_path = str(tmp_path / "summary-refresh.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#OK", "name": "成功部落", "category": "combat", "enabled": True},
    ])
    db = Database(db_path)
    db.init_schema()
    db.conn.execute(
        "INSERT INTO accounts (player_tag, account_name) VALUES ('#P1', '甲')"
    )
    db.conn.commit()
    db.close()

    item = _scheduler_war("in_war")

    class FakeService:
        def fetch_current_wars(self, _clans):
            return [item]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)

    _run_current_wars(force=True, now=datetime(2026, 9, 28, 1, tzinfo=timezone.utc))

    item = _scheduler_war("war_ended")
    _run_current_wars(force=True, now=datetime(2026, 9, 28, 1, 2, tzinfo=timezone.utc))

    _run_current_wars(force=True, now=datetime(2026, 9, 28, 1, 4, tzinfo=timezone.utc))
    db = Database(db_path)
    assert db.conn.execute("SELECT COUNT(*) FROM war_history_cache").fetchone()[0] == 1
    db.close()


def _seed_cache(db, tag, status, attempted_at, failure_count=0, start_time=None):
    payload = {
        "clan_tag": tag,
        "clan_name": tag,
        "category": "normal",
        "status": status,
        "rows": [],
        "error": "模拟失败" if status == "error" else None,
        "synced_at": attempted_at,
        "start_time": start_time,
    }
    db.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, error, updated_at,
            attempted_at, failure_count)
           VALUES (?, ?, 'normal', ?, ?, ?, ?, ?, ?)""",
        (
            tag, tag, status, json.dumps(payload), payload["error"], attempted_at,
            attempted_at, failure_count,
        ),
    )
    db.conn.commit()


def test_non_active_current_war_states_use_configured_intervals():
    now = datetime(2026, 9, 30, 0, 0, tzinfo=timezone.utc)

    assert _current_war_refresh_minutes({"status": "not_in_war"}, now) == 5
    assert _current_war_refresh_minutes({"status": "war_ended"}, now) == 5
    assert _current_war_refresh_minutes({"status": "cwl"}, now) == 30
    assert _current_war_refresh_minutes(
        {"status": "preparation", "data_json": json.dumps({
            "start_time": "20260930T020000.000Z",
        })},
        now,
    ) == 30
    assert _current_war_refresh_minutes(
        {"status": "preparation", "data_json": json.dumps({
            "start_time": "20260930T003000.000Z",
        })},
        now,
    ) == 2
    assert _current_war_refresh_minutes(
        {"status": "in_war", "failure_count": 2}, now,
    ) == 10


def test_scheduler_keeps_last_successful_snapshot_on_transient_error(tmp_path, monkeypatch):
    db_path = str(tmp_path / "stale-current-war.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#STALE", "name": "保留快照部落", "category": "combat", "enabled": True},
    ])
    db = Database(db_path)
    db.init_schema()
    _seed_cache(db, "#STALE", "in_war", "2026-09-30T00:00:00+00:00")
    db.close()

    class FakeService:
        def fetch_current_wars(self, clans):
            return [{
                "clan_tag": "#STALE", "clan_name": "保留快照部落", "category": "combat",
                "status": "error", "rows": [], "error": "The read operation timed out",
                "synced_at": "2026-09-30T00:02:00+00:00",
            }]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)

    result = _run_current_wars(
        force=True,
        now=datetime(2026, 9, 30, 0, 2, tzinfo=timezone.utc),
    )

    assert result == {"status": "failed", "reason": "全部 1 个部落同步失败"}
    db = Database(db_path)
    row = db.conn.execute(
        """SELECT status, data_json, error, updated_at, attempted_at, failure_count
           FROM current_war_cache WHERE clan_tag = '#STALE'"""
    ).fetchone()
    assert row["status"] == "in_war"
    assert json.loads(row["data_json"])["status"] == "in_war"
    assert row["error"] == "The read operation timed out"
    assert row["updated_at"] == "2026-09-30T00:00:00+00:00"
    assert row["attempted_at"] == "2026-09-30T00:02:00+00:00"
    assert row["failure_count"] == 1
    db.close()


def test_scheduler_refreshes_each_clan_by_cached_state(tmp_path, monkeypatch):
    db_path = str(tmp_path / "state-aware.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#WAR", "name": "战斗日", "enabled": True},
        {"tag": "#PREP-NEAR", "name": "临近开战", "enabled": True},
        {"tag": "#PREP-FAR", "name": "准备日", "enabled": True},
        {"tag": "#IDLE", "name": "无战争", "enabled": True},
        {"tag": "#ENDED", "name": "已结束", "enabled": True},
    ])
    db = Database(db_path)
    db.init_schema()
    last_attempt = "2026-09-30T00:00:00+00:00"
    _seed_cache(db, "#WAR", "in_war", last_attempt)
    _seed_cache(
        db, "#PREP-NEAR", "preparation", last_attempt,
        start_time="20260930T003000.000Z",
    )
    _seed_cache(
        db, "#PREP-FAR", "preparation", last_attempt,
        start_time="20260930T020000.000Z",
    )
    _seed_cache(db, "#IDLE", "not_in_war", last_attempt)
    _seed_cache(db, "#ENDED", "war_ended", last_attempt)
    db.close()

    requested = []

    class FakeService:
        def fetch_current_wars(self, clans):
            requested.extend(clan["tag"] for clan in clans)
            return [
                {
                    "clan_tag": clan["tag"], "clan_name": clan["name"],
                    "category": "normal", "status": "in_war", "rows": [],
                    "error": None, "synced_at": "2026-09-30T00:02:00+00:00",
                }
                for clan in clans
            ]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)

    result = _run_current_wars(now=datetime(2026, 9, 30, 0, 2, tzinfo=timezone.utc))

    assert requested == ["#WAR", "#PREP-NEAR"]
    assert result == {"status": "success", "reason": "同步 2 个部落，按状态跳过 3"}


def test_scheduler_uses_error_backoff_and_force_override(tmp_path, monkeypatch):
    db_path = str(tmp_path / "backoff.sqlite3")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#ERROR", "name": "失败部落", "enabled": True},
    ])
    db = Database(db_path)
    db.init_schema()
    _seed_cache(db, "#ERROR", "error", "2026-09-30T00:00:00+00:00", failure_count=3)
    db.close()

    requested = []

    class FakeService:
        def fetch_current_wars(self, clans):
            requested.extend(clan["tag"] for clan in clans)
            return [{
                "clan_tag": "#ERROR", "clan_name": "失败部落", "category": "normal",
                "status": "not_in_war", "rows": [], "error": None,
                "synced_at": "2026-09-30T00:05:00+00:00",
            }]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)

    skipped = _run_current_wars(now=datetime(2026, 9, 30, 0, 5, tzinfo=timezone.utc))
    forced = _run_current_wars(
        force=True,
        now=datetime(2026, 9, 30, 0, 5, tzinfo=timezone.utc),
    )

    assert skipped == {"status": "skipped", "reason": "1 个部落均未到刷新时间"}
    assert forced == {"status": "success", "reason": "同步 1 个部落"}
    assert requested == ["#ERROR"]

    db = Database(db_path)
    row = db.conn.execute(
        "SELECT failure_count, attempted_at FROM current_war_cache WHERE clan_tag = '#ERROR'"
    ).fetchone()
    assert row["failure_count"] == 0
    assert row["attempted_at"] == "2026-09-30T00:05:00+00:00"
    db.close()


def test_archive_current_war_keeps_latest_forty_five_ended_wars(tmp_path):
    db = Database(str(tmp_path / "history.sqlite3"))
    db.init_schema()
    for day in range(1, 49):
        item = {
            "clan_tag": "#AAA", "clan_name": "我方", "category": "combat",
            "status": "war_ended", "state": "warEnded", "war_type": "random",
            "attacks_per_member": 2, "preparation_start_time": f"202609{day:02d}T000000.000Z",
            "start_time": f"202609{day:02d}T230000.000Z",
            "end_time": f"202609{day + 1:02d}T230000.000Z", "result": "victory",
            "opponent": {"tag": f"#B{day}", "name": f"对手{day}"},
            "rows": [], "synced_at": "2026-10-01T00:00:00+00:00",
        }
        assert _archive_current_war(db, item)
    db.conn.commit()

    rows = db.conn.execute(
        "SELECT end_time FROM war_history_cache WHERE clan_tag='#AAA' ORDER BY end_time"
    ).fetchall()
    assert len(rows) == 45
    assert rows[0]["end_time"] == "20260905T230000.000Z"
    db.close()


def test_only_ended_war_is_archived_and_current_war_stays_in_current_cache(tmp_path):
    db = Database(str(tmp_path / "history-active.sqlite3"))
    db.init_schema()
    active = {
        "clan_tag": "#AAA", "clan_name": "我方", "category": "combat",
        "status": "in_war", "state": "inWar", "war_type": "random",
        "attacks_per_member": 2, "preparation_start_time": "20261001T000000.000Z",
        "start_time": "20261002T000000.000Z", "end_time": "20261003T000000.000Z",
        "result": "leading", "opponent": {"tag": "#ACTIVE", "name": "当前对手"},
        "rows": [], "synced_at": "2026-10-02T01:00:00+00:00",
    }
    ended = {
        **active,
        "status": "war_ended", "state": "warEnded",
        "preparation_start_time": "20260920T000000.000Z",
        "start_time": "20260921T000000.000Z", "end_time": "20260922T000000.000Z",
        "result": "victory", "opponent": {"tag": "#ENDED", "name": "历史对手"},
    }
    assert not _archive_current_war(db, active)
    assert _archive_current_war(db, ended, cleanup_active=False)
    db.conn.commit()

    rows = db.conn.execute(
        "SELECT status FROM war_history_cache WHERE clan_tag='#AAA' ORDER BY status"
    ).fetchall()
    assert [row["status"] for row in rows] == ["war_ended"]
    db.close()


def test_current_wars_uses_injected_core_session_without_network_transaction(
    tmp_path, monkeypatch,
):
    db_path = str(tmp_path / "core-current-war.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, updated_at, attempted_at)
           VALUES ('#CORE', 'Core 部落', 'combat', 'not_in_war', '{}',
                   '2026-09-30T00:00:00+00:00', '2026-09-30T00:00:00+00:00')"""
    )
    legacy_db.conn.commit()
    legacy_db.close()

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    observed_transaction_state = []
    item = {
        "clan_tag": "#CORE", "clan_name": "Core 部落", "category": "combat",
        "status": "not_in_war", "rows": [], "error": None,
        "synced_at": "2026-09-30T00:02:00+00:00",
    }

    class FakeService:
        def fetch_current_wars(self, clans):
            observed_transaction_state.append(session.conn.in_transaction())
            assert [clan["tag"] for clan in clans] == ["#CORE"]
            return [item]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    try:
        with core.session() as session:
            result = _run_current_wars(
                force=True,
                clans=[{"tag": "#CORE", "name": "Core 部落", "category": "combat"}],
                db=session,
            )
            assert not session.conn.in_transaction()

        assert observed_transaction_state == [False]
        assert result == {"status": "success", "reason": "同步 1 个部落"}

        verify_db = Database(db_path)
        try:
            row = verify_db.conn.execute(
                "SELECT status FROM current_war_cache WHERE clan_tag = '#CORE'"
            ).fetchone()
            assert row["status"] == "not_in_war"
        finally:
            verify_db.close()
    finally:
        core.dispose()


def test_postgres_archive_current_war_keeps_latest_forty_five_ended_wars(monkeypatch):
    import os
    import uuid
    from datetime import timedelta
    from pathlib import Path

    import pytest
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from shared.db.sql import execute_sql

    database_url = os.environ.get("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("set TEST_POSTGRES_URL to run the PostgreSQL scheduler integration test")

    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("scheduler PostgreSQL integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for scheduler integration")
    monkeypatch.setenv("DATABASE_URL", database_url)

    schema_name = f"current_war_scheduler_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    base_engine = create_engine(database_url)
    scoped_query = dict(parsed_url.query)
    search_path_option = f"-csearch_path={schema_name}"
    existing_options = scoped_query.get("options")
    scoped_query["options"] = (
        f"{existing_options} {search_path_option}"
        if existing_options
        else search_path_option
    )
    scoped_url = parsed_url.set(query=scoped_query)
    engine = create_engine(scoped_url)
    database = CoreDatabase(engine=engine)
    try:
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        with engine.connect() as connection:
            alembic_config = Config(
                str(Path(__file__).resolve().parents[1] / "alembic.ini")
            )
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")
            connection.commit()

        first_end_time = None
        with database.session() as session:
            with session.transaction():
                for day in range(48):
                    start = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=day)
                    end = start + timedelta(days=1)
                    item = {
                        "clan_tag": "#PGCLAN", "clan_name": "PostgreSQL 部落",
                        "category": "combat", "status": "war_ended",
                        "state": "warEnded", "war_type": "random",
                        "attacks_per_member": 2,
                        "preparation_start_time": start.strftime("%Y%m%dT%H%M%S.000Z"),
                        "start_time": (start + timedelta(hours=23)).strftime(
                            "%Y%m%dT%H%M%S.000Z"
                        ),
                        "end_time": (end + timedelta(hours=23)).strftime(
                            "%Y%m%dT%H%M%S.000Z"
                        ),
                        "result": "victory",
                        "opponent": {"tag": f"#PG{day}", "name": f"对手{day}"},
                        "rows": [], "synced_at": "2026-03-01T00:00:00+00:00",
                    }
                    if day == 3:
                        first_end_time = item["end_time"]
                    assert _archive_current_war(session, item)

        with database.connect() as connection:
            rows = execute_sql(
                connection,
                "SELECT end_time FROM war_history_cache WHERE clan_tag = :clan_tag "
                "ORDER BY end_time",
                {"clan_tag": "#PGCLAN"},
            ).mappings().fetchall()
        assert len(rows) == 45
        assert rows[0]["end_time"] == first_end_time
    finally:
        database.dispose()
        engine.dispose()
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        base_engine.dispose()
