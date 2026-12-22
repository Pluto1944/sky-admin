#!/usr/bin/env python3
"""Import a validated external match batch from stdin or a local JSON file."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.farm_system.external_results import import_external_results
from shared.db.core import CoreDatabase
from shared.db.farm_external_schema import FARM_EXTERNAL_DDL, FARM_EXTERNAL_ROUND_DDL
from shared.db.sql import execute_sql, transaction_scope


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", nargs="?", type=Path, help="read stdin when omitted")
    parser.add_argument("--expect-postgres-database", help="require this PostgreSQL database name")
    args = parser.parse_args()
    payload = json.loads(args.input.read_text(encoding="utf-8")) if args.input else json.load(sys.stdin)
    database = CoreDatabase()
    try:
        url = database.engine.url
        if args.expect_postgres_database and (
            url.get_backend_name() != "postgresql" or url.database != args.expect_postgres_database
        ):
            parser.exit(2, "Unexpected database target for external match import.\n")
        with database.session() as session:
            with transaction_scope(session.conn):
                if database.engine.dialect.name == "sqlite":
                    for statement in (*FARM_EXTERNAL_DDL, FARM_EXTERNAL_ROUND_DDL):
                        execute_sql(session.conn, statement)
                stats = import_external_results(session.conn, payload)
    finally:
        database.dispose()
    print(json.dumps(stats))


if __name__ == "__main__":
    main()
