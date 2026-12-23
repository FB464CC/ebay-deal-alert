"""Owner 12-21, a $9 Zegna sweater with its label cut out pinged as a plain Steal:
"theres no zegna tag. it probably is zegna but that matters yk?"."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import alert_text
import vinted_fast as fast
from test_recs_1203_vinted import _pm_view

SELLER = ("pretty sure brand is ermenegildo zegna (tag cut out) see photos, tagged as brand "
          "because name is listed on care tag\nsize large\nin great condition")


def _view(description, paid=10.96, price=9, resale=65, strong=35, label=True, cut=None):
    r = _pm_view("Ermenegildo Zegna orange cotton sweater", "orange cotton sweater", label, price)
    r["listing"]["description"] = description
    r.update(vinted_expected_paid=paid, estimated_resale_value=resale, category="other",
             vinted_strong_estimated_resale_value=strong, vinted_strong_label_cut=cut)
    fast._vinted_brand_and_floor(r)
    return r


def _veto(view):
    return fast.VintedFastLane._strong_look_veto_reason(None, view)


def test_the_zegna_sweater_with_its_tag_cut_out_is_no_steal():
    assert _veto(_view("in great condition")) is None  # same sweater, label intact
    assert "label cut out" in _veto(_view(SELLER))
    assert "label cut out" in _veto(_view("in great condition", cut=True))  # seen in the photos only


def test_a_far_cheaper_cut_label_piece_still_pings_and_says_so():
    view = _view(SELLER, resale=200, strong=160)
    assert _veto(view) is None and _veto(view) is None  # halved once, not twice
    assert view["vinted_conservative_resale_value"] == 90
    assert view["estimated_resale_value"] == 100
    assert alert_text.LABEL_CUT in fast._owner_notes(view)
    assert engine.alert_urgency({**view, "listing": {**view["listing"], "platform": "vinted"}})[0] == 4


@pytest.mark.parametrize("text,cut", [
    ("tag cut out", True), ("The label was cut out", True), ("brand tag removed", True),
    ("neck label has been removed", True), ("I cut the tag out", True), ("cut out the tag", True),
    ("missing brand tag", True), ("label removed", True), ("neck tag is missing", True),
    ("new without tags, tags removed", False), ("price tag removed", False),
    ("never worn, cut the tags off", False), ("size tag missing", False), ("size label removed", False),
    ("label has not been cut", False), ("slim cut, tag says L", False), ("no tags", False),
    ("Care label cut out for comfort", False),
])
def test_what_counts_as_a_cut_label(text, cut):
    assert fast._label_cut({"listing": {"title": "Zegna sweater", "description": text}}) is cut


def test_any_maker_with_no_label_in_the_photos_says_so_up_front():
    view = _view("", label=False)
    view.update(price=10.96, shipping_cost=1.15)
    assert alert_text.NO_LABEL in fast._owner_notes(view)
    view["listing"].update(platform="vinted", itemWebUrl="https://www.vinted.com/items/1")
    for extra, words in ({}, "No brand label in the photos"), ({"vinted_label_cut": True}, alert_text.LABEL_CUT):
        with mock.patch.object(engine.requests, "post") as post, \
                mock.patch.object(engine, "telegram_mirror", return_value=True) as mirror:
            post.return_value.status_code = 200
            engine.send_alert({**view, **extra})
        assert mirror.call_args.args[1].splitlines()[1].startswith(words)


def test_the_photo_check_is_asked_about_a_cut_label():
    prompt = fast._vinted_strong_prompt(_view(SELLER), "Zegna")
    assert '"maker_label_cut_out": bool' in prompt and "tag cut out" in prompt


@pytest.mark.parametrize("text,unsure", [
    (SELLER, True), ("I think it's Loro Piana, no tag", True), ("not sure if it's authentic", True),
    ("Can't verify authenticity", True), ("no idea if real", True), ("Authenticity not guaranteed", True),
    ("unbranded cashmere", True), ("probably authentic", True), ("I'm sure this is Kiton", False), ("pretty sure this is Kiton", True),
    ("100% authentic, bought at Neiman Marcus", False), ("Not sure of my size, fits like a L", False),
    ("Pretty soft, worn twice", False), ("I think it fits a 42R", False), ("Guaranteed authentic", False),
])
def test_seller_unsure_of_the_brand(text, unsure):
    assert fast._seller_unsure({"listing": {"title": "Zegna sweater", "description": text}}) is unsure


def test_seller_unsure_is_valued_at_half_and_said_up_front():
    view = _view("I believe it's Zegna, great condition", resale=200, strong=160)
    assert _veto(view) is None and view["vinted_seller_unsure"] and not view.get("vinted_label_cut")
    assert view["vinted_conservative_resale_value"] == 90
    assert alert_text.BRAND_UNSURE in fast._owner_notes(view)
    assert "seller unsure" in _veto(_view("I believe it's Zegna"))
