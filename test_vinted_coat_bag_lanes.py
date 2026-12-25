"""Owner 12-15: men's wool topcoat/overcoat and leather work-bag lanes, valued
by % below real used resale per brand (no flat dollar caps)."""
import json
import os
from unittest import mock

import ebay_deal_alert as engine
import vinted_fast as fast

LANES = {s["id"]: s for s in fast.VINTED_LANE_SEARCHES}
COAT, TOPCOAT = LANES["vinted-overcoat"], LANES["vinted-topcoat"]
BRIEFCASE = LANES["vinted-briefcase"]
TRUSTED = {"_http_status": 200, "feedback_count": 12.0, "feedback_reputation": 1.0,
           "item_count": 20.0, "given_item_count": 15.0}
NEW_SELLER = {"_http_status": 200, "feedback_count": 0.0, "feedback_reputation": 0.0,
              "item_count": 1.0, "given_item_count": 0.0}


def _item(title, price, brand, size=None, item_id="c1"):
    return {
        "id": item_id, "title": title, "price": {"amount": str(price)},
        "total_item_price": {"amount": str(price)},
        "url": f"https://www.vinted.com/items/{item_id}", "size_title": size,
        "user": {"id": 3_000_000_000, "login": "seller"},
        "photo": {"url": "https://images.example/main.jpg", "is_main": True}, "photos": [],
        "item_box": {"first_line": brand}, "status": "Very good",
    }


def _ai(resale):
    return {
        "damage_found": False, "weird_logo_found": False, "looks_good": True,
        "counterfeit_suspected": False, "counterfeit_reason": "",
        "summary": "Clean premium menswear item", "visible_brand_evidence": "maker label visible",
        "estimated_retail_price": resale * 4, "estimated_resale_value": resale,
        "price_confidence": "high", "liquidity": "fast",
    }


def _strong(lane, result, resale, tag, extra=None):
    result.update({
        "vinted_strong_checked": True,
        "vinted_strong_brand_label_visible_and_consistent": True,
        "vinted_strong_brand_label_reason": "clear maker label",
        "vinted_strong_counterfeit_indicators": False,
        "vinted_strong_condition_grade": "excellent", "vinted_strong_flaws_found": [],
        "vinted_strong_estimated_resale_value": float(resale),
        "vinted_strong_size_on_tag": tag,
        **(extra or {}),
    })
    fast._cap_to_price_table(result, "vinted_strong_estimated_resale_value",
                             result.get("vinted_ai_summary") or "")
    lane.strong_look_calls += 1
    lane.ai_calls += 1
    return {"estimated_resale_value": resale}


def _run(tmp_path, item, search, *, ai_resale, seller=TRUSTED, tag=None, strong=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    lane = fast.VintedFastLane(
        searches=[search], state_path=tmp_path / "state", seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl", main_seen_db_path=tmp_path / "main.db", schedule=[],
    )
    conn = engine.init_db(lane.seen_db_path)
    details = {"_http_status": 200, "description": "Worn a few times.",
               "seller_feedback_count": int(seller["feedback_count"]), "image_urls": []}
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-key"}),
        mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=details),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=dict(seller)),
        mock.patch.object(engine, "jev_vinted_score", return_value=0.9),
        mock.patch.object(engine, "check_photos_with_gemini", return_value=_ai(ai_resale)) as photo,
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value={
            "is_complete_item": True, "is_part_or_accessory": False, "reason": ""}),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(fast, "VINTED_FAST_MAX_AI_CALLS_PER_RUN", 40),
        mock.patch.object(lane, "_run_vinted_strong_vision",
                          side_effect=lambda merged, _stop: _strong(lane, merged, ai_resale, tag, strong)),
    ):
        lane._process_item(conn, None, item, search, None)
    conn.close()
    row = json.loads(lane.log_path.read_text(encoding="utf-8").splitlines()[-1])
    return send, photo, row


