"""Initial PostgreSQL schema baseline generated from the current SQLite schema.

Do not regenerate this revision after it has been applied to any persistent environment.
"""
from alembic import op

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

TABLE_DDL = (
    "CREATE TABLE accounts (\n\tplayer_tag TEXT, \n\taccount_name TEXT, \n\texp_level INTEGER, \n\ttrophies INTEGER, \n\tleague_name TEXT, \n\ttown_hall_level INTEGER, \n\tclan_tag TEXT, \n\tclan_role TEXT, \n\tcoc_raw TEXT, \n\tlast_synced_at TEXT, \n\tseason_attack_wins INTEGER, \n\tlast_activity_at TEXT, \n\tlast_activity_reason TEXT, \n\tactivity_observed_since TEXT, \n\tmembership_status TEXT DEFAULT 'member', \n\tplayer_name TEXT, \n\tstatus TEXT, \n\thistory_score REAL DEFAULT 0, \n\tupdated_at TEXT, \n\tPRIMARY KEY (player_tag)\n)",
    "CREATE TABLE alliance_plans (\n\tplan_code TEXT, \n\tdisplay_name TEXT NOT NULL, \n\tmax_clans INTEGER NOT NULL, \n\tsync_tier TEXT NOT NULL, \n\tentitlements_json TEXT DEFAULT '{}' NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (plan_code), \n\tCHECK (max_clans > 0), \n\tCHECK (sync_tier IN ('low', 'high', 'internal')), \n\tCHECK (status IN ('active', 'inactive'))\n)",
    'CREATE TABLE capital_raid_member_results (\n\tclan_tag TEXT NOT NULL, \n\tstart_time TEXT NOT NULL, \n\tend_time TEXT, \n\tplayer_tag TEXT NOT NULL, \n\tplayer_name TEXT, \n\tattack_limit INTEGER DEFAULT 0 NOT NULL, \n\tbonus_attack_limit INTEGER DEFAULT 0 NOT NULL, \n\tattacks INTEGER DEFAULT 0 NOT NULL, \n\tcapital_resources_looted INTEGER DEFAULT 0 NOT NULL, \n\tfetched_at TEXT NOT NULL, \n\tPRIMARY KEY (clan_tag, start_time, player_tag)\n)',
    'CREATE TABLE capital_raid_status_cache (\n\tclan_tag TEXT, \n\tclan_name TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\traid_state TEXT, \n\tweekend_start TEXT NOT NULL, \n\tweekend_end TEXT NOT NULL, \n\terror TEXT, \n\tupdated_at TEXT, \n\tattempted_at TEXT NOT NULL, \n\tfailure_count INTEGER DEFAULT 0 NOT NULL, \n\tPRIMARY KEY (clan_tag)\n)',
    'CREATE TABLE clan_games_member_snapshots (\n\tperiod TEXT NOT NULL, \n\tplayer_tag TEXT NOT NULL, \n\tplayer_name TEXT, \n\tclan_tag TEXT, \n\tcumulative_value INTEGER DEFAULT 0 NOT NULL, \n\tpoints INTEGER, \n\tcomplete INTEGER DEFAULT 0 NOT NULL, \n\tfetched_at TEXT NOT NULL, \n\tPRIMARY KEY (period, player_tag)\n)',
    'CREATE TABLE clan_profile_cache (\n\tclan_tag TEXT, \n\tclan_name TEXT NOT NULL, \n\tcategory TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tdata_json TEXT, \n\terror TEXT, \n\tupdated_at TEXT, \n\tattempted_at TEXT NOT NULL, \n\tPRIMARY KEY (clan_tag)\n)',
    'CREATE TABLE current_war_cache (\n\tclan_tag TEXT, \n\tclan_name TEXT NOT NULL, \n\tcategory TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tdata_json TEXT NOT NULL, \n\terror TEXT, \n\tupdated_at TEXT NOT NULL, \n\tattempted_at TEXT, \n\tfailure_count INTEGER DEFAULT 0 NOT NULL, \n\twar_key TEXT, \n\texpected_end_at TEXT, \n\tpayload_version INTEGER DEFAULT 1 NOT NULL, \n\tpayload_hash TEXT, \n\tlast_success_at TEXT, \n\thistory_sealed_at TEXT, \n\tPRIMARY KEY (clan_tag)\n)',
    "CREATE TABLE cwl_live_group_cache (\n\tperiod TEXT NOT NULL, \n\tclan_tag TEXT NOT NULL, \n\tteam_index INTEGER NOT NULL, \n\tteam_alias TEXT NOT NULL, \n\tteam_name TEXT, \n\tcategory TEXT NOT NULL, \n\tleague_level TEXT, \n\tseason TEXT, \n\tstate TEXT, \n\tstatus TEXT NOT NULL, \n\tdata_json TEXT, \n\terror TEXT, \n\tupdated_at TEXT, \n\tattempted_at TEXT NOT NULL, \n\traw_status TEXT DEFAULT 'collecting' NOT NULL, \n\traw_complete_at TEXT, \n\tsource TEXT, \n\tpayload_version INTEGER DEFAULT 1 NOT NULL, \n\tpayload_hash TEXT, \n\tPRIMARY KEY (period, clan_tag)\n)",
    'CREATE TABLE cwl_live_war_cache (\n\twar_tag TEXT, \n\tseason TEXT, \n\tstate TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tdata_json TEXT, \n\terror TEXT, \n\tupdated_at TEXT, \n\tattempted_at TEXT NOT NULL, \n\tsource TEXT, \n\tfinalized_at TEXT, \n\tpayload_version INTEGER DEFAULT 1 NOT NULL, \n\tpayload_hash TEXT, \n\tPRIMARY KEY (war_tag)\n)',
    'CREATE TABLE cwl_roster_snapshots (\n\tid SERIAL, \n\tperiod TEXT NOT NULL, \n\trevision INTEGER NOT NULL, \n\tis_active INTEGER DEFAULT 1 NOT NULL, \n\tsource_sheet TEXT NOT NULL, \n\tcontent_hash TEXT NOT NULL, \n\tdata_json TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (period, revision)\n)',
    "CREATE TABLE farm_auth_accounts (\n\tid SERIAL, \n\tusername TEXT NOT NULL, \n\tdisplay_name TEXT NOT NULL, \n\tpassword_hash TEXT NOT NULL, \n\trole TEXT DEFAULT 'member' NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\ttoken_version INTEGER DEFAULT 1 NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tlast_login_at TEXT, \n\tPRIMARY KEY (id), \n\tUNIQUE (username), \n\tCHECK (role IN ('creator', 'admin', 'member')), \n\tCHECK (status IN ('active', 'disabled')), \n\tCHECK (token_version >= 1)\n)",
    "CREATE TABLE farm_fill_accounts (\n\taccount_number TEXT, \n\tplayer_tag TEXT NOT NULL, \n\taccount_name_snapshot TEXT, \n\ttown_hall_level_snapshot INTEGER, \n\tsource_clan_text TEXT, \n\tsource_clan_tag TEXT, \n\tsource_checked_text TEXT, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tsource_doc_id TEXT NOT NULL, \n\tsource_sheet_id TEXT NOT NULL, \n\tsource_sheet_title TEXT, \n\timported_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tnote TEXT, \n\tPRIMARY KEY (account_number)\n)",
    "CREATE TABLE farm_stats (\n\tclan_tag TEXT, \n\tclan_name TEXT, \n\tcategory TEXT DEFAULT 'farm', \n\tmember_count INTEGER DEFAULT 0, \n\tstats_json TEXT NOT NULL, \n\tupdated_at TEXT, \n\tPRIMARY KEY (clan_tag)\n)",
    'CREATE TABLE league_teams (\n\tid SERIAL, \n\tperiod TEXT NOT NULL, \n\tteam_index INTEGER NOT NULL, \n\tteam_alias TEXT NOT NULL, \n\tteam_name TEXT, \n\tclan_tag TEXT, \n\tcategory TEXT NOT NULL, \n\tmember_count INTEGER NOT NULL, \n\tleader TEXT, \n\tleague_level TEXT, \n\treserved_slots INTEGER DEFAULT 0, \n\tPRIMARY KEY (id), \n\tUNIQUE (period, team_index)\n)',
    'CREATE TABLE member_war_facts (\n\tclan_tag TEXT NOT NULL, \n\twar_key TEXT NOT NULL, \n\tplayer_tag TEXT NOT NULL, \n\tend_time TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tcategory TEXT, \n\tavailable_attacks INTEGER DEFAULT 0 NOT NULL, \n\tactual_attacks INTEGER DEFAULT 0 NOT NULL, \n\tobserved_attacks INTEGER DEFAULT 0 NOT NULL, \n\tthree_stars INTEGER DEFAULT 0 NOT NULL, \n\ttown_hall_level_at_war INTEGER, \n\tmap_position INTEGER, \n\toffense_observed_attacks INTEGER DEFAULT 0 NOT NULL, \n\toffense_effective_attacks INTEGER DEFAULT 0 NOT NULL, \n\toffense_effective_3stars INTEGER DEFAULT 0 NOT NULL, \n\tdefense_observed_attacks INTEGER DEFAULT 0 NOT NULL, \n\tdefense_effective_attacks INTEGER DEFAULT 0 NOT NULL, \n\tdefense_effective_3stars INTEGER DEFAULT 0 NOT NULL, \n\tmetric_version INTEGER DEFAULT 1 NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (clan_tag, war_key, player_tag)\n)',
    'CREATE TABLE registrations (\n\tid SERIAL, \n\taccount_name TEXT NOT NULL, \n\tplayer_name TEXT, \n\tperiod TEXT NOT NULL, \n\tmatch_value REAL, \n\tjoin_combat INTEGER, \n\twilling_to_manage INTEGER, \n\taccount_type TEXT, \n\tleague_type TEXT, \n\trank_order INTEGER, \n\tplayer_tag TEXT, \n\tteam_info TEXT, \n\tPRIMARY KEY (id), \n\tUNIQUE (account_name, period)\n)',
    'CREATE TABLE service_runtime (\n\tcomponent TEXT, \n\trelease_version TEXT NOT NULL, \n\tgit_commit TEXT NOT NULL, \n\tgit_describe TEXT NOT NULL, \n\ttracked_dirty INTEGER DEFAULT 0 NOT NULL, \n\tstarted_at TEXT NOT NULL, \n\theartbeat_at TEXT NOT NULL, \n\tPRIMARY KEY (component)\n)',
    "CREATE TABLE sync_job_runs (\n\tid SERIAL, \n\tjob_id TEXT NOT NULL, \n\tstarted_at TEXT NOT NULL, \n\tfinished_at TEXT, \n\tstatus TEXT DEFAULT 'running' NOT NULL, \n\tduration_ms INTEGER, \n\treason TEXT, \n\texternal_request_count INTEGER DEFAULT 0 NOT NULL, \n\texternal_failure_count INTEGER DEFAULT 0 NOT NULL, \n\trate_limited_count INTEGER DEFAULT 0 NOT NULL, \n\tPRIMARY KEY (id)\n)",
    'CREATE TABLE sync_jobs (\n\tjob_id TEXT, \n\tjob_name TEXT, \n\tinterval_min INTEGER DEFAULT 1440, \n\tenabled INTEGER DEFAULT 1, \n\tlast_run_at TEXT, \n\tnext_run_at TEXT, \n\tlast_status TEXT, \n\tlast_error TEXT, \n\tlast_duration REAL, \n\trun_count INTEGER DEFAULT 0, \n\tfail_count INTEGER DEFAULT 0, \n\textra TEXT, \n\tPRIMARY KEY (job_id)\n)',
    "CREATE TABLE sync_targets (\n\tid SERIAL, \n\tresource_type TEXT NOT NULL, \n\tresource_key TEXT NOT NULL, \n\tpriority TEXT NOT NULL, \n\tpriority_rank INTEGER NOT NULL, \n\tdesired_interval_seconds INTEGER NOT NULL, \n\tinterest_count INTEGER DEFAULT 0 NOT NULL, \n\talliance_count INTEGER DEFAULT 0 NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tplanning_mode TEXT DEFAULT 'shadow' NOT NULL, \n\tmetadata_json TEXT DEFAULT '{}' NOT NULL, \n\tlast_planned_at TEXT, \n\tnext_due_at TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tUNIQUE (resource_type, resource_key), \n\tCHECK (priority IN ('realtime', 'interactive', 'scheduled', 'backfill')), \n\tCHECK (desired_interval_seconds > 0), \n\tCHECK (interest_count >= 0), \n\tCHECK (alliance_count >= 0), \n\tCHECK (status IN ('active', 'inactive')), \n\tCHECK (planning_mode IN ('shadow', 'live'))\n)",
    "CREATE TABLE war_history_cache (\n\tclan_tag TEXT NOT NULL, \n\twar_key TEXT NOT NULL, \n\tclan_name TEXT NOT NULL, \n\tcategory TEXT NOT NULL, \n\topponent_tag TEXT, \n\topponent_name TEXT, \n\tstatus TEXT NOT NULL, \n\tresult TEXT, \n\tpreparation_start_time TEXT, \n\tstart_time TEXT, \n\tend_time TEXT, \n\tsource TEXT DEFAULT 'official_currentwar' NOT NULL, \n\tfinalized_at TEXT, \n\tpayload_version INTEGER DEFAULT 1 NOT NULL, \n\tpayload_hash TEXT, \n\tdata_json TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (clan_tag, war_key)\n)",
    "CREATE TABLE wechat_users (\n\tid SERIAL, \n\topenid TEXT NOT NULL, \n\tnickname TEXT, \n\tavatar_url TEXT, \n\trole TEXT DEFAULT 'member', \n\taccount_name TEXT, \n\tplayer_tag TEXT, \n\tcreated_at TEXT, \n\tupdated_at TEXT, \n\tPRIMARY KEY (id), \n\tUNIQUE (openid)\n)",
    "CREATE TABLE alliances (\n\tid SERIAL, \n\talliance_key TEXT NOT NULL, \n\tname TEXT NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tplan_code TEXT NOT NULL, \n\tcreation_source TEXT DEFAULT 'user' NOT NULL, \n\tclan_limit_override INTEGER, \n\tcreated_by_user_id INTEGER, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(plan_code) REFERENCES alliance_plans (plan_code), \n\tFOREIGN KEY(created_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tUNIQUE (alliance_key), \n\tCHECK (status IN ('active', 'suspended', 'archived')), \n\tCHECK (creation_source IN ('user', 'platform', 'migration')), \n\tCHECK (clan_limit_override IS NULL OR clan_limit_override > 0)\n)",
    'CREATE TABLE cwl_assembly_cache (\n\tperiod TEXT NOT NULL, \n\tclan_tag TEXT NOT NULL, \n\troster_snapshot_id INTEGER NOT NULL, \n\tteam_index INTEGER NOT NULL, \n\tteam_alias TEXT NOT NULL, \n\tteam_name TEXT, \n\tcategory TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tdata_json TEXT, \n\terror TEXT, \n\tupdated_at TEXT, \n\tattempted_at TEXT NOT NULL, \n\tlocked_at TEXT, \n\tPRIMARY KEY (period, clan_tag), \n\tFOREIGN KEY(roster_snapshot_id) REFERENCES cwl_roster_snapshots (id)\n)',
    'CREATE TABLE external_request_events (\n\tid SERIAL, \n\trun_id INTEGER NOT NULL, \n\tjob_id TEXT NOT NULL, \n\tprovider TEXT NOT NULL, \n\toperation TEXT NOT NULL, \n\tresource_key TEXT, \n\toutcome TEXT NOT NULL, \n\thttp_status INTEGER, \n\tduration_ms INTEGER NOT NULL, \n\terror_type TEXT, \n\tstarted_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(run_id) REFERENCES sync_job_runs (id) ON DELETE CASCADE\n)',
    'CREATE TABLE farm_audit_logs (\n\tid SERIAL, \n\tactor_account_id INTEGER, \n\taction TEXT NOT NULL, \n\tentity_type TEXT NOT NULL, \n\tentity_id TEXT, \n\tbefore_json TEXT, \n\tafter_json TEXT, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(actor_account_id) REFERENCES farm_auth_accounts (id) ON DELETE SET NULL\n)',
    "CREATE TABLE farm_auth_events (\n\tid SERIAL, \n\taccount_id INTEGER, \n\toutcome TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES farm_auth_accounts (id) ON DELETE SET NULL, \n\tCHECK (outcome IN ('success', 'invalid', 'disabled', 'rate_limited', 'not_allowed'))\n)",
    "CREATE TABLE farm_clans (\n\tid SERIAL, \n\tclan_tag TEXT NOT NULL, \n\tclan_tag_key TEXT NOT NULL, \n\tclan_name TEXT NOT NULL, \n\taccount_id INTEGER NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tscore INTEGER DEFAULT 0 NOT NULL, \n\tenabled_at TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(account_id) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tUNIQUE (clan_tag_key), \n\tCHECK (status IN ('active', 'disabled'))\n)",
    "CREATE TABLE farm_rounds (\n\tid SERIAL, \n\tscheduled_at TEXT NOT NULL, \n\tbusiness_time_kind TEXT DEFAULT 'preparation_start' NOT NULL, \n\tstatus TEXT DEFAULT 'scheduled' NOT NULL, \n\ttime_locked_at TEXT, \n\tcreated_by INTEGER NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tcancelled_at TEXT, \n\tcancelled_by INTEGER, \n\tcancel_reason TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(created_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(cancelled_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tCHECK (business_time_kind = 'preparation_start'), \n\tCHECK (status IN ('scheduled', 'open', 'partially_registered', 'completed', 'cancelled'))\n)",
    'CREATE TABLE league_results (\n\tid SERIAL, \n\tperiod TEXT NOT NULL, \n\tteam_index INTEGER NOT NULL, \n\tteam_alias TEXT NOT NULL, \n\tteam_name TEXT, \n\tclan_tag TEXT, \n\tcategory TEXT NOT NULL, \n\tplayer_tag TEXT NOT NULL, \n\taccount_name TEXT, \n\ttotal_stars INTEGER, \n\tattacks INTEGER, \n\tappearances INTEGER, \n\tmissed_attacks INTEGER, \n\toffense_1stars INTEGER, \n\toffense_3stars INTEGER DEFAULT 0, \n\tdefense_3stars INTEGER DEFAULT 0, \n\tdefense_total INTEGER DEFAULT 0, \n\tfetched_at TEXT, \n\traw_metrics TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(player_tag) REFERENCES accounts (player_tag), \n\tUNIQUE (period, clan_tag, player_tag)\n)',
    "CREATE TABLE platform_admins (\n\tuser_id INTEGER, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tnote TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (user_id), \n\tFOREIGN KEY(user_id) REFERENCES wechat_users (id) ON DELETE CASCADE, \n\tCHECK (status IN ('active', 'revoked'))\n)",
    "CREATE TABLE platform_audit_events (\n\tid SERIAL, \n\tevent_key TEXT NOT NULL, \n\tactor_user_id INTEGER, \n\taction TEXT NOT NULL, \n\tentity_type TEXT NOT NULL, \n\tentity_id TEXT, \n\tdetails_json TEXT DEFAULT '{}' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(actor_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tUNIQUE (event_key)\n)",
    'CREATE TABLE platform_settings (\n\tsetting_key TEXT, \n\tvalue_json TEXT NOT NULL, \n\tupdated_by_user_id INTEGER, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (setting_key), \n\tFOREIGN KEY(updated_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL\n)',
    "CREATE TABLE sync_tasks (\n\tid SERIAL, \n\ttarget_id INTEGER NOT NULL, \n\ttask_type TEXT NOT NULL, \n\tresource_type TEXT NOT NULL, \n\tresource_key TEXT NOT NULL, \n\tpriority TEXT NOT NULL, \n\tpriority_rank INTEGER NOT NULL, \n\tmode TEXT DEFAULT 'shadow' NOT NULL, \n\tstatus TEXT NOT NULL, \n\tidempotency_key TEXT NOT NULL, \n\tdue_at TEXT NOT NULL, \n\tavailable_at TEXT NOT NULL, \n\tattempt_count INTEGER DEFAULT 0 NOT NULL, \n\tmax_attempts INTEGER DEFAULT 3 NOT NULL, \n\tlease_owner TEXT, \n\tlease_expires_at TEXT, \n\tpayload_json TEXT DEFAULT '{}' NOT NULL, \n\tresult_json TEXT, \n\tlast_error TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tstarted_at TEXT, \n\tfinished_at TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(target_id) REFERENCES sync_targets (id) ON DELETE CASCADE, \n\tUNIQUE (idempotency_key), \n\tCHECK (priority IN ('realtime', 'interactive', 'scheduled', 'backfill')), \n\tCHECK (mode IN ('shadow', 'live')), \n\tCHECK (status IN ('shadowed', 'pending', 'running', 'retry_wait',\n                                       'succeeded', 'failed', 'dead', 'cancelled')), \n\tCHECK (attempt_count >= 0), \n\tCHECK (max_attempts > 0)\n)",
    "CREATE TABLE alliance_audit_events (\n\tid SERIAL, \n\tevent_key TEXT, \n\talliance_id INTEGER NOT NULL, \n\tactor_user_id INTEGER, \n\taction TEXT NOT NULL, \n\tentity_type TEXT NOT NULL, \n\tentity_id TEXT, \n\tdetails_json TEXT DEFAULT '{}' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(actor_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tUNIQUE (event_key)\n)",
    "CREATE TABLE alliance_clans (\n\tid SERIAL, \n\talliance_id INTEGER NOT NULL, \n\tclan_tag TEXT NOT NULL, \n\tclan_name TEXT, \n\tcategory TEXT DEFAULT 'other' NOT NULL, \n\tsort_order INTEGER DEFAULT 0 NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tverification_status TEXT DEFAULT 'unverified' NOT NULL, \n\tverified_by_user_id INTEGER, \n\tverified_at TEXT, \n\tsource TEXT DEFAULT 'manual' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(verified_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tUNIQUE (alliance_id, clan_tag), \n\tCHECK (category IN ('combat', 'normal', 'farm', 'flat', 'other')), \n\tCHECK (sort_order >= 0), \n\tCHECK (status IN ('active', 'inactive', 'removed')), \n\tCHECK (verification_status IN ('unverified', 'verified', 'disputed', 'revoked')), \n\tCHECK (source IN ('manual', 'config_migration'))\n)",
    "CREATE TABLE alliance_cwl_seasons (\n\tid SERIAL, \n\talliance_id INTEGER NOT NULL, \n\tperiod TEXT NOT NULL, \n\tstatus TEXT DEFAULT 'draft' NOT NULL, \n\tcreated_by_user_id INTEGER, \n\tconfirmed_by_user_id INTEGER, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tconfirmed_at TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(created_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tFOREIGN KEY(confirmed_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tUNIQUE (alliance_id, period), \n\tCHECK (status IN ('draft', 'active', 'frozen', 'complete'))\n)",
    "CREATE TABLE alliance_join_requests (\n\tid SERIAL, \n\talliance_id INTEGER NOT NULL, \n\tuser_id INTEGER NOT NULL, \n\tstatus TEXT DEFAULT 'pending' NOT NULL, \n\treviewed_by_user_id INTEGER, \n\treviewed_at TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES wechat_users (id) ON DELETE CASCADE, \n\tFOREIGN KEY(reviewed_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tCHECK (status IN ('pending', 'approved', 'rejected', 'cancelled'))\n)",
    "CREATE TABLE alliance_members (\n\tid SERIAL, \n\talliance_id INTEGER NOT NULL, \n\tuser_id INTEGER NOT NULL, \n\trole TEXT NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tjoined_at TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES wechat_users (id) ON DELETE CASCADE, \n\tUNIQUE (alliance_id, user_id), \n\tCHECK (role IN ('member', 'admin', 'leader')), \n\tCHECK (status IN ('active', 'invited', 'left', 'removed', 'blocked'))\n)",
    "CREATE TABLE alliance_plan_grants (\n\tid SERIAL, \n\talliance_id INTEGER NOT NULL, \n\tplan_code TEXT NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\tstarts_at TEXT NOT NULL, \n\texpires_at TEXT, \n\tgranted_by_user_id INTEGER, \n\tnote TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(plan_code) REFERENCES alliance_plans (plan_code), \n\tFOREIGN KEY(granted_by_user_id) REFERENCES wechat_users (id) ON DELETE SET NULL, \n\tCHECK (status IN ('active', 'expired', 'revoked'))\n)",
    "CREATE TABLE alliance_share_links (\n\tid SERIAL, \n\ttoken_hash TEXT NOT NULL, \n\talliance_id INTEGER NOT NULL, \n\tcreated_by_user_id INTEGER NOT NULL, \n\tvisibility TEXT DEFAULT 'member' NOT NULL, \n\tshare_type TEXT DEFAULT 'invite' NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\texpires_at TEXT NOT NULL, \n\tuse_count INTEGER DEFAULT 0 NOT NULL, \n\tlast_used_at TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(created_by_user_id) REFERENCES wechat_users (id) ON DELETE CASCADE, \n\tUNIQUE (token_hash), \n\tCHECK (visibility IN ('member', 'public')), \n\tCHECK (share_type IN ('browse', 'invite')), \n\tCHECK (status IN ('active', 'revoked', 'expired')), \n\tCHECK (use_count >= 0)\n)",
    'CREATE TABLE alliance_visits (\n\talliance_id INTEGER NOT NULL, \n\tuser_id INTEGER NOT NULL, \n\tis_default INTEGER DEFAULT 0 NOT NULL, \n\tis_hidden INTEGER DEFAULT 0 NOT NULL, \n\thidden_at TEXT, \n\tfirst_visited_at TEXT NOT NULL, \n\tlast_visited_at TEXT NOT NULL, \n\tPRIMARY KEY (alliance_id, user_id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tFOREIGN KEY(user_id) REFERENCES wechat_users (id) ON DELETE CASCADE, \n\tCHECK (is_default IN (0, 1)), \n\tCHECK (is_hidden IN (0, 1))\n)',
    "CREATE TABLE farm_matches (\n\tid SERIAL, \n\tround_id INTEGER NOT NULL, \n\tmatch_type TEXT NOT NULL, \n\tpair_key TEXT NOT NULL, \n\tclan_a_id INTEGER NOT NULL, \n\tclan_b_id INTEGER, \n\topponent_tag TEXT, \n\topponent_name TEXT, \n\twinner_clan_id INTEGER, \n\tloser_clan_id INTEGER, \n\tscore_a_before INTEGER NOT NULL, \n\tscore_b_before INTEGER, \n\ttie_break_used INTEGER DEFAULT 0 NOT NULL, \n\ttie_break_value TEXT, \n\tstatus TEXT DEFAULT 'settled' NOT NULL, \n\tsettled_at TEXT NOT NULL, \n\tsettled_by INTEGER NOT NULL, \n\trevoked_at TEXT, \n\trevoked_by INTEGER, \n\trevoke_reason TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(round_id) REFERENCES farm_rounds (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(clan_a_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(clan_b_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(winner_clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(loser_clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(settled_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(revoked_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tCHECK (match_type IN ('internal', 'failed_external')), \n\tCHECK (tie_break_used IN (0, 1)), \n\tCHECK (status IN ('settled', 'revoked'))\n)",
    'CREATE TABLE farm_registration_attempts (\n\tid SERIAL, \n\tround_id INTEGER NOT NULL, \n\tclan_id INTEGER NOT NULL, \n\trequested_by INTEGER NOT NULL, \n\toutcome TEXT NOT NULL, \n\tofficial_state TEXT, \n\tofficial_war_type TEXT, \n\tofficial_time_kind TEXT, \n\tofficial_time TEXT, \n\topponent_tag TEXT, \n\topponent_name TEXT, \n\terror_code TEXT, \n\terror_message TEXT, \n\tduration_ms INTEGER DEFAULT 0 NOT NULL, \n\tsummary_json TEXT, \n\tcreated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(round_id) REFERENCES farm_rounds (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(requested_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT\n)',
    "CREATE TABLE farm_round_clans (\n\tround_id INTEGER NOT NULL, \n\tclan_id INTEGER NOT NULL, \n\taccount_id_snapshot INTEGER NOT NULL, \n\tclan_tag_snapshot TEXT NOT NULL, \n\tclan_name_snapshot TEXT NOT NULL, \n\tscore_before INTEGER NOT NULL, \n\tregistration_status TEXT DEFAULT 'not_registered' NOT NULL, \n\tmatch_id INTEGER, \n\topponent_tag TEXT, \n\topponent_name TEXT, \n\tresult TEXT, \n\tscore_after INTEGER, \n\tregistered_at TEXT, \n\tregistered_by INTEGER, \n\tlast_attempt_at TEXT, \n\tlast_error TEXT, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (round_id, clan_id), \n\tFOREIGN KEY(round_id) REFERENCES farm_rounds (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(account_id_snapshot) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(registered_by) REFERENCES farm_auth_accounts (id) ON DELETE SET NULL, \n\tCHECK (registration_status IN (\n                            'not_registered', 'registering', 'not_in_war', 'war_mismatch',\n                            'fetch_failed', 'internal_matched', 'match_failed', 'revoked'\n                        )), \n\tCHECK (result IS NULL OR result IN ('win', 'loss', 'match_failed'))\n)",
    "CREATE TABLE farm_round_monitors (\n\tround_id INTEGER NOT NULL, \n\tclan_id INTEGER NOT NULL, \n\twar_status TEXT DEFAULT 'unchecked' NOT NULL, \n\topponent_tag TEXT, \n\topponent_name TEXT, \n\tofficial_time TEXT, \n\tsource TEXT, \n\tchecked_at TEXT, \n\tnext_check_at TEXT, \n\terror TEXT, \n\tcheck_count INTEGER DEFAULT 0 NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (round_id, clan_id), \n\tFOREIGN KEY(round_id) REFERENCES farm_rounds (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tCHECK (war_status IN (\n                        'unchecked', 'not_in_war', 'preparation', 'in_war',\n                        'war_ended', 'cwl', 'error'\n                    ))\n)",
    "CREATE TABLE sync_attempts (\n\tid SERIAL, \n\ttask_id INTEGER NOT NULL, \n\tattempt_no INTEGER NOT NULL, \n\tworker_id TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tstarted_at TEXT NOT NULL, \n\tfinished_at TEXT, \n\tduration_ms INTEGER, \n\terror_type TEXT, \n\terror_message TEXT, \n\texternal_request_count INTEGER DEFAULT 0 NOT NULL, \n\tresult_json TEXT, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(task_id) REFERENCES sync_tasks (id) ON DELETE CASCADE, \n\tUNIQUE (task_id, attempt_no), \n\tCHECK (attempt_no > 0), \n\tCHECK (status IN ('running', 'succeeded', 'failed', 'interrupted')), \n\tCHECK (external_request_count >= 0)\n)",
    "CREATE TABLE sync_interests (\n\tid SERIAL, \n\tsource_type TEXT NOT NULL, \n\tsource_key TEXT NOT NULL, \n\talliance_id INTEGER, \n\tresource_type TEXT NOT NULL, \n\tresource_key TEXT NOT NULL, \n\tpriority TEXT NOT NULL, \n\tdesired_interval_seconds INTEGER NOT NULL, \n\tstatus TEXT DEFAULT 'active' NOT NULL, \n\texpires_at TEXT, \n\tmetadata_json TEXT DEFAULT '{}' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(alliance_id) REFERENCES alliances (id) ON DELETE CASCADE, \n\tUNIQUE (source_type, source_key, resource_type, resource_key), \n\tCHECK (priority IN ('realtime', 'interactive', 'scheduled', 'backfill')), \n\tCHECK (desired_interval_seconds > 0), \n\tCHECK (status IN ('active', 'inactive'))\n)",
    "CREATE TABLE alliance_cwl_teams (\n\tid SERIAL, \n\tseason_id INTEGER NOT NULL, \n\tteam_index INTEGER NOT NULL, \n\tclan_tag TEXT NOT NULL, \n\tclan_name_snapshot TEXT, \n\tteam_alias TEXT, \n\tmanager_names TEXT, \n\tcategory TEXT NOT NULL, \n\tsort_order INTEGER DEFAULT 0 NOT NULL, \n\tsource TEXT DEFAULT 'manual' NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(season_id) REFERENCES alliance_cwl_seasons (id) ON DELETE CASCADE, \n\tUNIQUE (season_id, team_index), \n\tUNIQUE (season_id, clan_tag), \n\tCHECK (team_index >= 0), \n\tCHECK (category IN ('combat', 'shell')), \n\tCHECK (sort_order >= 0), \n\tCHECK (source IN ('manual', 'copied', 'migrated', 'arrangement', 'corrected'))\n)",
    "CREATE TABLE farm_score_ledger (\n\tid SERIAL, \n\tclan_id INTEGER NOT NULL, \n\tround_id INTEGER NOT NULL, \n\tmatch_id INTEGER NOT NULL, \n\tentry_type TEXT NOT NULL, \n\tdelta INTEGER NOT NULL, \n\tbalance_before INTEGER NOT NULL, \n\tbalance_after INTEGER NOT NULL, \n\treason TEXT, \n\tcreated_by INTEGER NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\treverses_entry_id INTEGER, \n\tPRIMARY KEY (id), \n\tFOREIGN KEY(clan_id) REFERENCES farm_clans (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(round_id) REFERENCES farm_rounds (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(match_id) REFERENCES farm_matches (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(created_by) REFERENCES farm_auth_accounts (id) ON DELETE RESTRICT, \n\tFOREIGN KEY(reverses_entry_id) REFERENCES farm_score_ledger (id) ON DELETE RESTRICT, \n\tCHECK (entry_type IN ('initial', 'win', 'loss', 'reversal', 'manual_adjustment'))\n)",
)

