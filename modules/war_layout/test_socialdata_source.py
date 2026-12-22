import pytest
import requests

from .socialdata_source import SocialDataError, SocialDataSource
from .socialdata_guard import SocialDataBudgetExceeded
from .extractor import extract_layouts
from shared.observability import capture_external_requests


class Response:
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): pass
    def json(self): return self.payload


class Session:
    def __init__(self): self.calls = []
    def get(self, url, **kwargs):
        self.calls.append(url)
        return Response({
            "tweets": [{
                "id_str": "1",
                "full_text": "layout",
                "entities": {"urls": [{"expanded_url": "https://link.clashofclans.com/en?action=OpenLayout&id=1"}]},
                "extended_entities": {"media": [{"type": "photo", "media_url_https": "https://img/1"}]},
            }],
            "next_cursor": "must-not-be-followed",
        })


def test_socialdata_source_requires_id_and_returns_one_page():
    session = Session(); source = SocialDataSource("key", session=session, user_ids={"alice": "42"})
    page = source("alice", None); source("alice", None)
    assert len(page.posts) == 1 and page.posts[0].image_urls == ("https://img/1",)
    assert page.posts[0].url_entities == ("https://link.clashofclans.com/en?action=OpenLayout&id=1",)
    assert len(session.calls) == 2
    assert session.calls == ["https://api.socialdata.tools/twitter/user/42/tweets"] * 2
    assert page.next_token is None
    assert all("monitor" not in u for u in session.calls)

    with pytest.raises(SocialDataError, match="user id"):
        source("bob", None)


def test_socialdata_default_session_bypasses_environment_proxy():
    source = SocialDataSource("key", user_ids={"alice": "42"})

    assert source.session.trust_env is False


def test_socialdata_source_preserves_expanded_url_when_text_already_has_it():
    url = "https://link.clashofclans.com/en?action=OpenLayout&id=1"

    class DuplicateUrlSession:
        def get(self, _url, **_kwargs):
            return Response({"tweets": [{"id_str": "1", "full_text": url, "entities": {"urls": [{"expanded_url": url}]}}]})

    page = SocialDataSource("key", session=DuplicateUrlSession(), user_ids={"alice": "42"})("alice", None)

    assert page.posts[0].text == url
    assert page.posts[0].url_entities == (url,)


def test_socialdata_source_keeps_url_entity_order_and_does_not_append_urls_to_text():
    layout_one = "https://link.clashofclans.com/en?action=OpenLayout&id=1"
    discord = "https://discord.gg/2334PQpbK"
    layout_two = "https://link.clashofclans.com/en?action=OpenLayout&id=2"

    class MixedLinksSession:
        def get(self, _url, **_kwargs):
            return Response({"tweets": [{
                "id_str": "1",
                "full_text": "first short link second short link",
                "entities": {"urls": [
                    {"url": "https://t.co/discord", "expanded_url": discord, "indices": [20, 30]},
                    {"url": "https://t.co/layout2", "expanded_url": layout_two, "indices": [31, 40]},
                    {"url": "https://t.co/layout1", "expanded_url": layout_one, "indices": [0, 10]},
                ]},
                "extended_entities": {"media": [
                    {"type": "photo", "media_url_https": "https://img/1"},
                    {"type": "photo", "media_url_https": "https://img/discord"},
                    {"type": "photo", "media_url_https": "https://img/2"},
                ]},
            }]})

    post = SocialDataSource(
        "key", session=MixedLinksSession(), user_ids={"alice": "42"},
    )("alice", None).posts[0]

    assert post.text == "first short link second short link"
    assert post.url_entities == (layout_one, discord, layout_two)
    assert [(layout.image_url, layout.layout_url) for layout in extract_layouts([post], limit=10)] == [
        ("https://img/1", layout_one),
        ("https://img/2", layout_two),
    ]


def test_socialdata_source_rejects_pagination_and_budget():
    source = SocialDataSource("key", session=Session())
    with pytest.raises(Exception): source("alice", "cursor")
    source.guard.check_and_record(); source.guard.check_and_record(); source.guard.check_and_record()
    with pytest.raises(SocialDataBudgetExceeded): source.guard.check_and_record()


def test_max_requests_per_run_is_separate_from_rolling_rate_budget():
    session = Session()
    source = SocialDataSource(
        "key", session=session, user_ids={"alice": "42", "bob": "43"},
        max_requests_per_run=1,
    )
    source("alice", None)
    with pytest.raises(SocialDataBudgetExceeded, match="per-run"):
        source("bob", None)
    assert len(session.calls) == 1


@pytest.mark.parametrize(
    ("status_code", "stops_all_fetching"),
    [(500, False), (402, True), (429, True)],
)
def test_socialdata_http_errors_expose_safe_status_and_scope(status_code, stops_all_fetching):
    class ErrorSession:
        def get(self, url, **_kwargs):
            response = requests.Response()
            response.status_code = status_code
            response.url = url
            response._content = b"provider response body"
            return response

    source = SocialDataSource("key", session=ErrorSession(), user_ids={"alice": "42"})

    with pytest.raises(SocialDataError) as caught:
        source("alice", None)

    assert caught.value.http_status == status_code
    assert caught.value.stop_all_fetching is stops_all_fetching
    assert caught.value.retryable is (status_code >= 500)
    assert "provider response body" not in str(caught.value)


def test_socialdata_payload_error_is_observed_as_retryable_failure():
    class ErrorPayloadSession:
        def get(self, _url, **_kwargs):
            return Response({"status": "error"})

    source = SocialDataSource(
        "key", session=ErrorPayloadSession(), user_ids={"alice": "42"},
    )

    with capture_external_requests("war_layout") as collector:
        with pytest.raises(SocialDataError) as caught:
            source("alice", None)

    assert caught.value.retryable is True
    assert len(collector.events) == 1
    assert collector.events[0].outcome in {"error", "invalid_response"}
