from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from modules.coc_sync.clashking import client


def test_fetch_current_legend_season_uses_tag_encoded_endpoint(monkeypatch):
    seen = []
    payload = {"seasonStart": "2026-11-23T05:00:00.000Z"}
    monkeypatch.setattr(client, "_curl_get", lambda url: seen.append(url) or payload)

    result = client.fetch_current_legend_season("#abc123")

    assert result == payload
    assert seen == [
        "https://api.clashk.ing/v2/player/%23ABC123/legend/season"
    ]


def test_fetch_legend_day_attacks_batches_tags_and_preserves_missing(monkeypatch):
    seen = []

    def fake_post(url, payload):
        seen.append((url, payload))
        return {
            "items": [
                {"tag": "#ABC123", "attacks": 7},
                {"tag": "#DEF456", "attacks": 0},
            ]
        }

    monkeypatch.setattr(client, "_curl_post_json", fake_post)
    result = client.fetch_legend_day_attacks(
        "2026-11-22", ["#def456", "abc123", "#abc123"]
    )

    assert result == {"ABC123": 7, "DEF456": 0}
    assert seen == [
        (
            "https://api.clashk.ing/v2/legends/days",
            {"day": "2026-11-22", "tags": ["#ABC123", "#DEF456"]},
        )
    ]


def test_fetch_legend_day_attacks_rejects_more_than_100_tags():
    with pytest.raises(ValueError, match="100"):
        client.fetch_legend_day_attacks(
            "2026-11-22", [f"#{index}" for index in range(101)]
        )


def test_curl_post_json_sends_json_payload(monkeypatch):
    calls = []
    monkeypatch.setattr(client, "observe_external_request", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        client.subprocess,
        "run",
        lambda args, **kwargs: calls.append((args, kwargs))
        or SimpleNamespace(returncode=0, stdout='{"items": []}'),
    )

    result = client._curl_post_json(
        "https://api.clashk.ing/v2/legends/days",
        {"day": "2026-11-22", "tags": ["#ABC123"]},
    )

    assert result == {"items": []}
    args, kwargs = calls[0]
    assert args[:3] == ["curl", "-s", "-X"]
    assert "POST" in args
    assert "Content-Type: application/json" in args
    assert "{\"day\":\"2026-11-22\",\"tags\":[\"#ABC123\"]}" in args
    assert kwargs["timeout"] == 30
