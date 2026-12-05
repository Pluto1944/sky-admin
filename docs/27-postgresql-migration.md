# PostgreSQL 迁移计划

> 状态：迁移实施中。SQLAlchemy Core 连接层和 PostgreSQL 初始 schema 迁移已建立并经本地
> PostgreSQL 16 验证；API、Scheduler、Worker、CLI 仍使用旧 SQLite 数据库，生产数据未迁移。
> 最后核对：2026-12-06。

## 目标与边界

目标是将主业务库从 SQLite `data/league.db` 迁移到 PostgreSQL，并统一 API、Scheduler、
Sync Worker 和 CLI 的连接、事务及 schema 迁移入口。迁移应保留现有业务/API 语义，不改
联赛排序、COC 数据刷新策略或小程序页面。

第一阶段只针对 `league.db`。`modules/war_layout` 使用独立运行库，当前保持隔离；除非单独
确认，不把它并入主库或顺带改变其存储技术。

## 当前状态与耦合证据

- 主入口是 `shared/db/connection.py::Database`，直接创建 `sqlite3.Connection`，并在运行期执行
  大型 `_SCHEMA` 和 `_migrate()`。
- API 已在 `api_server/deps.py` 改为文件库请求级连接，并将 Repository 绑定到同一请求的
  `Database`；schema bootstrap 仍为每进程首次访问执行一次。`:memory:` 测试保留单连接。
  Scheduler、Worker 与 CLI 各自创建连接。领域模块和 API 路由仍大量直接使用
  `db.conn.execute(...)`。
- `modules/player` 已开始采用事务由服务层拥有：`Database.transaction()` 提供短事务上下文，
  `PlayerRepository` 不再自行提交，`PlayerService` 在单个写用例中统一提交或回滚。该契约
  也由 CWL 报名导入与编排复用：`RegistrationRepository` 不再自行提交；整月报名快照替换
  和最终编排回写各自使用显式事务。其他 Repository 的 `commit()` / `with conn` 仍待逐域迁移。
- `modules/sync_queue` 的 `SyncQueueRepository` 已改为命名参数 SQL，可由旧 SQLite 连接或
  SQLAlchemy Core Connection 执行；Planner、刷新策略和过期套餐权益协调路径也已改为可移植查询。
  PostgreSQL 的任务领取与到期目标规划使用 `FOR UPDATE SKIP LOCKED`，保留原子短事务语义。
  这只是数据层适配：`scripts/scheduler.py` 仍创建旧 SQLite `Database`，Worker handler 仍自行
  打开 SQLite 并调用使用旧数据库的同步业务路径，因此队列进程尚未切到 PostgreSQL。
- 联盟套餐过期重整已改为注入同一事务工厂，查询与降级写入在一个短事务中完成，不再用
  `with conn` 隐式提交；嵌套调用可作为 savepoint 参与外层回滚。
- 互刷登记与纠错操作（内部/外部匹配结算、管理员撤销/重开、整场取消）现通过共享
  `Database.transaction(write=True)` 完成事务边界；服务接收 `Database` 而不是自行执行
  `BEGIN IMMEDIATE`、`commit()` 或 `rollback()`。战争监控快照、错误记录、重试状态也使用共享
  事务入口，避免 SQLite Connection Context 在嵌套调用里提前提交外层工作。COC 网络请求保持在
  结算写事务之外。测试覆盖登记结算的异常回滚、与外层事务嵌套后的整体回滚，以及整场撤销
  中途失败时的原子性。
- 互刷账号、部落、场次、监控与同步审计写入也已改为通过共享 `Database.transaction()`，相关
  API、调度器与运维脚本改为向互刷服务/仓储传入 `Database`。当前仓储部分方法仍各自启动
  单个共享事务；跨仓储业务的 Unit of Work 边界及数据库无关行/错误类型仍需继续梳理。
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
  `DATABASE_URL`、连接池、按用例连接和可嵌套事务；未设置 `DATABASE_URL` 时只为迁移期测试
  回退到当前配置中的 SQLite 文件。它不提供 sqlite3 DB-API 兼容层，也尚未接入应用请求链路。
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
  不转换方言或模拟 DB-API；其余 Repository 尚未迁移。API/Scheduler/Worker/CLI 当前仍使用旧
  SQLite Database，因此该试点不代表应用运行路径已接入 PostgreSQL。
