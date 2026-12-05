# PostgreSQL 迁移计划

> 状态：迁移目标已确定，实施中。本文区分当前 SQLite 行为与目标架构；不能据此推断
> PostgreSQL 已部署或生产数据已迁移。最后核对：2026-12-05。

## 目标与边界

目标是将主业务库从 SQLite `data/league.db` 迁移到 PostgreSQL，并统一 API、Scheduler、
Sync Worker 和 CLI 的连接、事务及 schema 迁移入口。迁移应保留现有业务/API 语义，不改
联赛排序、COC 数据刷新策略或小程序页面。

第一阶段只针对 `league.db`。`modules/war_layout` 使用独立运行库，当前保持隔离；除非单独
确认，不把它并入主库或顺带改变其存储技术。

## 当前状态与耦合证据

- 主入口是 `shared/db/connection.py::Database`，直接创建 `sqlite3.Connection`，并在运行期执行
  大型 `_SCHEMA` 和 `_migrate()`。
- API 每个 Uvicorn 进程通过 `api_server/deps.py` 共享一个连接；Scheduler、Worker 与 CLI
  各自创建连接。领域模块和 API 路由大量直接使用 `db.conn.execute(...)`。
- 本轮对 `api_server/`、`modules/`、`scripts/`、`shared/` 的静态扫描约有 748 处直接连接
  SQL 调用。SQL 使用 SQLite `?` 参数风格，并有约 99 处 SQLite 专属语法或 schema/连接操作
  命中，包括 `INSERT OR IGNORE/REPLACE`、`lastrowid`、`BEGIN IMMEDIATE`、`PRAGMA` 和
  `sqlite_master`。这是文本扫描的粗略计数，重复、测试辅助和不同类别可能重叠。
- 多个业务模块将连接、行和异常注解为 `sqlite3.Connection`、`sqlite3.Row`、
  `sqlite3.IntegrityError`；因此仅换驱动或连接 URL 不足以完成迁移。
- schema 初始化已由 API/Scheduler 启动拥有；Worker 任务处理器不应再次执行 schema 初始化。
  2026-12-05 已删除 `sync_queue/handlers.py` 的重复初始化调用。
- `requirements.txt` 当前没有 SQLAlchemy、Alembic 或 PostgreSQL 驱动依赖；运行期 schema
  迁移仅由 `shared/db/connection.py` 管理。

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
- 统一记录事务等待、锁冲突和失败类别，作为 SQLite 基线；迁移后保留通用数据库操作观测。

### B. 连接与 Unit of Work 接口

- 将 `Database` 的 SQLite 文件路径职责替换为 `DATABASE_URL` 配置和数据库工厂。
- 定义连接、事务、错误和行映射契约；先保持业务行为不变，再以 `shared/db` 中 SQLite
  实现作为回归基准。
- API 改为请求级连接；Scheduler/Worker/CLI 按任务或用例创建连接与事务，避免进程级共享
  单连接隐式承载并发请求。

### C. Schema 版本化和 SQL 可移植化

- 建立 Alembic 基线迁移，生成 PostgreSQL schema；SQLite 现有 schema 与历史迁移必须先被
  固定为可复现的基线，不能直接把运行期 `_migrate()` 搬到 PostgreSQL 启动流程。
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

## 验收条件

- 同一 Repository/业务用例在 SQLite 与 PostgreSQL 集成测试中行为一致；关键事务并发与失败
  回滚测试通过。
- Alembic 可从空 PostgreSQL 创建完整 schema，也能按迁移版本查询和检查状态。
- API、Scheduler、Worker、CLI 均只通过统一数据库工厂连接；领域模块不再 import `sqlite3`。
- 生产切换完成后通过数据对账、外键与唯一约束检查、健康检查、关键业务接口和至少一个完整
  Scheduler 周期验收。