def _route(search, title, feed, brand, price=50):
    lane = fast.VintedFastLane(searches=fast.enabled_vinted_searches() + list(LANES.values()),
                               state_path="s", seen_db_path="d", log_path="l", schedule=[])
    return (lane._route(_item(title, price, brand), feed) or {}).get("id")


def test_loro_piana_cashmere_overcoat_52r_at_10_is_a_steal(tmp_path):
    item = _item("Loro Piana cashmere overcoat navy 52R", 10, "Loro Piana", size="52R")
    assert _route(COAT, item["title"], "overcoat", "Loro Piana", 10) == "vinted-overcoat"
    send, _photo, row = _run(tmp_path, item, COAT, ai_resale=300, tag="52R")
    send.assert_called_once()
    assert row["deal_rating"] == "Steal"
    assert row["estimated_resale_value"] >= 400  # genuine LP coat row, raised from the AI's 300


def test_brioni_overcoat_42l_at_75_alerts(tmp_path):
    item = _item("Brioni wool overcoat charcoal 42L", 75, "Brioni", size="42L")
    send, _photo, row = _run(tmp_path, item, COAT, ai_resale=600, tag="42L")
    send.assert_called_once()
    assert row["deal_rating"] in {"Steal", "Great Deal"}


def test_hugo_boss_topcoat_42r_at_60_is_not_a_steal(tmp_path):
    item = _item("Hugo Boss wool topcoat 42R", 60, "Hugo Boss", size="42R")
    assert _route(TOPCOAT, item["title"], "topcoat", "Hugo Boss", 60) == "vinted-topcoat"
    resale = fast._price_table_row({"listing": {"title": item["title"]}, "search_id": "vinted-topcoat"})[0]
    assert 75 <= resale <= 95
    # Not a resale steal, and under the 12-21 "super nice ones" floor.
    send, _photo, row = _run(tmp_path / "gap", item, TOPCOAT, ai_resale=250, tag="42R")
    send.assert_not_called()
    assert "under $745" in row["reason"]
    # Past the gap price the row still rules it out before any AI spend.
    item = _item("Hugo Boss wool topcoat 42R", 150, "Hugo Boss", size="42R")
    send, photo, row = _run(tmp_path / "dear", item, TOPCOAT, ai_resale=250, tag="42R")
    send.assert_not_called()
    photo.assert_not_called()


def test_48r_overcoat_rejected_for_size(tmp_path):
    for size, title in (("48R", "Brioni wool overcoat 48R"), ("M", "Brioni wool overcoat"),
                        ("XL", "Kiton cashmere overcoat"), ("50", "Canali wool overcoat")):
        item = _item(title, 75, title.split()[0], size=size)
        send, photo, row = _run(tmp_path / size, item, COAT, ai_resale=600)
        send.assert_not_called()
        photo.assert_not_called()
        assert "size" in row["reason"], row["reason"]


def test_letter_size_passes_only_with_42_or_52_in_the_title():
    for size, title, ok in (
        ("L", "Brioni wool overcoat 42R", True), ("XL", "Zegna cashmere overcoat EU 52", True),
        (None, "Kiton overcoat 52 long", True), ("42", "Kiton overcoat", True),
        ("42S", "Kiton overcoat", False), ("L", "Kiton overcoat size L", True),  # owner 12-21
        ("M", "Kiton overcoat", False),
    ):
        reason = fast._lane_reason({"title": title, "size": size}, COAT)
        assert (reason is None) is ok, (title, size, reason)


def test_tag_size_off_42_52_vetoes_a_coat(tmp_path):
    item = _item("Brioni wool overcoat 42R", 75, "Brioni", size="42R")
    send, _photo, row = _run(tmp_path, item, COAT, ai_resale=600, tag="50R")
    send.assert_not_called()
    assert "tag size" in row["reason"]


def test_puffer_and_nylon_trench_are_not_this_lane():
    for title in ("Moncler puffer overcoat 42R", "Burberry nylon trench overcoat 52",
                  "Prada down parka overcoat 42", "Burberry trench overcoat 42R",
                  "Canali quilted topcoat 52R", "Zegna rain overcoat 42R"):
        assert fast._lane_reason({"title": title, "size": None}, COAT), title
    assert fast._lane_reason({"title": "Burberry wool trench overcoat 42R", "size": None}, COAT) is None


