"""Alembic environment; migrations are PostgreSQL-only and require DATABASE_URL."""
from __future__ import annotations

from alembic import context
from sqlalchemy.engine import Connection

from shared.db.core import create_database_engine, resolve_database_url
from shared.db.schema import metadata

config = context.config
target_metadata = metadata


def _postgres_url():
    url = resolve_database_url()
    if url.get_backend_name() != "postgresql":
        raise RuntimeError(
            "Alembic migrations require DATABASE_URL to point to PostgreSQL; "
            "SQLite startup schema is still managed by the legacy bootstrap."
        )
    return url


def run_migrations_offline() -> None:
    url = _postgres_url()
    context.configure(
        url=url.render_as_string(hide_password=True),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_with_connection(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    _postgres_url()
    injected_connection = config.attributes.get("connection")
    if injected_connection is not None:
        _run_with_connection(injected_connection)
        return

    engine = create_database_engine()
    try:
        with engine.connect() as connection:
            _run_with_connection(connection)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
