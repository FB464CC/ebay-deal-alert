"""w1221 speed: the coat and work-bag feeds have no price cap, so they were the
only feeds still reading Vinted's stored copy of up to 2 minutes."""

from unittest import mock

import vinted_fast as fast


def _lane(tmp_path):
    return fast.VintedFastLane(
        searches=[], state_path=tmp_path / "s.json", seen_db_path=tmp_path / "d.db",
        log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "none.db",
        clock=lambda: 0.0, sleeper=lambda _s: None,
    )


def _asked(lane, feed, reads):
    lane.session = mock.Mock()
    lane.session.get.return_value = mock.Mock(status=200, json=lambda: {"items": []})
    for _ in range(reads):
        assert lane._catalog_request(feed) == (200, [])
    return [call.kwargs["params"] for call in lane.session.get.call_args_list]


def test_production_coat_and_bag_feeds_have_no_cap():
    uncapped = {f["query"] for f in fast.VINTED_TEXT_FEEDS if f.get("max_price") is None}
    assert uncapped == {"overcoat", "topcoat", "briefcase"}


def test_a_feed_without_a_cap_also_asks_a_new_question_each_read(tmp_path):
    feed = {"id": "feed-text-overcoat", "query": "overcoat", "max_price": None}
    asked = _asked(_lane(tmp_path), feed, 5)
    assert len({p.get("price_to") for p in asked}) == 5
    # Far above any coat he could want: it must not hide a listing.
    assert all(p["price_to"] >= 10000 and p["currency"] == "USD" for p in asked)


def test_after_a_refusal_the_uncapped_feed_is_the_plain_search(tmp_path):
    lane = _lane(tmp_path)
    lane._fresh_reads = False
    asked = _asked(lane, {"id": "feed-text-overcoat", "query": "overcoat", "max_price": None}, 2)
    assert all("price_to" not in p for p in asked)