INDEX_DDL = (
    'CREATE INDEX idx_capital_member_start ON capital_raid_member_results (player_tag, start_time)',
    'CREATE INDEX idx_clan_games_member_period ON clan_games_member_snapshots (player_tag, period)',
    'CREATE UNIQUE INDEX idx_cwl_roster_active_period ON cwl_roster_snapshots (period) WHERE is_active = 1',
    'CREATE INDEX idx_farm_auth_accounts_status_role ON farm_auth_accounts (status, role)',
    "CREATE UNIQUE INDEX uq_farm_auth_active_creator ON farm_auth_accounts (role) WHERE role = 'creator' AND status = 'active'",
    'CREATE INDEX idx_farm_fill_accounts_player_tag ON farm_fill_accounts (player_tag)',
    'CREATE INDEX idx_member_war_facts_clan_end ON member_war_facts (clan_tag, end_time)',
    'CREATE INDEX idx_member_war_facts_player_end ON member_war_facts (player_tag, end_time)',
    'CREATE INDEX idx_sync_job_runs_job_started ON sync_job_runs (job_id, started_at)',
    'CREATE INDEX idx_sync_targets_due ON sync_targets (status, priority_rank, next_due_at)',
    'CREATE INDEX idx_war_history_clan_end ON war_history_cache (clan_tag, end_time)',
    'CREATE INDEX idx_external_requests_job_started ON external_request_events (job_id, started_at)',
    'CREATE INDEX idx_external_requests_provider_started ON external_request_events (provider, started_at)',
    'CREATE INDEX idx_farm_audit_actor_created ON farm_audit_logs (actor_account_id, created_at)',
    'CREATE INDEX idx_farm_audit_entity_created ON farm_audit_logs (entity_type, entity_id, created_at)',
    'CREATE INDEX idx_farm_auth_events_created_outcome ON farm_auth_events (created_at, outcome)',
    'CREATE INDEX idx_farm_clans_account_status ON farm_clans (account_id, status)',
    'CREATE INDEX idx_farm_clans_enabled_at ON farm_clans (enabled_at, id)',
    'CREATE INDEX idx_platform_audit_created ON platform_audit_events (created_at)',
    'CREATE INDEX idx_sync_tasks_claim ON sync_tasks (mode, status, priority_rank, available_at, due_at)',
    'CREATE INDEX idx_sync_tasks_target_created ON sync_tasks (target_id, created_at)',
    'CREATE INDEX idx_alliance_audit_alliance_created ON alliance_audit_events (alliance_id, created_at)',
    'CREATE INDEX idx_alliance_clans_tag_status ON alliance_clans (clan_tag, status)',
    'CREATE INDEX idx_alliance_cwl_seasons_period_status ON alliance_cwl_seasons (period, status)',
    'CREATE INDEX idx_alliance_join_requests_alliance_status ON alliance_join_requests (alliance_id, status, created_at)',
    "CREATE UNIQUE INDEX idx_alliance_join_requests_one_pending ON alliance_join_requests (alliance_id, user_id) WHERE status = 'pending'",
    "CREATE UNIQUE INDEX idx_alliance_members_one_active_leader ON alliance_members (alliance_id) WHERE role = 'leader' AND status = 'active'",
    'CREATE INDEX idx_alliance_members_user_status ON alliance_members (user_id, status)',
    'CREATE INDEX idx_alliance_plan_grants_expiry ON alliance_plan_grants (status, expires_at)',
    "CREATE UNIQUE INDEX idx_alliance_plan_grants_one_active ON alliance_plan_grants (alliance_id) WHERE status = 'active'",
    'CREATE INDEX idx_alliance_share_links_alliance_status ON alliance_share_links (alliance_id, status, expires_at)',
    'CREATE UNIQUE INDEX idx_alliance_visits_one_default_per_user ON alliance_visits (user_id) WHERE is_default = 1',
    "CREATE UNIQUE INDEX uq_farm_matches_active_pair ON farm_matches (round_id, pair_key) WHERE status = 'settled'",
    'CREATE INDEX idx_farm_registration_attempts_round_clan ON farm_registration_attempts (round_id, clan_id, created_at)',
    'CREATE INDEX idx_farm_round_clans_account_status ON farm_round_clans (round_id, account_id_snapshot, registration_status)',
    'CREATE INDEX idx_farm_round_monitors_due ON farm_round_monitors (round_id, next_check_at, war_status)',
    'CREATE INDEX idx_sync_attempts_task_started ON sync_attempts (task_id, started_at)',
    'CREATE INDEX idx_sync_interests_alliance_status ON sync_interests (alliance_id, status)',
    'CREATE INDEX idx_sync_interests_resource_status ON sync_interests (resource_type, resource_key, status)',
    'CREATE INDEX idx_alliance_cwl_teams_clan ON alliance_cwl_teams (clan_tag, season_id)',
    'CREATE INDEX idx_farm_score_ledger_clan_created ON farm_score_ledger (clan_id, created_at, id)',
    "CREATE UNIQUE INDEX uq_farm_score_base_entry ON farm_score_ledger (match_id, clan_id) WHERE entry_type IN ('win', 'loss')",
    "CREATE UNIQUE INDEX uq_farm_score_reversal ON farm_score_ledger (reverses_entry_id) WHERE entry_type = 'reversal'",
    "CREATE UNIQUE INDEX idx_alliances_one_active_user_free\nON alliances (created_by_user_id)\nWHERE plan_code = 'free' AND status = 'active'\n  AND creation_source = 'user' AND created_by_user_id IS NOT NULL",
    "CREATE UNIQUE INDEX uq_farm_rounds_one_current\nON farm_rounds ((1))\nWHERE status IN ('scheduled', 'open', 'partially_registered')",
)

