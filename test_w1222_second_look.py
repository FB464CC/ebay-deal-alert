"""12-22: a fixed rule must reach the listings the old rule threw out."""
import json
from datetime import datetime, timedelta, timezone

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

NOW = datetime.now(timezone.utc)
COATS = {"id": "feed-text-overcoat", "query": "overcoat"}


def _item(title="Canali Wool Cashmere Full Length Overcoat $4300", price=60, size="L", item_id=11284183888):
    return {"id": item_id, "title": title, "url": f"/items/{item_id}", "price": {"amount": str(price)}, "photos": [],
            "photo": {"url": "https://x/a.webp"}, "item_box": {"first_line": "Canali"}, "size_title": size}


def _row(reason="overcoat lane: size L is not 42R/42L/EU 52 (owner 12-15)", hours=30, **over):
    return {"timestamp": (NOW - timedelta(hours=hours)).isoformat(), "item_id": "vinted:11284183888",
            "title": "Canali Wool Cashmere Full Length Overcoat $4300", "item_price": 60.0,
            "verdict": "REJECTED", "reason": reason, "ai_checked": False, "delivered": False, **over}


def _lane(tmp_path, *rows, rules=None):
    log = tmp_path / "l.jsonl"
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    lane = fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                               log_path=log, dry_run=True)
    lane._remember_judged_prices()
    lane._note_rules({} if rules is None else {"rules": rules})
    return lane


def _look(lane, item, feed=COATS, kind="text", new=()):
    conn = engine.init_db(lane.seen_db_path)
    try:
        return [i["id"] for i in lane._second_looks(conn, [item], list(new), feed, kind)]
    finally:
        conn.close()


def _same_rules(hours):
    return {"hash": fast._rules_hash(), "since": (NOW - timedelta(hours=hours)).isoformat()}


def test_the_canali_coat_is_looked_at_again_once_the_rule_is_fixed(tmp_path):
    lane = _lane(tmp_path, _row())
    assert _look(lane, _item()) == [11284183888]
    assert _look(lane, _item()) == []  # once


def test_without_a_rule_change_an_unchanged_skip_stays_skipped(tmp_path):
    assert _look(_lane(tmp_path, _row(), rules=_same_rules(40)), _item()) == []
    # a day after the change the window closes
    assert _look(_lane(tmp_path, _row(hours=60), rules=_same_rules(30)), _item()) == []


def test_a_restart_with_the_same_rules_keeps_the_window_open(tmp_path):
    assert _look(_lane(tmp_path, _row(), rules=_same_rules(5)), _item()) == [11284183888]


@pytest.mark.parametrize("item", [_item(size="XXL"), _item(price=400), _item(title="Canali Plaid Wool Overcoat 46R")])
def test_a_row_todays_rules_still_refuse_is_not_opened(tmp_path, item):
    assert _look(_lane(tmp_path, _row()), item) == []


@pytest.mark.parametrize("row", [
    _row(ai_checked=True), _row(delivered=True), _row(hours=24 * 30),
    _row(reason="account ~1 days old with 0 reviews selling a $60 item (never-ship scam pattern)"),
    _row(reason="listing can't be bought (is_reserved)")])
def test_judged_pinged_old_and_seller_skips_stay_skipped(tmp_path, row):
    assert _look(_lane(tmp_path, row), _item()) == []


def test_a_seller_edit_gets_a_second_look(tmp_path):
    same = _same_rules(40)
    old = _row(title="Canali Overcoat 46R")
    assert _look(_lane(tmp_path, old, rules=same), _item()) == [11284183888]
    sized = _row(vinted_size_box="XL")
    assert _look(_lane(tmp_path, sized, rules=same), _item()) == [11284183888]
    assert _look(_lane(tmp_path, _row(vinted_size_box="L"), rules=same), _item()) == []


def test_the_brand_added_by_the_web_page_is_not_an_edit(tmp_path):
    old = _row(title="Wool Cashmere Full Length Overcoat $4300")
    assert _look(_lane(tmp_path, old, rules=_same_rules(40)), _item()) == []


def test_a_small_cut_counts_after_a_price_skip(tmp_path):
    old = _row(reason="price table: ~$110 all-in is over half the $196 this sells for used (no AI check)", item_price=92.0)
    lane = _lane(tmp_path, old, rules=_same_rules(40))
    assert _look(lane, _item(price=82)) == [11284183888]
    assert _look(_lane(tmp_path, old, rules=_same_rules(40)), _item(price=92)) == []


def test_coats_already_on_the_shelf_are_judged_once(tmp_path):
    lane = _lane(tmp_path, rules=_same_rules(40))
    shelf = {"id": "feed-coat-shelf", "brand_ids": [1]}
    assert _look(lane, _item(), feed=shelf, kind="brands") == [11284183888]
    assert _look(lane, _item(), feed=shelf, kind="brands") == []
    # another feed's old stock is still left alone
    assert _look(_lane(tmp_path, rules=_same_rules(40)), _item(), feed={"id": "feed-brands"}, kind="brands") == []


