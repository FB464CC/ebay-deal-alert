"""12-21: ordinary fit talk ("I think it's a medium") halved a real steal's value."""
import pytest

import vinted_fast as fast


def _unsure(text):
    return fast._seller_unsure({"listing": {"title": "Zegna cashmere sweater", "description": text}})


@pytest.mark.parametrize("text", [
    "I think it's a medium", "Pretty sure it's never been worn", "I believe it's 100% cashmere",
    "almost sure it's a 42R", "Can't guarantee shipping today", "I can't confirm measurements",
    "Cannot guarantee color accuracy", "Not sure if brand new, no tags", "can't verify exact size",
    "No idea if it shrinks", "I think this is a size L", "I believe this is from 2019",
])
def test_fit_and_condition_talk_is_not_brand_doubt(text):
    assert _unsure(text) is False


@pytest.mark.parametrize("text", [
    "pretty sure brand is ermenegildo zegna", "I think it's Loro Piana, no tag", "I believe it\u2019s Zegna",
    "Pretty sure this is Kiton", "I think it's authentic", "Can't verify authenticity",
    "I don't know if it's real", "May not be authentic", "no idea if real", "unbranded cashmere",
    "I think it's Brunello Cucinelli", "can\u2019t guarantee it is genuine",
])
def test_brand_doubt_still_counts(text):
    assert _unsure(text) is True
