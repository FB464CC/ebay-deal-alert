"""Owner 12-21: any maker's wool coat in 42R/42L pings on % off new, and a near
miss of $5 or less on a price limit still alerts."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT, NEW_SELLER, _item, _run


def _coat(tmp_path, title, price, *, retail, size="L", summary="Black wool overcoat, clean",
          seller=None, tag="42R", strong=None, brand="Oakton Ltd.", confidence="low"):
    ai = {
        "damage_found": False, "weird_logo_found": False, "looks_good": True,
        "counterfeit_suspected": False, "counterfeit_reason": "", "summary": summary,
        "visible_brand_evidence": "", "estimated_retail_price": retail,
        "estimated_resale_value": 60, "price_confidence": confidence, "liquidity": "slow",
    }
    kwargs = {"seller": seller} if seller else {}
    with mock.patch("test_vinted_coat_bag_lanes._ai", return_value=ai):
        return _run(tmp_path, _item(title, price, brand, size=size), COAT,
                    ai_resale=60, tag=tag, strong=strong, **kwargs)


@pytest.mark.parametrize("title,price", [
    ("Vintage Oakton Ltd Mens 42R Gray 100% Wool Single Breasted Overcoat Topcoat", 60),
    ("London Fog Navy wool overcoat 42R", 15),
    ("Bloomingdale's Men's Black Wool Cashmere Blend Overcoat Topcoat 42L", 60),
])
def test_mid_range_makers_do_not_ping(tmp_path, title, price):
    """Owner 12-21: "i want super nice ones"."""
    send, photo, row = _coat(tmp_path, title, price, retail=2000)
    send.assert_not_called()
    photo.assert_not_called()
    assert "super nice only" in row["reason"]


@pytest.mark.parametrize("title,price,size,tag", [
    # Real misses: 12-19 $89, 12-15 $45, 12-19 $50 (letter L), 11-21 $126.70 (plain "coat").
    ("Eredi Pisano Loro Piana Zelander 100% Merino Wool Overcoat Navy Made in Italy", 89, "L", "52"),
    ("Vintage Barneys New York Black Men's Overcoat", 45, "L", "L"),
    ("Brooks Brothers Wool Overcoat", 50, "L", None),
    ("Brunello Cucinelli Double-Breasted Coat Gray L - usps only", 126.7, "L", "52"),
])
def test_nice_coats_missed_for_size_or_title_now_alert(tmp_path, title, price, size, tag):
    summary = "Navy wool double-breasted overcoat, knee length"
    send, _photo, row = _coat(tmp_path, title, price, retail=900, size=size, tag=tag, summary=summary,
                              confidence="high")
    assert send.called, row["reason"]
    assert any("ask if it is a 42" in n for n in fast._owner_notes(row | {"listing": {
        "title": title, "size": size}})) is (tag != "52")


def test_letter_l_never_overrides_a_number_and_a_plain_coat_must_look_like_one(tmp_path):
    for title in ("Brooks Brothers 38L Tweed Overcoat", "Barneys New York overcoat 46R"):
        assert "size L" in fast._lane_reason({"title": title, "size": "L"}, COAT)
    assert "size XL" in fast._lane_reason({"title": "Barneys New York overcoat", "size": "XL"}, COAT)
    send, _p, row = _coat(tmp_path / "a", "Canali wool coat 42R", 40, retail=900,
                          summary="Navy wool blazer with three buttons", brand="Canali")
    send.assert_not_called()
    assert "do not show an overcoat" in row["reason"]
    for title in ("Kiton field coat L", "Canali sport coat 42R", "Brioni leather coat L", "Gap wool coat 42R"):
        assert not fast._house_coat_title(title), title


@pytest.mark.parametrize("title,price,retail", [
    ("Hickey Freeman Mens 42R Gray 100% Wool Single Breasted Overcoat Topcoat", 60, 1500),
    ("Vintage 100% Cashmere Overcoat Black Size 42R", 38, 1200),
    ("Toscano's camel hair overcoat men's 42L", 70, 900),
])
def test_top_makers_and_pure_cashmere_or_camel_alert(tmp_path, title, price, retail):
    send, _photo, row = _coat(tmp_path, title, price, retail=retail)
    send.assert_called_once()
    assert row["vinted_gap_coat"] is True and row["vinted_gap_off_retail_pct"] >= 70


def test_percent_off_new_beats_flat_price(tmp_path):
    """His example: $75 on a $900 coat outranks $70 on a $300 one."""
    _s, _p, big = _coat(tmp_path / "a", "Barneys New York wool overcoat navy 42R", 65, retail=1500)
    send, _p, small = _coat(tmp_path / "b", "Barneys New York wool overcoat navy 42R", 80, retail=800)
    assert big["vinted_gap_off_retail_pct"] > 85
    send.assert_called_once()
    assert small["vinted_gap_off_retail_pct"] < big["vinted_gap_off_retail_pct"]


def test_stretch_price_needs_a_far_bigger_share_off(tmp_path):
    title = "Saks Fifth Avenue Men's Black Wool Cashmere Blend Overcoat Topcoat 42L"
    send, _p, _row = _coat(tmp_path / "a", title, 105, retail=1500, tag="42L")
    send.assert_called_once()
    send, _p, row = _coat(tmp_path / "b", title, 105, retail=750, tag="42L")
    send.assert_not_called()
    assert "needs 85%" in row["reason"]
    send, photo, row = _coat(tmp_path / "c", title, 150, retail=2000, tag="42L")
    send.assert_not_called()
    photo.assert_not_called()


@pytest.mark.parametrize("title,summary,strong,why", [
    ("Overcoat 42R black", "Black polyester overcoat", None, "no wool"),
    ("Mens overcoat 42R 80% polyester 20% wool black", "Black overcoat", None, "under half wool"),
    ("Polish Wool Overcoat 42R Gray Plaid", "Gray plaid wool coat", None, "plaid"),
    ("Wool overcoat 42R burgundy", "Burgundy wool coat", None, "not navy"),
    ("Wool overcoat 42R black", "Black wool coat",
     {"vinted_strong_condition_grade": "poor", "vinted_strong_flaws_found": ["large hole"]}, "condition"),
])
def test_gap_coat_rejects(tmp_path, title, summary, strong, why):
    send, _p, row = _coat(tmp_path, f"Barneys New York {title}", 40, retail=1200, summary=summary, strong=strong)
    send.assert_not_called()
    assert why in row["reason"]


def test_wool_shell_with_polyester_lining_and_plaid_lining_passes(tmp_path):
    send, _p, _r = _coat(tmp_path, "Barneys New York overcoat 42R charcoal, 80% wool shell, 100% polyester lining", 40,
                         retail=1200, summary="Charcoal wool coat with plaid lining")
    send.assert_called_once()


def test_cheap_brand_new_seller_wrong_size_and_wrong_tag_are_skipped(tmp_path):
    assert "under $745" in _coat(tmp_path / "a", "Barneys New York wool overcoat 42R black", 60, retail=600)[2]["reason"]
    assert not _coat(tmp_path / "b", "Barneys New York wool overcoat 42R black", 40, retail=1200, seller=NEW_SELLER)[0].called
    assert not _coat(tmp_path / "c", "Barneys New York wool overcoat 46R black", 40, retail=1200, tag="46R")[0].called
    assert not _coat(tmp_path / "d", "Barneys New York wool overcoat 42R black", 40, retail=1200, tag="46R")[0].called


def test_house_coat_over_its_bar_can_still_be_a_gap_coat(tmp_path):
    """Aquascutum row $106: ~$66 all-in misses 40% of resale but is 94% off new."""
    send, _p, row = _coat(tmp_path, "Aquascutum wool overcoat navy 42R", 52, retail=500,
                          summary="Navy wool overcoat", brand="Aquascutum")
    send.assert_called_once()
    assert row["vinted_gap_retail"] == 1100 and row["vinted_gap_retail_source"] == "rough"


def test_alert_text_leads_with_percent_off_new():
    result = {
        "listing": {"title": "Oakton wool overcoat 42R", "platform": "vinted", "size": "L",
                    "itemWebUrl": "https://www.vinted.com/items/1"},
        "price": 73.0, "item_price": 60.0, "shipping_cost": 7.0, "vinted_expected_paid": 73.0,
        "vinted_strict_apparel": True, "vinted_gap_coat": True, "vinted_gap_off_retail_pct": 82,
        "vinted_gap_retail": 400.0, "estimated_resale_value": 60, "estimated_retail_price": 400,
        "deal_rating": "Marginal", "discount_pct": -20, "category": "outerwear",
    }
    with mock.patch.object(engine.requests, "post") as post, \
            mock.patch.object(engine, "telegram_mirror", return_value=True) as mirror:
        post.return_value.status_code = 200
        engine.send_alert(result)
    title, body = mirror.call_args.args[:2]
    assert title.startswith("COAT ~82% OFF NEW $60")
    assert "~82% off new" in body
    assert "~$73 all-in vs ~$400 new (AI guess), used ones sell ~$60 (AI guess)" in body
    assert "Marginal" not in body
    assert engine.alert_urgency(result)[0] == 4
    assert engine.alert_urgency({**result, "vinted_gap_steal": True})[0] == 5


def test_no_name_coat_pushed_over_the_top_price_by_shipping_is_skipped(tmp_path):
    """12-16 Dior coat, $115 list: passes the list check, lands over $130."""
    send, photo, row = _coat(tmp_path, "Vintage Christian Dior tan wool overcoat 42R", 118, retail=3000)
    send.assert_not_called()
    photo.assert_not_called()
    assert "over $130" in row["reason"]


def _strong_result(paid, brand="canali"):
    return {
        "vinted_strong_checked": True, "vinted_strong_label_other_brand": False,
        "vinted_strong_counterfeit_indicators": False, "vinted_brand_key": brand,
        "vinted_strong_brand_label_visible_and_consistent": True,
        "vinted_strong_condition_grade": "good", "vinted_strong_estimated_resale_value": 45.0,
        "estimated_resale_value": 65.0, "vinted_expected_paid": paid, "category": "other",
        "search_id": f"vinted-{brand}", "price": paid, "item_price": 20.0,
        "listing": {"title": f"{brand.title()} polo L", "size": "L", "price": {"value": "20"}},
    }


def test_five_dollar_close_miss():
    """12-15: the $27.73 Canali polo missed a $25 limit."""
    lane = fast.VintedFastLane(searches=[COAT], state_path="s", seen_db_path="d", log_path="l", schedule=[])
    assert lane._strong_look_veto_reason(_strong_result(26.9)) is None
    assert lane._strong_look_veto_reason(_strong_result(31.0))


def test_researched_new_price_replaces_the_ai_guess(tmp_path):
    """12-21 store prices: the AI's number is ignored for a maker with a row."""
    _s, _p, row = _coat(tmp_path / "a", "Brooks Brothers wool overcoat navy 42R", 65, retail=5000,
                        summary="Navy wool overcoat", brand="Brooks Brothers")
    assert row["vinted_gap_retail"] == 900 and row["vinted_gap_retail_source"] == "store price"
    assert row["vinted_gap_used"] == 123


