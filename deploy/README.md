# Sky Admin 部署与运维文档

> 域名: `api.skycoc.cc` | 服务器: 腾讯云轻量 Ubuntu 22.04

---

## 一、架构总览（一句话版）

```
小程序 → https://api.skycoc.cc → Nginx(:443) → FastAPI(:8000) → PostgreSQL 16 (`sky_admin`)
```

> 备案已通过，当前正式入口为 `https://api.skycoc.cc`。IP 直连方案仅作为历史应急方案保留在「三·五」。

- **Nginx**：公网入口，处理 HTTPS，转发请求到 FastAPI
- **FastAPI**：Python 后端，只监听 127.0.0.1:8000（不直接对外）
- **systemd**：守护 FastAPI、周期调度器和 M4 同步 Worker，挂了自动重启，开机自启
- **certbot**：自动管理 SSL 证书，到期自动续期

---

## 二、前置条件

- 腾讯云轻量服务器 Ubuntu 22.04
- 安全组开放端口：**22**（SSH）、**80**（HTTP）、**443**（HTTPS）、ICMP（Ping）
- 域名 DNS 已添加 A 记录：`api.skycoc.cc → 服务器公网 IP`
- 代码在服务器上：`/home/ubuntu/YANG/sky-admin/`

---

## 三、首次部署与新机恢复

当前生产主库是同机 PostgreSQL 16（数据库 `sky_admin`），不是 SQLite。`deploy/deploy.sh` 只负责应用依赖、Nginx、
三个应用 systemd unit 和证书的基础安装；它**不会**安装/初始化 PostgreSQL、恢复数据库、恢复 `.env`、设置 COSFS
凭据或重建 `/etc/systemd/system/*` 下的生产 drop-in，而且会启动 API、Scheduler 和 Worker。不得把它单独当成完整的新机恢复流程，
也不要在旧机器仍运行写入服务时直接启动新机器的 Scheduler/Worker。

新机恢复、COS 备份读取、PostgreSQL 初始化/恢复、服务验收、DNS 切换和数据回滚的受控步骤统一见
[`docs/28-postgresql-operations.md`](../docs/28-postgresql-operations.md)。数据库语义和数据所有权见
[`docs/02-database.md`](../docs/02-database.md)。在恢复并验证数据库、设置好 `.env` 的 PostgreSQL `DATABASE_URL` 之前，
不要启动应用服务：缺少该配置时，兼容路径可能选择本地 SQLite 默认库。

---

## 三·五、备案过渡期（IP 直连方案，历史）

> 适用场景：小程序/域名备案尚未通过，暂时无法用 `api.skycoc.cc` 域名访问。

### 背景

备案通过前，小程序无法通过域名 `api.skycoc.cc` 访问后端，因此临时采用 **IP 直连 + HTTPS** 方案：

```
小程序/前端 → https://115.159.64.19 → Nginx(:443) → FastAPI(:8000) → SQLite
```

### 历史说明（截至 2026-09-12）

- **当时对外入口**：`https://115.159.64.19`（Nginx 监听 443，带 SSL 证书）
- **当时 Nginx 配置**：使用仓库中的 `deploy/nginx-ip.conf`，反代到 `127.0.0.1:8000`
- **FastAPI**：正常由 systemd 托管，监听 `127.0.0.1:8000`（不直接对外）
- **当时 HTTPS 证书**：使用 Let's Encrypt 的短期 IP 证书
  （`/etc/letsencrypt/live/115.159.64.19/`），有效期约 6 天，必须保持自动续期正常

### IP 直连 server 块（临时）

```nginx
server {
    listen 443 ssl http2 default_server;
    server_name 115.159.64.19;

    ssl_certificate     /etc/letsencrypt/live/115.159.64.19/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/115.159.64.19/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto https;
    }
}
```

### 重要提醒

