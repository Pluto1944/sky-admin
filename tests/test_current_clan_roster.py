from config import CLANS


def test_current_owned_clan_roster_order_and_categories():
    enabled = [clan for clan in CLANS if clan.get("enabled", True)]

    assert [clan["tag"] for clan in enabled] == [
        "#2QQ",
        "#LQR",
        "#U2L",
        "#UUP2",
        "#L0YLR02L",
        "#YCOC",
        "#9V9",
        "#U2UL",
        "#R88U8",
        "#2LRQ88JQR",
        "#U89",
        "#2JU",
        "#P2YPYLJ",
    ]
    assert [clan["category"] for clan in enabled] == [
        "combat",
        "normal",
        "normal",
        "normal",
        "flat",
        "farm",
        "farm",
        "farm",
        "farm",
        "farm",
        "farm",
        "farm",
        "farm",
    ]
    assert next(clan for clan in enabled if clan["tag"] == "#L0YLR02L")["name"] == "冰风谷wy"
    assert next(clan for clan in enabled if clan["tag"] == "#UUP2")["name"] == "渐变骑士团"
    assert next(clan for clan in enabled if clan["tag"] == "#P2YPYLJ")["name"] == "不打部落战只做捐兵狂26部"
    assert all(clan["tag"] != "#2COUL898" for clan in enabled)
