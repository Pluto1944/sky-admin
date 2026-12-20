#!/usr/bin/env python3
"""周期数据刷新调度器（常驻 loop 进程）。

统一管理需要周期性执行的任务，状态落 `sync_jobs` 表：

    current_wars 全部自有部落当前战争（战斗日 2 分钟，准备日动态 30/2 分钟）
    cwl_live    当月 CWL 联赛组与逐场战争（战斗日 2 分钟，准备日按轮次限频）
    cwl_assembly 正式名单与各联赛部落集结检查（每月 1 日 14:00 至 3 日 16:00）
    farm_stats  互刷部落统计（每 30 分钟）
    farm_monitor 互刷场次部落监控（每分钟分批检查到期部落）
    coc_sync    COC 玩家档案（每 6 小时）
    cwl         CWL 联赛战绩（每天触发，day==12 才真正拉取）
    player_details 玩家详情（每天，赛季进攻与活动估算）
    member_combat_stats 成员战斗摘要窗口清理（每天）
    capital_raid_status 都城突袭开启状态（每10分钟检查，已开启部落自动停拉）
    capital_member_stats 都城成员贡献（每6小时检查业务窗口）
    clan_games_stats 竞赛贡献（每6小时检查业务窗口）
    sync_queue_plan M4 同步队列规划（按资源类型影子/live 灰度）
    war_layout  公众号阵型草稿生成（每天北京时间 09:00）

用法：
    python scripts/scheduler.py                      # loop 模式（生产，systemd 守护）
    python scripts/scheduler.py --once current_wars  # 手动刷新当前部落战缓存
    python scripts/scheduler.py --once cwl_live --force  # 手动刷新当月 CWL 实时缓存
    python scripts/scheduler.py --once cwl_assembly --force  # 手动重建当月名单快照并刷新集结
    python scripts/scheduler.py --once farm_stats    # 手动执行单个任务（调试）
    python scripts/scheduler.py --once all           # 手动执行全部任务
    python scripts/scheduler.py --once cwl --force   # --force 跳过 day==12 判断
    python scripts/scheduler.py --list               # 查看所有任务状态
    python scripts/scheduler.py --enable farm_stats  # 启用任务
    python scripts/scheduler.py --disable farm_stats # 停用任务
    python scripts/scheduler.py --set-interval farm_stats 60   # 调整间隔（分钟）

设计要点：
- 默认使用间隔模型；固定业务时刻使用 daily_at，不引入 cron。
- 失败也推进 next_run_at，避免失败任务每轮被高频重试。
- 单任务异常不影响其它任务与常驻进程。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

# 确保项目根目录在 sys.path（脚本可能从任意 cwd 启动）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.config.env_loader import load_env  # noqa: E402
load_env()

import config  # noqa: E402
from shared.db.connection import Database  # noqa: E402
from shared.db.core import CoreDatabase  # noqa: E402
from shared.observability import (  # noqa: E402
    capture_external_requests,
    finish_job_run,
    interrupt_running_job_runs,
    prune_observability_history,
    start_job_run,
)
from shared.runtime_identity import capture_runtime_identity  # noqa: E402
from shared.service_runtime import record_service_runtime, touch_service_runtime  # noqa: E402
from shared.db.core import validate_legacy_sqlite_target  # noqa: E402
from shared.db.sql import execute_sql, row_to_dict  # noqa: E402

POLL_SECONDS = 60  # 主循环轮询间隔（秒）
BUSINESS_TZ = ZoneInfo("Asia/Shanghai")
PLAYER_DETAIL_REQUEST_DELAY_SECONDS = max(
    0.0, float(os.getenv("COC_PLAYER_REQUEST_DELAY_SECONDS", "0.05"))
)
OBSERVABILITY_RETENTION_DAYS = max(
    1, int(os.getenv("OBSERVABILITY_RETENTION_DAYS", "30"))
)
SYNC_QUEUE_SHADOW_INTERVAL_MINUTES = max(
    1, int(os.getenv("SYNC_QUEUE_SHADOW_INTERVAL_MINUTES", "5"))
)
SYNC_QUEUE_PLAN_INTERVAL_MINUTES = max(
    1, int(os.getenv("SYNC_QUEUE_PLAN_INTERVAL_MINUTES", "1"))
)
_last_observability_prune_date: str | None = None


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ═══════════════════════════════════════════════════════════════════════
# 各任务 run 函数
# ═══════════════════════════════════════════════════════════════════════

@contextmanager
def _task_database(db=None):
    """Use the scheduler's database handle, or open a legacy handle for direct calls.

    Migrated tasks receive the scheduler-owned Unit of Work.  The fallback keeps the
    existing direct/manual invocation behavior while the remaining scheduler jobs are
    still being ported.
    """
    if db is not None:
        yield db
        return
    validate_legacy_sqlite_target(config.DB_PATH, component="Scheduler 任务")
    owned = Database(config.DB_PATH)
    try:
        yield owned
    finally:
        owned.close()


def _run_farm_stats(db=None) -> dict:
    """拉取所有互刷部落统计，写入 farm_stats 表。"""
    farm_clans = config.get_farm_clans()
    if not farm_clans:
        return {"status": "skipped", "reason": "没有配置互刷部落"}

    from modules.coc_sync.clashking.farm_stats import get_all_farm_stats

    stats_list = get_all_farm_stats(farm_clans, delay=0.3)
    ts = now_iso()
    success = 0
    with _task_database(db) as active_db:
        with active_db.transaction():
            for stats in stats_list:
                execute_sql(
                    active_db.conn,
                    """INSERT INTO farm_stats
                       (clan_tag, clan_name, category, member_count, stats_json, updated_at)
                       VALUES (:clan_tag, :clan_name, :category, :member_count,
                               :stats_json, :updated_at)
                       ON CONFLICT(clan_tag) DO UPDATE SET
                           clan_name=excluded.clan_name,
                           category=excluded.category,
                           member_count=excluded.member_count,
                           stats_json=excluded.stats_json,
                           updated_at=excluded.updated_at""",
                    {
                        "clan_tag": stats["clan_tag"],
                        "clan_name": stats["clan_name"],
                        "category": stats.get("category", "farm"),
                        "member_count": stats.get("member_count", 0),
                        "stats_json": json.dumps(stats, ensure_ascii=False),
                        "updated_at": ts,
                    },
                )
                success += 1

    if not success:
        return {"status": "failed", "reason": "0 个部落写入成功"}
    return {"status": "success", "reason": f"同步 {success} 个互刷部落"}


def _run_farm_monitor(db=None) -> dict:
    """分批检查当前互刷场次中尚未确认战争状态的部落。"""
    if os.getenv("FARM_SYSTEM_ENABLED", "false").strip().lower() not in {
        "1", "true", "yes", "on",
    }:
        return {"status": "skipped", "reason": "互刷系统未开启"}

    from modules.coc_sync.official.api_client import CocApiClient
    from modules.farm_system.monitoring import FarmMonitoringService

    with _task_database(db) as active_db:
        return FarmMonitoringService(active_db, CocApiClient()).run_due()


CURRENT_WAR_REFRESH_MINUTES = {
    "in_war": 2,
    "not_in_war": 5,
    "war_ended": 5,
    "cwl": 30,
}
CURRENT_WAR_ERROR_BACKOFF_MINUTES = (5, 10, 20, 30)
CURRENT_WAR_PREPARATION_MINUTES = 30
CURRENT_WAR_PREPARATION_NEAR_START_MINUTES = 2
CURRENT_WAR_PREPARATION_NEAR_START_WINDOW_MINUTES = 30
CWL_WAR_ACTIVE_REFRESH_MINUTES = 2
CWL_WAR_PREPARATION_REFRESH_MINUTES = 30
CWL_WAR_FIRST_PREPARATION_NEAR_START_MINUTES = 2
CWL_WAR_FIRST_PREPARATION_NEAR_START_WINDOW_MINUTES = 30
CWL_WAR_FALLBACK_REFRESH_MINUTES = 30


def _parse_coc_time(value: str | None) -> datetime | None:
    if not value:
        return None
    for fmt in ("%Y%m%dT%H%M%S.%fZ", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _current_war_refresh_minutes(cache: dict, now: datetime) -> int:
    """根据缓存状态返回单部落的下次官方 API 重试间隔。"""
    from modules.sync_queue.refresh_policy import paid_current_war_interval_seconds

    return paid_current_war_interval_seconds(cache, now) // 60


def _cwl_previous_round_just_ended(
    cache: dict,
    previous_war_tags: tuple[str, ...],
    cached_by_war_tag: dict[str, dict],
) -> bool:
    """上一轮确认结束且本场尚未在结束后尝试刷新时返回 True。"""
    if not previous_war_tags:
        return False
    previous = [cached_by_war_tag.get(tag) for tag in previous_war_tags]
    ended = [item for item in previous if item and item.get("state") == "warEnded"]
    if not ended:
        return False
    ended_at = [
        _parse_coc_time(item.get("updated_at") or item.get("attempted_at"))
        for item in ended
    ]
    ended_at = [value for value in ended_at if value is not None]
    checked_at = [
        _parse_coc_time(cache.get("updated_at")),
        _parse_coc_time(cache.get("attempted_at")),
    ]
    checked_at = [value for value in checked_at if value is not None]
    return bool(ended_at) and (not checked_at or max(checked_at) < max(ended_at))


def _cwl_war_refresh_due(
    cache: dict | None,
    *,
    round_number: int,
    previous_war_tags: tuple[str, ...],
    cached_by_war_tag: dict[str, dict],
    now: datetime,
) -> bool:
    """按 CWL 轮次关系判断一场未结束战争是否需要访问官方 API。"""
    if cache is None:
        return True
    state = cache.get("state")
    if state == "warEnded":
        return False
    age = _minutes_since(cache.get("attempted_at"), now)
    if state == "inWar":
        retry_minutes = CWL_WAR_ACTIVE_REFRESH_MINUTES
    elif state == "preparation":
        if round_number > 1 and _cwl_previous_round_just_ended(
            cache, previous_war_tags, cached_by_war_tag
        ):
            return True
        retry_minutes = CWL_WAR_PREPARATION_REFRESH_MINUTES
        if round_number == 1:
            try:
                payload = json.loads(cache.get("data_json") or "{}")
            except (TypeError, json.JSONDecodeError):
                payload = {}
            start_time = _parse_coc_time(payload.get("start_time"))
            if start_time is not None:
                minutes_until_start = (
                    start_time - now.astimezone(timezone.utc)
                ).total_seconds() / 60
                if minutes_until_start <= CWL_WAR_FIRST_PREPARATION_NEAR_START_WINDOW_MINUTES:
                    retry_minutes = CWL_WAR_FIRST_PREPARATION_NEAR_START_MINUTES
    else:
        retry_minutes = CWL_WAR_FALLBACK_REFRESH_MINUTES
    return age is None or age >= retry_minutes


def _archive_current_war(
    db,
    item: dict,
    keep_ended: int = 45,
    cleanup_active: bool = True,
    affected_player_tags: set[str] | None = None,
) -> bool:
    """归档普通战争；可收集事实发生变化的玩家标签。"""
    from modules.coc_sync.war_history import is_archivable_war, war_history_record

    if not is_archivable_war(item):
        return False
    record = war_history_record(item)
    from modules.player.member_stats import materialize_war_member_facts
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService

    payload = json.dumps(record["data"], ensure_ascii=False, sort_keys=True)
    payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    execute_sql(
        db.conn,
        """INSERT INTO war_history_cache
           (clan_tag, war_key, clan_name, category, opponent_tag, opponent_name,
            status, result, preparation_start_time, start_time, end_time,
            source, finalized_at, payload_version, payload_hash, data_json, updated_at)
           VALUES (:clan_tag, :war_key, :clan_name, :category, :opponent_tag,
                   :opponent_name, :status, :result, :preparation_start_time,
                   :start_time, :end_time, :source, :finalized_at, :payload_version,
                   :payload_hash, :data_json, :updated_at)
           ON CONFLICT(clan_tag, war_key) DO UPDATE SET
               clan_name = excluded.clan_name,
               category = excluded.category,
               opponent_tag = excluded.opponent_tag,
               opponent_name = excluded.opponent_name,
               status = excluded.status,
               result = excluded.result,
               preparation_start_time = excluded.preparation_start_time,
               start_time = excluded.start_time,
               end_time = excluded.end_time,
               source = excluded.source,
               finalized_at = excluded.finalized_at,
               payload_version = excluded.payload_version,
               payload_hash = excluded.payload_hash,
               data_json = excluded.data_json,
               updated_at = excluded.updated_at""",
        {
            "clan_tag": record["clan_tag"],
            "war_key": record["war_key"],
            "clan_name": record["clan_name"],
            "category": record["category"],
            "opponent_tag": record["opponent_tag"],
            "opponent_name": record["opponent_name"],
            "status": record["status"],
            "result": record["result"],
            "preparation_start_time": record["preparation_start_time"],
            "start_time": record["start_time"],
            "end_time": record["end_time"],
            "source": record["source"],
            "finalized_at": record["finalized_at"],
            "payload_version": record["payload_version"],
            "payload_hash": payload_hash,
            "data_json": payload,
            "updated_at": record["updated_at"],
        },
    )
    fact_changes = materialize_war_member_facts(db.conn, item, record["updated_at"])
    if affected_player_tags is not None:
        affected_player_tags.update(fact_changes.changed_player_tags)
    player_service = PlayerService(PlayerRepository(db.conn), db.transaction)
    for player_tag in fact_changes.activity_player_tags:
        player_service.mark_activity(player_tag, record["updated_at"], "war_attack")
    # 兼容历史升级遗留的未结束草稿；新的归档链路只写 war_ended。
    if cleanup_active:
        execute_sql(
            db.conn,
            """DELETE FROM war_history_cache
               WHERE clan_tag = :clan_tag AND status != 'war_ended' AND war_key != :war_key""",
            {"clan_tag": record["clan_tag"], "war_key": record["war_key"]},
        )
    execute_sql(
        db.conn,
        """DELETE FROM war_history_cache
           WHERE clan_tag = :clan_tag AND status = 'war_ended' AND war_key IN (
               SELECT war_key FROM (
                   SELECT war_key, ROW_NUMBER() OVER (
                       ORDER BY end_time DESC, war_key DESC
                   ) AS row_number
                   FROM war_history_cache
                   WHERE clan_tag = :clan_tag AND status = 'war_ended'
               ) AS ranked
               WHERE row_number > :keep_ended
           )""",
        {"clan_tag": record["clan_tag"], "keep_ended": keep_ended},
    )
    execute_sql(
        db.conn,
        """DELETE FROM member_war_facts
           WHERE clan_tag = :clan_tag AND NOT EXISTS (
               SELECT 1 FROM war_history_cache history
               WHERE history.clan_tag = member_war_facts.clan_tag
                 AND history.war_key = member_war_facts.war_key
                 AND history.status = 'war_ended'
           )""",
        {"clan_tag": record["clan_tag"]},
    )
    return True


def _queue_live_types() -> set[str]:
    from modules.sync_queue.config import active_live_resource_types

    return set(active_live_resource_types())


def _configured_clans() -> list[dict]:
    from modules.coc_sync.official.mapper import normalize_tag

    return [
        {
            "tag": normalize_tag(clan["tag"]),
            "name": clan.get("name"),
            "category": clan.get("category", "normal"),
        }
        for clan in config.CLANS
        if clan.get("enabled", True)
    ]


def _run_current_wars(
    force: bool = False,
    now: datetime | None = None,
    clans: list[dict] | None = None,
    *,
    db=None,
) -> dict:
    """按战争状态增量拉取已启用自有部落，写入当前战争缓存。"""
    from modules.coc_sync.service import CocSyncService
    from modules.coc_sync.official.mapper import normalize_tag

    if clans is None and "current_war" in _queue_live_types():
        return {"status": "skipped", "reason": "current_war 已由 M4 Worker 接管"}
    clans = _configured_clans() if clans is None else [
        {
            "tag": normalize_tag(clan["tag"]),
            "name": clan.get("name"),
            "category": clan.get("category", "normal"),
        }
        for clan in clans
    ]
    if not clans:
        return {"status": "skipped", "reason": "没有配置已启用部落"}

    current_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    attempted_at = current_time.isoformat(timespec="seconds")
    success = 0
    failed = 0
    with _task_database(db) as active_db:
        with active_db.transaction(write=False):
            cached_by_tag = {}
            for raw_row in execute_sql(
                active_db.conn, "SELECT * FROM current_war_cache",
            ).fetchall():
                row = row_to_dict(raw_row)
                cached_by_tag[row["clan_tag"]] = row
        due_clans = []
        for clan in clans:
            cached = cached_by_tag.get(clan["tag"])
            if force or cached is None:
                due_clans.append(clan)
                continue
            age = _minutes_since(
                cached.get("attempted_at") or cached.get("updated_at"), current_time,
            )
            if age is None or age >= _current_war_refresh_minutes(cached, current_time):
                due_clans.append(clan)

        if not due_clans:
            return {"status": "skipped", "reason": f"{len(clans)} 个部落均未到刷新时间"}

        # All network I/O finishes before opening the write transaction.
        items = CocSyncService().fetch_current_wars(due_clans)
        with active_db.transaction():
            for item in items:
                previous = cached_by_tag.get(item["clan_tag"], {})
                failure_count = (
                    int(previous.get("failure_count") or 0) + 1
                    if item["status"] == "error"
                    else 0
                )
                if (
                    item["status"] == "error" and previous.get("data_json")
                    and previous.get("status") != "error"
                ):
                    # Preserve the last successful snapshot on transient errors.
                    execute_sql(
                        active_db.conn,
                        """UPDATE current_war_cache
                           SET clan_name = :clan_name, category = :category,
                               error = :error, attempted_at = :attempted_at,
                               failure_count = :failure_count
                           WHERE clan_tag = :clan_tag""",
                        {
                            "clan_name": item["clan_name"],
                            "category": item["category"],
                            "error": item.get("error"),
                            "attempted_at": attempted_at,
                            "failure_count": failure_count,
                            "clan_tag": item["clan_tag"],
                        },
                    )
                    failed += 1
                    continue

                payload = json.dumps(item, ensure_ascii=False, sort_keys=True)
                payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                war_key = None
                if item.get("status") == "war_ended":
                    from modules.coc_sync.war_history import war_history_key
                    war_key = war_history_key(item)
                execute_sql(
                    active_db.conn,
                    """INSERT INTO current_war_cache
                       (clan_tag, clan_name, category, status, data_json, error, updated_at,
                        attempted_at, failure_count, war_key, expected_end_at, payload_version,
                        payload_hash, last_success_at)
                       VALUES (:clan_tag, :clan_name, :category, :status, :data_json,
                               :error, :updated_at, :attempted_at, :failure_count,
                               :war_key, :expected_end_at, :payload_version, :payload_hash,
                               :last_success_at)
                       ON CONFLICT(clan_tag) DO UPDATE SET
                           clan_name = excluded.clan_name,
                           category = excluded.category,
                           status = excluded.status,
                           data_json = excluded.data_json,
                           error = excluded.error,
                           updated_at = excluded.updated_at,
                           attempted_at = excluded.attempted_at,
                           failure_count = excluded.failure_count,
                           war_key = excluded.war_key,
                           expected_end_at = excluded.expected_end_at,
                           payload_version = excluded.payload_version,
                           payload_hash = excluded.payload_hash,
                           last_success_at = excluded.last_success_at""",
                    {
                        "clan_tag": item["clan_tag"],
                        "clan_name": item["clan_name"],
                        "category": item["category"],
                        "status": item["status"],
                        "data_json": payload,
                        "error": item.get("error"),
                        "updated_at": item["synced_at"],
                        "attempted_at": attempted_at,
                        "failure_count": failure_count,
                        "war_key": war_key,
                        "expected_end_at": item.get("end_time"),
                        "payload_version": int(item.get("payload_version") or 1),
                        "payload_hash": payload_hash,
                        "last_success_at": (
                            item["synced_at"] if item["status"] != "error" else None
                        ),
                    },
                )
                if item["status"] != "error":
                    # Current-war snapshots are retained while active; only a completed
                    # ordinary war is sealed into the compact history projection.
                    archived = _archive_current_war(active_db, item)
                    if archived:
                        execute_sql(
                            active_db.conn,
                            """UPDATE current_war_cache SET history_sealed_at = :sealed_at
                               WHERE clan_tag = :clan_tag AND war_key = :war_key""",
                            {
                                "sealed_at": item["synced_at"],
                                "clan_tag": item["clan_tag"],
                                "war_key": war_key,
                            },
                        )
                if item["status"] == "error":
                    failed += 1
                else:
                    success += 1

    if not success:
        return {"status": "failed", "reason": f"全部 {failed} 个部落同步失败"}
    suffix = f"，失败 {failed}" if failed else ""
    skipped = len(clans) - len(due_clans)
    if skipped:
        suffix += f"，按状态跳过 {skipped}"
    return {"status": "success", "reason": f"同步 {success} 个部落{suffix}"}


def _minutes_since(value: str | None, now: datetime) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(0.0, (now.astimezone(timezone.utc) - parsed.astimezone(timezone.utc)).total_seconds() / 60)
    except (TypeError, ValueError):
        return None


def _refresh_cwl_projections(db, teams: list[dict], period: str, timestamp: str) -> tuple[int, int]:
    """标记原始档案完整性，并只为完整分组重建联赛月度投影。"""
    from modules.coc_sync.cwl_live import group_war_tags
    from modules.coc_sync.cwl_projection import group_raw_status, rebuild_league_results
    from modules.coc_sync.official.mapper import normalize_tag

    complete = projected = 0
    for team in teams:
        clan_tag = normalize_tag(team.get("clan_tag"))
        if not clan_tag:
            continue
        group_row = row_to_dict(execute_sql(
            db.conn,
            "SELECT data_json, raw_status FROM cwl_live_group_cache "
            "WHERE period = :period AND clan_tag = :clan_tag",
            {"period": period, "clan_tag": clan_tag},
        ).fetchone())
        if not group_row or not group_row["data_json"]:
            continue
        try:
            group = json.loads(group_row["data_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        tags = group_war_tags(group)
        wars: dict[str, dict] = {}
        if tags:
            params = {f"war_tag_{index}": tag for index, tag in enumerate(tags)}
            placeholders = ", ".join(f":{key}" for key in params)
            rows = execute_sql(
                db.conn,
                "SELECT war_tag, data_json FROM cwl_live_war_cache "
                f"WHERE war_tag IN ({placeholders})",
                params,
            ).fetchall()
            for row in rows:
                row = row_to_dict(row)
                try:
                    wars[normalize_tag(row["war_tag"])] = json.loads(row["data_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
        status = group_raw_status(group, wars)
        execute_sql(
            db.conn,
            """UPDATE cwl_live_group_cache
               SET raw_status = :status,
                   raw_complete_at = CASE WHEN :status = 'complete' THEN :timestamp ELSE NULL END
               WHERE period = :period AND clan_tag = :clan_tag""",
            {
                "status": status, "timestamp": timestamp,
                "period": period, "clan_tag": clan_tag,
            },
        )
        if status != "complete":
            continue
        complete += 1
        if group_row["raw_status"] == "complete":
            continue
        if not team.get("projection_enabled", True):
            continue
        rebuilt, _skipped = rebuild_league_results(
            db.conn, group, wars, team, rebuilt_at=timestamp,
        )
        projected += rebuilt
    return complete, projected


def _cwl_live_teams_for_period(db, period: str) -> list[dict]:
    """合并苍穹兼容快照和联盟月度配置，按 clan_tag 全局去重。

    ``league_results`` 已按 ``period + clan_tag + player_tag`` 保存公共投影，
    因而外部联盟队伍也可以安全投影；苍穹旧快照仅提供兼容展示元数据。
    """
    merged: dict[str, dict] = {}
    legacy_rows = execute_sql(
        db.conn,
        """SELECT period, team_index, team_alias, team_name, clan_tag,
                  category, member_count, league_level
           FROM league_teams
           WHERE period = :period AND category IN ('combat', 'shell')
           ORDER BY team_index""",
        {"period": period},
    ).fetchall()
    from modules.coc_sync.official.mapper import normalize_tag

    for row in legacy_rows:
        item = row_to_dict(row)
        tag = normalize_tag(item.get("clan_tag"))
        if not tag:
            continue
        item["clan_tag"] = tag
        merged[tag] = item

    rows = execute_sql(
        db.conn,
        """SELECT teams.id, teams.team_index, teams.team_alias,
                  teams.clan_name_snapshot, teams.clan_tag, teams.category,
                  teams.sort_order
           FROM alliance_cwl_teams AS teams
           JOIN alliance_cwl_seasons AS seasons ON seasons.id = teams.season_id
           WHERE seasons.period = :period AND seasons.status IN ('active', 'frozen', 'complete')
           ORDER BY teams.sort_order, teams.team_index, teams.id""",
        {"period": period},
    ).fetchall()
    for row in rows:
        row = row_to_dict(row)
        tag = normalize_tag(row["clan_tag"])
        if not tag or tag in merged:
            continue
        merged[tag] = {
            "period": period,
            "team_index": 1000000 + int(row["id"]),
            "team_alias": row["team_alias"] or row["clan_name_snapshot"] or tag,
            "team_name": row["clan_name_snapshot"] or row["team_alias"] or tag,
            "clan_tag": tag,
            "category": row["category"],
            "member_count": 0,
            "league_level": None,
        }
    return list(merged.values())


def _run_cwl_live(
    force: bool = False,
    now: datetime | None = None,
    teams: list[dict] | None = None,
    period_override: str | None = None,
    *,
    db=None,
) -> dict:
    with _task_database(db) as active_db:
        return _run_cwl_live_with_database(
            active_db,
            force=force,
            now=now,
            teams=teams,
            period_override=period_override,
        )


def _run_cwl_live_with_database(
    db,
    force: bool = False,
    now: datetime | None = None,
    teams: list[dict] | None = None,
    period_override: str | None = None,
) -> dict:
    """增量刷新当前月份 CWL 联赛组与逐场战争缓存。"""
    from modules.coc_sync.cwl_live import group_war_tags
    from modules.coc_sync.official.mapper import normalize_tag
    from modules.coc_sync.service import CocSyncService

    local_now = (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TZ)
    period = period_override or local_now.strftime("%Y-%m")
    if not force and local_now.day > 12:
        return {"status": "skipped", "reason": f"{period} 已过联赛实时窗口（今天{local_now.day}号）"}

    if teams is None and "cwl_live" in _queue_live_types():
        return {"status": "skipped", "reason": "cwl_live 已由 M4 Worker 接管"}

    if teams is None:
        with db.transaction(write=False):
            teams = _cwl_live_teams_for_period(db, period)
    if not teams:
        return {"status": "skipped", "reason": f"{period} 无已确认的联盟联赛队伍"}

    service = CocSyncService()
    attempted_at = local_now.astimezone(timezone.utc).isoformat(timespec="seconds")
    group_payloads: list[dict] = []
    group_ok = group_waiting = group_failed = 0

    for team in teams:
        clan_tag = normalize_tag(team.get("clan_tag"))
        if not clan_tag:
            group_failed += 1
            continue
        team["clan_tag"] = clan_tag
        with db.transaction(write=False):
            cached = row_to_dict(execute_sql(
                db.conn,
                "SELECT * FROM cwl_live_group_cache "
                "WHERE period = :period AND clan_tag = :clan_tag",
                {"period": period, "clan_tag": clan_tag},
            ).fetchone())
        age = _minutes_since((cached or {}).get("attempted_at"), local_now)
        due = force or cached is None or (cached.get("status") != "ended" and (age is None or age >= 30))

        if due:
            try:
                group = service.fetch_cwl_group(team)
            except Exception as exc:  # noqa: BLE001 - 单队失败隔离
                group_failed += 1
                with db.transaction():
                    if cached:
                        execute_sql(
                            db.conn,
                            """UPDATE cwl_live_group_cache
                               SET error = :error, attempted_at = :attempted_at
                               WHERE period = :period AND clan_tag = :clan_tag""",
                            {
                                "error": str(exc), "attempted_at": attempted_at,
                                "period": period, "clan_tag": clan_tag,
                            },
                        )
                    else:
                        execute_sql(
                            db.conn,
                            """INSERT INTO cwl_live_group_cache
                               (period, clan_tag, team_index, team_alias, team_name, category,
                                league_level, status, error, updated_at, attempted_at)
                               VALUES (:period, :clan_tag, :team_index, :team_alias, :team_name,
                                       :category, :league_level, 'error', :error, NULL, :attempted_at)""",
                            {
                                "period": period, "clan_tag": clan_tag,
                                "team_index": team["team_index"],
                                "team_alias": team["team_alias"],
                                "team_name": team.get("team_name"),
                                "category": team["category"],
                                "league_level": team.get("league_level"),
                                "error": str(exc), "attempted_at": attempted_at,
                            },
                        )
            else:
                if group and group.get("season") == period:
                    status = "ended" if group.get("state") == "ended" else "active"
                    group_payload = json.dumps(group, ensure_ascii=False, sort_keys=True)
                    group_hash = hashlib.sha256(group_payload.encode("utf-8")).hexdigest()
                    with db.transaction():
                        execute_sql(
                            db.conn,
                            """INSERT INTO cwl_live_group_cache
                               (period, clan_tag, team_index, team_alias, team_name, category,
                                league_level, season, state, status, data_json, error,
                                updated_at, attempted_at, source, payload_version, payload_hash)
                               VALUES (:period, :clan_tag, :team_index, :team_alias, :team_name,
                                       :category, :league_level, :season, :state, :status,
                                       :data_json, NULL, :updated_at, :attempted_at, :source,
                                       :payload_version, :payload_hash)
                               ON CONFLICT(period, clan_tag) DO UPDATE SET
                                   team_index = excluded.team_index,
                                   team_alias = excluded.team_alias,
                                   team_name = excluded.team_name,
                                   category = excluded.category,
                                   league_level = excluded.league_level,
                                   season = excluded.season,
                                   state = excluded.state,
                                   status = excluded.status,
                                   data_json = excluded.data_json,
                                   error = NULL,
                                   updated_at = excluded.updated_at,
                                   attempted_at = excluded.attempted_at,
                                   source = excluded.source,
                                   payload_version = excluded.payload_version,
                                   payload_hash = excluded.payload_hash""",
                            {
                                "period": period, "clan_tag": clan_tag,
                                "team_index": team["team_index"],
                                "team_alias": team["team_alias"],
                                "team_name": team.get("team_name"),
                                "category": team["category"],
                                "league_level": team.get("league_level"),
                                "season": group.get("season"), "state": group.get("state"),
                                "status": status, "data_json": group_payload,
                                "updated_at": group.get("synced_at"),
                                "attempted_at": attempted_at, "source": "official_coc",
                                "payload_version": int(group.get("payload_version") or 1),
                                "payload_hash": group_hash,
                            },
                        )
                    group_ok += 1
                elif cached and cached.get("data_json"):
                    with db.transaction():
                        execute_sql(
                            db.conn,
                            """UPDATE cwl_live_group_cache
                               SET error = :error, attempted_at = :attempted_at
                               WHERE period = :period AND clan_tag = :clan_tag""",
                            {
                                "error": "官方暂未返回当前赛季联赛组",
                                "attempted_at": attempted_at,
                                "period": period, "clan_tag": clan_tag,
                            },
                        )
                    group_waiting += 1
                else:
                    message = (
                        f"官方返回赛季 {group.get('season')}，与 {period} 不一致"
                        if group and group.get("season") else "等待联赛开启"
                    )
                    with db.transaction():
                        execute_sql(
                            db.conn,
                            """INSERT INTO cwl_live_group_cache
                               (period, clan_tag, team_index, team_alias, team_name, category,
                                league_level, season, state, status, data_json, error,
                                updated_at, attempted_at)
                               VALUES (:period, :clan_tag, :team_index, :team_alias, :team_name,
                                       :category, :league_level, :season, :state, 'waiting',
                                       NULL, :error, NULL, :attempted_at)
                               ON CONFLICT(period, clan_tag) DO UPDATE SET
                                   team_index = excluded.team_index,
                                   team_alias = excluded.team_alias,
                                   team_name = excluded.team_name,
                                   category = excluded.category,
                                   league_level = excluded.league_level,
                                   season = excluded.season,
                                   state = excluded.state,
                                   status = 'waiting',
                                   error = excluded.error,
                                   attempted_at = excluded.attempted_at""",
                            {
                                "period": period, "clan_tag": clan_tag,
                                "team_index": team["team_index"],
                                "team_alias": team["team_alias"],
                                "team_name": team.get("team_name"),
                                "category": team["category"],
                                "league_level": team.get("league_level"),
                                "season": group.get("season") if group else None,
                                "state": group.get("state") if group else None,
                                "error": message, "attempted_at": attempted_at,
                            },
                        )
                    group_waiting += 1

        with db.transaction(write=False):
            row = row_to_dict(execute_sql(
                db.conn,
                "SELECT data_json FROM cwl_live_group_cache "
                "WHERE period = :period AND clan_tag = :clan_tag",
                {"period": period, "clan_tag": clan_tag},
            ).fetchone())
        if row and row["data_json"]:
            try:
                group_payloads.append(json.loads(row["data_json"]))
            except (TypeError, json.JSONDecodeError):
                pass

    unique_war_tags = []
    seen_war_tags = set()
    round_context: dict[str, tuple[int, tuple[str, ...]]] = {}
    for group in group_payloads:
        previous_war_tags: tuple[str, ...] = ()
        for round_number, round_item in enumerate(group.get("rounds") or [], start=1):
            round_war_tags = tuple(group_war_tags({"rounds": [round_item]}))
            for war_tag in round_war_tags:
                round_context.setdefault(
                    war_tag, (round_number, previous_war_tags)
                )
                if war_tag not in seen_war_tags:
                    seen_war_tags.add(war_tag)
                    unique_war_tags.append(war_tag)
            previous_war_tags = round_war_tags

    cached_by_war_tag: dict[str, dict] = {}
    if unique_war_tags:
        params = {f"war_tag_{index}": tag for index, tag in enumerate(unique_war_tags)}
        placeholders = ", ".join(f":{key}" for key in params)
        with db.transaction(write=False):
            cached_rows = execute_sql(
                db.conn,
                "SELECT * FROM cwl_live_war_cache "
                f"WHERE war_tag IN ({placeholders})",
                params,
            ).fetchall()
        cached_by_war_tag = {}
        for raw_row in cached_rows:
            row = row_to_dict(raw_row)
            cached_by_war_tag[row["war_tag"]] = row

    war_ok = war_skipped = war_failed = 0
    from modules.player.member_stats import cwl_attack_counts
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService
    player_service = PlayerService(PlayerRepository(db.conn), db.transaction)
    own_cwl_tags = {team["clan_tag"] for team in teams if team.get("clan_tag")}
    for war_tag in unique_war_tags:
        cached = cached_by_war_tag.get(war_tag)
        if cached and cached.get("state") == "warEnded":
            war_skipped += 1
            continue
        round_number, previous_war_tags = round_context.get(war_tag, (0, ()))
        due = force or _cwl_war_refresh_due(
            cached,
            round_number=round_number,
            previous_war_tags=previous_war_tags,
            cached_by_war_tag=cached_by_war_tag,
            now=local_now,
        )
        if not due:
            war_skipped += 1
            continue
        try:
            war = service.fetch_cwl_war(war_tag)
            old_payload = None
            if cached and cached.get("data_json"):
                try:
                    old_payload = json.loads(cached["data_json"])
                except (TypeError, json.JSONDecodeError):
                    old_payload = None
            before_attacks = cwl_attack_counts(old_payload, own_cwl_tags)
            after_attacks = cwl_attack_counts(war, own_cwl_tags)
            war_payload = json.dumps(war, ensure_ascii=False, sort_keys=True)
            war_hash = hashlib.sha256(war_payload.encode("utf-8")).hexdigest()
            with db.transaction():
                execute_sql(
                    db.conn,
                    """INSERT INTO cwl_live_war_cache
                       (war_tag, season, state, status, data_json, error, updated_at, attempted_at,
                        source, finalized_at, payload_version, payload_hash)
                       VALUES (:war_tag, :season, :state, :status, :data_json, NULL,
                               :updated_at, :attempted_at, :source, :finalized_at,
                               :payload_version, :payload_hash)
                       ON CONFLICT(war_tag) DO UPDATE SET
                           season = excluded.season,
                           state = excluded.state,
                           status = excluded.status,
                           data_json = excluded.data_json,
                           error = NULL,
                           updated_at = excluded.updated_at,
                           attempted_at = excluded.attempted_at,
                           source = excluded.source,
                           finalized_at = excluded.finalized_at,
                           payload_version = excluded.payload_version,
                           payload_hash = excluded.payload_hash""",
                    {
                        "war_tag": war_tag, "season": period,
                        "state": war.get("state") or "unknown",
                        "status": war.get("status") or "unknown",
                        "data_json": war_payload,
                        "updated_at": war.get("synced_at"),
                        "attempted_at": attempted_at, "source": "official_coc",
                        "finalized_at": (
                            war.get("synced_at") if war.get("status") == "war_ended" else None
                        ),
                        "payload_version": int(war.get("payload_version") or 1),
                        "payload_hash": war_hash,
                    },
                )
                for player_tag, attacks in after_attacks.items():
                    if player_tag in before_attacks and attacks > before_attacks[player_tag]:
                        player_service.mark_activity(
                            player_tag, war.get("synced_at") or attempted_at, "cwl_attack"
                        )
            cached_by_war_tag[war_tag] = {
                **(cached or {}),
                "war_tag": war_tag,
                "state": war.get("state") or "unknown",
                "status": war.get("status") or "unknown",
                "data_json": war_payload,
                "updated_at": war.get("synced_at"),
                "attempted_at": attempted_at,
            }
            war_ok += 1
        except Exception as exc:  # noqa: BLE001 - 单场失败隔离
            war_failed += 1
            with db.transaction():
                if cached:
                    execute_sql(
                        db.conn,
                        """UPDATE cwl_live_war_cache
                           SET error = :error, attempted_at = :attempted_at
                           WHERE war_tag = :war_tag""",
                        {
                            "error": str(exc), "attempted_at": attempted_at,
                            "war_tag": war_tag,
                        },
                    )
                    cached_by_war_tag[war_tag] = {
                        **cached,
                        "error": str(exc),
                        "attempted_at": attempted_at,
                    }
                else:
                    execute_sql(
                        db.conn,
                        """INSERT INTO cwl_live_war_cache
                           (war_tag, season, state, status, data_json, error, updated_at, attempted_at)
                           VALUES (:war_tag, :season, 'unknown', 'error', NULL, :error, NULL,
                                   :attempted_at)""",
                        {
                            "war_tag": war_tag, "season": period,
                            "error": str(exc), "attempted_at": attempted_at,
                        },
                    )
                    cached_by_war_tag[war_tag] = {
                        "war_tag": war_tag,
                        "state": "unknown",
                        "status": "error",
                        "error": str(exc),
                        "attempted_at": attempted_at,
                    }

    with db.transaction():
        complete_groups, projected_rows = _refresh_cwl_projections(
            db, teams, period, attempted_at,
        )
        from modules.alliance.cwl_config import refresh_season_statuses
        refresh_season_statuses(db.conn, period)
    if group_failed == len(teams) and not group_payloads:
        return {"status": "failed", "reason": f"{period} 全部 {len(teams)} 个联赛队伍同步失败"}
    suffix = f"，失败：组 {group_failed} / 战争 {war_failed}" if group_failed or war_failed else ""
    return {
        "status": "success",
        "reason": (
            f"{period} 队伍 {len(teams)}（更新 {group_ok}、等待 {group_waiting}），"
            f"战争更新 {war_ok}、跳过 {war_skipped}，完整分组 {complete_groups}、投影 {projected_rows} 行{suffix}"
        ),
    }


def _sync_clan_profiles(
    db,
    service,
    clans: list[dict] | None = None,
) -> dict:
    """同步已启用自有部落官方资料，失败时保留上次成功缓存。"""
    profiles = (
        service.fetch_clan_profiles()
        if clans is None
        else service.fetch_clan_profiles(clans)
    )
    success = 0
    failed = 0
    with db.transaction():
        for result in profiles:
            if result["status"] == "success":
                profile = result["data"]
                execute_sql(
                    db.conn,
                    """INSERT INTO clan_profile_cache
                       (clan_tag, clan_name, category, status, data_json, error,
                        updated_at, attempted_at)
                       VALUES (:clan_tag, :clan_name, :category, 'success',
                               :data_json, NULL, :updated_at, :attempted_at)
                       ON CONFLICT(clan_tag) DO UPDATE SET
                           clan_name = excluded.clan_name,
                           category = excluded.category,
                           status = 'success',
                           data_json = excluded.data_json,
                           error = NULL,
                           updated_at = excluded.updated_at,
                           attempted_at = excluded.attempted_at""",
                    {
                        "clan_tag": profile["clan_tag"],
                        "clan_name": profile["name"],
                        "category": profile["category"],
                        "data_json": json.dumps(profile, ensure_ascii=False),
                        "updated_at": profile["synced_at"],
                        "attempted_at": result["attempted_at"],
                    },
                )
                success += 1
                continue

            existing = row_to_dict(execute_sql(
                db.conn,
                "SELECT data_json FROM clan_profile_cache WHERE clan_tag = :clan_tag",
                {"clan_tag": result["clan_tag"]},
            ).fetchone())
            if existing and existing["data_json"]:
                execute_sql(
                    db.conn,
                    """UPDATE clan_profile_cache
                       SET status = 'stale', error = :error, attempted_at = :attempted_at
                       WHERE clan_tag = :clan_tag""",
                    {
                        "error": result["error"],
                        "attempted_at": result["attempted_at"],
                        "clan_tag": result["clan_tag"],
                    },
                )
            else:
                execute_sql(
                    db.conn,
                    """INSERT INTO clan_profile_cache
                       (clan_tag, clan_name, category, status, data_json, error,
                        updated_at, attempted_at)
                       VALUES (:clan_tag, :clan_name, :category, 'error', NULL,
                               :error, NULL, :attempted_at)
                       ON CONFLICT(clan_tag) DO UPDATE SET
                           clan_name = excluded.clan_name,
                           category = excluded.category,
                           status = 'error',
                           error = excluded.error,
                           attempted_at = excluded.attempted_at""",
                    {
                        "clan_tag": result["clan_tag"],
                        "clan_name": result["clan_name"],
                        "category": result["category"],
                        "error": result["error"],
                        "attempted_at": result["attempted_at"],
                    },
                )
            failed += 1
    return {"success": success, "failed": failed}


def _run_coc_sync(
    db=None,
    *,
    clans: list[dict] | None = None,
    sync_members: bool | None = None,
    sync_profiles: bool | None = None,
) -> dict:
    """同步联盟部落成员和部落官方资料。"""
    from modules.coc_sync.service import CocSyncService
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService

    live_types = _queue_live_types() if clans is None else set()
    if sync_members is None:
        sync_members = "clan_members" not in live_types
    if sync_profiles is None:
        sync_profiles = "clan_profile" not in live_types
    if not sync_members and not sync_profiles:
        return {"status": "skipped", "reason": "clan_members 和 clan_profile 已由 M4 Worker 接管"}
    with _task_database(db) as active_db:
        player_service = PlayerService(
            PlayerRepository(active_db.conn), active_db.transaction,
        )
        svc = CocSyncService(player_service)
        subscribed_tags = None
        if clans is not None:
            with active_db.transaction(write=False):
                subscribed_tags = {
                    row_to_dict(row)["clan_tag"]
                    for row in execute_sql(
                        active_db.conn,
                        "SELECT DISTINCT clan_tag FROM alliance_clans WHERE status = 'active'",
                    ).fetchall()
                }
        stats = svc.sync_clans(
            clans, alliance_clan_tags=subscribed_tags,
        ) if sync_members else {
            "clans": 0, "members": 0, "created": 0, "updated": 0,
            "duplicates": 0, "left": 0, "failed_clans": [],
        }
        profile_stats = _sync_clan_profiles(active_db, svc, clans) if sync_profiles else {
            "success": 0, "failed": 0,
        }

    reason = (
        f"成员同步 {'开启' if sync_members else '由 Worker 接管'}："
        f"部落 {stats['clans']}，成员 {stats['members']}，"
        f"新增 {stats['created']}，更新 {stats['updated']}，退部 {stats['left']}，"
        f"部落资料 {'由 Worker 接管' if not sync_profiles else str(profile_stats['success']) + '/' + str(profile_stats['success'] + profile_stats['failed'])}"
    )
    if stats["failed_clans"] or profile_stats["failed"]:
        suffix = f"，成员失败部落 {stats['failed_clans']}" if stats["failed_clans"] else ""
        if profile_stats["failed"]:
            suffix += f"，资料失败 {profile_stats['failed']} 个"
        return {"status": "failed", "reason": reason + suffix}
    return {"status": "success", "reason": reason}


def _grant_expired_beyond_grace(expires_at: str | None, *, now: datetime) -> bool:
    """Whether a time-limited grant expired more than seven days ago.

    Grant timestamps are stored as ISO text. Parse them in Python so this policy has
    the same behavior on SQLite and PostgreSQL instead of relying on SQLite datetime().
    Invalid legacy values remain eligible, matching SQLite's NULL comparison behavior.
    """
    if not expires_at:
        return False
    try:
        expires = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    cutoff = now.astimezone(timezone.utc) - timedelta(days=7)
    return expires.astimezone(timezone.utc) <= cutoff


def _player_detail_clan_tags(
    db, *, now: datetime | None = None,
) -> set[str]:
    """Return clans eligible for the expensive daily per-player scan."""
    from modules.coc_sync.official.mapper import normalize_tag
    from modules.alliance.plans import TIME_LIMITED_PLAN_CODES

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    rows = execute_sql(
        db.conn,
        """SELECT DISTINCT clans.clan_tag, alliances.plan_code,
                  grants.id AS grant_id, grants.status AS grant_status,
                  grants.expires_at AS grant_expires_at
               FROM alliance_clans AS clans
               JOIN alliances ON alliances.id=clans.alliance_id AND alliances.status='active'
               JOIN alliance_plans AS plans
                 ON plans.plan_code=alliances.plan_code AND plans.status='active'
               LEFT JOIN alliance_plan_grants AS grants
                 ON grants.id=(SELECT MAX(g.id) FROM alliance_plan_grants AS g
                               WHERE g.alliance_id=alliances.id)
               WHERE clans.status='active'
                 AND plans.sync_tier IN ('high','internal')""",
    ).fetchall()
    result: set[str] = set()
    for raw_row in rows:
        row = row_to_dict(raw_row)
        if (
            row["plan_code"] in TIME_LIMITED_PLAN_CODES
            and row["grant_id"] is not None
            and (
                row["grant_status"] != "active"
                or _grant_expired_beyond_grace(row["grant_expires_at"], now=current)
            )
        ):
            continue
        result.add(row["clan_tag"])

    result.update(
        normalize_tag(item.get("tag"))
        for item in config.CLANS if item.get("enabled", True)
    )
    result.discard(None)
    return result


def _run_player_details(db=None) -> dict:
    """每日补齐玩家详情，用于赛季进攻数和最近数据活动估算。"""
    from modules.coc_sync.official.mapper import map_player
    from modules.coc_sync.service import CocSyncService
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService

    with _task_database(db) as active_db:
        # Snapshot the selection in a short read-only transaction. Never hold a DB
        # transaction while waiting on the COC API; updates use PlayerService UoWs.
        with active_db.transaction(write=False):
            high_quality_tags = _player_detail_clan_tags(active_db)
            if high_quality_tags:
                clan_tags = sorted(high_quality_tags)
                placeholders = ", ".join(f":clan_tag_{index}" for index in range(len(clan_tags)))
                clan_params = {
                    f"clan_tag_{index}": tag
                    for index, tag in enumerate(clan_tags)
                }
                rows = [
                    row_to_dict(row)
                    for row in execute_sql(
                        active_db.conn,
                        f"""SELECT player_tag FROM accounts
                            WHERE membership_status='member'
                              AND clan_tag IN ({placeholders})
                            ORDER BY player_tag""",
                        clan_params,
                    ).fetchall()
                ]
            else:
                rows = []

        repo = PlayerRepository(active_db.conn)
        player_service = PlayerService(repo, active_db.transaction)
        service = CocSyncService(api_client=None)
        success = 0
        failed = 0
        for row in rows:
            player_tag = row["player_tag"]
            try:
                raw = service.fetch_player(player_tag)
                player_service.update_from_coc(map_player(raw, set(config.ALLIANCE_CLAN_TAGS)))
                success += 1
            except Exception as exc:  # noqa: BLE001 - 单玩家失败隔离
                failed += 1
                print(f"[warn] 玩家详情 {player_tag} 同步失败：{exc}", file=sys.stderr)
            if PLAYER_DETAIL_REQUEST_DELAY_SECONDS:
                time.sleep(PLAYER_DETAIL_REQUEST_DELAY_SECONDS)

    if not success and failed:
        return {"status": "failed", "reason": f"全部 {failed} 名玩家详情同步失败"}
    suffix = f"，失败 {failed}" if failed else ""
    return {"status": "success", "reason": f"同步玩家详情 {success}{suffix}"}


def _capital_window_open(local_now: datetime) -> bool:
    return (
        (local_now.weekday() == 1 and local_now.hour >= 3)
        or local_now.weekday() == 2
    )


def _run_capital_raid_status(
    force: bool = False, now: datetime | None = None, *, db=None,
) -> dict:
    """同步自有部落当前突袭周末是否已经开启。"""
    from modules.coc_sync.capital_status import (
        raid_weekend_window,
        summarize_capital_raid_status,
    )
    from modules.coc_sync.official.mapper import normalize_tag
    from modules.coc_sync.service import CocSyncService

    clans = [clan for clan in config.CLANS if clan.get("enabled", True)]
    if not clans:
        return {"status": "skipped", "reason": "没有配置已启用部落"}

    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    attempted_at = current.isoformat(timespec="seconds")
    weekend_start, weekend_end = raid_weekend_window(current)
    weekend_start_iso = weekend_start.isoformat(timespec="seconds")
    weekend_end_iso = weekend_end.isoformat(timespec="seconds")
    active = current < weekend_end

    with _task_database(db) as active_db:
        with active_db.transaction(write=False):
            cached_by_tag = {}
            for raw_row in execute_sql(
                active_db.conn, "SELECT * FROM capital_raid_status_cache",
            ).fetchall():
                row = row_to_dict(raw_row)
                cached_by_tag[row["clan_tag"]] = row

        due = []
        finalize_tags = []
        for clan in clans:
            clan_tag = normalize_tag(clan.get("tag"))
            cached = cached_by_tag.get(clan_tag)
            same_weekend = bool(cached and cached.get("weekend_start") == weekend_start_iso)
            if not force and same_weekend:
                status = cached.get("status")
                if active and status == "ongoing" and not cached.get("error"):
                    continue
                if not active and status in {"ended", "missed"} and not cached.get("error"):
                    continue
                if not active and status == "ongoing":
                    finalize_tags.append(clan_tag)
                    continue
                age = _minutes_since(cached.get("attempted_at"), current)
                refresh_minutes = 10 if active else 60
                if age is not None and age < refresh_minutes:
                    continue
            due.append((clan, clan_tag, cached))

        locally_finalized = len(finalize_tags)
        if finalize_tags:
            with active_db.transaction():
                for clan_tag in finalize_tags:
                    execute_sql(
                        active_db.conn,
                        """UPDATE capital_raid_status_cache
                           SET status = 'ended', error = NULL, updated_at = :updated_at,
                               attempted_at = :attempted_at, failure_count = 0
                           WHERE clan_tag = :clan_tag""",
                        {
                            "updated_at": attempted_at,
                            "attempted_at": attempted_at,
                            "clan_tag": clan_tag,
                        },
                    )

        outcomes = []
        if due:
            service = CocSyncService()
            for clan, clan_tag, previous in due:
                try:
                    seasons = service.fetch_capital_raid_seasons(clan_tag, limit=2)
                    status = summarize_capital_raid_status(seasons, current)
                    outcomes.append((clan, clan_tag, previous, status, None))
                except Exception as exc:  # noqa: BLE001 - 单部落失败隔离
                    outcomes.append((clan, clan_tag, previous, None, exc))
                    print(f"[warn] 都城状态 {clan_tag} 同步失败：{exc}", file=sys.stderr)

        success = 0
        failed = 0
        if outcomes:
            with active_db.transaction():
                for clan, clan_tag, previous, status, error in outcomes:
                    clan_name = clan.get("name") or clan_tag
                    if error is not None:
                        failure_count = int((previous or {}).get("failure_count") or 0) + 1
                        if previous and previous.get("weekend_start") == weekend_start_iso:
                            execute_sql(
                                active_db.conn,
                                """UPDATE capital_raid_status_cache
                                   SET clan_name = :clan_name, error = :error,
                                       attempted_at = :attempted_at, failure_count = :failure_count
                                   WHERE clan_tag = :clan_tag""",
                                {
                                    "clan_name": clan_name,
                                    "error": str(error),
                                    "attempted_at": attempted_at,
                                    "failure_count": failure_count,
                                    "clan_tag": clan_tag,
                                },
                            )
                        else:
                            execute_sql(
                                active_db.conn,
                                """INSERT INTO capital_raid_status_cache
                                   (clan_tag, clan_name, status, raid_state, weekend_start,
                                    weekend_end, error, updated_at, attempted_at, failure_count)
                                   VALUES (:clan_tag, :clan_name, 'sync_pending', NULL,
                                           :weekend_start, :weekend_end, :error, NULL,
                                           :attempted_at, :failure_count)
                                   ON CONFLICT(clan_tag) DO UPDATE SET
                                       clan_name = excluded.clan_name,
                                       status = excluded.status,
                                       raid_state = NULL,
                                       weekend_start = excluded.weekend_start,
                                       weekend_end = excluded.weekend_end,
                                       error = excluded.error,
                                       updated_at = NULL,
                                       attempted_at = excluded.attempted_at,
                                       failure_count = excluded.failure_count""",
                                {
                                    "clan_tag": clan_tag,
                                    "clan_name": clan_name,
                                    "weekend_start": weekend_start_iso,
                                    "weekend_end": weekend_end_iso,
                                    "error": str(error),
                                    "attempted_at": attempted_at,
                                    "failure_count": failure_count,
                                },
                            )
                        failed += 1
                        continue

                    execute_sql(
                        active_db.conn,
                        """INSERT INTO capital_raid_status_cache
                           (clan_tag, clan_name, status, raid_state, weekend_start,
                            weekend_end, error, updated_at, attempted_at, failure_count)
                           VALUES (:clan_tag, :clan_name, :status, :raid_state,
                                   :weekend_start, :weekend_end, NULL, :updated_at,
                                   :attempted_at, 0)
                           ON CONFLICT(clan_tag) DO UPDATE SET
                               clan_name = excluded.clan_name,
                               status = excluded.status,
                               raid_state = excluded.raid_state,
                               weekend_start = excluded.weekend_start,
                               weekend_end = excluded.weekend_end,
                               error = NULL,
                               updated_at = excluded.updated_at,
                               attempted_at = excluded.attempted_at,
                               failure_count = 0""",
                        {
                            "clan_tag": clan_tag,
                            "clan_name": clan_name,
                            "status": status["status"],
                            "raid_state": status["raid_state"],
                            "weekend_start": status["weekend_start"],
                            "weekend_end": status["weekend_end"],
                            "updated_at": attempted_at,
                            "attempted_at": attempted_at,
                        },
                    )
                    success += 1

    if not due and not locally_finalized:
        return {"status": "skipped", "reason": f"{len(clans)} 个部落状态无需刷新"}
    if not success and failed and not locally_finalized:
        return {"status": "failed", "reason": f"全部 {failed} 个部落都城状态同步失败"}
    details = [f"同步 {success} 个部落"]
    if locally_finalized:
        details.append(f"结束 {locally_finalized} 个部落")
    if failed:
        details.append(f"失败 {failed}")
    skipped = len(clans) - len(due) - locally_finalized
    if skipped:
        details.append(f"跳过 {skipped}")
    return {"status": "success", "reason": "，".join(details)}


def _run_capital_member_stats(
    force: bool = False, now: datetime | None = None, *, db=None,
) -> dict:
    """每周二抓取最近已结束突袭周末；失败时周三仍可按 6 小时间隔重试。"""
    from modules.coc_sync.official.mapper import normalize_tag
    from modules.coc_sync.service import CocSyncService

    current = now or datetime.now(timezone.utc)
    local_now = current.astimezone(BUSINESS_TZ)
    if not force and not _capital_window_open(local_now):
        return {"status": "skipped", "reason": "不在周二03:00至周三的都城统计窗口"}

    week_start = (local_now - timedelta(days=local_now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    success_marker = week_start.replace(hour=3).astimezone(timezone.utc).isoformat(timespec="seconds")
    fetched_at = current.astimezone(timezone.utc).isoformat(timespec="seconds")
    success = 0
    failed = 0
    upsert_rows = []
    with _task_database(db) as active_db:
        if not force:
            with active_db.transaction(write=False):
                row = row_to_dict(execute_sql(
                    active_db.conn,
                    "SELECT MAX(fetched_at) AS fetched_at FROM capital_raid_member_results",
                ).fetchone())
            if row and row["fetched_at"] and row["fetched_at"] >= success_marker:
                return {"status": "skipped", "reason": "本周都城成员统计已完成"}

        service = CocSyncService()
        for clan in config.CLANS:
            if not clan.get("enabled", True):
                continue
            clan_tag = normalize_tag(clan.get("tag"))
            try:
                seasons = service.fetch_capital_raid_seasons(clan_tag, limit=8)
            except Exception as exc:  # noqa: BLE001 - 单部落失败隔离
                failed += 1
                print(f"[warn] 都城统计 {clan_tag} 同步失败：{exc}", file=sys.stderr)
                continue
            success += 1
            for season in seasons:
                state = str(season.get("state") or "").lower()
                if state and state != "ended":
                    continue
                start_time = season.get("startTime")
                if not start_time:
                    continue
                for member in season.get("members") or []:
                    player_tag = normalize_tag(member.get("tag"))
                    if not player_tag:
                        continue
                    upsert_rows.append({
                        "clan_tag": clan_tag,
                        "start_time": start_time,
                        "end_time": season.get("endTime"),
                        "player_tag": player_tag,
                        "player_name": member.get("name"),
                        "attack_limit": int(member.get("attackLimit") or 0),
                        "bonus_attack_limit": int(member.get("bonusAttackLimit") or 0),
                        "attacks": int(member.get("attacks") or 0),
                        "capital_resources_looted": int(
                            member.get("capitalResourcesLooted") or 0
                        ),
                        "fetched_at": fetched_at,
                    })

        if upsert_rows:
            with active_db.transaction():
                for values in upsert_rows:
                    execute_sql(
                        active_db.conn,
                        """INSERT INTO capital_raid_member_results
                           (clan_tag, start_time, end_time, player_tag, player_name,
                            attack_limit, bonus_attack_limit, attacks,
                            capital_resources_looted, fetched_at)
                           VALUES (:clan_tag, :start_time, :end_time, :player_tag,
                                   :player_name, :attack_limit, :bonus_attack_limit,
                                   :attacks, :capital_resources_looted, :fetched_at)
                           ON CONFLICT(clan_tag, start_time, player_tag) DO UPDATE SET
                               end_time = excluded.end_time,
                               player_name = excluded.player_name,
                               attack_limit = excluded.attack_limit,
                               bonus_attack_limit = excluded.bonus_attack_limit,
                               attacks = excluded.attacks,
                               capital_resources_looted = excluded.capital_resources_looted,
                               fetched_at = excluded.fetched_at""",
                        values,
                    )

    written = len(upsert_rows)
    if not success and failed:
        return {"status": "failed", "reason": f"全部 {failed} 个部落都城统计失败"}
    suffix = f"，失败部落 {failed}" if failed else ""
    return {"status": "success", "reason": f"都城部落 {success}，写入 {written} 条{suffix}"}


def _achievement_value(player: dict, name: str) -> int:
    for achievement in player.get("achievements") or []:
        if achievement.get("name") == name:
            try:
                return int(achievement.get("value") or 0)
            except (TypeError, ValueError):
                return 0
    return 0


def _games_window_open(local_now: datetime) -> bool:
    return (local_now.day == 29 and local_now.hour >= 3) or local_now.day == 30


def _previous_period(local_now: datetime) -> str:
    first = local_now.replace(day=1)
    return (first - timedelta(days=1)).strftime("%Y-%m")


def _run_clan_games_stats(
    force: bool = False, now: datetime | None = None, *, db=None,
) -> dict:
    """每月29日保存竞赛累计成就快照并与上期基准做差。"""
    from modules.coc_sync.official.mapper import map_player, normalize_tag
    from modules.coc_sync.service import CocSyncService
    from modules.player.repository import PlayerRepository
    from modules.player.service import PlayerService

    current = now or datetime.now(timezone.utc)
    local_now = current.astimezone(BUSINESS_TZ)
    in_result_window = _games_window_open(local_now)
    if not force and not in_result_window:
        return {"status": "skipped", "reason": "不在29日03:00至30日的竞赛统计窗口"}
    if force and not in_result_window and local_now.day >= 22:
        return {"status": "skipped", "reason": "竞赛已经开始，拒绝建立不完整的月初基准"}
    baseline_only = force and not in_result_window
    period = _previous_period(local_now) if baseline_only else local_now.strftime("%Y-%m")
    fetched_at = current.astimezone(timezone.utc).isoformat(timespec="seconds")
    success = 0
    failed = 0
    with _task_database(db) as active_db:
        with active_db.transaction(write=False):
            members = [
                row_to_dict(row)
                for row in execute_sql(
                    active_db.conn,
                    """SELECT player_tag FROM accounts
                       WHERE membership_status = 'member' ORDER BY player_tag""",
                ).fetchall()
            ]
            if not force:
                done = row_to_dict(execute_sql(
                    active_db.conn,
                    """SELECT COUNT(*) AS count FROM clan_games_member_snapshots
                       WHERE period = :period""",
                    {"period": period},
                ).fetchone())["count"]
                if members and done >= len(members):
                    return {
                        "status": "skipped",
                        "reason": f"{period} 竞赛成员统计已完成",
                    }

            previous_by_tag = {}
            previous_rows = execute_sql(
                active_db.conn,
                """SELECT player_tag, cumulative_value
                   FROM clan_games_member_snapshots
                   WHERE period < :period
                   ORDER BY period DESC""",
                {"period": period},
            ).fetchall()
            for raw_row in previous_rows:
                previous = row_to_dict(raw_row)
                previous_by_tag.setdefault(previous["player_tag"], previous)

        player_service = PlayerService(
            PlayerRepository(active_db.conn), active_db.transaction,
        )
        service = CocSyncService()
        for row in members:
            player_tag = row["player_tag"]
            try:
                player = service.fetch_player(player_tag)
                player_service.update_from_coc(map_player(player, set(config.ALLIANCE_CLAN_TAGS)))
                cumulative = _achievement_value(player, "Games Champion")
                previous = previous_by_tag.get(player_tag)
                complete = (
                    previous is not None
                    and cumulative >= int(previous["cumulative_value"] or 0)
                )
                points = cumulative - int(previous["cumulative_value"] or 0) if complete else None
                with active_db.transaction():
                    execute_sql(
                        active_db.conn,
                        """INSERT INTO clan_games_member_snapshots
                           (period, player_tag, player_name, clan_tag, cumulative_value,
                            points, complete, fetched_at)
                           VALUES (:period, :player_tag, :player_name, :clan_tag,
                                   :cumulative_value, :points, :complete, :fetched_at)
                           ON CONFLICT(period, player_tag) DO UPDATE SET
                               player_name = excluded.player_name,
                               clan_tag = excluded.clan_tag,
                               cumulative_value = excluded.cumulative_value,
                               points = excluded.points,
                               complete = excluded.complete,
                               fetched_at = excluded.fetched_at""",
                        {
                            "period": period,
                            "player_tag": player_tag,
                            "player_name": player.get("name"),
                            "clan_tag": normalize_tag((player.get("clan") or {}).get("tag")),
                            "cumulative_value": cumulative,
                            "points": points,
                            "complete": int(complete),
                            "fetched_at": fetched_at,
                        },
                    )
                success += 1
            except Exception as exc:  # noqa: BLE001 - 单玩家失败隔离
                failed += 1
                print(f"[warn] 竞赛统计 {player_tag} 同步失败：{exc}", file=sys.stderr)
            if PLAYER_DETAIL_REQUEST_DELAY_SECONDS:
                time.sleep(PLAYER_DETAIL_REQUEST_DELAY_SECONDS)

    if not success and failed:
        return {"status": "failed", "reason": f"全部 {failed} 名玩家竞赛统计失败"}
    suffix = f"，失败 {failed}" if failed else ""
    action = "竞赛结束基准" if baseline_only else "竞赛成员"
    return {"status": "success", "reason": f"{period} {action} {success}{suffix}"}


def _run_member_combat_stats(db=None) -> dict:
    """补齐历史档案的逐玩家事实；成员摘要在 API 查询时实时派生。"""
    from modules.player.member_stats import materialize_cached_war_facts

    with _task_database(db) as active_db:
        with active_db.transaction():
            count = materialize_cached_war_facts(active_db.conn)
    return {"status": "success", "reason": f"物化 {count} 场普通战玩家事实"}


def _run_cwl_assembly(
    force: bool = False,
    now: datetime | None = None,
    *,
    db=None,
) -> dict:
    with _task_database(db) as active_db:
        return _run_cwl_assembly_with_database(active_db, force=force, now=now)


def _run_cwl_assembly_with_database(
    db,
    force: bool = False,
    now: datetime | None = None,
) -> dict:
    """生成正式名单月度快照，并按部落刷新集结检查缓存。"""
    from modules.coc_sync.cwl_assembly import (
        compare_roster_members,
        parse_published_roster,
        published_sheet_name,
        roster_content_hash,
        roster_membership_signature,
    )
    from modules.coc_sync.official.mapper import normalize_tag
    from modules.coc_sync.service import CocSyncService
    from shared.io_adapter.tencent_doc import TencentDocAdapter

    local_now = (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TZ)
    period = local_now.strftime("%Y-%m")
    window_start = local_now.replace(day=1, hour=14, minute=0, second=0, microsecond=0)
    window_end = local_now.replace(day=3, hour=16, minute=0, second=0, microsecond=0)
    if not force and local_now < window_start:
        return {"status": "skipped", "reason": f"{period} 集结检查将在 1 日 14:00 开始"}

    with db.transaction(write=False):
        teams = [row_to_dict(row) for row in execute_sql(
            db.conn,
            """SELECT period, team_index, team_alias, team_name, clan_tag,
                      category, member_count, league_level, leader
               FROM league_teams
               WHERE period = :period AND category IN ('combat', 'shell')
               ORDER BY team_index""",
            {"period": period},
        ).fetchall()]
        snapshot = row_to_dict(execute_sql(
            db.conn,
            "SELECT * FROM cwl_roster_snapshots WHERE period = :period AND is_active = 1",
            {"period": period},
        ).fetchone())
    if not teams:
        return {"status": "skipped", "reason": f"{period} 无 league_teams 联赛队伍"}

    attempted_at = local_now.astimezone(timezone.utc).isoformat(timespec="seconds")

    if not force and local_now >= window_end and snapshot is None:
        return {"status": "skipped", "reason": f"{period} 集结窗口已结束且没有正式名单快照"}

    if snapshot is None or force:
        source_sheet = published_sheet_name(period)
        file_id = os.environ.get("PUBLISH_DOC_FILE_ID", "").strip()
        if not file_id:
            return {"status": "failed", "reason": "未配置 PUBLISH_DOC_FILE_ID"}
        try:
            rows = TencentDocAdapter().read_sheet(file_id, source_sheet)
            roster = parse_published_roster(rows, teams)
            missing_leaders = [
                team for team in roster.get("teams", []) if not team.get("leader_name")
            ]
            if missing_leaders:
                profile_service = CocSyncService()
                for team in missing_leaders:
                    try:
                        profile = profile_service.fetch_clan_profile(team["clan_tag"])
                        team["leader_name"] = str(profile.get("leader_name") or "").strip()
                    except Exception:  # noqa: BLE001 - 抬头补充失败不应阻断正式成员快照
                        pass
        except Exception as exc:  # noqa: BLE001 - 失败不能写入半成品快照
            return {"status": "failed", "reason": f"正式名单快照失败：{exc}"}

        content_hash = roster_content_hash(roster)
        previous_roster = None
        if snapshot is not None:
            try:
                previous_roster = json.loads(snapshot["data_json"])
            except (KeyError, TypeError, json.JSONDecodeError):
                previous_roster = None
        preserve_assembly = (
            previous_roster is not None
            and roster_membership_signature(previous_roster)
            == roster_membership_signature(roster)
        )
        snapshot_payload = json.dumps(roster, ensure_ascii=False)
        with db.transaction():
            next_revision = row_to_dict(execute_sql(
                db.conn,
                """SELECT COALESCE(MAX(revision), 0) + 1 AS next_revision
                   FROM cwl_roster_snapshots WHERE period = :period""",
                {"period": period},
            ).fetchone())["next_revision"]
            execute_sql(
                db.conn,
                """UPDATE cwl_roster_snapshots SET is_active = 0
                   WHERE period = :period AND is_active = 1""",
                {"period": period},
            )
            snapshot_id = row_to_dict(execute_sql(
                db.conn,
                """INSERT INTO cwl_roster_snapshots
                   (period, revision, is_active, source_sheet, content_hash, data_json, created_at)
                   VALUES (:period, :revision, 1, :source_sheet, :content_hash, :data_json, :created_at)
                   RETURNING id""",
                {
                    "period": period, "revision": next_revision,
                    "source_sheet": source_sheet, "content_hash": content_hash,
                    "data_json": snapshot_payload, "created_at": attempted_at,
                },
            ).fetchone())["id"]
            if snapshot is not None and not preserve_assembly:
                execute_sql(
                    db.conn,
                    "DELETE FROM cwl_assembly_cache WHERE period = :period",
                    {"period": period},
                )
        snapshot = {
            "id": snapshot_id,
            "period": period,
            "revision": next_revision,
            "data_json": snapshot_payload,
        }

    try:
        roster = json.loads(snapshot["data_json"])
    except (KeyError, TypeError, json.JSONDecodeError):
        return {"status": "failed", "reason": "正式名单快照内容损坏"}

    # 截止时冻结尚未开启的部落；此后日常任务不再发外部请求。
    if not force and local_now >= window_end:
        changed = 0
        for team in roster.get("teams", []):
            clan_tag = normalize_tag(team.get("clan_tag"))
            with db.transaction(write=False):
                existing = row_to_dict(execute_sql(
                    db.conn,
                    "SELECT locked_at FROM cwl_assembly_cache "
                    "WHERE period = :period AND clan_tag = :clan_tag",
                    {"period": period, "clan_tag": clan_tag},
                ).fetchone())
            if existing and existing["locked_at"]:
                continue
            with db.transaction():
                execute_sql(
                    db.conn,
                    """INSERT INTO cwl_assembly_cache
                       (period, clan_tag, roster_snapshot_id, team_index, team_alias,
                        team_name, category, status, data_json, error, updated_at,
                        attempted_at, locked_at)
                       VALUES (:period, :clan_tag, :snapshot_id, :team_index, :team_alias,
                               :team_name, :category, 'cutoff', NULL, NULL, NULL,
                               :attempted_at, :locked_at)
                       ON CONFLICT(period, clan_tag) DO UPDATE SET
                           status = 'cutoff',
                           attempted_at = excluded.attempted_at,
                           locked_at = excluded.locked_at""",
                    {
                        "period": period, "clan_tag": clan_tag,
                        "snapshot_id": snapshot["id"], "team_index": team.get("team_index"),
                        "team_alias": team.get("team_alias") or clan_tag,
                        "team_name": team.get("team_name"),
                        "category": team.get("category") or "combat",
                        "attempted_at": attempted_at, "locked_at": attempted_at,
                    },
                )
            changed += 1
        return {"status": "skipped", "reason": f"{period} 集结窗口已结束，冻结 {changed} 个部落"}

    service = CocSyncService()
    success = failed = locked = skipped = 0
    for team in roster.get("teams", []):
        clan_tag = normalize_tag(team.get("clan_tag"))
        with db.transaction(write=False):
            cached = row_to_dict(execute_sql(
                db.conn,
                "SELECT * FROM cwl_assembly_cache "
                "WHERE period = :period AND clan_tag = :clan_tag",
                {"period": period, "clan_tag": clan_tag},
            ).fetchone())
        if cached and cached.get("locked_at"):
            skipped += 1
            continue

        try:
            members = service.fetch_clan_members(clan_tag, team.get("team_name"))
            comparison = compare_roster_members(
                team.get("members") or [],
                members,
                team.get("substitutes") or [],
            )
        except Exception as exc:  # noqa: BLE001 - 单部落失败隔离并保留成功缓存
            failed += 1
            with db.transaction():
                if cached:
                    execute_sql(
                        db.conn,
                        """UPDATE cwl_assembly_cache
                           SET error = :error, attempted_at = :attempted_at
                           WHERE period = :period AND clan_tag = :clan_tag""",
                        {
                            "error": str(exc), "attempted_at": attempted_at,
                            "period": period, "clan_tag": clan_tag,
                        },
                    )
                else:
                    execute_sql(
                        db.conn,
                        """INSERT INTO cwl_assembly_cache
                           (period, clan_tag, roster_snapshot_id, team_index, team_alias,
                            team_name, category, status, data_json, error, updated_at,
                            attempted_at, locked_at)
                           VALUES (:period, :clan_tag, :snapshot_id, :team_index,
                                   :team_alias, :team_name, :category, 'error', NULL,
                                   :error, NULL, :attempted_at, NULL)""",
                        {
                            "period": period, "clan_tag": clan_tag,
                            "snapshot_id": snapshot["id"],
                            "team_index": team.get("team_index"),
                            "team_alias": team.get("team_alias") or clan_tag,
                            "team_name": team.get("team_name"),
                            "category": team.get("category") or "combat",
                            "error": str(exc), "attempted_at": attempted_at,
                        },
                    )
            continue

        status = "checking"
        locked_at = None
        group_error = None
        try:
            group = service.fetch_cwl_group(team)
            if group and group.get("season") == period:
                status = "started"
                locked_at = attempted_at
                locked += 1
        except Exception as exc:  # noqa: BLE001 - 成员结果仍可成功缓存，下轮重试开赛检测
            group_error = f"联赛开启状态查询失败：{exc}"

        payload = {**team, **comparison}
        with db.transaction():
            execute_sql(
                db.conn,
                """INSERT INTO cwl_assembly_cache
                   (period, clan_tag, roster_snapshot_id, team_index, team_alias,
                    team_name, category, status, data_json, error, updated_at,
                    attempted_at, locked_at)
                   VALUES (:period, :clan_tag, :snapshot_id, :team_index, :team_alias,
                           :team_name, :category, :status, :data_json, :error,
                           :updated_at, :attempted_at, :locked_at)
                   ON CONFLICT(period, clan_tag) DO UPDATE SET
                       roster_snapshot_id = excluded.roster_snapshot_id,
                       team_index = excluded.team_index,
                       team_alias = excluded.team_alias,
                       team_name = excluded.team_name,
                       category = excluded.category,
                       status = excluded.status,
                       data_json = excluded.data_json,
                       error = excluded.error,
                       updated_at = excluded.updated_at,
                       attempted_at = excluded.attempted_at,
                       locked_at = excluded.locked_at""",
                {
                    "period": period, "clan_tag": clan_tag,
                    "snapshot_id": snapshot["id"],
                    "team_index": team.get("team_index"),
                    "team_alias": team.get("team_alias") or clan_tag,
                    "team_name": team.get("team_name"),
                    "category": team.get("category") or "combat",
                    "status": status,
                    "data_json": json.dumps(payload, ensure_ascii=False),
                    "error": group_error, "updated_at": attempted_at,
                    "attempted_at": attempted_at, "locked_at": locked_at,
                },
            )
        success += 1

    if not success and failed:
        return {"status": "failed", "reason": f"全部 {failed} 个待检查部落同步失败"}
    suffix = f"，失败 {failed}" if failed else ""
    if locked:
        suffix += f"，本轮冻结 {locked}"
    if skipped:
        suffix += f"，已冻结跳过 {skipped}"
    return {"status": "success", "reason": f"检查 {success} 个联赛部落{suffix}"}


def _run_cwl(force: bool = False, *, db=None) -> dict:
    """只从已完整的本地 CWL 原始档案重建 league_results。"""
    today = datetime.now(BUSINESS_TZ)
    if not force and today.day != 12:
        return {"status": "skipped", "reason": f"非12号（今天{today.day}号），跳过"}
    period = today.strftime("%Y-%m")
    with _task_database(db) as active_db:
        with active_db.transaction(write=False):
            teams = _cwl_live_teams_for_period(active_db, period)
        if not teams:
            return {"status": "skipped", "reason": f"{period} 无 league_teams 联赛队伍"}
        with active_db.transaction():
            complete, written = _refresh_cwl_projections(
                active_db, teams, period,
                today.astimezone(timezone.utc).isoformat(timespec="seconds"),
            )
    if not complete:
        return {"status": "skipped", "reason": f"{period} 尚无完整 CWL 原始档案"}
    return {"status": "success", "reason": f"{period} 完整分组 {complete}，重建 {written} 条战绩投影"}


def _run_war_layout(
    *,
    collection_batch_id: str | None = None,
    defer_partial_draft: bool = False,
) -> dict:
    """增量采集阵型，创建草稿并按配置决定是否群发。"""
    from modules.war_layout.scheduler_job import build_http_service, run_job
    from modules.war_layout.settings import WarLayoutSettings

    settings = WarLayoutSettings.from_env()
    settings.validate_schedule()
    if not settings.enabled:
        return {"status": "skipped", "reason": "WAR_LAYOUT_ENABLED 未启用"}
    settings.validate_x()
    settings.validate_wechat()
    Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(settings.db_path))
    try:
        service = build_http_service(connection, settings)
        # Keep the scheduler in draft-only mode unless the explicit
        # WAR_LAYOUT_AUTO_MASS_SEND switch is enabled.
        result = run_job(
            service,
            settings,
            dry_run=False,
            collection_batch_id=collection_batch_id,
            defer_partial_draft=defer_partial_draft,
        )
    finally:
        connection.close()
    if result["status"] != "success":
        return result
    if result.get("mass_send_msg_id"):
        reason = f"群发已提交：帖子 {result['posts']}，阵型 {result['layouts']}"
    elif result.get("draft_media_id"):
        reason = f"仅创建草稿：帖子 {result['posts']}，阵型 {result['layouts']}"
    else:
        reason = f"无新增阵型：帖子 {result['posts']}"
    return {**result, "reason": reason}


def _run_sync_shadow_plan(db=None) -> dict:
    """Build M4 shadow tasks from local subscriptions without external I/O."""
    from modules.sync_queue.planner import ShadowSyncPlanner, format_planner_reason

    if _queue_live_types():
        return {
            "status": "skipped",
            "reason": "已有 live 资源类型，请使用 sync_queue_plan 避免回滚目标模式",
        }
    with _task_database(db) as active_db:
        result = ShadowSyncPlanner(active_db.conn, active_db.transaction).run()
    return {
        "status": "success",
        "reason": format_planner_reason(result),
        "planner": result,
    }


def _run_sync_queue_plan(db=None) -> dict:
    """Reconcile all targets and create live/shadow tasks by cut-over type."""
    from modules.sync_queue.config import active_live_resource_types
    from modules.sync_queue.planner import SyncPlanner, format_planner_reason

    with _task_database(db) as active_db:
        result = SyncPlanner(active_db.conn, active_db.transaction).run(
            live_resource_types=active_live_resource_types(),
        )
    return {
        "status": "success",
        "reason": format_planner_reason(result),
        "planner": result,
    }


# ═══════════════════════════════════════════════════════════════════════
# 任务注册表
# ═══════════════════════════════════════════════════════════════════════

JOBS = {
    "current_wars": {
        "name": "当前部落战",
        "interval": 2,
        "run": _run_current_wars,
        "use_scheduler_db": True,
    },
    "cwl_live": {
        "name": "CWL实时看板",
        "interval": 2,
        "run": _run_cwl_live,
        "use_scheduler_db": True,
    },
    "cwl_assembly": {
        "name": "CWL集结检查",
        "interval": 5,
        "run": _run_cwl_assembly,
        "use_scheduler_db": True,
    },
    "farm_stats": {
        "name": "互刷部落统计",
        "interval": 30,
        "run": _run_farm_stats,
        "use_scheduler_db": True,
    },
    "farm_monitor": {
        "name": "互刷部落监控",
        "interval": 1,
        "run": _run_farm_monitor,
        "use_scheduler_db": True,
    },
    "coc_sync": {
        "name": "COC玩家档案",
        "interval": 360,
        "run": _run_coc_sync,
        "use_scheduler_db": True,
    },
    "player_details": {
        "name": "COC玩家详情",
        "interval": 1440,
        "include_in_all": False,
        "run": _run_player_details,
        "use_scheduler_db": True,
    },
    "member_combat_stats": {
        "name": "成员战斗摘要",
        "interval": 1440,
        "run": _run_member_combat_stats,
        "use_scheduler_db": True,
    },
    "capital_raid_status": {
        "name": "都城突袭状态",
        "interval": 10,
        "run": _run_capital_raid_status,
        "use_scheduler_db": True,
    },
    "capital_member_stats": {
        "name": "都城成员贡献",
        "interval": 360,
        "include_in_all": False,
        "run": _run_capital_member_stats,
        "use_scheduler_db": True,
    },
    "clan_games_stats": {
        "name": "竞赛成员贡献",
        "interval": 360,
        "include_in_all": False,
        "run": _run_clan_games_stats,
        "use_scheduler_db": True,
    },
    "cwl": {
        "name": "CWL联赛战绩",
        "interval": 1440,
        "run": _run_cwl,
        "use_scheduler_db": True,
    },
    "sync_shadow_plan": {
        "name": "M4同步影子规划",
        "interval": SYNC_QUEUE_SHADOW_INTERVAL_MINUTES,
        "enabled_default": os.getenv("SYNC_QUEUE_SHADOW_ENABLED", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        "include_in_all": False,
        "run": _run_sync_shadow_plan,
        "use_scheduler_db": True,
    },
    "sync_queue_plan": {
        "name": "M4同步队列规划",
        "interval": SYNC_QUEUE_PLAN_INTERVAL_MINUTES,
        "enabled_default": os.getenv("SYNC_QUEUE_PLANNER_ENABLED", "false").strip().lower()
        in ("1", "true", "yes", "on"),
        "include_in_all": False,
        "run": _run_sync_queue_plan,
        "use_scheduler_db": True,
    },
    "war_layout": {
        "name": "公众号阵型更新",
        "interval": 1440,
        "daily_at": os.getenv("WAR_LAYOUT_DAILY_TIME", "09:00").strip(),
        "daily_retry_limit": 3,
        "retry_delay_minutes": 60,
        "enabled_default": os.getenv("WAR_LAYOUT_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on"),
        # `--once all` is commonly used for data refreshes. Never make that
        # broad command publish an external message.
        "include_in_all": False,
        "run": _run_war_layout,
    },
}


# ═══════════════════════════════════════════════════════════════════════
# 状态读写
# ═══════════════════════════════════════════════════════════════════════

def _open_db():
    """Create the Core engine; bootstrap the existing SQLite schema during transition.

    PostgreSQL schema creation remains an explicit Alembic deployment step.  This
    process does not fall back to the configured SQLite file when DATABASE_URL points
    elsewhere.
    """
    database = CoreDatabase()
    if not database._is_sqlite:
        return database

    validate_legacy_sqlite_target(config.DB_PATH, component="Scheduler")
    database_path = database.engine.url.database
    if database_path in {None, "", ":memory:"}:
        database.dispose()
        legacy = Database(":memory:")
        legacy.init_schema()
        return legacy

    legacy = Database(database_path)
    try:
        _initialize_scheduler_schema(legacy)
    except Exception:
        legacy.close()
        database.dispose()
        raise
    legacy.close()
    return database


def _initialize_scheduler_schema(
    database,
    *,
    sleep=time.sleep,
    max_attempts: int = 4,
) -> None:
    """Retry SQLite schema bootstrap after transient contention with live writers."""
    for attempt in range(max_attempts):
        try:
            database.init_schema()
            return
        except sqlite3.OperationalError as exc:
            message = str(exc).lower()
            is_busy = any(
                marker in message
                for marker in ("database is locked", "database table is locked")
            )
            if not is_busy or attempt + 1 >= max_attempts:
                raise
            try:
                database.conn.rollback()
            except Exception:  # noqa: BLE001 - preserve the original lock error
                pass
            delay = min(2 ** attempt, 8)
            print(
                "scheduler: database busy during SQLite schema bootstrap; "
                f"retrying in {delay}s ({attempt + 1}/{max_attempts - 1})",
                file=sys.stderr,
                flush=True,
            )
            sleep(delay)


@contextmanager
def _opened_scheduler_session():
    """Open a scoped database session for a CLI command or the scheduler loop."""
    database = _open_db()
    if isinstance(database, CoreDatabase):
        try:
            with database.session() as session:
                yield session
        finally:
            database.dispose()
        return

    try:
        yield database
    finally:
        database.close()


def _ensure_rows(db) -> None:
    """确保每个任务在 sync_jobs 中有一行（首次运行时补入）。"""
    with db.transaction():
        for job_id, job in JOBS.items():
            next_run_at = _next_run_iso(job) if job.get("daily_at") else None
            execute_sql(
                db.conn,
                """INSERT INTO sync_jobs
                   (job_id, job_name, interval_min, enabled, next_run_at, last_status)
                   VALUES (:job_id, :job_name, :interval_min, :enabled, :next_run_at, 'never')
                   ON CONFLICT(job_id) DO NOTHING""",
                {
                    "job_id": job_id, "job_name": job["name"],
                    "interval_min": job["interval"],
                    "enabled": int(job.get("enabled_default", True)),
                    "next_run_at": next_run_at,
                },
            )
            execute_sql(
                db.conn,
                "UPDATE sync_jobs SET job_name = :job_name WHERE job_id = :job_id",
                {"job_name": job["name"], "job_id": job_id},
            )


def _get_row(db, job_id: str) -> dict:
    with db.transaction(write=False):
        row = execute_sql(
            db.conn,
            "SELECT * FROM sync_jobs WHERE job_id = :job_id",
            {"job_id": job_id},
        ).fetchone()
    return row_to_dict(row) or {}


def _update(db, job_id: str, **fields) -> None:
    if not fields:
        return
    allowed_fields = {
        "enabled", "interval_min", "last_run_at", "next_run_at", "last_status",
        "last_error", "last_duration",
    }
    unknown_fields = set(fields) - allowed_fields
    if unknown_fields:
        raise ValueError(f"不支持更新 sync_jobs 字段：{', '.join(sorted(unknown_fields))}")
    sets = ", ".join(f"{field} = :{field}" for field in fields)
    with db.transaction():
        execute_sql(
            db.conn,
            f"UPDATE sync_jobs SET {sets} WHERE job_id = :job_id",
            {**fields, "job_id": job_id},
        )


# ═══════════════════════════════════════════════════════════════════════
# 核心：run_one + 主循环
# ═══════════════════════════════════════════════════════════════════════

def run_one(db, job_id: str, force: bool = False, *, scheduled: bool = False) -> dict:
    """执行单个任务并更新状态。返回执行结果 dict。"""
    job = JOBS[job_id]
    _update(db, job_id, last_status="running", last_error="")

    started_at = now_iso()
    attempt_started_at = datetime.fromisoformat(started_at)
    war_layout_attempts_before = 0
    if scheduled and job_id == "war_layout":
        war_layout_attempts_before = _count_job_runs_today(db, job_id, attempt_started_at)
        # If the process stops mid-run, don't immediately repeat a possibly
        # submitted draft when the scheduler restarts.
        _update(db, job_id, next_run_at=_next_run_iso(job, attempt_started_at))
    run_id: int | None = None
    try:
        run_id = start_job_run(
            db.conn, job_id, started_at, transaction=db.transaction,
        )
    except Exception as exc:  # noqa: BLE001 - 观测失败不能阻断业务任务
        print(f"[warn] 无法创建任务观测记录 {job_id}: {exc}", file=sys.stderr)

    start = time.monotonic()
    with capture_external_requests(job_id) as request_capture:
        try:
            run_fn = job["run"]
            accepts_force = job_id in {
                "current_wars", "cwl", "cwl_live", "cwl_assembly",
                "capital_raid_status", "capital_member_stats", "clan_games_stats",
            }
            if job.get("use_scheduler_db"):
                if accepts_force:
                    result = run_fn(force=force, db=db)
                else:
                    result = run_fn(db)
            elif accepts_force:
                result = run_fn(force=force)
            elif scheduled and job_id == "war_layout":
                retry_limit = int(job.get("daily_retry_limit", 0))
                local_run_date = attempt_started_at.astimezone(BUSINESS_TZ).date().isoformat()
                # Keep same-day discoveries together; on the last allowed
                # attempt the service flushes even if some authors still fail.
                result = run_fn(
                    collection_batch_id=f"scheduled:{local_run_date}",
                    defer_partial_draft=war_layout_attempts_before < retry_limit,
                )
            else:
                result = run_fn()
            duration = time.monotonic() - start
            status = result.get("status", "success")
            reason = result.get("reason", "")
            _update(
                db, job_id,
                last_status=status,
                last_duration=round(duration, 2),
                last_error=reason if status != "success" else "",
            )
            _increment(db, job_id, failed=(status == "failed"))
        except Exception as e:  # noqa: BLE001 —— 单任务隔离，兜住一切异常
            duration = time.monotonic() - start
            status = "failed"
            reason = str(e)
            _update(
                db, job_id,
                last_status=status,
                last_duration=round(duration, 2),
                last_error=reason,
            )
            _increment(db, job_id, failed=True)
            result = {"status": status, "reason": reason}

    if run_id is not None:
        try:
            finish_job_run(
                db.conn,
                run_id=run_id,
                job_id=job_id,
                finished_at=now_iso(),
                status=status,
                duration_ms=round(duration * 1000),
                reason=reason,
                events=request_capture.events,
                transaction=db.transaction,
            )
        except Exception as exc:  # noqa: BLE001 - 观测失败不能改变业务结果
            print(f"[warn] 无法完成任务观测记录 {job_id}: {exc}", file=sys.stderr)

    # 无论成败都推进 next_run_at，避免失败任务每轮被高频重试。
    # 阵型任务仅在 X/SocialData 的临时网络错误或 5xx 时，于当天延迟重试。
    if job.get("daily_at"):
        next_iso = _next_run_iso(job)
        if (
            scheduled
            and job_id == "war_layout"
            and _war_layout_failure_is_retryable(status, request_capture.events)
        ):
            attempts_today = _count_job_runs_today(db, job_id, attempt_started_at)
            if run_id is None:
                # Run history is best-effort; include this unrecorded attempt.
                attempts_today += 1
            retry_now = datetime.now(timezone.utc)
            if (
                attempts_today <= int(job.get("daily_retry_limit", 0))
                and retry_now.astimezone(BUSINESS_TZ).date()
                == attempt_started_at.astimezone(BUSINESS_TZ).date()
            ):
                retry_at = _next_daily_retry_at(
                    job,
                    retry_now,
                    int(job.get("retry_delay_minutes", 60)),
                )
                if retry_at is not None:
                    next_iso = retry_at
    else:
        interval = int(_get_row(db, job_id).get("interval_min") or JOBS[job_id]["interval"])
        next_at = datetime.now(timezone.utc).timestamp() + interval * 60
        next_iso = datetime.fromtimestamp(next_at, tz=timezone.utc).isoformat(timespec="seconds")
    _update(db, job_id, last_run_at=now_iso(), next_run_at=next_iso)

    return result


def _maybe_prune_observability(db) -> None:
    """每天清理一次旧观测明细；清理失败不影响调度。"""
    global _last_observability_prune_date
    today = datetime.now(timezone.utc).date().isoformat()
    if _last_observability_prune_date == today:
        return
    try:
        prune_observability_history(
            db.conn, retention_days=OBSERVABILITY_RETENTION_DAYS,
            transaction=db.transaction,
        )
    except Exception as exc:  # noqa: BLE001 - 观测维护失败不能阻断业务任务
        print(f"[warn] 观测历史清理失败: {exc}", file=sys.stderr)
        return
    _last_observability_prune_date = today


def _increment(db, job_id: str, failed: bool) -> None:
    """累计运行次数（失败额外累计失败次数）。"""
    with db.transaction():
        execute_sql(
            db.conn,
            """UPDATE sync_jobs
               SET run_count = run_count + 1,
                   fail_count = fail_count + :failed
               WHERE job_id = :job_id""",
            {"failed": int(failed), "job_id": job_id},
        )


def _parse_next_run_at(row: dict) -> float | None:
    """解析 next_run_at 为 epoch 秒；空/非法返回 None（表示到期立即执行）。"""
    val = row.get("next_run_at")
    if not val:
        return None
    try:
        return datetime.fromisoformat(val).timestamp()
    except (ValueError, TypeError):
        return None


def _next_run_iso(job: dict, now: datetime | None = None) -> str:
    """Return the next fixed business-time run as an aware UTC timestamp."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TZ)
    hour, minute = (int(part) for part in job["daily_at"].split(":"))
    target = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= local_now:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc).isoformat(timespec="seconds")


