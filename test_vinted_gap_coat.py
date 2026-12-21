"""Owner 12-21: any maker's wool coat in 42R/42L pings on % off new, and a near
miss of $5 or less on a price limit still alerts."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT, NEW_SELLER, _item, _run


def _coat(tmp_path, title, price, *, retail, size="L", summary="Black wool overcoat, clean",
          seller=None, tag="42R", strong=None, brand="Oakton Ltd."):
    ai = {
        "damage_found": False, "weird_logo_found": False, "looks_good": True,
        "counterfeit_suspected": False, "counterfeit_reason": "", "summary": summary,
        "visible_brand_evidence": "", "estimated_retail_price": retail,
        "estimated_resale_value": 60, "price_confidence": "low", "liquidity": "slow",
    }
    kwargs = {"seller": seller} if seller else {}
    with mock.patch("test_vinted_coat_bag_lanes._ai", return_value=ai):
        return _run(tmp_path, _item(title, price, brand, size=size), COAT,
                    ai_resale=60, tag=tag, strong=strong, **kwargs)


@pytest.mark.parametrize("title,price,retail", [
    ("Vintage Oakton Ltd Mens 42R Gray 100% Wool Single Breasted Overcoat Topcoat", 60, 400),
    ("Vintage Mens Nino Cerruti Cashmere Wool Blend Overcoat Black Size 42R", 38, 600),
    ("Allegro Men's 100% Wool Overcoat Charcoal Black Size 42R Classic Topcoat", 70, 400),
])
def test_real_skipped_coats_now_alert(tmp_path, title, price, retail):
    send, _photo, row = _coat(tmp_path, title, price, retail=retail)
    send.assert_called_once()
    assert row["vinted_gap_coat"] is True and row["vinted_gap_off_retail_pct"] >= 70


def test_percent_off_new_beats_flat_price(tmp_path):
    """His example: $75 on a $900 coat outranks $70 on a $300 one."""
    _s, _p, big = _coat(tmp_path / "a", "Wool overcoat navy 42R", 65, retail=900)
    send, _p, small = _coat(tmp_path / "b", "Wool overcoat navy 42R", 80, retail=300)
    assert big["vinted_gap_off_retail_pct"] > 85
    send.assert_called_once()
    assert small["vinted_gap_off_retail_pct"] < big["vinted_gap_off_retail_pct"]


def test_stretch_price_needs_a_far_bigger_share_off(tmp_path):
    title = "Bloomingdale's Men's Black Wool Cashmere Blend Overcoat Topcoat 42L"
    send, _p, _row = _coat(tmp_path / "a", title, 105, retail=900, tag="42L")
    send.assert_called_once()
    send, _p, row = _coat(tmp_path / "b", title, 105, retail=500, tag="42L")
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
    send, _p, row = _coat(tmp_path, title, 40, retail=600, summary=summary, strong=strong)
    send.assert_not_called()
    assert why in row["reason"]


def test_wool_shell_with_polyester_lining_and_plaid_lining_passes(tmp_path):
    send, _p, _r = _coat(tmp_path, "Mens overcoat 42R charcoal, 80% wool shell, 100% polyester lining", 40,
                         retail=600, summary="Charcoal wool coat with plaid lining")
    send.assert_called_once()


def test_cheap_brand_new_seller_wrong_size_and_wrong_tag_are_skipped(tmp_path):
    assert "under $300" in _coat(tmp_path / "a", "Wool overcoat 42R black", 20, retail=150)[2]["reason"]
    assert not _coat(tmp_path / "b", "Wool overcoat 42R black", 40, retail=600, seller=NEW_SELLER)[0].called
    assert not _coat(tmp_path / "c", "Wool overcoat 46R black", 40, retail=600, tag="46R")[0].called
    assert not _coat(tmp_path / "d", "Wool overcoat 42R black", 40, retail=600, tag="46R")[0].called


def test_house_coat_over_its_bar_can_still_be_a_gap_coat(tmp_path):
    """Aquascutum row $106: $88 all-in misses 40% of resale but is 92% off new."""
    send, _p, row = _coat(tmp_path, "Aquascutum wool overcoat navy 42R", 73, retail=500,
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
    assert engine.alert_urgency({**result, "vinted_gap_off_retail_pct": 92})[0] == 5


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
    # Macy's sells London Fog coats at $120, so $60 used is no steal whatever the tag said.
    send, _p, row = _coat(tmp_path / "b", "London Fog wool overcoat black 42R", 50, retail=900,
                          brand="London Fog")
    send.assert_not_called()
    assert "under $300" in row["reason"]


def test_maker_with_sold_data_only_shows_it_and_marks_new_as_a_guess(tmp_path):
    send, _p, row = _coat(tmp_path, "Vintage Mens Nino Cerruti Wool Overcoat Black 42R", 38, retail=600)
    send.assert_called_once()
    assert row["vinted_gap_retail_source"] == "AI guess" and row["vinted_gap_used"] == 73


def test_brooks_brothers_coat_in_loro_piana_cloth_keeps_the_cloth_row():
    assert fast._lane_brand("Brooks Brothers wool overcoat 42R") == "brooks brothers"
    assert fast._lane_brand("Brooks Brothers Loro Piana Storm Wool Overcoat 42R") == "loro piana cloth"
