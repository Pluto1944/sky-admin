"""SQLite 连接、schema bootstrap 与幂等迁移。

每个 ``Database`` 实例持有自己的 SQLite 连接。API 文件库按请求创建实例；内存测试库
由依赖层复用单实例以共享数据。Repository 通过依赖注入复用当前用例/请求的连接。
主业务 schema 集中维护于此，避免业务模块各自建表。

``db_path=':memory:'`` 用于测试。
"""
from __future__ import annotations

import fcntl
import os
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from .farm_external_schema import FARM_EXTERNAL_DDL, FARM_EXTERNAL_ROUND_DDL


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# accounts 建表模板（{table} 便于重建迁移时先建新表再改名）。
# 瘦身后只保留"账号级事实"：COC 权威组 + player_name/status/history_score。
# 按月维度的 account_type/camp_order/match_value/join_combat 全部下沉到 registrations；
# last_reg_period 改由 registrations 实时派生，不再落列。
_ACCOUNTS_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    player_tag         TEXT PRIMARY KEY,   -- COC 真实 Tag（走 A 后名实相符）
    -- COC 权威组（由 coc_sync 更新）
    account_name       TEXT,               -- 游戏昵称（COC 为主）
    exp_level          INTEGER,            -- 等级
    trophies           INTEGER,            -- 奖杯
    league_name        TEXT,               -- 联赛段位
    town_hall_level    INTEGER,            -- 大本营等级
    clan_tag           TEXT,               -- 当前所在部落（多部落汇总区分来源）
    clan_role          TEXT,               -- 部落职位
    coc_raw            TEXT,               -- COC 原始成员数据全量快照(JSON)，扩展字段零改表
    last_synced_at     TEXT,               -- 最近一次 COC 同步时间
    season_attack_wins INTEGER,            -- 当前赛季主世界进攻胜场（玩家详情）
    last_activity_at   TEXT,               -- 最近检测到公开数据有效变化时间
    last_activity_reason TEXT,              -- 有效变化原因 JSON 数组
    activity_observed_since TEXT,           -- 开始观察公开数据变化的时间
    membership_status  TEXT DEFAULT 'member', -- 联盟部落身份：member=在联盟部落 / left=已退部
    -- 账号级事实（非 COC，但描述账号本身；按月维度已下沉子表）
    player_name        TEXT,               -- 归属人（主号）
    status             TEXT,               -- 报名维度状态 active/missed/...
    history_score      REAL DEFAULT 0,     -- 历史分（战绩组）
    updated_at         TEXT
);
"""

# registrations 表（B 方案：报名事实的自包含源，不依赖 accounts）。
# - 自持 account_name（报名昵称，报名事实主标识）与 player_name（主号归属），
#   展示/派生不再依赖 accounts join。
# - player_tag 降为"命中真实账号时缓存的关联"：可空、无 FK；命中不了就留空。
# - 唯一键为 (account_name, period)：过渡期靠昵称去重，且 player_tag 多为 NULL 不能做唯一键。
# - 去掉 FOREIGN KEY(player_tag) REFERENCES accounts：解除"报名必须先在主表建行"的硬约束。
# {table} 便于重建迁移时先建新表再改名。
_REGISTRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS {table} (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    account_name      TEXT NOT NULL,           -- 报名昵称：报名事实主标识（报名表必有）
    player_name       TEXT,                    -- 主号归属（报名表自持，不再从 accounts join）
    period            TEXT NOT NULL,
    match_value       REAL,
    join_combat       INTEGER,
    willing_to_manage INTEGER,                 -- 是否愿意做联赛管理员（报名表字段）
    account_type      TEXT,                    -- 本月账号分类 combat / normal
    league_type       TEXT,                    -- 编排产物
    rank_order        INTEGER,                 -- 编排产物
    player_tag        TEXT,                    -- 可空：命中的真实账号 tag，作关联缓存（无 FK）
    team_info         TEXT,                    -- 分配到哪个队伍（如"0 泰坦二 苍穹·天空之城 #2QQ"），NULL=未分配
    UNIQUE(account_name, period)
);
"""

_LEAGUE_TEAMS_DDL = """
CREATE TABLE IF NOT EXISTS league_teams (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    period          TEXT NOT NULL,
    team_index      INTEGER NOT NULL,
    team_alias      TEXT NOT NULL,
    team_name       TEXT,
    clan_tag        TEXT,
    category        TEXT NOT NULL,
    member_count    INTEGER NOT NULL,
    leader          TEXT,
    league_level    TEXT,
    reserved_slots  INTEGER DEFAULT 0,
    UNIQUE(period, team_index)
);
"""

_LEAGUE_RESULTS_DDL = """
CREATE TABLE IF NOT EXISTS league_results (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    period          TEXT NOT NULL,
    team_index      INTEGER NOT NULL,
    team_alias      TEXT NOT NULL,
    team_name       TEXT,
    clan_tag        TEXT,
    category        TEXT NOT NULL,
    player_tag      TEXT NOT NULL,
    account_name    TEXT,
    total_stars     INTEGER,
    attacks         INTEGER,
    appearances     INTEGER,
    missed_attacks  INTEGER,
    offense_1stars  INTEGER,
    offense_3stars  INTEGER DEFAULT 0,
    defense_3stars  INTEGER DEFAULT 0,
    defense_total   INTEGER DEFAULT 0,
    fetched_at      TEXT,
    raw_metrics     TEXT,
    UNIQUE(period, clan_tag, player_tag),
    FOREIGN KEY(player_tag) REFERENCES accounts(player_tag)
);
"""

_WECHAT_USERS_DDL = """
CREATE TABLE IF NOT EXISTS wechat_users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    openid        TEXT NOT NULL UNIQUE,
    nickname      TEXT,
    avatar_url    TEXT,
    role          TEXT DEFAULT 'member',
    account_name  TEXT,
    player_tag    TEXT,
    created_at    TEXT,
    updated_at    TEXT
);
"""

