# 互刷部落功能设计文档

> 版本: v1.5 | 日期: 2026-10-18

---

## 1. 功能概述

在"部落"主页面新增"互刷"按钮，点击后进入互刷部落专属页面。该页面展示所有互刷（`farm`）类别部落的实时配置信息和去速本后的配置信息，用于对比分析部落中速本情况。

---

## 2. 配置变更

### 2.1 部落类别标签

在 `config/settings.yaml` 的 `coc_sync.clans` 中为每个部落新增 `category` 字段，四种类别：

| Key | 含义 | 说明 |
|-----|------|------|
| `combat` | 战营 | 实战联赛部落 |
| `normal` | 混营实战 | 混合实战部落 |
| `farm` | 互刷 | 互刷部落 |
| `flat` | 偷矿 | 偷矿部落 |

**配置示例**：

```yaml
coc_sync:
  clans:
    - tag: "#2QQ"
      name: "云深不知处 战营"
      category: combat
      enabled: true
    - tag: "#LQR"
      name: "秋雨不问梧桐意"
      category: normal
      enabled: true
    - tag: "#YCOC"
      name: "Minecraft(互刷一营)"
      category: farm
      enabled: true
    - tag: "#9V9"
      name: "清风追明月(互刷二营)"
      category: farm
      enabled: true
    # ... 其他互刷部落同理
```

### 2.2 默认值

为兼容现有配置，`category` 字段缺失时默认为 `"normal"`（混营实战）。

### 2.3 加载代码变更

`config/__init__.py` 中确保加载 `category` 字段，并在 `loader.py` 中增加对 `category` 值的校验（合法值: `combat`, `normal`, `farm`, `flat`）。

---

## 3. 前端交互

### 3.1 入口

在 `uni-app/pages/clan/clan.vue` 的 TopBar 按钮数组中新增"互刷"按钮：

```javascript
topButtons: [
  { key: 'record', icon: '⚔️', text: '战营', action: 'onRecord' },
  { key: 'farm', icon: '🔄', text: '互刷', action: 'onFarm' },
  { key: 'filter', icon: '⏬', text: '筛选', action: 'onFilter' },
  { key: 'search', icon: '🔍', text: '搜索', action: 'onSearch' }
]
```

点击后跳转到新页面 `pages/clan/farm`。

### 3.2 互刷页面 (`pages/clan/farm.vue`)

互刷页面在同一个部落主 Tab 内提供“部落 / 成员 / 场次”三个等宽子页签；“场次”只读展示外部互刷
登记结果，不属于互刷联盟的场次结算、积分或管理流程。

页面从上到下依次展示所有 `category=farm` 的部落，每个部落展示：

#### 3.2.1 标题行

```
部落名字 #TAG   互刷标签   人数:{当前人数}/50
```

- 部落名字：从 `settings.yaml` 中的 `name` 字段取
- 部落标签：显示 clan tag（如 `#YCOC`），灰色小字
- 互刷标签：显示 `category` 的中文映射（互刷）
- 人数：从部落实时数据中取当前成员数
- **排序**：按当前联盟 `alliance_clans.sort_order` 排列；苍穹当前显示互刷一至七营、九营，八营暂缺、筹建中，不显示虚拟占位部落

#### 3.2.2 表格一：部落实时配置（大本数目）

```
平均             19   18   17   16   15   14   13   12   11   other
{avg_th}         x    x    x    x    x    x    x    x    x    x
```

- 数据来源：COC 官方 API `GET /clans/{clanTag}/members`
- 统计方法：遍历部落成员列表，统计每个大本等级（townHallLevel）的成员数量
- 平均大本：`sum(各成员大本等级) / 成员总数`，保留 1 位小数
- 分布支持 TH19 至 TH10；`other`：大本 10 及 10 以下的合计（11 本单独列示）

#### 3.2.3 表格二：部落去速本后实时配置（大本数目）

```
平均             19   18   17   16   15   14   13   12   11   other
{avg_th}         x    x    x    x    x    x    x    x    x    x
```

- 数据来源：COC 官方 API `GET /clans/{clanTag}/currentwar`
- 默认合并双方成员的 `mapPosition` 与大本等级进行阶段推算；后台可切换为固定 50 人标准
- 如果部落当前无进行中的部落战（state 不是 inWar 或 preparation），显示提示文字 **"当前无部落战"**
- 分布支持 TH19 至 TH10；`other`：去速本后大本 10 及 10 以下的合计（11 本单独列示）

### 3.3 场次子页