def test_lone_blazer_still_blocked_but_overcoats_are_not_blazers():
    shape = fast._menswear_shape_reason
    assert "lone blazer" in shape({"title": "Ermenegildo Zegna wool blazer 42R"}, "zegna", "outerwear")
    assert "lone blazer" in shape({"title": "Zegna double breasted jacket 42R"}, "zegna", "outerwear")
    assert shape({"title": "Zegna double breasted cashmere overcoat 42R"}, "zegna", "outerwear") is None
    assert fast._lane_reason({"title": "Kiton sport coat overcoat 42R", "size": None}, COAT)


def test_bottega_intrecciato_leather_briefcase_at_20_alerts(tmp_path):
    item = _item("Bottega Veneta intrecciato leather briefcase dark brown", 20, "Bottega Veneta")
    assert _route(BRIEFCASE, item["title"], "briefcase", "Bottega Veneta", 20) == "vinted-briefcase"
    send, _photo, row = _run(tmp_path, item, BRIEFCASE, ai_resale=500)
    send.assert_called_once()
    assert row["deal_rating"] == "Steal"


def test_nylon_tumi_briefcase_and_backpacks_skipped(tmp_path):
    for n, (title, brand) in enumerate((
        ("Tumi Alpha ballistic nylon briefcase", "Tumi"),
        ("Tumi nylon briefcase black", "Tumi"),
        ("Saddleback leather backpack briefcase", "Saddleback Leather"),
        ("Gucci leather tote briefcase", "Gucci"),
        ("Goyard canvas briefcase", "Goyard"),  # coated canvas, no row (values.md 12-15)
        ("Gucci GG Supreme briefcase", "Gucci"),  # no leather in the title
    )):
        item = _item(title, 40, brand, item_id=f"b{n}")
        send, photo, row = _run(tmp_path / str(n), item, BRIEFCASE, ai_resale=300)
        send.assert_not_called()
        photo.assert_not_called()
        assert "work-bag lane" in row["reason"], row["reason"]


def test_zero_review_louis_vuitton_briefcase_blocked(tmp_path):
    item = _item("Louis Vuitton Taiga leather briefcase", 60, "Louis Vuitton")
    send, photo, row = _run(tmp_path, item, BRIEFCASE, ai_resale=600, seller=NEW_SELLER)
    send.assert_not_called()
    assert "seller" in row["reason"] and ("0 reviews" in row["reason"] or "not proven" in row["reason"])
    # The same seller selling a non-faked house's bag is only a note (menswear rule).
    item = _item("Saddleback leather briefcase dark brown", 30, "Saddleback Leather", item_id="sb")
    send, _photo, row = _run(tmp_path / "sb", item, BRIEFCASE, ai_resale=300, seller=NEW_SELLER)
    send.assert_called_once()


def test_feeds_have_no_flat_cap_but_no_coat_past_250_pings(tmp_path):
    """Owner 12-15: no flat caps on the feeds. Owner 12-21: "go 250", so a coat stops there."""
    for search in LANES.values():
        assert "max_price" not in search
    for feed in fast.VINTED_TEXT_FEEDS:
        if feed["query"] in {"overcoat", "topcoat", "briefcase", "messenger bag"}:
            assert feed.get("max_price") is None
    item = _item("Kiton cashmere overcoat 52L", 400, "Kiton", size="52L")
    with mock.patch.dict(fast.VINTED_PRICE_TABLE, {("kiton", "overcoat"): (2000, 9000)}):
        send, _photo, row = _run(tmp_path, item, COAT, ai_resale=1500, tag="52L")
    send.assert_not_called()
    assert "over $250 all-in" in row["reason"]