- `modules/player/member_stats.py` 的普通战逐成员事实 UPSERT、近战/CWL/都城/竞赛统计查询，及
  `modules/player/farm_management.py` 的填坑号 UPSERT、成员清退候选查询，现使用共享命名参数
  SQL 与普通行映射。它们能由 SQLite 或 SQLAlchemy Core Connection 执行，但 API 路由和同步脚本
  当前仍传入旧 SQLite 连接。
- `modules/coc_sync/cwl_projection.py::rebuild_league_results` 的月度战绩投影替换现使用共享命名
  参数 SQL，可直接接受 SQLAlchemy Core Connection；SQLite 投影测试与 PostgreSQL 初始 schema
  集成测试均验证了数据汇总、替换重建及唯一行语义。`scripts/fetch_cwl_data.py` 维护命令已改为
  同一个连接用例和事务入口：文件 SQLite 继续先以旧 `Database` bootstrap schema，再用
  `CoreDatabase` 执行业务事务；配置 PostgreSQL `DATABASE_URL` 时直接用 Core 连接（schema 需先由
  Alembic 部署）。Scheduler 与历史回填脚本仍使用旧 SQLite `Database`，所以这只是一个维护命令
  运行入口迁移，不是 CWL 调度或应用运行链路整体迁移。
- 服务运行身份（`service_runtime`）及调度任务观测（`sync_job_runs`、`external_request_events`）现
  使用共享命名参数 SQL、`RETURNING id` 和调用方注入的短事务工厂；SQLite 与 SQLAlchemy Core
  Connection 共用写入实现。Scheduler / Worker 的调用已传入事务工厂，但它们当前仍由旧 SQLite
  `Database` 持有连接；这一步只消除两个公共组件对 SQLite Connection/自动提交的耦合，不代表
  服务进程已经能通过 `DATABASE_URL` 切到 PostgreSQL。
- `modules/cwl_registration/RegistrationRepository` 现使用命名绑定参数、普通行映射和 `RETURNING id`，
  同一仓储读写可运行于旧 SQLite Connection 或 SQLAlchemy Core Connection；真实 PG 测试覆盖重复
  导入 UPSERT、空 `player_tag` 不清除既有真实 Tag、报名读取、最近报名月份及编排字段更新/清理。
  报名 Importer/Arranger 的整体服务装配与 API/Scheduler 运行入口仍由 SQLite `Database` 持有，尚未
  完成 PostgreSQL 运行时切换。
- PostgreSQL 数据层试点现覆盖 `PlayerRepository`、同步队列仓储/Planner/刷新策略查询、成员统计
  与填坑号访问，以及 CWL `league_results` 投影写入；
  同步队列通过行锁跳过已被另一 Worker 锁定的任务，未使用 SQLite `BEGIN IMMEDIATE` 伪造并发。
  它们仍由应用中的 SQLite API/Scheduler/Worker 入口持有，不能据此认定这些业务链路已支持生产
  PostgreSQL。
- 2026-12-06 最新验证：完整测试集在一次性 PostgreSQL 16 集成环境开启时 `538 passed`、无跳过，
  用时 38.67 秒。集成用例覆盖 Alembic 空库建表与 canonical metadata 对比、账号及成员统计、
  填坑号、CWL 报名仓储 UPSERT、投影与维护入口、套餐到期降级与审计、任务规划/并发领取，以及
  本轮新增的服务身份写入/心跳、任务运行记录 ID、批量外部请求事件、中断收口、历史清理及级联
  删除。本轮没有触碰生产库、生产配置或运行服务。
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
  实际 Scheduler/Worker 入口和其调用的 COC 业务服务仍使用旧 SQLite 数据库。
- 已完成联盟套餐过期重整的事务边界试点：查询和批量降级由共享事务上下文包裹，测试验证
  嵌套调用失败时可以回滚外层工作，且不会被 SQLite connection context 提前提交。
- 已完成互刷积分结算和超级管理员纠错操作的事务入口收口；Settlement 仍使用当前 SQLite
  数据库实现提供的 `write=True` 语义。PostgreSQL 的行锁和唯一冲突处理仍须在后续数据库适配
  中设计、实现并以真实 PG 并发测试验证。
- 已完成互刷账号、部落和场次写事务从 SQLite Connection Context 到共享 `Database` 入口的
  迁移；其余 Repository 的提交权边界、SQLite 类型、插入 ID 和 SQL 占位符仍需分域迁移。
