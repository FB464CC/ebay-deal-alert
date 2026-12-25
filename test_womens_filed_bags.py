"""12-24: a briefcase filed under Women is judged only when his switch is on."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_fast import _fragrance_item, _watch_search


def _reason(tmp_path, search, title, top, on):
    lane = fast.VintedFastLane(searches=[search], state_path=tmp_path / "s", seen_db_path=tmp_path / "seen.db",
                               log_path=tmp_path / "l.jsonl", schedule=[])
    conn = engine.init_db(lane.seen_db_path)
    with (
        mock.patch.object(engine, "fetch_vinted_item_page_details",
                          return_value={"_http_status": 200, "catalog_path": [top, "Bags", "Briefcases"]}),
        mock.patch.object(engine, "check_photos_with_gemini"),
        mock.patch.object(fast, "WOMENS_FILED_BAGS_OK", on),
    ):
        out = lane._cheap_result(conn, None, _fragrance_item("bag1", title, 20), search)
    conn.close()
    return str(out[2]) if out else ""


BAG = next(s for s in fast.VINTED_LANE_SEARCHES if s["id"] == "vinted-briefcase")


@pytest.mark.parametrize(("top", "on", "blocked"), [
    ("Women", False, True), ("Women", True, False), ("Kids", True, True)])
def test_the_switch_only_opens_womens_bags(tmp_path, top, on, blocked):
    reason = _reason(tmp_path, BAG, "Vintage Coach briefcase", top, on)
    assert reason.startswith("Vinted category is") is blocked


def test_the_switch_does_not_open_womens_clothes_or_watches(tmp_path):
    reason = _reason(tmp_path, _watch_search("vinted-seiko-presage"), "Seiko Presage SRPB43 automatic", "Women", True)
    assert reason == "Vinted category is women, not menswear"


def test_the_switch_ships_off():
    assert fast.WOMENS_FILED_BAGS_OK is False