FUNCTION_DDL = (
    "CREATE OR REPLACE FUNCTION enforce_alliance_clan_limit()\nRETURNS trigger LANGUAGE plpgsql AS $$\nDECLARE\n    v_limit integer;\n    v_active_count integer;\n    v_exclude_id integer;\nBEGIN\n    IF NEW.status IS DISTINCT FROM 'active' THEN\n        RETURN NEW;\n    END IF;\n    IF TG_OP = 'UPDATE'\n       AND OLD.status = 'active'\n       AND OLD.alliance_id = NEW.alliance_id THEN\n        RETURN NEW;\n    END IF;\n\n    SELECT COALESCE(a.clan_limit_override, p.max_clans)\n      INTO v_limit\n      FROM alliances a\n      JOIN alliance_plans p ON p.plan_code = a.plan_code\n     WHERE a.id = NEW.alliance_id\n     FOR UPDATE OF a;\n    IF NOT FOUND THEN\n        RETURN NEW;\n    END IF;\n\n    v_exclude_id := CASE WHEN TG_OP = 'UPDATE' THEN OLD.id ELSE NULL END;\n    SELECT COUNT(*)\n      INTO v_active_count\n      FROM alliance_clans\n     WHERE alliance_id = NEW.alliance_id\n       AND status = 'active'\n       AND (v_exclude_id IS NULL OR id <> v_exclude_id);\n    IF v_active_count >= v_limit THEN\n        RAISE EXCEPTION 'alliance active clan limit exceeded'\n            USING ERRCODE = '23514';\n    END IF;\n    RETURN NEW;\nEND;\n$$",
    "CREATE OR REPLACE FUNCTION enforce_alliance_plan_change_limit()\nRETURNS trigger LANGUAGE plpgsql AS $$\nDECLARE\n    v_limit integer;\n    v_active_count integer;\nBEGIN\n    IF OLD.plan_code IS NOT DISTINCT FROM NEW.plan_code THEN\n        RETURN NEW;\n    END IF;\n\n    SELECT COALESCE(NEW.clan_limit_override, p.max_clans)\n      INTO v_limit\n      FROM alliance_plans p\n     WHERE p.plan_code = NEW.plan_code;\n    SELECT COUNT(*)\n      INTO v_active_count\n      FROM alliance_clans\n     WHERE alliance_id = NEW.id\n       AND status = 'active';\n    IF v_active_count > v_limit THEN\n        RAISE EXCEPTION 'alliance active clan limit exceeded by plan change'\n            USING ERRCODE = '23514';\n    END IF;\n    RETURN NEW;\nEND;\n$$",
    "CREATE OR REPLACE FUNCTION enforce_plan_max_clans_decrease()\nRETURNS trigger LANGUAGE plpgsql AS $$\nDECLARE\n    v_alliance record;\n    v_active_count integer;\nBEGIN\n    IF NEW.max_clans >= OLD.max_clans THEN\n        RETURN NEW;\n    END IF;\n\n    FOR v_alliance IN\n        SELECT id, clan_limit_override\n          FROM alliances\n         WHERE plan_code = OLD.plan_code\n         ORDER BY id\n         FOR UPDATE\n    LOOP\n        SELECT COUNT(*)\n          INTO v_active_count\n          FROM alliance_clans\n         WHERE alliance_id = v_alliance.id\n           AND status = 'active';\n        IF v_active_count > COALESCE(v_alliance.clan_limit_override, NEW.max_clans) THEN\n            RAISE EXCEPTION 'plan max_clans is below an active alliance clan count'\n                USING ERRCODE = '23514';\n        END IF;\n    END LOOP;\n    RETURN NEW;\nEND;\n$$",
)