“场次”按当前联盟中的 `category=farm` 部落，列出这些部落在 CFA／不战外部登记数据中出现过的互刷记录。
页面默认显示最新排期或登记轮次，使用下拉菜单切换到历史轮次；列表和分页只针对选中的单个轮次。
列表列为当前联盟部落名称（用于显示互刷几营）、标签和该部落视角的“赢 / 输 / 失败”；点击记录展开
我方与对手的登记名称、标签、内部／同盟／外部类型、赛果、来源及赛程时间。

- 结果由 `winner_tag` 相对当前行的我方部落标签计算；`match_failed` 显示“失败”，不伪装成输或赢。
- 若同一场的双方都属于当前联盟互刷部落，则按双方视角分别列出一行，各自计算胜负。
- 只展示已经登记的对战与匹配失败记录，不展示奖励／惩罚记录；没有出现在列表不代表该部落没有参赛或没有匹配。
- 所有拥有当前联盟只读访问权的成员、访客和有效分享查看者均可查看，不要求互刷系统管理员权限或独立互刷账号。
- 最新排期可能早于结果登记；若当前轮次尚无登记，仍显示当前轮次并提示“本场次暂无互刷登记记录”。
- 每轮服务端按 50 条分页；历史通过轮次下拉选择，不与当前场次混排。缓存和查询范围按当前联盟隔离。

---

## 4. 后端 API 设计

### 4.3 成员速本候选

互刷页面的“成员”Tab 只展示配置中的 `category=farm` 部落，并按部落分别列出成员。线上默认使用
双方对位阶段推算识别速本，不直接等同于可替换人员。后台配置
`coc_sync.farm_despeed_algorithm` 支持两种值：

- `position`：合并双方 `mapPosition` 推算大本阶段，当前默认值；
- `fixed_reference`：本方排名对照固定 50 人标准。

切换配置后需要重启后台，并等待下一次 `farm_stats` 同步写回缓存；前端和 API 字段无需调整。

固定 50 人标准如下：

| 排名 | 标准本 | 人数 |
| --- | --- | ---: |
| 1–26 | TH18 | 26 |
| 27–35 | TH17 | 9 |
| 36–41 | TH16 | 6 |
| 42–47 | TH15 | 6 |
| 48–49 | TH14 | 2 |
| 50 | TH13 | 1 |

该标准仍按既有 TH18 顶档基准执行，本次 TH19 支持只扩展原始/对位分布和页面展示，不调整固定标准。使用 `fixed_reference` 时，TH19 成员仍会参与统计；按排名标准计算后可能归入 TH18 或更低档。

```text
速本度 = 当前大本等级 - 对应排名的标准本
```

固定标准模式下，实际大本高于标准本时进入接口候选；实际大本不高于标准本时保留实际等级，不向上补齐。
两种模式下 API 都保存所有速本度大于 0 的成员，现有前端保持原样，仅展示速本度大于 1 的成员。
成员级候选与部落级汇总仍由同一次 `sync_farm_stats.py` 获取和计算，
写入原有 `farm_stats.stats_json`；API 字段仍为 `despeed` 和 `replace_candidates`。
当前阶段只使用 `currentwar` 的 `preparation` / `inWar` 数据，无有效战争时不计算速本结果。
成员 Tab 同时承担清退辅助。填坑号长期身份独立存于 `farm_fill_accounts`，首次从指定腾讯文档
Sheet 显式导入后不再定时访问在线表格；当前部落归属只认 `accounts.clan_tag`。一个玩家 Tag 可以
对应多个填坑账号编号，因此表以 `account_number` 为主键、对 `player_tag` 建普通索引，API 按玩家
合并账号编号。最不活跃名单只使用当前部落成员，排除填坑号和首领，按最近数据活动时间从旧到新
取最多 5 人；没有活动记录时回退到开始观察时间。该名单是相对排序和清退参考，不等同官方登录时间。

成员 Tab 的三段名单统一使用低亮度暗色数据表：去速本候选保留单行五列表格；填坑号增加“成员 / 身份”
表头，不活跃名单增加“成员 / 活动情况”表头，两者保留双行详情。三张表共用边框、圆角、表头背景、
分隔线和文字层级；填坑号只在独立名单中展示，不在速本候选姓名旁重复显示“勿踢”标签；不活跃时间
使用普通文字色，不使用黄色告警色。

### 4.1 `GET /api/clan/farm-config`

获取所有互刷部落的实时配置和去速本配置。**从 `farm_stats` 缓存表读取（毫秒级响应）**，数据由定时脚本 `scripts/sync_farm_stats.py` 定期刷新。

