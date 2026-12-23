"""12-22: Vinted's own Material and Measurements boxes were never read."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

HTML = ('<div data-testid="item-attributes-material"><div class="a"><span class="b">Material</span></div>'
        '<div class="c" itemProp="material"><span class="d">Wool, Cashmere</span></div></div>'
        '<div class="c" itemProp="measurements"><span class="d">W 23 in / L 45 in<button>')
JSON = (r'{\"code\":\"status\",\"data\":{\"id\":50,\"title\":\"Condition\",\"value\":\"Very good\"},\"type\":\"faq\"},'
        r'{\"code\":\"material\",\"data\":{\"title\":\"Material\",\"value\":\"Wool, Cashmere\"},\"type\":\"text\"},'
        r'{\"code\":\"measurements\",\"data\":{\"id\":1108,\"title\":\"Measurements\",\"value\":\"W 23 in / L 45 in\"}}')


def _details(page):
    resp = mock.Mock(status_code=200, text=page)
    with mock.patch.object(engine.requests, "get", return_value=resp):
        return engine.fetch_vinted_item_page_details("https://www.vinted.com/items/1")


@pytest.mark.parametrize("page", [HTML, JSON])
def test_the_page_boxes_are_read(page):
    got = _details(page)
    assert (got["material"], got["measurements"]) == ("Wool, Cashmere", "W 23 in / L 45 in")


def test_a_page_without_them_says_nothing():
    got = _details(r'{\"code\":\"material\",\"data\":{\"title\":\"Material\"}},{\"code\":\"color\",\"data\":{\"value\":\"Brown\"}}')
    assert "material" not in got and "measurements" not in got


def _coat(description):
    return {"listing": {"itemId": "vinted:1", "title": "Barneys Originals Barneys New York_ Men's Overcoat, Large,Tan Color",
                        "description": description},
            "vinted_photo_ai_checked": True, "counterfeit_suspected": False, "damage_found": False,
            "vinted_ai_summary": "A tan single-breasted overcoat.", "vinted_expected_paid": 26.84,
            "estimated_resale_value": 95.0, "estimated_retail_price": 750.0}


def test_the_barneys_coat_counts_as_wool():
    plain = "Barneys New York_ Men's Overcoat, Large,Tan Color _ No tags for instructions or fabric"
    assert "no wool" in fast._gap_coat_reason(_coat(plain))
    assert "no wool" not in (fast._gap_coat_reason(_coat("Material: Wool, Cashmere\n" + plain)) or "")


@pytest.mark.parametrize("title,box,tag,fabric", [
    ("Zegna sweater", "Cotton", None, "cotton"),
    ("Zegna sweater", "Wool, Cashmere", None, "cashmere blend"),
    ("Zegna cashmere sweater", "Cotton", None, "cashmere"),  # the title still wins
    ("Zegna sweater", "Cashmere", "100% wool", "wool")])  # and so does the care tag
def test_the_box_names_the_fabric_only_when_nothing_better_does(title, box, tag, fabric):
    assert fast._knit_fabric({"listing": {"title": title, "vinted_material": box}, "vinted_fabric_tag": tag}) == fabric


def test_the_width_box_answers_the_fit_question():
    coat = {"search_id": "vinted-overcoat", "listing": {"title": "Canali Overcoat", "vinted_measurements": "W 23 in / L 45 in"}}
    assert fast._fit_line(coat) == "Seller measured 23 inches armpit to armpit. 22.5 to 23.5 inches fits you."
    coat["listing"]["vinted_measurements"] = "W 42 in / L 45 in"
    assert fast._fit_line(coat).startswith("Ask:")
