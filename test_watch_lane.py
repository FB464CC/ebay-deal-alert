"""12-25: watch values read the title, five new makers, and the cheap old Seiko lane (off by default).
Titles are real Vinted ones from Nov 23 to Dec 25."""
import json
import os
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

CONFIG = json.loads(Path(fast.__file__).with_name("config.json").read_text(encoding="utf-8"))
SEARCHES = {s["id"]: s for s in engine.SAVED_SEARCHES}
NEWEST_ID = 3_230_000_000
AI = {
    "damage_found": False, "weird_logo_found": False, "looks_good": True,
    "counterfeit_suspected": False, "counterfeit_reason": "", "brand_mismatch": False,
    "summary": "Steel men's wristwatch in clean condition", "visible_brand_evidence": "dial signature",
    "estimated_retail_price": 250, "estimated_resale_value": 900, "price_confidence": "high",
    "liquidity": "fast",
}
CITIZEN = "Citizen Eco-Drive silver dial watch with date display"


@pytest.fixture(autouse=True)
def _live_limits(monkeypatch, _older_price_limits):
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", float(CONFIG["VINTED_MAX_ALL_IN"]))


def _item(title, price, brand="", item_id="9001", user_id=3_000_000_000):
    if brand.lower() not in title.lower():
        title = fast._prefix_brand(brand, title)  # as every feed read does
    return {
        "id": item_id, "title": title, "price": {"amount": str(price)},
        "total_item_price": {"amount": str(round(price * 1.05 + 0.7, 2))},
        "url": f"https://www.vinted.com/items/{item_id}", "user": {"id": user_id, "login": "seller"},
        "photo": {"url": "https://images.example/main.jpg", "is_main": True}, "photos": [],
        "item_box": {"first_line": brand}, "status": "Very good",
    }


def _lane(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    lane = fast.VintedFastLane(
        searches=fast.enabled_vinted_searches(), state_path=tmp_path / "state",
        seen_db_path=tmp_path / "seen.db", log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "main.db", schedule=[], sleeper=lambda _s: None)
    lane._newest_user_id, lane._user_rows_seen = NEWEST_ID, 500
    return lane


def _run(tmp_path, title, price, *, feed, brand="", reviews=12, rating=0.98, age_days=400, closet=(),
         description="Worn a few times, keeps time.", top="Men", ai=None, lane=None, item_id="9001"):
    """One feed row, routed and judged end to end; only the network and the AI are faked."""
    lane = lane or _lane(tmp_path)
    item = _item(title, price, brand, item_id,
                 user_id=int(NEWEST_ID - age_days * fast.VINTED_ACCOUNT_IDS_PER_DAY) - int(item_id) % 1000)
    search = lane._route(item, feed)
    if search is None:
        return None
    stats = {"_http_status": 200, "feedback_count": float(reviews), "feedback_reputation": rating if reviews else 0.0,
             "item_count": 3.0, "given_item_count": float(reviews), "closet": list(closet), "closet_brands": {}}
    details = {"_http_status": 200, "description": description, "catalog_path": [top, "Accessories", "Watches"],
               "seller_feedback_count": reviews, "image_urls": [], "shipping_price": 0}
    conn = engine.init_db(lane.seen_db_path)
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "test-key"}),
        mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=details),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(engine, "jev_vinted_score", return_value=0.9),
        mock.patch.object(engine, "check_photos_with_gemini", return_value={**AI, **(ai or {})}) as photo,
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value={
            "is_complete_item": True, "is_part_or_accessory": False, "reason": ""}),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(lane, "_ntfy") as ntfy,
        mock.patch.object(fast, "VINTED_FAST_MAX_AI_CALLS_PER_RUN", 40),
    ):
        lane._process_item(conn, None, item, search, None)
    conn.close()
    ntfy.assert_not_called()  # a watch never gets the unchecked ping
    row = json.loads(lane.log_path.read_text(encoding="utf-8").splitlines()[-1])
    return {"sent": send.called, "photo": photo.called, "reason": row.get("reason") or "", "row": row,
            "result": send.call_args.args[0] if send.called else None, "search": search["id"]}


# --- Part 1: the title says which version it is ---------------------------

