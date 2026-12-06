# PostgreSQL 生产运维、备份与恢复

本文是生产数据服务的操作手册，覆盖日常诊断、COS 备份验证、新机器重建和故障回滚。业务表定义与数据重建规则见
[`02-database.md`](./02-database.md)；PostgreSQL 切换过程的历史记录见 [`27-postgresql-migration.md`](./27-postgresql-migration.md)。

## 1. 当前生产形态与安全边界

- 主库是同机 PostgreSQL 16（当前切换记录为 16.16），数据库名 `sky_admin`；API、Scheduler、Sync Worker 由三个独立 systemd 服务运行。
- 应用以 Linux `ubuntu` 用户通过本机 Unix socket/peer 连接 PostgreSQL 角色 `ubuntu`；该数据库角色不是超级用户。当前连接不使用数据库口令，peer 依赖 OS 用户身份，不能把连接串搬到另一台机器后就认为认证已恢复。
- 数据库不对公网开放。公网请求只到 Nginx；FastAPI 仅监听 `127.0.0.1:8000`。新机不应开放 PostgreSQL 的公网 5432 端口。
- 生产 `DATABASE_URL` 必须显式指向 PostgreSQL。若缺失，保留的兼容路径可能回到本地 SQLite 默认库，因此恢复 `.env` 并确认 `DATABASE_URL` 是启动任何应用服务的前置条件。
- `data/league.db` 是切换前的 SQLite 来源，不含 PostgreSQL 接受生产写入后的更新；禁止把它当作无损回滚库或直接改 URL 回切。
- 不要手工删除 PostgreSQL 数据目录、`pg_wal`、表文件或 COS 中的备份目录；不要在生产库上未经评估执行 `DROP DATABASE`、`alembic downgrade`、`pg_restore --clean` 或全库覆盖。

应用连接 URL 的本机 peer 形式如下。应用服务以 `ubuntu` 运行，因此空用户名映射到同名数据库角色：

```text
postgresql+psycopg:///sky_admin?host=/var/run/postgresql
```

实际部署 URL 存在 `.env` 中；不要把真实 `.env`、Token、COS 密钥、命令输出中的凭据写进 Git、工单或日志。

## 2. 每日备份与验证

### 备份内容与时序

`sky-admin-cos-backup.timer` 每天本机时间 03:15 运行 `scripts/backup_to_cos.py`。PostgreSQL 模式下，它：

1. 使用 `pg_dump --format=custom --no-owner --no-acl` 导出 `.env` 中 `DATABASE_URL` 指向的活动数据库；
2. 用 `pg_restore --list` 检查 dump 可读；
3. 可选快照独立的 `war_layout.db`，并生成 Git bundle、非敏感恢复资料包；
4. 将文件写入已挂载的 `/sky_coc/rebuild/sky-admin/<UTC 时间戳>/`，逐个核验 SHA-256，最后写 `manifest.json`。

缺少 `manifest.json` 的目录是不完整备份，不得用于恢复。COS 上传前，脚本确认 `/sky_coc` 确为活动 `fuse.cosfs` 挂载，避免 COSFS 挂载失败时误写到本机目录。
远端历史文件由 COS 生命周期策略管理；本机 `sky-admin-cos-archive.timer` 的 `--keep-local 0` 只清理已归档的旧 SQLite 静态备份，
不清理 PostgreSQL 数据目录，也不删除 COS 中的 PostgreSQL dump。

备份明确不包含 `.env`、Token、COS 凭据、`/etc` 下的 systemd drop-in、旧 TLS 私钥、`venv`、Node 依赖或构建产物。
脚本执行 SHA-256 完整性校验，但不在客户端加密 dump；需在 COS 侧核实静态加密、访问控制和生命周期配置。数据库 dump 含业务数据，
应限制 COS 访问并按数据保留政策配置生命周期。

因此每日备份本身不是整机镜像，不能单独无交互重建整台生产机。换机前还需要从安全来源准备 Secret、COSFS 认证、
新机基础安全配置，以及当前生产 systemd drop-in/任务开关等清单；不得把秘密补进 Git 或普通备份。

### 查看自动任务和手动补做

```bash
sudo systemctl list-timers --all | grep -E 'sky-admin-cos-(backup|archive)'
sudo systemctl status sky-admin-cos-backup.timer sky-admin-cos-archive.timer --no-pager
mountpoint -q /sky_coc && findmnt -n -o FSTYPE,TARGET -T /sky_coc
```

手动执行一次完整备份（会写 COS，不是 dry-run）：

