# sky-admin · 联赛报名与名单编排管理系统

按账号管理部落联赛的**报名导入 → 名单编排 → 战绩回写 → 结果发布**，长期跟踪账号状态。

## 文档导航

| 文档 | 内容 |
|------|------|
| [`RELEASE_NOTES.md`](./RELEASE_NOTES.md) | 各正式版本相对上一 Tag 的功能、数据与运维变化 |
| [`docs/01-architecture.md`](./docs/01-architecture.md) | 系统架构、模块划分、技术选型 |
| [`docs/02-database.md`](./docs/02-database.md) | 表定义、ER 图、数据流转 |
| [`docs/27-postgresql-migration.md`](./docs/27-postgresql-migration.md) | PostgreSQL 迁移目标、访问边界与分阶段实施 |
| [`docs/29-security-and-sync-queue-optimization-plan.md`](./docs/29-security-and-sync-queue-optimization-plan.md) | JWT 安全收敛与同步队列历史数据治理计划 |
| [`docs/03-sorting.md`](./docs/03-sorting.md) | 排序全流程、TEAMS 体系、基准重建+贪心填充 |
| [`docs/04-promotion-relegation.md`](./docs/04-promotion-relegation.md) | 升降级算法（v3.0 内嵌于基准重建） |
| [`docs/05-roster-output.md`](./docs/05-roster-output.md) | Part1-Part4 输出 + 公示发布 |
| [`docs/06-operations.md`](./docs/06-operations.md) | 月度循环、运维脚本、数据目录 |
| [`docs/10-api-server.md`](./docs/10-api-server.md) | FastAPI 后端 API 服务 |
| [`docs/11-uni-app.md`](./docs/11-uni-app.md) | 微信小程序前端（编译环境、同步流程、调试） |
| [`docs/15-scheduler.md`](./docs/15-scheduler.md) | 周期调度方案设计（含数据表与刷新脚本梳理） |
| [`docs/26-release-rules.md`](./docs/26-release-rules.md) | 统一版本号、Tag、微信 CI 上传与发布验收流程 |
| [`deploy/README.md`](./deploy/README.md) | 生产部署、COS 备份、服务器迁移与恢复 |
| [`docs/CHANGELOG.md`](./docs/CHANGELOG.md) | 版本更新记录 |
| [`docs/fetch_cwl_data_design.md`](./docs/fetch_cwl_data_design.md) | CWL 数据拉取设计 |
| [`scripts/README.md`](./scripts/README.md) | 脚本使用说明 |

## 环境

- Python 3.10+
- 安装依赖：

```bash
pip install -r requirements.txt        # 运行依赖 (pandas, openpyxl)
pip install -r requirements-dev.txt    # 测试依赖 (pytest, pytest-cov)
```

## 每月使用流程

```bash
# 0.（首次/每期）通过 COC API 同步部落成员，以真实 Tag 权威建档
python cli.py coc-sync                              # 同步 config.CLANS 里全部 enabled 部落
python cli.py coc-sync --clan '#2QQ' --clan '#XX'   # 临时只同步指定部落（覆盖配置）

# 1. 导入报名表（写入 registrations 报名事实；按昵称反查真实 Tag 缓存）
python cli.py import-reg 报名表.xlsx --period 2026-08

# 2. 生成实战/壳子名单、队伍分配并导出（同一 sheet：排序名单 + 队伍明细 + Part4 网格）
python cli.py arrange --period 2026-08 -o 名单.xlsx

# 3. 将 Part4 编排结果发布到公示文档
python cli.py publish-results --period 2026-08 --file-id <docId>

# 4. 查看账号档案（可按状态过滤）
python cli.py accounts --status active

# 导出 player 库到腾讯在线文档，供人工核对（-o 为 fileId，或读 TENCENT_DOC_FILE_ID）
python cli.py player-export --to tencent -o <fileId>

# 清空并重建数据库（历史数据清零，带二次确认；-y 跳过确认）
python cli.py reset-db
```

## 账号身份与两阶段数据流

