# scripts 目录使用文档

> 运维详情见 [`../docs/06-operations.md`](../docs/06-operations.md)

## 时间语义（重要）

| 接口 | period 含义 | 示例 |
|------|------------|------|
| `import-reg` | 联赛月份（报名表为该月联赛报名） | `--period 2026-08` |
| `fetch_cwl_data.py` | 从完整本地 CWL 原始档案重建实际发生月投影 | `--period 2026-07` |
| `arrange` | 联赛月份（安排哪月联赛） | `--period 2026-08` |
| `register_and_arrange.sh` | 联赛月份（一站式入口） | `2026-08` |

| `publish-results` | 联赛月份 | `--period 2026-08` |

规则：**registrations.period = 联赛月份，league_teams.period = 联赛月份，league_results.period = CWL 实际发生月。**

示例：8 月联赛需要 8 月报名数据 + 7 月 CWL 星数
- 导入报名：`--period 2026-08`
- 拉 CWL 星数：`--period 2026-07`（上月 CWL）
- 安排联赛：`--period 2026-08`

---

## 核心脚本

### `register_and_arrange.sh` — 一键全流程（推荐）

每月跑一次。

```bash
# 安排 8 月联赛
scripts/register_and_arrange.sh 2026-08
```

内部四步：
1. 同步 `CAMP_CLAN_TAG` 的实时成员并完成退部对账；同步失败会停止，避免把旧账号快照
   自动并入实战。
2. 导入报名表 → `registrations`（联赛月份 = 2026-08；sheet 名按报名月 2026-07 推算）
3. 从完整本地 CWL 原始档案重建星数 → `league_results` 表（CWL 月 = 2026-07，自动推算 = 联赛-1）
4. 编排名单 + 基准重建 + 升降级 → 腾讯在线文档（联赛月份 = 2026-08）

前置：`.env` 中配置 `COC_API_TOKEN`、`REG_DOC_FILE_ID`、`ROSTER_DOC_FILE_ID`，并选择腾讯文档后端。推荐使用 `TENCENT_DOC_BACKEND=mcp` + `TENCENT_DOCS_TOKEN`；MCP 故障时可切为 `TENCENT_DOC_BACKEND=openapi`，继续使用保留的 OpenAPI 凭证。程序不会在写入中途自动跨后端重试。

---

### `publish_to_results.sh` — 发布 Part4 网格到公示文档

```bash
scripts/publish_to_results.sh 2026-08
```

内部：
1. 调用 `publish-results --period 2026-08` 
2. 走完整 `arrange()` 流程，生成 Part4 网格
3. 拼接前 20 行固定文字 + Part4 网格 → 写入 `PUBLISH_DOC_FILE_ID`

前置：`registrations` 表已有编排数据（即 `arrange` 已执行过）。

---

### `fetch_cwl_data.py` — 从完整 CWL 原始档案重建 `league_results`

```bash
# 从完整的 7 月 CWL 原始档案重建 league_results（为 8 月联赛准备）
python scripts/fetch_cwl_data.py --period 2026-07
```

流程：读取 `league_teams`、`cwl_live_group_cache` 和 `cwl_live_war_cache`；只有一支队伍所在
分组的全部 `war_tag` 都为最终档案时，才替换该队当月的 `league_results`。它不访问 ClashKing，
不导入本地汇总 JSON，也不在档案不完整时清空已有投影。历史缺档先执行
`backfill_cwl_live.py`（默认 dry-run），由该脚本把完整逐场档案写入后再重建。

数据库由 `DATABASE_URL` 选择。未设置时沿用当前 SQLite 文件和 schema bootstrap；设置为
PostgreSQL URL 时，目标库必须已先应用 Alembic 迁移，然后该命令通过 SQLAlchemy Core 连接和单个
短写事务完成重建。生产 Scheduler/Sync Worker 也通过统一 Core 工厂使用 PostgreSQL；该命令仍必须显式连接正确的
`DATABASE_URL`，不会替你创建 schema、选择生产/测试库或执行迁移。生产数据备份与恢复步骤见
[`docs/28-postgresql-operations.md`](../docs/28-postgresql-operations.md)。

### `migrate_sqlite_to_postgres.py` — SQLite 主库数据导入

切库时先停止 API、Scheduler、Sync Worker 和所有手工写库任务，确保冻结写入；然后从当前 SQLite 主库生成独立、权限为
`0600` 的一致性快照。该步骤通过 SQLite Online Backup API 读取源库，不覆盖已有文件，并在成功后检查完整性和外键：

