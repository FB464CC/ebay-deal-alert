"""The owner's own verdicts on real listings, run through the live Vinted lane.

golden_1223.json: one row per listing he judged. Each goes in as a raw catalogue
row and takes the live path: _route, then _process_item (free checks, FAST ping,
photo check, second look). Only the network and the two AI answers are stubbed:
from the decision log where it has them ("answers": "log"), else plausible ones
("answers": "assumed"), so an assumed row really tests the rules around the AI.

expect: ping = a FAST ping, an alert or an offer alert; look = at least opened and
photo-checked; skip = no alert (and no FAST ping either when "fast" is false).
A later verdict wins: change the row here when he changes his mind. "open": he has
not yet said whether the rule behind it should change, so a mismatch is only reported.
"""
import json
import pathlib
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

ROWS = json.loads((pathlib.Path(__file__).parent / "golden_1223.json").read_text(encoding="utf-8"))
SELLERS = {"proven": (40.0, 1.0, 30.0), "new": (0.0, 0.0, 3.0)}


def _row_id(row):
    return f"{row['expect']}-{row['title'][:45]}-{row['price']:g}"


def run_row(row, tmp_path):
    """(FAST ping?, alert or offer?, photo-checked?, last logged reason)"""
    price, fee = row["price"], round(row["price"] * 0.05 + 0.70, 2)
    item = {
        "id": 11_000_000_001, "title": row["title"], "url": "/items/11000000001",
        "price": {"amount": str(price)}, "total_item_price": {"amount": str(price + fee)},
        "size_title": row.get("size"), "status": row.get("status", "Very good"),
        "user": {"id": 100_000_000, "login": "someone"},
        "photo": {"url": "https://images.example/main.jpg", "is_main": True}, "photos": [],
        "item_box": {"first_line": row["tag"]},
    }
    reviews, stars, items = SELLERS[row.get("seller", "proven")]
    page = {"_http_status": 200, "description": row.get("desc", ""), "image_urls": [],
            "catalog_path": row.get("catalog", ["Men"]), "seller_feedback_count": int(reviews),
            "shipping_price": row.get("ship", 0.0)}
    seller = {"_http_status": 200, "feedback_count": reviews, "feedback_reputation": stars,
              "item_count": items, "given_item_count": items}
    photo = {
        "damage_found": False, "damage_desc": "", "weird_logo_found": False, "looks_good": True,
        "counterfeit_suspected": False, "counterfeit_reason": "", "summary": "", "visible_brand_evidence": "",
        "estimated_retail_price": 300, "estimated_resale_value": 60, "price_confidence": "medium",
        "liquidity": "medium", **row.get("photo", {})}
    second = {
        "brand_label_visible_and_consistent": True, "brand_label_reason": "The neck label is readable.",
        "counterfeit_indicators": False, "counterfeit_reason": "", "condition_grade": "excellent",
        "flaws_found": [], "premium_desirable_piece": False, "premium_reason": "",
        "estimated_resale_value": photo["estimated_resale_value"], "size_on_tag": None,
        "third_party_logo_found": False, "logo_desc": "", **row.get("second", {})}
    lane = fast.VintedFastLane(
        state_path=tmp_path / "state.json", seen_db_path=tmp_path / "seen.db", log_path=tmp_path / "log.jsonl",
        main_seen_db_path=tmp_path / "none.db", sleeper=lambda _s: None)
    lane._peek_brand_feed = lambda *a, **k: None
    if row.get("newacct"):  # member ids are sequential, so the newest ones are hours old
        item["user"]["id"], lane._newest_user_id, lane._user_rows_seen = 3_000_000_000, 3_000_000_100, 10_000
    search = lane._route(item, row.get("feed"))  # no feed = the brand feed
    if search is None:
        return False, False, False, "no saved search takes it"
    conn = engine.init_db(lane.seen_db_path)
    with (
        mock.patch.dict("os.environ", {"TYPESAFE_API_KEY": ""}),
        mock.patch.object(fast, "VINTED_PRESCREEN_MAX_PER_RUN", 0),
        mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=page),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=seller),
        mock.patch.object(engine, "_configured_gemini_api_keys", return_value=["x"]),
        mock.patch.object(engine, "_download_listing_image", return_value=(b"x", "image/jpeg")),
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value={
            "is_complete_item": True, "is_part_or_accessory": False, "reason": ""}),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(lane, "_first_photo_check", return_value=photo) as look,
        mock.patch.object(lane, "_openrouter_strong_look", return_value=second),
        mock.patch.object(lane, "_ntfy") as ntfy,
    ):
        lane._process_item(conn, None, item, search, None)
        conn.close()
    logged = json.loads((tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    titles = [str(c.args[0]) for c in ntfy.call_args_list]
    pinged = any(t.startswith("FAST") for t in titles)
    return pinged, send.called or logged["verdict"] == "OFFER_ALERTED", look.called, logged["reason"]


@pytest.mark.parametrize("row", ROWS, ids=_row_id)
def test_owner_verdict(row, tmp_path):
    fast_ping, alert, opened, reason = run_row(row, tmp_path)
    if row.get("open") and alert != (row["expect"] == "ping"):
        pytest.xfail(f"open question: {row['why']}")
    said = f"{row['date']}: {row['why']} | bot: {reason}"
    if row["expect"] == "ping":
        assert fast_ping or alert, said
    elif row["expect"] == "look":
        assert opened, said
    else:
        assert not alert, said
        assert not (fast_ping and row.get("fast") is False), "FAST ping: " + said


# The rules the rows above turned up (W1223).
@pytest.mark.parametrize("tag,collar", [
    ("43 17", 17), ("39 15 1/2", 15.5), ("41 16", 16), ("41 / 16", 16), ("42 16 1/2 L", 16.5), ("42 16½", 16.5),
    ("16.5 32/33", 16.5), ("15.5 34/35", 15.5), ("L", None), ("52", None), ("42R", None), ("7 R 54", None),
    ("XL 54", None), ("32/32", None), ("43", None), ("61o11 140", None),
])
def test_collar_printed_on_a_neck_label(tag, collar):
    assert fast._tag_collar(tag) == collar


def _gamecocks(price, title="Peter Millar Gamecocks Polo", summary="Gamecocks polo", **over):
    return {"expect": "", "title": title, "tag": "Peter Millar", "size": "L", "price": price,
            "photo": {"summary": summary, "estimated_resale_value": 40}, **over}


def test_gamecocks_get_five_dollars_more_and_no_further(tmp_path):
    assert run_row(_gamecocks(21), tmp_path)[1]  # $24.57 all-in
    (tmp_path / "b").mkdir()
    assert not run_row(_gamecocks(23), tmp_path / "b")[1]  # $26.84


def test_unnamed_peter_millar_is_opened_for_a_gamecocks_logo_only(tmp_path):
    plain = _gamecocks(18, "Peter Millar Summer Comfort Size L", "Blue striped polo")
    _fast, alert, opened, _why = run_row(plain, tmp_path)
    assert opened and not alert
    for i, row in enumerate((_gamecocks(23, "Peter Millar Summer Comfort Size L"),  # too dear even for Gamecocks
                             _gamecocks(18, "Peter Millar Polo Size L"),  # polos are off by title
                             _gamecocks(18, "Peter Millar quarter zip L"))):
        (tmp_path / str(i)).mkdir()
        assert not run_row(row, tmp_path / str(i))[2], row["title"]


def test_a_mascot_holding_a_golf_club_is_not_a_club_logo():
    assert fast._exempt_logo_desc("Gamecocks Cocky mascot swinging a golf club on the left chest", "peter millar")
    for desc in ("Oakmont golf club logo", "Gamecocks logo and a golf club logo", "South Carolina Golf Club crest",
                 "Bear holding a golf club"):
        assert not fast._exempt_logo_desc(desc, "peter millar"), desc
