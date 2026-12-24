from unittest import mock

import ebay_deal_alert as engine
from test_sweep_1202_failures import SEARCH, _lane
from test_w1222_fix_silent import _run


def test_new_lane_run_does_not_reuse_previous_budget_exhaustion(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, '_PAID_AI_BUDGET_EXHAUSTION', {
        'exhausted': True, 'event_key': 'stale', 'cap_usd': 1, 'reserved_usd': 1,
        '_ledger_paths': ('a-previous-ledger.db',),
    })
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.1)
    with mock.patch.object(engine, '_notify_paid_ai_budget_exhausted_once') as notify:
        _run(lane, [], None)
    notify.assert_not_called()


def test_new_budget_exhaustion_is_still_notified(tmp_path, monkeypatch):
    import time
    snapshot = {'exhausted': True, 'event_key': 'current', 'cap_usd': 1, 'reserved_usd': 1}
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.15)

    def feed(_search):
        engine._PAID_AI_BUDGET_EXHAUSTION = snapshot
        time.sleep(0.01)
        return 200, []

    monkeypatch.setattr(engine, '_PAID_AI_BUDGET_EXHAUSTION', None)
    with (mock.patch.object(lane, '_catalog_request', side_effect=feed),
          mock.patch.object(lane, '_instant_prepass'),
          mock.patch.object(lane, '_health_ping'),
          mock.patch.object(lane, '_maybe_heartbeat'),
          mock.patch.object(lane, '_maybe_poll_feedback'),
          mock.patch.object(engine, '_notify_paid_ai_budget_exhausted_once') as notify,
          mock.patch.dict('os.environ', {'OPENROUTER_API_KEY': ''})):
        lane.run()
    notify.assert_called_once_with(snapshot)