def _next_daily_retry_at(
    job: dict,
    now: datetime,
    delay_minutes: int,
) -> str | None:
    """Return a same-day retry time, or None when the next daily run should win."""
    local_now = now.astimezone(BUSINESS_TZ)
    candidate = local_now + timedelta(minutes=delay_minutes)
    hour, minute = (int(part) for part in job["daily_at"].split(":"))
    next_daily = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if next_daily <= local_now:
        next_daily += timedelta(days=1)
    if candidate.date() != local_now.date() or candidate >= next_daily:
        return None
    return candidate.astimezone(timezone.utc).isoformat(timespec="seconds")


def _count_job_runs_today(db, job_id: str, now: datetime | None = None) -> int:
    """Count persisted attempts in the current Beijing calendar day."""
    local_now = (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TZ)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    with db.transaction(write=False):
        row = execute_sql(
            db.conn,
            """SELECT COUNT(*) FROM sync_job_runs
               WHERE job_id = :job_id
                 AND started_at >= :day_start
                 AND started_at < :day_end""",
            {
                "job_id": job_id,
                "day_start": day_start.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "day_end": day_end.astimezone(timezone.utc).isoformat(timespec="seconds"),
            },
        ).fetchone()
    return int(row[0] or 0)


def _war_layout_failure_is_retryable(status: str, events: list) -> bool:
    """Retry transient X/SocialData source and layout-image request failures."""
    if status != "failed":
        return False
    retryable_providers = {"socialdata", "x_api", "layout_image"}
    transient_outcomes = {"timeout", "network_error", "invalid_response", "error"}

    def field(event, name):
        return event.get(name) if isinstance(event, dict) else getattr(event, name, None)

    return any(
        field(event, "provider") in retryable_providers
        and (
            field(event, "outcome") in transient_outcomes
            or (
                field(event, "http_status") is not None
                and 500 <= field(event, "http_status") <= 599
            )
        )
        for event in events
    )


