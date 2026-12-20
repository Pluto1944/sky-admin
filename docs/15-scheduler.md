# 15 — 周期调度

> 生产常驻入口：`scripts/scheduler.py` 和 `scripts/sync_worker.py`，服务分别为
> `sky-scheduler.service` 和 `sky-sync-worker.service`。任务执行状态存入 `sync_jobs`；
> 常驻进程身份和心跳单独存入 `service_runtime`。
> 不要再增加独立 cron 或竞争性的常驻循环。

## 任务边界

| 任务 | 频率 / 窗口 | 主要写入 | 要点 |
|---|---|---|---|
| `current_wars` | 每 2 分钟检查，按战争状态限频 | `current_war_cache`、结束时 `war_history_cache` / `member_war_facts` | 最终普通战才归档；单部落失败保留上次成功快照 |
| `cwl_live` | 战斗日每 2 分钟；准备日按轮次限频 | `cwl_live_group_cache`、`cwl_live_war_cache` | 合并所有联盟已确认月度队伍并按 Tag 去重；第一轮准备日动态 30/2 分钟；后续准备日由上一轮结束触发 |
| `cwl_assembly` | 月初窗口每 5 分钟 | 名单 revision、集结核对 | 开赛或截止后冻结，不重绑已冻结 revision |
| `farm_stats` | 30 分钟 | `farm_stats` | API 只读缓存，不在请求内批量访问 COC |
| `farm_monitor` | 每 1 分钟检查到期批次 | `farm_round_monitors` | 仅当前互刷场次；默认每批 20 个，检测到战争后停拉，未确认项在开始搜战后 60 分钟内有限重试 |
| `coc_sync` | 6 小时 | `accounts`、部落资料 | COC 身份和当前归属权威同步 |
| `player_details` | 每天 | 账号详情/活动观察 | 只扫描 high/internal 套餐（及苍穹兼容配置）部落；免费独占部落不逐成员扫描 |
| `member_combat_stats` | 每天 | `member_war_facts` | 仅补齐旧档案的新版事实 |
| `capital_raid_status` | 每 10 分钟检查 | `capital_raid_status_cache` | 只重试尚未开启/失败部落，已开启后停拉；结束后收口最终状态 |
| `capital_member_stats` | 每 6 小时检查业务窗口 | 都城成员事实 | 周二至周三结果窗口内运行 |
| `clan_games_stats` | 每 6 小时检查业务窗口 | 竞赛快照 | 月末窗口内运行 |
| `cwl` | 每天，规则允许日期 | `league_results` | 只从本地完整 CWL 原始档案重建投影 |
| `sync_shadow_plan` | 默认关闭；启用后默认每 5 分钟 | `sync_interests`、`sync_targets`、影子 `sync_tasks` | 只读本地联盟配置和缓存；不访问外部 API、不写业务事实、不接管旧任务 |
| `sync_queue_plan` | 默认关闭；启用后默认每 1 分钟 | 同步需求、目标与 live/shadow 任务 | 按资源类型分阶段接管；Planner 本身不访问外部 API |
| `war_layout` | 北京时间每天 09:00；X/SocialData 或 `pbs.twimg.com` 图片请求出现临时网络/SSL 错误或 5xx 时每隔 1 小时重试，最多重试 3 次（首轮加重试共最多 4 轮） | 独立运行库、公众号草稿 | 同日重试共享采集批次：前几轮部分失败时暂存阵型，完整成功或最后一轮后合成一篇草稿；末轮仍有失败作者时跳过其缺失内容，用已成功或暂存阵型建稿；成功无新阵型、认证/余额/限流/配置错误不重试；默认仅草稿 |

## PostgreSQL 生产状态与 Core 接入

2026-12-06 已完成生产主库切换：API、Scheduler 与 Sync Worker 通过共享 Core 工厂访问本机 PostgreSQL 16.16，schema
由 Alembic 管理。生产运行版本、数据对账、备份及全量测试验收见 `docs/27-postgresql-migration.md`。Scheduler 的控制面
（`sync_jobs`、运行观测、服务心跳及 `--once/--list/--enable/--set-interval`）通过 `CoreDatabaseSession` 和显式短事务访问。

