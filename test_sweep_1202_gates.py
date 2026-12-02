"""Sweep 12-02 gate fixes in the Vinted fast lane. Listings are made up."""
import json
import logging
from unittest import mock

import ebay_deal_alert as engine
import vinted_fast as fast


def _lane(tmp_path):
    return fast.VintedFastLane(
        searches=[],
        state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db",
        run_seconds=1,
    )


# 06-F1: singular "Short" is shorts.
def test_singular_short_is_trousers():
    for title in ("Peter Millar Short", "Peter Millar Salem Performance Short Navy 34"):
        reason = fast._menswear_shape_reason({"title": title, "size": "38"}, "peter millar")
        assert reason and reason.startswith("trousers/shorts are off"), title


def test_short_sleeve_and_short_length_are_not_trousers():
    for title, size in (
        ("Mens pink polo shirt short sleeve size L", "L"),
        ("Peter Millar Short-Sleeved Polo", "L"),
        ("Canali wool overcoat 42 Short", "L"),
        ("Peter Millar Golf Polo Short Size Medium", "M"),
        ("Peter Millar Short Sleev", "L"),
        ("Purple Label Mini‐Check Short‐Sleeve Knit", "L"),
    ):
        reason = fast._menswear_shape_reason({"title": title, "size": size}, "peter millar")
        assert not (reason or "").startswith("trousers"), (title, reason)


# 06-F2: "ZegnaSport" as one word is the diffusion line.
def test_zegnasport_one_word_is_diffusion():
    reason = fast._menswear_shape_reason(
        {"title": "Ermenegildo Zegna Giacca impermeabile ZegnaSport", "size": "M"}, "zegna"
    )
    assert reason == "Z Zegna / Zegna Sport diffusion line, mainline Zegna only"


# 06-F3: the XL dress-shirt rule reads Spanish/Italian/French/German shirt words.
def test_xl_dress_shirt_reads_foreign_shirt_words():
    for title in ("Ermenegildo Zegna Camisa talla XL", "Canali camicia uomo", "Brioni Hemd"):
        assert fast._off_size_reason({"title": title, "size": "XL"}, "other") == (
            "XL dress shirts won't fit (owner 11-18)"
        ), title
    assert fast._off_size_reason({"title": "Zegna camiseta", "size": "XL"}, "other") is None


# 09a-F5: "dress suit/jacket/blazer/sweater/vest" are menswear.
def test_dress_suit_words_are_not_womens_dresses():
    for title in ("Canali dress suit 42R", "Zegna wool dress jacket", "Kiton dress blazer 52",
                  "Peter Millar dress sweater", "Brooks Brothers dress vest"):
        assert fast._off_profile_reason(title) is None, title
    for title in ("Zegna knit dress", "Floral dress with denim jacket", "Dress by Polo Ralph Lauren"):
        assert fast._off_profile_reason(title) == "women's dress, not menswear", title


# 09a-F6: the claimed brand's own logo, described plainly, is not third-party.
def test_own_brand_logo_described_plainly_is_exempt():
    for desc in ("Peter Millar logo on left chest, Peter Millar text on left shoulder",
                 "Peter Millar crown logo embroidered on the left chest"):
        assert fast._exempt_logo_desc(desc, "peter millar") is True, desc
    for desc in ("Pebble Beach logo; rest is Peter Millar",
                 "Peter Millar logo with Mercedes logo on chest",
                 "Mercedes logo beside Peter Millar crown",
                 "Skull and crossbones logo on left chest"):
        assert fast._exempt_logo_desc(desc, "peter millar") is False, desc


def _pm_result(title="Peter Millar Summer Comfort Size L"):
    return {"listing": {"title": title, "price": {"value": "18"}}, "vinted_brand_key": "peter millar",
            "item_price": 18.0, "shipping_cost": 5.0, "category": "golf"}


