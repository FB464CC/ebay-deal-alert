"""12-22: listings that vanished without a verdict in the Vinted lane (made-up listings)."""

import contextlib
import json
import os
import time
from unittest import mock

import pytest
import requests

import ebay_deal_alert as engine
import vinted_fast as fast
from test_sweep_1202_failures import SEARCH, _FakePool, _lane, _listing, _row

KEY = "vinted:1"


@pytest.fixture(autouse=True)
def _no_real_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "ai_spend.db"))
    monkeypatch.setattr(engine, "DB_PATH", str(tmp_path / "engine_seen.db"))
    monkeypatch.setattr(fast, "VINTED_FAST_POLL_SECONDS", 0.01)


def _run(lane, rows, process):
    """One short run whose feed always shows ``rows``; ``process`` replaces the item check."""

    def feed(_search):
        time.sleep(0.01)
        return 200, rows

    with contextlib.ExitStack() as stack:
        for name in ("_instant_prepass", "_peek_brand_feed", "_health_ping", "_maybe_heartbeat",
                     "_maybe_poll_feedback"):
            stack.enter_context(mock.patch.object(lane, name))
        stack.enter_context(mock.patch.object(lane, "_catalog_request", side_effect=feed))
        stack.enter_context(mock.patch.object(lane, "_process_item", side_effect=process))
        stack.enter_context(mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}))
        lane.run()


# --- the price a row was judged at outlives the 40,000-row price memory ------

@pytest.mark.parametrize("remembered", [{}, {"1": 23.0}])
@pytest.mark.parametrize("now,judged", [("23", [KEY]), ("95", [])])
def test_a_cut_is_judged_again_after_the_price_memory_forgot_the_row(tmp_path, remembered, now, judged):
    # The coat was judged at $100; its price then fell out of the memory, or the row came back
    # on a shelf already cut, so $23 was stored as its first price.
    (tmp_path / "state.json").write_text(
        json.dumps({"searches": {"s": {"ids": ["1"]}}, "row_prices": remembered}))
    (tmp_path / "lane.jsonl").write_text(
        json.dumps({"item_id": KEY, "item_price": 100.0, "verdict": "REJECTED"}) + "\n"
        + json.dumps({"item_id": "vinted:x", "item_price": None}) + "\n")
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.3)
    conn = engine.init_db(lane.seen_db_path)
    engine.mark_seen(conn, KEY)
    conn.close()
    got = []
    _run(lane, [_row(1, now)], lambda c, _m, item, *_a: got.append(
        f"vinted:{item['id']}") if engine.is_new(c, KEY) else None)
    assert got == judged


# --- a page that did not load is not a verdict -------------------------------

def _page(lane, conn, **response):
    with (
        mock.patch.object(engine.requests, "get", **response),
        mock.patch.object(lane, "_peek_brand_feed"),
        mock.patch.object(lane, "_reserve_request"),
    ):
        return lane._cheap_result(conn, None, _row(1), SEARCH)


def _http(status):
    reply = requests.Response()
    reply.status_code = status
    return reply


@pytest.mark.parametrize("response", [
    {"side_effect": requests.exceptions.ReadTimeout("read timeout=10")},
    {"return_value": _http(503)},
])
def test_a_page_that_did_not_load_is_read_again_twice(tmp_path, response):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    for _attempt in range(2):
        assert _page(lane, conn, **response) is None
        assert KEY in lane._retry_due and engine.is_new(conn, KEY)
        lane._retry_due.discard(KEY)  # the poll loop requeues it
    assert _page(lane, conn, **response) is not None  # then judged on the row alone, as before
    assert KEY not in lane._retry_due
    conn.close()


def test_a_removed_listing_is_not_read_again(tmp_path):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    assert "already removed" in _page(lane, conn, return_value=_http(404))[2]
    assert not lane._retry_due
    conn.close()


# --- a crash is retried, not dropped -----------------------------------------

def test_a_crashed_check_is_tried_three_times_then_left(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=1.0)
    tries = []

    def boom(*_args):
        tries.append(1)
        raise RuntimeError("boom")

    _run(lane, [_row(1)], boom)
    assert len(tries) == 3


# --- an item still owed a check survives the end of the run ------------------