**请求参数**：无

**返回格式**：

```json
{
  "clans": [
    {
      "clan_tag": "#YCOC",
      "clan_name": "Minecraft(互刷一营)",
      "category": "farm",
      "member_count": 48,
      "realtime": {
        "avg_th": 14.2,
        "distribution": {
          "19": 0, "18": 0, "17": 2, "16": 5, "15": 8,
          "14": 12, "13": 10, "12": 6, "11": 3,
          "10": 2, "below_10": 0
        }
      },
      "despeed": {
        "has_war": true,
        "avg_th": 15.1,
        "distribution": {
          "19": 0, "18": 0, "17": 3, "16": 7, "15": 10,
          "14": 11, "13": 9, "12": 5, "11": 2,
          "10": 1, "below_10": 0
        }
      }
    }
  ],
  "updated_at": "2026-08-11T10:30:00+00:00"
}
```

- `realtime`：部落实时配置（从部落成员数据统计），distribution 包含 19-10 及 `below_10`
- `despeed`：去速本后配置（从部落战数据统计），仅统计本方成员
- `fill_accounts`：当前处于该互刷部落的填坑号；身份来自本地长期表，归属来自 COC 成员同步
- `inactive_members`：排除填坑号和首领后的相对最不活跃 5 人
  - `has_war: false` 时表示当前无部落战（状态不是 `inWar` 或 `preparation`）
  - 前端表格列示 19-11 本，将 10、below_10 合并显示为 `other` 列
- `updated_at`：数据最后刷新时间，前端展示"数据更新于 MM-DD HH:mm"
- `clans` 按当前联盟 `alliance_clans.sort_order` 排列；当前苍穹配置为互刷一至七营、九营，八营暂缺、筹建中

多联盟登录态使用 `GET /api/alliances/{alliance_id}/farm-config`。它只返回当前联盟中
`category=farm` 的订阅部落，并保持联盟内的 `sort_order` 顺序；若当前联盟没有互刷部落则返回
空 `clans`，前端“部落 / 成员 / 场次”三个子页统一显示“当前联盟无互刷部落”。前端缓存必须按
`alliance_id` 隔离，禁止复用其他联盟（尤其是苍穹）的互刷名单。

`GET /api/alliances/{alliance_id}/farm-sessions` 是场次子页的普通只读接口，沿用联盟查看上下文，
不使用 `/api/farm-system/admin/external-matches` 管理员接口，也不读取互刷系统专用 token。
`round_key` 可选；省略时选最新排期或登记轮次，传入时仅返回该轮次。响应的 `rounds` 为当前联盟互刷部落
可见的登记轮次选项，以及最新排期（即使本联盟当前还没有该轮登记），并提供 `current_round_key`、
`selected_round_key` 供前端初始化和选择状态展示。
只返回当前联盟 `category=farm` 标签参与的 `record_kind=match` 记录；积分调整事件被排除。
同一场内若双方都属于当前联盟互刷部落，则按联盟部落视角展开为两条记录。Tag 比较使用
COC 的 O/0 等价规则，展示值保留登记标签。每轮列表先按当前联盟互刷部落的
`alliance_clans.sort_order` 排列，再按部落内登记时间倒序排列；该排序在分页前完成。
分页参数为 `limit`（1–100，默认 50）和 `offset`。
响应行包含当前联盟部落名称与标签、登记时我方和对手名称与标签、匹配类别、我方视角的 outcome、
数据来源、来源轮次、关联赛程轮次、开战日期与登记时间。普通接口不返回精确开战时分；CFA 与不战的具体开战时间
仅通过自建互刷系统的 `GET /api/farm-system/external-schedules` 获取，该接口要求独立互刷账号登录且角色为
`creator` / `admin`。

### 4.2 API 实现文件

- 路由定义：`api_server/routes.py`、`api_server/alliance_routes.py` — 从 `farm_stats` 表直接读取，毫秒级响应
- 业务逻辑：`modules/coc_sync/clashking/farm_stats.py` — 去速本算法和统计逻辑
- 数据缓存：`shared/db/connection.py` — `farm_stats` 表 DDL + 迁移
- 定时同步：`scripts/sync_farm_stats.py` — 从 COC API 拉取数据写入缓存表

---

## 5. 可切换去速本算法

### 5.1 双方对位阶段推算（`position`，默认）

