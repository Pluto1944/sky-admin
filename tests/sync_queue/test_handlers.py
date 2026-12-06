import config
from modules.sync_queue.handlers import execute_resource_task
from scripts import scheduler
from shared.db.connection import Database
from shared.db.core import CoreDatabase


def test_current_war_handler_uses_worker_injected_core_session(tmp_path, monkeypatch):
    db_path = tmp_path / "handler-core.sqlite3"
    legacy = Database(str(db_path))
    legacy.init_schema()
    legacy.close()
    monkeypatch.setattr(config, "CLANS", [
        {"tag": "#OWN", "name": "自有部落", "category": "combat", "enabled": True},
    ])

    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    observed = {}

    def fake_run_current_wars(*, force, clans, db):
        observed["database"] = db
        observed["transaction_active"] = db.conn.in_transaction()
        observed["force"] = force
        observed["clans"] = clans
        return {"status": "success", "reason": "handled"}

    monkeypatch.setattr(scheduler, "_run_current_wars", fake_run_current_wars)
    try:
        with core.session() as session:
            result = execute_resource_task("current_war", "#own", db=session)
            assert not session.conn.in_transaction()

        assert result == {"status": "success", "reason": "handled"}
        assert observed["database"] is session
        assert observed["transaction_active"] is False
        assert observed["force"] is True
        assert observed["clans"] == [{
            "tag": "#OWN", "name": "自有部落", "category": "combat",
        }]
    finally:
        core.dispose()
