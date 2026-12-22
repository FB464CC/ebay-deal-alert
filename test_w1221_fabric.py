"""12-21: a sweater is priced by what it is made of, not only by its brand."""
import pytest

import vinted_fast as v


def row(title, tag=None, summary=""):
    hit = v._price_table_row({"listing": {"title": title}, "vinted_fabric_tag": tag}, summary)
    return hit[0] if hit else None


@pytest.mark.parametrize("title, tag, value", [
    ("Ermenegildo Zegna sweater", None, 65),
    ("Ermenegildo Zegna sweater", "100% cashmere", 175),
    ("Ermenegildo Zegna sweater", "100% wool", 65),
    ("Ermenegildo Zegna sweater", "Cotton 100%", 55),
    ("Ermenegildo Zegna sweater", "70% wool, 30% cashmere", 110),
    ("Ermenegildo Zegna cashmere sweater", None, 150),
    ("Ermenegildo Zegna 100% Cashmere V-Neck", None, 175),
    ("Ermenegildo Zegna Cashmere + Silk Sweater", None, 110),
    ("Ermenegildo Zegna cashmere sweater", "95% wool 5% cashmere", 65),
    ("Ermenegildo Zegna cashmere sweater", "90% cotton cashmere 10%", 55),
    ("Zegna grey quarter zip", "100% cashmere", 175),
    ("Loro Piana sweater", "100% cotton", 155),
    ("Loro Piana Cashmere Silk Sweater", None, 230),
    ("Loro Piana sweater", None, None),
    ("Loro Piana cashmere hat", None, 300),
    ("350g Loro piana cashmere silk cone", None, 300),
    ("Purple Label cotton sweater", None, 150),
    ("Brunello Cucinelli sweater", "100% cashmere", 275),
    # untouched
    ("Ermenegildo Zegna dress shirt", "100% cotton", 35),
    ("Zegna cotton polo", None, 50),
    ("Peter Millar cashmere sweater", "100% cashmere", 45),
    ("Peter Millar sweater", "100% cashmere", 30),
])
def test_fabric_row(title, tag, value):
    assert row(title, tag) == value


def test_summary_never_makes_it_cashmere():
    assert row("Zegna sweater", None, "a wool sweater rather than 100% cashmere") == 65


def capped(title, ai, tag=None, **extra):
    r = {"listing": {"title": title}, "x": ai, "vinted_fabric_tag": tag, **extra}
    v._cap_to_price_table(r, "x")
    return r["x"]


def test_low_guess_comes_up_only_on_proof():
    assert capped("Brunello Cucinelli dress shirt", 75) == 90
    assert capped("Brunello Cucinelli dress shirt", 40) == 60  # never more than 1.5x
    assert capped("Zegna sweater", 130, "100% cashmere") == 175
    assert capped("Zegna cashmere sweater", 80) == 80  # title only: no raise
    assert capped("Zegna dress shirt", 20) == 20
    assert capped("Brunello Cucinelli dress shirt", 75, vinted_light_damage="pilling") == 75
    assert capped("Brunello Cucinelli dress shirt", 75, vinted_strong_checked=True) == 75
    assert capped("Brunello Cucinelli dress shirt", 75, vinted_strong_checked=True,
                  vinted_strong_brand_label_visible_and_consistent=True) == 90