@pytest.mark.parametrize(("search_id", "title", "value"), [
    ("tissot-prx", "Tissot PRX Quartz", 209),
    ("tissot-prx", "Tissot prx", 209),
    ("tissot-prx", "Men’s tissot prx powermatic 80 automatic watch - 40mm", 450),
    ("tissot-prx", "Tissot PRX T137.407.11.041.00", 450),
    ("tissot-prx", "Tissot PRX quartz, not the automatic", 209),
    ("tissot-gentleman", "Tissot Gentleman T127.410", 200),
    ("tissot-gentleman", "Tissot Gentleman Powermatic 80 Silicium", 430),
    ("tissot-seastar", "Tissot Seastar 1000 Powermatic 80", 430),
    ("tissot-seastar", "Tissot Chronograph Seastar Watch", 210),
    ("tissot-seastar", "Tissot Seastar 40mm Quartz Black Dial Men's Watch", 138),
    ("tissot-le-locle", "Tissot Le Locle Powermatic 80", 300),
    ("tissot-visodate", "Tissot Visodate Heritage", 195),
    ("tissot-powermatic", "Tissot Powermatic 80", 400),
    ("tissot-automatic", "Tissot PR 516 GL automatic watch", 180),
    ("tissot-automatic", "Tissot Automatic III Powermatic 80", 400),
    ("hamilton-khaki", "Hamilton Khaki Field Quartz Watch", 265),
    ("hamilton-khaki", "Hamilton Khaki Field", 265),
    ("hamilton-khaki", "Hamilton Khaki Field Mechanical Watch", 425),
    ("hamilton-khaki", "Hamilton Khaki Field Series H69509130", 425),
    ("hamilton-jazzmaster", "Hamilton Jazzmaster Open Heart H325651", 425),
    ("hamilton-jazzmaster", "Hamilton Jazzmaster Viewmatic Auto 37mm", 425),
    ("hamilton-jazzmaster", "Hamilton Jazzmaster Series H32405811", 290),
    ("seiko-automatic", "Seiko 5 7S26 00X0 Rare Black Military Grid Dial Day Date 21J Automatic", 115),
    ("seiko-automatic", "Seiko 5 Automatic SNK809 Military Field Watch", 115),
    ("seiko-automatic", "Vintage Seiko 7009-8049 Automatic Watch 17 Jewels", 73),
    ("seiko-5-sports", "Seiko 5 Sports SRPD55", 196),
    ("seiko-5-sports", "Seiko 5 Sports Automatic Pilot", 100),
    ("seiko-diver", "Seiko prospex solar 200m tuna-style diver watch", 200),
    ("seiko-diver", "Seiko automatic diver 7002", 450),
    ("seiko-cocktail-time", "Seiko Cocktail Time", 300),
    ("seiko-presage", "Seiko Presage SRPB43", 300),
    ("longines", "Longines quartz dress watch", 300),
    ("longines", "Longines HydroConquest 41mm", 850),
    ("longines", "Vintage Longines watch", 270),
    ("orient-bambino", "Orient Bambino", 190),
    ("orient-star", "Orient Star", 230),
    ("king-seiko", "King Seiko 45-7001", 1200),
    ("citizen", "Citizen Promaster Eco-Drive diver", 175),
    ("citizen", "Citizen Eco-Drive chronograph H500", 130),
    ("citizen", CITIZEN, 85),
    ("citizen", "Citizen 21 jewel automatic wrist watch", 65),
    ("bulova", "Bulova Lunar Pilot chronograph", 400),
    ("bulova", "Bulova Precisionist", 225),
    ("bulova", "Bulova Marine Star chronograph", 125),
    ("bulova", "Bulova men's rectangular tank quartz watch", 80),
    ("movado", "Movado Museum Swiss made stainless steel watch", 100),
    ("movado", "Movado watch", 80),
    ("wittnauer", "Vintage Wittnauer Swiss Quartz Watch", 60),
    ("wittnauer", "Wittnauer watch", 100),
    ("swiss-army", "Victorinox I.N.O.X. watch", 350),
    ("swiss-army", "Victorinox Swiss Army automatic", 400),
    ("swiss-army", "Victorinox chronograph", 180),
    ("swiss-army", "Victorinox Swiss Army mens quartz watch 37mm", 63),
    ("seiko-other", "Seiko men’s Solar 100M", 80),
    ("seiko-other", "Seiko Men's Quartz Chronograph Analog Wristwatch", 135),
    ("seiko-other", "Seiko watch", 65),
])
def test_used_value_from_the_title(search_id, title, value):
    search_id = f"vinted-{search_id}"
    assert search_id in SEARCHES and fast._watch_used_value(search_id, title) == value


