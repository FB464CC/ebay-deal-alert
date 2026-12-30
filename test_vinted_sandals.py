"""Owner 12-29: luxury slides and sandals, US 12 / EU 45-46, as real steal alerts."""
import json
import os
from unittest import mock

import pytest

import ebay_deal_alert as engine
import test_vinted_fast as t
import vinted_fast as fast

NEW_SELLER = {"_http_status": 200, "feedback_count": 0}
HERMES, BIRK = "vinted-hermes-sandals", "vinted-birkenstock-sandals"
LORO = "vinted-loro-piana-sandals"
IDS = set(fast._SANDAL_VALUES)
SEARCHES = {s["id"]: s for s in engine.SAVED_SEARCHES if s.get("id") in IDS}


@pytest.fixture
def lane(tmp_path):
    return fast.VintedFastLane(
        searches=fast.enabled_vinted_searches(), state_path=tmp_path / "s",
        seen_db_path=tmp_path / "d", log_path=tmp_path / "l", schedule=[],
    )


def item(title, brand, price="50.00"):
    if brand.lower() not in title.lower():  # as _web_item_to_catalog_item does
        title = f"{brand} {title}"
    return {"id": 1, "title": title, "url": "/items/1", "price": {"amount": price},
            "photo": {"url": "https://x/a.webp"}, "photos": [], "item_box": {"first_line": brand}}


def test_searches_are_on_and_steal_only():
    assert set(SEARCHES) == IDS
    assert all(s["enabled"] and s["steal_only"] and s["category"] == "footwear" for s in SEARCHES.values())
    assert SEARCHES["vinted-hermes-sandals"]["strict_seller"]
    assert SEARCHES["vinted-birkenstock-sandals"]["strict_seller"]
    assert SEARCHES["vinted-birkenstock-sandals"]["new_only"]


@pytest.mark.parametrize("title, brand, feed, want", [
    ("Hermès Izmir black leather", "Hermès", None, "vinted-hermes-sandals"),
    ("Hermes Chypre size 45", "Hermès", None, "vinted-hermes-sandals"),
    ("Hermes silk tie blue", "Hermès", None, None),
    ("Zegna leather slides", "Ermenegildo Zegna", "zegna", "vinted-zegna-sandals"),
    ("Ermenegildo Zegna Leather slides", "Ermenegildo Zegna", None, "vinted-zegna-sandals"),
    ("Suede cross strap slide sandals", "Brunello Cucinelli", "cucinelli", "vinted-brunello-cucinelli-sandals"),
    ("Loro Piana cross slide sandals shoes", "Loro Piana", "loro piana", "vinted-loro-piana-sandals"),
    ("Tods leather sandals", "Tod's", None, "vinted-tods-sandals"),
    ("Santoni leather slides", "Santoni", None, "vinted-santoni-sandals"),
    ("Birkenstock Arizona oiled leather", "Birkenstock", "birkenstock arizona", "vinted-birkenstock-sandals"),
    ("Birkenstock 1774 Arizona leather", "Birkenstock", "birkenstock arizona", "vinted-birkenstock-1774-sandals"),
    ("Birkenstock Arizona Birko-Flor black", "Birkenstock", "birkenstock arizona", None),
    ("Birkenstock Zurich suede", "Birkenstock", "birkenstock arizona", "vinted-birkenstock-sandals"),
    ("Hermes Izmir rubber sole", "Hermès", None, "vinted-hermes-sandals"),
    ("Hermes Chypre black wide strap", "Hermès", None, "vinted-hermes-sandals"),
    ("Loro Piana sliders suede", "Loro Piana", "loro piana", "vinted-loro-piana-sandals"),
    ("Loro Piana Sandles", "Loro Piana", "loro piana", "vinted-loro-piana-sandals"),
    ("Zegna triple stitch sandals", "Zegna", "zegna", "vinted-zegna-sandals"),
    ("Loro Piana Summer Walk sandals", "Loro Piana", "loro piana", "vinted-loro-piana-sandals"),
    ("Loro Piana Summer Walk loafers", "Loro Piana", "loro piana", "vinted-loro-piana-summer-walk"),
    ("Brunello Cucinelli slide sneakers", "Brunello Cucinelli", "cucinelli", "vinted-brunello-cucinelli-shoes"),
    ("Clarks leather sandals", "Clarks", None, None),
    ("Women's Hermes Oran sandals", "Hermès", None, None),
    ("Gucci pool slides rubber", "Gucci", None, None),
])
def test_routes(lane, title, brand, feed, want):
    assert (lane._route(item(title, brand), feed) or {}).get("id") == want


def test_dear_plain_arizona_is_not_valued_as_a_1774(lane):
    assert lane._route(item("Birkenstock Arizona suede", "Birkenstock", "95.00"), "birkenstock arizona") is None


@pytest.mark.parametrize("title, size, fits", [
    ("Zegna leather slides", "12", True), ("Zegna leather slides", "45", True),
    ("Zegna leather slides", "46", True), ("Zegna leather slides", "12.5", True),
    ("Zegna leather slides US 13 EU 46", "13", False),
    ("Zegna leather slides EU 46", "13", True), ("Zegna leather sandals UK 12", "13", False),
    ("Zegna leather sandals UK 12", "", False), ("Zegna leather sandals size 12", "", True), ("Zegna leather slides", "11", False),
    ("Zegna leather slides", "10", False), ("Zegna leather slides", "43", False),
])
def test_sizes(title, size, fits):
    listing = {"title": title, "size": size, "platform": "vinted"}
    assert fast._fits_size_list(SEARCHES["vinted-zegna-sandals"], listing, "footwear") is fits


