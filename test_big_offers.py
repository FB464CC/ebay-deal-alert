"""12-25: offer pings for watches and dearer pieces. "Offers are worth it on watches and
higher-priced things, not on cheap shirts." The bot only suggests; he sends every offer."""
import json
import os
import time
from unittest import mock

import pytest

import ebay_deal_alert as engine
import test_vinted_coat_bag_lanes as lanes
import test_vinted_fast as old
import test_watch_lane as watch
import vinted_fast as fast

PRX = "Tissot PRX Powermatic 80 automatic"  # sells for ~$450: $200 is ~$228 all-in, $120 is ~$137


@pytest.fixture(autouse=True)
def _live_limits(monkeypatch, _older_price_limits):
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", float(watch.CONFIG["VINTED_MAX_ALL_IN"]))
    monkeypatch.setattr(fast, "VINTED_GAP_COAT_MAX_SOLD_SHARE",
                        float(watch.CONFIG["VINTED_GAP_COAT_MAX_SOLD_SHARE"]))


def _run(tmp_path, title=PRX, price=200, *, brand="", reviews=12, rating=0.98, closet=(), top="Men",
         description="Worn a few times, keeps time.", ai=None, part=False, lane=None, item_id="9001",
         page_reviews=True):
    """One brand-feed row end to end; only the network and the AI are faked."""
    lane = lane or watch._lane(tmp_path)
    item = watch._item(title, price, brand or title.split()[0], item_id, user_id=1_000_000_000 + int(item_id))
    search = lane._route(item, None)
    details = {"_http_status": 200, "description": description, "catalog_path": [top, "Accessories", "Watches"],
               "image_urls": [], "shipping_price": 0}
    if page_reviews:
        details["seller_feedback_count"] = reviews
    stats = {"_http_status": 200, "feedback_count": float(reviews), "feedback_reputation": rating if reviews else 0.0,
             "item_count": 3.0, "given_item_count": float(reviews), "closet": list(closet), "closet_brands": {}}
    conn = engine.init_db(lane.seen_db_path)
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-key"}),
        mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=details) as page,
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats) as member,
        mock.patch.object(engine, "jev_vinted_score", return_value=0.9),
        mock.patch.object(engine, "check_photos_with_gemini", return_value={**watch.AI, **(ai or {})}) as photo,
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value={
            "is_complete_item": not part, "is_part_or_accessory": part, "reason": ""}),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(lane, "_ntfy") as ntfy,
        mock.patch.object(fast, "VINTED_FAST_MAX_AI_CALLS_PER_RUN", 40),
    ):
        lane._process_item(conn, None, item, search, None)
    conn.close()
    row = json.loads(lane.log_path.read_text(encoding="utf-8").splitlines()[-1])
    return {"offer": ntfy.call_args.args if ntfy.called else None, "alert": send.called, "page": page.called,
            "member": member.called, "photo": photo.called, "row": row, "reason": row["reason"] or "", "lane": lane,
            "search": search["id"], "item": item}


# --- watches ---------------------------------------------------------------

def test_a_watch_that_a_40_percent_lower_offer_makes_a_steal_pings_as_an_offer(tmp_path):
    out = _run(tmp_path)
    title, body, priority, icon = out["offer"][:4]
    assert title.startswith("Offer $120 Tissot") and not out["alert"]
    assert "Listed at $200. Offer $120, take up to $146\nPay ~$137 · " in body and "~$450 used" in body
    assert "seller 4.9/5 (12 reviews)" in body
    assert (priority, icon) == ("2", "moneybag")  # quiet, like every offer; never a FAST ping
    assert out["row"]["verdict"] == "OFFER_ALERTED" and out["reason"].startswith("watch can't be a steal")


