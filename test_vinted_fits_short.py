"""12-20: "(Fits Short)" on a quarter-zip read as shorts and the item was skipped."""
import pytest

import vinted_fast as fast


@pytest.mark.parametrize("title,bottoms", [
    ("Peter Millar 1/4 Zip Pullover Men's Large Olive Green Cotton Knit (Fits Short)", False),
    ("Zegna sweater L fits short", False), ("Brunello Cucinelli crewneck runs short", False),
    ("Peter Millar hoodie short in length", False), ("Canali cardigan, a bit short", False),
    ("Peter Millar Short", True), ("Golf short size 34", True), ("PM shorts", True),
    ("Fit short in length", False), ("Peter Millar Shackleford classic fit shorts", True),
    ("Kiton 42 Short suit", False),
])
def test_fits_short_is_a_fit_note_not_shorts(title, bottoms):
    assert bool(fast._PANTS.search(title)) is bottoms
