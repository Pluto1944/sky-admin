import sqlite3
from datetime import datetime, timezone

from .repository import WarLayoutRepository


def test_duplicate_fingerprint_is_idempotent_and_status_can_retry():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    repo = WarLayoutRepository(db)
    repo.initialize()
    fields = dict(post_id="p1", author="a", fingerprint="f1", layout_url="https://link/a", image_url="https://img/a")
    assert repo.add_discovered(**fields) is True
    assert repo.add_discovered(**fields) is False
    repo.update_status("f1", "failed", error_message="temporary")
    assert repo.get("f1")["status"] == "failed"
    repo.update_status("f1", "draft_created", draft_media_id="m1", error_message=None)
    row = repo.get("f1")
    assert row["status"] == "draft_created"
    assert row["draft_media_id"] == "m1"
    assert row["error_message"] is None


def test_initialize_adds_collection_batch_column_to_existing_runtime_database():
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE war_layout_items (id INTEGER PRIMARY KEY, created_at TEXT, updated_at TEXT)"
    )

    WarLayoutRepository(db).initialize()

    columns = {
        row[1] for row in db.execute("PRAGMA table_info(war_layout_items)")
    }
    assert "collection_batch_id" in columns


def test_sync_watermark_is_persisted_per_author():
    repo = WarLayoutRepository(sqlite3.connect(":memory:"))
    repo.initialize()
    timestamp = datetime(2026, 9, 6, 1, 2, 3, tzinfo=timezone.utc)
    repo.set_last_pull_time("alice", timestamp)
    assert repo.get_last_pull_time("alice") == timestamp
    assert repo.get_last_pull_time("bob") is None


def test_sync_history_records_window_and_advances_only_on_success():
    repo = WarLayoutRepository(sqlite3.connect(":memory:"))
    repo.initialize()
    start = datetime(2026, 9, 6, 1, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 6, 2, 0, tzinfo=timezone.utc)
    repo.record_sync("alice", window_start=start, window_end=end, status="failed", posts=2, error_message="timeout")
    assert repo.get_last_pull_time("alice") is None
    repo.record_sync("alice", window_start=start, window_end=end, status="success", posts=2, layouts=1)
    assert repo.get_last_pull_time("alice") == end
    row = repo.connection.execute("SELECT status, posts, layouts FROM war_layout_sync_history ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("success", 2, 1)


def test_global_sync_cursor_advances_only_after_success():
    repo = WarLayoutRepository(sqlite3.connect(":memory:"))
    repo.initialize()
    start = datetime(2026, 9, 6, 1, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 6, 2, 0, tzinfo=timezone.utc)
    repo.record_global_sync(window_start=start, window_end=end, status="failed", posts=3, error_message="timeout")
    assert repo.get_global_last_pull_time() is None
    repo.record_global_sync(window_start=start, window_end=end, status="success", posts=3, layouts=2)
    assert repo.get_global_last_pull_time() == end
    row = repo.connection.execute("SELECT author, status FROM war_layout_sync_history ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("*", "success")


def test_mass_send_status_is_recorded_for_every_item_in_the_draft():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    repo = WarLayoutRepository(db)
    repo.initialize()
    for fingerprint in ("f1", "f2"):
        repo.add_discovered(post_id=fingerprint, author="a", fingerprint=fingerprint, layout_url=f"https://link/{fingerprint}", image_url="https://img/x")
        repo.update_status(fingerprint, "mass_send_submitted", mass_send_msg_id="123", mass_send_status="SUBMITTED")
    assert repo.pending_mass_send_ids() == ["123"]
    repo.update_mass_send_result("123", "SEND_SUCCESS")
    rows = db.execute("SELECT status, mass_send_status FROM war_layout_items ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("mass_sent", "SEND_SUCCESS"), ("mass_sent", "SEND_SUCCESS")]
