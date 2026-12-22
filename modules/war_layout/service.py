import json
from dataclasses import dataclass
from datetime import date
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from .composer import compose_article
from .extractor import extract_layouts, layout_fingerprint
from .media import ImageMaterializer
from .models import LayoutCandidate, PostPayload, group_shared_post_images
from .repository import WarLayoutRepository
from .source_x import AuthorFetchFailure, XSource
from .wechat_publisher import WeChatDraft, WeChatMassSend, WeChatPublisher


@dataclass(frozen=True)
class RunResult:
    posts: int
    layouts: int
    discovered: int
    skipped: int
    draft: WeChatDraft | None = None
    mass_send: WeChatMassSend | None = None
    fetch_failures: tuple[AuthorFetchFailure, ...] = ()


def public_error_reason(exc: BaseException) -> str:
    """Return a diagnostic that is useful in logs without exposing secrets."""
    reason = getattr(exc, "public_reason", None)
    if reason:
        return str(reason)
    code = getattr(exc, "code", None)
    if code is not None:
        return f"{type(exc).__name__}:{code}"
    return type(exc).__name__


class WarLayoutService:
    def __init__(self, source: XSource, repository: WarLayoutRepository, publisher: WeChatPublisher, materializer: ImageMaterializer | None = None):
        self.source, self.repository, self.publisher, self.materializer = source, repository, publisher, materializer

    @staticmethod
    def _fetch_failure_summary(failures: tuple[AuthorFetchFailure, ...]) -> str | None:
        if not failures:
            return None
        return "; ".join(f"{failure.author}: {failure.error_type}" for failure in failures)

    def run_once(
        self,
        authors: list[str],
        *,
        since_id: str | None = None,
        dry_run: bool = True,
        published_on: date | None = None,
        force: bool = False,
        publish_limit: int | None = None,
        auto_mass_send: bool = False,
        collection_batch_id: str | None = None,
        defer_partial_draft: bool = False,
    ) -> RunResult:
        if publish_limit is not None and publish_limit < 1:
            raise ValueError("publish_limit must be positive")
        run_started_at = datetime.now(timezone.utc)
        if not dry_run:
            self.repository.initialize()
        fetch_result = self.source.fetch_posts_with_failures(authors, since_id=since_id)
        posts = list(fetch_result.posts)
        fetch_failures = fetch_result.failures
        fetch_failure_summary = self._fetch_failure_summary(fetch_failures)
        if not dry_run:
            # Use each author's persisted watermark.  A first run only looks
            # back 24 hours; subsequent runs are strictly incremental.
            watermark = self.repository.get_global_last_pull_time() or (run_started_at - timedelta(hours=24))
            posts = [post for post in posts if self._in_window(post, watermark, run_started_at)]
            # Newest first makes the per-author five-post cap deterministic.
            posts.sort(key=lambda post: self._post_time(post) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
        # Discover candidates first, then apply the per-author daily quota.
        all_layouts = extract_layouts(posts, limit=max(1, len(posts) * 10))
        author_counts = (
            self.repository.collection_batch_author_counts(collection_batch_id)
            if collection_batch_id and not dry_run
            else {}
        )
        batch_fingerprints = (
            self.repository.collection_batch_fingerprints(collection_batch_id)
            if collection_batch_id and not dry_run
            else set()
        )
        layouts: list[LayoutCandidate] = []
        for layout in all_layouts:
            fingerprint = layout_fingerprint(layout.layout_url)
            # Already staged layouts remain eligible for this batch even when
            # their author's five-layout daily quota has been reached.
            if fingerprint not in batch_fingerprints:
                count = author_counts.get(layout.author, 0)
                if count >= 5:
                    continue
                author_counts[layout.author] = count + 1
            layouts.append(layout)
        if dry_run:
            return RunResult(len(posts), len(layouts), 0, 0, fetch_failures=fetch_failures)
        discovered = skipped = 0
        new_layouts = []
        for layout in layouts:
            inserted = self.repository.add_discovered(
                post_id=layout.post_id,
                author=layout.author,
                fingerprint=layout_fingerprint(layout.layout_url),
                layout_url=layout.layout_url,
                image_url=layout.image_url,
                layout_urls=layout.layout_urls,
                image_urls=layout.image_urls,
                collection_batch_id=collection_batch_id,
            )
            existing = self.repository.get(layout_fingerprint(layout.layout_url))
            if existing is None:
                retryable = False
            else:
                status = existing["status"]
                # Without an active batch, only failed records are retried;
                # old discovered rows from the former queue stay historical.
                same_pending_batch = (
                    collection_batch_id is not None
                    and existing["collection_batch_id"] == collection_batch_id
                    and status in ("discovered", "failed")
                )
                retryable = (
                    status == "failed"
                    or same_pending_batch
                    or (force and status in ("discovered", "draft_created"))
                )
            if inserted or retryable:
                discovered += 1
                new_layouts.append(layout)
                if collection_batch_id and not inserted:
                    self.repository.assign_to_collection_batch(
                        layout_fingerprint(layout.layout_url), collection_batch_id,
                    )
            else:
                skipped += 1

        if collection_batch_id:
            pending_layouts = [
                self._layout_from_row(row)
                for row in self.repository.list_collection_batch_pending(collection_batch_id)
            ]
        else:
            pending_layouts = new_layouts

        should_defer_partial_draft = (
            defer_partial_draft
            and collection_batch_id is not None
            and any(failure.retryable for failure in fetch_failures)
        )
        if should_defer_partial_draft:
            self.repository.record_global_sync(
                window_start=watermark,
                window_end=run_started_at,
                status="partial",
                posts=len(posts),
                layouts=len(pending_layouts),
                error_message=fetch_failure_summary,
            )
            return RunResult(
                len(posts), len(pending_layouts), discovered, skipped,
                fetch_failures=fetch_failures,
            )

        if not pending_layouts:
            self.repository.record_global_sync(
                window_start=watermark,
                window_end=run_started_at,
                status="partial" if fetch_failures else "success",
                posts=len(posts),
                layouts=0,
                error_message=fetch_failure_summary,
            )
            return RunResult(len(posts), 0, discovered, skipped, fetch_failures=fetch_failures)

        publish_entries = pending_layouts if publish_limit is None else pending_layouts[:publish_limit]
        publish_layouts = group_shared_post_images(publish_entries)
        try:
            if self.materializer:
                publish_layouts = [self._materialize(layout) for layout in publish_layouts]
            article = compose_article(publish_layouts, published_on)
            draft = self.publisher.create_layout_draft(article["title"], publish_layouts)
        except Exception as exc:
            self._update_layout_statuses(
                publish_entries,
                "failed",
                error_message=public_error_reason(exc),
            )
            self.repository.record_global_sync(
                window_start=watermark,
                window_end=run_started_at,
                status="failed",
                posts=len(posts),
                layouts=len(publish_entries),
                error_message=public_error_reason(exc),
            )
            raise
        if draft:
            self._update_layout_statuses(
                publish_entries,
                "draft_created",
                draft_media_id=draft.media_id,
            )
        mass_send = None
        # A partial source result can still produce a useful reviewable draft,
        # but it must never be sent as if it represented the complete author set.
        if draft and auto_mass_send and not fetch_failures:
            fingerprints = sorted({
                layout_fingerprint(url)
                for layout in publish_entries
                for url in layout.layout_urls
            })
            client_msg_id = sha256("|".join(fingerprints).encode("utf-8")).hexdigest()[:32]
            try:
                mass_send = self.publisher.mass_send_draft(draft, client_msg_id)
            except Exception as exc:
                # The request may have reached WeChat even if the response was
                # lost. Never turn these records back into draft retries.
                send_status = "mass_send_unknown" if getattr(exc, "submission_unknown", True) else "mass_send_failed"
                self._update_layout_statuses(
                    publish_entries,
                    send_status,
                    draft_media_id=draft.media_id,
                    mass_send_client_msg_id=client_msg_id,
                    error_message=type(exc).__name__,
                )
                self.repository.record_global_sync(
                    window_start=watermark,
                    window_end=run_started_at,
                    status="failed",
                    posts=len(posts),
                    layouts=len(publish_entries),
                    error_message=type(exc).__name__,
                )
                raise
            self._update_layout_statuses(
                publish_entries,
                "mass_send_submitted",
                draft_media_id=draft.media_id,
                mass_send_client_msg_id=client_msg_id,
                mass_send_msg_id=mass_send.msg_id,
                mass_send_msg_data_id=mass_send.msg_data_id,
                mass_send_status=mass_send.status,
            )
        self.repository.record_global_sync(
            window_start=watermark,
            window_end=run_started_at,
            status="partial" if fetch_failures else "success",
            posts=len(posts),
            layouts=len(publish_entries),
            error_message=fetch_failure_summary,
        )
        return RunResult(
            len(posts), len(publish_entries), discovered, skipped,
            draft, mass_send, fetch_failures,
        )

    def _update_layout_statuses(self, layouts, status: str, **fields) -> None:
        fingerprints = {
            layout_fingerprint(url)
            for layout in layouts
            for url in layout.layout_urls
        }
        for fingerprint in fingerprints:
            self.repository.update_status(fingerprint, status, **fields)

    def _materialize(self, layout: LayoutCandidate) -> LayoutCandidate:
        """Download every source image once and reuse the first as the cover."""
        assert self.materializer is not None
        fingerprint = layout_fingerprint(layout.layout_url)
        image_paths = tuple(
            str(self.materializer.save(image, f"{fingerprint}-{index}"))
            for index, image in enumerate(layout.image_urls)
        )
        return layout.__class__(
            image_url=image_paths[0],
            layout_url=layout.layout_url,
            caption=layout.caption,
            post_id=layout.post_id,
            author=layout.author,
            image_urls=image_paths,
            layout_urls=layout.layout_urls,
        )

    @staticmethod
    def _layout_from_row(row) -> LayoutCandidate:
        image_urls = tuple(json.loads(row["image_urls_json"] or "[]"))
        layout_urls = tuple(json.loads(row["layout_urls_json"] or "[]"))
        return LayoutCandidate(
            image_url=row["image_url"],
            layout_url=row["layout_url"],
            post_id=row["post_id"],
            author=row["author"],
            image_urls=image_urls or (row["image_url"],),
            layout_urls=layout_urls or (row["layout_url"],),
        )

    def refresh_mass_send_statuses(self) -> dict[str, str]:
        self.repository.initialize()
        statuses = {}
        for msg_id in self.repository.pending_mass_send_ids():
            status = self.publisher.query_mass_send_status(msg_id)
            self.repository.update_mass_send_result(msg_id, status)
            statuses[msg_id] = status
        return statuses

    @staticmethod
    def _post_time(post: PostPayload) -> datetime | None:
        if not post.created_at:
            return None
        try:
            parsed = datetime.fromisoformat(post.created_at.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @classmethod
    def _in_window(cls, post: PostPayload, start: datetime, end: datetime) -> bool:
        timestamp = cls._post_time(post)
        # Fixtures and older sources may not provide timestamps; retain them
        # and let post-id/fingerprint deduplication provide idempotency.
        return timestamp is None or start <= timestamp <= end