def test_one_new_feed_joins_the_rotation_without_changing_rate_or_hermes_weight():
    feeds = {f["query"]: f for f in fast.VINTED_TEXT_FEEDS}
    assert feeds["briefcase"]["max_price"] is None and not feeds["briefcase"].get("background")
    # Owner 12-21: coats and work bags ahead of Peter Millar, same total turns.
    assert int(feeds["briefcase"].get("slots", 1)) == 5  # 12-21: turns freed by the bigger brand search
    assert feeds["topcoat"]["max_price"] is None and "messenger bag" not in feeds
    assert sum(int(f.get("slots", 1)) for f in feeds.values() if not f.get("background")) == 62  # + 1 shared
    assert int(feeds["hermes tie"].get("slots", 1)) == 1 and feeds["hermes tie"]["max_price"] == 40
    assert fast.engine._CONFIG["VINTED_FAST_POLL_SECONDS"] == 1.0
    assert fast.VINTED_BRAND_SLOTS_PER_TEXT == 1


def test_coats_reach_the_lane_from_the_house_and_brand_feeds():
    title = "Loro Piana cashmere overcoat navy 52R"
    assert _route(COAT, title, "loro piana", "Loro Piana") == "vinted-overcoat"
    assert _route(COAT, title, None, "Loro Piana") == "vinted-overcoat"  # brand feed
    assert _route(COAT, "Kiton topcoat 42L", "kiton", "Kiton") == "vinted-topcoat"
    assert _route(BRIEFCASE, "Hermes leather messenger bag", "briefcase", "Hermes") == "vinted-messenger-bag"
    # No lane row: the old routing stands (Peter Millar has no coat row).
    assert _route(COAT, "Peter Millar overcoat", "peter millar", "Peter Millar") != "vinted-overcoat"
    assert _route(COAT, "Loro Piana overcoat women's 42", "loro piana", "Loro Piana") != "vinted-overcoat"


# Round 2 (review 12-15).
def test_fake_or_trim_leather_is_not_a_leather_bag():
    for title in ("Gucci faux leather briefcase", "Gucci vegan leather messenger bag",
                  "Burberry PU leather briefcase", "Tumi leather trim briefcase",
                  "Prada nylon briefcase with leather accents", "Coach bonded leather briefcase",
                  "Gucci synthetic leather-look briefcase"):
        assert fast._lane_reason({"title": title, "size": None}, BRIEFCASE), title
    assert fast._lane_reason({"title": "Gucci leather briefcase", "size": None}, BRIEFCASE) is None


def test_new_lane_houses_do_not_steal_old_rows():
    for title, before in (
        ("Loro Piana cashmere sweater Burberry style", ("loro piana", "cashmere")),
        ("Zegna cashmere sweater mulberry", ("zegna", "cashmere")),
        ("Kiton cashmere sweater Armani style", ("kiton", "cashmere")),
        ("Canali cashmere sweater like Prada", ("canali", "cashmere")),
    ):
        assert fast._price_table_brand(title) == before[0], title
        assert fast._price_table_row({"listing": {"title": title}}) == fast.VINTED_PRICE_TABLE[before], title


def test_other_makers_coat_in_mill_cloth_gets_the_cloth_row_not_the_house_row():
    row = lambda t: fast._price_table_row({"listing": {"title": t}, "search_id": "vinted-overcoat"})
    for title in ("Jos A Bank Loro Piana wool overcoat 42R", "Overcoat in Loro Piana fabric 42R",
                  "Overcoat by Loro Piana for Neiman Marcus 42R",
                  "Neiman Marcus Loro Piana 100% Cashmere Overcoat Mens 42 L Black Double Breasted Long"):
        assert row(title) == fast.VINTED_PRICE_TABLE[("loro piana cloth", "overcoat")] == (170, 1500), title
    # No Zegna-cloth data in values.md: no row, and Paul Smith is not a top maker (12-21).
    for title in ("Paul Smith Zegna cloth wool overcoat 42R", "Cappotto tessuto Zegna overcoat 52"):
        assert fast._lane_reason({"title": title, "size": None, "price": {"value": 50}}, COAT), title
        assert row(title) is None, title
    for title in ("Loro Piana cashmere overcoat 52R", "Vintage Loro Piana camel overcoat 42L"):
        assert row(title) == (400, 5000), title
    assert row("Ermenegildo Zegna wool overcoat 42R") == fast.VINTED_PRICE_TABLE[("zegna", "overcoat")]
    assert row("Brioni overcoat Loro Piana cashmere 42R") == fast.VINTED_PRICE_TABLE[("brioni", "overcoat")]


