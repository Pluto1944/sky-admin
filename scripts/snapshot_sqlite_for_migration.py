#!/usr/bin/env python3
"""Create and validate a private, consistent SQLite source snapshot for migration."""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.backup_to_cos import snapshot_sqlite  # noqa: E402
from scripts.migrate_sqlite_to_postgres import (  # noqa: E402
    inspect_migration_source,
)


def create_migration_snapshot(
    source_path: str | Path,
    target_path: str | Path,
) -> dict[str, Any]:
    """Use SQLite Online Backup, then require integrity and FK checks to pass.

    The source is opened read-only by ``snapshot_sqlite``. The destination must not
    already exist; it is created with mode 0600 so the snapshot is not world-readable.
    A failed or invalid snapshot is removed only if this invocation created it.
    """
    source = Path(source_path).expanduser().resolve()
    target = Path(target_path).expanduser().resolve()
    if source == target:
        raise ValueError("迁移快照目标不能与 SQLite 源库相同。")
    if not source.is_file():
        raise FileNotFoundError(f"SQLite 源库不存在：{source}")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"快照目标目录不存在：{target.parent}")

    descriptor = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    try:
        snapshot_sqlite(source, target)
        connection, tables, counts = inspect_migration_source(target)
        connection.close()
        return {"path": target, "tables": len(tables), "rows": sum(counts.values())}
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def parse_args() -> argparse.Namespace:
    from config import DB_PATH

    default_source = Path(DB_PATH)
    if not default_source.is_absolute():
        default_source = ROOT / default_source

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-db-path",
        type=Path,
        default=default_source,
        help="SQLite 主库路径；默认使用 config/settings.yaml 中的 DB_PATH",
    )
    parser.add_argument(
        "--output",
        required=True,
        type=Path,
        help="新快照的完整文件路径；目标不得已存在，文件权限为 0600",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        result = create_migration_snapshot(args.source_db_path, args.output)
    except (OSError, sqlite3.DatabaseError, ValueError, RuntimeError) as exc:
        print(f"迁移快照未创建：{exc}", file=sys.stderr)
        return 2

    print(
        f"SQLite 迁移快照校验通过：{result['tables']} 张表，{result['rows']} 行；"
        f"文件={result['path']}（权限 0600）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
