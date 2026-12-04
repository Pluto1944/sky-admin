"""队伍构建器（纯函数，无 IO）。

实现设计文档 v3.1 的阶段 7~8：
  阶段 7：贪心填充队伍（先实战后壳子）
  阶段 8：灰名单处理（仅定向安排已报名成员）
  阶段 8.5：白名单处理（最高优先级强制插入，超员连锁后移，冲突告警）

输入：
  - final_list: baseline_rebuilder.build_final_list() 的输出线性名单
  - teams: TEAMS 配置
  - gray_list: 按队伍类别、联赛段位大类/精确等级和位置选择目标的灰名单，仅对
    final_list 中已有成员生效
  - white_list: [(account_name, clan_tag)] 白名单
  - substitutes: 不占正式容量的额外替补（由编排器在正式分队后附加）

输出：
  - team_results: 各队伍分配明细列表
"""
from __future__ import annotations

import sys

from modules.cwl_registration.baseline_rebuilder import _allocate_with_team_guards


def _effective_capacity(team: dict) -> int:
    """计算队伍实际可容纳人数（与 team_filler._effective_capacity 一致）。"""
    base = team["member_count"]
    reserved = team.get("reserved_slots", 0)
    if reserved > 0:
        return base - reserved
    elif reserved < 0:
        return base + abs(reserved)
    return base


def _build_team_result(team: dict, members: list[dict], team_index: int) -> dict:
    """构造单支队伍的分配结果。"""
    reserved = max(team.get("reserved_slots", 0), 0)
    return {
        "team_name": team["name"],
        "coc_name": team.get("coc_name", ""),  # COC 真实部落名称
        "leader_name": team.get("leader_name", ""),  # COC 真实首领名（arrange 阶段通过 API 注入）
        "team_index": team_index,
        "category": team["category"],
        "clan_tag": team.get("clan_tag"),
        "leader": team.get("leader", ""),
        "league_level": team.get("league_level"),
        "manager": team.get("manager"),
        "member_count": team["member_count"],
        "filled_count": len(members),
        "reserved_empty": reserved,
        "members": members,
    }


# ---------------------------------------------------------------------------
# 阶段 7：贪心填充队伍
# ---------------------------------------------------------------------------

def fill_teams_from_final_list(
    final_list: list[dict],
    teams: list[dict],
) -> list[dict]:
    """final_list 从上到下连续填充队伍。

    final_list 本身已经是按实力从上到下排好的完整线性名单
    （阶段6 追加壳子名单到末尾），直接按顺序连续填充每支队伍即可：
    第一支队填满，再填第二支，依此类推。

    返回 team_results 列表。
    """
    pool = list(final_list)  # 保持 final_list 顺序，不拆池子

    team_results: list[dict] = []
    for team_index, team in enumerate(teams):
        capacity = _effective_capacity(team)
        members = pool[:capacity]
        pool = pool[capacity:]
        # 给每个成员写入当月队伍信息（"index name" 拼接，区分同名队伍）
        cur_team = f"{team_index} {team['name']}"
        for m in members:
            m["cur_team"] = cur_team
        team_results.append(_build_team_result(team, members, team_index))

    # 如果还有剩余，追加到最后一支队伍
    if pool:
        last = team_results[-1]
        cur_team = f"{last['team_index']} {last['team_name']}"
        for m in pool:
            m["cur_team"] = cur_team
        last["members"].extend(pool)
        last["filled_count"] = len(last["members"])

    return team_results


