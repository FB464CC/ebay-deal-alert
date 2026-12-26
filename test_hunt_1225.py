"""12-25 bug hunt, re-checked: one test per proven bug, plus guards that nothing else moved."""
import json
from unittest import mock

import pytest

import ebay_deal_alert as engine
import platforms as marketplaces
import vinted_fast as fast
from test_bug2_country_club_style import HIT, _reason
from test_vinted_fast import _lane as _plain_lane, _listing_and_result
from test_w1222_second_look import _lane as _log_lane, _look, _row as _log_row

BAGS = {"id": "vinted-briefcase", "query": "briefcase"}
WOMEN = "Vinted category is women, not menswear"


# 1. Women-filed bags skipped before the switch
def _bag_look(tmp_path, reason, search_id):
    old = _log_row(reason, title="Vintage Coach Briefcase", item_price=20.0, search_id=search_id)
    lane = _log_lane(tmp_path, old, rules={"hash": "before", "since": "2026-12-01T00:00:00+00:00"})
    item = {"id": 11284183888, "title": "Vintage Coach Briefcase", "url": "/items/11284183888",
            "price": {"amount": "20"}, "photos": [], "photo": {"url": "https://x/a.webp"},
            "item_box": {"first_line": "Coach"}, "size_title": ""}
    with mock.patch.object(lane, "_free_reason", return_value=None):
        return _look(lane, item, BAGS)


def test_old_women_filed_bag_is_looked_at_again(tmp_path):
    assert _bag_look(tmp_path, WOMEN, "vinted-briefcase") == [11284183888]


@pytest.mark.parametrize(("reason", "search_id"), [
    (WOMEN, "vinted-zegna"), ("Vinted category is kids, not menswear", "vinted-briefcase")])
def test_other_category_skips_still_stand(tmp_path, reason, search_id):
    assert _bag_look(tmp_path, reason, search_id) == []


# 2. A listing held for its age whose check keeps crashing
@pytest.mark.parametrize(("age", "expected"), [(600, 1), (None, 0)])
def test_held_listing_whose_check_crashes_reaches_him_once(tmp_path, age, expected):
    lane = _plain_lane(tmp_path)
    listing = marketplaces.make_listing(
        "vinted", "77", "Brunello Cucinelli cashmere sweater", 25, "https://www.vinted.com/items/77",
        image_url="https://images.example/1.jpg", shipping=0, size="L")
    item = {"id": "77", "title": listing["title"], "price": {"amount": "25"}, "size_title": "L"}
    if age is not None:
        lane._listed_age_m = {listing["itemId"]: age}
        lane._id_frontier = 10**10

    def check(*_args):
        if age is not None:
            result = {"listing": listing, "item_price": 25.0, "category": "knitwear"}
            fast._vinted_brand_and_floor(result)
            assert lane._maybe_instant_alert(result, "knitwear") is False and result["vinted_held_for_age"]
        raise KeyError("x")

    with mock.patch.object(lane, "_ntfy") as ntfy, mock.patch.object(lane, "_process_item", side_effect=check):
        for crash in range(3):
            assert ntfy.call_count == 0
            with pytest.raises(KeyError):
                lane._process_queued_item(item, {"id": "s", "query": "q"}, None)
    assert ntfy.call_count == expected


# 3. The first page of a run, through run() itself
def test_first_page_of_a_run_knows_an_old_listing(tmp_path):
    fresh, old = 11_312_000_000, 11_312_000_000 - 600 * fast.VINTED_IDS_PER_MINUTE
    row = lambda n: {"id": n, "title": "Peter Millar polo", "price": {"amount": "10"}, "url": f"/items/{n}",
                     "photo": {"url": "https://x/a.webp"}}
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["1"]}}}))
    lane = fast.VintedFastLane(
        searches=[{"id": "s", "query": "peter millar polo", "platforms": ["vinted"]}],
        state_path=tmp_path / "state.json", seen_db_path=tmp_path / "seen.db", log_path=tmp_path / "l.jsonl",
        main_seen_db_path=tmp_path / "none.db", run_seconds=1)
    pages = iter([[row(fresh), row(old)]])
    with (
        mock.patch.object(lane, "_catalog_request", side_effect=lambda _s: (200, next(pages, []))),
        mock.patch.object(lane, "_maybe_instant_alert", return_value=False),
        mock.patch.object(lane, "_peek_brand_feed"), mock.patch.object(lane, "_process_item"),
        mock.patch.object(lane, "_health_ping"),
    ):
        lane.run()
    assert lane._listed_age_m == {f"vinted:{fresh}": 0, f"vinted:{old}": 600}


# 4. Account-locked car gear
@pytest.mark.parametrize("text", [
    "needs previous owner's account removed", "Needs the previous owner\u2019s account removed",
    "can't get account removed", "Locked to previous owner\u2019s account"])
def test_locked_unit_is_refused(text):
    assert engine.car_electronics_pre_ai_hard_fail_reason("Garmin Dash Cam Mini 2", text, 40)


@pytest.mark.parametrize("text", [
    "account removed, ready for a new owner", "Must sell, account removed", "needs a mount but account removed",
    "needs a cord and my account already removed", "previous owner's account removed"])
def test_freed_unit_is_kept(text):
    assert engine.car_electronics_pre_ai_hard_fail_reason("Garmin Dash Cam Mini 2", text, 40) is None


# 5. A named golf club is still a club; plain style talk still passes
@pytest.mark.parametrize("title", [
    "Peter Millar Ridgewood Golf Country Club Classic Polo Mens L",
    "Peter Millar Polo Mens L Oakmont Golf Country Club Preppy",
    "Peter Millar Mens Country Club Preppy"])
def test_named_golf_club_is_still_a_club(title):
    assert _reason(title) == HIT


@pytest.mark.parametrize("title", [
    "Peter Millar Wind Jacket Mens L Blue Full Zip Golf Country Club Preppy Luxe",
    "Peter Millar Polo Mens Golf Country Club Preppy", "Peter Millar Golf Country Club Preppy Polo"])
def test_plain_golf_style_talk_still_passes(title):
    assert _reason(title) != HIT


# 6. A retry of the first listing keeps the scam-batch mark
def test_batch_mark_survives_a_retry(tmp_path):
    lane, rows = _plain_lane(tmp_path), []
    for n in (0, 1, 0, 2):
        listing, result = _listing_and_result()
        listing["itemId"] = f"vinted:{n}"
        result["listing"] = listing
        rows.append((listing, result, None))
    lane._cheap_result = mock.Mock(side_effect=rows)
    conn = engine.init_db(lane.seen_db_path)
    with (
        mock.patch("vinted_fast._lane_strict_seller", return_value=True),
        mock.patch("vinted_fast._seller_trust_reason", return_value=None),
        mock.patch("vinted_fast.fetch_vinted_seller_stats", return_value={"feedback_count": 50}),
        mock.patch.object(lane, "_run_vinted_prescreen", return_value=None),
        mock.patch.object(lane, "_maybe_instant_alert", return_value=False),
        mock.patch.object(lane, "_finish") as finish,
    ):
        for user in (7, 8, 7, 7):
            lane._process_item(conn, None, {"user": {"id": user}}, {"query": "x", "id": "s"}, None)
    conn.close()
    assert ["scam batch" in str(c) for c in finish.call_args_list] == [False, True, False, True]