def test_every_watch_search_has_a_value_and_an_unknown_one_none():
    ids = {s["id"] for s in fast.enabled_vinted_searches() if s.get("category") == "watches"}
    assert ids == set(fast.VINTED_WATCH_VALUE_CAPS)
    assert fast._watch_used_value("vinted-unknown", "Seiko watch") is None


def test_every_reader_of_the_value_reads_the_title():
    quartz, auto = "Tissot PRX Quartz", "Tissot PRX Powermatic 80"
    assert "~$209" in fast._watch_steal_reason("vinted-tissot-prx", 108, quartz)
    assert fast._watch_steal_reason("vinted-tissot-prx", 108, auto) is None
    for title, value in ((quartz, 209), (auto, 450)):
        result = {"search_id": "vinted-tissot-prx", "listing": {"title": title}, "vinted_expected_paid": 100.0}
        assert fast._real_used_price(result) == value
        fast._merge_ai_result(result, dict(AI), "watches")
        assert result["estimated_resale_value"] == value


def test_a_90_dollar_quartz_prx_is_no_steal_but_the_powermatic_still_is(tmp_path):
    quartz = _run(tmp_path / "q", "Tissot PRX Quartz", 95, feed=None, brand="Tissot", reviews=40)
    assert not quartz["sent"] and not quartz["photo"] and "over half the ~$209" in quartz["reason"]
    auto = _run(tmp_path / "a", "Tissot PRX Powermatic 80", 80, feed=None, brand="Tissot", reviews=40)
    assert auto["sent"], auto["reason"]


# --- Part 2: new makers ----------------------------------------------------

def test_an_honest_30_dollar_eco_drive_alerts(tmp_path):
    out = _run(tmp_path, CITIZEN, 30, feed="citizen watch", brand="Citizen")
    assert out["search"] == "vinted-citizen" and out["photo"] and out["sent"], out["reason"]
    assert out["result"]["estimated_resale_value"] == 85  # the sold price, not the AI's $900
    assert out["row"]["vinted_expected_paid"] < 42.5


@pytest.mark.parametrize(("kw", "why"), [
    (dict(price=45), "over half"),
    (dict(reviews=0, age_days=0), "never-ship scam pattern"),
    (dict(reviews=0, closet=[("5", "Movado Museum")]), "other watches"),
    (dict(reviews=0), "70%-off"),
    (dict(description="Untested, sold as is"), "untested"),
    (dict(description="Message me on WhatsApp"), "off Vinted"),
    (dict(top="Women"), "women"),
    (dict(ai={"counterfeit_suspected": True}), "counterfeit"),
    (dict(ai={"damage_found": True}), "damage"),
    (dict(ai={"brand_mismatch": True}), "mismatch"),
    (dict(ai={"summary": "Two-tone steel and gold bracelet"}), "gold/two-tone"),
    (dict(title="Citizen Eco-Drive two toned watch"), "gold-tone"),
    (dict(title="Citizen Eco-Drive 2-tone watch"), "gold-tone"),
    (dict(title="Citizen Eco-Drive gold watch"), "gold-tone"),
    (dict(title="Citizen Eco-Drive Seiko mod watch"), None),
    (dict(title="Citizen Eco-Drive women's watch"), None),
    (dict(title="Citizen Eco-Drive watch strap"), None),
    (dict(title="Citizen Eco-Drive watch box"), None),
    (dict(title="Citizen alarm clock"), "not a watch"),
    (dict(title="Citizen pocket watch"), "not a watch"),
])
def test_the_same_watch_is_blocked_by_every_standing_check(tmp_path, kw, why):
    kw = {"title": CITIZEN, "price": 30, **kw}
    out = _run(tmp_path, kw.pop("title"), kw.pop("price"), feed="citizen watch", brand="Citizen", **kw)
    if why is None:
        assert out is None  # no search takes it
    else:
        assert not out["sent"] and why.lower() in out["reason"].lower(), out["reason"]