@pytest.mark.parametrize(("kw", "photo"), [
    (dict(reviews=0), False), (dict(reviews=4), False),
    (dict(reviews=0, page_reviews=False), False), (dict(reviews=4, page_reviews=False), False),
    (dict(reviews=12, rating=0.88), False),
    (dict(reviews=0, page_reviews=False, closet=[("7", "Hamilton Khaki Field Expedition")]), False),
    (dict(title="Tissot Seastar watch", brand="Tissot", price=140), False),  # over half of $138 even at $84
    (dict(title="Seiko Presage Cocktail Time", price=185), False),  # $120 all-in: under half of $300, over 37%
    (dict(title="Seiko 5 automatic watch", price=45), False),  # a steal at $27, but too cheap to haggle over
    (dict(title=PRX + " gold tone"), False), (dict(top="Women"), False),
    (dict(description="Message me on WhatsApp"), False),
    (dict(ai={"counterfeit_suspected": True}), True), (dict(ai={"counterfeit_suspected": None}), True),
    (dict(ai={"damage_found": True}), True), (dict(ai={"brand_mismatch": True}), True),
    (dict(ai={"summary": "Two-tone steel and gold bracelet"}), True),
    (dict(ai={"estimated_resale_value": 200}), True), (dict(ai={"price_confidence": "low"}), True),
    (dict(part=True), True),
])
def test_no_offer_when_any_watch_rule_says_no(tmp_path, kw, photo):
    out = _run(tmp_path, **kw)
    assert out["offer"] is None and not out["alert"], out["offer"]
    assert out["photo"] is photo  # a watch no offer can save costs no photo check
    if "WhatsApp" not in str(kw) and "gold tone" not in str(kw) and "Women" not in str(kw):
        assert out["reason"].startswith("watch can't be a steal")


def test_a_seller_the_page_already_shows_is_new_costs_no_member_page(tmp_path):
    assert not _run(tmp_path / "a", reviews=4)["member"]
    assert _run(tmp_path / "b", reviews=4, page_reviews=False)["member"]


def test_the_list_price_is_what_the_fake_price_floor_sees(tmp_path):
    # $85 list is over the $80 floor; the $51 offer is not, and must not be read as a fake.
    copy = dict(brand="Hamilton", description="Near mint, keeps time.")
    out = _run(tmp_path / "a", "Hamilton Khaki Field Watch", 125, **copy)
    assert out["offer"][0].startswith("Offer $75 Hamilton")
    assert fast._cheap_watch_reason({}, {"title": "Near mint", "price": {"value": 75}}, 80)


@pytest.mark.parametrize("reviews", [0, 12])
def test_an_offer_trusts_no_seller_at_a_flooded_price(tmp_path, reviews):
    lane = watch._lane(tmp_path)
    for n, other in enumerate(("Tissot PRX quartz blue", "Tissot PRX quartz steel")):
        first = _run(tmp_path, other, 200, reviews=0, lane=lane, item_id=str(9001 + n))
        assert first["offer"] is None and "over half" in first["reason"]  # stopped on price, still counted
    out = _run(tmp_path, reviews=reviews, lane=lane, item_id="9003")
    assert out["offer"] is None and not out["photo"]
    if reviews:
        assert "no offer: 3 sellers listed tissot watches at exactly $200" in out["reason"]


def test_a_watch_checked_for_an_offer_still_counts_toward_the_flood(tmp_path):
    lane = watch._lane(tmp_path)
    for n, title in enumerate((PRX, "Tissot PRX Powermatic steel")):
        _run(tmp_path, title, 200, lane=lane, item_id=str(9001 + n))
    assert "3 sellers" in _run(tmp_path, "Tissot PRX Powermatic", 200, lane=lane, item_id="9003")["reason"]


def test_a_plain_seiko_checked_for_an_offer_stays_out_of_the_flood(tmp_path):
    lane = watch._lane(tmp_path)
    out = _run(tmp_path, "Seiko chronograph watch steel", 75, lane=lane)
    assert out["search"] == "vinted-seiko-other" and out["offer"][0].startswith("Offer $45")
    conn = engine.init_db(lane.seen_db_path)
    assert not conn.execute("SELECT COUNT(*) FROM watch_price_seen").fetchone()[0]
    conn.close()


def test_a_watch_already_a_steal_at_list_gets_the_ordinary_alert(tmp_path):
    out = _run(tmp_path, "Seiko Prospex diver 200m", 85)
    assert out["alert"] and out["offer"] is None


def test_a_watch_under_half_but_over_the_100_dollar_limit_is_an_offer_too(tmp_path):
    out = _run(tmp_path, "Tissot PRX Powermatic 80", 180, brand="Tissot")  # 46% of $450; $108 is 27%
    assert "over his $100 limit" in out["reason"] and out["offer"][0].startswith("Offer $108")
    assert not _run(tmp_path / "new", "Tissot PRX Powermatic 80", 180, brand="Tissot", reviews=4)["offer"]


