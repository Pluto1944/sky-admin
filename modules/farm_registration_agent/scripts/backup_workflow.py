#!/usr/bin/env python3
"""Create and verify a private backup of the CFA workflow."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tarfile

from configuration import read_profile, ssh_command

CODEX_DIR = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
SKILL_DIR = Path(__file__).resolve().parents[1]
SERVER_FILES = (
    "modules/farm_system/external_results.py",
    "scripts/import_farm_external.py",
    "shared/db/farm_external_schema.py",
    "shared/db/migrations/versions/0004_farm_external_matches.py",
    "shared/db/migrations/versions/0005_farm_external_rounds.py",
    "tests/farm_system/test_external_results.py",
    "docs/farm/external-results.md",
)


def ssh(profile, command):
    return subprocess.check_output(ssh_command(profile, command), timeout=45)


def server_snapshot(profile):
    files = {}
    with tarfile.open(fileobj=io.BytesIO(ssh(profile, "tar -cf - -- " + shlex.join(SERVER_FILES)))) as tar:
        for member in tar.getmembers():
            if member.name not in SERVER_FILES or not member.isfile():
                raise ValueError(f"unexpected server archive entry {member.name}")
            files[member.name] = tar.extractfile(member).read()
    if set(files) != set(SERVER_FILES):
        raise ValueError("incomplete server import snapshot")
    files["BASE_REVISION"] = ssh(profile, "git rev-parse HEAD")
    files["shared-db.patch"] = ssh(profile, "git diff --binary HEAD -- shared/db/connection.py shared/db/schema.py")
    return {f"server/sky-admin/{name}": data for name, data in files.items()}


def scheduler_template(profile, profile_path, task_name):
    matches = []
    fields = {"id", "kind", "name", "prompt", "rrule", "status", "target_thread_id"}
    for path in (CODEX_DIR / "automations").glob("*/automation.toml"):
        values = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator, value = line.partition(" = ")
            if separator and key in fields:
                values[key] = json.loads(value)
        if values.get("name") == task_name:
            matches.append(values)
    if len(matches) != 1:
        raise ValueError("expected one CFA automation")
    task = matches[0]
    state_dir = profile["state_dir"]
    replacements = {
        str(profile_path): "{{PROFILE_PATH}}", str(state_dir): "{{STATE_DIR}}",
        str(SKILL_DIR): "{{SKILL_DIR}}", str(state_dir.parent): "{{WORKSPACE}}",
        task.pop("id"): "{{AUTOMATION_ID}}", task.pop("target_thread_id"): "{{THREAD_ID}}",
    }
    for value, placeholder in replacements.items():
        task["prompt"] = task["prompt"].replace(value, placeholder)
    return (json.dumps(task, ensure_ascii=False, indent=2) + "\n").encode()


def mac_snapshot(profile, profile_path, task_name):
    state_dir = profile["state_dir"]
    workspace = state_dir.parent
    files = {"automation/task.json": scheduler_template(profile, profile_path, task_name)}
    source_files = ("SKILL.md", "README.md", "profile.example.json", "scripts/configuration.py",
                    "scripts/round_plan.py", "scripts/report_round.py", "scripts/sync_results.py",
                    "scripts/backup_workflow.py")
    for name in source_files:
        files[f"skill/cfa-round-automation/{name}"] = (SKILL_DIR / name).read_bytes()
    names = ("latest-round.json", "schedule-queue.json", "sync-receipts.json", "announced-round.json")
    paths = [state_dir / name for name in names]
    for directory in ("rounds", "bzlm"):
        paths.extend(sorted((state_dir / directory).glob("GLOBAL*.json")))
    paths.extend(sorted(workspace.glob("CFA-互刷战绩-*.csv")))
    for path in paths:
        if path.is_file() and not path.is_symlink():
            files[f"workspace/{path.relative_to(workspace)}"] = path.read_bytes()
    return files


def backup(output, files):
    manifest = "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))
    files["MANIFEST.sha256"] = manifest.encode()
    fd = os.open(output, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "wb") as target, tarfile.open(fileobj=target, mode="w:gz") as tar:
            for name, data in sorted(files.items()):
                member = tarfile.TarInfo(name)
                member.size = len(data)
                member.mode = 0o600
                tar.addfile(member, io.BytesIO(data))
        with tarfile.open(output, "r:gz") as tar:
            if set(tar.getnames()) != set(files):
                raise ValueError("backup file list changed")
            for name, original in files.items():
                if tar.extractfile(name).read() != original:
                    raise ValueError(f"backup verification failed for {name}")
    except BaseException:
        output.unlink(missing_ok=True)
        raise
    digest = sha256(output.read_bytes()).hexdigest()
    checksum = output.with_name(output.name + ".sha256")
    checksum.write_text(f"{digest}  {output.name}\n")
    checksum.chmod(0o600)
    return checksum


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, required=True, help="private workflow profile")
    parser.add_argument("--task-name", default="CFA 赛程与登记", help="existing local automation name")
    parser.add_argument("--mac-only", action="store_true", help="omit the server code snapshot")
    args = parser.parse_args()
    profile_path = args.profile.expanduser().resolve()
    profile = read_profile(profile_path)
    snapshot = mac_snapshot(profile, profile_path, args.task_name)
    if not args.mac_only:
        snapshot.update(server_snapshot(profile))
    folder = profile["state_dir"] / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    output = folder / f"cfa-workflow-{stamp}.tar.gz"
    checksum = backup(output, snapshot)
    print(output)
    print(checksum)


if __name__ == "__main__":
    main()
