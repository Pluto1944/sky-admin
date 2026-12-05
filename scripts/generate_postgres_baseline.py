#!/usr/bin/env python3
"""Generate the initial PostgreSQL DDL migration from the current SQLite schema.

This is a one-time baseline generator. Once revision 0001 is used by any persistent
environment, never regenerate or edit it; add a new Alembic revision instead.
"""
from __future__ import annotations

import sys
from pathlib import Path

from sqlalchemy import MetaData, create_engine
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from shared.db.connection import Database  # noqa: E402


REVISION_PATH = ROOT / "shared/db/migrations/versions/0001_initial_schema.py"
SPECIAL_INDEXES = {
    # SQLite's reflection parser truncates this compound predicate after two terms.
    # Preserve the complete invariant from source DDL rather than its parsed form.
    "idx_alliances_one_active_user_free": """CREATE UNIQUE INDEX idx_alliances_one_active_user_free
ON alliances (created_by_user_id)
WHERE plan_code = 'free' AND status = 'active'
  AND creation_source = 'user' AND created_by_user_id IS NOT NULL""",
    "uq_farm_rounds_one_current": """CREATE UNIQUE INDEX uq_farm_rounds_one_current
ON farm_rounds ((1))
WHERE status IN ('scheduled', 'open', 'partially_registered')""",
}

POSTGRES_FUNCTIONS = (
    """CREATE OR REPLACE FUNCTION enforce_alliance_clan_limit()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_limit integer;
    v_active_count integer;
    v_exclude_id integer;
BEGIN
    IF NEW.status IS DISTINCT FROM 'active' THEN
        RETURN NEW;
    END IF;
    IF TG_OP = 'UPDATE'
       AND OLD.status = 'active'
       AND OLD.alliance_id = NEW.alliance_id THEN
        RETURN NEW;
    END IF;

    SELECT COALESCE(a.clan_limit_override, p.max_clans)
      INTO v_limit
      FROM alliances a
      JOIN alliance_plans p ON p.plan_code = a.plan_code
     WHERE a.id = NEW.alliance_id
     FOR UPDATE OF a;
    IF NOT FOUND THEN
        RETURN NEW;
    END IF;

    v_exclude_id := CASE WHEN TG_OP = 'UPDATE' THEN OLD.id ELSE NULL END;
    SELECT COUNT(*)
      INTO v_active_count
      FROM alliance_clans
     WHERE alliance_id = NEW.alliance_id
       AND status = 'active'
       AND (v_exclude_id IS NULL OR id <> v_exclude_id);
    IF v_active_count >= v_limit THEN
        RAISE EXCEPTION 'alliance active clan limit exceeded'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$""",
    """CREATE OR REPLACE FUNCTION enforce_alliance_plan_change_limit()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_limit integer;
    v_active_count integer;
BEGIN
    IF OLD.plan_code IS NOT DISTINCT FROM NEW.plan_code THEN
        RETURN NEW;
    END IF;

    SELECT COALESCE(NEW.clan_limit_override, p.max_clans)
      INTO v_limit
      FROM alliance_plans p
     WHERE p.plan_code = NEW.plan_code;
    SELECT COUNT(*)
      INTO v_active_count
      FROM alliance_clans
     WHERE alliance_id = NEW.id
       AND status = 'active';
    IF v_active_count > v_limit THEN
        RAISE EXCEPTION 'alliance active clan limit exceeded by plan change'
            USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END;
$$""",
    """CREATE OR REPLACE FUNCTION enforce_plan_max_clans_decrease()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_alliance record;
    v_active_count integer;
BEGIN
    IF NEW.max_clans >= OLD.max_clans THEN
        RETURN NEW;
    END IF;

    FOR v_alliance IN
        SELECT id, clan_limit_override
          FROM alliances
         WHERE plan_code = OLD.plan_code
         ORDER BY id
         FOR UPDATE
    LOOP
        SELECT COUNT(*)
          INTO v_active_count
          FROM alliance_clans
         WHERE alliance_id = v_alliance.id
           AND status = 'active';
        IF v_active_count > COALESCE(v_alliance.clan_limit_override, NEW.max_clans) THEN
            RAISE EXCEPTION 'plan max_clans is below an active alliance clan count'
                USING ERRCODE = '23514';
        END IF;
    END LOOP;
    RETURN NEW;
END;
$$""",
)

POSTGRES_TRIGGERS = (
    """CREATE TRIGGER trg_alliance_clans_active_limit_insert
BEFORE INSERT ON alliance_clans
FOR EACH ROW EXECUTE FUNCTION enforce_alliance_clan_limit()""",
    """CREATE TRIGGER trg_alliance_clans_active_limit_update
BEFORE UPDATE OF alliance_id, status ON alliance_clans
FOR EACH ROW EXECUTE FUNCTION enforce_alliance_clan_limit()""",
    """CREATE TRIGGER trg_alliances_plan_clan_limit_update
BEFORE UPDATE OF plan_code ON alliances
FOR EACH ROW EXECUTE FUNCTION enforce_alliance_plan_change_limit()""",
    """CREATE TRIGGER trg_alliance_plans_max_clans_update
BEFORE UPDATE OF max_clans ON alliance_plans
FOR EACH ROW EXECUTE FUNCTION enforce_plan_max_clans_decrease()""",
)

