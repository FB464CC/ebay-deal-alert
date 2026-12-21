"""12-21 fresh review of the w1221 batch: what the fixes themselves got wrong."""
import threading
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_w1221_bugs_3 import COAT, _run

SEARCHES = {s["id"]: s for s in fast.enabled_vinted_searches()}
PM_ZIP = SEARCHES["vinted-peter-millar-quarter-zip"]


def _pm(title, summary):
    return fast._pm_plain_polo_reason({
        "vinted_brand_key": "peter millar", "listing": {"title": title}, "vinted_ai_summary": summary})


def test_a_quarter_zip_called_a_golf_shirt_still_pings(tmp_path):
    row, pushes = _run(tmp_path, "Peter Millar quarter zip golf shirt L", 4, "Peter Millar", PM_ZIP, 60,
                       size="L", summary="Navy performance quarter-zip pullover")
    assert len(pushes) == 1, row["reason"]


@pytest.mark.parametrize("title,summary", [
    ("Peter Millar Sun Comfort UPF 50 quarter zip golf shirt yellow", "Yellow quarter-zip pullover"),
    ("Peter Millar 1/4zip golf shirt", "Navy quarter-zip"), ("Peter Millar quarterzip golf polo", "Quarter-zip top"),
    ("Peter Millar merino polo sweater", "Navy merino polo sweater"),
])
def test_zips_and_sweaters_are_not_polos_whatever_the_seller_calls_them(title, summary):
    assert fast._menswear_shape_reason({"title": title, "size": "L"}, "peter millar") != fast._PM_POLO_OFF
    assert _pm(title, summary) is None


@pytest.mark.parametrize("title,summary", [
    ("Peter Millar polo t-shirt", "Navy short-sleeve polo shirt"), ("Peter Millar pull over polo", "x"),
    ("Peter Millar golf shirt pullover", "Striped polo shirt"), ("Peter Millar Summer Comfort", "Striped polo shirt"),
    ("Peter Millar Shirt", "Blue golf shirt"),
])
def test_real_polos_stay_off(title, summary):
    assert _pm(title, summary) == fast._PM_POLO_OFF
