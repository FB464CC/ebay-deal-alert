"""Closet-gap alerts: opt-in, quiet, strict, and no cost to the house feeds."""
import json
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest

import closet_gaps as gaps
import ebay_deal_alert as engine
import vinted_fast as fast

ALL = gaps.load(list(gaps.GAPS))

# gap: (title, brand, size box, price, condition, fits)
ROWS = {
    "chino": [
        ("Brooks Brothers chinos khaki 34x32 flat front", "Brooks Brothers", "W34", 18, "Very good", True),
        ("Ralph Lauren khaki chinos", "Ralph Lauren", "W34 L32", 15, "Very good", True),
        ("Brooks Brothers chinos khaki 38x30", "Brooks Brothers", "W38", 12, "Very good", False),
        ("Brooks Brothers chinos khaki 34x30", "Brooks Brothers", "W34", 12, "Very good", False),
        ("Brooks Brothers khaki chinos", "Brooks Brothers", "W34", 12, "Very good", False),  # no inseam
        ("Brooks Brothers chino shorts khaki 34x32", "Brooks Brothers", "W34", 10, "Good", False),
        ("Dockers khaki pants 34x32", "Dockers", "W34", 8, "Good", False),
    ],
    "rain_jacket": [
        ("Patagonia Torrentshell rain jacket navy", "Patagonia", "L", 40, "Very good", True),
        ("Columbia waterproof rain jacket black", "Columbia", "L", 30, "Very good", True),
        ("Patagonia rain jacket navy", "Patagonia", "S", 30, "Very good", False),
        ("Patagonia rain jacket olive", "Patagonia", "L", 30, "Very good", False),
        ("Columbia waterproof boots black", "Columbia", "L", 30, "Very good", False),
        ("Patagonia rain jacket navy", "Patagonia", "L", 79, "Very good", False),  # over with fee
    ],
    "jeans": [
        ("Levi's 511 dark wash jeans 34x32", "Levi's", "W34", 21, "Very good", True),
        ("AG dark indigo jeans 34x32", "AG Adriano Goldschmied", "W34", 25, "Very good", True),
        ("Levi's 511 dark wash jeans 34x30", "Levi's", "W34", 15, "Very good", False),
        ("Levi's light wash distressed jeans 34x32", "Levi's", "W34", 15, "Good", False),
        ("Levi's women's dark jeans 34x32", "Levi's", "W34", 15, "Good", False),
    ],
    "belt": [
        ("Allen Edmonds dark brown leather belt 36", "Allen Edmonds", "36", 20, "Very good", True),
        ("Trafalgar brown leather dress belt size 36", "Trafalgar", "36 in", 22, "Very good", True),
        ("Allen Edmonds brown leather belt 42", "Allen Edmonds", "42", 15, "Very good", False),
        ("Allen Edmonds tan leather belt 36", "Allen Edmonds", "36", 15, "Very good", False),
        ("Allen Edmonds black leather belt 36", "Allen Edmonds", "36", 15, "Very good", False),
        ("Faux leather brown belt 36", "Shein", "36", 5, "Good", False),
    ],
    "laptop_bag": [
        ("Coach brown leather laptop briefcase", "Coach", None, 55, "Very good", True),
        ("Bosca dark brown leather messenger bag", "Bosca", None, 50, "Good", True),
        ("Targus nylon laptop bag black", "Targus", None, 12, "Good", False),
        ("Coach black leather backpack laptop bag", "Coach", None, 40, "Good", False),
        ("Faux leather briefcase brown", "Coach", None, 10, "Good", False),
        ("Coach brown leather briefcase", "Coach", None, 55, "Satisfactory", False),
    ],
    "shoe": [
        ("Allen Edmonds dark brown chukka boots rubber sole 13 D", "Allen Edmonds", "13", 45, "Very good", True),
        ("Allen Edmonds brown loafers 13 D", "Allen Edmonds", "13", 45, "Very good", False),  # sole unsaid
        ("Allen Edmonds brown loafers rubber sole", "Allen Edmonds", "10", 40, "Very good", False),
        ("Allen Edmonds brown loafers rubber sole 13 EEE", "Allen Edmonds", "13", 40, "Very good", False),
        ("Alden tan derby commando sole", "Alden", "13", 45, "Good", False),
    ],
    "topcoat": [
        ("Brooks Brothers charcoal wool topcoat 42L", "Brooks Brothers", "L", 50, "Very good", True),
        ("Hickey Freeman navy wool overcoat", "Hickey Freeman", "42", 60, "Very good", True),
        ("Brooks Brothers charcoal wool topcoat 46R", "Brooks Brothers", "XXL", 40, "Very good", False),
        ("Brooks Brothers charcoal wool topcoat 42S", "Brooks Brothers", "L", 40, "Very good", False),
        ("Brooks Brothers navy topcoat 42R", "Brooks Brothers", "L", 40, "Very good", False),  # no wool
        ("Calvin Klein navy wool overcoat 42L", "Calvin Klein", "L", 30, "Good", False),
    ],
}


@pytest.mark.parametrize("gap,row", [(g, r) for g, rows in ROWS.items() for r in rows])
def test_only_a_full_fit_passes(gap, row):
    title, brand, size, price, condition, fits = row
    why = gaps.reason(gap, ALL[gap], title=title, brand=brand, size=size, condition=condition,
                      price=price, shipping=5.0)
    assert (why is None) is fits, why


