from __future__ import annotations

import os
import sqlite3
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from scripts.migrate_sqlite_to_postgres import (
    MigrationSafetyError,
    copy_sqlite_to_postgres,
    inspect_migration_source,
)
from shared.db.connection import Database
from tests.postgres_test_utils import is_local_postgres_test_url


def _sqlite_backup(path: Path) -> Database:
    database = Database(":memory:")
    database.init_schema()
    database.conn.execute(
        """INSERT INTO accounts (player_tag, account_name, membership_status)
           VALUES ('#MIGRATE1', '迁移样本', 'member')"""
    )
    database.conn.execute(
        """INSERT INTO farm_auth_accounts
           (id, username, display_name, password_hash, role, status,
            token_version, created_at, updated_at)
           VALUES (7, 'migration@example.com', '导入账号', 'hash', 'admin',
                   'active', 1, '2026-01-01', '2026-01-01')"""
    )
    database.conn.execute("ALTER TABLE registrations ADD COLUMN prev_rank INTEGER")
    database.conn.execute("ALTER TABLE registrations ADD COLUMN team_name TEXT")
    database.conn.execute(
        """INSERT INTO registrations
           (account_name, player_name, period, prev_rank, team_name)
           VALUES ('迁移样本', '样本归属', '2026-12', 3, '旧队伍字段')"""
    )
    database.conn.commit()
    with sqlite3.connect(path) as destination:
        database.conn.backup(destination)
    return database


def test_source_inspection_rejects_active_database(tmp_path):
    from config import DB_PATH

    database_path = Path(DB_PATH)
    if not database_path.is_absolute():
        database_path = Path(__file__).resolve().parents[2] / database_path
    if not database_path.exists():
        pytest.skip("configured SQLite main database is not present")
    with pytest.raises(MigrationSafetyError, match="活动主库"):
        inspect_migration_source(database_path)


def test_source_inspection_checks_integrity_and_counts(tmp_path):
    source_path = tmp_path / "source-backup.sqlite"
    database = _sqlite_backup(source_path)
    database.close()

    source, tables, counts = inspect_migration_source(source_path)
    try:
        assert len(tables) == 50
        assert counts["accounts"] == 1
        assert counts["farm_auth_accounts"] == 1
    finally:
        source.close()


def test_farm_account_maintenance_database_supports_core_sqlite(tmp_path, monkeypatch):
    from modules.farm_system.repository import FarmAccountRepository
    from scripts.farm_db import opened_farm_database
    from shared.db.core import CoreDatabaseSession

    path = tmp_path / "farm-core.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+pysqlite:///{path}")
    with opened_farm_database() as database:
        assert isinstance(database, CoreDatabaseSession)
        account = FarmAccountRepository(database).create_account(
            username="core@example.com",
            display_name="Core 互刷账号",
            password_hash="test-hash",
        )
        assert account["username"] == "core@example.com"


def test_farm_account_maintenance_rejects_ambiguous_sqlite_path(tmp_path, monkeypatch):
    from scripts.farm_db import opened_farm_database

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:pass@localhost/test_db")
    with pytest.raises(ValueError, match="不能同时使用 --db-path"):
        with opened_farm_database(tmp_path / "other.sqlite"):
            pytest.fail("ambiguous database target must be rejected before connecting")


def test_source_inspection_rejects_invalid_sqlite_file(tmp_path):
    source_path = tmp_path / "invalid.sqlite"
    source_path.write_bytes(b"not a sqlite database")
    with pytest.raises(sqlite3.DatabaseError):
        inspect_migration_source(source_path)


@pytest.mark.skipif(
    not os.environ.get("TEST_POSTGRES_URL"),
    reason="set TEST_POSTGRES_URL to a disposable local PostgreSQL database",
)
def test_sqlite_to_postgres_copy_preserves_rows_and_sequences(tmp_path, monkeypatch):
    url = make_url(os.environ["TEST_POSTGRES_URL"])
    if not is_local_postgres_test_url(url):
        pytest.skip("migration integration test is restricted to local PostgreSQL")
    if not (url.database or "").startswith(("test", "skytest")):
        pytest.skip("use a disposable test_*/skytest database for migration checks")

    schema = f"migration_{uuid.uuid4().hex[:12]}"
    quoted_schema = f'"{schema}"'
    engine = create_engine(
        url,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_POSTGRES_URL"])
    source_path = tmp_path / "source-backup.sqlite"
    source_database = _sqlite_backup(source_path)
    source_database.close()
    source, source_tables, source_counts = inspect_migration_source(source_path)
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

            with connection.begin():
                result = copy_sqlite_to_postgres(source, connection, batch_size=1)
            assert result["tables"] == 50
            assert result["rows"] == sum(source_counts.values())
            assert result["table_counts"]["accounts"] == 1
            assert result["table_counts"]["registrations"] == 1
            assert result["table_counts"]["farm_auth_accounts"] == 1
            assert len(result["table_sha256"]) == 50
            assert len(result["table_sha256"]["accounts"]) == 64
            assert len(result["table_sha256"]["farm_auth_accounts"]) == 64
            with connection.begin():
                assert connection.execute(
                    text("SELECT account_name FROM accounts WHERE player_tag = '#MIGRATE1'")
                ).scalar_one() == "迁移样本"
                assert connection.execute(
                    text(
                        "SELECT prev_rank, team_name FROM registrations "
                        "WHERE account_name = '迁移样本'"
                    )
                ).one() == (3, "旧队伍字段")
                assert connection.execute(
                    text("SELECT id FROM farm_auth_accounts WHERE username = 'migration@example.com'")
                ).scalar_one() == 7
            with connection.begin():
                inserted_id = connection.execute(
                    text(
                        """INSERT INTO farm_auth_accounts
                           (username, display_name, password_hash, role, status,
                            token_version, created_at, updated_at)
                           VALUES ('next@example.com', '后续账号', 'hash', 'member',
                                   'active', 1, '2026-01-02', '2026-01-02')
                           RETURNING id"""
                    )
                ).scalar_one()
            assert inserted_id == 8
    finally:
        source.close()
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA IF EXISTS {quoted_schema} CASCADE")
        engine.dispose()
