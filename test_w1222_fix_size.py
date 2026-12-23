"""Audit 12-22: size rules that refused on a word or a missing reading."""
from unittest import mock

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_coat_bag_lanes import TOPCOAT, _item


def _shape(title, size, brand, category="knitwear"):
    return fast._menswear_shape_reason({"title": title, "size": size}, brand, category)


def test_brand_polo_and_quarter_zip_are_not_xl_polos():
    xl = "XL polo (owner wears M/L polos)"
    for title, brand in (
        ("Polo Ralph Lauren Purple Label cashmere multicolored", "purple label"),
        ("polo ralph lauren purple label, made in italy", "purple label"),
        ("Ermenegildo Zegna 1/4 zip pullover polo shirt mens XL 54", "zegna"),
    ):
        assert _shape(title, "XL", brand) != xl, title
    for title, brand in (
        ("Polo Ralph Lauren Purple Label Polo Shirt XL", "purple label"),
        ("Ermenegildo Zegna Light Gray Knit Polo XL 54", "zegna"),
    ):
        assert _shape(title, "XL", brand) == xl, title


def test_bare_16_5_is_his_collar():
    listing = {"title": "Ermenegildo Zegna Dress Shirt Mens XL 16.5 42 Blue", "size": "XL"}
    assert fast._off_size_reason(listing, "other") is None
    boxed = {"title": "Peter Millar blue check shirt", "size": "16.5 in"}
    assert fast._fits_size_list({"size": ["M", "L", "XL"]}, boxed, "other")
    other = {"title": "Ermenegildo Zegna Dress Shirt Mens XL 17 43", "size": "XL"}
    assert fast._off_size_reason(other, "other")


def test_italian_48_boxed_s():
    assert fast._off_size_reason({"title": "Brunello Cucinelli Cotton Shirt size 48", "size": "S"}, "other") is None
    assert fast._off_size_reason({"title": "Brunello Cucinelli Cotton Shirt size 46", "size": "S"}, "other")
    assert fast._off_size_reason({"title": "Peter Millar Shirt size 48", "size": "S"}, "other")


def _coat(size, description):
    lane = fast.VintedFastLane(searches=[TOPCOAT], state_path="s", seen_db_path="d", log_path="l", schedule=[])
    item = _item("Canali wool cashmere topcoat", 60, "Canali", size=size)
    conn = engine.init_db(":memory:")
    details = {"_http_status": 200, "description": description}
    with mock.patch.object(engine, "fetch_vinted_item_page_details", return_value=details) as page:
        out = lane._cheap_result(conn, None, item, TOPCOAT)
    return page.called, out[2]


def test_coat_boxed_m_or_xl_is_read_for_a_42():
    for size in ("M", "XL", "One size"):
        opened, reason = _coat(size, "Beautiful coat, measures in at a 42.")
        assert opened and not str(reason).startswith("overcoat lane: size"), (size, reason)
    for text in ("", "100% wool, 42 inches long", "size 44"):
        assert _coat("XL", text)[1].startswith("overcoat lane: size"), text
    assert _coat("S", "size 42")[0] is False
