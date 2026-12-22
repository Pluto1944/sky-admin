"""Persist and list external match facts independently of farm settlement."""
from __future__ import annotations

from datetime import date, datetime, timezone
import re

from modules.coc_sync.official.mapper import normalize_tag, tag_comparison_key
from shared.db.sql import execute_sql, row_to_dict, transaction_scope


_TAGS = re.compile(r"#[A-Z0-9]{2,15}")
_CATEGORIES = {"Internal": "internal", "Alliance": "alliance", "External": "external"}
_COLUMNS = (
    "source", "source_round", "round_key", "record_kind", "clan_a_tag",
    "clan_a_name", "clan_b_tag", "clan_b_name", "source_type",
    "match_category", "result", "winner_tag", "round_time", "actual_start_at",
    "registered_at", "source_url", "note",
)
_KEY = ("source", "source_round", "record_kind", "clan_a_tag", "clan_b_tag")
_BY_KEY = " AND ".join(f"{field}=:{field}" for field in _KEY)
_UPDATES = tuple(field for field in _COLUMNS if field not in _KEY)
_INSERT = (
    f"INSERT INTO farm_external_matches ({', '.join(_COLUMNS)}) "
    f"VALUES ({', '.join(':' + col for col in _COLUMNS)}) "
    f"ON CONFLICT ({', '.join(_KEY)}) DO UPDATE SET "
    + ", ".join(f"{field}=excluded.{field}" for field in _UPDATES)
)
_UPSERT_ROUND = """
INSERT INTO farm_external_rounds (round_key, round_time, observed_at, source_url)
VALUES (:round_key, :round_time, :observed_at, :source_url)
ON CONFLICT (round_key) DO UPDATE SET
    round_time = excluded.round_time,
    observed_at = excluded.observed_at,
    source_url = COALESCE(excluded.source_url, farm_external_rounds.source_url)
WHERE excluded.observed_at > farm_external_rounds.observed_at
"""


def _round_key(value: str) -> str:
    if not re.fullmatch(r"GLOBAL[0-9]{8}", value):
        raise ValueError("invalid report round")
    date.fromisoformat(f"{value[6:10]}-{value[10:12]}-{value[12:14]}")
    return value


