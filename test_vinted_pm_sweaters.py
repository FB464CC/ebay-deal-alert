import vinted_fast as fast


def row(title, summary=""):
    return fast._price_table_row({"listing": {"title": title}}, summary)


def test_peter_millar_sweaters_and_sweatshirts_have_rows():
    # 11-29 eBay sold medians: sweater $30, sweatshirt $40 (the AI had said $75)
    assert row("Peter Millar Sweater")[0] == 30
    assert row("Peter Millar Men's size Large sweater")[0] == 30
    assert row("Peter millar blue/grey hoodie")[0] == 40
    assert row("Peter Millar crewneck sweatshirt")[0] == 40


def test_other_rows_unchanged():
    assert row("Peter Millar quarter zip")[0] == 35
    assert row("Peter Millar quarter zip sweatshirt")[0] == 35
    assert row("Peter Millar cashmere quarter zip")[0] == 35
    assert row("Peter Millar cashmere hoodie")[0] == 45
    assert row("Ermenegildo Zegna crewneck sweater")[0] == 65
    # a brand with no sweatshirt row still reads the photo summary
    assert row("Zegna hoodie", "grey cashmere knit") == row("Zegna top", "grey cashmere knit")


def test_golf_shirts_use_the_polo_row():
    # 11-30: a Peter Millar "golf shirt" kept the AI's $60, skipping the $30 polo row.
    assert row("Peter Millar golf shirt L")[0] == 30
    assert row("Peter Millar 2 pack golf shirts")[0] == 30
    assert row("Peter Millar Summer Comfort Size L")[0] == 30
    assert row("Peter Millar button down shirt L") is None


def test_plain_peter_millar_shirt_is_a_polo():
    # 12-01: "Peter Millar Shirt" alerted at $14 on the AI's $60.
    assert row("Peter Millar Shirt")[0] == 30
    assert row("Peter Millar shirt size L", "navy striped polo")[0] == 30
    assert row("Peter Millar Shirt", "long sleeve button-down plaid") is None
    assert row("Peter Millar long sleeve shirt") is None
    assert row("Peter Millar T-shirt") is None
    assert row("Peter Millar crewneck sweatshirt")[0] == 40