1. **FastAPI 只监听 `127.0.0.1:8000`，外网无法直接访问 8000 端口**。小程序/前端必须通过 `https://115.159.64.19` 走 Nginx 反代，不要配 `http://IP:8000`。
2. **不要手动用 `uvicorn --reload` 起进程**。历史上曾因手动起的 `0.0.0.0:8000 --reload` 进程占用端口，导致 systemd 的 `sky-admin` 服务崩溃循环（重启 11 万+ 次）。开发调试需先 `sudo systemctl stop sky-admin`，且结束后用 systemd 恢复托管。
3. **当前已切回域名**：生产 Nginx 使用 `deploy/nginx.conf`，小程序 API 地址为 `https://api.skycoc.cc`。
4. **IP 证书必须自动续期**：IP 证书需要 Certbot 5.4 或更高版本，并使用
   `shortlived` profile；续期后必须 reload Nginx。用 `sudo certbot renew --dry-run`
   定期验证续期链路。

### 验证命令

```bash
# 直连本机 FastAPI
curl http://127.0.0.1:8000/api/ping

# 历史过渡期验证命令（当前生产入口请使用域名）
curl https://115.159.64.19/api/ping
```

---

## 四、运维命令速查

### 1. sky-admin 服务管理（FastAPI 后端）

```bash
# 查看服务状态（是否在运行、运行了多久）
sudo systemctl status sky-admin

# 停止服务
sudo systemctl stop sky-admin

# 启动服务
sudo systemctl start sky-admin

# 重启服务（修改代码后执行这个）
sudo systemctl restart sky-admin

# 开机自启（已配置，不用管）
sudo systemctl enable sky-admin
```

### 2. sky-scheduler 服务管理（周期数据刷新调度器）

```bash
# 查看调度器状态
sudo systemctl status sky-scheduler

# 停止 / 启动 / 重启（修改代码后重启）
sudo systemctl stop sky-scheduler
sudo systemctl start sky-scheduler
sudo systemctl restart sky-scheduler

# 开机自启
sudo systemctl enable sky-scheduler
```

### 2.1 sky-sync-worker 服务管理（M4 全局去重同步）

```bash
sudo systemctl status sky-sync-worker
sudo systemctl restart sky-sync-worker
sudo systemctl enable sky-sync-worker
sudo tail -f /var/log/sky-sync-worker.log
sudo tail -f /var/log/sky-sync-worker-error.log
```

生产当前已通过 API、Scheduler、Worker 三个 systemd 服务的 `m4.conf` drop-in 启用
`sync_queue_plan`、Worker 与四类 live 资源：
`clan_profile,clan_members,current_war,cwl_live`。systemd `Environment` 优先于 `.env` 加载值；生产变更必须将三个服务
drop-in 的开关保持一致，修改后执行 `systemctl daemon-reload` 并重启三个服务。回滚某类时，从三个服务的 live 类型列表中
同时删除该类型并重启，Planner 才会取消该类待执行 live 任务、恢复旧调度路径。不要同时启用 `sync_shadow_plan`。
其它新部署环境若未在 systemd 中显式设置这些键，才由 `.env` 提供开关值。

调度器统一管理 **7 类周期任务**，状态落 `sync_jobs` 表（设计详见 `docs/15-scheduler.md`）：

| job_id | 说明 | 频率 |
|--------|------|------|
| `current_wars` | 全部自有部落当前战争缓存 | 每 2 分钟检查；战斗日 2 分钟、准备日 30 分钟（临近开战 2 分钟）、无战争/已结束 5 分钟、CWL 跳转 30 分钟 |
| `cwl_live` | 当月 CWL 联赛组与逐场战争缓存 | 联赛活跃期每 2 分钟；已结束增量跳过 |
| `farm_stats` | 互刷部落统计 | 每 30 分钟 |
| `coc_sync` | COC 玩家档案 | 每 6 小时 |
| `current_wars` | 当前普通战同步；结束时归档历史 | 每 2 分钟检查（按状态限频） |
| `cwl` | CWL 联赛战绩 | 每天触发，仅 12 号真正拉取 |
| `war_layout` | 公众号阵型更新 | 每天北京时间 09:00；`WAR_LAYOUT_ENABLED=true` 时创建草稿，另有群发权限时才启用 `WAR_LAYOUT_AUTO_MASS_SEND` |

任务本身的状态管理（查看/手动触发/启停单个任务）用 CLI，无需动 systemd：

