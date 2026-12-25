"""Verifier: a word that only ENDS in no/not/nor/than is not a denial."""
import pytest
import vinted_fast as fast


@pytest.mark.parametrize("title", [
    "Canali Milano faux leather jacket", "Zegna Merino faux fur coat", "Canali Torino faux suede jacket"])
def test_real_faux_after_a_word_ending_in_no(title):
    assert fast._BLOCKED_TITLE_WORDS.search(title)


@pytest.mark.parametrize("label", [
    "Merino Z Zegna label", "Label reads Milano Zegna Sport", "the label is none other than Zegna Sport"])
def test_real_sport_label_after_a_word_ending_in_no_or_other_than(label):
    assert fast._ZEGNA_LINE_LABEL.search(label)


@pytest.mark.parametrize("text", ["main line, not the Zegna Sport line", "mainline rather than Zegna Sport",
                                  "no Zegna Sport", "nor Zegna Sport", "not a Z Zegna"])
def test_denials_still_pass(text):
    assert not fast._ZEGNA_LINE_LABEL.search(text)
    assert not fast._BLOCKED_TITLE_WORDS.search("Canali jacket, not faux leather")
    assert not fast._BLOCKED_TITLE_WORDS.search("Canali jacket no faux leather")