def _round_date(round_key: str | None, round_time: str | None = None) -> str | None:
    """Return a date-only value for alliance-visible results."""
    if round_key and re.fullmatch(r"GLOBAL[0-9]{8}", str(round_key)):
        value = str(round_key)[6:]
        try:
            return date.fromisoformat(
                f"{value[:4]}-{value[4:6]}-{value[6:8]}"
            ).isoformat()
        except ValueError:
            pass
    if round_time:
        try:
            return datetime.fromisoformat(str(round_time).replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            return None
    return None


def _timestamp(value: str | None) -> str | None:
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("timestamp must include an offset")
    return stamp.isoformat(timespec="seconds")


def _normalize(record: dict) -> dict:
    source = record["source"]
    source_round = record["source_round"]
    round_key = _round_key(record["round_key"])
    if source == "CFA":
        if source_round != round_key:
            raise ValueError("CFA source round must match report round")
    elif source != "BZLM" or not re.fullmatch(r"[1-9][0-9]*", source_round):
        raise ValueError("invalid external source or source round")

    clan_a, clan_b = sorted(record["clans"], key=lambda clan: clan["tag"])
    tags = {clan_a["tag"], clan_b["tag"]}
    if len(tags) != 2 or any(not _TAGS.fullmatch(tag) for tag in tags):
        raise ValueError("expected distinct clan tags")
    if not all(clan["name"].strip() for clan in (clan_a, clan_b)):
        raise ValueError("expected clan names")

    source_type = record["source_type"]
    winner = record.get("winner_tag")
    category = _CATEGORIES.get(source_type)
    kind = "match"
    if source_type in ("Award", "Penalty"):
        kind = source_type.lower()
        result = "adjustment"
    elif category == "external":
        result = "match_failed"
    elif category:
        result = "win_loss"
    else:
        raise ValueError("unknown external match type")
    if (winner is not None and winner not in tags) or (result == "win_loss" and winner is None):
        raise ValueError("invalid winner tag")
    return {
        "source": source, "source_round": source_round, "round_key": round_key,
        "record_kind": kind, "clan_a_tag": clan_a["tag"], "clan_a_name": clan_a["name"].strip(),
        "clan_b_tag": clan_b["tag"], "clan_b_name": clan_b["name"].strip(),
        "source_type": source_type, "match_category": category, "result": result,
        "winner_tag": winner, "round_time": _timestamp(record.get("round_time")),
        "actual_start_at": _timestamp(record.get("actual_start_at")),
        "registered_at": _timestamp(record.get("registered_at")),
        "source_url": record.get("source_url"), "note": record.get("note"),
    }


def _normalize_round(record: dict) -> dict:
    seen = datetime.fromisoformat(record["observed_at"])
    if seen.utcoffset() is None:
        raise ValueError("round observation must include an offset")
    round_time = _timestamp(record["round_time"])
    if not round_time:
        raise ValueError("expected round time")
    return {
        "round_key": _round_key(record["round_key"]),
        "round_time": round_time,
        "observed_at": seen.astimezone(timezone.utc).isoformat(timespec="microseconds"),
        "source_url": record.get("source_url"),
    }


def import_external_results(conn, payload: dict) -> dict:
    if payload.get("version") != 1 or not isinstance(payload.get("matches"), list):
        raise ValueError("expected a version 1 match batch")
    scheduled = payload.get("rounds", [])
    if not isinstance(scheduled, list):
        raise ValueError("expected a list of round schedules")
    rows = [_normalize(record) for record in payload["matches"]]
    rounds = [_normalize_round(record) for record in scheduled]
    stats = dict.fromkeys(("inserted", "updated", "unchanged"), 0)
    with transaction_scope(conn):
        if rounds:
            written = sum(execute_sql(conn, _UPSERT_ROUND, row).rowcount for row in rounds)
            stats["rounds"] = {"written": written, "unchanged": len(rounds) - written}
        for row in rows:
            keys = {key: row[key] for key in _KEY}
            original = row_to_dict(execute_sql(
                conn, f"SELECT * FROM farm_external_matches WHERE {_BY_KEY}", keys,
            ).fetchone())
            if original is not None:
                for field in ("round_time", "actual_start_at", "registered_at", "source_url", "note"):
                    if row[field] is None:
                        row[field] = original[field]
                if row == original:
                    stats["unchanged"] += 1
                    continue
            execute_sql(conn, _INSERT, row)
            stats["updated" if original is not None else "inserted"] += 1
    return stats


def list_external_results(conn, *, round_key=None, source=None, include_adjustments=False,
                          limit=100, offset=0) -> dict:
    conditions = []
    parameters = {}
    if round_key:
        conditions.append("round_key = :round_key")
        parameters["round_key"] = round_key
    if source:
        conditions.append("source = :source")
        parameters["source"] = source
    if not include_adjustments:
        conditions.append("record_kind = 'match'")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    table = "farm_external_matches" + where
    total = execute_sql(conn, f"SELECT COUNT(*) FROM {table}", parameters).fetchone()[0]
    rows = execute_sql(
        conn,
        f"""SELECT * FROM {table}
            ORDER BY round_key DESC, source, registered_at DESC, source_round,
                     clan_a_tag, clan_b_tag, record_kind
            LIMIT :limit OFFSET :offset""",
        {**parameters, "limit": limit, "offset": offset},
    ).fetchall()
    return {"items": [row_to_dict(row) for row in rows], "total": total,
            "limit": limit, "offset": offset}


def list_external_results_for_clans(
    conn, clans, *, round_key=None, limit=50, offset=0,
) -> dict:
    """List registered match results from the perspective of subscribed farm clans.

    The caller supplies its already-authorized alliance clan scope. A match involving
    two farm clans in that scope appears once for each clan, so each row's outcome is
    always from that clan's perspective. Settlement adjustments are intentionally
    excluded.
    """
    farm_clans = {}
    for clan in clans:
        if clan.get("category") != "farm":
            continue
        tag = normalize_tag(clan.get("clan_tag") or clan.get("tag"))
        key = tag_comparison_key(tag)
        if not key:
            continue
        farm_clans.setdefault(key, {
            "clan_tag": tag,
            "clan_name": str(clan.get("clan_name") or clan.get("name") or tag),
        })

    if not farm_clans:
        return {"items": [], "total": 0, "limit": limit, "offset": offset,
                "has_more": False, "rounds": [], "current_round_key": None,
                "selected_round_key": None}

    binds = {f"clan_tag_{index}": tag for index, tag in enumerate(farm_clans)}
    placeholders = ", ".join(f":{key}" for key in binds)
    tag_a_match = "REPLACE(UPPER(m.clan_a_tag), 'O', '0')"
    tag_b_match = "REPLACE(UPPER(m.clan_b_tag), 'O', '0')"
    select_columns = """m.source, m.source_round, m.round_key, m.record_kind,
                        m.clan_a_tag, m.clan_a_name, m.clan_b_tag, m.clan_b_name,
                        m.source_type, m.match_category, m.result, m.winner_tag,
                        COALESCE(r.round_time, m.round_time) AS round_time,
                        m.actual_start_at, m.registered_at"""
    from_clause = """FROM farm_external_matches AS m
                     LEFT JOIN farm_external_rounds AS r ON r.round_key = m.round_key"""
    scoped_rows = f"""SELECT {select_columns}, 'a' AS own_side,
                              {tag_a_match} AS own_tag_key {from_clause}
                       WHERE m.record_kind = 'match' AND {tag_a_match} IN ({placeholders})
                       UNION ALL
                       SELECT {select_columns}, 'b' AS own_side,
                              {tag_b_match} AS own_tag_key {from_clause}
                       WHERE m.record_kind = 'match' AND {tag_b_match} IN ({placeholders})"""

    # `clans` comes from the authorized alliance context, already ordered by
    # alliance_clans.sort_order. Keep each round grouped in that same order
    # before applying the stable within-clan ordering and SQL pagination.
    clan_order = "CASE own_tag_key " + " ".join(
        f"WHEN :clan_tag_{index} THEN {index}"
        for index, _ in enumerate(farm_clans)
    ) + " ELSE 999999 END"

    round_rows = execute_sql(
        conn,
        f"""SELECT round_key, MAX(round_time) AS round_time, COUNT(*) AS total
            FROM ({scoped_rows}) AS scoped_matches
            GROUP BY round_key""",
        binds,
    ).fetchall()
    rounds_by_key = {}
    for raw_row in round_rows:
        row = row_to_dict(raw_row) or {}
        rounds_by_key[row["round_key"]] = {
            "round_key": row["round_key"],
            "round_date": _round_date(row["round_key"], row["round_time"]),
            "round_time": row["round_time"],
            "total": int(row["total"]),
        }

    # The schedule is recorded before results are uploaded. Include the newest
    # scheduled round even when this alliance has not registered any matches in
    # it yet, so the selector can still open on the actual current round.
    latest_schedule = row_to_dict(execute_sql(
        conn,
        "SELECT round_key, round_time FROM farm_external_rounds ORDER BY round_key DESC LIMIT 1",
    ).fetchone())
    if latest_schedule:
        scheduled_key = latest_schedule["round_key"]
        rounds_by_key.setdefault(scheduled_key, {
            "round_key": scheduled_key,
            "round_date": _round_date(scheduled_key, latest_schedule["round_time"]),
            "round_time": latest_schedule["round_time"],
            "total": 0,
        })

    rounds = [rounds_by_key[key] for key in sorted(rounds_by_key, reverse=True)]
    current_round_key = rounds[0]["round_key"] if rounds else None
    selected_round_key = round_key if round_key in rounds_by_key else current_round_key
    total = rounds_by_key[selected_round_key]["total"] if selected_round_key else 0
    selected_rows = (
        f"SELECT * FROM ({scoped_rows}) AS scoped_matches "
        "WHERE round_key = :selected_round_key"
        if selected_round_key else
        f"SELECT * FROM ({scoped_rows}) AS scoped_matches WHERE 1 = 0"
    )
    rows = execute_sql(
        conn,
        f"""{selected_rows}
            ORDER BY {clan_order}, registered_at DESC, source, source_round,
                     clan_a_tag, clan_b_tag, own_side
            LIMIT :limit OFFSET :offset""",
        {**binds, "selected_round_key": selected_round_key,
         "limit": limit, "offset": offset},
    ).fetchall()

    items = []
    category_labels = {"internal": "内部", "alliance": "同盟", "external": "外部"}
    for raw_row in rows:
        record = row_to_dict(raw_row) or {}
        side = record["own_side"]
        other_side = "b" if side == "a" else "a"
        own_tag = record[f"clan_{side}_tag"]
        own_key = tag_comparison_key(own_tag)
        current_clan = farm_clans.get(own_key)
        if current_clan is None:
            continue

        if record["result"] == "match_failed":
            outcome = "failed"
        else:
            outcome = (
                "win"
                if tag_comparison_key(record.get("winner_tag")) == own_key
                else "loss"
            )
        match_category = record.get("match_category")
        items.append({
            "id": ":".join((
                str(record["source"]), str(record["source_round"]),
                str(record["clan_a_tag"]), str(record["clan_b_tag"]),
                str(current_clan["clan_tag"]),
            )),
            # The current alliance name identifies the camp in the list; the
            # names below preserve what was recorded for that match.
            "clan_name": current_clan["clan_name"],
            "clan_tag": current_clan["clan_tag"],
            "our_clan_name": record[f"clan_{side}_name"],
            "our_clan_tag": own_tag,
            "opponent_clan_name": record[f"clan_{other_side}_name"],
            "opponent_clan_tag": record[f"clan_{other_side}_tag"],
            "match_category": match_category,
            "match_category_label": category_labels.get(match_category, "未知"),
            "source_type": record["source_type"],
            "outcome": outcome,
            "source": record["source"],
            "source_round": record["source_round"],
            "round_key": record["round_key"],
            "round_date": _round_date(record["round_key"], record["round_time"]),
            "round_time": record["round_time"],
            "actual_start_at": record["actual_start_at"],
            "registered_at": record["registered_at"],
        })

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "has_more": offset + len(items) < total,
        "rounds": rounds,
        "current_round_key": current_round_key,
        "selected_round_key": selected_round_key,
    }