```bash
cd /home/ubuntu/YANG/sky-admin
venv/bin/python scripts/scheduler.py --list                       # 查看任务状态
venv/bin/python scripts/scheduler.py --once current_wars          # 手动刷新当前部落战缓存
venv/bin/python scripts/scheduler.py --once cwl_live --force      # 强制刷新当月 CWL 实时缓存
venv/bin/python scripts/scheduler.py --set-interval current_wars 2 # 既有环境调整为每 2 分钟
venv/bin/python scripts/scheduler.py --once farm_stats            # 手动触发某任务
venv/bin/python scripts/scheduler.py --once all                   # 手动触发全部任务
venv/bin/python scripts/scheduler.py --once cwl --force           # 强制拉当月 CWL（跳过 12 号判断）
venv/bin/python scripts/scheduler.py --disable current_wars       # 停用某任务
venv/bin/python scripts/scheduler.py --enable farm_stats          # 启用某任务
venv/bin/python scripts/scheduler.py --set-interval farm_stats 60 # 调整频率（分钟）
```

CLI 参数说明：

| 参数 | 说明 |
|------|------|
| （无参数） | loop 常驻模式（生产，由 systemd 守护，勿手动再起） |
| `--once <job_id\|all>` | 单次执行（不进入常驻循环），调试/补数据用 |
| `--force` | 搭配 `--once` 使用；`cwl` 跳过 12 号判断，`cwl_live` 跳过 1～12 日窗口判断 |
| `--list` | 打印 `sync_jobs` 表全部任务状态（含 `last_error` 报错原因） |
| `--enable` / `--disable` | 切换任务启用状态 |
| `--set-interval <分钟>` | 调整任务刷新间隔 |

### 3. 查看日志

**sky-admin（FastAPI 后端）：**

```bash
# 【最常用】实时查看 FastAPI 日志（Ctrl+C 退出）
sudo journalctl -u sky-admin -f

# 查看最近 50 行日志
sudo journalctl -u sky-admin -n 50 --no-pager

# 查看应用写入的日志
sudo tail -f /var/log/sky-admin.log
sudo tail -f /var/log/sky-admin-error.log
```

**sky-scheduler（周期调度器）：**

```bash
# 实时查看调度器日志
sudo journalctl -u sky-scheduler -f

# 查看最近 50 行日志
sudo journalctl -u sky-scheduler -n 50 --no-pager

# 查看应用写入的日志
sudo tail -f /var/log/sky-scheduler.log
sudo tail -f /var/log/sky-scheduler-error.log
```

**sky-sync-worker（M4 同步 Worker）：**

```bash
sudo journalctl -u sky-sync-worker -f
sudo journalctl -u sky-sync-worker -n 50 --no-pager
sudo tail -f /var/log/sky-sync-worker.log
sudo tail -f /var/log/sky-sync-worker-error.log
```

**Nginx（公网入口）：**

```bash
# 查看 Nginx 访问日志（谁在调 API）
sudo tail -f /var/log/nginx/sky-admin-access.log

# 查看 Nginx 错误日志（出问题时看这个）
sudo tail -f /var/log/nginx/sky-admin-error.log
```

### 4. Nginx 管理

```bash
# 测试配置是否正确（改完 nginx 配置后先跑这个）
sudo nginx -t

# 重载配置（不中断服务，修改配置后执行）
sudo systemctl reload nginx

# 重启 Nginx（会短暂中断）
sudo systemctl restart nginx

# 停止 Nginx
sudo systemctl stop nginx

# 启动 Nginx
sudo systemctl start nginx
```

### 5. 端口与进程检查

```bash
# 查看哪些端口在监听
sudo ss -tlnp

# 只看关键端口
sudo ss -tlnp | grep -E '80|443|8000'

# 查看 FastAPI 进程
ps aux | grep uvicorn

# 查看调度器进程
ps aux | grep scheduler.py

# 查看 Nginx 进程
ps aux | grep nginx
```

### 6. 手动测试

**sky-admin（FastAPI 后端）：**

```bash
# 测试 FastAPI 是否正常（直接在服务器上）
curl http://127.0.0.1:8000/api/ping

# 测试通过 Nginx 代理
curl http://127.0.0.1/api/ping

# 测试公网 HTTPS
curl https://api.skycoc.cc/api/ping

# 测试公网 HTTP（会自动跳转 HTTPS）
curl -I http://api.skycoc.cc/api/ping
```

