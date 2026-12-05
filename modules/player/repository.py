"""player 数据访问层：accounts 表。

只负责 accounts 表的 CRUD，所有 SQL 参数绑定。持有 shared.db 注入的连接，不拥有提交权。
业务模块不直接用本类，而是通过 PlayerService。

字段分组（COC 权威组 vs 报名/战绩组）互不覆盖，靠 upsert 的 COALESCE 语义实现：
更新时只有"本次传入的非 NULL 字段"才覆盖旧值，未传入的字段（None）保持原样。
因此 coc_sync 只传 COC 组、报名只传报名组，各写各的、互不清零。
（代价：无法把某列显式清空为 NULL；本域无此需求。history_score 仍走独立方法。）
"""
from __future__ import annotations

import json
from typing import Optional

from shared.db.connection import now_iso
from shared.db.sql import execute_sql, row_to_dict

# upsert 覆盖的列（不含主键 player_tag / history_score / updated_at，另行处理）
# 瘦身后：account_type/camp_order/latest_match_value/join_combat 已下沉 registrations，
# last_reg_period 改由 registrations 实时派生，均不再经 accounts upsert。
_UPSERT_COLS = (
    "account_name",
    "exp_level",
    "trophies",
    "league_name",
    "town_hall_level",
    "clan_tag",
    "clan_role",
    "coc_raw",
    "last_synced_at",
    "season_attack_wins",
    "last_activity_at",
    "last_activity_reason",
    "activity_observed_since",
    "membership_status",
    "player_name",
    "status",
)

# 读取账号时实时派生"最后报名月份"= 该账号报名记录的最大 period（不再落列）。
# B 方案下 registrations 以 account_name 为主标识（无 FK），故按昵称关联而非 player_tag。
_LAST_REG_PERIOD = (
    "(SELECT MAX(period) FROM registrations r "
    "WHERE r.account_name = accounts.account_name) AS last_reg_period"
)
_SELECT_ACCOUNT = f"SELECT accounts.*, {_LAST_REG_PERIOD} FROM accounts"


