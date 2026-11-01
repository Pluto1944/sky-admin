"""CWL 集结检查的纯数据转换。

本模块不做网络或数据库 I/O：正式公示表解析、昵称规范化与成员比较都保持为
确定性纯函数，调度器负责腾讯文档、COC API 和 SQLite 编排。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from collections import Counter, defaultdict, deque
from typing import Any

from modules.coc_sync.official.mapper import normalize_tag

_SHELL_SCORE_SUFFIX = re.compile(r"\s+-?\d+(?:\.\d+)?\s*$")
_MANAGER_NOTE_SUFFIX = re.compile(r"\s*开战/捐兵给一份额外.*$")


def published_sheet_name(period: str) -> str:
    """把 ``YYYY-MM`` 转为正式公示子表名。"""
    year, month = period.split("-", 1)
    return f"{int(year) % 100:02d}.{int(month)}月联赛 报名结果"


def normalize_roster_name(value: Any, category: str) -> str:
    """做最小化昵称清理；壳子名单额外去掉发布时附加的末尾匹配值。"""
    name = "" if value is None else str(value).strip()
    if category == "shell":
        name = _SHELL_SCORE_SUFFIX.sub("", name).strip()
    return name


def normalize_member_match_name(value: Any) -> str:
    """返回用于集结核对的稳定昵称键。

    COC 昵称允许大小写、全角半角、空格、标点和 Emoji 混用；正式名单通常
    只保存昵称文本，不能因为这些展示差异就把同一玩家判成缺席。这里仅做
    确定性的字符标准化，不做拼写纠错或模糊相似度匹配，避免把不同玩家
    自动合并。
    """
    text = unicodedata.normalize("NFKC", "" if value is None else str(value))
    result: list[str] = []
    for char in text.casefold():
        codepoint = ord(char)
        category = unicodedata.category(char)
        # Emoji 组合中的变体选择符和零宽连接符没有可见名称语义。
        if codepoint == 0x200D or 0xFE00 <= codepoint <= 0xFE0F:
            continue
        # 空白、标点和符号（包括常见 Emoji）只影响展示，不参与匹配。
        if char.isspace() or category.startswith("P") or category.startswith("S"):
            continue
        result.append(char)
    return "".join(result)


def normalize_roster_heading(value: Any, label: str) -> str:
    """清理 Part4 抬头里的 ``首领:`` / ``管理:`` 前缀及管理说明。"""
    text = "" if value is None else str(value).strip()
    text = re.sub(rf"^{re.escape(label)}\s*[:：]\s*", "", text).strip()
    if label == "管理":
        text = _MANAGER_NOTE_SUFFIX.sub("", text).strip()
    return text


def roster_membership_signature(
    roster: dict,
) -> list[tuple[str | None, tuple[str, ...], tuple[str, ...]]]:
    """比较影响集结结果的正式成员与替补，忽略抬头元数据。"""
    return [
        (
            normalize_tag(team.get("clan_tag")),
            tuple(team.get("members") or []),
            tuple(team.get("substitutes") or []),
        )
        for team in roster.get("teams", [])
    ]


def parse_published_roster(rows: list[dict], teams: list[dict]) -> dict:
    """按当月 ``league_teams`` 从 Part4 表格解析正式名单和替补。

    每个队伍抬头的 ``col1`` 是 clan tag，随后 ``ceil(member_count / 5)``
    行的前五列是正式成员，第六列是不占正式容量的替补。人数不足时
    允许空单元格，但当月每个队伍抬头必须且只能出现
    一次，避免把残缺或错误月份的表格锁成正式快照。
    """
    if not rows:
        raise ValueError("正式名单子表为空")
    columns: list[str] = []
    for row in rows:
        for column in row:
            if column not in columns:
                columns.append(column)
    formal_columns = columns[:5]
    substitute_column = columns[5] if len(columns) > 5 else None
    if len(formal_columns) < 2 or "col1" not in formal_columns:
        raise ValueError("正式名单不是预期的 Part4 表格")

    headings: dict[str, list[int]] = defaultdict(list)
    for index, row in enumerate(rows):
        tag = normalize_tag(row.get("col1"))
        if tag and str(row.get("col1") or "").strip().startswith("#"):
            headings[tag].append(index)

    parsed_teams = []
    for team in teams:
        tag = normalize_tag(team.get("clan_tag"))
        if not tag:
            raise ValueError(f"队伍 {team.get('team_alias') or team.get('team_index')} 缺少部落标签")
        positions = headings.get(tag, [])
        if len(positions) != 1:
            raise ValueError(f"正式名单中部落 {tag} 抬头出现 {len(positions)} 次")

        heading = rows[positions[0]]
        start = positions[0] + 1
        capacity = max(0, int(team.get("member_count") or 0))
        member_rows = max(1, math.ceil(capacity / 5))
        names = []
        substitutes = []
        for row in rows[start:start + member_rows]:
            for column in formal_columns:
                name = normalize_roster_name(row.get(column), team.get("category") or "combat")
                if name:
                    names.append(name)
            if substitute_column:
                substitute = normalize_roster_name(row.get(substitute_column), "combat")
                if substitute:
                    substitutes.append(substitute)
        if not names:
            raise ValueError(f"正式名单中部落 {tag} 没有成员")

        parsed_teams.append({
            "team_index": team.get("team_index"),
            "team_alias": team.get("team_alias"),
            "team_name": team.get("team_name") or team.get("team_alias") or tag,
            "clan_tag": tag,
            "category": team.get("category") or "combat",
            "member_count": capacity,
            # leader_name 与 league_teams.leader 是同一位首领；正式表的官方完整
            # 昵称优先，缺失时才回退到配置简称。
            "leader_name": normalize_roster_heading(
                heading.get(formal_columns[3]) if len(formal_columns) > 3 else None,
                "首领",
            ) or str(team.get("leader") or "").strip(),
            "manager_names": normalize_roster_heading(
                heading.get(formal_columns[4]) if len(formal_columns) > 4 else None,
                "管理",
            ),
            "members": names,
            "substitutes": substitutes,
        })

    return {"teams": parsed_teams}


def roster_content_hash(roster: dict) -> str:
    payload = json.dumps(roster, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compare_roster_members(
    roster_names: list[str],
    current_members: list[dict],
    substitute_names: list[str] | None = None,
) -> dict:
    """按标准化昵称和出现次数比较正式名单、替补与当前成员。"""
    by_name: dict[str, deque] = defaultdict(deque)
    for member in current_members:
        name = str(member.get("account_name") or member.get("name") or "").strip()
        match_name = normalize_member_match_name(name)
        if match_name:
            by_name[match_name].append(member)

    present = []
    missing = []
    consumed = Counter()
    for position, roster_name in enumerate(roster_names, start=1):
        name = str(roster_name or "").strip()
        match_name = normalize_member_match_name(name)
        if match_name and by_name[match_name]:
            member = by_name[match_name].popleft()
            consumed[match_name] += 1
            present.append(_member_view(member, "present", position, name))
        else:
            missing.append({
                "name": name,
                "status": "missing",
                "roster_position": position,
                "player_tag": None,
                "role": None,
                "town_hall_level": None,
            })

    substitute_present = []
    substitute_missing = []
    for position, substitute_name in enumerate(substitute_names or [], start=1):
        name = str(substitute_name or "").strip()
        if not name:
            continue
        match_name = normalize_member_match_name(name)
        if match_name and by_name[match_name]:
            member = by_name[match_name].popleft()
            consumed[match_name] += 1
            substitute_present.append(
                _member_view(member, "substitute_present", position, name)
            )
        else:
            substitute_missing.append({
                "name": name,
                "status": "substitute_missing",
                "roster_position": position,
                "player_tag": None,
                "role": None,
                "town_hall_level": None,
            })

    extras = []
    seen_occurrences = Counter()
    for member in current_members:
        name = str(member.get("account_name") or member.get("name") or "").strip()
        match_name = normalize_member_match_name(name)
        if not match_name:
            continue
        seen_occurrences[match_name] += 1
        if seen_occurrences[match_name] > consumed[match_name]:
            extras.append(_member_view(member, "extra", None, name))

    return {
        "official_count": len(roster_names),
        "current_count": len([m for m in current_members if (m.get("account_name") or m.get("name"))]),
        "present_count": len(present),
        "missing_count": len(missing),
        "extra_count": len(extras),
        "substitute_count": len(substitute_present) + len(substitute_missing),
        "substitute_present_count": len(substitute_present),
        "substitute_missing_count": len(substitute_missing),
        "missing_members": missing,
        "substitute_missing_members": substitute_missing,
        "substitute_present_members": substitute_present,
        "extra_members": extras,
        "present_members": present,
    }


def _member_view(
    member: dict,
    status: str,
    roster_position: int | None,
    name: str,
) -> dict:
    return {
        "name": name,
        "status": status,
        "roster_position": roster_position,
        "player_tag": normalize_tag(member.get("player_tag") or member.get("tag")),
        "role": member.get("clan_role") or member.get("role"),
        "town_hall_level": member.get("town_hall_level") or member.get("townHallLevel"),
    }
