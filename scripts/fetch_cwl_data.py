"""从完整本地 CWL 原始档案重建 ``league_results`` 投影。

此脚本不访问 ClashKing 或其他聚合 API，也不导入只含汇总数字的 JSON。
``league_results`` 只能由 ``cwl_live_group_cache`` 与
``cwl_live_war_cache`` 中完整的官方逐场档案生成；历史资料应使用
``scripts/backfill_cwl_live.py`` 回填这些档案后再执行本脚本。

``--period`` 是 CWL 实际发生月，例如 ``2026-08``。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from typing import Any

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.config.env_loader import load_env  # noqa: E402

load_env()

from modules.coc_sync.cwl_live import group_war_tags  # noqa: E402
from modules.coc_sync.cwl_projection import (  # noqa: E402
    group_raw_status,
    rebuild_league_results,
)
from modules.coc_sync.official.mapper import normalize_tag  # noqa: E402
from shared.db.connection import Database  # noqa: E402
from shared.db.core import CoreDatabase, resolve_database_url  # noqa: E402
from shared.db.sql import execute_sql, row_to_dict  # noqa: E402


def rebuild_period_from_connection(
    connection: Any,
    period: str,
    *,
    rebuilt_at: str | None = None,
) -> tuple[int, int, int]:
    """从给定事务连接重建月度投影，不访问外部 API。

    返回 ``(完整分组数, 写入行数, 不完整分组数)``。不完整分组不会改写其
    既有投影，避免因短暂缺档把已验证的月度统计清空。连接和事务由调用方拥有，
    这里的读写 SQL 同时支持 SQLite 与 SQLAlchemy Core。
    """
    teams = [row_to_dict(row) for row in execute_sql(
        connection,
        """SELECT period, team_index, team_alias, team_name, clan_tag,
                  category, member_count, league_level
           FROM league_teams
           WHERE period = :period AND category IN ('combat', 'shell')
           ORDER BY team_index""",
        {"period": period},
    ).fetchall()]
    if not teams:
        return 0, 0, 0

    timestamp = rebuilt_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    complete = written = incomplete = 0
    for team in teams:
        clan_tag = normalize_tag(team.get("clan_tag"))
        row = execute_sql(
            connection,
            """SELECT data_json FROM cwl_live_group_cache
               WHERE period = :period AND clan_tag = :clan_tag""",
            {"period": period, "clan_tag": clan_tag},
        ).fetchone()
        group_row = row_to_dict(row)
        if not group_row or not group_row["data_json"]:
            incomplete += 1
            continue
        try:
            group = json.loads(group_row["data_json"])
        except (TypeError, json.JSONDecodeError):
            incomplete += 1
            continue

        tags = group_war_tags(group)
        wars: dict[str, dict] = {}
        if tags:
            tag_binds = {f"war_tag_{index}": tag for index, tag in enumerate(tags)}
            placeholders = ", ".join(f":{key}" for key in tag_binds)
            for war_row in execute_sql(
                connection,
                """SELECT war_tag, data_json FROM cwl_live_war_cache
                   WHERE war_tag IN (""" + placeholders + ")",
                tag_binds,
            ).fetchall():
                item = row_to_dict(war_row)
                try:
                    wars[normalize_tag(item["war_tag"])] = json.loads(
                        item["data_json"] or "{}"
                    )
                except (TypeError, json.JSONDecodeError):
                    continue

        status = group_raw_status(group, wars)
        execute_sql(
            connection,
            """UPDATE cwl_live_group_cache
               SET raw_status = :raw_status,
                   raw_complete_at = CASE WHEN :complete_status = 'complete'
                                          THEN :raw_complete_at ELSE NULL END
               WHERE period = :period AND clan_tag = :clan_tag""",
            {
                "raw_status": status,
                "complete_status": status,
                "raw_complete_at": timestamp,
                "period": period,
                "clan_tag": clan_tag,
            },
        )
        if status != "complete":
            incomplete += 1
            continue
        complete += 1
        rows, _skipped = rebuild_league_results(
            connection, group, wars, team, rebuilt_at=timestamp
        )
        written += rows
    return complete, written, incomplete


def rebuild_period_from_raw(period: str) -> tuple[int, int, int]:
    """从本地完整 CWL 档案重建一个月投影，支持配置的 SQLite 或 PostgreSQL。

    PostgreSQL 必须已由部署流程提前应用 Alembic schema；SQLite 仍通过现存
    ``Database.init_schema`` 完成兼容期 schema bootstrap。该手动命令不访问外部 API。
    """
    database_url = resolve_database_url()
    is_sqlite = database_url.get_backend_name() == "sqlite"

    # SQLite 的 :memory: 不能被 sqlite3 与 SQLAlchemy 两套连接共享；保留原始
    # Database 实现专供该开发/测试模式，文件库则由 CoreDatabase 执行同一用例。
    if is_sqlite and database_url.database in {None, "", ":memory:"}:
        legacy_database = Database(":memory:")
        try:
            legacy_database.init_schema()
            with legacy_database.transaction(write=True) as connection:
                return rebuild_period_from_connection(connection, period)
        finally:
            legacy_database.close()

    if is_sqlite:
        bootstrap = Database(str(database_url.database))
        try:
            bootstrap.init_schema()
        finally:
            bootstrap.close()

    database = CoreDatabase(database_url)
    try:
        with database.transaction(write=True) as connection:
            return rebuild_period_from_connection(connection, period)
    finally:
        database.dispose()


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="从完整本地 CWL 档案重建 league_results 表")
    parser.add_argument("--period", required=True, help="CWL 月份（实际发生月），如 2026-08")
    args = parser.parse_args()

    complete, written, incomplete = rebuild_period_from_raw(args.period)
    if complete == 0:
        print("没有完整 CWL 原始档案；请先使用 backfill_cwl_live.py 完成逐场回填。")
        return 1
    if incomplete:
        print(f"{incomplete} 支队伍档案不完整，未生成其投影。")
        return 1
    print(f"已从 {complete} 个完整分组重建 {written} 条 league_results（period={args.period}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
