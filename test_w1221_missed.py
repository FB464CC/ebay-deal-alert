"""w1221 audit, slice "missed": good listings the bot saw and wrongly turned down."""
import pytest

import vinted_fast as v

engine = v.engine


ZEGNA_165 = "Ermenegildo Zegna men\u2019s dress shirt size 42/16.5"  # 11220440015, $7


def test_stated_165_collar_beats_an_xl_letter_size():
    listing = {"title": ZEGNA_165, "size": "XL"}
    assert v._off_size_reason(listing, "other") is None
    assert v._ai_lone_tailoring_reason(
        "A blue Ermenegildo Zegna button-down dress shirt.", "other", listing, "zegna") is None


@pytest.mark.parametrize("title,size", [
    ("Ermenegildo Zegna Mens dress shirt XL", "XL"),
    ("Ermenegildo Zegna two ply cotton dress shirt 44/17.5", "XL"),
    ("Ermenegildo Zegna dress shirt 42/16.5", "XXL"),
    (ZEGNA_165, "44/17.5"),
])
def test_other_xl_dress_shirts_still_blocked(title, size):
    listing = {"title": title, "size": size}
    assert v._off_size_reason(listing, "other") or v._menswear_shape_reason(listing, "zegna", "other")


def _condition2(text):
    title = "ermenegildo zegna sweater l"
    return engine.condition_hard_fail_reason(title, f"{title} {text}", light_stains_ok=True)


@pytest.mark.parametrize("text", [
    "brand tag ripped out", "the neck label was torn out", "label is torn out, otherwise perfect",
    "previous owner ripped the tag out", "size tag has been torn out but the measurements line up",
])
def test_torn_out_label_is_not_a_torn_garment(text):
    assert _condition2(text) is None


@pytest.mark.parametrize("text", [
    "tag is torn out and sleeve is torn", "torn at the tag", "label torn out, stains on front",
    "ripped along the seam near the label",
])
def test_real_tears_still_block(text):
    assert _condition2(text)


def test_photo_check_naming_only_a_cut_label_is_not_damage():
    assert v._light_damage_only("Brand label is cut out")
    assert v._light_damage_only("neck label torn out")
    assert not v._light_damage_only("Brand label is cut out, hole on sleeve")


def test_ebay_wording_unchanged():
    title = "zegna sweater l"
    assert engine.condition_hard_fail_reason(title, f"{title} label torn out")


def _condition3(text):
    title = "peter millar quarter zip l"
    return engine.condition_hard_fail_reason(title, f"{title} {text}", light_stains_ok=True)


# The logged clause of each rejected item.
@pytest.mark.parametrize("text", [
    "ask if there are any stains or holes i will double-check",  # 10932264949, 10942036080
    "normal odors, dirt, scuffs, dust, or occasional unnoticed stains",  # 11041228219
    "any flaws or stains will be pointed out in the photos",  # 11232754207
    "therefore, you may find a small pick, stain, fuzz balls, etc",  # 11208430151
    "may have minor flaws, stains, marks, wear, or other imperfections",  # 11208995834
    "logo can be seam ripped out",  # 11238241993
])
def test_shop_disclaimer_is_not_a_stain_report(text):
    assert _condition3(text) is None


@pytest.mark.parametrize("text", [
    "may have a stain on the sleeve, pilling, etc", "has holes, stains, fading and other flaws",
    "any flaws are pictured, stains on collar", "stains will be hard to remove",
    "previously unnoticed stain on the cuff", "seam ripped on left side",
    "if there are any stains or holes ask. stains on back",
])
def test_reported_damage_still_blocks(text):
    assert _condition3(text)


def _safety(title, description):
    return engine._text_safety_hard_fails(
        f"{title} {description}".lower(), category="other", title=title.lower())


@pytest.mark.parametrize("text", [
    "from a smoke free home with one dog", "we have a dog", "my dog is hypoallergenic",
    "worn twice for dog walks",
])
def test_a_dog_in_the_house_is_not_a_pet_product(text):
    assert _safety("Men\u2019s Peter Millar Wool/Silk 1/4 Zip", text) is None  # 11206053601


@pytest.mark.parametrize("title,text", [
    ("Barbour waxed dog jacket", ""), ("Barbour waxed jacket", "dog coat, size medium"),
    ("Barbour quilted vest", "made for small dogs"), ("Ralph Lauren sweater", "fits a large dog"),
    ("Ralph Lauren cashmere", "luxury pet bed"),
])
def test_real_pet_products_still_blocked(title, text):
    assert "pet product" in str(_safety(title, text))


def test_photo_summary_dog_logo_is_not_a_pet_product():
    def merge(title, summary):
        return v._merge_ai_result(
            {"listing": {"title": title}, "vinted_brand_key": "peter millar"},
            {"summary": summary, "damage_found": False, "weird_logo_found": False}, "golf")
    # 10930342276
    assert merge("Peter Millar Men\u2019s golf shirt", "Golf shirt with a small embroidered dog logo.") is None
    assert "pet product" in merge("Barbour jacket", "A Barbour waxed dog coat.")


@pytest.mark.parametrize("title", [
    "Peter Millar Men\u2019s XL Forge Crown Sport Performance 1/4 Zip Pullover Shirt",  # 11252925165 + 2 more
    "Peter Millar pullover shirt XL",  # 11010412982
    "Peter Millar Lux Zippered Shirt",  # 11064610010
    "Peter Millar John Deere Hooded Shirt",  # 11008421414
])
def test_xl_zip_or_pullover_called_a_shirt_is_not_a_dress_shirt(title):
    assert v._off_size_reason({"title": title, "size": "XL"}, "golf") is None


@pytest.mark.parametrize("title,size", [
    ("Peter Millar Button Down Shirt", "XL"), ("Ermenegildo Zegna shirt", "XL"),
    ("Peter Millar dress shirt, looks great under a sweater", "XL"),
    ("Peter Millar Pullover 1/4 Zip Shirt XXL Gray", "XXL"),  # 11228744021
])
def test_real_xl_dress_shirts_and_xxl_still_blocked(title, size):
    assert v._off_size_reason({"title": title, "size": size}, "golf")


def test_a_size_before_zegna_is_still_mainline_zegna():
    title = "Men\u2019s L Ermenegildo Zegna shirt"  # 11221089933
    assert v._shirt_house("zegna", title)
    assert v._ai_lone_tailoring_reason(
        "A striped Ermenegildo Zegna button-up shirt.", "other", {"title": title, "size": "L"}, "zegna") is None


@pytest.mark.parametrize("title", [
    "Tommy Hilfiger Ermenegildo Zegna Button Up", "Large Tommy Hilfiger Ermenegildo Zegna Button Up",
    "Men's L Z Zegna shirt",
])
def test_other_makers_and_diffusion_lines_stay_out(title):
    assert not v._shirt_house("zegna", title)
