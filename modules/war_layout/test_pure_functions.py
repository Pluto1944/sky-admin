from datetime import date

from .composer import compose_article
from .extractor import extract_layouts
from .models import LayoutCandidate, PostPayload


def test_extract_pairs_images_and_links_and_limits_to_five():
    text = " ".join(f"https://link.clashofclans.com/en?action=OpenLayout&id={i}" for i in range(1, 7))
    post = PostPayload("p1", "author", text, tuple(f"https://img/{i}.jpg" for i in range(1, 7)))
    layouts = extract_layouts([post])
    assert len(layouts) == 5
    assert layouts[0].image_url.endswith("1.jpg")
    assert [layout.layout_urls[0] for layout in layouts] == [
        f"https://link.clashofclans.com/en?action=OpenLayout&id={i}"
        for i in range(1, 6)
    ]
    assert [layout.image_url for layout in layouts] == [
        f"https://img/{i}.jpg" for i in range(1, 6)
    ]


def test_one_layout_link_keeps_multiple_images_together():
    url = "https://link.clashofclans.com/en?action=OpenLayout&id=one"
    images = ("https://img/1.jpg", "https://img/2.jpg")

    layouts = extract_layouts([PostPayload("p1", "author", url, images)])

    assert len(layouts) == 1
    assert layouts[0].layout_urls == (url,)
    assert layouts[0].image_urls == images


def test_one_composite_image_keeps_every_official_layout_link():
    urls = tuple(
        f"https://link.clashofclans.com/en?action=OpenLayout&id={index}"
        for index in range(1, 5)
    )
    image = "https://img/four-panel-collage.jpg"
    post = PostPayload(
        "collage-post",
        "mega_persian",
        "BASE 1 BASE 2 BASE 3 BASE 4",
        (image,),
        url_entities=urls,
    )

    layouts = extract_layouts([post], limit=10)

    assert [layout.layout_url for layout in layouts] == list(urls)
    assert all(layout.image_urls == (image,) for layout in layouts)
    article = compose_article(layouts, date(2026, 12, 22))
    assert article["body"].count("<img ") == 1
    assert article["body"].count("阵型链接") == 4
    assert all(url.replace("&", "&amp;") in article["body"] for url in urls)


def test_limit_is_global_across_posts():
    posts = [PostPayload(str(i), "a", f"https://link.clashofclans.com/{i}", (f"https://img/{i}.jpg",)) for i in range(1, 8)]
    assert len(extract_layouts(posts)) == 5


def test_unrelated_posts_without_official_layout_link_are_skipped():
    posts = [
        PostPayload("other", "a", "今天的比赛回顾", ("https://img/other.jpg",)),
        PostPayload("layout", "a", "https://link.clashofclans.com/layout", ("https://img/layout.jpg",)),
    ]
    layouts = extract_layouts(posts)
    assert len(layouts) == 1
    assert layouts[0].post_id == "layout"


def test_duplicate_layout_urls_in_one_post_are_rendered_once():
    url = "https://link.clashofclans.com/en?action=OpenLayout&id=1"
    post = PostPayload("p1", "author", f"{url} {url}", ("https://img/1.jpg",))

    layouts = extract_layouts([post])

    assert layouts[0].layout_urls == (url,)


def test_non_layout_url_consumes_its_image_slot_in_mixed_multi_link_post():
    layout_urls = (
        "https://link.clashofclans.com/en?action=OpenLayout&id=1",
        "https://link.clashofclans.com/en?action=OpenLayout&id=2",
        "https://link.clashofclans.com/en?action=OpenLayout&id=3",
    )
    post = PostPayload(
        "jagruk-post",
        "jagruk00",
        "TH19 bases",
        ("https://img/1.jpg", "https://img/discord.jpg", "https://img/2.jpg", "https://img/3.jpg"),
        url_entities=(
            layout_urls[0],
            "https://discord.gg/2334PQpbK",
            layout_urls[1],
            layout_urls[2],
            "https://whatsapp.com/channel/example",
        ),
    )

    layouts = extract_layouts([post], limit=10)

    assert [(layout.image_url, layout.layout_url) for layout in layouts] == [
        ("https://img/1.jpg", layout_urls[0]),
        ("https://img/2.jpg", layout_urls[1]),
        ("https://img/3.jpg", layout_urls[2]),
    ]


def test_screenshot_case_does_not_publish_image_paired_to_discord_link():
    first_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=1"
    second_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=2"
    third_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=3"
    post = PostPayload(
        "jagruk-post",
        "jagruk00",
        "Gaku / Applesauce / Berna / Gaku",
        ("https://img/valid-layout.jpg", "https://img/discord-promo.jpg"),
        url_entities=(
            first_layout,
            "https://discord.gg/2334PQpbK",
            second_layout,
            third_layout,
            "https://whatsapp.com/channel/example",
        ),
    )

    layouts = extract_layouts([post], limit=10)

    assert len(layouts) == 1
    assert layouts[0].image_url == "https://img/valid-layout.jpg"
    assert layouts[0].layout_url == first_layout


def test_repeated_non_layout_url_occurrences_keep_their_image_slots():
    first_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=1"
    second_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=2"
    post = PostPayload(
        "p1",
        "author",
        "",
        tuple(f"https://img/{index}.jpg" for index in range(1, 5)),
        url_entities=(
            first_layout,
            "https://discord.gg/example",
            "https://discord.gg/example",
            second_layout,
        ),
    )

    layouts = extract_layouts([post], limit=10)

    assert [(layout.image_url, layout.layout_url) for layout in layouts] == [
        ("https://img/1.jpg", first_layout),
        ("https://img/4.jpg", second_layout),
    ]


def test_compose_uses_first_image_as_cover_and_blank_line_between_layouts():
    layouts = [LayoutCandidate("https://img/1.jpg", "https://link.clashofclans.com/a", author="alice")]
    article = compose_article(layouts, date(2026, 9, 3))
    assert article["title"] == "国际服-顶尖冲杯阵型 2026-09-03"
    assert article["cover_image_url"] == "https://img/1.jpg"
    assert "来源：alice" in article["body"]
    assert article["body"].endswith("<p><br /></p>")
