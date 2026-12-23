"""12-21 audit, trust slice: what a ping says about the deal and the seller."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


@pytest.mark.parametrize("first,mean,paid,word", [
    (75, 55, 21.89, "GREAT DEAL"),   # 11-27 Peter Millar sweater 10992251583: "STEAL", 60% off
    (250, 187.5, 57.23, "GREAT DEAL"),  # 12-15 Loro Piana 11229357371: "STEAL", 69% off
    (100, 135, 38.18, "STEAL"),      # 12-02 Purple Label 11064593465: the other way round
])
def test_every_line_of_the_ping_rates_the_price_on_one_resale_number(first, mean, paid, word):
    rating, pct = engine.compute_deal_rating(paid, first)
    result = {
        "listing": {"title": "Zegna sweater", "platform": "vinted",
                    "itemWebUrl": "https://www.vinted.com/items/1"},
        "category": "other", "item_price": 20, "shipping_cost": 1, "price": paid,
        "vinted_strict_apparel": True, "vinted_brand": "Zegna", "vinted_expected_paid": paid,
        "estimated_resale_value": first, "deal_rating": rating, "discount_pct": pct,
        "vinted_conservative_resale_value": mean,
        "vinted_conservative_discount_pct": round((mean - paid) / mean * 100),
    }
    with mock.patch.object(engine.requests, "post"), \
            mock.patch.object(engine, "telegram_mirror", return_value=None) as mirror:
        engine.send_alert(result)
    title, body = mirror.call_args.args[:2]
    assert title.startswith(word + " ")
    assert body.startswith(f"{result['vinted_conservative_discount_pct']}% off: ")
    assert f"sells used ~${mean:g}"[:15] in body and f"~${first}" not in body
    assert result["deal_rating"] == rating  # the log keeps the first look's own rating
