"""Owner 12-07: two real finds sold before the ping, and a run of weak alerts."""

import json
import re
from unittest import mock

import pytest

import vinted_fast as fast


def _lane(tmp_path, **kwargs):
    return fast.VintedFastLane(
        state_path=tmp_path / "s.json", seen_db_path=tmp_path / "d.db",
        log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "none.db", **kwargs,
    )


def _pings(tmp_path, title, price, condition="Very good", size="L", category="knitwear"):
    lane = _lane(tmp_path, searches=[])
    listing = {
        "itemId": "vinted:1", "title": title, "size": size, "condition": condition,
        "price": {"value": str(price)}, "itemWebUrl": "https://www.vinted.com/items/1",
    }
    result = {"listing": listing, "item_price": float(price)}
    fast._vinted_brand_and_floor(result)
    with mock.patch.object(lane, "_ntfy") as ntfy:
        lane._maybe_instant_alert(result, category)
    return ntfy.called


def _gaps(schedule):
    turns = {}
    for index, (_kind, feed) in enumerate(schedule):
        turns.setdefault(feed["id"], []).append(index)
    n = len(schedule)
    return {
        feed: max((later - now) % n or n for now, later in zip(at, at[1:] + at[:1]))
        for feed, at in turns.items()
    }


def test_one_brand_search_covers_every_house_every_three_reads(tmp_path):
    # One slot is ~1 s. The text feeds stay for items without a brand tag.
    gaps = _gaps(_lane(tmp_path).schedule)
    assert gaps["feed-brands"] == 3
    assert gaps["feed-text-cucinelli"] <= 15 and gaps["feed-text-loro piana"] <= 15
    assert gaps["feed-text-purple label"] <= 17 and gaps["feed-text-zegna"] <= 19  # 12-24: +1 s for the shirt/suit shelves; owner 12-15: overcoat feed
    # 12-21: tagged pieces by these come in the 3 s search; the words are a backup.
    backup = {f"feed-text-{q}" for q in ("barbour", "allen edmonds", "alden", "common projects", "tissot",
                                                "breville")}  # 12-23: temporary gift watch, same shared slot
    # 12-22: the sweater and coat shelves (price cuts on old listings) share one slot.
    # 12-25: Tissot (in the 3 s search too) splits its turn with the watch makers.
    watches = {"feed-text-tissot"} | {f"feed-text-{f['query']}" for f in fast.VINTED_TEXT_FEEDS if f.get("shares")}
    backup -= watches
    shelves = {"feed-shelf", "feed-coat-shelf"} | {f["id"] for f in fast.VINTED_TOPS_SHELF_FEEDS}
    assert max(gap for feed, gap in gaps.items() if feed not in backup | shelves | watches) <= 100
    assert max(gaps[feed] for feed in ("feed-shelf", "feed-coat-shelf")) <= 300
    assert max(gaps[feed] for feed in backup if feed in gaps) <= 600 and gaps["feed-text-overcoat"] <= 20 and "feed-shelf" in gaps
    assert max(gaps[feed] for feed in watches) <= 75 * 60 and gaps["feed-text-citizen watch"] <= 25 * 60
    assert {f"feed-text-{f['query']}" for f in fast.VINTED_TEXT_FEEDS if not f.get("background")} <= set(gaps)


def test_text_429_returns_to_the_old_rotation(tmp_path):
    lane = _lane(tmp_path, run_seconds=0.2)
    fallback = lane._fallback_schedule
    assert [kind for kind, _ in fallback[:4]] == ["brands", "text", "brands", "text"]
    (tmp_path / "s.json").write_text(json.dumps({"searches": {}}))
    with (
        mock.patch.object(lane, "_brand_catalog_request", return_value=(200, [])),
        mock.patch.object(lane, "_catalog_request", return_value=(429, None)),
        mock.patch.object(lane, "_backoff"), mock.patch.object(lane, "_health_ping"),
        mock.patch.object(lane, "_heal_models"), mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.object(lane, "_maybe_heartbeat"),
    ):
        lane.run()
    assert lane.schedule is fallback and lane._fallback_schedule is None


