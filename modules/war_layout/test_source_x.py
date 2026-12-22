from .models import PostPayload
from .source_x import AuthorFetchFailure, XPage, XSource, dry_run_summary


def test_fetches_pages_in_author_order_and_supports_dry_run():
    calls = []

    def transport(author, token):
        calls.append((author, token))
        if author == "a" and token is None:
            return XPage((PostPayload("1", "a", "", ()),), "next")
        if author == "a":
            return XPage((PostPayload("2", "a", "", ()),))
        return XPage((PostPayload("3", "b", "", ()),))

    posts = XSource(transport).fetch_posts(["a", "b"])
    assert [post.post_id for post in posts] == ["1", "2", "3"]
    assert calls == [("a", None), ("a", "next"), ("b", None)]
    assert dry_run_summary(posts) == {"posts": 3, "authors": 2, "images": 0}


def test_fetch_posts_with_failures_continues_to_later_authors():
    calls = []

    def transport(author, token):
        calls.append((author, token))
        if author == "broken":
            raise RuntimeError("provider response details are not exposed")
        return XPage((PostPayload(author, author, "", ()),))

    result = XSource(transport).fetch_posts_with_failures(["first", "broken", "last"])

    assert [post.post_id for post in result.posts] == ["first", "last"]
    assert result.failures == (AuthorFetchFailure("broken", "RuntimeError"),)
    assert calls == [("first", None), ("broken", None), ("last", None)]


def test_fetch_posts_with_failures_stops_on_provider_wide_block():
    class ProviderBlocked(RuntimeError):
        stop_all_fetching = True

    calls = []

    def transport(author, token):
        calls.append((author, token))
        if author == "blocked":
            raise ProviderBlocked("stop")
        return XPage((PostPayload(author, author, "", ()),))

    result = XSource(transport).fetch_posts_with_failures(["first", "blocked", "last"])

    assert calls == [("first", None), ("blocked", None)]
    assert result.failures == (AuthorFetchFailure("blocked", "ProviderBlocked"),)
    assert [post.post_id for post in result.posts] == ["first"]
