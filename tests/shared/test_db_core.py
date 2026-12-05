import importlib
import json
import os
import uuid
from datetime import datetime, timezone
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
from modules.cwl_registration.repository import RegistrationRepository
from modules.player.farm_management import farm_management_by_clan, upsert_fill_accounts
from modules.player.member_stats import materialize_war_member_facts, member_summary_map
from modules.coc_sync.cwl_projection import rebuild_league_results
from scripts.fetch_cwl_data import rebuild_period_from_connection, rebuild_period_from_raw
from modules.alliance.operations import reconcile_expired_plan_grants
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
            pg_url = make_url(database_url).set(
                query={"options": f"-csearch_path={schema_name}"}
            )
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