```bash
source scripts/load_env.sh
venv/bin/python scripts/snapshot_sqlite_for_migration.py \
  --output /secure/path/league-migration-source.db
```

默认源路径来自 `config/settings.yaml` 的 `DB_PATH`；如在其他位置，可显式传入 `--source-db-path`。
快照文件应留在安全的本机/受控存储中，不能提交 Git 或放到公开目录。

`migrate_sqlite_to_postgres.py` 只接收该独立快照，不允许把活动 `league.db` 作为源。先在空 PostgreSQL 数据库执行
`alembic upgrade head`，再用目标连接环境变量做只读预检：

```bash
source scripts/load_env.sh
venv/bin/python scripts/migrate_sqlite_to_postgres.py --source-sqlite /secure/path/league-backup.db
```

预检检查 SQLite 完整性和外键、Alembic head、50 张业务表及列集合、目标表为空，并打印逐表行数。确认维护窗口、
SQLite 恢复备份和 PostgreSQL 恢复方式后，才可执行：

```bash
venv/bin/python scripts/migrate_sqlite_to_postgres.py \
  --source-sqlite /secure/path/league-backup.db \
  --apply --confirm-target <DATABASE_URL中的数据库名>
```

导入按外键顺序分批写入，保留主键，在一个 PostgreSQL 事务中完成；任意失败会整体回滚，并在提交前检查每表行数、
外键约束和自增序列。命令不会自动建库、运行 Alembic、停服务或切换应用配置。导入后还必须单独核对关键业务聚合、
约束/触发器并运行应用烟测；PostgreSQL 接受生产新写入后不能直接切回旧 SQLite。

---

## 其他运维脚本

| 脚本 | 说明 |
|------|------|
| `load_env.sh` | 公共环境变量加载器，被其他脚本 source |
| `snapshot_sqlite_for_migration.py` | 用 SQLite Online Backup 创建独立迁移源快照；拒绝覆盖，文件权限为 `0600`，并检查完整性和外键 |
| `sync_and_export.sh` | 长期维护：COC 同步 → 导出玩家档案 |
| `fetch_cwl_data.sh` | `fetch_cwl_data.py` 的便捷包装 |
| `backfill_cwl_live.py` | 从 ClashKing 历史战争日志或专用赛季档案重建指定月份的联赛看板缓存；默认 dry-run，`--apply` 才写库；数据库由 `DATABASE_URL` 选择 |
| `backfill_war_history.py` | 从 ClashKing 重建各自有部落最近普通战争完整详情；默认 dry-run，`--apply` 才写库；数据库由 `DATABASE_URL` 选择 |
| `import_farm_fill_accounts.py` | 一次性从指定腾讯文档 Sheet 导入互刷填坑号；默认 dry-run，不进入周期调度 |
| `create_farm_account.py` / `manage_farm_account.py` | 受控创建或维护互刷独立账号；默认 SQLite，显式 `DATABASE_URL` 时使用 Core；自定义 `--db-path` 不能与 URL 同时指定 |
| `migrate_sqlite_to_postgres.py` | 将一致性 SQLite 主库备份导入空 PostgreSQL；默认只读预检，目标须已应用 Alembic |
| `observability_report.py` | 只读输出任务、外部请求和数据新鲜度；默认跟随 `DATABASE_URL`，`--db` 仅用于未配置 URL 时的 SQLite 文件 |
| `sync_farm_stats.py` | 兼容别名，单次执行委托 Scheduler 的 `farm_stats`；`--loop` 已退役，正式周期刷新只由 Scheduler 管理 |
| `prepare_farm_system.py` | 仅用于 SQLite 旧库互刷表结构准备；PostgreSQL 表由 Alembic 管理，配置 `DATABASE_URL` 时拒绝运行 |
| `migrate_alliance_m1.py` / `migrate_alliance_cwl.py` | 一次性 SQLite 旧库迁移工具；配置 `DATABASE_URL` 时拒绝运行 |
| `backfill_league_teams.py` / `backfill_league_results.sh` | SQLite 历史回填工具；配置 `DATABASE_URL` 时拒绝运行，避免本地/生产库混读写 |
| `retire_legacy_results.py` / `retire_normal_war_legacy.py` | SQLite 旧表退役工具；配置 `DATABASE_URL` 时拒绝运行 |
| `audit_farm_system.py` | SQLite 只读一致性检查；若配置 `DATABASE_URL`，必须显式传入离线备份的 `--db-path` |
| `backup_to_cos.py` | 按 `DATABASE_URL` 备份活动主库：SQLite 使用 Online Backup，PostgreSQL 使用经 `pg_restore --list` 校验的 custom-format `pg_dump`；另保留阵型库快照并上传到已挂载 COS；`.env` 永不进入备份 |
| `archive_local_backups_to_cos.py` | 将 `data/backups` 根目录的静态 SQLite 备份校验后归档 COS；生产定时任务在归档校验成功后清理本地副本 |