@pytest.mark.parametrize(("feed", "brand", "title", "price", "search"), [
    ("bulova watch", "Bulova", "Bulova men's rectangular tank quartz watch silver grid dial stainless steel", 30,
     "vinted-bulova"),
    ("movado watch", "Movado", "Movado Museum Swiss made stainless steel watch black dial sapphire crystal", 40,
     "vinted-movado"),
    ("wittnauer watch", "Wittnauer", "Wittnauer automatic mens watch", 40, "vinted-wittnauer"),
    ("victorinox watch", "Victorinox", "Swiss army mens watch", 25, "vinted-swiss-army"),
    (None, "Seiko", "Men’s Seiko watch", 15, "vinted-seiko-other"),
    ("seiko", "Seiko", "Seiko Men’s linen dial watch", 25, "vinted-seiko-other"),
])
def test_each_new_maker_alerts_and_a_dear_one_does_not(tmp_path, feed, brand, title, price, search):
    out = _run(tmp_path / "a", title, price, feed=feed, brand=brand)
    assert out["search"] == search and out["sent"], out["reason"]
    out = _run(tmp_path / "b", title, price * 2.2, feed=feed, brand=brand)
    assert not out["sent"] and "over half" in out["reason"]


@pytest.mark.parametrize(("feed", "brand", "title"), [
    ("movado watch", "Movado", "ESQ by Movado watch"),
    ("movado watch", "Movado", "Movado Bold watch"),
    ("bulova watch", "Bulova", "Vintage 1978 Bulova Caravelle Set-O-Matic Day-Date Automatic Watch"),
    ("victorinox watch", "Victorinox", "Victorinox Swiss Army knife with watch"),
    ("citizen watch", "Citizens of Humanity", "Citizens of Humanity jeans watch pocket"),
    (None, "Seiko", "Vintage 80s Seiko H448 Replacement LCD Screen Watch Part - NOS"),
    (None, "Seiko", "Seiko Lot of watches"),
    (None, "Seiko", "Seiko leather strap 20mm"),
    (None, "Seiko", "Seiko"),
    (None, "Seiko", "Seiko melody in motion"),
])
def test_what_no_new_search_takes(tmp_path, feed, brand, title):
    assert _lane(tmp_path)._route(_item(title, 30, brand), feed) is None


def test_the_seiko_catch_all_is_tried_last(tmp_path):
    lane = _lane(tmp_path)
    assert lane._routing_order[-1]["id"] == "vinted-seiko-other"
    assert sum(bool(s.get("last_resort")) for s in lane._routing_order) == 1
    for title, want in (
        ("Seiko 5 automatic watch", "vinted-seiko-automatic"),
        ("Seiko Presage SRPB43 automatic watch", "vinted-seiko-presage"),
        ("Seiko 5 Sports watch", "vinted-seiko-5-sports"),
        ("1993 Seiko SQ Daydate 7N43-8119 37mm Quartz", "vinted-seiko-other"),
        ("Seiko SNE397", "vinted-seiko-other"),
    ):
        for feed in (None, "seiko"):
            assert lane._route(_item(title, 60, "Seiko"), feed)["id"] == want, title


def test_clocks_and_pocket_watches_are_not_watches():
    hit = fast._WATCH_NOT_A_WATCH_ROW.search
    for title in ("Bulova mantel clock", "Seiko wall clocks", "Vintage Hamilton Khaki pocket watch", "Seiko stopwatch"):
        assert hit(title), title
    for title in ("Seiko 5 automatic day at 3 o'clock", "Seiko chronograph 6 o’clock subdial", CITIZEN):
        assert not hit(title), title


def test_watches_never_get_an_unchecked_ping(tmp_path):
    lane = _lane(tmp_path)
    for search in lane.searches:
        if search.get("category") == "watches":
            result = {"search_id": search["id"], "item_price": 5.0, "category": "watches",
                      "listing": {"itemId": "vinted:1", "title": "Seiko Citizen watch", "price": {"value": "5"}}}
            with mock.patch.object(lane, "_ntfy") as ntfy:
                assert lane._maybe_instant_alert(result, "watches") is False
            ntfy.assert_not_called()


def _schedules(tmp_path, feeds):
    with mock.patch.object(fast, "VINTED_TEXT_FEEDS", feeds):
        lane = fast.VintedFastLane(state_path=tmp_path / "s", seen_db_path=tmp_path / "d",
                                   log_path=tmp_path / "l", main_seen_db_path=tmp_path / "m")
    return lane.schedule, lane._fallback_schedule


