import importlib
import os
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from shared.db.core import CoreDatabase, create_database_engine, resolve_database_url
from shared.db.schema import metadata
from modules.player.repository import PlayerRepository
from modules.player.service import PlayerService


def test_database_url_uses_current_sqlite_configuration_by_default(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    url = resolve_database_url(None)
    assert url.get_backend_name() == "sqlite"
    assert url.drivername == "sqlite+pysqlite"


def test_postgres_urls_select_psycopg_three():
    url = resolve_database_url("postgres://sky:secret@db.example/league")
    assert url.drivername == "postgresql+psycopg"
    assert url.username == "sky"
    assert url.database == "league"


def test_sqlite_core_database_supports_named_parameters_and_nested_rollback():
    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    try:
        with database.transaction() as connection:
            connection.execute(text("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)"))
            connection.execute(
                text("INSERT INTO sample (id, value) VALUES (:id, :value)"),
                {"id": 1, "value": "outer"},
            )
            try:
                with database.transaction(connection=connection):
                    connection.execute(
                        text("INSERT INTO sample (id, value) VALUES (:id, :value)"),
                        {"id": 2, "value": "inner"},
                    )
                    raise RuntimeError("rollback savepoint")
            except RuntimeError:
                pass

        with database.connect() as connection:
            values = connection.execute(
                text("SELECT value FROM sample ORDER BY id"),
            ).scalars().all()
        assert values == ["outer"]
    finally:
        database.dispose()


def test_sqlite_engine_applies_foreign_keys_and_busy_timeout():
    engine = create_database_engine("sqlite+pysqlite:///:memory:")
    try:
        with engine.connect() as connection:
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert connection.exec_driver_sql("PRAGMA busy_timeout").scalar_one() == 5000
    finally:
        engine.dispose()


def test_canonical_metadata_matches_initial_postgres_baseline_inventory():
    baseline = importlib.import_module(
        "shared.db.migrations.versions.0001_initial_schema"
    )

    assert set(metadata.tables) == set(baseline.TABLE_NAMES)
    assert len(metadata.tables) == 50
    assert sum(len(table.indexes) for table in metadata.tables.values()) == len(
        baseline.INDEX_DDL
    )


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to run the PostgreSQL integration test",
)
def test_postgres_core_database_supports_named_parameters_and_nested_rollback():
    database = CoreDatabase(os.environ["TEST_POSTGRES_URL"])
    try:
        with database.transaction() as connection:
            connection.execute(text(
                "CREATE TEMP TABLE core_db_sample "
                "(id INTEGER PRIMARY KEY, value TEXT) ON COMMIT DROP"
            ))
            connection.execute(
                text("INSERT INTO core_db_sample (id, value) VALUES (:id, :value)"),
                {"id": 1, "value": "outer"},
            )
            with pytest.raises(RuntimeError, match="rollback savepoint"):
                with database.transaction(connection=connection):
                    connection.execute(
                        text("INSERT INTO core_db_sample (id, value) VALUES (:id, :value)"),
                        {"id": 2, "value": "inner"},
                    )
                    raise RuntimeError("rollback savepoint")

            values = connection.execute(
                text("SELECT value FROM core_db_sample ORDER BY id"),
            ).scalars().all()
            assert values == ["outer"]
    finally:
        database.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a local disposable PostgreSQL database",
)
def test_postgres_alembic_baseline_creates_schema_and_invariants(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if parsed_url.host not in {"localhost", "127.0.0.1", "::1"}:
        pytest.skip("schema migration integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for schema migration checks")

    from sqlalchemy import create_engine

    monkeypatch.setenv("DATABASE_URL", database_url)
    engine = create_engine(database_url)
    schema_name = f"migration_probe_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")
            connection.commit()
            connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            connection.commit()

            config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")

            differences = compare_metadata(MigrationContext.configure(connection), metadata)
            assert differences == []

            player_database = CoreDatabase(engine=engine)
            player_repository = PlayerRepository(connection)
            player_service = PlayerService(
                player_repository,
                lambda: player_database.transaction(connection=connection),
            )
            player_service.update_from_coc({
                "player_tag": "#PGPLAYER",
                "account_name": "PostgreSQL 试点",
                "town_hall_level": 18,
                "coc_raw": {"name": "PostgreSQL 试点", "donations": 20},
            })
            player_service.update_history_score("#PGPLAYER", 17.5)
            saved_player = player_service.get("#PGPLAYER")
            assert saved_player["account_name"] == "PostgreSQL 试点"
            assert saved_player["town_hall_level"] == 18
            assert saved_player["history_score"] == 17.5

            with pytest.raises(RuntimeError, match="rollback player savepoint"):
                with player_database.transaction(connection=connection):
                    player_service.update_from_coc({
                        "player_tag": "#PGROLLBACK",
                        "account_name": "回滚试点",
                    })
                    raise RuntimeError("rollback player savepoint")
            assert player_repository.get("#PGROLLBACK") is None

            table_count = connection.execute(text("""
                SELECT count(*) FROM information_schema.tables
                WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'
                  AND table_name <> 'alembic_version'
            """)).scalar_one()
            assert table_count == 50

            indexes = connection.execute(text("""
                SELECT indexname, indexdef FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND indexname IN (
                    'uq_farm_auth_active_creator',
                    'idx_alliance_members_one_active_leader',
                    'uq_farm_rounds_one_current',
                    'idx_alliances_one_active_user_free'
                  )
            """)).all()
            assert len(indexes) == 4
            assert all("WHERE" in row.indexdef for row in indexes)
            user_free_index = next(
                row.indexdef for row in indexes
                if row.indexname == "idx_alliances_one_active_user_free"
            )
            assert "creation_source" in user_free_index and "IS NOT NULL" in user_free_index

            trigger_count = connection.execute(text("""
                SELECT count(*) FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = current_schema() AND NOT t.tgisinternal
            """)).scalar_one()
            assert trigger_count == 4

            connection.execute(text("""
                INSERT INTO alliance_plans(plan_code, display_name, max_clans, sync_tier,
                                           created_at, updated_at)
                VALUES ('pg_probe_plan', 'PG probe', 1, 'low', 'now', 'now')
            """))
            alliance_id = connection.execute(text("""
                INSERT INTO alliances(alliance_key, name, plan_code, creation_source,
                                      created_at, updated_at)
                VALUES ('pg-probe-alliance', 'PG probe', 'pg_probe_plan', 'migration', 'now', 'now')
                RETURNING id
            """)).scalar_one()
            connection.execute(text("""
                INSERT INTO alliance_clans(alliance_id, clan_tag, category, sort_order,
                                           status, verification_status, source, created_at, updated_at)
                VALUES (:alliance_id, '#PG1', 'other', 0, 'active', 'unverified', 'manual', 'now', 'now')
            """), {"alliance_id": alliance_id})
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(text("""
                        INSERT INTO alliance_clans(alliance_id, clan_tag, category, sort_order,
                                                   status, verification_status, source, created_at, updated_at)
                        VALUES (:alliance_id, '#PG2', 'other', 0, 'active', 'unverified', 'manual', 'now', 'now')
                    """), {"alliance_id": alliance_id})

            connection.execute(text("""
                INSERT INTO alliance_plans(plan_code, display_name, max_clans, sync_tier,
                                           created_at, updated_at)
                VALUES ('pg_probe_high', 'PG probe high', 2, 'low', 'now', 'now')
            """))
            high_alliance_id = connection.execute(text("""
                INSERT INTO alliances(alliance_key, name, plan_code, creation_source,
                                      created_at, updated_at)
                VALUES ('pg-probe-high-alliance', 'PG probe high', 'pg_probe_high', 'migration', 'now', 'now')
                RETURNING id
            """)).scalar_one()
            for clan_tag in ("#PGH1", "#PGH2"):
                connection.execute(text("""
                    INSERT INTO alliance_clans(alliance_id, clan_tag, category, sort_order,
                                               status, verification_status, source, created_at, updated_at)
                    VALUES (:alliance_id, :clan_tag, 'other', 0, 'active', 'unverified', 'manual', 'now', 'now')
                """), {"alliance_id": high_alliance_id, "clan_tag": clan_tag})

            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(text("""
                        UPDATE alliances SET plan_code = 'pg_probe_plan'
                        WHERE id = :alliance_id
                    """), {"alliance_id": high_alliance_id})
            with pytest.raises(IntegrityError):
                with connection.begin_nested():
                    connection.execute(text("""
                        UPDATE alliance_plans SET max_clans = 1
                        WHERE plan_code = 'pg_probe_high'
                    """))

    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()
