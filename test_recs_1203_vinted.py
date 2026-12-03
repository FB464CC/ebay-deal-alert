"""Owner 12-03: sweep 12-02 recs that live in the Vinted fast lane (#1-#4, #6-#8,
#10-#14, #18, #22). Listings are made up."""
import hashlib
import json
import os
from unittest import mock

import ebay_deal_alert as engine
import platforms as marketplaces
import test_vinted_fast as t
import vinted_fast as fast
from test_vinted_fast import _no_live_seller_lookup  # noqa: F401  (autouse fixture)

SANE = {"is_complete_item": True, "is_part_or_accessory": False, "reason": ""}


def _pipe(tmp_path, title, price, category, ai_resale, strong_resale, *, search=None,
          offer_brands=frozenset({"canali"}), ai=None, strong=None, search_id="vinted-test-apparel"):
    """One item through _process_item with separate first-look and strong-look resale."""
    listing, result = t._apparel_listing_result(
        title, price, category, (search or {}).get("query", "q"), search_id=search_id
    )
    lane = t._lane(tmp_path)
    lane._cheap_result = mock.Mock(return_value=(listing, result, None))
    conn = engine.init_db(lane.seen_db_path)
    strong_result = t._passing_strong_result(resale=strong_resale, **(strong or {}))
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-key"}),
        mock.patch.object(engine, "jev_vinted_score", return_value=0.9),
        mock.patch.object(engine, "check_photos_with_gemini",
                          return_value=t._apparel_ai(ai_resale, **(ai or {}))),
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value=SANE),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy,
        mock.patch.object(fast, "VINTED_OFFER_BRANDS", offer_brands),
        mock.patch.object(lane, "_run_vinted_strong_vision",
                          side_effect=lambda merged, _s: t._record_mock_strong(lane, merged, strong_result)),
    ):
        lane._process_item(conn, None, {}, search or {"query": "q"}, None)
    conn.close()
    row = json.loads(lane.log_path.read_text(encoding="utf-8").splitlines()[-1])
    return row, send, ntfy


def _pings(ntfy):
    return [c.args[0] for c in ntfy.call_args_list if c.args[0].startswith(("OFFER", "MESSAGE"))]


# --- #1 offers: no ping for Good Deal / Fair at list --------------------------

def test_good_deal_at_list_gets_no_offer_or_message_ping(tmp_path):
    # $124 all-in vs $180: Good Deal. A $58 message used to clear the bar.
    row, send, ntfy = _pipe(tmp_path, "Canali wool jacket", 115, "outerwear", 180, 180)
    send.assert_not_called()
    assert row["deal_rating"] == "Good Deal"
    assert row["verdict"] == "REJECTED" and _pings(ntfy) == []


def test_fair_at_list_gets_no_offer_or_message_ping(tmp_path):
    # Fair against the $160 first look; the $400 strong look lifts the mean to
    # $280, so the near-bar limit (#2) alone would let a message through.
    row, send, ntfy = _pipe(tmp_path, "Canali wool jacket", 115, "outerwear", 160, 400)
    send.assert_not_called()
    assert row["deal_rating"] == "Fair"
    assert row["verdict"] == "REJECTED" and _pings(ntfy) == []


# --- #2 offers: only under 1.25x the steal line -------------------------------

def test_offer_ping_needs_list_price_under_one_and_a_quarter_steal_lines(tmp_path):
    # Great Deal at list ($124 of the $260 first look), but the strong look says
    # $200: mean $230, steal line $92, $124 is 1.35x it.
    row, send, ntfy = _pipe(tmp_path, "Canali wool jacket", 115, "outerwear", 260, 200)
    send.assert_not_called()
    assert row["deal_rating"] == "Great Deal"
    assert row["verdict"] == "REJECTED" and _pings(ntfy) == []
    # Both looks at $260: steal line $104, $124 is 1.19x. The offer still pings.
    (tmp_path / "near").mkdir()
    row, _send, ntfy = _pipe(tmp_path / "near", "Canali wool jacket", 115, "outerwear", 260, 260)
    assert row["verdict"] == "OFFER_ALERTED"
    assert _pings(ntfy)[0].startswith("OFFER Canali $69")


def test_offer_near_bar_ratio():
    base = {"vinted_expected_paid": 124.2, "listing": {"title": "Canali wool jacket"}}
    assert fast._offer_near_bar({**base, "estimated_resale_value": 260,
                                 "vinted_strong_estimated_resale_value": 260})
    assert not fast._offer_near_bar({**base, "estimated_resale_value": 260,
                                     "vinted_strong_estimated_resale_value": 200})
    assert not fast._offer_near_bar({**base, "estimated_resale_value": 260})