生产 HTTPS server 对大于 1KB 的 JSON / 文本响应启用 gzip。上线或恢复 Nginx 配置后，用成员接口
确认协商生效；响应应包含 `Content-Encoding: gzip`，同时保留 `Vary: Accept-Encoding`：

```bash
curl --noproxy '*' --compressed -sS -D - -o /dev/null \
  https://api.skycoc.cc/api/members
```

不带 `Accept-Encoding: gzip` 的客户端仍收到原始响应；gzip 只改变传输编码，不改变 JSON 内容或
FastAPI 接口契约。修改配置后必须先执行 `sudo nginx -t`，通过后再 reload。

**sky-scheduler（周期调度器）：**

```bash
cd /home/ubuntu/YANG/sky-admin
# 查看任务状态（能正常列出即调度器可正常读写库）
venv/bin/python scripts/scheduler.py --list

# 手动触发某任务（验证单任务执行链路）
venv/bin/python scripts/scheduler.py --once farm_stats
```

---

## 五、日常维护

### 更新代码

```bash
cd /home/ubuntu/YANG/sky-admin
git pull                              # 拉取最新代码
sudo systemctl restart sky-admin      # 重启 FastAPI 生效
sudo systemctl restart sky-scheduler  # 重启调度器生效（若调度器相关代码有改动）
sudo systemctl restart sky-sync-worker # 重启 M4 Worker

# 三项应用服务都启动后，核对它们实际加载的 VERSION 与 Git commit
venv/bin/python scripts/verify_runtime_version.py \
  --expected-version "$(cat VERSION)" \
  --expected-commit "$(git rev-parse HEAD)"
```

`/api/ping` 只证明 API 可响应；`verify_runtime_version.py` 还会检查调度器和已启用 Worker 的心跳、各组件的
实际启动提交和启动时工作区状态。它失败时不能把部署标记为完成，应先检查
`/api/system/version` 与 API、Scheduler、Worker 三项 systemd 服务日志。

### SSL 证书

```bash
# 查看证书到期时间
sudo certbot certificates

# 手动续期（一般不需要，certbot 会自动续）
sudo certbot renew

# 测试自动续期是否正常（dry-run 不会真正续期）
sudo certbot renew --dry-run
```

---

## 六、故障排查

### 场景 1：接口访问不了，返回什么也没有

**检查链路**：从里到外逐步排查

```bash
# 第 1 步：FastAPI 活着吗？
curl http://127.0.0.1:8000/api/ping
# 如果失败 → sudo systemctl restart sky-admin
# 再失败 → 看日志：sudo journalctl -u sky-admin -n 50

# 第 2 步：Nginx 活着吗？
sudo systemctl status nginx
# 如果没跑 → sudo systemctl start nginx

# 第 3 步：从公网能访问吗？
curl https://api.skycoc.cc/api/ping
# 如果第 1 步通但第 3 步不通 → 检查安全组 443 端口
```

### 场景 2：修改了代码但不生效

```bash
sudo systemctl restart sky-admin
# 重启后确认状态
sudo systemctl status sky-admin
```

### 场景 3：报错 502 Bad Gateway

说明 Nginx 连不上 FastAPI：

```bash
# 确认 FastAPI 在跑
sudo systemctl status sky-admin
# 确认 8000 端口在监听
sudo ss -tlnp | grep 8000
# 如果没监听，重启服务
sudo systemctl restart sky-admin
```

### 场景 4：服务频繁挂掉

```bash
# 查看错误日志找原因
sudo journalctl -u sky-admin -n 100 --no-pager | tail -50
# 常见原因：数据库连接失败、连接池耗尽、内存不足或 .env 配置错误
```

### 场景 5：SSL 证书过期

```bash
# 手动续期
sudo certbot renew
# 重载 Nginx 使新证书生效
sudo systemctl reload nginx
```

### 场景 6：修改了 .env 文件

```bash
# 修改 .env 后必须重启服务才能生效
sudo systemctl restart sky-admin
sudo systemctl restart sky-scheduler
```

### 场景 7：数据没按时刷新（sky-scheduler）

