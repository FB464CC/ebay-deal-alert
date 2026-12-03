"""Owner 12-02: Christmas gift watch, T3 SinglePass Curl X 1.25"/1.5" (not the
1" and not the short-barrel original). eBay sold 11-11..11-30: used median $68
(p10 $48), new median $85 (p10 $65); Black Friday new $135, list $160."""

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


def test_t3_gift_watch_is_off_after_purchase(tmp_path):
    # Owner 12-03: bought one; search kept but disabled, feed removed.
    search = next(s for s in engine.SAVED_SEARCHES if s["id"] == fast.T3_GIFT_SEARCH_ID)
    assert not search["enabled"] and search["category"] == "gift"
    assert not [f for f in fast.VINTED_TEXT_FEEDS if f["query"] == "t3 curl x"]
    lane = fast.VintedFastLane(
        state_path=tmp_path / "state.json",
        seen_db_path=tmp_path / "seen.db",
        log_path=tmp_path / "lane.jsonl",
        main_seen_db_path=tmp_path / "missing-main.db",
        run_seconds=1,
    )
    assert "t3 curl x" not in {search.get("query") for _, search in lane.schedule}
    assert not any(s.get("id") == fast.T3_GIFT_SEARCH_ID for s in lane.searches)