```text
输入：部落战双方成员列表（按 mapPosition 升序）
输出：本方成员去速本后的大本分布和速本候选

1. 合并双方成员并按 mapPosition 升序排列。
2. 第一个成员的大本作为当前阶段。
3. 后续遇到更低大本时进入下一阶段；遇到不低于当前阶段的大本时保持当前阶段。
4. 对方成员只参与阶段判断；只记录本方成员的结果。
5. 本方实际大本高于阶段大本时，差值记为速本度。
```

该模式会随当场双方阵容和对位变化，能够保留不同互刷营之间的匹配结构差异。

### 5.2 固定 50 人标准（`fixed_reference`）

```text
输入：本方部落战成员列表
输出：去速本后的大本分布和速本候选

1. 按 mapPosition 读取本方成员排名。
2. 用固定 50 人标准查询该排名对应的标准本。
3. 实际大本高于标准本：
   - 去速本等级记为标准本；
   - 速本度记为“实际大本 - 标准本”；
   - 加入候选名单。
4. 实际大本不高于标准本：
   - 去速本等级保留实际大本；
   - 速本度为 0；
   - 不加入候选名单。
5. 用全部本方成员的去速本等级计算分布与平均大本。
```

算法不读取对方阵容，因此对手的配本和对位异常不会改变结果。人数不足 50 时只处理实际存在的排名；
超过 50 的排名没有固定标准，不参与去速本计算。

两种算法均在 `modules/coc_sync/clashking/farm_stats.py` 中保留为纯函数，由统一分发函数根据后台配置调用。
API、缓存表和前端不感知具体算法。

## 6. 数据架构

### 6.1 缓存策略

为避免每次请求都实时调 COC API（8 个部落 × 2 次 API = 16 次调用，耗时 8+ 秒），采用**定时缓存 + 读库**方案：

```
┌──────────────┐     定时拉取      ┌─────────────┐     读库      ┌──────────────┐
│ COC 官方 API  │ ←────────────── │ sync_farm_  │ ──────────── │  farm_stats  │
│ 16 次/周期    │                │ stats.py    │              │  缓存表       │
└──────────────┘                 └─────────────┘              └──────┬───────┘
                                                                     │
                                                              GET /api/clan/
                                                              farm-config
                                                                     │
                                                              ┌──────┴───────┐
                                                              │  routes.py   │
                                                              │  毫秒级响应   │
                                                              └──────────────┘
```

- **响应速度**：8 秒 → 3.8 毫秒（快 2000+ 倍）
- **刷新频率**：定时脚本每 30 分钟拉取一次
- **数据新鲜度**：前端显示"数据更新于"时间戳

### 6.2 同步脚本

```bash
# 单次同步
python3 scripts/sync_farm_stats.py

# 后台循环模式（每 30 分钟）
source .env && nohup python3 scripts/sync_farm_stats.py --loop > /dev/null 2>&1 &

# 自定义间隔（分钟）
python3 scripts/sync_farm_stats.py --loop --interval 60
```

### 6.3 数据流（完整）

```
┌─────────────┐     ┌─────────────────┐     ┌──────────────────┐
│  uni-app     │     │  FastAPI 后端    │     │  COC 官方 API     │
│  farm.vue    │     │  routes.py      │     │  api.clashofclans │
└──────┬───────┘     └────────┬────────┘     └────────┬─────────┘
       │                      │                       │
       │ GET /api/clan/farm-config (毫秒级)            │
       │─────────────────────>│                       │
       │                      │ SELECT farm_stats     │
       │                      │ 直接从缓存表读取       │
       │<─────────────────────│                       │
       │  返回 JSON            │                       │
       │                      │                       │
       │ 渲染页面              │                       │
```

**定时刷新链路**（后台异步）：

```
┌─────────────┐     ┌─────────────────┐
│ sync_farm_  │     │  COC 官方 API     │
│ stats.py    │     │  api.clashofclans │
└──────┬──────┘     └────────┬─────────┘
       │                      │
       │ GET /clans/{tag}/members  (×8)
       │──────────────────────>│
       │<──────────────────────│
       │ GET /clans/{tag}/currentwar  (×8)
       │──────────────────────>│
       │<──────────────────────│
       │                      │
       │ 去速本算法 + INSERT INTO farm_stats
       │──────────────> farm_stats 表
```

---

## 7. 实现计划

### 7.1 后端变更

