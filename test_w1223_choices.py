"""Owner 12-22, "yes to all": Brooks Brothers coats only as Steals, cheap plaid coats from top houses,
a missing label photo, the short ping, and one quiet message when Vinted blocks the bot."""
from unittest import mock

import pytest

import alert_text
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT
from test_vinted_gap_coat import _coat
from test_w1223_pings import _lane, _result, _sent


@pytest.mark.parametrize("title, price, pings", [
    ("Brooks Brothers wool overcoat navy 42R", 50, False),  # the two he passed on
    ("Brooks Brothers wool overcoat navy 42R", 40, False),
    ("Brooks Brothers wool overcoat navy 42R", 25, True),   # 30% of ~$123 is $37 all-in
    ("Brooks Brothers wool overcoat navy 42R", 33, False),  # $37 with tax, over it with shipping
    ("Brooks Brothers Loro Piana Storm wool overcoat navy 42R", 40, True),  # 30% of ~$170 is $51
    ("Brooks Brothers Loro Piana Storm wool overcoat navy 42R", 55, False),
])
def test_a_brooks_brothers_coat_pings_only_as_a_true_steal(tmp_path, title, price, pings):
    send, _p, row = _coat(tmp_path, title, price, retail=900, summary="Navy wool overcoat",
                          brand="Brooks Brothers", confidence="high")
    assert send.called is pings, row["reason"]
    if not pings:
        assert "Brooks Brothers coat" in row["reason"]


@pytest.mark.parametrize("title, price, stopped", [
    ("Brooks Brothers Loro Piana BrooksStorm Wool Overcoat Mens 42R Black Italy", 100, True),
    ("Loro Piana Storm System car coat by Brooks Brothers L", 100, True),
    ("Loro Piana Storm System car coat by Brooks Brothers L", 40, False),
    ("Brooks Brothers Golden Fleece suit, coat 42R pants 36", 100, False),
    ("Loro Piana Storm System wool overcoat 42R", 100, False)])
def test_the_brooks_brothers_coat_line_holds_on_every_search(title, price, stopped):
    reason = fast._menswear_shape_reason(
        {"title": title, "size": "L", "price": {"value": price}}, "loro piana", "other")
    assert ("Brooks Brothers coat" in str(reason)) is stopped


def test_other_coats_still_pass_the_lane():
    assert fast._lane_reason({"title": "Canali Wool Overcoat 42R", "size": "42R"}, COAT) is None


@pytest.mark.parametrize("title, summary, price, pings", [
    ("Barneys New York wool overcoat 42R plaid", "Brown plaid wool overcoat", 40, True),
    ("Barneys New York wool overcoat 42R plaid", "Gray plaid wool overcoat", 65, False),  # 49% of used
    ("Hickey Freeman wool overcoat 42R", "Green houndstooth wool overcoat", 25, True),
    ("100% cashmere overcoat 42R plaid", "Gray plaid cashmere overcoat", 10, False),  # no top house
    ("Barneys New York wool overcoat 42R", "Burgundy wool overcoat", 40, False),  # solid odd color
])
def test_plaid_coat_only_from_a_top_house_at_40_percent_of_used(tmp_path, title, summary, price, pings):
    send, _p, row = _coat(tmp_path, title, price, retail=1200, summary=summary)
    assert send.called is pings, row["reason"]


def _strong(reason, price=9.0, **extra):
    return {"vinted_strong_checked": True, "vinted_strong_counterfeit_indicators": True,
            "vinted_strong_counterfeit_reason": reason, "vinted_strong_label_other_brand": False,
            "vinted_strong_brand_label_visible_and_consistent": False, "deal_rating": "Steal",
            "vinted_brand_key": "zegna", "vinted_strong_condition_grade": "good",
            "listing": {"title": "Ermenegildo Zegna dress shirt 16.5", "size": "L",
                        "price": {"value": price}}, **extra}


@pytest.mark.parametrize("reason", [
    "No brand label is visible to verify authenticity.",
    "No brand label is visible in the provided photos.",
    "The neck label is not shown in any photo.",
    "Insufficient photos provided (only one photo of the front and an icon) to verify construction, tags, or authenticity markers.",
])
def test_only_a_missing_label_photo_is_a_ping_that_asks_for_it(tmp_path, reason):
    result = _strong(reason)
    veto = _lane(tmp_path)._strong_look_veto_reason(result)
    assert "counterfeit" not in str(veto) and "label" not in str(veto), veto
    assert alert_text.NO_LABEL in fast._owner_notes(result)
    dear = _strong(reason, price=16.0)
    assert "counterfeit indicators" in _lane(tmp_path)._strong_look_veto_reason(dear)


