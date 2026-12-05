import json

from sqlalchemy.engine import URL

from scripts.fetch_cwl_data import (
    rebuild_period_from_connection,
    rebuild_period_from_raw,
)
from shared.db.connection import Database


def _insert_cwl_source(db):
    db.conn.execute(
        "INSERT INTO accounts (player_tag, account_name) VALUES (?, ?)",
        ("#P1", "甲"),
    )
    db.conn.execute(
        """INSERT INTO league_teams
           (period, team_index, team_alias, team_name, clan_tag, category,
            member_count, league_level)
           VALUES ('2026-10', 2, '二队', '自有二队', '#OWN', 'combat', 2, 'Champion I')"""
    )
    group = {
        "state": "ended",
        "rounds": [{"round": 1, "war_tags": ["#WAR1"]}],
    }
    war = {
        "status": "war_ended",
        "clan": {
            "tag": "#OWN",
            "members": [{
                "player_tag": "#P1", "name": "甲",
                "attacks": [{"defender_tag": "#E1", "stars": 3}],
            }],
        },
        "opponent": {
            "tag": "#ENEMY",
            "members": [{
                "player_tag": "#E1",
                "attacks": [{"defender_tag": "#P1", "stars": 3}],
            }],
        },
    }
    db.conn.execute(
        """INSERT INTO cwl_live_group_cache
           (period, clan_tag, team_index, team_alias, team_name, category,
            status, data_json, attempted_at)
           VALUES ('2026-10', '#OWN', 2, '二队', '自有二队', 'combat',
                   'ended', ?, '2026-10-08T00:00:00+00:00')""",
        (json.dumps(group),),
    )
    db.conn.execute(
        """INSERT INTO cwl_live_war_cache
           (war_tag, season, state, status, data_json, attempted_at)
           VALUES ('#WAR1', '2026-10', 'warEnded', 'war_ended', ?,
                   '2026-10-08T00:00:00+00:00')""",
        (json.dumps(war),),
    )
    db.conn.commit()


def test_period_rebuild_projects_complete_archives_and_preserves_old_result_if_incomplete(db):
    _insert_cwl_source(db)
    timestamp = "2026-10-08T00:05:00+00:00"

    with db.transaction(write=True) as connection:
        assert rebuild_period_from_connection(
            connection, "2026-10", rebuilt_at=timestamp
        ) == (1, 1, 0)

    group_row = db.conn.execute(
        "SELECT raw_status, raw_complete_at FROM cwl_live_group_cache"
    ).fetchone()
    assert tuple(group_row) == ("complete", timestamp)
    result = db.conn.execute(
        """SELECT player_tag, total_stars, attacks, offense_3stars,
                  defense_3stars, defense_total
           FROM league_results"""
    ).fetchone()
    assert tuple(result) == ("#P1", 3, 1, 1, 1, 1)

    db.conn.execute("DELETE FROM cwl_live_war_cache WHERE war_tag = '#WAR1'")
    db.conn.commit()
    with db.transaction(write=True) as connection:
        assert rebuild_period_from_connection(
            connection, "2026-10", rebuilt_at="2026-10-08T00:10:00+00:00"
        ) == (0, 0, 1)

    group_row = db.conn.execute(
        "SELECT raw_status, raw_complete_at FROM cwl_live_group_cache"
    ).fetchone()
    assert tuple(group_row) == ("incomplete", None)
    assert db.conn.execute("SELECT count(*) FROM league_results").fetchone()[0] == 1


def test_period_rebuild_command_uses_core_database_for_sqlite_file(tmp_path, monkeypatch):
    db_path = tmp_path / "cwl-rebuild.sqlite3"
    legacy_database = Database(str(db_path))
    legacy_database.init_schema()
    _insert_cwl_source(legacy_database)
    legacy_database.close()

    database_url = URL.create("sqlite+pysqlite", database=str(db_path))
    monkeypatch.setenv("DATABASE_URL", database_url.render_as_string())

    assert rebuild_period_from_raw("2026-10") == (1, 1, 0)

    verify = Database(str(db_path))
    try:
        result = verify.conn.execute(
            "SELECT player_tag, attacks FROM league_results"
        ).fetchone()
        assert tuple(result) == ("#P1", 1)
    finally:
        verify.close()
