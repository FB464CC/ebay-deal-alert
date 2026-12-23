"""Price/condition slice 12-22: rejects a look at the listing would disprove."""
import pytest

import ebay_deal_alert as engine
import vinted_fast as vf


@pytest.mark.parametrize("title,brand", [
    ("Canali Loro Piana Super 130s wool suit 42R", "canali"),
    ("Kiton suit Loro Piana cloth 52", "kiton"),
    ("Canali sport Zegna fabric", "canali"),
    ("Loro Piana cashmere sweater", "loro piana"),
    ("Ermenegildo Zegna Walden sweater", "zegna"),
])
def test_mill_cloth_is_not_the_maker(title, brand):
    result = {"listing": {"title": title}}
    vf._vinted_brand_and_floor(result)
    assert result["vinted_brand_key"] == brand


def _safety(title, description):
    return engine._text_safety_hard_fails(f"{title} {description}".lower(), title=title)


def test_own_brand_style_is_not_a_knockoff():
    assert _safety("Peter Millar Golf Vest L", "classic Peter Millar style, worn once") is None


@pytest.mark.parametrize("title,description", [
    ("Golf vest L", "Peter Millar style"),
    ("Peter Millar style golf vest", "never worn"),
    ("Peter Millar golf vest", "similar to Peter Millar"),
    ("Zegna sweater", "Brioni style"),
    ("Zegna sweater", "zegna look alike"),
])
def test_comparison_wording_still_blocked(title, description):
    assert "counterfeit" in _safety(title, description)


@pytest.mark.parametrize("text", [
    "stored with moth balls", "moth ball free", "anti-stain finish", "sweat stain guard",
    "stains? no", "any stains or holes? none", "torn? nope",
])
def test_denials_and_fabric_features_are_not_damage(text):
    assert engine.condition_hard_fail_reason("zegna sweater", text, light_stains_ok=True) is None


@pytest.mark.parametrize("text", [
    "moth holes", "a few moth bites", "stain on the front", "stains? not sure", "holes? no idea, it is torn",
    "torn? yes at the cuff",
])
def test_real_damage_still_blocked(text):
    assert engine.condition_hard_fail_reason("zegna sweater", text, light_stains_ok=True)
