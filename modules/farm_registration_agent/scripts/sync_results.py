#!/usr/bin/env python3
"""Send CFA round times and verified CFA/BZLM results to sky-admin."""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import subprocess
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from configuration import read_profile, ssh_command

SHANGHAI = ZoneInfo("Asia/Shanghai")


def site_time(value):
    if not value:
        return None
    return datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=SHANGHAI).isoformat()


def cfa_match(round_id, kind, winner, loser, registered_at, source_url, round_time=None):
    return {
        "source": "CFA", "source_round": round_id, "round_key": round_id,
        "source_type": kind, "clans": [winner, loser], "winner_tag": winner["tag"],
        "round_time": site_time(round_time), "registered_at": site_time(registered_at),
        "source_url": source_url or None,
    }


def historical_matches(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        for entry in csv.DictReader(source):
            yield cfa_match(
                entry["轮次"], entry["CFA类型"],
                {"tag": entry["Win部落标签"], "name": entry["CFA标记Win部落"]},
                {"tag": entry["Lose部落标签"], "name": entry["CFA标记Lose部落"]},
                entry["登记时间"], entry["来源战绩页"],
            )


def verified_matches(state):
    for tag, result in state.get("results", {}).items():
        side = result.get("cfa_side")
        if side not in ("Win", "Lose"):
            raise ValueError(f"missing verified CFA side for {tag}")
        winner = {"tag": tag, "name": result["clan"]}
        loser = {"tag": result["opponent_tag"], "name": result["opponent"]}
        if side == "Lose":
            winner, loser = loser, winner
        yield cfa_match(
            state["round"], result["type"], winner, loser,
            result["registered_at"], result["track_url"], state["round_time"],
        )


def record_key(record):
    tags = sorted(clan["tag"] for clan in record["clans"])
    kind = record["source_type"]
    event = kind if kind in ("Award", "Penalty") else "Match"
    return (record["source"], record["source_round"], event, *tags)


def create_batch(round_path, directory, history=None):
    records = {}
    if history:
        records.update((record_key(row), row) for row in historical_matches(history))
    state = json.loads(round_path.read_text(encoding="utf-8"))
    for row in verified_matches(state):
        key = record_key(row)
        previous = records.get(key)
        if previous and (previous["winner_tag"], previous["source_type"]) != (
            row["winner_tag"], row["source_type"],
        ):
            raise ValueError(f"conflicting results for {key}")
        records[key] = row
    bzlm = directory / "bzlm" / f"{state['round']}.json"
    if bzlm.is_file():
        row = json.loads(bzlm.read_text(encoding="utf-8"))
        if row["round_key"] != state["round"]:
            raise ValueError("BZLM result belongs to a different round")
        records[record_key(row)] = row
    return {"version": 1, "matches": list(records.values())}


def upload(profile, batch):
    database = shlex.quote(profile["postgres_database"])
    command = (
        "source scripts/load_env.sh && exec venv/bin/python scripts/import_farm_external.py "
        f"--expect-postgres-database {database}"
    )
    result = subprocess.run(
        ssh_command(profile, command),
        input=batch, text=True, capture_output=True, check=True, timeout=90,
    )
    return json.loads(result.stdout)


def write_state(path, state):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as output:
        json.dump(state, output, ensure_ascii=False, indent=2)
    os.replace(output.name, path)


def sync_batches(profile, batches):
    receipts_path = profile["state_dir"] / "sync-receipts.json"
    receipts = json.loads(receipts_path.read_text()) if receipts_path.is_file() else {}
    transferred = {}
    for key, records in batches:
        batch = json.dumps(records, ensure_ascii=False, sort_keys=True)
        digest = sha256(batch.encode()).hexdigest()
        if receipts.get(key) == digest:
            continue
        transferred[key] = upload(profile, batch)
        receipts[key] = digest
        write_state(receipts_path, receipts)
    return transferred


def sync_pending(profile):
    directory = profile["state_dir"]

    def batches():
        for path in sorted((directory / "rounds").glob("GLOBAL*.json")):
            records = create_batch(path, directory)
            if records["matches"]:
                yield path.stem, records

    return sync_batches(profile, batches())


def sync_schedule(profile):
    directory = profile["state_dir"]
    queue_path = directory / "schedule-queue.json"
    queue = json.loads(queue_path.read_text()) if queue_path.is_file() else {}
    latest_path = directory / "latest-round.json"
    if latest_path.is_file():
        observed = json.loads(latest_path.read_text())
        key = observed["round"]
        schedule = {
            "round_key": key,
            "round_time": site_time(observed["round_time"]),
            "source_url": observed.get("source"),
        }
        current = queue.get(key, {})
        if any(current.get(field) != value for field, value in schedule.items()):
            schedule["observed_at"] = observed.get("observed_at") or datetime.now(timezone.utc).isoformat()
            queue[key] = schedule
            write_state(queue_path, queue)
    return sync_batches(
        profile,
        ((f"schedule:{key}", {"version": 1, "matches": [], "rounds": [row]})
         for key, row in sorted(queue.items(), reverse=True)),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="private workflow profile")
    parser.add_argument("round_state", type=Path, nargs="?", help="verified round state JSON")
    parser.add_argument("--history", type=Path, help="optional historical CFA CSV for backfill")
    parser.add_argument("--payload-only", action="store_true", help="write JSON without uploading")
    sync = parser.add_mutually_exclusive_group()
    sync.add_argument("--sync-pending", action="store_true", help="upload changed match results")
    sync.add_argument("--sync-schedule", action="store_true", help="publish confirmed round times")
    args = parser.parse_args()
    profile = read_profile(args.profile)
    if args.sync_pending or args.sync_schedule:
        if args.round_state or args.history or args.payload_only:
            parser.error("sync options cannot be combined with other input options")
        print(json.dumps(sync_pending(profile) if args.sync_pending else sync_schedule(profile)))
        return
    if not args.round_state:
        parser.error("round_state is required unless --sync-pending is set")
    batch = json.dumps(create_batch(args.round_state, profile["state_dir"], args.history), ensure_ascii=False)
    print(batch if args.payload_only else json.dumps(upload(profile, batch)))


if __name__ == "__main__":
    main()
