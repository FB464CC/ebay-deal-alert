"""W1223 values audit: the right sold price has to reach the judging step."""
import pytest

import vinted_fast as fast


def _row(title, tag=None, description=None, summary=""):
    return fast._price_table_row({
        "listing": {"title": title, "description": description},
        "search_id": "vinted-zegna-polo", "vinted_fabric_tag": tag,
    }, summary)


@pytest.mark.parametrize("title,tag,description,value", [
    ("Ermenegildo Zegna polo shirt L", "100% cashmere", None, 175),
    ("Ermenegildo Zegna polo shirt L", None, "Lovely polo, 100% cashmere, size L", 175),
    ("Ermenegildo Zegna polo shirt L", "Wool 70% Cashmere 30%", None, 110),
    ("Ermenegildo Zegna polo shirt L", "100% virgin wool", None, 65),
    ("Brioni polo shirt L", None, "100% merino wool", 95),
])
def test_a_knit_polo_is_valued_by_its_stated_fabric(title, tag, description, value):
    assert _row(title, tag, description)[0] == value


@pytest.mark.parametrize("title,tag,description,value", [
    ("Ermenegildo Zegna polo shirt L", None, None, 50),
    ("Ermenegildo Zegna polo shirt L", "100% cotton", None, 50),
    ("Ermenegildo Zegna polo shirt L", "95% cotton 5% cashmere", None, 50),
    ("Ermenegildo Zegna polo shirt L", None, "looks great under a cashmere coat", 50),
    ("Brioni polo shirt L", "100% cotton", None, 70),
    ("Canali polo shirt L", "100% wool", None, 40),
    ("Ermenegildo Zegna wool polo L", None, None, 65),
])
def test_other_polos_keep_their_row(title, tag, description, value):
    assert _row(title, tag, description)[0] == value
