"""12-23 long-run simulation: one refusal is one pause, and pings survive a restart exactly once."""
import json
import threading
from datetime import datetime, timedelta, timezone

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

NOW = datetime.now(timezone.utc)
FEED = {"id": "feed-brands", "brand_ids": [1]}
KEY = "vinted:11000000001"


def _item(item_id=11000000001, price=15):
    return {"id": item_id, "title": "Brunello Cucinelli Cashmere Sweater", "url": f"/items/{item_id}",
            "price": {"amount": str(price)}, "photos": [], "photo": {"url": "https://x/a.webp"},
            "item_box": {"first_line": "Brunello Cucinelli"}, "size_title": "L", "user": {"id": 5}}


def _row(**over):
    return {"timestamp": (NOW - timedelta(hours=1)).isoformat(), "item_id": KEY,
            "title": "Brunello Cucinelli Cashmere Sweater", "item_price": 15.0, "verdict": "NO_AI_BUDGET",
            "reason": "no AI budget/provider result", "ai_checked": False, "delivered": False, **over}


@pytest.fixture
def make(tmp_path):
    def build(*rows, **kwargs):
        log = tmp_path / "l.jsonl"
        log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        lane = fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                                   main_seen_db_path=tmp_path / "none.db", log_path=log,
                                   **{"run_seconds": 600, **kwargs})
        lane.pings = []
        lane._ntfy = lambda title, *a, **k: lane.pings.append(title) or True
        lane._remember_judged_prices()
        return lane
    return build


def _prepass(lane):
    conn = engine.init_db(lane.seen_db_path)
    try:
        lane._instant_prepass(conn, None, [_item()], "brands", FEED)
    finally:
        conn.close()
    return lane.pings


def test_one_refusal_with_rows_queued_is_one_pause(make, monkeypatch):
    """Three queued pages refused together: 60 s blind, not 60 s and then 120 s more."""
    now = [0.0]
    lock = threading.Lock()
    pauses, asked, paused = [], [], threading.Event()

    def sleep(seconds):
        if seconds >= 60:
            pauses.append(seconds)
            paused.set()
            for future in list(lane._pipeline_futures):
                future.exception()  # the queued pages are refused during the pause
        with lock:
            now[0] += max(seconds, 0.01)

    lane = make(clock=lambda: now[0], sleeper=sleep, schedule=[("brands", FEED)], run_seconds=300)
    reads = []

    def feed(_search):
        reads.append(now[0])
        now[0] += 1
        if len(reads) == 2:
            return 200, [_item(11000000002 + k, 20 + k) for k in range(3)] + [_item()]
        if len(reads) == 3:
            lane._pipeline_futures[0].exception()  # the first refusal lands during this read
        return 200, [_item()]

    def refuse(_url):
        asked.append(1)
        if len(asked) > 1:
            paused.wait(5)  # the rest are still queued when the pause starts
        return {"_http_status": 403}

    monkeypatch.setattr(lane, "_brand_catalog_request", feed)
    monkeypatch.setattr(lane, "_maybe_poll_feedback", lambda _state: None)
    monkeypatch.setattr(lane, "_heal_models", lambda: None)
    monkeypatch.setattr(engine, "fetch_vinted_item_page_details", refuse)
    lane.run()
    assert pauses == [60]
    assert {f"vinted:{11000000002 + k}" for k in range(3)} <= lane._retry_due  # still owed a check


@pytest.mark.parametrize("over", [
    {"reason": "no AI budget/provider result (retry 1/2 on a later poll: run ended before the photo check)"},
    {"verdict": "DELIVERY_FAILED", "reason": "alert delivery failed after retries: 429"},
])
def test_a_fast_ping_owed_its_check_at_the_end_of_a_run_is_not_sent_twice(make, over):
    assert _prepass(make(_row(vinted_instant_alerted=True, **over))) == []


def test_a_finished_row_or_a_row_never_pinged_can_still_ping_fast(make):
    late = "(retry 1/2 on a later poll: run ended before the photo check)"
    assert len(_prepass(make(_row(reason=late)))) == 1
    assert len(_prepass(make(_row(vinted_instant_alerted=True, reason=late),
                             _row(vinted_instant_alerted=True, verdict="REJECTED", reason="price table: too dear")))) == 1


def test_a_verified_steal_that_never_reached_the_phone_is_looked_at_again(make):
    lane = make(_row(verdict="DELIVERY_FAILED", reason="alert delivery failed after retries: 429", ai_checked=True))
    lane._note_rules({"rules": {"hash": fast._rules_hash(), "since": (NOW - timedelta(hours=40)).isoformat()}})
    conn = engine.init_db(lane.seen_db_path)
    try:
        assert lane._second_looks(conn, [_item()], [], FEED, "brands") == [_item()]
    finally:
        conn.close()


def test_a_steal_whose_retry_did_send_is_left_alone(make):
    lane = make(_row(verdict="DELIVERY_FAILED", reason="alert delivery failed after retries: 429"),
                _row(verdict="REVIEW", reason="", delivered=True))
    assert KEY.removeprefix("vinted:") not in lane._skipped


def test_every_recheck_reason_has_words_for_the_ping():
    import inspect
    import re as _re
    import vinted_fast as fast
    source = inspect.getsource(fast.VintedFastLane._second_look_reason)
    reasons = set(_re.findall(r'return "([^"]+)"', source)) | set(_re.findall(r'else "([^"]+)"', source))
    assert reasons - set(fast._SECOND_LOOK_WORDS) <= {"cheaper after a price skip"}
