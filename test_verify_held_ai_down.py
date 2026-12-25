"""Switch on, photo check down: a held listing must not vanish without any ping."""
import pytest

import ebay_deal_alert as engine
import test_recs_1203_vinted as recs
import test_vinted_fast as t
import vinted_fast as fast
from test_vinted_fast import _no_live_seller_lookup  # noqa: F401


def _down(tmp_path, monkeypatch, limit, age, price=25):
    monkeypatch.setattr(fast, "VINTED_FAST_PING_MAX_AGE_MINUTES", limit)
    real = fast.VintedFastLane._maybe_instant_alert

    def aged(self, result, category):
        self._listed_age_m = {result["listing"]["itemId"]: age}
        return real(self, result, category)
    monkeypatch.setattr(fast.VintedFastLane, "_maybe_instant_alert", aged)
    monkeypatch.setattr(t, "_apparel_ai", lambda *a, **k: None)
    row, send, ntfy = recs._pipe(tmp_path, "Brunello Cucinelli cashmere sweater", price, "knitwear", 300, 300)
    assert row["verdict"] == "NO_AI_BUDGET" and not send.called
    return [c.args for c in ntfy.call_args_list]


def test_switch_off_he_gets_the_fast_ping_and_a_note(tmp_path, monkeypatch):
    assert [p[2] for p in _down(tmp_path, monkeypatch, 0, 600)] == ["5", "3"]


def test_switch_on_he_still_hears_about_it_once(tmp_path, monkeypatch):
    pings = _down(tmp_path, monkeypatch, 10, 600)
    assert len(pings) == 1 and "Couldn't check the photos" in pings[0][1]


def test_scam_shaped_hold_stays_silent(tmp_path, monkeypatch):
    assert _down(tmp_path, monkeypatch, 10, 5000, price=3) == []
