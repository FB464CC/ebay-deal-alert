from unittest import mock

import vinted_fast as fast
from test_w1223_choices import _blocked


def test_undelivered_block_notice_can_be_retried(tmp_path):
    pauses = [(10000.0 - 900 * n, 890) for n in range(1, 5)]
    lane = _blocked(tmp_path, pauses)
    state = {'searches': {}}
    with mock.patch.object(lane, '_ntfy', side_effect=[False, True]) as ntfy:
        lane._maybe_blocked_notice(state)
        lane._blocked_notice.result()
        assert 'blocked_notice_sent' not in state
        assert 'blocked_notice_sent' not in fast._load_state(lane.state_path)
        lane._maybe_blocked_notice(state)
        lane._blocked_notice.result()
        lane._maybe_blocked_notice(state)
    assert ntfy.call_count == 2
    assert 'blocked_notice_sent' in fast._load_state(lane.state_path)