_ALLIANCE_CORE_DDL = """
CREATE TABLE IF NOT EXISTS alliance_plans (
    plan_code          TEXT PRIMARY KEY,
    display_name       TEXT NOT NULL,
    max_clans          INTEGER NOT NULL CHECK(max_clans > 0),
    sync_tier          TEXT NOT NULL CHECK(sync_tier IN ('low', 'high', 'internal')),
    entitlements_json  TEXT NOT NULL DEFAULT '{}',
    status             TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active', 'inactive')),
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alliances (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_key       TEXT NOT NULL UNIQUE,
    name               TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active', 'suspended', 'archived')),
    plan_code          TEXT NOT NULL,
    creation_source    TEXT NOT NULL DEFAULT 'user'
                       CHECK(creation_source IN ('user', 'platform', 'migration')),
    clan_limit_override INTEGER CHECK(clan_limit_override IS NULL OR clan_limit_override > 0),
    created_by_user_id INTEGER,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    FOREIGN KEY(plan_code) REFERENCES alliance_plans(plan_code),
    FOREIGN KEY(created_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS alliance_members (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_id INTEGER NOT NULL,
    user_id     INTEGER NOT NULL,
    role        TEXT NOT NULL CHECK(role IN ('member', 'admin', 'leader')),
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'invited', 'left', 'removed', 'blocked')),
    joined_at   TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    UNIQUE(alliance_id, user_id),
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES wechat_users(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_alliance_members_one_active_leader
ON alliance_members(alliance_id)
WHERE role = 'leader' AND status = 'active';

CREATE INDEX IF NOT EXISTS idx_alliance_members_user_status
ON alliance_members(user_id, status);

CREATE TABLE IF NOT EXISTS alliance_clans (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_id         INTEGER NOT NULL,
    clan_tag            TEXT NOT NULL,
    clan_name           TEXT,
    category            TEXT NOT NULL DEFAULT 'other'
                        CHECK(category IN ('combat', 'normal', 'farm', 'flat', 'other')),
    sort_order          INTEGER NOT NULL DEFAULT 0 CHECK(sort_order >= 0),
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'inactive', 'removed')),
    verification_status TEXT NOT NULL DEFAULT 'unverified'
                        CHECK(verification_status IN ('unverified', 'verified', 'disputed', 'revoked')),
    verified_by_user_id INTEGER,
    verified_at         TEXT,
    source              TEXT NOT NULL DEFAULT 'manual'
                        CHECK(source IN ('manual', 'config_migration')),
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE(alliance_id, clan_tag),
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(verified_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_alliance_clans_tag_status
ON alliance_clans(clan_tag, status);

CREATE TRIGGER IF NOT EXISTS trg_alliance_clans_active_limit_insert
BEFORE INSERT ON alliance_clans
WHEN NEW.status = 'active'
BEGIN
    SELECT CASE WHEN (
        SELECT COUNT(*) FROM alliance_clans
        WHERE alliance_id = NEW.alliance_id AND status = 'active'
    ) >= (
        SELECT COALESCE(a.clan_limit_override, p.max_clans)
        FROM alliances a
        JOIN alliance_plans p ON p.plan_code = a.plan_code
        WHERE a.id = NEW.alliance_id
    ) THEN RAISE(ABORT, 'alliance active clan limit exceeded') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_alliance_clans_active_limit_update
BEFORE UPDATE OF alliance_id, status ON alliance_clans
WHEN NEW.status = 'active'
 AND (OLD.status != 'active' OR OLD.alliance_id != NEW.alliance_id)
BEGIN
    SELECT CASE WHEN (
        SELECT COUNT(*) FROM alliance_clans
        WHERE alliance_id = NEW.alliance_id AND status = 'active' AND id != OLD.id
    ) >= (
        SELECT COALESCE(a.clan_limit_override, p.max_clans)
        FROM alliances a
        JOIN alliance_plans p ON p.plan_code = a.plan_code
        WHERE a.id = NEW.alliance_id
    ) THEN RAISE(ABORT, 'alliance active clan limit exceeded') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_alliances_plan_clan_limit_update
BEFORE UPDATE OF plan_code ON alliances
WHEN OLD.plan_code != NEW.plan_code
BEGIN
    SELECT CASE WHEN (
        SELECT COUNT(*) FROM alliance_clans
        WHERE alliance_id = OLD.id AND status = 'active'
    ) > COALESCE(
        NEW.clan_limit_override,
        (SELECT max_clans FROM alliance_plans WHERE plan_code = NEW.plan_code)
    ) THEN RAISE(ABORT, 'alliance active clan limit exceeded by plan change') END;
END;

CREATE TRIGGER IF NOT EXISTS trg_alliance_plans_max_clans_update
BEFORE UPDATE OF max_clans ON alliance_plans
WHEN NEW.max_clans < OLD.max_clans
BEGIN
    SELECT CASE WHEN EXISTS (
        SELECT 1
        FROM alliances a
        WHERE a.plan_code = OLD.plan_code
          AND (
              SELECT COUNT(*) FROM alliance_clans c
              WHERE c.alliance_id = a.id AND c.status = 'active'
          ) > COALESCE(a.clan_limit_override, NEW.max_clans)
    ) THEN RAISE(ABORT, 'plan max_clans is below an active alliance clan count') END;
END;

CREATE TABLE IF NOT EXISTS alliance_visits (
    alliance_id      INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    is_default       INTEGER NOT NULL DEFAULT 0 CHECK(is_default IN (0, 1)),
    is_hidden        INTEGER NOT NULL DEFAULT 0 CHECK(is_hidden IN (0, 1)),
    hidden_at        TEXT,
    first_visited_at TEXT NOT NULL,
    last_visited_at  TEXT NOT NULL,
    PRIMARY KEY(alliance_id, user_id),
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES wechat_users(id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_alliance_visits_one_default_per_user
ON alliance_visits(user_id)
WHERE is_default = 1;

CREATE TABLE IF NOT EXISTS alliance_audit_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key     TEXT UNIQUE,
    alliance_id   INTEGER NOT NULL,
    actor_user_id INTEGER,
    action        TEXT NOT NULL,
    entity_type   TEXT NOT NULL,
    entity_id     TEXT,
    details_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(actor_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_alliance_audit_alliance_created
ON alliance_audit_events(alliance_id, created_at DESC);

CREATE TABLE IF NOT EXISTS alliance_share_links (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    token_hash         TEXT NOT NULL UNIQUE,
    alliance_id        INTEGER NOT NULL,
    created_by_user_id INTEGER NOT NULL,
    visibility         TEXT NOT NULL DEFAULT 'member'
                       CHECK(visibility IN ('member', 'public')),
    share_type         TEXT NOT NULL DEFAULT 'invite'
                       CHECK(share_type IN ('browse', 'invite')),
    status             TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active', 'revoked', 'expired')),
    expires_at         TEXT NOT NULL,
    use_count          INTEGER NOT NULL DEFAULT 0 CHECK(use_count >= 0),
    last_used_at       TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES wechat_users(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_alliance_share_links_alliance_status
ON alliance_share_links(alliance_id, status, expires_at);

CREATE TABLE IF NOT EXISTS alliance_join_requests (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_id         INTEGER NOT NULL,
    user_id             INTEGER NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'approved', 'rejected', 'cancelled')),
    reviewed_by_user_id INTEGER,
    reviewed_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES wechat_users(id) ON DELETE CASCADE,
    FOREIGN KEY(reviewed_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_alliance_join_requests_one_pending
ON alliance_join_requests(alliance_id, user_id)
WHERE status = 'pending';

CREATE INDEX IF NOT EXISTS idx_alliance_join_requests_alliance_status
ON alliance_join_requests(alliance_id, status, created_at DESC);

CREATE TABLE IF NOT EXISTS alliance_plan_grants (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_id        INTEGER NOT NULL,
    plan_code          TEXT NOT NULL,
    status             TEXT NOT NULL DEFAULT 'active'
                       CHECK(status IN ('active', 'expired', 'revoked')),
    starts_at          TEXT NOT NULL,
    expires_at         TEXT,
    granted_by_user_id INTEGER,
    note               TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(plan_code) REFERENCES alliance_plans(plan_code),
    FOREIGN KEY(granted_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_alliance_plan_grants_one_active
ON alliance_plan_grants(alliance_id)
WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_alliance_plan_grants_expiry
ON alliance_plan_grants(status, expires_at);

CREATE TABLE IF NOT EXISTS platform_admins (
    user_id     INTEGER PRIMARY KEY,
    status      TEXT NOT NULL DEFAULT 'active'
                CHECK(status IN ('active', 'revoked')),
    note        TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES wechat_users(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS platform_settings (
    setting_key TEXT PRIMARY KEY,
    value_json  TEXT NOT NULL,
    updated_by_user_id INTEGER,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY(updated_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS platform_audit_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key     TEXT NOT NULL UNIQUE,
    actor_user_id INTEGER,
    action        TEXT NOT NULL,
    entity_type   TEXT NOT NULL,
    entity_id     TEXT,
    details_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    FOREIGN KEY(actor_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_platform_audit_created
ON platform_audit_events(created_at DESC);

CREATE TABLE IF NOT EXISTS alliance_cwl_seasons (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    alliance_id          INTEGER NOT NULL,
    period               TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'draft'
                         CHECK(status IN ('draft', 'active', 'frozen', 'complete')),
    created_by_user_id   INTEGER,
    confirmed_by_user_id INTEGER,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    confirmed_at         TEXT,
    UNIQUE(alliance_id, period),
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
    FOREIGN KEY(created_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL,
    FOREIGN KEY(confirmed_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_alliance_cwl_seasons_period_status
ON alliance_cwl_seasons(period, status);

CREATE TABLE IF NOT EXISTS alliance_cwl_teams (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id          INTEGER NOT NULL,
    team_index         INTEGER NOT NULL CHECK(team_index >= 0),
    clan_tag           TEXT NOT NULL,
    clan_name_snapshot TEXT,
    team_alias         TEXT,
    manager_names      TEXT,
    category           TEXT NOT NULL CHECK(category IN ('combat', 'shell')),
    sort_order         INTEGER NOT NULL DEFAULT 0 CHECK(sort_order >= 0),
    source             TEXT NOT NULL DEFAULT 'manual'
                       CHECK(source IN ('manual', 'copied', 'migrated', 'arrangement', 'corrected')),
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE(season_id, team_index),
    UNIQUE(season_id, clan_tag),
    FOREIGN KEY(season_id) REFERENCES alliance_cwl_seasons(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_alliance_cwl_teams_clan
ON alliance_cwl_teams(clan_tag, season_id);
"""

_FARM_STATS_DDL = """
CREATE TABLE IF NOT EXISTS farm_stats (
    clan_tag     TEXT PRIMARY KEY,
    clan_name    TEXT,
    category     TEXT DEFAULT 'farm',
    member_count INTEGER DEFAULT 0,
    stats_json   TEXT NOT NULL,
    updated_at   TEXT
);
"""

_FARM_FILL_ACCOUNTS_DDL = """
CREATE TABLE IF NOT EXISTS farm_fill_accounts (
    account_number           TEXT PRIMARY KEY,
    player_tag               TEXT NOT NULL,
    account_name_snapshot    TEXT,
    town_hall_level_snapshot INTEGER,
    source_clan_text         TEXT,
    source_clan_tag          TEXT,
    source_checked_text      TEXT,
    status                   TEXT NOT NULL DEFAULT 'active',
    source_doc_id            TEXT NOT NULL,
    source_sheet_id          TEXT NOT NULL,
    source_sheet_title       TEXT,
    imported_at              TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    note                     TEXT
);

CREATE INDEX IF NOT EXISTS idx_farm_fill_accounts_player_tag
ON farm_fill_accounts(player_tag);
"""

