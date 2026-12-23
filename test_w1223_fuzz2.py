"""12-23 review of the merged night's work: wrong sizes, holes, wrong widths, a held-up feed loop."""
import threading

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


@pytest.fixture
def lane(tmp_path):
    lane = fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "seen.db",
                               main_seen_db_path=tmp_path / "none.db", log_path=tmp_path / "l.jsonl",
                               run_seconds=60, sleeper=lambda _s: None)
    lane._reserve_request = lambda: None
    return lane


@pytest.mark.parametrize("size,search_id", [("", "vinted-peter-millar"), ("44", "vinted-peter-millar")])
def test_the_l_of_a_length_is_not_size_l(lane, monkeypatch, size, search_id):
    item = {"id": 11000000001, "title": "Peter Millar golf jacket", "url": "/items/11000000001",
            "price": {"amount": "20"}, "photos": [], "photo": {"url": "https://x/a.webp"},
            "item_box": {"first_line": "Peter Millar"}, "size_title": size, "user": {"id": 5}}
    search = next(s for s in lane.searches if s["id"] == search_id)
    monkeypatch.setattr(engine, "fetch_vinted_item_page_details", lambda _u: {
        "_http_status": 200, "description": "Great condition", "measurements": "W 26 in / L 33 in"})
    conn = engine.init_db(lane.seen_db_path)
    try:
        listing, _result, reason = lane._cheap_result(conn, None, item, search)
    finally:
        conn.close()
    assert "size mismatch" in str(reason)
    assert listing["vinted_measurements"] == "W 26 in / L 33 in"  # the fit line still has them


@pytest.mark.parametrize("flaw,real", [
    ("small moth hole near the care tag", True), ("hole just below the brand label", True),
    ("minor yellowing/staining on the interior neck brand label", False), ("hole punched in the paper tag", False)])
def test_a_hole_beside_the_label_is_still_a_hole(flaw, real):
    assert bool(fast._strong_real_flaw([flaw])) is real


@pytest.mark.parametrize("tag,collar", [("41/42 16-16 1/2", 16.5), ("43 17", 17.0), ("41 16", 16.0)])
def test_a_collar_range_with_his_size_in_it_fits(tag, collar):
    assert fast._tag_collar(tag) == collar


@pytest.mark.parametrize("text,said", [
    ('22" pit to pit 28" length', '22" pit to pit'), ("Pit-to-pit 23, length 40", "Pit-to-pit 23"),
    ('Shoulders 18" pit to pit 21" sleeves 25"', 'pit to pit 21"'), ("p2p 23 length 42", "p2p 23"),
    ("Pit to pit - 23in. Shoulder - 19in", "Pit to pit - 23in")])
def test_the_fit_line_quotes_the_width_and_not_the_length(text, said):
    line = fast._fit_line({"search_id": "vinted-overcoat", "listing": {"title": "Canali Overcoat", "description": text}})
    assert line.startswith(f'Seller says "{said}".')


def test_the_ai_money_notice_never_waits_on_the_feed_loop(lane, monkeypatch):
    """ntfy refused and Telegram down: the notice took 21 s a pass, on the loop that reads the feeds."""
    now, told = [0.0], []
    lane.clock = lambda: now[0]

    def feed(_search):
        now[0] += 1
        return 200, []

    monkeypatch.setattr(lane, "_catalog_request", feed)
    monkeypatch.setattr(lane, "_brand_catalog_request", feed)
    monkeypatch.setattr(lane, "_maybe_poll_feedback", lambda _state: None)
    monkeypatch.setattr(lane, "_heal_models", lambda: None)
    monkeypatch.setattr(engine, "_PAID_AI_BUDGET_EXHAUSTION", {"exhausted": True})
    monkeypatch.setattr(engine, "_notify_paid_ai_budget_exhausted_once",
                        lambda _snapshot: told.append(threading.current_thread()))
    lane.run()
    for thread in told:
        thread is threading.current_thread() or thread.join(5)
    assert len(told) == 1 and told[0] is not threading.current_thread()