# --- #4 steal-only shoe searches: offer-to-Steal ping under the same limit ------

MARGIELA = next(s for s in engine.SAVED_SEARCHES if s["id"] == "vinted-margiela-shoes")


def test_steal_only_shoe_offer_ping_needs_the_near_bar_limit(tmp_path):
    # $60 list ($64.80 paid): Great against $160. A $36 offer is a Steal, but
    # the strong look's $90 puts the mean at $125: $64.80 is 1.30x the $50 line.
    row, send, ntfy = _pipe(tmp_path, "Maison Margiela Replica GAT sneakers", 60, "footwear",
                            160, 90, search=MARGIELA, search_id=MARGIELA["id"])
    send.assert_not_called()
    assert row["verdict"] == "REJECTED" and _pings(ntfy) == []
    # Owner 11-24 kept: both looks at $160 (1.01x) still ping, loud.
    (tmp_path / "near").mkdir()
    row, _send, ntfy = _pipe(tmp_path / "near", "Maison Margiela Replica GAT sneakers", 60,
                             "footwear", 160, 160, search=MARGIELA, search_id=MARGIELA["id"])
    assert row["verdict"] == "OFFER_ALERTED", row["reason"]
    assert ntfy.call_args.args[2] == "4"


# --- #3 Peter Millar full alerts need a Steal --------------------------------

def test_peter_millar_great_deal_is_not_a_full_alert(tmp_path):
    row, send, _ntfy = _pipe(tmp_path, "Peter Millar Crown Crafted Polo Size L", 10, "other", 35, 35,
                             strong={"size_on_tag": "L"})
    send.assert_not_called()
    assert row["deal_rating"] == "Great Deal"
    assert "Peter Millar full alerts need a Steal" in row["reason"]
    (tmp_path / "steal").mkdir()
    row, send, _ntfy = _pipe(tmp_path / "steal", "Peter Millar Crown Crafted Polo Size L", 8,
                             "other", 35, 35, strong={"size_on_tag": "L"})
    send.assert_called_once()
    assert row["deal_rating"] == "Steal"


def test_pm_steal_rule_spares_dress_shirts_and_other_brands():
    def reason(title, brand="peter millar", rating="Great Deal", summary=""):
        return fast._pm_steal_only_reason(
            {"listing": {"title": title}, "vinted_brand_key": brand, "deal_rating": rating,
             "vinted_ai_summary": summary}, "other")
    assert "need a Steal" in reason("Peter Millar Polo")
    assert reason("Peter Millar Polo", rating="Steal") is None
    assert reason("Peter Millar button down dress shirt") is None
    assert reason("Peter Millar top", summary="A blue woven dress shirt") is None
    assert reason("Zegna cotton polo", brand="zegna") is None
    assert reason("Brioni polo", brand="brioni") is None


# --- #6 EU 56+ on tops is XXL ------------------------------------------------

def test_eu_56_on_a_top_is_xxl():
    off = fast._off_size_reason
    assert "EU 56+" in off({"title": "Brunello Cucinelli polo shirt", "size": "56"}, "golf")
    assert "EU 56+" in off({"title": "Zegna wool jacket", "size": "IT 58"}, "outerwear")
    assert off({"title": "Brunello Cucinelli polo shirt", "size": "52"}, "golf") is None
    assert off({"title": "Kiton cashmere sweater", "size": "EU 54"}, "knitwear") is None
    # Not suits, dress shirts, pants, or a tag read through the strong look's 46-54.
    assert "EU 56+" not in str(off({"title": "Zegna suit", "size": "56"}, "tailoring"))
    assert "EU 56+" not in str(off({"title": "Zegna wool suit", "size": "56"}, "outerwear"))
    assert "EU 56+" not in str(off({"title": "Brioni dress shirt", "size": "56"}, "other"))
    assert "EU 56+" not in str(off({"title": "Zegna wool pants", "size": "56"}, "other"))
    assert "EU 56+" not in str(off({"title": "Common Projects sneakers", "size": "56"}, "footwear"))


def test_eu_56_tag_is_vetoed_by_the_strong_look():
    view = {"listing": {"title": "Brunello Cucinelli polo shirt"}, "category": "golf",
            "vinted_strong_checked": True, "vinted_strong_label_other_brand": False,
            "vinted_strong_counterfeit_indicators": False,
            "vinted_strong_brand_label_visible_and_consistent": True,
            "vinted_strong_size_on_tag": "56"}
    fast._vinted_brand_and_floor(view)
    assert "EU 56+" in fast.VintedFastLane._strong_look_veto_reason(None, view)