def _rebalance_team_guards(
    team_results: list[dict],
    teams: list[dict],
) -> list[dict]:
    """Repair promotion/relegation team-boundary violations after a shift.

    ``baseline_rebuilder`` stores guard targets by combat-team ordinal, while
    ``team_results`` uses the full configuration index (combat + shell).  The
    targets are translated before applying the same stable packer used by the
    baseline stages.  The return value contains any guards that could not be
    satisfied because the configured capacities had no available slot.
    """
    if not team_results:
        return []

    combat_indices = [
        i for i, team in enumerate(teams)
        if team.get("category") == "combat"
    ]
    capacities = [_effective_capacity(team) for team in teams]
    flattened: list[dict] = []
    for tr in team_results:
        flattened.extend(tr["members"])

    # Fixed list placements outrank promotion/relegation targets.  White-list
    # placement wins if an account is present in both lists.
    fixed_targets: dict[str, int] = {}
    fixed_target_kinds: dict[str, str] = {}
    for member in flattened:
        name = member.get("account_name")
        white_target = member.get("_whitelist_target_team_index")
        gray_target = member.get("_graylist_target_team_index")
        target = white_target if white_target is not None else gray_target
        if name and target is not None:
            fixed_targets[name] = target
            fixed_target_kinds[name] = (
                "whitelist_target"
                if white_target is not None else "graylist_target"
            )

    translated: list[dict] = []
    for member in flattened:
        if member.get("_guard_targets_global"):
            # All guard and minimum-team metadata are already expressed in
            # the full configuration index after the first pass.
            translated.append(member)
            continue
        promotion_target = member.get("_promotion_target_team_index")
        relegation_target = member.get("_relegation_target_team_index")
        minimum_team = member.get("_minimum_team_index")
        if (
            promotion_target is None
            and relegation_target is None
            and minimum_team is None
        ):
            translated.append(member)
            continue
        copy = dict(member)
        if promotion_target is not None and 0 <= promotion_target < len(combat_indices):
            copy["_promotion_target_team_index"] = combat_indices[promotion_target]
        if relegation_target is not None and 0 <= relegation_target < len(combat_indices):
            copy["_relegation_target_team_index"] = combat_indices[relegation_target]
        if minimum_team is not None and 0 <= minimum_team < len(combat_indices):
            copy["_minimum_team_index"] = combat_indices[minimum_team]
        copy["_guard_targets_global"] = True
        translated.append(copy)

    guarded_groups, overflow = _allocate_with_team_guards(
        translated,
        capacities,
        protect_relegation=True,
        protect_promotion=True,
        fixed_targets=fixed_targets,
    )

    for team_index, tr in enumerate(team_results):
        members = guarded_groups[team_index]
        if team_index == len(team_results) - 1:
            # Preserve the existing overflow policy: only the last configured
            # team absorbs members beyond the configured total capacity.
            members = members + overflow
        tr["members"] = members
        tr["filled_count"] = len(members)
        cur_team = f"{team_index} {tr['team_name']}"
        for member in members:
            member["cur_team"] = cur_team

    # Validate against the full team indices after packing.  A conflict is
    # returned for the caller to report; ordinary overflow remains compatible
    # with the existing last-team behavior.
    warnings: list[dict] = []
    for team_index, tr in enumerate(team_results):
        for member in tr["members"]:
            name = member.get("account_name")
            promotion_target = member.get("_promotion_target_team_index")
            relegation_target = member.get("_relegation_target_team_index")
            if promotion_target is not None and team_index > promotion_target:
                warnings.append({
                    "account_name": name,
                    "kind": "promotion_guard",
                    "target_team_index": promotion_target,
                    "actual_team_index": team_index,
                })
            if relegation_target is not None and team_index < relegation_target:
                warnings.append({
                    "account_name": name,
                    "kind": "relegation_guard",
                    "target_team_index": relegation_target,
                    "actual_team_index": team_index,
                })
            fixed_target = fixed_targets.get(name)
            if fixed_target is not None and team_index != fixed_target:
                warnings.append({
                    "account_name": name,
                    "kind": fixed_target_kinds.get(name, "fixed_target"),
                    "target_team_index": fixed_target,
                    "actual_team_index": team_index,
                })
    return warnings


# ---------------------------------------------------------------------------
# 阶段 8：灰名单和白名单处理
# ---------------------------------------------------------------------------