def test_fast_ping_covers_the_two_lost_finds(tmp_path):
    assert _pings(tmp_path, "Brunello cucinelli cashmere made in Italy", 20, size="M")
    assert _pings(tmp_path, "Ralph Lauren Purple Label Quarter-Zip Sweater – Large", 33)
    assert not _pings(tmp_path, "Ralph Lauren Purple Label Quarter-Zip Sweater – Large", 45)


def test_fast_ping_skips_worn_out_and_overpriced(tmp_path):
    assert not _pings(tmp_path, "Brioni Brown button up", 8, condition="Satisfactory")
    assert not _pings(tmp_path, "Ermenegildo Zegna cotton mandarin men's orange cotton sweater", 25)
    # Still wanted: a cheaper Zegna knit, and any elite-house knit up to $60.
    assert _pings(tmp_path, "Ermenegildo Zegna Men's Sweater", 20)
    assert _pings(tmp_path, "Brioni wool sweater", 55)


@pytest.mark.parametrize("title", [
    "Tom Ford Aviators Cliff (TF450 / FT0450) Authentic", "Tom Ford TF 5178 black",
])
def test_eyewear_without_the_word_glasses(title):
    assert fast._VINTED_EYEWEAR.search(title)


def test_aviator_jacket_is_not_eyewear():
    assert not fast._VINTED_EYEWEAR.search("Tom Ford shearling aviator jacket")
    blocked = fast._ai_lone_tailoring_reason("Tom Ford Cliff aviator sunglasses in a case.", "other")
    assert "eyewear" in blocked
    assert fast._ai_lone_tailoring_reason("A navy sweater; the model wears sunglasses.", "knitwear") is None


def test_suits_stop_at_43_and_canali_proposta_is_out():
    def reason(title, size):
        listing = {"title": title, "size": size}
        return fast._off_size_reason(listing, "tailoring") or fast._menswear_shape_reason(
            listing, "canali", "tailoring")

    assert reason("Canali Milano Pinstripe 2-Piece Suit US 44R", "44R")
    assert reason("Canali Milano 2-Piece Suit", "54")
    assert reason("Canali Milano Pinstripe 2-Piece Suit US 42R", "42R") is None
    assert "Proposta" in reason("Canali Proposta Mens Italian Wool Suit 2 Piece", "42R")


def test_decision_log_names_the_feed_that_saw_it_first(tmp_path, caplog):
    lane = _lane(tmp_path, searches=[])
    lane._first_seen["vinted:1"], lane._first_feed["vinted:1"] = lane.clock(), "text"
    listing = {"itemId": "vinted:1", "title": "Zegna sweater", "price": {"value": "20"},
               "itemWebUrl": "https://www.vinted.com/items/1"}
    with caplog.at_level("INFO"):
        lane._log_result({"listing": listing, "verdict": "REJECTED", "reason": "x", "item_price": 20.0})
    assert any("'feed': 'text'" in r.getMessage() for r in caplog.records)


# ---- 12-08 sweep -------------------------------------------------------------

def _row(price):
    return {"id": 7, "title": "Brunello Cucinelli Cashmere sweater", "url": "/items/7-x",
            "price": {"amount": str(price)}, "photo": {"url": "https://x/p.jpg"}}


def test_price_cut_on_a_seen_listing_is_judged_again(tmp_path):
    lane = _lane(tmp_path, searches=[])
    conn = fast.engine.init_db(tmp_path / "d.db")
    fast.engine.mark_seen(conn, "vinted:7")
    assert lane._price_cuts(conn, [_row(190)], []) == []
    assert lane._price_cuts(conn, [_row(170)], []) == []      # 11% is not a cut
    assert not fast.engine.is_new(conn, "vinted:7")
    assert lane._price_cuts(conn, [_row(25)], []) == [_row(25)]
    assert fast.engine.is_new(conn, "vinted:7")
    assert lane._price_cuts(conn, [_row(25)], []) == []       # once
    assert lane._price_cuts(conn, [_row(170)], []) == []      # a stale page is not a new price
    assert lane._price_cuts(conn, [_row(25)], []) == []
    lane._alerted_item_ids.add("vinted:7")
    assert lane._price_cuts(conn, [_row(10)], []) == []       # already alerted
    conn.close()