def _resume_war_layout_retry_for_today(db, now: datetime | None = None) -> bool:
    """Restore today's pending transient retry after a scheduler deployment/restart."""
    job = JOBS["war_layout"]
    current_now = now or datetime.now(timezone.utc)
    retry_limit = int(job.get("daily_retry_limit", 0))
    attempts_today = _count_job_runs_today(db, "war_layout", current_now)
    if attempts_today < 1 or attempts_today >= 1 + retry_limit:
        return False

    local_now = current_now.astimezone(BUSINESS_TZ)
    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1)
    with db.transaction(write=False):
        last_run = execute_sql(
            db.conn,
            """SELECT id, started_at, finished_at, status FROM sync_job_runs
               WHERE job_id = :job_id
                 AND started_at >= :day_start
                 AND started_at < :day_end
               ORDER BY started_at DESC, id DESC
               LIMIT 1""",
            {
                "job_id": "war_layout",
                "day_start": day_start.astimezone(timezone.utc).isoformat(timespec="seconds"),
                "day_end": day_end.astimezone(timezone.utc).isoformat(timespec="seconds"),
            },
        ).fetchone()
        if not last_run:
            return False
        last_run = row_to_dict(last_run) or {}
        if last_run.get("status") != "failed" or not last_run.get("finished_at"):
            return False
        event_rows = execute_sql(
            db.conn,
            """SELECT provider, outcome, http_status
               FROM external_request_events WHERE run_id = :run_id""",
            {"run_id": last_run["id"]},
        ).fetchall()
        events = [row_to_dict(event) or {} for event in event_rows]

    if not _war_layout_failure_is_retryable("failed", events):
        return False
    finished_at = datetime.fromisoformat(last_run["finished_at"])
    if finished_at.astimezone(BUSINESS_TZ).date() != local_now.date():
        return False
    retry_at = _next_daily_retry_at(
        job, finished_at, int(job.get("retry_delay_minutes", 60)),
    )
    if retry_at is None:
        return False

    scheduled_at = _parse_next_run_at(_get_row(db, "war_layout"))
    retry_timestamp = datetime.fromisoformat(retry_at).timestamp()
    if scheduled_at is None or scheduled_at > retry_timestamp:
        _update(db, "war_layout", next_run_at=retry_at)
        return True
    return False


