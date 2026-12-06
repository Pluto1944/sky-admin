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

## 三、首次部署

### 方式一：一键脚本

```bash
sudo bash /home/ubuntu/YANG/sky-admin/deploy/deploy.sh
```

脚本会自动完成：安装依赖 → 创建 venv → 配置 Nginx → 配置 systemd → 申请 SSL 证书。

### 方式二：手动分步

```bash
# 1. 安装系统包
sudo apt update && sudo apt install -y python3 python3-pip python3-venv nginx certbot python3-certbot-nginx

# 2. 安装 Python 依赖
cd /home/ubuntu/YANG/sky-admin
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
deactivate

# 3. 配置 Nginx
sudo cp deploy/nginx.conf /etc/nginx/sites-available/sky-admin
sudo ln -sf /etc/nginx/sites-available/sky-admin /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx

# 4. 配置 systemd
sudo cp deploy/sky-admin.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable sky-admin
sudo systemctl start sky-admin

# 5. 配置周期调度器（可选，同步数据用）
sudo cp deploy/sky-scheduler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable sky-scheduler
sudo systemctl start sky-scheduler

# 6. 配置 M4 同步 Worker（可先以空 live 类型启动）
sudo cp deploy/sky-sync-worker.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable sky-sync-worker
sudo systemctl start sky-sync-worker

# 7. 申请 HTTPS 证书
sudo certbot --nginx -d api.skycoc.cc
```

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

## 八、从零重建（换服务器时用）

本节适用于全新 Ubuntu 主机。旧服务器发生过安全事件时，不能复制 `/etc`、SSH 配置、旧 TLS
私钥、虚拟环境或系统二进制；只迁移经过校验的源码、配置键名和 PostgreSQL 数据备份，并轮换所有 Secret。

### 8.1 重装前的最终备份

先记录 Git 状态和当前依赖版本：

```bash
git -C /home/ubuntu/YANG/sky-admin status --short --branch
git -C /home/ubuntu/YANG/sky-admin rev-parse HEAD
/home/ubuntu/YANG/sky-admin/venv/bin/pip freeze > /home/ubuntu/sky-admin-pip-freeze.txt
```

`requirements.txt` 当前使用最低版本范围，并非完全锁定；`pip freeze` 只用于重建后的版本对照和
排障，不应在发生过入侵的旧主机上直接生成可执行信任链。

在维护窗口停止 API、Scheduler 和 Worker 三个可能写库的服务，并使用 SQLite Online Backup API
创建一致快照：

```bash
sudo systemctl stop sky-sync-worker sky-scheduler sky-admin
install -d -m 0700 /home/ubuntu/sky-admin-rebuild-export

/home/ubuntu/YANG/sky-admin/venv/bin/python - <<'PY'
import sqlite3

source = sqlite3.connect("file:/home/ubuntu/YANG/sky-admin/data/league.db?mode=ro", uri=True)
target = sqlite3.connect("/home/ubuntu/sky-admin-rebuild-export/league.db")
with target:
    source.backup(target)
target.close()
source.close()
PY

git -C /home/ubuntu/YANG/sky-admin bundle create \
  /home/ubuntu/sky-admin-rebuild-export/sky-admin.bundle --all
(cd /home/ubuntu/sky-admin-rebuild-export && \
  sha256sum league.db sky-admin.bundle > SHA256SUMS)
chmod 0600 /home/ubuntu/sky-admin-rebuild-export/*
```

用同一 Python 环境执行完整性检查：

```bash
/home/ubuntu/YANG/sky-admin/venv/bin/python - <<'PY'
import sqlite3
db = sqlite3.connect("file:/home/ubuntu/sky-admin-rebuild-export/league.db?mode=ro", uri=True)
print(db.execute("PRAGMA integrity_check").fetchone()[0])
db.close()
PY
```

从 Mac 主动拉取，不允许旧服务器反向登录 Mac：

```bash
REBUILD_OLD_SERVER="ubuntu@旧服务器IP"
REBUILD_MAC_DIR="/Users/你的用户名/Backups/sky-admin-rebuild"
mkdir -p "$REBUILD_MAC_DIR"
scp -p "${REBUILD_OLD_SERVER}:/home/ubuntu/sky-admin-rebuild-export/*" "$REBUILD_MAC_DIR/"
cd "$REBUILD_MAC_DIR"
shasum -a 256 -c SHA256SUMS
```