- 已新增并验证 `CoreDatabase`：连接 URL 工厂优先读取 `DATABASE_URL`，SQLite 迁移期保留
  外键与忙等设置；SQLAlchemy Core 用命名参数和连接级事务，不翻译旧 SQL。它目前与旧
  `Database` 并存，尚未替换任何应用入口。
- 待完成：逐域把 Repository/服务改为 SQLAlchemy Core `Connection`、命名参数、SQLAlchemy
  行结果和统一错误类型；在此之前不能把 `CoreDatabase` 当作应用可切 PostgreSQL 的开关。
- 待完成：转换完成后再将 API、Scheduler、Worker、CLI 切到共享数据库工厂；保持每请求/任务
  的连接生命周期并由服务层控制事务。
- 待完成：Scheduler/Worker/CLI 按任务或用例创建连接与事务，避免进程级共享单连接隐式
  承载并发任务。

### C. Schema 版本化和 SQL 可移植化

- 已建立 Alembic 环境与 PostgreSQL 初始 schema 基线：从全新 SQLite schema 反射生成静态
  revision，在 PostgreSQL 16 临时库中实测 `alembic upgrade head` 可创建 50 张表；抽测了部分
  唯一索引和联盟部落上限触发器。它固定当前结构，不代表旧版 SQLite 数据升级过程已经转换，
  也不代表应用现在可以连 PostgreSQL。
- 已完成第一步：canonical metadata 与 PostgreSQL 基线在 PostgreSQL 16 空白隔离 schema 上
  通过 Alembic 差异校验。Alembic 不会自动识别 PostgreSQL 函数/触发器；变更这些对象仍需
  显式迁移和集成测试。
- 待完成：继续按清晰 Unit of Work 边界迁移 Repository/服务，并对 PostgreSQL 中的并发、约束、
  自动 ID、UPSERT 与事务失败语义做真实集成测试。
- 按领域分批改造并双后端测试：`player/coc_sync`、CWL/战绩、联盟与成员管理、互刷系统、
  同步队列/观测/运行身份，最后清理旧迁移脚本与 `sqlite3` 类型依赖。
- 所有 INSERT/UPSERT、自动 ID、部分索引、触发器、NULL/唯一约束及大小写/排序行为均须有
  明确 PostgreSQL 测试。

### D. 预生产验证与数据切换

- 确认 PostgreSQL 的托管方式、版本、网络访问、TLS、备份、容量和恢复演练；这些生产配置
  目前尚未提供，不能默认开放公网数据库端口。
- 从一致的 SQLite 备份导入；保留主键，按表验证行数、关键聚合、外键、唯一键和序列位置。
- 先在预生产环境运行 API、Scheduler、Worker 和全部目标测试，再安排生产维护窗口。
- 切换时停止所有写入者，备份 SQLite，导入并校验 PostgreSQL，切换 `DATABASE_URL`，运行
  Alembic，启动服务并验证 API、调度、队列及业务数据。
- 回滚边界必须明确：PostgreSQL 接受生产写入后，不能直接切回旧 SQLite 而丢失新数据。应在
  验收通过前冻结写操作，或另行实现/验证反向同步；不能把保留旧库误称为无损回滚。

## 当前不做的事

- 不以后台单写入队列替代 PostgreSQL 的事务与行级并发控制。
- 不在当前阶段做 SQLite/PG 双写，也不在 API 请求中同步迁移数据。
- 不改变前端；数据库后端切换完成后，小程序 API 契约保持不变。
- 不把生产数据库地址、口令或证书写入仓库；凭证只由部署环境注入。
- 不因本地 Alembic 基线已能建表就设置生产 `DATABASE_URL`、迁移真实数据或重启服务；当前
  应用请求、调度、Worker 与 CLI 的运行链路仍由旧 SQLite `Database` 驱动。

## 验收条件

- 同一 Repository/业务用例在 SQLite 与 PostgreSQL 集成测试中行为一致；关键事务并发与失败
  回滚测试通过。
- Alembic 可从空 PostgreSQL 创建完整 schema，也能按迁移版本查询和检查状态。
- API、Scheduler、Worker、CLI 均只通过统一数据库工厂连接；领域模块不再 import `sqlite3`。
- 生产切换完成后通过数据对账、外键与唯一约束检查、健康检查、关键业务接口和至少一个完整
  Scheduler 周期验收。
