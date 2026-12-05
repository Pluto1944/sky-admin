#!/usr/bin/env python3
"""Generate the checked-in SQLAlchemy metadata snapshot from the current SQLite schema.

This is a development-time bootstrap tool, not a production migration. The generated
metadata is static and can be imported without opening SQLite. Review every schema
change, including partial indexes and triggers, before regenerating this file.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

from sqlalchemy import MetaData, create_engine

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = ROOT / "shared/db/schema.py"
SPECIAL_INDEXES = {
    # SQLite's reflection parser truncates this compound partial-index predicate.
    "idx_alliances_one_active_user_free": """CREATE UNIQUE INDEX idx_alliances_one_active_user_free
ON alliances (created_by_user_id)
WHERE plan_code = 'free' AND status = 'active'
  AND creation_source = 'user' AND created_by_user_id IS NOT NULL""",
    # SQLAlchemy cannot reflect SQLite expression indexes; keep this one explicit.
    "uq_farm_rounds_one_current": """CREATE UNIQUE INDEX uq_farm_rounds_one_current
ON farm_rounds ((1))
WHERE status IN ('scheduled', 'open', 'partially_registered')""",
}


def _literal(value: str) -> str:
    return repr(value)


def _type_source(column_type) -> str:
    name = type(column_type).__name__
    if name == "TEXT":
        return "sa.Text()"
    if name == "INTEGER":
        return "sa.Integer()"
    if name == "REAL":
        return "sa.REAL()"
    raise RuntimeError(f"Unsupported reflected SQL type: {name} ({column_type!r})")


def _constraint_source(constraint) -> str | None:
    kind = type(constraint).__name__
    if kind == "PrimaryKeyConstraint":
        columns = ", ".join(_literal(column.name) for column in constraint.columns)
        return f"sa.PrimaryKeyConstraint({columns})"
    if kind == "UniqueConstraint":
        columns = ", ".join(_literal(column.name) for column in constraint.columns)
        name = f", name={_literal(constraint.name)}" if constraint.name else ""
        return f"sa.UniqueConstraint({columns}{name})"
    if kind == "CheckConstraint":
        name = f", name={_literal(constraint.name)}" if constraint.name else ""
        return f"sa.CheckConstraint({_literal(str(constraint.sqltext))}{name})"
    if kind == "ForeignKeyConstraint":
        local = ", ".join(_literal(column.name) for column in constraint.columns)
        remote = ", ".join(
            _literal(element.target_fullname) for element in constraint.elements
        )
        options = []
        if constraint.ondelete:
            options.append(f"ondelete={_literal(constraint.ondelete)}")
        if constraint.onupdate:
            options.append(f"onupdate={_literal(constraint.onupdate)}")
        suffix = f", {', '.join(options)}" if options else ""
        return f"sa.ForeignKeyConstraint([{local}], [{remote}]{suffix})"
    raise RuntimeError(f"Unsupported reflected constraint: {kind}")


def _index_source(index, table, predicate: str | None) -> str:
    expressions = []
    for expression in index.expressions:
        if getattr(expression, "name", None) and getattr(expression, "table", None) is table:
            expressions.append(
                f"metadata.tables[{_literal(table.name)}].c[{_literal(expression.name)}]"
            )
        else:
            raise RuntimeError(
                f"Index {index.name} needs an explicit metadata definition; "
                f"unsupported expression: {expression!r}"
            )
    args = [f"{_literal(index.name)}", *expressions]
    options = [f"unique={bool(index.unique)!r}"]
    if predicate:
        options.extend(
            (
                f"sqlite_where=sa.text({_literal(predicate)})",
                f"postgresql_where=sa.text({_literal(predicate)})",
            )
        )
    return f"sa.Index({', '.join((*args, *options))})"


def _extract_predicate(sql: str) -> str | None:
    match = re.search(r"\bWHERE\b(.*)$", sql, flags=re.IGNORECASE | re.DOTALL)
    return " ".join(match.group(1).rstrip("; ").split()) if match else None


def _render(metadata: MetaData, source_indexes: dict[str, str]) -> str:
    lines = [
        '"""Canonical SQLAlchemy Core metadata for the primary application database.',
        "",
        "Generated from the current SQLite schema; review and regenerate deliberately.",
        '"""',
        "from sqlalchemy import MetaData",
        "import sqlalchemy as sa",
        "",
        "metadata = MetaData()",
        "",
    ]

    for table in sorted(metadata.tables.values(), key=lambda item: item.name):
        lines.append(f"table = sa.Table({_literal(table.name)}, metadata,")
        for column in table.columns:
            primary_key = column.primary_key
            nullable = bool(column.nullable) and not primary_key
            default = (
                f", server_default=sa.text({_literal(str(column.server_default.arg))})"
                if column.server_default is not None
                else ""
            )
            lines.append(
                f"    sa.Column({_literal(column.name)}, {_type_source(column.type)}, "
                f"nullable={nullable!r}, primary_key={primary_key!r}{default}),"
            )

        constraints = sorted(
            table.constraints,
            key=lambda item: (
                type(item).__name__,
                tuple(column.name for column in getattr(item, "columns", ())),
                str(getattr(item, "sqltext", "")),
                tuple(element.target_fullname for element in getattr(item, "elements", ())),
            ),
        )
        for constraint in constraints:
            rendered = _constraint_source(constraint)
            if rendered:
                lines.append(f"    {rendered},")
        lines.append(")")

    for table in sorted(metadata.tables.values(), key=lambda item: item.name):
        for index in sorted(table.indexes, key=lambda item: item.name or ""):
            if index.name in SPECIAL_INDEXES:
                continue
            source_sql = source_indexes[index.name]
            predicate = _extract_predicate(source_sql)
            lines.append(_index_source(index, table, predicate))

    special_renderings = {
        "idx_alliances_one_active_user_free": (
            "sa.Index('idx_alliances_one_active_user_free', "
            "metadata.tables['alliances'].c['created_by_user_id'], unique=True, "
            "sqlite_where=sa.text(\"plan_code = 'free' AND status = 'active' AND "
            "creation_source = 'user' AND created_by_user_id IS NOT NULL\"), "
            "postgresql_where=sa.text(\"plan_code = 'free' AND status = 'active' AND "
            "creation_source = 'user' AND created_by_user_id IS NOT NULL\"))"
        ),
        "uq_farm_rounds_one_current": (
            "sa.Index('uq_farm_rounds_one_current', sa.literal_column('(1)'), "
            "_table=metadata.tables['farm_rounds'], unique=True, "
            "sqlite_where=sa.text(\"status IN ('scheduled', 'open', "
            "'partially_registered')\"), postgresql_where=sa.text(\"status IN "
            "('scheduled', 'open', 'partially_registered')\"))"
        ),
    }
    if set(special_renderings) != set(SPECIAL_INDEXES):
        raise RuntimeError("Special metadata indexes and their SQL source are out of sync")
    lines.extend(special_renderings[name] for name in sorted(special_renderings))
    return "\n".join(lines) + "\n"


