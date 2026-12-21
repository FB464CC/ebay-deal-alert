"""W1221 coverage audit: listings the lane read but never judged."""
import pytest

import vinted_fast as fast
from test_vinted_gap_coat import _coat


def _row(title, brand, price=80, size="42R"):
    return {"id": 99, "title": title, "price": {"amount": str(price)}, "url": "/items/99",
            "item_box": {"first_line": brand, "accessibility_label": f"Size: {size}"}}


def _lane(tmp_path):
    return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "s.db",
                               log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "m.db")


def test_a_top_makers_coat_without_a_sold_row_is_judged_not_dropped(tmp_path):
    lane = _lane(tmp_path)
    for title, brand in (
        ("Hickey Freeman camel hair topcoat 42R", "Hickey Freeman"),
        ("Hickey Freeman navy wool top coat 42R", "Hickey Freeman"),
        ("Barneys New York 100% cashmere coat 42R", "Barneys New York"),
        ("Christian Dior wool coat 42R", "Christian Dior"),
    ):
        row = _row(title, brand)
        target = lane._route(row, "overcoat")
        assert target and fast._lane_kind(target["id"]) == "overcoat", title
        listing = fast.marketplaces._vinted_item_to_listing(row)
        assert fast._lane_reason(listing, target) is None, title


@pytest.mark.parametrize("title,brand", [
    ("Hickey Freeman navy wool coat 42R", "Hickey Freeman"),
    ("Barneys New York 100% cashmere coat 42R", "Barneys New York"),
])
def test_a_plain_coat_title_from_a_top_maker_can_alert(tmp_path, title, brand):
    send, _photo, row = _coat(tmp_path, title, 55, retail=1500, brand=brand, size="42R",
                              summary="Navy wool single-breasted overcoat, knee length")
    assert send.called, row["reason"]


def test_other_coats_and_blazers_still_do_not_route(tmp_path):
    lane = _lane(tmp_path)
    for title, brand in (
        ("Gap wool coat 42R", "Gap"),
        ("Hickey Freeman camel hair sport coat 42R", "Hickey Freeman"),
        ("Hickey Freeman suit coat 42R", "Hickey Freeman"),
        ("Women's 100% cashmere coat", "Neiman Marcus"),
        ("Ladies camel hair coat", "Saks Fifth Avenue"),
    ):
        assert lane._route(_row(title, brand), "overcoat") is None, title


def test_rows_the_coat_feed_drops_leave_a_log_line(caplog):
    with caplog.at_level("INFO"):
        fast._log_unrouted(_row("Gap wool coat 42R", "Gap"), "overcoat")
    assert sum("unrouted" in r.getMessage() for r in caplog.records) == 1
