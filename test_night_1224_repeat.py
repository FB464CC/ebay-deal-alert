from unittest import mock

import pytest

import vinted_fast as fast
from test_sweep_1202_failures import SEARCH, _lane, _row


def test_block_after_fast_ping_preserves_ping_across_restart(tmp_path):
    first = _lane(tmp_path)
    first._instant_pinged.add('vinted:777')
    with mock.patch.object(first, '_process_item', side_effect=fast.VintedRequestBlocked(429)):
        with pytest.raises(fast.VintedRequestBlocked):
            first._process_queued_item(_row(777), SEARCH, None)
    restarted = _lane(tmp_path)
    restarted._row_price = {}
    restarted._remember_judged_prices()
    assert 'vinted:777' in restarted._instant_pinged


def test_failed_retry_log_does_not_hide_vinted_block(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add('vinted:777')
    with (mock.patch.object(lane, '_process_item', side_effect=fast.VintedRequestBlocked(429)),
          mock.patch.object(lane, '_log_result', side_effect=OSError('disk full'))):
        with pytest.raises(fast.VintedRequestBlocked):
            lane._process_queued_item(_row(777), SEARCH, None)
    assert 'vinted:777' in lane._retry_due
