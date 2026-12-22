"""Owner 12-21: no Peter Millar polos except Gamecocks; coats and work bags come first."""
import pytest

import vinted_fast as fast


@pytest.mark.parametrize("title", [
    "Peter Millar polo size L", "Peter Millar Crown Crafted golf shirt M",
    "Peter Millar Clemson Tigers polo L", "Peter Millar Carolina blue polo L",
])
def test_a_plain_peter_millar_polo_is_off_on_the_title(title):
    assert fast._menswear_shape_reason({"title": title, "size": "L"}, "peter millar") == fast._PM_POLO_OFF


def test_a_polo_seen_only_in_the_photos_is_off_even_with_a_crown():
    result = {"vinted_brand_key": "peter millar", "listing": {"title": "Peter Millar Summer Comfort L"},
              "vinted_ai_summary": "Navy polo shirt", "vinted_strong_crown": True}
    assert fast._pm_plain_polo_reason(result) == fast._PM_POLO_OFF


@pytest.mark.parametrize("title", [
    "Peter Millar South Carolina Gamecocks polo L", "Peter Millar Gamecock Polo M", "Peter Millar USC Gamecocks golf shirt L",
])
def test_gamecocks_polos_stay(title):
    assert fast._menswear_shape_reason({"title": title, "size": "L"}, "peter millar") is None
    assert fast._pm_plain_polo_reason({"vinted_brand_key": "peter millar", "listing": {"title": title},
                                       "vinted_ai_summary": "Garnet polo shirt"}) is None


def test_a_gamecocks_logo_seen_only_in_the_photos_keeps_the_polo():
    result = {"vinted_brand_key": "peter millar", "listing": {"title": "Peter Millar Summer Comfort L"},
              "vinted_ai_summary": "White polo shirt, South Carolina Gamecocks logo on the chest"}
    assert fast._pm_plain_polo_reason(result) is None


@pytest.mark.parametrize("title,brand", [
    ("Peter Millar quarter zip L", "peter millar"), ("Peter Millar merino sweater L", "peter millar"),
    ("Peter Millar polo sweater L", "peter millar"), ("Zegna polo L", "zegna"),
])
def test_other_tops_and_other_makers_polos_stay(title, brand):
    assert fast._menswear_shape_reason({"title": title, "size": "L"}, brand) != fast._PM_POLO_OFF


def test_coats_come_round_more_often_than_peter_millar():
    texts = [f["query"] for kind, f in fast.build_feed_schedule() if kind == "text"]
    assert texts.count("overcoat") == 6 * texts.count("peter millar") == 3 * texts.count("topcoat")
