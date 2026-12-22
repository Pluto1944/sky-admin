"""Read the private configuration shared by the Mac-side scripts."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re
import shlex


def read_profile(path: Path) -> dict:
    path = path.expanduser().resolve()
    profile = json.loads(path.read_text(encoding="utf-8"))
    state = Path(profile["state_dir"]).expanduser()
    profile["state_dir"] = state if state.is_absolute() else (path.parent / state).resolve()
    return profile


def ssh_command(profile: dict, command: str) -> list[str]:
    host = profile["ssh_target"]
    server_repo = profile["server_repo"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.@_-]*", host):
        raise ValueError("expected an SSH host alias or user@host")
    if not PurePosixPath(server_repo).is_absolute():
        raise ValueError("server_repo must be absolute")
    return [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
        "-o", "ForwardAgent=no", "-o", "StrictHostKeyChecking=yes",
        host, f"cd -- {shlex.quote(server_repo)} && {command}",
    ]
