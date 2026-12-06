# PostgreSQL 迁移与生产切换记录

> 状态：**生产切换已完成（2026-12-06）**。当前主库为本机 PostgreSQL 16.16，数据库 `sky_admin`，应用通过 Unix
> socket/peer 连接；SQLite `data/league.db` 是迁移前来源，不再是生产权威库，PostgreSQL 已接受生产写入后不能直接切回该文件。
> API、Scheduler、Sync Worker 已统一运行 `v1.13.1`；`/api/system/version` 返回 `healthy=true`、
> `consistent=true`。生产 PostgreSQL 为 Alembic `0003_observability_indexes (head)`，`alembic check` 无漂移。
>
> 最终停写快照位于权限受限的 `/var/tmp/sky-admin-pg-migration.Up7aNJ/league.sqlite3`。50 张表、1,948,304 行完成导入，
> SQLite 完整性/外键检查、逐表行数与 SHA-256 内容指纹对账通过。API `/api/ping`、成员分页和部落概览均返回 HTTP 200。
> PostgreSQL 集成测试全量结果为 `654 passed`，有 2 条既有 Starlette/httpx 弃用警告。切换相关两份备份已上传 COS 并通过
> SHA-256 校验；第二份通过 `pg_restore --list` 检查。Scheduler 首轮 31 项成功、6 项按规则跳过、0 项失败。
>
> M4 真实同步已接入生产：API、Scheduler、Sync Worker 的 systemd drop-in 均启用 Planner/Worker，live 类型为
> `clan_profile,clan_members,current_war,cwl_live`。截至 2026-12-06 19:26 CST，最新 Planner 成功生成 22 个 live、0 个 shadow
> 任务；切换后约 11 分钟内普通战和联赛任务均已成功执行，未发现切换后的 `OperationalError`，三项服务重启计数均为 0。
> 这只是切换后的短时观察，不代替持续运行监控。备份失败告警接收邮箱尚未提供，不阻塞切换；配置完成前需人工核验后续备份。
> 下方按时间记录的阶段状态是历史快照，若与本段冲突，以本段与当前运行状态为准。

## 目标与边界

目标是将主业务库从 SQLite `data/league.db` 迁移到 PostgreSQL，并统一 API、Scheduler、
Sync Worker 和 CLI 的连接、事务及 schema 迁移入口。迁移应保留现有业务/API 语义，不改
联赛排序、COC 数据刷新策略或小程序页面。

第一阶段只针对 `league.db`。`modules/war_layout` 使用独立运行库，当前保持隔离；除非单独
确认，不把它并入主库或顺带改变其存储技术。

## 架构与适配情况

以下内容记录迁移期间形成的架构与适配边界；其中带有“切换前/尚未切换”的阶段性描述仅反映当时状态，当前生产状态以文首最终验收记录为准。

- SQLite 迁移期仍保留 `shared/db/connection.py::Database`，直接创建 `sqlite3.Connection` 并运行
  `_SCHEMA` / `_migrate()`。CLI 增加了按命令作用域的数据库上下文：未配置 `DATABASE_URL` 时沿用
  旧入口；显式 PostgreSQL URL 时使用 `CoreDatabaseSession`，不自动迁移 schema，必须先运行 Alembic。
  `reset-db` 明确只允许 SQLite，避免将清库误用于 PostgreSQL。
- API 已在 `api_server/deps.py` 使用请求级 Core 会话；SQLite 迁移模式仍按进程首次访问执行旧 schema
  bootstrap。`:memory:` 测试保留旧单连接。Scheduler 控制面/任务和 Sync Worker 队列/handler 现使用 Core 会话；SQLite
  启动仍由旧 schema bootstrap 初始化。Worker 主线程和并发执行线程各自持有独立会话，handler 复用注入会话；CLI 显式配置 PostgreSQL 时使用 Core。领域 Repository 通过注入连接执行 SQL；部分迁移期兼容入口仍接受旧 SQLite `Database`，但 HTTP 路由不再依赖旧 `get_db()`。
- `modules/player` 已开始采用事务由服务层拥有：`Database.transaction()` 提供短事务上下文，
  `PlayerRepository` 不再自行提交，`PlayerService` 在单个写用例中统一提交或回滚。该契约
  也由 CWL 报名导入与编排复用：`RegistrationRepository` 不再自行提交；整月报名快照替换
  和最终编排回写各自使用显式事务。其他 Repository 的 `commit()` / `with conn` 仍待逐域迁移。
- `modules/sync_queue` 的 `SyncQueueRepository` 已改为命名参数 SQL，可由旧 SQLite 连接或
  SQLAlchemy Core Connection 执行；Planner、刷新策略和过期套餐权益协调路径也已改为可移植查询。
  PostgreSQL 的任务领取与到期目标规划使用 `FOR UPDATE SKIP LOCKED`，保留原子短事务语义。
  Planner、Repository、Scheduler 和 Worker 入口及 handler 现均接入 Core；Worker 已有 PostgreSQL
  任务领取、独立执行会话和完成收口集成测试（handler 用 fake，不发外部 API 请求）。生产服务现已连接 PostgreSQL；真实外部同步仍由 Worker 安全开关控制。
- 联盟套餐过期重整已改为注入同一事务工厂，查询与降级写入在一个短事务中完成，不再用
  `with conn` 隐式提交；嵌套调用可作为 savepoint 参与外层回滚。
- 互刷登记与纠错操作（内部/外部匹配结算、管理员撤销/重开、整场取消）现统一使用命名参数 SQL、
  普通行映射和 `transaction_scope`，可经 SQLAlchemy Core Connection 运行；登记与纠错路由已切到
  `get_core_db()`。PostgreSQL 结算在事务内先锁场次行，再按稳定顺序锁相关场次成员行和积分部落行，
  与取消/重开操作共享场次级并发边界；网络请求仍在写事务之外。`farm_matches` 主键使用
  `RETURNING id`，不依赖 SQLite `lastrowid`。登记路由把 SQLite 与 SQLAlchemy 完整性冲突统一映射为
  HTTP 409。SQLite 旧连接和 Core SQLite 路径测试均验证内部/外部结算、幂等与事务回滚；本地
  PostgreSQL API 集成测试用 fake COC 响应实际走过开放场次、内部匹配结算、积分冲销、撤销和重开。
  `FarmMonitoringService` 的监控查询、刷新排队和到期读取也改为命名参数 SQL、普通行映射和共享事务，
  相关管理/刷新 API 已使用 `get_core_db()`；到期 COC 请求在读取事务结束后发起。Scheduler 调用端现可注入
  Core 会话；历史普通战/CWL 回填、填坑号导入和互刷账号运维入口也已完成 PostgreSQL 接入，SQLite-only 工具另行保护。
- 互刷账号、部落、场次、监控、资料同步与同步审计服务现可由 SQLite `Database` 或
  `CoreDatabaseSession` 调用；对应 API 使用 `get_core_db()`。互刷资料同步复用可移植的同步队列
  Planner/Repository。Scheduler 的常规主库任务现传入 Core 会话，历史运维脚本仍可能传入旧 `Database`；
  跨操作 Unit of Work 边界仍需继续梳理。
- 本轮对 `api_server/`、`modules/`、`scripts/`、`shared/` 的静态扫描约有 748 处直接连接
  SQL 调用。SQL 使用 SQLite `?` 参数风格，并有约 99 处 SQLite 专属语法或 schema/连接操作
  命中，包括 `INSERT OR IGNORE/REPLACE`、`lastrowid`、`BEGIN IMMEDIATE`、`PRAGMA` 和
  `sqlite_master`。这是文本扫描的粗略计数，重复、测试辅助和不同类别可能重叠。
- 多个业务模块将连接、行和异常注解为 `sqlite3.Connection`、`sqlite3.Row`、
  `sqlite3.IntegrityError`；因此仅换驱动或连接 URL 不足以完成迁移。
- schema 初始化已由 API/Scheduler 启动拥有；Worker 任务处理器不应再次执行 schema 初始化。
  2026-12-05 已删除 `sync_queue/handlers.py` 的重复初始化调用。
