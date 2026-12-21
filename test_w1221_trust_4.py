"""12-21 audit, trust slice: what a ping says about the deal and the seller."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
import test_vinted_fast as t
from test_recs_1203_vinted import SANE


@pytest.mark.parametrize("extra,description,words", [
    # 12-12 Zegna cashmere 11191168199 ($50) and 12-14 Brioni 11217181432: offers whose
    # title never said the seller was new.
    ({"vinted_seller_note": "new, 0 reviews"}, "", "NEW SELLER"),
    ({"vinted_seller_note": "SCAM RISK: 0-review seller"}, "", "SCAM RISK"),
    ({}, "brand tag cut out", "LABEL CUT OUT"),
    ({}, "pretty sure this is Zegna", "SELLER UNSURE OF BRAND"),
    ({"vinted_strong_brand_label_visible_and_consistent": False}, "", "NO LABEL SHOWN"),
])
def test_offer_titles_carry_the_same_warnings_as_buy_titles(tmp_path, extra, description, words):
    lane = t._lane(tmp_path)
    listing, result = t._apparel_listing_result("Ermenegildo Zegna sweater", 50, "knitwear", "zegna")
    listing["description"] = description
    result.update(estimated_resale_value=150, vinted_conservative_resale_value=150, **extra)
    view = {**result, "item_price": 30, "price": 39.0, "vinted_expected_paid": 39.0}
    conn = engine.init_db(lane.seen_db_path)
    fast._offer_slot_open(conn, "Steal")  # creates the offer_alerts table
    with (
        mock.patch.object(fast, "_start_sanity",
                          return_value=mock.Mock(result=mock.Mock(return_value=SANE))),
        mock.patch.object(lane, "_counter_ceiling", return_value=None),
        mock.patch.object(fast.VintedFastLane, "_ntfy", return_value=True) as ntfy,
    ):
        assert lane._send_offer_alert(conn, result, view, "offer", "knitwear", {}, {"query": "z"}, None)
    conn.close()
    assert words in ntfy.call_args.args[0]


def test_the_follow_up_to_a_fast_ping_says_who_the_seller_is(tmp_path):
    # 11-29 goretea76: FAST ping, then a SKIP that never mentioned the 0-review seller.
    text = t._lane(tmp_path)._followup_numbers({
        "listing": {"title": "x"}, "item_price": 7, "estimated_resale_value": 60,
        "vinted_seller_note": "new, 0 reviews"})
    assert "seller new, 0 reviews" in text
