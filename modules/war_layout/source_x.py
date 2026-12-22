from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from .models import PostPayload


@dataclass(frozen=True)
class XPage:
    posts: tuple[PostPayload, ...]
    next_token: str | None = None


@dataclass(frozen=True)
class AuthorFetchFailure:
    author: str
    error_type: str
    retryable: bool = False


@dataclass(frozen=True)
class FetchPostsResult:
    posts: tuple[PostPayload, ...]
    failures: tuple[AuthorFetchFailure, ...]


class XSource:
    """Small X API adapter; HTTP is injected so dry-runs stay deterministic."""

    def __init__(self, transport: Callable[[str, str | None], XPage]):
        self.transport = transport

    def _fetch_author(self, author: str, *, since_id: str | None, max_pages: int) -> Iterator[PostPayload]:
        token: str | None = None
        for _ in range(max_pages):
            page = self.transport(author, token)
            for post in page.posts:
                if since_id is None or post.post_id > since_id:
                    yield post
            if not page.next_token:
                break
            token = page.next_token

    def fetch_posts(self, authors: Iterable[str], *, since_id: str | None = None, max_pages: int = 10) -> list[PostPayload]:
        if max_pages < 1:
            return []
        result: list[PostPayload] = []
        for author in authors:
            result.extend(self._fetch_author(author, since_id=since_id, max_pages=max_pages))
        return result

    def fetch_posts_with_failures(
        self,
        authors: Iterable[str],
        *,
        since_id: str | None = None,
        max_pages: int = 10,
    ) -> FetchPostsResult:
        """Fetch every author once per page, isolating author-scoped failures.

        A transport can set ``stop_all_fetching`` on an exception when continuing
        would violate a provider-wide limit or policy (for example SocialData 402).
        Successful authors are retained and returned with that failure so a
        scheduled run can still draft the layouts already collected.
        """
        if max_pages < 1:
            return FetchPostsResult((), ())
        posts: list[PostPayload] = []
        failures: list[AuthorFetchFailure] = []
        for author in authors:
            try:
                posts.extend(self._fetch_author(author, since_id=since_id, max_pages=max_pages))
            except Exception as exc:
                failures.append(AuthorFetchFailure(
                    author,
                    type(exc).__name__,
                    self._is_retryable_failure(exc),
                ))
                if getattr(exc, "stop_all_fetching", False):
                    break
        return FetchPostsResult(tuple(posts), tuple(failures))

    @staticmethod
    def _is_retryable_failure(exc: BaseException) -> bool:
        retryable = getattr(exc, "retryable", None)
        if retryable is not None:
            return bool(retryable)
        status = getattr(exc, "http_status", None)
        if status is None:
            status = getattr(getattr(exc, "response", None), "status_code", None)
        if status is not None:
            return 500 <= status <= 599
        return isinstance(exc, (TimeoutError, ConnectionError))


def dry_run_summary(posts: Iterable[PostPayload]) -> dict[str, int]:
    posts = list(posts)
    return {"posts": len(posts), "authors": len({post.author for post in posts}), "images": sum(len(post.image_urls) for post in posts)}
