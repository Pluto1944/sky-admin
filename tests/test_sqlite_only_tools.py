from __future__ import annotations

from scripts.sqlite_only import sqlite_only_refusal


def test_sqlite_only_tool_refuses_configured_database_url(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://user:secret@example.invalid/app")

    message = sqlite_only_refusal("legacy_tool.py")

    assert message is not None
    assert "SQLite-only" in message
    assert "stale SQLite copy" in message
    assert "secret" not in message


def test_sqlite_only_tool_allows_legacy_sqlite_mode(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)

    assert sqlite_only_refusal("legacy_tool.py") is None
