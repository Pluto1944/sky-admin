# 每日阵型抖音发布 Skill

本目录收纳 `daily-layout-douyin` 技能、每日阵型素材约定、创作者中心暂存验收流程，以及离线视频渲染所需的脚本和音乐资源。完整操作步骤见 [SKILL.md](SKILL.md)。

## 文件

- [SKILL.md](SKILL.md)：制作、复核和交付每日抖音稿的主流程。
- [references/source.md](references/source.md)：阵型来源、日期批次和输入清单字段。输入来自 sky-admin 的对应批次；每项将图片与同一条记录的完整游戏链接、作者和 TH19 等级配对。
- [scripts/render.py](scripts/render.py)：读取 JSON 清单，生成竖屏 MP4、横竖封面和文案。清单及生成成片放在技能目录之外的工作目录，不纳入仓库。
- [references/douyin.md](references/douyin.md)：抖音创作者中心上传、暂存、重开和验收步骤。验收稿件仍由用户在平台确认发布。
- [references/music.md](references/music.md)、[rotation.json](assets/music/rotation.json) 和 `assets/music/*.m4a`：六首轮换曲、顺序及署名信息。曲目由 Scott Buckley 按 CC BY 4.0 发布；使用时保留简介和媒体元数据中的署名及来源。
- [agents/openai.yaml](agents/openai.yaml)：技能展示名称与默认提示词。

## 当前画面与音乐

默认 `--style fill` 会完整显示阵型图；横图两侧以**同一张阵型图模糊延展**铺满背景，编号和完整游戏链接显示在图下。封面也沿用首张阵型图的模糊延展背景。此为当前确认样式。

音乐按批次日期轮换：2026-12-19 为锚点，同日重跑保持同一首，六首后循环；曲目顺序和每首署名见 [references/music.md](references/music.md)。需要回退原版时可用 `--style classic`，试版应单独输出，保留原版便于比较。

## 本机运行条件

- 此流程在本机生成素材并手工操作创作者中心，不接入生产调度，也不改变微信公众号出稿流程。
- 推荐按技能命令使用 `uv`、Python 3.12；脚本依赖 Pillow 13.0.0 和 imageio-ffmpeg 0.6.0。合成和音轨检查需要可运行的 FFmpeg。
- 默认字体是 macOS 系统字体：`/System/Library/Fonts/Hiragino Sans GB.ttc`（字形索引 2）和 `/System/Library/Fonts/Menlo.ttc`。换到其他系统时，用 `--heading-font`、`--heading-font-index` 和 `--link-font` 指定本机可用字体。
- 每次使用新的空输出目录。渲染脚本会检查尺寸、帧率、时长、视频/音轨解码和音量；通过后再上传同一批输出的 MP4、两张封面和文案。

## TODO

- [ ] 等用户提供固定 COC 图片背景素材后，制作固定背景版，与当前“同图模糊延展”版并排对照试版；保留当前样式作为可回退版本。