```bash
# 第 1 步：调度器活着吗？
sudo systemctl status sky-scheduler
# 如果没跑 → sudo systemctl start sky-scheduler

# 第 2 步：任务状态如何（重点看 last_status / last_error / next_run_at）
cd /home/ubuntu/YANG/sky-admin
venv/bin/python scripts/scheduler.py --list
# 若 last_status=failed → 看 last_error 列的报错原因
# 若 next_run_at 尚未到期 → 属正常等待，无需处理

# 第 3 步：手动触发验证
venv/bin/python scripts/scheduler.py --once farm_stats
```

### 场景 8：调度器频繁重启（sky-scheduler）

```bash
# 查看调度器日志找原因
sudo journalctl -u sky-scheduler -n 100 --no-pager | tail -50
sudo tail -f /var/log/sky-scheduler-error.log
# 常见原因：.env 缺失、数据库连接失败、依赖未安装
```

---

## 七、配置文件位置

| 文件 | 位置 | 作用 |
|------|------|------|
| 项目代码 | `/home/ubuntu/YANG/sky-admin/` | Python 后端代码 |
| .env | `/home/ubuntu/YANG/sky-admin/.env` | 密钥、Token 等敏感配置 |
| 数据库 | PostgreSQL 16.16：`sky_admin`，本机 Unix socket | 当前生产主库；由 `.env` 中的 `DATABASE_URL` 配置 |
| 迁移前数据库 | `/home/ubuntu/YANG/sky-admin/data/league.db` | SQLite 迁移前来源，不是当前权威库；切换后不得直接切回 |
| Nginx 配置 | `/etc/nginx/sites-available/sky-admin-domain` | 当前正式域名站点配置 |
| systemd 服务 | `/etc/systemd/system/sky-admin.service` | 守护进程配置 |
| systemd 调度器 | `/etc/systemd/system/sky-scheduler.service` | 周期调度器守护配置 |
| systemd M4 Worker | `/etc/systemd/system/sky-sync-worker.service` | 全局去重同步 Worker 守护配置 |
| 调度器脚本 | `/home/ubuntu/YANG/sky-admin/scripts/scheduler.py` | 周期调度器核心脚本（CLI + 常驻循环） |
| M4 Worker 脚本 | `/home/ubuntu/YANG/sky-admin/scripts/sync_worker.py` | 有限并发执行 live 同步任务 |
| FastAPI 日志 | `/var/log/sky-admin.log` | 应用标准输出日志 |
| FastAPI 错误 | `/var/log/sky-admin-error.log` | 应用错误日志 |
| 调度器日志 | `/var/log/sky-scheduler.log` | 调度器标准输出日志 |
| 调度器错误 | `/var/log/sky-scheduler-error.log` | 调度器错误日志 |
| COS 备份日志 | `/var/log/sky-admin-cos-backup.log` | 每日恢复备份标准输出 |
| COS 备份错误 | `/var/log/sky-admin-cos-backup-error.log` | 每日恢复备份错误输出 |
| COS 归档日志 | `/var/log/sky-admin-cos-archive.log` | 本地历史 SQLite 备份归档输出 |
| COS 归档错误 | `/var/log/sky-admin-cos-archive-error.log` | 本地历史 SQLite 备份归档错误输出 |
| 微信代码上传密钥 | `/etc/sky-admin/secrets/miniprogram-ci/private.wx6a46dda85a013a34.key` | 仓库外受限凭据；不进入普通 COS 备份 |
| Nginx 访问日志 | `/var/log/nginx/sky-admin-access.log` | 请求记录 |
| Nginx 错误日志 | `/var/log/nginx/sky-admin-error.log` | Nginx 错误 |
| SSL 证书 | `/etc/letsencrypt/live/api.skycoc.cc/` | HTTPS 证书 |

### 7.1 每日 COS 恢复备份

当 `/sky_coc` 已由 `sky-coc-cosfs.service` 挂载后，安装仓库内的 service 和 timer 模板：