---

### 历史联赛看板回填

实时看板上线前缺失的月份先执行只读校验：

```bash
source scripts/load_env.sh
venv/bin/python scripts/backfill_cwl_live.py --period 2026-09
```

确认全部月度队伍、轮次、对阵和已有历史汇总均通过，并完成 `data/league.db`
或实际 `DATABASE_URL` 目标库的备份后，再显式写入：

```bash
venv/bin/python scripts/backfill_cwl_live.py --period 2026-09 --apply
```

脚本不会覆盖目标月份已有的 `cwl_live_group_cache` 或 `cwl_live_war_cache`。
它是一次性运维修复工具，不替代 `scheduler.py` 的月初实时同步。未设置 `DATABASE_URL` 时沿用项目
SQLite schema bootstrap；显式设置 PostgreSQL URL 时目标库必须已先应用 Alembic。外部历史请求在数据库事务外；
回填档案和 `league_results` 投影在同一个短事务中提交。生产执行前应备份实际连接的数据库。

战争日志偶尔会缺少单场，但 ClashKing 的专用 CWL 赛季档案仍可能完整保存整个分组。历史月份
可传入 `--prefer-archive`，优先读取专用赛季档案，并用现有 `league_results` 的星数与刀数逐玩家
交叉核对；专用档案不可用时才回退战争日志。dry-run 与正式写入必须分别执行：

```bash
venv/bin/python scripts/backfill_cwl_live.py --period 2026-08 --prefer-archive
venv/bin/python scripts/backfill_cwl_live.py --period 2026-08 --prefer-archive --apply
```

若同一自然月存在多套赛季档案，脚本默认拒绝选择。只有业务口径已经写入正式文档时，才可用
`--archive-season` 精确选择一套档案；显式选择失败时不会回退到可能混合多套赛季的战争日志。
2026-06 的已确认例外只统计月初赛季，命令如下：

```bash
venv/bin/python scripts/backfill_cwl_live.py --period 2026-06 --archive-season 2026-06
venv/bin/python scripts/backfill_cwl_live.py --period 2026-06 --archive-season 2026-06 --apply
```

月中赛季 `2026-06-16` 明确排除。以后出现同月多赛季时不得照搬此参数，必须重新确认业务口径。

如果同一 `clan_tag` 在一个自然月匹配到多套联赛赛季档案，当前缓存主键无法无损保存多个分组。
脚本必须拒绝写入，该月的 `appearances` / `missed_attacks` 继续保留 `NULL`，不能挑选其中一套，
也不能把未知解释为零。

### 最近普通部落战回填

先对所有启用自有部落执行只读校验：

```bash
source scripts/load_env.sh
venv/bin/python scripts/backfill_war_history.py
```

确认输出完整并备份实际目标数据库后，才执行：

```bash
venv/bin/python scripts/backfill_war_history.py --apply
```

`--apply` 只有在全部已启用部落均拉取成功后才开启事务写入；写入历史战争时不会删除
实时同步保存的准备日或战斗日快照。未设置 `DATABASE_URL` 时沿用项目 SQLite schema bootstrap；显式设置
PostgreSQL URL 时目标库必须已先应用 Alembic，所有历史行和成员事实在一个短事务内提交。生产执行前仍须先备份
该脚本实际连接的数据库（SQLite 按项目一致性备份流程，PostgreSQL 按生产 PostgreSQL 恢复流程）。

脚本按部落幂等覆盖同一场战争并裁剪到最近 45 场（可通过 `--keep` 调整）；CWL 和不完整历史记录不会写入。

---

## `backup_to_cos.py` — 每日恢复备份

