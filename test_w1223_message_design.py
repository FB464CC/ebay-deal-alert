"""Owner 12-23: pings he can read in a second, and Gamecocks polos pinged before the photo checks."""
import json
import pathlib
from unittest import mock

import pytest

import alert_text
import ebay_deal_alert as engine
import vinted_fast as fast

GOLDEN = json.loads((pathlib.Path(__file__).parent / "golden_1223.json").read_text(encoding="utf-8"))


def _row(title, price, size="L", number=1):
    return {"id": 11_304_000_000 + number, "title": title, "url": f"/items/{number}",
            "price": {"amount": str(price), "currency_code": "USD"},
            "total_item_price": {"amount": str(round(price * 1.05 + 0.7, 2))}, "size_title": size,
            "status": "Very good", "item_box": {"first_line": "Peter Millar"}, "user": {"id": 5},
            "photo": {"url": "https://images.example/y.jpg"}, "photos": []}


@pytest.fixture()
def feed(tmp_path):
    lane = fast.VintedFastLane(
        searches=fast.enabled_vinted_searches(), state_path=tmp_path / "s", seen_db_path=tmp_path / "d.db",
        log_path=tmp_path / "l", main_seen_db_path=tmp_path / "m", sleeper=lambda _s: None)
    conn = engine.init_db(lane.seen_db_path)

    def pings(*rows):
        with mock.patch.object(lane, "_ntfy") as ntfy, \
                mock.patch.object(engine.requests, "get", side_effect=AssertionError("no request may be made")):
            lane._instant_prepass(conn, None, list(rows), "brands", None)
        return [c.args for c in ntfy.call_args_list]
    yield pings
    conn.close()


def test_the_12_23_polo_pings_from_the_feed_row_alone(feed):
    title, body, priority, tags = feed(_row("Peter Millar Gamecocks Polo", 17))[0][:4]
    assert title == "$17 Gamecocks polo, L" and (priority, tags) == ("5", "zap")
    assert body.splitlines()[:2] == ["Pay ~$20 + shipping · sells used ~$40", "Not checked yet: photos, seller"]


@pytest.mark.parametrize("title,price,size", [
    ("Peter Millar Gamecocks polo", 17, "XL"),           # not his size
    ("Peter Millar Gamecocks polo", 35, "L"),            # more than he pays
    ("Peter Millar USC Trojans polo", 12, "L"),          # the other USC
    ("Peter Millar Clemson Tigers polo", 12, "L"),
    ("Peter Millar Gamecocks womens polo", 12, "L"),
    ("Peter Millar Gamecocks quarter zip", 12, "L"),     # he said polos
    ("Peter Millar polo", 8, "L"),                       # plain ones stay off
])
def test_no_fast_ping_for_what_he_does_not_want(feed, title, price, size):
    assert feed(_row(title, price, size)) == []


def _headline(row):
    result = {"listing": {"title": row["title"]}}
    fast._vinted_brand_and_floor(result)
    return alert_text.headline(row["price"], row["title"],
                               None if result["vinted_brand_unnamed"] else result["vinted_brand"], row.get("size"))


def test_every_past_listing_fits_the_lock_screen_with_its_price_and_size():
    for row in GOLDEN:
        line = _headline(row)
        assert len(line) <= alert_text.TITLE_MAX, line
        assert line.startswith(alert_text.money(row["price"]) + " "), line
        size = alert_text.short_size(row.get("size"))
        assert line.endswith(f", {size}") if size else True, line


@pytest.mark.parametrize("title,brand,name", [
    ("Peter Millar Summer Comfort South Carolina Gamecocks Golf Polo", "Peter Millar", "Gamecocks polo"),
    ("Ralph Lauren Purple Label Quarter-Zip Sweater", "Purple Label", "Purple Label quarter zip"),
    ("Daniel Cremieux 40R Brown Loro Piana Wool 3Btn Suit", "Loro Piana", "Daniel Cremieux suit"),  # the mill
    ("Barneys New York camel overcoat", None, "Barneys camel overcoat"),
    ("Brunello Cucinelli", "Brunello Cucinelli", "Cucinelli"),
    ("", None, "item"),
])
def test_long_titles_become_a_few_words(title, brand, name):
    assert alert_text.short_name(title, brand) == name


def test_a_scam_risk_opens_the_headline_and_only_two_catches_sit_on_top():
    result = {"vinted_seller_note": "SCAM RISK: 0-review seller, all 12 closet items priced $46.0 (x); may never ship",
              "vinted_label_cut": True, "vinted_over_owner_max": True}
    found = alert_text.catches(result, ["Pants waist 39: needs tailoring"])
    assert found[0] == "SCAM RISK: no reviews, all 12 of their items cost $46"
    top, small = alert_text.compose("Pay ~$53", found).split("\n\n")
    assert top.splitlines() == ["Pay ~$53", found[0], alert_text.LABEL_CUT]
    assert "$175" in small and "waist 39" in small  # moved down, never dropped
    assert alert_text.scam_lead(result) == "SCAM? "


def test_telegram_bolds_the_headline_and_puts_the_link_before_the_small_print():
    text, entities = alert_text.telegram("$17 Gamecocks polo, L", "Pay ~$20\n\nsmall", "https://v/1", "⚡")
    assert text == "⚡ $17 Gamecocks polo, L\nPay ~$20\n\nhttps://v/1\n\nsmall"
    assert entities == [{"type": "bold", "offset": 0, "length": len("⚡ $17 Gamecocks polo, L")}]
    assert alert_text.telegram("$9 x", "b", None, "🔥")[1][0]["length"] == 7  # an emoji is two units


def test_a_checked_follow_up_says_so():
    result = {"listing": {"title": "Peter Millar Gamecocks Polo", "platform": "vinted", "size": "L"},
              "item_price": 17, "price": 20.03, "vinted_expected_paid": 20.03, "vinted_brand": "Peter Millar",
              "vinted_instant_alerted": True, "estimated_resale_value": 42}
    assert "Checked now: photos and seller look fine" in engine._vinted_alert_text(result)[1]
    result["vinted_seller_note"] = "new, 0 reviews"
    assert "look fine" not in engine._vinted_alert_text(result)[1]