- **主键 = COC 真实 Tag**：`accounts.player_tag` 为 COC 官方 Tag（`#XXXX`），名实相符。`accounts` **只由 `coc_sync`（COC 权威）填充**，报名侧只读、绝不建行。
- **COC 为权威建档源**：`coc-sync` 先跑，把部落全员按真实 Tag 建档；战绩再在其上**增量更新**历史分，字段分组、互不覆盖（COC 组 vs 战绩组）。
- **报名事实自成一表（B 方案）**：`registrations` 是**自包含的报名事实源**——自持 `account_name`（报名昵称，主标识）/ `player_name`（主号归属），唯一键为 `(account_name, period)`，与 `accounts` **解耦、无外键**。`player_tag` 降为「命中真实账号时缓存的关联」，可空、无 FK。
- **昵称 → 真实 Tag 反查（只读增强）**：导入报名时按 `account_name` 只读反查已建档的真实 Tag，命中就把它缓存进 `registrations.player_tag`（供排序阶段直接取历史分）。
- **两类差集**：
  - COC 有、报名无 → 正常（该账号本月没报名）。
  - 报名有、COC 无 → 报名照常入 `registrations`，`player_tag` 留空、排序时该账号得 0 分（新人本就没战绩），**主表零污染、不再临时建档、不再需要合并**。等 `coc-sync` 后续同步到这个人，下次排序按昵称即可自动命中真实得分——零合并、零告警。

## 报名表列名（默认，可在 config.py 调整）

> 主键 `player_tag` 为 **COC 真实 Tag**（由 `coc-sync` 建档）。报名表本身**无 Tag 列**，靠"游戏昵称"反查真实账号；下列为报名表实际列。

| 列 | 说明 |
|----|------|
| 主号游戏昵称 | 归属人（主号） |
| 游戏昵称 | 账号名，用于反查真实 Tag |
| 匹配值 | 本月匹配值 |
| 想实战？ | 是 / 否（普通账号有效；战营默认实战） |
| 是否愿意做联赛管理员 | 是 / 否（管理员分配时优先使用） |
| 提交时间 | 同名去重取最新 |

## 项目结构（v3.0 领域模块）

```
cli.py                       # 命令行入口（8 个命令）
shared/                      # 基础设施：config/common、columns、io_adapter、db/connection
modules/
  player/                    # ① 玩家中枢：PlayerService（账号读写唯一入口）+ repository + status_rule
  cwl_registration/          # ② CWL 报名：importer + roster(编排主控+Part4输出+公示发布) + sorter + rank_score + baseline_rebuilder(基准重建阶段0~6) + team_builder(贪心填充阶段7~9) + promotion(升降级纯函数)
  coc_sync/                  # ③ COC 同步：api_client + mapper + config + service
scripts/                     # 运维脚本：register_and_arrange.sh / publish_to_results.sh / sync_and_export.sh / load_env.sh / scheduler.py（周期调度器）/ fetch_*.py（数据拉取）
tests/                       # 按模块归类：shared / player / cwl_registration / coc_sync
```

> 架构：按业务领域分模块，`player` 为数据中枢，其他模块只通过 `PlayerService` 读写账号；**所有 COC API 调用统一经 `CocSyncService` 封装**。v3.0 起 `team_filler.py` 已删除，由 `baseline_rebuilder.py` + `team_builder.py` 替代。详见 [`docs/01-architecture.md`](./docs/01-architecture.md)。

## 一个可插拔开放函数（后续自行完善）

- `modules/cwl_registration/rank_score.py :: compute_rank_score()` — 名单排序综合分，**已给归一化加权默认实现**，可深入替换。

## 队伍分配（v3.0 基准重建 + 贪心填充）

`arrange` 命令采用 **v3.0 基准重建**流程：以上月实战名单为锚点，做升降级 → 删除缺失 → 插入新人 → 追加壳子 → 贪心填充队伍。

### 队伍配置 (`TEAMS`)

11 支队伍（7 combat + 4 shell），每队包含以下字段：

| 字段 | 说明 |
|------|------|
| `name` | 队伍别名（如"泰坦二"、"大一"，不唯一） |
| `clan_tag` | 部落标签 `#XXXXX`（唯一） |
| `leader` | 领队（默认空字符串） |
| `member_count` | 标准人数（15 或 30） |
| `league_level` | 联赛等级（默认空字符串） |
| `manager` | 管理员（三级分配：config 优先 → 报名意愿 → 留空） |
| `category` | `combat`（实战）或 `shell`（壳子） |
| `reserved_slots` | 预留位置：`>0` 留空位 / `0` 不预留 / `<0` 多招备选 |

