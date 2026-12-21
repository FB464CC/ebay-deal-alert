"""12-21: the car-gear searches read men's clothing on eBay and sporting goods on Craigslist."""
import sys
from unittest import mock

import pytest

import ebay_deal_alert as engine
import platforms

CARS = [s for s in engine._CONFIG["SAVED_SEARCHES"] if s.get("category") == "car-electronics" and s.get("enabled", True)]


@pytest.mark.parametrize("search", CARS, ids=lambda s: s["id"])
def test_car_search_asks_ebay_for_car_gear(search):
    with mock.patch.object(engine.requests, "get") as get:
        get.return_value.status_code = 200
        get.return_value.json.return_value = {"itemSummaries": [], "total": 0}
        engine.search_ebay("token", search)
    want = "14935" if "radar" in search["query"] or "escort" in search["query"] else "174121"
    assert get.call_args.kwargs["params"]["category_ids"] == want  # 260012 is men's clothing


@pytest.mark.parametrize("query,path", [
    ("radar detector", "sss"), ("garmin dash cam", "sss"), ("viofo a229 plus", "sss"),
    ("escort max 360c mkii", "sss"), ("70mai a500s", "sss"), ("ping g430 irons", "sga"),
])
def test_craigslist_section(query, path):
    fetchers = mock.MagicMock()
    fetcher = fetchers.Fetcher
    with mock.patch.dict(sys.modules, {"scrapling": mock.MagicMock(), "scrapling.fetchers": fetchers}), \
            mock.patch.object(platforms, "_pace"), \
            mock.patch.object(platforms, "local_marketplace_circuit_breaker_allows_calls", return_value=True):
        fetcher.get.return_value.status = 500
        platforms._fetch_craigslist_json("craigslist", query, 5)
    assert f"searchPath={path}&" in fetcher.get.call_args.args[0]
