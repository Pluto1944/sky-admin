# 外部互刷战绩与开战时间

Mac 的互刷自动化在战绩页确认结果后，将批次通过已授权的 SSH 连接送入 `scripts/import_farm_external.py`。服务端通过 `CoreDatabase` 写入 `farm_external_matches`。表中保存 CFA 和不战的来源轮次、两方部落、结果、登记时间与来源地址。每条记录用来源、来源轮次、事件类型、排序后的双方标签去重。

`round_key` 是前端归并用的 CFA 轮次，如 `GLOBAL20261220`。不战来源保留自己的轮次编号，如 `1883`。来源没有提供时间时字段留空。网页标记的胜方保存在 `winner_tag`。外部匹配的前端结果使用 `match_failed`，积分奖惩另记为 `award` 或 `penalty` 事件。导入只写外部事实表。

## 普通联盟场次页

部落页“互刷 / 场次”使用普通联盟只读接口 `GET /api/alliances/{alliance_id}/farm-sessions`，按当前联盟
`category=farm` 部落过滤并计算各自视角的输赢；所有拥有该联盟普通查看权的成员、访客和有效分享查看者可用，
不要求互刷系统管理员权限，也不使用互刷系统专用 token。接口默认返回最新轮次；`round_key=GLOBALYYYYMMDD`
可指定历史轮次，响应中的 `rounds` 提供当前联盟有记录的轮次选项、日期和每轮记录数。最新排期会先于战绩上传，
因此即使当前轮次尚无匹配记录，也会作为默认选项返回，列表显示“本场次暂无互刷登记记录”。分页只作用于所选轮次。
普通联盟场次页仅返回 `round_date`（日期）；`round_time` 和 `actual_start_at` 不会出现在普通接口响应中，避免成员、访客或分享查看者从接口取得精确开战时间。
输赢记录仍按原有联盟只读权限开放，只有精确开战时分受限。

从部落页分享“互刷 / 场次”时，分享路径会带上 `section=farm&farm_tab=sessions`，接收者仍先完成目标联盟的加入/上下文处理，再落到“场次”子页；`farm_tab=members` 同样保留互刷成员子页。若未提供 `farm_tab`，互刷区域默认打开“部落”。

## 自建互刷系统开战时间页

小程序仅保留自建互刷系统的独立登录页和“互刷开战时间”页路由；旧系统首页及账号、部落、登记、监控等测试管理页面仍未注册，不能从小程序导航进入，相关源码保留。
管理中心使用原来的“互刷系统 / 互刷联盟系统 / 进入系统”卡片入口；微信登录前后均显示，不依赖微信账号、联盟成员关系或联盟管理权限。点击后使用自建互刷系统账号登录，登录成功后直接进入该页。精确时间接口为
`GET /api/farm-system/external-schedules`，同时要求 `FARM_SYSTEM_ENABLED` 已开启，并通过独立互刷 JWT 校验；仅 `creator` / `admin` 角色可读取，普通 `member` 返回 403。

页面顶部优先显示下一场尚未到达计划开战时间的场次：后端在 CFA 与不战的已登记时间中，选取晚于当前时刻的最早一条，返回 `next_schedule` 和 `next_round_key`。没有未来排期时，`next_schedule` 为 `null`；历史场次仍可通过下拉菜单查看。该页面不依赖当前所选联盟，数据来自同一外部排期库。

## 管理端查询

独立的 `GET /api/farm-system/admin/external-matches` 使用现有互刷管理员或超级管理员令牌。支持 `round_key`、`source=CFA|BZLM`、`limit`、`offset`，以及 `include_adjustments=true`。返回 `items`、`total`、`limit` 和 `offset`。列表默认返回对战与匹配失败，按轮次倒序；它不是联盟场次页的数据接口。

## 导入批次

脚本读取文件参数，未传文件时从标准输入读取版本为 1 的 JSON 批次。重复导入返回新增、更新、无变化条数。SQLite 导入入口可初始化外部事实表，PostgreSQL 部署通过 Alembic 迁移初始化。

## CFA 与不战开战时间

Mac 从 CFA 首页核实到新轮次或改期后，立即上传只有 `rounds` 和空 `matches` 的批次。PostgreSQL 表 `farm_external_rounds` 以 `round_key` 为主键，存网页开战时间 `round_time`、采集时间 `observed_at` 和来源 `source_url`。更新时间可早于首条战绩，登记尚未完成时也能查询。以采集时间确定更新顺序，较旧批次重传保留已确认的新时间。服务器端可按轮次直接读取该表。

不战没有独立赛程表；如果战绩导入记录中带有 `round_time`，管理员开战时间页按来源轮次展示该时间，没有记录则显示“待补充”，不推算或借用 CFA 时间。普通联盟场次接口仍只暴露轮次日期。
