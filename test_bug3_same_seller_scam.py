"""One seller's two alike listings are not a scam batch; two sellers' are."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
from test_vinted_fast import _lane, _listing_and_result


@pytest.mark.parametrize("second_user,photo_checks", [(7, 2), (8, 1)])
def test_scam_batch_needs_a_second_seller(tmp_path, second_user, photo_checks):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    first, second = _listing_and_result(), _listing_and_result()
    second[0]["itemId"] = "v|second"
    second[1]["listing"] = second[0]
    lane._cheap_result = mock.Mock(side_effect=[(*first, None), (*second, None)])
    with (
        mock.patch("vinted_fast._lane_strict_seller", return_value=True),
        mock.patch("vinted_fast._seller_trust_reason", return_value=None),
        mock.patch("vinted_fast.fetch_vinted_seller_stats", return_value={"feedback_count": 50}, create=True),
        mock.patch.object(lane, "_run_vinted_prescreen", return_value=None),
        mock.patch.object(lane, "_maybe_instant_alert", return_value=False),
        mock.patch.object(lane, "_finish") as finish,
    ):
        for user in (7, second_user):
            lane._process_item(conn, None, {"user": {"id": user}}, {"query": "x", "id": "s"}, None)
    conn.close()
    scam = [c for c in finish.call_args_list if "scam batch" in str(c)]
    assert len(scam) == 2 - photo_checks