- PostgreSQL 迁移所需 SQLAlchemy、Alembic、psycopg 3 依赖已加入；应用自身 schema bootstrap
  仍由 `shared/db/connection.py` 的 SQLite `_SCHEMA` / `_migrate()` 管理，Alembic 目前只用于
  PostgreSQL 初始 schema。
- 已新增 SQLAlchemy Core 2.x、Alembic 和 psycopg 3 依赖及 `shared/db/core.py`：支持
  `DATABASE_URL`、连接池、按用例连接和可嵌套事务；新增 `CoreDatabaseSession` 作为请求/任务级
  Connection + Unit of Work facade，能接管查询触发的 SQLAlchemy autobegin root transaction，
  并将嵌套失败限制在 savepoint。联盟/平台管理、主 API 的成员和战事路由、互刷管理/场次/纠错/监控
  路由，以及 Scheduler 和 Sync Worker 已使用 Core 会话；未设置 `DATABASE_URL` 时仍连接当前配置中的
  SQLite 文件，并在迁移阶段沿用该文件的 schema bootstrap。生产 PostgreSQL URL 会拒绝回退到 SQLite；
  `reset-db` 等迁移期 SQLite 命令及 SQLite-only 维护工具不支持 PostgreSQL，详见下文。
  Core 路径不提供 sqlite3 DB-API 兼容层，也不把旧 SQLite 调用翻译成 PostgreSQL SQL。
- Alembic 的 `0001_initial_schema` 基线覆盖当前 schema 的 50 张表、可反射索引、两个需手工
  保留语义的部分唯一索引（一个表达式索引、一个 SQLite 反射会截断谓词的复合条件索引），
  以及联盟套餐部落数量约束的 4 个 PostgreSQL 触发器。迁移环境
  拒绝 SQLite URL，避免误把 PostgreSQL DDL 应用到旧库。基线是当前 schema 的静态快照；
  后续 schema 改动必须新增 revision，不能重新生成或修改已部署的基线。
- 已新增静态 canonical SQLAlchemy `MetaData`（`shared/db/schema.py`），Alembic 环境已绑定该
  metadata。`scripts/generate_canonical_metadata.py` 仅从当前 SQLite schema 生成开发期快照；
  schema 有变化时需人工复核约束、部分/表达式索引和触发器后更新，不得在运行期反射旧库。
  PostgreSQL 16 集成测试在应用初始基线后运行 Alembic `compare_metadata`，目前无结构差异。
- `modules/player/PlayerRepository` 已作为首个 SQLAlchemy Core 适配试点：使用命名绑定参数，
  保留账号 COALESCE upsert、最后报名月份派生、显式清空部落归属和事务回滚语义。迁移期的
  `shared/db/sql.py` 只对 SQLAlchemy Connection 与旧 SQLite Connection 执行同一段命名参数 SQL，
  不转换方言或模拟 DB-API；领域 Repository 已完成当前运行路径的 Core SQL 适配。HTTP 路由
  已切至 Core；仍保留迁移期 SQLite `Database` 兼容调用，以及明确的 SQLite-only CLI 工具，均不得被误认为 PostgreSQL 生产入口。
- `modules/player/member_stats.py` 的普通战逐成员事实 UPSERT、近战/CWL/都城/竞赛统计查询，及
  `modules/player/farm_management.py` 的填坑号 UPSERT、成员清退候选查询，现使用共享命名参数
  SQL 与普通行映射。它们能由 SQLite 或 SQLAlchemy Core Connection 执行；成员/战绩 API 与 Scheduler
  同步任务现传入 Core 会话，独立维护/回填入口已按 PostgreSQL 支持与 SQLite-only 用途分类。
- `modules/coc_sync/cwl_projection.py::rebuild_league_results` 的月度战绩投影替换现使用共享命名
  参数 SQL，可直接接受 SQLAlchemy Core Connection；SQLite 投影测试与 PostgreSQL 初始 schema
  集成测试均验证了数据汇总、替换重建及唯一行语义。`scripts/fetch_cwl_data.py` 维护命令已改为
  同一个连接用例和事务入口：文件 SQLite 继续先以旧 `Database` bootstrap schema，再用
  `CoreDatabase` 执行业务事务；配置 PostgreSQL `DATABASE_URL` 时直接用 Core 连接（schema 需先由
  Alembic 部署）。Scheduler 的 CWL 调度及 CWL/普通战历史回填现使用 Core 会话；该维护命令和调度器的适配
  已纳入生产 PostgreSQL 运行路径；CLI 未显式指定 URL 时仍保留 SQLite 开发/维护默认行为。
- 服务运行身份（`service_runtime`）及调度任务观测（`sync_job_runs`、`external_request_events`）现
  使用共享命名参数 SQL、`RETURNING id` 和调用方注入的短事务工厂；SQLite 与 SQLAlchemy Core
  Connection 共用写入实现。Scheduler / Worker 的调用传入事务工厂；两个进程现均通过 Core URL 工厂建立连接。
  生产 API、Scheduler 和 Sync Worker 已使用 PostgreSQL；明确的 SQLite-only 维护命令仍由目标保护拒绝误操作。
- Scheduler 的 `current_wars`、`cwl_live`、`farm_stats`、`farm_monitor`、`coc_sync`、`player_details`、`capital_raid_status`、
  `capital_member_stats`、`clan_games_stats`、`member_combat_stats`、`sync_shadow_plan` 和
  `sync_queue_plan` 任务现接收调度器注入的数据库会话；`cwl_assembly` 现也使用同一注入会话，
  腾讯文档和 COC 请求均在数据库事务之外，名单快照及逐部落缓存按独立短事务提交。互刷统计用命名参数
  UPSERT，其他任务复用已适配 Core 的监控服务、玩家仓储、战斗事实投影和 Planner。`current_wars`
  的缓存读取在短只读事务内完成；所有 COC 请求完成后，当前快照、战争归档、逐成员事实投影和 45 场历史保留清理
  在一个写事务内提交，历史清理使用跨 SQLite/PostgreSQL 的 `ROW_NUMBER()`。`player_details`
  的套餐/grant 资格使用跨库 SQL 和 Python UTC 宽限期判断，并在 COC 网络请求前结束只读事务；
  `coc_sync` 的部落资料缓存和联盟 Tag 读取也使用命名参数与共享事务；`capital_raid_status` 的缓存读取、
  结束状态收口和刷新结果写入按短事务执行，`capital_member_stats` 在完成全部部落的外部读取后再批量
  写入；`clan_games_stats` 预取成员与上期基准，每位成员的 COC 请求、玩家资料更新与当期快照写入均不
  持有跨网络请求的数据库事务。玩家/成员资料更新沿用 `PlayerService` 单用例事务。直接调用这些任务时
  仍兼容旧 SQLite 连接。
  Scheduler 控制面现通过命名参数 SQL、普通行映射和短事务访问 `sync_jobs`，运行状态命令也共享该 Core
  会话。`_open_db()` 由 Core URL 工厂建立引擎；SQLite 时仍使用旧 `Database` 初始化既有 schema，PostgreSQL
  时不自动建表，要求先运行 Alembic。所有数据库任务由 Scheduler 注入同一 `CoreDatabaseSession`；独立
  公众号阵型任务继续使用其隔离运行库。
  Worker 现使用 Core URL 工厂和独立任务会话；主线程领取/心跳/结算不与后台执行线程共享连接。SQLite busy
  退避仅用于 SQLite，PostgreSQL 领取由 `FOR UPDATE SKIP LOCKED` 实现。Worker 的 PostgreSQL 领取、独立执行和结算闭环有集成测试；
  当前集成测试使用 fake handler，不会发起真实 COC 请求；生产 live handler 的开关和切换后验收见文首及 §D，阶段状态以对应时间记录为准。