```bash
sudo systemctl start sky-admin-cos-backup.service
sudo systemctl show sky-admin-cos-backup.service -p Result -p ExecMainStatus
sudo journalctl -u sky-admin-cos-backup.service --since today --no-pager
sudo tail -n 100 /var/log/sky-admin-cos-backup-error.log
```

成功后 `Result=success`、`ExecMainStatus=0`，且 COS 时间戳目录包含 `manifest.json`、`SHA256SUMS`、`league.pgdump` 和 `sky-admin.bundle`。
先用以下方式找到最近的完整目录，再针对所选目录校验。不要只根据 timer 显示“已运行”判断备份可恢复：

```bash
find /sky_coc/rebuild/sky-admin -mindepth 2 -maxdepth 2 \
  -type f -name manifest.json -printf '%T@ %h\n' | sort -nr | head -5

cd /sky_coc/rebuild/sky-admin/<已选UTC时间戳>
sha256sum -c SHA256SUMS
pg_restore --list league.pgdump >/dev/null
git -C /home/ubuntu/YANG/sky-admin bundle verify \
  /sky_coc/rebuild/sky-admin/<已选UTC时间戳>/sky-admin.bundle
```

每次备份若失败，先检查 PostgreSQL 连通性、`pg_dump`/`pg_restore` 版本、COSFS 挂载及磁盘余量；不要手动补造 `manifest.json`。
目前没有自动备份失败邮箱告警时，需要人工检查 timer、service 结果和 COS 最新完整时间戳。

### 完整性演练：隔离库恢复

`pg_restore --list` 只能证明归档目录可读，不能证明 dump 能完整恢复。定期在同机或隔离演练机恢复到新的、空的测试库，
绝不覆盖 `sky_admin`。以下命令假设以生产 Linux 用户 `ubuntu` 执行，并且本机 peer 认证已配置：

```bash
sudo -u postgres createdb --owner=ubuntu sky_admin_restore
sudo -iu ubuntu pg_restore --exit-on-error --no-owner --no-acl \
  --dbname=sky_admin_restore /secure/restore/league.pgdump
sudo -iu ubuntu psql -d sky_admin_restore -c \
  'SELECT current_database(), current_user'
sudo -iu ubuntu psql -d sky_admin_restore -c \
  'SELECT version_num FROM alembic_version'
sudo -iu ubuntu env \
  DATABASE_URL='postgresql+psycopg:///sky_admin_restore?host=/var/run/postgresql' \
  /home/ubuntu/YANG/sky-admin/venv/bin/alembic current
sudo -iu ubuntu env \
  DATABASE_URL='postgresql+psycopg:///sky_admin_restore?host=/var/run/postgresql' \
  /home/ubuntu/YANG/sky-admin/venv/bin/alembic check
```

再按业务选择关键记录和行数与 manifest/已知基准对账；恢复测试通过后才可清理这个精确命名的演练库：

```bash
sudo -u postgres dropdb --if-exists sky_admin_restore
```

如果校验失败，保留失败库供调查，不要继续执行 dropdb。生产 `sky_admin` 上不要复制这条清理命令并替换成生产库名。

## 3. PostgreSQL 与应用故障排查

按“服务进程 → socket/认证 → 数据库状态 → 应用版本/事务 → 外部依赖”的顺序收集只读证据，再决定是否重启。先不要重启所有服务或恢复旧 SQLite。

### 服务与数据库是否运行

```bash
sudo systemctl --no-pager --full status postgresql@16-main sky-admin sky-scheduler sky-sync-worker
sudo journalctl -u postgresql@16-main -n 150 --no-pager
sudo journalctl -u sky-admin -u sky-scheduler -u sky-sync-worker -n 150 --no-pager
sudo ss -lntp | grep -E ':(5432|8000)\b'
```

确认数据库就绪和应用身份（以 Linux `ubuntu` 用户执行；通过 Unix socket 连接时 `inet_server_addr()` 返回 `NULL` 是正常的）：

```bash
pg_isready -h /var/run/postgresql -U ubuntu -d sky_admin
psql -h /var/run/postgresql -U ubuntu -d sky_admin -X -c \
  'SELECT current_database(), current_user, inet_server_addr(), pg_postmaster_start_time()'
psql -h /var/run/postgresql -U ubuntu -d sky_admin -X -c \
  'SELECT version_num FROM alembic_version'
```