# --- #7 Peter Millar from the Vinted tag alone needs a readable label ----------

def _pm_view(title, seller_title, label, price=20):
    r = {"listing": {"title": title, "sellerTitle": seller_title, "size": "L",
                     "price": {"value": price}},
         "item_price": price, "category": "outerwear", "deal_rating": "Steal",
         "vinted_strong_checked": True, "vinted_strong_label_other_brand": False,
         "vinted_strong_counterfeit_indicators": False,
         "vinted_strong_brand_label_visible_and_consistent": label,
         "vinted_strong_condition_grade": "good", "vinted_strong_flaws_found": [],
         "vinted_strong_estimated_resale_value": 60, "estimated_resale_value": 60,
         "vinted_expected_paid": 20}
    fast._vinted_brand_and_floor(r)
    return r


def test_pm_brand_from_vinted_tag_only_needs_a_readable_label():
    veto = fast.VintedFastLane._strong_look_veto_reason
    assert "label" in (veto(None, _pm_view("Peter Millar Brown quilted jacket", "Brown quilted jacket", False)) or "")
    assert "label" in (veto(None, _pm_view("Peter Millar Brown quilted jacket", "Brown quilted jacket", None)) or "")
    assert veto(None, _pm_view("Peter Millar Brown quilted jacket", "Brown quilted jacket", True)) is None
    assert veto(None, _pm_view("Peter Millar Peter Miller quilted jacket", "Peter Miller quilted jacket", False)) is None


# --- #8 seller title names another maker -------------------------------------

def _shape(title, seller_title, brand="peter millar", category="other"):
    listing = {"title": title, "sellerTitle": seller_title, "size": "L", "price": {"value": 12}}
    return fast._menswear_shape_reason(listing, brand, category)


def test_seller_title_naming_another_maker_is_rejected_before_ai():
    assert "Donald Ross" in _shape("Peter Millar Donald Ross polo", "Donald Ross polo")
    assert "another maker" in _shape("Peter Millar Fish Hippie polo", "Mens Fish Hippie polo")
    assert "another maker" in _shape("Peter Millar Fairway Greene golf polo", "Fairway Greene golf polo")
    assert "another maker" in _shape("Peter Millar Callaway rain jacket", "Callaway rain jacket", category="outerwear")
    assert "another maker" in _shape("Peter Millar Nike Dri-Fit polo", "Nike Dri-Fit polo")
    assert "another maker" in _shape("Zegna The North Face fleece", "The North Face fleece", "zegna", "outerwear")
    # The seller names the brand too, or the maker word is part of another word.
    assert _shape("Peter Millar polo not Nike", "Peter Millar polo not Nike") is None
    assert _shape("Peter Millar Peter Miller Callaway collab", "Peter Miller Callaway collab") is None
    assert _shape("Peter Millar Snikers polo", "Snikers polo") is None
    assert _shape("Peter Millar Pumatech polo", "Pumatech polo") is None
    assert _shape("Peter Millar Gamecocks polo Columbia SC", "Gamecocks polo Columbia SC") is None
    # Description wording never counts.
    listing = {"title": "Peter Millar polo", "sellerTitle": "Peter Millar polo",
               "description": "fits like Nike", "size": "L", "price": {"value": 12}}
    assert fast._menswear_shape_reason(listing, "peter millar", "other") is None


def test_other_maker_list_is_a_constant():
    assert len(fast.VINTED_OTHER_MAKERS) >= 20
    assert fast._VINTED_OTHER_MAKER.search("Johnnie-O polo")
    assert fast._VINTED_OTHER_MAKER.search("B. Draddy golf shirt")
    assert fast._VINTED_OTHER_MAKER.search("Holderness and Bourne polo")


# --- #10 Suffolk $100 only on a readable label and not a vest -----------------

def _suffolk(ai, label, summary=""):
    result = {"listing": {"title": "Peter Millar Suffolk quilted jacket"}, "estimated_resale_value": ai,
              "vinted_strong_brand_label_visible_and_consistent": label}
    fast._cap_to_price_table(result, "estimated_resale_value", summary)
    return result["estimated_resale_value"]


def test_suffolk_raised_only_with_a_label_and_sleeves():
    assert _suffolk(12, True) == 100
    assert _suffolk(140, True) == 100
    assert _suffolk(12, False) == 12
    assert _suffolk(12, None) == 12
    assert _suffolk(140, None) == 100  # still capped
    assert _suffolk(12, True, "sleeveless quilted vest, label visible") == 12
    assert _suffolk(12, True, "navy quilted gilet") == 12