_FARM_SYSTEM_CORE_DDL = """
CREATE TABLE IF NOT EXISTS farm_auth_accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE,
    display_name  TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL DEFAULT 'member'
                  CHECK(role IN ('creator', 'admin', 'member')),
    status        TEXT NOT NULL DEFAULT 'active'
                  CHECK(status IN ('active', 'disabled')),
    token_version INTEGER NOT NULL DEFAULT 1 CHECK(token_version >= 1),
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    last_login_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_farm_auth_active_creator
ON farm_auth_accounts(role)
WHERE role = 'creator' AND status = 'active';

CREATE INDEX IF NOT EXISTS idx_farm_auth_accounts_status_role
ON farm_auth_accounts(status, role);

CREATE TABLE IF NOT EXISTS farm_clans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_tag     TEXT NOT NULL,
    clan_tag_key TEXT NOT NULL UNIQUE,
    clan_name    TEXT NOT NULL,
    account_id   INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'active'
                 CHECK(status IN ('active', 'disabled')),
    score        INTEGER NOT NULL DEFAULT 0,
    enabled_at   TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    FOREIGN KEY(account_id) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_farm_clans_account_status
ON farm_clans(account_id, status);

CREATE TABLE IF NOT EXISTS farm_audit_logs (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_account_id INTEGER,
    action           TEXT NOT NULL,
    entity_type      TEXT NOT NULL,
    entity_id        TEXT,
    before_json      TEXT,
    after_json       TEXT,
    created_at       TEXT NOT NULL,
    FOREIGN KEY(actor_account_id) REFERENCES farm_auth_accounts(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_farm_audit_entity_created
ON farm_audit_logs(entity_type, entity_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_farm_audit_actor_created
ON farm_audit_logs(actor_account_id, created_at DESC);

CREATE TABLE IF NOT EXISTS farm_rounds (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scheduled_at       TEXT NOT NULL,
    business_time_kind TEXT NOT NULL DEFAULT 'preparation_start'
                       CHECK(business_time_kind = 'preparation_start'),
    status             TEXT NOT NULL DEFAULT 'scheduled'
                       CHECK(status IN ('scheduled', 'open', 'partially_registered', 'completed', 'cancelled')),
    time_locked_at     TEXT,
    created_by         INTEGER NOT NULL,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    cancelled_at       TEXT,
    cancelled_by       INTEGER,
    cancel_reason      TEXT,
    FOREIGN KEY(created_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT,
    FOREIGN KEY(cancelled_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_farm_rounds_one_current
ON farm_rounds((1))
WHERE status IN ('scheduled', 'open', 'partially_registered');

CREATE TABLE IF NOT EXISTS farm_round_clans (
    round_id             INTEGER NOT NULL,
    clan_id              INTEGER NOT NULL,
    account_id_snapshot  INTEGER NOT NULL,
    clan_tag_snapshot    TEXT NOT NULL,
    clan_name_snapshot   TEXT NOT NULL,
    score_before         INTEGER NOT NULL,
    registration_status TEXT NOT NULL DEFAULT 'not_registered'
                        CHECK(registration_status IN (
                            'not_registered', 'registering', 'not_in_war', 'war_mismatch',
                            'fetch_failed', 'internal_matched', 'match_failed', 'revoked'
                        )),
    match_id              INTEGER,
    opponent_tag          TEXT,
    opponent_name         TEXT,
    result                TEXT CHECK(result IS NULL OR result IN ('win', 'loss', 'match_failed')),
    score_after           INTEGER,
    registered_at         TEXT,
    registered_by         INTEGER,
    last_attempt_at       TEXT,
    last_error            TEXT,
    created_at            TEXT NOT NULL,
    updated_at            TEXT NOT NULL,
    PRIMARY KEY(round_id, clan_id),
    FOREIGN KEY(round_id) REFERENCES farm_rounds(id) ON DELETE RESTRICT,
    FOREIGN KEY(clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(account_id_snapshot) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT,
    FOREIGN KEY(registered_by) REFERENCES farm_auth_accounts(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_farm_round_clans_account_status
ON farm_round_clans(round_id, account_id_snapshot, registration_status);

CREATE TABLE IF NOT EXISTS farm_round_monitors (
    round_id        INTEGER NOT NULL,
    clan_id         INTEGER NOT NULL,
    war_status      TEXT NOT NULL DEFAULT 'unchecked'
                    CHECK(war_status IN (
                        'unchecked', 'not_in_war', 'preparation', 'in_war',
                        'war_ended', 'cwl', 'error'
                    )),
    opponent_tag    TEXT,
    opponent_name   TEXT,
    official_time   TEXT,
    source          TEXT,
    checked_at      TEXT,
    next_check_at   TEXT,
    error           TEXT,
    check_count     INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY(round_id, clan_id),
    FOREIGN KEY(round_id) REFERENCES farm_rounds(id) ON DELETE RESTRICT,
    FOREIGN KEY(clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_farm_round_monitors_due
ON farm_round_monitors(round_id, next_check_at, war_status);

CREATE TABLE IF NOT EXISTS farm_matches (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id          INTEGER NOT NULL,
    match_type        TEXT NOT NULL CHECK(match_type IN ('internal', 'failed_external')),
    pair_key          TEXT NOT NULL,
    clan_a_id         INTEGER NOT NULL,
    clan_b_id         INTEGER,
    opponent_tag      TEXT,
    opponent_name     TEXT,
    winner_clan_id    INTEGER,
    loser_clan_id     INTEGER,
    score_a_before    INTEGER NOT NULL,
    score_b_before    INTEGER,
    tie_break_used    INTEGER NOT NULL DEFAULT 0 CHECK(tie_break_used IN (0, 1)),
    tie_break_value   TEXT,
    status            TEXT NOT NULL DEFAULT 'settled' CHECK(status IN ('settled', 'revoked')),
    settled_at        TEXT NOT NULL,
    settled_by        INTEGER NOT NULL,
    revoked_at        TEXT,
    revoked_by        INTEGER,
    revoke_reason     TEXT,
    FOREIGN KEY(round_id) REFERENCES farm_rounds(id) ON DELETE RESTRICT,
    FOREIGN KEY(clan_a_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(clan_b_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(winner_clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(loser_clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(settled_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT,
    FOREIGN KEY(revoked_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_farm_matches_active_pair
ON farm_matches(round_id, pair_key)
WHERE status = 'settled';

CREATE TABLE IF NOT EXISTS farm_score_ledger (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    clan_id           INTEGER NOT NULL,
    round_id          INTEGER NOT NULL,
    match_id          INTEGER NOT NULL,
    entry_type        TEXT NOT NULL
                      CHECK(entry_type IN ('initial', 'win', 'loss', 'reversal', 'manual_adjustment')),
    delta             INTEGER NOT NULL,
    balance_before    INTEGER NOT NULL,
    balance_after     INTEGER NOT NULL,
    reason            TEXT,
    created_by        INTEGER NOT NULL,
    created_at        TEXT NOT NULL,
    reverses_entry_id INTEGER,
    FOREIGN KEY(clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(round_id) REFERENCES farm_rounds(id) ON DELETE RESTRICT,
    FOREIGN KEY(match_id) REFERENCES farm_matches(id) ON DELETE RESTRICT,
    FOREIGN KEY(created_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT,
    FOREIGN KEY(reverses_entry_id) REFERENCES farm_score_ledger(id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_farm_score_base_entry
ON farm_score_ledger(match_id, clan_id)
WHERE entry_type IN ('win', 'loss');

CREATE UNIQUE INDEX IF NOT EXISTS uq_farm_score_reversal
ON farm_score_ledger(reverses_entry_id)
WHERE entry_type = 'reversal';

CREATE INDEX IF NOT EXISTS idx_farm_score_ledger_clan_created
ON farm_score_ledger(clan_id, created_at, id);

CREATE TABLE IF NOT EXISTS farm_registration_attempts (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    round_id            INTEGER NOT NULL,
    clan_id             INTEGER NOT NULL,
    requested_by        INTEGER NOT NULL,
    outcome             TEXT NOT NULL,
    official_state      TEXT,
    official_war_type   TEXT,
    official_time_kind  TEXT,
    official_time       TEXT,
    opponent_tag        TEXT,
    opponent_name       TEXT,
    error_code          TEXT,
    error_message       TEXT,
    duration_ms         INTEGER NOT NULL DEFAULT 0,
    summary_json        TEXT,
    created_at          TEXT NOT NULL,
    FOREIGN KEY(round_id) REFERENCES farm_rounds(id) ON DELETE RESTRICT,
    FOREIGN KEY(clan_id) REFERENCES farm_clans(id) ON DELETE RESTRICT,
    FOREIGN KEY(requested_by) REFERENCES farm_auth_accounts(id) ON DELETE RESTRICT
);

CREATE INDEX IF NOT EXISTS idx_farm_registration_attempts_round_clan
ON farm_registration_attempts(round_id, clan_id, created_at DESC);

CREATE TABLE IF NOT EXISTS farm_auth_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER,
    outcome    TEXT NOT NULL
               CHECK(outcome IN ('success', 'invalid', 'disabled', 'rate_limited', 'not_allowed')),
    created_at TEXT NOT NULL,
    FOREIGN KEY(account_id) REFERENCES farm_auth_accounts(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_farm_auth_events_created_outcome
ON farm_auth_events(created_at, outcome);
"""