def test_maker_with_sold_data_only_shows_it_and_marks_new_as_a_guess(tmp_path):
    send, _p, row = _coat(tmp_path, "Hickey Freeman Wool Overcoat Black 42R", 60, retail=1500)
    send.assert_called_once()
    assert row["vinted_gap_retail_source"] == "AI guess" and row["vinted_gap_used"] == 119


def test_brooks_brothers_coat_in_loro_piana_cloth_keeps_the_cloth_row():
    assert fast._lane_brand("Brooks Brothers wool overcoat 42R") == "brooks brothers"
    assert fast._lane_brand("Brooks Brothers Loro Piana Storm Wool Overcoat 42R") == "loro piana cloth"


def test_a_coat_near_the_used_price_is_no_true_steal(tmp_path):
    """Owner 12-21 "i want true steals": the $118 Aquascutum was 112% of the used price."""
    send, _p, row = _coat(tmp_path / "a", "Aquascutum wool overcoat navy 42R", 73, retail=500,
                          summary="Navy wool overcoat", brand="Aquascutum")
    send.assert_not_called()
    assert "not a true steal" in row["reason"]
    # Called a Steal only at half the used price or less.
    _s, _p, half = _coat(tmp_path / "b", "Barneys New York wool overcoat navy 42R", 45, retail=1500)
    _s, _p, more = _coat(tmp_path / "c", "Barneys New York wool overcoat navy 42R", 75, retail=1500)
    assert half["vinted_gap_steal"] is True and more["vinted_gap_steal"] is False