def test_neiman_lp_cloth_overcoat_alerts_on_the_cloth_row(tmp_path):
    title = "Neiman Marcus Loro Piana 100% Cashmere Overcoat Mens 42 L Black Double Breasted Long"
    assert _route(COAT, title, "loro piana", "Neiman Marcus") == "vinted-overcoat"
    item = _item(title, 25, "Neiman Marcus", size="42L")
    send, _photo, row = _run(tmp_path, item, COAT, ai_resale=200, tag="42L", strong={
        "vinted_strong_label_other_brand": True,
        "vinted_strong_brand_label_visible_and_consistent": False,
        "vinted_strong_brand_label_reason": "Neiman Marcus label, Loro Piana cloth tag"})
    send.assert_called_once()
    assert row["estimated_resale_value"] == 170


def test_overcoat_title_never_hits_the_lone_tailoring_rule():
    title = "Neiman Marcus Loro Piana 100% Cashmere Overcoat Mens 42 L Black Double Breasted Long"
    listing = {"title": title, "size": "42 L"}
    assert fast._menswear_shape_reason(listing, "loro piana", "other") is None
    assert fast._menswear_shape_reason(listing, "loro piana", "outerwear") is None
    summary = "Black double-breasted tailored cashmere coat, sport coat styling, no trousers"
    assert fast._ai_lone_tailoring_reason(summary, "outerwear", listing, coat_lane=True) is None
    # Off the lane (round 4), the photos must also say overcoat/topcoat.
    assert fast._ai_lone_tailoring_reason(summary, "outerwear", listing)
    assert fast._ai_lone_tailoring_reason("Black double-breasted overcoat", "outerwear", listing) is None
    assert fast._ai_lone_tailoring_reason(summary, "other", {"title": "Zegna wool jacket 42R"})
    lane = fast.VintedFastLane(searches=[COAT], state_path="s", seen_db_path="d", log_path="l", schedule=[])
    veto = lane._strong_look_veto_reason({
        "listing": listing, "search_id": "vinted-overcoat", "vinted_strong_checked": True,
        "vinted_strong_counterfeit_indicators": False, "vinted_strong_lone_tailoring": True,
        "vinted_strong_brand_label_visible_and_consistent": True})
    assert "lone blazer" not in str(veto)


def test_allen_edmonds_bags_die_as_no_bag_row_not_shoe_size(tmp_path):
    for n, title in enumerate(("Allen Edmonds leather briefcase", "Allen Edmonds Allen Edmond's messenger bag")):
        target = _route(BRIEFCASE, title, "allen edmonds", "Allen Edmonds", 80)
        assert target in {"vinted-briefcase", "vinted-messenger-bag"}, title
        item = _item(title, 80, "Allen Edmonds", item_id=f"ae{n}")
        send, photo, row = _run(tmp_path / str(n), item, LANES[target], ai_resale=200)
        send.assert_not_called()
        photo.assert_not_called()
        # Round 3: AE bags have a row (values.md n=11 median 150), so an $80 bag dies on price.
        # The messenger title never says leather: the lane's leather-only gate, still readable.
        expect = "price table:" if "leather" in title else "work-bag lane: not a leather"
        assert row["reason"].startswith(expect), row["reason"]
    title = "Fossil leather briefcase"
    target = _route(BRIEFCASE, title, "allen edmonds", "Fossil", 80)
    assert target == "vinted-briefcase"
    assert fast._lane_reason({"title": title}, LANES[target]) == (
        "work-bag lane: no resale row for this brand (luxury houses only)")