# --- #11 strong look sees up to 8 photos -------------------------------------

def test_strong_look_sees_the_label_in_the_last_of_eight_photos(tmp_path):
    lane = t._lane(tmp_path)
    listing, result = t._apparel_listing_result(
        "Loro Piana Cashmere Sweater", 40, "knitwear", '"loro piana"', search_id="s"
    )
    urls = [f"https://images.example/{n}.jpg" for n in range(1, 9)]
    listing["image"] = {"imageUrl": urls[0]}
    listing["additionalImages"] = [{"imageUrl": url} for url in urls[1:]]
    result["listing"] = listing
    with (
        mock.patch.object(engine, "_configured_gemini_api_keys", return_value=["key"]),
        mock.patch.object(engine, "_download_listing_image",
                          side_effect=lambda url, **_kw: (url.encode(), "image/jpeg")),
        mock.patch.object(lane, "_openrouter_strong_look",
                          return_value=t._passing_strong_result(400)) as look,
    ):
        assert lane._run_vinted_strong_vision(result, None)
    sent = [image for image, _mime in look.call_args.args[1]]
    assert sent[-1] == b"https://images.example/8.jpg"
    assert fast.VINTED_STRONG_LOOK_MAX_PHOTOS == 8


# --- #12 cheap Steal at a label-required house: note, not veto ----------------

def _zegna_view(price, rating="Steal"):
    r = _pm_view("Ermenegildo Zegna wool polo", "Maglia polo Zegna lana", False, price)
    r.update(deal_rating=rating, vinted_expected_paid=price * 1.2,
             vinted_strong_estimated_resale_value=60, estimated_resale_value=60)
    fast._vinted_brand_and_floor(r)
    return r


def test_cheap_steal_without_label_alerts_with_a_note():
    veto = fast.VintedFastLane._strong_look_veto_reason
    view = _zegna_view(7)
    assert view["vinted_brand_key"] == "zegna"
    assert veto(None, view) is None
    assert "no label in photos" in fast._alert_details(view)
    assert "readable genuine label" in veto(None, _zegna_view(15.01))
    assert "readable genuine label" in veto(None, _zegna_view(7, "Great Deal"))
    # Owner rec #7 still wins for Peter Millar.
    assert "label" in veto(None, _pm_view("Peter Millar Brown jacket", "Brown jacket", False, 7))


# --- #13 trousers by a waist tag ---------------------------------------------

def _tag_view(tag, summary, title="Peter Millar"):
    r = {"listing": {"title": title}, "category": "other", "vinted_ai_summary": summary,
         "vinted_strong_checked": True, "vinted_strong_label_other_brand": False,
         "vinted_strong_counterfeit_indicators": False,
         "vinted_strong_brand_label_visible_and_consistent": True,
         "vinted_strong_size_on_tag": tag}
    fast._vinted_brand_and_floor(r)
    return fast.VintedFastLane._strong_look_veto_reason(None, r) or ""


def test_waist_tag_on_pants_is_trousers():
    assert "trousers/shorts are off" in _tag_view("32/32", "Peter Millar navy pants")
    assert "trousers/shorts are off" in _tag_view("32", "Peter Millar lavender shorts")
    assert "trousers/shorts are off" in _tag_view("W34", "khaki chinos by Peter Millar")
    assert "trousers" not in _tag_view("16.5 32/33", "Light blue dress shirt", "Brioni")
    assert "trousers" not in _tag_view("32/32", "Peter Millar polo shirt")
    assert "trousers" not in _tag_view("L", "Peter Millar pants")


# --- #14 XL dress shirts from the photo summary ------------------------------

def test_xl_dress_shirt_from_the_photo_summary():
    def r(summary, size, title="Ermenegildo Zegna Camiseta"):
        return fast._ai_lone_tailoring_reason(summary, "other", {"title": title, "size": size}, "zegna")
    summary = "A navy blue pinstripe dress shirt from Ermenegildo Zegna"
    assert "XL dress shirt" in r(summary, "XL")
    assert "XL dress shirt" in r(summary, "", "Ermenegildo Zegna talla XL")
    assert r(summary, "L") is None
    assert "XL polo" in r("A navy polo shirt", "XL")
    assert r("A navy knit quarter-zip", "XL", "Zegna quarter zip") is None


# --- #18 FAST ping skips the stale, tiny-price scam shape --------------------

