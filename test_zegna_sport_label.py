"""Owner 12-24: "that shirt is zegna sport". The title said plain Zegna; only the label told."""
import pytest

import vinted_fast as fast
from test_w1222_coat_shelf import lane  # noqa: F401


@pytest.mark.parametrize("label,blocked", [
    ("The neck label clearly displays 'ZegnaSport' in consistent font.", True),
    ("Readable neck tag shows 'Zegna Sport' with size L.", True),
    ("Label reads Z Zegna, slim fit.", True), ("Label reads ZZegna.", True),
    ("The neck label reads Ermenegildo Zegna, Made in Italy.", False),
    ("Mainline Ermenegildo Zegna label, not Zegna Sport.", False)])
def test_the_sport_label_is_skipped_and_mainline_is_not(lane, label, blocked):  # noqa: F811
    result = {"vinted_strong_checked": True, "vinted_brand_key": "zegna", "vinted_strong_brand_label_reason": label,
              "listing": {"title": "Zegna Men's Navy & White Plaid Button-Down Shirt"}, "item_price": 8}
    assert ("mainline Zegna only" in str(lane._strong_look_veto_reason(result))) is blocked