_CURRENT_WAR_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS current_war_cache (
    clan_tag     TEXT PRIMARY KEY,
    clan_name    TEXT NOT NULL,
    category     TEXT NOT NULL,
    status       TEXT NOT NULL,
    data_json    TEXT NOT NULL,
    error        TEXT,
    updated_at   TEXT NOT NULL,
    attempted_at TEXT,
    failure_count INTEGER NOT NULL DEFAULT 0,
    war_key TEXT,
    expected_end_at TEXT,
    payload_version INTEGER NOT NULL DEFAULT 1,
    payload_hash TEXT,
    last_success_at TEXT,
    history_sealed_at TEXT
);
"""

_WAR_HISTORY_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS war_history_cache (
    clan_tag               TEXT NOT NULL,
    war_key                TEXT NOT NULL,
    clan_name              TEXT NOT NULL,
    category               TEXT NOT NULL,
    opponent_tag           TEXT,
    opponent_name          TEXT,
    status                 TEXT NOT NULL,
    result                 TEXT,
    preparation_start_time TEXT,
    start_time             TEXT,
    end_time               TEXT,
    source                 TEXT NOT NULL DEFAULT 'official_currentwar',
    finalized_at           TEXT,
    payload_version        INTEGER NOT NULL DEFAULT 1,
    payload_hash           TEXT,
    data_json              TEXT NOT NULL,
    updated_at             TEXT NOT NULL,
    PRIMARY KEY(clan_tag, war_key)
);

CREATE INDEX IF NOT EXISTS idx_war_history_clan_end
ON war_history_cache(clan_tag, end_time DESC);
"""

_MEMBER_WAR_FACTS_DDL = """
CREATE TABLE IF NOT EXISTS member_war_facts (
    clan_tag         TEXT NOT NULL,
    war_key          TEXT NOT NULL,
    player_tag       TEXT NOT NULL,
    end_time         TEXT NOT NULL,
    status           TEXT NOT NULL,
    category         TEXT,
    available_attacks INTEGER NOT NULL DEFAULT 0,
    actual_attacks   INTEGER NOT NULL DEFAULT 0,
    observed_attacks INTEGER NOT NULL DEFAULT 0,
    three_stars      INTEGER NOT NULL DEFAULT 0,
    town_hall_level_at_war INTEGER,
    map_position INTEGER,
    offense_observed_attacks INTEGER NOT NULL DEFAULT 0,
    offense_effective_attacks INTEGER NOT NULL DEFAULT 0,
    offense_effective_3stars INTEGER NOT NULL DEFAULT 0,
    defense_observed_attacks INTEGER NOT NULL DEFAULT 0,
    defense_effective_attacks INTEGER NOT NULL DEFAULT 0,
    defense_effective_3stars INTEGER NOT NULL DEFAULT 0,
    metric_version INTEGER NOT NULL DEFAULT 1,
    updated_at       TEXT NOT NULL,
    PRIMARY KEY(clan_tag, war_key, player_tag)
);

CREATE INDEX IF NOT EXISTS idx_member_war_facts_player_end
ON member_war_facts(player_tag, end_time DESC);

CREATE INDEX IF NOT EXISTS idx_member_war_facts_clan_end
ON member_war_facts(clan_tag, end_time DESC);
"""

_CAPITAL_RAID_MEMBER_RESULTS_DDL = """
CREATE TABLE IF NOT EXISTS capital_raid_member_results (
    clan_tag                 TEXT NOT NULL,
    start_time               TEXT NOT NULL,
    end_time                 TEXT,
    player_tag               TEXT NOT NULL,
    player_name              TEXT,
    attack_limit             INTEGER NOT NULL DEFAULT 0,
    bonus_attack_limit       INTEGER NOT NULL DEFAULT 0,
    attacks                  INTEGER NOT NULL DEFAULT 0,
    capital_resources_looted INTEGER NOT NULL DEFAULT 0,
    fetched_at               TEXT NOT NULL,
    PRIMARY KEY(clan_tag, start_time, player_tag)
);

CREATE INDEX IF NOT EXISTS idx_capital_member_start
ON capital_raid_member_results(player_tag, start_time DESC);
"""

_CAPITAL_RAID_STATUS_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS capital_raid_status_cache (
    clan_tag       TEXT PRIMARY KEY,
    clan_name      TEXT NOT NULL,
    status         TEXT NOT NULL,
    raid_state     TEXT,
    weekend_start  TEXT NOT NULL,
    weekend_end    TEXT NOT NULL,
    error          TEXT,
    updated_at     TEXT,
    attempted_at   TEXT NOT NULL,
    failure_count  INTEGER NOT NULL DEFAULT 0
);
"""

_CLAN_GAMES_MEMBER_SNAPSHOTS_DDL = """
CREATE TABLE IF NOT EXISTS clan_games_member_snapshots (
    period           TEXT NOT NULL,
    player_tag       TEXT NOT NULL,
    player_name      TEXT,
    clan_tag         TEXT,
    cumulative_value INTEGER NOT NULL DEFAULT 0,
    points           INTEGER,
    complete         INTEGER NOT NULL DEFAULT 0,
    fetched_at       TEXT NOT NULL,
    PRIMARY KEY(period, player_tag)
);

CREATE INDEX IF NOT EXISTS idx_clan_games_member_period
ON clan_games_member_snapshots(player_tag, period DESC);
"""

_CLAN_PROFILE_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS clan_profile_cache (
    clan_tag     TEXT PRIMARY KEY,
    clan_name    TEXT NOT NULL,
    category     TEXT NOT NULL,
    status       TEXT NOT NULL,
    data_json    TEXT,
    error        TEXT,
    updated_at   TEXT,
    attempted_at TEXT NOT NULL
);
"""

_CWL_LIVE_GROUP_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS cwl_live_group_cache (
    period        TEXT NOT NULL,
    clan_tag      TEXT NOT NULL,
    team_index    INTEGER NOT NULL,
    team_alias    TEXT NOT NULL,
    team_name     TEXT,
    category      TEXT NOT NULL,
    league_level  TEXT,
    season        TEXT,
    state         TEXT,
    status        TEXT NOT NULL,
    data_json     TEXT,
    error         TEXT,
    updated_at    TEXT,
    attempted_at  TEXT NOT NULL,
    raw_status    TEXT NOT NULL DEFAULT 'collecting',
    raw_complete_at TEXT,
    source        TEXT,
    payload_version INTEGER NOT NULL DEFAULT 1,
    payload_hash  TEXT,
    PRIMARY KEY(period, clan_tag)
);
"""

_CWL_LIVE_WAR_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS cwl_live_war_cache (
    war_tag       TEXT PRIMARY KEY,
    season        TEXT,
    state         TEXT NOT NULL,
    status        TEXT NOT NULL,
    data_json     TEXT,
    error         TEXT,
    updated_at    TEXT,
    attempted_at  TEXT NOT NULL,
    source        TEXT,
    finalized_at  TEXT,
    payload_version INTEGER NOT NULL DEFAULT 1,
    payload_hash  TEXT
);
"""

_CWL_ROSTER_SNAPSHOTS_DDL = """
CREATE TABLE IF NOT EXISTS cwl_roster_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    period       TEXT NOT NULL,
    revision     INTEGER NOT NULL,
    is_active    INTEGER NOT NULL DEFAULT 1,
    source_sheet TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    data_json    TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    UNIQUE(period, revision)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_cwl_roster_active_period
ON cwl_roster_snapshots(period) WHERE is_active = 1;
"""

_CWL_ASSEMBLY_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS cwl_assembly_cache (
    period             TEXT NOT NULL,
    clan_tag           TEXT NOT NULL,
    roster_snapshot_id INTEGER NOT NULL,
    team_index          INTEGER NOT NULL,
    team_alias          TEXT NOT NULL,
    team_name           TEXT,
    category            TEXT NOT NULL,
    status              TEXT NOT NULL,
    data_json           TEXT,
    error               TEXT,
    updated_at          TEXT,
    attempted_at        TEXT NOT NULL,
    locked_at           TEXT,
    PRIMARY KEY(period, clan_tag),
    FOREIGN KEY(roster_snapshot_id) REFERENCES cwl_roster_snapshots(id)
);
"""

# sync_jobs 表：周期调度器（scripts/scheduler.py）的任务状态。
# last_status 取值：success / failed / skipped / running / never
_SYNC_JOBS_DDL = """
CREATE TABLE IF NOT EXISTS sync_jobs (
    job_id        TEXT PRIMARY KEY,
    job_name      TEXT,
    interval_min  INTEGER DEFAULT 1440,
    enabled       INTEGER DEFAULT 1,
    last_run_at   TEXT,
    next_run_at   TEXT,
    last_status   TEXT,
    last_error    TEXT,
    last_duration REAL,
    run_count     INTEGER DEFAULT 0,
    fail_count    INTEGER DEFAULT 0,
    extra         TEXT
);
"""

_SYNC_JOB_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS sync_job_runs (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                 TEXT NOT NULL,
    started_at             TEXT NOT NULL,
    finished_at            TEXT,
    status                 TEXT NOT NULL DEFAULT 'running',
    duration_ms            INTEGER,
    reason                 TEXT,
    external_request_count INTEGER NOT NULL DEFAULT 0,
    external_failure_count INTEGER NOT NULL DEFAULT 0,
    rate_limited_count     INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_sync_job_runs_job_started
ON sync_job_runs(job_id, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_sync_job_runs_started_at
ON sync_job_runs(started_at);

CREATE TABLE IF NOT EXISTS external_request_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL,
    job_id       TEXT NOT NULL,
    provider     TEXT NOT NULL,
    operation    TEXT NOT NULL,
    resource_key TEXT,
    outcome      TEXT NOT NULL,
    http_status  INTEGER,
    duration_ms  INTEGER NOT NULL,
    error_type   TEXT,
    started_at   TEXT NOT NULL,
    FOREIGN KEY(run_id) REFERENCES sync_job_runs(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_external_requests_run_id
ON external_request_events(run_id);

CREATE INDEX IF NOT EXISTS idx_external_requests_provider_started
ON external_request_events(provider, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_external_requests_job_started
ON external_request_events(job_id, started_at DESC);
"""

