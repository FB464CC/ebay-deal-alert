"""Verifier: once two sellers posted the same thing, it stays a scam batch for both."""
from unittest import mock

import ebay_deal_alert as engine
from test_vinted_fast import _lane, _listing_and_result


def _run(tmp_path, users):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    rows = []
    for n, _user in enumerate(users):
        listing, result = _listing_and_result()
        listing["itemId"] = f"vinted:{n}"
        result["listing"] = listing
        rows.append((listing, result, None))
    lane._cheap_result = mock.Mock(side_effect=rows)
    with (
        mock.patch("vinted_fast._lane_strict_seller", return_value=True),
        mock.patch("vinted_fast._seller_trust_reason", return_value=None),
        mock.patch("vinted_fast.fetch_vinted_seller_stats", return_value={"feedback_count": 50}),
        mock.patch.object(lane, "_run_vinted_prescreen", return_value=None),
        mock.patch.object(lane, "_maybe_instant_alert", return_value=False),
        mock.patch.object(lane, "_finish") as finish,
    ):
        for user in users:
            lane._process_item(conn, None, {"user": {"id": user}}, {"query": "x", "id": "s"}, None)
    conn.close()
    return ["scam batch" in str(c) for c in finish.call_args_list]


def test_first_seller_posting_again_after_the_second_seller_is_still_the_batch(tmp_path):
    assert _run(tmp_path, [7, 8, 7]) == [False, True, True]


def test_one_seller_closet_dump_is_judged(tmp_path):
    assert _run(tmp_path, [7, 7, 7]) == [False, False, False]


def test_all_different_sellers(tmp_path):
    assert _run(tmp_path, [7, 8, 9, 8]) == [False, True, True, True]