def test_no_photo_check_means_no_verdict(tmp_path):
    lane = _lane(tmp_path, _row(verdict="NO_AI_BUDGET", reason="x"), rules=_same_rules(40))
    assert _look(lane, _item()) == [11284183888]


def test_the_seen_mark_is_removed_and_the_cap_holds(tmp_path, monkeypatch):
    lane = _lane(tmp_path, _row())
    conn = engine.init_db(lane.seen_db_path)
    conn.execute("DELETE FROM seen")
    monkeypatch.setattr(fast, "VINTED_SECOND_LOOKS_PER_RUN", 0)
    assert lane._second_looks(conn, [_item()], [], COATS, "text") == []
    conn.close()


def test_state_keeps_the_rules_mark(tmp_path):
    path = tmp_path / "s.json"
    fast._save_state(path, {"version": 1, "searches": {}, "rules": {"hash": "a", "since": "b"}})
    assert fast._load_state(path)["rules"] == {"hash": "a", "since": "b"}


# --- same mistake elsewhere: a missing word read as a no
def _listing(title, price, size=""):
    return {"title": title, "price": {"value": price}, "size": size}


def test_a_briefcase_with_no_material_named_is_opened_only_when_cheap():
    bag = {"id": "vinted-briefcase"}
    kind = fast._lane_kind(bag["id"])
    if kind != "bag":
        bag = next(s for s in engine.SAVED_SEARCHES if fast._lane_kind(s.get("id")) == "bag")
    for title, price, opened in [("Louis Vuitton Briefcase", 100, True), ("Louis Vuitton Briefcase", 500, False),
                                 ("Tumi ballistic nylon briefcase", 20, False)]:
        listing = _listing(title, price)
        assert fast._bag_needs_text(listing, bag, fast._lane_reason(listing, bag)) is opened, title


@pytest.mark.parametrize("title,size,desc,unstated", [
    ("Italian brand Ermenegildo Zegna gray suit", "", "", True),
    ("Ermenegildo Zegna gray suit", "L", "great condition", True),
    ("Ermenegildo Zegna gray suit", "", "chest is 38", False),
    ("Canali suit 46R", "", "", False), ("Canali suit", "XXL", "", False),
    ("canali mens Italian suit pants", "", "", False), ("Hickey Freeman Suit Jacket", "", "", False)])
def test_a_suit_nobody_sized_goes_to_the_photos(title, size, desc, unstated):
    listing = {**_listing(title, 20, size), "description": desc}
    assert fast._suit_size_unstated(listing) is unstated
    assert (fast._menswear_shape_reason(listing, "zegna", "tailoring") is None) is unstated


def test_that_suit_still_needs_a_readable_size_label(tmp_path):
    lane = _lane(tmp_path)
    result = {"listing": _listing("Ermenegildo Zegna gray suit", 20), "category": "tailoring",
              "vinted_strong_checked": True, "vinted_strong_counterfeit_indicators": False,
              "vinted_strong_size_on_tag": None, "vinted_strong_condition_grade": "good"}
    assert "size not stated" in str(lane._strong_look_veto_reason(result))


CLOSET = "cleaning out all closets in my home. husband (m-xl tops) 32-36 pants. boys size 20 down to 2t. women's shoes 8"


@pytest.mark.parametrize("title,text,mens,blocked", [
    ("ermenegildo zegna button up", CLOSET, True, False),
    ("ermenegildo zegna button up", CLOSET, False, True),
    ("brunello cucinelli sweater", "size l but fits like a women's m or men's s", True, True),
    ("zegna women's sweater", "soft", True, True),
    ("zegna sweater", "women's sweater in great shape", True, True)])
def test_a_closet_sale_blurb_does_not_make_a_mens_shirt_womens(title, text, mens, blocked):
    reason = engine._text_safety_hard_fails(f"{title} {text}", "dress-shirts", title, mens_category=mens)
    assert bool(reason) is blocked


@pytest.mark.parametrize("title,text,blocked", [
    ("coach vintage leather briefcase for women or men", "classic. for men or women.", False),
    ("coach women's leather briefcase", "classic", True),
    ("canali coat", "men's or women's coat", True)])
def test_a_briefcase_for_either_is_not_a_womens_bag(title, text, blocked):
    assert bool(engine._text_safety_hard_fails(f"{title} {text}", "work-bags", title)) is blocked


@pytest.mark.parametrize("title,size,price,feed,opened", [
    ("Kiton Mens Burgundy Pink White Gingham Check Button Up Shirt Size L", "L", 126, "kiton", False),
    ("Kiton Mens Burgundy Pink White Gingham Check Button Up Shirt Size L", "L", 25, "kiton", True),
    ("Canali Wool Cashmere Full Length Overcoat", "L", 200, "overcoat", False)])
def test_a_row_that_costs_too_much_is_not_opened_again(tmp_path, title, size, price, feed, opened):
    """12-22, first live run: 15 of 43 verdicts were rechecks of plainly overpriced rows."""
    lane = _lane(tmp_path, _row(reason="size L", title=title, item_price=float(price)))
    item = {**_item(title, price, size), "item_box": {"first_line": title.split()[0]}}
    assert bool(_look(lane, item, {"id": f"feed-text-{feed}", "query": feed})) is opened
