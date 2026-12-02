"""Owner 12-02: Christmas gift watch, T3 SinglePass Curl X 1.25"/1.5" (not the
1" and not the short-barrel original). eBay sold 11-11..11-30: used median $68
(p10 $48), new median $85 (p10 $65); Black Friday new $135, list $160."""
import json

import ebay_deal_alert as engine
import vinted_fast as fast


def test_t3_true_steal_caps_and_model_gates():
    r = fast._t3_gift_reason
    # The live 12-01 listing: 1.25" Very good, $40, free shipping -> ~$46 all-in.
    assert r('T3 SinglePass Curl X, 1.25" in white/rose gold', "Very good", 40, 0) is None
    assert r("T3 Singlepass CurlX 1.5 inch pink", "Good", 38, 4) is None
    assert r("T3 SinglePass Curl X extra long barrel", "New with tags", 48, 4) is None
    # Over the caps: used $50 all-in, new $60.
    assert "true steal" in r("T3 SinglePass Curl X 1.25", "Very good", 45, 4)
    assert "true steal" in r("T3 SinglePass Curl X 1.5", "New with tags", 55, 0)
    # Wrong model or barrel.
    assert "Curl X" in r("T3 SinglePass Curl 1.25 curling iron", "Very good", 30, 0)
    assert "1-inch" in r('T3 SinglePass Curl X 1" white', "Very good", 30, 0)
    assert "1-inch" in r("T3 Curl X 1in barrel", "Very good", 30, 0)
    assert "1-inch" in r("T3 SinglePass Curl X short barrel", "Very good", 30, 0)
    assert "1-inch" in r("T3 Curl X and Lucea straightener bundle", "Very good", 30, 0)
    assert "condition" in r("T3 SinglePass Curl X 1.25", "Satisfactory", 20, 0)


def test_t3_gift_search_is_on_and_routes_to_gift_path():
    search = next(s for s in engine.SAVED_SEARCHES if s["id"] == fast.T3_GIFT_SEARCH_ID)
    assert search["enabled"] and search["category"] == "gift"
    cfg = json.load(open("config.json", encoding="utf-8"))
    assert any(s.get("id") == fast.T3_GIFT_SEARCH_ID for s in cfg["SAVED_SEARCHES"])


def test_t3_feed_routes_curl_x_titles_to_the_gift_search(tmp_path):
    lane = fast.VintedFastLane(
        searches=fast.enabled_vinted_searches(), state_path=tmp_path / "s",
        seen_db_path=tmp_path / "d", log_path=tmp_path / "l", schedule=[],
    )

    def route(title, price="40.00"):
        item = {"id": 1, "title": title, "url": "/items/1", "price": {"amount": price},
                "photo": {"url": "https://x/a.webp"}, "photos": [], "item_box": {"first_line": "T3"}}
        return (lane._route(item, "t3 curl x") or {}).get("id")

    assert route('T3 SinglePass Curl X, 1.25" in white/rose gold') == fast.T3_GIFT_SEARCH_ID
    # ponytail: one-word "CurlX" titles miss (engine relevance needs "curl").
    assert route("T3 SinglePass Curl X 1.5", price="80.00") is None  # over the list cap
    feeds = [f for f in fast.VINTED_TEXT_FEEDS if f["query"] == "t3 curl x"]
    assert feeds and feeds[0]["background"]  # rides the gift slot: no extra request rate


def test_t3_feed_polls_while_fragrance_gifts_stay_paused(tmp_path):
    # 12-02 bug: VINTED_GIFTS_PAUSED dropped every background feed, T3 included.
    assert engine._CONFIG.get("VINTED_GIFTS_PAUSED")
    lane = fast.VintedFastLane(
        state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db",
        run_seconds=1,
    )
    queries = {search.get("query") for _, search in lane.schedule}
    assert "t3 curl x" in queries
    assert not queries & {"ysl libre", "burberry goddess", "delina exclusif"}
    assert any(s.get("id") == "vinted-gift-t3-curl-x" for s in lane.searches)
