"""Owner 12-23: a temporary watch for one Breville espresso knock box (~$15), Christmas gift."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

NOW = "2026-12-24"


@pytest.fixture(autouse=True)
def _on():
    # The watch is temporary: these cover its logic after it is switched off too.
    with mock.patch.dict(fast.KNOCK_BOX, {"enabled": True, "max_manual": 20, "max_automatic": 45, "until": "9999-01-01"}):
        yield


def _item(title="Breville Knock Box 10", brand="Breville", price="15", status="Very good"):
    return {
        "id": "10953454097", "title": title, "brand_title": brand, "size_title": "",
        "status": status, "price": {"amount": price},
        "total_item_price": {"amount": str(float(price) * 1.05 + 0.70)},
        "url": "https://www.vinted.com/items/10953454097", "user": {"id": 5, "login": "s"},
        "photo": {"url": "https://images.example/main.jpg", "is_main": True,
                  "high_resolution": {"timestamp": 1_700_000_000}},
        "photos": [],
    }


@pytest.mark.parametrize("title,brand", [
    ("Breville Knock Box 10", "Breville"), ("Espresso knockbox stainless", "Breville"),
    ("Breville knock-box mini", ""), ("Like new Breville knock box", "Breville"),
    ("Breville knock box only", "Breville"), ("BREVILLE BCB100 stainless", "Breville"),
    ("Breville Puck Sucker Automatic Knock Box", "Breville"), ("The puck sucker", "Breville"),
])
def test_real_breville_boxes_match(title, brand):
    assert fast._knock_box_search(_item(title, brand), NOW)["id"] == fast.KNOCK_BOX_SEARCH_ID


@pytest.mark.parametrize("title,brand", [
    ("Espresso coffee knock box", "Homee"), ("Knock box for Breville espresso", "IKAPE"),
    ("Knock box compatible with Breville", "Breville"), ("Breville puck sucker 54mm adapter", "Breville"),
    ("Breville puck sucker replacement battery cover", "Breville"), ("Breville smart grinder", "Breville"),
    ("Breville knock box, empty box", "Breville"),
])
def test_other_makers_parts_and_machines_do_not(title, brand):
    assert fast._knock_box_search(_item(title, brand), NOW) is None


def test_it_turns_itself_off():
    with mock.patch.dict(fast.KNOCK_BOX, {"until": "2027-01-31"}):
        assert fast._knock_box_search(_item(), "2027-01-31")
        assert fast._knock_box_search(_item(), "2027-02-01") is None
    with mock.patch.dict(fast.KNOCK_BOX, {"enabled": False}):
        assert fast._knock_box_search(_item(), NOW) is None


def test_caps_are_all_in():
    r = fast._knock_box_reason
    assert r("Breville knock box", "Very good", 15, 0) is None
    assert "over the $20" in r("Breville knock box", "New with tags", 15, 5)
    assert r("Breville Puck Sucker", "Good", 35, 3) is None
    assert "over the $45" in r("Breville Puck Sucker Automatic Knock Box", "Very good", 75, 0)
    assert "below good" in r("Breville knock box", "Satisfactory", 5, 0)


def _run(tmp_path, item, stats):
    lane = fast.VintedFastLane(
        searches=[], state_path=tmp_path / "state.json", seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl", main_seen_db_path=tmp_path / "missing-main.db",
        run_seconds=1, sleeper=lambda _s: None,
    )
    conn = engine.init_db(lane.seen_db_path)
    page = {"_http_status": 200, "catalog_path": ["Home", "Kitchen"], "description": "Works great", "shipping_price": 0.0}
    with (
        mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=page),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(lane, "_ntfy") as ntfy,
        mock.patch.object(lane, "_finish", wraps=lane._finish) as finish,
    ):
        lane._process_item(conn, None, item, fast._knock_box_search(item, NOW), None)
    conn.close()
    return ntfy, finish


@pytest.mark.parametrize("title,price,words", [
    ("Breville Knock Box 10", "15", "~$34 new"), ("Breville Puck Sucker", "38", "58 mm")])
def test_alert_goes_out(tmp_path, title, price, words):
    ntfy, finish = _run(tmp_path, _item(title, price=price), {"_http_status": 200, "feedback_count": 0})
    assert ntfy.called, finish.call_args
    assert words in ntfy.call_args.args[1] and "0 reviews" in ntfy.call_args.args[1]


def test_live_feed_is_a_background_one():
    # Never a full slot: the menswear feeds keep their pace.
    assert all(f.get("background") and f.get("category") == "gift"
               for f in fast.VINTED_TEXT_FEEDS if f["query"] == "breville")