```bash
sudo install -d -m 0755 /etc/systemd/system/sky-coc-cosfs.service.d
sudo install -m 0644 deploy/sky-coc-cosfs-backup.conf /etc/systemd/system/sky-coc-cosfs.service.d/backup.conf
sudo install -m 0644 deploy/sky-admin-cos-backup.service /etc/systemd/system/
sudo install -m 0644 deploy/sky-admin-cos-backup.timer /etc/systemd/system/
sudo install -m 0644 deploy/sky-admin-cos-archive.service /etc/systemd/system/
sudo install -m 0644 deploy/sky-admin-cos-archive.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart sky-coc-cosfs.service
sudo systemctl enable --now sky-admin-cos-backup.timer
sudo systemctl enable --now sky-admin-cos-archive.timer
```

计时器每天本机时间 03:15 执行；若主机当时关闭，`Persistent=true` 会在下次启动后补跑一次。
备份目录为 `/sky_coc/rebuild/sky-admin/<UTC 时间戳>/`，含活动主库备份（SQLite 一致性快照或
PostgreSQL custom-format dump）、Git bundle、恢复资料、`SHA256SUMS` 和最后写入的 `manifest.json`。
PostgreSQL 模式要求兼容版本的 `pg_dump` / `pg_restore` 客户端，且上传前会校验 dump 目录可读。
脚本只在该路径确认为活动
`fuse.cosfs` 挂载时运行，`.env` 和所有密钥均不上传。

挂载 drop-in 把 COSFS 的 `ensure_diskfree` 从 10GB 调整到 1GB。它仍为本地根盘保留空间，
同时避免小于 10GB 空闲时所有上传都被 COSFS 拒绝；主机根盘应继续保有至少 1GB 空闲空间。

每日恢复备份与机密迁移的边界如下：

| 资产 | 每日 COS 备份 | 新服务器恢复方式 |
| --- | --- | --- |
| 活动主库 | SQLite 模式为 `league.db`；PostgreSQL 模式为 `league.pgdump` | 校验 SHA-256；SQLite 再执行 integrity check，PostgreSQL 用 `pg_restore --list` 检查归档并恢复到隔离空库演练 |
| `war_layout.db` | 文件存在时继续做 SQLite Online Backup 一致快照 | 校验 SHA-256 与 `PRAGMA integrity_check` 后恢复 |
| Git 历史与 Tag | `sky-admin.bundle` | `git bundle verify` 后克隆 |
| 部署模板与非敏感恢复资料 | `recovery-context.tar.gz` | 仅作重建参考，仍以恢复后的 Git 代码为准 |
| `.env` 与各类 Token | 不备份 | 从官方控制台重新签发或从独立机密备份恢复 |
| 微信代码上传密钥 | 不进入普通备份 | 优先重置；或从独立加密副本恢复到固定路径 |
| `venv`、`node_modules`、构建产物、二维码 | 不备份 | 根据锁文件重建或重新生成 |

`manifest.json` 是一次 COS 备份完成的最终标记；没有该文件的时间戳目录视为不完整，不能用于恢复。

### 7.2 存储分层与本地备份归档

本地 ext4 是热层：活动 PostgreSQL 数据目录、Git worktree/镜像、运行目录、虚拟环境和近期回滚副本必须留在本地，
不得通过 COS FUSE 挂载直接运行。COS 是温/冷层：每日一致快照、Git bundle、恢复资料和不可变历史
备份。构建产物、索引和缓存属于可重建层，应按需重建或清理，不能占用 COS 作为在线工作目录。

`sky-admin-cos-archive.timer` 每天 03:35 在恢复快照之后运行，仅处理
`data/backups/` 根目录中以 SQLite 文件头识别的静态备份。它逐个执行完整性检查和远端 SHA-256
校验，以最终 `manifest.json` 作为完成标记；全部上传校验成功后清理这些本地副本，不保留本机热备。
因此生产主库的日常备份以 PostgreSQL dump 直接写入 COS 为准；归档任务只处理遗留的 SQLite 文件备份。
它不上传 `.env`、活动数据库、运行时数据或任意用户目录。子目录和压缩文件不在此归档任务范围内。

首次安装后立即验证一次：

```bash
sudo systemctl start sky-admin-cos-backup.service
sudo systemctl --no-pager --full status sky-admin-cos-backup.service sky-admin-cos-backup.timer
```

恢复前先下载完整目录并执行 `sha256sum -c SHA256SUMS`。SQLite 片段仅用于迁移前历史快照：