def test_fast_ping_has_no_photo_for_the_phone_to_wait_on(tmp_path):
    lane = _lane(tmp_path, searches=[])
    with (
        mock.patch.object(fast.engine, "NTFY_TOPIC", "t"),
        mock.patch.object(fast.engine, "telegram_mirror") as telegram,
        mock.patch.object(fast.requests, "post") as post,
    ):
        for tag in ("zap", "moneybag"):
            lane._ntfy("x", "y", "5", tag, "https://www.vinted.com/items/1", "https://x/p.jpg")
    assert ["Attach" in call.kwargs["headers"] for call in post.call_args_list] == [False, True]
    assert telegram.call_args_list[0].args[3] == "https://x/p.jpg"


def test_elite_quarter_zip_counts_as_a_knit(tmp_path):
    assert _pings(tmp_path, "Loro Piana quarter zip", 55)


@pytest.mark.parametrize("text, one", [
    ("The trousers are missing one rear pocket button.", True),
    ("missing two buttons", False), ("missing rear buttons", False),
    ("missing a belt loop and button", False),
])
def test_one_missing_button_wording(text, one):
    assert bool(fast._ONE_MISSING_BUTTON.search(text)) is one


def test_hickey_cloth_label_is_not_another_maker(tmp_path):
    lane = _lane(tmp_path, searches=[])
    def veto(reason, wanted=True):
        with mock.patch.object(fast, "_is_wanted_hickey_suit", return_value=wanted):
            return str(lane._strong_look_veto_reason({
                "vinted_strong_checked": True, "vinted_strong_label_other_brand": True,
                "vinted_strong_brand_label_reason": reason, "listing": {},
            }))
    cloth = "reads Loro Piana Tasmanian Super 120s made exclusively for Hickey Freeman"
    assert "different brand" not in veto(cloth)
    assert "different brand" in veto(cloth, wanted=False)
    assert "different brand" in veto("Jos. A. Bank label, no Hickey Freeman label")


def test_run_blocked_from_the_start_tells_the_owner(tmp_path):
    lane = _lane(tmp_path, searches=[])
    lane.statuses.update({"403": 26})
    with mock.patch.object(lane, "_note") as ntfy:
        lane._health_ping()
    assert "403" in ntfy.call_args.args[1]


def test_row_with_the_house_only_in_the_description_is_logged(caplog):
    with caplog.at_level("INFO"):
        fast._log_unrouted({**_row(30), "title": "Mens cashmere sweater"}, "cucinelli")
        fast._log_unrouted({**_row(30), "title": "Seiko 5"}, "seiko")
    assert sum("unrouted" in r.getMessage() for r in caplog.records) == 1


def test_each_read_asks_with_a_new_cap_until_vinted_refuses(tmp_path):
    lane = _lane(tmp_path, searches=[])
    feed = {"id": "f", "max_price": 250}
    caps = [lane._fresh_cap(feed) for _ in range(99)]
    assert len(set(caps)) == 99 and min(caps) > 250 and max(caps) < 251
    lane._fresh_reads = False
    assert lane._fresh_cap(feed) == 250


def _page(*tags):
    return mock.Mock(status=200, json=lambda: {"items": [
        {**_row(50), "id": n, "item_box": {"first_line": tag}} for n, tag in enumerate(tags, 1)]})


def test_brand_search_notices_when_vinted_ignores_the_filter(tmp_path):
    lane = _lane(tmp_path, searches=[])
    feed = {"id": "feed-brands", "brand_ids": [1, 2], "max_price": 250}
    lane.session = mock.Mock()
    lane.session.get.return_value = _page("Zegna", "Ralph Lauren Purple Label", "Kiton")
    status, items = lane._brand_catalog_request(feed)
    assert status == 200 and len(items) == 3 and lane._fresh_reads
    lane.session.get.return_value = _page("Shein", "Zara", "Kiton")
    assert lane._brand_catalog_request(feed) == (200, None) and not lane._fresh_reads
    with mock.patch.object(lane, "_note") as ntfy:
        lane._health_ping()
    assert "slower one" in ntfy.call_args.args[1]


