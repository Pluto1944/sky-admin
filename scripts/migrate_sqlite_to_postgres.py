#!/usr/bin/env python3
"""将一致性 SQLite 备份导入已迁移且为空的 PostgreSQL 主库。

默认只做预检。只有目标 schema 已处于当前 Alembic head、业务表为空、源库表结构
与目标完全匹配时才允许使用 ``--apply``；整个导入在单个 PostgreSQL 事务中完成。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import MetaData, String, func, inspect, select, text
from sqlalchemy.engine import Connection

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config.env_loader import load_env  # noqa: E402
from shared.db.core import CoreDatabase, resolve_database_url  # noqa: E402


class MigrationSafetyError(RuntimeError):
    """迁移前置条件不满足或校验失败。"""


def _quote_sqlite_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _source_tables(connection: sqlite3.Connection) -> list[str]:
    return [
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]


def _source_columns(connection: sqlite3.Connection, table_name: str) -> list[str]:
    return [
        row[1]
        for row in connection.execute(
            f"PRAGMA table_info({_quote_sqlite_identifier(table_name)})"
        )
    ]


def _alembic_heads(connection: Connection) -> tuple[set[str], set[str]]:
    alembic_config = Config(str(ROOT / "alembic.ini"))
    expected = set(ScriptDirectory.from_config(alembic_config).get_heads())
    current = set(MigrationContext.configure(connection).get_current_heads())
    return expected, current


def _ordered_tables(metadata: MetaData) -> list[str]:
    try:
        return [table.name for table in metadata.sorted_tables]
    except Exception as exc:  # pragma: no cover - SQLAlchemy reports FK graph failures
        raise MigrationSafetyError(f"无法建立外键安全的导入顺序：{exc}") from exc


def _primary_key_columns(table) -> list:
    columns = list(table.primary_key.columns)
    if not columns:
        raise MigrationSafetyError(f"表 {table.name} 没有主键，不能稳定核对导入内容。")
    return columns


def _sqlite_ordered_select(table) -> str:
    columns = list(table.columns)
    selected = ", ".join(_quote_sqlite_identifier(column.name) for column in columns)
    order = []
    for column in _primary_key_columns(table):
        expression = _quote_sqlite_identifier(column.name)
        if isinstance(column.type, String):
            expression += " COLLATE BINARY"
        order.append(expression)
    return (
        f"SELECT {selected} FROM {_quote_sqlite_identifier(table.name)} "
        f"ORDER BY {', '.join(order)}"
    )


def _postgres_ordered_select(table):
    order = []
    for column in _primary_key_columns(table):
        expression = column.collate("C") if isinstance(column.type, String) else column
        order.append(expression.asc().nulls_first())
    return select(*table.columns).order_by(*order)


def _canonical_cell(value: Any, column) -> Any:
    """Normalize only transport-level SQLite/PostgreSQL representations."""
    if value is None:
        return None
    try:
        python_type = column.type.python_type
    except (NotImplementedError, TypeError):
        python_type = None
    if python_type is float and isinstance(value, (int, float)):
        return float(value)
    if python_type is int and isinstance(value, int) and not isinstance(value, bool):
        return value
    if python_type is str and isinstance(value, str):
        return value
    # Preserve unexpected source types in the fingerprint. This makes SQLite's
    # flexible typing visible instead of silently coercing possible data loss.
    if isinstance(value, bytes):
        return {"unexpected_type": "bytes", "hex": value.hex()}
    return {"unexpected_type": type(value).__name__, "value": repr(value)}


def _update_row_digest(digest, row, columns) -> None:
    payload = [
        _canonical_cell(row[column.name], column)
        for column in columns
    ]
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)


def inspect_migration_source(source_path: str | Path) -> tuple[sqlite3.Connection, list[str], dict[str, int]]:
    """打开只读源文件，并验证 integrity/FK 与主库目标文件隔离。"""
    path = Path(source_path).expanduser().resolve()
    if not path.is_file():
        raise MigrationSafetyError(f"SQLite 源备份不存在：{path}")

    from config import DB_PATH

    configured_db = Path(DB_PATH)
    live_path = (configured_db if configured_db.is_absolute() else ROOT / configured_db).resolve()
    if path == live_path:
        raise MigrationSafetyError(
            "源文件不能是活动主库；请先用 SQLite Online Backup 创建独立、一致的备份文件。"
        )

    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if integrity != "ok":
            raise MigrationSafetyError(f"SQLite integrity_check 未通过：{integrity}")
        violations = connection.execute("PRAGMA foreign_key_check").fetchmany(10)
        if violations:
            sample = ", ".join(str(tuple(row)) for row in violations[:3])
            raise MigrationSafetyError(f"SQLite 外键校验未通过（最多展示 3 条）：{sample}")

        tables = _source_tables(connection)
        counts = {
            table_name: int(connection.execute(
                f"SELECT COUNT(*) FROM {_quote_sqlite_identifier(table_name)}"
            ).fetchone()[0])
            for table_name in tables
        }
        return connection, tables, counts
    except Exception:
        connection.close()
        raise


def _inspect_target(
    connection: Connection,
    source: sqlite3.Connection,
    source_tables: list[str],
) -> tuple[MetaData, list[str]]:
    expected_heads, current_heads = _alembic_heads(connection)
    if not expected_heads or current_heads != expected_heads:
        raise MigrationSafetyError(
            "PostgreSQL Alembic 版本不在 head；请先运行 alembic upgrade head "
            "并确认只有一个预期版本。"
        )

    inspector = inspect(connection)
    target_tables = set(inspector.get_table_names()) - {"alembic_version"}
    source_set = set(source_tables)
    if target_tables != source_set:
        missing = sorted(source_set - target_tables)
        extra = sorted(target_tables - source_set)
        raise MigrationSafetyError(
            f"源库与目标表集合不一致；目标缺表={missing}，目标多表={extra}"
        )

    metadata = MetaData()
    metadata.reflect(bind=connection, only=source_tables)
    for table_name in source_tables:
        source_cols = set(_source_columns(source, table_name))
        target_cols = set(metadata.tables[table_name].columns.keys())
        if source_cols != target_cols:
            raise MigrationSafetyError(
                f"表 {table_name} 的源/目标列不一致；"
                f"源缺列={sorted(target_cols - source_cols)}，目标缺列={sorted(source_cols - target_cols)}"
            )
        count = int(connection.execute(
            select(func.count()).select_from(metadata.tables[table_name])
        ).scalar_one())
        if count:
            raise MigrationSafetyError(
                f"PostgreSQL 目标表 {table_name} 非空（{count} 行）；仅支持导入到空目标库。"
            )

    order = _ordered_tables(metadata)
    if set(order) != source_set:
        raise MigrationSafetyError("目标外键图无法得到完整导入顺序，拒绝继续。")
    return metadata, order


def _reset_sequences(connection: Connection, table) -> None:
    if len(table.primary_key.columns) != 1:
        return
    primary_key = next(iter(table.primary_key.columns))
    try:
        is_integer_key = primary_key.type.python_type is int
    except (NotImplementedError, TypeError):
        is_integer_key = False
    if not is_integer_key:
        return
    sequence_name = connection.execute(
        text(
            "SELECT pg_get_serial_sequence(CAST(:table_name AS text), CAST(:column_name AS text))"
        ),
        {"table_name": table.name, "column_name": primary_key.name},
    ).scalar_one_or_none()
    if not sequence_name:
        return
    maximum = connection.execute(select(func.max(primary_key))).scalar_one_or_none()
    if maximum is not None:
        connection.execute(
            text("SELECT setval(CAST(:sequence_name AS regclass), :last_value, true)"),
            {"sequence_name": sequence_name, "last_value": int(maximum)},
        )


def copy_sqlite_to_postgres(
    source: sqlite3.Connection,
    target: Connection,
    *,
    batch_size: int = 1000,
) -> dict[str, Any]:
    """在调用方事务内完整导入；所有表均按主键保留原始值。"""
    if batch_size < 1 or batch_size > 10000:
        raise ValueError("batch_size 必须在 1 到 10000 之间")

    source_tables = _source_tables(source)
    metadata, order = _inspect_target(target, source, source_tables)
    counts = {}
    table_hashes = {}
    for table_name in order:
        table = metadata.tables[table_name]
        columns = list(table.columns.keys())
        source_digest = hashlib.sha256()
        cursor = source.execute(_sqlite_ordered_select(table))
        rows_total = 0
        while batch := cursor.fetchmany(batch_size):
            mappings = [
                {column: row[column] for column in row.keys()}
                for row in batch
            ]
            for row in mappings:
                _update_row_digest(source_digest, row, table.columns)
            target.execute(table.insert(), mappings)
            rows_total += len(mappings)
        expected_count = int(source.execute(
            f"SELECT COUNT(*) FROM {_quote_sqlite_identifier(table_name)}"
        ).fetchone()[0])
        target_digest = hashlib.sha256()
        # Keep server-side cursor behavior local to this SELECT. Connection-level
        # execution_options mutate the shared Connection and would make the next
        # INSERT attempt to DECLARE a cursor for a non-SELECT statement.
        target_result = target.execute(
            _postgres_ordered_select(table).execution_options(stream_results=True)
        ).mappings()
        actual_count = 0
        try:
            while batch := target_result.fetchmany(batch_size):
                for row in batch:
                    _update_row_digest(target_digest, row, table.columns)
                actual_count += len(batch)
        finally:
            target_result.close()
        if rows_total != expected_count or actual_count != expected_count:
            raise MigrationSafetyError(
                f"表 {table_name} 行数校验失败：源={expected_count}，"
                f"写入={rows_total}，目标={actual_count}"
            )
        source_hash = source_digest.hexdigest()
        target_hash = target_digest.hexdigest()
        if source_hash != target_hash:
            raise MigrationSafetyError(
                f"表 {table_name} 内容校验失败：SQLite 与 PostgreSQL 行指纹不一致。"
            )
        _reset_sequences(target, table)
        counts[table_name] = expected_count
        table_hashes[table_name] = source_hash

    target.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    return {
        "tables": len(counts),
        "rows": sum(counts.values()),
        "table_counts": counts,
        "table_sha256": table_hashes,
    }


def run(
    source_path: str | Path,
    *,
    apply: bool = False,
    confirm_target: str | None = None,
    batch_size: int = 1000,
) -> int:
    raw_url = os.environ.get("DATABASE_URL")
    if not raw_url:
        raise MigrationSafetyError("必须通过 DATABASE_URL 显式指定 PostgreSQL 目标库。")
    url = resolve_database_url(raw_url)
    if url.get_backend_name() != "postgresql":
        raise MigrationSafetyError("DATABASE_URL 必须指向 PostgreSQL，拒绝覆盖 SQLite。")
    target_name = url.database or ""
    if apply and confirm_target != target_name:
        raise MigrationSafetyError(
            f"写入需显式确认目标库：请使用 --confirm-target {target_name}"
        )

    source, tables, counts = inspect_migration_source(source_path)
    database = CoreDatabase(url)
    try:
        if apply:
            with database.engine.begin() as target:
                result = copy_sqlite_to_postgres(source, target, batch_size=batch_size)
        else:
            with database.engine.connect() as target:
                _inspect_target(target, source, tables)
        result = {"tables": len(tables), "rows": sum(counts.values()), "table_counts": counts}
    finally:
        source.close()
        database.dispose()

    print(
        f"SQLite→PostgreSQL {'APPLY' if apply else 'DRY-RUN'} 通过："
        f"{result['tables']} 张表，{result['rows']} 行；目标库={target_name}"
    )
    for table_name in sorted(result["table_counts"]):
        print(f"  {table_name}: {result['table_counts'][table_name]}")
    if not apply:
        print("预检完成；未写入 PostgreSQL。确认维护窗口与备份后再传 --apply。")
    else:
        print("导入已在单个事务中提交；请继续执行独立的数据对账与应用烟测。")
    return 0


def main() -> int:
    load_env()
    parser = argparse.ArgumentParser(description="将一致性 SQLite 备份迁移到空 PostgreSQL 主库")
    parser.add_argument("--source-sqlite", required=True, help="独立的 SQLite Online Backup 文件")
    parser.add_argument("--batch-size", type=int, default=1000)
    parser.add_argument("--apply", action="store_true", help="确认后执行全库数据导入")
    parser.add_argument(
        "--confirm-target",
        help="必须精确等于 DATABASE_URL 中的 PostgreSQL 数据库名；仅 --apply 必填",
    )
    args = parser.parse_args()
    try:
        return run(
            args.source_sqlite,
            apply=args.apply,
            confirm_target=args.confirm_target,
            batch_size=args.batch_size,
        )
    except (MigrationSafetyError, ValueError, OSError, sqlite3.DatabaseError) as exc:
        print(f"迁移未执行：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
