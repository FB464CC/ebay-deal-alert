from unittest import mock

import ebay_deal_alert as engine
from test_sweep_1202_failures import _lane, _listing, _row


def test_retry_then_crash_still_follows_up_fast_ping(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add('vinted:777')
    conn = engine.init_db(lane.seen_db_path)
    result = {'listing': _listing(), 'item_price': 20, 'vinted_retry': 'temporary failure'}
    with mock.patch.object(lane, '_ntfy') as ntfy:
        lane._finish(conn, result, 'vinted:777', 'fp', 21.99, 'temporary failure')
        ntfy.assert_not_called()
        lane._followup_if_silent(_row(777))
    conn.close()
    assert ntfy.call_count == 1
    assert 'your call' in ntfy.call_args.args[1]


def test_delivered_offer_is_not_followed_by_unfinished_warning(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add('vinted:777')
    conn = engine.init_db(lane.seen_db_path)
    result = {'listing': _listing(), 'item_price': 20}
    with mock.patch.object(lane, '_ntfy') as ntfy:
        lane._finish(conn, result, 'vinted:777', 'fp', 21.99,
                     'offer sent', verdict='OFFER_ALERTED')
        lane._followup_if_silent(_row(777))
    conn.close()
    ntfy.assert_not_called()
