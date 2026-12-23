"""12-23: what the phone messages say (built by the real code, nothing is sent)."""
import re
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


def _lane(tmp_path):
    return fast.VintedFastLane(
        searches=[], state_path=tmp_path / "s", seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "m.db", schedule=[],
        sleeper=lambda s: None)


def _result(title, price=64, **extra):
    listing = {"itemId": "vinted:1", "title": title, "platform": "vinted", "size": "L",
               "itemWebUrl": "https://www.vinted.com/items/1-x", "price": {"value": price}}
    listing["description"] = extra.pop("description", "")
    return {"listing": listing, "item_price": price, "shipping_cost": 5.0, "price": price + 9,
            "vinted_expected_paid": price + 9, "vinted_strict_apparel": True, "deal_rating": "Steal",
            "discount_pct": 62, "estimated_resale_value": 196, "vinted_conservative_resale_value": 196,
            "vinted_conservative_discount_pct": 62, "vinted_brand": "Canali", **extra}


def _sent(result):
    with mock.patch.object(engine, "requests") as req, mock.patch.object(engine, "telegram_mirror"):
        req.exceptions.RequestException = Exception
        engine.send_alert(result, feedback_item_id="vinted:1")
    call = req.post.call_args.kwargs
    return call["headers"]["Title"], call["data"].decode()


@pytest.mark.parametrize("title, description, line", [
    ("Canali wool coat", "Worn twice. Length 42 inches.",
     'Ask: "What is it armpit to armpit, laid flat?" 22.5 to 23.5 inches fits you.'),
    ("Canali wool coat", 'Length 42, pit to pit: 23.5" and clean',
     'Seller says "pit to pit: 23.5"". 22.5 to 23.5 inches fits you.'),
    ("Canali wool coat", "23 inches armpit to armpit",
     'Seller says "23 inches armpit to armpit". 22.5 to 23.5 inches fits you.'),
    ("Canali wool coat", "chest 23 in", 'Seller says "chest 23 in". 22.5 to 23.5 inches fits you.'),
    ("Canali wool coat", "One chest pocket, 2 buttons. Size 42",
     'Ask: "What is it armpit to armpit, laid flat?" 22.5 to 23.5 inches fits you.'),
    ("Zegna gray suit", "Dad's suit",
     'Ask: "What is the jacket armpit to armpit, and the trouser waist?"'),
    ("Zegna gray suit 42R", "waist 34", 'Ask: "What is the jacket armpit to armpit, laid flat?"'),
    ("Zegna cashmere sweater", "", ""),
])
def test_coats_and_suits_say_what_to_ask(title, description, line):
    assert fast._fit_line(_result(title, description=description)) == line


def test_ask_line_is_near_the_top_and_replaces_the_vague_note():
    result = _result("Canali wool overcoat", search_id="vinted-canali")
    result["vinted_fit_line"] = fast._fit_line(result)
    with mock.patch.object(fast, "_owner_notes", return_value=["listed only as L: ask if it is a 42"]):
        assert "ask if it is a 42" not in fast._alert_details(result)
    assert _sent(result)[1].splitlines()[1].startswith("Ask: ")


def test_gap_coat_numbers_agree_and_the_source_is_vinted():
    result = _result("Barneys New York overcoat", 23, vinted_gap_coat=True, vinted_gap_off_retail_pct=97,
                     vinted_gap_retail=1200, vinted_gap_retail_source="AI guess", vinted_gap_used=149,
                     estimated_resale_value=90)
    body = _sent(result)[1]
    assert "[VINTED] $23" in body and "[AI guess]" not in body
    assert "resale ~$149" in body and "$90" not in body
    assert "AI estimate only" not in fast._alert_details(result)


@pytest.mark.parametrize("extra, line", [
    ({"vinted_seller_note": "SCAM RISK: 0-review seller"}, "SCAM RISK: check the seller before you pay."),
    ({"vinted_over_owner_max": True}, "Over your $175 max: ~$73 all-in at list."),
])
def test_risky_or_over_max_pings_do_not_say_buy_now(extra, line):
    body = _sent(_result("Canali sweater", **extra))[1]
    assert "Buy now at list" not in body and line in body


def test_no_made_up_premium_line():
    assert "premium" not in _sent(_result("Canali sweater"))[1]