def _apply_fixed_list(
    team_results: list[dict],
    fixed_list: list[tuple[str, str]],
    teams: list[dict],
    *,
    list_label: str,
    target_field: str,
    insert_missing: bool,
) -> list[dict]:
    """把名单内成员定向安排到指定队伍，并连锁处理超员。

    对名单中每一项 (account_name, clan_tag)：
      1. 找到 clan_tag 对应的队伍
      2. 如果 account_name 已在队伍中 → 移到该队伍开头
      3. 如果 account_name 不在最终名单中 → 按 insert_missing 决定插入或跳过
      4. 该队伍其他成员后移
      5. 队伍超员 → 末尾溢出到下一支队伍开头，连锁后移
    """
    if not fixed_list:
        return team_results

    # 构建 clan_tag → team_index 映射
    clan_tag_to_idx: dict[str, int] = {}
    for i, team in enumerate(teams):
        ct = team.get("clan_tag")
        if ct:
            clan_tag_to_idx[ct] = i

    # 构建 account_name → team_index 映射（当前所在队伍）
    name_to_team_idx: dict[str, int] = {}
    for idx, tr in enumerate(team_results):
        for m in tr["members"]:
            name = m.get("account_name")
            if name:
                name_to_team_idx[name] = idx

    for account_name, clan_tag in fixed_list:
        target_idx = clan_tag_to_idx.get(clan_tag)
        if target_idx is None:
            print(
                f"[WARNING] {list_label}目标部落未在队伍配置中："
                f"account={account_name}, clan_tag={clan_tag}",
                file=sys.stderr,
            )
            continue

        target_team = team_results[target_idx]
        current_idx = name_to_team_idx.get(account_name)

        if current_idx == target_idx:
            # 已在目标队伍中 → 移到开头
            member = None
            for m in target_team["members"]:
                if m.get("account_name") == account_name:
                    member = m
                    break
            if member:
                member[target_field] = target_idx
                target_team["members"].remove(member)
                target_team["members"].insert(0, member)
            continue

        if current_idx is not None:
            # 在其他队伍中 → 从原队伍移除，插入到目标队伍开头
            source_team = team_results[current_idx]
            member = None
            for m in source_team["members"]:
                if m.get("account_name") == account_name:
                    member = m
                    break
            if member:
                source_team["members"].remove(member)
                source_team["filled_count"] = len(source_team["members"])
        elif insert_missing:
            # 不在名单中 → 创建新成员
            member = {
                "account_name": account_name,
                "player_tag": None,
                "player_name": None,
                "movement": list_label,
                "league_type": target_team["category"],
            }
        else:
            # 灰名单只处理本月已报名、并经过黑名单等前置过滤的成员。
            continue

        # 插入到目标队伍开头
        member["cur_team"] = f"{target_idx} {target_team['team_name']}"
        member[target_field] = target_idx
        target_team["members"].insert(0, member)
        target_team["filled_count"] = len(target_team["members"])
        name_to_team_idx[account_name] = target_idx

        # 检查超员，连锁后移
        _cascade_overflow(team_results, teams, target_idx, name_to_team_idx)

    return team_results


def _resolve_graylist(
    gray_list: list[dict | tuple[str, str] | list[str]],
    teams: list[dict],
) -> list[tuple[str, str]]:
    """把灰名单的位置选择器解析为当月实际部落 Tag。

    ``position`` 从 1 开始，并在 ``category`` 与可选 ``league_family``
    或 ``league_level`` 过滤后的队伍中计数；``league_family=Champion``
    可同时匹配冠军一、二、三，``league_family=Master`` 还包含尚未定级的
    实战队，``league_level`` 用于精确等级匹配，两者不能同时配置。``last``
    表示最后一支匹配队伍。旧的
    ``(account_name, clan_tag)`` 形式仅保留为调用兼容，不再用于正式配置。
    所有条目会在移动成员前一次性校验，避免部分生效。
    """
    resolved: list[tuple[str, str]] = []
    seen_names: set[str] = set()

    for spec in gray_list:
        if isinstance(spec, (list, tuple)):
            if len(spec) != 2:
                raise ValueError(f"灰名单旧格式必须包含昵称和部落 Tag：{spec!r}")
            account_name = str(spec[0] or "").strip()
            clan_tag = str(spec[1] or "").strip()
        elif isinstance(spec, dict):
            account_name = str(spec.get("account_name") or "").strip()
            target = spec.get("target")
            if not isinstance(target, dict):
                raise ValueError(f"灰名单目标必须是位置选择器：account={account_name or spec!r}")

            category = str(target.get("category") or "").strip()
            league_family = str(target.get("league_family") or "").strip()
            league_level = str(target.get("league_level") or "").strip()
            position = target.get("position")
            if not category:
                raise ValueError(f"灰名单目标缺少 category：account={account_name or spec!r}")
            if league_family and league_level:
                raise ValueError(
                    "灰名单目标不能同时配置 league_family 和 league_level："
                    f"account={account_name or spec!r}"
                )

            normalized_family = league_family.casefold()

            def matches_league(team: dict) -> bool:
                current_level = " ".join(
                    str(team.get("league_level") or "").split()
                )
                if league_level:
                    return current_level == league_level
                if league_family:
                    normalized_level = current_level.casefold()
                    return (
                        normalized_level == normalized_family
                        or normalized_level.startswith(f"{normalized_family} league ")
                        or (
                            normalized_family == "master"
                            and normalized_level == "unranked"
                        )
                    )
                return True

            candidates = [
                (team_index, team)
                for team_index, team in enumerate(teams)
                if str(team.get("category") or "").strip() == category
                and matches_league(team)
            ]
            selector = f"category={category}"
            if league_family:
                selector += f", league_family={league_family}"
            elif league_level:
                selector += f", league_level={league_level}"
            if not candidates:
                raise ValueError(
                    f"灰名单目标没有匹配队伍：account={account_name or spec!r}, {selector}"
                )

            if position == "last":
                target_index, target_team = candidates[-1]
            elif isinstance(position, int) and not isinstance(position, bool) and position >= 1:
                if position > len(candidates):
                    raise ValueError(
                        f"灰名单目标位置越界：account={account_name or spec!r}, "
                        f"{selector}, position={position}, matches={len(candidates)}"
                    )
                target_index, target_team = candidates[position - 1]
            else:
                raise ValueError(
                    f"灰名单 position 必须是从1开始的整数或 last："
                    f"account={account_name or spec!r}, position={position!r}"
                )

            clan_tag = str(target_team.get("clan_tag") or "").strip()
            if not clan_tag:
                raise ValueError(
                    f"灰名单目标队伍缺少 clan_tag：account={account_name}, "
                    f"team_index={target_index}"
                )
        else:
            raise ValueError(f"灰名单配置格式无效：{spec!r}")

        if not account_name or not clan_tag:
            raise ValueError(f"灰名单配置缺少昵称或目标：{spec!r}")
        if account_name in seen_names:
            raise ValueError(f"灰名单账号重复：{account_name}")
        seen_names.add(account_name)
        resolved.append((account_name, clan_tag))

    return resolved


