"""Small transition helpers for portable named-parameter SQL.

New repositories should accept SQLAlchemy Core ``Connection`` objects. While the
application still runs on the legacy SQLite ``Database``, this module lets a migrated
repository execute the exact same named-parameter SQL against its sqlite3 connection.
It does not translate SQL syntax or emulate the sqlite3 DB-API.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection


def execute_sql(
    connection: Connection | sqlite3.Connection,
    statement: str,
    parameters: Mapping[str, Any] | Sequence[Any] | None = None,
):
    """Execute portable SQL with named binds on Core or legacy SQLite connections."""
    if isinstance(connection, Connection):
        return connection.execute(text(statement), parameters or {})
    return connection.execute(statement, parameters or {})


def executemany_sql(
    connection: Connection | sqlite3.Connection,
    statement: str,
    parameter_sets: Sequence[Mapping[str, Any]],
):
    """Execute a batch of named-parameter mappings on either supported connection."""
    if not parameter_sets:
        return None
    if isinstance(connection, Connection):
        return connection.execute(text(statement), list(parameter_sets))
    return connection.executemany(statement, list(parameter_sets))


def row_to_dict(row: Any) -> dict[str, Any] | None:
    """Convert either ``sqlite3.Row`` or SQLAlchemy ``Row`` to a plain mapping."""
    if row is None:
        return None
    mapping = getattr(row, "_mapping", row)
    return dict(mapping)
