"""Alert audit 12-24, rule 4: event, faux and Zegna Sport titles."""
from unittest import mock

import pytest

import vinted_fast as fast


def _reason(title, brand):
    return fast._menswear_shape_reason({"title": title, "size": "L", "price": {"value": 14}}, brand, "other")


@pytest.mark.parametrize("title, brand", [
    ('Tom Ford "PGA Tour" performance polo. Size L', "tom ford"),
    ("Loro Piana 2016 Hazeltine Europe Ryder Cup Polo", "loro piana"),
    ("Brunello Cucinelli pradesi faux leather zip jacket", "brunello cucinelli"),
    ("Zegna faux fur coat", "zegna"), ("Canali faux suede jacket", "canali"),
    ("Zegna Sport Polo Shirt Navy Men's Large", "zegna"),
    ("Pre owned Zegna sports sweater", "zegna"),
    ("Ermenegildo Zegna Giacca impermeabile ZegnaSport", "zegna")])
def test_blocked_titles(title, brand):
    assert _reason(title, brand)
    with mock.patch.object(fast, "BLOCK_EVENT_TITLES", False):
        assert "12-24" not in str(_reason(title, brand))


@pytest.mark.parametrize("title, brand", [
    ("Loro Piana cashmere sweater fauxhawk", "loro piana"), ("Zegna quarter zip sweater", "zegna"),
    ("Zegna sport shirt L", "zegna"),  # a sport shirt is a garment, not the Sport line
    ("Zegna wool overcoat 42R faux fur collar", "zegna"),  # a real coat with a trim
    ("Canali wool coat, faux-fur lined", "canali"), ("Brioni sweater faux horn buttons", "brioni"),
    ("Tom Ford spga sweater", "tom ford")])
def test_whole_words_only(title, brand):
    assert _reason(title, brand) is None
