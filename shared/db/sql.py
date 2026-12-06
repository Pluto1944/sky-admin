"""Small transition helpers for portable named-parameter SQL.

New repositories should accept SQLAlchemy Core ``Connection`` objects. While the
application still runs on the legacy SQLite ``Database``, this module lets a migrated
repository execute the exact same named-parameter SQL against its sqlite3 connection.
It does not translate SQL syntax or emulate the sqlite3 DB-API.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from itertools import count
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import Connection


_savepoint_ids = count(1)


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


@contextmanager
def transaction_scope(connection: Connection | sqlite3.Connection, *, write: bool = True):
    """Run one short transaction, nesting safely inside an existing unit of work.

    SQLite uses a savepoint for nested work instead of `with connection`, whose successful
    exit may commit an outer operation. SQLAlchemy Core uses its native transaction and
    nested transaction APIs. This is transaction handling only; SQL remains explicitly
    bound and dialect-portable at each call site.
    """
    if isinstance(connection, Connection):
        session = connection.info.get("_core_database_session")
        if session is not None:
            with session.transaction(write=write):
                yield connection
            return
        transaction = (
            connection.begin_nested()
            if connection.in_transaction()
            else connection.begin()
        )
        try:
            yield connection
        except BaseException:
            transaction.rollback()
            raise
        else:
            transaction.commit()
        return

    if not connection.in_transaction:
        if not write:
            with connection:
                yield connection
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            yield connection
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        return

    savepoint = f"shared_db_scope_{next(_savepoint_ids)}"
    connection.execute(f"SAVEPOINT {savepoint}")
    try:
        yield connection
    except BaseException:
        connection.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        connection.execute(f"RELEASE SAVEPOINT {savepoint}")
        raise
    else:
        connection.execute(f"RELEASE SAVEPOINT {savepoint}")


def row_to_dict(row: Any) -> dict[str, Any] | None:
    """Convert either ``sqlite3.Row`` or SQLAlchemy ``Row`` to a plain mapping."""
    if row is None:
        return None
    mapping = getattr(row, "_mapping", row)
    return dict(mapping)