```bash
venv/bin/python -c 'import sqlite3; db=sqlite3.connect("file:league.db?mode=ro", uri=True); print(db.execute("PRAGMA integrity_check").fetchone()[0])'
```

PostgreSQL dump 必须恢复到新建的隔离空数据库，禁止直接对生产库执行未经演练的 restore：

```bash
pg_restore --list league.pgdump
pg_restore --exit-on-error --no-owner --no-acl --dbname=sky_admin_restore league.pgdump
```

连接参数应通过受限环境变量或 `.pgpass` 提供，不要把密码放在命令参数、shell 历史或日志中。2026-12-06 首次生产 PostgreSQL
切换已完成，切换前后的 PostgreSQL 归档均上传至 COS，校验和与 `pg_restore --list` 检查通过；更早的隔离恢复演练通过。
归档列表可读不代表每一份新归档都已经完成隔离恢复，恢复验证仍应按维护计划持续执行。

### 7.3 微信小程序代码上传密钥

微信代码上传密钥不是应用数据库或普通恢复资料，运行副本固定放在：

```text
/etc/sky-admin/secrets/miniprogram-ci/private.wx6a46dda85a013a34.key
```

安装时使用以下权限；不要把密钥放入仓库、`.env`、日志或未加密 COS 目录：

```bash
sudo install -d -o root -g ubuntu -m 0750 /etc/sky-admin/secrets/miniprogram-ci
sudo install -o root -g ubuntu -m 0640 private.wx6a46dda85a013a34.key \
  /etc/sky-admin/secrets/miniprogram-ci/private.wx6a46dda85a013a34.key
```

当前每日 COS 恢复备份继续明确排除所有密钥。迁移时优先在微信公众平台重置并下载新密钥；如确需
保留迁移副本，只能把密钥打包成由服务器外部私钥或密码保护的加密文件后再上传 COS，解密凭据不得
与密文保存在同一服务器或同一存储账号中。

密钥备份采用以下二选一策略，并在迁移前明确选定：

1. **重置策略（推荐）**：不备份旧密钥，在新服务器部署时从微信公众平台重置并下载新密钥；
2. **加密迁移策略**：保留一份独立加密副本，迁移完成且预览验证通过后销毁旧服务器运行副本。

无论采用哪种策略，普通每日 COS 备份都不会自动收集 `/etc/sky-admin/secrets/`。因此只恢复
`rebuild/sky-admin/` 目录并不能恢复微信上传能力，这是预期的安全边界，不是备份遗漏。

新服务器迁移顺序：安装密钥到相同路径 → 将新服务器直连出口加入微信代码上传 IP 白名单 → 执行
`npm run ci:check` 和 `npm run ci:preview` → 删除旧服务器白名单 → 销毁旧机密钥。代理出口不能代替
直连出口；项目 CI 脚本会强制微信上传请求绕过代理。

微信官方 CI 工具使用独立依赖目录，不进入小程序依赖树。新服务器恢复前先安装项目 Node 环境，
然后执行：

```bash
cd /home/ubuntu/YANG/sky-admin
bash tools/miniprogram-ci/install.sh
```

该工具只在人工预览或上传时启动，不配置 systemd、timer 或自动上传任务。

---

## 八、从零重建、诊断、备份与回滚

生产库已是 PostgreSQL，早期 SQLite 从零重建步骤已退役，不能用于恢复当前生产数据。换机和灾难恢复必须按
[`docs/28-postgresql-operations.md`](../docs/28-postgresql-operations.md) 执行。手册覆盖：

- 03:15 COS PostgreSQL 备份的状态检查、校验和隔离恢复演练；
- 新机器上重建 Ubuntu/PostgreSQL 16、应用代码、`.env`、COS 访问、systemd 与 Nginx；
- PostgreSQL 连通性、迁移版本、锁等待、磁盘和服务日志的排错路径；
- 代码回滚与数据恢复的区别、停写顺序、RPO 和不可直接回切旧 SQLite 的边界。

生产维护中不要直接覆盖现有库；先将备份恢复到隔离数据库并通过校验，再按手册安排切换。备份只包含数据、Git bundle
和非敏感恢复资料，不包含 `.env`、COS 凭据、systemd 运行时 drop-in 或旧 TLS 私钥。