def test_armani_exchange_and_jeans_get_no_armani_row():
    for title in ("Armani Exchange wool overcoat 42R", "A|X Armani Exchange overcoat 42R",
                  "Armani Jeans wool overcoat 42R"):
        assert fast._lane_reason({"title": title, "size": None}, COAT), title
    # values.md 12-15: the Armani row is all lines with "armani", Emporio included.
    for title in ("Giorgio Armani cashmere overcoat 52R", "Emporio Armani wool overcoat 52R"):
        assert fast._lane_reason({"title": title, "size": None}, COAT) is None, title


def test_unread_label_drops_the_provisional_raise(tmp_path):
    # The first look's raise to the row stands only if the strong look reads a label.
    item = _item("Prada Saffiano leather briefcase", 40, "Prada", item_id="pr")
    lane = fast.VintedFastLane(searches=[BRIEFCASE], state_path=tmp_path / "s",
                               seen_db_path=tmp_path / "d", log_path=tmp_path / "l", schedule=[])
    listing = fast.marketplaces._vinted_item_to_listing(item)
    base = {"listing": listing, "search_id": "vinted-briefcase", "category": "leather-goods",
            "item_price": 40.0, "vinted_expected_paid": 51.0, "estimated_resale_value": 331.0,
            "vinted_ai_raw_resale": 100.0, "vinted_strong_checked": True,
            "vinted_strong_counterfeit_indicators": False, "vinted_strong_condition_grade": "excellent",
            "vinted_strong_estimated_resale_value": 120.0}
    unread = dict(base, vinted_strong_brand_label_visible_and_consistent=False)
    assert "exceeds" in (lane._strong_look_veto_reason(unread) or "")
    read = dict(base, vinted_strong_brand_label_visible_and_consistent=True,
                vinted_strong_estimated_resale_value=331.0)
    assert lane._strong_look_veto_reason(read) is None


def test_nits_button_down_poly_lining_percent_sizes_and_more_exclusions():
    ok = fast._lane_reason
    assert ok({"title": "Brioni cashmere overcoat button down collar 42R", "size": None}, COAT) is None
    assert ok({"title": "Burberry wool overcoat 42R 20% polyester", "size": None}, COAT) is None
    assert ok({"title": "Zegna wool overcoat 52% wool", "size": None}, COAT)
    assert ok({"title": "Prada down overcoat 42R", "size": None}, COAT)
    m = fast.marketplaces
    for search, title in ((BRIEFCASE, "Gucci leather briefcase for her"),
                          (COAT, "Burberry wool overcoat boys 42"), (COAT, "Damen Burberry overcoat 42"),
                          (BRIEFCASE, "Prada leather briefcase womans")):
        assert m.title_matches_exclusion(title, m.split_query_exclusions(search["query"])[1]), title


def test_overcoat_feed_added_owner_12_15():
    feeds = {f["query"]: f for f in fast.VINTED_TEXT_FEEDS}
    assert feeds["overcoat"]["max_price"] is None and int(feeds["overcoat"].get("slots", 1)) == 6
    assert int(feeds["peter millar"]["slots"]) == 1


# ---- Round 3 (12-15): values.md "under-recognized" rows and the silent Good band.