@pytest.mark.parametrize(("title", "price"), watch.RING)
def test_the_ring_never_gets_an_offer(tmp_path, title, price):
    brand = title.replace("Men’s ", "").split()[0].title()
    for page_reviews in (True, False):
        out = _run(tmp_path / str(page_reviews), title, price, brand=brand, reviews=0, page_reviews=page_reviews)
        assert out["offer"] is None


def test_the_counter_price_is_the_highest_that_clears_every_watch_bar(tmp_path):
    result = {"item_price": 200.0, "search_id": "vinted-tissot-prx", "category": "watches",
              "listing": {"title": PRX, "vinted_shipping": 0.0}, "estimated_resale_value": 450.0,
              "price_confidence": "high", "vinted_photo_ai_checked": True, "counterfeit_suspected": False,
              "damage_found": False, "watch_brand_mismatch": False}
    top = watch._lane(tmp_path)._counter_ceiling(result, "watches")
    bar = lambda dollars: fast._watch_offer_bar_reason(fast._offer_view(result, dollars / 200), "watches")
    assert top == 146 and bar(top) is None and "over his $100 limit" in bar(top + 1)


def test_offers_share_the_daily_cap(tmp_path):
    lane = watch._lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    fast._offer_slot_open(conn, "Steal")
    for n in range(fast.VINTED_OFFER_DAILY_CAP):
        conn.execute("INSERT INTO offer_alerts VALUES (?, ?, 'offer')", (str(n), time.time()))
    conn.commit()
    conn.close()
    assert _run(tmp_path, lane=lane)["offer"] is None


def test_a_new_maker_opens_its_page_only_when_an_offer_could_work(tmp_path):
    out = _run(tmp_path / "a", "Citizen chronograph watch steel", 70, brand="Citizen")
    assert out["page"] and out["offer"][0].startswith("Offer $42 Citizen")
    out = _run(tmp_path / "b", watch.CITIZEN, 85, brand="Citizen")  # $51 is still over half of $85
    assert not out["page"] and "over half" in out["reason"]


def test_a_watch_with_no_offer_is_remembered_until_its_price_falls(tmp_path):
    out = _run(tmp_path, ai={"estimated_resale_value": 200})
    lane, item = out["lane"], out["item"]
    assert out["photo"] and out["reason"].startswith("watch can't be a steal")
    conn = engine.init_db(lane.seen_db_path)
    with mock.patch.object(engine, "fetch_vinted_item_page_details") as page:
        lane._process_item(conn, None, item, watch.SEARCHES[out["search"]], None)
        page.assert_not_called()
        feed = {"id": "feed-brands"}
        lane._route = lambda *_a: watch.SEARCHES[out["search"]]
        assert lane._second_looks(conn, [item], [], feed, "brands") == []
        cheaper = {**item, "price": {"amount": "190"}}  # under the 15% that reopens any row
        assert lane._second_looks(conn, [cheaper], [], feed, "brands") == [cheaper]
    conn.close()


def test_what_the_photo_check_found_stands_after_a_small_price_cut(tmp_path):
    for n, ai in enumerate(({"damage_found": True}, {"counterfeit_suspected": True})):
        out = _run(tmp_path / str(n), ai=ai)
        assert "; no offer: " in out["reason"] and not out["lane"]._skipped


def test_the_watch_switch(tmp_path, monkeypatch):
    assert fast.VINTED_WATCH_OFFER_MIN_LIST == watch.CONFIG["VINTED_WATCH_OFFER_MIN_LIST"] == 50
    monkeypatch.setattr(fast, "VINTED_WATCH_OFFER_MIN_LIST", 0.0)
    out = _run(tmp_path)
    assert out["offer"] is None and not out["photo"]
    assert _run(tmp_path / "b", "Tissot PRX Powermatic 80", 180, brand="Tissot")["offer"] is None