- Scheduler / Worker SQLite 路径仍复用 `validate_legacy_sqlite_target`，确认 schema bootstrap 与 Core 引擎使用同一文件；
  未迁移的任务直接调用回退路径及 handlers 的旧式直接调用，在显式 PostgreSQL、独立内存库或不同 SQLite 文件时 fail-fast，
  防止静默读写分叉。
- `modules/cwl_registration/RegistrationRepository` 现使用命名绑定参数、普通行映射和 `RETURNING id`，
  同一仓储读写可运行于旧 SQLite Connection 或 SQLAlchemy Core Connection；真实 PG 测试覆盖重复
  导入 UPSERT、空 `player_tag` 不清除既有真实 Tag、报名读取、最近报名月份及编排字段更新/清理。
  报名 Importer/Arranger 的 CLI 服务装配已支持显式 PostgreSQL URL 与 Core 会话；API roster 读取与
  Scheduler CWL assembly 各自通过注入的 Core 会话访问同一数据库，并不直接调用该 CLI 装配。
  CLI 未配置 URL 时仍使用 SQLite。
- `modules/alliance/cwl_config.py` 的联盟 CWL 配置读写已采用共享命名参数 SQL、普通行映射与
  `RETURNING id`，涵盖赛季创建/状态刷新、队伍增改删、上月复制、确认、冻结后留痕纠正及苍穹旧队伍
  同步；数据库唯一冲突统一映射为业务配置错误。所有写用例经 `transaction_scope` 形成事务边界，
  不再使用 `with conn` 隐式提交。SQLite 与 PostgreSQL 集成测试均覆盖事务回滚；真实 PostgreSQL
  还覆盖冻结保护与同步不覆盖。该模块是联盟 PostgreSQL 适配的一部分；联盟身份/套餐、清单迁移、免费联盟、
  联盟管理/平台后台操作及对应 API 路由也已采用 Core SQL 与请求会话，相关 PostgreSQL 集成覆盖见下文。
- `shared/db/sql.py::transaction_scope` 已提供短事务和嵌套 savepoint：旧 SQLite Connection 的根写事务
  以 `BEGIN IMMEDIATE` 开始；普通 SQLAlchemy Core Connection 仍按调用方已有事务/savepoint 语义执行；
  由 `CoreDatabaseSession` 提供的 Connection 则委托给 session 的 Unit of Work，避免先读导致的
  autobegin root 在连接关闭时把业务写入一并回滚。PostgreSQL 和 SQLite 均有跨连接持久化及嵌套回滚测试。
- `modules/alliance/access.py` 的联盟身份、成员上下文、公开访问上下文和部落访问权限查询，现使用
  命名绑定参数与普通行映射；苍穹兼容管理员关系以明确唯一冲突目标执行幂等 UPSERT，并通过共享事务
  提交成员、访问默认值和审计。套餐 grant 的有效/宽限/过期及降级同步等级改由 Python 公共逻辑计算，
  不再依赖 SQLite `datetime()` 函数。真实 PostgreSQL 覆盖了公开上下文、管理员关系幂等与 grant
  宽限/过期判定。
- `modules/alliance/plans.py::ensure_plan_catalog` 已改为同一套命名参数 SQL 与普通行映射，可在
  SQLite 或 SQLAlchemy Core Connection 上运行；套餐目录幂等维护及旧 `paid` 套餐/授予迁移已加入
  PostgreSQL 测试。`modules/alliance/migration.py` 的联盟清单预览与苍穹映射写入也已使用共享命名参数
  SQL、普通行映射、Inspector schema 探测、明确冲突目标及 `RETURNING id`；写操作通过共享事务处理，
  同时保留幂等审计、配置部落停用和显式成员角色语义。PostgreSQL 集成测试覆盖预览只读、重复应用、
  审计不重复、部落停用和成员授权。`modules/alliance/free_alliance.py` 的业务 SQL 也已改为共享命名参数
  SQL、普通行映射、`RETURNING id` 和共享事务，真实 PostgreSQL 覆盖免费联盟创建、改名、部落订阅与
 归档；它仍保留 SQLite 错误类型作迁移期兼容。`modules/alliance/operations.py` 的联盟管理、
 部落管理、成员生命周期、分享/加入、套餐授权与到期降级、平台状态/归档、后台列表/详情等
 数据库访问现均使用命名绑定参数、普通行映射和共享事务；平台套餐有效期在 Python 中计算，
 避免依赖 SQLite `datetime()`，审核部落冲突名称由公共 Python 聚合，避免 `GROUP_CONCAT` 方言。
  SQLite 唯一约束异常仍作为迁移期兼容保留。真实 PostgreSQL 集成覆盖套餐授权/宽限状态、过期降级、
 平台联盟重命名/停用/归档和后台搜索/详情。`api_server/alliance_operations_routes.py` 的联盟分享、
 成员/部落管理及平台后台路由现统一注入 `CoreDatabaseSession`，直接查询也改用命名参数与共享 SQL helper；
 SQLite 模式下仍访问原数据库文件。真实 PostgreSQL API 集成测试经 FastAPI 依赖注入请求联盟首页和平台能力端点。
 为阻止半迁移时的数据分叉，旧 `get_db()` 在 `DATABASE_URL` 指向 PostgreSQL 或指向另一 SQLite 文件时
 会明确报错，不会回退到项目 SQLite。`alliance_routes.py` 的联盟列表、免费联盟和联盟业务查询/写入
 路由现也统一使用 `get_core_db()`，并通过 Core SQL helper 和共享事务入口访问数据库；依赖的战争、CWL、
 农场状态与统计查询 helper 改用命名参数 SQL。`api_server/routes.py` 的 API 路由（运行版本、成员列表、部落/战事/
 CWL 看板、报名用户资料及账号绑定）现全部使用 `get_core_db()`；联赛统计的动态月份查询及同步时间筛选也已改用
 命名绑定和跨库逻辑。微信登录的外部请求在数据库事务外完成，用户创建以唯一键冲突忽略确保并发登录幂等。
 PostgreSQL API 集成测试覆盖 Core 路由中的微信登录、资料更新、账号绑定、成员/部落/CWL 查询，以及联盟首页和平台能力；联盟 API 的 PostgreSQL 集成样本现在包含真实联盟、访问记录、已认证部落、成员档案及联赛结果，覆盖非空的联盟列表、部落概览/详情、成员列表和联赛统计。此次发现并修复联盟路由对 SQLAlchemy `Row` 直接使用 `row["字段"]` 的 PostgreSQL 兼容性问题，路由读取结果统一规范为普通字典。
  **当前 HTTP 路由均使用 `get_core_db()` 与请求级 Core 会话**；PostgreSQL 集成测试已覆盖登录/绑定、成员/部落/CWL/战事查询、联盟/平台管理和互刷管理/结算等核心路径，但还不是所有端点的逐项业务验收。`get_db()` / `get_repo()` 是未被路由依赖的 SQLite 迁移期兼容 helper；若被直接调用，PostgreSQL URL 下会 fail-fast。Scheduler 与 Sync Worker 现使用 Core；Worker 的集成 handler 使用 fake，不发外部 API 请求。名单编排、报名导入、COC 同步、账号查询/导出与公示发布等 CLI 命令支持显式 PostgreSQL `DATABASE_URL`；未配置 URL 时的开发/维护默认模式仍使用 SQLite，`reset-db` 仅限 SQLite。生产切换已完成，仍有明确标注为 SQLite-only 的历史维护工具。
- PostgreSQL 数据层试点现覆盖 `PlayerRepository`、同步队列仓储/Planner/刷新策略查询、成员统计
  与填坑号访问，以及 CWL `league_results` 投影写入；
  同步队列通过行锁跳过已被另一 Worker 锁定的任务，未使用 SQLite `BEGIN IMMEDIATE` 伪造并发。
  它们目前已由 SQLite/Core API 与 Scheduler/Worker 入口持有；生产主服务已切换到 PostgreSQL。SQLite 兼容入口仅用于隔离测试、显式选择的开发模式及受保护的 SQLite-only 工具。
