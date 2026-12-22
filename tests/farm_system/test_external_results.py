from copy import deepcopy
from datetime import datetime

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from api_server.deps import get_core_db
from api_server.farm_system_auth import require_farm_account
from api_server.farm_system_routes import require_farm_manager, router, external_schedules
from modules.farm_system.external_results import (
    import_external_results,
    list_external_results,
    list_external_results_for_clans,
    list_external_round_schedules,
)
from shared.db.core import CoreDatabase
from shared.db.farm_external_schema import FARM_EXTERNAL_DDL, FARM_EXTERNAL_ROUND_DDL


def make_match(**overrides):
    return {
        "source": "CFA", "source_round": "GLOBAL20261220", "round_key": "GLOBAL20261220",
        "clans": [{"tag": "#U89", "name": "二营"}, {"tag": "#9V9", "name": "六营"}],
        "source_type": "Internal", "winner_tag": "#9V9", **overrides,
    }


def test_pair_key_is_independent_of_clan_order(db):
    match = make_match(round_time="2026-12-20T18:05:00+08:00")
    batch = {"version": 1, "matches": [match]}
    assert import_external_results(db.conn, batch)["inserted"] == 1
    reordered = deepcopy(match)
    reordered["clans"].reverse()
    del reordered["round_time"]
    assert import_external_results(db.conn, {"version": 1, "matches": [reordered]})["unchanged"] == 1
    result = list_external_results(db.conn, round_key="GLOBAL20261220")
    assert result["total"] == 1
    assert result["items"][0]["winner_tag"] == "#9V9"
    assert result["items"][0]["round_time"] == "2026-12-20T18:05:00+08:00"
    assert db.conn.execute("SELECT COUNT(*) FROM farm_score_ledger").fetchone()[0] == 0


def test_invalid_batch_is_atomic_and_adjustments_are_filtered(db):
    match = make_match()
    invalid = make_match(winner_tag="#BAD")
    with pytest.raises(ValueError, match="winner tag"):
        import_external_results(db.conn, {"version": 1, "matches": [match, invalid]})
    assert list_external_results(db.conn)["total"] == 0
    external = make_match(source="BZLM", source_round="1883", source_type="External", winner_tag=None)
    import_external_results(db.conn, {"version": 1, "matches": [
        match, make_match(source_type="Award"), external,
    ]})
    assert list_external_results(db.conn)["total"] == 2
    assert list_external_results(db.conn, include_adjustments=True)["total"] == 3
    result = list_external_results(db.conn, source="BZLM")
    assert result["items"][0]["result"] == "match_failed"
    assert result["items"][0]["winner_tag"] is None


def test_query_requires_manager(db, monkeypatch):
    monkeypatch.setenv("FARM_SYSTEM_ENABLED", "true")
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_core_db] = lambda: db
    path = "/api/farm-system/admin/external-matches"
    client = TestClient(app)
    assert client.get(path).status_code == 401
    app.dependency_overrides[require_farm_account] = lambda: {"role": "member"}
    assert client.get(path).status_code == 403
    app.dependency_overrides[require_farm_account] = lambda: {"role": "admin"}
    import_external_results(db.conn, {"version": 1, "matches": [make_match()]})
    response = client.get(path, params={"round_key": "GLOBAL20261220", "limit": 1})
    assert response.status_code == 200
    assert response.json()["items"][0]["source_round"] == "GLOBAL20261220"


def test_round_schedule_can_precede_results_and_retries_are_ordered(db):
    announced = {
        "round_key": "GLOBAL20261222",
        "round_time": "2026-12-22T18:05:00+08:00",
        "observed_at": "2026-12-22T06:05:00+00:00",
        "source_url": "https://cfa.orgvoid.top/",
    }

    def write_schedule(row):
        return import_external_results(db.conn, {"version": 1, "matches": [], "rounds": [row]})

    assert write_schedule(announced)["rounds"] == {"written": 1, "unchanged": 0}
    assert list_external_results(db.conn)["total"] == 0
    revised = {**announced, "round_time": "2026-12-22T18:35:00+08:00",
               "observed_at": "2026-12-22T07:05:00+00:00"}
    assert write_schedule(revised)["rounds"]["written"] == 1
    assert write_schedule(revised)["rounds"]["unchanged"] == 1
    assert write_schedule(announced)["rounds"]["unchanged"] == 1
    assert db.conn.execute("SELECT round_key, round_time FROM farm_external_rounds").fetchone()[
        "round_time"
    ] == revised["round_time"]


