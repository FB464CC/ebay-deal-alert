"""12-22 review: second looks must not repeat, flood or stall, and loosened rules keep his closed decisions."""
import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

NOW = datetime.now(timezone.utc)
FEED = {"id": "feed-brands", "brand_ids": [1]}
SHELF = {"id": "feed-shelf", "brand_ids": [1]}
KEY = "vinted:11000000001"


def _item(title="Brunello Cucinelli Cashmere Sweater", price=15, size="L", brand="Brunello Cucinelli", item_id=11000000001):
    return {"id": item_id, "title": title, "url": f"/items/{item_id}", "price": {"amount": str(price)}, "photos": [],
            "photo": {"url": "https://x/a.webp"}, "item_box": {"first_line": brand}, "size_title": size, "user": {"id": 5}}


def _row(**over):
    return {"timestamp": (NOW - timedelta(hours=30)).isoformat(), "item_id": KEY,
            "title": "Brunello Cucinelli Cashmere Sweater", "item_price": 15.0, "verdict": "REJECTED",
            "reason": "size L won't fit", "ai_checked": False, "delivered": False, **over}


@pytest.fixture
def make(tmp_path):
    def build(*rows, same_rules=False):
        log = tmp_path / "l.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        lane = fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                                   main_seen_db_path=tmp_path / "none.db", log_path=log, run_seconds=60)
        lane.pings = []
        lane._ntfy = lambda title, *a, **k: lane.pings.append(title) or True
        lane._remember_judged_prices()
        since = (NOW - timedelta(hours=40)).isoformat()
        lane._note_rules({"rules": {"hash": fast._rules_hash(), "since": since}} if same_rules else {})
        return lane
    return build


def _look(lane, items, feed=FEED, new=()):
    conn = engine.init_db(lane.seen_db_path)
    try:
        return lane._second_looks(conn, items, list(new), feed, "brands")
    finally:
        conn.close()


def _judge(lane, item, reason="AI photos show something else"):
    listing = fast.marketplaces._vinted_item_to_listing(item)
    conn = engine.init_db(lane.seen_db_path)
    lane._finish(conn, {"listing": listing, "item_price": listing["price"]["value"]}, listing["itemId"], None, 1, reason)
    conn.commit()
    conn.close()


def test_a_row_judged_this_run_is_not_judged_again_on_the_shelf(make):
    lane = make(same_rules=True)
    _judge(lane, _item())
    assert _look(lane, [_item()], SHELF) == []


def test_a_price_cut_judged_this_run_is_not_judged_again(make):
    lane = make(_row(item_price=60.0, reason="price table: ~$70 all-in is over half the $90"))
    _judge(lane, _item(price=30))
    assert _look(lane, [_item(price=30)]) == []


@pytest.mark.parametrize("verdict", ["NO_AI_BUDGET", "STRONG_LOOK_UNAVAILABLE", "CRASHED", "REJECTED"])
def test_a_row_already_on_his_phone_is_never_reopened(make, verdict):
    assert _look(make(_row(verdict=verdict, vinted_instant_alerted=True)), [_item()]) == []
    assert _look(make(_row(verdict=verdict, delivered=True)), [_item()]) == []


def test_an_early_skip_after_a_fast_ping_is_logged_as_pinged(make):
    lane = make()
    lane._instant_pinged.add(KEY)
    _judge(lane, _item(), "condition hard-fail keyword")
    assert json.loads(lane.log_path.read_text(encoding="utf-8"))["vinted_instant_alerted"] is True


def _prepass(lane, items):
    conn = engine.init_db(lane.seen_db_path)
    lane._instant_prepass(conn, None, items, "brands", FEED)
    conn.close()
    return lane.pings


def test_a_reopened_row_gets_no_unchecked_fast_ping(make):
    assert len(_prepass(make(), [_item()])) == 1  # a new row does
    lane = make(_row())
    found = _look(lane, [_item()])
    assert len(found) == 1 and _prepass(lane, found) == []


def test_one_read_never_fills_the_queue_with_old_rows(make):
    rows = [_item(f"Brunello Cucinelli Cashmere Sweater {chr(97 + i % 26) * 4}", item_id=11000000100 + i) for i in range(60)]
    lane = make(same_rules=True)
    first = _look(lane, rows, SHELF)
    assert len(first) == fast.VINTED_SECOND_LOOKS_QUEUED
    second = _look(lane, rows, SHELF)  # the rest wait for the next read
    assert len(second) == len(first) and not {i["id"] for i in first} & {i["id"] for i in second}


