"""W1221 coverage audit: listings the lane read but never judged."""
import ebay_deal_alert as engine
import vinted_fast as fast


def _row(title, brand, price=80, size="42R"):
    return {"id": 99, "title": title, "price": {"amount": str(price)}, "url": "/items/99",
            "item_box": {"first_line": brand, "accessibility_label": f"Size: {size}"}}


def _lane(tmp_path):
    return fast.VintedFastLane(state_path=tmp_path / "s.json", seen_db_path=tmp_path / "s.db",
                               log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "m.db")


def test_hyphenated_purple_label_title_reaches_its_search(tmp_path):
    lane = _lane(tmp_path)
    # 12-21, items 11289026393 and 11289037048.
    row = _row("Ralph Lauren Ralph-lauren-purple-label Men's White and Grey Jacket",
               "Ralph Lauren", 189.99, "L")
    target = lane._route(row, "purple label")
    assert target and target["id"] == "vinted-purple-label"
    listing = fast.marketplaces._vinted_item_to_listing(row)
    assert engine.is_relevant_marketplace_listing(listing, target["query"])
    assert fast._price_table_brand(listing["title"]) == "purple label"


def test_other_hyphens_stay():
    row = _row("Peter Millar quarter-zip, purple-white check", "Peter Millar")
    assert fast.marketplaces._vinted_item_to_listing(row)["title"].endswith("quarter-zip, purple-white check")
