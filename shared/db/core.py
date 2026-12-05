"""SQLAlchemy Core connection and transaction lifecycle for the PostgreSQL migration.

This is the database-neutral path for repositories as they are migrated. It deliberately
does not emulate ``sqlite3.Connection``: callers use SQLAlchemy ``text()`` with named
parameters and consume SQLAlchemy result rows.

The legacy ``shared.db.connection.Database`` remains the application default until the
schema and repositories have been migrated. ``DATABASE_URL`` opts this new path into a
database URL without changing the existing runtime implicitly.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine, URL, make_url
from sqlalchemy.pool import StaticPool


def _default_sqlite_url() -> URL:
    """Return the configured SQLite URL, preserving the project's current default."""
    from config import DB_PATH

    if DB_PATH == ":memory:":
        return URL.create("sqlite+pysqlite", database=":memory:")
    return URL.create(
        "sqlite+pysqlite",
        database=str((Path(__file__).resolve().parents[2] / DB_PATH).resolve()),
    )


def resolve_database_url(value: str | URL | None = None) -> URL:
    """Resolve explicit URL, ``DATABASE_URL``, or the existing SQLite config default.

    Common provider URLs using ``postgres://`` or bare ``postgresql://`` are normalized
    to psycopg 3 so deployment does not silently select psycopg2.
    """
    configured = value if value is not None else os.environ.get("DATABASE_URL")
    if configured is None or str(configured).strip() == "":
        return _default_sqlite_url()

    url = configured if isinstance(configured, URL) else make_url(configured)
    if url.drivername in {"postgres", "postgresql"}:
        url = url.set(drivername="postgresql+psycopg")
    return url


def create_database_engine(value: str | URL | None = None, **engine_options) -> Engine:
    """Create a SQLAlchemy 2.x engine with safe SQLite defaults and PG pre-ping."""
    url = resolve_database_url(value)
    options = {"pool_pre_ping": True, **engine_options}

    if url.get_backend_name() == "sqlite":
        options.setdefault("connect_args", {"check_same_thread": False, "timeout": 5})
        if url.database in {None, "", ":memory:"}:
            options.setdefault("poolclass", StaticPool)

    engine = create_engine(url, **options)

    if url.get_backend_name() == "sqlite":
        @event.listens_for(engine, "connect")
        def _configure_sqlite_connection(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA busy_timeout = 5000")
            cursor.execute("PRAGMA foreign_keys = ON")
            cursor.close()

        @event.listens_for(engine, "begin")
        def _begin_sqlite_transaction(connection: Connection) -> None:
            # SQLAlchemy owns transaction start; this avoids pysqlite's deferred implicit
            # BEGIN and preserves the current SQLite write-lock behavior for migrated units.
            if connection.get_execution_options().get("sqlite_begin_immediate"):
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                connection.exec_driver_sql("BEGIN")

    return engine


class CoreDatabase:
    """Own an Engine and provide connection-scoped, nestable transaction contexts."""

    def __init__(self, value: str | URL | None = None, *, engine: Engine | None = None):
        self.engine = engine or create_database_engine(value)
        self._owns_engine = engine is None
        self._is_sqlite = self.engine.dialect.name == "sqlite"

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        """Yield a short-lived connection; close it even when the caller raises."""
        with self.engine.connect() as connection:
            yield connection

    @contextmanager
    def transaction(
        self,
        *,
        write: bool = True,
        connection: Connection | None = None,
    ) -> Iterator[Connection]:
        """Run one unit of work, using a savepoint when joining an outer transaction.

        The write hint maps to ``BEGIN IMMEDIATE`` only for SQLite. PostgreSQL uses its
        normal transaction and must express concurrency with constraints or row locks.
        """
        owns_connection = connection is None
        active_connection = (
            connection if connection is not None else self.engine.connect()
        )

        try:
            if not active_connection.in_transaction() and self._is_sqlite:
                active_connection = active_connection.execution_options(
                    sqlite_begin_immediate=write,
                )

            transaction = (
                active_connection.begin_nested()
                if active_connection.in_transaction()
                else active_connection.begin()
            )
            try:
                yield active_connection
            except BaseException:
                transaction.rollback()
                raise
            else:
                transaction.commit()
        finally:
            if owns_connection:
                active_connection.close()

    def dispose(self) -> None:
        """Dispose the engine if this object created it."""
        if self._owns_engine:
            self.engine.dispose()