def test_external_round_schedules_group_cfa_and_bzl_round_times(db):
    cfa_time = "2026-12-22T18:05:00+08:00"
    bzl_time = "2026-12-22T19:00:00+08:00"
    import_external_results(db.conn, {
        "version": 1,
        "matches": [
            make_match(
                source_round="GLOBAL20261222", round_key="GLOBAL20261222",
                round_time=cfa_time,
            ),
            make_match(
                source="BZLM", source_round="1883", round_key="GLOBAL20261222",
                round_time=bzl_time,
            ),
        ],
        "rounds": [
            {
                "round_key": "GLOBAL20261222",
                "round_time": cfa_time,
                "observed_at": "2026-12-22T08:00:00+00:00",
            },
            {
                "round_key": "GLOBAL20261223",
                "round_time": "2026-12-23T18:05:00+08:00",
                "observed_at": "2026-12-22T09:00:00+00:00",
            },
        ],
    })

    result = list_external_round_schedules(
        db.conn, now=datetime.fromisoformat("2026-12-22T17:00:00+08:00"),
    )

    assert result["current_round_key"] == "GLOBAL20261223"
    assert result["next_round_key"] == "GLOBAL20261222"
    assert result["next_schedule"] == {
        "round_key": "GLOBAL20261222",
        "source": "CFA",
        "source_round": "GLOBAL20261222",
        "round_time": cfa_time,
    }
    assert result["rounds"][0]["round_key"] == "GLOBAL20261223"
    next_round = next(item for item in result["rounds"] if item["round_key"] == "GLOBAL20261222")
    assert next_round["sources"] == {
        "CFA": [{"source_round": "GLOBAL20261222", "round_time": cfa_time}],
        "BZLM": [{"source_round": "1883", "round_time": bzl_time}],
    }


def test_external_round_schedules_do_not_infer_missing_bzl_time(db):
    import_external_results(db.conn, {
        "version": 1,
        "matches": [make_match(source="BZLM", source_round="1883")],
    })

    result = list_external_round_schedules(db.conn)

    assert result["rounds"][0]["sources"]["BZLM"] == [
        {"source_round": "1883", "round_time": None},
    ]
    assert result["next_schedule"] is None


def test_external_schedules_require_a_logged_in_farm_manager(db):
    with pytest.raises(HTTPException) as error:
        require_farm_manager({"role": "member"})
    assert error.value.status_code == 403

    import_external_results(db.conn, {
        "version": 1,
        "matches": [],
        "rounds": [{
            "round_key": "GLOBAL20261223",
            "round_time": "2026-12-23T18:05:00+08:00",
            "observed_at": "2026-12-22T08:00:00+00:00",
        }],
    })
    response = external_schedules(account={"role": "admin"}, db=db)

    assert response["rounds"][0]["sources"]["CFA"][0]["round_time"] == "2026-12-23T18:05:00+08:00"


def test_list_external_results_for_clans_accepts_sqlalchemy_rows():
    database = CoreDatabase("sqlite+pysqlite:///:memory:")
    try:
        with database.engine.begin() as conn:
            for statement in FARM_EXTERNAL_DDL:
                conn.exec_driver_sql(statement)
            conn.exec_driver_sql(FARM_EXTERNAL_ROUND_DDL)

        with database.connect() as conn:
            import_external_results(conn, {"version": 1, "matches": [make_match()]})
            result = list_external_results_for_clans(conn, [{
                "clan_tag": "#U89", "clan_name": "二营", "category": "farm",
            }])

        assert result["current_round_key"] == "GLOBAL20261220"
        assert result["rounds"] == [{
            "round_key": "GLOBAL20261220",
            "round_date": "2026-12-20",
            "round_time": None,
            "total": 1,
        }]
        assert [(item["clan_tag"], item["outcome"]) for item in result["items"]] == [
            ("#U89", "loss"),
        ]
    finally:
        database.dispose()