# 常驻组件运行身份。与 sync_jobs 的业务任务状态分离，避免混淆进程版本和任务结果。
_SERVICE_RUNTIME_DDL = """
CREATE TABLE IF NOT EXISTS service_runtime (
    component      TEXT PRIMARY KEY,
    release_version TEXT NOT NULL,
    git_commit     TEXT NOT NULL,
    git_describe   TEXT NOT NULL,
    tracked_dirty  INTEGER NOT NULL DEFAULT 0,
    started_at     TEXT NOT NULL,
    heartbeat_at   TEXT NOT NULL
);
"""

# M4 同步控制底座。M4.0 只由影子 Planner 写入计划，不接管现有调度任务；
# 表结构提前包含 live Worker 所需的领取、租约、重试和逐次执行记录。
_SYNC_QUEUE_DDL = """
CREATE TABLE IF NOT EXISTS sync_interests (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type              TEXT NOT NULL,
    source_key               TEXT NOT NULL,
    alliance_id              INTEGER,
    resource_type            TEXT NOT NULL,
    resource_key             TEXT NOT NULL,
    priority                 TEXT NOT NULL
                             CHECK(priority IN ('realtime', 'interactive', 'scheduled', 'backfill')),
    desired_interval_seconds INTEGER NOT NULL CHECK(desired_interval_seconds > 0),
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK(status IN ('active', 'inactive')),
    expires_at               TEXT,
    metadata_json            TEXT NOT NULL DEFAULT '{}',
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(source_type, source_key, resource_type, resource_key),
    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sync_interests_resource_status
ON sync_interests(resource_type, resource_key, status);

CREATE INDEX IF NOT EXISTS idx_sync_interests_alliance_status
ON sync_interests(alliance_id, status);

CREATE TABLE IF NOT EXISTS sync_targets (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_type            TEXT NOT NULL,
    resource_key             TEXT NOT NULL,
    priority                 TEXT NOT NULL
                             CHECK(priority IN ('realtime', 'interactive', 'scheduled', 'backfill')),
    priority_rank            INTEGER NOT NULL,
    desired_interval_seconds INTEGER NOT NULL CHECK(desired_interval_seconds > 0),
    interest_count           INTEGER NOT NULL DEFAULT 0 CHECK(interest_count >= 0),
    alliance_count           INTEGER NOT NULL DEFAULT 0 CHECK(alliance_count >= 0),
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK(status IN ('active', 'inactive')),
    planning_mode            TEXT NOT NULL DEFAULT 'shadow'
                             CHECK(planning_mode IN ('shadow', 'live')),
    metadata_json            TEXT NOT NULL DEFAULT '{}',
    last_planned_at          TEXT,
    next_due_at              TEXT,
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL,
    UNIQUE(resource_type, resource_key)
);

CREATE INDEX IF NOT EXISTS idx_sync_targets_due
ON sync_targets(status, priority_rank DESC, next_due_at);

CREATE TABLE IF NOT EXISTS sync_tasks (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    target_id         INTEGER NOT NULL,
    task_type         TEXT NOT NULL,
    resource_type     TEXT NOT NULL,
    resource_key      TEXT NOT NULL,
    priority          TEXT NOT NULL
                      CHECK(priority IN ('realtime', 'interactive', 'scheduled', 'backfill')),
    priority_rank     INTEGER NOT NULL,
    mode              TEXT NOT NULL DEFAULT 'shadow'
                      CHECK(mode IN ('shadow', 'live')),
    status            TEXT NOT NULL
                      CHECK(status IN ('shadowed', 'pending', 'running', 'retry_wait',
                                       'succeeded', 'failed', 'dead', 'cancelled')),
    idempotency_key   TEXT NOT NULL UNIQUE,
    due_at            TEXT NOT NULL,
    available_at      TEXT NOT NULL,
    attempt_count     INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    max_attempts      INTEGER NOT NULL DEFAULT 3 CHECK(max_attempts > 0),
    lease_owner       TEXT,
    lease_expires_at  TEXT,
    payload_json      TEXT NOT NULL DEFAULT '{}',
    result_json       TEXT,
    last_error        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    started_at        TEXT,
    finished_at       TEXT,
    FOREIGN KEY(target_id) REFERENCES sync_targets(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sync_tasks_claim
ON sync_tasks(mode, status, priority_rank DESC, available_at, due_at);

CREATE INDEX IF NOT EXISTS idx_sync_tasks_target_created
ON sync_tasks(target_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sync_attempts (
    id                     INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id                INTEGER NOT NULL,
    attempt_no             INTEGER NOT NULL CHECK(attempt_no > 0),
    worker_id              TEXT NOT NULL,
    status                 TEXT NOT NULL
                           CHECK(status IN ('running', 'succeeded', 'failed', 'interrupted')),
    started_at             TEXT NOT NULL,
    finished_at            TEXT,
    duration_ms            INTEGER,
    error_type             TEXT,
    error_message          TEXT,
    external_request_count INTEGER NOT NULL DEFAULT 0 CHECK(external_request_count >= 0),
    result_json            TEXT,
    UNIQUE(task_id, attempt_no),
    FOREIGN KEY(task_id) REFERENCES sync_tasks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_sync_attempts_task_started
ON sync_attempts(task_id, started_at DESC);
"""

_CHILDREN_DDL = (
    _REGISTRATIONS_DDL.format(table="registrations")
    + _LEAGUE_TEAMS_DDL
    + _LEAGUE_RESULTS_DDL
    + _WECHAT_USERS_DDL
    + _ALLIANCE_CORE_DDL
    + _FARM_STATS_DDL
    + _FARM_FILL_ACCOUNTS_DDL
    + _FARM_SYSTEM_CORE_DDL
    + ";\n".join((*FARM_EXTERNAL_DDL, FARM_EXTERNAL_ROUND_DDL)) + ";\n"
    + _CURRENT_WAR_CACHE_DDL
    + _WAR_HISTORY_CACHE_DDL
    + _MEMBER_WAR_FACTS_DDL
    + _CAPITAL_RAID_MEMBER_RESULTS_DDL
    + _CAPITAL_RAID_STATUS_CACHE_DDL
    + _CLAN_GAMES_MEMBER_SNAPSHOTS_DDL
    + _CLAN_PROFILE_CACHE_DDL
    + _CWL_LIVE_GROUP_CACHE_DDL
    + _CWL_LIVE_WAR_CACHE_DDL
    + _CWL_ROSTER_SNAPSHOTS_DDL
    + _CWL_ASSEMBLY_CACHE_DDL
    + _SYNC_JOBS_DDL
    + _SYNC_JOB_RUNS_DDL
    + _SERVICE_RUNTIME_DDL
    + _SYNC_QUEUE_DDL
)

_SCHEMA = _ACCOUNTS_DDL.format(table="accounts") + _CHILDREN_DDL

_LEGACY_ALLIANCE_TRIGGER_NAMES = (
    "trg_alliance_clans_one_verified_insert",
    "trg_alliance_clans_one_verified_update",
    "trg_alliances_one_verified_on_activate",
)


def _trigger_statements(script: str) -> dict[str, str]:
    """Extract complete trigger statements from a schema script."""
    statements: dict[str, str] = {}
    pending = ""
    for line in script.splitlines(keepends=True):
        pending += line
        if not sqlite3.complete_statement(pending):
            continue
        statement = pending.strip()
        pending = ""
        match = re.match(
            r"CREATE\s+TRIGGER(?:\s+IF\s+NOT\s+EXISTS)?\s+([A-Za-z0-9_]+)",
            statement,
            re.IGNORECASE,
        )
        if match:
            statements[match.group(1).lower()] = statement
    return statements


def _normalize_trigger_sql(sql: str | None) -> str:
    normalized = " ".join((sql or "").split()).rstrip(";").casefold()
    return re.sub(
        r"^create trigger if not exists\s+",
        "create trigger ",
        normalized,
        count=1,
    )


_ALLIANCE_TRIGGER_STATEMENTS = _trigger_statements(_ALLIANCE_CORE_DDL)