def test_a_12_in_the_description_does_not_fix_a_wrong_size():
    listing = {"title": "Hermes Izmir", "size": "44", "description": "Fits like a 12", "platform": "vinted"}
    assert not fast._fits_size_list(SEARCHES[HERMES], listing, "footwear")
    assert not fast._fits_size_list(SEARCHES[HERMES], dict(listing, size="46"), "footwear")  # US 13


def test_values_come_from_sold_prices_not_the_ai():
    for search_id, row in fast._SANDAL_VALUES.items():
        result = {"search_id": search_id, "listing": {"title": "leather slide sandals"}}
        assert fast._price_table_row(result) == row


def run(tmp_path, search_id, title, price, seller=t.TRUSTED_SELLER, ai=700, about="", photo=None, second=None, pings=None):
    """One listing through the whole lane, with photo checks that say it is worth $ai."""
    listing, result = t._apparel_listing_result(
        title, price, "footwear", title.split()[0].lower(), search_id=search_id)
    listing["description"] = result["listing"]["description"] = about
    lane = t._lane(tmp_path)
    lane._cheap_result = mock.Mock(return_value=(listing, result, None))
    conn = engine.init_db(lane.seen_db_path)
    strong = lambda merged, _stop: t._record_mock_strong(lane, merged, t._passing_strong_result(resale=ai, **(second or {})))
    sane = {"is_complete_item": True, "is_part_or_accessory": False, "reason": ""}
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-key"}),
        mock.patch.object(engine, "jev_vinted_score", return_value=0.9),
        mock.patch.object(engine, "check_photos_with_gemini", return_value=t._apparel_ai(ai, **(photo or {}))),
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value=sane),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=dict(seller)),
        mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy,
        mock.patch.object(lane, "_run_vinted_strong_vision", side_effect=strong),
    ):
        lane._process_item(conn, None, {}, SEARCHES[search_id], None)
    conn.close()
    if pings is not None:
        pings.extend(ntfy.call_args_list)
    row = json.loads(lane.log_path.read_text(encoding="utf-8").splitlines()[-1])
    return "ALERT" if send.called else "OFFER" if row["verdict"] == "OFFER_ALERTED" else row["reason"]




@pytest.mark.parametrize("search_id, title, steal, dear", [
    (HERMES, "Hermes Izmir leather sandals", 70, 160),
    ("vinted-loro-piana-sandals", "Loro Piana leather slide sandals", 65, 140),
    ("vinted-brunello-cucinelli-sandals", "Brunello Cucinelli suede slides", 25, 60),
    ("vinted-zegna-sandals", "Zegna leather slides", 35, 80),
    ("vinted-santoni-sandals", "Santoni leather slides", 35, 80),
    ("vinted-tods-sandals", "Tod's leather sandals", 18, 50),
    ("vinted-birkenstock-1774-sandals", "Birkenstock 1774 Arizona leather", 40, 85),
    (BIRK, "Birkenstock Arizona suede", 20, 55),
])
def test_a_steal_alerts_and_a_fair_price_does_not(tmp_path, search_id, title, steal, dear):
    # The photo check always says $700, so only the sold-price rows can stop the dear one.
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    assert run(tmp_path / "a", search_id, title, steal) == "ALERT"
    assert run(tmp_path / "b", search_id, title, dear) not in {"ALERT", "OFFER"}


@pytest.mark.parametrize("search_id, title", [(HERMES, "Hermes Izmir leather sandals"), (BIRK, "Birkenstock Arizona suede"),
                                              ("vinted-birkenstock-1774-sandals", "Birkenstock 1774 Arizona")])
def test_most_faked_sandals_need_a_proven_seller(tmp_path, search_id, title):
    assert run(tmp_path, search_id, title, 20, seller=NEW_SELLER) not in {"ALERT", "OFFER"}


FAKE = {"counterfeit_suspected": True, "counterfeit_reason": "wrong stamp"}


@pytest.mark.parametrize("title, about, photo, second", [
    ("Loro Piana suede slides", "", FAKE, None),
    ("Loro Piana slides", "Rubber pool slides", None, None),
    ("Loro Piana rubber slides", "", None, None),
    ("Loro Piana Wmns leather sandals", "", None, None),
    ("Loro Piana slides", "", {"summary": "Black rubber pool slides"}, None),
    ("Loro Piana slides", "", {"summary": "Leather slides. The footbed is dark with visible toe imprints. Light wear on soles."}, None),
    ("Loro Piana slides", "", {"damage_found": True, "damage_desc": "Dark footbed imprints and minor scuffs"}, None),
    ("Loro Piana slides", "", None, {"flaws_found": ["crushed cork footbed, light scuffs"]}),
    ("Loro Piana slides", "", None, {"size_on_tag": "43"}),
])
def test_junk_worn_and_fake_pairs_send_nothing(tmp_path, title, about, photo, second):
    pings = []
    assert run(tmp_path, LORO, title, 30, about=about, photo=photo, second=second, pings=pings) not in {"ALERT", "OFFER"}
    assert not pings  # no unchecked "FAST" ping either


@pytest.mark.parametrize("about, photo", [
    ("Leather upper, rubber sole. Barely worn.", {"summary": "Brown leather slides with a rubber outsole, clean footbed"}),
    ("", {"summary": "Leather slides, dark brown footbed with light imprints"}),
    ("", {"summary": "Suede slides; no dark or crushed footbed"}),
])
def test_a_good_leather_pair_still_alerts(tmp_path, about, photo):
    assert run(tmp_path, LORO, "Loro Piana leather slides", 30, about=about, photo=photo) == "ALERT"
