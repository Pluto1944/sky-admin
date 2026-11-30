"""COC 官方客户端的 HTTP 错误语义。"""
from __future__ import annotations

import json
from io import BytesIO
from urllib.error import HTTPError

import pytest

from modules.coc_sync.official.api_client import CocApiClient, CocApiError


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class _Opener:
    def __init__(self):
        self.requests = []

    def open(self, request, timeout):
        self.requests.append((request, timeout))
        return _Response({"items": [{"startTime": "20261002T070000.000Z"}]})


class _NotFoundOpener:
    def open(self, request, timeout):
        raise HTTPError(
            request.full_url,
            404,
            "Not Found",
            {},
            BytesIO(b'{"reason":"notFound"}'),
        )


def test_capital_raid_request_uses_injected_direct_opener():
    opener = _Opener()
    client = CocApiClient(token="test-token", opener=opener)

    seasons = client.get_capital_raid_seasons("#ABC", limit=4)

    assert seasons[0]["startTime"] == "20261002T070000.000Z"
    request, timeout = opener.requests[0]
    assert request.full_url.endswith("/clans/%23ABC/capitalraidseasons?limit=4")
    assert request.headers["Authorization"] == "Bearer test-token"
    assert timeout == 15


def test_player_not_found_preserves_http_status():
    client = CocApiClient(token="test-token", opener=_NotFoundOpener())

    with pytest.raises(CocApiError) as exc_info:
        client.get_player("#MISSING")

    assert exc_info.value.status_code == 404
