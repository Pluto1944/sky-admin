# /// script
# requires-python = ">=3.10"
# dependencies = ["Pillow==13.0.0", "imageio-ffmpeg==0.6.0"]
# ///
"""Render local Douyin draft assets from a numbered Clash of Clans manifest."""

import argparse
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import textwrap
from urllib.parse import parse_qs, urlsplit

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps, ImageStat


HALL = "TH19"
COVER_TITLE = "顶尖传奇阵"
RECRUITMENT = "苍穹战营#2QQ、实战#LQR #U2L、互刷 #9V9  招人，加V：pluto1944606"
TOPICS = "#coc #部落冲突  #部落冲突coc"
CANVAS = (1080, 1920)
SECONDS_PER_LAYOUT = 4
FPS = 30
FONT_DIR = Path("/System/Library/Fonts")
MUSIC_DIR = Path(__file__).resolve().parents[1] / "assets" / "music"


@dataclass(frozen=True)
class Layout:
    number: str
    image: Path
    link: str
    author: str


@dataclass(frozen=True)
class Music:
    title: str
    path: Path
    credit: str
    metadata: str


def select_music(batch_date: date, choice: str) -> Music | None:
    if choice == "none":
        return None
    catalog = json.loads((MUSIC_DIR / "rotation.json").read_text(encoding="utf-8"))
    tracks = catalog["tracks"]
    if choice == "rotate":
        offset = (batch_date - date.fromisoformat(catalog["anchor_date"])).days
        track = tracks[offset % len(tracks)]
    else:
        track = next((item for item in tracks if item["id"] == choice), None)
        if track is None:
            choices = "、".join(item["id"] for item in tracks)
            raise ValueError(f"未知配乐 {choice}，可选 {choices}、rotate 或 none")
    path = MUSIC_DIR / track["file"]
    if not path.is_file():
        raise FileNotFoundError(f"缺少轮换配乐：{path}")
    credit = f'{track["title"]} · {catalog["artist"]} · {catalog["license"]}（剪辑）\n{catalog["artist_site"]}'
    metadata = f'{credit.replace(chr(10), " | ")} | {track["source"]} | {catalog["license_url"]}'
    return Music(track["title"], path, credit, metadata)


def load_layouts(manifest: Path) -> list[Layout]:
    records = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(records, list) or not 1 <= len(records) <= 99:
        raise ValueError("清单应为包含 1 至 99 条阵型的 JSON 数组")

    layouts = []
    seen_ids = set()
    for i, record in enumerate(records, 1):
        number = f"{i:02d}"
        if not isinstance(record, dict) or record.get("number") != number:
            raise ValueError(f"清单编号或顺序不符，预期 {number}")
        if record.get("hall") != HALL:
            raise ValueError(f"{number} 的大本营等级应为 {HALL}")
        if not isinstance(record.get("file"), str) or not record["file"].strip():
            raise ValueError(f"{number} 缺少图片路径")
        image = manifest.parent / record["file"]
        if not image.is_file():
            raise ValueError(f"{number} 缺少图片文件 {image}")
        author = record.get("author")
        if not isinstance(author, str) or len(author.strip().splitlines()) != 1:
            raise ValueError(f"{number} 缺少单行作者信息")
        link = record.get("link")
        if not isinstance(link, str) or not link or not link.isascii() or any(ch.isspace() for ch in link):
            raise ValueError(f"{number} 缺少有效游戏链接")
        url = urlsplit(link)
        query = parse_qs(url.query)
        ids = query.get("id", [])
        if (
            url.scheme != "https"
            or url.netloc != "link.clashofclans.com"
            or query.get("action") != ["OpenLayout"]
            or len(ids) != 1
            or not ids[0].startswith(f"{HALL}:")
        ):
            raise ValueError(f"{number} 的游戏链接与阵型不符")
        if ids[0] in seen_ids:
            raise ValueError(f"{number} 的阵型链接已经出现")
        seen_ids.add(ids[0])
        layouts.append(Layout(number, image, link, author.strip()))
    return layouts