- 2026-12-06 历史验证：截至上一轮的完整测试集在一次性 PostgreSQL 16 集成环境开启时 `566 passed`、
  无跳过，用时 55.06 秒。新增 CLI / 名单编排 PostgreSQL 集成测试验证显式 URL 下 Core 会话、历史
  名单查询和队伍快照写入；测试除既有 Alembic 空库建表、canonical
  metadata 对比、账号及成员统计、报名和战绩投影、套餐协调与队列并发等覆盖外，还验证联盟 CWL
  配置端到端操作、冻结保护、苍穹自动管理员关系幂等、联盟映射预览和应用幂等、免费联盟创建/订阅/
  归档、平台联盟创建与管理、套餐授权及到期降级、平台后台列表/详情/重命名/停用/归档，以及
  grant 的有效/宽限/过期状态；还验证 FastAPI 的联盟首页、平台能力和已迁移 API 路由通过 Core 请求依赖访问 PostgreSQL，联盟接口包含非空关系/成员/联赛样本，互刷账号仓储及登录/鉴权/改密/重置密码、账号/部落 CRUD、场次创建/监控概览与部落列表/监控刷新、登记结算、积分流水冲销和超级管理员撤销/重新开放/取消等 Core API 走真实 PostgreSQL、且改密会使旧 JWT 失效，
  旧 SQLite 依赖在 PostgreSQL URL 下拒绝回退、Core session 在前置查询后的写入能提交并跨连接读取，
  嵌套失败只回滚 savepoint，以及 SQLite 事务辅助层的嵌套回滚；本轮新增 Worker 在 PostgreSQL 上
  领取任务、使用独立执行会话并写回成功状态/运行观测的闭环集成测试。测试有两个 Starlette/httpx 依赖弃用警告，
  不影响结果。本轮没有
  触碰生产库、生产配置或运行服务。
- 2026-12-06 维护脚本盘点及历史回填适配（本条是该阶段快照，后续工作见紧邻的下一条）：`scripts/backfill_war_history.py` 和
  `scripts/backfill_cwl_live.py` 的 `--apply` 现使用 Scheduler 共享数据库会话，保留默认 SQLite 行为，
  并在显式 PostgreSQL `DATABASE_URL` 下运行；SQLite 仍遵循既有 schema bootstrap，PostgreSQL 必须事先应用
  Alembic。普通战历史档案及成员事实、CWL 原始缓存及 `league_results` 投影分别在一个短事务中写入；历史
  API 请求不在数据库事务内。隔离 PostgreSQL 16 集成测试覆盖两条脚本的数据库入口与完整写入结果。全量测试
  `568 passed`、无跳过，用时 57.28 秒，只有两条既有 Starlette/httpx 弃用警告。当时尚未完成维护脚本总盘点；后续已在下一条完成填坑号导入适配和 SQLite-only 运维入口分类。本轮没有触碰生产库、配置或服务。
- 2026-12-06 数据导入工具与残余运维入口：新增 `scripts/migrate_sqlite_to_postgres.py`，默认只读预检，
  要求源是与活动主库不同的 SQLite Online Backup、SQLite 完整性/外键检查通过、目标 PostgreSQL 已在 Alembic
  head 且 50 张业务表为空并且列集合匹配；显式 `--apply` 需再次确认目标库名，数据在单个事务中按外键顺序
  分批导入，保留主键，逐表对账并重置 serial 序列。新增 PostgreSQL 16 隔离 schema 集成测试，验证实际全表导入、
  行数、数据和后续自增 ID。填坑号导入、互刷账号创建/管理命令已接入统一 Core 数据会话；SQLite 默认与自定义
  SQLite 路径仍兼容，明确 PostgreSQL URL 时不再回退到 SQLite，显式 SQLite URL 只做互刷表 bootstrap。
  相关目标测试在 PostgreSQL 16 `5 passed`，SQLite 模块/仓储测试 `16 passed, 1 skipped`。这只验证迁移机制和脚本，
  未复制任何生产数据、未切换配置或重启服务。
- 2026-12-06 导入内容校验补强：逐表导入后按主键顺序从 SQLite 与 PostgreSQL 分批读取记录，规范化
  SQLite/PG 的基础类型表示并计算 SHA-256 指纹；指纹不一致即在事务中止，不只依赖行数相等。流式读取选项
  限定在校验 SELECT 上，避免污染共享连接后续 INSERT 的游标模式。隔离 PostgreSQL 16 全量测试现为
  `582 passed`、无跳过，另有 2 条既有 Starlette/httpx 弃用警告；耗时 62.30 秒。迁移专项测试 `6 passed`。
  PostgreSQL 16 项目 schema 的 custom-format dump 已实测恢复到独立空库：50 张业务表、Alembic 版本、样例行及
  4 个触发器均保留。该验证未经过生产 COS 挂载或生产数据；本地临时测试容器已停止。本轮未切换生产配置或重启服务。
- 2026-12-06 切换源快照操作补齐：新增 `scripts/snapshot_sqlite_for_migration.py`，通过 SQLite Online Backup
  创建独立快照，目标文件必须不存在且以 `0600` 权限独占创建；创建后复用迁移预检执行 SQLite 完整性与外键校验，
  失败时仅清理本次创建的无效目标。快照生成、PG 导入和服务配置仍是分离步骤；切换窗口先停止所有写入者，
  再生成快照并执行导入，脚本本身不停止服务或改配置。
- 2026-12-06 同机 PostgreSQL 预生产演练：按用户决定，PostgreSQL 16.16 暂放应用同一台机器，服务只监听
  `127.0.0.1:5432`，未开放公网数据库端口。生产 SQLite 的权限受限一致性快照已导入 `sky_admin_migration_stage`；
  迁移工具逐表核对 50 张业务表、共 1,958,540 行、内容指纹和自增序列。对该副本执行 `alembic current` 得到
  `0002_reg_legacy_cols (head)`，`alembic check` 无 schema 漂移。隔离 API 烟测中的 `/api/ping`、
  `/api/system/version`、`/api/members?page=1&page_size=1` 和 `/api/clan/overview` 均返回 200。另使用本机
  PostgreSQL 16.16 客户端对该副本执行 custom-format `pg_dump`，恢复到独立临时空库；恢复结果有 50 张业务表、
  Alembic revision、996 个账号和 4 个非内建触发器，临时库与归档已清理。该演练未经过 COS 挂载。
- 2026-12-06 COS 恢复演练复核：隔离迁移库备份经真实 COSFS 挂载上传、SHA-256 校验、下载读取并恢复到
  独立空库；50 张表、1,958,540 行、4 个非内建触发器、29 个序列值和 Alembic/schema 检查一致。复核完成后
  已删除临时恢复数据库以回收空间，COS 演练归档继续保留。对当前 SQLite 与较早迁移副本做只读汇总比对时，
  50 张表中 46 张行数相同，差异仅出现在持续变化的同步队列/观测表；成员归属、报名月份、联赛战绩和队伍月度汇总
  一致。由于两端不是同一停写时点快照，此结果仅作合理性检查，不能代替切换窗口冻结写入后的最终对账。
- 2026-12-06 Scheduler PostgreSQL canary：对一个自有部落执行 `current_wars` 单次官方 API 读取，成功结果写入
  隔离迁移库；缓存已有记录路径暴露 SQLAlchemy `Row` 不能用字符串键下标访问的问题，已统一先转为普通映射并补有缓存命中
  回归测试。修复后本机隔离 PostgreSQL 全量测试为 `586 passed`、2 条既有 Starlette/httpx 弃用警告；此单次 canary
  不代表 Scheduler/Worker 周期运行已验收。
- 2026-12-06 生产健康检查发现：`sky-scheduler.service` 自动重启，累计状态显示 44 次重启，错误日志末端为
  SQLite schema bootstrap 中 `sqlite3.OperationalError: database is locked`；API 与 Sync Worker 当时为运行状态。
  仅完成只读诊断，未重启服务、未调整 SQLite 数据或生产配置。恢复 Scheduler 稳定是 PostgreSQL 切换的前置条件。