class PlayerRepository:
    def __init__(self, conn):
        self.conn = conn

    def upsert(self, account: dict) -> None:
        """插入或更新账号档案（以 player_tag 为主键）。

        字段分组更新：ON CONFLICT 时每列取 COALESCE(excluded.col, 旧值)，
        即只有本次传入的非 NULL 值才覆盖，未传入的字段保持原样。这样：
        - coc_sync 只传 COC 组字段，不会清空报名/战绩字段；
        - 报名只传报名组字段，不会清空 COC 字段。
        history_score 不在此覆盖（由战绩模块单独更新），避免报名/同步把历史分清零。
        """
        raw = account.get("coc_raw")
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw, ensure_ascii=False)

        values = {
            "account_name": account.get("account_name"),
            "exp_level": account.get("exp_level"),
            "trophies": account.get("trophies"),
            "league_name": account.get("league_name"),
            "town_hall_level": account.get("town_hall_level"),
            "clan_tag": account.get("clan_tag"),
            "clan_role": account.get("clan_role"),
            "coc_raw": raw,
            "last_synced_at": account.get("last_synced_at"),
            "season_attack_wins": account.get("season_attack_wins"),
            "last_activity_at": account.get("last_activity_at"),
            "last_activity_reason": account.get("last_activity_reason"),
            "activity_observed_since": account.get("activity_observed_since"),
            "membership_status": account.get("membership_status"),
            "player_name": account.get("player_name"),
            "status": account.get("status"),
        }

        insert_cols = ["player_tag", *_UPSERT_COLS, "updated_at"]
        # UPDATE 覆盖：每列取 COALESCE(excluded.col, 旧值)，只有本次传入的非 NULL 值才覆盖。
        set_clause = ", ".join(
            f"{c} = COALESCE(excluded.{c}, accounts.{c})" for c in _UPSERT_COLS
        )
        insert_values = {"player_tag": account["player_tag"], **values, "updated_at": now_iso()}
        sql = f"""
        INSERT INTO accounts ({", ".join(insert_cols)})
        VALUES ({", ".join(f":{column}" for column in insert_cols)})
        ON CONFLICT(player_tag) DO UPDATE SET
            {set_clause},
            updated_at = excluded.updated_at
        """
        execute_sql(self.conn, sql, insert_values)

    def get(self, player_tag: str) -> Optional[dict]:
        row = execute_sql(
            self.conn,
            f"{_SELECT_ACCOUNT} WHERE player_tag = :player_tag",
            {"player_tag": player_tag},
        ).fetchone()
        return row_to_dict(row)

    def find_by_name(self, account_name: str) -> list[dict]:
        """按游戏昵称查账号（可能有多个：改名/重名/临时+真实并存）。"""
        if not account_name:
            return []
        rows = execute_sql(
            self.conn,
            f"{_SELECT_ACCOUNT} WHERE account_name = :account_name",
            {"account_name": account_name},
        ).fetchall()
        return [row_to_dict(row) for row in rows]

    def list_all(self) -> list[dict]:
        rows = execute_sql(self.conn, _SELECT_ACCOUNT).fetchall()
        return [row_to_dict(row) for row in rows]

    def list_by_clan_tags(self, clan_tags) -> list[dict]:
        """按当前所在部落批量查真实账号（退部对账用）。

        clan_tags 需为已规范化的 tag 可迭代对象；空集合返回 []（避免 IN () 语法错误）。
        """
        tags = [t for t in dict.fromkeys(clan_tags) if t]
        if not tags:
            return []
        binds = {f"clan_tag_{index}": tag for index, tag in enumerate(tags)}
        placeholders = ", ".join(f":{name}" for name in binds)
        rows = execute_sql(
            self.conn,
            f"{_SELECT_ACCOUNT} WHERE clan_tag IN ({placeholders})",
            binds,
        ).fetchall()
        return [row_to_dict(row) for row in rows]

    def set_clan_membership(
        self, player_tag: str, clan_tag: Optional[str],
        clan_role: Optional[str], membership_status: str,
    ) -> None:
        """显式更新玩家的部落归属与联盟成员身份（退部对账用）。

        与 upsert 的 COALESCE 语义不同：此处为显式 SET，允许把 clan_tag/clan_role
        清空为 NULL（玩家已无部落）。仅动这三列，不触碰 COC 属性(等级/奖杯)、
        报名/战绩组与 history_score。
        """
        execute_sql(
            self.conn,
            "UPDATE accounts SET clan_tag = :clan_tag, clan_role = :clan_role, "
            "membership_status = :membership_status, updated_at = :updated_at "
            "WHERE player_tag = :player_tag",
            {
                "clan_tag": clan_tag,
                "clan_role": clan_role,
                "membership_status": membership_status,
                "updated_at": now_iso(),
                "player_tag": player_tag,
            },
        )

    def update_status(self, player_tag: str, status: str) -> None:
        execute_sql(
            self.conn,
            "UPDATE accounts SET status = :status, updated_at = :updated_at "
            "WHERE player_tag = :player_tag",
            {"status": status, "updated_at": now_iso(), "player_tag": player_tag},
        )

    def update_history_score(self, player_tag: str, score: float) -> None:
        execute_sql(
            self.conn,
            "UPDATE accounts SET history_score = :score, updated_at = :updated_at "
            "WHERE player_tag = :player_tag",
            {"score": score, "updated_at": now_iso(), "player_tag": player_tag},
        )

    def mark_activity(self, player_tag: str, at: str, reasons: list[str]) -> None:
        """记录由战争等公开事实检测到的活动，不改动账号其它字段。"""
        execute_sql(
            self.conn,
            """UPDATE accounts
               SET last_activity_at = :last_activity_at,
                   last_activity_reason = :last_activity_reason,
                   updated_at = :updated_at
               WHERE player_tag = :player_tag""",
            {
                "last_activity_at": at,
                "last_activity_reason": json.dumps(reasons, ensure_ascii=False),
                "updated_at": now_iso(),
                "player_tag": player_tag,
            },
        )