def test_an_item_owed_a_check_is_new_to_the_next_run(tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    first = _lane(tmp_path, searches=[SEARCH], run_seconds=0.2)
    done = []

    def owed(_conn, _main, item, *_args):
        # Row 1 leaves the page before its retry; row 2 is finished.
        if item["id"] == "1":
            rows[:] = [_row(2)]
            first._retry_due.add(KEY)

    rows = [_row(1), _row(2)]
    _run(first, rows, owed)
    saved = json.loads((tmp_path / "state.json").read_text())["searches"]["s"]["ids"]
    assert "1" not in saved and {"0", "2"} <= set(saved)
    _run(_lane(tmp_path, searches=[SEARCH], run_seconds=0.2), [_row(1), _row(2)],
         lambda _c, _m, item, *_a: done.append(item["id"]))
    assert done == ["1"]


@pytest.mark.parametrize("late", [True, False])
def test_a_photo_check_cut_off_by_the_end_of_the_run_is_not_a_verdict(tmp_path, late):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    listing = _listing("1", title="Seiko automatic watch", price=60)
    result = {"listing": listing, "item_price": 60.0, "category": "poker-chips", "verdict": "REVIEW",
              "search_id": "s"}
    with (
        mock.patch.object(lane, "_cheap_result", return_value=(listing, result, None)),
        mock.patch.object(lane, "_first_photo_check", return_value=None),
        mock.patch.object(lane, "_run_vinted_prescreen", return_value=None),
        mock.patch.object(fast, "_prewarm_listing_images"),
        mock.patch.object(engine, "jev_vinted_score", return_value=None),
    ):
        lane._process_item(conn, None, _row(1), SEARCH, time.monotonic() + (-1 if late else 60))
    assert engine.is_new(conn, KEY) is late
    assert (KEY in lane._retry_due) is late
    conn.close()


@pytest.mark.parametrize("late", [True, False])
def test_a_second_look_cut_off_by_the_end_of_the_run_is_not_a_verdict(tmp_path, late):
    lane = _lane(tmp_path)
    conn = engine.init_db(lane.seen_db_path)
    listing = _listing("1")
    result = {"listing": listing, "item_price": 10.0, "category": "school-gear", "verdict": "REVIEW",
              "search_id": "s"}
    seller = {"_http_status": 200, "feedback_count": 12.0, "feedback_reputation": 1.0, "closet": []}
    with contextlib.ExitStack() as stack:
        for name in ("_merge_ai_result", "_off_profile_reason", "_menswear_shape_reason",
                     "_ai_lone_tailoring_reason", "_price_table_ceiling_reason", "_vinted_apparel_bar_reason",
                     "_pm_steal_only_reason", "_steal_only_size_reason", "_steal_only_reason",
                     "_steal_gate_reason", "_prewarm_listing_images", "_start_sanity"):
            stack.enter_context(mock.patch.object(fast, name, return_value=None))
        stack.enter_context(mock.patch.object(fast, "fetch_vinted_seller_stats", return_value=seller))
        stack.enter_context(mock.patch.object(engine, "jev_vinted_score", return_value=None))
        for name, value in (("_cheap_result", (listing, result, None)), ("_maybe_instant_alert", None),
                            ("_first_photo_check", {"summary": ""}), ("_run_vinted_prescreen", None),
                            ("_run_vinted_strong_vision", None), ("_reserve_request", None)):
            stack.enter_context(mock.patch.object(lane, name, return_value=value))
        lane._process_item(conn, None, _row(1), SEARCH, time.monotonic() + (-1 if late else 60))
        assert lane._run_vinted_strong_vision.called
    assert engine.is_new(conn, KEY) is late
    assert (KEY in lane._retry_due) is late
    conn.close()


# --- a price cut waiting behind a refused request keeps its turn -------------

def test_a_price_cut_behind_a_refused_item_is_kept(tmp_path):
    ids = [str(i) for i in range(1, 10)]
    (tmp_path / "state.json").write_text(json.dumps(
        {"searches": {"s": {"ids": ids}}, "row_prices": {i: 100.0 for i in ids}}))
    ticks = iter(x / 100 for x in range(100_000))
    lane = _lane(tmp_path, searches=[SEARCH], run_seconds=0.5,
                 clock=lambda: next(ticks), sleeper=lambda _s: None)
    pool = _FakePool(fast.VintedRequestBlocked(429))
    submitted = []
    submit = pool.submit
    # 12-24: the row waits in the lane's own queue; the worker call carries no item.
    pool.submit = lambda fn: submitted.extend(j[0]["id"] for j in [*lane._old_jobs, *lane._fresh_jobs]) or submit(fn)
    with mock.patch.object(fast, "ThreadPoolExecutor", lambda *_a, **_k: pool), \
            mock.patch.object(fast, "VINTED_SECOND_LOOKS_QUEUED", 99), \
            mock.patch.object(lane, "_backoff"):
        _run(lane, [_row(i, "10") for i in range(1, 10)], None)
    assert set(submitted) == set(ids)  # the ninth cut was dropped for good


# --- a wanted house's row that no search takes leaves a line -----------------

def test_an_unrouted_brand_feed_row_is_logged(caplog):
    with caplog.at_level("INFO"):
        fast._log_unrouted({**_row(30, "95"), "title": "Tom Ford bomber jacket"}, None)
        fast._log_unrouted({**_row(31), "title": "Seiko 5"}, "seiko")
    lines = [r.getMessage() for r in caplog.records if "unrouted" in r.getMessage()]
    assert len(lines) == 1 and "Tom Ford bomber jacket" in lines[0] and "$95" in lines[0]