| 序号 | 文件 | 变更内容 |
|------|------|----------|
| 1 | `config/settings.yaml` | 为所有 clan 添加 `category` 字段 |
| 2 | `config/__init__.py` | 确保 CLANS 导出包含 category 字段，新增辅助函数 `get_farm_clans()` |
| 3 | `config/loader.py` | 校验 category 字段合法性 |
| 4 | `modules/coc_sync/clashking/farm_stats.py` | **新建**：实现去速本算法、部落成员统计、战争数据拉取（走 COC 官方 API） |
| 5 | `api_server/routes.py` | 新增 `GET /api/clan/farm-config` 路由（从 farm_stats 缓存表读取） |
| 6 | `shared/db/connection.py` | 新增 `farm_stats` 表 DDL + 迁移逻辑 |
| 7 | `scripts/sync_farm_stats.py` | **新建**：定时同步脚本，从 COC API 拉取数据写入缓存表，支持 `--loop` 循环模式 |

### 7.2 前端变更

| 序号 | 文件 | 变更内容 |
|------|------|----------|
| 1 | `uni-app/pages/clan/clan.vue` | TopBar 新增"互刷"按钮 |
| 2 | `uni-app/pages/clan/farm.vue` | **新建**：互刷部落页面，展示实时/去速本配置表格 + 数据更新时间 |
| 3 | `uni-app/utils/api.js` | 新增 `getFarmConfig()` 函数 |
| 4 | `uni-app/pages.json` | 注册新页面路由 |

### 7.3 数据库变更

```sql
CREATE TABLE IF NOT EXISTS farm_stats (
    clan_tag     TEXT PRIMARY KEY,
    clan_name    TEXT,
    category     TEXT DEFAULT 'farm',
    member_count INTEGER DEFAULT 0,
    stats_json   TEXT NOT NULL,    -- 完整 JSON（含 realtime + despeed）
    updated_at   TEXT
);
```

填坑号长期登记另建表，不设置到 `accounts` 的外键，保证尚未进入联盟或暂时离开的填坑号仍能保留：

```sql
CREATE TABLE IF NOT EXISTS farm_fill_accounts (
    account_number TEXT PRIMARY KEY,
    player_tag TEXT NOT NULL,
    account_name_snapshot TEXT,
    town_hall_level_snapshot INTEGER,
    source_clan_text TEXT,
    source_clan_tag TEXT,
    source_checked_text TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    source_doc_id TEXT NOT NULL,
    source_sheet_id TEXT NOT NULL,
    source_sheet_title TEXT,
    imported_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    note TEXT
);
```

首次导入使用 `scripts/import_farm_fill_accounts.py`，默认 dry-run，必须提供预期行数和唯一玩家数
复核来源后才追加 `--apply`。该脚本不进入调度器；后续身份变更通过显式管理操作完成。

### 7.4 依赖

- COC 官方 API（需 `COC_API_TOKEN` 环境变量）
- SQLite 数据库（`data/league.db`）
- 前端复用现有 TopBar 组件和 API 封装

---

## 8. 注意事项

1. **API 限流**：COC 官方 API 有速率限制，同步脚本串行调用每个部落的成员 + 部落战 API（共 16 次），间隔 0.3 秒。建议同步间隔不低于 30 分钟。

2. **缓存策略**：API 路由直接从 `farm_stats` 表读取，响应时间约 3-4 毫秒。数据由 `scripts/sync_farm_stats.py` 定时刷新，推荐每 30 分钟执行一次。

3. **小程序兼容**：
   - 不要使用 `<style scoped>`，小程序中 scoped 会导致 scroll-view 内样式失效
   - 不要嵌套 `scroll-view`（scroll-y 内再套 scroll-x），小程序不支持
   - 表格使用普通 `view` + `flex` 布局，表头在 scroll-view 外面

4. **错误处理**：
   - 单个部落 API 调用失败时，该部落在返回中标记 `error` 字段，不阻塞其他部落
   - 部落战状态为 `preparation` 或 `inWar` 时均计算去速本；状态为其他值时显示"当前无部落战"。若 `currentwar` 请求失败，`despeed.error` 保留错误信息，前端提示重新同步，避免与无战争混淆。
   - 缓存表为空时，API 返回 `{"clans": [], "updated_at": null}`

5. **配置兼容**：`category` 字段为可选，缺失时默认 `"normal"`，确保向后兼容。

6. **编译部署**：修改前端代码后需执行 `npm run build:mp-weixin` 重新编译，再用 `sync-to-local.sh` 同步到本地微信开发者工具。

7. **COC API 字段命名差异**：
   - `GET /clans/{tag}/members` 返回的成员字段为 `townHallLevel`（大写 H）
   - `GET /clans/{tag}/currentwar` 返回的成员字段为 `townhallLevel`（小写 h）
   - 去速本算法从 `currentwar` 读取数据，必须使用 `townhallLevel`，否则 TH 永远为 0
