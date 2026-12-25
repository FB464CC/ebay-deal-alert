"""Style words sellers add to a title ("Preppy Country Club") are not a club's logo."""
import pytest

import ebay_deal_alert as engine
import platforms as marketplaces

HIT = "corporate logo keyword match"


def _reason(title):
    listing = marketplaces.make_listing("vinted", "x", title, 17, "https://v/x", shipping=0)
    return engine.score_listing(listing, None, shipping_cost=0, category="golf").get("reason")


@pytest.mark.parametrize("title", [  # from the decision log, Nov 26 to Dec 21
    "Peter Millar Coral 100% Cotton Golf Polo Men's L Preppy Old Money Country Club",
    "Peter Millar Mens M Blue Plaid Cotton Shirt Preppy Old Money Country Club",
    "Peter Millar Crown Crafted Mens M Hybrid Puffer Golf Vest Country Club Preppy",
    "Peter Millar Mens Large Gingham Check Sport Shirt Luxury Preppy Country Club",
    "Peter Millar Wind Jacket Mens L Blue Full Zip Golf Country Club Preppy Luxe",
    "Peter Millar Seaside Polo Mens L White Floral Print 100% Pima Cotton Golf Resort Preppy",
])
def test_style_words(title):
    assert _reason(title) != HIT


@pytest.mark.parametrize("title", [
    "Men's Peter Millar XL Auburn Country Club Logo",
    "Peter Millar Ridgewood Country Club Golf Polo Mens Medium",
    "Peter Millar Mens Polo Preppy Ridgewood Country Club",
    "Peter Millar Quarter Zip Preppy Primland Golf Resort Logo",
    "Peter Millar BMW Championship Preppy Old Money",
    "Peter Millar Polo Country Club of Charleston Preppy",
])
def test_real_clubs_still_hit(title):
    assert _reason(title) == HIT