若不立即重装，重新启动服务并确认状态：

```bash
sudo systemctl start sky-admin sky-scheduler sky-sync-worker
sudo systemctl --no-pager --full status sky-admin sky-scheduler sky-sync-worker
```

2026-09-12 审计时 sky-admin HEAD 为
`444238c8b9d6819fdcd45562d8c7b8bdabcb7068`。重装前必须重新记录最终 HEAD；当前本地分支曾领先
远端，不能只依赖 GitHub，必须保留 Git bundle。

### 8.2 新服务器安全基线

1. 创建 `ubuntu` 管理用户，只安装新的 SSH 公钥；关闭 SSH 密码登录和 root 登录。
2. 安装系统安全更新，只在云安全组和主机防火墙开放 22、80、443。
3. 8000 端口只能监听 `127.0.0.1`，不得加入安全组或直接暴露公网。
4. 先把代码和数据库恢复到固定路径，再运行部署脚本。
5. DNS 切换放在本机验收之后，避免半成品接收生产流量。

### 8.3 恢复可信代码

优先从已经校验的 bundle 恢复，因为远端仓库可能缺少本地提交：

```bash
REBUILD_NEW_SERVER="ubuntu@新服务器IP"
REBUILD_MAC_DIR="/Users/你的用户名/Backups/sky-admin-rebuild"
ssh "$REBUILD_NEW_SERVER" 'install -d -m 0700 /home/ubuntu/sky-admin-rebuild-import'
scp -p "$REBUILD_MAC_DIR/sky-admin.bundle" "$REBUILD_MAC_DIR/league.db" \
  "$REBUILD_MAC_DIR/SHA256SUMS" \
  "$REBUILD_NEW_SERVER:/home/ubuntu/sky-admin-rebuild-import/"
ssh "$REBUILD_NEW_SERVER"
```

以下命令在新服务器执行：

```bash
cd /home/ubuntu/sky-admin-rebuild-import
sha256sum -c SHA256SUMS
sudo install -d -o ubuntu -g ubuntu /home/ubuntu/YANG
git bundle verify /home/ubuntu/sky-admin-rebuild-import/sky-admin.bundle
git clone /home/ubuntu/sky-admin-rebuild-import/sky-admin.bundle \
  /home/ubuntu/YANG/sky-admin
git -C /home/ubuntu/YANG/sky-admin status --short --branch
git -C /home/ubuntu/YANG/sky-admin rev-parse HEAD
```

确认 HEAD 与重装前 manifest 完全一致。不要从旧主机复制 `venv/`、缓存、日志或 `__pycache__`。

### 8.4 重建配置并轮换 Secret

`.env.example` 只提供基础模板，不覆盖生产启用的全部功能。根据实际使用情况逐项创建新值，至少核对：

- `COC_API_TOKEN`；
- 强随机 `JWT_SECRET`；
- `WECHAT_APP_ID` / `WECHAT_APP_SECRET`，以及兼容键 `WECHAT_APPID` / `WECHAT_SECRET`；
- 腾讯文档的 Client、Access Token、Open ID、文档 ID 和 Sheet；
- X/Twitter Bearer Token、作者或用户 ID；
- SocialData API Key 和限额；
- 战争阵型来源与发布文档配置。

只从官方控制台签发新 Token。不要从旧 `.env` 复制值；旧文件只能用于确认启用了哪些键。完成后：

```bash
chmod 0600 /home/ubuntu/YANG/sky-admin/.env
chown ubuntu:ubuntu /home/ubuntu/YANG/sky-admin/.env
```

不得在终端、Git diff、日志或文档中打印真实值。生产环境必须显式设置强 `JWT_SECRET`。

微信小程序代码上传密钥不放入 `.env`。按「7.3 微信小程序代码上传密钥」恢复或重新签发后，安装到
固定路径并核对权限：

```bash
sudo stat -c '%U:%G %a %n' \
  /etc/sky-admin/secrets/miniprogram-ci/private.wx6a46dda85a013a34.key
```

结果应为 `root:ubuntu 640`。随后把新服务器的**直连出口 IP** 加入微信公众平台代码上传白名单；
旧服务器 IP 暂时保留到新服务器预览验证通过，避免迁移过程中失去上传能力。

### 8.5 恢复数据库