def test_off_by_default():
    config = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
    assert config["VINTED_CLOSET_GAPS"] == []
    assert fast.VINTED_CLOSET_GAPS == {} and gaps.feeds({}) == [] and gaps.load(["nope"]) == {}


def _lane(tmp_path, specs, **kwargs):
    with mock.patch.object(fast, "VINTED_CLOSET_GAPS", specs):
        return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                                   log_path=tmp_path / "log.jsonl",
                                   main_seen_db_path=tmp_path / "main.db", **kwargs)


def _plain_feeds():
    paused = engine._CONFIG.get("VINTED_GIFTS_PAUSED", False)
    return [f for f in fast.VINTED_TEXT_FEEDS
            if not (paused and f.get("background") and f.get("category", "fragrance") == "fragrance")]


def test_empty_list_changes_nothing(tmp_path):
    lane = _lane(tmp_path, {})
    assert lane.schedule == fast.build_feed_schedule(text_feeds=_plain_feeds())
    assert lane._fallback_schedule == fast.build_feed_schedule(
        text_feeds=_plain_feeds(), brand_slots=fast.VINTED_BRAND_SLOTS_PER_TEXT)
    assert not any("gap" in feed for _kind, feed in lane.schedule)


def _pace(schedule):
    """Slots per read of each feed that is not background (and of all brand reads)."""
    background = {f"feed-text-{f['query']}" for f in fast.VINTED_TEXT_FEEDS if f.get("background")}
    reads = Counter("brands" if kind == "brands" else feed["id"] for kind, feed in schedule)
    return {key: len(schedule) / count for key, count in reads.items()
            if key not in background and not key.startswith("feed-gap-")}


def _longest_wait(schedule, key):
    at = [i for i, (kind, feed) in enumerate(schedule)
          if ("brands" if kind == "brands" else feed["id"]) == key]
    return max((b - a) % len(schedule) or len(schedule) for a, b in zip(at, at[1:] + at[:1]))


@pytest.mark.parametrize("names", [["belt"], ["rain_jacket", "jeans", "belt"], list(gaps.GAPS)])
@pytest.mark.parametrize("fallback", [False, True])
def test_house_and_brand_feeds_do_not_slow(tmp_path, names, fallback):
    old, new = _lane(tmp_path, {}), _lane(tmp_path, gaps.load(names))
    old, new = [(x._fallback_schedule if fallback else x.schedule) for x in (old, new)]
    before, after = _pace(old), _pace(new)
    assert before.keys() == after.keys()
    for key, pace in before.items():
        assert after[key] <= pace * 1.01, (key, pace, after[key])
        assert _longest_wait(new, key) <= _longest_wait(old, key) + 2, key  # 2 slots, about 2 s
    assert {f["id"] for _k, f in new if "gap" in f} == {f"feed-gap-{n}" for n in names}


def test_no_background_slot_means_no_gap_feed(tmp_path):
    with mock.patch.object(fast, "VINTED_TEXT_FEEDS", [{"query": "zegna", "max_price": 100}]):
        lane = _lane(tmp_path, ALL)
    assert not any("gap" in feed for _kind, feed in lane.schedule)


def _item(title, brand, size, price, condition, item_id):
    return {"id": item_id, "title": title, "price": {"amount": str(price)},
            "total_item_price": {"amount": str(price)}, "url": f"https://www.vinted.com/items/{item_id}",
            "size_title": size, "user": {"id": 3_000_000_000, "login": "s"},
            "photo": {"url": "https://images.example/m.jpg", "is_main": True}, "photos": [],
            "item_box": {"first_line": brand}, "status": condition}


def test_run_sends_one_quiet_ping_and_leaves_house_rules_alone(tmp_path):
    feed = gaps.feeds(gaps.load(["belt"]))[0]
    good = _item(*ROWS["belt"][0][:5], "9000000001")
    bad = _item(*ROWS["belt"][2][:5], "9000000002")
    ticks = iter(range(0, 10_000))
    lane = _lane(tmp_path, {}, schedule=[("text", feed)], run_seconds=12,
                 clock=lambda: next(ticks), sleeper=lambda _s: None)
    pings = []
    lane._catalog_request = lambda _search: (200, [bad, good])
    lane._ntfy = lambda *a, **k: pings.append((a, k))
    lane._instant_prepass = mock.Mock()
    lane._process_queued_item = mock.Mock()
    lane._price_cuts = mock.Mock()
    lane._second_looks = mock.Mock()
    lane._health_ping = lambda: None
    with mock.patch.object(fast, "VINTED_CLOSET_GAPS", gaps.load(["belt"])), \
            mock.patch.object(fast, "items_newer_than_high_water", lambda items, _w: (items, None)), \
            mock.patch.object(fast, "_in_background", lambda fn, *a, **k: fn(*a, **k)), \
            mock.patch.object(engine, "telegram_mirror"):
        lane.run()
    assert len(pings) == 1
    args, kwargs = pings[0]
    assert args[2] == "2" and kwargs["silent_mirror"] is True and args[4].endswith("9000000001")
    for unused in (lane._instant_prepass, lane._process_queued_item, lane._price_cuts, lane._second_looks):
        unused.assert_not_called()
    conn = engine.init_db(tmp_path / "seen.db")
    assert engine.is_new(conn, "vinted:9000000001") and not engine.is_new(conn, "gap:vinted:9000000001")
    conn.close()