def compose_copy(
    layouts: list[Layout], batch_date: date, recruitment: str, music: Music | None = None,
) -> tuple[str, str]:
    if len(recruitment.strip().splitlines()) != 1:
        raise ValueError("招募文案须为非空单行")
    title = f"{batch_date.month}月{batch_date.day}日 顶尖传奇阵型｜国际服{HALL}"
    credits = "、".join(dict.fromkeys(layout.author for layout in layouts))
    music_credit = [music.credit] if music else []
    caption = "\n".join([
        recruitment.strip(),
        "",
        *(f"{layout.number} {layout.link}" for layout in layouts),
        "",
        f"图源：{credits}",
        *music_credit,
        TOPICS,
    ])
    if len(title.encode("utf-16-le")) // 2 > 30 or len(caption.encode("utf-16-le")) // 2 > 1000:
        raise ValueError("超出抖音标题或简介字数上限，请先调整文案并保留完整链接")
    return title, caption


def read_image(path: Path) -> Image.Image:
    with Image.open(path) as image:
        return ImageOps.exif_transpose(image).convert("RGB")


def wrap_link(url: str, columns: int) -> list[str]:
    prefix, separator, suffix = url.partition("&id=")
    if separator and len(prefix) <= columns and len(separator + suffix) <= columns:
        return [prefix, separator + suffix]
    return textwrap.wrap(url, width=columns, break_on_hyphens=False)