TRIGGER_NAMES = {
    "trg_alliance_clans_active_limit_insert",
    "trg_alliance_clans_active_limit_update",
    "trg_alliances_plan_clan_limit_update",
    "trg_alliance_plans_max_clans_update",
}


def _quote(value: str) -> str:
    return repr(value)


def generate() -> str:
    sqlite = Database(":memory:")
    sqlite.init_schema()
    sqlite_engine = create_engine("sqlite+pysqlite://", creator=lambda: sqlite.conn)
    metadata = MetaData()
    with sqlite_engine.connect() as connection:
        metadata.reflect(bind=connection)
        source_indexes = {
            row["name"]: row["sql"]
            for row in connection.exec_driver_sql(
                "SELECT name, sql FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL"
            ).mappings()
        }
        source_triggers = {
            row["name"]
            for row in connection.exec_driver_sql(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'"
            ).mappings()
        }

    tables = list(metadata.sorted_tables)
    table_names = [table.name for table in tables]
    table_ddl = [
        str(CreateTable(table).compile(dialect=postgresql.dialect())).strip()
        for table in tables
    ]
    reflected_indexes = {
        index.name
        for table in tables
        for index in table.indexes
        if index.name
    }
    missing_indexes = set(source_indexes) - reflected_indexes - set(SPECIAL_INDEXES)
    unexpected_special_indexes = set(SPECIAL_INDEXES) - set(source_indexes)
    if missing_indexes or unexpected_special_indexes:
        raise RuntimeError(
            "SQLite index reflection mismatch: "
            f"missing={sorted(missing_indexes)}, "
            f"unexpected_special={sorted(unexpected_special_indexes)}"
        )
    if source_triggers != TRIGGER_NAMES:
        raise RuntimeError(
            "SQLite trigger definitions changed; review and port them before baselining: "
            f"{sorted(source_triggers)}"
        )

    index_ddl = []
    for table in tables:
        for index in sorted(table.indexes, key=lambda item: item.name or ""):
            if index.name in SPECIAL_INDEXES:
                continue
            where = index.dialect_options["sqlite"].get("where")
            if where is not None:
                # SQLite reflection stores the partial predicate in its own dialect
                # options; explicitly carry it over so PG uniqueness has the same scope.
                index.dialect_options["postgresql"]["where"] = where
            statement = str(CreateIndex(index).compile(dialect=postgresql.dialect())).strip()
            if where is not None and " WHERE " not in statement.upper():
                raise RuntimeError(f"PostgreSQL partial predicate missing for {index.name}")
            index_ddl.append(statement)
    index_ddl.extend(SPECIAL_INDEXES[name] for name in sorted(SPECIAL_INDEXES))

    def tuple_source(values: list[str] | tuple[str, ...]) -> str:
        return "(\n" + "\n".join(f"    {_quote(value)}," for value in values) + "\n)"

    return f'''"""Initial PostgreSQL schema baseline generated from the current SQLite schema.

Do not regenerate this revision after it has been applied to any persistent environment.
"""
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

TABLE_DDL = {tuple_source(table_ddl)}

INDEX_DDL = {tuple_source(index_ddl)}

FUNCTION_DDL = {tuple_source(list(POSTGRES_FUNCTIONS))}

TRIGGER_DDL = {tuple_source(list(POSTGRES_TRIGGERS))}

TABLE_NAMES = {tuple_source(table_names)}

TRIGGER_NAMES = {tuple_source(sorted(TRIGGER_NAMES))}

FUNCTION_NAMES = ("enforce_alliance_clan_limit", "enforce_alliance_plan_change_limit", "enforce_plan_max_clans_decrease")


def upgrade() -> None:
    for statement in (*TABLE_DDL, *INDEX_DDL, *FUNCTION_DDL, *TRIGGER_DDL):
        op.execute(statement)


def downgrade() -> None:
    for trigger_name, table_name in (
        ("trg_alliance_clans_active_limit_insert", "alliance_clans"),
        ("trg_alliance_clans_active_limit_update", "alliance_clans"),
        ("trg_alliances_plan_clan_limit_update", "alliances"),
        ("trg_alliance_plans_max_clans_update", "alliance_plans"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {{trigger_name}} ON {{table_name}}")
    for function_name in FUNCTION_NAMES:
        op.execute(f"DROP FUNCTION IF EXISTS {{function_name}}()")
    for table_name in reversed(TABLE_NAMES):
        op.drop_table(table_name)
'''


def main() -> None:
    REVISION_PATH.write_text(generate(), encoding="utf-8")
    print(f"Generated {REVISION_PATH.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
