"""Helpers for safely enabling PostgreSQL integration tests on local URLs."""
from __future__ import annotations

from sqlalchemy.engine import URL


def is_local_postgres_test_url(url: URL) -> bool:
    """Accept loopback TCP or an explicit Unix socket directory only.

    Production uses PostgreSQL peer authentication over a Unix socket. Treating
    ``host=/path/to/socket`` as non-local caused PostgreSQL integration tests to
    silently skip on the exact connection mode used for deployment.
    """
    if url.host in {"localhost", "127.0.0.1", "::1"}:
        return True
    socket_host = url.query.get("host")
    return (
        url.host is None
        and isinstance(socket_host, str)
        and socket_host.startswith("/")
    )
