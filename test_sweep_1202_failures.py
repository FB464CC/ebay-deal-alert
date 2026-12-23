"""Sweep 12-02: failure handling in the Vinted fast lane (made-up listings)."""

import json
import logging
import os
import threading
import time
from concurrent.futures import Future
from unittest import mock

import pytest
import requests

import ebay_deal_alert as engine
import platforms as marketplaces
import vinted_fast as fast


SEARCH = {"id": "s", "query": "peter millar polo", "max_price": 30, "platforms": ["vinted"]}
GOOD_SELLER = {"_http_status": 200, "feedback_count": 12.0, "feedback_reputation": 1.0,
               "item_count": 20.0}


def _lane(tmp_path, **kwargs):
    kwargs.setdefault("run_seconds", 1)
    return fast.VintedFastLane(
        searches=kwargs.pop("searches", []),
        state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db",
        **kwargs,
    )


def _row(item_id, price="10"):
    return {"id": str(item_id), "title": f"Peter Millar polo {item_id}",
            "price": {"amount": price}, "total_item_price": {"amount": price},
            "url": f"https://www.vinted.com/items/{item_id}", "user": {"id": 5}}


def _listing(item_id="777", title="Peter Millar Polo Size M", price=20):
    return marketplaces.make_listing(
        "vinted", item_id, title, price, f"https://www.vinted.com/items/{item_id}",
        image_url="https://images.example/main.jpg", shipping=1.99, size="M",
    )


@pytest.fixture(autouse=True)
def _no_real_ledger(tmp_path, monkeypatch):
    # Never touch the repo's ai_spend.db / seen_items.db.
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "ai_spend.db"))
    monkeypatch.setattr(engine, "DB_PATH", str(tmp_path / "engine_seen.db"))


# --- F4: one bad item must never end the run or blind the lane ------------

class _FakePool:
    """Queues futures without running them; the 8th submit fails the 1st."""

    def __init__(self, exc):
        self.exc, self.futures = exc, []

    def submit(self, _fn, *_args, **_kwargs):
        future = Future()
        self.futures.append(future)
        if len(self.futures) == 8:
            self.futures[0].set_exception(self.exc)
        return future

    def shutdown(self, wait=True):
        for future in self.futures:
            if not future.done():
                future.set_result(None)


@pytest.mark.parametrize("exc", [fast.VintedRequestBlocked(429), RuntimeError("sqlite boom")])
def test_full_queue_failure_backs_off_at_most_once_and_run_continues(tmp_path, exc):
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    ticks = iter(x / 100 for x in range(100_000))
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.5,
                 clock=lambda: next(ticks), sleeper=lambda _s: None)
    rows = [_row(i) for i in range(1, 10)]
    polls = []
    with (
        mock.patch.object(fast, "ThreadPoolExecutor", lambda *_a, **_k: _FakePool(exc)),
        mock.patch.object(lane, "_catalog_request",
                          side_effect=lambda _s: polls.append(1) or (200, rows)),
        mock.patch.object(lane, "_instant_prepass"),
        mock.patch.object(lane, "_peek_brand_feed"),
        mock.patch.object(lane, "_health_ping"),
        mock.patch.object(lane, "_maybe_heartbeat"),
        mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.object(lane, "_backoff") as backoff,
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
    ):
        lane.run()  # must not raise
    expected = 1 if isinstance(exc, fast.VintedRequestBlocked) else 0
    assert backoff.call_count == expected
    assert len(polls) > 3  # the lane kept polling after the failure


# --- F12: a pipeline error still follows up a FAST ping --------------------