@pytest.mark.parametrize("kind", ["brands", "text"])
def test_any_refusal_goes_back_to_the_old_searches(tmp_path, kind):
    lane = _lane(tmp_path, run_seconds=0.2)
    fallback = lane._fallback_schedule
    lane.schedule = [step for step in lane.schedule if step[0] == kind]
    (tmp_path / "s.json").write_text(json.dumps({"searches": {}}))
    with (
        mock.patch.object(lane, "_catalog_request", return_value=(429, None)),
        mock.patch.object(lane, "_backoff") as backoff, mock.patch.object(lane, "_health_ping"),
        mock.patch.object(lane, "_heal_models"), mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.object(lane, "_maybe_heartbeat"),
        mock.patch.object(lane, "_brand_catalog_request", side_effect=lambda feed: (
            lane._catalog_request(feed) if lane._fresh_reads else (200, []))),
    ):
        lane.run()
    assert backoff.called and lane.schedule is fallback and not lane._fresh_reads


def test_price_cut_is_noticed_across_runs_and_feeds(tmp_path):
    fast._save_state(tmp_path / "s.json", {"searches": {}, "row_prices": {"7": 190.0, "8": "bad"}})
    state = fast._load_state(tmp_path / "s.json")
    assert state["row_prices"] == {"7": 190.0}
    lane = _lane(tmp_path, searches=[])
    lane._row_price = state["row_prices"]
    conn = fast.engine.init_db(tmp_path / "d.db")
    fast.engine.mark_seen(conn, "vinted:7")
    # New to this feed (so already queued once), cheaper than the last run saw it.
    assert lane._price_cuts(conn, [_row(25)], [_row(25)]) == []
    assert fast.engine.is_new(conn, "vinted:7")
    conn.close()


def test_mens_title_beats_a_womens_format_size():
    def reason(title):
        return fast._menswear_shape_reason({"title": title, "size": "L / US 12-14"}, "zegna", "knitwear")
    assert reason("Zegna Men's wool sweater") is None
    assert "women" in reason("Zegna wool sweater") and "women" in reason("Women's Zegna sweater")


def test_fast_title_leads_with_price_size_and_value(tmp_path):
    lane = _lane(tmp_path, searches=[])
    result = {"item_price": 20.0, "listing": {
        "itemId": "vinted:1", "title": "Brunello Cucinelli Men's Cashmere Sweater", "size": "L",
        "condition": "Very good", "price": {"value": "20"}, "itemWebUrl": "https://www.vinted.com/items/1"}}
    fast._vinted_brand_and_floor(result)
    with mock.patch.object(lane, "_ntfy") as ntfy:
        lane._maybe_instant_alert(result, "knitwear")
    title = ntfy.call_args.args[0]
    assert title == "$20 Cucinelli cashmere sweater, L", title
    assert "sells used ~$250" in ntfy.call_args.args[1].splitlines()[0]


def test_brand_search_outage_falls_back_to_the_web_page_and_heals(tmp_path):
    # Review 12-08: a timeout or 500 on the one brand search left it blind all run.
    lane = _lane(tmp_path, searches=[], sleeper=lambda _s: None)
    feed = {"id": "feed-brands", "brand_ids": [1], "max_price": 250}
    lane.session = mock.Mock()
    lane.session.get.return_value = mock.Mock(status=500, body="")
    for _ in range(4):
        lane._brand_catalog_request(feed)
    urls = [call.args[0] for call in lane.session.get.call_args_list]
    assert [url == fast.VINTED_WEB_CATALOG_URL for url in urls] == [False, False, False, True]
    lane.session.get.return_value = _page("Zegna")
    assert len(lane._brand_catalog_request(feed)[1]) == 1 and lane._fresh_reads


def test_small_repeated_cuts_add_up(tmp_path):
    lane = _lane(tmp_path, searches=[])
    conn = fast.engine.init_db(tmp_path / "d.db")
    price, judged = 190.0, 0
    for _ in range(18):
        judged += len(lane._price_cuts(conn, [_row(price)], []))
        price *= 0.9
    assert judged >= 8
    conn.close()


