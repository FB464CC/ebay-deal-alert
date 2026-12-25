import pytest

import vinted_fast as fast
from test_w1222_coat_shelf import lane  # noqa: F401


@pytest.mark.parametrize("text", [
    "Ermenegildo Zegna main line, not the Zegna Sport line", "mainline rather than Zegna Sport",
    "neither a diffusion line nor Zegna Sport", "Label reads Ermenegildo Zegna, no Zegna Sport."])
def test_label_text_that_rules_the_line_out_is_not_a_skip(text, lane):  # noqa: F811
    assert not fast._ZEGNA_LINE_LABEL.search(text)
    result = {"vinted_strong_checked": True, "vinted_brand_key": "zegna", "vinted_strong_brand_label_reason": text,
              "listing": {"title": "Zegna shirt"}, "item_price": 8}
    assert "mainline Zegna only" not in str(lane._strong_look_veto_reason(result))


@pytest.mark.parametrize("text", ["Label reads Zegna Sport", "Z Zegna label", "Z. Zegna", "No, Zegna Sport label"])
def test_the_lines_themselves_still_skip(text):
    assert fast._ZEGNA_LINE_LABEL.search(text)


def test_faux_still_blocked_unless_denied():
    assert fast._BLOCKED_TITLE_WORDS.search("Canali faux leather jacket")
    assert not fast._BLOCKED_TITLE_WORDS.search("Canali shearling, no faux fur")
