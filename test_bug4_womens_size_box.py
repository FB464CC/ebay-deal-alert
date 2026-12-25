"""The "10" in a women's size box ("M / US 8-10") is not a coat size: a title saying 42R decides."""
import pytest

import vinted_fast as fast


def _reason(title, size):
    return fast._lane_reason({"title": title, "size": size, "price": {"value": "60"}}, {"id": "vinted-overcoat"})


@pytest.mark.parametrize("size", ["S / US 4-6", "M / US 8-10", "L / US 12-14", "XL / US 16-18"])
def test_mens_42r_coat_filed_under_women(size):
    assert _reason("Brioni men's wool overcoat 42R", size) is None


def test_other_sizes_still_refused():
    assert "size" in _reason("Brioni men's wool overcoat 46R", "M / US 8-10")
    assert "size" in _reason("Brioni men's wool overcoat", "M / US 8-10")
    assert "size" in _reason("Brioni men's wool overcoat 42R", "46R")


def test_hickey_suit_reads_the_title_too():
    title = "Hickey Freeman men's Loro Piana suit 42R"
    assert fast._hickey_suit_reason({"title": title, "size": "M / US 8-10"}) is None
    assert fast._hickey_suit_reason({"title": title, "size": "44R"})
