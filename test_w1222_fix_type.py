"""12-22 audit, "type" slice: title/description words read in the wrong sense."""
import ebay_deal_alert as engine
import vinted_fast as v


def shape(title, category="outerwear", size="L"):
    result = {"listing": {"title": title}}
    v._vinted_brand_and_floor(result)
    return v._menswear_shape_reason(
        {"title": title, "size": size}, result.get("vinted_brand_key"), category
    )


def text(haystack, title):
    return engine._text_safety_hard_fails(haystack, category="other", title=title)


def score(title, description=""):
    listing = {"title": title, "description": description, "platform": "vinted", "price": {"value": "20"}}
    result = engine.score_listing(listing, None, category="outerwear")
    return result["verdict"], result.get("reason")


def test_foreign_tie_word():
    assert v._VINTED_NECKTIE.search("Hermes Hermes corbata")
    assert v._VINTED_NECKTIE.search("Cravate Hermès")
    assert v._price_table_row({"listing": {"title": "Hermes corbata"}, "vinted_brand_key": "hermes"})
    assert not v._VINTED_NECKTIE.search("Hermes gaming keyboard")


def test_casual_jacket_with_chest_size_is_not_a_blazer():
    for title in ("Brunello Cucinelli leather jacket 42R", "Loro Piana suede bomber jacket size 50 R",
                  "Brunello Cucinelli down jacket 50 long"):
        assert shape(title) is None, title
    for title in ("Zegna Jacket 42R", "Canali button down collar jacket 42R",
                  "Canali leather blazer 42R", "Canali suede jacket only, suit jacket"):
        assert "lone" in shape(title), title


def test_set_of_zegna_shirts():
    assert v._shirt_house("zegna", "Set Of 2 Ermenegildo Zegna Button Down Casual Shirts L")
    assert not v._shirt_house("zegna", "Set of 2 Tommy Hilfiger Ermenegildo Zegna Shirts")


def test_quilted_lining_is_not_a_quilted_coat():
    search = {"id": "vinted-overcoat"}
    reason = lambda t: v._lane_reason({"title": t, "size": "42R", "price": {"value": "90"}}, search)
    assert reason("Hickey Freeman camel hair overcoat quilted lining 42R") is None
    assert "not a wool" in reason("Hickey Freeman quilted overcoat 42R")


def test_plain_word_pass_brands_in_description():
    for words in ("express shipping", "a small gap in the lining", "arrow logo on the button"):
        assert score("zegna wool overcoat", words)[1] != "brand on pass list", words
    assert score("express wool blazer")[1] == "brand on pass list"
    assert score("zegna blazer", "bought with a j.crew shirt")[1] == "brand on pass list"


def test_style_talk_is_not_a_logo():
    for title in ("loro piana hoodie stealth wealth", "peter millar shirt resort wear"):
        assert score(title)[1] != "corporate logo keyword match", title
    assert score("peter millar polo wealth partners")[1] == "corporate logo keyword match"


def test_messenger_bag_strap_is_not_womens():
    for title in ("louis vuitton briefcase", "gucci leather messenger"):
        assert text(f"{title} with crossbody strap, also a shoulder bag", title) is None
    assert text("gucci crossbody bag", "gucci crossbody bag")
    assert text("gucci messenger for women", "gucci messenger")


def test_button_down_mentioned_beside_a_suit_or_knit():
    for title in ("canali navy suit", "isaia topcoat", "canali crewneck"):
        assert text(f"{title}. looks great with a button down", title) is None, title
    assert text("canali button down suit shirt", "canali button down suit shirt")
    assert text("canali shirt. button down", "canali shirt")