def _graylist_account_name(spec: object) -> str:
    """读取灰名单条目的昵称，并拒绝无法安全判断是否报名的格式。"""
    if isinstance(spec, dict):
        account_name = str(spec.get("account_name") or "").strip()
    elif isinstance(spec, (list, tuple)) and len(spec) == 2:
        account_name = str(spec[0] or "").strip()
    else:
        raise ValueError(f"灰名单配置格式无效：{spec!r}")
    if not account_name:
        raise ValueError(f"灰名单配置缺少昵称：{spec!r}")
    return account_name


def _graylist_account_names(spec: object) -> list[str]:
    """返回灰名单的 COC 昵称及已确认的报名别名。

    ``account_name`` 保留为 COC 侧的规范昵称；报名人若省略装饰符或使用已确认的
    别名，可通过 ``aliases`` 显式列出。这里不做模糊去符号匹配，避免把相似昵称
    错误绑定到同一条灰名单规则。
    """
    account_name = _graylist_account_name(spec)
    if not isinstance(spec, dict):
        return [account_name]

    raw_aliases = spec.get("aliases", [])
    if raw_aliases is None:
        raw_aliases = []
    if not isinstance(raw_aliases, (list, tuple)):
        raise ValueError(
            f"灰名单 aliases 必须是昵称列表：account={account_name}, aliases={raw_aliases!r}"
        )

    names = [account_name]
    for alias in raw_aliases:
        normalized = str(alias or "").strip()
        if not normalized:
            raise ValueError(f"灰名单 aliases 不能包含空昵称：account={account_name}")
        if normalized not in names:
            names.append(normalized)
    return names


def apply_graylist(
    team_results: list[dict],
    gray_list: list[dict | tuple[str, str] | list[str]],
    teams: list[dict],
) -> list[dict]:
    """按当月队伍位置定向安排已报名成员；缺席成员不会被创建。"""
    registered_names = {
        str(member.get("account_name") or "").strip()
        for team in team_results
        for member in team.get("members", [])
        if str(member.get("account_name") or "").strip()
    }
    active_gray_list: list[dict | tuple[str, str] | list[str]] = []
    for spec in gray_list:
        names = _graylist_account_names(spec)
        matched_names = [name for name in names if name in registered_names]
        if not matched_names:
            continue
        if len(matched_names) > 1:
            raise ValueError(
                "灰名单规范昵称及别名同时命中多个已报名账号："
                f"account={names[0]}, matches={matched_names}"
            )

        matched_name = matched_names[0]
        if matched_name == names[0]:
            active_gray_list.append(spec)
            continue

        # _apply_fixed_list 以本月报名昵称定位成员；别名命中时只在本次运行中
        # 替换待匹配昵称，原始配置仍保留 COC 侧的规范昵称和 aliases。
        normalized_spec = dict(spec) if isinstance(spec, dict) else spec
        if isinstance(normalized_spec, dict):
            normalized_spec["account_name"] = matched_name
        active_gray_list.append(normalized_spec)
    return _apply_fixed_list(
        team_results,
        _resolve_graylist(active_gray_list, teams),
        teams,
        list_label="灰名单",
        target_field="_graylist_target_team_index",
        insert_missing=False,
    )