@pytest.mark.parametrize(("title", "brand", "price"), [
    ("Seiko 5 Sports Automatic Diver Watch SRPD65K2", "Seiko", 195),  # sells for ~$196
    ("Vintage Automatic Seiko 5 Diver", "Seiko", 205), ("Seiko Divers Watch", "Seiko", 200),
    ("Seiko 7T62 chronograph diver 200m", "Seiko", 200), ("Vintage Wittnauer Longines", "Longines", 125),
    ("Seiko automatic 7S26A diver 200m", "Seiko", 200),  # ~$137 at $120: over $100 and 37% of ~$280
    ("Seiko automatic diver 200m", "Seiko", 145),  # ~$99 at $87: over half of ~$196
])
def test_an_offer_does_not_count_on_the_dearest_version(tmp_path, title, brand, price):
    out = _run(tmp_path, title, price, brand=brand)
    assert out["offer"] is None, out["offer"]


@pytest.mark.parametrize(("title", "price", "offer"), [
    ("Seiko 6309 diver", 145, 87), ("Seiko SKX007 diver", 145, 87), ("Seiko Prospex Turtle SRP777", 190, 114),
])
def test_a_named_automatic_diver_still_gets_its_offer(tmp_path, title, price, offer):
    assert _run(tmp_path, title, price)["offer"][0].startswith(f"Offer ${offer} Seiko")


def _cut(lane, item, price):
    row = {**item, "price": {"amount": str(price)}, "total_item_price": {"amount": str(round(price * 1.05 + .7, 2))}}
    conn = engine.init_db(lane.seen_db_path)
    lane._row_price.setdefault(str(item["id"]), float(item["price"]["amount"]))
    found = lane._price_cuts(conn, [row], []) or lane._second_looks(conn, [row], [], {"id": "feed-brands"}, "brands")
    conn.close()
    return found


def test_an_offer_ping_does_not_hold_back_the_alert_when_the_price_falls(tmp_path):
    out = _run(tmp_path)
    assert out["offer"] and _cut(out["lane"], out["item"], 120)  # same run: it was looked at only next run
    again = _run(tmp_path, price=120, lane=out["lane"])
    assert again["alert"] and again["offer"] is None
    assert not _cut(out["lane"], {**out["item"], "price": {"amount": "120"}}, 60)  # alerted: done


def test_a_cut_that_is_still_only_an_offer_pings_once(tmp_path):
    out = _run(tmp_path)
    assert out["offer"] and _cut(out["lane"], out["item"], 165)
    assert _run(tmp_path, price=165, lane=out["lane"])["offer"] is None


def test_a_flooded_price_does_not_hide_a_later_cut_to_a_steal(tmp_path):
    lane = watch._lane(tmp_path)
    for n in range(2):
        _run(tmp_path, f"Tissot PRX quartz {'blue' if n else 'green'}", 95, brand="Tissot", reviews=0, lane=lane, item_id=str(9001 + n))
    out = _run(tmp_path, "Tissot PRX quartz mens", 95, brand="Tissot", reviews=40, lane=lane, item_id="9003")
    assert "no offer: 3 sellers" in out["reason"]
    assert _cut(lane, out["item"], 85)  # 11% off is ~$97 all-in, under half of ~$209
    assert _run(tmp_path, "Tissot PRX quartz mens", 85, brand="Tissot", reviews=40, lane=lane, item_id="9003")["alert"]


def test_no_offer_to_an_account_days_old_however_many_reviews(tmp_path):
    lane = watch._lane(tmp_path)
    lane._newest_user_id, lane._user_rows_seen = 1_000_009_001 + fast.VINTED_ACCOUNT_IDS_PER_DAY, 500
    assert _run(tmp_path, lane=lane)["offer"] is None


# --- dearer clothing and bags ----------------------------------------------

def _lane_piece(tmp_path, title, price, brand, search, size=None, ai_resale=300, **kw):
    item = lanes._item(title, price, brand, size=size)
    with mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy:
        send, photo, row = lanes._run(tmp_path, item, search, ai_resale=ai_resale, **kw)
    offers = [c.args for c in ntfy.call_args_list if c.args[0].startswith(("Offer", "Ask for"))]
    return offers, send.called, photo.called, row


