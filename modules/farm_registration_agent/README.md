# CFA 互刷自动化

此目录保存 Mac 端的 Codex 技能和辅助脚本。登记在已获授权的网页会话中执行，脚本负责计算时间、汇总、上传和备份。服务端由 [外部战绩导入器](../../scripts/import_farm_external.py) 保存到 PostgreSQL。

## 配置

把 [profile.example.json](profile.example.json) 复制到仓库外，填写实际的 CFA 首页、营序标签、运行目录和已有 SSH 连接。恢复机器的 SSH 凭据和浏览器登录。然后将本目录安装为 `cfa-round-automation` 技能，并为这个工作流绑定一个本地 Codex 定时任务。

脚本需 Python 3.9+。服务器命令沿用 `sky-admin` 的运行环境。

| 命令 | 用途 |
| --- | --- |
| `python3 scripts/round_plan.py '2027-01-01 18:05'` | 根据网页时间计算本轮登记和下一轮监测时间。 |
| `python3 scripts/report_round.py --profile /path/to/profile.json /path/to/round.json` | 按配置的营序汇总，附上已核实的不战结果。 |
| `python3 scripts/sync_results.py --profile /path/to/profile.json --sync-schedule` | 立即上传已确认的开战时间。 |
| `python3 scripts/sync_results.py --profile /path/to/profile.json --sync-pending` | 上传已核实的战绩。 |
| `python3 scripts/backup_workflow.py --profile /path/to/profile.json` | 备份技能、任务模板、轮次状态和服务器导入代码。仅备份 Mac 端时加 `--mac-only`。 |

## 运行状态

| 文件 | 内容 |
| --- | --- |
| `latest-round.json` | 从 CFA 确认的 `round`、北京时间 `round_time`、带时区的 `observed_at` 和 `source`。 |
| `rounds/<轮次>.json` | `round`、`round_time`、按部落标签索引的已核实 `results`、每个时间段的登记尝试和完成状态。 |
| `bzlm/<轮次>.json` | 已核实的不战结果，保留 `source_round`、双方名称和标签、结果及来源。 |
| `schedule-queue.json`、`sync-receipts.json` | 等待上传的赛程和数据库已确认的批次。 |

账号凭据、任务运行状态和生成的备份都保存在项目外的私有位置。备份与 SHA-256 校验文件一起保存。恢复时先从备份恢复运行状态，再查当前轮次和服务端数据库回执，最后用备份里的任务模板绑定一个任务。

[登记流程和数据库说明](../farm_registration_docs/README.md)