def _instant(tmp_path, age_m, price=6.86):
    lane = t._lane(tmp_path)
    listing = marketplaces.make_listing(
        "vinted", "vinted-zegna", "Polo Ermenegildo Zegna", price,
        "https://www.vinted.com/items/1", image_url="https://images.example/1.jpg",
        shipping=0, size="L",
    )
    result = {"listing": listing, "item_price": float(price), "category": "golf"}
    fast._vinted_brand_and_floor(result)
    lane._listed_age_m = {listing["itemId"]: age_m}
    with mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy:
        sent = lane._maybe_instant_alert(result, "golf")
    return sent, ntfy


def test_fast_ping_skips_a_day_old_listing_at_a_tiny_price(tmp_path):
    sent, ntfy = _instant(tmp_path, 0)
    assert sent and ntfy.called  # fresh: still pings
    (tmp_path / "stale").mkdir()
    sent, ntfy = _instant(tmp_path / "stale", fast.VINTED_SCAM_STALE_MINUTES + 2000)
    assert not sent and not ntfy.called
    # Stale but not tiny ($8 vs 15% of the $50 polo row = $7.50): still pings.
    (tmp_path / "pricier").mkdir()
    sent, _ntfy = _instant(tmp_path / "pricier", fast.VINTED_SCAM_STALE_MINUTES + 2000, 8)
    assert sent


# --- #22 public log: alerts print no title, reason or URL ---------------------

def _hash(item_id):
    return "#" + hashlib.sha1(item_id.encode()).hexdigest()[:8]


def _log_row(tmp_path, caplog, verdict, delivered=False):
    lane = t._lane(tmp_path)
    listing, result = t._apparel_listing_result("Secret Zegna polo", 9, "golf", "zegna")
    result.update(verdict=verdict, reason="owner wears 40-44", estimated_resale_value=60)
    with caplog.at_level("INFO", logger=fast.logger.name):
        lane._log_result(result, delivered=delivered)
    return listing, [r.getMessage() for r in caplog.records if r.name == fast.logger.name]


def test_alert_decision_lines_are_hashed(tmp_path, caplog):
    listing, lines = _log_row(tmp_path, caplog, "REVIEW", delivered=True)
    text = "\n".join(lines)
    assert f"vinted-fast decision: ALERTED $9.00 vinted-test-apparel {_hash(listing['itemId'])}" in lines
    assert "Secret" not in text and "40-44" not in text and "vinted.com" not in text
    # The private jsonl keeps the full row.
    assert "Secret Zegna polo" in (tmp_path / "lane.jsonl").read_text(encoding="utf-8")
    caplog.clear()
    (tmp_path / "o").mkdir()
    _listing, lines = _log_row(tmp_path / "o", caplog, "OFFER_ALERTED")
    assert "Secret" not in "\n".join(lines) and "vinted.com" not in "\n".join(lines)
    caplog.clear()
    (tmp_path / "r").mkdir()
    _listing, lines = _log_row(tmp_path / "r", caplog, "REJECTED")
    assert any("Secret Zegna polo | owner wears 40-44 | https://" in line for line in lines)


def test_instant_and_gift_lines_have_no_title(tmp_path, caplog, monkeypatch):
    with caplog.at_level("INFO", logger=fast.logger.name):
        sent, _ntfy = _instant(tmp_path, 0)
    assert sent
    line = next(r.getMessage() for r in caplog.records if "instant alert" in r.getMessage())
    assert line.startswith("vinted-fast instant alert: $6.86 Zegna #")
    assert "Polo" not in line
    caplog.clear()
    monkeypatch.setattr(engine, "NTFY_TOPIC", "test-topic")
    (tmp_path / "g").mkdir()
    lane = t._lane(tmp_path / "g")
    conn = engine.init_db(lane.seen_db_path)
    item = {**t._raw_item(9), "title": "Keenray Towel Warmer", "status": "Very good",
            "price": {"amount": "43"}, "total_item_price": {"amount": "45.85"}, "user": {"id": 5}}
    listing = marketplaces._vinted_item_to_listing(item)
    fast._set_listing_shipping(listing, 0.0)
    result = {"listing": listing, "item_price": 43.0, "category": "gift"}
    stats = {"_http_status": 200, "feedback_count": 20, "feedback_reputation": 1.0, "item_count": 30}
    with (
        caplog.at_level("INFO", logger=fast.logger.name),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(fast.requests, "post"),
    ):
        lane._gift_alert(conn, item, listing, result, "fp", 45.85)
    conn.close()
    text = "\n".join(r.getMessage() for r in caplog.records if r.name == fast.logger.name)
    assert f"vinted-fast gift alert: $43 {_hash(listing['itemId'])}" in text
    assert "Towel" not in text
