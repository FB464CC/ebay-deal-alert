"""A row skipped earlier in this same run must be looked at again when it gets cheaper or is edited."""
import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_w1222_review import FEED, KEY, _item, _judge, _look, make  # noqa: F401


def test_small_price_cut_after_a_price_skip_in_the_same_run(make):
    lane = make(same_rules=True)
    title = "Brunello Cucinelli Cotton Sweater"
    _judge(lane, _item(title=title, price=105), "price table: ~$120 all-in is over half the $200 this sells for used (no AI check)")
    assert _look(lane, [_item(title=title, price=105)]) == []  # nothing changed
    cut = _item(title=title, price=80)
    cut["price"]["amount"] = "92"  # 12% off: under the 15% price-cut rule
    lane._free_reason = lambda *a: None  # today's rules now take it
    assert _look(lane, [cut]) == [cut]
    assert _look(lane, [cut]) == []  # once


def test_a_size_edit_in_the_same_run(make):
    lane = make(same_rules=True)
    _judge(lane, _item(size="XXL"), "size XXL won't fit (owner wears M-XL)")
    assert _look(lane, [_item(size="XXL")]) == []
    assert _look(lane, [_item(size="L")]) == [_item(size="L")]


@pytest.mark.parametrize("reason", [
    "listing can't be bought (is_reserved)",
    "account ~1 days old with 0 reviews selling a $60 item (never-ship scam pattern)",
])
def test_seller_skips_still_stand_in_the_same_run(make, reason):
    lane = make(same_rules=True)
    _judge(lane, _item(), reason)
    assert _look(lane, [_item(price=14)]) == []


def test_a_photo_checked_or_pinged_row_is_left_alone(make):
    for over in ({"ai_checked": True}, {"price_confidence": "high"}, {"vinted_instant_alerted": True}):
        lane = make(same_rules=True)
        listing = fast.marketplaces._vinted_item_to_listing(_item())
        lane._log_result({"listing": listing, "item_price": 15.0, "verdict": "REJECTED",
                          "reason": "price table: x", **over})
        assert _look(lane, [_item(price=14)]) == []