`FATAL: Peer authentication failed` 通常表示 Linux 执行用户与 PostgreSQL 用户不匹配，或 socket 的 `pg_hba.conf` 规则不符；
先确认运行身份和 `systemctl cat sky-admin`，不要为排错开放公网 TCP 或改成无密码 `trust`。`connection refused` 则检查服务状态、socket 路径和 PostgreSQL 日志。

### Schema、版本和服务启动

```bash
cd /home/ubuntu/YANG/sky-admin
sudo -iu ubuntu env \
  DATABASE_URL='postgresql+psycopg:///sky_admin?host=/var/run/postgresql' \
  /home/ubuntu/YANG/sky-admin/venv/bin/alembic current
sudo -iu ubuntu env \
  DATABASE_URL='postgresql+psycopg:///sky_admin?host=/var/run/postgresql' \
  /home/ubuntu/YANG/sky-admin/venv/bin/alembic check
curl --fail --show-error http://127.0.0.1:8000/api/ping
curl --fail --show-error http://127.0.0.1:8000/api/system/version
```

生产库 schema 只由 Alembic 管理。`alembic current` 落后、`alembic check` 有漂移或启动日志报告缺表时，先确认代码版本和部署记录，
准备并验证备份，再按发布变更执行 `alembic upgrade head`；不要为“让服务先起来”手工建表或直接 downgrade。
`/api/ping` 返回 200 只证明 API 可响应，不代表 Scheduler/Worker 或业务数据正常；版本一致性按 `deploy/README.md` 的
`verify_runtime_version.py` 流程检查。

### 锁等待、连接占满和慢事务

PostgreSQL 使用事务和行级锁；与 SQLite 的整库写锁不同。短暂锁等待可能是正常并发，不要仅凭一个等待就杀会话。查看当前数据库中的会话与阻塞 PID，
查询不包含 SQL 正文，避免把业务数据意外打印到终端：

应用连接池的新 PostgreSQL 会话由 `shared/db/core.py` 设置 `lock_timeout=3000ms`。达到上限后，PostgreSQL 通常返回 SQLSTATE `55P03`，
应用会让当前操作失败并记录到服务日志，不会把锁超时当作死锁自动重试；排查时应先确认阻塞事务及其持续时间。可在应用连接中检查实际设置：

```sql
SELECT name, setting, unit FROM pg_settings WHERE name = 'lock_timeout';
```

对 SQLSTATE `40P01`（deadlock detected），应用只在明确标记的、完整且没有外部副作用的数据库事务单元中，先回滚再最多重跑 2 次；
总尝试数最多 3 次，重试间隔为 50ms、100ms。每次重试会输出一条不含 SQL 或业务参数的 warning 日志。锁超时、序列化失败、连接错误和
不确定提交结果都不会复用这一重试策略。不要给包含 COC/腾讯文档/微信等网络调用或不可回滚副作用的整个操作添加死锁重试装饰器；
应只包住其本地数据库事务单元。以上运行参数在新建连接时生效；部署该代码后，需按发布流程重启相应应用进程，使连接池重新建立会话。

```bash
psql -h /var/run/postgresql -U ubuntu -d sky_admin -X -c \
  "SELECT pid, usename, application_name, state, wait_event_type, wait_event, \
          now() - xact_start AS transaction_age, pg_blocking_pids(pid) AS blocked_by \
     FROM pg_stat_activity \
    WHERE datname = current_database() AND pid <> pg_backend_pid() \
    ORDER BY xact_start NULLS LAST"
psql -h /var/run/postgresql -U ubuntu -d sky_admin -X -c \
  "SELECT datname, numbackends, deadlocks, stats_reset \
     FROM pg_stat_database WHERE datname = current_database()"
```

若阻塞持续，记录阻塞/被阻塞 PID、服务、开始时间和日志；先判断事务归属并让对应应用事务正常结束。只有明确确认会话异常、业务方同意中断时，
才由有权限的管理员评估 `pg_cancel_backend(pid)` 或 `pg_terminate_backend(pid)`；不得复制未经确认的 PID 执行终止命令。

### 磁盘、WAL 和备份挂载

```bash
df -h / /var/lib/postgresql
df -h /sky_coc
sudo du -sh /var/lib/postgresql/16/main
psql -h /var/run/postgresql -U ubuntu -d sky_admin -X -c \
  "SELECT pg_size_pretty(pg_database_size('sky_admin')) AS database_size"
mountpoint -q /sky_coc && findmnt -n -o FSTYPE,TARGET -T /sky_coc
```

