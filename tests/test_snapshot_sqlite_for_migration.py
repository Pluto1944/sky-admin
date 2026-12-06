from __future__ import annotations

import stat

import pytest

from modules.player.repository import PlayerRepository
from shared.db.connection import Database
from scripts.snapshot_sqlite_for_migration import create_migration_snapshot


def test_snapshot_is_private_and_validates_source(tmp_path):
    source_path = tmp_path / "source.sqlite"
    target_path = tmp_path / "migration-source.sqlite"
    database = Database(str(source_path))
    database.init_schema()
    PlayerRepository(database.conn).upsert(
        {"account_name": "快照测试玩家", "player_tag": "#SNAPSHOT1"}
    )
    database.close()

    result = create_migration_snapshot(source_path, target_path)

    assert result["path"] == target_path.resolve()
    assert result["tables"] == 50
    assert result["rows"] >= 1
    assert stat.S_IMODE(target_path.stat().st_mode) == 0o600


def test_snapshot_refuses_existing_destination_without_modifying_it(tmp_path):
    source_path = tmp_path / "source.sqlite"
    target_path = tmp_path / "existing.sqlite"
    database = Database(str(source_path))
    database.init_schema()
    database.close()
    target_path.write_bytes(b"keep")

    with pytest.raises(FileExistsError):
        create_migration_snapshot(source_path, target_path)

    assert target_path.read_bytes() == b"keep"


def test_snapshot_refuses_source_as_destination(tmp_path):
    source_path = tmp_path / "source.sqlite"
    database = Database(str(source_path))
    database.init_schema()
    database.close()

    with pytest.raises(ValueError, match="不能与 SQLite 源库相同"):
        create_migration_snapshot(source_path, source_path)