def test_maker_name_is_the_house_not_the_ai_sentence():
    result = _result("Salvatore Ferragamo leather briefcase",
                     visible_brand_evidence="A maker label is visible inside the bag")
    fast._vinted_brand_and_floor(result)
    result["vinted_alert_item"] = fast._vinted_item_label(result)
    title, body = _sent(result)
    assert title.startswith("GREAT DEAL Ferragamo $64")
    assert body.startswith("GREAT DEAL: Ferragamo leather briefcase - ")
    nameless = _result("Wool overcoat navy", visible_brand_evidence="A label is visible")
    fast._vinted_brand_and_floor(nameless)
    title, body = _sent(nameless)
    assert title.startswith("GREAT DEAL $64") and "A label is visible" not in body


def test_zegna_name_is_not_split():
    result = _result("Ermenegildo Zegna orange sweater", vinted_brand="Zegna", vinted_brand_key="zegna")
    assert fast._vinted_item_label(result) == "orange sweater"


def test_price_cut_and_recheck_pings_say_why_now(tmp_path):
    lane = _lane(tmp_path)
    item = {"id": 5, "title": "Canali coat", "price": {"amount": "45"}}
    lane._row_price["5"] = 190.0
    lane._price_cuts(engine.init_db(lane.seen_db_path), [item], [])
    lane._listed_age_m = {"vinted:5": 9 * 1440}
    assert lane._age_line("vinted:5") == "Price cut: was $190, now $45. Listed ~9 days ago"
    assert fast._age_note(9 * 1440) == "Listed ~9 days ago, just resurfaced (bumped or price cut)"
    source = open(fast.__file__, encoding="utf-8").read()
    reasons = set(re.findall(r'return "((?:never got|rules changed|seller edited)[^"]*)"', source))
    assert reasons and reasons <= set(fast._SECOND_LOOK_WORDS)


def test_recheck_ping_names_its_reason(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    lane._skipped["6"] = {"title": "Canali coat", "verdict": "REJECTED", "reason": "x",
                          "timestamp": "2026-12-20T00:00:00+00:00", "item_price": 64}
    lane._rules_since = fast._parse_utc("2026-12-22T00:00:00+00:00")
    item = {"id": 6, "title": "Canali coat", "price": {"amount": "64"}, "url": "https://www.vinted.com/items/6-x"}
    with mock.patch.object(lane, "_free_reason", return_value=None):
        assert lane._second_looks(conn, [item], [], {"id": "s"}, "search")
    assert "rule that has since changed" in lane._age_line("vinted:6")


@pytest.mark.parametrize("reason, words", [
    ("vinted strong second-look veto: expected paid $23.436 exceeds 40% of conservative $57.5 resale",
     "price too high: ~$23 all-in is over 40% of its ~$57 used value"),
    ("blocked by steal-quality gate: loro piana/cucinelli bar: deal_rating 'Great Deal' below Steal",
     "at this price it is only a Great Deal, not a steal"),
    ("vinted strong second-look veto: condition grade fair below good: ['small stain', 'collar yellowing']",
     "fair condition: small stain, collar yellowing"),
    ("vinted menswear bar: AI resale $15 below $30 brand floor", "worth only ~$15 used"),
    ("vinted strong second-look veto: garment label names a different brand: reads 'Biani'",
     "the label is another brand: reads 'Biani'"),
    ("size mismatch", "size mismatch"),
])
def test_skip_ping_reason_in_plain_words(reason, words):
    assert fast._plain_skip({"reason": reason}) == words


def test_skip_ping_names_the_flaw():
    result = _result("Loro Piana sweater")
    reason = fast._merge_ai_result(result, {
        "damage_found": True, "damage_desc": "moth holes on front", "summary": "Gray sweater"}, "menswear-tops")
    assert reason == "AI photo check found damage or unwanted logo: Gray sweater"  # the log is unchanged
    assert fast._plain_skip({**result, "reason": reason}) == "damage or a logo in the photos: moth holes on front"


def test_check_unfinished_has_price_and_size_and_reaches_telegram(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add("vinted:7")
    with mock.patch.object(lane, "_ntfy") as ntfy:
        lane._followup_if_silent({"id": 7, "title": "Zegna", "price": {"amount": "25"}, "size_title": "L"})
    assert ntfy.call_args.args[1].endswith("\n$25 list · L")
    assert ntfy.call_args.kwargs["silent_mirror"] is True
