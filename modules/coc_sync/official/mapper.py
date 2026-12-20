"""coc_sync 字段映射（纯函数，无 IO，便于单测）。

把 COC 官方 API 返回的原始成员/玩家 dict 映射成 player 档案的"COC 组"标准字段。
后续要新增字段：优先靠 coc_raw JSON 快照兜底（零改表），只有需要 SQL 过滤/排序的
才在此提列并同步在 accounts 表加列。
"""
from __future__ import annotations

import json
from typing import Optional

from config import MEMBERSHIP_LEFT, MEMBERSHIP_MEMBER


def normalize_tag(tag: Optional[str]) -> Optional[str]:
    """规范化 Tag：去空白、大写、补 '#'。空值返回 None。"""
    if not tag or not str(tag).strip():
        return None
    t = str(tag).strip().upper()
    if not t.startswith("#"):
        t = "#" + t
    return t


def tag_comparison_key(tag: Optional[str]) -> Optional[str]:
    """返回 COC Tag 的比较键，不改写保存或展示时使用的原标签拼写。

    COC Tag 字符集中没有字母 O；历史配置中用 O 代替数字 0 的标签仍视为同一标签。
    """
    normalized = normalize_tag(tag)
    return normalized.replace("O", "0") if normalized else None


# 向后兼容别名（历史调用点仍可用 _norm_tag）
_norm_tag = normalize_tag


def map_member(member: dict, clan_tag: str, clan_name: Optional[str] = None) -> dict:
    """把 `/clans/{tag}/members` 的一个成员 dict 映射为 player 档案 COC 组字段。

    member 至少含 tag / name / role / expLevel / trophies / townHallLevel /
    league 等（由官方 API 决定，字段缺失时对应值为 None）。
    clan_tag / clan_name 由遍历上下文注入（成员条目本身不含所属部落 tag）。
    返回的 coc_raw 为 JSON 字符串（原始成员数据 + 部落上下文），供全量快照与扩展。
    """
    league = member.get("league") or {}
    raw = dict(member)
    raw["_clan_tag"] = _norm_tag(clan_tag)
    if clan_name:
        raw["_clan_name"] = clan_name

    return {
        "player_tag": normalize_tag(member.get("tag")),
        "account_name": member.get("name"),
        "exp_level": member.get("expLevel"),
        "trophies": member.get("trophies"),
        # /clans/{tag}/members 接口已直接返回 townHallLevel，无需再调 /players/{tag} 补齐。
        "town_hall_level": member.get("townHallLevel"),
        "league_name": league.get("name"),
        "clan_tag": normalize_tag(clan_tag),
        "clan_role": member.get("role"),
        "coc_raw": json.dumps(raw, ensure_ascii=False),
        "season_attack_wins": member.get("attackWins"),
        # 出现在部落成员列表 => 当前确在联盟部落内
        "membership_status": MEMBERSHIP_MEMBER,
    }


def map_player(player: dict, alliance_clan_tags: set[str]) -> dict:
    """把 `/players/{tag}` 响应映射为账号，并按当前部落判断联盟身份。"""
    clan = player.get("clan") or {}
    clan_tag = normalize_tag(clan.get("tag"))
    fields = map_member(player, clan_tag or "", clan.get("name"))
    # COC 标签字符集中没有字母 O，但历史配置可能按游戏字体录成 O；官方
    # 玩家接口会返回数字 0。比较时视为同一标签，并继续保存配置中的标签
    # 拼写，避免破坏现有 accounts / farm_stats 等表的关联键。
    alliance = {
        key: normalized
        for tag in alliance_clan_tags
        if (normalized := normalize_tag(tag))
        if (key := tag_comparison_key(normalized))
    }
    configured_tag = alliance.get(tag_comparison_key(clan_tag))
    if configured_tag:
        fields["clan_tag"] = configured_tag
        fields["membership_status"] = MEMBERSHIP_MEMBER
    else:
        fields["membership_status"] = MEMBERSHIP_LEFT
    return fields
