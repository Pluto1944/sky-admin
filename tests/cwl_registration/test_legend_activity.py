import pytest

from modules.cwl_registration import legend_activity


def _teams():
    return [
        {
            "team_name": "泰坦二",
            "clan_tag": "#TITAN2",
            "category": "combat",
            "league_level": "Titan League II",
            "members": [
                {"account_name": "低活跃", "player_tag": "#LOW"},
                {"account_name": "刚好达标", "player_tag": "#EDGE"},
            ],
        },
        {
            "team_name": "泰坦三",
            "clan_tag": "#TITAN3",
            "category": "combat",
            "league_level": "Titan League III",
            "members": [
                {"account_name": "高活跃", "player_tag": "#HIGH"},
                {"account_name": "缺Tag", "player_tag": None},
            ],
            "substitutes": [
                {"account_name": "低活跃替补", "player_tag": "#SUB"},
            ],
        },
        {
            "team_name": "泰坦壳子",
            "clan_tag": "#SHELL",
            "category": "shell",
            "league_level": "Titan League II",
            "members": [{"account_name": "壳子成员", "player_tag": "#SHELLMEM"}],
        },
        {
            "team_name": "冠军三",
            "clan_tag": "#CHAMPION",
            "category": "combat",
            "league_level": "Champion League III",
            "members": [{"account_name": "冠军成员", "player_tag": "#CHAMP"}],
        },
    ]


def test_collect_titan_legend_activity_alerts_only_final_titan_combat_members(
    monkeypatch,
):
    monkeypatch.setattr(
        legend_activity,
        "fetch_current_legend_season",
        lambda _tag: {
            "seasonStart": "2026-11-23T05:00:00.000Z",
            "seasonEnd": "2026-12-21T05:00:00.000Z",
        },
    )
    requested_days = []
    attacks_by_tag = {"#LOW": 5, "#EDGE": 6, "#HIGH": 8, "#SUB": 3}

    def fake_fetch_day(day, tags):
        requested_days.append(day)
        return {tag.lstrip("#"): attacks_by_tag[tag] for tag in tags}

    monkeypatch.setattr(legend_activity, "fetch_legend_day_attacks", fake_fetch_day)

    report = legend_activity.collect_titan_legend_activity(_teams())

    assert report["season_start"] == "2026-10-26"
    assert report["season_end"] == "2026-11-22"
    assert report["season_days"] == 28
    assert report["max_attacks"] == 224
    assert report["threshold_attacks"] == 168
    assert len(requested_days) == 28
    assert requested_days[0] == "2026-10-26"
    assert requested_days[-1] == "2026-11-22"
    assert [(item["account_name"], item["observed_attacks"]) for item in report["low_activity"]] == [
        ("低活跃", 140), ("低活跃替补", 84)
    ]
    assert [item["account_name"] for item in report["incomplete"]] == ["缺Tag"]
    assert all(
        item["account_name"] not in {"壳子成员", "冠军成员"}
        for item in report["low_activity"] + report["incomplete"]
    )

    formatted = legend_activity.format_titan_legend_activity_report(report)
    assert "低活跃告警（2 人）" in formatted
    assert "低活跃 #LOW（正式成员）｜140/224 刀（62.5%）" in formatted
    assert "低活跃替补 #SUB（替补）｜84/224 刀（37.5%）" in formatted
    assert "数据不完整、无法判断（1 人）" in formatted
    assert "刚好达标" not in formatted


def test_missing_day_record_is_incomplete_and_never_reported_as_low(monkeypatch):
    monkeypatch.setattr(
        legend_activity,
        "fetch_current_legend_season",
        lambda _tag: {
            "seasonStart": "2026-11-23T05:00:00Z",
            "seasonEnd": "2026-12-21T05:00:00Z",
        },
    )

    def fake_fetch_day(day, tags):
        counts = {tag.lstrip("#"): 0 for tag in tags}
        if day == "2026-10-27":
            counts.pop("EDGE", None)
        return counts

    monkeypatch.setattr(legend_activity, "fetch_legend_day_attacks", fake_fetch_day)
    report = legend_activity.collect_titan_legend_activity(_teams())

    assert "刚好达标" not in {
        item["account_name"] for item in report["low_activity"]
    }
    by_name = {item["account_name"]: item for item in report["incomplete"]}
    assert by_name["刚好达标"]["available_days"] == 27
    assert by_name["刚好达标"]["observed_attacks"] == 0
    assert by_name["刚好达标"]["reason"] == "赛季内部分传奇日未返回该账号记录"


def test_clashking_failure_marks_members_unavailable_without_blocking(monkeypatch):
    monkeypatch.setattr(legend_activity, "fetch_current_legend_season", lambda _tag: None)
    monkeypatch.setattr(
        legend_activity,
        "fetch_legend_day_attacks",
        lambda *_args: pytest.fail("季节窗口不可用时不应请求每日数据"),
    )

    report = legend_activity.collect_titan_legend_activity(_teams())

    assert report["state"] == "unavailable"
    assert not report["low_activity"]
    assert {item["account_name"] for item in report["incomplete"]} == {
        "低活跃", "刚好达标", "高活跃", "缺Tag", "低活跃替补"
    }
    assert "名单编排不受影响" in legend_activity.format_titan_legend_activity_report(report)


def test_no_titan_team_skips_external_api_calls(monkeypatch):
    monkeypatch.setattr(
        legend_activity,
        "fetch_current_legend_season",
        lambda *_args: pytest.fail("没有泰坦队伍时不应访问 ClashKing"),
    )

    report = legend_activity.collect_titan_legend_activity([_teams()[-1]])

    assert report["state"] == "no_titan_members"
    assert "没有泰坦联赛实战队伍成员" in legend_activity.format_titan_legend_activity_report(report)


def test_invalid_warning_ratio_is_rejected():
    with pytest.raises(ValueError, match="warning_ratio"):
        legend_activity.collect_titan_legend_activity([], warning_ratio=0)