def test_the_rules_mark_survives_a_block(make, monkeypatch):
    lane = make()
    fast._save_state(lane.state_path, {"version": 1, "searches": {}, "rules": {"hash": "old", "since": "2026-01-01"}})
    clock, reads = [0.0], [0]
    lane.clock = lambda: clock[0]
    lane.sleeper = lambda s: clock.__setitem__(0, clock[0] + min(s, 1))
    lane._heal_models = lane._health_ping = lambda *a: None
    lane._maybe_poll_feedback = lambda state: None
    lane.schedule = [("brands", FEED)]

    def read(_feed):
        reads[0] += 1
        if reads[0] == 1:
            lane._pending_block = fast.VintedRequestBlocked(429)
        if reads[0] > 2:
            clock[0] = 1e9
            return 500, None
        return 200, [_item()]
    lane._brand_catalog_request = read
    lane.run()
    assert json.loads(lane.state_path.read_text(encoding="utf-8"))["rules"]["hash"] == fast._rules_hash()


def test_a_page_timeout_does_not_say_the_check_is_unfinished(make, monkeypatch):
    monkeypatch.setattr(engine, "fetch_vinted_item_page_details", lambda url: {"_fetch_failed": True})
    lane = make()
    lane._instant_pinged.add(KEY)
    lane._process_queued_item(_item(), lane._route(_item(), None), time.monotonic() + 60)
    assert lane._retry_due == {KEY} and lane.pings == []


# --- loosened rules
def _listing(title, size="", price=20):
    return {"itemId": "vinted:1", "title": title, "size": size, "price": {"value": price}}


@pytest.mark.parametrize("title,lone", [
    ("Canali Wool Jacket 42R leather buttons", True), ("Brioni Wool Jacket 42R suede elbow patches", True),
    ("Zegna Jacket 42R quilted lining", True), ("Canali jacket 42R marked down", True),
    ("Canali leather jacket 42R", False), ("Zegna suede bomber jacket 42R", False), ("Zegna field jacket 42R", False)])
def test_a_trim_word_does_not_make_a_blazer_casual(title, lone):
    reason = fast._menswear_shape_reason(_listing(title), "canali", "tailoring")
    assert ("lone blazer" in str(reason)) is lone


def test_a_suit_with_no_size_gets_no_unchecked_ping(make):
    assert _prepass(make(), [_item("Kiton gray suit", 25, "", "Kiton")]) == []


@pytest.mark.parametrize("text,his", [
    ("measures in at a 42", True), ("chest 42", True), ("chest 42 inches", True), ("size 42 in great shape", True),
    ("Tagged 42 Long", True), ("fits like a 42R", True), ("EU size 52", True),
    ("Measures 42 inches long", False), ("length 42 long, pit to pit 25", False), ('measures 42" from collar to hem', False),
    ("Size XL, fits 46-48. Measures 42in long", False), ("fits a 52 inch chest", False)])
def test_a_42_inch_long_coat_is_not_a_size_42(text, his):
    assert fast._desc_says_42(text) is his


@pytest.mark.parametrize("text,blocked", [
    ("beautiful sweater for women", True), ("this is a women's medium", True), ("womens l, worn once", True),
    ("ladies cashmere cardigan", True), ("women’s cashmere sweater", True),
    ("cleaning out closets. husband (m-xl tops). boys size 20 down to 2t. women's shoes 8", False),
    ("men's and women's shoes in my closet", False)])
def test_a_womens_piece_filed_under_men_is_still_blocked(text, blocked):
    reason = engine._text_safety_hard_fails(f"zegna sweater {text}", "knitwear", "zegna sweater", mens_category=True)
    assert bool(reason) is blocked


def test_an_xl_purple_label_dress_shirt_is_still_blocked():
    reason = fast._ai_lone_tailoring_reason(
        "Polo Ralph Lauren Purple Label blue striped button-up shirt", "other",
        _listing("Ralph Lauren Purple Label Shirt XL", "XL"), "purple label")
    assert "XL dress shirt" in str(reason)


@pytest.mark.parametrize("size,off", [("S", False), ("3XL", True), ("4XL", True)])
def test_italian_number_only_overrides_a_small_box(size, off):
    assert bool(fast._off_size_reason(_listing("Loro Piana sweater size 48", size), "knitwear")) is off