def test_a_90_dollar_zegna_coat_pings_as_an_offer(tmp_path, monkeypatch):
    # Real sold price $201: ~$107 all-in at list is over his 40%, ~$66 at $54 is under it.
    piece = ("Zegna wool overcoat navy 42R", 90, "Zegna", lanes.COAT, "42R")
    offers, alert, _photo, row = _lane_piece(tmp_path / "a", *piece, tag="42R")
    assert not alert and row["verdict"] == "OFFER_ALERTED", row["reason"]
    assert offers[0][0].startswith("Offer $54 Zegna") and "Listed at $90. Offer $54, take up to $" in offers[0][1]
    assert fast.VINTED_BIG_OFFER_MIN_LIST == watch.CONFIG["VINTED_BIG_OFFER_MIN_LIST"] == 60
    monkeypatch.setattr(fast, "VINTED_BIG_OFFER_MIN_LIST", 0.0)
    assert not _lane_piece(tmp_path / "b", *piece, tag="42R")[0]


@pytest.mark.parametrize(("price", "strong"), [
    (150, None),  # over 40% of used even at $90
    (90, {"vinted_strong_counterfeit_indicators": True}),
    (90, {"vinted_strong_brand_label_visible_and_consistent": False}),
])
def test_a_dearer_coat_still_needs_every_bar_at_the_offer_price(tmp_path, price, strong):
    offers, alert, _photo, _row = _lane_piece(
        tmp_path, "Zegna wool overcoat navy 42R", price, "Zegna", lanes.COAT, "42R", tag="42R", strong=strong)
    assert not offers and not alert


def test_a_work_bag_with_a_sold_price_can_be_an_offer_from_any_maker(tmp_path):
    bag = "Louis Vuitton brown Epi leather briefcase"  # sells for ~$296
    offers, _alert, _photo, row = _lane_piece(tmp_path / "a", bag, 150, "Louis Vuitton", lanes.BRIEFCASE)
    assert offers and offers[0][0].startswith("Offer $90"), row["reason"]  # ~$107: 36%
    for n, (title, price, maker) in enumerate(((bag, 185, "Louis Vuitton"),  # ~$126 at $111: over 40%
                                               ("Tumi black leather briefcase", 100, "Tumi"))):
        offers, _alert, photo, row = _lane_piece(tmp_path / str(n), title, price, maker, lanes.BRIEFCASE)
        assert not offers and not photo and row["reason"].startswith("price table:")


def test_a_dearer_piece_counts_its_offer_against_the_100_dollar_limit(tmp_path):
    # Bottega sells for ~$453: ~$175 all-in at a $150 offer is under 40% of it, but over $100 and 37%.
    offers, _alert, photo, _row = _lane_piece(
        tmp_path, "Bottega Veneta intrecciato leather briefcase", 250, "Bottega Veneta", lanes.BRIEFCASE)
    assert not offers and not photo


def _apparel(tmp_path, price, resale, title="Canali wool jacket", **kw):
    tmp_path.mkdir(exist_ok=True)
    row, ntfy, send = old._run_offer(tmp_path, price, resale, title, **kw)
    send.assert_not_called()
    return [c.args[0] for c in ntfy.call_args_list if c.args[0].startswith(("Offer", "Ask for"))], row


def test_a_good_deal_from_a_top_house_is_an_offer_only_from_60_dollars(tmp_path):
    offers, row = _apparel(tmp_path / "a", 65, 140)
    assert row["deal_rating"] == "Good Deal" and offers[0].startswith("Offer $39 Canali")
    offers, row = _apparel(tmp_path / "b", 55, 118)  # the same share of used, under $60: as before
    assert row["deal_rating"] == "Good Deal" and not offers
    new = {"_http_status": 200, "feedback_count": 0.0, "feedback_reputation": 0.0}
    with mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=new):
        assert not _apparel(tmp_path / "new", 65, 140)[0]
    assert not _apparel(tmp_path / "c", 12, 25, "Canali shirt", category="other")[0]
    assert not _apparel(tmp_path / "d", 65, 140, offer_brands=frozenset())[0]  # not a top house


def test_a_dearer_piece_gets_no_ask_for_half_message(tmp_path):
    offers, row = _apparel(tmp_path / "a", 115, 190)  # $58 would clear 40% of $190, the $69 offer does not
    assert row["deal_rating"] == "Good Deal" and not offers
    offers, row = _apparel(tmp_path / "b", 115, 155)  # only $58 is under half: no second look is spent on it
    assert not offers and not row.get("vinted_strong_checked")
