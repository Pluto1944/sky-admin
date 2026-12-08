# 阵型作者临时停用备忘

## 2026-12-09：SocialData 近期反复失败账号

依据 `modules/war_layout/runtime/war_layout.db` 中 2026-12-07 至 2026-12-08 最近 4 轮采集记录（历史记录 103–106）的作者级 `SocialDataError` 计数，暂时从自动采集名单移除：

| X 账号 | 失败轮数 | 最近 4 轮 |
| --- | ---: | ---: |
| `legendxprime0` | 4 | 4/4 |
| `MRLEGENDH` | 4 | 4/4 |
| `realdarth05` | 3 | 3/4 |
| `_Team_Xtreme` | 3 | 3/4 |

其他最近 4 轮中失败 2 轮的账号先保留观察。`mega_persian` 是 2026-12-09 新增并完成只读搜索的账号；当次返回 0 帖子、0 阵型，没有请求异常，因此不列为失败账号。

上述账号只从根目录 `.env` 的 `WAR_LAYOUT_X_AUTHORS` 中移除；其 `WAR_LAYOUT_X_USER_IDS` 映射保留，以便需要时恢复。若恢复，重新将账号加入作者列表，并同步调整 `SOCIALDATA_MAX_REQUESTS_PER_RUN`。移除时活跃名单为 5 位作者，对应单轮请求上限为 5。其后（2026-12-09）新增 `Dima_CoC`、`ManishMeen18034`、`COCBASES100`、`Lucas019s`，当前活动名单为 9 位，请求上限同步为 9；本备忘所列暂停账号仍未恢复。
