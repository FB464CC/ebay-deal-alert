"""0-review sellers ring one step lower; everyone else rings as before."""
import pytest

import ebay_deal_alert as engine


def _urgency(note, **extra):
    return engine.alert_urgency({"listing": {"platform": "vinted"}, "vinted_seller_note": note, **extra})[0]


@pytest.mark.parametrize("note", [
    "new, 0 reviews", "new, 0 reviews, account only ~0 days old", "SCAM RISK: same item listed seconds apart",
])
def test_unproven_sellers_ring_one_step_lower(note):
    assert _urgency(note) == 4


@pytest.mark.parametrize("note", ["4.9/5 (182 reviews)", "", None])
def test_proven_or_unknown_sellers_still_ring_loudest(note):
    assert _urgency(note) == 5


def test_a_coat_over_his_max_stays_quietest():
    assert _urgency("new, 0 reviews", vinted_over_owner_max=True) == 3
