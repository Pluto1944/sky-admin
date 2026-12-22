import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .models import PostPayload
from .repository import WarLayoutRepository
from .service import WarLayoutService
from .source_x import XPage, XSource
from .wechat_publisher import WeChatPublisher
from .media import ImageBlob, ImageMaterializer
from .wechat_http import WeChatApiError


class RetryableFetchError(RuntimeError):
    retryable = True


def test_dry_run_does_not_write_or_publish():
    db = sqlite3.connect(":memory:")
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    publisher = WeChatPublisher(lambda _: (_ for _ in ()).throw(AssertionError()), lambda _: (_ for _ in ()).throw(AssertionError()))
    result = WarLayoutService(source, WarLayoutRepository(db), publisher).run_once(["a"], dry_run=True)
    assert (result.posts, result.layouts) == (1, 1)


def test_execute_is_idempotent():
    db = sqlite3.connect(":memory:")
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    created = []
    publisher = WeChatPublisher(lambda _: "media-1", lambda payload: created.append(payload) or "draft-1")
    service = WarLayoutService(source, WarLayoutRepository(db), publisher)
    first = service.run_once(["a"], dry_run=False)
    second = service.run_once(["a"], dry_run=False)
    assert first.discovered == 1
    assert second.skipped == 1
    assert second.draft is None
    assert len(created) == 1


