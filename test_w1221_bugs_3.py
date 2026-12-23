"""12-21: a rejected gap coat crashed the offer path (KeyError, no log row, never judged)."""
import json
import os
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT, TRUSTED, _item

SWEATER = next(s for s in fast.enabled_vinted_searches() if s["id"] == "vinted-brunello-cucinelli-cashmere-sweater")
PHOTO = {
    "damage_found": False, "weird_logo_found": False, "looks_good": True, "counterfeit_suspected": False,
    "counterfeit_reason": "", "visible_brand_evidence": "", "estimated_retail_price": 1500,
    "price_confidence": "high", "liquidity": "fast",
}
STRONG = {
    "brand_label_visible_and_consistent": True, "brand_label_reason": "label", "label_shows_different_brand": False,
    "maker_label_cut_out": False, "counterfeit_indicators": False, "counterfeit_reason": "",
    "condition_grade": "excellent", "flaws_found": [], "premium_desirable_piece": True, "premium_reason": "",
    "third_party_logo_found": False, "logo_desc": "", "crown_on_outside": False,
    "tailored_jacket_no_trousers_in_photos": False,
}


def _run(tmp_path, title, price, brand, search, resale, *, size, desc="", summary):
    """The whole item path; only the network and the AI answers are stubbed."""
    lane = fast.VintedFastLane(searches=[search], state_path=tmp_path / "s", seen_db_path=tmp_path / "seen.db",
                               log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "m.db", schedule=[])
    details = {"_http_status": 200, "description": desc, "seller_feedback_count": 12, "image_urls": [],
               "shipping_price": 5.0}

    def look(_self, _prompt, _images, _stop, model=None, limit=None, slot="strong"):
        if limit:
            return {**PHOTO, "summary": summary, "estimated_resale_value": resale}
        return {**STRONG, "estimated_resale_value": resale, "size_on_tag": size}

    conn = engine.init_db(lane.seen_db_path)
    with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}), \
            mock.patch.object(engine, "NTFY_TOPIC", "topic-zz9"), \
            mock.patch.object(engine, "_configured_gemini_api_keys", return_value=["k"]), \
            mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=details), \
            mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=dict(TRUSTED)), \
            mock.patch.object(engine, "_download_listing_image", return_value=(b"x", "image/jpeg")), \
            mock.patch.object(fast, "_prewarm_listing_images"), \
            mock.patch.object(fast.VintedFastLane, "_openrouter_strong_look", look), \
            mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value={
                "is_complete_item": True, "is_part_or_accessory": False, "reason": ""}), \
            mock.patch.object(engine, "telegram_mirror", return_value=False), \
            mock.patch.object(engine.requests, "post") as post:
        lane._process_item(conn, None, _item(title, price, brand, size=size), search, None)
    conn.close()
    pushes = [(c.kwargs["headers"]["Title"] + "\n" + c.kwargs["data"].decode(), c.kwargs["headers"]["Priority"]) for c in post.call_args_list
              if "ntfy.sh" in c.args[0]]
    return json.loads((tmp_path / "l.jsonl").read_text(encoding="utf-8").splitlines()[-1]), pushes


@pytest.mark.parametrize("title,price,brand", [
    ("Zegna wool overcoat plaid 42R", 70, "Zegna"), ("Loro Piana wool overcoat plaid 42R", 180, "Loro Piana"),
    ("Brioni wool overcoat plaid 42R", 170, "Brioni"),
])
def test_rejected_gap_coat_gets_a_logged_verdict_and_an_offer(tmp_path, title, price, brand):
    row, pushes = _run(tmp_path, title, price, brand, COAT, 800, size="42R", summary="Gray plaid wool overcoat")
    assert "plaid" in row["reason"] and row["verdict"] == "OFFER_ALERTED"
    assert len(pushes) == 1 and pushes[0][0].startswith(("Offer", "Ask for"))


def test_coat_with_no_sold_row_never_gets_an_offer(tmp_path):
    row, pushes = _run(tmp_path, "Hickey Freeman wool overcoat plaid 42R", 60, "Hickey Freeman", COAT, 400,
                       size="42R", summary="Gray plaid wool overcoat")
    assert row["verdict"] == "REJECTED" and not pushes


@pytest.mark.parametrize("desc,words", [("tag cut out", "Brand label is cut out"),
                                        ("I think the brand is Cucinelli", "Seller isn't sure of the brand")])
def test_offer_title_says_the_brand_cannot_be_proved(tmp_path, desc, words):
    row, pushes = _run(tmp_path, "Brunello Cucinelli cashmere sweater", 50, "Brunello Cucinelli", SWEATER, 300,
                       size="L", desc=desc, summary="cashmere sweater")
    assert row["verdict"] == "OFFER_ALERTED" and words in pushes[-1][0]


def test_live_path_sends_label_cut_and_coat_pings(tmp_path):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    _row, pushes = _run(tmp_path / "a", "Brunello Cucinelli cashmere sweater", 40, "Brunello Cucinelli", SWEATER, 300,
                        size="L", desc="tag cut out", summary="cashmere sweater")
    assert pushes == [(mock.ANY, "4")] and pushes[0][0].splitlines()[2].startswith("Brand label is cut out")
    _row, pushes = _run(tmp_path / "b", "Brioni cashmere overcoat navy 42R", 195, "Brioni", COAT, 600,
                        size="42R", summary="Navy cashmere overcoat")
    assert pushes == [(mock.ANY, "3")] and pushes[0][0].splitlines()[2] == "Over your $175 max"
