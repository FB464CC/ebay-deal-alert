from unittest import mock

import requests

import ebay_deal_alert as engine


def test_openrouter_credit_exhaustion_does_not_consume_monthly_reservation(monkeypatch):
    monkeypatch.setenv('OPENROUTER_API_KEY', 'test-key')
    response = mock.Mock(status_code=402)
    response.raise_for_status.side_effect = requests.HTTPError(response=response)
    with (mock.patch.object(engine, '_reserve_paid_ai_spend', return_value=True),
          mock.patch.object(engine, '_settle_paid_ai_spend') as settle,
          mock.patch.object(engine, '_notice_ai_account_empty') as notice,
          mock.patch.object(engine.requests, 'post', return_value=response)):
        result = engine._deepseek_alert_sanity_check({'title': 'test'}, {}, 'watches')
    assert result['is_complete_item'] is True
    notice.assert_called_once_with(response, 'OpenRouter')
    settle.assert_called_once_with(engine.AI_PAID_TEXT_RESERVATION_USD, 0.0)
