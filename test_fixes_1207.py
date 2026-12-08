"""Owner 12-07: two real finds sold before the ping, and a run of weak alerts."""

import json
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


def test_live_text_feeds_get_most_of_the_request_budget(tmp_path):
    # One slot is ~1 s. Before: these houses 17 s, Purple Label and PM 70 s.
    gaps = _gaps(_lane(tmp_path).schedule)
    assert gaps["feed-text-cucinelli"] <= 11 and gaps["feed-text-loro piana"] <= 11
    assert gaps["feed-text-purple label"] <= 12 and gaps["feed-text-peter millar"] <= 12
    assert gaps["feed-text-zegna"] <= 14 and gaps["feed-text-kiton"] <= 14
    # The brand page never goes over its ~30/min limit, and nothing is dropped.
    assert 3 <= gaps["feed-brands"] <= 6
    assert max(gaps.values()) <= 80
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
    with mock.patch.object(lane, "_ntfy") as ntfy:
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
