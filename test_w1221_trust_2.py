"""12-21 audit, trust slice: what a ping says about the deal and the seller."""
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast


def _basis(title, first, strong, table):
    return fast._alert_details({
        "listing": {"title": title}, "vinted_price_table": table,
        "estimated_resale_value": first, "vinted_strong_estimated_resale_value": strong,
        "vinted_conservative_resale_value": (first + strong) / 2,
    }).split(" | ")[-1]


def test_an_ai_guess_is_not_called_a_sold_price():
    # 12-15 Loro Piana 11229357371: $188 was the mean of two guesses; the row said $300 (a cashmere-silk blend is $230 since the 12-21 fabric rows).
    assert _basis("Loro Piana Cashmere Silk Sweater Mens IT 50", 250, 125, True) == (
        "resale: AI estimate, under the $230 in the sold-price table"
        " (its two looks disagree: $250 and $125)")
    assert _basis("Hermes silk tie", 75, 75, True) == "resale: sold-price table"


def test_two_looks_far_apart_are_said_out_loud():
    # 12-04 Zegna Parfums duffle 11079328676: a $52 "Steal" on $350 and $35.
    assert _basis("Ermenegildo Zegna Parfums duffle", 350, 35, None) == (
        "resale: AI estimate only (its two looks disagree: $350 and $35)")
    assert _basis("Loro Piana Men's Jacket", 450, 350, None) == "resale: AI estimate only"
