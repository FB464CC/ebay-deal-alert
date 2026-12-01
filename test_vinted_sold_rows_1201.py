import vinted_fast as fast


def row(title, summary=""):
    return fast._price_table_row({"listing": {"title": title}}, summary)


def test_ebay_sold_rows_1201():
    # 12-01 eBay used sold medians; the AI had said $120 / $200-250 / $75-120 / $120.
    assert row("Allen Edmonds leather Troy")[0] == 60
    assert row("Allen Edmonds Men's Wingtip Brogue Oxford Dress Shoes Size 13 D")[0] == 60
    assert row("Common projects men size 13")[0] == 140
    assert row("Hermes Hermes red and yellow silk tie")[0] == 75
    assert row("Peter Millar Hat")[0] == 16
    assert row("Brunello Cucinelli Grey Long Sleeve Polo Shirt")[0] == 90
    # Cotton Zegna polos keep the AI number until the owner decides ($36 sold median).
    assert row("Polo Ermenegildo Zegna") is None


def test_zegna_knit_polos_use_sweater_rows():
    assert row("Maglia Polo Vintage Ermenegildo Zegna Bordeaux 100% Lana Vergine")[0] == 65
    assert row("Zegna polo", "fine cashmere knit polo")[0] == 150


def test_no_row_for_boots_belts_scarves():
    assert row("Allen Edmonds boots 11") is None
    assert row("Allen Edmonds belt") is None
    assert row("Hermes scarf") is None


def test_existing_rows_unchanged():
    assert row("Peter Millar Crown Crafted polo")[0] == 35
    assert row("Zegna dress shirt")[0] == 35
    assert row("Peter Millar quarter zip")[0] == 35