def loop() -> None:
    """常驻主循环。"""
    with _opened_scheduler_session() as db:
        _ensure_rows(db)
        runtime_identity = capture_runtime_identity("scheduler")
        try:
            interrupted = interrupt_running_job_runs(
                db.conn, interrupted_at=runtime_identity.started_at,
                exclude_job_prefixes=("sync_worker:",),
                transaction=db.transaction,
            )
            if interrupted:
                print(f"[{now_iso()}] 已收口上一进程遗留任务 {interrupted} 条")
        except Exception as exc:  # noqa: BLE001 - 观测恢复失败不能阻断调度
            print(f"[warn] 无法收口上一进程遗留任务: {exc}", file=sys.stderr)
        record_service_runtime(
            db.conn, runtime_identity, transaction=db.transaction,
        )
        try:
            if _resume_war_layout_retry_for_today(db):
                print(f"[{now_iso()}] 已恢复今天的阵型采集重试计划")
        except Exception as exc:  # noqa: BLE001 - retry recovery is best-effort
            print(f"[warn] 无法恢复阵型采集重试计划: {exc}", file=sys.stderr)
        print(
            f"[{now_iso()}] 调度器启动，轮询间隔 {POLL_SECONDS}s，"
            f"版本 {runtime_identity.release_version}，提交 {runtime_identity.git_commit[:12]}"
        )
        while True:
            _maybe_prune_observability(db)
            touch_service_runtime(db.conn, "scheduler", transaction=db.transaction)
            now_ts = datetime.now(timezone.utc).timestamp()
            for job_id, job in JOBS.items():
                row = _get_row(db, job_id)
                if not row.get("enabled", 1):
                    continue
                next_ts = _parse_next_run_at(row)
                if next_ts is not None and now_ts < next_ts:
                    continue
                retry_limit = job.get("daily_retry_limit")
                if (
                    retry_limit is not None
                    and _count_job_runs_today(db, job_id) >= 1 + int(retry_limit)
                ):
                    # Recover safely if next_run_at was left due after a crash.
                    _update(db, job_id, next_run_at=_next_run_iso(job))
                    continue
                result = run_one(db, job_id, scheduled=True)
                touch_service_runtime(db.conn, "scheduler", transaction=db.transaction)
                print(f"[{now_iso()}] {job['name']}({job_id}): {result.get('status')} {result.get('reason', '')}")
            touch_service_runtime(db.conn, "scheduler", transaction=db.transaction)
            time.sleep(POLL_SECONDS)