- 2026-12-06 SQLite 锁修复与复核：Scheduler schema bootstrap 增加有限退避重试；Sync Worker 主循环现在每轮关闭
  并重建运行会话，确保偶发遗留事务不会跨轮次持有 SQLite 锁。修复分别提交为 `cf5601b` 与
  `ba95055`；后者还为观测过期清理增加 `started_at` / `run_id` 索引，并将删除分为每批 250 条的短事务。
  调整前，Scheduler 启动后的观测清理长时间占用 SQLite 写锁；一次只读统计看到 6,917 条过期运行记录，关联事件表
  缺少外键索引。该清理最终完成，Scheduler 曾累计自动重启 98 次；之后受控重启 Worker，Worker 在无队列任务执行时
  成功加载会话轮换修复；API 保持运行，SQLite 可读，过期观测记录为 0、清理后的当前队列无 running 任务。
  新 schema 已由生产 Scheduler 的 SQLite bootstrap 创建并核实索引存在。隔离 PostgreSQL 全量测试 `590 passed`、
  2 条既有 Starlette/httpx 弃用警告，用时 59.93 秒；修复后的 Scheduler 于 15:58:49 恢复，至 16:00:51
  至少完成两轮 `sync_queue_plan` 成功与 Worker 心跳，systemd restart count 保持 0。数据库副本完成
  `alembic upgrade head` 到 `0003_observability_indexes`、`alembic check` 无漂移；`/api/ping`、
  `/api/system/version`、`/api/members?page=1&page_size=1`、`/api/clan/overview` 均返回 200。当前生产
  `DATABASE_URL` 未改，未切换 PostgreSQL；仍需更长周期观察及 PostgreSQL Scheduler/Worker 受控验收。
- 2026-12-06 迁移回归与启动烟测：完整 PostgreSQL 集成测试为 `586 passed`、2 条既有 Starlette/httpx 弃用警告，
  用时 58.78 秒。首次直接创建 API 实例时发现当前 FastAPI 0.141.1 已不提供 `add_event_handler`，导致新进程
  无法启动；应用资源释放已改用 FastAPI lifespan，并新增关闭时释放 Core Engine 的测试。另修复 6 处 PostgreSQL
  集成测试构造临时 schema URL 时覆盖 Unix socket 查询参数的问题，避免把 socket 连接误改成无密码 TCP 连接。
  本轮没有重启线上服务、修改生产 `DATABASE_URL` 或写生产 SQLite。
- 2026-12-06 PostgreSQL 切换链路回归：在一次性 PostgreSQL 16 容器完成全量测试 `585 passed`、无跳过，
  2 条既有 Starlette/httpx 弃用警告；耗时 64.04 秒。覆盖 API、Scheduler、Worker、迁移/还原相关集成和新增
  SQLite 迁移源快照测试。复测时修正两个 PostgreSQL 回填集成测试对 SQLAlchemy URL 使用脱敏字符串的问题，
  避免测试错误地把 `***` 当密码；不涉及业务代码行为。临时数据库已销毁，未连接生产库或修改生产配置。
- 2026-12-06 基础设施基线验证（历史记录）：临时 PostgreSQL 16 上曾通过全量测试 `536 passed`，
  覆盖空白隔离 schema 的 Alembic 升级、50 张业务表、45 个索引、4 个触发器、联盟部落上限
  约束，以及 `PlayerRepository` 的命名参数 upsert / 读取 / 历史分写入 / savepoint 回滚；升级后
  `compare_metadata` 无差异。该结果早于同步队列本轮改造，不能作为本轮全量测试结果。

## 目标访问模式

推荐采用 **SQLAlchemy Core 2.x + Alembic + psycopg 3**，不引入 ORM，也不写一套模仿 SQLite
DB-API 的 SQL 翻译层。

1. `shared/db` 提供统一数据库配置、Engine/连接生命周期、事务边界和数据库错误类型；应用层
   通过依赖注入取得 request/task-scoped `Connection` 或 Unit of Work，不直接读取文件路径，
   不持有 SQLite 全局连接。
2. Repository 持有数据库接口，不负责 `commit()`；一个业务写用例由服务层打开一个短事务并
   一次提交。任何外部 HTTP、COC、腾讯文档或耗时计算都必须在事务外完成。
3. 原始 SQL 改为带命名参数的 SQLAlchemy `text()`，例如 `:player_tag`；需要结果 ID 的
   INSERT 显式使用 `RETURNING id`。公共业务模块不得依赖驱动专属 `lastrowid`、异常类或
   行类型。
4. 数据库 schema 由 Alembic 版本迁移维护；服务启动只连接数据库，不隐式创建表或执行迁移。
   生产部署先显式运行 `alembic upgrade head`，再重启服务。
5. 支持迁移阶段的 SQLite 开发/测试和 PostgreSQL 集成测试，但两端必须执行同一业务查询及
   Repository 契约；不能靠只测 SQLite 证明 PostgreSQL 可用。

SQL 必须显式表达可移植语义：

- `INSERT OR IGNORE` 迁移为明确唯一冲突目标上的 `ON CONFLICT ... DO NOTHING`；
- `INSERT OR REPLACE` 逐处改为业务定义明确的 `ON CONFLICT ... DO UPDATE`，不保留 SQLite
  `REPLACE` 的“删除后重插”副作用；
- SQLite 的 `BEGIN IMMEDIATE` 改为短事务、唯一约束或 PostgreSQL 行锁。任务领取使用
  `FOR UPDATE SKIP LOCKED`，并保持领取操作原子；
- `sqlite_master`、`PRAGMA`、trigger DDL 和表重建均迁入 Alembic/PostgreSQL 对应实现，不能
  在领域查询里模拟 SQLite 元数据表；
- 初期将 JSON 和时间继续以文本语义迁移，避免同时改变 API 数据类型和时区规则。验证完成后，
  再另行评估 `JSONB`、原生时间列等类型优化。

## 实施阶段

### A. SQLite 稳定化与事务审计

- 已完成：Worker handler 不重复运行完整 schema 初始化。
- 继续确认事务是否短小、具备完整回滚；为锁冲突增加等待/重试时，只重放明确无外部副作用且
  完整幂等的数据库事务，不重放包含网络请求的业务处理器。
- 已完成同步队列事务入口收口：任务规划、领取、心跳、租约恢复、完成和失败操作均通过共享
  事务上下文执行；SQLite 写事务在开始时取得保留锁，减少延迟到读转写时才竞争。领取仍由
  SQLite 单写者锁保证互斥。
- 待完成：统一记录事务等待、锁冲突和失败类别，作为 SQLite 基线；迁移后保留通用数据库操作观测。

### B. 连接与 Unit of Work 接口

- 已完成第一步：API 文件库连接改为请求级生命周期，同一请求里的 `Database` 与
  `PlayerRepository` 共用该连接；schema bootstrap 只在进程首次触库时执行。此举消除了 API
  多请求共享单个 SQLite Connection 的情况，但 SQLite 文件仍只有一个并发写入者。
- 已完成 player 域的事务边界试点：由 `PlayerService` 显式依赖事务工厂，Repository 不再
  自行提交；批量状态更新在一个事务中完成，并覆盖提交与异常回滚测试。
- 已完成 CWL 报名写入边界：导入前在事务外完成标准化和 Tag 解析，在一个事务中删除并
  替换整月快照；编排最终的 `league_type`、`rank_order` 与 `team_info` 回写合并在一个事务。
  导入中途故障测试验证旧快照不会被部分写入覆盖。
- 已完成同步队列的事务依赖注入：Planner、联盟按需刷新、互刷资料刷新和 Worker 都从共享
  `Database` 注入事务上下文；队列 Repository 不再直接控制提交。SQLite 仍以写事务起始锁
  保证领取互斥，PostgreSQL 已使用 `FOR UPDATE SKIP LOCKED`，并通过真实 PG 两连接锁竞争测试
  验证领取者会跳过已锁定任务。Planner、刷新策略和套餐过期协调查询已采用命名绑定参数；
  Scheduler 与 Sync Worker 现通过 Core 会话调用这些兼容服务。Worker 主线程和每个执行线程使用独立会话，
  handlers 复用注入会话；一次性 PostgreSQL 测试已验证 Worker 任务领取、独立执行和完成收口。