为逐项迁移后台任务，`current_wars`、`cwl_live`、`cwl_assembly`、`farm_stats`、`farm_monitor`、`coc_sync`、
`player_details`、`capital_raid_status`、`capital_member_stats`、`clan_games_stats`、`member_combat_stats`、
`sync_shadow_plan` 和 `sync_queue_plan` 均接收 Scheduler 注入的数据库会话；SQL/服务可运行于 SQLite `Database` 或
SQLAlchemy Core `CoreDatabaseSession`，任务不再自行另开业务库连接。`current_wars` 先在短只读事务中读取当前缓存，完成
COC 请求后再开启写事务；结束战争归档、逐成员事实投影和 45 场历史保留清理在同一写事务内完成。`cwl_live` 在短只读事务中
读取队伍和缓存，每次官方组/单场响应后单独提交缓存，全部网络请求结束后再统一更新完整性状态、联赛投影和赛季状态。
`player_details` 先选取成员和套餐权益，七天宽限期以 Python UTC 时间逻辑判断；`coc_sync` 也在短只读事务中读取临时对账所需的
联盟 Tag。都城突袭状态/成员统计把缓存读取、结果汇总和数据库写入拆开；`clan_games_stats` 预先读取成员与最近基准，逐玩家
COC 请求和快照写入分离。`cwl_assembly` 的腾讯文档/COC 读取也在事务外执行，按快照或单部落分别提交短事务。玩家/部落资料
通过 `PlayerService` 与共享事务入口写入，外部 COC 请求不包在数据库事务内。`war_layout` 使用独立运行库，不使用主库会话。

Scheduler 与 Sync Worker 现均通过 Core 引擎和任务级会话连接数据库；Worker 主线程与各执行线程会话相互隔离，PostgreSQL
领取任务使用队列仓储的行锁跳过语义。集成测试使用 fake handler，不会调用外部 COC API；生产 live handler 已另行启用，
当前开关与切换后观察结果见下文 M4 live 章节及 `docs/27-postgresql-migration.md`。历史普通战争与 CWL 回填、填坑号导入、
互刷账号运维和观测报告等按用途支持显式 PostgreSQL；SQLite schema 迁移、旧结果清理和旧格式回填工具仍是 SQLite 专用，
切换后不得用它们操作生产数据。

SQLite 保留给隔离测试、迁移前来源和明确标注的兼容/维护工具。Scheduler 与 Worker 的直接任务调用回退路径仍会拒绝
PostgreSQL、独立内存库或不同 SQLite 路径；正常常驻运行由服务注入统一 Core 会话，避免静默写入另一份 SQLite。

## 互刷部落监控

`farm_monitor` 不接管普通 `current_wars`，也不写 `current_war_cache`。它只针对互刷当前场次快照，
将官方战争是否可检测、对手和刷新时间写入 `farm_round_monitors`。页面请求只读该投影；手动刷新只调整
异常记录的 `next_check_at`，实际外部请求仍由调度器按批次执行。

## M4.0 影子规划

`sync_shadow_plan` 将有效 `alliance_clans` 映射为部落资料、成员列表和当前战争需求，并将当月已确认
的 `alliance_cwl_teams` 映射为 CWL 实时需求。多个联盟订阅相同 Tag 时，`sync_targets` 只保留一个
公共目标，并采用最高优先级和最短周期。免费版和普通会员保持低频计划；高级会员、内部版或历史 `paid` 部落的活跃战争采用实时
优先级。当前战争的 2/30 分钟状态规则和错误退避只用于生成对照计划，不改变旧调度器。

功能开关 `SYNC_QUEUE_SHADOW_ENABLED` 默认是 `false`，周期可用
`SYNC_QUEUE_SHADOW_INTERVAL_MINUTES` 调整。关闭时仅建表，不生成影子数据；手工验证可执行：

```bash
source scripts/load_env.sh
venv/bin/python scripts/scheduler.py --once sync_shadow_plan
venv/bin/python scripts/observability_report.py --hours 24
```

M4.0 没有注册真实任务执行器，`current_wars`、`cwl_live`、`coc_sync` 等仍由原调度路径唯一执行。
发生异常时保持影子任务关闭即可，不需要切换或回滚业务事实。