def generate() -> str:
    sys.path.insert(0, str(ROOT))
    from shared.db.connection import Database

    sqlite = Database(":memory:")
    sqlite.init_schema()
    sqlite_engine = create_engine("sqlite+pysqlite://", creator=lambda: sqlite.conn)
    metadata = MetaData()
    try:
        with sqlite_engine.connect() as connection:
            metadata.reflect(bind=connection)
            source_indexes = {
                row["name"]: row["sql"]
                for row in connection.exec_driver_sql(
                    "SELECT name, sql FROM sqlite_master "
                    "WHERE type = 'index' AND sql IS NOT NULL"
                ).mappings()
            }
        expected = set(source_indexes)
        reflected = {
            index.name for table in metadata.tables.values() for index in table.indexes
        }
        missing = expected - reflected
        if not missing.issubset(SPECIAL_INDEXES):
            raise RuntimeError(
                "Index reflection mismatch; inspect schema changes before generating: "
                f"missing={sorted(missing)}, reflected={sorted(reflected)}"
            )
        if not set(SPECIAL_INDEXES).issubset(expected):
            raise RuntimeError("A special index disappeared from the SQLite schema")
        return _render(metadata, source_indexes)
    finally:
        sqlite_engine.dispose()
        sqlite.close()


if __name__ == "__main__":
    OUTPUT_PATH.write_text(generate(), encoding="utf-8")
    print(f"Wrote canonical metadata: {OUTPUT_PATH.relative_to(ROOT)}")
