"""12-21 audit, trust slice: what a ping says about the deal and the seller."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
import test_vinted_fast as t
from test_recs_1203_vinted import SANE

NEWEST = 3_228_900_000


def _judge(tmp_path, user_id, reviews, price=46):
    """One item through the real _process_item; returns the FAST calls and the full alert."""
    listing, result = t._apparel_listing_result(
        "Loro Piana Cashmere Silk Sweater Mens IT 50", price, "knitwear", "loro piana",
        search_id="vinted-loro-piana")
    result["vinted_user_id"] = user_id
    lane = t._lane(tmp_path)
    lane._cheap_result = mock.Mock(return_value=(listing, result, None))
    lane._newest_user_id, lane._user_rows_seen = NEWEST, 500
    conn = engine.init_db(lane.seen_db_path)
    stats = {"_http_status": 200, "feedback_count": reviews, "feedback_reputation": 1.0 if reviews else 0.0}
    strong = t._passing_strong_result(resale=250)
    with (
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(engine, "check_photos_with_gemini", return_value=t._apparel_ai(250)),
        mock.patch.object(engine, "_deepseek_alert_sanity_check", return_value=SANE),
        mock.patch.object(engine, "send_alert") as send,
        mock.patch.object(fast.VintedFastLane, "_ntfy") as ntfy,
        mock.patch.object(lane, "_run_vinted_strong_vision",
                          side_effect=lambda merged, _s: t._record_mock_strong(lane, merged, strong)),
    ):
        lane._process_item(conn, None, {"user": {"id": user_id}}, {"query": "loro piana"}, None)
    conn.close()
    return ntfy.call_args_list, send


def test_a_days_old_account_under_50_dollars_still_pings_but_says_so(tmp_path):
    # 12-15 charlesgarret (id 3228813477), $46: "new, 0 reviews" was all the ping said.
    fast_pings, send = _judge(tmp_path, 3_228_813_477, 0)
    assert send.called  # a warning, never a block
    alert = send.call_args.args[0]
    assert alert["vinted_seller_note"] == "new, 0 reviews, account only ~0 days old"
    assert "account only ~0 days old" in alert["vinted_alert_details"]
    assert fast_pings[0].args[0].startswith("FAST ")
    assert "NEW SELLER: account only ~0 days old." in fast_pings[0].args[1]
    listing = {**alert["listing"], "platform": "vinted"}
    with mock.patch.object(engine.requests, "post"), \
            mock.patch.object(engine, "telegram_mirror", return_value=None) as mirror:
        engine.send_alert({**alert, "listing": listing})
    assert "NEW ACCOUNT" in mirror.call_args.args[0]


def test_an_older_account_reads_as_before(tmp_path):
    fast_pings, send = _judge(tmp_path, 3_200_000_000, 0)
    assert send.call_args.args[0]["vinted_seller_note"] == "new, 0 reviews"
    assert "days old" not in fast_pings[0].args[1]


def test_unknown_age_says_nothing():
    assert fast._fresh_account_note(NEWEST, NEWEST, 10) == ""
    assert fast._fresh_account_note(None, NEWEST, 500) == ""
