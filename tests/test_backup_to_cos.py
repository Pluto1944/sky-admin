from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote

import pytest

from scripts.backup_to_cos import (
    create_postgres_dump,
    safe_prefix,
    sha256_file,
    snapshot_sqlite,
    verify_sqlite,
)


def test_snapshot_sqlite_makes_a_consistent_copy(tmp_path: Path) -> None:
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    connection = sqlite3.connect(source)
    connection.execute("CREATE TABLE records (value TEXT)")
    connection.execute("INSERT INTO records VALUES ('saved')")
    connection.commit()
    connection.close()

    snapshot_sqlite(source, target)

    verify_sqlite(target)
    copied = sqlite3.connect(target)
    assert copied.execute("SELECT value FROM records").fetchone() == ("saved",)
    copied.close()
    assert sha256_file(target)


def test_safe_prefix_rejects_traversal() -> None:
    assert str(safe_prefix("rebuild/sky-admin")) == "rebuild/sky-admin"
    for value in ("", "/absolute", "../escape", "rebuild/../escape"):
        try:
            safe_prefix(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected {value!r} to be rejected")


def test_postgres_dump_uses_libpq_environment_and_verifies_archive(monkeypatch, tmp_path):
    from scripts import backup_to_cos

    monkeypatch.setenv("PG_DUMP_BIN", "pg_dump-test")
    monkeypatch.setenv("PG_RESTORE_BIN", "pg_restore-test")
    monkeypatch.setenv("PGPASSWORD", "ambient-password")
    monkeypatch.setattr(
        backup_to_cos.shutil,
        "which",
        lambda value: f"/fake/{value}",
    )
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        if command[0] == "/fake/pg_dump-test" and command[1:] == ["--version"]:
            return subprocess.CompletedProcess(command, 0, stdout="pg_dump (PostgreSQL) 16.4\n", stderr="")
        if command[0] == "/fake/pg_dump-test":
            Path(command[command.index("--file") + 1]).write_bytes(b"custom-archive")
        return subprocess.CompletedProcess(command, 0, stdout="archive listing", stderr="")

    monkeypatch.setattr(backup_to_cos.subprocess, "run", fake_run)
    password = "secret/with?reserved"
    database_url = (
        "postgresql+psycopg://backup_user:"
        f"{quote(password, safe='')}@db.example.test:5432/sky_admin"
        "?sslmode=verify-full&sslrootcert=%2Fetc%2Fssl%2Fprovider-ca.pem"
    )
    target_path = tmp_path / "league.pgdump"

    version = create_postgres_dump(database_url, target_path)

    assert version == "pg_dump (PostgreSQL) 16.4"
    assert target_path.read_bytes() == b"custom-archive"
    dump_call = next(call for call in calls if call[0][0] == "/fake/pg_dump-test" and "--file" in call[0])
    assert password not in " ".join(dump_call[0])
    assert dump_call[1]["env"]["PGPASSWORD"] == password
    assert dump_call[1]["env"]["PGSSLMODE"] == "verify-full"
    assert dump_call[1]["env"]["PGSSLROOTCERT"] == "/etc/ssl/provider-ca.pem"
    assert dump_call[1]["env"]["PGCONNECT_TIMEOUT"] == "10"
    assert any(call[0][0] == "/fake/pg_restore-test" and "--list" in call[0] for call in calls)


def test_postgres_environment_supports_passwordless_unix_socket(monkeypatch):
    from sqlalchemy.engine import make_url

    from scripts.backup_to_cos import _postgres_environment

    monkeypatch.setenv("PGHOST", "ambient-host")
    monkeypatch.setenv("PGPASSWORD", "ambient-password")
    url = make_url(
        "postgresql+psycopg://ubuntu@/sky_admin?host=%2Fvar%2Frun%2Fpostgresql"
    )

    environment = _postgres_environment(url)

    assert environment["PGHOST"] == "/var/run/postgresql"
    assert "PGPASSWORD" not in environment


def test_daily_backup_uses_postgres_archive_without_snapshotting_sqlite(
    monkeypatch, tmp_path, capsys
):
    from scripts import backup_to_cos
    from modules.war_layout.settings import WarLayoutSettings

    manifest_values = []
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql+psycopg://backup_user:very-secret@db.example.test/sky_admin?sslmode=require",
    )
    monkeypatch.setenv("WAR_LAYOUT_DB_PATH", str(tmp_path / "war-layout.sqlite"))
    monkeypatch.setattr(
        WarLayoutSettings,
        "from_env",
        classmethod(
            lambda cls: cls(
                authors=(),
                x_bearer_token="",
                db_path=tmp_path / "war-layout.sqlite",
            )
        ),
    )
    monkeypatch.setattr(backup_to_cos, "create_git_bundle", lambda path: path.write_bytes(b"bundle"))
    monkeypatch.setattr(backup_to_cos, "git_revision", lambda: "test-revision")
    monkeypatch.setattr(backup_to_cos, "create_context_archive", lambda path: path.write_bytes(b"context"))
    monkeypatch.setattr(
        backup_to_cos,
        "create_postgres_dump",
        lambda _url, path: (path.write_bytes(b"pgdump") and "pg_dump (PostgreSQL) 16.4"),
    )
    original_write_json = backup_to_cos.write_json

    def capture_manifest(path, value):
        manifest_values.append(value)
        original_write_json(path, value)

    monkeypatch.setattr(backup_to_cos, "write_json", capture_manifest)

    result = backup_to_cos.backup(
        mount=tmp_path,
        prefix=safe_prefix("rebuild/sky-admin"),
        dry_run=True,
    )

    assert result is None
    assert manifest_values[0]["schema_version"] == 2
    assert manifest_values[0]["database"] == {
        "engine": "postgresql",
        "dump_tool": "pg_dump (PostgreSQL) 16.4",
    }
    assert {item["name"] for item in manifest_values[0]["payloads"]} == {
        "league.pgdump",
        "sky-admin.bundle",
        "recovery-context.tar.gz",
    }
    assert "very-secret" not in capsys.readouterr().out


def test_daily_backup_rejects_mismatched_sqlite_database_url(monkeypatch, tmp_path):
    from scripts.backup_to_cos import backup

    monkeypatch.setenv("DATABASE_URL", f"sqlite+pysqlite:///{tmp_path / 'other.sqlite'}")
    with pytest.raises(RuntimeError, match="different SQLite file"):
        backup(mount=tmp_path, prefix=safe_prefix("rebuild/sky-admin"), dry_run=True)
