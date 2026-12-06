"""Owner 12-06: one missing button is a note, own-logo wording, gate telemetry,
self-chaining poll lane."""
import json
import pathlib

import yaml

import ebay_deal_alert as engine
import test_recs_1203_vinted as recs
import vinted_fast as fast


def test_one_missing_button_is_light_damage():
    for text in (
        "A button is missing from the left cuff.",
        "missing button snap on the right front pocket. The seller states there is no other damage.",
        "missing one collar button", "one cuff button missing", "light pilling and a missing button",
    ):
        assert fast._light_damage_only(text), text
    for text in (
        "missing buttons", "two missing buttons", "missing two buttons", "every button is missing",
        "two buttons are missing", "missing button and a small hole", "missing button, broken zipper",
        "missing belt", "a button is missing and there is a stain on the front",
    ):
        assert not fast._light_damage_only(text), text


def test_missing_button_reaches_the_owner_as_a_note():
    result = {"listing": {"title": "Ermenegildo Zegna shirt 16.5"}, "vinted_brand_key": "zegna"}
    ai = {"damage_found": True, "damage_desc": "A button is missing from the left cuff",
          "weird_logo_found": False, "summary": "Zegna blue gingham shirt"}
    category = next(iter(fast.VINTED_APPAREL_CATEGORIES))
    reason = fast._merge_ai_result(result, ai, category)
    assert not (reason or "").startswith("AI photo check found damage")
    assert any("button is missing" in note for note in fast._owner_notes(result))


def test_own_logo_with_a_describing_word_is_exempt():
    for desc in ("Reflective Peter Millar flag logo on the left chest",
                 "Small embroidered Peter Millar crown logo on the chest"):
        assert fast._exempt_logo_desc(desc, "peter millar"), desc
    for desc in ("Embroidered Wickham Park logo on a Peter Millar polo",
                 "Small Peter Millar logo with Mercedes logo on chest",
                 "Mercedes Peter Millar logo on chest", "Embroidered logo on the left chest"):
        assert not fast._exempt_logo_desc(desc, "peter millar"), desc


def test_held_fast_ping_is_logged_without_the_listing(tmp_path, caplog):
    with caplog.at_level("INFO", logger=fast.logger.name):
        sent, ntfy = recs._instant(tmp_path, fast.VINTED_SCAM_STALE_MINUTES + 2000)
    assert not sent and not ntfy.called
    held = [r.getMessage() for r in caplog.records if "instant held" in r.getMessage()]
    assert len(held) == 1 and "Polo" not in held[0] and "vinted.com" not in held[0]


def test_seller_signals_reach_the_decision_log(tmp_path):
    path = tmp_path / "log.jsonl"
    fields = {"vinted_seller_reviews": 0, "vinted_seller_note": "new, 0 reviews",
              "vinted_listing_age_m": 3523, "vinted_instant_held": True,
              "vinted_scam_gate_match": True, "vinted_closet_gate_match": True}
    engine.append_alert_log(
        {"listing": {"itemId": "vinted:1", "title": "x"}, "verdict": "REJECTED", "item_price": 7.0, **fields},
        delivered=False, log_path=path,
    )
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert {key: row.get(key) for key in fields} == fields


def test_poll_lane_starts_its_next_run():
    flow = yaml.safe_load(pathlib.Path(".github/workflows/poll.yml").read_text(encoding="utf-8"))
    chain = flow["jobs"]["chain"]
    assert chain["if"].startswith("always()") and set(chain["needs"]) == {"gate", "poll"}
    assert "gh workflow run poll.yml" in chain["steps"][0]["run"]
    assert flow["permissions"]["actions"] == "write"
    assert flow["concurrency"]["cancel-in-progress"] is False


def test_parfums_bags_never_reach_the_menswear_alerts():
    # Owner 12-06: a $45 "Ermenegildo Zegna Parfums" gift-with-purchase duffel alerted.
    for title in ("Ermenegildo Zegna Parfums black weekender duffel bag.", "Tom Ford perfumes", "Zegna colognes"):
        reason = fast._menswear_shape_reason({"title": title}, "ermenegildo zegna", "other")
        assert reason == "fragrance/beauty/packaging item in a menswear search", title
        assert fast._VINTED_INSTANT_SKIP_WORDS.search(title), title