`sky-admin-cos-backup.timer` 每天本机时间 03:15 调用本脚本。它会按 `DATABASE_URL` 创建主库
备份（SQLite 一致性快照或 PostgreSQL custom-format dump）、可选的阵型库快照、Git bundle、
非敏感恢复资料压缩包，并逐个校验 SHA-256 后写入
`/sky_coc/rebuild/sky-admin/<UTC 时间戳>/`。最后写入的 `manifest.json` 是成功完成标记；
没有该文件的目录不得用于恢复。

SQLite 模式保留主 SQLite 库和独立阵型库的快照。PostgreSQL 模式不读取或上传旧 `league.db`，而是
用 `pg_dump --format=custom` 备份 `DATABASE_URL` 所指数据库，并要求 `pg_dump` / `pg_restore` 可用；
归档须通过 `pg_restore --list`，否则不写入 COS。连接信息由 libpq 环境变量传给客户端，密码不会出现在
命令行参数或 manifest 中。PostgreSQL 模式需安装与服务器兼容的 PostgreSQL client tools；实际恢复必须在隔离空库演练，
仅 `pg_restore --list` 通过不等于备份已可恢复。新机恢复和排障流程见 [`docs/28-postgresql-operations.md`](../docs/28-postgresql-operations.md)。

首次安装或排障时可只做本地验证：

```bash
venv/bin/python scripts/backup_to_cos.py --dry-run
```

脚本只接受活动的 `fuse.cosfs` 挂载，避免 COS 挂载失效时误写本机目录。`.env` 与所有
凭证均明确排除；恢复时需从安全的独立位置重新提供 `.env`。远端保留和清理由 COS 生命周期
策略负责，脚本不会删除任何已上传的备份目录。

---

## `archive_local_backups_to_cos.py` — 本地历史备份归档

`sky-admin-cos-archive.timer` 每天本机时间 03:35 执行，在 03:15 的恢复快照完成后，归档
`data/backups/` 根目录中的静态 SQLite 备份到
`/sky_coc/archive/sky-admin/local-db-backups/<UTC 时间戳>/`。每个文件先执行
`PRAGMA integrity_check`，上传后校验 SHA-256，最后写入 `manifest.json`；只有全部成功后才删除
本机副本，不保留本地热备。子目录和压缩备份文件不在自动归档范围内。

它不会处理活动 `league.db`、`.env`、运行目录、任意用户目录或 `recovery-quarantine`。手工验证：

```bash
venv/bin/python scripts/archive_local_backups_to_cos.py
venv/bin/python scripts/archive_local_backups_to_cos.py --apply --prune-local --keep-local 0
```

---

## `retire_legacy_results.py` — 删除已退役的旧战绩表

仅在不再需要手工 `import-result`、且移除旧表读写代码已经部署后使用。脚本先验证
每条旧 `results` 记录都能在结构化 `league_results` 找到对应玩家、月份和类别，再创建一份
新的已校验 COS 恢复备份，最后才在 SQLite 事务中删除旧表。

```bash
# 只做生产库预检，不写 COS、不改数据库
venv/bin/python scripts/retire_legacy_results.py --dry-run

# 预检通过后执行；COS 挂载失效或存在未迁移数据会拒绝删除
venv/bin/python scripts/retire_legacy_results.py --yes
```

该命令不可替代部署流程：先发布不再引用旧表的代码，再运行删除；切勿在旧版调度器或旧版
CLI 仍可能运行时提前删表。

---

## `scheduler.py` — 周期数据刷新调度器

统一管理项目周期任务：单个任务结果存 `sync_jobs`，常驻调度器的启动身份与心跳存
`service_runtime`；`war_layout` 固定在北京时间每天 09:00 运行，其余任务使用间隔或业务窗口调度。
其中 `cwl_live` 仅在北京时间每月 1～12 日访问官方联赛接口。

M4.0 保留默认关闭的 `sync_shadow_plan` 用于纯本地对照。正式 M4 使用同样默认关闭的
`sync_queue_plan` 生成按资源类型分阶段接管的 live/shadow 任务，由 `scripts/sync_worker.py`
独立执行 live 任务。手工对照可运行 `venv/bin/python scripts/scheduler.py --once sync_shadow_plan`；
生产切换须通过环境开关和 systemd 服务进行，不得另启第二个 Worker。队列聚合结果由
`venv/bin/python scripts/observability_report.py --hours 24` 只读查看。

- **运维命令 / CLI 用法**：见 [`../deploy/README.md`](../deploy/README.md)「四、运维命令速查 → 2. sky-scheduler 服务管理」
- **设计文档**：见 [`../docs/15-scheduler.md`](../docs/15-scheduler.md)