# ═══════════════════════════════════════════════════════════════════════
# CLI 管理命令
# ═══════════════════════════════════════════════════════════════════════

def cmd_once(job_id: str, force: bool) -> None:
    with _opened_scheduler_session() as db:
        _ensure_rows(db)
        targets = [jid for jid, job in JOBS.items() if job.get("include_in_all", True)] if job_id == "all" else [job_id]
        for jid in targets:
            if jid not in JOBS:
                print(f"未知任务: {jid}", file=sys.stderr)
                continue
            # 手动执行 current_wars 的语义是立即全量刷新，不受状态限频影响。
            result = run_one(db, jid, force=(force or jid == "current_wars"))
            print(f"{JOBS[jid]['name']}({jid}): {result.get('status')} {result.get('reason', '')}")


def cmd_list() -> None:
    with _opened_scheduler_session() as db:
        _ensure_rows(db)
        with db.transaction(write=False):
            rows = [row_to_dict(row) for row in execute_sql(
                db.conn, "SELECT * FROM sync_jobs ORDER BY job_id",
            ).fetchall()]
        if not rows:
            print("（无任务记录）")
            return
        header = f"{'job_id':<12} {'job_name':<14} {'interval':>8} {'enabled':>7} {'status':<8} {'run':>5} {'fail':>5} {'duration':>8}  last_run_at"
        print(header)
        print("-" * len(header))
        for r in rows:
            print(
                f"{r['job_id']:<12} {r['job_name'] or '':<14} "
                f"{r['interval_min']:>8} {r['enabled']:>7} {r['last_status'] or 'never':<8} "
                f"{r['run_count']:>5} {r['fail_count']:>5} "
                f"{r['last_duration'] if r['last_duration'] is not None else '-':>8}  "
                f"{r['last_run_at'] or '-'}"
            )
            if r["last_error"]:
                print(f"  └─ error: {r['last_error']}")


