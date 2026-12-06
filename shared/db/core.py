"""SQLAlchemy Core connection and transaction lifecycle.

This is the database-neutral path for repositories as they are migrated. It deliberately
does not emulate ``sqlite3.Connection``: callers use SQLAlchemy ``text()`` with named
parameters and consume SQLAlchemy result rows.

Production uses this path with PostgreSQL; SQLite remains available for tests and
backward-compatible local tooling.
"""
from __future__ import annotations

import logging
import os
import time
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Callable, Iterator, TypeVar

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Connection, Engine, URL, make_url
from sqlalchemy.pool import StaticPool


POSTGRES_LOCK_TIMEOUT_MS = 3_000
POSTGRES_DEADLOCK_MAX_RETRIES = 2
POSTGRES_DEADLOCK_RETRY_BASE_SECONDS = 0.05
_logger = logging.getLogger(__name__)
_Result = TypeVar("_Result")


def _configure_postgres_connection(dbapi_connection, _connection_record) -> None:
    """Bound row/table lock waits on every pooled PostgreSQL connection."""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(f"SET lock_timeout = '{POSTGRES_LOCK_TIMEOUT_MS}ms'")
        # The connect hook runs before SQLAlchemy has transaction state. Commit the
        # session-level setting so the pool's first rollback does not discard it.
        dbapi_connection.commit()
    finally:
        cursor.close()


def _is_postgres_deadlock(error: BaseException) -> bool:
    """Match PostgreSQL deadlocks by SQLSTATE only (40P01), not message text."""
    pending = [error]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if (
            getattr(current, "sqlstate", None) == "40P01"
            or getattr(current, "pgcode", None) == "40P01"
        ):
            return True
        for nested in (
            getattr(current, "orig", None),
            getattr(current, "__cause__", None),
            getattr(current, "__context__", None),
        ):
            if isinstance(nested, BaseException):
                pending.append(nested)
    return False


def _core_session_for_operation(args, kwargs):
    """Find the Core session behind a connection or a database-backed service."""
    candidates = [*args, *kwargs.values()]
    for candidate in candidates:
        connection = candidate if isinstance(candidate, Connection) else None
        if connection is None:
            connection = getattr(candidate, "conn", None)
        if connection is None:
            repository = getattr(candidate, "repo", None)
            connection = getattr(repository, "conn", None)
        if connection is None:
            continue
        info = getattr(connection, "info", None)
        if info is not None:
            session = info.get("_core_database_session")
            if session is not None:
                return session
    return None


def retry_postgres_deadlock(function: Callable[..., _Result]) -> Callable[..., _Result]:
    """Retry a complete DB-only operation on PostgreSQL deadlock, at most twice.

    The operation must include its full read/modify/write unit and must not perform
    external side effects. Nested operations inherit the outer retry boundary.
    SQLite and legacy connections retain their existing behavior.
    """
    @wraps(function)
    def wrapped(*args, **kwargs):
        session = _core_session_for_operation(args, kwargs)
        if (
            session is None
            or not session.database._is_postgresql
            or session._transaction_depth > 0
        ):
            return function(*args, **kwargs)
        return session.run_transaction(lambda _connection: function(*args, **kwargs))

    return wrapped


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


def validate_legacy_sqlite_target(db_path: str, *, component: str) -> None:
    """Prevent a legacy SQLite runtime from silently diverging from DATABASE_URL.

    During staged migration, some entry points still use ``Database(db_path)``. If an
    explicit URL points at PostgreSQL or another SQLite file, that entry point must fail
    instead of quietly writing to a different database than Core-backed API paths.
    """
    raw_url = os.environ.get("DATABASE_URL")
    if raw_url is None or raw_url.strip() == "":
        return

    configured_url = resolve_database_url(raw_url)
    if configured_url.get_backend_name() != "sqlite":
        raise RuntimeError(
            f"DATABASE_URL 指向 {configured_url.get_backend_name()}，但 {component} 仍使用旧 SQLite Database；"
            "为避免数据库读写分叉，当前拒绝启动。"
        )

    configured_path = configured_url.database
    if db_path == ":memory:" or configured_path in {None, "", ":memory:"}:
        raise RuntimeError(
            f"{component} 的旧 SQLite 连接与 DATABASE_URL 使用不同的内存库；"
            "为避免数据库读写分叉，当前拒绝启动。"
        )
    if os.path.realpath(os.path.abspath(configured_path)) != os.path.realpath(
        os.path.abspath(db_path)
    ):
        raise RuntimeError(
            f"DATABASE_URL 与 {component} 使用的 SQLite 数据路径不一致；"
            "为避免数据库读写分叉，当前拒绝启动。"
        )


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

    elif url.get_backend_name() == "postgresql":
        event.listen(engine, "connect", _configure_postgres_connection)

    return engine


