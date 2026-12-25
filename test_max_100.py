"""Owner 12-25: over $100 all-in only a crazy one pings (37% of real sold prices); a coat pings at 40% of used or less."""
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
    monkeypatch.setattr(fast, "VINTED_OVER_MAX_USED_SHARE", float(CONFIG["VINTED_OVER_MAX_USED_SHARE"]))
    monkeypatch.setattr(fast, "VINTED_GAP_COAT_MAX_SOLD_SHARE", float(CONFIG["VINTED_GAP_COAT_MAX_SOLD_SHARE"]))


def test_live_values():
    assert CONFIG["VINTED_MAX_ALL_IN"] == 100 and CONFIG["VINTED_GAP_COAT_MAX_SOLD_SHARE"] == 0.4


@pytest.mark.parametrize(("price", "alerts"), [(75, True), (120, True), (190, True), (240, False)])
def test_a_752_dollar_coat_pings_past_100_but_never_past_250(tmp_path, price, alerts):
    send, _photo, row = _coat(tmp_path, CUCINELLI, price, **KW)
    assert send.called is alerts
    if not alerts:
        assert "over his $100 limit" in row["reason"] or "too dear" in row["reason"] or "over $250 all-in" in row["reason"]


@pytest.mark.parametrize(("cap", "share", "alerts"), [(0, 0, True), (100, 0, False), (100, 0.37, True)])
def test_the_limit_stops_it_and_the_exception_lets_it_through(tmp_path, monkeypatch, cap, share, alerts):
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", cap)
    monkeypatch.setattr(fast, "VINTED_OVER_MAX_USED_SHARE", share)
    send, _photo, _row = _coat(tmp_path, CUCINELLI, 120, **KW)
    assert send.called is alerts


@pytest.mark.parametrize(("title", "item", "blocked"), [
    ("Kiton Napoli navy wool suit 42R", 150, False),  # his example, on $500 used
    ("Kiton Napoli navy wool suit 42R", 180, True),
    ("Canali navy wool suit 42R", 110, True),  # $140 used
    ("Oakton Ltd navy wool suit 42R", 110, True),  # no sold price: never on the AI's guess
])
def test_his_kiton_example(title, item, blocked):
    paid = (item * 1.05 + 0.70 + 4) * 1.08
    result = {"listing": {"title": title}, "estimated_resale_value": 5000, "vinted_expected_paid": paid}
    assert bool(fast._max_all_in_reason(result)) is blocked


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
    assert ("over his $100 limit" in reason) is blocked


def test_instant_ping_obeys_the_limit(tmp_path, monkeypatch):
    sent, _ntfy = recs._instant(tmp_path, 0)
    assert sent
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", 5.0)
    (tmp_path / "b").mkdir()
    sent, ntfy = recs._instant(tmp_path / "b", 0)
    assert not sent and not ntfy.called


def test_weekly_report_ranks_what_missed_on_price():
    import self_audit

    def row(i, reason, paid, title="Zegna wool suit 42R", verdict="REJECTED", **kw):
        return {"item_id": i, "reason": reason, "vinted_expected_paid": paid, "title": title, "verdict": verdict, **kw}
    table = "price table: ~$90 all-in is over half the $160 this sells for used (no AI check)"
    veto = "vinted strong second-look veto: expected paid ${} exceeds 40% of conservative $160 resale"
    rows = [
        row(1, table, 90),
        row(2, "~$178 all-in is over his $100 limit and 36% of the ~$500 used price (needs 35%)", 178, "Kiton suit 42R"),
        row(3, veto.format(70), 70), row(3, veto.format(66), 66),  # same item, cheaper later
        row(4, "size mismatch for saved search", 20),
        row(5, table, 90), row(5, "", 60, verdict="REVIEW", delivered=True),  # it did ping
        row(6, veto.format(65), 65, "Peter Millar vest"),
    ]
    assert [m[2]["item_id"] for m in self_audit.price_misses(rows)] == [2, 3, 1, 6]
    report = self_audit.report_md(self_audit.analyze(rows))
    assert "Missed on price alone: 4" in report and "36% of $500 used | Kiton suit" in report
