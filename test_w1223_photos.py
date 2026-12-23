"""w1223 audit, slice "photos": answers of the two photo looks read wrongly."""
import pytest

import vinted_fast as v

SUIT = "Hickey Freeman Madison 42L Navy Pinstripe Loro Piana Suit"


def _strong(title="Canali wool overcoat", brand="canali", **extra):
    result = {
        "vinted_strong_checked": True, "vinted_brand_key": brand, "category": "other",
        "price": 20.0, "item_price": 15.0, "vinted_expected_paid": 20.0, "deal_rating": "Steal",
        "estimated_resale_value": 350.0, "vinted_ai_raw_resale": 350.0,
        "vinted_strong_estimated_resale_value": 200.0,
        "vinted_strong_brand_label_visible_and_consistent": True,
        "vinted_strong_brand_label_reason": "Label is clear.",
        "vinted_strong_label_other_brand": False, "vinted_strong_counterfeit_indicators": False,
        "vinted_strong_condition_grade": "good", "vinted_strong_flaws_found": [],
        "vinted_ai_summary": "",
        "listing": {"title": title, "price": {"value": 15.0}, "size": "", "description": ""},
    }
    result.update(extra)
    return v.VintedFastLane._strong_look_veto_reason(None, result)


# 11079565492, $97: the suit class the owner approved, second wording of the same label.
@pytest.mark.parametrize("reason", [
    "The interior fabric label is clearly visible and displays the Hickey Freeman and Loro Piana "
    "Tasmanian Super 120s branding, consistent with legitimate maker-collaboration suiting.",
    "The cloth label clearly reads Loro Piana Tasmanian Super 120s made exclusively for Hickey Freeman.",
])
def test_wanted_hickey_suit_with_its_cloth_label_passes(reason):
    assert _strong(SUIT, "hickey freeman", price=97.15, item_price=85.0, vinted_expected_paid=97.15,
                   vinted_strong_size_on_tag="42 Long", vinted_strong_label_other_brand=True,
                   vinted_strong_brand_label_reason=reason) is None


def test_other_maker_under_a_hickey_title_still_blocked():
    assert "different brand" in _strong(
        SUIT, "hickey freeman", price=97.15, vinted_strong_label_other_brand=True,
        vinted_strong_brand_label_visible_and_consistent=False,
        vinted_strong_brand_label_reason="The label reads Jos. A. Bank, not Hickey Freeman.")


@pytest.mark.parametrize("reason", [
    "The visible neck label clearly reads 'Donald Ross', not Peter Millar.",
    "The neck label is blacked out or illegible in the photos, and the exterior tag shows RLX Ralph "
    "Lauren rather than Peter Millar, conflicting with the claimed brand.",
    "The visible neck label is not Peter Millar. It appears to be 'All in Motion' or similar.",
    "The neck label is not readable, the hangtag is Old Navy.",
    "The garment shows a CBUK (CUTTER & BUCK) label, not a Peter Millar brand label.",
    "",
])
def test_real_other_brand_still_blocked(reason):
    assert "different brand" in _strong(
        vinted_strong_label_other_brand=True, vinted_strong_brand_label_reason=reason,
        vinted_strong_brand_label_visible_and_consistent=False)


@pytest.mark.parametrize("text", [  # 11220058097: Brioni cashmere-wool knit, size 52
    "The tag is coming off, which is considered damage.", "Neck label is loose", "Detached brand label"])
def test_loose_tag_is_light(text):
    assert v._light_damage_only(text)


@pytest.mark.parametrize("text", [
    "The tag is coming off, hole on sleeve",
    "light wear; seam coming undone",
    "Some wear and fraying on the bottom hem",
    "minor pilling and a frayed collar",
    "light wear, multiple repaired holes with visible mending",
    "small marks, repaired seam",
])
def test_real_damage_beside_a_light_flaw_blocks(text):
    assert not v._light_damage_only(text)


@pytest.mark.parametrize("flaws", [  # graded "good" by the second look in the log
    ["pilling", "minor moth holes near collar and chest area"],
    ["visible stain on the lower front body"],
    ["collar yellowing", "wrinkling"],
])
def test_hole_or_stain_blocks_even_when_graded_good(flaws):
    assert "real damage" in _strong(vinted_strong_flaws_found=flaws)


@pytest.mark.parametrize("flaws", [
    None, [], ["fading", "pilling"], ["faint stain near the lower front hem"], ["no holes or stains"],
    ["minor yellowing/staining on the interior neck brand label"], ["possible stain on cuff"],
    ["loose button hole stitching"], ["wrinkling from storage"], ["surface scuffs", "leather wear"],
])
def test_light_or_doubtful_flaws_still_pass(flaws):
    assert _strong(vinted_strong_flaws_found=flaws) is None