TRIGGER_DDL = (
    'CREATE TRIGGER trg_alliance_clans_active_limit_insert\nBEFORE INSERT ON alliance_clans\nFOR EACH ROW EXECUTE FUNCTION enforce_alliance_clan_limit()',
    'CREATE TRIGGER trg_alliance_clans_active_limit_update\nBEFORE UPDATE OF alliance_id, status ON alliance_clans\nFOR EACH ROW EXECUTE FUNCTION enforce_alliance_clan_limit()',
    'CREATE TRIGGER trg_alliances_plan_clan_limit_update\nBEFORE UPDATE OF plan_code ON alliances\nFOR EACH ROW EXECUTE FUNCTION enforce_alliance_plan_change_limit()',
    'CREATE TRIGGER trg_alliance_plans_max_clans_update\nBEFORE UPDATE OF max_clans ON alliance_plans\nFOR EACH ROW EXECUTE FUNCTION enforce_plan_max_clans_decrease()',
)

TABLE_NAMES = (
    'accounts',
    'alliance_plans',
    'capital_raid_member_results',
    'capital_raid_status_cache',
    'clan_games_member_snapshots',
    'clan_profile_cache',
    'current_war_cache',
    'cwl_live_group_cache',
    'cwl_live_war_cache',
    'cwl_roster_snapshots',
    'farm_auth_accounts',
    'farm_fill_accounts',
    'farm_stats',
    'league_teams',
    'member_war_facts',
    'registrations',
    'service_runtime',
    'sync_job_runs',
    'sync_jobs',
    'sync_targets',
    'war_history_cache',
    'wechat_users',
    'alliances',
    'cwl_assembly_cache',
    'external_request_events',
    'farm_audit_logs',
    'farm_auth_events',
    'farm_clans',
    'farm_rounds',
    'league_results',
    'platform_admins',
    'platform_audit_events',
    'platform_settings',
    'sync_tasks',
    'alliance_audit_events',
    'alliance_clans',
    'alliance_cwl_seasons',
    'alliance_join_requests',
    'alliance_members',
    'alliance_plan_grants',
    'alliance_share_links',
    'alliance_visits',
    'farm_matches',
    'farm_registration_attempts',
    'farm_round_clans',
    'farm_round_monitors',
    'sync_attempts',
    'sync_interests',
    'alliance_cwl_teams',
    'farm_score_ledger',
)

TRIGGER_NAMES = (
    'trg_alliance_clans_active_limit_insert',
    'trg_alliance_clans_active_limit_update',
    'trg_alliance_plans_max_clans_update',
    'trg_alliances_plan_clan_limit_update',
)

FUNCTION_NAMES = ("enforce_alliance_clan_limit", "enforce_alliance_plan_change_limit", "enforce_plan_max_clans_decrease")


def upgrade() -> None:
    for statement in (*TABLE_DDL, *INDEX_DDL, *FUNCTION_DDL, *TRIGGER_DDL):
        op.execute(statement)


def downgrade() -> None:
    for trigger_name, table_name in (
        ("trg_alliance_clans_active_limit_insert", "alliance_clans"),
        ("trg_alliance_clans_active_limit_update", "alliance_clans"),
        ("trg_alliances_plan_clan_limit_update", "alliances"),
        ("trg_alliance_plans_max_clans_update", "alliance_plans"),
    ):
        op.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table_name}")
    for function_name in FUNCTION_NAMES:
        op.execute(f"DROP FUNCTION IF EXISTS {function_name}()")
    for table_name in reversed(TABLE_NAMES):
        op.drop_table(table_name)
