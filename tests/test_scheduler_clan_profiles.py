import json

import modules.coc_sync.service as service_module
from scripts import scheduler
from scripts.scheduler import _sync_clan_profiles
from shared.db.connection import Database
from shared.db.core import CoreDatabase


class _ProfileService:
    def __init__(self, results):
        self.results = results

    def fetch_clan_profiles(self):
        return self.results


def _success(points=100):
    return {
        "status": "success",
        "data": {
            "clan_tag": "#AAA",
            "name": "一队",
            "category": "normal",
            "clan_points": points,
            "synced_at": "2026-10-01T01:00:00+00:00",
        },
        "error": None,
        "attempted_at": "2026-10-01T01:00:00+00:00",
    }


def test_sync_clan_profiles_writes_success_cache(db):
    stats = _sync_clan_profiles(db, _ProfileService([_success()]))

    row = db.conn.execute("SELECT * FROM clan_profile_cache WHERE clan_tag = '#AAA'").fetchone()
    assert stats == {"success": 1, "failed": 0}
    assert row["status"] == "success"
    assert json.loads(row["data_json"])["clan_points"] == 100
    assert row["error"] is None


def test_sync_clan_profiles_keeps_last_success_when_refresh_fails(db):
    _sync_clan_profiles(db, _ProfileService([_success(points=100)]))
    failed = {
        "status": "error",
        "clan_tag": "#AAA",
        "clan_name": "一队",
        "category": "normal",
        "data": None,
        "error": "temporary failure",
        "attempted_at": "2026-10-01T02:00:00+00:00",
    }

    stats = _sync_clan_profiles(db, _ProfileService([failed]))

    row = db.conn.execute("SELECT * FROM clan_profile_cache WHERE clan_tag = '#AAA'").fetchone()
    assert stats == {"success": 0, "failed": 1}
    assert row["status"] == "stale"
    assert json.loads(row["data_json"])["clan_points"] == 100
    assert row["updated_at"] == "2026-10-01T01:00:00+00:00"
    assert row["attempted_at"] == "2026-10-01T02:00:00+00:00"


def test_coc_sync_profile_job_uses_injected_core_session(tmp_path, monkeypatch):
    db_path = str(tmp_path / "coc-sync-profiles.sqlite3")
    legacy_db = Database(db_path)
    legacy_db.init_schema()
    legacy_db.close()
    core = CoreDatabase(f"sqlite+pysqlite:///{db_path}")
    session_ref = []

    class FakeService:
        def __init__(self, player_service):
            assert player_service is not None

        def fetch_clan_profiles(self, clans):
            assert not session_ref[0].conn.in_transaction()
            assert clans == [{"tag": "#AAA", "name": "一队"}]
            return [_success()]

    monkeypatch.setattr(service_module, "CocSyncService", FakeService)
    try:
        with core.session() as session:
            session_ref.append(session)
            result = scheduler._run_coc_sync(
                session,
                clans=[{"tag": "#AAA", "name": "一队"}],
                sync_members=False,
                sync_profiles=True,
            )
        assert result["status"] == "success"
        assert "部落资料 1/1" in result["reason"]

        verify = Database(db_path)
        row = verify.conn.execute(
            "SELECT status, data_json FROM clan_profile_cache WHERE clan_tag='#AAA'"
        ).fetchone()
        assert row["status"] == "success"
        assert json.loads(row["data_json"])["clan_points"] == 100
        verify.close()
    finally:
        core.dispose()
