"""12-22: one read covers every top maker's overcoat for sale, so a price cut is always seen."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


@pytest.fixture
def lane(tmp_path):
    return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                               log_path=tmp_path / "l.jsonl", dry_run=True)


def _coat(price, tag="Barneys Originals", title="Barneys New York_ Men's Overcoat, Large,Tan Color", item_id=11230456787):
    return {"id": item_id, "title": title, "url": f"/items/{item_id}", "price": {"amount": str(price)}, "photos": [],
            "photo": {"url": "https://x/a.webp"}, "item_box": {"first_line": tag, "second_line": "L · Very good"},
            "size_title": "L"}


def test_the_coat_shelf_takes_turns_with_the_sweater_shelf():
    ids = [f["id"] for kind, f in fast.build_feed_schedule() if kind == "brands"]
    counts = ids.count("feed-coat-shelf"), ids.count("feed-shelf")
    assert min(counts) >= 8 and max(counts) - min(counts) <= 1  # an odd turn while a gift feed runs
    feed = next(f for _k, f in fast.build_feed_schedule() if f["id"] == "feed-coat-shelf")
    assert feed["catalog"] == 2533 and feed["max_price"] == fast.VINTED_COAT_OWNER_MAX
    assert len(set(feed["brand_ids"])) == 15


def test_the_fallback_rotation_leaves_both_shelves_out():
    assert not [f for _k, f in fast.build_feed_schedule(brand_slots=1) if "shelf" in f["id"]]


def test_the_barneys_coat_cut_from_100_to_23_is_judged_again(lane):
    conn = engine.init_db(lane.seen_db_path)
    assert lane._price_cuts(conn, [_coat(100)], []) == []
    assert lane._price_cuts(conn, [_coat(100)], []) == []
    assert [i["id"] for i in lane._price_cuts(conn, [_coat(23)], [])] == [11230456787]
    conn.close()


def test_that_coat_reaches_the_overcoat_lane_and_passes_its_size_gate(lane):
    search = lane._route(_coat(23))
    assert search["id"] == "vinted-overcoat"
    listing = fast.marketplaces._vinted_item_to_listing(_coat(23))
    assert fast._lane_reason(listing, search) is None


@pytest.mark.parametrize("feed_id,watched", [("feed-brands", True), ("feed-shelf", False), ("feed-coat-shelf", False)])
def test_a_shelf_read_never_marks_pinged_items_as_gone(lane, feed_id, watched):
    lane._fresh_reads = True
    with mock.patch.object(lane, "_catalog_request", return_value=(200, [_coat(23)])), \
            mock.patch.object(lane, "_update_alert_watch") as watch:
        status, items = lane._brand_catalog_request({"id": feed_id, "brand_ids": [1], "max_price": 175})
    assert status == 200 and len(items) == 1 and lane._fresh_reads  # these tags are known brands
    assert watch.called is watched
