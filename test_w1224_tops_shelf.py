"""12-24: shirts, polos and suits had no shelf, so a price cut on an older one was never seen."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast

TOPS = ["feed-zegna-tops-shelf", "feed-tops-shelf", "feed-suit-shelf"]


@pytest.fixture
def lane(tmp_path):
    return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                               log_path=tmp_path / "l.jsonl", dry_run=True)


def _shirt(price, title="Zegna Men's Navy & White Plaid Button-Down Shirt"):
    return {"id": 11224156305, "title": title, "url": "/items/11224156305", "price": {"amount": str(price)},
            "photos": [], "photo": {"url": "https://x/a.webp"}, "size_title": "L",
            "item_box": {"first_line": "Zegna", "second_line": "L · Good"}}


def _ids(**kw):
    return [feed["id"] for _kind, feed in fast.build_feed_schedule(**kw)]


def test_each_new_shelf_gets_a_turn_and_the_house_feeds_keep_their_pace():
    ids = _ids()
    assert all(ids.count(name) >= 1 for name in TOPS)
    with mock.patch.object(fast, "VINTED_TOPS_SHELF_FEEDS", []):
        before = _ids()
    for name in set(before):
        was, now = before.count(name) / len(before), ids.count(name) / len(ids)
        assert now >= was * 0.95, name


def test_no_shelf_in_the_fallback_or_an_explicit_schedule():
    assert not [i for i in _ids(brand_slots=1) + _ids(brand_ids=[1]) if "shelf" in i]


def test_a_shelf_miss_is_never_read_as_sold():
    assert set(TOPS) <= fast.VINTED_SHELF_FEED_IDS


def test_the_shirt_cut_from_18_to_8_is_judged_again(lane):
    conn = engine.init_db(lane.seen_db_path)
    assert lane._price_cuts(conn, [_shirt(18)], []) == []
    assert [i["id"] for i in lane._price_cuts(conn, [_shirt(8)], [])] == [11224156305]
    conn.close()


def _params(lane, search):
    seen = {}
    class Session:
        def get(self, url, params=None, **_kw):
            seen.update(url=url, params=params)
            return mock.Mock(status=500, status_code=500)
    lane.session = Session()
    with mock.patch.object(lane, "_reserve_request"):
        yield_ = lane._catalog_request(search) if search.get("fresh", True) else lane._brand_catalog_request(search)
    return seen["params"], yield_


def test_both_kinds_of_request_ask_for_every_category(lane):
    feed = next(f for f in fast.VINTED_TOPS_SHELF_FEEDS if f["id"] == "feed-tops-shelf")
    params, _ = _params(lane, feed)
    assert params["attribute_ids[catalog]"] == "536,5492" and params["per_page"] == 96
    lane._fresh_reads = False
    params, _ = _params(lane, {**feed, "fresh": False})
    assert [v for k, v in params if k == "catalog[]"] == [536, 5492]


def test_a_word_feed_reads_96_rows(lane):
    params, _ = _params(lane, {"id": "feed-text-zegna", "query": "zegna", "max_price": 235})
    assert params["per_page"] == 96 and "attribute_ids[catalog]" not in params


@pytest.mark.parametrize("title,mens", [
    ("Loro Piana Men Jacket", True), ("Zegna men’s polo", True), ("Zegna mens polo", True),
    ("Loro Piana Cashmere Sweater", False), ("Loro Piana Women Jacket", False),
    ("Menswear inspired blouse", False), ("Mental health tee", False)])
def test_a_title_that_says_men_is_mens(title, mens):
    assert bool(fast._MENS_TITLE.search(title)) is mens
