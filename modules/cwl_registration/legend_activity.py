"""编排后的泰坦联赛传奇进攻活跃告警。"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone

from modules.coc_sync.clashking.client import (
    fetch_current_legend_season,
    fetch_legend_day_attacks,
)

# Legend League permits at most eight attacks per player per league day.
LEGEND_ATTACKS_PER_DAY = 8
TAG_BATCH_SIZE = 100


def _normalize_tag(tag: str | None) -> str:
    return str(tag or "").strip().lstrip("#").upper()


def _is_titan_combat_team(team: dict) -> bool:
    if team.get("category") != "combat":
        return False
    labels = " ".join(
        str(team.get(key) or "") for key in ("league_level", "team_name", "name")
    ).casefold()
    return "titan" in labels or "泰坦" in labels


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _unavailable_report(members: list[dict], reason: str) -> dict:
    return {
        "state": "unavailable",
        "season_start": None,
        "season_end": None,
        "season_days": 0,
        "max_attacks": 0,
        "threshold_attacks": 0,
        "warning_ratio": None,
        "low_activity": [],
        "incomplete": [
            {
                **member,
                "available_days": 0,
                "observed_attacks": None,
                "reason": reason,
            }
            for member in members
        ],
    }


def collect_titan_legend_activity(
    team_results: list[dict], warning_ratio: float = 0.75,
) -> dict:
    """Check final Titan combat-team placements against the last full Legend season.

    The report is advisory only. Missing account tags, API days, or per-player
    entries remain incomplete and are never interpreted as zero attacks.
    """
    if not 0 < warning_ratio <= 1:
        raise ValueError("warning_ratio 必须大于 0 且不超过 1")

    titan_members = []
    for team in team_results:
        if not _is_titan_combat_team(team):
            continue
        team_name = team.get("team_name") or team.get("name") or "未命名队伍"
        clan_tag = team.get("clan_tag") or ""
        for key, role in (("members", "正式成员"), ("substitutes", "替补")):
            for member in team.get(key) or []:
                titan_members.append(
                    {
                        "team_name": team_name,
                        "clan_tag": clan_tag,
                        "account_name": member.get("account_name") or "未命名账号",
                        "player_tag": member.get("player_tag"),
                        "role": role,
                    }
                )
    if not titan_members:
        return {
            "state": "no_titan_members",
            "season_start": None,
            "season_end": None,
            "season_days": 0,
            "max_attacks": 0,
            "threshold_attacks": 0,
            "warning_ratio": warning_ratio,
            "low_activity": [],
            "incomplete": [],
        }

    unique_tags = list(dict.fromkeys(
        _normalize_tag(member["player_tag"])
        for member in titan_members
        if _normalize_tag(member["player_tag"])
    ))
    missing_tag_members = [
        {
            **member,
            "available_days": 0,
            "observed_attacks": None,
            "reason": "缺少 COC Tag",
        }
        for member in titan_members
        if not _normalize_tag(member["player_tag"])
    ]
    if not unique_tags:
        report = _unavailable_report(titan_members, "缺少 COC Tag，无法查询")
        return report

    try:
        current_season = fetch_current_legend_season(f"#{unique_tags[0]}")
    except Exception:
        current_season = None
    current_start = _parse_timestamp(
        current_season.get("seasonStart") if isinstance(current_season, dict) else None
    )
    current_end = _parse_timestamp(
        current_season.get("seasonEnd") if isinstance(current_season, dict) else None
    )
    if current_start is None or current_end is None or current_end <= current_start:
        report = _unavailable_report(
            [member for member in titan_members if _normalize_tag(member["player_tag"])],
            "无法获取当前传奇赛季起止时间",
        )
        report["incomplete"].extend(missing_tag_members)
        return report

    duration_seconds = (current_end - current_start).total_seconds()
    if duration_seconds % 86400 != 0:
        report = _unavailable_report(
            [member for member in titan_members if _normalize_tag(member["player_tag"])],
            "传奇赛季长度不是完整天数，无法安全计算窗口",
        )
        report["incomplete"].extend(missing_tag_members)
        return report

    season_days = int(duration_seconds // 86400)
    if season_days < 1:
        report = _unavailable_report(
            [member for member in titan_members if _normalize_tag(member["player_tag"])],
            "传奇赛季长度无效",
        )
        report["incomplete"].extend(missing_tag_members)
        return report

    current_start_day = current_start.date()
    season_start = current_start_day - timedelta(days=season_days)
    season_end = current_start_day - timedelta(days=1)
    days = [
        (season_start + timedelta(days=offset)).isoformat()
        for offset in range(season_days)
    ]
    max_attacks = season_days * LEGEND_ATTACKS_PER_DAY
    threshold_attacks = math.ceil(max_attacks * warning_ratio)

    tags_by_chunk = [
        unique_tags[index:index + TAG_BATCH_SIZE]
        for index in range(0, len(unique_tags), TAG_BATCH_SIZE)
    ]
    failed_chunks: set[int] = set()
    attacks_by_tag = {tag: 0 for tag in unique_tags}
    days_by_tag = {tag: 0 for tag in unique_tags}
    failed_day_by_chunk: dict[int, str] = {}

    # The endpoint accepts up to 100 tags per day. Sequential requests keep the
    # monthly CLI job below the provider's published rate limit.
    for day in days:
        for chunk_index, chunk in enumerate(tags_by_chunk):
            if chunk_index in failed_chunks:
                continue
            try:
                day_data = fetch_legend_day_attacks(day, [f"#{tag}" for tag in chunk])
            except Exception:
                day_data = None
            if day_data is None:
                failed_chunks.add(chunk_index)
                failed_day_by_chunk[chunk_index] = day
                continue
            for tag in chunk:
                if tag in day_data:
                    attacks_by_tag[tag] += day_data[tag]
                    days_by_tag[tag] += 1

    low_activity: list[dict] = []
    incomplete: list[dict] = list(missing_tag_members)
    for member in titan_members:
        tag = _normalize_tag(member["player_tag"])
        if not tag:
            continue
        available_days = days_by_tag[tag]
        detail = {
            **member,
            "player_tag": f"#{tag}",
            "available_days": available_days,
            "observed_attacks": attacks_by_tag[tag],
            "season_days": season_days,
            "max_attacks": max_attacks,
            "threshold_attacks": threshold_attacks,
        }
        if available_days != season_days:
            chunk_index = unique_tags.index(tag) // TAG_BATCH_SIZE
            failed_day = failed_day_by_chunk.get(chunk_index)
            if failed_day:
                detail["reason"] = f"ClashKing 请求在 {failed_day} 失败"
            else:
                detail["reason"] = "赛季内部分传奇日未返回该账号记录"
            incomplete.append(detail)
        elif attacks_by_tag[tag] < threshold_attacks:
            low_activity.append(detail)

    return {
        "state": "ok",
        "season_start": season_start.isoformat(),
        "season_end": season_end.isoformat(),
        "season_days": season_days,
        "max_attacks": max_attacks,
        "threshold_attacks": threshold_attacks,
        "warning_ratio": warning_ratio,
        "low_activity": low_activity,
        "incomplete": incomplete,
    }


def format_titan_legend_activity_report(report: dict) -> str:
    """Format the advisory for the arrangement CLI report."""
    lines = ["", "  泰坦联赛传奇进攻活跃检查："]
    if report.get("state") == "no_titan_members":
        lines.append("    当前编排没有泰坦联赛实战队伍成员。")
        return "\n".join(lines)

    if report.get("state") == "unavailable":
        lines.append("    数据不可用，名单编排不受影响；以下账号暂时无法判断：")
        for member in report.get("incomplete", []):
            lines.append(
                f"      {member['team_name']} {member['clan_tag']}｜"
                f"{member['account_name']} {member.get('player_tag') or ''}"
                f"（{member.get('role', '成员')}）｜"
                f"{member.get('reason') or '数据不可用'}"
            )
        return "\n".join(lines)

    season_start = report["season_start"]
    season_end = report["season_end"]
    max_attacks = report["max_attacks"]
    threshold = report["threshold_attacks"]
    ratio_percent = report["warning_ratio"] * 100
    lines.append(
        f"    检查赛季：{season_start} 至 {season_end}（最近一个完整赛季）；"
        f"满赛季上限 {max_attacks} 刀，告警线低于 {threshold} 刀（{ratio_percent:g}%）。"
    )

    low_activity = report.get("low_activity", [])
    if low_activity:
        lines.append(f"    低活跃告警（{len(low_activity)} 人）：")
        for member in low_activity:
            rate = member["observed_attacks"] * 100 / max_attacks if max_attacks else 0
            lines.append(
                f"      {member['team_name']} {member['clan_tag']}｜"
                f"{member['account_name']} {member['player_tag']}"
                f"（{member.get('role', '成员')}）｜"
                f"{member['observed_attacks']}/{max_attacks} 刀（{rate:.1f}%）"
            )
    else:
        lines.append("    没有成员低于告警线。")

    incomplete = report.get("incomplete", [])
    if incomplete:
        lines.append(f"    数据不完整、无法判断（{len(incomplete)} 人）：")
        for member in incomplete:
            attacks = member.get("observed_attacks")
            partial = (
                f"已记录 {attacks} 刀、覆盖 {member['available_days']}/"
                f"{member.get('season_days', report['season_days'])} 天；"
                if attacks is not None else ""
            )
            lines.append(
                f"      {member['team_name']} {member['clan_tag']}｜"
                f"{member['account_name']} {member.get('player_tag') or ''}"
                f"（{member.get('role', '成员')}）｜"
                f"{partial}{member.get('reason') or '缺少数据'}"
            )
    return "\n".join(lines)