# Owner 12-08: "Zegna Su Misura Metal Button Jacket" (a blazer, tag "7 R 54") alerted.
def _tailoring_veto(title, lone=None, tag=None, description=""):
    return str(fast.VintedFastLane._strong_look_veto_reason(None, {
        "listing": {"title": title, "size": "L", "description": description},
        "category": "other", "deal_rating": "Steal",
        "vinted_strong_checked": True, "vinted_strong_counterfeit_indicators": False,
        "vinted_strong_brand_label_visible_and_consistent": True, "vinted_brand_key": "zegna",
        "vinted_strong_lone_tailoring": lone, "vinted_strong_size_on_tag": tag,
        "vinted_strong_condition_grade": "good",
    }))


def test_blazer_called_a_jacket_is_blocked():
    title = "Ermenegildo Zegna Su Misura Metal Button Jacket Men's Custom Fit Navy Blue"
    assert "lone blazer" in fast._menswear_shape_reason({"title": title, "size": "XL"}, "zegna")
    assert "lone blazer" in _tailoring_veto("Zegna Metal Button Jacket", lone=True)
    for tag in ("7 R 54", "54 R 7", "7-50 C", "52 Drop 7", "54R7"):
        assert "lone blazer" in _tailoring_veto("Zegna navy jacket", tag=tag), tag


def test_real_jackets_and_full_suits_still_pass_the_blazer_rule():
    for tag in ("XL 54", "L / 52", "44R", "52", "L", "6 / 52", None):
        assert "lone blazer" not in _tailoring_veto("Zegna wool bomber jacket", lone=False, tag=tag), tag
    assert "lone blazer" not in _tailoring_veto("Zegna navy suit 42R", lone=True, tag="7 R 52")
    for title in ("Zegna Su Misura suede jacket", "Zegna Su Misura navy suit 42R", "Zegna wool bomber jacket"):
        assert fast._menswear_shape_reason({"title": title, "size": "L"}, "zegna") is None, title


def test_suit_trousers_named_only_in_the_description():
    for text in ("Matching trousers included, 34 waist, see last photo", "Jacket 42R. Pants 34x32. Worn twice.",
                 "Two piece, great shape", "Pants waist 35 inseam 31", "Navy suit, worn once with a tie. Pants hemmed."):
        assert "lone blazer" not in _tailoring_veto("Zegna wool 42R", lone=True, description=text), text
    for text in ("", "Navy wool, great condition", "Jacket only, no pants", "Looks great with grey dress pants or jeans",
                 "Pairs well with trousers.", "Suit jacket, pants not included", "Wool suit jacket"):
        assert "lone blazer" in _tailoring_veto("Zegna wool 42R", lone=True, description=text), text


# Owner 12-08: a $9 "Peter Millar long sleeve wide plaid flannel" alerted at $45 resale.
def test_flannel_and_plaid_long_sleeves_are_shirts():
    shape = lambda title, brand="peter millar": fast._menswear_shape_reason({"title": title, "size": "L"}, brand, "other")
    for title in ("Peter Millar long sleeve wide plaid flannel", "Men's Peter millar Italian Crafted Flannel XL",
                  "Peter Millar plaid long sleeve", "Peter Millar long sleeve gingham"):
        assert re.search("dress shirt below|flannel shirts are off", shape(title)), title
    for title in ("Peter Millar Navy blue jacket lined with green flannel", "Peter Millar Blue Plaid Quarter-Zip long sleeve",
                  "Peter Millar Crown Sport Flannel Merge Hybrid Jacket", "Peter Millar long sleeve plaid polo",
                  "Peter Millar Navy Checkered Golf Vest", "Peter Millar Long Sleeve Tee"):
        assert "dress shirt below" not in str(shape(title)), title
    assert shape("Zegna plaid long sleeve shirt", "zegna") is None  # top houses' shirts stay wanted
    # "i dont think i need flannels at all from anywhere"
    for title, brand in (("Zegna plaid flannel long sleeve", "zegna"), ("Brunello Cucinelli flannel shirt", "brunello cucinelli"),
                         ("Loro Piana cashmere flannel button up shirt", "loro piana")):
        assert "flannel shirts are off" in shape(title, brand), title
    for title, brand in (("Zegna grey flannel suit 42R", "zegna"), ("Brunello Cucinelli flannel bomber jacket", "brunello cucinelli"),
                         ("Loro Piana flannel wool sweater", "loro piana")):
        assert "flannel" not in str(shape(title, brand)), title
    assert "flannel" in fast._ai_lone_tailoring_reason("Soft plaid flannel shirt", "other", {"title": "Zegna mens L"}, "zegna")
    photo = lambda summary, title="Peter Millar mens L": str(
        fast._ai_lone_tailoring_reason(summary, "other", {"title": title, "size": "L"}, "peter millar"))
    assert "flannels are off" in photo("Standard Peter Millar casual plaid flannel shirt")
    assert "dress shirt below" in photo("Plaid long-sleeve shirt in excellent condition")
    assert "dress shirt below" not in photo("Navy merino sweater worn over a plaid shirt")
    assert "dress shirt below" not in photo("Navy polo shirt")