- 已完成联盟套餐过期重整的事务边界试点：查询和批量降级由共享事务上下文包裹，测试验证
  嵌套调用失败时可以回滚外层工作，且不会被 SQLite connection context 提前提交。
- 历史阶段曾只收口互刷积分结算和超级管理员纠错操作的共享事务入口；该 SQLite-only 状态已由后续
  Core SQL 与 PostgreSQL 行锁适配取代，不能作为当前能力描述。
- 已完成互刷账号、部落、场次、COC 登记/结算、监控及超级管理员纠错操作的共享 SQL 与事务适配；
  对应 API 依赖 `CoreDatabaseSession`。场次级结算采用 PostgreSQL 行锁，写入主键使用 `RETURNING id`；
  互刷资料同步 API 也已接入 Core，并经共享队列 Planner/Repository 请求任务；Scheduler 的规划任务现注入
  Core 会话，Sync Worker 的任务领取、运行记录和 handler 执行现也使用 Core 会话。
- 已新增并验证 `CoreDatabase` / `CoreDatabaseSession`：连接 URL 工厂优先读取 `DATABASE_URL`，SQLite
  迁移期保留外键与忙等设置；SQLAlchemy Core 用命名参数和连接级事务，不翻译旧 SQL。Session 以
  请求/任务为生命周期，读后写提交 root transaction，嵌套业务事务使用 savepoint。当前 API 路由、
  Scheduler 和 Sync Worker 的运行入口已使用该接口；旧 `get_db()` / `get_repo()` 只作为迁移期兼容
  helper 留存，并没有被路由依赖。部分维护脚本仍使用旧 `Database`。
- 已完成主 HTTP、Scheduler、Sync Worker 及当前需要保留的 CLI 业务入口 Core 接入；领域服务/Repository
  通过统一注入连接与事务工厂执行命名参数 SQL。迁移期仍有 SQLite `Database` 兼容签名、SQLite-only
  运维工具与驱动异常兼容映射；这些不属于切库后生产请求路径，后续仅在移除兼容层时再清理。
- 已完成部分 CLI 迁移：报名导入、名单编排、COC 同步、账号查询/导出与公示发布可在显式
  PostgreSQL URL 下用 Core 会话；名单编排查询、队伍快照写入也使用命名参数和共享事务。默认模式
  仍按 CLI 配置选择：未配置 URL 时走 SQLite，`reset-db` 仍只支持 SQLite；这不影响线上 API、Scheduler 和 Worker 已切换到 PostgreSQL。
- 维护与回填脚本按切库后的使用要求分类：历史 CWL/普通战回填、填坑号导入、互刷账号管理及观测报告支持显式 PostgreSQL；`sync_farm_stats.py` 已成为委托 Scheduler 的单次兼容入口，旧 `--loop` 拒绝运行。
  `prepare_farm_system.py`、`migrate_alliance_m1.py`、`migrate_alliance_cwl.py`、`backfill_league_teams.py`、`backfill_league_results.sh`、`retire_legacy_results.py` 与 `retire_normal_war_legacy.py` 是 SQLite 工具，现会在发现 `DATABASE_URL` 时拒绝操作，防止默默访问旧文件；`audit_farm_system.py` 只有在传入显式 `--db-path` 时才允许检查离线 SQLite 文件。`archive_local_backups_to_cos.py` 仅归档既有 SQLite 备份，不是活动 PostgreSQL 的恢复方案。基线/元数据生成脚本仅用于开发期 SQLite schema 快照。
- `backup_to_cos.py` 已支持在 `DATABASE_URL` 指向 PostgreSQL 时以不含凭证的 libpq 环境参数调用 `pg_dump`，生成 custom-format `league.pgdump`，并用 `pg_restore --list` 验证归档，再由现有 COS 上传流程校验 SHA-256、最后写 manifest；SQLite 模式仍创建 Online Backup 快照。2026-12-06 已用生产 SQLite 快照导入的隔离 PostgreSQL 库，经真实 COSFS 挂载上传、远端校验及恢复到独立空库；50 张表、1,958,540 行、4 个非内建触发器、29 个序列值以及 Alembic head / schema 检查一致。演练备份保留在 `rebuild/sky-admin/pg-migration-rehearsal-20261206/`，恢复库已在核验后删除以回收空间；这并非生产 PostgreSQL 备份。托管方 PITR 可作为额外保护，但不能替代可恢复备份验证。自动告警接收渠道由用户后续提供；配置前人工核对切库后的备份结果。
- 生产切换已完成：最终停写快照、全库导入与对账、服务版本一致性和维护窗口检查均已通过。自动备份失败告警接收渠道仍待提供，但不是切换门槛；提供邮箱后可单独补齐告警并演练。SQLite-only 工具已增加目标保护，继续保持保护；未被路由使用的兼容 helper 可在独立维护任务中清理。
- 已完成 CLI 按命令作用域创建并关闭数据库会话；Scheduler 的 `sync_jobs` 控制面、运行观测、服务心跳及
  全部主库任务均使用调度器注入的 Core 会话。Sync Worker 的主线程/执行线程会话隔离、SQLite 锁退避和 handler
  注入也已完成；测试覆盖 SQLite/Core 会话事务边界、`cwl_assembly` 外部请求期间无数据库事务，以及 PostgreSQL
  Worker 的任务领取/执行/结算闭环。生产数据导入和 PostgreSQL 切换已完成；真实外部同步当前由三项服务的 systemd
  drop-in 启用，生产值与观测记录见文首及 §D。

### C. Schema 版本化和 SQL 可移植化

- 已建立 Alembic 环境与 PostgreSQL 初始 schema 基线：从全新 SQLite schema 反射生成静态
  revision，在 PostgreSQL 16 临时库中实测 `alembic upgrade head` 可创建 50 张表；抽测了部分
  唯一索引和联盟部落上限触发器。它固定当前结构，不代表旧版 SQLite 数据升级过程已经转换，
  也不代表应用现在可以连 PostgreSQL。
- 已完成第一步：canonical metadata 与 PostgreSQL 基线在 PostgreSQL 16 空白隔离 schema 上
  通过 Alembic 差异校验。Alembic 不会自动识别 PostgreSQL 函数/触发器；变更这些对象仍需
  显式迁移和集成测试。
- 已按领域完成 `player/coc_sync`、CWL/战绩、联盟与成员管理、互刷系统、同步队列/观测/运行身份的
  Core SQL 适配，并对关键 INSERT/UPSERT、自动 ID、部分索引、触发器、NULL/唯一约束及事务失败语义
  建立 PostgreSQL 集成测试。生产真实数据导入对账与关键 API 烟测已通过；PostgreSQL 兼容层之外的额外端点验收可作为后续日常质量工作，不影响本次切换完成。

### D. 最终生产切换验收（2026-12-06）

- PostgreSQL 16.16 运行于应用同一台机器，主库为 `sky_admin`，应用使用本机 Unix socket/peer 连接；数据库未开放公网连接。
  数据库 schema 为 Alembic `0003_observability_indexes (head)`，`alembic check` 无漂移。
- 在停写后创建权限为 `0600` 的 SQLite 一致性快照
  `/var/tmp/sky-admin-pg-migration.Up7aNJ/league.sqlite3`。快照通过 SQLite integrity/foreign-key 检查后导入；50 张业务表共
  1,948,304 行，逐表行数、SHA-256 内容指纹和自增序列校验通过。
- 切换相关两份 PostgreSQL 备份均已上传 COS 并通过 SHA-256 校验；第二份通过 `pg_restore --list` 检查。之前的隔离恢复演练
  还验证了完整恢复路径。备份失败告警邮箱尚未提供，之后单独配置，不影响本次切换结论。
- API、Scheduler、Sync Worker 已重启并登记同一运行版本 `v1.13.1`；版本端点为
  `healthy=true`、`consistent=true`。`/api/ping`、成员分页、部落概览只读烟测均为 HTTP 200。