class CoreDatabase:
    """Own an Engine and provide connection-scoped, nestable transaction contexts."""

    def __init__(self, value: str | URL | None = None, *, engine: Engine | None = None):
        self.engine = engine or create_database_engine(value)
        self._owns_engine = engine is None
        self._is_sqlite = self.engine.dialect.name == "sqlite"
        self._is_postgresql = self.engine.dialect.name == "postgresql"

    @contextmanager
    def connect(self) -> Iterator[Connection]:
        """Yield a short-lived connection; close it even when the caller raises."""
        with self.engine.connect() as connection:
            yield connection

    @contextmanager
    def session(self) -> Iterator["CoreDatabaseSession"]:
        """Yield a request/task-scoped Core session on one checked-out connection.

        Reads may autobegin a SQLAlchemy transaction before a service enters its write
        boundary. ``CoreDatabaseSession.transaction`` then owns and commits that root
        transaction; explicitly nested business scopes use savepoints. Uncommitted work
        is rolled back when the session exits.
        """
        with self.engine.connect() as connection:
            session = CoreDatabaseSession(self, connection)
            connection.info["_core_database_session"] = session
            try:
                yield session
            finally:
                session.close()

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

        session = active_connection.info.get("_core_database_session")
        if session is not None:
            try:
                with session.transaction(write=write) as scoped_connection:
                    yield scoped_connection
            finally:
                if owns_connection:
                    active_connection.close()
            return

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


class CoreDatabaseSession:
    """Connection and Unit-of-Work facade for one request or background task."""

    def __init__(self, database: CoreDatabase, connection: Connection):
        self.database = database
        self.conn = connection
        self._transaction_depth = 0
        self._closed = False

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[Connection]:
        """Commit one root unit of work and isolate nested scopes with savepoints."""
        if self._closed:
            raise RuntimeError("database session is closed")

        root = self._transaction_depth == 0
        if root:
            active_transaction = self.conn.get_transaction()
            if active_transaction is None:
                if self.database._is_sqlite:
                    self.conn = self.conn.execution_options(
                        sqlite_begin_immediate=write,
                    )
                    self.conn.info["_core_database_session"] = self
                transaction = self.conn.begin()
            else:
                transaction = active_transaction
        else:
            transaction = self.conn.begin_nested()

        self._transaction_depth += 1
        try:
            yield self.conn
        except BaseException:
            transaction.rollback()
            raise
        else:
            transaction.commit()
        finally:
            self._transaction_depth -= 1

    def run_transaction(
        self,
        operation: Callable[[Connection], _Result],
        *,
        write: bool = True,
    ) -> _Result:
        """Execute a complete transaction and retry PostgreSQL deadlocks twice.

        ``operation`` must contain all database reads and writes needed for the unit,
        and must not call external services or perform other non-transactional effects.
        The whole root transaction is rolled back before every retry. A transaction
        already managed by a caller cannot be replayed independently.
        """
        if self._closed:
            raise RuntimeError("database session is closed")
        if self._transaction_depth:
            raise RuntimeError("run_transaction cannot be nested in a managed transaction")

        for attempt in range(POSTGRES_DEADLOCK_MAX_RETRIES + 1):
            try:
                with self.transaction(write=write) as connection:
                    return operation(connection)
            except BaseException as exc:
                if (
                    not self.database._is_postgresql
                    or not _is_postgres_deadlock(exc)
                    or attempt >= POSTGRES_DEADLOCK_MAX_RETRIES
                ):
                    raise

                if self.conn.in_transaction():
                    self.conn.rollback()
                retry_number = attempt + 1
                delay = POSTGRES_DEADLOCK_RETRY_BASE_SECONDS * (2 ** attempt)
                _logger.warning(
                    "PostgreSQL deadlock; retrying database operation (%s/%s) after %.2fs",
                    retry_number,
                    POSTGRES_DEADLOCK_MAX_RETRIES,
                    delay,
                )
                time.sleep(delay)

        raise AssertionError("unreachable")  # pragma: no cover

    def close(self) -> None:
        """Discard unfinished read or write work before the connection is returned."""
        if self._closed:
            return
        self._closed = True
        try:
            if self.conn.in_transaction():
                self.conn.rollback()
        finally:
            if self.conn.info.get("_core_database_session") is self:
                self.conn.info.pop("_core_database_session", None)