def test_round3_under_recognized_rows():
    row = lambda t, sid="vinted-briefcase": fast._price_table_row({"listing": {"title": t}, "search_id": sid})
    t = fast.VINTED_PRICE_TABLE
    assert row("Swaine Adeney Brigg bridle leather briefcase") == t[("swaine adeney brigg", "bag")] == (696, 3500)
    assert row("Vintage Coach leather briefcase made in New York") == t[("coach nyc", "bag")]
    assert row("Vintage Coach Metropolitan leather briefcase") == t[("coach nyc", "bag")]
    assert row("Coach leather briefcase") is None  # modern Coach: no row
    assert row("Hartmann belting leather briefcase") == t[("hartmann belting", "bag")] == (85, 800)
    assert row("Hartmann leather briefcase") is None  # nylon-trim/modern Hartmann: no row
    assert row("Allen Edmonds leather briefcase") == t[("allen edmonds", "bag")] == (139, 400)
    coat = lambda title: row(title, "vinted-overcoat")
    assert coat('Saks Fifth Avenue "Colombo" cashmere overcoat 42R') == t[("colombo cloth", "overcoat")] == (120, 2500)
    assert coat("Piacenza 1733 cashmere overcoat 52R") == t[("piacenza cloth", "overcoat")] == (180, 3000)
    assert coat("Canali overcoat Piacenza cashmere 52R") == t[("canali", "overcoat")]  # the house row wins
    # 12-14 log: a house with no coat row (Brooks Brothers) selling LP Storm cloth.
    assert coat("Brooks Brothers Loro Piana BrooksStorm Wool Overcoat Mens 42R") == t[("loro piana cloth", "overcoat")]
    for skipped in ("Agnona cashmere overcoat 42R", "Schlesinger leather briefcase"):
        assert row(skipped, "vinted-overcoat" if "coat" in skipped else "vinted-briefcase") is None


def test_colombo_cloth_overcoat_is_not_vetoed_for_the_store_label(tmp_path):
    title = 'Saks Fifth Avenue "Colombo" cashmere overcoat 42R'
    item = _item(title, 15, "Saks Fifth Avenue", size="42R")
    send, _photo, row = _run(tmp_path, item, COAT, ai_resale=150, tag="42R", strong={
        "vinted_strong_label_other_brand": True,
        "vinted_strong_brand_label_reason": "Saks Fifth Avenue label, Colombo cloth tag"})
    send.assert_called_once()
    assert row["estimated_resale_value"] == 120


def test_good_band_top_house_is_logged_not_pinged(tmp_path):
    # Coats left this band 12-21: past $250 they are skipped, under it a top house pings.
    # Hermes bag row 691: ~63% all-in is still the band. $400, was $280: since 12-25 a $168
    # offer on that one clears every bar and pings; $240 on this one does not.
    item = _item("Hermes leather briefcase", 400, "Hermes", item_id="c2")
    send, photo, row = _run(tmp_path / "b", item, BRIEFCASE, ai_resale=691)
    send.assert_not_called()
    assert row["verdict"] == "REJECTED" and row["lane_good_band"] is True, row["reason"]
    assert row["lane_row_value"] == 691
    # Not a band house: same miss, no band field.
    item = _item("Isaia wool overcoat 52R", 150, "Isaia", size="52R", item_id="c3")
    send, photo, row = _run(tmp_path / "c", item, COAT, ai_resale=303, tag="52R")
    send.assert_not_called()
    assert "lane_good_band" not in row


def test_good_band_needs_a_top_house_and_70_pct():
    base = {"search_id": "vinted-overcoat", "vinted_expected_paid": 300.0}
    band = lambda title, paid=300.0: fast._lane_good_band_row({**base, "vinted_expected_paid": paid,
                                                               "listing": {"title": title}})
    assert band("Kiton cashmere overcoat 52R") == 716
    assert band("Kiton cashmere overcoat 52R", 520) is None  # over 70%
    assert band("Isaia cashmere overcoat 52R", 150) is None  # not a band house
    assert fast._lane_good_band_row({"search_id": "vinted-kiton", "vinted_expected_paid": 50,
                                     "listing": {"title": "Kiton cashmere sweater"}}) is None
    assert fast._lane_good_band_row({"search_id": "vinted-briefcase", "vinted_expected_paid": 300,
                                     "listing": {"title": "Hermes leather briefcase"}}) == 691


# ---- Round 4 (12-15): independent review fixes.

