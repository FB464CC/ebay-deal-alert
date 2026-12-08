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


def _kiton(title="Kiton  plaid dress shirt size 16.5", size="16.5 in", paid=44.98, rating="Good Deal"):
    r = {"listing": {"title": title, "size": size, "price": {"value": 39}}, "item_price": 39,
         "category": "other", "deal_rating": rating, "discount_pct": 40, "price_confidence": "medium",
         "liquidity": "medium", "brand_tier": "grab_on_sight", "damage_found": False,
         "counterfeit_suspected": False, "vinted_photo_ai_checked": True, "vinted_price_table": True,
         "estimated_resale_value": 75, "price": paid, "vinted_expected_paid": paid,
         "vinted_strong_checked": True, "vinted_strong_label_other_brand": False,
         "vinted_strong_counterfeit_indicators": False,
         "vinted_strong_brand_label_visible_and_consistent": True,
         "vinted_strong_condition_grade": "excellent", "vinted_strong_flaws_found": [],
         "vinted_strong_estimated_resale_value": 75}
    fast._vinted_brand_and_floor(r)
    return r


def _kiton_blocked(**kwargs):
    r = _kiton(**kwargs)
    return (fast._vinted_apparel_bar_reason(r, "other") or fast._steal_gate_reason(r, "other")
            or fast.VintedFastLane._strong_look_veto_reason(None, r))


def test_kiton_shirts_in_the_owners_collar_alert_as_good_deals():
    # Owner 12-06: the $39 one (40% off) was blocked and sold within hours.
    assert _kiton_blocked() is None
    assert _kiton_blocked(title="Kiton shirt 42/16.5", size="L") is None
    # Anything else keeps the old bar.
    assert "below Great Deal" in _kiton_blocked(title="Kiton dress shirt", size="L")
    assert "below Great Deal" in _kiton_blocked(title="Kiton polo shirt size 16.5")
    assert "below Great Deal" in _kiton_blocked(title="Brioni dress shirt size 16.5")
    assert "below Great Deal" in _kiton_blocked(rating="Fair")
    assert "exceeds 65%" in _kiton_blocked(paid=52)


def _hickey(title="Hickey Freeman Madison 42L Navy Pinstripe Loro Piana Suit", size="42L", paid=97.15, tag=None):
    r = _kiton(title=title, size=size, paid=paid, rating="Fair")
    r.update(estimated_resale_value=350, vinted_strong_estimated_resale_value=125, discount_pct=22,
             search_query='"loro piana" -women', vinted_strong_size_on_tag=tag,
             vinted_ai_summary="Two-piece suit, jacket and trousers")
    fast._cap_to_price_table(r, "estimated_resale_value")
    return r


def _hickey_blocked(**kwargs):
    r = _hickey(**kwargs)
    return (fast._menswear_shape_reason(r["listing"], r["vinted_brand_key"], "other")
            or fast._vinted_apparel_bar_reason(r, "other") or fast._steal_gate_reason(r, "other")
            or fast.VintedFastLane._strong_look_veto_reason(None, r))


def test_hickey_freeman_loro_piana_suits_alert_only_in_42():
    r = _hickey()
    assert r["vinted_brand_key"] == "hickey freeman" and r["estimated_resale_value"] == 125
    assert _hickey_blocked() is None
    assert _hickey_blocked(title="Hickey Freeman Addison Loro Piana Tasmanian Super 150s Wool Suit", size="42R", paid=69) is None
    assert _hickey_blocked(size="52R") is None
    assert _hickey_blocked(tag="42 L") is None
    for size in ("44R", "40R", "42S", "42 Short", "41R"):
        assert "not a 42R/42L" in _hickey_blocked(size=size), size
    assert "not a 42R/42L" in _hickey_blocked(tag="43R")
    assert "not a 40-43" in _hickey_blocked(tag="44R")
    assert "below Great Deal" in _hickey_blocked(paid=101)
    # No blazers (owner 12-06), no other cloth.
    assert "only full suits" in _hickey_blocked(title="Hickey Freeman Loro Piana 100% Cashmere 42R Tan Blazer")
    assert "lone blazer" in _hickey_blocked(title="Hickey Freeman Loro Piana Suit Jacket Mens 42 Blue Wool")
    assert "only full suits" in _hickey_blocked(title="Hickey Freeman navy suit 42R")