磁盘接近满时先确认 PostgreSQL、系统日志、临时文件与备份增长来源；不要直接删除 `pg_wal` 或 PGDATA 文件，也不要把活动数据库迁到 COS FUSE。
COSFS 不可用时，备份脚本会拒绝写入，修复挂载后再执行一次备份并验证 manifest。

## 4. 换机器/灾难恢复流程

本流程适用于计划迁移或整机损坏。计划迁移需要一次短暂停写，避免新机只恢复到前一晚的状态；整机损坏时则只能恢复到最近一份完整 COS 数据库 dump，
备份间隔内的写入可能丢失。新机验收并切流前，应确保旧机不会与新机同时运行 Scheduler/Sync Worker。

### 4.1 旧机最后一次一致备份（计划迁移）

1. 记录当前部署提交和工作区状态：

   ```bash
   cd /home/ubuntu/YANG/sky-admin
   git status --short --branch
   git rev-parse HEAD
   ```

   备份的 Git bundle 只包含已提交 Git 对象，不会保存未提交工作区改动；待迁移代码必须先提交或另行安全保存。
2. 在维护窗口停止所有写入来源，包括 API、Scheduler、Sync Worker 和手工导入/维护脚本。数据库服务仍需运行以供 `pg_dump` 读取：

   ```bash
   sudo systemctl stop sky-sync-worker sky-scheduler sky-admin
   ```

3. 确认 `/sky_coc` 挂载有效后，运行每日同一备份服务生成最终 dump：

   ```bash
   mountpoint -q /sky_coc && findmnt -n -o FSTYPE -T /sky_coc
   sudo systemctl start sky-admin-cos-backup.service
   sudo systemctl show sky-admin-cos-backup.service -p Result -p ExecMainStatus
   ```

4. 验证最新时间戳目录有完整 `manifest.json`，对 `SHA256SUMS`、`pg_restore --list` 和 Git bundle 执行本手册第 2 节检查；记录 UTC 目录、
   `manifest.json` 的 `git_revision`、dump 时间和 Alembic revision。未成功就不切流。

只有在本次操作是备份演练、不是立即迁移时，且最终 dump 已验证，才能重新启动旧服务。实际迁移期间旧机写入服务继续保持停止。

### 4.2 新机基线和恢复材料

1. 创建干净 Ubuntu 主机和受限 `ubuntu` 用户，配置新 SSH 凭据与安全组；只暴露所需的 SSH、HTTP、HTTPS。发生过入侵的旧机不能作为信任源。
2. 安装基础工具和 PostgreSQL 16 server/client（保持主版本兼容）。Ubuntu 默认软件源若没有 PostgreSQL 16 包，只使用可信的 PostgreSQL 官方软件源：

   ```bash
   sudo apt update
   sudo apt install -y git python3 python3-pip python3-venv nginx certbot python3-certbot-nginx
   sudo apt install -y postgresql-16 postgresql-client-16
   sudo pg_lsclusters
   sudo systemctl enable --now postgresql@16-main
   ```

   确认服务运行、本机 socket 可用，PostgreSQL 不监听公网接口；不要复制旧机 PGDATA。若发行版实际创建的 cluster 名称不是 `16-main`，按 `pg_lsclusters` 输出使用对应单元。
3. 用 PostgreSQL 管理角色创建非超级用户应用角色和空数据库。新机上角色尚不存在时：

   ```bash
   sudo -u postgres createuser --no-createdb --no-createrole --no-superuser ubuntu
   sudo -u postgres createdb --owner=ubuntu sky_admin
   ```

   这为 peer 连接准备与当前生产一致的 Linux/数据库身份关系。确认角色和 `pg_hba.conf` 后再恢复数据；不要把应用角色提升成 superuser。
4. 从安全渠道恢复具备所需读权限的 COS 客户端/挂载。COS 凭据和基础 `sky-coc-cosfs.service` 不在 Git bundle 或每日备份中；
   `deploy/sky-coc-cosfs-backup.conf` 只是现有 COSFS unit 的磁盘余量 drop-in，不是完整 COSFS 安装/认证配置。新机必须按独立的腾讯云 COS 凭据保管与部署流程
   配置挂载后，才可读备份。恢复文件先下载到由 `ubuntu` 拥有、权限为 `0700` 的本地临时目录，确认 dump 可由该用户读取；不要直接从 COS FUSE 运行
   `pg_restore` 或把数据库目录放在挂载上。