def test_watch_feeds_take_no_read_from_any_other_feed(tmp_path):
    makers = [f for f in fast.VINTED_TEXT_FEEDS if f.get("shares")]
    assert {f["query"] for f in makers} == {
        "citizen watch", "bulova watch", "movado watch", "wittnauer watch", "victorinox watch"}
    assert all(f["background"] and f["category"] == "watches" and f["max_price"] == 90 for f in makers)
    old = _schedules(tmp_path, [f for f in fast.VINTED_TEXT_FEEDS if not f.get("shares")])
    new = _schedules(tmp_path, fast.VINTED_TEXT_FEEDS)
    ours = {f"feed-text-{f['query']}" for f in makers} | {"feed-text-tissot"}
    for before, after in zip(old, new):
        assert len(after) % len(before) == 0
        # Slot for slot the same reads; only Tissot's own turn changes hands.
        for i, slot in enumerate(after):
            was = before[i % len(before)]
            assert slot == was or (was[1]["id"] == "feed-text-tissot" and slot[1]["id"] in ours), i
        reads = Counter(slot[1]["id"] for slot in after)
        assert ours <= reads.keys() and reads["feed-text-citizen watch"] == 3


def test_no_tissot_feed_means_no_watch_feeds(tmp_path):
    feeds = [f for f in fast.VINTED_TEXT_FEEDS if f["query"] != "tissot"]
    schedule, _fallback = _schedules(tmp_path, feeds)
    assert not any("watch" in (slot[1].get("query") or "") and slot[1]["query"] != "hamilton watch"
                   for slot in schedule)


# --- the ring --------------------------------------------------------------

RING = [
    ("Hamilton Jazzmaster H42615553 Automatic Watch", 93),
    ("Hamilton Khaki Field Mechanical Men’s Watch", 95),
    ("Hamilton khaki field murph 38mm automatic h70405730 black", 98),
    ("Hamilton Jazzmaster Open Heart H325651", 95),
    ("Hamilton Khaki Field Mechanical Watch", 80),
    ("Hamilton Khaki Navy Scuba Automatic Watch", 80),
    ("Hamilton Intra-Matic Auto Chrono", 99),
    ("Men’s tissot prx powermatic 80 automatic watch - 40mm", 95),
    ("Tissot Chronograph Seastar Watch", 107),
    ("Tissot PR 516 GL automatic watch", 95),
    ("seiko presage green open heart”cocktail time”", 95),
    ("Seiko SARY255 Mechanical Presage Automatic machinery Ivory Hollow metal men's watch", 84),
]


@pytest.mark.parametrize(("title", "price"), RING)
@pytest.mark.parametrize("switch", [0, 45])
def test_ring_listings_stay_blocked(tmp_path, monkeypatch, title, price, switch):
    monkeypatch.setattr(fast, "VINTED_CHEAP_SEIKO_MAX_ITEM", float(switch))
    brand = title.replace("Men’s ", "").split()[0].title()
    fresh = _run(tmp_path / "fresh", title, price, feed=None, brand=brand, reviews=0, age_days=0)
    closet = _run(tmp_path / "closet", title, price, feed=None, brand=brand, reviews=0,
                  closet=[("7", "Hamilton Khaki Field Expedition")])
    for out in (fresh, closet):
        assert not out["sent"] and not out["photo"], out["reason"]
    lane, last = _lane(tmp_path / "flood"), None
    for n in range(3):  # three new sellers, one exact price
        last = _run(tmp_path / "flood", title if n == 2 else f"{brand} {title} no {n}", price, feed=None,
                    brand=brand, reviews=0, lane=lane, item_id=str(9001 + n))
    assert not last["sent"] and not last["photo"]
    assert "scam-ring flood" in last["reason"] or "over half" in last["reason"], last["reason"]


def test_a_ring_row_stopped_on_price_still_counts_toward_the_flood(tmp_path):
    # Dec: three $96 Tissots in a day, two of them now over half of a quartz's value.
    lane = _lane(tmp_path)
    for n, title in enumerate(("Tissot automatic watch", "Tissot automatic old watch")):
        out = _run(tmp_path, title, 96, feed=None, brand="Tissot", reviews=0, lane=lane, item_id=str(9001 + n))
        assert "over half" in out["reason"]
    out = _run(tmp_path, "Men’s tissot prx powermatic 80 automatic watch - 40mm", 96, feed=None, brand="Tissot",
               reviews=0, lane=lane, item_id="9003")
    assert not out["sent"] and "scam-ring flood" in out["reason"], out["reason"]


