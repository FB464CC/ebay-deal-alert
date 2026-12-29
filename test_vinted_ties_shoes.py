"""Owner 11-25: Hermes ties on; dress shoes on for "only the absolute biggest steals"."""
from unittest import mock

import ebay_deal_alert as engine
import platforms as marketplaces
import vinted_fast as fast

BY_ID = {s["id"]: s for s in engine.SAVED_SEARCHES}
TIE = BY_ID["vinted-hermes-tie"]


def _lane(tmp_path):
    return fast.VintedFastLane(
        searches=fast.enabled_vinted_searches(), state_path=tmp_path / "s",
        seen_db_path=tmp_path / "d", log_path=tmp_path / "l", schedule=[],
    )


def _route(lane, title, feed, brand, price="40.00"):
    item = {"id": 1, "title": title, "url": "/items/1", "price": {"amount": price},
            "photo": {"url": "https://x/a.webp"}, "photos": [], "item_box": {"first_line": brand}}
    return (lane._route(item, feed) or {}).get("id")


def test_accented_hermes_title_matches_the_tie_search(tmp_path):
    item = {"id": 1, "title": "Hermès silk tie blue", "url": "/items/1",
            "price": {"amount": "40.00"}, "photo": {"url": "https://x/a.webp"}, "photos": []}
    listing = marketplaces._vinted_item_to_listing(item)
    assert listing["title"] == "Hermes silk tie blue"
    assert engine.is_relevant_marketplace_listing(listing, TIE["query"])
    lane = _lane(tmp_path)
    assert _route(lane, "Hermès silk tie blue", "hermes tie", "Hermès") == "vinted-hermes-tie"
    assert _route(lane, "Hermes Paris necktie 7 fold", "hermes tie", "Hermes") == "vinted-hermes-tie"
    for title in ("Hermes silk scarf", "Hermes belt", "Hermes bow tie", "Hermes tie box"):
        sid = _route(lane, title, "hermes tie", "Hermes")
        assert sid != "vinted-hermes-tie" or marketplaces.title_matches_exclusion(
            title, marketplaces.split_query_exclusions(TIE["query"])[1]) or not \
            fast._VINTED_NECKTIE.search(title), title


def test_ties_pass_the_off_gate_only_for_hermes_and_need_a_proven_seller():
    listing = {"title": "Hermes silk tie", "size": None}
    shape = fast._menswear_shape_reason
    assert "off" in shape(listing, "hermes", "neckwear")
    assert shape(listing, "hermes", "neckwear",
                 wanted_shoes=fast._wanted_shoes(TIE, "neckwear")) is None
    marinella = BY_ID["vinted-e-marinella-tie"]
    assert not fast._wanted_shoes(marinella, "neckwear")  # other ties stay off
    assert "neckwear" in fast.VINTED_STRICT_SELLER_CATEGORIES
    assert fast._seller_trust_reason({"feedback_count": 0}, strict=True)
    result = {"listing": listing}
    fast._vinted_brand_and_floor(result)
    assert result["vinted_brand"] == "Hermes"


def test_dress_shoes_are_on_but_steal_only(tmp_path):
    lane = _lane(tmp_path)
    assert _route(lane, "Alden 986 shell cordovan loafer 12D", "alden", "Alden", "150.00") == "vinted-alden-shoes"
    assert _route(lane, "Allen Edmonds Park Avenue oxford 12", "allen edmonds", "Allen Edmonds", "60.00") == "vinted-allen-edmonds-shoes"
    assert _route(lane, "Zegna leather loafers", "zegna", "Zegna", "80.00") == "vinted-zegna-shoes"
    for sid in ("vinted-alden-shoes", "vinted-allen-edmonds-shoes", "vinted-zegna-shoes",
                "vinted-john-lobb-shoes", "vinted-loro-piana-shoes"):
        search = BY_ID[sid]
        assert search["enabled"] and search["steal_only"]
        assert fast._wanted_shoes(search, "footwear")
        assert fast._steal_only_reason({"deal_rating": "Great Deal"}, search)
        assert fast._steal_only_reason({"deal_rating": "Steal"}, search) is None


def test_allen_edmonds_used_pairs_reject_before_ai(tmp_path):
    # Owner 12-02: "so many allen edmonds shoes ... i dont think i really need
    # many more unless its actually brand new and the greatest steal of my life".
    # 18 AE pings in 30 days (8 steals + 10 offers), 1 bought.
    from test_vinted_fast import _raw_item
    search = next(s for s in engine.SAVED_SEARCHES if s["id"] == "vinted-allen-edmonds-shoes")
    lane = fast.VintedFastLane(
        searches=[search], state_path=tmp_path / "state", seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl", schedule=[],
    )
    conn = engine.init_db(lane.seen_db_path)
    for n, (status, blocked) in enumerate([
        ("Very good", True), ("Good", True), (None, True),
        ("New without tags", False), ("New with tags", False),
    ]):
        item = _raw_item(f"ae{n}")
        item.update(title="Allen Edmonds Park Avenue Oxford size 12", size_title="12",
                    price={"amount": "15"}, total_item_price={"amount": "15"},
                    item_box={"first_line": "Allen Edmonds"})
        if status:
            item["status"] = status
        with (
            mock.patch.object(engine, "fetch_vinted_item_page_details",
                              return_value={"_http_status": 200}),
            mock.patch.object(engine, "check_photos_with_gemini"),
        ):
            _listing, _result, reason = lane._cheap_result(conn, None, item, search)
        assert ("brand-new only" in str(reason or "")) is blocked, (status, reason)
    conn.close()
    # Other shoe searches keep taking used pairs.
    others = [s for s in engine.SAVED_SEARCHES
              if s.get("category") == "footwear" and s.get("enabled") and s.get("new_only")
              and not s["id"].endswith("-sandals")]
    assert [s["id"] for s in others] == ["vinted-allen-edmonds-shoes"]