# Owner 12-08: "crown crafted/gamecocks only, or if it specifically has a crown on the back or front".
@mock.patch.object(fast, "PM_POLOS_OFF", False)  # the rule before 12-21
def test_peter_millar_polos_need_crown_crafted_gamecocks_or_a_visible_crown():
    def plain(title, summary="", **fields):
        return fast._pm_plain_polo_reason({"listing": {"title": title, "size": "L"}, "vinted_brand_key": "peter millar",
                                           "vinted_ai_summary": summary, **fields})
    for title, summary in (("Peter Millar Summer Comfort Polo", ""), ("Peter Millar golf shirt L", ""),
                           ("Peter Millar Performance Size L", "Striped golf polo in good shape"),
                           ("Peter Millar Crown Sport polo", "")):
        assert plain(title, summary), title
        assert plain(title, summary, peter_millar_back_crown_visible=False, vinted_strong_crown=False), title
        assert plain(title, summary, peter_millar_back_crown_visible=True) is None, title
        assert plain(title, summary, vinted_strong_crown=True) is None, title
    assert plain("Peter Millar Crown Crafted Polo") is None
    assert plain("Peter Millar Polo", vinted_strong_premium_reason="Peter Millar raised silver crown") is None
    for text in ("Basic polo shirt without special materials or Crown Crafted features.",
                 "This is a basic polo, not a Crown Crafted piece", "No raised silver crown or cashmere.",
                 "A standard polo rather than the Crown Crafted line"):
        assert plain("Peter Millar Polo", vinted_strong_premium_reason=text), text
    for text in ("Part of the Peter Millar Crown Crafted premium line", "Not a basic polo, this is Crown Crafted",
                 "Raised silver crown on the back, no flaws", "No stains. Crown Crafted label"):
        assert plain("Peter Millar Polo", vinted_strong_premium_reason=text) is None, text
    assert plain("Peter Millar Gamecocks Polo") is None
    assert plain("Peter Millar polo", "Peter Millar polo with South Carolina logo") is None
    for title in ("Peter Millar quarter zip", "Peter Millar sweater vest", "Peter Millar Crown Sport hoodie", "Peter Millar rain jacket"):
        assert plain(title, "Shown layered over a polo") is None, title
    # It is wired into the veto every full and offer alert passes, and other logos still lose.
    result = {"listing": {"title": "Peter Millar polo", "size": "L"}, "vinted_brand_key": "peter millar", "category": "golf",
              "vinted_strong_checked": True, "vinted_strong_counterfeit_indicators": False,
              "vinted_strong_brand_label_visible_and_consistent": True}
    veto = lambda **f: str(fast.VintedFastLane._strong_look_veto_reason(None, {**result, **f}))
    assert "plain Peter Millar polo" in veto()
    assert "plain Peter Millar polo" not in veto(vinted_strong_crown=True)
    assert "third-party logo" in veto(vinted_strong_crown=True, vinted_strong_third_party_logo=True,
                                      vinted_strong_logo_desc="Pebble Beach logo on chest")