def apply_whitelist(
    team_results: list[dict],
    white_list: list[tuple[str, str]],
    teams: list[dict],
) -> list[dict]:
    """强制安排白名单成员；未报名成员也会创建并插入目标队伍。"""
    return _apply_fixed_list(
        team_results,
        white_list,
        teams,
        list_label="白名单",
        target_field="_whitelist_target_team_index",
        insert_missing=True,
    )


def attach_substitutes(
    team_results: list[dict],
    substitutes: list[dict] | None,
    candidates: list[dict] | None = None,
) -> list[dict]:
    """把额外替补附加到目标队伍，不改变正式成员和队伍容量。

    ``substitutes`` 每项使用 ``account_name`` + ``clan_tag``。候选人资料
    仅用于补充 Tag/归属人等展示字段；替补始终保存在
    ``team_result['substitutes']``，不进入 ``members``，因此不触发溢出顺延。
    """
    for team in team_results:
        team.setdefault("substitutes", [])
    if not substitutes:
        return team_results

    def normalized_tag(value: object) -> str:
        text = str(value or "").strip().upper()
        return text if text.startswith("#") else f"#{text}" if text else ""

    team_by_tag = {
        normalized_tag(team.get("clan_tag")): team
        for team in team_results
        if normalized_tag(team.get("clan_tag"))
    }
    candidate_by_name = {
        str(item.get("account_name") or "").strip(): item
        for item in (candidates or [])
        if str(item.get("account_name") or "").strip()
    }
    formal_names = {
        str(member.get("account_name") or "").strip()
        for team in team_results
        for member in team.get("members", [])
        if str(member.get("account_name") or "").strip()
    }
    seen: set[str] = set()
    for spec in substitutes:
        if not isinstance(spec, dict):
            print(f"[WARNING] 忽略非法替补配置：{spec!r}", file=sys.stderr)
            continue
        account_name = str(spec.get("account_name") or "").strip()
        clan_tag = normalized_tag(spec.get("clan_tag"))
        if not account_name or not clan_tag:
            print(f"[WARNING] 替补配置缺少昵称或部落 Tag：{spec!r}", file=sys.stderr)
            continue
        if account_name in seen:
            print(f"[WARNING] 忽略重复替补：{account_name}", file=sys.stderr)
            continue
        target = team_by_tag.get(clan_tag)
        if target is None:
            print(
                f"[WARNING] 替补目标部落未在队伍配置中："
                f"account={account_name}, clan_tag={clan_tag}",
                file=sys.stderr,
            )
            continue
        if account_name in formal_names:
            print(
                f"[WARNING] 替补已在正式名单中，忽略替补身份：{account_name}",
                file=sys.stderr,
            )
            continue

        member = dict(candidate_by_name.get(account_name) or {})
        member.update({
            "account_name": account_name,
            "movement": "替补",
            "league_type": target.get("category"),
            "cur_team": f"{target.get('team_index')} {target.get('team_name')}",
            "team_alias": target.get("team_name"),
            "team_name": target.get("coc_name") or None,
            "is_substitute": True,
        })
        target["substitutes"].append(member)
        seen.add(account_name)

    return team_results


def _cascade_overflow(
    team_results: list[dict],
    teams: list[dict],
    start_idx: int,
    name_to_team_idx: dict[str, int],
) -> None:
    """从 start_idx 开始检查超员，末尾溢出到下一支队伍开头，连锁后移。"""
    idx = start_idx
    while idx < len(team_results):
        team = team_results[idx]
        capacity = _effective_capacity(teams[idx])
        overflow_count = len(team["members"]) - capacity

        if overflow_count <= 0:
            break

        # 取末尾 overflow_count 人溢出到下一队
        overflow_members = team["members"][-overflow_count:]
        team["members"] = team["members"][:-overflow_count]
        team["filled_count"] = len(team["members"])

        if idx + 1 < len(team_results):
            # 插入到下一队开头
            next_team = team_results[idx + 1]
            next_cur_team = f"{idx + 1} {next_team['team_name']}"
            for m in reversed(overflow_members):
                m["cur_team"] = next_cur_team
                next_team["members"].insert(0, m)
                name = m.get("account_name")
                if name:
                    name_to_team_idx[name] = idx + 1
            next_team["filled_count"] = len(next_team["members"])
            idx += 1
        else:
            # 已经是最后一支队伍，超员人员保留（不再后移）
            team["members"].extend(overflow_members)
            team["filled_count"] = len(team["members"])
            break


