"""12-22: one ntfy 429 lost the weekly digest on Telegram too."""
import pytest
import requests

import ebay_deal_alert as engine
import self_audit


def _refuse(*a, **k):
    raise requests.exceptions.HTTPError("429")


def test_telegram_still_gets_the_digest_when_ntfy_refuses(monkeypatch):
    sent = []
    monkeypatch.setattr(requests, "post", _refuse)
    monkeypatch.setattr(engine, "NTFY_TOPIC", "t")
    monkeypatch.setattr(engine, "TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setattr(engine, "TELEGRAM_CHAT_ID", "1")
    monkeypatch.setattr(engine, "_telegram_send", lambda *a, **k: sent.append(a[0]) or True)
    self_audit.send("Title", "body")
    assert sent == ["Title\nbody"]


def test_nothing_delivered_is_an_error(monkeypatch):
    monkeypatch.setattr(requests, "post", _refuse)
    monkeypatch.setattr(engine, "NTFY_TOPIC", "t")
    monkeypatch.setattr(engine, "TELEGRAM_BOT_TOKEN", "")
    with pytest.raises(requests.exceptions.RequestException):
        self_audit.send("Title", "body")
