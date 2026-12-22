import re
from hashlib import sha256
from collections.abc import Iterable

from .models import LayoutCandidate, PostPayload

LAYOUT_URL_RE = re.compile(r"https?://link\.clashofclans\.com/[^\s<>]+", re.IGNORECASE)
ANY_URL_RE = re.compile(r"https?://[^\s<>]+", re.IGNORECASE)
MAX_LAYOUTS_PER_POST = 5


def normalize_layout_url(url: str) -> str:
    """Remove surrounding punctuation while preserving the deep link."""
    return url.strip().rstrip(".,;!?)]}>")


def layout_fingerprint(layout_url: str) -> str:
    return sha256(normalize_layout_url(layout_url).encode("utf-8")).hexdigest()


def extract_layouts(posts: Iterable[PostPayload], limit: int = MAX_LAYOUTS_PER_POST) -> list[LayoutCandidate]:
    """Pair post images with ordered URL slots, discarding non-layout pairs."""
    if limit < 1:
        return []
    layouts: list[LayoutCandidate] = []
    seen: set[str] = set()
    for post in posts:
        raw_urls = post.url_entities or tuple(ANY_URL_RE.findall(post.text))
        # Keep repeated URL occurrences as pairing slots. A repeated Discord
        # link still consumes its own image position, even though its URL is
        # never published; duplicate layout URLs are suppressed below.
        ordered_urls = tuple(normalize_layout_url(raw) for raw in raw_urls if raw)
        if not ordered_urls or not post.image_urls:
            continue

        layout_slots = [
            (index, url)
            for index, url in enumerate(ordered_urls)
            if LAYOUT_URL_RE.match(url)
        ]
        if not layout_slots:
            continue

        # Preserve the established one-layout/many-images rule only when the
        # post has exactly one URL. With multiple URLs, every URL (including
        # Discord or promo links) consumes its position in the image pairing.
        if len(set(ordered_urls)) == 1:
            if not LAYOUT_URL_RE.match(ordered_urls[0]):
                continue
            layout_url = ordered_urls[0]
            fingerprint = layout_fingerprint(layout_url)
            if fingerprint not in seen:
                seen.add(fingerprint)
                layouts.append(LayoutCandidate(
                    post.image_urls[0],
                    layout_url,
                    post_id=post.post_id,
                    author=post.author,
                    image_urls=post.image_urls,
                    layout_urls=(layout_url,),
                ))
                if len(layouts) >= limit:
                    return layouts
            continue

        # Some X posts contain one composite image (for example a four-panel
        # collage) and several official layout links. Keep one candidate per
        # link for persistence and per-author limits; the publisher groups
        # these candidates so the shared collage is shown only once.
        if (
            len(post.image_urls) == 1
            and len(layout_slots) > 1
            and len(layout_slots) == len(ordered_urls)
        ):
            image_url = post.image_urls[0]
            for _, layout_url in layout_slots:
                fingerprint = layout_fingerprint(layout_url)
                if fingerprint in seen:
                    continue
                seen.add(fingerprint)
                layouts.append(LayoutCandidate(
                    image_url,
                    layout_url,
                    post_id=post.post_id,
                    author=post.author,
                    image_urls=(image_url,),
                    layout_urls=(layout_url,),
                ))
                if len(layouts) >= limit:
                    return layouts
            continue

        for index, layout_url in layout_slots:
            if index >= len(post.image_urls):
                continue
            image_url = post.image_urls[index]
            fingerprint = layout_fingerprint(layout_url)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            layouts.append(LayoutCandidate(
                image_url,
                layout_url,
                post_id=post.post_id,
                author=post.author,
                image_urls=(image_url,),
                layout_urls=(layout_url,),
            ))
            if len(layouts) >= limit:
                return layouts
    return layouts