def test_two_word_top_coat_routes_to_the_lane_and_old_lp_gate_stays_on():
    for title in ("Jos A Bank Loro Piana cashmere top coat 42R", "Saks Loro Piana wool over coat 42R"):
        # The old Loro Piana search (category "other") keeps the other-maker fabric gate.
        assert fast._menswear_shape_reason({"title": title}, "loro piana", "other") == (
            "another maker using Loro Piana/Zegna fabric, not the house itself"), title
        assert _route(COAT, title, "loro piana", "Loro Piana", 12) in {"vinted-overcoat", "vinted-topcoat"}, title
    assert _route(COAT, "Burberry wool top coat 42R", "burberry", "Burberry") in {"vinted-overcoat", "vinted-topcoat"}
    lane = fast.VintedFastLane(searches=[TOPCOAT], state_path="s", seen_db_path="d", log_path="l", schedule=[])
    item = _item("Burberry wool top coat 42R", 20, "Burberry", size="42R")
    conn = engine.init_db(":memory:")
    with mock.patch.object(engine, "fetch_vinted_item_page_details", return_value={"_http_status": 200}):
        out = lane._cheap_result(conn, None, item, TOPCOAT)
    assert "not relevant" not in str(out), out


def test_coat_size_gate_rejects_us_52_and_eu_42_or_62():
    trussini = "Trussini linea classico loro piana superfine wool overcoat mens 52r / EU 62 navy"
    for size in (None, "52R", "XL"):
        assert "size" in str(fast._lane_reason({"title": trussini, "size": size}, COAT)), size
    for title in ("Ralph Lauren wool overcoat US 52R big and tall", "Canali wool overcoat IT 62 US 52R",
                  "Brioni cashmere overcoat EU 42", "Brioni cashmere overcoat 42R big & tall"):
        assert "size" in str(fast._lane_reason({"title": title, "size": None}, COAT)), title
    for title in ("Brioni cashmere overcoat 42R", "Brioni cashmere overcoat EU 52 long",
                  "Brioni cashmere overcoat US 42 / EU 52", "Brioni cashmere overcoat 52L"):
        assert fast._lane_reason({"title": title, "size": None}, COAT) is None, title
    assert fast._lane_reason({"title": "Brioni cashmere overcoat", "size": "EU 42"}, COAT)


def test_plain_ralph_lauren_and_armani_exchange_spellings_get_no_row():
    row = lambda t: fast._price_table_row({"listing": {"title": t}, "search_id": "vinted-overcoat"})
    for title in ("Ralph Lauren wool overcoat 42R", "Lauren Ralph Lauren wool overcoat 42R",
                  "Polo wool overcoat 42R", "Chaps wool overcoat 42R",
                  "Armani-Exchange wool overcoat 42R", "A|X Armani Exchange overcoat by Giorgio Armani 42R",
                  "Armani Jeans wool overcoat 42R"):
        assert row(title) is None or fast._lane_reason({"title": title, "size": None}, COAT), title
    assert row("Polo Ralph Lauren wool overcoat 42R") == fast.VINTED_PRICE_TABLE[("ralph lauren", "overcoat")]
    assert row("Emporio Armani wool overcoat 42R") == fast.VINTED_PRICE_TABLE[("armani", "overcoat")]


def test_review_risks_coach_lone_blazer_pass_list_and_exclusions():
    row = lambda t: fast._price_table_row({"listing": {"title": t}, "search_id": "vinted-briefcase"})
    assert row("Coach New York leather messenger bag") is None  # modern Coach branding
    assert row("Coach leather briefcase made in New York") == fast.VINTED_PRICE_TABLE[("coach nyc", "bag")]
    # Lone-blazer photo skip needs the summary to agree it is a coat.
    title = {"title": "Zegna wool top coat 42R"}
    assert fast._ai_lone_tailoring_reason("Navy sport coat, blazer, no trousers", "outerwear", title)
    assert fast._ai_lone_tailoring_reason("Navy double-breasted overcoat, blazer styling", "outerwear", title) is None
    # The engine pass list dies on the title, before an item-page request.
    assert fast._lane_reason({"title": "Calvin Klein Loro Piana wool overcoat 42R", "size": None}, COAT)
    for word in ("-woman", "-junior", "-youth", "-toddler"):
        assert all(word in s["query"].split() for s in LANES.values()), word