把已校验的 Online Backup 快照复制到新主机：

```bash
install -d -o ubuntu -g ubuntu -m 0700 /home/ubuntu/YANG/sky-admin/data
install -o ubuntu -g ubuntu -m 0600 \
  /home/ubuntu/sky-admin-rebuild-import/league.db \
  /home/ubuntu/YANG/sky-admin/data/league.db
```

用系统 Python 在安装服务前做只读完整性检查：

```bash
python3 - <<'PY'
import sqlite3
db = sqlite3.connect("file:/home/ubuntu/YANG/sky-admin/data/league.db?mode=ro", uri=True)
print(db.execute("PRAGMA integrity_check").fetchone()[0])
db.close()
PY
```

结果必须只有 `ok`。不要运行 `python cli.py reset-db`，它会清空历史数据。

### 8.6 部署服务

部署脚本固定使用 `/home/ubuntu/YANG/sky-admin`，会安装 Python/Nginx/Certbot、创建全新 venv、
安装依赖、复制 systemd 模板并申请新证书：

```bash
bash -n /home/ubuntu/YANG/sky-admin/deploy/deploy.sh
sudo bash /home/ubuntu/YANG/sky-admin/deploy/deploy.sh
```

脚本包含 `apt upgrade -y`，应在已确认的维护窗口执行。证书必须在新主机重新申请，不要复制旧
`/etc/letsencrypt` 私钥。若 DNS 尚未切换，Certbot 失败不会阻止 HTTP 服务启动，稍后再执行：

```bash
sudo certbot --nginx -d api.skycoc.cc
```

重建前端与微信 CI 依赖；两套依赖相互隔离：

```bash
cd /home/ubuntu/YANG/sky-admin/uni-app
source ../.frontend-env/activate
npm ci
bash patches/apply-patches.sh

cd /home/ubuntu/YANG/sky-admin
bash tools/miniprogram-ci/install.sh
```

### 8.7 Nginx 与备案过渡期（历史）

仓库 `deploy/nginx.conf` 是当前域名部署模板。`deploy/nginx-ip.conf` 仅保留为备案过渡期
历史模板；IP 证书与域名证书的 SAN 不同，不能混用。当前正式环境使用 `https://api.skycoc.cc`。

无论是否启用临时 IP 块，都必须先执行：

```bash
sudo nginx -t
sudo systemctl reload nginx
```

### 8.8 DNS 切换前验收

```bash
sudo systemctl is-enabled sky-admin sky-scheduler sky-sync-worker nginx
sudo systemctl is-active sky-admin sky-scheduler sky-sync-worker nginx
curl --fail --show-error http://127.0.0.1:8000/api/ping
curl --fail --show-error -H 'Host: api.skycoc.cc' http://127.0.0.1/api/ping
sudo ss -lntp | grep -E ':(80|443|8000)\b'
sudo journalctl -u sky-admin -u sky-scheduler -u sky-sync-worker -n 100 --no-pager

cd /home/ubuntu/YANG/sky-admin/uni-app
source ../.frontend-env/activate
npm run ci:check
npm run ci:preview -- --desc "新服务器迁移验收"
```

验收条件：

- API、Scheduler、Worker 和 Nginx 均为 enabled/active；
- FastAPI 只监听 `127.0.0.1:8000`；
- 本机 API 和 Nginx 反代均返回成功；
- 日志没有 `.env` 缺失、数据库锁、迁移失败或持续重启；
- `league.db` 完整性为 `ok`，关键历史记录数量与旧机最终 manifest 一致；
- 调度器能列出任务状态，但不要在验收中随意触发会写外部系统的任务。
- `ci:check` 与真实 `ci:preview` 均成功，证明密钥、直连 IP 白名单和微信工具链已经恢复；
  迁移验收不执行 `ci:upload`，避免创建无版本意义的开发版本。

本机验收通过后再把 `api.skycoc.cc` A 记录切到新 IP，申请/确认新证书，并执行：

```bash
curl --fail --show-error https://api.skycoc.cc/api/ping
sudo certbot renew --dry-run
```

观察一个完整调度周期且无异常后，才能销毁旧服务器。
确认新服务器能够生成体验二维码后，从微信公众平台删除旧服务器出口 IP 白名单，并销毁旧机上的
代码上传密钥运行副本；如果采用重置策略，旧密钥已经失效，无需继续保留。
