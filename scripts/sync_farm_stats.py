#!/usr/bin/env python3
"""旧互刷统计命令的兼容入口；实际同步统一委托给 Scheduler。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="同步互刷部落统计到数据库")
    parser.add_argument("--loop", action="store_true", help="已退役；请使用常驻 Scheduler 服务")
    parser.add_argument("--interval", type=int, default=30, help="旧参数，当前单次刷新不使用")
    args = parser.parse_args()
    if args.loop:
        print(
            "--loop 已退役，避免启动重复调度器；请使用 scripts/scheduler.py 常驻服务。",
            file=sys.stderr,
        )
        return 2
    if args.interval != 30:
        print("--interval 已退役；单次刷新间隔由 Scheduler 配置管理。", file=sys.stderr)
        return 2

    from shared.config.env_loader import load_env

    load_env()
    from scripts.scheduler import cmd_once

    print("兼容入口：本次刷新由 Scheduler 统一数据库会话执行。")
    cmd_once("farm_stats", False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
