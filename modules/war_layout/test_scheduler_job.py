import sqlite3
from types import SimpleNamespace

import requests

from .models import PostPayload
from .media import ImageDownloadError
from .repository import WarLayoutRepository
from .scheduler_job import build_http_service, run_job
from .service import WarLayoutService
from .settings import WarLayoutSettings
from .source_x import AuthorFetchFailure, XPage, XSource
from .wechat_publisher import WeChatPublisher


def _service():
    source = XSource(lambda *_: XPage((PostPayload("p", "a", "https://link.clashofclans.com/x", ("https://img/x",)),)))
    publisher = WeChatPublisher(lambda _: "m", lambda _: "d")
    return WarLayoutService(source, WarLayoutRepository(sqlite3.connect(":memory:")), publisher)


def test_scheduler_wrapper_returns_serializable_success():
    result = run_job(_service(), WarLayoutSettings(("a",), "token"), dry_run=True)
    assert result["status"] == "success"
    assert result["layouts"] == 1


def test_scheduler_wrapper_hides_error_details():
    result = run_job(_service(), WarLayoutSettings((), ""), dry_run=True)
    assert result == {"status": "failed", "reason": "ValueError"}


def test_scheduler_wrapper_reports_partial_draft_as_incomplete():
    class _PartialService:
        def run_once(self, *args, **kwargs):
            return SimpleNamespace(
                posts=2,
                layouts=2,
                discovered=2,
                skipped=0,
                draft=SimpleNamespace(media_id="draft-1"),
                mass_send=None,
                fetch_failures=(AuthorFetchFailure("broken", "SocialDataError"),),
            )

    settings = WarLayoutSettings(
        ("first", "broken"),
        "token",
        wechat_app_id="app",
        wechat_app_secret="secret",
    )

    result = run_job(_PartialService(), settings, dry_run=False)

    assert result["status"] == "failed"
    assert result["reason"] == "部分作者拉取失败（broken: SocialDataError）；已创建部分草稿，未群发"
    assert result["draft_media_id"] == "draft-1"
    assert result["fetch_failures"] == [{"author": "broken", "error_type": "SocialDataError"}]


def test_scheduler_wrapper_reports_deferred_partial_batch():
    class _PartialService:
        def run_once(self, *args, **kwargs):
            assert kwargs["collection_batch_id"] == "scheduled:2026-12-09"
            assert kwargs["defer_partial_draft"] is True
            return SimpleNamespace(
                posts=2,
                layouts=4,
                discovered=2,
                skipped=0,
                draft=None,
                mass_send=None,
                fetch_failures=(AuthorFetchFailure("broken", "SocialDataError"),),
            )

    settings = WarLayoutSettings(
        ("first", "broken"), "token",
        wechat_app_id="app",
        wechat_app_secret="secret",
    )
    result = run_job(
        _PartialService(),
        settings,
        dry_run=False,
        collection_batch_id="scheduled:2026-12-09",
        defer_partial_draft=True,
    )

    assert result["status"] == "failed"
    assert result["layouts"] == 4
    assert result["draft_media_id"] is None
    assert "已暂存 4 个阵型" in result["reason"]


def test_scheduler_wrapper_reports_safe_image_failure_stage():
    class _FailingService:
        def run_once(self, *args, **kwargs):
            raise ImageDownloadError("pbs.twimg.com", requests.ConnectionError("secret"), 4)

    result = run_job(_FailingService(), WarLayoutSettings(("a",), "token"), dry_run=True)

    assert result == {
        "status": "failed",
        "reason": "ImageDownloadError(pbs.twimg.com, ConnectionError, attempts=4)",
    }


def test_http_service_uses_proxy_only_for_image_downloads():
    source_session = requests.Session()
    settings = WarLayoutSettings(
        ("a",),
        "token",
        wechat_app_id="app",
        wechat_app_secret="secret",
        image_proxy_url="http://127.0.0.1:17895",
    )

    service = build_http_service(sqlite3.connect(":memory:"), settings, session=source_session)
    image_session = service.materializer.downloader.session

    assert image_session is not source_session
    assert image_session.trust_env is False
    assert image_session.proxies == {
        "http": "http://127.0.0.1:17895",
        "https": "http://127.0.0.1:17895",
    }


def test_socialdata_uses_direct_session_and_keeps_image_session_separate(monkeypatch):
    sessions = []

    class Session:
        def __init__(self):
            self.trust_env = True
            self.proxies = {}
            sessions.append(self)

    monkeypatch.setattr("modules.war_layout.scheduler_job.requests.Session", Session)
    settings = WarLayoutSettings(
        ("alice",),
        "token",
        socialdata_api_key="key",
        source="socialdata",
        socialdata_user_ids={"alice": "42"},
    )

    service = build_http_service(sqlite3.connect(":memory:"), settings)

    assert service.source.transport.session is sessions[1]
    assert service.source.transport.session.trust_env is False
    assert service.materializer.downloader.session is sessions[0]
    assert service.materializer.downloader.session.trust_env is True


class _CapturingService:
    def __init__(self):
        self.auto_mass_send = None

    def run_once(self, authors, *, dry_run, auto_mass_send):
        self.auto_mass_send = auto_mass_send
        return SimpleNamespace(
            posts=0,
            layouts=0,
            discovered=0,
            skipped=0,
            draft=None,
            mass_send=None,
        )

    def refresh_mass_send_statuses(self):
        return {}


def test_scheduler_switch_cannot_be_bypassed_by_true_override():
    service = _CapturingService()
    settings = WarLayoutSettings(("a",), "token", wechat_app_id="app", wechat_app_secret="secret")

    result = run_job(service, settings, dry_run=False, auto_mass_send=True)

    assert result["status"] == "success"
    assert service.auto_mass_send is False


def test_scheduler_switch_allows_explicit_mass_send_when_enabled():
    service = _CapturingService()
    settings = WarLayoutSettings(
        ("a",),
        "token",
        wechat_app_id="app",
        wechat_app_secret="secret",
        auto_mass_send=True,
    )

    result = run_job(service, settings, dry_run=False, auto_mass_send=True)

    assert result["status"] == "success"
    assert service.auto_mass_send is True
