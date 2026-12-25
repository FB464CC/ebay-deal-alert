"""Owner 12-25: no Vinted ping over $100 all-in; a coat pings at 40% of used or less."""
import json
from pathlib import Path
from unittest import mock

import pytest

import vinted_fast as fast
import test_recs_1203_vinted as recs
from test_vinted_gap_coat import _coat

CONFIG = json.loads(Path(fast.__file__).with_name("config.json").read_text(encoding="utf-8"))
CUCINELLI = "Brunello Cucinelli wool overcoat navy 52"
KW = dict(retail=5500, size="52", summary="Navy wool overcoat", brand="Brunello Cucinelli", tag="52",
          confidence="high")


@pytest.fixture(autouse=True)
def _live_limits(monkeypatch, _older_price_limits):
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", float(CONFIG["VINTED_MAX_ALL_IN"]))
    monkeypatch.setattr(fast, "VINTED_GAP_COAT_MAX_SOLD_SHARE", float(CONFIG["VINTED_GAP_COAT_MAX_SOLD_SHARE"]))


def test_live_values():
    assert CONFIG["VINTED_MAX_ALL_IN"] == 100 and CONFIG["VINTED_GAP_COAT_MAX_SOLD_SHARE"] == 0.4


@pytest.mark.parametrize(("price", "alerts"), [(75, True), (120, False), (190, False)])
def test_even_a_752_dollar_coat_stops_at_100(tmp_path, price, alerts):
    send, _photo, row = _coat(tmp_path, CUCINELLI, price, **KW)
    assert send.called is alerts
    assert (row["vinted_expected_paid"] <= 100) is alerts
    if not alerts:
        assert "over his $100 most" in row["reason"]


@pytest.mark.parametrize("cap", [0, 100])
def test_the_limit_is_what_stops_it(tmp_path, monkeypatch, cap):
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", cap)
    send, _photo, _row = _coat(tmp_path, CUCINELLI, 120, **KW)
    assert send.called is (cap == 0)


@pytest.mark.parametrize(("share", "alerts"), [(0.70, True), (0.4, False)])
def test_a_coat_at_60_percent_of_used_is_no_steal(tmp_path, monkeypatch, share, alerts):
    monkeypatch.setattr(fast, "VINTED_GAP_COAT_MAX_SOLD_SHARE", share)
    send, _photo, row = _coat(tmp_path, "Aquascutum wool overcoat navy 42R", 52, retail=500,
                              summary="Navy wool overcoat", brand="Aquascutum")
    assert send.called is alerts
    if not alerts:
        assert "not a true steal (max 40%)" in row["reason"]


@pytest.mark.parametrize(("paid", "blocked"), [(100, False), (100.5, True), (None, False)])
def test_every_bar_and_offer_uses_the_landed_price(paid, blocked):
    assert bool(fast._max_all_in_reason({"vinted_expected_paid": paid})) is blocked
    reason = fast._vinted_apparel_bar_reason({"vinted_expected_paid": paid}, "outerwear")
    assert ("over his $100 most" in reason) is blocked


def test_instant_ping_obeys_the_limit(tmp_path, monkeypatch):
    sent, _ntfy = recs._instant(tmp_path, 0)
    assert sent
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", 5.0)
    (tmp_path / "b").mkdir()
    sent, ntfy = recs._instant(tmp_path / "b", 0)
    assert not sent and not ntfy.called
