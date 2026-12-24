"""Alert audit 12-24, rule 3: no Tom Ford fragrance, eyewear or small leather goods."""
from unittest import mock

import pytest

import vinted_fast as fast


def _reason(title, brand="tom ford"):
    return fast._menswear_shape_reason({"title": title, "size": "", "price": {"value": 30}}, brand, "other")


@pytest.mark.parametrize("title", [
    "Tom Ford- All over body spray", "Tom Ford Passport Holder", "Tom Ford Black leather passport holder",
    "Tom Ford wallet", "Tom Ford card case", "Tom Ford money clip", "Tom Ford Oud Wood 50ml",
    "Tom Ford Aviators Cliff (TF450 / FT0450) Authentic", "Tom Ford optical frames"])
def test_blocked(title):
    assert "Tom Ford" in str(_reason(title))
    with mock.patch.object(fast, "TOM_FORD_NO_SMALL_GOODS", False):
        assert "12-24" not in str(_reason(title))  # some scents are blocked by an older rule


@pytest.mark.parametrize("title", [
    "Tom Ford cashmere sweater L", "Tom Ford suede bomber jacket", "Tom Ford leather briefcase with card holder",
    "Tom Ford suede jacket card holder included", "Tom Ford sweater with wallet pocket", "Tom Ford messenger bag", "Tom Ford shearling aviator jacket"])
def test_clothes_and_work_bags_still_pass(title):
    assert _reason(title) is None


def test_other_houses_untouched():
    assert _reason("Zegna passport holder", "zegna") is None