def cmd_enable(job_id: str, enabled: bool) -> None:
    with _opened_scheduler_session() as db:
        _ensure_rows(db)
        if job_id not in JOBS:
            print(f"未知任务: {job_id}", file=sys.stderr)
            return
        fields = {"enabled": 1 if enabled else 0}
        if enabled and JOBS[job_id].get("daily_at"):
            fields["next_run_at"] = _next_run_iso(JOBS[job_id])
        _update(db, job_id, **fields)
        print(f"{JOBS[job_id]['name']}({job_id}): {'已启用' if enabled else '已停用'}")


def cmd_set_interval(job_id: str, minutes: int) -> None:
    if minutes <= 0:
        print("间隔必须为正整数（分钟）", file=sys.stderr)
        return
    with _opened_scheduler_session() as db:
        _ensure_rows(db)
        if job_id not in JOBS:
            print(f"未知任务: {job_id}", file=sys.stderr)
            return
        _update(db, job_id, interval_min=minutes)
        print(f"{JOBS[job_id]['name']}({job_id}): 间隔已设为 {minutes} 分钟")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="周期数据刷新调度器")
    parser.add_argument("--once", metavar="JOB|all", default=None, help="单次执行指定任务或 all")
    parser.add_argument(
        "--force",
        action="store_true",
        help="配合 --once：cwl 跳过 12 号判断；cwl_live/cwl_assembly 跳过月初窗口判断",
    )
    parser.add_argument("--list", action="store_true", help="查看所有任务状态")
    parser.add_argument("--enable", metavar="JOB", default=None, help="启用任务")
    parser.add_argument("--disable", metavar="JOB", default=None, help="停用任务")
    parser.add_argument("--set-interval", metavar="JOB", nargs=2, default=None,
                        help="调整任务间隔：JOB 分钟数（如 farm_stats 60）")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.list:
        cmd_list()
        return 0
    if args.once:
        cmd_once(args.once, args.force)
        return 0
    if args.enable:
        cmd_enable(args.enable, True)
        return 0
    if args.disable:
        cmd_enable(args.disable, False)
        return 0
    if args.set_interval:
        job_id, minutes = args.set_interval
        try:
            minutes = int(minutes)
        except ValueError:
            print("间隔分钟数必须是整数", file=sys.stderr)
            return 1
        cmd_set_interval(job_id, minutes)
        return 0

    # 默认：loop 模式
    try:
        loop()
    except KeyboardInterrupt:
        print("\n调度器已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
