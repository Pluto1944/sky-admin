import importlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError

from shared.db.core import (
    POSTGRES_LOCK_TIMEOUT_MS,
    CoreDatabase,
    _configure_postgres_connection,
    create_database_engine,
    resolve_database_url,
    retry_postgres_deadlock,
)
from shared.db.schema import metadata
from tests.postgres_test_utils import is_local_postgres_test_url
from modules.player.repository import PlayerRepository
from modules.player.service import PlayerService
from modules.cwl_registration.repository import RegistrationRepository
from modules.player.farm_management import farm_management_by_clan, upsert_fill_accounts
from modules.player.member_stats import materialize_war_member_facts, member_summary_map
from modules.coc_sync.cwl_projection import rebuild_league_results
from scripts.fetch_cwl_data import rebuild_period_from_connection, rebuild_period_from_raw
from modules.alliance.access import (
    AllianceContext,
    ensure_sky_admin_membership,
    resolve_alliance_context,
    resolve_alliance_public_context,
)
from modules.alliance.cwl_config import (
    CwlConfigError,
    add_team,
    amend_frozen_team,
    confirm_season,
    copy_previous,
    create_season,
    delete_team,
    list_seasons,
    season_payload,
    sync_sky_league_teams,
    update_team,
)
from modules.alliance.migration import (
    SKY_ALLIANCE_KEY,
    apply_sky_migration,
    preview_sky_migration,
)
from modules.alliance.free_alliance import (
    archive_free_alliance,
    create_free_alliance,
    rename_free_alliance,
    subscribe_free_clan,
)
from modules.alliance.plans import ensure_plan_catalog
from modules.alliance.operations import (
    add_managed_clan,
    archive_suspended_alliance,
    create_platform_alliance,
    create_share_link,
    free_registration_policy,
    grant_alliance_plan,
    join_from_share,
    list_managed_clans,
    list_join_requests,
    manual_set_clan_verification,
    platform_alliance_detail,
    platform_dashboard,
    platform_rename_alliance,
    reconcile_expired_plan_grants,
    record_share_visit,
    request_alliance_join,
    remove_managed_clan,
    review_join_request,
    reorder_managed_clans,
    share_preview,
    set_alliance_status,
    update_managed_clan,
    update_platform_settings,
)
from modules.sync_queue.planner import SyncPlanner
from modules.sync_queue.repository import SyncQueueRepository
from shared.observability import (
    ExternalRequestEvent,
    finish_job_run,
    interrupt_running_job_runs,
    prune_observability_history,
    start_job_run,
)
from shared.runtime_identity import RuntimeIdentity
from shared.db.sql import transaction_scope
from shared.service_runtime import (
    get_service_runtime,
    record_service_runtime,
    touch_service_runtime,
)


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


def test_postgres_connect_hook_sets_and_commits_finite_lock_timeout():
    class FakeCursor:
        def __init__(self):
            self.statements = []
            self.closed = False

        def execute(self, statement):
            self.statements.append(statement)

        def close(self):
            self.closed = True

    class FakeDbapiConnection:
        def __init__(self):
            self.fake_cursor = FakeCursor()
            self.committed = False

        def cursor(self):
            return self.fake_cursor

        def commit(self):
            self.committed = True

    connection = FakeDbapiConnection()
    _configure_postgres_connection(connection, None)

    assert connection.fake_cursor.statements == [
        f"SET lock_timeout = '{POSTGRES_LOCK_TIMEOUT_MS}ms'"
    ]
    assert connection.committed
    assert connection.fake_cursor.closed


def test_postgres_deadlock_retry_replays_whole_transaction(monkeypatch):
    class SimulatedPostgresDeadlock(Exception):
        sqlstate = "40P01"

    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    # Keep the test local while exercising the same transaction restart path used by PG.
    database._is_postgresql = True
    monkeypatch.setattr("shared.db.core.time.sleep", lambda _delay: None)
    try:
        with database.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE deadlock_retry_probe (attempt INTEGER NOT NULL)"
            ))

        attempts = 0

        @retry_postgres_deadlock
        def insert_with_one_deadlock(connection):
            nonlocal attempts
            attempts += 1
            connection.execute(
                text("INSERT INTO deadlock_retry_probe (attempt) VALUES (:attempt)"),
                {"attempt": attempts},
            )
            if attempts == 1:
                raise SimulatedPostgresDeadlock("synthetic 40P01")
            return attempts

        with database.session() as session:
            assert insert_with_one_deadlock(session.conn) == 2
            assert not session.conn.in_transaction()

        with database.connect() as connection:
            rows = connection.execute(text(
                "SELECT attempt FROM deadlock_retry_probe ORDER BY attempt"
            )).scalars().all()
        assert attempts == 2
        assert rows == [2]
    finally:
        database.dispose()


def test_postgres_deadlock_retry_has_a_strict_three_attempt_limit(monkeypatch):
    class SimulatedPostgresDeadlock(Exception):
        pgcode = "40P01"

    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    database._is_postgresql = True
    monkeypatch.setattr("shared.db.core.time.sleep", lambda _delay: None)
    attempts = 0

    def always_deadlock(_connection):
        nonlocal attempts
        attempts += 1
        raise SimulatedPostgresDeadlock("synthetic deadlock")

    try:
        with database.session() as session:
            with pytest.raises(SimulatedPostgresDeadlock):
                session.run_transaction(always_deadlock)
        assert attempts == 3  # initial attempt plus exactly two retries
    finally:
        database.dispose()


def test_postgres_lock_timeout_is_not_retried_as_a_deadlock(monkeypatch):
    class SimulatedPostgresLockTimeout(Exception):
        sqlstate = "55P03"

    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    database._is_postgresql = True
    monkeypatch.setattr("shared.db.core.time.sleep", lambda _delay: None)
    attempts = 0

    @retry_postgres_deadlock
    def operation(_connection):
        nonlocal attempts
        attempts += 1
        raise SimulatedPostgresLockTimeout("synthetic lock timeout")

    try:
        with database.session() as session:
            with pytest.raises(SimulatedPostgresLockTimeout):
                operation(session.conn)
        assert attempts == 1
    finally:
        database.dispose()


def test_transaction_scope_keeps_sqlite_root_and_nested_rollback_boundaries():
    import sqlite3

    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("CREATE TABLE transaction_scope_probe (id INTEGER PRIMARY KEY)")
        connection.commit()

        with transaction_scope(connection):
            connection.execute("INSERT INTO transaction_scope_probe VALUES (1)")
            with pytest.raises(RuntimeError, match="nested scope rollback"):
                with transaction_scope(connection):
                    connection.execute("INSERT INTO transaction_scope_probe VALUES (2)")
                    raise RuntimeError("nested scope rollback")
            assert connection.in_transaction

        with pytest.raises(RuntimeError, match="root scope rollback"):
            with transaction_scope(connection):
                connection.execute("INSERT INTO transaction_scope_probe VALUES (3)")
                raise RuntimeError("root scope rollback")

        values = [row[0] for row in connection.execute(
            "SELECT id FROM transaction_scope_probe ORDER BY id"
        ).fetchall()]
        assert values == [1]
    finally:
        connection.close()


