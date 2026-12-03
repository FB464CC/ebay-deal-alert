import vinted_fast as fast


def row(title):
    return fast._price_table_row({"listing": {"title": title}})


def resale(title, ai, label=True):
    # Owner 12-03 (sweep rec #10): Suffolk is raised only on a readable label.
    result = {"listing": {"title": title}, "estimated_resale_value": ai,
              "vinted_strong_brand_label_visible_and_consistent": label}
    fast._cap_to_price_table(result, "estimated_resale_value")
    return result["estimated_resale_value"]


def test_peter_millar_jacket_rows():
    # 11-30 eBay used sold medians: Suffolk $100, quilted/puffer $70, other $60
    assert row("Peter Millar Suffolk Quilted Jacket - Men's Large - Navy Blue")[0] == 100
    assert row("Peter Millar Men's Navy Quilted Jacket with Brown Trim - XL")[0] == 70
    assert row("Peter Millar Full Zip Puffer Jacket")[0] == 70
    assert row("Peter Millar Men black windbreaker jacket")[0] == 60
    assert row("Peter Millar Crown Sweater Fleece Vest Golf Jacket") is None
    assert row("Peter Millar Blazer 44R Plaid Sport Coat") is None
    assert row("Loro Piana quilted jacket") is None


def test_suffolk_fixed_others_only_capped():
    assert resale("Peter Millar Suffolk Quilted Jacket", 85) == 100
    assert resale("Peter Millar Suffolk Quilted Jacket", 140) == 100
    assert resale("Peter Millar Quilted Jacket", 85) == 70
    assert resale("Peter Millar Quilted Jacket", 50) == 50
    assert resale("Peter Millar jacket", 85) == 60


def test_body_spray_is_beauty_not_clothing():
    # 11-27: a $6 Tom Ford body spray alerted from the clothing feed
    assert fast._VINTED_BEAUTY.search("Tom Ford- All over body spray")
    assert not fast._VINTED_BEAUTY.search("Tom Ford suede jacket")