def render_frame(layout: Layout, font: ImageFont.FreeTypeFont) -> Image.Image:
    image = ImageOps.contain(read_image(layout.image), (1032, 1260), Image.Resampling.LANCZOS)
    frame = Image.new("RGB", CANVAS, (11, 15, 26))
    left = (CANVAS[0] - image.width) // 2
    top = 890 - image.height // 2
    frame.paste(image, (left, top))

    draw = ImageDraw.Draw(frame)
    panel_left = min(left, 38)
    panel_right = CANVAS[0] - panel_left
    panel_top = top + image.height + 12
    number_x = panel_left + 16
    number_y = panel_top + 16
    url_x = number_x + draw.textlength(f"{layout.number} ", font=font)
    columns = int((panel_right - 16 - url_x) // draw.textlength("M", font=font))
    url_rows = wrap_link(layout.link, columns)
    line_step = 33
    panel_bottom = panel_top + 28 + line_step * len(url_rows)
    if panel_bottom >= CANVAS[1]:
        raise ValueError(f"{layout.number} 的链接过长，无法放进画面")

    draw.rounded_rectangle((panel_left, panel_top, panel_right, panel_bottom), radius=16, fill=(22, 31, 46))
    draw.text((number_x, number_y), layout.number, font=font, fill=(255, 255, 255))
    for row, fragment in enumerate(url_rows):
        draw.text((url_x, number_y + row * line_step), fragment, font=font, fill=(241, 245, 252))
    return frame


def render_cover(
    layout: Layout, size: tuple[int, int], image_limit: tuple[int, int],
    heading: ImageFont.FreeTypeFont, link_font: ImageFont.FreeTypeFont, gap: int,
) -> Image.Image:
    width, height = size
    cover = Image.new("RGB", size)
    draw = ImageDraw.Draw(cover)
    for y in range(height):
        shade = round(8 * (1 - y / height))
        draw.line((0, y, width - 1, y), fill=(10 + shade, 15 + shade, 27 + shade * 2))

    photo = ImageOps.contain(read_image(layout.image), image_limit, Image.Resampling.LANCZOS)
    panel_width = max(photo.width, int(width * 0.84))
    panel_left = (width - panel_width) // 2
    url_indent = 16 + draw.textlength(f"{layout.number} ", font=link_font)
    columns = int((panel_width - 16 - url_indent) // draw.textlength("M", font=link_font))
    link_rows = wrap_link(layout.link, columns)
    line_step = 33
    panel_height = 28 + line_step * len(link_rows)
    left, top, right, bottom = draw.textbbox((0, 0), COVER_TITLE, font=heading)
    title_height = bottom - top
    photo_x = (width - photo.width) // 2
    photo_y = (height - photo.height - 12 - panel_height - gap - title_height) // 2
    if photo_y < 0 or right - left > width:
        raise ValueError("封面的图片、链接或标题超出可用范围")

    photo_bottom = photo_y + photo.height
    draw.rectangle((photo_x - 1, photo_y - 1, photo_x + photo.width, photo_bottom),
                   outline=(52, 66, 89), width=2)
    cover.paste(photo, (photo_x, photo_y))
    panel_y = photo_bottom + 12
    draw.rounded_rectangle((panel_left, panel_y, panel_left + panel_width - 1, panel_y + panel_height),
                           radius=16, fill=(22, 31, 46))
    draw.text((panel_left + 16, panel_y + 16), layout.number, font=link_font, fill=(255, 255, 255))
    for row, segment in enumerate(link_rows):
        draw.text((panel_left + url_indent, panel_y + 16 + row * line_step), segment,
                  font=link_font, fill=(241, 245, 252))

    title_x = (width - (right - left)) / 2 - left
    title_y = panel_y + panel_height + gap - top
    draw.text((title_x, title_y + 4), COVER_TITLE, font=heading, fill=(4, 9, 17))
    draw.text((title_x, title_y), COVER_TITLE, font=heading, fill=(255, 255, 255))
    return cover


def extend_background(art: Image.Image, canvas: tuple[int, int], blur: int) -> Image.Image:
    small = ImageOps.fit(
        art, (canvas[0] // 3, canvas[1] // 3), Image.Resampling.LANCZOS, centering=(0.53, 0.40),
    )
    soft = small.filter(ImageFilter.GaussianBlur(blur / 3))
    toned = ImageEnhance.Color(soft).enhance(0.76)
    mean = ImageStat.Stat(toned.convert("L")).mean[0]
    toned = ImageEnhance.Brightness(toned).enhance(max(0.89, min(1.5, 102 / max(mean, 1))))
    tinted = Image.blend(toned, Image.new("RGB", toned.size, (135, 139, 105)), 0.14)
    return tinted.resize(canvas, Image.Resampling.BICUBIC)


def render_link_panel(
    layout: Layout, font: ImageFont.FreeTypeFont, width: int, paper: tuple[int, int, int],
) -> Image.Image:
    url_left = 26 + font.getlength(f"{layout.number} ")
    columns = int((width - 24 - url_left) // font.getlength("M"))
    rows = wrap_link(layout.link, columns)
    line_step = font.size + 5
    height = 22 + line_step * len(rows)
    panel = Image.new("RGBA", (width, height + 1))
    draw = ImageDraw.Draw(panel)
    draw.rounded_rectangle((0, 0, width - 1, height), radius=12, fill=paper)
    draw.text((26, 12), layout.number, font=font, fill=(45, 57, 37))
    for row, text in enumerate(rows):
        draw.text((url_left, 12 + row * line_step), text, font=font, fill=(37, 47, 32))
    return panel


def render_full_bleed_frame(layout: Layout, font: ImageFont.FreeTypeFont) -> Image.Image:
    source = read_image(layout.image)
    art = ImageOps.contain(source, (CANVAS[0], 1308), Image.Resampling.LANCZOS)
    frame = extend_background(source, CANVAS, 58)
    inset = 24
    panel = render_link_panel(layout, font, CANVAS[0] - inset * 2, (236, 235, 221))
    top = (CANVAS[1] - art.height - (panel.height - 1)) // 2 - 6
    panel_top = top + art.height + 12
    if top < 0 or panel_top + panel.height > CANVAS[1]:
        raise ValueError(f"{layout.number} 的链接过长，无法放进画面")
    frame.paste(art, ((CANVAS[0] - art.width) // 2, top))
    frame.paste(panel, (inset, panel_top), panel)
    return frame


def render_full_bleed_cover(
    art: Image.Image, layout: Layout, size: tuple[int, int], image_height: int,
    heading: ImageFont.FreeTypeFont, link_font: ImageFont.FreeTypeFont,
) -> Image.Image:
    width, height = size
    poster = extend_background(art, size, 54)
    draw = ImageDraw.Draw(poster)
    left, top, right, bottom = draw.textbbox((0, 0), COVER_TITLE, font=heading)
    inset = 20
    panel = render_link_panel(layout, link_font, width - inset * 2, (245, 241, 224))
    image_height = min(image_height, height - panel.height - (bottom - top) - 37)
    if image_height <= 0 or right - left > width:
        raise ValueError("封面的图片、链接或标题超出可用范围")

    sharp = ImageOps.fit(art, (width, image_height), Image.Resampling.LANCZOS, centering=(0.5, 0.48))
    poster.paste(sharp, (0, 0))
    base = poster.crop((0, image_height, width, height))
    tint = Image.new("RGB", base.size, (63, 72, 37))
    poster.paste(Image.blend(base, tint, 0.48), (0, image_height))
    panel_top = image_height + 13
    poster.paste(panel, (inset, panel_top), panel)

    title_area_top = panel_top + panel.height - 1
    x = (width - right + left) / 2 - left
    y = title_area_top + (height - title_area_top - (bottom - top)) / 2 - top
    draw.text((x, y + 4), COVER_TITLE, font=heading, fill=(45, 52, 32), stroke_width=1)
    draw.text((x, y), COVER_TITLE, font=heading, fill=(255, 255, 250), stroke_width=1)
    return poster


def encode_video(
    stage: Path, filename: str, layouts: list[Layout], font: ImageFont.FreeTypeFont, music: Music | None,
    *, style: str = "fill",
) -> None:
    frame_renderer = render_frame if style == "classic" else render_full_bleed_frame
    entries = []
    for i, layout in enumerate(layouts):
        filename_png = f"{i:02d}.png"
        frame_renderer(layout, font).save(stage / filename_png)
        entries.extend((f"file '{filename_png}'", f"duration {SECONDS_PER_LAYOUT}"))
    # The concat demuxer needs a repeated final image to honor its duration.
    entries.append(f"file '{filename_png}'")
    manifest = stage / "frames.txt"
    manifest.write_text("\n".join(entries) + "\n", encoding="utf-8")
    output = stage / filename
    duration = len(layouts) * SECONDS_PER_LAYOUT
    ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "concat", "-i", str(manifest)]
    audio_codec = ["-an"]
    if music:
        command.extend(["-stream_loop", "-1", "-i", str(music.path)])
        fade_out = min(1.4, duration / 4)
        fade = f"afade=t=in:d=0.25,afade=t=out:st={duration - fade_out}:d={fade_out}"
        audio_codec = [
            "-map", "0:v:0", "-map", "1:a:0", "-af", fade,
            "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
            "-metadata", f"comment={music.metadata}",
        ]
    command.extend([
        "-vf", f"fps={FPS}", "-t", str(duration), "-c:v", "libx264",
        "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        *audio_codec, str(output),
    ])
    subprocess.run(command, check=True)
    frames = imageio_ffmpeg.read_frames(str(output))
    try:
        metadata = next(frames)
    finally:
        frames.close()
    if (metadata["size"], metadata["fps"], metadata["duration"]) != (CANVAS, FPS, duration):
        raise ValueError(f"视频尺寸、帧率或时长不符：{metadata}")
    verify = [ffmpeg, "-hide_banner", "-v", "info" if music else "error",
              "-xerror", "-i", str(output), "-map", "0:v:0"]
    if music:
        verify.extend(["-map", "0:a:0", "-af", "volumedetect"])
    verify.extend(["-f", "null", "-"])
    result = subprocess.run(verify, capture_output=True, text=True)
    if result.returncode:
        raise ValueError(f"成片解码失败：{result.stderr.strip()}")
    if music:
        peak = re.search(r"max_volume: ([-\d.]+) dB", result.stderr)
        if not peak or float(peak.group(1)) < -45:
            raise ValueError("已选配乐，但导出音轨无声或音量异常")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--date", type=date.fromisoformat, required=True, help="阵型批次日期 YYYY-MM-DD")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--recruitment", default=RECRUITMENT, help="用户确认的新招募文案")
    parser.add_argument("--music", default="rotate", help="默认按日期轮换，可指定曲目 ID 或使用 none")
    parser.add_argument("--heading-font", type=Path)
    parser.add_argument("--heading-font-index", type=int)
    parser.add_argument("--style", choices=("fill", "classic"), default="fill",
                        help="fill 为默认铺满样式，classic 恢复原版")
    parser.add_argument("--cover-crop", nargs=4, type=int, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"),
                        help="仅裁切封面首图的像素区域，例如排除复合截图里的战绩表")
    parser.add_argument("--link-font", type=Path, default=FONT_DIR / "Menlo.ttc")
    args = parser.parse_args()

    layouts = load_layouts(args.manifest.resolve())
    cover_art = read_image(layouts[0].image)
    if args.cover_crop:
        if args.style != "fill":
            parser.error("--cover-crop 用于铺满封面，请使用 --style fill")
        left, top, right, bottom = args.cover_crop
        if not (0 <= left < right <= cover_art.width and 0 <= top < bottom <= cover_art.height):
            parser.error("--cover-crop 必须在首图像素边界内")
        cover_art = cover_art.crop((left, top, right, bottom))
    music = select_music(args.date, args.music)
    title, caption = compose_copy(layouts, args.date, args.recruitment, music)
    heading_path = args.heading_font or FONT_DIR / "Hiragino Sans GB.ttc"
    heading_index = args.heading_font_index
    if heading_index is None:
        heading_index = 0 if args.heading_font else 2
    video = f"每日阵型-{args.date.isoformat()}-国际服{HALL}-顶尖传奇阵型.mp4"
    portrait, landscape = "抖音封面-顶尖传奇阵-竖版.jpg", "抖音封面-顶尖传奇阵-横版.jpg"
    copy = "抖音发布文案-顶尖传奇阵型.txt"
    files = (video, portrait, landscape, copy)
    output = args.output.resolve()
    if any((output / file).exists() for file in files):
        raise FileExistsError(f"输出目录已有成稿，请使用一个新的输出目录：{output}")
    output.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix=".render-", dir=output) as temp:
        stage = Path(temp)
        link_font = ImageFont.truetype(str(args.link_font), 29 if args.style == "classic" else 30)
        if args.style == "classic":
            for name, size, image_limit, font_size, gap in (
                (portrait, (1080, 1440), (1000, 680), 158, 40),
                (landscape, (1440, 1080), (1250, 718), 144, 26),
            ):
                heading = ImageFont.truetype(str(heading_path), font_size, index=heading_index)
                cover = render_cover(layouts[0], size, image_limit, heading, link_font, gap)
                cover.save(stage / name, quality=94, subsampling=0)
        else:
            for name, size, image_height, font_size in (
                (portrait, (1080, 1440), 1090, 165),
                (landscape, (1440, 1080), 805, 150),
            ):
                heading = ImageFont.truetype(str(heading_path), font_size, index=heading_index)
                cover = render_full_bleed_cover(cover_art, layouts[0], size, image_height, heading, link_font)
                cover.save(stage / name, quality=94, subsampling=0)
        encode_video(stage, video, layouts, link_font, music, style=args.style)
        (stage / copy).write_text(f"{title}\n\n{caption}\n", encoding="utf-8")
        for file in files:
            (stage / file).replace(output / file)

    soundtrack = music.title if music else "无配乐"
    print(f"{title} | {len(layouts)} 张 | {len(layouts) * SECONDS_PER_LAYOUT} 秒 | {soundtrack}")
    for file in files:
        print(output / file)


if __name__ == "__main__":
    main()
