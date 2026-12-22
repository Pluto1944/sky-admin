# 每日轮换战歌

render.py 默认按中国日期对应的素材批次轮换。起始日 2026-12-19 对应 Goliath，之后每天顺移一首，播完六首再从头开始。同一天重做用同一段，跨月和跨年继续轮换。

| 顺序 | 曲目 ID | 曲目和原曲片段 |
| --- | --- | --- |
| 1 | goliath | [Goliath](https://www.scottbuckley.com.au/library/goliath/) 2:02 起，合唱、铜管和重鼓 |
| 2 | vanguard | [Vanguard](https://www.scottbuckley.com.au/library/vanguard/) 2:58 起，预告片式管弦乐 |
| 3 | legionnaire | [Legionnaire (Original)](https://www.scottbuckley.com.au/library/legionnaire/) 1:50 起，军团进行曲 |
| 4 | hunted | [Hunted](https://www.scottbuckley.com.au/library/hunted/) 0:42 起，追击感弦乐和铜管 |
| 5 | titan | [Titan](https://www.scottbuckley.com.au/library/titan/) 1:58 起，厚重管弦 |
| 6 | ascension | [Ascension](https://www.scottbuckley.com.au/library/ascension/) 4:48 起，渐强弦乐 |

每首保存一段 40 秒的本地配乐，经过节选和响度调整。渲染时按成片时长截取，加入短淡入淡出，输出 AAC 音轨。渲染会解码检查音轨并测量峰值，异常低音量的输出会报错。8 图稿件默认使用前 32 秒。可用 --music 加曲目 ID 临时换歌，或用 --music none 制作无配乐版。

音乐由 Scott Buckley 创作，曲目页按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 发布。[作曲家使用说明](https://www.scottbuckley.com.au/library/using-this-music/)允许将标注署名的音乐同步到视频。脚本将曲名、作者、授权、剪辑说明和作者站点放在简介的话题之前，视频元数据另保留来源和授权链接。发布前核对简介计数，保留署名、完整阵型链接和末行话题。配乐素材供本地合成使用。

临时使用站内曲库时，从抖音 App 的「选择音乐」进入，核对曲目版本以及授权是否覆盖稿件用途。网页预览出现「添加音乐」字样时，以实际能否打开曲库为准。按日期轮换的稿件直接上传已混好配乐的 MP4，避免在站内叠加第二首曲子。
