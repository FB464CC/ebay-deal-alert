"""12-18 check-in fixes: wardrobe-API closet, looser flat-price note, Telegram-only delivery."""
import json
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


def _wardrobe(prices, status="Very good"):
    return {"items": [
        {"id": 100 + n, "title": f"Item {n}", "brand": "Loro Piana",
         "status": status, "price": {"amount": p, "currency_code": "USD"}}
        for n, p in enumerate(prices)
    ]}


def _session(status, body=None):
    resp = mock.Mock(status=status)
    resp.json.return_value = body or {}
    return mock.Mock(get=mock.Mock(return_value=resp))


def test_closet_comes_from_wardrobe_api():
    stats = fast.fetch_vinted_closet(_session(200, _wardrobe(["46.0", "39.99"], "New with tags")), 7)
    assert stats["closet"] == [("100", "Item 0"), ("101", "Item 1")]
    assert stats["closet_brands"] == {"100": "Loro Piana", "101": "Loro Piana"}
    assert stats["closet_new"] == {"100", "101"}
    assert stats["closet_prices"] == ["46.00", "39.99"]


@pytest.mark.parametrize("session", [_session(403), _session(200, {"items": []}), None])
def test_closet_failure_or_empty_is_no_closet(session):
    assert fast.fetch_vinted_closet(session, 7) == {}


def test_flat_note_fires_on_the_charlesgarret_closet():
    # At alert time: five $46 items beside $39.99 and $45.
    stats = {"feedback_count": 0, "closet_prices": ["46.00"] * 5 + ["39.99", "45.00"]}
    assert fast._flat_price_closet_note(stats).startswith(
        "SCAM RISK: 0-review seller, 5 of 7 closet items priced $46.00")
    assert fast._flat_price_closet_note(dict(stats, feedback_count=2)) is None
    mixed = {"feedback_count": 0, "closet_prices": ["46.00", "46.00", "20.00", "30.00"]}
    assert fast._flat_price_closet_note(mixed) is None


def test_with_closet_only_fills_a_missing_closet():
    lane = fast.VintedFastLane.__new__(fast.VintedFastLane)
    lane.stats = {"requests": 0}
    lane._reserve_request = mock.Mock()
    lane.session = _session(200, _wardrobe(["46.0"] * 4))
    item = {"user": {"id": 7}}
    filled = lane._with_closet({"feedback_count": 0}, item)
    assert filled["closet_prices"] == ["46.00"] * 4 and lane.stats["requests"] == 1
    kept = lane._with_closet({"feedback_count": 0, "closet": []}, item)
    assert kept == {"feedback_count": 0, "closet": []} and lane.stats["requests"] == 1
    lane.session = None
    assert lane._with_closet({"feedback_count": 0}, item) == {"feedback_count": 0}


class _Thread:
    def __init__(self, sent):
        self.sent = sent

    def join(self, timeout=None):
        pass


@pytest.mark.parametrize("telegram, raises", [([True], False), ([False], True), (False, True)])
def test_ntfy_429_counts_as_sent_only_when_telegram_got_it(telegram, raises):
    result = {
        "listing": {"itemId": "v1|x|0", "title": "Peter Millar L/S Shirt",
                    "itemWebUrl": "https://www.ebay.com/itm/x", "platform": "ebay"},
        "category": "golf-equipment", "profile": "fast", "price": 10.0, "item_price": 10.0,
        "shipping_cost": 0.0, "shipping_cost_known": True,
    }
    err = engine.requests.exceptions.HTTPError("429 Client Error: Too Many Requests")
    resp = mock.Mock(raise_for_status=mock.Mock(side_effect=err))
    mirror = _Thread(telegram) if telegram else False
    with mock.patch.object(engine, "telegram_mirror", return_value=mirror), \
            mock.patch.object(engine.requests, "post", return_value=resp), \
            mock.patch.object(engine.time, "sleep"):
        if raises:
            with pytest.raises(engine.requests.exceptions.HTTPError):
                engine.send_alert(result)
        else:
            engine.send_alert(result)


def test_telegram_send_reports_delivery(monkeypatch):
    monkeypatch.setattr(engine, "TELEGRAM_CHAT_ID", "42")
    ok = mock.Mock(ok=True, raise_for_status=mock.Mock())
    monkeypatch.setattr(engine.requests, "post", mock.Mock(return_value=ok))
    assert engine._telegram_send("STEAL x") is True
    monkeypatch.setattr(engine.requests, "post", mock.Mock(side_effect=engine.requests.exceptions.ConnectionError()))
    assert engine._telegram_send("STEAL x") is False


def _live_response(status, body):
    """The real class the live session returns: it has .status and no .status_code."""
    custom = pytest.importorskip("scrapling.engines.toolbelt.custom")
    return custom.Response(
        url="https://www.vinted.com/api", content=json.dumps(body).encode(), status=status,
        reason="", cookies={}, headers={"content-type": "application/json"}, request_headers={},
    )


def test_closet_reads_the_live_response_class():
    session = mock.Mock(get=mock.Mock(return_value=_live_response(200, _wardrobe(["46.0", "39.99"]))))
    stats = fast.fetch_vinted_closet(session, 7, {"Authorization": "x"})
    assert [title for _id, title in stats["closet"]] == ["Item 0", "Item 1"]
    assert session.get.call_args.kwargs["headers"] == {"Authorization": "x"}


def test_closet_refused_or_crashed_is_no_closet():
    refused = mock.Mock(get=mock.Mock(return_value=_live_response(403, {})))
    assert fast.fetch_vinted_closet(refused, 7) == {}
    crashed = mock.Mock(get=mock.Mock(side_effect=RuntimeError("curl")))
    assert fast.fetch_vinted_closet(crashed, 7) == {}
