"""12-23, last pass over the owner's five choices: what the pings say, and what counts as only a missing label photo."""
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

import vinted_fast as fast
from test_vinted_coat_bag_lanes import LANES, _item, _run
from test_w1223_choices import _blocked, _strong
from test_w1223_pings import _lane, _result, _sent


@pytest.mark.parametrize("reason", [
    "No brand label is visible, and the crest is uneven.",
    "The brand label is not visible and the care label shows Shein.",
    "No Zegna label is visible, only a Kirkland care tag is pictured.",
    "No authentic label is visible.",
    "The care tag is shown without the brand.",
    "The neck label is not shown, and the care tag is blank.",
    "No label is visible because it has been blacked out.",
    "The brand label is not visible, appears to have been torn out.",
    "No label is visible, and the seller cannot confirm it is authentic.",
    "No brand label is visible and the seller says it is a dupe.",
])
def test_a_fake_sign_beside_a_missing_label_still_blocks(tmp_path, reason):
    assert "counterfeit indicators" in str(_lane(tmp_path)._strong_look_veto_reason(_strong(reason)))


@pytest.mark.parametrize("reason", [
    "No clear photo of the brand label.",
    "The photos do not show the brand label.",
    "No brand label is visible in the photos. Authenticity cannot be verified.",
    "Cannot verify authenticity without a photo of the brand label.",
    "Lack of a visible brand label.",
    "No visible brand label, tag, or logo to confirm Zegna.",
    "The seller did not include a photo of the label.",
])
def test_plain_missing_photo_wording_pings(tmp_path, reason):
    assert "counterfeit" not in str(_lane(tmp_path)._strong_look_veto_reason(_strong(reason)))


def _pinged(tmp_path, title, price, sid, shipping, *, strong=None, brand="Canali", resale=200):
    search = next(s for s in fast.enabled_vinted_searches() + list(LANES.values()) if s["id"] == sid)
    real = fast.VintedFastLane._process_item

    def process(lane, conn, main, item, *rest):
        lane._listed_age_m = {f"vinted:{item['id']}": 95}
        details = fast.engine.fetch_vinted_item_page_details.return_value
        if shipping is not None:
            details["shipping_price"] = shipping
        return real(lane, conn, main, item, *rest)

    with mock.patch.object(fast.VintedFastLane, "_process_item", process):
        item = _item(title, price, brand, size="L")
        item["total_item_price"] = {"amount": f"{price * 1.05 + 0.70:.2f}"}  # Vinted's buyer fee
        send, _photo, row = _run(tmp_path, item, search,
                                 ai_resale=resale, tag="L", strong=strong)
    assert send.called, row["reason"]
    return _sent(send.call_args.args[0])[1].splitlines()


def test_the_buyer_fee_is_not_called_shipping(tmp_path):
    first = _pinged(tmp_path, "Loro Piana cashmere sweater grey", 45, "vinted-loro-piana", 0.0, brand="Loro Piana")[0]
    assert first.startswith("Pay ~$52 · ") and "ship" not in first


def test_a_coat_with_guessed_shipping_says_so_in_the_small_print(tmp_path):
    lines = _pinged(tmp_path, "Canali wool overcoat navy", 45, "vinted-overcoat", None)
    assert lines.index("") <= 4 and "shipping is a guess" in "\n".join(lines[lines.index(""):]), lines


def test_no_label_ping_says_ask_and_not_buy_now(tmp_path):
    body = "\n".join(_pinged(
        tmp_path, "Ermenegildo Zegna cashmere sweater navy", 12, "vinted-zegna", 0.0,
        brand="Ermenegildo Zegna", resale=130,
        strong={"vinted_strong_brand_label_visible_and_consistent": False,
                "vinted_strong_counterfeit_indicators": True,
                "vinted_strong_counterfeit_reason": "No brand label is visible to verify authenticity."}))
    assert body.splitlines()[1] == "No brand label in the photos: ask for one first"
    assert "Buy now" not in body


@pytest.mark.parametrize("flag", ["vinted_label_cut", "vinted_seller_unsure"])
def test_half_value_is_not_called_a_sold_price(flag):
    result = _result("Loro Piana cashmere sweater navy", 20, vinted_price_table=True,
                     vinted_conservative_resale_value=100, **{flag: True})
    assert "sold prices" not in fast._resale_basis(result)


def test_offer_ping_names_where_its_resale_came_from(tmp_path):
    search = next(s for s in fast.enabled_vinted_searches() if s["id"] == "vinted-loro-piana")
    with mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy:
        _run(tmp_path, _item("Loro Piana cashmere sweater navy", 80, "Loro Piana", size="L"), search,
             ai_resale=200, tag="L")
    offer = next(c.args for c in ntfy.call_args_list if c.args[0].startswith("Offer"))
    assert "maybe worth ~$200 used" in offer[1]  # an AI guess is worded as one


def test_one_block_over_midnight_sends_one_message(tmp_path):
    pauses, eleven = [(10_000.0 - 900 * n, 890) for n in range(1, 5)], datetime(2026, 12, 23, 23, 0, tzinfo=ZoneInfo("America/New_York"))
    lane, state = _blocked(tmp_path, pauses), {"searches": {}}
    with mock.patch.object(lane, "_ntfy") as ntfy:
        for hours in (0, 1, 23, 25):
            lane._maybe_blocked_notice(state, eleven + timedelta(hours=hours))
            lane._blocked_notice.result()
    assert ntfy.call_count == 2  # 11 PM, and again only a full day later