2026-10-11 生产已完成手工影子验收：111 条有效需求合并为 48 个全局目标，生成
48 个 `shadowed` 任务；相同状态立即再规划时新增 0 个任务。该过程没有产生
`sync_attempts` 或外部 API 请求，生产 `sync_shadow_plan` 仍保持 `enabled=0`。

## M4 live Planner 与 Worker

M4 完整链路使用 `sync_queue_plan` 将到期公共目标写为持久化任务，再由独立
`sky-sync-worker.service` 以有限并发执行。当前可切换的资源类型为 `clan_profile`、
`clan_members`、`current_war` 和 `cwl_live`。同一 Tag 被多个联盟订阅仍只生成一个目标和
一个到期任务。

```bash
SYNC_QUEUE_PLANNER_ENABLED=true
SYNC_QUEUE_WORKER_ENABLED=true
SYNC_QUEUE_LIVE_TYPES=clan_profile,clan_members,current_war,cwl_live
```

生产当前已通过 API、Scheduler、Sync Worker 三个 systemd 服务的 `m4.conf` drop-in 启用 Planner、Worker 和上述四类
live 资源；`sync_shadow_plan` 不启用。systemd `Environment` 优先于 `.env` 加载值。变更生产开关时，需同步修改三个服务的
drop-in、执行 `systemctl daemon-reload` 并重启三个服务，再检查 `/api/system/version` 和队列运行记录。2026-12-06 切换后
首次 Planner/Worker 观察通过；详细数据见 `docs/27-postgresql-migration.md`，短时通过不替代长期监控。

`SYNC_QUEUE_LIVE_TYPES` 既是切换顺序，也是回滚开关：只有列入的类型会生成 live 任务，对应
旧任务才会跳过。删除某个类型并同时重启 Scheduler/Worker 后，Planner 会取消该类型待执行
live 任务，旧路径恢复。不允许同时启用 `sync_shadow_plan`；它在检测到 live 类型时会拒绝
运行，避免意外将目标切回影子模式。

Worker 并发度默认为 3，最大限制为 8；任务使用租约、心跳、有上限重试和退避。Worker 重启时
会立即中断上一进程的运行尝试并释放租约；启动收口遇到短暂 SQLite 写锁时会退避重试，避免
systemd 每 5 秒反复拉起进程。Scheduler 重启只收口 Scheduler 自己的运行记录，不会误中断 Worker。
`cwl_live` 虽由队列每 2 分钟唤醒高质量目标，仍由现有单场状态策略
决定是否访问官方 API，不会因切换而重拉所有准备中战争。

任务领取是原子事务；领取阶段遇到 SQLite `database is locked` / `database table is locked`
时记录告警、本轮不领取，常驻模式按正常轮询间隔重试，不因此重启 Worker 或中断已有任务。
`--once` 模式若本轮未领取且没有在途任务则正常退出，需由调用方再次触发。
此保护仅覆盖领取事务，其他数据库错误及心跳、结算失败仍按原有错误路径处理；
持续写锁应排查长事务，不能把延后领取当作写锁根因已消除。

数据库 schema 由 API 首次连接与 Scheduler 进程启动时初始化；多个 API worker 与 Scheduler
并发启动时，通过数据库路径对应的本机 advisory lock 串行化初始化。联盟触发器仅在发现定义漂移时
替换，正常启动不再反复执行 DROP/CREATE。Scheduler 周期任务、Worker 及其资源处理器只使用已初始化的
共享 schema，不在每轮任务或每次 Worker 启动时重复执行完整迁移；新增 schema 仍须放在 `shared/db`
并随服务启动迁移。

2026-10-11 生产已按上述顺序完成四类接管和一次 `clan_profile` 回滚/再接管演练。
四类新旧目标均为 12/12，无 missing/extra；周期 Planner 和第二轮自动战斗日任务均已验收，
生产仍保留按资源类型回滚的 systemd 环境开关。

## M5 按需刷新套餐任务

