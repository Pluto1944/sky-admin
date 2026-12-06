"""报名模块 · 功能②：根据报名快照 + 账号得分生成联赛名单（v3.1 基准重建方案）。

v3.1 数据流（基准升降级与稳定重排保护）：
1. 读本月报名快照（RegistrationRepository，自持 account_name/player_name/账号类型/
   匹配值等）。
2. 名字 -> tag -> 得分：优先用报名行缓存的 player_tag，没有则按 account_name 只读
   反查真实账号；命中则取其 history_score，未命中（"报名有 / COC 无"的新人）得 0 分。
3. 调用纯函数 sort_accounts 完成分组 + 排序（输入口径不变）。
4. 【基准重建】build_final_list：以上月名单为锚点，构建最终线性名单
   - 阶段0：黑名单过滤
   - 阶段1：构建7个临时名单
   - 阶段2：基准重建+升降级（上月队伍分组上配对交换）
   - 阶段3：删除缺失人员并稳定向上补位
   - 阶段4：插入战营新增（编号30），并兜底保护升级边界
   - 阶段5：插入普通营新增（实战区末尾），并兜底保护升级边界
   - 阶段6：追加壳子名单
5. 【队伍填充】build_teams：贪心填充队伍 + 灰名单 + 白名单处理
6. 最终名单确定后，回写每条报名的 league_type / rank_order / team_info 到 registrations 表。
7. 通过 ExcelIO 输出名单表（Part1 排序名单 + Part2 队伍明细 + Part3 离队 + Part4 排布）。
"""
from __future__ import annotations

import sys

from config import (
    ARRANGEMENT_OUTPUT_HEADERS,
    BLACK_LIST,
    EXCLUDED_CAMP_NAMES,
    GRAY_LIST,
    LEAGUE_COMBAT,
    LEAGUE_SHELL,
    MANAGER_CANDIDATES,
    NEW_COMBAT_INSERT_START,
    NEW_NORMAL_INSERT_START,
    PROMOTION_RELEGATION_CONFIG,
    SORT_WEIGHTS,
    SUBSTITUTES,
    TEAMS,
    WHITE_LIST,
)
from modules.cwl_registration.baseline_rebuilder import build_final_list
from modules.cwl_registration.team_builder import attach_substitutes, build_teams
from modules.cwl_registration.repository import RegistrationRepository
from modules.cwl_registration.sorter import sort_accounts
from modules.alliance.cwl_config import sync_sky_league_teams
from modules.coc_sync.official.api_client import CocApiClient, CocApiError
from modules.player.service import PlayerService
from shared.db.sql import execute_sql, row_to_dict, transaction_scope
from shared.io_adapter.base import ExcelIO


def _prev_period(period: str) -> str | None:
    """把 "YYYY-MM" 推算为上一个月 "YYYY-MM"；格式非法时返回 None。"""
    try:
        year_s, month_s = period.split("-")
        year, month = int(year_s), int(month_s)
    except (ValueError, AttributeError):
        return None
    month -= 1
    if month == 0:
        year, month = year - 1, 12
    return f"{year:04d}-{month:02d}"


