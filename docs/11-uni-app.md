# uni-app 微信小程序文档

## 概述

`uni-app/` 是基于 [uni-app](https://uniapp.dcloud.net.cn/) 框架开发的微信小程序，为"苍穹联赛"提供移动端管理入口。支持微信一键登录、游戏账号绑定、成员查看等功能。

### 当前审核相关实现（2026-10）

- 登录前必须由用户主动勾选同意项；《用户协议》和《隐私政策》分别通过 `pages/legal/` 页面打开，未同意时不会调用微信登录或读取账号资料。
- 2026-10-15 隐私政策已补充微信平台授权、剪切板实际用途和保存规则，同意记录提升为
  `privacyConsent=v3`；旧版本用户升级后需重新主动勾选，不能静默沿用旧同意。
- 微信登录只提交 `uni.login()` 取得的临时 code；登录成功后，昵称为空的用户会进入可跳过的“创建身份”页。
  页面先调用微信 `wx.requirePrivacyAuthorize` 同步平台《用户隐私保护指引》授权；用户同意后才自动聚焦微信原生
  `input type="nickname"`，避免未授权时组件静默降级为普通文本框。拒绝授权、旧基础库不支持或接口异常时，
  页面不阻断流程，仍允许手工填写或暂不设置。微信后台必须如实声明“收集你的昵称、头像”和“读取你的剪切板”。
  用户点一次微信提供的昵称后，经微信昵称校验自动保存并继续；
  实现必须在 `blur` 事件中读取并暂存 `event.detail.value`，再在 `nicknamereview` 通过后提交，不能依赖 `input`
  事件次数或固定延时猜测微信弹层的完成时机。微信推荐昵称从空值一次性填入后，页面主动收起键盘触发 `blur`；
  对能上报完整 `input` 值但未触发审核事件的客户端，保留一次幂等自动保存兜底；手动逐字输入不进入该兜底。
  不支持昵称审核事件的旧基础库在 `blur` 后直接保存。微信开发者工具可能只在原生输入层显示推荐昵称，却不向
  Vue 页面完整派发 `input` / `blur` / `nicknamereview`，因此“一次选择并自动保存”以真机测试为验收依据；
  2026-10-13 已在真机验证通过。开发者工具和异常事件链路仍可使用手动保存。
  手动填写和“暂不设置”作为兼容入口。昵称只用于联盟成员和申请列表展示，不参与登录及权限判断；
  当前不采集头像，管理页允许用户后续修改昵称。
- 管理页不直接展示完整 OpenID，仅向已登录用户提供“复制OpenID”按钮，便于运营方定位账号；发布前需在微信公众平台隐私保护指引中声明“剪切板：用于复制当前用户的账号标识”。
- `manifest.json` 显式关闭 `uniStatistics`，避免在用户同意隐私政策前启动第三方统计采集。
- 部落 Tab 顶部主功能为“概览 / 战营 / 互刷”；“概览”内部提供“部落 / 成员”次级页，默认显示全部自有部落概览卡片。概览卡片在四项数据下方显示部落战与都城状态；单部落详情也在同一 Tab 页内展示，因此始终保留原生底部 TabBar。互刷子页提供“部落 / 成员 / 场次”三个入口；场次记录由普通联盟只读接口提供，所有拥有当前联盟查看权的成员和分享查看者可见。互刷区域分享时保留当前子标签（`farm_tab=clans|members|sessions`），因此分享“场次”会直接打开“场次”而非默认的“部落”；没有该参数的旧链接仍默认打开“部落”。
- 战斗页固定提供“部落战”“联赛数据”“联赛点名”三个入口；无对应数据时展示空状态而不隐藏入口。联赛数据和单部落详情统一按当前联盟月度联赛队伍配置读取。
- 全局联盟切换弹层顶部固定提供“创建联盟”和“管理联盟列表”。未登录用户点击创建时先进入登录；
  登录后仍由后端 `can_create` 控制是否可创建。联盟分为“我的联盟”和“浏览过的联盟”，各自按最近
  访问时间排序，浏览历史最多 50 条。管理列表支持删除浏览历史、退出成员关系或由首领软删除联盟。
- 管理页已经移除免费联盟的独立“我的部落”灰度卡片。“我的部落”只作为免费联盟默认名称出现在左上角“我的联盟”
  列表中。免费、付费和内部联盟统一使用“管理联盟 / 管理部落”，套餐只控制部落数量、刷新质量和功能权益。
- 部落概览为空且当前用户具备管理权限时显示“添加第一个部落”；已有部落时在列表底部显示“管理
  部落”。两者进入统一的部落管理页，可添加部落、修改实战/战营/互刷/偷矿标签、上下调整顺序和
  软移除部落。类型、别名和移除使用相互分隔的独立点击区，危险操作与普通编辑操作保持额外间距。
  普通成员不显示入口；免费套餐最多 1 个，付费套餐按后端配额，内部套餐保持只读。
- M6～M9 新增管理员/首领可见的“管理联盟”和超级管理员可见的“超级管理”子页：联盟页展示认证状态、保留的人工
  认证按钮、被移除成员的加入申请、OpenID 添加成员、成员角色/首领移交和有效付费部落增减。管理联盟首页只展示
  待处理申请数、成员数和部落数；新页面分享采用登录后自动加入，不再显示邀请生成或邀请历史列表。
  成员管理页支持通过 OpenID 添加并设置初始权限，也可按昵称、玩家标签、成员记录 ID 或权限搜索全部成员；超级管理首页
  只保留平台统计、创建联盟，以及“平台设置”“管理所有联盟”“联盟多认证管理”“审计日志”四个入口。平台设置页只维护免费联盟开放和同步队列；
  完整联盟列表在独立页面按名称或标识搜索并进入详情，多认证与平台审计也分别使用独立的可搜索列表页。平台联盟详情只保留摘要和
  管理入口；成员、部落、联赛、套餐权益、联盟状态和联盟操作记录分别进入超级管理专用页面，人工认证并入平台部落管理页。
  超级管理允许同一部落人工认证给多个联盟，不覆盖原认证；
  重复关系显示为“多联盟认证”，并可进入各联盟逐个撤销。普通联盟管理端无权处理认证冲突，须联系超级管理员。
  后端已部署，生产编译已通过，但尚未随微信版本上传发布。
- 联赛实时看板采用“参赛部落 → 单部落详情”的两层结构；详情内再切换战斗日和联赛总览，完整设计见 `docs/19-cwl-live-dashboard.md`。
- 本文件下方明确标记为“旧架构”或“待开发功能”的章节仅保留作历史记录，不代表当前页面状态。

- **AppID**: `wx6a46dda85a013a34`
- **框架**: uni-app (Vue 2)
- **后端 API**: `https://api.skycoc.cc`
- **UI 主题**: 暗色风格
- **部署状态**: ✅ 正式域名后端已启用
- **架构状态**: ✅ 原生 TabBar 多页架构（4 个主页：部落/战斗/账号/管理）

### 发布版本显示

- Git annotated Tag 是唯一的发布版本身份，例如 `v1.1.1`；小程序版本号去掉前缀，为 `1.1.1`。
- 发版前运行 `venv/bin/python scripts/prepare_release_version.py vX.Y.Z`，它同步根目录 `VERSION`、`manifest.json`、包元数据及 `config/release.js`；这些文件必须与最终 Tag 一致后才能构建。
- 微信官方 `miniprogram-ci` 已用于服务器预览和上传；上传脚本强制读取统一版本号、校验本地/远端 Tag，并绕过服务器代理直连微信。审核和正式发布仍在微信公众平台人工确认。
- 管理页“关于与版本”显示小程序内置版本，并请求公开的 `/api/system/version` 显示统一服务版本和运行状态；请求失败时回退 `/api/ping`，不阻塞查看。普通用户只看版本与服务状态，`role=admin` 的用户额外看到 API、调度器的短 commit、心跳及启动时工作区告警。组件不一致表示发布尚未完整部署或有服务未重启。

---

## 文件结构

```
uni-app/
├── manifest.json              # 小程序配置（AppID、权限等）
├── pages.json                 # 页面路由 + TabBar 配置
├── App.vue                    # 应用入口（全局样式、全局状态）
├── main.js                    # Vue 入口
├── uni.scss                   # 主题色变量
├── package.json               # Node.js 依赖 + 编译脚本
├── vue.config.js              # Webpack 构建配置（UNI_INPUT_DIR、输出目录）
├── postcss.config.js          # PostCSS 配置
├── pages/
│   ├── clan/
│   │   ├── clan.vue           # 部落主页（TabBar 页，四入口编排）
│   │   └── components/        # 概览、单部落详情、成员、战营、互刷内嵌组件
│   ├── war/
│   │   ├── war.vue            # 战斗主页（TabBar 页，自定义顶栏）
│   │   ├── check-in.vue       # 联赛点名内嵌组件（集结检查/出刀提醒）
│   │   ├── current-detail.vue # 当前普通部落战详情
│   │   ├── cwl-detail.vue     # CWL 战斗日与联赛总览详情
│   │   └── detail.vue         # 历史战绩详情（子页，原生导航栏）
│   ├── account/
│   │   └── account.vue        # 账号主页（TabBar 页，自定义顶栏）
│   ├── settings/
│   │   ├── settings.vue       # 管理中心（账号、联盟管理入口、其他管理）
│   │   ├── cwl-settings.vue   # 当前联盟月度联赛队伍配置
│   │   ├── alliance-management.vue # 当前联盟统计与各管理功能入口
│   │   ├── alliance-settings.vue # 联盟名称、套餐摘要、退出与删除
│   │   ├── alliance-list-management.vue # 我的联盟、浏览历史、退出与删除
│   │   ├── clan-management.vue # 当前联盟部落增删、标签与顺序管理
│   │   ├── platform-management.vue # 超级管理首页：概览、创建、搜索和联盟列表
│   │   ├── platform-alliance-detail.vue # 超级管理单联盟摘要和专用管理入口
│   │   ├── platform-alliance-members.vue # 平台专用成员与权限管理
│   │   ├── platform-clan-management.vue # 平台专用部落、别名、排序与人工认证
│   │   ├── platform-cwl-settings.vue # 平台专用月度联赛队伍配置
│   │   ├── platform-alliance-plan.vue # 平台专用套餐权益调整
│   │   ├── platform-alliance-status.vue # 平台专用停用、恢复与删除
│   │   ├── platform-alliance-audit.vue # 单联盟最近审计记录
│   │   └── platform-settings.vue # 免费开放与同步队列
│   ├── login/
│   │   └── login.vue          # 微信登录页（已有，整合到管理流程）
│   └── bind/
│       └── bind.vue           # 游戏账号绑定页（已有，整合到管理流程）
├── components/
│   └── TopBar.vue             # 自定义顶部栏组件（预留 buttons props）
├── utils/
│   └── api.js                 # API 请求封装
├── patches/
│   └── apply-patches.sh       # 依赖补丁脚本
├── dist/                      # 编译产物（不提交 git）
│   └── build/mp-weixin/       # 微信小程序原生代码
├── sync-to-local.sh           # Mac 本地同步脚本
└── .gitignore
```

---

## 页面架构

### 整体布局模型

采用**三层布局**：

```
┌──────────────────────────────────┐
│ 状态栏（系统，微信自动处理）        │
├──────────────────────────────────┤
│  上控制区域（自定义顶栏）          │  ← 每个主页面不同
│  按钮右对齐，后续按页面功能设计    │     主页面无 < 返回
├──────────────────────────────────┤
│                                  │
│       中间展示区域                │  ← 各页面不同，后续设计
│                                  │
├──────────────────────────────────┤
│  下控制区域（原生 tabBar）        │  ← 全局固定 4 按钮
│  [部落]  [战斗]  [账号]  [管理]   │
│  (系统自动处理 iPhone 底部安全区)  │
└──────────────────────────────────┘
```

### TabBar 设计

使用 uni-app 原生 `tabBar` 实现底部 4 个固定按钮，始终可见（除子页面外）：

| 按钮 | 对应页面 | 职责 |
|------|---------|------|
| **部落** | 部落主页 | 部落信息、成员列表、部落动态 |
| **战斗** | 战斗主页 | 联赛战绩、战斗记录、排名 |
| **账号** | 账号主页 | 个人信息、绑定管理、我的数据 |
| **管理** | 管理中心 | 微信登录/绑定、自建互刷系统入口、联盟管理入口、关于与版本、退出登录 |

> **方案选择**：使用 uni-app 原生 `tabBar`（方案 A），而非完全自定义。原因：
> 1. 原生切换动画流畅，页面状态自动缓存
> 2. uni-app 自动处理跨平台适配（iOS/Android App、各小程序平台）
> 3. 开发量少，代码量少
> 4. 不需要动态隐藏 TabBar 或角标等高级功能

小程序默认启动页为“战斗”。`pages.json` 将 `pages/war/war` 放在页面列表首位；
底部 TabBar 保持四项，当前排列为“部落、战斗、账号、管理”。

### 页面内导航层级规范

页面内功能切换统一区分两种视觉层级，不混用选中样式：

| 层级 | 使用位置 | 默认样式 | 选中样式 |
|------|----------|----------|----------|
| **主功能入口** | 自定义顶栏右侧，例如部落页“概览 / 战营 / 互刷”和“部落战 / 联赛数据 / 联赛点名” | 图标加文字，横向紧凑排列 | 蓝色文字和图标、半透明蓝色圆角背景 |
| **内容区次级页面** | 当前主功能内部的并列页面，例如“概览”内的“部落 / 成员”、互刷“部落 / 成员 / 场次”、“集结检查 / 出刀提醒”和“战斗日 / 联赛总览” | 内容区顶部等宽横向 Tab、深色背景、灰色文字 | 蓝色文字、字重加粗、底部蓝色横线；不再使用圆角背景 |

内容区次级 Tab 的实现约束：

- 固定在当前内容区域顶部，位于数据更新时间、卡片或表格之前；
- 标签栏铺满内容区域且不设置左右内边距；各项使用 `flex: 1` 等宽分布，文字在各自区域水平、垂直居中，整个区域均可点击，触控高度保持约 `72–76rpx`；
- 默认只显示文字，不重复添加 emoji，避免字体基线和视觉重心不一致；
- 使用底部分隔线承接内容，激活横线建议为 `4rpx`，并铺满当前标签单元格宽度；主题色使用 `#4a90d9` 或同级亮蓝色；
- 切换只替换当前内容区域，不应离开所属 TabBar 主页面，因此底部四项主导航保持可见；
- 第三级选择（例如第 1～7 场）数据项较多时，可使用横向滚动的小标签，不强制套用等宽次级 Tab。

当前已采用该规范的页面包括部落概览“部落 / 成员”、互刷“部落 / 成员 / 场次”、联赛点名“集结检查 / 出刀提醒”和联赛详情“战斗日 / 联赛总览”。新增同级切换时应复用相同结构、色值和尺寸，避免每个业务页面单独设计一套标签样式。

### 页面清单 & 路由

| 路由 | 页面 | 类型 | TabBar | 顶部栏 |
|------|------|------|--------|--------|
| `pages/clan/clan` | 部落主页（含概览〔部落/成员〕、战营、互刷和单部落详情） | Tab 页 | ✅ 部落 | 自定义顶栏 |
| `pages/war/war` | 战斗主页（含部落战/联赛数据/联赛点名） | Tab 页 | ✅ 战斗 | 自定义顶栏 |
| `pages/account/account` | 账号主页 | Tab 页 | ✅ 账号 | 自定义顶栏（按钮后续设计） |
| `pages/settings/settings` | 管理中心 | Tab 页 | ✅ 管理 | 自定义顶栏 |
| `pages/settings/cwl-settings` | 当前联盟联赛设置 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/alliance-management` | 当前联盟管理 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/alliance-settings` | 当前联盟设置 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/alliance-list-management` | 个人联盟列表管理 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/clan-management` | 当前联盟部落管理 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-management` | 平台运营首页 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-alliance-detail` | 平台联盟详情 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-alliance-members` | 平台联盟成员与权限 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-clan-management` | 平台联盟部落管理 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-cwl-settings` | 平台联盟联赛设置 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-alliance-plan` | 平台联盟套餐权益 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-alliance-status` | 平台联盟状态 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-alliance-audit` | 平台联盟操作记录 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/settings/platform-settings` | 平台设置 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/war/detail` | 战绩详情 | 子页 | ❌ | 原生导航栏 `< 返回` |
| `pages/war/current-detail` | 当前普通部落战详情 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/war/cwl-detail` | CWL 单部落详情 | 子页 | ❌ | 自定义顶栏 `< 返回` |
| `pages/login/login` | 微信登录 | 子页 | ❌ | 原生导航栏 `< 返回` |
| `pages/bind/bind` | 绑定账号 | 子页 | ❌ | 原生导航栏 `< 返回` |

### 登录/绑定流程

登录和绑定整合到「管理」页面内：

```
用户进入小程序
    │
    ▼
TabBar「管理」页
    │
    ├── 已登录？──→ 显示微信账号、互刷入口、管理项和退出按钮
    │
    └── 未登录？──→ 显示登录入口（点击进入登录流程）
                      │
                      ▼
                  登录页（子页 navigateTo）
                      │
                      ├── 已绑定？──→ 返回管理页（显示用户信息）
                      └── 未绑定？──→ 绑定页（子页 navigateTo）
                                        │
                                        └── 完成 → 返回管理页
```

### 各页面职责 & 顶部栏预留

#### 1. 部落 `pages/clan/clan`

| 项目 | 内容 |
|------|------|
| **职责** | 部落概览、单部落详情、成员排序筛选、战营、互刷 |
| **顶栏标题** | 部落 |
| **顶栏按钮** | 🏠概览、⚔️战营、🔄互刷；选中项为蓝色文字/图标和浅蓝底 |
| **概览内容** | 概览区域顶部提供“部落 / 成员”两个等宽次级 Tab，默认显示自有部落概览卡片；成员列表在首次切换到“成员”时加载 |
| **其他功能** | 战营和互刷在首次激活时加载，并缓存本次会话数据 |

概览和单部落详情的完整字段、导航、分享和数据边界见 [20-clan-overview.md](20-clan-overview.md)。

#### 2. 战斗 `pages/war/war`

> 当前部落战的“全部自有部落汇总页 + 单部落详情页”方案见
> [18-current-war-dashboard.md](18-current-war-dashboard.md)。
>
> CWL 联赛的“参赛部落 + 单部落战斗日/联赛总览”方案见
> [19-cwl-live-dashboard.md](19-cwl-live-dashboard.md)。
>
> 联赛正式名单与成员到位检查见 [21-cwl-assembly-check.md](21-cwl-assembly-check.md)。

| 项目 | 内容 |
|------|------|
| **职责** | 当前部落战、每部落最近15场普通战争、按月份回看的联赛战斗日与联赛总览、当月联赛集结检查与出刀提醒 |
| **顶栏标题** | 战斗 |
| **顶栏按钮** | 所有联盟固定显示部落战、联赛数据、联赛点名。当前子页使用与部落主页一致的蓝色文字和半透明圆角背景选中态 |
| **中间区域** | 部落战显示当前联盟部落战争摘要、筛选和单部落详情宽表；联赛先显示当前联盟按月配置的参赛部落，进入单队详情后切换战斗日/联赛总览；苍穹联赛点名在战斗 TabBar 主页面内切换集结检查/出刀提醒，其他联盟在该入口显示无数据空状态 |

正常进入或重新启动小程序时，战斗主页固定默认打开“部落战”。分享路径显式携带 `tab=league` / `tab=check-in` 时可按链接打开对应子页；从联赛详情返回列表时，仅使用当前小程序会话内的临时状态恢复“联赛数据”，不得写入本地持久缓存，以免下次冷启动被旧状态覆盖。

战斗页的“部落战”“联赛数据”“联赛点名”入口对所有已加入联盟保持固定可见，不能因为当前联盟尚未配置相应部落、尚未采集数据或暂未开放专属数据源而隐藏。数据为空时进入对应页面展示明确空状态；当前非苍穹联盟的联赛点名统一显示“当前无数据，联系管理员”，且不调用苍穹专属点名接口。该规则只约束业务数据入口，管理设置等权限敏感入口仍按联盟角色控制。

只有当前战争汇总页和当前战争详情页在进入、返回前台时立即读取后端缓存；停留期间每 1 分钟读取一次。当前战争详情比较响应的 `updated_at`（兼容现有 `synced_at`），时间未变化时保留原数据对象，不触发攻防宽表整表重绘。
页面隐藏或卸载后停止轮询。该前端轮询不直接请求 COC；后端 `current_wars` 每 2 分钟检查一次，战斗日每 2 分钟、准备日通常每 30 分钟（开战前 30 分钟内每 2 分钟）、无战争 / 已结束每 5 分钟、CWL 跳转状态每 30 分钟更新缓存。

部落战内容区使用下拉菜单切换“当前部落战 / 具体部落最近15场”。每个历史选项使用“完整部落名 · 业务分类 · 最近15场”，以区分多个互刷部落。历史列表进入时只拉一次轻量摘要，不执行分钟轮询；部落由顶部下拉菜单确定，筛选面板只保留胜、平、负条件。单场详情复用 `current-detail.vue`，传入 `war_key` 后同样不轮询；列表分享和详情回退都保留 `clan_tag`。联赛内容区使用后端返回的月份选择，默认当前月；月份列表只读取历史分组的完整性元数据，不预解析低频历史战争。联赛详情把“战斗日”和“联赛总览”拆成两个按需响应：默认进入只请求战斗日，首次切到总览时才请求并缓存四张总览表，之后每分钟只刷新当前可见子页，不重复下载另一个子页；每个子页分别保存最近一次 `updated_at`，轮询时间未变化时不替换详情对象，避免宽表无效重绘。只有当前月的参赛部落预览和单部落详情执行分钟轮询，历史月份首次进入时才读取该月固定缓存，分享链接必须保留月份和详情子页。

战斗主页内嵌的联赛点名组件默认打开“出刀提醒”，按当月 `league_teams.team_index` 固定顺序展示全部联赛队伍。处于战斗日的队伍显示倒计时和未出刀成员；当前轮次之前已结束场次的漏刀名单继续按轮次显示，但使用默认灰色且不计入当前未出刀汇总。尚未开启、准备中、已结束或同步异常的队伍保留部落卡片并显示对应状态占位，不从列表隐藏，也不误显示“全员已出刀”。每个部落可独立折叠，首次进入时全部展开，缓存自动刷新后保留当前折叠状态。只统计各轮实际上阵成员，前端每 1 分钟读取现有 `cwl_live` 缓存，倒计时每秒本地更新。

“联赛数据”的参赛部落卡片在部落标题下使用同一行展示“首领 / 联赛管理”。首领优先取正式表生成时的 COC 完整昵称，缺失时回退 `league_teams.leader` 配置简称，两者都为空才由快照任务补查一次 COC；它们代表同一人，不重复展示。联赛管理取当月正式名单抬头的 `manager`，与首领是不同概念。

“集结检查”第一层显示当月全部联赛部落卡片及正式、到位、未到、替补到位/总数、额外人数，并在卡片和详情头部显示部落标签、首领、联赛管理。点击部落标签复制 `clan_tag` 并阻止卡片跳转，点击卡片其他区域在同一 TabBar 页面内显示单部落详情；红色为正式名单中未到位，绿色为正式名单和替补均未包含的当前成员，默认色为正式成员已到位。替补在详情中单独显示为黄色“替补已到”或灰色“替补未到”，不计入正式到位、正式未到或额外成员。详情展示昵称、职位和大本等级，不展示官方接口不存在的最近登录时间。前端每 1 分钟读取 `cwl_assembly` 缓存，不直接读取腾讯文档或调用 COC。该组件必须留在 `pages/war/war` 内，确保微信原生底部四项 TabBar 始终可见。

“部落 → 互刷 → 成员”是公开的清退辅助页。每个互刷部落固定展示去速本候选、当前填坑号和
相对最不活跃 5 人三段名单；没有战争时仅去速本段显示空态，另外两段继续可用。填坑号使用独立
名单展示，不在速本候选中增加额外保护标签；不活跃名单本身排除填坑号和首领。页面文字统一使用
“最近数据活动/未检测到活动”，不得把推断值称为官方“上次登录”。三段名单使用同一组低亮度
暗色表格规范：相同边框、圆角、表头底色、分隔线和文字层级；填坑号与不活跃名单保留双行内容，
但补充与去速本表一致的表头，主要数据使用暗灰白，辅助信息使用灰蓝色，不用黄色等告警色强调。

微信真机不会自动把内嵌自定义组件主机节点拉伸到父级剩余高度。战斗主页必须为联赛点名组件主机显式设置 `flex: 1`、`height: 0` 和 `min-height: 0`，组件根节点再使用 `height: 100%`；否则次级 Tab 因固定高度可见，但其下方的加载状态、摘要和列表会被压缩为空白。此约束同样适用于后续嵌入 TabBar 主页面的全高滚动组件。

#### 3. 账号 `pages/account/account`

| 项目 | 内容 |
|------|------|
| **职责** | 个人信息展示、数据统计 |
| **顶栏标题** | 账号 |
| **顶栏按钮（预留）** | 后续根据功能确定，如：编辑 |
| **中间区域（后续设计）** | 用户卡片 + 个人数据 + 历史记录 |

#### 4. 管理 `pages/settings/settings`

| 项目 | 内容 |
|------|------|
| **职责** | 微信登录/绑定、互刷联盟系统入口、联盟管理入口、其他管理、关于与版本、退出 |
| **顶栏标题** | 管理中心 |
| **顶栏按钮** | 不单独增加按钮，继续使用全局联盟切换入口 |
| **中间区域** | 已登录：互刷联盟系统卡片 + 微信账号卡片 + 其他管理列表 + 退出登录；未登录：微信登录入口 + 互刷联盟系统卡片 |

已登录时，微信账号卡片明确以“已绑定 COC 账号”说明游戏昵称和玩家标签的语义；完整 OpenID
不显示，只提供“复制OpenID”按钮。互刷系统采用独立账号和令牌，与微信登录完全隔离。管理中心保留原有
“互刷系统 / 互刷联盟系统 / 进入系统”卡片入口：已登录时位于微信账号卡片之前，未登录时位于登录和协议区域之后；
此入口对微信登录前后都显示，不依赖微信账号、当前联盟或联盟管理权限。点击后使用独立互刷系统账号登录（已有有效令牌则跳过登录），
登录成功直接进入 CFA 与不战开战时间页，优先突出下一场尚未开战的最近排期。精确时间只通过独立互刷系统 API 向
`creator` / `admin` 账号开放；普通联盟场次页只显示日期。原自建互刷系统的账号、部落、登记和监控测试管理页面暂不注册到 `pages.json`。

自建互刷系统的 API 和数据库底座仍保留，生产是否可进入及是否可执行登记分别受功能开关控制。
登记页、部落管理和系统首页的设计与实现记录仅作为后续可能恢复的功能背景；这些页面当前未注册到小程序路由，
不得据历史部署状态推断它们当前可见或可用。开战时间页使用独立互刷账号 API，需由部署版本确认已发布后才能在真机验证。

“其他管理”固定先显示“管理账号”，随后依权限显示“管理联盟”和“超级管理”，最后显示
“关于与版本”；重排只改变展示顺序，不改变各入口原有权限判断。

设置首页不再直接显示“管理联赛部落”，该入口移入“管理联盟”首页，按当前联盟角色控制，
仅 `admin / leader` 可进入；进入后的子页标题仍为“联赛设置”。子页支持当前月和下月、
显式创建下月联赛、复制上月、增删队伍、切换 `combat / shell`、调整顺序和确认。页面布局参照
“部落概览 → 管理部落”：完整列出当月联赛队伍，左侧上下调整顺序，每行提供编辑和删除；编辑可修改
部落 Tag、显示名称、队伍别名与类别。官方分组出现后页面只读，
仅保留“纠正 Tag”入口；纠正必须同时填写新 Tag 和原因，后端记录操作人及前后值。
“战斗 → 联赛数据”列表底部同样向 `admin / leader` 提供“管理联赛部落”入口，进入同一个
联赛设置页。当月没有任何联赛部落时，空状态改为“创建第一个联赛部落”；普通成员只看到
联系管理员的提示。从设置页返回后必须重新读取当月联赛队伍，包括原列表为空的场景。

“管理联盟”只对当前联盟的管理员和首领显示。首页与“超级管理”采用一致的总览入口模式，展示部落、成员、
待处理申请数量，下面以独立入口卡片进入联盟设置、管理部落、管理联赛部落、管理联盟成员和加入申请。
联盟设置页承载联盟名称、套餐摘要、退出和删除。新页面分享不再生成令牌或邀请：接收者登录后自动以普通成员
加入；加入申请入口保留给被移除成员等需要审核的情况。管理员可批准申请并移除普通成员；只有首领可设置或
取消管理员、移交首领、修改名称和删除联盟。普通成员在“管理联盟列表”中退出，不显示“管理联盟”入口。

“管理联盟”首页提供独立的“管理部落”入口；另一个入口仍为部落概览底部的
“添加第一个部落 / 管理部落”。管理部落页承载部落增删、业务标签、排序、逐部落认证、
同步状态和套餐允许的主动刷新。认证按钮当前仍只弹出人工认证说明。免费版受 3 个部落上限约束，普通会员和高级会员均为 10 个；免费版与普通会员显示按需刷新，高级会员由后台高频自动刷新。初始化或刷新任务执行期间每 5 秒读取本地任务状态，不从前端直连 COC。

新版前端已经迁移到通用部落管理接口。免费专用 `/subscription` 后端接口暂时保留，待已发布小程序
完成升级后再评估废弃，不能先行删除。

免费联盟的普通浏览页面提供独立主动刷新：部落概览/详情刷新部落资料和成员，成员页刷新成员，
当前部落战列表/详情刷新当前战况，当前月份 CWL 列表/详情刷新联赛实况。按钮统一使用
`PageRefreshButton.vue`，展示“刷新 / 正在刷新 / N 分钟后可刷新 / 刷新失败，显示上次缓存”，提交后
每 5 秒重新读取页面状态；只禁用按钮，不遮挡缓存内容。历史部落战、历史统计和互刷页面不提供直接刷新。
支持页面首次进入会检查一次是否到期，列表内部 `scroll-view` 与详情页下拉也调用同一刷新入口；三种触发
都只提交后台任务，命中共享冷却时继续显示缓存，停留页面不会周期创建外部刷新任务。
按钮是否出现完全以后端 GET 响应中的 `refresh.allowed` 为准，因此有效分享访客即使未登录也可按页面
访问权限提交；高级会员和 internal 联盟不显示按需刷新按钮。

“超级管理”只在后端返回超级管理能力时显示，普通用户即使构造页路径也会被平台 API 拒绝。入口统一使用“超级管理”文案。联盟删除采用两阶段操作：先停用，只有已停用联盟才显示“删除已停用联盟”；删除前必须输入完整联盟名称，完成后从普通联盟列表移除，但保留历史事实和审计。
左上角联盟下拉菜单始终按普通权限工作，超级管理员也最多通过该入口创建一个有效免费联盟。创建多个运营或测试联盟，以及不受套餐数量限制地管理任意联盟，只能在“设置 → 超级管理”中进行。

超级管理与普通联盟管理采用**成对但完全分离的页面边界**：普通页面只调用 `/api/alliances/{id}/...`
并使用当前联盟成员角色；平台页面使用 `platform-*` 路由，只调用 `/api/platform/alliances/{id}/...`
并由后端独立校验 `platform_admins`。超级管理员不被伪装为目标联盟成员，也不能通过给普通页面附加参数
获得跨联盟权限。两组页面可以复用无权限语义的视觉规范，但不得复用会切换权限模式的页面控制器。

后续修改成员、部落或联赛功能时，必须同时评估普通管理页和对应的超级管理页，逐项核对字段、状态、
校验、空状态和操作结果是否应保持一致；若因权限、套餐限制或审计要求刻意不同，须在同一变更的文档和
测试中明确差异。禁止只更新一侧后让另一侧静默落后。当前对应关系如下：

| 业务 | 普通管理页面 | 超级管理页面 | 关键差异 |
| --- | --- | --- | --- |
| 联盟成员 | `alliance-members.vue` | `platform-alliance-members.vue` | 普通页按 `admin / leader` 限权；平台页可跨联盟管理全部角色并显示 OpenID |
| 日常部落 | `clan-management.vue` | `platform-clan-management.vue` | 普通页执行套餐配额；平台页突破配额并提供人工认证 |
| 月度联赛 | `cwl-settings.vue` | `platform-cwl-settings.vue` | 普通页执行角色和套餐限制；平台页突破队伍数量限制并使用平台审计 |

平台联盟详情不再内嵌持续增长的成员、部落和审计列表，只显示联盟摘要以及上述专用页面、套餐权益、
联盟状态和联盟操作记录入口。平台部落管理页支持添加/移除、修改标签和别名、调整顺序与人工认证，
并明确显示“不受套餐数量限制”。

当前 uni-app/微信构建链会把部分页面 `<style scoped>` 编译为与 WXML 类名不匹配的属性选择器，导致
管理页整体样式失效。因此管理首页和联赛设置页使用普通页面级 `<style>`；如果以后恢复
`scoped`，必须同时检查对应 WXML 与 WXSS 的作用域标记确实一致，并完成真机回归。

### 页面切换关系

```
                    ┌──────────────┐
                    │   小程序启动   │
                    └──────┬───────┘
                           │
                    ┌──────▼───────┐
                    │   TabBar     │
                    │   [管理] 页   │  ← 进入后检测微信登录状态
                    └──────────────┘
                           │
              ┌────────────┼────────────┐
              ▼            ▼            ▼
         未登录         已登录        其他 TabBar 页
              │            │          可正常使用
              ▼            ▼
        login.vue     settings.vue
              │       （账号卡片+互刷入口+管理项+退出）
              ▼
         已绑定？──是──→ settings.vue
              │否
              ▼
         bind.vue
              │
              ▼
         settings.vue
```

### TopBar 组件接口（预留）

```javascript
// TopBar.vue props
{
  title: String,           // 标题文字，如 "部落"
  buttons: Array           // 右侧按钮列表，后续按页面需求传入
  // buttons 结构（预留）:
  // [
  //   { key: 'filter', icon: '🔍', action: 'onFilter' },
  //   { key: 'search', icon: '⏬', action: 'onSearch' }
  // ]
}
```

顶部栏通过 `$emit` 向上传递按钮点击事件，各页面自行处理：

```
┌──────────────────────────────────┐
│  部落                    🔍  ⏬  │  ← TopBar 组件
│                                  │     title="部落"
├──────────────────────────────────┤     buttons=[...]
│  中间内容（clan.vue）             │
```

### pages.json 配置草案

```json
{
  "pages": [
    {
      "path": "pages/clan/clan",
      "style": {
        "navigationStyle": "custom",
        "navigationBarTitleText": "部落"
      }
    },
    {
      "path": "pages/war/war",
      "style": {
        "navigationStyle": "custom",
        "navigationBarTitleText": "战斗"
      }
    },
    {
      "path": "pages/account/account",
      "style": {
        "navigationStyle": "custom",
        "navigationBarTitleText": "账号"
      }
    },
    {
      "path": "pages/settings/settings",
      "style": {
        "navigationStyle": "custom",
        "navigationBarTitleText": "管理中心"
      }
    },
    {
      "path": "pages/login/login",
      "style": {
        "navigationBarTitleText": "微信登录"
      }
    },
    {
      "path": "pages/bind/bind",
      "style": {
        "navigationBarTitleText": "绑定游戏账号"
      }
    },
    {
      "path": "pages/war/detail",
      "style": {
        "navigationBarTitleText": "战绩详情"
      }
    }
  ],
  "tabBar": {
    "color": "#8890a0",
    "selectedColor": "#4a90d9",
    "backgroundColor": "#1a1a2e",
    "borderStyle": "black",
    "list": [
      {
        "pagePath": "pages/clan/clan",
        "text": "部落"
      },
      {
        "pagePath": "pages/war/war",
        "text": "战斗"
      },
      {
        "pagePath": "pages/account/account",
        "text": "账号"
      },
      {
        "pagePath": "pages/settings/settings",
        "text": "管理"
      }
    ]
  },
  "globalStyle": {
    "navigationBarTextStyle": "white",
    "navigationBarTitleText": "苍穹联赛助手",
    "navigationBarBackgroundColor": "#1a1a2e",
    "backgroundColor": "#0f0f23"
  }
}
```

> **注意**：4 个 TabBar 页用 `navigationStyle: "custom"` 隐藏原生导航栏，自己画顶栏；子页面（登录/绑定/详情）用原生导航栏，自带 `<` 返回按钮。

---

## 现有页面说明（旧架构，待重构）

以下页面为当前已实现的页面，后续将按上述新架构重构：

### 1. 登录页 (`pages/login/login`)

**路由**: `/pages/login/login`

**功能**：
- 展示 App 名称和品牌标识
- 展示协议勾选框；协议链接可打开用户协议和隐私政策，未勾选时登录按钮不可用
- 点击"微信一键登录"按钮 → 调用 `wx.login()` 获取 code
- 用 code 调用后端 `POST /api/wechat/login` 换取 JWT token
- 登录成功后将 token 存入 `uni.storage`
- 首次登录（未绑定账号）→ 自动跳转绑定页
- 已绑定用户 → 跳转首页

**状态处理**：
| 场景 | 行为 |
|------|------|
| 登录成功 + 未绑定 | → 跳转绑定页 `/pages/bind/bind` |
| 登录成功 + 已绑定 | → 跳转首页 `/pages/index/index` |
| 登录失败 | 弹窗提示错误信息 |
| 非微信环境 | 提示"请在小程序环境中运行" |

---

### 2. 绑定页 (`pages/bind/bind`)

**路由**: `/pages/bind/bind`

**功能**：
- 填写游戏昵称 (`account_name`)
- 填写玩家标签 (`player_tag`，如 `#ABC123`)
- 至少填一项即可提交
- 调用 `POST /api/wechat/bind` 绑定
- 支持"暂不绑定，先看看"跳过

**表单校验**：
- 两项都为空 → Toast 提示"请至少填写一项"
- `player_tag` 不以 `#` 开头 → 弹窗确认后仍可提交
- 昵称最大 30 字符，标签最大 15 字符

---

### 3. 首页 (`pages/index/index`)

**路由**: `/pages/index/index`

**功能**：
- 展示用户信息卡片（昵称、游戏账号、角色）
- 功能入口菜单：
  - 👥 成员列表（待开发）
  - 🔗 绑定/修改游戏账号
- 退出登录（清除 token + 跳转登录页）
- `onShow` 时自动刷新用户信息（`GET /api/wechat/me`）

> ⚠️ 上述 3 个页面为当前已实现页面，将在新架构中：`index.vue` 废弃（功能拆分到 4 个主页面），`login.vue` 和 `bind.vue` 保留为管理流程子页。

---

## API 封装 (`utils/api.js`)

统一封装后端 API 调用，提供以下特性：

- **自动携带 token**: `needAuth=true` 时自动从 `uni.storage` 读取 token 并放入 `Authorization` header
- **401 自动处理**: token 过期/无效时自动清除本地状态并跳转登录页
- **统一错误提示**: 网络错误、业务错误统一处理

### 导出的方法

| 方法 | 对应接口 | 需要认证 |
|------|---------|---------|
| `wechatLogin(code)` | `POST /api/wechat/login` | ❌ |
| `getMyInfo()` | `GET /api/wechat/me` | ✅ |
| `getMyAlliances()` | `GET /api/me/alliances` | ✅ |
| `visitAlliance(id)` | `POST /api/me/alliances/{id}/visit` | ✅ |
| `joinAllianceByPageShare(id)` | `POST /api/alliances/{id}/join` | ✅ |
| `previewAllianceShare(token)` | `POST /api/alliance-shares/preview`（旧链接兼容） | ❌ |
| `openAllianceShare(token)` | `POST /api/alliance-shares/open`（旧链接兼容） | ✅ |
| `joinAllianceShare(token)` | `POST /api/alliance-shares/join`（旧邀请兼容） | ✅ |
| `requestAllianceJoin(id)` | `POST /api/alliances/{id}/join-requests` | ✅ |
| `getAllianceJoinRequests(id)` | `GET /api/alliances/{id}/join-requests` | ✅ 管理 |
| `getAllianceVerification(id)` | `GET /api/alliances/{id}/verification` | ✅ |
| `getAllianceManagedClans(id)` | `GET /api/alliances/{id}/managed-clans` | ✅ 管理 |
| `add/update/reorder/removeAllianceManagedClan(...)` | `/api/alliances/{id}/managed-clans...` | ✅ 管理 |
| `getAllianceUserMembers(id)` | `GET /api/alliances/{id}/user-members` | ✅ 管理 |
| `addAllianceUserMember(id, openid, role)` | `POST /api/alliances/{id}/user-members` | ✅ 管理 |
| `getPlatformAlliances()` | `GET /api/platform/alliances` | ✅ 超级管理 |
| `createPlatformAlliance(name)` | `POST /api/platform/alliances` | ✅ 超级管理 |
| `get/renamePlatformAlliance(...)` | `GET/PATCH /api/platform/alliances/{id}` | ✅ 超级管理 |
| `add/update/removePlatformAllianceMember(...)` | `/api/platform/alliances/{id}/members...` | ✅ 超级管理 |
| `getPlatformManagedClans(id)` | `GET /api/platform/alliances/{id}/managed-clans` | ✅ 超级管理 |
| `add/update/reorder/removePlatformManagedClan(...)` | `/api/platform/alliances/{id}/managed-clans...` | ✅ 超级管理 |
| `savePlatformFreeRegistration(...)` | `PUT /api/platform/settings/free-registration` | ✅ 超级管理 |
| `savePlatformVerification/Plan/AllianceStatus(...)` | `/api/platform/alliances/{id}/...` | ✅ 超级管理 |
| `get/create/update/...AllianceCwlSeason(...)` | `/api/alliances/{id}/cwl/seasons...` | ✅ 当前联盟管理 |
| `get/create/update/...PlatformAllianceCwlSeason(...)` | `/api/platform/alliances/{id}/cwl/seasons...` | ✅ 超级管理 |
| `bindAccount(name, tag)` | `POST /api/wechat/bind` | ✅ |
| `getMembers()` | `GET /api/alliances/{id}/members` | 成员、浏览历史或旧分享令牌 |
| `getClanOverview()` | `GET /api/alliances/{id}/clans` | 成员、浏览历史或旧分享令牌 |
| `getClanOverviewDetail(tag)` | `GET /api/alliances/{id}/clans/{clan_tag}` | 成员、浏览历史或旧分享令牌 |
| `getCwlCheckIn()/getCwlAssembly()` | `GET /api/alliances/{id}/cwl/check-in` 或 `/cwl/assembly` | 成员、浏览历史或旧分享令牌 |

成员、部落概览/详情和当前战争始终使用 `/api/alliances/{alliance_id}/...`。未选择、未加入且没有
通过分享进入任何联盟时，前端显示空状态，不再回退到苍穹公开旧接口。方案 A 的新页面分享携带目标
`alliance_id`：未登录用户先跳转管理中心，只有主动同意用户协议和隐私政策后才调用微信登录；登录成功后
自动加入为普通成员，再回到原分享页（昵称和绑定流程可以跳过，不影响加入）。分享者的角色不会传递，
加入不要求绑定 COC 账号。被封禁用户无法加入，被移除用户仅能浏览并需提交加入申请；已有管理员/首领
身份的 active 成员重开分享时不降权。旧令牌链接仍走 `X-Alliance-Share` 兼容分支，未登录仅能读取旧链接
允许的普通字段；新版本不会生成这类令牌。
联赛数据、单队详情和战营联赛统计统一使用当前联盟范围接口，前端缓存必须按
`alliance_id + period` 隔离。无月度配置显示“当前联盟本月暂无联赛队伍”，已配置但官方数据尚未可用时
显示“本月已配置 N 支联赛队伍，等待官方联赛数据”。联赛点名仍仅对苍穹显示，非苍穹不挂载该组件。互刷页改走当前联盟范围接口，仅展示当前联盟中
`category=farm` 的部落，并按 `alliance_id` 隔离前端缓存；没有匹配部落时，“部落 / 成员 / 场次”
三个子页统一显示“当前联盟无互刷部落”。历史普通战和战营普通战也统一改走当前联盟范围接口：
历史只展示当前联盟订阅部落，战营统计只选择当前联盟中 `category=combat` 的部落；苍穹与其他
联盟不设分支。互刷“场次”子页只读调用当前联盟的外部互刷登记结果接口，按当前联盟 `category=farm`
部落标签筛选；其普通查看权限与联盟只读访问一致，不要求互刷系统管理员身份。历史结果按每个当前联盟部落
的视角展示，若双方均属当前联盟则展开为两行；奖励／惩罚不计入胜负，未登记也不推断为未参赛。
战营统计缓存按 `alliance_id` 隔离，没有战营标签时显示“当前联盟无战营部落”，
禁止回退到固定 `#2QQ` 或苍穹全局数据。

## 联盟切换状态 (`utils/alliance.js`)

- 顶部安全区、微信胶囊左侧固定显示“联盟名称（角色）”按钮；下拉层在屏幕中央，点击遮罩关闭；
- 本地持久化只保存最近选择的 `currentAllianceId`，角色、套餐和认证状态必须从
  `GET /api/me/alliances` 重新取得，不能把本地缓存当作权限依据；
- 登录用户选择联盟后调用 `POST /api/me/alliances/{id}/visit`；未登录用户只可切换本机最近打开的
  有效分享联盟。两种情况都广播 `alliance-changed`；
- 部落概览、成员和详情缓存使用 `alliance_id` 作为键，战斗页切换时清空当前展示，并丢弃
  在旧联盟上下文中发出、切换后才返回的响应；
- 新普通页面分享只携带联盟 ID 和页面导航参数；已登录用户打开后自动加入或切换至目标联盟，首次加入
  固定为普通成员。未登录时先暂存原页面路由并跳转管理中心；同意协议、登录后自动完成加入并回到原页面。
  被移除用户必须提交加入申请，封禁成员不能借分享恢复；active 管理员/首领维持既有角色。旧版本发出的
  browse/invite 令牌链接仍由服务端兼容处理，新版本不再创建令牌。
- Token 过期或退出登录时同步清理当前联盟 ID。冷启动和重新登录会重新校验联盟列表。

### 使用示例

```javascript
import { wechatLogin, getMyInfo, bindAccount } from '@/utils/api.js'

// 登录
const res = await wechatLogin(code)
uni.setStorageSync('token', res.token)

// 获取用户信息
const user = await getMyInfo()

// 绑定账号
await bindAccount('玩家昵称', '#ABC123')
```

---

## 全局状态管理

## 小程序表格渲染注意事项

微信小程序端的表格页面（如部落战绩、互刷、部落成员列表）需遵循以下约定：

- 表格样式使用非 scoped 的 `<style>`，不要使用 `<style scoped>`。当前 uni-app/微信运行时下，scoped 属性样式在 flex 表格单元格上可能无法可靠命中，表现为数据能加载但列宽、边框和背景样式失效。
- 行容器必须显式设置 `display: flex` 和 `flex-direction: row`；flex 默认主轴为纵向，遗漏后单元格会逐个竖排。
- 表格建议采用固定表头 + 独立 `scroll-view scroll-y` 数据体的结构，避免同一个 `scroll-view` 同时承担横向和纵向滚动。
- 单元格使用固定宽度并设置 `flex-shrink: 0`，必要时配合 `box-sizing: border-box`，防止小屏设备压缩列宽。
- 同一统计单元格需要展示两个相关指标时，采用主次分明的两行结构：第一行使用较大字号和业务语义色展示核心比率，第二行使用较小的灰蓝色文字展示样本数；数值与“刀”等单位应分别设置字号，并为两行预留足够行高，避免把次要信息压成难以辨认的小字。
- 当单元格空间不足、完整信息会迫使列宽过大或文字换行时，主表只保留可快速比较的关键摘要，并允许点击单元格打开轻量详情对话框。详情对话框应显示在屏幕中央，四周保留边距并使用遮罩；点击遮罩空白处或明确的关闭按钮均可关闭，点击对话框内部不得因事件冒泡而误关闭。该方式应保留原表格的横向滚动位置，除非详情本身是独立业务流程，否则不要为了补充少量信息跳转到新页面或使用贴近屏幕底部的弹层。
- 修改表格结构或样式后必须重新执行 `npm run build:mp-weixin`，并在微信开发者工具中清除缓存、重新导入 `dist/build/mp-weixin`，否则可能继续运行旧产物。

### 表格轻量详情弹层

表格补充信息统一使用自定义深色弹层，不使用 `uni.showModal`。原生确认框的白色背景无法与当前深色主题保持一致，并且点击背景遮罩不能关闭。标准弹层采用以下设计：

- 遮罩使用全屏 `position: fixed`，半透明黑色背景，并通过 flex 在屏幕水平、垂直方向居中；
- 内容面板左右保留约 `24rpx` 边距，使用 `#1a1a30` 深色背景、`#343452` 边框、`20rpx` 圆角及轻量阴影；
- 标题放在左上角，右上角提供蓝色“关闭”文字；主要内容使用浅色文字，标签和次要信息使用灰蓝色，表现数值可沿用表格的绿、黄、红语义色；
- 遮罩绑定关闭事件，面板内部使用 `@tap.stop` 阻止冒泡，确保点击背景关闭、点击内容不关闭；
- 弹层只展示主表中被省略的补充信息，不改变列表筛选、排序及滚动位置。

参考实现为联赛总览对局弹层 `uni-app/pages/war/cwl-detail.vue` 的 `standing-match-*`，以及战营统计详情弹层 `uni-app/pages/clan/components/ClanStats.vue` 的 `clan-stats-detail-*`。后续同类表格应复用这套视觉和交互规则。

部落成员主表实现位于 `uni-app/pages/clan/components/ClanMembers.vue`，战营与互刷表格分别位于同目录的 `ClanStats.vue` 和 `ClanFarm.vue`。组件样式类名必须使用各自前缀，避免非 scoped 样式互相污染。

部落成员主表使用 17 列：昵称、玩家标签、部落、职位、大本、联赛、主世界奖杯、赛季进攻、赛季捐兵、赛季收兵、部落战近15场、联赛近3月、一星率近3月、漏刀近3月、都城近4周、竞赛贡献和最近活动。昵称首列使用 `position: sticky; left: 0` 固定在横向滚动区域左侧，并为普通行、斑马纹行和表头分别设置不透明背景与层级，避免内容穿透；首行不冻结。“最近活动”固定为最右侧最后一列，在一个单元格内用两行展示相对时间和变化依据；归属人、经验等级、所有夜世界字段、历史分、报名状态、最近报名和逐行最近同步隐藏，整批更新时间保留在页面工具栏。主世界奖杯仅展示，不参与活跃判断。成员页不轮询，每页最多请求并渲染 100 人；搜索、成员状态、部落多选和表头排序作为查询参数交给 `/api/members`，后端针对完整结果集筛选、排序后分页。切换筛选、搜索或排序时回到第 1 页，翻页只下载目标页，避免手机端下载全部历史成员并执行全量 JSON 解析和排序。

成员页默认只展示仍在自有部落的当前成员。成员状态保留为筛选条件，提供“在部落 / 已离开 / 全部”；选择后两项时，已离开玩家在昵称旁显示灰色“已离开”标签，不再占用独立状态列。

“最近活动”表示后端最后一次检测到有效公开数据变化的时间，不是官方登录时间。成员 `coc_raw` 覆盖前比较捐兵、收兵、经验、大本、昵称和玩家小屋；累计字段只认增加，赛季归零不刷新活动时间。赛季进攻来自每日玩家详情任务缓存的 `attackWins`，普通战和 CWL 的新进攻也会更新活动时间。完整字段白名单和初始观察规则见 [22-member-activity.md](22-member-activity.md)。

“普战近15战”按玩家标签汇总最近 90 天内、跨全部自有部落最近最多 15 场参战普通战，显示三星率、三星/进攻样本和出刀率；“联赛近3月”汇总最近 3 个完整联赛月内玩家在全部自有联赛队伍的实际进攻，显示三星率和三星/进攻样本。“一星率近3月”显示一星刀数/实际出刀数及其比例；“漏刀近3月”显示漏刀数/上阵次数及其比例。当前正在进行的联赛月不进入这三列，表头排序仅调整成员页展示，不改变正式联赛名单编排。以上统计都限制在自有部落边界内，但不限制战营、混营、互刷、偷矿、`combat` 或 `shell` 等类型，玩家当前部落只用于展示和筛选。无样本显示 `-`，不能与真实 `0%` 混淆。相关列由后端批量查询本地事实与投影表派生，成员页不加载完整战争 JSON。

“都城近4周”显示最近 4 个已结束突袭周末的总掠夺、实际/可用刀数和每刀掠夺；“竞赛贡献”显示最近完成月份积分和近 3 期平均值。都城按周、竞赛按月读取后端结果，页面不在活动期间轮询官方 API。竞赛缺少上期基准时显示“记录不完整”，不能显示为 0。

成员页将当前结果人数、数据更新时间、筛选摘要和重置入口合并在表格外的单层紧凑工具栏中；筛选与搜索按钮固定在右侧。筛选生效时按钮显示条件数量角标，筛选或搜索生效时使用高亮状态。表头紧接工具栏，状态信息不得放入横向滚动的宽表区域，避免随表格偏移并减少首屏纵向占用。

`last_synced_at` 为 UTC ISO 时间，页面必须转换为设备本地时间后显示，避免直接截取字符串造成北京时间少 8 小时。

通过 `App.vue` 的 `globalData` 管理：

```javascript
globalData: {
  apiBase: 'https://115.159.64.19',  // 备案通过前 IP 直连；备案后改回域名
  userInfo: null,                      // 当前用户信息
  isLoggedIn: false                    // 登录状态
}
```

页面中通过 `getApp().globalData` 访问。

---

## 主题色

暗色主题，变量定义在 `uni.scss` 和 `App.vue` 的 `:root` 中：

| 变量 | 色值 | 用途 |
|------|------|------|
| `--primary-color` | `#4a90d9` | 主色调（按钮、链接） |
| `--bg-dark` | `#0f0f23` | 页面背景 |
| `--bg-card` | `#1a1a2e` | 卡片背景 |
| `--text-primary` | `#e0e0e0` | 主要文字 |
| `--text-secondary` | `#8890a0` | 次要文字 |
| `--text-accent` | `#f0c060` | 强调文字 |
| `--border-color` | `#2a2a4a` | 边框颜色 |
| `--success-color` | `#5cb85c` | 成功/微信绿 |
| `--danger-color` | `#d9534f` | 错误/危险 |

---

## 备案状态

> ⚠️ **当前域名 `api.skycoc.cc` 尚未通过 ICP 备案**，腾讯云会拦截对该域名的 HTTP/HTTPS 请求。
>
> **备案通过前**：前端代码使用 `https://115.159.64.19`（IP 直连），Nginx 已配置 IP 访问的 server 块。
> **备案通过后**：需要将前端代码中的 `115.159.64.19` 改回 `api.skycoc.cc`，详见 [备案通过后操作](#备案通过后操作)。

---

## 开发环境搭建

### 整体架构

代码存放在远程 Linux 服务器上，通过 VS Code Remote SSH 编辑。编译在服务器端完成，编译产物（微信小程序原生代码）同步到本地 Mac，再用微信开发者工具打开调试。

```
┌─ 远程服务器 (Linux) ─────────────────────┐
│                                            │
│  uni-app/  (Vue 2 源码)                    │
│     │  npm run build:mp-weixin             │
│     ▼                                      │
│  dist/build/mp-weixin/  (小程序产物)        │
│     │  rsync                               │
└─────┼──────────────────────────────────────┘
      │
      ▼
┌─ 本地 Mac ────────────────────────────────┐
│  ~/Desktop/project/code/uni-app-dist/     │
│     │                                       │
│     ▼                                       │
│  微信开发者工具 (编译 + 预览 + 真机调试)     │
└────────────────────────────────────────────┘
```

### 1. 服务器端编译环境

#### 1.1 安装 Node.js（通过 nvm）

```bash
# 安装 nvm
curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.39.7/install.sh | bash
source ~/.bashrc

# 安装 Node.js 16（uni-app 2.x 兼容性最好）
nvm install 16
nvm use 16

# 验证
node -v   # v16.x.x
npm -v    # 8.x.x
```

#### 1.2 安装项目依赖

```bash
cd /home/ubuntu/YANG/sky-admin/uni-app
npm install --legacy-peer-deps
```

> **注意**: `--legacy-peer-deps` 是必需的，因为部分依赖（如 `mini-css-extract-plugin`）存在 peer dependency 版本冲突，但不影响编译。

#### 1.3 安装缺失依赖（如初次编译报错）

`@dcloudio/vue-cli-plugin-uni` 没有完整声明其所有 peer dependencies。如果编译时提示模块缺失，按以下方式安装：

```bash
npm install --legacy-peer-deps \
  webpack@4 \
  @vue/cli-plugin-babel@4 \
  regenerator-runtime \
  file-loader \
  url-loader \
  postcss@7 \
  autoprefixer@9
```

#### 1.4 应用编译补丁

由于 uni-app 2.x 的 `vue-loader` fork 版本与当前 npm 生态存在兼容性问题，需要手动 patch 两个文件：

```bash
bash patches/apply-patches.sh
```

**Patch 内容说明**：

| 文件 | 问题 | 修复 |
|------|------|------|
| `@dcloudio/vue-cli-plugin-uni/lib/configure-webpack.js` | `updateJsLoader()` 未做空值检查，当 webpack 规则不匹配时崩溃 | 添加 `if (!matchRule \|\| !matchRule.use) return` 防御 |
| `@dcloudio/vue-cli-plugin-uni/packages/vue-loader/lib/loaders/templateLoader.js` | 模板 export 语句引用了 `recyclableRender`、`components` 但编译产物中不存在这些变量 | 在 export 前添加 `var recyclableRender` 和 `var components` 声明 |

> ⚠️ 每次执行 `npm install` 重新安装依赖后，需要重新运行 `bash patches/apply-patches.sh`。

#### 1.5 编译配置文件

**`vue.config.js`**：
```javascript
const path = require('path');

// 设置源码目录（当前目录，因为 vue/manifest/pages 都在根目录）
process.env.UNI_INPUT_DIR = __dirname;

module.exports = {
  transpileDependencies: ['@dcloudio/uni-ui'],
  outputDir: path.resolve(__dirname, 'dist/build/mp-weixin')
};
```

> `UNI_INPUT_DIR` 必须显式设置，因为 uni-app CLI 默认期望源码在 `src/` 子目录下，而本项目文件直接放在 `uni-app/` 根目录。

**`postcss.config.js`**：
```javascript
module.exports = {
  plugins: [
    require('autoprefixer')({
      overrideBrowserslist: ['Android >= 4.4', 'ios >= 9']
    })
  ]
};
```

#### 1.6 编译命令

```bash
# 生产构建（发布用）
npm run build:mp-weixin

# 开发构建 + watch 模式
npm run dev:mp-weixin

# 生产构建并检查密钥、版本和 CI 配置（不调用微信接口）
npm run ci:check

# 生产构建并生成体验预览二维码
npm run ci:preview -- --desc "预览说明"

# 生产构建并上传微信开发版本（需要已推送的 annotated Tag）
npm run ci:upload -- --desc "版本介绍"
```

`package.json` 中的脚本已经预设了所需环境变量：

```json
{
  "scripts": {
    "build:mp-weixin": "cross-env NODE_ENV=production UNI_PLATFORM=mp-weixin UNI_CLI_CONTEXT=./ UNI_INPUT_DIR=./ UNI_OUTPUT_DIR=./dist/build/mp-weixin vue-cli-service uni-build",
    "dev:mp-weixin": "cross-env NODE_ENV=development UNI_PLATFORM=mp-weixin UNI_CLI_CONTEXT=./ UNI_INPUT_DIR=./ UNI_OUTPUT_DIR=./dist/dev/mp-weixin vue-cli-service uni-build --watch"
  }
}
```

关键环境变量说明：

| 变量 | 作用 | 默认值 |
|------|------|--------|
| `NODE_ENV` | `production` 生成优化代码；`development` 包含 sourcemap | — |
| `UNI_PLATFORM` | 目标平台：`mp-weixin` | `h5` |
| `UNI_CLI_CONTEXT` | 项目根目录（用于解析 package.json 等） | node_modules 内部路径（需覆盖） |
| `UNI_INPUT_DIR` | 源码目录（manifest.json / pages.json / App.vue 所在目录） | `src/`（需覆盖） |
| `UNI_OUTPUT_DIR` | 编译产物输出目录 | `dist/build/{platform}` |
| `MINIPROGRAM_CI_PRIVATE_KEY_PATH` | 微信代码上传密钥路径；只能指向仓库外的受限权限普通文件 | `/etc/sky-admin/secrets/miniprogram-ci/private.wx6a46dda85a013a34.key` |
| `MINIPROGRAM_CI_ROBOT` | 微信 CI 机器人编号，范围 1–30 | `1` |
| `MINIPROGRAM_CI_QR_DIR` | 体验预览二维码输出目录 | `/var/tmp/sky-admin/miniprogram-ci` |

`miniprogram-ci` 会自动读取代理环境变量，而本机代理出口与直连公网 IP 不同。项目脚本在加载
`miniprogram-ci` 前清除当前进程的代理变量，并把微信域名加入 `NO_PROXY`；微信代码上传白名单应配置
直连公网 IP `115.159.64.19`。密钥内容、代理地址和代理凭据均不得输出到日志或写入仓库。

#### 1.7 编译产物结构

```
dist/build/mp-weixin/
├── app.js / app.json / app.wxss   # 小程序入口
├── project.config.json             # 开发者工具配置
├── common/                         # 公共代码
│   ├── runtime.js                  # Vue 运行时
│   ├── vendor.js                   # 第三方依赖
│   ├── main.js                     # 主入口逻辑
│   └── main.wxss                   # 全局样式
└── pages/                          # 页面（每个页面一个目录）
    ├── index/  (index.js/.json/.wxml/.wxss)
    ├── login/  (login.js/.json/.wxml/.wxss)
    └── bind/   (bind.js/.json/.wxml/.wxss)
```

### 2. 同步到本地 Mac

#### 2.1 使用同步脚本

在 Mac 终端执行 `sync-to-local.sh`：

```bash
bash sync-to-local.sh
```

脚本内容（修改 `SERVER` 为你的服务器地址）：

```bash
SERVER="ubuntu@115.159.64.19"
REMOTE_PATH="/home/ubuntu/YANG/sky-admin/uni-app/dist/build/mp-weixin/"
LOCAL_PATH="$HOME/Desktop/project/code/uni-app-dist"

mkdir -p "$LOCAL_PATH"
rsync -avz --delete --exclude='.DS_Store' "$SERVER:$REMOTE_PATH" "$LOCAL_PATH"
```

#### 2.2 手动 rsync

```bash
rsync -avz --delete \
  ubuntu@<服务器IP>:/home/ubuntu/YANG/sky-admin/uni-app/dist/build/mp-weixin/ \
  ~/Desktop/project/code/uni-app-dist/
```

### 3. 微信开发者工具配置

1. 打开微信开发者工具
2. 左侧选择 **"小程序"**（不是多端应用或小游戏）
3. 点击 **"导入项目"**（或右上角 `+`）
4. 填写信息：
   - **项目名称**：`sky-admin`（任意）
   - **目录**：选择本地同步路径 `~/Desktop/project/code/uni-app-dist/`
   - **AppID**：`wx6a46dda85a013a34`
   - **开发模式**：小程序
5. 后端服务选择 **"不使用云服务"**（你的后端是自建 FastAPI 服务器，非微信云开发）
6. 点击"确定"

### 4. 开发流程

```
远程服务器                        本地 Mac
     │                              │
     │ 编辑源码 (*.vue)              │
     │                              │
     │ npm run build:mp-weixin      │
     │      ↓                       │
     │ dist/build/mp-weixin/        │
     │      │                       │
     │      └── rsync ──────────→ 同步到本地 ──→ 微信开发者工具
     │                                           │
     │                                           ├── 模拟器预览
     │                                           ├── 真机调试（扫码）
     │                                           └── 预览（生成二维码）
```

> **注意**：因为源码在远程服务器上，无法使用 HBuilderX 的热更新功能。每次修改后需要在服务器重新编译，再同步到本地。

### 5. 调试技巧

- **不校验合法域名**: 开发阶段可在微信开发者工具 → 详情 → 本地设置 → 勾选"不校验合法域名、web-view、TLS 版本"
- **真机调试**: 点击工具栏"真机调试" → 扫码 → 在手机上测试
- **预览**: 点击"预览"生成二维码 → 手机微信扫码体验
- **生产环境**：需要在[微信公众平台](https://mp.weixin.qq.com/) → 开发管理 → 开发设置 → 服务器域名，把 `https://api.skycoc.cc` 加到 **request 合法域名** 列表中

### 6. 依赖版本说明

核心依赖固定版本，避免自动升级导致兼容性问题：

| 包 | 版本 | 说明 |
|----|------|------|
| `@dcloudio/vue-cli-plugin-uni` | `2.0.2-5020320260806001` | uni-app 编译器插件 |
| `@dcloudio/uni-mp-weixin` | `2.0.2-5020320260806001` | 微信小程序平台适配 |
| `@dcloudio/uni-template-compiler` | `2.0.2-5020320260806001` | 模板编译器 |
| `vue` | `^2.6.12` | Vue 2.x（uni-app 不支持 Vue 3） |
| `@vue/cli-service` | `^4.5.0` | Vue CLI 构建服务 |
| `webpack` | `^4.47.0` | Webpack 4（必须 4.x，5.x 不兼容） |
| `postcss` | `^7.0.39` | PostCSS 7（必须 7.x，8.x 不兼容） |
| `autoprefixer` | `^9.8.8` | Autoprefixer 9（必须 9.x，10.x 需要 PostCSS 8） |
| `miniprogram-ci` | `2.1.48` | 微信官方预览和代码上传工具；位于独立 `tools/miniprogram-ci/`，不进入小程序依赖树 |

`miniprogram-ci` 的官方包包含大量仅在构建/上传时使用的旧传递依赖，因此不能加入小程序
`dependencies` 或 `devDependencies`。它使用独立 `package-lock.json`，只在人工执行预览或上传命令时
加载，不作为常驻进程运行。首次部署或 lockfile 更新后执行：

```bash
bash tools/miniprogram-ci/install.sh
```

工具入口和测试分别为 `tools/miniprogram-ci/miniprogram-ci.js`、
`tools/miniprogram-ci/test-miniprogram-ci.js`；安装脚本会临时绕过本机代理、使用官方 npm registry，
但不会修改用户或项目的 npm registry 配置。日常仍从 `uni-app/` 执行 `npm run ci:*`。

---

## 备案通过后操作

备案通过后，按以下步骤切换回域名访问：

### 1. 修改前端代码

**`utils/api.js`**：
```javascript
// 改回域名
const BASE_URL = 'https://api.skycoc.cc'
```

**`App.vue`**：
```javascript
globalData: {
    apiBase: 'https://api.skycoc.cc',
```

### 2. 修改 project.config.json

```json
"setting": {
    "urlCheck": true  // 恢复域名校验
}
```

### 3. 重新编译并同步

```bash
# 服务器端
cd /home/ubuntu/YANG/sky-admin/uni-app
npm run build:mp-weixin

# Mac 端
bash sync-to-local.sh
```

### 4. 微信公众平台配置

登录 [微信公众平台](https://mp.weixin.qq.com/) → 开发管理 → 开发设置 → 服务器域名：

- **request 合法域名**：添加 `https://api.skycoc.cc`
- 点击保存提交

### 5. 移除 Nginx IP 访问配置（可选）

备案通过后，可删除 Nginx 中为 IP 访问添加的 server 块，仅保留域名配置：

```bash
sudo vim /etc/nginx/sites-enabled/sky-admin
# 删除 "# IP 直接访问（备案前开发用）" 段落
sudo nginx -t && sudo systemctl reload nginx
```

---

## 历史开发清单（仅作背景）

> 下列为早期规划快照，不可用于判断当前实现状态。当前页面和接口以本文前半部以及 `pages.json` / `utils/api.js` 为准。

### 前端重构（早期规划）

- [ ] 创建 `pages/clan/clan.vue`（部落主页，TabBar 页，自定义顶栏）
- [ ] 创建 `pages/war/war.vue`（战斗主页，TabBar 页，自定义顶栏）
- [ ] 创建 `pages/account/account.vue`（账号主页，TabBar 页，自定义顶栏）
- [ ] 创建 `pages/settings/settings.vue`（设置主页，TabBar 页，自定义顶栏）
- [ ] 创建 `components/TopBar.vue`（自定义顶部栏组件）
- [ ] 创建 `pages/clan/detail.vue`（成员详情，子页，空壳）
- [ ] 创建 `pages/war/detail.vue`（战绩详情，子页，空壳）
- [ ] 重写 `pages.json`（加入 TabBar + 新页面路由）
- [ ] 调整 `App.vue`（去掉首页登录检查，改到设置页）
- [ ] 废弃 `pages/index/index.vue`（功能拆分到 4 个主页面）

### 功能开发（按页面）

- [ ] 部落主页：成员列表展示、搜索筛选
- [ ] 战斗主页：联赛战绩列表、排名、月份切换
- [ ] 账号主页：个人数据展示、历史记录
- [ ] 设置主页：登录/绑定流程、系统设置、退出登录
- [ ] 成员详情页：完整个人档案
- [ ] 战绩详情页：联赛战绩明细
- [ ] 微信用户信息获取（`wx.getUserProfile` 获取昵称和头像）

### 后端 API（配合前端）

- [ ] `GET /api/wechat/me` 增强（join accounts 表，返回游戏数据）
- [x] `GET /api/members` 增强（服务端分页、搜索、部落/成员状态筛选和全局排序）
- [ ] `GET /api/league/teams` 新增（返回某月队伍配置）
- [ ] `GET /api/league/results` 新增（返回某月联赛战绩）
- [ ] `GET /api/members/{player_tag}` 新增（成员详情含报名+战绩历史）
