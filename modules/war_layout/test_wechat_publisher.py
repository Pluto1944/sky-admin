from .models import LayoutCandidate
from .wechat_http import WeChatApiError
from .wechat_publisher import WeChatPublisher


def test_publisher_uploads_in_order_and_creates_draft_only():
    uploaded = []
    payloads = []

    def upload(url):
        uploaded.append(url)
        return f"media-{len(uploaded)}"

    def create(payload):
        payloads.append(payload)
        return "draft-1"

    layouts = [LayoutCandidate("https://img/1", "https://link/1"), LayoutCandidate("https://img/2", "https://link/2")]
    draft = WeChatPublisher(upload, create).create_layout_draft("冲杯阵2026-09-03", layouts)
    assert uploaded == ["https://img/1", "https://img/2"]
    assert draft.media_id == "draft-1"
    assert payloads[0]["thumb_media_id"] == "media-1"
    assert payloads[0]["content"].count("<p><br /></p>") == 2
    assert "来源：" in payloads[0]["content"]


def test_empty_layouts_do_not_call_api():
    publisher = WeChatPublisher(lambda _: (_ for _ in ()).throw(AssertionError()), lambda _: (_ for _ in ()).throw(AssertionError()))
    assert publisher.create_layout_draft("x", []) is None


def test_cover_validation_error_tries_next_image():
    cover_uploads = []
    payloads = []

    def upload_cover(path):
        cover_uploads.append(path)
        return f"cover-{len(cover_uploads)}"

    def create(payload):
        payloads.append(payload)
        if len(payloads) == 1:
            raise WeChatApiError("invalid cover", code=53402)
        return "draft-2"

    layout = LayoutCandidate(
        "image-1",
        "layout-1",
        image_urls=("image-1", "image-2"),
        layout_urls=("layout-1", "layout-2"),
    )
    draft = WeChatPublisher(lambda path: f"body-{path}", create, upload_cover=upload_cover).create_layout_draft("title", [layout])

    assert cover_uploads == ["image-1", "image-2"]
    assert [payload["thumb_media_id"] for payload in payloads] == ["cover-1", "cover-2"]
    assert draft.media_id == "draft-2"
    assert draft.cover_media_id == "cover-2"


def test_non_cover_api_error_is_not_retried():
    cover_uploads = []

    def upload_cover(path):
        cover_uploads.append(path)
        return "cover"

    def create(_):
        raise WeChatApiError("permission denied", code=48001)

    layout = LayoutCandidate("image-1", "layout-1", image_urls=("image-1", "image-2"))
    publisher = WeChatPublisher(lambda path: f"body-{path}", create, upload_cover=upload_cover)

    try:
        publisher.create_layout_draft("title", [layout])
    except WeChatApiError as exc:
        assert exc.code == 48001
    else:
        raise AssertionError("expected WeChatApiError")
    assert cover_uploads == ["image-1"]


def test_mass_send_uses_existing_draft_and_client_message_id():
    calls = []
    publisher = WeChatPublisher(
        lambda _: "image",
        lambda _: "draft-1",
        mass_send=lambda media_id, client_id: calls.append((media_id, client_id)) or {"msg_id": "123", "msg_data_id": "456"},
    )
    draft = publisher.create_layout_draft("title", [LayoutCandidate("image", "layout")])
    receipt = publisher.mass_send_draft(draft, "dedupe-1")
    assert calls == [("draft-1", "dedupe-1")]
    assert (receipt.msg_id, receipt.msg_data_id, receipt.status) == ("123", "456", "SUBMITTED")