class LeagueArranger:
    def __init__(
        self,
        player_service: PlayerService,
        reg_repo: RegistrationRepository,
        excel_io: ExcelIO,
    ):
        self.player_service = player_service
        self.reg_repo = reg_repo
        self.excel_io = excel_io
        self._coc_client: CocApiClient | None = None
        self._clan_info_cache: dict[str, tuple[str, str]] = {}

    def _get_coc_client(self) -> CocApiClient:
        if self._coc_client is None:
            self._coc_client = CocApiClient()
        return self._coc_client

    def _fetch_clan_info(self, clan_tags: set[str]) -> dict[str, tuple[str, str]]:
        """批量通过 COC API 获取部落名称和首领昵称。

        返回 {clan_tag: (clan_name, leader_name)}。
        查询失败的部落值设为 ("", "")。
        已缓存的 tag 不会重复请求。
        """
        result: dict[str, tuple[str, str]] = {}
        # 过滤非法 tag（如多个 # 号、空字符串等），避免无效 API 调用
        def _valid_tag(t: str) -> bool:
            return bool(t) and t.count("#") == 1 and len(t) > 2

        tags_to_fetch = [
            t for t in clan_tags
            if _valid_tag(t) and t not in self._clan_info_cache
        ]

        if not tags_to_fetch:
            # 全部命中缓存
            for t in clan_tags:
                if t:
                    result[t] = self._clan_info_cache.get(t, ("", ""))
            return result

        client = self._get_coc_client()
        for tag in tags_to_fetch:
            try:
                clan = client.get_clan(tag)
                name = clan.get("name", "")
                # 从 memberList 中找到 role=leader 的首领
                leader = ""
                for m in clan.get("memberList", []) or []:
                    if m.get("role") == "leader":
                        leader = m.get("name", "")
                        break
                self._clan_info_cache[tag] = (name, leader)
                result[tag] = (name, leader)
            except CocApiError as e:
                print(f"[warn] 查询部落 {tag} 信息失败：{e}", file=sys.stderr)
                self._clan_info_cache[tag] = ("", "")
                result[tag] = ("", "")

        # 补充缓存中已有的
        for t in clan_tags:
            if t and t not in result:
                result[t] = self._clan_info_cache.get(t, ("", ""))

        return result

    def _load_accounts(self, period: str) -> list[dict]:
        """由报名快照构造排序所需列表，账号档案（得分/奖杯）为可选增强。

        额外注入：
        - trophies : 取自 accounts（COC 同步），战营排序的主排序键（阶段一）。

        排除名单（EXCLUDED_CAMP_NAMES）在此阶段过滤：这些账号正常入库但不出现在
        最终联赛名单中。过滤在加载阶段完成，保证排序和导出都不含排除名单成员。
        """
        regs = self.reg_repo.get_registrations(period)
        merged = []
        for reg in regs:
            account_name = reg.get("account_name")
            # 排除名单过滤：命中则跳过，不参与排序/不出现在最终名单
            if account_name in EXCLUDED_CAMP_NAMES:
                continue
            # 优先用报名行缓存的 tag；没有则按昵称再解析一次（覆盖导入后才同步到的账号）
            tag = reg.get("player_tag") or self.player_service.resolve_tag_by_name(
                account_name
            )
            acc = self.player_service.get(tag) if tag else None
            merged.append(
                {
                    "reg_id": reg["id"],
                    "player_tag": tag,
                    "account_name": account_name,   # 报名表自持
                    "player_name": reg.get("player_name"),     # 报名表自持
                    "account_type": reg.get("account_type"),
                    "match_value": reg.get("match_value"),
                    "join_combat": bool(reg.get("join_combat")),
                    "willing_to_manage": bool(reg.get("willing_to_manage")),
                    # 命中真实账号取历史分/奖杯，未命中的新人得 0
                    "history_score": (acc.get("history_score") or 0.0) if acc else 0.0,
                    "trophies": (acc.get("trophies") or 0) if acc else 0,
                }
            )
        return merged

    def _load_combat_star_data(self, cwl_period: str) -> dict[str, int]:
        """加载指定月份 CWL 实战星数，返回 {account_name: total_stars}。

        cwl_period 语义：**CWL 实际发生月**。
        编排 N 月联赛时，需要的 CWL 星数来自 N-1 月，调用方应传入
        `_prev_period(league_period)`。

        数据只从 league_results 读取；没有数据时返回空 dict，升降级自动跳过。
        """
        rows = execute_sql(
            self.reg_repo.conn,
            "SELECT player_tag, account_name, total_stars FROM league_results "
            "WHERE period = :period AND category = :category",
            {"period": cwl_period, "category": LEAGUE_COMBAT},
        ).fetchall()
        star_data: dict[str, int] = {}
        for raw_row in rows:
            r = row_to_dict(raw_row)
            name = r["account_name"]
            stars = r["total_stars"]
            if name and stars is not None:
                star_data[name] = stars
        return star_data

    def _load_prev_teams_config(self, cwl_period: str) -> list[dict] | None:
        """从 league_teams 表读取上月队伍配置。

        优先读 league_teams 表；若为空（冷启动/旧数据），回退到 config 中的 TEAMS。
        返回的列表格式与 TEAMS 配置兼容。
        """
        rows = execute_sql(
            self.reg_repo.conn,
            "SELECT * FROM league_teams WHERE period = :period ORDER BY team_index",
            {"period": cwl_period},
        ).fetchall()
        if rows:
            return [
                {
                    "name": row["team_alias"],
                    "clan_tag": row["clan_tag"],
                    "leader": row["leader"],
                    "member_count": row["member_count"],
                    "league_level": row["league_level"],
                    "category": row["category"],
                    "reserved_slots": row["reserved_slots"] if row["reserved_slots"] is not None else 0,
                    "coc_name": row["team_name"],  # COC 真实名称
                }
                for row in (row_to_dict(raw_row) for raw_row in rows)
            ]
        return None

    def _load_prev_combat_from_league_results(self, cwl_period: str) -> list[dict]:
        """构建上月实战名单（名单1 的数据源）。

        team_index 是队伍编号，作为队伍的唯一身份标识用于升降级分组。

        返回列表，每项含:
          - account_name: 账号昵称
          - player_tag: COC Tag
          - team_name: 上月所属队伍（展示用，即 team_alias）
          - clan_tag: 上月所属部落 tag（展示用）
          - team_index: 队伍编号（分组用）
          - stars: 上月总星数（无则为 None）
          - attacks: 上月实际进攻次数（旧数据无则为 None）
          - appearances: 上月实际进入阵容的场次（旧投影未重建则为 None）
          - missed_attacks: 上月漏刀次数（旧投影未重建则为 None）
          - rank_order: 上月最终全局位次（用于同战绩时保持上月队内顺序）
        """
        # 上月 registrations 保存的是当时最终编排顺序。优先按稳定的
        # player_tag 关联，昵称仅作为旧数据/无 tag 时的回退。
        rank_rows = execute_sql(
            self.reg_repo.conn,
            """
            SELECT player_tag, account_name, rank_order
            FROM registrations
            WHERE period = :period AND league_type = :league_type AND rank_order IS NOT NULL
            ORDER BY rank_order, id
            """,
            {"period": cwl_period, "league_type": LEAGUE_COMBAT},
        ).fetchall()
        rank_by_tag: dict[str, int] = {}
        rank_by_name: dict[str, int] = {}
        for raw_row in rank_rows:
            row = row_to_dict(raw_row)
            if row["player_tag"]:
                rank_by_tag.setdefault(row["player_tag"], row["rank_order"])
            if row["account_name"]:
                rank_by_name.setdefault(row["account_name"], row["rank_order"])

        def previous_rank(
            player_tag: str | None,
            account_name: str | None,
        ) -> int | None:
            if player_tag and player_tag in rank_by_tag:
                return rank_by_tag[player_tag]
            if account_name:
                return rank_by_name.get(account_name)
            return None

        lr_rows = execute_sql(
            self.reg_repo.conn,
            """SELECT results.*
               FROM league_results AS results
               WHERE results.period = :period AND results.category = :category
                 AND (
                   results.clan_tag IS NULL
                   OR EXISTS (
                     SELECT 1 FROM league_teams AS teams
                       WHERE teams.period = results.period
                         AND teams.clan_tag = results.clan_tag
                         AND teams.category = :team_category
                   )
                 )
               ORDER BY results.team_index, results.id""",
            {
                "period": cwl_period,
                "category": LEAGUE_COMBAT,
                "team_category": LEAGUE_COMBAT,
            },
        ).fetchall()
        result: list[dict] = []
        for raw_row in lr_rows:
            r = row_to_dict(raw_row)
            if not r["player_tag"] or not r["team_alias"]:
                continue
            result.append({
                "account_name": r["account_name"],
                "player_tag": r["player_tag"],
                "team_name": r["team_alias"],
                "clan_tag": r["clan_tag"],
                "team_index": r["team_index"],
                "stars": r["total_stars"],
                "attacks": r["attacks"],
                "appearances": r["appearances"],
                "missed_attacks": r["missed_attacks"],
                "rank_order": previous_rank(
                    r["player_tag"], r["account_name"]
                ),
            })
        return result

    def _write_league_teams(self, period: str, teams_cfg: list[dict]) -> None:
        """将当月队伍配置幂等写入 league_teams 表。

        teams_cfg 已通过 _fetch_clan_info 注入了 coc_name（COC 真实名称），
        直接写入即可。
        """
        with transaction_scope(self.reg_repo.conn, write=True):
            # 同月重排可能减少队伍或改变顺序；先替换整个月度快照，避免旧的尾部
            # team_index 残留并在联盟配置同步时与新 Tag 产生唯一键冲突。
            execute_sql(
                self.reg_repo.conn,
                "DELETE FROM league_teams WHERE period = :period",
                {"period": period},
            )
            for team_index, team in enumerate(teams_cfg):
                coc_name = team.get("coc_name", "")
                execute_sql(
                    self.reg_repo.conn,
                    """INSERT INTO league_teams
                       (period, team_index, team_alias, team_name, clan_tag, category,
                        member_count, leader, league_level, reserved_slots)
                       VALUES (:period, :team_index, :team_alias, :team_name, :clan_tag,
                               :category, :member_count, :leader, :league_level,
                               :reserved_slots)""",
                    {
                        "period": period,
                        "team_index": team_index,
                        "team_alias": team["name"],
                        "team_name": coc_name,
                        "clan_tag": team.get("clan_tag"),
                        "category": team["category"],
                        "member_count": team["member_count"],
                        "leader": team.get("leader"),
                        "league_level": team.get("league_level"),
                        "reserved_slots": team.get("reserved_slots", 0),
                    },
                )
        # 苍穹报名编排继续以 league_teams 为兼容快照，同时把结果映射到通用的
        # 联盟月度配置。已冻结月份会被同步器安全跳过。
        sync_sky_league_teams(self.reg_repo.conn, period, source="arrangement")

    def arrange(
        self,
        period: str,
        weights: dict | None = None,
        teams: list[dict] | None = None,
        combat_min_match_value: float | None = None,
        star_data: dict[str, int] | None = None,
        substitutes: list[dict] | None = None,
    ) -> tuple[list[dict], list[dict], list[dict], dict[str, int]]:
        """生成排序名单 + 队伍分配（含升降级），并回写数据库。

        v3.1 基准重建流程（含稳定重排保护）：
          阶段 0：前置过滤（黑名单）
          阶段 1：构建 7 个临时名单
          阶段 2：基准重建 + 升降级（在上月队伍分组上配对交换）
          阶段 3：删除实战缺失人员并稳定向上补位
          阶段 4：插入战营实战新增（编号30），保护升级边界
          阶段 5：插入普通营实战新增（实战区末尾），保护升级边界
          阶段 6：追加壳子名单
          阶段 7：贪心填充队伍
          阶段 8：白名单处理（最高优先级，冲突告警）

        period 语义：**联赛时间**（实际打 CWL 的月份）。
        报名数据存于 registrations 表，period = 联赛时间（统一语义）。
        CWL 星数存于 league_results 表，period = CWL 实际发生月 = 联赛时间 - 1 月：
          - arrange("2026-08") → 读 registrations(2026-08) + league_results(2026-07)

        参数:
            star_data: 实战星数 {account_name: total_stars}。
                显式传入时直接使用（冷启动场景）；为 None 时从 league_results 表
                按上月 CWL period 自动加载。

        返回:
            (含 team_name 的排序名单, 队伍分配结果列表, 升降级日志列表, star_data)
            升降级日志可能为空列表（无星数数据或无候选）。
        """
        teams_cfg = teams if teams is not None else TEAMS
        # 显式注入自定义 teams 的测试/外部调用不应意外套用
        # 生产全局替补；如需替补必须同时显式传入。
        if substitutes is not None:
            substitutes_cfg = substitutes
        elif teams is None:
            substitutes_cfg = SUBSTITUTES
        else:
            substitutes_cfg = []
        substitute_names = {
            str(item.get("account_name") or "").strip()
            for item in substitutes_cfg
            if isinstance(item, dict) and str(item.get("account_name") or "").strip()
        }

        # 通过 COC API 获取所有队伍的部落真实名称和首领，注入 teams_cfg
        # （config.py TEAMS 中的信息不完整，首次编排时必须走 API 补全，
        #   后续 _write_league_teams 会持久化到 league_teams 表）
        all_tags = {t.get("clan_tag", "") for t in teams_cfg}
        all_tags.discard("")
        if all_tags:
            clan_info = self._fetch_clan_info(all_tags)
            for t in teams_cfg:
                tag = t.get("clan_tag", "")
                if tag and tag in clan_info:
                    t["coc_name"] = clan_info[tag][0]
                    t["leader_name"] = clan_info[tag][1]

        # 幂等写入当月队伍配置到 league_teams 表
        self._write_league_teams(period, teams_cfg)

        # registrations.period = 联赛时间，直接查询
        all_accounts = self._load_accounts(period)
        substitute_candidates = [
            account for account in all_accounts
            if account.get("account_name") in substitute_names
        ]
        candidate_names = {
            account.get("account_name") for account in substitute_candidates
        }
        # 替补可以没有报名；此时仅从真实账号档案补齐 Tag，
        # 不创建临时 accounts 记录，也不把替补写入正式排序。
        for name in sorted(substitute_names - candidate_names):
            tag = self.player_service.resolve_tag_by_name(name)
            account = self.player_service.get(tag) if tag else None
            substitute_candidates.append({
                "account_name": name,
                "player_tag": tag,
                "player_name": account.get("player_name") if account else None,
                "trophies": account.get("trophies") if account else None,
                "match_value": None,
                "history_score": account.get("history_score") if account else None,
                "reg_id": None,
            })
        accounts = [
            account for account in all_accounts
            if account.get("account_name") not in substitute_names
        ]
        ordered = sort_accounts(accounts, weights or SORT_WEIGHTS)

        # CWL 实际发生月 = 联赛时间 - 1（league_results.period 语义）
        cwl_period = _prev_period(period)
        if star_data is None and cwl_period:
            star_data = self._load_combat_star_data(cwl_period)
        elif star_data is None:
            star_data = {}

        # 加载上月实战名单（名单1 的成员+队伍归属，从 league_results 表获取）
        prev_combat_regs: list[dict] = []
        if cwl_period:
            prev_combat_regs = self._load_prev_combat_from_league_results(cwl_period)
            prev_combat_regs = [
                item for item in prev_combat_regs
                if item.get("account_name") not in substitute_names
            ]

        # 从 league_teams 表读取上月队伍配置（用于升降级分组）
        prev_teams_cfg = self._load_prev_teams_config(cwl_period) if cwl_period else None

        # === 阶段 0~6：基准重建，构建最终线性名单 ===
        final_list, removed_list, movements, black_hits = build_final_list(
            accounts=ordered,
            prev_combat_regs=prev_combat_regs,
            star_data=star_data,
            teams=teams_cfg,
            black_list=BLACK_LIST,
            prev_teams_config=prev_teams_cfg if prev_teams_cfg is not None else teams_cfg,
            promotion_config=PROMOTION_RELEGATION_CONFIG,
            new_combat_insert_start=NEW_COMBAT_INSERT_START,
            new_normal_insert_start=NEW_NORMAL_INSERT_START,
        )

        # === 阶段 7~9：贪心填充 + 灰/白名单处理 + 管理员分配 ===
        team_results = build_teams(
            final_list=final_list,
            teams=teams_cfg,
            gray_list=[
                item for item in GRAY_LIST
                if item and (
                    item.get("account_name") if isinstance(item, dict) else item[0]
                ) not in substitute_names
            ],
            white_list=[
                item for item in WHITE_LIST
                if item and item[0] not in substitute_names
            ],
            manager_candidates=MANAGER_CANDIDATES,
        )
        attach_substitutes(
            team_results,
            substitutes_cfg,
            substitute_candidates,
        )

        # 注入 movement 标识 + 修正 league_type（供导出展示）
        # 优先用 player_tag 匹配（稳定唯一），回退到 account_name（兼容无 tag 场景）
        # 避免 league_results 中的 account_name（抓取时昵称）与 registrations 表的
        # account_name（报名时昵称）因改名不一致导致 movement 标记丢失
        movement_map: dict[str, str] = {}
        movement_map_by_name: dict[str, str] = {}
        if movements:
            for m in movements:
                direction = "↑升级" if m["direction"] == "promotion" else "↓降级"
                score = (
                    f"{m['total_stars']}/{m['max_stars']}★"
                    if m.get("max_stars") else f"{m['total_stars']}★"
                )
                label = f"{direction}({score})"
                tag = m.get("player_tag")
                if tag:
                    movement_map[tag] = label
                movement_map_by_name[m["account_name"]] = label

        for tr in team_results:
            for member in tr["members"]:
                name = member.get("account_name")
                if not name:
                    continue
                # 定向安排可能跨越实战/壳子边界，最终类型必须以实际队伍为准。
                member["league_type"] = tr["category"]
                # 优先按 player_tag 匹配，回退到 account_name
                tag = member.get("player_tag")
                label = movement_map.get(tag) if tag else None
                if label is None and name in movement_map_by_name:
                    label = movement_map_by_name[name]
                if label:
                    member["movement"] = label
                elif member.get("movement") is None:
                    # 未标记的成员补充标识
                    if tr["category"] == LEAGUE_SHELL and name in star_data:
                        member["movement"] = f"↓转壳({star_data[name]}★)"
                    elif tr["category"] == LEAGUE_COMBAT and name not in star_data:
                        member["movement"] = "新"

        # 构建 ordered_with_team（含 team_name 的排序名单）
        # 从 final_list 和 team_results 重建
        assignment_map: dict[str, tuple[str, str]] = {}
        cur_team_map: dict[str, str] = {}
        coc_team_name_map: dict[str, str] = {}  # COC 真实名称，供 Excel team_name 列
        team_reg_info_map: dict[str, str] = {}  # 用于回写 registrations.team_info
        for tr in team_results:
            tn = tr["team_name"]
            cat = tr["category"]
            coc_name = tr.get("coc_name") or ""
            clan_tag = tr.get("clan_tag") or ""
            ti = tr.get("team_index")
            # cur_team 展示格式: "{team_index} {team_alias} {coc_name}"
            if ti is not None:
                cur_team = f"{ti} {tn}"
                if coc_name:
                    cur_team += f" {coc_name}"
            else:
                cur_team = tn
            # registrations.team_info 回写格式: "{team_index} {team_alias} {coc_name} {clan_tag}"
            reg_team_info = f"{ti} {tn}"
            if coc_name:
                reg_team_info += f" {coc_name}"
            reg_team_info += f" {clan_tag}"
            for m in tr["members"]:
                key = m.get("account_name") or ""
                if key:
                    assignment_map[key] = (tn, cat)
                    # 优先用成员自带的 cur_team（白名单/后移可能已更新）
                    cur_team_map[key] = m.get("cur_team") or cur_team
                    coc_team_name_map[key] = coc_name
                    team_reg_info_map[key] = reg_team_info

        ordered_with_team: list[dict] = []
        # final_list 的顺序就是输出顺序
        for item in final_list:
            item = dict(item)
            name = item.get("account_name") or ""
            if name in assignment_map:
                # team_name 在 Excel 表头中存 COC 真实名称（空就留空）
                item["team_name"] = coc_team_name_map.get(name, "") or ""
                item["team_alias"], item["league_type"] = assignment_map[name]
                item["cur_team"] = cur_team_map.get(name, "")
            else:
                item["team_name"] = None
                item["team_alias"] = None
                item["cur_team"] = None
            # prev_team 来自 baseline_rebuilder（上月老兵有值，新报名为空）
            if not item.get("prev_team"):
                item["prev_team"] = None
            # 注入 movement
            if name in movement_map:
                item["movement"] = movement_map[name]
            ordered_with_team.append(item)

        # 将白名单插入的人员（不在 final_list 中）插入到对应队伍在 ordered_with_team 的开头位置
        final_names = {item.get("account_name") for item in ordered_with_team}
        # 按队伍收集白名单新增人员，记录插入偏移
        whitelist_inserts: dict[int, list[dict]] = {}  # team_index → [items]
        for tr in team_results:
            ti = tr.get("team_index")
            tn = tr["team_name"]
            coc_name = tr.get("coc_name") or ""
            for m in tr["members"]:
                m_name = m.get("account_name") or ""
                if m_name and m_name not in final_names:
                    item = {
                        "account_name": m_name,
                        "player_tag": m.get("player_tag"),
                        "player_name": m.get("player_name"),
                        "league_type": m.get("league_type") or tr["category"],
                        "movement": m.get("movement") or "白名单",
                        "cur_team": m.get("cur_team", f"{ti} {tn}"),
                        "team_name": coc_name or None,
                        "team_alias": tn,
                        "prev_team": None,
                        "rank_order": None,
                        "account_type": None,
                        "trophies": None,
                        "match_value": None,
                        "history_score": None,
                        "reg_id": None,
                    }
                    whitelist_inserts.setdefault(ti, []).append(item)
                    final_names.add(m_name)

        if whitelist_inserts:
            # 从后往前插入，避免索引偏移
            for ti in sorted(whitelist_inserts.keys(), reverse=True):
                items = whitelist_inserts[ti]
                # 找到该队伍在 ordered_with_team 中的第一个位置
                insert_pos = len(ordered_with_team)
                for idx, item in enumerate(ordered_with_team):
                    if item.get("team_alias") and assignment_map.get(item.get("account_name", "")):
                        alias, _cat = assignment_map[item["account_name"]]
                        # 找到同一队伍别名的第一个成员
                        if alias == team_results[ti]["team_name"] and idx < insert_pos:
                            insert_pos = idx
                            break
                for item in reversed(items):
                    ordered_with_team.insert(insert_pos, item)

        # 最终名单顺序已确定，重新生成 rank_order 反映实际位次
        for idx, item in enumerate(ordered_with_team, start=1):
            item["rank_order"] = idx

        # 重跑时先清空本期旧结果，确保新黑名单、排除名单和缺失人员不会
        # 残留上一次的 league_type / rank_order / team_info。
        with self.player_service.transaction():
            self.reg_repo.clear_arrangements(period)

            # 回写最终 rank_order 到 DB（此前 update_arrangement 写入的是初次排序的位次）
            for item in ordered_with_team:
                if item.get("reg_id") is not None:
                    self.reg_repo.update_arrangement(
                        item["reg_id"], item.get("league_type", ""), item["rank_order"]
                    )

            # 回写 team_info（格式: "{team_index} {team_alias} {coc_name} {clan_tag}"）
            for item in ordered_with_team:
                name = item.get("account_name") or ""
                reg_team_info = team_reg_info_map.get(name)
                if item.get("reg_id") is not None and reg_team_info:
                    self.reg_repo.update_team_info(
                        item["reg_id"], reg_team_info
                    )

        # 打印升降级日志
        if movements:
            print("\n[升降级] 本月人员调整：")
            for m in movements:
                direction = "↑升级" if m["direction"] == "promotion" else "↓降级"
                score = (
                    f"{m['total_stars']}/{m['max_stars']}星"
                    if m.get("max_stars") else f"{m['total_stars']}星"
                )
                print(
                    f"  {m['account_name']} ({score}) "
                    f"{direction}: slot {m['from_slot']} → {m['to_slot']}"
                )

        # 打印离队情况
        if removed_list:
            print(f"\n[离队/缺失] {len(removed_list)} 人本月未参加实战：")
            for m in removed_list:
                stars = star_data.get(m["account_name"])
                star_str = f" ({stars}星)" if stars is not None else ""
                print(f"  {m['account_name']}{star_str}")

        if black_hits:
            print(f"\n[黑名单] {len(black_hits)} 人被黑名单过滤：")
            for name in black_hits:
                print(f"  {name}")

        # 保存离队信息供 arrange_and_export 使用
        self._last_removed_list = removed_list
        self._last_black_hits = black_hits

        return ordered_with_team, team_results, movements, star_data

    def _build_part4_grid(
        self, team_results: list[dict]
    ) -> tuple[list[list[str]], list[int]]:
        """构建 Part4 联赛名单排布网格（备份留底）。

        返回 (grid, title_row_indices):
          - grid: list[list[str]]，每行 6 列；前 5 列是正式名单，第 6 列是替补
          - title_row_indices: 抬头行在 grid 中的行索引列表
        """
        # clan_name / leader_name 已在 arrange() 阶段通过 COC API 注入 teams_cfg，
        # 并由 build_teams 透传到 team_results，此处直接从 team_results 取。
        grid: list[list[str]] = []
        title_indices: list[int] = []

        for i, tr in enumerate(team_results):
            cat = "实战" if tr["category"] == LEAGUE_COMBAT else "壳子"
            # 记录抬头行索引
            title_indices.append(len(grid))
            # 抬头 6 列：队伍信息 | clan_tag | 部落名 | 首领 | 管理 | 替补
            cap_info = f"{tr['filled_count']}/{tr['member_count']}"
            col1 = f"{cat}: {tr['team_name']} {cap_info}"
            col2 = tr.get("clan_tag", "")
            col3 = tr.get("coc_name", "")
            leader_name = tr.get("leader_name", "")
            col4 = f"首领:{leader_name}" if leader_name else ""
            col5 = f"管理:{tr.get('manager', '')} 开战/捐兵给一份额外"
            substitutes = tr.get("substitutes") or []
            col6 = f"替补:{len(substitutes)}人" if substitutes else ""
            grid.append([col1, col2, col3, col4, col5, col6])

            members = tr["members"]
            is_shell = tr["category"] == LEAGUE_SHELL
            member_chunks = [members[j:j + 5] for j in range(0, len(members), 5)]
            row_count = max(len(member_chunks), len(substitutes))
            for row_index in range(row_count):
                chunk = member_chunks[row_index] if row_index < len(member_chunks) else []
                row: list[str] = []
                for m in chunk:
                    name = m.get("account_name", "")
                    if is_shell:
                        mv = int(m.get("match_value") or 0)
                        row.append(f"{name} {mv}")
                    else:
                        row.append(name)
                row.extend([""] * (5 - len(row)))
                substitute_name = ""
                if row_index < len(substitutes):
                    substitute_name = substitutes[row_index].get("account_name", "")
                row.append(substitute_name)
                grid.append(row)

            if i < len(team_results) - 1:
                grid.append(["", "", "", "", "", ""])

        return grid, title_indices

    def arrange_and_export(
        self,
        period: str,
        target: str,
        weights: dict | None = None,
        sheet: str | None = None,
        teams: list[dict] | None = None,
        combat_min_match_value: float | None = None,
        star_data: dict[str, int] | None = None,
        substitutes: list[dict] | None = None,
    ) -> tuple[list[dict], list[dict], list[dict], str]:
        """生成名单并导出到表格的新 sheet。

        同一 sheet 包含两部分：上半部分为排序名单（含 team_name 列），
        下半部分按队伍分组展示分配明细。
        sheet 缺省按月份命名为 "名单_<period>"。
        返回 (含 team_name 排序名单, 队伍分配结果, 升降级日志, 实际 sheet 名)。
        """
        ordered, team_results, movements, star_data = self.arrange(
            period, weights, teams, combat_min_match_value, star_data, substitutes
        )

        # 拼接输出行：排序名单 + 空白分隔 + 队伍明细
        # 第一部分：排序名单（使用排序名单表头）
        combined_rows: list[dict] = [
            {h: item.get(h) for h in ARRANGEMENT_OUTPUT_HEADERS}
            for item in ordered
        ]

        # 分隔符：两行空白 + 标题行
        for _ in range(2):
            combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})
        combined_rows.append(
            {
                **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                "rank_order": "=== 战队分配 ===",
            }
        )

        # 第二部分：逐队展示
        # clan_name / leader_name 已在 arrange() 阶段注入 teams_cfg 并透传到 team_results，
        # 此处直接取，不需要再调 _fetch_clan_info。
        combat_label = {LEAGUE_COMBAT: "实战", LEAGUE_SHELL: "壳子"}
        for tr in team_results:
            cat = combat_label.get(tr["category"], tr["category"])
            if tr["reserved_empty"] > 0:
                cap_info = f"{tr['filled_count']}/{tr['member_count'] - tr['reserved_empty']}+{tr['reserved_empty']}"
            else:
                cap_info = f"{tr['filled_count']}/{tr['member_count']}"
            substitute_count = len(tr.get("substitutes") or [])
            substitute_info = f" 替补:{substitute_count}人" if substitute_count else ""
            clan_tag = tr.get("clan_tag", "")
            clan_name = tr.get("coc_name", "") or ""
            leader_name = tr.get("leader_name", "")
            league_info = f"({tr.get('league_level')}) " if tr.get("league_level") else ""
            config_leader = f"领队:{tr.get('leader', '')} " if tr.get("leader") else ""
            clan_leader = f"首领:{leader_name} " if leader_name else ""
            title = (
                f"{cat}: {tr['team_name']} "
                f"{league_info}"
                f"{clan_tag} "
                f"{clan_name} "
                f"{config_leader}"
                f"{clan_leader}"
                f"管理:{tr.get('manager', '')} 开战/捐兵给一份额外 "
                f"满员:{cap_info}{substitute_info}"
            )
            # 队伍标题行
            combined_rows.append(
                {
                    **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                    "rank_order": title,
                }
            )
            # 队伍成员行
            coc_name = tr.get("coc_name", "") or ""
            for m in tr["members"]:
                # team_name 列统一用 COC 真实名称（空就留空）
                member_row = {h: m.get(h) for h in ARRANGEMENT_OUTPUT_HEADERS}
                member_row["team_name"] = coc_name or None
                combined_rows.append(member_row)
            # 替补不进入正式 members，在工作名单中单独留痕。
            for substitute in tr.get("substitutes") or []:
                substitute_row = {
                    h: substitute.get(h) for h in ARRANGEMENT_OUTPUT_HEADERS
                }
                substitute_row["movement"] = "替补"
                substitute_row["team_name"] = coc_name or None
                combined_rows.append(substitute_row)
            # 队伍之间空一行
            combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})

        # 第三部分：离队情况（名单4 + 黑名单命中）
        removed_list = getattr(self, "_last_removed_list", [])
        black_hits = getattr(self, "_last_black_hits", [])

        if removed_list or black_hits:
            combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})
            total_absent = len(removed_list) + len(black_hits)
            combined_rows.append({
                **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                "rank_order": f"=== 离队情况（共{total_absent}人）===",
            })

            # 离队/缺失人员（名单4）
            if removed_list:
                combined_rows.append({
                    **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                    "rank_order": f"  [实战缺失] {len(removed_list)}人（上月实战，本月未参加）",
                })
                for m in removed_list:
                    stars = star_data.get(m["account_name"])
                    star_str = f"({stars}★)" if stars is not None else ""
                    prev_ti = m.get("team_index")
                    prev_tn = m.get("team_name", "")
                    prev_team = f"{prev_ti} {prev_tn}" if (prev_ti is not None and prev_tn) else prev_tn
                    combined_rows.append({
                        **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                        "account_name": m["account_name"],
                        "player_tag": self.player_service.resolve_tag_by_name(m["account_name"]),
                        "movement": f"缺失{star_str}",
                        "team_name": m.get("team_name", ""),
                        "prev_team": prev_team,
                    })
                combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})

            # 黑名单命中
            if black_hits:
                combined_rows.append({
                    **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                    "rank_order": f"  [黑名单] {len(black_hits)}人",
                })
                for name in black_hits:
                    combined_rows.append({
                        **{h: None for h in ARRANGEMENT_OUTPUT_HEADERS},
                        "account_name": name,
                        "player_tag": self.player_service.resolve_tag_by_name(name),
                        "movement": "黑名单",
                    })
                combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})

        # ===== Part 4: 联赛名单排布（备份留底） =====
        # Part4 独立写入（6 列 grid，第 6 列为替补），不混入 combined_rows 的 dict，
        # 避免 ARRANGEMENT_OUTPUT_HEADERS 中多余列在 Part4 区域产生空列。
        # 在 combined_rows 末尾追加空行占位，让 write_sheet 预留空间，
        # 然后用 updateRangeRequest 覆盖写入 Part4 数据。
        grid, title_indices = self._build_part4_grid(team_results)
        part4_row_count = 2 + len(grid)  # 空行 + 标题 + grid

        # 追加空行占位
        for _ in range(part4_row_count):
            combined_rows.append({h: None for h in ARRANGEMENT_OUTPUT_HEADERS})

        sheet_name = sheet or f"名单_{period}"
        self.excel_io.write_sheet(
            target,
            combined_rows,
            headers=ARRANGEMENT_OUTPUT_HEADERS,
            sheet=sheet_name,
        )

        # 追加 Part4（6 列 grid，覆盖空行占位）
        self._append_part4_to_sheet(target, sheet_name, grid, title_indices)

        return ordered, team_results, movements, sheet_name

    def _append_part4_to_sheet(
        self,
        target: str,
        sheet_name: str,
        grid: list[list[str]],
        title_indices: list[int],
    ) -> None:
        """将 Part4 网格追加到已有 sheet 末尾（6 列，不经过 header 映射）。

        在 write_sheet 调用前已预留行数，这里直接用 updateRangeRequest
        从已有数据末尾写入 Part4，不删表重建，保持原有格式不变。
        """
        from shared.io_adapter.tencent_doc import TencentDocAdapter
        if not isinstance(self.excel_io, TencentDocAdapter):
            return

        adapter = self.excel_io
        file_id = adapter._require_file_id(target)
        props = adapter._list_sheets(file_id)
        target_sheet = adapter._find_sheet(props, sheet_name)
        if target_sheet is None:
            return

        sheet_id = target_sheet["sheetId"]
        total_rows = int(target_sheet.get("rowCount") or 0)
        # Part4 行数：空行 + 标题 + grid
        part4_total = 2 + len(grid)
        start_row = total_rows - part4_total
        column_count = max((len(row) for row in grid), default=6)

        # 构建 Part4 矩阵
        matrix: list[list[dict]] = []
        # 空行
        matrix.append([adapter._cell("") for _ in range(column_count)])
        # 标题行
        matrix.append(
            [adapter._cell("=== 联赛名单排布（备份留底） ===")]
            + [adapter._cell("") for _ in range(column_count - 1)]
        )
        # grid 行
        for i, row in enumerate(grid):
            fmt = {"fontColor": {"red": 255, "green": 0, "blue": 0, "alpha": 255}} if i in title_indices else None
            cells = [adapter._cell(v, fmt) for v in row]
            while len(cells) < column_count:
                cells.append(adapter._cell(""))
            matrix.append(cells)

        # 分片写入
        from shared.io_adapter.tencent_doc import _MAX_UPDATE_ROWS, _MAX_UPDATE_CELLS
        rows_per_chunk = min(
            _MAX_UPDATE_ROWS,
            max(_MAX_UPDATE_CELLS // column_count, 1),
        )
        for chunk_start in range(0, len(matrix), rows_per_chunk):
            chunk = matrix[chunk_start:chunk_start + rows_per_chunk]
            adapter._batch_update(
                file_id,
                [{
                    "updateRangeRequest": {
                        "sheetId": sheet_id,
                        "gridData": {
                            "startRow": start_row + chunk_start,
                            "startColumn": 0,
                            "rows": [{"values": line} for line in chunk],
                        },
                    }
                }],
            )

    # 公示文档前 20 行固定文字（不随月份变化）
    PUBLISH_FIXED_ROWS: list[list[str]] = [
        ["苍穹联赛报名", "", "", "", ""],
        ["联赛开始，各部落暗号为999，加盟部落暗号找自己首领", "", "", "", ""],
        ["惑音天城 群英殿 火星 souls Avalon默认不开联赛", "", "", "", ""],
        ["1号下午4点～晚上10点开联赛，从上往下开，人够就发车，早点到", "", "", "", ""],
        ["miss想念香香", "", "", "", ""],
        ["打壳子的规则：前12小时打对位，后12小时随意打。", "", "", "", ""],
        ["额外规则：冠二、冠三保级和大一定级管理捐联赛防守援兵给一份额外，壳子管理给一份额外", "", "", "", ""],
        ["额外规则：混营日常捐 部落战防守援兵给一份额外：天下恶魔 Ik8888 日界定", "", "", "", ""],
        ["额外规则：其余按排行榜从上往下分配，壳子中多次向下偷星的跳过", "", "", "", ""],
        ["", "", "", "", ""],
        ["报名填以下收集表", "", "", "", ""],
        ["【腾讯文档】苍穹联盟联赛报名表（正式）", "", "", "", ""],
        ["https://docs.qq.com/form/page/DUnlNeWlyQ21RVElX", "", "", "", ""],
        ["", "", "", "", ""],
        ["这里仅展示最终报名结果", "", "", "", ""],
        ["月底30号这里展示联赛安排，等群里通知", "", "", "", ""],
        ["", "", "", "", ""],
        ["Excel工作薄", "", "", "", ""],
        ["sheet名称", "\"公式一\"", "", "", ""],
        ["", "", "", "", ""],
    ]

    def publish_part4_to_doc(
        self,
        period: str,
        publish_doc_id: str,
    ) -> str:
        """将 Part4（联赛名单排布网格）发布到最终报名结果公示文档。

        文档结构：前 20 行固定文字 + 第 21 行起为 Part4 队伍编排网格。
        数据来源：与 arrange_and_export 一致，走 arrange() → 排序/填充/升降级。

        Args:
            period: 联赛月份，如 "2026-08"
            publish_doc_id: 目标腾讯文档 fileId

        Returns:
            实际创建的 sheet 名称
        """
        from shared.io_adapter.tencent_doc import TencentDocAdapter
        if not isinstance(self.excel_io, TencentDocAdapter):
            raise RuntimeError("publish_part4_to_doc 仅支持腾讯文档适配器")

        # 1. 计算目标 sheet 名
        y, m = period.split("-")
        short_year = y[2:]
        month_num = str(int(m))
        sheet_name = f"{short_year}.{month_num}月联赛 报名结果"

        # 2. 走完整编排流程（排序/填充/升降级），与 arrange_and_export 数据一致
        _ordered, team_results, _movements, _star_data = self.arrange(period)

        # 3. 生成 Part4 网格（前 5 列正式成员 + 第 6 列替补）
        grid, title_indices = self._build_part4_grid(team_results)

        # 4. 拼接：前 20 行固定文字 + Part4 网格
        combined_rows = self.PUBLISH_FIXED_ROWS + grid

        # 5. 计算需要的行列数
        need_cols = max((len(row) for row in combined_rows), default=1) or 1
        need_rows = len(combined_rows)

        # 6. 写入目标文档（队伍抬头行红色字体）
        fixed_count = len(self.PUBLISH_FIXED_ROWS)
        highlight_rows = {fixed_count + idx for idx in title_indices}
        self._write_publish_sheet(
            publish_doc_id, sheet_name, combined_rows, need_rows, need_cols,
            highlight_rows=highlight_rows,
        )

        return sheet_name

    def _write_publish_sheet(
        self,
        doc_id: str,
        sheet_name: str,
        combined_rows: list[list[str]],
        row_count: int,
        col_count: int,
        highlight_rows: set[int] | None = None,
    ) -> None:
        """直接将 2D 数据写入腾讯文档（跳过 write_sheet 的 dict 转换）。

        highlight_rows: 需要红色字体的行索引集合（0-based）。
        """
        from shared.io_adapter.tencent_doc import TencentDocAdapter
        adapter = self.excel_io

        # 先查是否已有同名 sheet，有则删后重建
        props = adapter._list_sheets(doc_id)
        existing = adapter._find_sheet(props, sheet_name)
        if existing is not None:
            sheet_id = adapter._recreate_sheet(
                doc_id, existing["sheetId"], sheet_name, row_count, col_count
            )
        else:
            sheet_id = adapter._add_sheet(
                doc_id, sheet_name, row_count=row_count, col_count=col_count
            )

        # 转换为腾讯文档 cell 格式并写入
        _highlight = highlight_rows or set()
        red_fmt = {"fontColor": {"red": 255, "green": 0, "blue": 0, "alpha": 255}}
        matrix = [
            [adapter._cell(v, red_fmt if i in _highlight else None) for v in row]
            for i, row in enumerate(combined_rows)
        ]
        adapter._write_range(doc_id, sheet_id, matrix)
