from dataclasses import dataclass, replace


@dataclass(frozen=True)
class LayoutCandidate:
    """One layout image and its official share link."""

    image_url: str
    layout_url: str
    caption: str = ""
    post_id: str = ""
    author: str = ""
    image_urls: tuple[str, ...] = ()
    layout_urls: tuple[str, ...] = ()

    def __post_init__(self):
        if not self.image_urls:
            object.__setattr__(self, "image_urls", (self.image_url,))
        if not self.layout_urls:
            object.__setattr__(self, "layout_urls", (self.layout_url,))


@dataclass(frozen=True)
class PostPayload:
    """Minimal source post payload used by pure extraction functions."""

    post_id: str
    author: str
    text: str
    image_urls: tuple[str, ...] = ()
    created_at: str | None = None
    # Expanded URLs in source order. This includes non-layout URLs so they can
    # consume their image slot instead of shifting a later image onto a layout.
    url_entities: tuple[str, ...] = ()


def group_shared_post_images(layouts: list[LayoutCandidate]) -> list[LayoutCandidate]:
    """Render one shared post image once when it carries several layout links."""
    grouped: list[LayoutCandidate] = []
    for layout in layouts:
        if grouped:
            previous = grouped[-1]
            if (
                layout.post_id
                and previous.post_id == layout.post_id
                and previous.author == layout.author
                and previous.image_urls == layout.image_urls
            ):
                urls = tuple(dict.fromkeys((*previous.layout_urls, *layout.layout_urls)))
                grouped[-1] = replace(previous, layout_urls=urls)
                continue
        grouped.append(layout)
    return grouped
