from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

import vinted_fast as fast

ET = ZoneInfo("America/New_York")
# 11-29 log: "ALERTED $6.86 vinted-zegna-polo | Polo Ermenegildo Zegna"
POLO = {"estimated_resale_value": 75.0, "vinted_strong_estimated_resale_value": 40.0,
        "vinted_expected_paid": 8.374}
STALE = 3524


def test_scam_gate_predicate():
    assert fast._scam_gate_holds(0, STALE, POLO)
    assert fast._scam_gate_holds(0.0, STALE, POLO)  # Vinted sends floats
    assert not fast._scam_gate_holds(0, 30, POLO)  # fresh listing
    assert not fast._scam_gate_holds(30, STALE, POLO)  # proven seller
    assert not fast._scam_gate_holds(None, STALE, POLO)  # no seller lookup
    assert not fast._scam_gate_holds(0, None, POLO)  # age unknown
    at_40_pct = {**POLO, "vinted_expected_paid": 0.40 * 57.5}
    assert not fast._scam_gate_holds(0, STALE, at_40_pct)
    assert not fast._scam_gate_holds(0, STALE, {"vinted_expected_paid": 8.374})  # no resale
    # The bot's own conservative figure wins when present.
    assert not fast._scam_gate_holds(0, STALE, {**POLO, "vinted_conservative_resale_value": 40.0})


def _lane(tmp_path):
    return fast.VintedFastLane(
        searches=[], state_path=tmp_path / "state.json", seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl", main_seen_db_path=tmp_path / "missing.db",
        run_seconds=1,
    )


def _polo_result():
    listing = {"itemId": "vinted:1", "title": "Polo Ermenegildo Zegna",
               "itemWebUrl": "https://www.vinted.com/items/1"}
    return {**POLO, "item_price": 6.86, "listing": listing, "vinted_seller_reviews": 0.0}


def test_scam_gate_shadow_logs_and_still_alerts(tmp_path, caplog):
    lane = _lane(tmp_path)
    lane._listed_age_m = {"vinted:1": STALE}
    with caplog.at_level("INFO", logger=fast.logger.name):
        assert lane._scam_gate(_polo_result()) is False
    # Owner 12-03 (sweep rec #22): the public log carries a salted item hash only.
    assert ("vinted-fast scam-gate shadow: would hold $6.86 "
            f"{fast._item_hash('vinted:1')}") in caplog.text
    assert "Polo" not in caplog.text and "vinted.com" not in caplog.text


def test_scam_gate_enforced_holds_full_and_offer(tmp_path, monkeypatch):
    monkeypatch.setattr(fast, "VINTED_SCAM_GATE_ENFORCE", True)
    lane = _lane(tmp_path)
    lane._listed_age_m = {"vinted:1": STALE}
    assert lane._scam_gate(_polo_result()) is True
    # Offer path: the hold flag turns the item's finish into the scam reason.
    result = {**_polo_result(), "vinted_scam_hold": True}
    with mock.patch.object(fast.engine, "mark_seen"), mock.patch.object(lane, "_log_result"):
        lane._finish(None, result, "vinted:1", "fp", 7.0, "some bar", verdict="REJECTED")
    assert result["verdict"] == "REJECTED"
    assert result["reason"] == fast.VINTED_SCAM_GATE_REASON


def _at(hour, minute=0, day=29):
    return datetime(2026, 11, day, hour, minute, tzinfo=ET)


def test_heartbeat_once_after_9pm_with_counts(tmp_path):
    lane = _lane(tmp_path)
    state = lane._state = fast._load_state(lane.state_path)
    lane._count_alert("verified", now=_at(14, 5))
    lane._count_alert("offer", now=_at(15))
    lane._count_alert("message", now=_at(16))
    lane._count_alert("instant", now=_at(18, 7))
    lane._count_alert("gift", now=_at(19))  # not a steal push
    with mock.patch.object(lane, "_note") as ntfy:
        lane._maybe_heartbeat(state, now=_at(20, 59))
        ntfy.assert_not_called()
        lane._maybe_heartbeat(state, now=_at(21, 0))
        lane._maybe_heartbeat(state, now=_at(23, 30))
    ntfy.assert_called_once()
    title, body, priority = ntfy.call_args.args[:3]
    assert title == "Steals: 4 alerts today"
    assert body.startswith("Last at 6:07 PM ET")
    assert "Full alerts 1 · offer alerts 2 · FAST pings 1" in body
    assert priority == "3"
    assert ntfy.call_args.kwargs["silent_mirror"] is True
    # A restart (fresh lane, state from disk) does not resend.
    again = _lane(tmp_path)
    with mock.patch.object(again, "_note") as ntfy:
        again._maybe_heartbeat(fast._load_state(again.state_path), now=_at(22))
    ntfy.assert_not_called()


def test_heartbeat_zero_alerts_and_yesterdays_counts(tmp_path):
    lane = _lane(tmp_path)
    state = lane._state = fast._load_state(lane.state_path)
    lane._count_alert("verified", now=_at(10, day=28))
    with mock.patch.object(lane, "_note") as ntfy:
        lane._maybe_heartbeat(state, now=_at(21, 15))
    title, body = ntfy.call_args.args[:2]
    assert title == "Steals: 0 alerts today"
    assert body.startswith("No alerts today. Bot is running.")


def test_heartbeat_failure_never_raises(tmp_path):
    lane = _lane(tmp_path)
    with mock.patch.object(lane, "_note", side_effect=RuntimeError("boom")):
        lane._maybe_heartbeat({}, now=_at(21))