5. 从同一个完整备份目录下载 `league.pgdump`、`sky-admin.bundle`、`SHA256SUMS`、`manifest.json` 和所需辅助文件；运行 `sha256sum -c`、
   `pg_restore --list`。若原 Git 仓库仍可用，可从该仓库运行 `git bundle verify <bundle>`；整机损坏时则由下一步 `git clone <bundle>` 验证并恢复 Git 对象。
   任何校验失败都停止恢复并选用较早的完整目录。
6. 用验证过的 Git bundle 恢复代码，并确认检出的提交与 manifest `git_revision` 一致：

   ```bash
   sudo install -d -o ubuntu -g ubuntu /home/ubuntu/YANG
   sudo -iu ubuntu git clone /secure/restore/sky-admin.bundle /home/ubuntu/YANG/sky-admin
   sudo -iu ubuntu git -C /home/ubuntu/YANG/sky-admin rev-parse HEAD
   ```

   依赖按新机系统和仓库依赖文件重建，不复制旧 `venv`、`node_modules`、缓存、数据库数据目录或系统二进制。

### 4.3 恢复数据库、配置和应用

1. 先创建 Python 虚拟环境并安装仓库依赖，再恢复空数据库。**恢复已有 dump 时不要先运行 `alembic upgrade head`**；schema 与 `alembic_version` 已在 dump 内：

   ```bash
   cd /home/ubuntu/YANG/sky-admin
   sudo -iu ubuntu python3 -m venv /home/ubuntu/YANG/sky-admin/venv
   sudo -iu ubuntu /home/ubuntu/YANG/sky-admin/venv/bin/pip install \
     -r /home/ubuntu/YANG/sky-admin/requirements.txt
   sudo -iu ubuntu pg_restore --exit-on-error --no-owner --no-acl \
     --host=/var/run/postgresql --username=ubuntu --dbname=sky_admin \
     /secure/restore/league.pgdump
   ```

2. 将 `sky_admin` 设置为应用所需的 PostgreSQL `DATABASE_URL`，并根据 `.env.example` 与各模块正式文档重新签发/配置外部服务凭据；
   `.env` 权限为 `0600`、所有者 `ubuntu`。若没有这个 URL，应用兼容路径可能连接本机 SQLite。不要复制旧服务器明文 `.env`；安全事件时必须轮换所有 Secret。
3. 根据当前生产运行清单恢复必要的 systemd drop-in 和环境开关。每日 COS 备份不包含 `/etc/systemd/system/`；仓库模板只有 unit 基础定义，
   不足以单独还原线上资源类型开关、COSFS 凭据或所有自定义覆盖。生产 M4 开关按 [`15-scheduler.md`](./15-scheduler.md) 和
   [`deploy/README.md`](../deploy/README.md) 核对；迁移前从旧机审阅 `systemctl cat` 的实际配置并形成去密钥的清单。不要把包含明文 Secret 的配置原样复制或归档。
   在确认新机将接管任务前，不启用可能与旧机重复的 Scheduler/Worker 写入。
4. 安装三个 systemd unit 模板并 reload，但保持应用服务停止，待数据库和 `.env` 验证后再启动：

   ```bash
   cd /home/ubuntu/YANG/sky-admin
   sudo install -m 0644 deploy/sky-admin.service deploy/sky-scheduler.service \
     deploy/sky-sync-worker.service /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable sky-admin sky-scheduler sky-sync-worker
   ```

   `deploy/deploy.sh` 会直接启动三个应用服务，并不安装/恢复 PostgreSQL、COSFS 或秘密配置，所以新机恢复期间不要先运行它。
5. 对已恢复数据库执行只读检查：

   ```bash
   sudo -iu ubuntu env \
     DATABASE_URL='postgresql+psycopg:///sky_admin?host=/var/run/postgresql' \
     /home/ubuntu/YANG/sky-admin/venv/bin/alembic current
   sudo -iu ubuntu env \
     DATABASE_URL='postgresql+psycopg:///sky_admin?host=/var/run/postgresql' \
     /home/ubuntu/YANG/sky-admin/venv/bin/alembic check
   sudo -iu ubuntu psql -d sky_admin -c \
     'SELECT current_database(), current_user'
   sudo -iu ubuntu psql -d sky_admin -c \
     'SELECT version_num FROM alembic_version'
   ```

   另外核对 `manifest.json` 的 Git commit、数据库引擎、备份时间，并抽查账号、联赛、部落、同步队列等关键业务数据。只有版本与数据对齐后才继续。