# ---------------------------------------------------------------------------
# 完整流程：阶段 7~8
# ---------------------------------------------------------------------------

def _assign_managers(
    team_results: list[dict],
    manager_candidates: list[str],
) -> None:
    """按三级优先级为每个队伍匹配管理员。

    1. 优先：按 manager_candidates 列表顺序逐个匹配队伍成员（现有逻辑）。
    2. 其次：如果 config 没匹配到，在队伍成员中找 willing_to_manage=True 的第一个。
    3. 兜底：都没有就留空。
    """
    remaining = list(manager_candidates)
    for tr in team_results:
        member_names = {m.get("account_name", "") for m in tr["members"]}
        assigned = ""

        # 第 1 级：config 备选管理员列表匹配
        for candidate in remaining:
            if candidate in member_names:
                assigned = candidate
                remaining.remove(candidate)
                break

        # 第 2 级：config 未命中，从队伍成员中找报名意愿者
        if not assigned:
            for m in tr["members"]:
                if m.get("willing_to_manage"):
                    assigned = m.get("account_name", "")
                    break

        tr["manager"] = assigned


def build_teams(
    final_list: list[dict],
    teams: list[dict],
    white_list: list[tuple[str, str]] | None = None,
    manager_candidates: list[str] | None = None,
    gray_list: list[dict | tuple[str, str] | list[str]] | None = None,
) -> list[dict]:
    """执行阶段 7~9：贪心填充 + 灰/白名单处理 + 管理员分配。

    返回 team_results 列表。
    """
    # 阶段 7：贪心填充
    team_results = fill_teams_from_final_list(final_list, teams)

    # 新增/缺失后的稳定重排在 baseline 阶段已经完成；这里再次按当前
    # 队伍容量校验，确保壳子补位和最终切队没有让升降级成员越过边界。
    guard_warnings = _rebalance_team_guards(team_results, teams)

    # 阶段 8：灰名单只移动已报名成员，不创建缺席账号。灰名单目标
    # 优先于普通排序和升降级边界，但低于随后执行的白名单。
    if gray_list:
        team_results = apply_graylist(team_results, gray_list, teams)
        graylist_guard_warnings = _rebalance_team_guards(team_results, teams)
        for warning in graylist_guard_warnings:
            print(
                "[WARNING] 灰名单调整与升降级保护冲突："
                f"{warning.get('account_name')} "
                f"target_team={warning.get('target_team_index')} "
                f"actual_team={warning.get('actual_team_index')} "
                f"kind={warning.get('kind')}",
                file=sys.stderr,
            )

    # 阶段 8.5：白名单处理
    if white_list:
        team_results = apply_whitelist(team_results, white_list, teams)
        # 白名单是强制操作，但仍须优先尝试维持升降级边界；无法同时
        # 满足时保留白名单结果并输出告警，便于人工处理。
        whitelist_guard_warnings = _rebalance_team_guards(team_results, teams)
        for warning in whitelist_guard_warnings:
            print(
                "[WARNING] 白名单调整与升降级保护冲突："
                f"{warning.get('account_name')} "
                f"target_team={warning.get('target_team_index')} "
                f"actual_team={warning.get('actual_team_index')} "
                f"kind={warning.get('kind')}",
                file=sys.stderr,
            )
    for warning in guard_warnings:
        print(
            "[WARNING] 升降级保护与队伍调整冲突："
            f"{warning.get('account_name')} "
            f"target_team={warning.get('target_team_index')} "
            f"actual_team={warning.get('actual_team_index')} "
            f"kind={warning.get('kind')}",
            file=sys.stderr,
        )

    # Keep the existing policy of allowing the last configured team to absorb
    # overflow, but make the conflict visible to operators.  This is also the
    # final fallback when white-list and movement constraints cannot all fit.
    for team_index, tr in enumerate(team_results):
        capacity = _effective_capacity(teams[team_index])
        if len(tr["members"]) > capacity:
            print(
                "[WARNING] 队伍容量不足，保留超员结果："
                f"team={team_index} {tr['team_name']} "
                f"filled={len(tr['members'])} capacity={capacity}",
                file=sys.stderr,
            )

    # 阶段 9：管理员分配
    if manager_candidates:
        _assign_managers(team_results, manager_candidates)

    return team_results