### 编排流程（阶段 0~9）

| 阶段 | 说明 |
|------|------|
| 0 | 黑名单过滤 |
| 1 | 构建 7 个临时名单（名单1~7） |
| 2 | 基准重建 + 升降级（在上月队伍分组上配对交换） |
| 3 | 删除实战缺失人员 |
| 4 | 插入战营实战新增（编号30） |
| 5 | 插入普通营实战新增（追加到实战末尾） |
| 6 | 追加壳子名单 |
| 7 | 贪心填充队伍 |
| 8 | 白名单强制插入 |
| 9 | 管理员分配 |

### 输出格式

同一 sheet 分为四个区域：
- **Part 1**：完整排序名单（含 `cur_team`/`prev_team`/`movement` 列）
- **Part 2**：按队伍分组展示分配明细（含部落名+COC首领）
- **Part 3**：离队/缺失/黑名单
- **Part 4**：联赛名单排布网格（5 列独立写入）

## 配置说明

| 配置项 | 位置 | 说明 |
|--------|------|------|
| `SORT_WEIGHTS` | `cwl_registration/config.py` | 排序权重：匹配值 0.6 / 历史分 0.4 |
| `CAMP_CLAN_TAG` | `cwl_registration/config.py` | 战营部落标签（`#2QQ`，成员即战营账号） |
| `EXCLUDED_CAMP_NAMES` | `cwl_registration/config.py` | 战营排除名单：不参与排序的账号昵称集合，在导入和排序两阶段过滤 |
| `BLACK_LIST` | `cwl_registration/config.py` | 黑名单：阶段0 从所有数据源排除的账号（当前为空） |
| `WHITE_LIST` | `cwl_registration/config.py` | 白名单：阶段8 强制插入指定队伍的 `(name, clan_tag)` 列表 |
| `TEAMS` | `cwl_registration/config.py` | 队伍配置列表（11 支队伍）：每队含名称/人数/标签/管理/类别(combat\|shell)/预留位置 |
| `NEW_COMBAT_INSERT_START` | `cwl_registration/config.py` | 战营新增插入起始编号（默认30） |
| `COMBAT_MIN_MATCH_VALUE` | `cwl_registration/config.py` | 实战最低匹配值门槛：低于此值的普通实战账号强制转壳子（战营账号豁免） |
| `app.io_adapter` | `config/settings.yaml` | IO 适配器：`tencent`（腾讯文档）或 `local`（本地 xlsx） |

## 运行测试

```bash
pytest              # 全部用例
pytest --cov=.      # 带覆盖率
```

## 关于在线文档

分两步走，长期维护部落数据并同步到腾讯在线文档供人工核对：

```bash
# 第 1 步：COC 官方 API -> player 数据库（建档/更新/退部对账）
python cli.py coc-sync

# 第 2 步：player 数据库 -> 腾讯在线文档（-o 为文档 fileId，缺省读 TENCENT_DOC_FILE_ID）
python cli.py player-export --to tencent -o <fileId>

# 也可一条命令跑完两步（适合放进 cron 定时维护）
export TENCENT_DOC_FILE_ID=<fileId>
scripts/sync_and_export.sh
```

- `player-export --to tencent` 只影响本条命令，不改动全局 `IO_ADAPTER`；导出的是
  `player` 库的完整业务视图（含报名状态、历史分、部落身份等）；MCP 后端会应用筛选和冻结表头。
- 底层是 `shared/io_adapter/tencent_doc.py`。`config/settings.yaml` 中 `app.io_adapter: tencent`
  时，所有相关命令统一使用腾讯文档适配器。

> 腾讯文档默认使用官方 MCP：设置 `TENCENT_DOC_BACKEND=mcp` 与 `TENCENT_DOCS_TOKEN`。MCP Token 到期或泄露后在授权页重置；需要回退时设置 `TENCENT_DOC_BACKEND=openapi`，原 OpenAPI 凭证和刷新逻辑仍保留。写入失败后不会自动切换后端重试。
> 所有凭证（COC / 腾讯）一律走**环境变量**，切勿写进脚本或提交仓库。
