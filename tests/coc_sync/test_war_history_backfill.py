import config

import scripts.backfill_war_history as backfill
from modules.coc_sync.current_war import normalize_current_war
from scripts.scheduler import _archive_current_war
from shared.db.connection import Database

from scripts.backfill_war_history import prepare_clan_history
from tests.postgres_test_utils import is_local_postgres_test_url

from .test_current_war import _war


def test_prepare_clan_history_keeps_latest_regular_ended_wars():
    older = _war()
    older["state"] = "warEnded"
    newer = _war()
    newer["state"] = "warEnded"
    newer["preparationStartTime"] = "20260927T010000.000Z"
    newer["startTime"] = "20260928T010000.000Z"
    newer["endTime"] = "20260929T010000.000Z"
    cwl = _war()
    cwl["state"] = "warEnded"
    cwl["type"] = "cwl"
    cwl["attacksPerMember"] = 1

    result = prepare_clan_history(
        [older, cwl, newer],
        {"tag": "#AAA", "name": "我方", "category": "combat"},
        keep=1,
        synced_at="2026-10-01T00:00:00+00:00",
    )

    assert len(result) == 1
    assert result[0]["end_time"] == "20260929T010000.000Z"
    assert result[0]["status"] == "war_ended"


def test_apply_backfill_preserves_current_active_snapshot(tmp_path, monkeypatch):
    db_path = str(tmp_path / "backfill.sqlite3")
    clan = {"tag": "#AAA", "name": "我方", "category": "combat", "enabled": True}
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "CLANS", [clan])

    active_raw = _war()
    active_raw["state"] = "inWar"
    active_raw["preparationStartTime"] = "20261001T010000.000Z"
    active_raw["startTime"] = "20261002T010000.000Z"
    active_raw["endTime"] = "20261003T010000.000Z"
    active = normalize_current_war(active_raw, clan, "2026-10-02T00:00:00+00:00")
    db = Database(db_path)
    db.init_schema()
    assert not _archive_current_war(db, active)
    db.conn.execute(
        """INSERT INTO current_war_cache
           (clan_tag, clan_name, category, status, data_json, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        ("#AAA", "我方", "combat", "in_war", "{}", "2026-10-02T00:00:00+00:00"),
    )
    db.conn.commit()
    db.close()

    ended = _war()
    ended["state"] = "warEnded"
    monkeypatch.setattr(backfill, "fetch_war_log", lambda tag, limit: [ended])

    assert backfill.run(limit=100, keep=15, apply=True) == 0
    db = Database(db_path)
    rows = db.conn.execute(
        "SELECT status FROM war_history_cache WHERE clan_tag='#AAA' ORDER BY status"
    ).fetchall()
    assert [row["status"] for row in rows] == ["war_ended"]
    assert db.conn.execute(
        "SELECT status FROM current_war_cache WHERE clan_tag='#AAA'"
    ).fetchone()["status"] == "in_war"
    db.close()


def test_apply_backfill_uses_postgres_database_url(monkeypatch):
    import os
    import uuid
    from pathlib import Path

    import pytest
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    from shared.db.core import CoreDatabase
    from shared.db.sql import execute_sql

    database_url = os.environ.get("TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("set TEST_POSTGRES_URL to run the backfill PostgreSQL integration test")

    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("backfill PostgreSQL integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for PostgreSQL integration")

    schema_name = f"war_backfill_{uuid.uuid4().hex[:12]}"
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
        monkeypatch.setenv(
            "DATABASE_URL", scoped_url.render_as_string(hide_password=False)
        )
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        with engine.connect() as connection:
            alembic_config = Config(
                str(Path(__file__).resolve().parents[2] / "alembic.ini")
            )
            alembic_config.attributes["connection"] = connection
            command.upgrade(alembic_config, "head")
            connection.commit()

        clan = {"tag": "#AAA", "name": "我方", "category": "combat", "enabled": True}
        monkeypatch.setattr(config, "CLANS", [clan])
        ended = _war()
        ended["state"] = "warEnded"
        monkeypatch.setattr(backfill, "fetch_war_log", lambda tag, limit: [ended])

        assert backfill.run(limit=100, keep=15, apply=True) == 0

        with database.connect() as connection:
            history = execute_sql(
                connection,
                "SELECT status, source FROM war_history_cache WHERE clan_tag = :clan_tag",
                {"clan_tag": "#AAA"},
            ).mappings().all()
            facts = execute_sql(
                connection,
                "SELECT COUNT(*) AS count FROM member_war_facts WHERE clan_tag = :clan_tag",
                {"clan_tag": "#AAA"},
            ).mappings().one()

        assert len(history) == 1
        assert history[0]["status"] == "war_ended"
        assert history[0]["source"] == "clashking_history_backfill"
        assert facts["count"] == 2
    finally:
        database.dispose()
        engine.dispose()
        with base_engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        base_engine.dispose()