# --- Part 3: cheap old Seikos ----------------------------------------------

def test_the_lane_ships_off_and_reads_search_maker_and_price(monkeypatch):
    listing = lambda title, price: {"title": title, "price": {"value": str(price)}}
    seiko = listing("Seiko 5 automatic", 30)
    assert CONFIG["VINTED_CHEAP_SEIKO_MAX_ITEM"] == 0 == fast.VINTED_CHEAP_SEIKO_MAX_ITEM
    assert not fast._cheap_seiko("vinted-seiko-automatic", seiko)
    monkeypatch.setattr(fast, "VINTED_CHEAP_SEIKO_MAX_ITEM", 45.0)
    for search_id in ("vinted-seiko-automatic", "vinted-seiko-5-sports", "vinted-seiko-other"):
        assert fast._cheap_seiko(search_id, seiko)
        assert fast._cheap_seiko(search_id, listing("Seiko watch", 45))
        assert not fast._cheap_seiko(search_id, listing("Seiko watch", 45.5))
        assert not fast._cheap_seiko(search_id, listing("Orient automatic", 30))
    for search_id in ("vinted-seiko-presage", "vinted-hamilton-khaki", "vinted-citizen", None):
        assert not fast._cheap_seiko(search_id, seiko)
    assert not fast._cheap_seiko("vinted-seiko-other", None)


@pytest.mark.parametrize(("title", "price", "kw"), [
    # R1 and R2: real, his only other watch was a Geneva.
    ("seiko automatic watch", 30, dict(reviews=0, closet=[("5", "Geneva watch")])),
    ("Seiko 5 7S26 automatic watch, runs", 40, dict(reviews=0)),  # R2
    ("Seiko Automatic", 25, dict(reviews=1, rating=1.0)),  # R4: real, one review at 5.0
    ("Seiko 5 Sports watch", 15, dict(reviews=14, rating=0.98)),  # R4: real, 14 reviews at 4.9
])
def test_the_switch_frees_an_honest_cheap_seiko(tmp_path, monkeypatch, title, price, kw):
    assert not _run(tmp_path / "off", title, price, feed=None, brand="Seiko", **kw)["sent"]
    monkeypatch.setattr(fast, "VINTED_CHEAP_SEIKO_MAX_ITEM", 45.0)
    out = _run(tmp_path / "on", title, price, feed=None, brand="Seiko", **kw)
    assert out["sent"], out["reason"]
    assert ("NEW SELLER" in out["result"]["listing_age_note"]) is (kw["reviews"] == 0)


@pytest.mark.parametrize(("title", "price", "kw", "why"), [
    ("seiko automatic watch", 30, dict(reviews=0, closet=[("5", "Geneva watch"), ("6", "tissot prx")]), "other watches"),
    ("seiko automatic watch", 30, dict(reviews=0, closet=[("6", "MacBook Air")]), "electronics"),
    ("seiko automatic watch", 30, dict(reviews=0, age_days=1), "never-ship"),
    ("Seiko automatic watch, black dial, 98% new", 30, dict(reviews=0), "spec-sheet"),
    ("Seiko Automatic", 25, dict(reviews=0), "bare brand-name"),
    ("seiko automatic watch", 25, dict(reviews=0), "below fake-price floor"),  # R4 needs a review
    ("Seiko Automatic", 25, dict(reviews=3, rating=0.85), "below fake-price floor"),
    ("Seiko automatic watch 7S26", 40, dict(reviews=0, ai={"counterfeit_suspected": True}), "counterfeit"),
    ("Seiko automatic watch 7S26", 40, dict(reviews=0, ai={"estimated_resale_value": 70}), "70%-off"),
    ("Seiko automatic watch", 40, dict(reviews=0), "over half"),
    ("Hamilton Khaki quartz watch", 45, dict(reviews=0, closet=[("5", "Geneva watch")]), "other watches"),
])
def test_everything_else_still_blocks_in_the_lane(tmp_path, monkeypatch, title, price, kw, why):
    monkeypatch.setattr(fast, "VINTED_CHEAP_SEIKO_MAX_ITEM", 45.0)
    out = _run(tmp_path, title, price, feed=None, brand=title.split()[0].title(), **kw)
    assert not out["sent"] and why in out["reason"], out["reason"]