def test_partial_fetch_creates_draft_without_advancing_watermark_or_mass_sending():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    repo = WarLayoutRepository(db)
    repo.initialize()
    old_watermark = datetime.now(timezone.utc) - timedelta(days=1)
    repo.record_global_sync(
        window_start=old_watermark - timedelta(hours=1),
        window_end=old_watermark,
        status="success",
    )

    broken = True

    def transport(author, _token):
        if author == "broken" and broken:
            raise RuntimeError("upstream failure")
        return XPage((PostPayload(
            f"post-{author}",
            author,
            f"https://link.clashofclans.com/{author}",
            (f"https://img/{author}",),
        ),))

    drafts = []
    sends = []
    publisher = WeChatPublisher(
        lambda _: "media-1",
        lambda payload: drafts.append(payload) or "draft-1",
        mass_send=lambda *args: sends.append(args) or {"msg_id": "unexpected"},
    )
    service = WarLayoutService(XSource(transport), repo, publisher)

    result = service.run_once(
        ["first", "broken", "last"],
        dry_run=False,
        auto_mass_send=True,
    )

    assert result.posts == 2
    assert result.layouts == 2
    assert result.draft.media_id == "draft-1"
    assert [failure.author for failure in result.fetch_failures] == ["broken"]
    assert len(drafts) == 1
    assert sends == []
    assert repo.get_global_last_pull_time() == old_watermark
    history = db.execute(
        "SELECT status, error_message FROM war_layout_sync_history ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert tuple(history) == ("partial", "broken: RuntimeError")

    broken = False
    retry = service.run_once(["first", "broken", "last"], dry_run=False)

    assert retry.layouts == 1
    assert retry.discovered == 1
    assert retry.skipped == 2
    assert retry.draft.media_id == "draft-1"
    assert retry.fetch_failures == ()
    assert repo.get_global_last_pull_time() > old_watermark
    assert db.execute("SELECT COUNT(*) FROM war_layout_items").fetchone()[0] == 3
    assert db.execute(
        "SELECT status FROM war_layout_sync_history ORDER BY id DESC LIMIT 1"
    ).fetchone()[0] == "success"


def test_non_layout_url_drops_its_corresponding_image_from_draft():
    db = sqlite3.connect(":memory:")
    first_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=1"
    second_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=2"
    third_layout = "https://link.clashofclans.com/en?action=OpenLayout&id=3"
    post = PostPayload(
        "jagruk-post",
        "jagruk00",
        "Gaku / Applesauce / Berna S Soltan / Gaku",
        ("https://img/first-layout.jpg", "https://img/applesauce-discord.jpg"),
        url_entities=(
            first_layout,
            "https://discord.gg/2334PQpbK",
            second_layout,
            third_layout,
            "https://whatsapp.com/channel/example",
        ),
    )
    uploaded = []
    drafts = []
    service = WarLayoutService(
        XSource(lambda *_: XPage((post,))),
        WarLayoutRepository(db),
        WeChatPublisher(
            lambda image: uploaded.append(image) or f"media-{len(uploaded)}",
            lambda payload: drafts.append(payload) or "draft-1",
        ),
    )

    result = service.run_once(["jagruk00"], dry_run=False)

    assert result.layouts == 1
    assert uploaded == ["https://img/first-layout.jpg"]
    assert len(drafts) == 1
    assert drafts[0]["content"].count("阵型链接") == 1
    assert "applesauce-discord.jpg" not in drafts[0]["content"]
    assert "discord.gg" not in drafts[0]["content"]
    assert first_layout.replace("&", "&amp;") in drafts[0]["content"]
    assert second_layout.replace("&", "&amp;") not in drafts[0]["content"]
    assert third_layout.replace("&", "&amp;") not in drafts[0]["content"]


def test_single_collage_image_publishes_all_layout_links_once():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    urls = tuple(
        f"https://link.clashofclans.com/en?action=OpenLayout&id={index}"
        for index in range(1, 5)
    )
    post = PostPayload(
        "collage-post",
        "mega_persian",
        "BASE 1 BASE 2 BASE 3 BASE 4",
        ("https://img/four-panel-collage.jpg",),
        url_entities=urls,
    )
    uploaded = []
    drafts = []
    service = WarLayoutService(
        XSource(lambda *_: XPage((post,))),
        WarLayoutRepository(db),
        WeChatPublisher(
            lambda image: uploaded.append(image) or f"media-{len(uploaded)}",
            lambda payload: drafts.append(payload) or "draft-1",
        ),
    )

    result = service.run_once(["mega_persian"], dry_run=False)

    assert result.layouts == 4
    assert uploaded == ["https://img/four-panel-collage.jpg"]
    assert len(drafts) == 1
    assert drafts[0]["content"].count('<p><img src="media-1" /></p>') == 1
    assert drafts[0]["content"].count("阵型链接") == 4
    assert all(url.replace("&", "&amp;") in drafts[0]["content"] for url in urls)
    assert db.execute(
        "SELECT COUNT(*) FROM war_layout_items WHERE status='draft_created'"
    ).fetchone()[0] == 4


def test_scheduled_partial_retries_accumulate_into_one_draft():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    repo = WarLayoutRepository(db)
    broken = True

    def transport(author, _token):
        if author == "broken" and broken:
            raise RetryableFetchError("upstream failure")
        return XPage((PostPayload(
            f"post-{author}",
            author,
            f"https://link.clashofclans.com/{author}",
            (f"https://img/{author}",),
        ),))

    drafts = []
    publisher = WeChatPublisher(
        lambda image: f"media:{image}",
        lambda payload: drafts.append(payload) or f"draft-{len(drafts)}",
    )
    service = WarLayoutService(XSource(transport), repo, publisher)
    batch_id = "scheduled:2026-12-09"

    first = service.run_once(
        ["first", "broken", "last"],
        dry_run=False,
        collection_batch_id=batch_id,
        defer_partial_draft=True,
    )

    assert first.draft is None
    assert first.layouts == 2
    assert first.fetch_failures
    assert drafts == []
    staged = db.execute(
        "SELECT status, collection_batch_id FROM war_layout_items ORDER BY id"
    ).fetchall()
    assert [tuple(row) for row in staged] == [
        ("discovered", batch_id),
        ("discovered", batch_id),
    ]

    broken = False
    retry = service.run_once(
        ["first", "broken", "last"],
        dry_run=False,
        collection_batch_id=batch_id,
        defer_partial_draft=True,
    )

    assert retry.fetch_failures == ()
    assert retry.layouts == 3
    assert retry.draft.media_id == "draft-1"
    assert len(drafts) == 1
    assert drafts[0]["content"].count("阵型链接") == 3
    assert db.execute(
        "SELECT COUNT(*) FROM war_layout_items WHERE status='draft_created' AND collection_batch_id=?",
        (batch_id,),
    ).fetchone()[0] == 3


def test_scheduled_non_retryable_partial_failure_creates_draft_immediately():
    db = sqlite3.connect(":memory:")
    drafts = []

    def transport(author, _token):
        if author == "broken":
            raise RuntimeError("author no longer exists")
        return XPage((PostPayload(
            f"post-{author}",
            author,
            f"https://link.clashofclans.com/{author}",
            (f"https://img/{author}",),
        ),))

    service = WarLayoutService(
        XSource(transport),
        WarLayoutRepository(db),
        WeChatPublisher(
            lambda image: image,
            lambda payload: drafts.append(payload) or "draft-1",
        ),
    )

    result = service.run_once(
        ["first", "broken", "last"],
        dry_run=False,
        collection_batch_id="scheduled:2026-12-21",
        defer_partial_draft=True,
    )

    assert result.fetch_failures
    assert result.fetch_failures[0].retryable is False
    assert result.layouts == 2
    assert result.draft.media_id == "draft-1"
    assert len(drafts) == 1
    assert drafts[0]["content"].count("阵型链接") == 2


def test_scheduled_provider_wide_block_drafts_prior_results_and_stops_fetching():
    db = sqlite3.connect(":memory:")
    drafts = []
    calls = []

    class BillingError(RuntimeError):
        stop_all_fetching = True

    def transport(author, _token):
        calls.append(author)
        if author == "blocked":
            raise BillingError("provider blocked")
        if author == "last":
            raise AssertionError("must not query after a provider-wide block")
        return XPage((PostPayload(
            "post-first",
            author,
            "https://link.clashofclans.com/first",
            ("https://img/first",),
        ),))

    service = WarLayoutService(
        XSource(transport),
        WarLayoutRepository(db),
        WeChatPublisher(
            lambda image: image,
            lambda payload: drafts.append(payload) or "draft-1",
        ),
    )

    result = service.run_once(
        ["first", "blocked", "last"],
        dry_run=False,
        collection_batch_id="scheduled:2026-12-21",
        defer_partial_draft=True,
    )

    assert calls == ["first", "blocked"]
    assert result.fetch_failures
    assert result.draft.media_id == "draft-1"
    assert result.layouts == 1
    assert len(drafts) == 1


def test_final_partial_attempt_creates_one_draft_from_accumulated_layouts():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    broken = True

    def transport(author, _token):
        if author == "broken" and broken:
            raise RetryableFetchError("upstream failure")
        return XPage((PostPayload(
            f"post-{author}",
            author,
            f"https://link.clashofclans.com/{author}",
            (f"https://img/{author}",),
        ),))

    drafts = []
    service = WarLayoutService(
        XSource(transport),
        WarLayoutRepository(db),
        WeChatPublisher(lambda image: image, lambda payload: drafts.append(payload) or "draft-1"),
    )
    batch_id = "scheduled:2026-12-09"
    for _ in range(3):
        partial = service.run_once(
            ["first", "broken"],
            dry_run=False,
            collection_batch_id=batch_id,
            defer_partial_draft=True,
        )
        assert partial.fetch_failures
        assert partial.draft is None

    final = service.run_once(
        ["first", "broken"],
        dry_run=False,
        collection_batch_id=batch_id,
        defer_partial_draft=False,
    )

    assert final.fetch_failures
    assert final.draft.media_id == "draft-1"
    assert len(drafts) == 1
    assert drafts[0]["content"].count("阵型链接") == 1
    assert db.execute(
        "SELECT COUNT(*) FROM war_layout_items WHERE status='draft_created' AND collection_batch_id=?",
        (batch_id,),
    ).fetchone()[0] == 1


def test_scheduled_batch_keeps_five_layout_per_author_limit_across_retries():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    include_sixth = False
    broken = True

    def transport(author, _token):
        if author == "broken":
            if broken:
                raise RetryableFetchError("upstream failure")
            return XPage(())
        posts = [
            PostPayload(
                f"post-{index}", "author-a",
                f"https://link.clashofclans.com/{index}",
                (f"https://img/{index}",),
            )
            for index in range(6 if include_sixth else 5)
        ]
        return XPage(tuple(posts))

    drafts = []
    service = WarLayoutService(
        XSource(transport),
        WarLayoutRepository(db),
        WeChatPublisher(lambda image: image, lambda payload: drafts.append(payload) or "draft-1"),
    )
    batch_id = "scheduled:2026-12-09"
    service.run_once(
        ["author-a", "broken"],
        dry_run=False,
        collection_batch_id=batch_id,
        defer_partial_draft=True,
    )

    include_sixth = True
    broken = False
    final = service.run_once(
        ["author-a", "broken"],
        dry_run=False,
        collection_batch_id=batch_id,
        defer_partial_draft=True,
    )

    assert final.fetch_failures == ()
    assert final.layouts == 5
    assert len(drafts) == 1
    assert drafts[0]["content"].count("阵型链接") == 5
    assert db.execute(
        "SELECT COUNT(*) FROM war_layout_items WHERE collection_batch_id=? AND author='author-a'",
        (batch_id,),
    ).fetchone()[0] == 5


def test_daily_limit_is_five_per_author():
    db = sqlite3.connect(":memory:")
    posts = tuple(
        PostPayload(f"p{i}", "a", f"https://link.clashofclans.com/{i}", (f"https://img/{i}",))
        for i in range(6)
    )
    service = WarLayoutService(
        XSource(lambda *_: XPage(posts)),
        WarLayoutRepository(db),
        WeChatPublisher(lambda _: "m", lambda _: "draft"),
    )
    result = service.run_once(["a"], dry_run=False)
    assert result.layouts == 5
    assert db.execute("SELECT COUNT(*) FROM war_layout_items").fetchone()[0] == 5


def test_auto_mass_send_records_submission_and_stable_dedupe_id():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    sends = []
    publisher = WeChatPublisher(
        lambda _: "media-1",
        lambda _: "draft-1",
        mass_send=lambda media_id, client_id: sends.append((media_id, client_id)) or {"msg_id": "123", "msg_data_id": "456"},
    )
    result = WarLayoutService(source, WarLayoutRepository(db), publisher).run_once(
        ["a"], dry_run=False, auto_mass_send=True
    )
    row = db.execute("SELECT * FROM war_layout_items").fetchone()
    assert result.mass_send.msg_id == "123"
    assert sends == [("draft-1", row["mass_send_client_msg_id"])]
    assert len(row["mass_send_client_msg_id"]) == 32
    assert row["status"] == "mass_send_submitted"
    assert row["mass_send_msg_id"] == "123"


def test_ambiguous_mass_send_failure_never_returns_item_to_draft_retry():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    publisher = WeChatPublisher(
        lambda _: "media-1",
        lambda _: "draft-1",
        mass_send=lambda *_: (_ for _ in ()).throw(TimeoutError()),
    )
    service = WarLayoutService(source, WarLayoutRepository(db), publisher)
    try:
        service.run_once(["a"], dry_run=False, auto_mass_send=True)
    except TimeoutError:
        pass
    row = db.execute("SELECT status, draft_media_id FROM war_layout_items").fetchone()
    assert tuple(row) == ("mass_send_unknown", "draft-1")


def test_explicit_wechat_rejection_is_recorded_as_failed_send():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    publisher = WeChatPublisher(
        lambda _: "media-1",
        lambda _: "draft-1",
        mass_send=lambda *_: (_ for _ in ()).throw(WeChatApiError("unauthorized", code=48001)),
    )
    try:
        WarLayoutService(source, WarLayoutRepository(db), publisher).run_once(["a"], dry_run=False, auto_mass_send=True)
    except WeChatApiError:
        pass
    assert db.execute("SELECT status FROM war_layout_items").fetchone()[0] == "mass_send_failed"


def test_failed_draft_is_retryable():
    db = sqlite3.connect(":memory:")
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    attempts = []
    def create(payload):
        attempts.append(payload)
        if len(attempts) == 1:
            raise RuntimeError("temporary")
        return "draft-1"
    service = WarLayoutService(source, WarLayoutRepository(db), WeChatPublisher(lambda _: "m", create))
    try:
        service.run_once(["a"], dry_run=False)
    except RuntimeError:
        pass
    result = service.run_once(["a"], dry_run=False)
    assert result.discovered == 1 and result.draft.media_id == "draft-1"


def test_layout_keeps_exact_source_post_metadata():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    posts = (
        PostPayload("p1", "a", "https://link.clashofclans.com/1", ("https://img/same",)),
        PostPayload("p2", "b", "https://link.clashofclans.com/2", ("https://img/same",)),
    )
    service = WarLayoutService(XSource(lambda *_: XPage(posts)), WarLayoutRepository(db), WeChatPublisher(lambda _: "m", lambda _: "d"))
    service.run_once(["a"], dry_run=False)
    rows = db.execute("SELECT post_id, author FROM war_layout_items ORDER BY id").fetchall()
    assert [tuple(row) for row in rows] == [("p1", "a"), ("p2", "b")]


def test_execute_materializes_images_outside_git_tree(tmp_path):
    db = sqlite3.connect(":memory:")
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    uploaded = []
    publisher = WeChatPublisher(lambda path: uploaded.append(path) or "media-1", lambda _: "draft-1")
    materializer = ImageMaterializer(lambda _: ImageBlob(b"x", "image/jpeg"), tmp_path)
    WarLayoutService(source, WarLayoutRepository(db), publisher, materializer).run_once(["a"], dry_run=False)
    assert Path(uploaded[0]).parent == tmp_path


def test_execute_downloads_each_source_image_once(tmp_path):
    db = sqlite3.connect(":memory:")
    source = XSource(lambda *_: XPage((PostPayload(
        "p", "a", "https://link.clashofclans.com/x",
        ("https://img/one", "https://img/two"),
    ),)))
    downloads = []
    materializer = ImageMaterializer(
        lambda url: downloads.append(url) or ImageBlob(b"x", "image/jpeg"),
        tmp_path,
    )
    publisher = WeChatPublisher(lambda _: "media", lambda _: "draft", upload_cover=lambda _: "cover")

    WarLayoutService(source, WarLayoutRepository(db), publisher, materializer).run_once(["a"], dry_run=False)

    assert downloads == ["https://img/one", "https://img/two"]


def test_execute_uses_per_author_incremental_watermark():
    db = sqlite3.connect(":memory:")
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=2)).isoformat()
    recent = (now - timedelta(minutes=5)).isoformat()
    posts = (
        PostPayload("old", "a", "https://link.clashofclans.com/old", ("https://img/old",), old),
        PostPayload("recent", "a", "https://link.clashofclans.com/recent", ("https://img/recent",), recent),
    )
    service = WarLayoutService(
        XSource(lambda *_: XPage(posts)),
        WarLayoutRepository(db),
        WeChatPublisher(lambda _: "m", lambda _: "d"),
    )
    result = service.run_once(["a"], dry_run=False)
    assert result.posts == 1
    assert result.layouts == 1
    assert db.execute("SELECT post_id FROM war_layout_items").fetchone()[0] == "recent"
