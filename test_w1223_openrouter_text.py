"""12-23: the last whole-item check runs on OpenRouter, since the DeepSeek account is empty."""
import json
from unittest import mock

import pytest
import requests

import ebay_deal_alert as engine
import vinted_fast as fast


@pytest.fixture(autouse=True)
def _spend(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "spend.db"))
    monkeypatch.setattr(engine, "DB_PATH", str(tmp_path / "seen.db"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "ds-key")


def _reply(verdict, cost=0.00004):
    reply = mock.Mock(status_code=200)
    reply.json.return_value = {"choices": [{"message": {"content": json.dumps(verdict)}}], "usage": {"cost": cost}}
    return reply


def _check(reply):
    with mock.patch.object(engine.requests, "post", **reply) as post:
        verdict = engine._deepseek_alert_sanity_check({"title": "Seiko strap only"}, {}, "watches")
    return verdict, post


def test_it_asks_openrouter_once_and_books_the_real_cost():
    with mock.patch.object(engine, "_settle_paid_ai_spend") as settle:
        verdict, post = _check({"return_value": _reply(
            {"is_complete_item": False, "is_part_or_accessory": True, "reason": "only a strap"})})
    assert verdict == {"is_complete_item": False, "is_part_or_accessory": True, "reason": "only a strap"}
    assert post.call_count == 1 and post.call_args.args[0] == engine.OPENROUTER_CHAT_URL
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer or-key"
    settle.assert_called_once_with(engine.AI_PAID_TEXT_RESERVATION_USD, 0.00004)


@pytest.mark.parametrize("reply", [
    {"side_effect": requests.exceptions.Timeout()}, {"return_value": mock.Mock(status_code=200, json=lambda: {})}])
def test_an_outage_never_blocks_a_deal(reply):
    verdict, _post = _check(reply)
    assert verdict["is_complete_item"] is True and verdict["is_part_or_accessory"] is False


def test_the_monthly_limit_still_stops_it():
    with mock.patch.object(engine, "AI_PAID_MONTHLY_BUDGET_USD", 0.0):
        verdict, post = _check({"return_value": _reply({})})
    post.assert_not_called()
    assert verdict["is_complete_item"] is True


def test_without_an_openrouter_key_it_is_still_deepseek(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY")
    _verdict, post = _check({"return_value": _reply({"is_complete_item": True})})
    assert post.call_args.args[0].startswith(engine.DEEPSEEK_BASE_URL)


def test_the_skip_ping_does_not_name_the_ai():
    assert fast._plain_skip({"reason": "DeepSeek sanity check: only a strap"}) == "not the whole item: only a strap"


def test_a_retired_model_falls_to_the_next_one():
    gone = mock.Mock(status_code=400)
    good = _reply({"is_complete_item": False, "is_part_or_accessory": True, "reason": "only a strap"})
    verdict, post = _check({"side_effect": [gone, good]})
    assert verdict["is_part_or_accessory"] is True
    assert post.call_args.kwargs["json"]["models"] == engine.OPENROUTER_TEXT_MODELS[1:]
