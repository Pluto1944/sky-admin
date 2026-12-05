"""cwl_registration 数据访问层：registrations 表。

只负责 registrations 表的读写，参数绑定 SQL，持有 shared.db 注入的连接，不拥有提交权。
B 方案下 registrations 是"报名事实的自包含源"：以 account_name（报名昵称）为主标识，
(account_name, period) 唯一，重复导入时覆盖更新；player_tag 仅为命中真实账号时的
关联缓存（可空、无 FK）。
"""
from __future__ import annotations

from typing import Optional

from shared.db.sql import execute_sql, row_to_dict


class RegistrationRepository:
    def __init__(self, conn):
        self.conn = conn

    def add_registration(self, reg: dict) -> int:
        """新增报名记录。(account_name, period) 唯一，重复导入时覆盖更新。

        account_name 为报名昵称（主标识，必填）；player_name 为主号归属（自持）；
        player_tag 为命中真实账号时缓存的关联（可空）。account_type 为本月账号分类。
        重复导入按 excluded 覆盖（player_tag 命中后也随之更新缓存）。
        """
        sql = """
        INSERT INTO registrations
            (account_name, player_name, period, match_value, join_combat,
             willing_to_manage, account_type, league_type, rank_order, player_tag)
        VALUES (:account_name, :player_name, :period, :match_value, :join_combat,
                :willing_to_manage, :account_type, :league_type, :rank_order, :player_tag)
        ON CONFLICT(account_name, period) DO UPDATE SET
            player_name        = excluded.player_name,
            match_value        = excluded.match_value,
            join_combat        = excluded.join_combat,
            willing_to_manage  = excluded.willing_to_manage,
            account_type       = excluded.account_type,
            player_tag         = COALESCE(excluded.player_tag, registrations.player_tag)
        RETURNING id
        """
        row = execute_sql(
            self.conn,
            sql,
            {
                "account_name": reg["account_name"],
                "player_name": reg.get("player_name"),
                "period": reg["period"],
                "match_value": reg.get("match_value"),
                "join_combat": 1 if reg.get("join_combat") else 0,
                "willing_to_manage": 1 if reg.get("willing_to_manage") else 0,
                "account_type": reg.get("account_type"),
                "league_type": reg.get("league_type"),
                "rank_order": reg.get("rank_order"),
                "player_tag": reg.get("player_tag"),
            },
        ).fetchone()
        return int(row[0])

    def delete_period(self, period: str) -> int:
        """删除指定月份的报名快照，避免完整导入后残留旧账号。"""
        cur = execute_sql(
            self.conn,
            "DELETE FROM registrations WHERE period = :period",
            {"period": period},
        )
        return cur.rowcount

    def get_registrations(self, period: str) -> list[dict]:
        rows = execute_sql(
            self.conn,
            "SELECT * FROM registrations WHERE period = :period",
            {"period": period},
        ).fetchall()
        return [row_to_dict(row) for row in rows]


    def last_period_of(self, account_name: str) -> Optional[str]:
        """该昵称报名过的最后月份（= 其报名记录的最大 period）；从未报名返回 None。

        报名维度状态推断的数据源（替代已废弃的 accounts.last_reg_period）。
        """
        if not account_name:
            return None
        row = execute_sql(
            self.conn,
            "SELECT MAX(period) AS p FROM registrations WHERE account_name = :account_name",
            {"account_name": account_name},
        ).fetchone()
        value = row_to_dict(row)
        return value["p"] if value and value["p"] else None

    def update_arrangement(
        self, reg_id: int, league_type: str, rank_order: int
    ) -> None:
        execute_sql(
            self.conn,
            "UPDATE registrations SET league_type = :league_type, "
            "rank_order = :rank_order WHERE id = :id",
            {"league_type": league_type, "rank_order": rank_order, "id": reg_id},
        )

    def clear_arrangements(self, period: str) -> int:
        """清空本期旧编排，避免重跑后被过滤账号保留历史队伍。"""
        cur = execute_sql(
            self.conn,
            """
            UPDATE registrations
            SET league_type = NULL, rank_order = NULL, team_info = NULL
            WHERE period = :period
            """,
            {"period": period},
        )
        return cur.rowcount

    def update_team_info(self, reg_id: int, team_info: str) -> None:
        """回写该报名记录分配到哪个队伍。"""
        execute_sql(
            self.conn,
            "UPDATE registrations SET team_info = :team_info WHERE id = :id",
            {"team_info": team_info, "id": reg_id},
        )