免费版与普通会员部落由同一 Planner 映射为 `sync_tier=low`：资料和成员默认 24 小时；当前战争和 CWL 在没有活动
缓存时每 6 小时发现一次，发现准备日或战斗日后，把下一次低频任务直接排到开始/结束后约 2 分钟，
只确认生命周期与最终归档，不持续轮询中间比分。失败按 10、30、60 分钟退避。
首次订阅和手动刷新通过 API 插入 `interactive` live 任务，开放任务与冷却均按公共资源键共享；
`realtime` 始终高于 `interactive`，按需刷新积压不会插到高级会员或苍穹活跃战争之前。联盟配置月度 CWL 队伍后，
沿用 M3.1 月度目标并使用低频 CWL 策略。

互刷新部落验证复用同一 live 链路：管理员提交 Tag 时写入 24 小时有效的 `farm_clan_request`
临时需求，并为 `clan_profile` 提交 `interactive` 任务。该需求仅让 Worker 获取官方资料，不会自动
创建或绑定互刷部落；页面必须等缓存成功后再显式绑定。相同 Tag 继续按公共目标和冷却去重。

页面级手动刷新不按用户或成员关系建立独立任务：成员、浏览历史用户和有效分享访客都只提交同一个
`resource_type + resource_key`。页面进入、按钮点击和顶部下拉使用同一接口，分别记录触发来源；进入页面
只检查一次，不形成常驻自动请求。部落资料和成员使用 6 小时共享冷却；当前战争与付费策略一致，按无战争/
准备日/临近开战或战斗日使用 5/30/2 分钟；当前月份 CWL 默认 30 分钟，检测到进行中战斗日时为 2 分钟。
已有开放任务返回去重结果，冷却期内不创建任务。页面请求仍然只读缓存，Worker 才执行外部 API 调用。

每日 `player_details` 只选择 high/internal 套餐（以及迁移期苍穹固定配置）中的当前成员。只被免费版或普通会员
联盟订阅的部落不执行逐成员详情扫描；若同一 Tag 同时被高质量套餐订阅，则仍按最高质量采集一次。

## M8 人工会员权益与到期降级

`alliance_plan_grants` 记录人工开通的普通会员或高级会员开始和到期时间。Planner 每次聚合同步需求前幂等收口已经
超过 7 天宽限期的 `standard / premium` 权益：把权益标记为 `expired`，保留排序最前且不超过免费版上限的 3 个订阅部落作为 `low` 级兜底，其余
部落改为 `inactive`。该操作只改变联盟私有订阅和同步需求，不删除部落资料、成员、战争、CWL 或
其他公共事实。`player_details` 也显式排除已到期/撤销的付费权益，避免继续承担高成本逐玩家扫描。

读取联盟上下文时即使 Planner 尚未完成下一轮，已到期但仍在 7 天宽限期内的会员权益也会动态显示为
`grace`，并保持原同步等级；超过宽限期后才显示 `expired`、以 `low` 读取并等待 Planner 幂等收口数据库。
查询接口本身不修改数据库。续费后，平台先恢复权益，联盟管理再按需要重新启用此前进入非活跃状态的部落。

## 普通战归档

`current_wars` 先写当前缓存。只有确认普通战为完整 `war_ended` 后，才在同一事务：

1. 写或更新 `(clan_tag, war_key)` 的完整历史档案；
2. 物化所有成员的进攻和防守事实；
3. 清理该部落第 45 场以外的历史及其事实；
4. 标记 `history_sealed_at`。

网络错误、非最终状态或归档异常均不得触发清理。回填使用
`scripts/backfill_war_history.py`：默认 dry-run，只有所有启用部落通过校验后才可 `--apply`。
应用时所有部落的战争历史及成员事实在一个短事务中写入；数据库目标由 `DATABASE_URL` 决定。未配置时使用
项目 SQLite 并按迁移期规则初始化 schema；使用 PostgreSQL 时必须先应用 Alembic。执行前应备份实际目标库：
SQLite 使用项目一致性备份流程，PostgreSQL 使用已验证的 PostgreSQL 备份/恢复流程。

## CWL 原始档案和投影

`cwl_live` 将当月每队的分组目录和目录中每个 `war_tag` 独立保存。每个分组计算
`raw_status`：采集中、完整或已结束但缺档。只有完整分组会调用投影器重建
`league_results`；进行中的成绩不得进入该表。

