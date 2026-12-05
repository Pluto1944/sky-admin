from __future__ import annotations

import pytest

from modules.coc_sync.clashking import farm_stats


def _member(position: int, town_hall: int) -> dict:
    return {
        "tag": f"#P{position}",
        "name": f"玩家{position}",
        "mapPosition": position,
        "townhallLevel": town_hall,
    }


def test_reference_composition_is_confirmed_50_player_standard():
    assert farm_stats.REFERENCE_COMPOSITION_50 == (
        (18, 26), (17, 9), (16, 6), (15, 6), (14, 2), (13, 1),
    )
    slots = farm_stats.reference_slots()
    assert len(slots) == 50
    assert slots[25] == 18
    assert slots[26:35] == [17] * 9
    assert slots[35:41] == [16] * 6
    assert slots[41:47] == [15] * 6
    assert slots[47:49] == [14, 14]
    assert slots[49] == 13


def test_fixed_reference_calculates_distribution_and_candidates():
    standards = farm_stats.reference_slots()
    members = [_member(position, level) for position, level in enumerate(standards, 1)]
    members[26] = _member(27, 18)
    members[35] = _member(36, 18)
    members[49] = _member(50, 18)
    war = {
        "clan": {"members": members},
        "opponent": {"members": [_member(27, 10)]},
    }

    result = farm_stats.calc_fixed_reference_despeed_config(war)
    candidates = [
        item for item in farm_stats.calc_fixed_reference_member_rushed(war)
        if item["rushed_degree"] > 0
    ]

    assert sum(result["distribution"].values()) == 50
    assert [(item["map_position"], item["despeed_town_hall"], item["rushed_degree"])
            for item in candidates] == [(27, 17, 1), (36, 16, 2), (50, 13, 5)]


def test_fixed_reference_does_not_raise_lower_town_hall():
    result = farm_stats.calc_fixed_reference_despeed_config({
        "clan": {"members": [_member(1, 16)]},
    })

    assert result["avg_th"] == 16.0
    assert result["distribution"]["16"] == 1
    assert farm_stats.calc_fixed_reference_member_rushed({
        "clan": {"members": [_member(1, 16)]},
    })[0]["rushed_degree"] == 0


def test_town_hall_19_is_included_in_realtime_distribution():
    result = farm_stats.calc_realtime_config([
        {"townHallLevel": 19},
        {"townHallLevel": 19},
        {"townHallLevel": 18},
        {"townHallLevel": 17},
    ])

    assert result["avg_th"] == 18.2
    assert result["distribution"]["19"] == 2
    assert result["distribution"]["18"] == 1
    assert result["distribution"]["17"] == 1
    assert sum(result["distribution"].values()) == 4


def test_position_despeed_distribution_preserves_town_hall_19():
    result = farm_stats.calc_position_despeed_config({
        "clan": {"members": [_member(1, 19), _member(3, 18)]},
        "opponent": {"members": [_member(2, 19), _member(4, 17)]},
    })

    assert result["distribution"]["19"] == 1
    assert result["distribution"]["18"] == 1
    assert sum(result["distribution"].values()) == 2


def test_fixed_reference_counts_town_hall_19_against_existing_th18_benchmark():
    result = farm_stats.calc_fixed_reference_despeed_config({
        "clan": {"members": [_member(1, 19)]},
    })

    assert result["distribution"]["18"] == 1
    assert result["distribution"]["19"] == 0
    assert sum(result["distribution"].values()) == 1


def test_farm_stats_can_select_fixed_algorithm_without_changing_api(monkeypatch):
    monkeypatch.setattr(farm_stats, "fetch_clan_members", lambda _tag: [
        {"townHallLevel": 18},
    ])
    monkeypatch.setattr(farm_stats, "fetch_current_war", lambda _tag: {
        "clan": {"members": [_member(27, 18)]},
        "opponent": {"members": []},
    })

    result = farm_stats.get_farm_clan_stats(
        "#FARM", "互刷一营", despeed_algorithm="fixed_reference"
    )

    assert result["member_count"] == 1
    assert result["despeed"]["has_war"] is True
    assert result["replace_candidates"] == [{
        "player_tag": "#P27",
        "account_name": "玩家27",
        "town_hall_level": 18,
        "despeed_town_hall": 17,
        "rushed_degree": 1,
        "map_position": 27,
        "clan_tag": "#FARM",
    }]


def test_historical_position_algorithm_remains_available():
    war = {
        "clan": {"members": [_member(1, 18), _member(2, 18), _member(3, 18)]},
        "opponent": {"members": [_member(1, 18), _member(2, 16), _member(3, 18)]},
    }

    candidates = farm_stats.calc_position_member_rushed(war)

    assert candidates[-1]["map_position"] == 3
    assert candidates[-1]["despeed_town_hall"] == 16
    assert candidates[-1]["rushed_degree"] == 2


def test_dispatcher_switches_between_position_and_fixed_algorithms():
    war = {
        "clan": {"members": [_member(1, 18), _member(2, 18), _member(27, 18)]},
        "opponent": {"members": [_member(1, 18), _member(2, 16), _member(27, 16)]},
    }

    position = farm_stats.calc_member_rushed(war, "position")
    fixed = farm_stats.calc_member_rushed(war, "fixed_reference")

    assert position[-1]["despeed_town_hall"] == 16
    assert position[-1]["rushed_degree"] == 2
    assert fixed[-1]["despeed_town_hall"] == 17
    assert fixed[-1]["rushed_degree"] == 1


def test_farm_stats_defaults_to_configured_position_algorithm(monkeypatch):
    monkeypatch.setattr(farm_stats, "FARM_DESPEED_ALGORITHM", "position")
    monkeypatch.setattr(farm_stats, "fetch_clan_members", lambda _tag: [
        {"townHallLevel": 18},
    ])
    monkeypatch.setattr(farm_stats, "fetch_current_war", lambda _tag: {
        "clan": {"members": [_member(1, 18), _member(2, 18), _member(27, 18)]},
        "opponent": {"members": [_member(1, 18), _member(2, 16), _member(27, 16)]},
    })

    result = farm_stats.get_farm_clan_stats("#FARM", "互刷一营")

    assert result["replace_candidates"][-1]["despeed_town_hall"] == 16
    assert result["replace_candidates"][-1]["rushed_degree"] == 2


def test_dispatcher_rejects_unknown_algorithm():
    with pytest.raises(ValueError, match="不支持的去速本算法"):
        farm_stats.calc_despeed_config({}, "unknown")
