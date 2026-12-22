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
    ("Loro Piana cashmere hat", None, 125),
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


def desc_row(title, description, tag=None):
    hit = v._price_table_row({"listing": {"title": title, "description": description},
                              "vinted_fabric_tag": tag})
    return hit[0]


def test_seller_percentages_in_the_description_count():
    assert desc_row("Zegna sweater", "Size 52. 100% cashmere, made in Italy") == 175
    assert desc_row("Zegna sweater", "70% wool 30% cashmere") == 110
    assert desc_row("Zegna sweater", "Looks great under a cashmere coat") == 65
    assert desc_row("Zegna sweater", "100% cashmere", tag="100% cotton") == 55


@pytest.mark.parametrize("title, description, price, skipped", [
    ("Ermenegildo Zegna sweater", "", 67.0, False),  # may be cashmere: look at the tag
    ("Ermenegildo Zegna sweater", "", 230.0, True),
    ("Ermenegildo Zegna wool sweater", "", 67.0, True),
    ("Ermenegildo Zegna sweater", "100% cotton", 67.0, True),
    ("Ermenegildo Zegna dress shirt", "", 67.0, True),
])
def test_plain_sweater_reaches_the_photo_check(title, description, price, skipped):
    r = {"listing": {"title": title, "description": description}, "vinted_expected_paid": price,
         "item_price": price * 0.86}
    assert bool(v._price_table_ceiling_reason(r, "other")) is skipped


@pytest.mark.parametrize("title, tag, value", [
    # code review 12-21
    ("Zegna sweater", "Wool 95% Cashmere 5%", 65),
    ("Zegna sweater", "Cashmere 100%", 175),
    ("Zegna cashmere sweater", "Shell: 100% wool. Trim: 100% cashmere", 65),
    ("Zegna sweater", "Trim: 100% leather. Shell: 100% cashmere", 175),
    ("Zegna baby cashmere sweater", "100% super fine Mongolian cashmere", 175),
    ("Zegna cashmere blend sweater", None, 110),
    ("Loro Piana cashmere blend sweater", None, 230),
    ("Brunello Cucinelli cashmere sweater", "100% wool", 200),
    ("Loro Piana cashmere sweater", "100% silk", 155),
    ("Polo Ralph Lauren Purple Label cotton sweater", None, 150),
    ("Zegna sweater", "65% baby wool, 25% yak, 10% cashmere", 65),
    ("Zegna sweater", "100% polyester", 55),
    ("Zegna sweater", "60% wool 40% polyamide", 65),
    # rows added 12-21
    ("Ralph Lauren Purple Label polo", None, 90),
    ("Ralph Lauren Purple Label wool polo", None, 150),
    ("Purple Label dress shirt", None, 80),
    ("Loro Piana polo shirt", None, 110),
    ("Loro Piana linen shirt", None, 110),
    ("Loro Piana cashmere hat", None, 125),
    ("Ermenegildo Zegna t-shirt", None, 50),
    ("Brunello Cucinelli t-shirt", None, 90),
    ("Tom Ford dress shirt", None, 100),
    ("Canali dress shirt", None, 30),
    ("Kiton suit 42R", None, 500),
    ("Peter Millar hat", None, 16),
])
def test_review_and_new_rows(title, tag, value):
    assert row(title, tag) == value


def test_negated_description_is_not_proof():
    assert desc_row("Zegna sweater", "this is not 100% cashmere") == 65
    assert desc_row("Zegna sweater", "Wool 95% cashmere 5%") == 65


def test_raise_is_only_for_sweaters_and_cucinelli_dress_shirts():
    assert capped("Brioni suit 42R", 150, "70% wool 30% cashmere") == 150
    assert capped("Zegna dress shirt", 20, "50% cotton 50% cashmere") == 20
    assert capped("Brunello Cucinelli t-shirt", 60) == 60
    assert capped("Brunello Cucinelli over shirt", 60) == 60
    assert capped("Zegna sweater", 130, "Cashmere 100%") == 175
    assert capped("Zegna sweater", 60, "Wool 95% Cashmere 5%") == 60


def test_cap_toe_shoes_and_ties_are_not_hats():
    assert row("Ermenegildo Zegna Black Cap Toe Oxford Dress Shoes") is None
    assert row("Ermenegildo Zegna Christmas Tie Santa Hats") is None
    assert row("Ermenegildo Zegna cap") == 100


def test_unlabelled_raise_is_marked_so_the_average_can_drop_it():
    r = {"listing": {"title": "Brunello Cucinelli dress shirt"}, "x": 75}
    v._cap_to_price_table(r, "x")
    assert r["vinted_row_raised"] is True