- PostgreSQL 集成测试全量 `654 passed`，有 2 条既有 Starlette/httpx 弃用警告。Scheduler 切换后首轮 31 项成功、6 项按规则跳过、
  0 项失败。
- 切换后已启用生产 `sync_queue_plan` 与 Sync Worker，四类资源均配置为 live，`sync_shadow_plan` 未启用。19:25:55 CST 的最近一次
  Planner 运行成功：有效目标 50 个，本轮任务 22 个（live 22、shadow 0）；截至 19:26 CST，普通战 54 项、联赛 55 项已成功，另有
  1 项联赛任务运行中，切换后的 OperationalError 为 0。三项服务均 active、`NRestarts=0`。实际 COC 请求沿用既有业务刷新策略和限频；
  本次短时观察不代表长期稳定性已验证，后续按常规运维继续观察。
- **回滚边界**：PostgreSQL 已接受生产写入。旧 SQLite 库和迁移快照只用于审计/灾难恢复参考，不能直接把 `DATABASE_URL` 改回 SQLite，
  否则会丢失 PostgreSQL 切换后的写入。故障处理优先在 PostgreSQL 上前向修复，或从已验证的 PostgreSQL 备份恢复；回切 SQLite 前必须另行完成并验证增量反向同步与全量对账。

### D.1 切换前预生产验证与阶段快照（历史记录）

- PostgreSQL 托管暂定与应用同机；本机 PostgreSQL 16.16 仅监听 `127.0.0.1:5432`，没有开放公网数据库端口。
  `pg_dump`/`pg_restore` 16.16 已安装。2026-12-06 已通过真实 COSFS 挂载完成隔离库备份上传、下载读取和空库恢复；用户已确认清理磁盘，
  临时数据清理后根盘可用约 5.0 GB。正式候选库 `sky_admin` 已创建且当前为空，Alembic revision 为
  `0003_observability_indexes (head)`，50 张业务表已就绪；owner 是非超级用户 `ubuntu`，无服务器级建库/建角色权限。
  应用 Unix socket/peer 连接、四个 API 只读 smoke、`pg_dump` 归档结构校验及迁移工具 dry-run 均已在该候选库验证。
  PostgreSQL 最大连接数为 100；生产当前 2 个 API worker、Scheduler、Worker 的默认池理论上限约 60，仍保留 37 个非保留连接余量。
  候选连接仅由命令行临时覆盖，未写入 `.env`，服务也未切换。
- 已使用生产 SQLite 一致性快照在本机隔离迁移库完成一次 50 张表全量导入；工具核对源/目标逐表行数、内容
  SHA-256 和 serial 序列，SQLite 完整性/外键预检通过。Alembic revision 为 head 且无 schema 漂移；本机 custom-format
  dump 恢复到空库也已通过；真实 COS 恢复演练已通过。仍需依据该快照核对关键业务聚合。
- API 单进程只读烟测和本机隔离 PostgreSQL 全量测试（`590 passed`）均通过。真实 COS 恢复演练将 50 张业务表的行数及序列、触发器
  定义与源隔离库逐项比较，迁移副本 Alembic revision 为 `0003_observability_indexes (head)` 且 schema 无漂移。Scheduler/Worker 的 PostgreSQL 集成测试覆盖会话、
  领取/执行/结算等路径，但 Worker handler 使用 fake，没有访问外部服务；另已对一个部落单次运行 Scheduler `current_wars`
  canary。当前快照的临时全量迁移再次通过：50 张表、1,946,526 行逐表内容指纹一致，Alembic head 无漂移；导入临时库
  已清理。Scheduler 在空 PostgreSQL 库成功执行 `sync_queue_plan`，Worker 对空队列完成一次 PostgreSQL 启动/领取检查；
  这不覆盖真实数据上的完整业务周期，也没有触发外部 API。生产 SQLite Scheduler/Worker 现均 active，Scheduler restart count
  为 0；Worker 曾因 SQLite 锁累计重启 9 次，15:54:38 后心跳持续更新至 16:14，仍需更长时间观察，再安排有业务数据的
  PostgreSQL 受控周期与生产维护窗口。
- 另在含生产快照的迁移副本上执行 `sync_queue_plan`，50 个有效目标均以 shadow 方式成功规划（0 个 live 任务、未调用外部 API）。
  正式候选库 `sky_admin` 的空 schema 上，`/api/ping`、`/api/system/version`、`/api/members`、`/api/clan/overview` 均返回 200；
  对 `2026-12-05` SQLite 备份执行迁移 dry-run 时核实 50 张表、1,939,147 行与候选 schema 匹配，未写入数据。
  `pg_dump` 的 Unix socket 参数回归测试通过，且实际候选库归档 `pg_restore --list` 检查成功；这不是 COS 备份告警演练。
- 2026-12-06 PostgreSQL 专项集成测试现识别 loopback TCP 与明确的本地 Unix socket URL；此前 Unix socket URL 会被误判为非本地并跳过。
  在一次性 `skytest_pg_migration_verify` 数据库上，数据库 Core/API、SQLite→PG 导入、Worker、Scheduler、观测和历史回填等 68 项测试通过；
  随后 PostgreSQL 集成用例启用的完整测试集为 `591 passed`，无跳过，仅有 2 条既有 Starlette/httpx 弃用警告。测试使用随机 schema，
  Worker handler 使用 fake，没有调用 COC 或其他外部 API。该结果验证代码路径，不代表生产服务已运行在 PostgreSQL。
- 2026-12-06 16:29 CST 重新检查：根盘可用约 5.0 GB；候选 `sky_admin` 仍为空（约 10 MB schema），迁移副本约 934 MB。
  API、Scheduler、Worker 与备份 timer 均 active；API / Scheduler restart count 为 0，Worker 累计仍为 9，最近启动于 15:54:38，
  到本次检查持续运行约 34 分钟，尚不足以证明已长期稳定。当天 03:15 的 COS 备份在 03:16 成功退出，timer 已安排次日运行；但仓库/主机尚无备份失败通知接收渠道，且未发现本机 mail/sendmail 命令，告警仍未演练。
  磁盘余量已高于 COSFS 1 GB 保留底线，但最终停写迁移前仍须按快照、目标库与 WAL 峰值重新核算。
- 2026-12-06 17:08 CST 复核发现 Worker 在 15:46–15:54 的 9 次自动重启均由 SQLite 锁引起：启动恢复依次写入
  `sync_job_runs` 与 `sync_tasks` 时，`BEGIN IMMEDIATE` 超过 5 秒 busy timeout；旧逻辑最多尝试 6 次，之后退出并在 5 秒后由 systemd 重启，
  因而锁持续期间形成重启循环。当前 Worker 自 15:54:38 active，至 17:08 的错误日志没有新锁错误。为避免同类持续竞争再次触发重启风暴，
  `scripts/sync_worker.py` 改为锁错误持续重试，间隔从 1 秒指数增加并封顶 60 秒；其它错误仍直接失败。新增持续锁测试，Worker PostgreSQL 集成用例通过，
  隔离 `skytest_pg_migration_verify` 上全量测试 `592 passed`、仅有 2 条既有 Starlette/httpx 弃用警告。新代码尚未部署，未重启服务。
  候选 `sky_admin` 经当前本地 `ubuntu` peer 连接逐表精确计数，50 张业务表均为空，Alembic revision 为
  `0003_observability_indexes` 且 `alembic check` 无漂移；当日 COS 备份仍为 03:15 启动、03:16 成功退出。
- 2026-12-06 17:13 CST 在含真实迁移数据的 `sky_admin_migration_stage` 上做只读 API 预生产烟测：TestClient 临时使用本机 peer URL，
  `/api/ping`、`/api/system/version`、分页成员读取和部落概览均返回 200，概览含 11 个自有部落；Alembic 检查无 schema 漂移。
  请求仅为 GET，未写入迁移副本；测试用 PostgreSQL 数据库没有遗留临时 schema，正式候选空库的 50 张业务表精确行数仍全为 0。
