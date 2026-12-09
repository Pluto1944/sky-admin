import pytest

from .socialdata_guard import SocialDataBudgetExceeded, SocialDataBudgetGuard


def test_guard_rejects_fourth_request(monkeypatch):
    clock = iter([0.0, 1.0, 2.0, 3.0])
    monkeypatch.setattr("modules.war_layout.socialdata_guard.time.monotonic", lambda: next(clock))
    guard = SocialDataBudgetGuard()
    guard.check_and_record()
    guard.check_and_record()
    guard.check_and_record()
    with pytest.raises(SocialDataBudgetExceeded):
        guard.check_and_record()


def test_guard_allows_next_window(monkeypatch):
    clock = iter([0.0, 1.0, 2.0, 60.0])
    monkeypatch.setattr("modules.war_layout.socialdata_guard.time.monotonic", lambda: next(clock))
    guard = SocialDataBudgetGuard()
    for _ in range(3):
        guard.check_and_record()
    guard.check_and_record()


def test_wait_and_record_paces_requests_within_free_budget(monkeypatch):
    now = [0.0]
    sleeps = []
    monkeypatch.setattr("modules.war_layout.socialdata_guard.time.monotonic", lambda: now[0])

    def advance(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr("modules.war_layout.socialdata_guard.time.sleep", advance)
    guard = SocialDataBudgetGuard()
    request_times = []
    for _ in range(4):
        guard.wait_and_record()
        request_times.append(now[0])

    assert sleeps == [60.0]
    assert request_times == [0.0, 0.0, 0.0, 60.0]


def test_guard_cannot_be_configured_above_free_budget():
    with pytest.raises(ValueError, match="free-budget"):
        SocialDataBudgetGuard(max_requests=8)
    with pytest.raises(ValueError, match="free-budget"):
        SocialDataBudgetGuard(window_seconds=1)