def list_external_round_schedules(conn, *, limit=100, now: datetime | None = None) -> dict:
    """List CFA and BZLM schedule times grouped by the shared report round.

    CFA's separately observed schedule table is authoritative when available.
    BZLM has no equivalent schedule table, so its round time is shown only when
    imported match facts include one. Missing times are deliberately not inferred.
    """
    rounds_by_key = {}

    def ensure_round(round_key):
        return rounds_by_key.setdefault(round_key, {
            "round_key": round_key,
            "sources": {"CFA": [], "BZLM": []},
        })

    schedule_rows = execute_sql(
        conn,
        """SELECT round_key, round_time FROM farm_external_rounds
           ORDER BY round_key DESC""",
    ).fetchall()
    cfa_round_keys = set()
    for raw_row in schedule_rows:
        row = row_to_dict(raw_row) or {}
        round_key = row["round_key"]
        cfa_round_keys.add(round_key)
        ensure_round(round_key)["sources"]["CFA"] = [{
            "source_round": round_key,
            "round_time": row["round_time"],
        }]

    match_rows = execute_sql(
        conn,
        """SELECT source, source_round, round_key, MAX(round_time) AS round_time
           FROM farm_external_matches
           WHERE source IN ('CFA', 'BZLM') AND record_kind = 'match'
           GROUP BY source, source_round, round_key
           ORDER BY round_key DESC, source, source_round""",
    ).fetchall()
    for raw_row in match_rows:
        row = row_to_dict(raw_row) or {}
        source = row["source"]
        round_key = row["round_key"]
        # A schedule announced by CFA is newer and more authoritative than a
        # time copied onto an individual result row.
        if source == "CFA" and round_key in cfa_round_keys:
            continue
        ensure_round(round_key)["sources"][source].append({
            "source_round": row["source_round"],
            "round_time": row["round_time"],
        })

    upcoming = []
    reference_time = now or datetime.now(timezone.utc)
    if reference_time.utcoffset() is None:
        raise ValueError("current time must include a timezone")
    for round_item in rounds_by_key.values():
        for source, schedules in round_item["sources"].items():
            for schedule in schedules:
                value = schedule.get("round_time")
                if not value:
                    continue
                try:
                    start_time = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                except ValueError:
                    continue
                if start_time.utcoffset() is not None and start_time > reference_time:
                    upcoming.append((
                        start_time.astimezone(timezone.utc),
                        round_item["round_key"],
                        source,
                        str(schedule["source_round"]),
                        schedule,
                    ))

    next_schedule = None
    if upcoming:
        _, round_key, source, _, schedule = min(
            upcoming, key=lambda item: (item[0], item[1], item[2], item[3]),
        )
        next_schedule = {
            "round_key": round_key,
            "source": source,
            "source_round": schedule["source_round"],
            "round_time": schedule["round_time"],
        }

    ordered = [rounds_by_key[key] for key in sorted(rounds_by_key, reverse=True)]
    latest_round_key = ordered[0]["round_key"] if ordered else None
    round_limit = max(1, int(limit))
    ordered = ordered[:round_limit]
    if next_schedule and not any(
        item["round_key"] == next_schedule["round_key"] for item in ordered
    ):
        next_round = rounds_by_key.get(next_schedule["round_key"])
        if next_round is not None:
            ordered = ordered[:max(0, round_limit - 1)] + [next_round]
            ordered.sort(key=lambda item: item["round_key"], reverse=True)
    return {
        "rounds": ordered,
        "current_round_key": latest_round_key,
        "next_round_key": next_schedule["round_key"] if next_schedule else None,
        "next_schedule": next_schedule,
    }