def _first_look(**extra):
    ai = {"damage_found": False, "weird_logo_found": True, "looks_good": True,
          "counterfeit_suspected": False, "estimated_retail_price": 110,
          "estimated_resale_value": 40, "price_confidence": "medium",
          "summary": "Peter Millar polo shirt in size L."}
    ai.update(extra)
    return ai


# 05-F3: the first look's Gamecocks logo is wanted, not "unwanted logo".
def test_first_look_gamecocks_logo_does_not_reject():
    ai = _first_look(summary="This is a Peter Millar polo shirt in size L. It features the "
                             "University of South Carolina Gamecocks logo.")
    assert fast._merge_ai_result(_pm_result(), ai, "golf") is None


def test_first_look_own_brand_logo_does_not_reject():
    ai = _first_look(logo_desc="Peter Millar crown logo on left chest")
    assert fast._merge_ai_result(_pm_result(), ai, "golf") is None


def test_first_look_other_logos_still_reject():
    for extra in (
        {"logo_desc": "Pinehurst No. 2 logo on chest"},
        {"summary": "Peter Millar polo with a Gamecocks logo and a country club logo."},
        {"logo_desc": "South Carolina Gamecocks logo", "damage_found": True,
         "damage_desc": "large hole on back"},
    ):
        reason = fast._merge_ai_result(_pm_result(), _first_look(**extra), "golf")
        assert reason and reason.startswith("AI photo check found damage or unwanted logo"), extra


# 01-F2: the photo checks see the seller's own title; the brand tag is marked unverified.
def test_strong_prompt_shows_seller_title():
    prompt = fast._vinted_strong_prompt(
        {"listing": {"title": "Peter Millar Brown jacket", "sellerTitle": "Brown jacket"}},
        "Peter Millar",
    )
    assert "Listing title: 'Brown jacket'." in prompt
    assert "Peter Millar Brown jacket" not in prompt


def test_first_photo_check_gets_seller_title_and_unverified_brand_tag(tmp_path):
    lane = _lane(tmp_path)
    listing = {"title": "Peter Millar Brown jacket", "sellerTitle": "Brown jacket", "itemId": "1"}
    with mock.patch.object(engine, "check_photos_with_gemini", return_value=None) as check:
        lane._first_photo_check(listing, "outerwear", None, "q")
    sent = check.call_args.args[0]["title"]
    assert "Peter Millar Brown jacket" not in sent
    assert sent.startswith("Brown jacket") and "unverified: Peter Millar" in sent
    # Unprefixed titles go through unchanged.
    with mock.patch.object(engine, "check_photos_with_gemini", return_value=None) as check:
        lane._first_photo_check({"title": "Peter Millar polo", "sellerTitle": "Peter Millar polo"},
                                "golf", None, "q")
    assert check.call_args.args[0]["title"] == "Peter Millar polo"


# 01-F6: "Peter Miller" titles get the Peter Millar brand key the price table already uses.
def test_peter_miller_spelling_is_peter_millar():
    result = {"listing": {"title": "Peter Miller quilted jacket"}}
    assert fast._vinted_brand_and_floor(result)[0] == "Peter Millar"
    assert result["vinted_brand_key"] == "peter millar"


# 08-F2: the public Actions log shows the outcome and timing, never the item id.
def test_feedback_log_line_has_no_item_id(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(engine, "NTFY_TOPIC", "test-topic")
    lane = _lane(tmp_path)
    lane._alert_watch["vinted:987654321"] = {"title": "A deal", "price": 20, "alert_time": 1000}
    response = mock.Mock(text=json.dumps(
        {"id": "one", "time": 1012, "event": "message", "message": "bought vinted:987654321"}
    ))
    with caplog.at_level(logging.INFO), mock.patch.object(fast.requests, "get", return_value=response):
        lane._poll_feedback({"version": 1, "searches": {}})
    lines = [r.getMessage() for r in caplog.records if "feedback" in r.getMessage()]
    assert lines == ["vinted-fast feedback: bought 12s since alert"]
    assert "987654321" not in caplog.text
