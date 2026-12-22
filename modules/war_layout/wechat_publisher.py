from collections.abc import Callable
from dataclasses import dataclass
from html import escape

from .models import LayoutCandidate, group_shared_post_images
from .wechat_http import WeChatApiError


@dataclass(frozen=True)
class WeChatDraft:
    media_id: str
    title: str
    cover_media_id: str
    body: str


@dataclass(frozen=True)
class WeChatMassSend:
    msg_id: str
    msg_data_id: str = ""
    status: str = "SUBMITTED"


class WeChatPublisher:
    """公众号 draft-only publisher; transport is injected for API isolation."""

    def __init__(self, upload_image: Callable[[str], str], create_draft: Callable[[dict], str], upload_cover: Callable[[str], str] | None = None, mass_send: Callable[[str, str], dict[str, str]] | None = None, get_mass_send_status: Callable[[str], str] | None = None):
        self.upload_image = upload_image
        self.create_draft = create_draft
        self.upload_cover = upload_cover
        self.mass_send = mass_send
        self.get_mass_send_status = get_mass_send_status

    def create_layout_draft(self, title: str, layouts: list[LayoutCandidate]) -> WeChatDraft | None:
        if not layouts:
            return None
        layouts = group_shared_post_images(layouts)
        media_ids = [[self.upload_image(image) for image in layout.image_urls] for layout in layouts]
        body = "".join(
            "".join(f"<p><img src=\"{media_id}\" /></p>" for media_id in image_ids)
            + "".join(f"<p style=\"text-align:left;\"><strong>阵型链接：</strong><a href=\"{escape(url, quote=True)}\">{escape(url)}</a></p>" for url in layout.layout_urls)
            + f"<p>来源：{layout.author}</p><p><br /></p>"
            for image_ids, layout in zip(media_ids, layouts)
        )
        if not self.upload_cover:
            cover_media_id = media_ids[0][0]
            payload = {"title": title, "thumb_media_id": cover_media_id, "content": body}
            draft_id = self.create_draft(payload)
            return WeChatDraft(draft_id, title, cover_media_id, body)

        cover_paths = list(dict.fromkeys(image for layout in layouts for image in layout.image_urls))
        last_cover_error: WeChatApiError | None = None
        for cover_path in cover_paths:
            try:
                cover_media_id = self.upload_cover(cover_path)
                payload = {"title": title, "thumb_media_id": cover_media_id, "content": body}
                draft_id = self.create_draft(payload)
                return WeChatDraft(draft_id, title, cover_media_id, body)
            except WeChatApiError as exc:
                if exc.code != 53402:
                    raise
                last_cover_error = exc

        assert last_cover_error is not None
        raise last_cover_error

    def mass_send_draft(self, draft: WeChatDraft, client_msg_id: str) -> WeChatMassSend:
        if not self.mass_send:
            raise RuntimeError("mass send transport is not configured")
        result = self.mass_send(draft.media_id, client_msg_id)
        return WeChatMassSend(result["msg_id"], result.get("msg_data_id", ""))

    def query_mass_send_status(self, msg_id: str) -> str:
        if not self.get_mass_send_status:
            raise RuntimeError("mass send status transport is not configured")
        return self.get_mass_send_status(msg_id)
