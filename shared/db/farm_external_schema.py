"""Schema shared by SQLite bootstrap and the external-results migration."""

FARM_EXTERNAL_DDL = (
    """
    CREATE TABLE IF NOT EXISTS farm_external_matches (
        source TEXT NOT NULL CHECK(source IN ('CFA', 'BZLM')),
        source_round TEXT NOT NULL,
        round_key TEXT NOT NULL,
        record_kind TEXT NOT NULL CHECK(record_kind IN ('match', 'award', 'penalty')),
        clan_a_tag TEXT NOT NULL,
        clan_a_name TEXT NOT NULL,
        clan_b_tag TEXT NOT NULL,
        clan_b_name TEXT NOT NULL,
        source_type TEXT NOT NULL,
        match_category TEXT,
        result TEXT NOT NULL CHECK(result IN ('win_loss', 'match_failed', 'adjustment')),
        winner_tag TEXT,
        round_time TEXT,
        actual_start_at TEXT,
        registered_at TEXT,
        source_url TEXT,
        note TEXT,
        PRIMARY KEY(source, source_round, record_kind, clan_a_tag, clan_b_tag)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_farm_external_matches_round
    ON farm_external_matches(round_key DESC, source, registered_at DESC)
    """,
)

FARM_EXTERNAL_ROUND_DDL = """
CREATE TABLE IF NOT EXISTS farm_external_rounds (
    round_key TEXT PRIMARY KEY,
    round_time TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    source_url TEXT
)
"""