def test_core_database_session_commits_autobegun_reads_and_uses_nested_savepoints():
    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    try:
        with database.engine.begin() as connection:
            connection.execute(text(
                "CREATE TABLE core_session_probe (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            ))

        with database.session() as session:
            # A normal read autobegins a Core transaction before the write use case.
            assert session.conn.execute(text(
                "SELECT COUNT(*) FROM core_session_probe"
            )).scalar_one() == 0
            with transaction_scope(session.conn):
                session.conn.execute(text(
                    "INSERT INTO core_session_probe (id, value) VALUES (:id, :value)"
                ), {"id": 1, "value": "committed"})
                with pytest.raises(RuntimeError, match="savepoint rollback"):
                    with transaction_scope(session.conn):
                        session.conn.execute(text(
                            "INSERT INTO core_session_probe (id, value) VALUES (:id, :value)"
                        ), {"id": 2, "value": "rolled back"})
                        raise RuntimeError("savepoint rollback")
            assert not session.conn.in_transaction()

        with database.connect() as connection:
            rows = connection.execute(text(
                "SELECT id, value FROM core_session_probe ORDER BY id"
            )).all()
            assert rows == [(1, "committed")]
    finally:
        database.dispose()


def test_canonical_metadata_matches_initial_baseline_and_followup_indexes():
    baseline = importlib.import_module(
        "shared.db.migrations.versions.0001_initial_schema"
    )

    assert set(metadata.tables) == set(baseline.TABLE_NAMES)
    assert len(metadata.tables) == 50
    index_names = {
        index.name
        for table in metadata.tables.values()
        for index in table.indexes
    }
    assert sum(len(table.indexes) for table in metadata.tables.values()) == len(
        baseline.INDEX_DDL
    ) + 2
    assert {
        "idx_sync_job_runs_started_at",
        "idx_external_requests_run_id",
    } <= index_names


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to run the PostgreSQL integration test",
)
def test_postgres_core_database_supports_named_parameters_and_nested_rollback():
    database = CoreDatabase(os.environ["TEST_POSTGRES_URL"])
    try:
        with database.transaction() as connection:
            lock_timeout_ms = connection.execute(text(
                "SELECT setting::integer FROM pg_settings WHERE name='lock_timeout'"
            )).scalar_one()
            assert lock_timeout_ms == POSTGRES_LOCK_TIMEOUT_MS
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
    reason="set TEST_POSTGRES_URL to run PostgreSQL session integration",
)
def test_postgres_core_database_session_commits_autobegun_reads():
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("session integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for session integration")

    database = CoreDatabase(database_url)
    schema_name = f"core_session_probe_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    try:
        with database.engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        with database.session() as session:
            session.conn.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            with transaction_scope(session.conn):
                session.conn.execute(text(
                    "CREATE TABLE core_session_probe (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
                ))
                session.conn.execute(text(
                    "INSERT INTO core_session_probe (id, value) VALUES (:id, :value)"
                ), {"id": 1, "value": "committed"})
            assert not session.conn.in_transaction()

        with database.connect() as connection:
            rows = connection.execute(text(
                f"SELECT id, value FROM {quoted_schema}.core_session_probe ORDER BY id"
            )).all()
            assert rows == [(1, "committed")]
    finally:
        with database.engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        database.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to run PostgreSQL API dependency integration",
)
def test_postgres_api_core_dependency_uses_request_scoped_connections(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("API dependency integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for API dependency checks")

    from sqlalchemy import create_engine
    from api_server import deps

    monkeypatch.setenv("DATABASE_URL", database_url)
    deps.dispose_core_database()
    engine = create_engine(database_url)
    schema_name = f"api_core_dependency_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    first_request = second_request = None
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")

        first_request = deps.get_core_db()
        first_session = next(first_request)
        second_request = deps.get_core_db()
        second_session = next(second_request)
        assert first_session.conn is not second_session.conn

        first_session.conn.exec_driver_sql(f"SET search_path TO {quoted_schema}")
        with first_session.transaction(write=True) as connection:
            connection.exec_driver_sql(
                "CREATE TABLE dependency_probe (id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            connection.exec_driver_sql(
                "INSERT INTO dependency_probe (id, value) VALUES (1, 'persisted')"
            )

        second_session.conn.exec_driver_sql(f"SET search_path TO {quoted_schema}")
        assert second_session.conn.exec_driver_sql(
            "SELECT value FROM dependency_probe"
        ).scalar_one() == "persisted"
    finally:
        if first_request is not None:
            first_request.close()
        if second_request is not None:
            second_request.close()
        deps.dispose_core_database()
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_postgres_farm_account_repository_uses_core_connection(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("farm repository integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for repository checks")

    from sqlalchemy import create_engine

    from modules.farm_system.repository import FarmAccountRepository, FarmClanRepository

    monkeypatch.setenv("DATABASE_URL", database_url)
    engine = create_engine(database_url)
    database = CoreDatabase(engine=engine)
    schema_name = f"farm_account_core_{uuid.uuid4().hex[:12]}"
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
            connection.commit()

        with database.session() as session:
            session.conn.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            repository = FarmAccountRepository(session)
            created = repository.create_account(
                username="  FARM.Core@Example.COM  ",
                display_name="PG 互刷账号",
                password_hash="test-hash",
                role="creator",
            )
            assert created["username"] == "farm.core@example.com"
            assert created["token_version"] == 1

            logged_in = repository.mark_login(created["id"])
            assert logged_in["last_login_at"]

            changed = repository.change_password(
                created["id"], "new-test-hash", actor_account_id=created["id"],
            )
            assert changed["password_hash"] == "new-test-hash"
            assert changed["token_version"] == 2

            second_account = repository.create_account(
                username="farm.member@example.com",
                display_name="PG 互刷成员",
                password_hash="member-test-hash",
            )
            clans = FarmClanRepository(session)
            clan = clans.create_clan(
                clan_tag="2qq", clan_name="PG 测试营", account_id=created["id"],
                actor_account_id=created["id"],
            )
            assert clan["clan_tag"] == "#2QQ"
            assert clans.list_clans(account_id=created["id"])[0]["id"] == clan["id"]

            updated_clan = clans.update_clan(
                "#2QQ", clan_name="PG 测试营（停用）", status="disabled",
                actor_account_id=created["id"],
            )
            assert updated_clan["clan_name"] == "PG 测试营（停用）"
            transferred_clan = clans.transfer(
                "#2QQ", account_id=second_account["id"], actor_account_id=created["id"],
            )
            assert transferred_clan["account_id"] == second_account["id"]

            audit_actions = session.conn.execute(text(
                """SELECT action FROM farm_audit_logs WHERE entity_type='farm_account'
                   ORDER BY id"""
            )).scalars().all()
            assert audit_actions == [
                "account.created", "account.password_changed", "account.created",
            ]
            clan_audit_actions = session.conn.execute(text(
                """SELECT action FROM farm_audit_logs WHERE entity_type='farm_clan'
                   ORDER BY id"""
            )).scalars().all()
            assert clan_audit_actions == ["clan.created", "clan.updated", "clan.transferred"]
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        database.dispose()
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_postgres_migrated_api_routes_use_core_dependency(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("API dependency integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for API dependency checks")

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine

    from api_server import deps
    from api_server.alliance_routes import router as alliance_router
    from api_server.alliance_operations_routes import router as alliance_operations_router
    from api_server.routes import router as api_router
    from api_server.auth import optional_user, require_user
    from api_server.farm_system_routes import (
        get_farm_coc_client,
        router as farm_system_router,
    )
    from api_server import routes as api_routes
    from modules.farm_system.security import hash_password
    from shared.runtime_identity import capture_runtime_identity

    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("FARM_SYSTEM_ENABLED", "true")
    monkeypatch.setenv("SYNC_QUEUE_WORKER_ENABLED", "true")
    monkeypatch.setenv("SYNC_QUEUE_LIVE_TYPES", "clan_profile")
    monkeypatch.setenv("FARM_JWT_SECRET", "pg-farm-test-secret-that-is-long-enough")
    monkeypatch.setattr(
        api_routes, "_wechat_code2openid", lambda _code: "pg-core-api-created-user"
    )
    deps.dispose_core_database()
    engine = create_engine(database_url)
    schema_name = f"alliance_operations_api_{uuid.uuid4().hex[:12]}"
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
            connection.commit()

            user_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-core-api-operator', 'member', 'now', 'now')
                RETURNING id
            """)).scalar_one()
            connection.execute(text("""
                INSERT INTO platform_admins (user_id, status, note, created_at, updated_at)
                VALUES (:user_id, 'active', 'API Core migration test', 'now', 'now')
            """), {"user_id": user_id})
            connection.execute(text("""
                INSERT INTO farm_auth_accounts
                    (username, display_name, password_hash, role, status,
                     token_version, created_at, updated_at)
                VALUES ('pg.farm@example.com', 'PG 互刷账号', :password_hash,
                        'creator', 'active', 1, 'now', 'now')
            """), {"password_hash": hash_password("farm-api-test-password")})
            connection.execute(text("""
                INSERT INTO alliance_plans
                    (plan_code, display_name, max_clans, sync_tier, entitlements_json,
                     status, created_at, updated_at)
                VALUES ('pg_api_test', 'PostgreSQL API Test', 10, 'internal', '{}',
                        'active', 'now', 'now')
            """))
            alliance_id = connection.execute(text("""
                INSERT INTO alliances
                    (alliance_key, name, status, plan_code, creation_source,
                     created_by_user_id, created_at, updated_at)
                VALUES ('pg-api-test', 'PostgreSQL API 联盟', 'active', 'pg_api_test',
                        'platform', :user_id, 'now', 'now')
                RETURNING id
            """), {"user_id": user_id}).scalar_one()
            connection.execute(text("""
                INSERT INTO alliance_members
                    (alliance_id, user_id, role, status, joined_at, created_at, updated_at)
                VALUES (:alliance_id, :user_id, 'admin', 'active', 'now', 'now', 'now')
            """), {"alliance_id": alliance_id, "user_id": user_id})
            connection.execute(text("""
                INSERT INTO alliance_visits
                    (alliance_id, user_id, is_default, first_visited_at, last_visited_at)
                VALUES (:alliance_id, :user_id, 1, 'now', 'now')
            """), {"alliance_id": alliance_id, "user_id": user_id})
            connection.execute(text("""
                INSERT INTO alliance_clans
                    (alliance_id, clan_tag, clan_name, category, sort_order, status,
                     verification_status, source, created_at, updated_at)
                VALUES (:alliance_id, '#PGCLAN', 'PG 测试部落', 'combat', 0, 'active',
                        'verified', 'manual', 'now', 'now')
            """), {"alliance_id": alliance_id})
            connection.execute(text("""
                INSERT INTO accounts
                    (player_tag, account_name, town_hall_level, trophies, league_name,
                     clan_tag, clan_role, coc_raw, last_synced_at, season_attack_wins,
                     membership_status, player_name, status, history_score, updated_at)
                VALUES ('#PGROSTER', 'PG 成员', 18, 5000, 'Legend League', '#PGCLAN',
                        'member', '{"donations": 42, "donationsReceived": 12}', 'now', 9,
                        'member', 'PG 归属人', 'registered', 20, 'now')
            """))
            connection.execute(text("""
                INSERT INTO clan_profile_cache
                    (clan_tag, clan_name, category, status, data_json, updated_at, attempted_at)
                VALUES ('#PGCLAN', 'PG 测试部落', 'combat', 'success',
                        '{"memberList": []}', 'now', 'now'),
                       ('#PGOPP', 'PG 对手部落', 'combat', 'success',
                        '{"memberList": []}', 'now', 'now')
            """))
            season_id = connection.execute(text("""
                INSERT INTO alliance_cwl_seasons
                    (alliance_id, period, status, created_by_user_id, created_at, updated_at)
                VALUES (:alliance_id, '2026-06', 'complete', :user_id, 'now', 'now')
                RETURNING id
            """), {"alliance_id": alliance_id, "user_id": user_id}).scalar_one()
            connection.execute(text("""
                INSERT INTO alliance_cwl_teams
                    (season_id, team_index, clan_tag, clan_name_snapshot, team_alias,
                     manager_names, category, source, created_at, updated_at)
                VALUES (:season_id, 0, '#PGCLAN', 'PG 测试部落', 'PG 一队', '',
                        'combat', 'manual', 'now', 'now')
            """), {"season_id": season_id})
            connection.execute(text("""
                INSERT INTO league_results
                    (period, team_index, team_alias, team_name, clan_tag, category,
                     player_tag, account_name, attacks, offense_3stars,
                     defense_3stars, defense_total, fetched_at)
                VALUES ('2026-06', 0, 'PG 一队', 'PG 测试部落', '#PGCLAN', 'combat',
                        '#PGROSTER', 'PG 成员', 7, 3, 1, 4, '2026-06-10T00:00:00+00:00')
            """))
            connection.commit()

        app = FastAPI()
        app.state.runtime_identity = capture_runtime_identity("api")
        app.include_router(api_router)
        app.include_router(alliance_router)
        app.include_router(alliance_operations_router)
        app.include_router(farm_system_router)

        def core_session_override():
            with deps._get_core_database().session() as session:
                session.conn.exec_driver_sql(f"SET search_path TO {quoted_schema}")
                yield session

        app.dependency_overrides[deps.get_core_db] = core_session_override
        app.dependency_overrides[require_user] = lambda: {
            "openid": "pg-core-api-operator", "role": "member",
        }
        app.dependency_overrides[optional_user] = lambda: {
            "openid": "pg-core-api-operator", "role": "member",
        }

        class FakeFarmCocClient:
            def get_current_war(self, clan_tag):
                assert clan_tag == "#PGCLAN"
                return {
                    "state": "preparation",
                    "teamSize": 15,
                    "attacksPerMember": 2,
                    "preparationStartTime": "20261207T120000.000Z",
                    "startTime": "20261208T120000.000Z",
                    "endTime": "20261209T120000.000Z",
                    "clan": {"tag": "#PGCLAN", "name": "PG 测试部落", "members": []},
                    "opponent": {"tag": "#PGOPP", "name": "PG 对手部落", "members": []},
                }

        app.dependency_overrides[get_farm_coc_client] = FakeFarmCocClient

        with TestClient(app) as client:
            login_response = client.post("/api/wechat/login", json={"code": "test-code"})
            profile_response = client.patch(
                "/api/wechat/profile", json={"nickname": "PG API 测试"}
            )
            farm_login_response = client.post(
                "/api/farm-system/auth/login",
                json={
                    "username": "PG.FARM@example.com",
                    "password": "farm-api-test-password",
                },
            )
            farm_me_response = client.get(
                "/api/farm-system/me",
                headers={"Authorization": f"Bearer {farm_login_response.json()['token']}"},
            )
            farm_password_response = client.post(
                "/api/farm-system/auth/change-password",
                json={
                    "current_password": "farm-api-test-password",
                    "new_password": "farm-api-new-test-password",
                },
                headers={"Authorization": f"Bearer {farm_login_response.json()['token']}"},
            )
            farm_old_token_response = client.get(
                "/api/farm-system/me",
                headers={"Authorization": f"Bearer {farm_login_response.json()['token']}"},
            )
            farm_new_token_response = client.get(
                "/api/farm-system/me",
                headers={"Authorization": f"Bearer {farm_password_response.json()['token']}"},
            )
            farm_auth_header = {
                "Authorization": f"Bearer {farm_password_response.json()['token']}"
            }
            farm_admin_accounts_response = client.get(
                "/api/farm-system/admin/accounts", headers=farm_auth_header,
            )
            farm_create_account_response = client.post(
                "/api/farm-system/admin/accounts",
                json={
                    "username": "pg.farm.member@example.com",
                    "display_name": "PG 互刷成员",
                    "password": "farm-member-test-password",
                },
                headers=farm_auth_header,
            )
            farm_create_clan_response = client.post(
                "/api/farm-system/admin/clans",
                json={
                    "clan_tag": "#PGCLAN",
                    "account_id": farm_login_response.json()["account"]["id"],
                },
                headers=farm_auth_header,
            )
            farm_create_opponent_clan_response = client.post(
                "/api/farm-system/admin/clans",
                json={
                    "clan_tag": "#PGOPP",
                    "account_id": farm_create_account_response.json()["account"]["id"],
                },
                headers=farm_auth_header,
            )
            farm_clan_sync_response = client.post(
                "/api/farm-system/admin/clan-sync-requests",
                json={
                    "clan_tag": "#PGNEW",
                    "account_id": farm_create_account_response.json()["account"]["id"],
                },
                headers=farm_auth_header,
            )
            farm_clan_sync_status_response = client.get(
                "/api/farm-system/admin/clan-sync-requests/%23PGNEW",
                params={"account_id": farm_create_account_response.json()["account"]["id"]},
                headers=farm_auth_header,
            )
            farm_detail_refresh_response = client.post(
                "/api/farm-system/clans/%23PGCLAN/detail-refresh",
                headers=farm_auth_header,
            )
            farm_create_round_response = client.post(
                "/api/farm-system/admin/rounds",
                json={"scheduled_at": "2026-12-07T20:00:00+08:00"},
                headers=farm_auth_header,
            )
            farm_open_round_response = client.patch(
                f"/api/farm-system/admin/rounds/{farm_create_round_response.json()['round']['id']}",
                json={"status": "open"},
                headers=farm_auth_header,
            )
            farm_monitor_overview_response = client.get(
                "/api/farm-system/admin/monitor/overview", headers=farm_auth_header,
            )
            farm_monitor_clans_response = client.get(
                "/api/farm-system/admin/monitor/clans", headers=farm_auth_header,
            )
            farm_monitor_refresh_response = client.post(
                "/api/farm-system/creator/monitor/refresh", headers=farm_auth_header,
            )
            farm_dashboard_response = client.get(
                "/api/farm-system/dashboard", headers=farm_auth_header,
            )
            farm_clan_detail_response = client.get(
                "/api/farm-system/clans/%23PGCLAN/detail",
                headers=farm_auth_header,
            )
            farm_registration_response = client.post(
                f"/api/farm-system/rounds/{farm_create_round_response.json()['round']['id']}/clans/%23PGCLAN/register",
                headers=farm_auth_header,
            )
            farm_round_results_response = client.get(
                f"/api/farm-system/admin/rounds/{farm_create_round_response.json()['round']['id']}/results",
                headers=farm_auth_header,
            )
            match_id = next(
                row["match_id"] for row in farm_round_results_response.json()["clans"]
                if row["clan_tag"] == "#PGCLAN"
            )
            farm_revoke_match_response = client.post(
                f"/api/farm-system/creator/matches/{match_id}/revoke",
                json={"reason": "PostgreSQL 集成测试撤销"},
                headers=farm_auth_header,
            )
            with engine.connect() as connection:
                connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
                scores = connection.execute(text("""
                    SELECT score FROM farm_clans
                    WHERE id IN (:clan_id, :opponent_clan_id) ORDER BY id
                """), {
                    "clan_id": farm_create_clan_response.json()["clan"]["id"],
                    "opponent_clan_id": farm_create_opponent_clan_response.json()["clan"]["id"],
                }).scalars().all()
            farm_reopen_match_response = client.post(
                f"/api/farm-system/creator/matches/{match_id}/reopen",
                headers=farm_auth_header,
            )
            farm_round_results_response = client.get(
                f"/api/farm-system/admin/rounds/{farm_create_round_response.json()['round']['id']}/results",
                headers=farm_auth_header,
            )
            farm_cancel_round_response = client.post(
                f"/api/farm-system/creator/rounds/{farm_create_round_response.json()['round']['id']}/cancel",
                json={"reason": "PostgreSQL 集成测试结束"},
                headers=farm_auth_header,
            )
            farm_update_clan_response = client.patch(
                "/api/farm-system/admin/clans/%23PGCLAN",
                json={"clan_name": "PG 测试部落（停用）", "status": "disabled"},
                headers=farm_auth_header,
            )
            farm_transfer_clan_response = client.post(
                "/api/farm-system/admin/clans/%23PGCLAN/transfer",
                json={"account_id": farm_create_account_response.json()["account"]["id"]},
                headers=farm_auth_header,
            )
            farm_reset_password_response = client.post(
                f"/api/farm-system/creator/accounts/{farm_login_response.json()['account']['id']}/reset-password",
                json={"new_password": "pg-farm-reset-test-password"},
                headers=farm_auth_header,
            )
            bind_response = client.post(
                "/api/wechat/bind",
                json={"account_name": "PG 测试账号", "player_tag": "#PGTEST"},
            )
            me_response = client.get("/api/wechat/me")
            alliances_response = client.get("/api/me/alliances")
            alliance_clans_response = client.get(f"/api/alliances/{alliance_id}/clans")
            alliance_clan_detail_response = client.get(
                f"/api/alliances/{alliance_id}/clans/%23PGCLAN"
            )
            alliance_members_response = client.get(
                f"/api/alliances/{alliance_id}/members"
            )
            alliance_league_stats_response = client.get(
                f"/api/alliances/{alliance_id}/league-stats?period=2026-06"
            )
            migrated_api_responses = [
                client.get("/api/system/version"),
                client.get("/api/members"),
                client.get("/api/clan/overview"),
                client.get("/api/clan/current-wars"),
                client.get("/api/clan/war-history"),
                client.get("/api/clan/cwl-live"),
                client.get("/api/clan/cwl-check-in"),
                client.get("/api/clan/cwl-assembly"),
                client.get("/api/clan/league-stats?period=2026-06"),
                client.get("/api/clan/farm-config"),
            ]
            response = client.get("/api/platform/capability")

        assert login_response.status_code == 200
        assert login_response.json()["user"]["openid"] == "pg-core-api-created-user"
        assert login_response.json()["user"]["role"] == "member"
        assert "nickname" not in login_response.json()["user"]
        assert profile_response.status_code == 410
        assert farm_login_response.status_code == 200
        assert farm_login_response.json()["account"]["username"] == "pg.farm@example.com"
        assert farm_me_response.status_code == 200
        assert farm_me_response.json()["username"] == "pg.farm@example.com"
        assert farm_password_response.status_code == 200
        assert farm_old_token_response.status_code == 401
        assert farm_new_token_response.status_code == 200
        assert farm_admin_accounts_response.status_code == 200
        assert len(farm_admin_accounts_response.json()["accounts"]) == 1
        assert farm_create_account_response.status_code == 200
        assert farm_create_clan_response.status_code == 200
        assert farm_create_clan_response.json()["clan"]["clan_tag"] == "#PGCLAN"
        assert farm_create_opponent_clan_response.status_code == 200
        assert farm_clan_sync_response.status_code == 202
        assert farm_clan_sync_response.json()["sync"]["status"] == "syncing"
        assert farm_clan_sync_status_response.status_code == 200
        assert farm_clan_sync_status_response.json()["sync"]["status"] == "syncing"
        assert farm_detail_refresh_response.status_code == 202
        assert farm_detail_refresh_response.json()["refresh"]["profiles"][0]["accepted"] is True
        assert farm_create_round_response.status_code == 200
        assert farm_open_round_response.status_code == 200
        assert farm_monitor_overview_response.status_code == 200
        assert farm_monitor_overview_response.json()["war"]["total"] == 2
        assert farm_monitor_clans_response.status_code == 200
        assert farm_monitor_clans_response.json()["total"] == 2
        assert farm_monitor_refresh_response.status_code == 200
        assert farm_monitor_refresh_response.json()["queued"] == 2
        assert farm_create_round_response.json()["round"]["scheduled_at_beijing"] == (
            "2026-12-07T20:00:00+08:00"
        )
        assert farm_dashboard_response.status_code == 200
        assert farm_dashboard_response.json()["total_count"] == 1
        assert farm_round_results_response.status_code == 200
        assert farm_round_results_response.json()["total_count"] == 2
        assert farm_clan_detail_response.status_code == 200
        assert farm_clan_detail_response.json()["farm_round"]["id"] == (
            farm_create_round_response.json()["round"]["id"]
        )
        assert farm_revoke_match_response.status_code == 200
        assert farm_revoke_match_response.json()["status"] == "revoked"
        assert farm_reopen_match_response.status_code == 200
        assert farm_reopen_match_response.json()["status"] == "reopened"
        assert farm_registration_response.status_code == 200, farm_registration_response.text
        assert farm_registration_response.json()["registration_status"] == "internal_matched"
        assert farm_round_results_response.status_code == 200
        assert farm_round_results_response.json()["total_count"] == 2
        assert [clan["registration_status"] for clan in farm_round_results_response.json()["clans"]] == [
            "not_registered", "not_registered",
        ]
        assert scores == [0, 0]
        assert farm_cancel_round_response.status_code == 200
        assert farm_cancel_round_response.json()["status"] == "cancelled"
        assert farm_update_clan_response.status_code == 200
        assert farm_update_clan_response.json()["clan"]["status"] == "disabled"
        assert farm_transfer_clan_response.status_code == 200
        assert farm_transfer_clan_response.json()["clan"]["account_id"] == (
            farm_create_account_response.json()["account"]["id"]
        )
        assert farm_reset_password_response.status_code == 200
        assert farm_reset_password_response.json()["account"]["status"] == "active"
        assert bind_response.status_code == 200
        assert bind_response.json()["user"]["account_name"] == "PG 测试账号"
        assert bind_response.json()["user"]["player_tag"] == "#PGTEST"
        assert "nickname" not in bind_response.json()["user"]
        assert me_response.status_code == 200
        assert "nickname" not in me_response.json()
        assert alliances_response.status_code == 200
        assert alliances_response.json()["alliances"][0]["name"] == "PostgreSQL API 联盟"
        assert alliances_response.json()["browsed_alliances"] == []
        assert alliance_clans_response.status_code == 200, alliance_clans_response.text
        assert alliance_clans_response.json()["clans"][0]["member_count"] == 1
        assert alliance_clan_detail_response.status_code == 200
        assert alliance_clan_detail_response.json()["profile"] == {"memberList": []}
        assert alliance_members_response.status_code == 200
        assert alliance_members_response.json()["members"][0]["player_tag"] == "#PGROSTER"
        assert alliance_league_stats_response.status_code == 200
        assert alliance_league_stats_response.json()["stats"][0]["offense_1m"] == 0.429
        assert [response.status_code for response in migrated_api_responses] == [200] * len(
            migrated_api_responses
        )
        assert response.status_code == 200
        assert response.json()["allowed"] is True
    finally:
        deps.dispose_core_database()
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a local disposable PostgreSQL database",
)
def test_postgres_alembic_baseline_creates_schema_and_invariants(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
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

            runtime_database = CoreDatabase(engine=engine)
            runtime_transaction = lambda **kwargs: runtime_database.transaction(
                connection=connection, **kwargs
            )
            identity = RuntimeIdentity(
                component="scheduler", release_version="v-test",
                git_commit="a" * 40, git_describe="v-test-1-gaaaaaa",
                tracked_dirty=False, started_at="2026-12-06T00:00:00+00:00",
            )
            record_service_runtime(
                connection, identity, transaction=runtime_transaction,
                heartbeat_at="2026-12-06T00:01:00+00:00",
            )
            touch_service_runtime(
                connection, "scheduler", transaction=runtime_transaction,
                heartbeat_at="2026-12-06T00:02:00+00:00",
            )
            assert get_service_runtime(connection, "scheduler")["heartbeat_at"] == (
                "2026-12-06T00:02:00+00:00"
            )

            run_id = start_job_run(
                connection, "pg_observed", "2026-10-01T00:00:00+00:00",
                transaction=runtime_transaction,
            )
            observed_event = ExternalRequestEvent(
                job_id="pg_observed", provider="coc_official",
                operation="clan_profile", resource_key="#PGCLAN",
                outcome="rate_limited", http_status=429, duration_ms=25,
                error_type="HTTPError", started_at="2026-10-01T00:00:01+00:00",
            )
            finish_job_run(
                connection, run_id=run_id, job_id="pg_observed",
                finished_at="2026-10-01T00:00:02+00:00", status="success",
                duration_ms=2000, reason="observability integration", events=[observed_event],
                transaction=runtime_transaction,
            )
            observed = connection.execute(text(
                "SELECT status, external_request_count, external_failure_count, "
                "rate_limited_count FROM sync_job_runs WHERE id = :id"
            ), {"id": run_id}).one()
            assert tuple(observed) == ("success", 1, 1, 1)
            assert connection.execute(text(
                "SELECT count(*) FROM external_request_events WHERE run_id = :id"
            ), {"id": run_id}).scalar_one() == 1

            connection.execute(text(
                "INSERT INTO sync_jobs (job_id, job_name, last_status) "
                "VALUES ('sync_worker:pg_interrupted', 'worker test', 'running')"
            ))
            interrupted_id = start_job_run(
                connection, "sync_worker:pg_interrupted", "2026-10-02T00:00:00+00:00",
                transaction=runtime_transaction,
            )
            assert interrupt_running_job_runs(
                connection, interrupted_at="2026-10-02T00:01:00+00:00",
                job_id_prefix="sync_worker:", transaction=runtime_transaction,
            ) == 1
            assert connection.execute(text(
                "SELECT status FROM sync_job_runs WHERE id = :id"
            ), {"id": interrupted_id}).scalar_one() == "interrupted"
            assert connection.execute(text(
                "SELECT last_status FROM sync_jobs WHERE job_id = 'sync_worker:pg_interrupted'"
            )).scalar_one() == "interrupted"

            assert prune_observability_history(
                connection, retention_days=30,
                now=datetime(2026, 12, 6, tzinfo=timezone.utc),
                transaction=runtime_transaction,
            ) == 2
            assert connection.execute(text(
                "SELECT count(*) FROM external_request_events WHERE run_id = :id"
            ), {"id": run_id}).scalar_one() == 0

            registration_repository = RegistrationRepository(connection)
            with runtime_database.transaction(connection=connection):
                registration_id = registration_repository.add_registration({
                    "account_name": "PG 报名账号", "period": "2026-12",
                    "player_name": "PG 主号", "match_value": 12.5,
                    "join_combat": True, "player_tag": "#PGPLAYER",
                })
            with runtime_database.transaction(connection=connection):
                assert registration_repository.add_registration({
                    "account_name": "PG 报名账号", "period": "2026-12",
                    "match_value": 13.5, "join_combat": False,
                }) == registration_id
            pg_registration = registration_repository.get_registrations("2026-12")[0]
            assert pg_registration["match_value"] == 13.5
            assert pg_registration["player_tag"] == "#PGPLAYER"
            assert registration_repository.last_period_of("PG 报名账号") == "2026-12"
            with runtime_database.transaction(connection=connection):
                registration_repository.update_arrangement(registration_id, "combat", 1)
                registration_repository.update_team_info(registration_id, "PG 一队")
            arranged_registration = registration_repository.get_registrations("2026-12")[0]
            assert arranged_registration["league_type"] == "combat"
            assert arranged_registration["rank_order"] == 1
            assert arranged_registration["team_info"] == "PG 一队"
            with runtime_database.transaction(connection=connection):
                assert registration_repository.clear_arrangements("2026-12") == 1
                assert registration_repository.delete_period("2026-12") == 1
            assert registration_repository.get_registrations("2026-12") == []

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

            cwl_group = {
                "state": "ended",
                "rounds": [{"round": 1, "war_tags": ["#PGCWLWAR"]}],
            }
            cwl_wars = {
                "#PGCWLWAR": {
                    "status": "war_ended",
                    "clan": {
                        "tag": "#PGCLAN",
                        "members": [{
                            "player_tag": "#PGPLAYER",
                            "name": "PostgreSQL 试点",
                            "attacks": [{"defender_tag": "#PGTARGET", "stars": 3}],
                        }],
                    },
                    "opponent": {
                        "tag": "#PGOPP",
                        "members": [{
                            "player_tag": "#PGENEMY",
                            "attacks": [{"defender_tag": "#PGPLAYER", "stars": 2}],
                        }],
                    },
                },
            }
            cwl_team = {
                "period": "2026-10", "team_index": 7, "team_alias": "PG七队",
                "team_name": "PostgreSQL 试点联赛队", "clan_tag": "#PGCLAN",
                "category": "combat",
            }
            projected, skipped = rebuild_league_results(
                connection, cwl_group, cwl_wars, cwl_team,
                rebuilt_at="2026-10-08T00:00:00+00:00",
            )
            assert (projected, skipped) == (1, 0)
            cwl_result = connection.execute(text(
                """SELECT account_name, total_stars, attacks, appearances,
                          missed_attacks, offense_3stars, defense_3stars, defense_total
                   FROM league_results WHERE period = '2026-10' AND clan_tag = '#PGCLAN'
                     AND player_tag = '#PGPLAYER'"""
            )).one()
            assert tuple(cwl_result) == ("PostgreSQL 试点", 3, 1, 1, 0, 1, 0, 1)
            # Rebuilding is a replacement, not an accumulating duplicate write.
            rebuild_league_results(
                connection, cwl_group, cwl_wars, cwl_team,
                rebuilt_at="2026-10-08T00:01:00+00:00",
            )
            assert connection.execute(text(
                "SELECT count(*) FROM league_results "
                "WHERE period = '2026-10' AND clan_tag = '#PGCLAN'"
            )).scalar_one() == 1

            connection.execute(text("""
                INSERT INTO league_teams
                    (period, team_index, team_alias, team_name, clan_tag, category,
                     member_count, league_level)
                VALUES ('2026-11', 8, 'PG八队', 'PostgreSQL 试点联赛队',
                        '#PGCLAN', 'combat', 1, 'Champion I')
            """))
            pg_group = {
                "state": "ended",
                "rounds": [{"round": 1, "war_tags": ["#PGCWLARCHIVE"]}],
            }
            pg_war_archive = {
                "status": "war_ended",
                "clan": {
                    "tag": "#PGCLAN",
                    "members": [{
                        "player_tag": "#PGPLAYER", "name": "PostgreSQL 试点",
                        "attacks": [{"defender_tag": "#PGTARGET", "stars": 3}],
                    }],
                },
                "opponent": {"tag": "#PGOPP", "members": []},
            }
            connection.execute(text("""
                INSERT INTO cwl_live_group_cache
                    (period, clan_tag, team_index, team_alias, team_name, category,
                     status, data_json, attempted_at)
                VALUES ('2026-11', '#PGCLAN', 8, 'PG八队', 'PostgreSQL 试点联赛队',
                        'combat', 'ended', :data_json, '2026-11-08T00:00:00+00:00')
            """), {"data_json": json.dumps(pg_group)})
            connection.execute(text("""
                INSERT INTO cwl_live_war_cache
                    (war_tag, season, state, status, data_json, attempted_at)
                VALUES ('#PGCWLARCHIVE', '2026-11', 'warEnded', 'war_ended',
                        :data_json, '2026-11-08T00:00:00+00:00')
            """), {"data_json": json.dumps(pg_war_archive)})
            pg_rebuild = rebuild_period_from_connection(
                connection, "2026-11", rebuilt_at="2026-11-08T00:05:00+00:00",
            )
            assert pg_rebuild == (1, 1, 0)
            pg_group_status = connection.execute(text(
                "SELECT raw_status, raw_complete_at FROM cwl_live_group_cache "
                "WHERE period = '2026-11' AND clan_tag = '#PGCLAN'"
            )).one()
            assert tuple(pg_group_status) == (
                "complete", "2026-11-08T00:05:00+00:00"
            )
            assert connection.execute(text(
                "SELECT count(*) FROM league_results "
                "WHERE period = '2026-11' AND clan_tag = '#PGCLAN'"
            )).scalar_one() == 1
            parsed_pg_url = make_url(database_url)
            pg_query = dict(parsed_pg_url.query)
            search_path_option = f"-csearch_path={schema_name}"
            existing_options = pg_query.get("options")
            pg_query["options"] = (
                f"{existing_options} {search_path_option}"
                if existing_options
                else search_path_option
            )
            pg_url = parsed_pg_url.set(query=pg_query)
            monkeypatch.setenv("DATABASE_URL", pg_url.render_as_string(hide_password=False))
            connection.commit()
            assert rebuild_period_from_raw("2026-11") == (1, 1, 0)
            assert connection.execute(text(
                "SELECT count(*) FROM league_results "
                "WHERE period = '2026-11' AND clan_tag = '#PGCLAN'"
            )).scalar_one() == 1

            with pytest.raises(RuntimeError, match="rollback player savepoint"):
                with player_database.transaction(connection=connection):
                    player_service.update_from_coc({
                        "player_tag": "#PGROLLBACK",
                        "account_name": "回滚试点",
                    })
                    raise RuntimeError("rollback player savepoint")
            assert player_repository.get("#PGROLLBACK") is None

            pg_now = datetime.now(timezone.utc).replace(microsecond=0)
            pg_end_time = pg_now.isoformat()
            pg_war = {
                "clan_tag": "#PGCLAN", "clan_name": "PG test clan",
                "category": "combat", "status": "war_ended", "war_type": "random",
                "team_size": 1, "attacks_per_member": 2,
                "preparation_start_time": "20261205T000000.000Z",
                "start_time": "20261205T230000.000Z", "end_time": pg_end_time,
                "synced_at": pg_now.isoformat(),
                "opponent": {"tag": "#PGOPP", "name": "PG test opponent"},
                "rows": [{"clan_member": {
                    "player_tag": "#PGPLAYER", "town_hall_level": 18,
                    "position": 1, "attacks": [
                        {"attacker_tag": "#PGPLAYER", "defender_tag": "#PGTARGET",
                         "target_position": 1, "order": 1, "stars": 3},
                    ],
                }}],
            }
            fact_changes = materialize_war_member_facts(connection, pg_war)
            assert fact_changes.changed_player_tags == frozenset({"#PGPLAYER"})
            assert materialize_war_member_facts(connection, pg_war).changed_player_tags == frozenset()
            pg_war_key = connection.execute(text(
                "SELECT war_key FROM member_war_facts WHERE clan_tag = '#PGCLAN'"
            )).scalar_one()
            connection.execute(text("""
                INSERT INTO war_history_cache
                    (clan_tag, war_key, clan_name, category, opponent_tag, opponent_name,
                     status, result, preparation_start_time, start_time, end_time,
                     source, payload_version, data_json, updated_at)
                VALUES ('#PGCLAN', :war_key, 'PG test clan', 'combat', '#PGOPP',
                        'PG test opponent', 'war_ended', 'win', '20261205T000000.000Z',
                        '20261205T230000.000Z', :end_time, 'official_currentwar', 1,
                        '{}', :updated_at)
            """), {"war_key": pg_war_key, "end_time": pg_end_time,
                    "updated_at": pg_now.isoformat()})
            pg_summary = member_summary_map(
                connection, ["#PGPLAYER"], clan_tags=["#PGCLAN"]
            )["#PGPLAYER"]
            assert pg_summary["war_recent_15"]["war_count"] == 1
            assert pg_summary["war_recent_15"]["three_stars"] == 1
            connection.execute(text(
                "UPDATE accounts SET clan_tag = '#PGCLAN', clan_role = 'member' "
                "WHERE player_tag = '#PGPLAYER'"
            ))
            upsert_fill_accounts(connection, [{
                "account_number": "PG-FILL-1", "player_tag": "#PGPLAYER",
                "account_name_snapshot": "PostgreSQL 试点", "town_hall_level_snapshot": 18,
                "status": "active", "source_doc_id": "test-doc",
                "source_sheet_id": "test-sheet", "source_sheet_title": "test",
                "imported_at": pg_now.isoformat(), "updated_at": pg_now.isoformat(),
            }])
            farm_lists = farm_management_by_clan(connection, ["#PGCLAN"])["#PGCLAN"]
            assert farm_lists["fill_accounts"][0]["account_numbers"] == ["PG-FILL-1"]

            queue_database = CoreDatabase(engine=engine)
            queue_repository = SyncQueueRepository(
                connection,
                lambda **kwargs: queue_database.transaction(
                    connection=connection, **kwargs
                ),
            )
            queue_now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)
            planner = SyncPlanner(
                connection,
                lambda **kwargs: queue_database.transaction(
                    connection=connection, **kwargs
                ),
            )
            empty_plan = planner.run(now=queue_now)
            assert empty_plan["interests"]["active"] == 0
            assert empty_plan["tasks_planned"] == 0

            for plan_code, max_clans, sync_tier in (
                ("free", 3, "low"), ("premium", 10, "high"),
            ):
                connection.execute(text("""
                    INSERT INTO alliance_plans
                        (plan_code, display_name, max_clans, sync_tier,
                         entitlements_json, status, created_at, updated_at)
                    VALUES (:plan_code, :display_name, :max_clans, :sync_tier,
                            '{}', 'active', 'now', 'now')
                """), {
                    "plan_code": plan_code, "display_name": plan_code,
                    "max_clans": max_clans, "sync_tier": sync_tier,
                })
            alliance_id = connection.execute(text("""
                INSERT INTO alliances
                    (alliance_key, name, status, plan_code, created_at, updated_at)
                VALUES ('pg-expiry', 'PG expiry test', 'active', 'premium', 'now', 'now')
                RETURNING id
            """)).scalar_one()
            connection.execute(text("""
                INSERT INTO alliance_clans
                    (alliance_id, clan_tag, category, sort_order, status,
                     verification_status, source, created_at, updated_at)
                VALUES (:alliance_id, :clan_tag, 'combat', :sort_order, 'active',
                        'verified', 'manual', 'now', 'now')
            """), [
                {"alliance_id": alliance_id, "clan_tag": f"#PG{index:02d}", "sort_order": index}
                for index in range(4)
            ])
            connection.execute(text("""
                INSERT INTO alliance_plan_grants
                    (alliance_id, plan_code, status, starts_at, expires_at,
                     note, created_at, updated_at)
                VALUES (:alliance_id, 'premium', 'active', '2026-10-01',
                        '2026-11-20T00:00:00+00:00', 'test', 'now', 'now')
            """), {"alliance_id": alliance_id})
            expiry_result = reconcile_expired_plan_grants(
                connection,
                transaction=lambda **kwargs: queue_database.transaction(
                    connection=connection, **kwargs
                ),
                now=queue_now,
            )
            assert expiry_result == {"expired_grants": 1, "deactivated_clans": 1}
            assert connection.execute(text(
                "SELECT plan_code FROM alliances WHERE id = :id"
            ), {"id": alliance_id}).scalar_one() == "free"
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_clans "
                "WHERE alliance_id = :id AND status = 'active'"
            ), {"id": alliance_id}).scalar_one() == 3
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_audit_events "
                "WHERE alliance_id = :id AND action = 'alliance_plan_expired'"
            ), {"id": alliance_id}).scalar_one() == 1

            connection.execute(text("""
                INSERT INTO sync_targets
                    (resource_type, resource_key, priority, priority_rank,
                     desired_interval_seconds, interest_count, alliance_count,
                     status, planning_mode, metadata_json, next_due_at, created_at, updated_at)
                VALUES ('clan_profile', '#PGQUEUE', 'scheduled', 200, 300, 1, 0,
                        'active', 'live', '{}', NULL, 'now', 'now')
            """))
            planned_tasks = queue_repository.plan_due_tasks(
                mode="live", now=queue_now, resource_types=("clan_profile",)
            )
            assert len(planned_tasks) == 1
            locked_task_id = planned_tasks[0]["id"]

            # Hold the only pending task row on one connection. A second worker's
            # PostgreSQL claim must skip it instead of blocking or double-claiming.
            connection.commit()
            lock_transaction = connection.begin()
            connection.execute(
                text("SELECT id FROM sync_tasks WHERE id = :id FOR UPDATE"),
                {"id": locked_task_id},
            )
            claim_connection = engine.connect()
            claim_connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            claim_connection.commit()
            claim_database = CoreDatabase(engine=engine)
            claim_repository = SyncQueueRepository(
                claim_connection,
                lambda **kwargs: claim_database.transaction(
                    connection=claim_connection, **kwargs
                ),
            )
            try:
                skipped_claim = claim_repository.claim_tasks(
                    "pg-skip-worker", now=queue_now,
                    resource_types=("clan_profile",),
                )
                assert skipped_claim == []
            finally:
                lock_transaction.commit()
            claimed_tasks = claim_repository.claim_tasks(
                "pg-worker", now=queue_now, resource_types=("clan_profile",)
            )
            claim_connection.close()
            assert len(claimed_tasks) == 1
            assert claimed_tasks[0]["id"] == locked_task_id
            assert claimed_tasks[0]["lease_owner"] == "pg-worker"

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


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a local disposable PostgreSQL database",
)
def test_postgres_cli_database_and_roster_queries_use_core(monkeypatch, capsys):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("CLI PostgreSQL integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for CLI integration")

    from sqlalchemy import create_engine
    from types import SimpleNamespace

    from cli import cmd_accounts, make_db
    from modules.cwl_registration.roster import LeagueArranger
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService
    from tests.fakes import FakeExcelIO

    engine = create_engine(database_url)
    schema_name = f"cli_roster_core_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema_name}"'
    scoped_query = dict(parsed_url.query)
    search_path_option = f"-csearch_path={schema_name}"
    existing_options = scoped_query.get("options")
    scoped_query["options"] = (
        f"{existing_options} {search_path_option}"
        if existing_options
        else search_path_option
    )
    scoped_url = parsed_url.set(query=scoped_query)
    monkeypatch.setenv(
        "DATABASE_URL", scoped_url.render_as_string(hide_password=False),
    )
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql(f"CREATE SCHEMA {quoted_schema}")
            connection.commit()
            connection.exec_driver_sql(f"SET search_path TO {quoted_schema}")
            connection.commit()
            config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.commit()

        with make_db() as session:
            players = PlayerService(PlayerRepository(session.conn), session.transaction)
            players.update_from_coc({
                "player_tag": "#PGROSTER",
                "account_name": "PG 排名单元测试",
                "history_score": 88,
            })
            registrations = RegistrationRepository(session.conn)
            reg_id = registrations.add_registration({
                "account_name": "PG 排名单元测试",
                "player_name": "PG 主号",
                "period": "2026-07",
                "player_tag": "#PGROSTER",
                "account_type": "normal",
                "join_combat": True,
            })
            registrations.update_arrangement(reg_id, "combat", 1)
            session.conn.execute(text(
                """INSERT INTO league_teams
                   (period, team_index, team_alias, team_name, clan_tag, category,
                    member_count, leader, league_level, reserved_slots)
                   VALUES ('2026-07', 0, 'PG 战营', 'PG Clan', '#PGCLAN',
                           'combat', 1, 'PG Leader', 'Champion League I', 0)"""
            ))
            session.conn.execute(text(
                """INSERT INTO league_results
                   (period, team_index, team_alias, team_name, clan_tag, category,
                    player_tag, account_name, total_stars, attacks, appearances,
                    missed_attacks)
                   VALUES ('2026-07', 0, 'PG 战营', 'PG Clan', '#PGCLAN',
                           'combat', '#PGROSTER', 'PG 排名单元测试', 9, 3, 3, 0)"""
            ))
            arranger = LeagueArranger(players, registrations, FakeExcelIO())
            assert arranger._load_combat_star_data("2026-07") == {
                "PG 排名单元测试": 9,
            }
            assert arranger._load_prev_teams_config("2026-07")[0]["name"] == "PG 战营"
            previous = arranger._load_prev_combat_from_league_results("2026-07")
            assert previous[0]["rank_order"] == 1
            arranger._write_league_teams("2026-08", [{
                "name": "新战营", "clan_tag": "#PGCLAN", "category": "combat",
                "member_count": 1,
            }])

        cmd_accounts(SimpleNamespace(status=None))
        assert "共 1 个账号" in capsys.readouterr().out
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_postgres_alliance_cwl_config_repository_operations(monkeypatch):
    database_url = os.environ["TEST_POSTGRES_URL"]
    parsed_url = make_url(database_url)
    if not is_local_postgres_test_url(parsed_url):
        pytest.skip("schema migration integration test is restricted to local PostgreSQL")
    if not (parsed_url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for migration checks")

    from sqlalchemy import create_engine

    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr("modules.alliance.cwl_config.current_period", lambda: "2026-10")
    engine = create_engine(database_url)
    schema_name = f"cwl_config_probe_{uuid.uuid4().hex[:12]}"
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
            connection.commit()

            now = "2026-10-11T00:00:00+00:00"
            assert ensure_plan_catalog(connection, now=now) == {
                "inserted": 4, "updated": 0,
                "migrated_alliances": 0, "migrated_grants": 0,
            }
            connection.execute(text("""
                INSERT INTO alliance_plans
                    (plan_code, display_name, max_clans, sync_tier,
                     entitlements_json, status, created_at, updated_at)
                VALUES ('paid', '旧付费版', 10, 'high', '{}', 'active', :now, :now)
            """), {"now": now})
            legacy_alliance_id = connection.execute(text("""
                INSERT INTO alliances
                    (alliance_key, name, status, plan_code, created_at, updated_at)
                VALUES ('pg-cwl-legacy-plan', 'PG Legacy Plan', 'active', 'paid', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            connection.execute(text("""
                INSERT INTO alliance_plan_grants
                    (alliance_id, plan_code, status, starts_at, created_at, updated_at)
                VALUES (:alliance_id, 'paid', 'active', :now, :now, :now)
            """), {"alliance_id": legacy_alliance_id, "now": now})
            assert ensure_plan_catalog(connection, now=now) == {
                "inserted": 0, "updated": 0,
                "migrated_alliances": 1, "migrated_grants": 1,
            }
            assert connection.execute(text(
                "SELECT plan_code FROM alliances WHERE id = :id"
            ), {"id": legacy_alliance_id}).scalar_one() == "premium"
            assert connection.execute(text(
                "SELECT plan_code FROM alliance_plan_grants WHERE alliance_id = :id"
            ), {"id": legacy_alliance_id}).scalar_one() == "premium"
            assert connection.execute(text(
                "SELECT status FROM alliance_plans WHERE plan_code = 'paid'"
            )).scalar_one() == "inactive"
            alliance_id = connection.execute(text("""
                INSERT INTO alliances
                    (alliance_key, name, status, plan_code, created_at, updated_at)
                VALUES ('pg-cwl-config', 'PG CWL Config', 'active', 'premium', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            context = AllianceContext(
                user_id=None, openid="pg-cwl-config-test", alliance_id=alliance_id,
                alliance_key="pg-cwl-config", alliance_name="PG CWL Config",
                role="admin", plan_code="premium", plan_name="Premium", sync_tier="high",
                max_clans=10, entitlements={"max_cwl_teams": 10},
                entitlement_status="active", entitlement_expires_at=None, clans=(),
            )
            public_context = resolve_alliance_public_context(connection, alliance_id)
            assert public_context is not None
            assert public_context.entitlement_status == "legacy"
            assert public_context.sync_tier == "high"

            assert create_season(connection, context, "2026-10")["status"] == "draft"
            first = add_team(
                connection, context, "2026-10", clan_tag="#PGCWL1", clan_name="一队",
                team_alias="一队", category="combat", manager_names="管理甲",
            )
            second = add_team(
                connection, context, "2026-10", clan_tag="#PGCWL2", clan_name="二队",
                team_alias="二队", category="shell",
            )
            updated = update_team(
                connection, context, "2026-10", second["id"],
                clan_tag="#PGCWL2", clan_name="二队更新", team_alias="二队更新",
                category="shell", sort_order=3, manager_names="管理乙",
            )
            assert updated["manager_names"] == "管理乙"
            with pytest.raises(CwlConfigError, match="冲突"):
                update_team(
                    connection, context, "2026-10", second["id"],
                    clan_tag="#PGCWL1", clan_name="重复", team_alias="重复",
                    category="shell", sort_order=3,
                )
            delete_team(connection, context, "2026-10", second["id"])

            assert create_season(connection, context, "2026-11")["status"] == "draft"
            copied = copy_previous(connection, context, "2026-11")
            assert copied["team_count"] == 1
            assert copied["teams"][0]["source"] == "copied"
            assert confirm_season(connection, context, "2026-11")["status"] == "active"
            assert [item["period"] for item in list_seasons(connection, context)] == [
                "2026-11", "2026-10",
            ]

            connection.execute(text("""
                INSERT INTO cwl_live_group_cache
                    (period, clan_tag, team_index, team_alias, team_name, category,
                     status, attempted_at, raw_status)
                VALUES ('2026-11', '#PGCWL1', 0, '一队', '一队', 'combat',
                        'in_progress', :now, 'collecting')
            """), {"now": now})
            assert season_payload(connection, context, "2026-11")["status"] == "frozen"
            amended = amend_frozen_team(
                connection, context, "2026-11", copied["teams"][0]["id"],
                clan_tag="#PGCWL3", reason="PostgreSQL frozen edit",
            )
            assert amended["clan_tag"] == "#PGCWL3"
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_audit_events "
                "WHERE action = 'amend_frozen_cwl_team'"
            )).scalar_one() == 1

            sky_alliance_id = connection.execute(text("""
                INSERT INTO alliances
                    (alliance_key, name, status, plan_code, creation_source, created_at, updated_at)
                VALUES (:alliance_key, '苍穹联盟', 'active', 'premium', 'migration', :now, :now)
                RETURNING id
            """), {"alliance_key": SKY_ALLIANCE_KEY, "now": now}).scalar_one()
            connection.execute(text("""
                INSERT INTO league_teams
                    (period, team_index, team_alias, team_name, clan_tag, category, member_count)
                VALUES ('2026-10', 0, '苍穹一队', '苍穹一队', '#SKYCWL1', 'combat', 15)
            """))
            assert sync_sky_league_teams(connection, "2026-10") == {
                "periods": 1, "teams": 1, "skipped_frozen": 0,
            }
            connection.execute(text("""
                INSERT INTO cwl_live_group_cache
                    (period, clan_tag, team_index, team_alias, team_name, category,
                     status, attempted_at, raw_status)
                VALUES ('2026-10', '#SKYCWL1', 0, '苍穹一队', '苍穹一队', 'combat',
                        'in_progress', :now, 'collecting')
            """), {"now": now})
            assert sync_sky_league_teams(connection, "2026-10") == {
                "periods": 0, "teams": 0, "skipped_frozen": 1,
            }
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_cwl_teams teams "
                "JOIN alliance_cwl_seasons seasons ON seasons.id = teams.season_id "
                "WHERE seasons.alliance_id = :alliance_id AND teams.clan_tag = '#SKYCWL1'"
            ), {"alliance_id": sky_alliance_id}).scalar_one() == 1

            sky_user_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-cwl-sky-admin', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            assert ensure_sky_admin_membership(
                connection, "pg-cwl-sky-admin", now=now,
            ) is True
            assert ensure_sky_admin_membership(
                connection, "pg-cwl-sky-admin", now=now,
            ) is False
            sky_context = resolve_alliance_context(
                connection, "pg-cwl-sky-admin", sky_alliance_id,
            )
            assert sky_context is not None
            assert sky_context.user_id == sky_user_id
            assert sky_context.role == "admin"

            migration_user_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-cwl-migration-user', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            migration_clans = [
                {"tag": "#PGMIG1", "name": "迁移一营", "category": "combat"},
                {"tag": "#PGMIG2", "name": "迁移二营", "category": "farm"},
            ]
            migration_assignments = [{"user_id": migration_user_id, "role": "member"}]
            migration_preview = preview_sky_migration(
                connection, migration_clans, migration_assignments,
            )
            assert migration_preview["alliance"]["exists"] is True
            assert migration_preview["changes"]["clans_to_insert_or_update"] == [
                "#PGMIG1", "#PGMIG2",
            ]
            migration_result = apply_sky_migration(
                connection, migration_clans, migration_assignments, now=now,
            )
            assert migration_result["alliance"]["id"] == sky_alliance_id
            assert migration_result["changes"]["member_assignments_to_apply"] == 0
            audit_count = connection.execute(text(
                "SELECT count(*) FROM alliance_audit_events "
                "WHERE action = 'm1_sky_migration'"
            )).scalar_one()
            apply_sky_migration(
                connection, migration_clans, migration_assignments, now=now,
            )
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_audit_events "
                "WHERE action = 'm1_sky_migration'"
            )).scalar_one() == audit_count
            apply_sky_migration(connection, migration_clans[:1], now=now)
            assert connection.execute(text("""
                SELECT status FROM alliance_clans
                WHERE alliance_id = :alliance_id AND clan_tag = '#PGMIG2'
            """), {"alliance_id": sky_alliance_id}).scalar_one() == "inactive"
            assert connection.execute(text("""
                SELECT role, status FROM alliance_members
                WHERE alliance_id = :alliance_id AND user_id = :user_id
            """), {
                "alliance_id": sky_alliance_id, "user_id": migration_user_id,
            }).one() == ("member", "active")

            monkeypatch.setenv("ALLIANCE_FREE_ENABLED", "true")
            monkeypatch.setenv("M5_FREE_ALLIANCE_OPENIDS", "")
            free_owner_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-free-alliance-owner', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            connection.execute(text("""
                INSERT INTO platform_settings (setting_key, value_json, updated_at)
                VALUES ('free_registration_enabled', 'true', :now),
                       ('free_registration_limit', '20', :now)
            """), {"now": now})
            free_alliance_id = create_free_alliance(
                connection, "pg-free-alliance-owner", name="PostgreSQL Free", now=datetime.now(timezone.utc),
            )
            assert connection.execute(text(
                "SELECT created_by_user_id FROM alliances WHERE id = :id"
            ), {"id": free_alliance_id}).scalar_one() == free_owner_id
            subscribe_free_clan(
                connection, "pg-free-alliance-owner", free_alliance_id,
                clan_tag="#2QQ", category="farm", now=datetime.now(timezone.utc),
            )
            rename_free_alliance(
                connection, "pg-free-alliance-owner", free_alliance_id,
                "PostgreSQL Free Renamed", now=datetime.now(timezone.utc),
            )
            archive_free_alliance(
                connection, "pg-free-alliance-owner", free_alliance_id,
                now=datetime.now(timezone.utc),
            )
            assert connection.execute(text(
                "SELECT status FROM alliances WHERE id = :id"
            ), {"id": free_alliance_id}).scalar_one() == "archived"
            assert connection.execute(text("""
                SELECT status FROM alliance_clans
                WHERE alliance_id = :alliance_id AND clan_tag = '#2QQ'
            """), {"alliance_id": free_alliance_id}).scalar_one() == "inactive"
            assert connection.execute(text(
                "SELECT count(*) FROM alliance_audit_events WHERE alliance_id = :id"
            ), {"id": free_alliance_id}).scalar_one() == 4

            operator_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-platform-operator', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            connection.execute(text("""
                INSERT INTO platform_admins (user_id, status, note, created_at, updated_at)
                VALUES (:user_id, 'active', 'PG migration test', :now, :now)
            """), {"user_id": operator_id, "now": now})
            platform_alliance = create_platform_alliance(
                connection, "pg-platform-operator", "PG Platform Alliance",
                now=datetime.now(timezone.utc),
            )
            assert platform_alliance["alliance_id"] > 0
            managed = list_managed_clans(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                platform=True,
            )
            assert managed["actor_role"] == "platform_admin"
            assert managed["clans"] == []
            add_managed_clan(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                clan_tag="#2QQ", category="combat", platform=True,
                now=datetime.now(timezone.utc),
            )
            add_managed_clan(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                clan_tag="#9PY", category="farm", platform=True,
                now=datetime.now(timezone.utc),
            )
            updated_clan = update_managed_clan(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "#2QQ", category="normal", clan_name="改名部落", platform=True,
                now=datetime.now(timezone.utc),
            )
            assert updated_clan["clan_name"] == "改名部落"
            assert reorder_managed_clans(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                ["#9PY", "#2QQ"], platform=True, now=datetime.now(timezone.utc),
            )["clan_tags"] == ["#9PY", "#2QQ"]
            assert manual_set_clan_verification(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "#2QQ", "verified", now=datetime.now(timezone.utc),
            )["verification_status"] == "verified"
            assert remove_managed_clan(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "#9PY", platform=True, now=datetime.now(timezone.utc),
            )["status"] == "removed"
            assert update_platform_settings(
                connection, "pg-platform-operator", free_registration_enabled=True,
                free_registration_limit=7, now=datetime.now(timezone.utc),
            )["limit"] == 7
            assert free_registration_policy(connection)["public_open"] is True

            invite_link = create_share_link(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                share_type="invite", now=datetime.now(timezone.utc),
            )
            assert share_preview(connection, invite_link["token"])["can_join"] is True
            invitee_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-invitee', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            assert join_from_share(
                connection, "pg-invitee", invite_link["token"],
                now=datetime.now(timezone.utc),
            )["joined"] is True
            browse_link = create_share_link(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                share_type="browse", now=datetime.now(timezone.utc),
            )
            applicant_id = connection.execute(text("""
                INSERT INTO wechat_users (openid, role, created_at, updated_at)
                VALUES ('pg-applicant', 'member', :now, :now)
                RETURNING id
            """), {"now": now}).scalar_one()
            record_share_visit(
                connection, "pg-applicant", browse_link["token"],
                now=datetime.now(timezone.utc),
            )
            join_request = request_alliance_join(
                connection, "pg-applicant", platform_alliance["alliance_id"],
                now=datetime.now(timezone.utc),
            )
            assert list_join_requests(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
            )["requests"][0]["id"] == join_request["id"]
            assert review_join_request(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                join_request["id"], "approve", now=datetime.now(timezone.utc),
            )["status"] == "approved"
            assert connection.execute(text("""
                SELECT status FROM alliance_members
                WHERE alliance_id=:alliance_id AND user_id=:user_id
            """), {
                "alliance_id": platform_alliance["alliance_id"],
                "user_id": applicant_id,
            }).scalar_one() == "active"

            platform_now = datetime.now(timezone.utc)
            grant_alliance_plan(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                plan_code="premium",
                expires_at=(platform_now + timedelta(days=30)).isoformat(),
                now=platform_now,
            )
            dashboard = platform_dashboard(
                connection, "pg-platform-operator", search="PG Platform Alliance",
            )
            platform_row = next(
                row for row in dashboard["alliances"]
                if row["id"] == platform_alliance["alliance_id"]
            )
            assert platform_row["grant_status"] == "active"
            detail = platform_alliance_detail(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
            )
            assert detail["alliance"]["grant_status"] == "active"
            assert len(detail["clans"]) == 2
            assert platform_rename_alliance(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "PG Platform Alliance Renamed", now=platform_now,
            )["name"] == "PG Platform Alliance Renamed"
            connection.execute(text("""
                UPDATE alliance_plan_grants SET expires_at=:expires_at
                WHERE alliance_id=:alliance_id AND status='active'
            """), {
                "expires_at": (platform_now - timedelta(days=3)).isoformat(),
                "alliance_id": platform_alliance["alliance_id"],
            })
            dashboard = platform_dashboard(
                connection, "pg-platform-operator", search="renamed",
            )
            assert dashboard["alliances"][0]["grant_status"] == "grace"
            detail = platform_alliance_detail(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
            )
            assert detail["alliance"]["grant_status"] == "grace"
            assert set_alliance_status(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "suspended", now=platform_now,
            )["status"] == "suspended"
            assert archive_suspended_alliance(
                connection, "pg-platform-operator", platform_alliance["alliance_id"],
                "PG Platform Alliance Renamed", now=platform_now,
            )["status"] == "archived"
            assert connection.execute(text(
                "SELECT status FROM alliances WHERE id=:id"
            ), {"id": platform_alliance["alliance_id"]}).scalar_one() == "archived"

            grace_expiry = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
            grant_id = connection.execute(text("""
                INSERT INTO alliance_plan_grants
                    (alliance_id, plan_code, status, starts_at, expires_at,
                     created_at, updated_at)
                VALUES (:alliance_id, 'premium', 'active', :now, :expires_at, :now, :now)
                RETURNING id
            """), {"alliance_id": alliance_id, "now": now,
                    "expires_at": grace_expiry}).scalar_one()
            grace_context = resolve_alliance_public_context(connection, alliance_id)
            assert grace_context.entitlement_status == "grace"
            assert grace_context.sync_tier == "high"
            connection.execute(text(
                "UPDATE alliance_plan_grants SET expires_at = :expires_at WHERE id = :id"
            ), {
                "expires_at": (datetime.now(timezone.utc) - timedelta(days=8)).isoformat(),
                "id": grant_id,
            })
            expired_context = resolve_alliance_public_context(connection, alliance_id)
            assert expired_context.entitlement_status == "expired"
            assert expired_context.sync_tier == "low"
            assert reconcile_expired_plan_grants(
                connection,
                transaction=lambda **kwargs: transaction_scope(connection, **kwargs),
                now=datetime.now(timezone.utc),
            ) == {"expired_grants": 1, "deactivated_clans": 0}
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()
