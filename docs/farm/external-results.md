# 外部互刷战绩导入

Mac 的互刷自动化在战绩页确认结果后，将批次通过已授权的 SSH 连接送入 `scripts/import_farm_external.py`。服务端通过 `CoreDatabase` 写入 `farm_external_matches`。表中保存 CFA 和不战的来源轮次、两方部落、结果、登记时间与来源地址。每条记录用来源、来源轮次、事件类型、排序后的双方标签去重。

`round_key` 是前端归并用的 CFA 轮次，如 `GLOBAL20261220`。不战来源保留自己的轮次编号，如 `1883`。来源没有提供时间时字段留空。网页标记的胜方保存在 `winner_tag`。外部匹配的前端结果使用 `match_failed`，积分奖惩另记为 `award` 或 `penalty` 事件。导入只写外部事实表。

## 联盟场次页查询

部落页“互刷 / 场次”使用普通联盟只读接口 `GET /api/alliances/{alliance_id}/farm-sessions`，按当前联盟
`category=farm` 部落过滤并计算各自视角的输赢；所有拥有该联盟普通查看权的成员、访客和有效分享查看者可用，
不要求互刷系统管理员权限，也不使用互刷系统专用 token。接口默认返回最新轮次；`round_key=GLOBALYYYYMMDD`
可指定历史轮次，响应中的 `rounds` 提供当前联盟有记录的轮次选项及每轮记录数。最新排期会先于战绩上传，
因此即使当前轮次尚无匹配记录，也会作为默认选项返回，列表显示“本场次暂无互刷登记记录”。分页只作用于所选轮次。

## 管理端查询

独立的 `GET /api/farm-system/admin/external-matches` 使用现有互刷管理员或超级管理员令牌。支持 `round_key`、`source=CFA|BZLM`、`limit`、`offset`，以及 `include_adjustments=true`。返回 `items`、`total`、`limit` 和 `offset`。列表默认返回对战与匹配失败，按轮次倒序；它不是联盟场次页的数据接口。

## 导入批次

脚本读取文件参数，未传文件时从标准输入读取版本为 1 的 JSON 批次。重复导入返回新增、更新、无变化条数。SQLite 导入入口可初始化外部事实表，PostgreSQL 部署通过 Alembic 迁移初始化。

## CFA 开战时间

Mac 从 CFA 首页核实到新轮次或改期后，立即上传只有 `rounds` 和空 `matches` 的批次。PostgreSQL 表 `farm_external_rounds` 以 `round_key` 为主键，存网页开战时间 `round_time`、采集时间 `observed_at` 和来源 `source_url`。更新时间可早于首条战绩，登记尚未完成时也能查询。以采集时间确定更新顺序，较旧批次重传保留已确认的新时间。服务器端可按轮次直接读取该表。