def test_pipeline_error_still_follows_up_a_fast_ping(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add("vinted:5")
    with (
        mock.patch.object(lane, "_process_item", side_effect=RuntimeError("boom")),
        mock.patch.object(lane, "_ntfy") as ntfy,
    ):
        with pytest.raises(RuntimeError):
            lane._process_queued_item(_row(5), SEARCH, None)
    assert ntfy.call_count == 1
    assert "your call" in ntfy.call_args.args[1]


def test_blocked_item_is_retried_not_followed_up(tmp_path):
    lane = _lane(tmp_path)
    lane._instant_pinged.add("vinted:5")
    with (
        mock.patch.object(lane, "_process_item", side_effect=fast.VintedRequestBlocked(429)),
        mock.patch.object(lane, "_ntfy") as ntfy,
    ):
        with pytest.raises(fast.VintedRequestBlocked):
            lane._process_queued_item(_row(5), SEARCH, None)
    ntfy.assert_not_called()


# --- F8: a failed send is not recorded as sent ------------------------------

def test_ntfy_reports_a_failed_send(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "NTFY_TOPIC", "test-topic")
    lane = _lane(tmp_path)
    with (
        mock.patch.object(fast.requests, "post",
                          side_effect=requests.exceptions.ConnectionError("503")),
        mock.patch.object(fast.time, "sleep"),
    ):
        assert lane._ntfy("t", "m", "3", "x") is False
    with mock.patch.object(fast.requests, "post"):
        assert lane._ntfy("t", "m", "3", "x") is True
    # A loud alert's Telegram copy went out: resending would duplicate it.
    with (
        mock.patch.object(fast.requests, "post",
                          side_effect=requests.exceptions.ConnectionError("503")),
        mock.patch.object(fast.time, "sleep"),
        mock.patch.object(engine, "telegram_mirror", return_value=True),
    ):
        assert lane._ntfy("t", "m", "4", "x") is True


def _offer(lane, conn, delivered):
    listing = _listing()
    result = {"listing": listing, "item_price": 20.0, "vinted_brand": "Peter Millar",
              "verdict": "REVIEW", "search_id": "vinted-peter-millar"}
    view = {"item_price": 12.0, "price": 15.0, "vinted_conservative_resale_value": 60.0}
    sanity = Future()
    sanity.set_result({"is_part_or_accessory": False, "is_complete_item": True})
    with (
        mock.patch.object(lane, "_ntfy", return_value=delivered),
        mock.patch.object(lane, "_counter_ceiling", return_value=None),
        mock.patch.object(fast, "_owner_notes", return_value=[]),
    ):
        sent = lane._send_offer_alert(conn, result, view, "message", "golf", {}, SEARCH,
                                      None, sanity)
        verdict = "OFFER_ALERTED" if sent else "REJECTED"
        lane._finish(conn, result, listing["itemId"], "fp", 21.99, "not a steal at list",
                     verdict=verdict)
    rows = conn.execute("SELECT COUNT(*) FROM offer_alerts").fetchone()[0]
    return sent, rows, engine.is_new(conn, listing["itemId"])


def test_undelivered_offer_alert_takes_no_slot_and_can_alert_again(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    fast._offer_slot_open(conn, "Great Deal", "message")  # creates the table
    sent, rows, unseen = _offer(lane, conn, delivered=False)
    assert (sent, rows, unseen) == (False, 0, True)
    assert "vinted:777" in lane._retry_due
    assert "vinted:777" not in lane._alerted_item_ids
    # Delivered on the retry: one slot, marked seen, never sent again.
    sent, rows, unseen = _offer(lane, conn, delivered=True)
    conn.close()
    assert (sent, rows, unseen) == (True, 1, False)


def _gift(lane, conn, delivered):
    item = {**_row(9), "title": "Keenray Towel Warmer", "status": "New with tags",
            "price": {"amount": "20"}, "total_item_price": {"amount": "21.70"}}
    listing = marketplaces._vinted_item_to_listing(item)
    fast._set_listing_shipping(listing, 0.0)
    result = {"listing": listing, "item_price": 20.0, "category": "gift"}
    with (
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=dict(GOOD_SELLER)),
        mock.patch.object(lane, "_ntfy", return_value=delivered),
    ):
        lane._gift_alert(conn, item, listing, result, "fp", 21.7)
    return result.get("verdict"), engine.is_new(conn, listing["itemId"])


def test_undelivered_gift_alert_is_not_logged_alerted_and_can_alert_again(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    verdict, unseen = _gift(lane, conn, delivered=False)
    assert verdict != "ALERTED" and unseen
    assert "vinted:9" in lane._retry_due
    verdict, unseen = _gift(lane, conn, delivered=True)
    conn.close()
    assert verdict == "ALERTED" and not unseen


# --- F7: a refused OpenRouter call refunds its reservation -----------------

def _openrouter(lane, outcome):
    response = mock.Mock()
    if isinstance(outcome, int):
        response.raise_for_status.side_effect = requests.exceptions.HTTPError(
            response=mock.Mock(status_code=outcome, text="busy"))
        post = mock.patch.object(fast.requests, "post", return_value=response)
    else:
        post = mock.patch.object(fast.requests, "post", side_effect=outcome)
    with (
        post,
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"}),
        mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=True),
        mock.patch.object(engine, "_settle_paid_ai_spend") as settle,
    ):
        assert lane._openrouter_strong_look("p", [(b"x", "image/jpeg")], None,
                                            model="m") is None
    return settle


@pytest.mark.parametrize("status", [429, 503])
def test_refused_openrouter_call_refunds_its_reservation(tmp_path, status):
    settle = _openrouter(_lane(tmp_path), status)
    settle.assert_called_once_with(engine.AI_PAID_VISION_RESERVATION_USD, 0.0)


def test_timed_out_openrouter_call_stays_charged(tmp_path):
    settle = _openrouter(_lane(tmp_path), requests.exceptions.Timeout("slow"))
    settle.assert_not_called()


# --- F3: a transient AI outage retries the item on a later poll ------------

def _strong_look(lane, reserve_ok, gemini_exc):
    result = {"listing": _listing(), "item_price": 20.0, "category": "golf"}
    with (
        mock.patch.object(engine, "_configured_gemini_api_keys", return_value=["k"]),
        mock.patch.object(engine, "_collect_listing_image_urls", return_value=["u"]),
        mock.patch.object(engine, "_download_listing_image", return_value=(b"x", "image/jpeg")),
        mock.patch.object(engine, "_make_gemini_inline_part", return_value={}),
        mock.patch.object(lane, "_openrouter_strong_look", return_value=None),
        mock.patch.object(engine, "_reserve_paid_ai_spend", return_value=reserve_ok),
        mock.patch.object(engine, "_settle_paid_ai_spend"),
        mock.patch.object(engine, "_call_gemini_json", side_effect=gemini_exc),
    ):
        assert lane._run_vinted_strong_vision(result, None) is None
    return result


def _unavailable(lane, conn, result):
    lane._finish(conn, result, "vinted:777", "fp", 21.99,
                 f"STRONG_LOOK_UNAVAILABLE: {result['vinted_strong_unavailable_reason']}",
                 verdict="STRONG_LOOK_UNAVAILABLE")
    return engine.is_new(conn, "vinted:777")


def test_provider_outage_retries_twice_then_marks_seen(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    outage = requests.exceptions.HTTPError(response=mock.Mock(status_code=503))
    for _attempt in range(2):
        assert _unavailable(lane, conn, _strong_look(lane, True, outage))
        assert "vinted:777" in lane._retry_due
        lane._retry_due.discard("vinted:777")  # the poll loop requeues it
    assert not _unavailable(lane, conn, _strong_look(lane, True, outage))
    assert "vinted:777" not in lane._retry_due
    conn.close()


def test_spent_monthly_budget_is_a_permanent_drop(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    assert not _unavailable(lane, conn, _strong_look(lane, False, None))
    lane._finish(conn, {"listing": _listing("778")}, "vinted:778", "fp", 21.99,
                 "no AI budget/provider result", verdict="NO_AI_BUDGET")
    assert not engine.is_new(conn, "vinted:778")
    assert not lane._retry_due
    conn.close()


def test_retried_outage_sends_one_not_checked_ping(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    lane._instant_pinged.add("vinted:777")
    outage = requests.exceptions.HTTPError(response=mock.Mock(status_code=503))
    with (
        mock.patch.object(lane, "_ntfy") as ntfy,
        mock.patch.object(lane, "_followup_numbers", side_effect=lambda _r, words, **_k: words),
    ):
        for _attempt in range(3):
            _unavailable(lane, conn, _strong_look(lane, True, outage))
    conn.close()
    assert [c.args[1] for c in ntfy.call_args_list] == ["Couldn't check the photos: your call"]


def test_deferred_item_is_picked_up_from_a_later_normal_poll(tmp_path, monkeypatch):
    monkeypatch.setattr(fast, "VINTED_FAST_POLL_SECONDS", 0.01)
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=1.0)
    polls, attempts = [], []

    def feed(_search):
        polls.append(1)
        time.sleep(0.01)
        return 200, [_row(1)]

    def process(conn, _main, item, _search, _hard_stop):
        attempts.append(len(polls))
        if not engine.is_new(conn, "vinted:1"):
            return
        result = {"listing": _listing("1"), "item_price": 10.0, "vinted_retry": "HTTP 503",
                  "vinted_strong_unavailable_reason": "HTTP 503 after primary/fallback"}
        lane._finish(conn, result, "vinted:1", "fp", 11.99, "STRONG_LOOK_UNAVAILABLE: HTTP 503",
                     verdict="STRONG_LOOK_UNAVAILABLE")

    with (
        mock.patch.object(lane, "_catalog_request", side_effect=feed),
        mock.patch.object(lane, "_instant_prepass") as prepass,
        mock.patch.object(lane, "_peek_brand_feed"),
        mock.patch.object(lane, "_process_item", side_effect=process),
        mock.patch.object(lane, "_health_ping"),
        mock.patch.object(lane, "_maybe_heartbeat"),
        mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
    ):
        lane.run()
    # First try plus two retries, each from a different poll's rows.
    assert len(attempts) == 3, attempts
    assert attempts == sorted(set(attempts))
    # Only the first sighting is new: no second FAST ping for a retry.
    assert sum(len(c.args[2]) for c in prepass.call_args_list) == 1


# --- F14: a member-page outage is retried, a real answer is not ------------

def _watch_item(lane, conn, stats):
    listing = _listing("888", "Omega Seamaster watch", 40)
    result = {"listing": listing, "item_price": 40.0, "category": "watches",
              "verdict": "REVIEW", "search_id": "vinted-omega"}
    lane._cheap_result = mock.Mock(return_value=(listing, result, None))
    with (
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(fast, "_price_table_ceiling_reason", return_value=None),
    ):
        lane._process_item(conn, None, {"user": {"id": 5}}, {"id": "vinted-omega"}, None)
    return result.get("reason"), engine.is_new(conn, "vinted:888")


@pytest.mark.parametrize("stats", [{}, {"_http_status": 502}])
def test_member_page_outage_retries_a_watch(tmp_path, stats):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    reason, unseen = _watch_item(lane, conn, stats)
    conn.close()
    assert "seller history unavailable" in reason and unseen
    assert "vinted:888" in lane._retry_due


def test_member_page_not_found_still_rejects_a_watch(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    reason, unseen = _watch_item(lane, conn, {"_http_status": 404})
    conn.close()
    assert "seller history unavailable" in reason and not unseen
    assert not lane._retry_due


# --- F2: the reseller-closet gate gets the brand key, log-only first -------

def _closet_item(lane, conn, caplog, finish_reasons):
    listing = _listing("31", "Zegna Baseball Cap", 20)
    result = {"listing": listing, "item_price": 20.0, "category": "school-gear",
              "verdict": "REVIEW", "search_id": "vinted-zegna-hat"}
    ids = [str(40 + i) for i in range(5)]
    stats = dict(GOOD_SELLER, closet=[(i, "Baseball Cap with Side Metal Logo") for i in ids],
                 closet_brands={i: "Ermenegildo Zegna" for i in ids}, closet_new=set(ids))
    lane._cheap_result = mock.Mock(return_value=(listing, result, None))
    with (
        mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "x"}),
        mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=stats),
        mock.patch.object(fast, "_price_table_ceiling_reason", return_value=None),
        mock.patch.object(fast, "_fresh_account_reason", return_value="stop here"),
        mock.patch.object(lane, "_finish", side_effect=lambda *a, **_k: finish_reasons.append(a[5])),
        caplog.at_level(logging.INFO, logger=fast.logger.name),
    ):
        lane._process_item(conn, None, {"user": {"id": 5}}, {"id": "x"}, None)


def test_closet_gate_shadow_logs_and_lets_the_item_continue(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(fast, "VINTED_CLOSET_GATE_ENFORCE", False)
    lane, reasons = _lane(tmp_path), []
    conn = engine.init_db(lane.seen_db_path)
    _closet_item(lane, conn, caplog, reasons)
    conn.close()
    assert reasons == ["stop here"]
    lines = [r.getMessage() for r in caplog.records if "closet-gate shadow" in r.getMessage()]
    # Owner 12-03 (sweep rec #22): no title in the public log, a salted item hash.
    assert len(lines) == 1
    assert lines[0].startswith("vinted-fast closet-gate shadow: would hold $20.00 vinted-zegna-hat #")
    assert "Cap" not in lines[0]


def test_closet_gate_enforced_rejects_with_its_reason(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(fast, "VINTED_CLOSET_GATE_ENFORCE", True)
    lane, reasons = _lane(tmp_path), []
    conn = engine.init_db(lane.seen_db_path)
    _closet_item(lane, conn, caplog, reasons)
    conn.close()
    assert len(reasons) == 1 and reasons[0].startswith("reseller closet: 5 other Zegna hats")


def test_closet_gate_production_call_passes_the_brand_key(tmp_path, caplog):
    lane, reasons = _lane(tmp_path), []
    conn = engine.init_db(lane.seen_db_path)
    with mock.patch.object(fast, "_closet_reseller_reason", return_value=None) as gate:
        _closet_item(lane, conn, caplog, reasons)
    conn.close()
    assert gate.call_args.args[3] == "zegna"


# --- 09c-F3: the lane sends the AI-budget-exhausted notice once ------------

def test_budget_exhausted_notice_is_sent_once_across_loop_passes(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "NTFY_TOPIC", "test-topic")
    monkeypatch.setattr(engine, "_PAID_AI_BUDGET_EXHAUSTION", {
        "month": "2026-12", "reserved_usd": 10.0, "calls": 900, "cap_usd": 10.0,
        "required_usd": 0.01, "exhausted": True, "reset_at": None,
        "event_key": "2026-12:10.000000",
    })
    ticks = iter(x / 100 for x in range(100_000))
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.5,
                 clock=lambda: next(ticks), sleeper=lambda _s: None)
    polls = []
    with (
        mock.patch.object(lane, "_catalog_request",
                          side_effect=lambda _s: polls.append(1) or (200, [])),
        mock.patch.object(lane, "_health_ping"),
        mock.patch.object(lane, "_maybe_heartbeat"),
        mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.object(engine.requests, "post") as post,
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
    ):
        lane.run()
    assert len(polls) >= 2
    titles = [c.kwargs["headers"]["Title"] for c in post.call_args_list]
    assert titles.count("[AI BUDGET EXHAUSTED]") == 1, titles