6. 如果新机已按上文恢复 COSFS unit 与凭据，安装仓库中的每日 PostgreSQL 备份 unit/timer，先启用 timer；它要求 `/sky_coc` 已是有效的 `fuse.cosfs` 挂载：

   ```bash
   cd /home/ubuntu/YANG/sky-admin
   sudo install -m 0644 deploy/sky-admin-cos-backup.service deploy/sky-admin-cos-backup.timer \
     /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable sky-admin-cos-backup.timer
   ```

   `sky-admin-cos-archive.timer` 仅归档旧 SQLite 静态备份，不是 PostgreSQL dump 的保留任务；如新机没有这些遗留文件，无需启用它。
7. 在 DNS 切换前，先只通过 `127.0.0.1:8000` 验证 API；若需验证 Nginx，可暂用隔离的 HTTP-only 测试配置。仓库正式 `deploy/nginx.conf`
   引用了 `/etc/letsencrypt/live/api.skycoc.cc/` 下的证书文件，证书尚未签发时不能直接启用或通过 `nginx -t`。计划切换时先安排 DNS/ACME
   验证窗口，确认新机域名证书已重新签发后再安装正式 Nginx 模板、执行 `nginx -t` 并 reload；不复制旧 `/etc/letsencrypt` 私钥。
8. 计划迁移时确认旧机的 API、Scheduler、Worker 已停；然后在新机依次启动 API 并进行只读接口验收，再启动 Scheduler/Worker 并验证 `/api/system/version`、
   服务心跳、调度状态和队列结果。检查 PostgreSQL 备份 timer 后做一次完整备份并验证新 manifest。整机灾难恢复时，也先做这些验收再开放外部流量。
9. 本机验收通过后再切换 DNS/流量，观察至少一个完整调度周期。计划迁移保留旧机但保持写服务停止，直到新机稳定、最近一份 COS 备份成功且回滚窗口结束。

迁移前端/微信 CI 是独立步骤，CI 私钥、直连 IP 白名单和公众平台配置同样不包含在 DB dump 中；按部署手册单独恢复。它们不应成为启动数据库服务的前置条件。

## 5. 故障回滚与数据丢失边界

先区分两种操作：代码版本回退通常不需要恢复数据库；数据库恢复会以备份时间点替代/分流数据，可能丢失备份后的提交。

### 代码回滚

1. 记录当前 Git commit、API/Scheduler/Worker 版本、Alembic revision、故障时间和最近成功备份；不要先覆盖工作区。
2. 确认上一版本仍兼容当前 schema。若兼容，在维护窗口用经过验证的 Git commit/tag 部署上一版本，让三个应用组件使用同一代码版本，再按 `verify_runtime_version.py` 验收。
3. 若新版本已应用向前 schema 迁移，不得假设旧代码可以直接使用新 schema；先评估迁移的向后兼容性。不要把“回滚代码”与 `alembic downgrade` 绑定执行。

具体发布回滚遵循 [`26-release-rules.md`](./26-release-rules.md)。

### 恢复 PostgreSQL 数据

1. 进入维护状态并停止所有会写库的来源（API、Scheduler、Sync Worker、手工 CLI）。保留现有 PostgreSQL 数据目录，不要边写边恢复。
2. 先对当前故障库另做一次可追查的 COS dump；再把候选历史 dump 恢复到**新的空数据库**，运行 SHA 校验、`pg_restore --list`、Alembic/schema 检查和业务对账。
3. 计算恢复点到现在的时间差和期间写入范围。恢复到旧 dump 意味着丢失该时间点以后的数据；逐笔交易等业务不允许默认忽略此损失。
4. 经负责人确认损失范围后，把 `.env` 的 `DATABASE_URL` 切到已验证的新库，再按第 4.3 节顺序启动服务并 smoke test。旧库保留为取证/比较用途，直到新库稳定且数据对账完成。
5. `pg_restore` 不会自动复制登录角色、OS 用户、`.env`、外部 API 状态或 `/etc` 下的 unit drop-in；这些必须单独恢复和验收。

每日数据库备份的目标恢复点通常是最近一份完整 03:15 快照，存在近 24 小时左右的 RPO 窗口（实际依照最近成功时间）；计划切机需要停写后另做最终备份缩小窗口。
在 PostgreSQL 已接受新写入后，不得直接把 `DATABASE_URL` 改回旧 SQLite。当前没有 PG→SQLite 增量反向同步；如需跨库切回，必须独立设计、冻结写入并完成增量同步与全量对账，
否则应留在 PostgreSQL 上前向修复，或经损失审批从验证过的 PostgreSQL dump 恢复。