# accounts 瘦身后的完整列清单（重建迁移按此拷贝存量数据；子表下沉/派生列不在其中）
_ACCOUNTS_COLS = (
    "player_tag", "account_name", "exp_level", "trophies", "league_name",
    "town_hall_level", "clan_tag", "clan_role", "coc_raw", "last_synced_at",
    "season_attack_wins", "last_activity_at", "last_activity_reason",
    "activity_observed_since",
    "membership_status", "player_name", "status",
    "history_score", "updated_at",
)

# accounts 上已废弃的旧列（新库不再有；旧库检测到即触发重建物理删除）
_OBSOLETE_ACCOUNT_COLS = (
    "account_type", "camp_order", "latest_match_value", "join_combat",
    "last_reg_period", "is_provisional",
)


class Database:
    """持有单一 SQLite 连接，负责建表与迁移。"""

    def __init__(self, db_path: str = ":memory:"):
        self.db_path = db_path
        if db_path != ":memory:":
            parent = os.path.dirname(db_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._transaction_lock = threading.RLock()
        self._savepoint_counter = 0
        # M4 Worker uses bounded parallel network calls with short independent
        # SQLite writers.  Wait briefly for the single writer instead of
        # failing immediately during a scheduler/API write transaction.
        self.conn.execute("PRAGMA busy_timeout = 5000")
        self.conn.execute("PRAGMA foreign_keys = ON")

    @contextmanager
    def transaction(self, *, write: bool = True):
        """执行一个显式、短小的写事务。

        Repository 不拥有提交权；业务服务通过此入口一次性提交或回滚一个用例。
        已存在外层事务时使用 savepoint，避免内层服务提交意外提交调用方的工作。未来后端
        应保持同一上下文管理器契约，并在 backend 内实现其事务语义。`write` 表示事务
        将执行写入；SQLite 在写事务开始时取得 RESERVED 锁，避免读后升级锁导致竞争，
        其他后端可按各自事务模型处理该提示。
        """
        with self._transaction_lock:
            nested = self.conn.in_transaction
            savepoint = None
            if nested:
                self._savepoint_counter += 1
                savepoint = f"uow_{self._savepoint_counter}"
                self.conn.execute(f"SAVEPOINT {savepoint}")
            else:
                self.conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield self.conn
            except BaseException:
                if savepoint:
                    self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.conn.rollback()
                raise
            else:
                if savepoint:
                    self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    self.conn.commit()

    @contextmanager
    def _schema_initialization_lock(self):
        """Serialize schema bootstrap across API workers and background services."""
        if self.db_path == ":memory:":
            yield
            return

        resolved_path = os.path.realpath(os.path.abspath(self.db_path))
        lock_path = f"{resolved_path}.schema.lock"
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)

    def init_schema(self) -> None:
        # Multiple API workers and the Scheduler may first-touch the database
        # at the same time. SQLite's schema DDL needs a single writer, so guard
        # the complete bootstrap/migration sequence with a per-database lock.
        with self._schema_initialization_lock():
            self.conn.executescript(_SCHEMA)
            self.conn.commit()
            self._migrate()

    def _ensure_alliance_triggers(self) -> None:
        """Remove retired triggers and replace current ones only when they drift."""
        current = {
            row["name"].lower(): row["sql"]
            for row in self.conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
            )
        }
        legacy = [name for name in _LEGACY_ALLIANCE_TRIGGER_NAMES if name in current]
        stale = [
            name
            for name, statement in _ALLIANCE_TRIGGER_STATEMENTS.items()
            if _normalize_trigger_sql(current.get(name)) != _normalize_trigger_sql(statement)
        ]
        if not legacy and not stale:
            return

        # The migration path is rare. Run all trigger DDL in one short writer
        # transaction; the normal startup path performs reads only here.
        self.conn.commit()
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            for name in dict.fromkeys((*legacy, *stale)):
                self.conn.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            for name in stale:
                self.conn.execute(_ALLIANCE_TRIGGER_STATEMENTS[name])
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def _migrate(self) -> None:
        """幂等迁移：把旧库 schema 拉齐到瘦身后的目标结构。

        1) registrations 若还是"依赖 accounts"的旧形态（缺 account_name 列），重建为
           B 方案的自包含表：自持 account_name/player_name、去 FK、唯一键改
           (account_name, period)；account_name 由旧 player_tag（过渡期=昵称）回填，
           player_name 从 accounts 按旧 player_tag join 回填；
        2) 把旧 accounts 上的 account_type 回填到该账号的报名行；
        3) accounts 若仍含已废弃列，重建表物理删除（SQLite 老版本无 DROP COLUMN，
           且用户要求彻底删净，故走"建新表→拷数据→改名"）。
        新库由 _SCHEMA 直接建全，本方法对其为无害的空操作。
        """
        # 先提交，确保 PRAGMA 在事务外生效
        self.conn.commit()
        self.conn.execute("PRAGMA legacy_alter_table = ON")
        self.conn.execute("PRAGMA foreign_keys = OFF")

        # 普通用户创建的免费联盟由数据库硬约束为“一人一个”；平台管理和历史
        # 迁移联盟使用独立 creation_source，不占用普通用户的创建名额。
        if self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_alliances_one_active_free_per_creator'"
        ).fetchone():
            self.conn.execute("DROP INDEX idx_alliances_one_active_free_per_creator")
        alliance_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(alliances)")}
        if "creation_source" not in alliance_cols:
            self.conn.execute(
                "ALTER TABLE alliances ADD COLUMN creation_source TEXT NOT NULL DEFAULT 'user' "
                "CHECK(creation_source IN ('user', 'platform', 'migration'))"
            )
        if self.conn.execute(
            "SELECT 1 FROM alliances WHERE alliance_key='sky-internal' "
            "AND creation_source IS NOT 'migration' LIMIT 1"
        ).fetchone():
            self.conn.execute(
                "UPDATE alliances SET creation_source='migration' "
                "WHERE alliance_key='sky-internal' AND creation_source IS NOT 'migration'"
            )
        if self.conn.execute(
            "SELECT 1 FROM alliances WHERE alliance_key LIKE 'platform-%' "
            "AND creation_source IS NOT 'platform' LIMIT 1"
        ).fetchone():
            self.conn.execute(
                "UPDATE alliances SET creation_source='platform' "
                "WHERE alliance_key LIKE 'platform-%' AND creation_source IS NOT 'platform'"
            )
        self.conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_alliances_one_active_user_free
               ON alliances(created_by_user_id)
               WHERE plan_code='free' AND status='active'
                 AND creation_source='user' AND created_by_user_id IS NOT NULL"""
        )

        # 平台超级管理员可以在“超级管理”内为单个联盟突破套餐部落数；普通入口
        # 仍由服务层按套餐上限校验。数据库触发器使用逐联盟 override 维持硬约束。
        alliance_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(alliances)")}
        if "clan_limit_override" not in alliance_cols:
            self.conn.execute(
                "ALTER TABLE alliances ADD COLUMN clan_limit_override INTEGER "
                "CHECK(clan_limit_override IS NULL OR clan_limit_override > 0)"
            )
        # Current trigger definitions are part of _SCHEMA. Only rewrite them
        # when an older definition is detected; doing DROP/CREATE on every
        # API/Scheduler startup needlessly takes SQLite's schema write lock.
        self._ensure_alliance_triggers()

        reg_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(registrations)")}

        # registrations 解绑 accounts（B 方案）：旧表无 account_name 列即视为旧形态，先重建
        if "account_name" not in reg_cols:
            self._rebuild_registrations()
            reg_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(registrations)")}

        # account_type 下沉列补齐
        if "account_type" not in reg_cols:
            self.conn.execute("ALTER TABLE registrations ADD COLUMN account_type TEXT")

        # 队伍分配列
        if "team_info" not in reg_cols:
            self.conn.execute("ALTER TABLE registrations ADD COLUMN team_info TEXT")

        # 管理意愿列（报名表"是否愿意做联赛管理员"）
        if "willing_to_manage" not in reg_cols:
            self.conn.execute("ALTER TABLE registrations ADD COLUMN willing_to_manage INTEGER")

        acc_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(accounts)")}
        # 回填下沉列：仅当报名行 account_type 为空时，取该账号旧 accounts 上的值补入
        # （camp_order 语义已废弃为上月排名，不再从旧 accounts 回填）
        if "account_type" in acc_cols:
            self.conn.execute(
                "UPDATE registrations SET account_type = COALESCE("
                "account_type, (SELECT a.account_type FROM accounts a "
                "WHERE a.player_tag = registrations.player_tag))"
            )

        if any(c in acc_cols for c in _OBSOLETE_ACCOUNT_COLS):
            self._rebuild_accounts(acc_cols)
            acc_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(accounts)")}

        for column, column_type in (
            ("season_attack_wins", "INTEGER"),
            ("last_activity_at", "TEXT"),
            ("last_activity_reason", "TEXT"),
            ("activity_observed_since", "TEXT"),
        ):
            if column not in acc_cols:
                self.conn.execute(f"ALTER TABLE accounts ADD COLUMN {column} {column_type}")

        # league_results 新增列迁移（league-stats 功能）
        lr_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(league_results)")}
        if "offense_3stars" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN offense_3stars INTEGER DEFAULT 0")
        if "defense_3stars" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN defense_3stars INTEGER DEFAULT 0")
        if "defense_total" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN defense_total INTEGER DEFAULT 0")
        if "fetched_at" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN fetched_at TEXT")
        if "appearances" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN appearances INTEGER")
        if "missed_attacks" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN missed_attacks INTEGER")
        if "offense_1stars" not in lr_cols:
            self.conn.execute("ALTER TABLE league_results ADD COLUMN offense_1stars INTEGER")
        unique_indexes = []
        for index in self.conn.execute("PRAGMA index_list(league_results)").fetchall():
            if not index[2]:
                continue
            unique_indexes.append(tuple(
                row[2] for row in self.conn.execute(f"PRAGMA index_info({index[1]})").fetchall()
            ))
        if ("period", "clan_tag", "player_tag") not in unique_indexes:
            duplicates = self.conn.execute(
                """SELECT COUNT(*) FROM (
                       SELECT period, clan_tag, player_tag
                       FROM league_results
                       WHERE clan_tag IS NOT NULL
                       GROUP BY period, clan_tag, player_tag
                       HAVING COUNT(*) > 1
                   )"""
            ).fetchone()[0]
            if duplicates:
                raise RuntimeError(
                    "league_results contains duplicate (period, clan_tag, player_tag) rows; "
                    "refusing automatic M3.1 key migration"
                )
            self._rebuild_league_results()

        # farm_stats 表迁移（互刷部落缓存）
        fs_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(farm_stats)")}
        if not fs_cols:
            self.conn.execute(_FARM_STATS_DDL)

        # 互刷填坑号长期身份表；无 accounts 外键，允许尚未进入联盟的已登记账号。
        fill_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(farm_fill_accounts)")
        }
        if not fill_cols:
            self.conn.executescript(_FARM_FILL_ACCOUNTS_DDL)

        # 互刷部落独立记录最近启用时间；不能复用 updated_at，因为积分结算、
        # 账号转移和名称修改都会更新后者，导致“最近启用”排序失真。
        farm_clan_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(farm_clans)")
        }
        if "enabled_at" not in farm_clan_cols:
            self.conn.execute("ALTER TABLE farm_clans ADD COLUMN enabled_at TEXT")
            self.conn.execute(
                "UPDATE farm_clans SET enabled_at = COALESCE(created_at, updated_at) "
                "WHERE enabled_at IS NULL"
            )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_farm_clans_enabled_at "
            "ON farm_clans(enabled_at DESC, id DESC)"
        )

        # current_war_cache 表迁移（全部自有部落当前战争缓存）
        cw_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(current_war_cache)")}
        if not cw_cols:
            self.conn.execute(_CURRENT_WAR_CACHE_DDL)
        else:
            if "attempted_at" not in cw_cols:
                self.conn.execute("ALTER TABLE current_war_cache ADD COLUMN attempted_at TEXT")
            if "failure_count" not in cw_cols:
                self.conn.execute(
                    "ALTER TABLE current_war_cache ADD COLUMN failure_count INTEGER NOT NULL DEFAULT 0"
                )
            for column, definition in (
                ("war_key", "TEXT"),
                ("expected_end_at", "TEXT"),
                ("payload_version", "INTEGER NOT NULL DEFAULT 1"),
                ("payload_hash", "TEXT"),
                ("last_success_at", "TEXT"),
                ("history_sealed_at", "TEXT"),
            ):
                if column not in cw_cols:
                    self.conn.execute(f"ALTER TABLE current_war_cache ADD COLUMN {column} {definition}")

        # 普通部落战逐场历史归档（每个部落保留最近 45 场已结束战争）
        wh_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(war_history_cache)")}
        if not wh_cols:
            self.conn.executescript(_WAR_HISTORY_CACHE_DDL)
        else:
            for column, definition in (
                ("source", "TEXT NOT NULL DEFAULT 'official_currentwar'"),
                ("finalized_at", "TEXT"),
                ("payload_version", "INTEGER NOT NULL DEFAULT 1"),
                ("payload_hash", "TEXT"),
            ):
                if column not in wh_cols:
                    self.conn.execute(f"ALTER TABLE war_history_cache ADD COLUMN {column} {definition}")

        fact_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(member_war_facts)")}
        if not fact_cols:
            self.conn.executescript(_MEMBER_WAR_FACTS_DDL)
        else:
            for column, definition in (
                ("town_hall_level_at_war", "INTEGER"),
                ("map_position", "INTEGER"),
                ("offense_observed_attacks", "INTEGER NOT NULL DEFAULT 0"),
                ("offense_effective_attacks", "INTEGER NOT NULL DEFAULT 0"),
                ("offense_effective_3stars", "INTEGER NOT NULL DEFAULT 0"),
                ("defense_observed_attacks", "INTEGER NOT NULL DEFAULT 0"),
                ("defense_effective_attacks", "INTEGER NOT NULL DEFAULT 0"),
                ("defense_effective_3stars", "INTEGER NOT NULL DEFAULT 0"),
                ("metric_version", "INTEGER NOT NULL DEFAULT 1"),
            ):
                if column not in fact_cols:
                    self.conn.execute(f"ALTER TABLE member_war_facts ADD COLUMN {column} {definition}")
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_member_war_facts_clan_end "
                "ON member_war_facts(clan_tag, end_time DESC)"
            )
        if not {row[1] for row in self.conn.execute("PRAGMA table_info(capital_raid_member_results)")}:
            self.conn.executescript(_CAPITAL_RAID_MEMBER_RESULTS_DDL)
        if not {row[1] for row in self.conn.execute("PRAGMA table_info(capital_raid_status_cache)")}:
            self.conn.execute(_CAPITAL_RAID_STATUS_CACHE_DDL)
        if not {row[1] for row in self.conn.execute("PRAGMA table_info(clan_games_member_snapshots)")}:
            self.conn.executescript(_CLAN_GAMES_MEMBER_SNAPSHOTS_DDL)

        # clan_profile_cache 表迁移（自有部落官方资料缓存）
        cp_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(clan_profile_cache)")}
        if not cp_cols:
            self.conn.execute(_CLAN_PROFILE_CACHE_DDL)

        # CWL 实时联赛组与逐场战争缓存
        cwl_group_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(cwl_live_group_cache)")
        }
        if not cwl_group_cols:
            self.conn.execute(_CWL_LIVE_GROUP_CACHE_DDL)
        else:
            for column, definition in (
                ("attempted_at", "TEXT"),
                ("raw_status", "TEXT NOT NULL DEFAULT 'collecting'"),
                ("raw_complete_at", "TEXT"),
                ("source", "TEXT"),
                ("payload_version", "INTEGER NOT NULL DEFAULT 1"),
                ("payload_hash", "TEXT"),
            ):
                if column not in cwl_group_cols:
                    self.conn.execute(f"ALTER TABLE cwl_live_group_cache ADD COLUMN {column} {definition}")
        cwl_war_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(cwl_live_war_cache)")
        }
        if not cwl_war_cols:
            self.conn.execute(_CWL_LIVE_WAR_CACHE_DDL)
        else:
            for column, definition in (
                ("attempted_at", "TEXT"),
                ("source", "TEXT"),
                ("finalized_at", "TEXT"),
                ("payload_version", "INTEGER NOT NULL DEFAULT 1"),
                ("payload_hash", "TEXT"),
            ):
                if column not in cwl_war_cols:
                    self.conn.execute(f"ALTER TABLE cwl_live_war_cache ADD COLUMN {column} {definition}")

        # CWL 正式名单快照与集结检查缓存
        roster_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(cwl_roster_snapshots)")
        }
        if not roster_cols:
            self.conn.executescript(_CWL_ROSTER_SNAPSHOTS_DDL)
        assembly_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(cwl_assembly_cache)")
        }
        if not assembly_cols:
            self.conn.execute(_CWL_ASSEMBLY_CACHE_DDL)

        # sync_jobs 表迁移（周期调度器状态）
        sj_cols = {row[1] for row in self.conn.execute("PRAGMA table_info(sync_jobs)")}
        if not sj_cols:
            self.conn.execute(_SYNC_JOBS_DDL)

        runtime_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(service_runtime)")
        }
        if not runtime_cols:
            self.conn.execute(_SERVICE_RUNTIME_DDL)

        # M4.1：目标级规划模式用于逐类灰度。模式切换时 Planner
        # 会重置该目标到期时间，从而既不漏掉首次 live 执行，也不让
        # 影子任务和 live 任务共用一个到期指针时相互干扰。
        target_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(sync_targets)")
        }
        if target_cols and "planning_mode" not in target_cols:
            self.conn.execute(
                "ALTER TABLE sync_targets ADD COLUMN planning_mode TEXT "
                "NOT NULL DEFAULT 'shadow' CHECK(planning_mode IN ('shadow', 'live'))"
            )

        # 联盟切换列表的用户级显示偏好。隐藏不改变成员关系和权限，
        # 因而放在访问偏好表，而不是 alliance_members.status。
        visit_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(alliance_visits)")
        }
        if visit_cols and "is_hidden" not in visit_cols:
            self.conn.execute(
                "ALTER TABLE alliance_visits ADD COLUMN is_hidden INTEGER "
                "NOT NULL DEFAULT 0 CHECK(is_hidden IN (0, 1))"
            )
        if visit_cols and "hidden_at" not in visit_cols:
            self.conn.execute("ALTER TABLE alliance_visits ADD COLUMN hidden_at TEXT")

        # 浏览分享只记录访问，加入邀请才可直接建立成员关系。
        # 旧链接是历史上的加入邀请，因此迁移默认为 invite。
        share_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(alliance_share_links)")
        }
        if share_cols and "share_type" not in share_cols:
            self.conn.execute(
                "ALTER TABLE alliance_share_links ADD COLUMN share_type TEXT "
                "NOT NULL DEFAULT 'invite' CHECK(share_type IN ('browse', 'invite'))"
            )
        request_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(alliance_join_requests)")
        }
        if not request_cols:
            self.conn.executescript("""
                CREATE TABLE alliance_join_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    alliance_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'approved', 'rejected', 'cancelled')),
                    reviewed_by_user_id INTEGER,
                    reviewed_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(alliance_id) REFERENCES alliances(id) ON DELETE CASCADE,
                    FOREIGN KEY(user_id) REFERENCES wechat_users(id) ON DELETE CASCADE,
                    FOREIGN KEY(reviewed_by_user_id) REFERENCES wechat_users(id) ON DELETE SET NULL
                );
                CREATE UNIQUE INDEX idx_alliance_join_requests_one_pending
                ON alliance_join_requests(alliance_id, user_id)
                WHERE status = 'pending';
                CREATE INDEX idx_alliance_join_requests_alliance_status
                ON alliance_join_requests(alliance_id, status, created_at DESC);
            """)

        # M3.1：为既有套餐补齐 CWL 权益。只合并缺失键，保留运营期间可能增加的
        # 其他 entitlement，不用一次 schema 初始化覆盖整份 JSON。
        from modules.alliance.plans import ensure_plan_catalog

        ensure_plan_catalog(self.conn, now=now_iso())
        cwl_team_cols = {
            row[1] for row in self.conn.execute("PRAGMA table_info(alliance_cwl_teams)")
        }
        if cwl_team_cols and "manager_names" not in cwl_team_cols:
            self.conn.execute("ALTER TABLE alliance_cwl_teams ADD COLUMN manager_names TEXT")

        cwl_entitlements = {
            "free": {"max_cwl_teams": 3, "cwl_data": True, "cwl_registration": False},
            "standard": {"max_cwl_teams": 10, "cwl_data": True, "cwl_registration": False},
            "premium": {"max_cwl_teams": 10, "cwl_data": True, "cwl_registration": False},
            "internal": {
                "max_cwl_teams": 100,
                "cwl_data": True,
                "cwl_registration": True,
                "registration_source": "tencent_docs",
            },
        }
        for plan_code, defaults in cwl_entitlements.items():
            row = self.conn.execute(
                "SELECT entitlements_json FROM alliance_plans WHERE plan_code = ?",
                (plan_code,),
            ).fetchone()
            if row is None:
                continue
            try:
                entitlements = json.loads(row[0] or "{}")
            except (TypeError, json.JSONDecodeError):
                entitlements = {}
            if not isinstance(entitlements, dict):
                entitlements = {}
            merged = {**defaults, **entitlements}
            if merged != entitlements:
                self.conn.execute(
                    "UPDATE alliance_plans SET entitlements_json = ?, updated_at = ? "
                    "WHERE plan_code = ?",
                    (
                        json.dumps(merged, ensure_ascii=False, sort_keys=True),
                        now_iso(),
                        plan_code,
                    ),
                )

        # 普通战旧聚合任务已随旧表物理退役；清理历史运行状态，避免 --list
        # 显示一个不再存在且无法调度的任务。
        if self.conn.execute(
            "SELECT 1 FROM sync_jobs WHERE job_id = 'war_results' LIMIT 1"
        ).fetchone():
            self.conn.execute("DELETE FROM sync_jobs WHERE job_id = 'war_results'")

        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA legacy_alter_table = OFF")

    def _rebuild_accounts(self, existing_cols: set[str]) -> None:
        """建新表→拷存量→改名，物理删除 accounts 上的已废弃列。

        须在 foreign_keys=OFF 且 legacy_alter_table=ON 下调用（子表 FK 按名引用
        accounts，重建期间不改动子表 schema，改名后引用自然复位）。
        """
        keep = [c for c in _ACCOUNTS_COLS]
        select_cols = ", ".join(c if c in existing_cols else "NULL" for c in keep)
        self.conn.execute("DROP TABLE IF EXISTS accounts_new")
        self.conn.execute(_ACCOUNTS_DDL.format(table="accounts_new"))
        self.conn.execute(
            f"INSERT INTO accounts_new ({', '.join(keep)}) "
            f"SELECT {select_cols} FROM accounts"
        )
        self.conn.execute("DROP TABLE accounts")
        self.conn.execute("ALTER TABLE accounts_new RENAME TO accounts")

    def _rebuild_registrations(self) -> None:
        """把旧 registrations（依赖 accounts、唯一键 (player_tag,period)、带 FK）重建为
        B 方案的自包含表（自持 account_name/player_name、去 FK、唯一键 (account_name,period)）。

        须在 foreign_keys=OFF 且 legacy_alter_table=ON 下调用。回填规则：
        - account_name：过渡期旧 player_tag 即昵称，故直接取旧 player_tag；
        - player_name：从 accounts 按旧 player_tag join 取（旧库把归属人存在 accounts）；
        - player_tag：保留旧值作为关联缓存（过渡期=昵称，后续 coc-sync 命中可覆盖）。
        同 (account_name, period) 若冲突（理论上不会，过渡期 1:1）以先到者为准。
        """
        self.conn.execute("DROP TABLE IF EXISTS registrations_new")
        self.conn.execute(_REGISTRATIONS_DDL.format(table="registrations_new"))
        self.conn.execute(
            """
            INSERT OR IGNORE INTO registrations_new
                (id, account_name, player_name, period, match_value, join_combat,
                 willing_to_manage, account_type, league_type, rank_order, player_tag, team_info)
            SELECT r.id,
                   COALESCE(a.account_name, r.player_tag),
                   a.player_name,
                   r.period, r.match_value, r.join_combat,
                   COALESCE(r.willing_to_manage, 0),
                   r.account_type, r.league_type, r.rank_order,
                   r.player_tag,
                   r.team_info
            FROM registrations r
            LEFT JOIN accounts a ON a.player_tag = r.player_tag
            """
        )
        self.conn.execute("DROP TABLE registrations")
        self.conn.execute("ALTER TABLE registrations_new RENAME TO registrations")

    def _rebuild_league_results(self) -> None:
        """把 CWL 投影唯一键从苍穹 team_index 改为公共 clan_tag。"""
        columns = (
            "id", "period", "team_index", "team_alias", "team_name", "clan_tag",
            "category", "player_tag", "account_name", "total_stars", "attacks",
            "appearances", "missed_attacks", "offense_1stars", "offense_3stars",
            "defense_3stars", "defense_total", "fetched_at", "raw_metrics",
        )
        self.conn.execute("DROP TABLE IF EXISTS league_results_new")
        self.conn.execute(_LEAGUE_RESULTS_DDL.replace(
            "CREATE TABLE IF NOT EXISTS league_results",
            "CREATE TABLE league_results_new",
            1,
        ))
        joined = ", ".join(columns)
        self.conn.execute(
            f"INSERT INTO league_results_new ({joined}) SELECT {joined} FROM league_results"
        )
        self.conn.execute("DROP TABLE league_results")
        self.conn.execute("ALTER TABLE league_results_new RENAME TO league_results")

    def reset(self) -> None:
        """清空并重建所有业务表（历史数据清零）。"""
        self.conn.execute("PRAGMA foreign_keys = OFF")
        for table in (
            "sync_attempts", "sync_tasks", "sync_targets", "sync_interests",
            "farm_auth_events",
            "farm_registration_attempts", "farm_score_ledger", "farm_matches",
            "farm_round_monitors",
            "farm_round_clans", "farm_rounds",
            "farm_audit_logs", "farm_clans", "farm_auth_accounts",
            "alliance_cwl_teams", "alliance_cwl_seasons",
            "platform_audit_events", "platform_settings", "platform_admins",
            "alliance_plan_grants", "alliance_join_requests", "alliance_share_links",
            "alliance_audit_events", "alliance_visits", "alliance_clans",
            "alliance_members", "alliances", "alliance_plans",
            "cwl_assembly_cache", "cwl_roster_snapshots",
            "cwl_live_war_cache", "cwl_live_group_cache", "war_history_cache",
            "member_war_facts",
            "capital_raid_member_results", "capital_raid_status_cache",
            "clan_games_member_snapshots",
            "current_war_cache",
            "farm_fill_accounts",
            "clan_profile_cache",
            "league_results", "league_teams",
            "registrations", "accounts", "sync_jobs", "service_runtime",
        ):
            self.conn.execute(f"DROP TABLE IF EXISTS {table}")
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.init_schema()

    def close(self) -> None:
        self.conn.close()
