"""Safety checks shared by SQLite-only maintenance commands."""
from __future__ import annotations

import os


def sqlite_only_refusal(command_name: str) -> str | None:
    """Return a safe refusal message when an application DB URL is configured.

    These maintenance tools open a configured SQLite path directly and do not
    follow ``DATABASE_URL``. Refusing whenever the variable is present prevents
    operators from mistaking a stale SQLite file for the active PostgreSQL DB.
    """
    if os.environ.get("DATABASE_URL"):
        return (
            f"{command_name} is SQLite-only and ignores DATABASE_URL; refusing to run "
            "while DATABASE_URL is configured to avoid operating on a stale SQLite copy."
        )
    return None
