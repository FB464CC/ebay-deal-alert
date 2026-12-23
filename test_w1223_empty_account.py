"""Owner 12-23: "just let me know if/when it breaks": an AI account with no money (HTTP 402)."""
import threading
from unittest import mock

import pytest
import requests

import ebay_deal_alert as engine


@pytest.fixture(autouse=True)
def _fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "spend.db"))
    monkeypatch.setattr(engine, "DB_PATH", str(tmp_path / "seen.db"))
    monkeypatch.setattr(engine, "_AI_ACCOUNT_EMPTY_NOTICED", set())
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def _response(status):
    response = requests.Response()
    response.status_code = status
    return response


def _settle():
    for thread in threading.enumerate():
        if thread is not threading.current_thread() and not thread.daemon:
            thread.join(5)


def test_an_empty_deepseek_account_is_told_once_and_the_alert_still_goes():
    with mock.patch.object(engine, "_send_ntfy_notice", return_value=True) as notice, \
            mock.patch.object(engine.requests, "post", return_value=_response(402)):
        for _run in range(2):
            engine._AI_ACCOUNT_EMPTY_NOTICED.clear()  # a later run of the bot
            verdict = engine._deepseek_alert_sanity_check({"title": "Zegna sweater"}, {}, "knitwear")
            assert verdict["is_complete_item"] is True
            _settle()
    notice.assert_called_once()
    assert "DeepSeek account has no money" in notice.call_args.args[0]
    assert notice.call_args.args[1] == "DeepSeek is out of money"


def test_an_undelivered_notice_is_sent_by_the_next_run():
    with mock.patch.object(engine, "_send_ntfy_notice", side_effect=[False, True]) as notice:
        for _run in range(2):
            engine._AI_ACCOUNT_EMPTY_NOTICED.clear()
            engine._notice_ai_account_empty(_response(402), "OpenRouter")
            _settle()
    assert notice.call_count == 2 and "first Vinted photo check" in notice.call_args.args[0]


@pytest.mark.parametrize("status", [200, 401, 429, 503])
def test_other_answers_say_nothing(status):
    with mock.patch.object(engine, "_send_ntfy_notice") as notice:
        engine._notice_ai_account_empty(_response(status), "DeepSeek")
        _settle()
    notice.assert_not_called()
