"""Independent review 12-21 of the coat tiers and cut-label rule: each case failed before the fix."""
import pytest
import vinted_fast as fast
import ebay_deal_alert as engine


def _dear(desc, tag=None, title="Barneys New York cashmere overcoat 42R"):
    return fast._dear_blend_reason({
        "search_id": next(k for k, v in fast._LANE_BY_SEARCH_ID.items() if v == "overcoat"),
        "vinted_expected_paid": 200, "vinted_fabric_tag": tag,
        "listing": {"title": title, "description": desc}})


@pytest.mark.parametrize("desc", [
    "100% cashmere shell. Lining 100% viscose.",
    "Pure cashmere, lined in 100% cupro and 100% polyester interlining",
    "100% cashmere with nylon lining",
])
def test_pure_cashmere_with_synthetic_lining_is_not_a_blend(desc):
    assert _dear(desc) is None


@pytest.mark.parametrize("desc", [
    "hang tag cut out", "washing label cut out", "fabric tag cut out", "retail tag cut out",
    "content label cut out", "sales tag cut out",
])
def test_non_maker_tags_do_not_count(desc):
    assert fast._label_cut({"listing": {"title": "Zegna sweater", "description": desc}}) is False


def test_camel_colour_cashmere():
    assert fast._pure_cashmere_coat("Brioni Camel Cashmere Overcoat 42R")


@pytest.mark.parametrize("desc", ["90% wool 10% cashmere", "cashmere wool blend, lined", "70% cashmere 30% nylon. Fully lined."])
def test_a_real_blend_is_still_caught(desc):
    assert _dear(desc)
