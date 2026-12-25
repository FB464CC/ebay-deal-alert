"""12-21: ten more brands in the one combined search read every ~3 s (owner: "all of them 3 seconds")."""
import pytest

import vinted_fast as fast

NEW_TAGS = {"barbour", "allen edmonds", "alden", "common projects", "maison margiela", "hermès",
            "seiko", "tissot", "hamilton", "longines"}


@pytest.fixture
def lane(tmp_path):
    return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                               log_path=tmp_path / "l.jsonl", dry_run=True)  # the live searches


def _row(tag, title, price=60, size="12 · Very good"):
    return {"id": 9, "title": title, "url": "/items/9", "price": {"amount": str(price)}, "photos": [],
            "photo": {"url": "https://x/a.webp"}, "item_box": {"first_line": tag, "second_line": size}}


def test_one_search_covers_every_brand():
    feeds = {f["id"]: f for kind, f in fast.build_feed_schedule() if kind == "brands"}
    ids = feeds["feed-brands"]["brand_ids"]
    assert len(ids) == len(set(ids)) == 22
    assert NEW_TAGS <= fast.VINTED_BRAND_FEED_TAGS  # or the bot calls the filter broken
    assert len(feeds["feed-shelf"]["brand_ids"]) == 7  # sweaters only, unchanged


@pytest.mark.parametrize("tag,title,price,search_id", [
    ("Allen Edmonds", "Allen Edmonds Park Avenue 12 D", 60, "vinted-allen-edmonds-shoes"),
    ("Allen Edmonds", "Allen Edmonds loafers", 60, "vinted-allen-edmonds-shoes"),
    ("Alden", "Alden 990 Shell Cordovan", 180, "vinted-alden-shoes"),
    ("Common Projects", "Common Projects Achilles Low", 90, "vinted-common-projects-shoes"),
    ("Maison Margiela", "Maison Margiela Replica sneakers", 140, "vinted-margiela-shoes"),
    ("Hermès", "HERMÈS silk tie", 30, "vinted-hermes-tie"),
    ("Hermès", "Hermès Silk Tie", 30, "vinted-hermes-tie"),
    ("Barbour", "Barbour Beaufort waxed jacket", 80, "vinted-barbour-beaufort"),
    ("Tissot", "Tissot PRX 40mm", 200, "vinted-tissot-prx"),
    ("Hamilton", "Hamilton Khaki Field Mechanical", 200, "vinted-hamilton-khaki"),
    ("Longines", "Longines Conquest watch", 240, "vinted-longines"),
])
def test_new_brands_reach_their_own_search(lane, tag, title, price, search_id):
    assert (lane._route(_row(tag, title, price)) or {}).get("id") == search_id


@pytest.mark.parametrize("tag,title", [
    ("Hermès", "Hermès Terre d'Hermès eau de toilette"), ("Maison Margiela", "Maison Margiela bifold wallet"),
    ("Barbour", "Barbour striped dress shirt"),
])
def test_other_pieces_by_those_brands_cost_nothing(lane, tag, title):
    assert lane._route(_row(tag, title, 35)) is None


def test_covered_word_searches_share_one_turn_and_coats_and_bags_take_the_rest():
    lane_feeds = [f for f in fast.VINTED_TEXT_FEEDS
                  if not (f.get("background") and f.get("category", "fragrance") == "fragrance")
                  # 12-25: the watch makers only split Tissot's turn (test_watch_lane.py).
                  and not f.get("shares")]
    schedule = fast.build_feed_schedule(text_feeds=lane_feeds)
    texts = [f["query"] for kind, f in schedule if kind == "text"]
    turns = {q: texts.count(q) for q in texts}
    shared = {"barbour", "allen edmonds", "alden", "common projects", "tissot"} | ({"breville"} & set(turns))
    assert {turns[q] for q in shared} == {1}
    cycles = turns["peter millar"]
    assert cycles == len(shared)
    assert turns["overcoat"] == 6 * cycles and turns["briefcase"] == 5 * cycles and turns["topcoat"] == 2 * cycles
    # Kept at full pace: $250-$400 watches, "Hamilton Watch" and ties sit outside the brand search.
    assert all(turns[q] == cycles for q in ("seiko", "longines", "hamilton watch", "hermes tie"))
    assert len(texts) == 63 * cycles  # the same turns a cycle as before
    # 12-22: the sweater and coat shelves take turns in the one shelf slot.
    shelves = [f["id"] for kind, f in schedule if kind == "brands" and f["id"] != "feed-brands"]
    tops = {f["id"] for f in fast.VINTED_TOPS_SHELF_FEEDS}  # 12-24: shirts, polos, suits: one more a cycle
    assert len([s for s in shelves if s in tops]) == cycles and tops <= set(shelves)
    assert len(shelves) == 2 * cycles and set(shelves) - tops == {"feed-shelf", "feed-coat-shelf"}
