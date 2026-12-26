"""12-25: two fresh listings at once, and a hung ntfy no longer holds the feeds."""
import json
import threading
import time
from unittest import mock

import pytest

import ebay_deal_alert as engine
import test_vinted_fast as t
import vinted_fast as fast

ROWS = [{"id": i, "title": "Canali wool jacket", "price": {"amount": "40"}, "user": {"id": 7},
         "url": f"/items/{i}", "photo": {"url": "https://x/a.webp"}} for i in "12"]


def _run(tmp_path, rows, **patches):
    (tmp_path / "state.json").write_text(json.dumps({"searches": {"s": {"ids": ["0"]}}}))
    lane = t._lane(tmp_path)
    lane.searches = [{"id": "s", "query": "canali jacket"}]
    lane.schedule, lane.run_seconds = [("search", lane.searches[0])], 0.4
    with mock.patch.multiple(
        lane, _catalog_request=lambda _s: time.sleep(0.01) or (200, rows), _health_ping=mock.Mock(),
        _instant_prepass=mock.Mock(), **patches,
    ):
        lane.run()
    return lane


def test_two_fresh_listings_are_checked_at_once(tmp_path):
    met, both = [], threading.Barrier(2, timeout=2)
    _run(tmp_path, [ROWS[0], {**ROWS[1], "title": "Canali wool coat"}],
         _process_item=lambda *_a: met.append(both.wait()))
    assert sorted(met) == [0, 1]


@pytest.mark.parametrize("other_seller", [False, True])
def test_the_same_listing_posted_twice_pings_once(tmp_path, monkeypatch, other_seller):
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.setattr(fast, "VINTED_FAST_POLL_SECONDS", 0.01)
    monkeypatch.setattr(fast, "VINTED_PRESCREEN_MAX_PER_RUN", 0)

    def cheap(_conn, _main, item, _search):
        time.sleep(0.05)
        listing, result = t._apparel_listing_result("Canali wool jacket", 40, "outerwear", "q", search_id="s")
        listing["itemId"] = f"vinted:{item['id']}"
        return listing, {**result, "listing": listing}, None
    with mock.patch.multiple(
        engine, _configured_gemini_api_keys=lambda: ["k"], send_alert=mock.DEFAULT,
        _deepseek_alert_sanity_check=lambda *_a, **_k: {"is_complete_item": True, "is_part_or_accessory": False},
        _collect_listing_image_urls=lambda _l: ["u"],
    ) as patched, mock.patch.multiple(
        fast, fetch_vinted_seller_stats=lambda _i: {"_http_status": 200, "feedback_count": 40.0, "feedback_reputation": 1.0},
        _lane_strict_seller=lambda *_a: other_seller,
        _engine_download_listing_image=lambda *_a, **_k: (b"x", "image/jpeg"),
    ):
        _run(tmp_path, [ROWS[0], {**ROWS[1], "user": {"id": 8 if other_seller else 7}}],
             _cheap_result=cheap, _with_closet=lambda stats, _i: stats, _ntfy=mock.Mock(),
             _maybe_instant_alert=mock.Mock(return_value=False),
             _first_photo_check=lambda *_a: time.sleep(0.05) or t._apparel_ai(400),
             _openrouter_strong_look=lambda *_a, **_k: t._passing_strong_result(resale=400))
    assert patched["send_alert"].call_count == 1


def test_fast_ping_does_not_hold_the_feed_loop(tmp_path):
    lane, release = t._lane(tmp_path), threading.Event()
    lane._poll_thread = threading.current_thread()
    result = t._apparel_listing_result("Zegna cashmere sweater", 20, "knitwear", "q", search_id="s")[1]
    with mock.patch.object(lane, "_ntfy", side_effect=lambda *_a, **_k: release.wait(3)) as ntfy:
        started = time.monotonic()
        assert lane._maybe_instant_alert(result, "knitwear")
        assert time.monotonic() - started < 1
        release.set()
        time.sleep(0.1)
    ntfy.assert_called_once()