def test_over_130_is_only_for_the_very_best():
    for title in ("Neiman Marcus Loro Piana 100% Cashmere Overcoat Mens 42 L", "Brioni wool overcoat 42R",
                  "Burberry Cashmere Overcoat L", "Saks Fifth Avenue pure cashmere overcoat 42R"):
        assert fast._gap_coat_max(title) == 250, title
    for title in ("Saks Fifth Avenue Wool Cashmere Blend Overcoat 42L", "Canali wool overcoat 42R",
                  "Vintage 100% Cashmere Overcoat Black 42R", "Zegna 90% wool 10% cashmere overcoat 42R",
                  "Brooks Brothers cashmere touch overcoat 42R"):
        assert fast._gap_coat_max(title) == 130, title


def test_over_175_pings_quietly_and_over_250_never(tmp_path):
    title = "Neiman Marcus Loro Piana 100% Cashmere Overcoat Mens 42 L Black Long"
    kw = dict(retail=4000, summary="Black cashmere overcoat", brand="Neiman Marcus", tag="42L", confidence="high")
    with mock.patch.object(fast.VintedFastLane, "_ntfy") as quick:
        send, _p, row = _coat(tmp_path / "a", title, 195, **kw)
    send.assert_called_once()
    quick.assert_not_called()
    assert 175 < row["vinted_expected_paid"] < 250 and row["vinted_over_owner_max"] is True
    result = send.call_args.args[0]
    assert any("over your $175 max" in n for n in fast._owner_notes(result))
    assert engine.alert_urgency(result)[0] == 3
    with mock.patch.object(engine.requests, "post") as post, \
            mock.patch.object(engine, "telegram_mirror", return_value=True) as mirror:
        post.return_value.status_code = 200
        engine.send_alert(result)
    head, body = mirror.call_args.args[:2]
    assert head.startswith("FYI over $175: COAT") and "STEAL" not in head
    assert "over your $175 max" in body
    send, _p, row = _coat(tmp_path / "b", title, 150, **kw)
    send.assert_called_once()
    assert not row.get("vinted_over_owner_max") and engine.alert_urgency(send.call_args.args[0])[0] >= 4
    send, photo, row = _coat(tmp_path / "c", title, 240, **kw)
    send.assert_not_called()
    photo.assert_not_called()


def test_a_blend_sold_as_pure_cashmere_is_not_worth_over_130(tmp_path):
    send, _p, row = _coat(tmp_path, "Saks Fifth Avenue cashmere overcoat 42R black", 150, retail=3000,
                          strong={"vinted_fabric_tag": "90% wool 10% cashmere"})
    send.assert_not_called()
    assert "says a blend" in row["reason"]


def test_top_house_past_175_through_the_resale_path_is_quiet_too(tmp_path):
    """Cucinelli used $752: $218 all-in clears the 40% bar, but is still over his max."""
    send, _p, row = _coat(tmp_path, "Brunello Cucinelli wool overcoat navy 52", 190, retail=5500, size="52",
                          summary="Navy wool overcoat", brand="Brunello Cucinelli", tag="52", confidence="high")
    send.assert_called_once()
    assert not row.get("vinted_gap_coat") and engine.alert_urgency(send.call_args.args[0])[0] == 3


def test_a_low_new_price_guess_does_not_beat_real_sold_prices(tmp_path):
    """12-22: he wanted the $23 Barneys coat; the AI's guess for it new sat right at the $745 line."""
    _coat(tmp_path, "Barneys New York wool overcoat 42R black", 23, retail=600)[0].assert_called_once()