- 2026-12-06 17:21 CST 完整复核 Worker 历史日志：系统日志在 12-05 08:24 曾报告 restart counter=24,200；后续不同启动周期又报告
  75（12-05 20:33）、13（12-06 08:12）和 9（12-06 15:54）。这些是不同周期的计数读数，不能相加当作总重启次数；历史错误日志包含
  SQLite 锁发生在旧版 schema bootstrap / 任务领取路径的记录，最近一轮则明确为 Worker 启动恢复写锁。最新修复已在 17:19:18 通过
  systemd 重启加载，登记版本为 `02851da`（包含 `e1eb5c6`），API 与 Scheduler 未重启。至 17:21 Worker active、NRestarts=0、退出码 0，
  错误日志仍停留在 15:54；队列短暂清空。新实例观察时间很短，仍需继续验证，不据此宣称锁问题已彻底消失。
- 2026-12-06 17:23 CST 复核当前 Worker 配置：`SYNC_QUEUE_WORKER_ENABLED=false`、`SYNC_QUEUE_LIVE_TYPES` 为空，service 仅执行运行身份/心跳待机；
  当前 SQLite 队列有 17 个 live pending、0 个 running。此次 worker 重启没有激活任何外部 COC 请求。PostgreSQL Worker 的领取、fake handler
  执行和结算闭环由隔离集成测试覆盖；若要验收真实外部同步周期，需要单独安排受控范围，不应为测试而在生产打开 Worker 开关。
- 切换时停止所有写入者，备份 SQLite，导入并校验 PostgreSQL，切换 `DATABASE_URL`，运行
  Alembic，启动服务并验证 API、调度、队列及业务数据。
- 回滚边界必须明确：PostgreSQL 接受生产写入后，不能直接切回旧 SQLite 而丢失新数据。应在
  验收通过前冻结写操作，或另行实现/验证反向同步；不能把保留旧库误称为无损回滚。

### E. 切换执行流程（已执行的操作清单）

以下步骤记录此次切换采用的安全顺序，也可作为以后迁移/重建环境的参考；它不是尚待执行的当前任务。首次恢复生产写入前完成了
go/no-go。当前没有 PG→SQLite 反向同步，因此 PostgreSQL 接受生产写入后，旧 SQLite 不再是可直接恢复的回滚点。

1. **切换前确认**：确认变更已提交且部署版本一致；全量 SQLite + PostgreSQL 集成测试通过；候选 `sky_admin` schema 在 Alembic head、
   业务表为空；备份 timer 最近成功且 COS 有可恢复归档；确认可用磁盘空间覆盖快照、PG 数据/WAL 峰值，并始终给 COSFS 留至少 1 GB。
   自动备份失败告警渠道暂不作为前置条件；切换期间应确认现有备份可用，并在恢复生产写入前验证首份 PostgreSQL 备份成功。若备份不完整或磁盘余量不足，则不进入维护窗口。
2. **冻结并留存源库**：停止 `sky-admin.service`、`sky-scheduler.service`、`sky-sync-worker.service`，确认无人工 CLI/导入脚本仍在写主库。
   使用 `scripts/snapshot_sqlite_for_migration.py` 生成权限为 `0600` 的独立快照，并保存到受限本地目录；快照不要放进 Git 或 COS FUSE 工作目录。
   快照自身必须通过 SQLite integrity 与 foreign-key 检查。例如：

   ```bash
   set -euo pipefail
   snapshot_dir=$(mktemp -d /var/tmp/sky-admin-pg-migration.XXXXXX)
   chmod 0700 "$snapshot_dir"
   venv/bin/python scripts/snapshot_sqlite_for_migration.py \
     --output "$snapshot_dir/league.sqlite3"
   ```

3. **导入候选库**：仅在命令进程临时指定 Unix socket URL，不提前修改生产 `.env`：

   ```bash
   export DATABASE_URL='postgresql+psycopg:///sky_admin?host=/var/run/postgresql'
   venv/bin/alembic upgrade head
   venv/bin/alembic check
   venv/bin/python scripts/migrate_sqlite_to_postgres.py \
     --source-sqlite "$snapshot_dir/league.sqlite3"
   venv/bin/python scripts/migrate_sqlite_to_postgres.py \
     --source-sqlite "$snapshot_dir/league.sqlite3" --apply --confirm-target sky_admin
   ```

   Dry-run 必须通过且目标仍为空后才可 `--apply`。导入器在单事务内校验 50 张表的行数/内容指纹并重置序列；失败即中止，
   不要改用非空库或跳过校验。随后对候选库执行 `alembic check`、外键/唯一约束检查、关键业务聚合和只读 API 烟测。
4. **go/no-go 与启动**：把 `.env` 的 `DATABASE_URL` 指向本机 PostgreSQL socket，确认权限仍是非超级用户且不把值输出到日志；
   再由负责人确认开始生产写入。启动 API，检查 `/api/ping`、版本、成员和部落概览等只读接口及服务日志；通过后再启动 Scheduler 和 Worker，
   核对运行记录/队列心跳、CWL/战争关键接口，并确认备份任务现在产出 PostgreSQL custom-format dump、远端 `manifest.json` 和校验值。
   记录切换时间、快照路径、源行数指纹、PostgreSQL revision、服务重启计数与首次备份结果，不记录凭证。
5. **故障处理边界**：首次生产服务启动前若验证失败，可保持服务停止，将 `.env` 恢复为 SQLite 并按顺序启动原服务；候选 PG 留作诊断，不覆盖源快照。
   PostgreSQL 一旦已有写入，不得直接把 URL 改回 SQLite。此后优先在 PG 上前向修复；只有先冻结所有写入并完成、验证了增量反向同步/对账，
   才可讨论回到 SQLite。没有这项能力时，发生严重故障应继续保持维护状态并制定 PG 恢复方案。

## 切换后的边界与后续事项

- 不以后台单写入队列替代 PostgreSQL 的事务与行级并发控制。
- 不做 SQLite/PG 双写，也不在 API 请求中同步迁移数据。
- 本次不改变前端；数据库后端切换完成后，小程序 API 契约保持不变。
- 不把生产数据库地址、口令或证书写入仓库；凭证只由部署环境注入。
- PostgreSQL 已是生产权威主库。禁止把旧 SQLite 快照当作无损回滚方案，或未经独立迁移计划把生产 `DATABASE_URL` 改回 SQLite。
- 后续待办：用户提供备份失败告警邮箱后配置并演练通知；持续核验 COS PostgreSQL 备份、Worker 失败/重试与外部 API 请求量。
  生产 live Worker 已启用；如果后续需回滚某类资源，按 `docs/15-scheduler.md` 与 `deploy/README.md` 同步修改三个服务的
  systemd drop-in，禁止只回切数据库 URL 或仅修改 `.env` 后误以为生产开关已生效。

## 验收条件

- SQLite / PostgreSQL 集成测试覆盖同一业务语义，关键事务并发与失败回滚测试通过；本轮 PostgreSQL 全量测试 `654 passed`。
- Alembic 从空 PostgreSQL 创建 schema，生产数据库位于 `0003_observability_indexes (head)` 且 `alembic check` 无漂移。
- API、Scheduler、Worker 的生产连接均经统一 Core 工厂；明确标注的 SQLite-only 工具和兼容入口继续 fail-fast/仅限 SQLite。
- 停写快照完整性与外键校验、逐表数据指纹/行数对账通过；生产健康、版本一致性、关键只读业务接口通过。
- Scheduler 切换后首轮执行 31 项成功、6 项按规则跳过、0 项失败；生产 Planner/Worker 已对接 PostgreSQL，并在切换后完成
  `current_war`、`cwl_live` live 任务执行，最新 Planner 为 22 个 live / 0 个 shadow。Worker、Scheduler 与 API 均 active 且重启计数为 0；
  切换后仅有约 11 分钟观察，仍需按常规运维持续观察队列延迟、失败/重试、数据库连接和 COC 请求量。