@pytest.mark.parametrize("reason", [  # all from the 30-day log
    "The interior tags lack any Zegna branding, naming, or proper designer identification, suggesting an unbranded or generic leather jacket falsely attributed to Zegna.",
    "The visible care tag does not clearly state 'Ermenegildo Zegna' or 'Zegna' as the brand, which is highly unusual for an authentic Zegna garment.",
    "No brand label is visible to verify authenticity. The tie's construction and pattern do not strongly suggest Hermes quality without a label.",
    "The 'Zegna Sport' neck label appears inconsistent with genuine Zegna Sport branding in font and overall presentation.",
    "The garment has a TaylorMade logo on the chest, which is inconsistent with the claimed Peter Millar brand. The collar tag is unreadable, preventing verification of the actual brand.",
    "The visible label 'REGULAR FIT' is not a Zegna brand label and suggests a different, possibly generic, maker.",
    "The back label and 'SILK 100%' tag fonts, embroidery density, and sloppy tag attachment stitching are characteristic of counterfeit silk ties.",
    "", None,
])
def test_a_real_sign_of_a_fake_still_blocks_at_any_price(tmp_path, reason):
    assert "counterfeit indicators" in _lane(tmp_path)._strong_look_veto_reason(_strong(reason))


@pytest.mark.parametrize("extra", [
    {"vinted_seller_note": "SCAM RISK: 0-review seller"}, {"vinted_label_cut": True},
    {"vinted_strong_label_cut": True}, {"vinted_strong_counterfeit_indicators": None},
    {"vinted_strong_brand_label_visible_and_consistent": None}])
def test_a_missing_label_photo_must_be_the_only_problem(tmp_path, extra):
    result = _strong("No brand label is visible to verify authenticity.", **extra)
    assert _lane(tmp_path)._strong_look_veto_reason(result)


def test_full_ping_is_one_line_then_the_small_print():
    result = _result("Loro Piana cashmere sweater grey", 45, vinted_strong_size_on_tag="L",
                     vinted_strong_condition_grade="excellent", estimated_retail_price=1500,
                     listing_age_note="Price cut: was $190, now $45. Listed ~9 days ago",
                     vinted_seller_note="5.0/5 (12 reviews)", vinted_resale_basis="real sold prices",
                     vinted_fit_line="Ask: how wide?")
    title, body = _sent(result)
    assert body.splitlines() == [
        "Pay ~$54 · sells used ~$196",
        "Ask: how wide?",
        "",
        '"Loro Piana cashmere sweater grey"',
        "tag says L · excellent · seller 5.0/5 (12 reviews) · new ~$1,500",
        "Price cut: was $190, now $45. Listed ~9 days ago"]
    assert title.startswith("$45 ") and title.endswith("cashmere sweater, L")


def test_a_long_title_cut_from_the_top_is_kept_in_the_body():
    long = "Canali " + "very soft wool cashmere sweater " * 3 + "size 52"
    assert "Canali very soft wool cashmere sweater very soft" in _sent(_result(long))[1].splitlines()[2]


def _blocked(tmp_path, pauses, now=10_000.0):
    lane = _lane(tmp_path)
    lane.clock, lane._pauses = (lambda: now), pauses
    return lane


def test_an_hour_of_blocking_sends_one_quiet_message_a_day(tmp_path):
    pauses = [(10_000.0 - 900 * n, 890) for n in range(1, 5)]
    lane, state = _blocked(tmp_path, list(pauses)), {"searches": {}}
    with mock.patch.object(lane, "_ntfy") as ntfy:
        lane._maybe_blocked_notice(state)
        lane._blocked_notice.result()
        lane._maybe_blocked_notice(state)
        # a restarted run reads the day back from the saved state
        again = _blocked(tmp_path, list(pauses))
        with mock.patch.object(again, "_ntfy") as second:
            again._maybe_blocked_notice(fast._load_state(lane.state_path))
            assert not second.called
    assert ntfy.call_count == 1
    assert ntfy.call_args.args[2] == "2" and ntfy.call_args.kwargs["silent_mirror"] is True


@pytest.mark.parametrize("pauses", [[], [(9_000.0, 900)], [(1_000.0 * n, 60) for n in range(10)],
                                    [(2_000.0, 3_600)]])  # short, scattered, or long over
def test_short_or_old_pauses_stay_silent(tmp_path, pauses):
    lane = _blocked(tmp_path, pauses)
    with mock.patch.object(lane, "_ntfy") as ntfy:
        lane._maybe_blocked_notice({"searches": {}})
    assert not ntfy.called and lane._blocked_notice is None
