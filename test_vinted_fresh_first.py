"""A fresh listing is judged before the old rows already waiting for the verdict worker."""

import json
import threading
import time
from unittest import mock

import vinted_fast as fast


def _row(item_id):
    return {"id": item_id, "title": "Peter Millar polo", "price": {"amount": "10"}}


def test_fresh_listing_jumps_queued_old_rows(tmp_path):
    search = {"id": "s", "query": "peter millar polo", "platforms": ["vinted"]}
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    lane = fast.VintedFastLane(
        searches=[search], state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db", log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db", run_seconds=1,
    )
    cuts = [_row("11"), _row("12"), _row("13")]
    polls, order = [], []
    first_started, fresh_queued = threading.Event(), threading.Event()

    def feed(_search):
        polls.append(None)
        if len(polls) == 2:
            first_started.wait(2)
            return 200, [_row("99")]
        time.sleep(0.01)
        return 200, []

    def check(_conn, _main, item, _search, _stop):
        order.append(item["id"])
        if item["id"] == "99":
            fresh_queued.set()  # judged while the old row "11" is still being checked
        first_started.set()
        fresh_queued.wait(2)

    with (
        mock.patch.object(lane, "_catalog_request", side_effect=feed),
        mock.patch.object(lane, "_price_cuts", side_effect=lambda *a, **k: cuts if len(polls) == 1 else []),
        mock.patch.object(lane, "_second_looks", return_value=[]),
        mock.patch.object(lane, "_instant_prepass"),
        mock.patch.object(lane, "_peek_brand_feed"),
        mock.patch.object(lane, "_process_item", side_effect=check),
        mock.patch.object(lane, "_health_ping"),
    ):
        lane.run()

    assert order == ["11", "99", "12", "13"]