同步目标由苍穹兼容 `league_teams` 与状态为 `active / frozen / complete` 的
`alliance_cwl_teams` 合并，按规范化 `clan_tag` 全局去重。同一支队伍被多个联盟配置时仍只有一次
官方分组和逐场请求。配置为 `draft` 的月份不进入调度；发现分组后调度器同步把联盟月份状态更新为
`frozen`，全部已发现分组完成后更新为 `complete`。

CWL 的第二轮至最后一轮准备日与上一轮战斗日重叠，因此调度器只对当前战斗日保持
2 分钟高频刷新。第一轮准备日平时每 30 分钟刷新，开战前 30 分钟提升到 2 分钟；
后续准备日首次入库后每 30 分钟兜底，并在上一轮任一战争新确认 `warEnded` 时立即刷新
下一轮。已经结束的 `war_tag` 永久停拉，单场请求失败不阻塞同组其余战争。

`cwl` 任务和 `scripts/fetch_cwl_data.py` 不访问第三方 API，也不直写成绩；它们只对本地完整档案
进行重建。历史补档使用 `scripts/backfill_cwl_live.py`，默认 dry-run，已有同月原始缓存时拒绝覆盖。
该脚本使用共享数据库会话；显式 PostgreSQL `DATABASE_URL` 时必须事先应用 Alembic，并在验证完成后
以一个事务写入完整原始档案与 `league_results` 投影。外部历史请求在数据库事务外进行。

## 运维

常驻 loop 启动时冻结 `VERSION`、Git commit、`git describe` 和已跟踪工作区状态，并以
`component=scheduler` 写入 `service_runtime`。主循环每轮以及每个任务执行后更新心跳；长任务运行期间
允许最多 15 分钟无新心跳。`--once` 和 `--list` 是临时命令，不覆盖常驻进程身份。

```bash
source scripts/load_env.sh
venv/bin/python scripts/scheduler.py --list
venv/bin/python scripts/scheduler.py --once current_wars
venv/bin/python scripts/scheduler.py --once capital_raid_status --force
systemctl status sky-scheduler.service
systemctl status sky-sync-worker.service
curl -fsS http://127.0.0.1:8000/api/system/version
```

生产不得手工启动第二个 scheduler 或带 `--reload` 的 uvicorn。代码或配置变更后以 systemd 重启，
并检查服务状态、`sync_jobs` 和真实 API 输出。外部 API 失败是可观测的任务失败，不得以空数据覆盖
已成功缓存。

## 可观测性

每次 `run_one` 都会在 `sync_job_runs` 保存一条逐轮记录，并把该轮内已接入观测的外部请求批量写入
`external_request_events`。当前覆盖 COC 官方 API、ClashKing、腾讯文档 MCP/OpenAPI，以及阵型任务的
SocialData、X、微信公众号和图片下载请求。记录内容仅包括来源、操作、资源键、结果分类、HTTP 状态、
耗时和异常类型，不保存 Token、请求头或响应正文。

外部请求观测采用进程内收集、任务结束后批量落库。创建、完成或清理观测记录失败时只输出警告，
不能改变业务任务的成功或失败状态。历史默认保留 30 天，由 `OBSERVABILITY_RETENTION_DAYS` 调整；
调度器每天清理一次过期运行记录及其请求明细，每批最多 250 条并各自提交短事务；`sync_job_runs.started_at`
和 `external_request_events.run_id` 有索引，避免过期选择及外键级联清理扫描全表。Scheduler 和 Worker 启动时只会收口各自上一进程
遗留的 `running` 记录；中断轮次不计为业务失败，也不会被误报为仍在运行。

只读诊断命令：

```bash
source scripts/load_env.sh
venv/bin/python scripts/observability_report.py --hours 24
venv/bin/python scripts/observability_report.py --hours 168 --json
```

报告包含任务运行次数、失败数、中断数、仍在运行数、外部请求量、429、成功率、平均/P95/最大耗时，
当前战争、部落资料、成员资料和当月 CWL 的数据新鲜度，以及 M4 需求、目标、任务、过期租约的聚合
计数。默认跟随 `DATABASE_URL`；SQLite 通过 `mode=ro` 打开，PostgreSQL 通过 Core 连接读取。该命令
不执行迁移或写入，也不输出同步资源 Tag。指定 `--db` 时仅适用于 SQLite，且不能与 `DATABASE_URL` 同时使用。
