"""12-21 fresh review of the w1221 batch: what the fixes themselves got wrong."""
import threading
from unittest import mock

import pytest

import ebay_deal_alert as engine
import vinted_fast as fast
from test_w1221_bugs_3 import COAT, _run

SEARCHES = {s["id"]: s for s in fast.enabled_vinted_searches()}
PM_ZIP = SEARCHES["vinted-peter-millar-quarter-zip"]


def _pm(title, summary):
    return fast._pm_plain_polo_reason({
        "vinted_brand_key": "peter millar", "listing": {"title": title}, "vinted_ai_summary": summary})


def test_a_quarter_zip_called_a_golf_shirt_still_pings(tmp_path):
    row, pushes = _run(tmp_path, "Peter Millar quarter zip golf shirt L", 4, "Peter Millar", PM_ZIP, 60,
                       size="L", summary="Navy performance quarter-zip pullover")
    assert len(pushes) == 1, row["reason"]


@pytest.mark.parametrize("title,summary", [
    ("Peter Millar Sun Comfort UPF 50 quarter zip golf shirt yellow", "Yellow quarter-zip pullover"),
    ("Peter Millar 1/4zip golf shirt", "Navy quarter-zip"), ("Peter Millar quarterzip golf polo", "Quarter-zip top"),
    ("Peter Millar merino polo sweater", "Navy merino polo sweater"),
])
def test_zips_and_sweaters_are_not_polos_whatever_the_seller_calls_them(title, summary):
    assert fast._menswear_shape_reason({"title": title, "size": "L"}, "peter millar") != fast._PM_POLO_OFF
    assert _pm(title, summary) is None


@pytest.mark.parametrize("title,summary", [
    ("Peter Millar polo t-shirt", "Navy short-sleeve polo shirt"), ("Peter Millar pull over polo", "x"),
    ("Peter Millar golf shirt pullover", "Striped polo shirt"), ("Peter Millar Summer Comfort", "Striped polo shirt"),
    ("Peter Millar Shirt", "Blue golf shirt"),
])
def test_real_polos_stay_off(title, summary):
    assert _pm(title, summary) == fast._PM_POLO_OFF


# --- review/2: one Telegram ping, not three, when only its photo is slow -------

def test_the_text_counts_as_sent_before_the_photo_is_up():
    photo_may_finish = threading.Event()

    def post(url, **_kwargs):
        if url.endswith("/sendPhoto"):
            photo_may_finish.wait(5)
        return mock.Mock(ok=True, raise_for_status=mock.Mock())

    with mock.patch.object(engine, "TELEGRAM_BOT_TOKEN", "t"), mock.patch.object(engine, "TELEGRAM_CHAT_ID", "1"), \
            mock.patch.object(engine.requests, "post", side_effect=post):
        thread = engine.telegram_mirror("STEAL x", "body", None, "https://images.example/a.jpg")
        thread.join(timeout=0.5)
        try:
            assert thread.is_alive() and thread.sent == [True]
        finally:
            photo_may_finish.set()
            thread.join(5)
    assert thread.sent == [True]


def test_a_failed_text_is_still_not_sent():
    with mock.patch.object(engine, "TELEGRAM_BOT_TOKEN", "t"), mock.patch.object(engine, "TELEGRAM_CHAT_ID", "1"), \
            mock.patch.object(engine.time, "sleep"), \
            mock.patch.object(engine.requests, "post", side_effect=engine.requests.exceptions.ConnectionError()):
        thread = engine.telegram_mirror("STEAL x", "body")
        thread.join(5)
    assert thread.sent != [True]


# --- review/3: a FAST ping never makes the feed loop wait for Telegram --------

def test_a_fast_ping_does_not_wait_for_telegram(tmp_path):
    lane = fast.VintedFastLane(searches=[COAT], state_path=tmp_path / "s", seen_db_path=tmp_path / "d",
                               log_path=tmp_path / "l", schedule=[])
    mirror = mock.Mock(sent=[])
    with mock.patch.object(engine, "NTFY_TOPIC", "topic-zz9"), mock.patch.object(fast.time, "sleep"), \
            mock.patch.object(engine, "telegram_mirror", return_value=mirror), \
            mock.patch.object(engine.requests, "post", side_effect=engine.requests.exceptions.HTTPError("429")):
        lane._ntfy("FAST $9", "body", "5", "zap")
        mirror.join.assert_not_called()
        lane._ntfy("OFFER $9", "body", "4", "moneybag")
        mirror.join.assert_called_once()


# --- review/4: doubt about size, year or fabric is not doubt about the brand ---

@pytest.mark.parametrize("desc", [
    "Not sure of size, designer shirt", "Not sure of the year, great brand", "not sure if it's real leather",
    "Can't confirm it is genuine cashmere", "I don't know if the lining is real silk",
    "Not sure about the size but the brand runs large",
])
def test_doubt_about_something_else_keeps_full_value(desc):
    assert not fast._seller_unsure({"listing": {"title": "Zegna sweater", "description": desc}})


@pytest.mark.parametrize("desc", [
    "not sure if real or fake", "don't know if it's authentic", "not sure of the brand",
    "can't verify that this is genuine", "I don't know if it is real, sold as is", "not sure if it's real Zegna", "not sure if it was ever authenticated",
])
def test_doubt_about_the_brand_still_halves(desc):
    assert fast._seller_unsure({"listing": {"title": "Zegna sweater", "description": desc}})


# --- review/5: an offer that is under his coat maximum doesn't say it is over ---


def test_an_offer_for_129_all_in_says_nothing_about_175(tmp_path):
    sent = []
    real = fast.VintedFastLane._ntfy
    with mock.patch.object(fast.VintedFastLane, "_ntfy", lambda self, *a, **k: sent.append(a) or real(self, *a, **k)):
        row, _pushes = _run(tmp_path, "Loro Piana wool overcoat plaid 42R", 180, "Loro Piana", COAT, 800,
                            size="42R", summary="Gray plaid wool overcoat")
    assert row["verdict"] == "OFFER_ALERTED"
    assert "~$129 all-in" in sent[-1][1] and "over your $175 max" not in sent[-1][1]


# --- review/6: work bags too come round more often than Peter Millar -----------

def test_coats_and_work_bags_both_beat_peter_millar_in_the_same_number_of_turns():
    texts = [f["query"] for kind, f in fast.build_feed_schedule() if kind == "text"]
    assert texts.count("briefcase") > texts.count("peter millar")
    assert texts.count("overcoat") > texts.count("peter millar")
    slots = {f["query"]: int(f.get("slots", 1)) for f in fast.VINTED_TEXT_FEEDS}
    assert sum(slots[q] for q in ("peter millar", "briefcase", "overcoat", "topcoat")) == 14  # 9 + 5 freed by the bigger brand search


# --- review/7: "may have" with a place named is this garment's stain, not a shop disclaimer ---

@pytest.mark.parametrize("desc,blocked", [
    ("May have small stains in the armpits and other flaws", True),
    ("Might show stains around the collar and other flaws", True),
    ("May have minor flaws, stains, marks, wear, or other imperfections", False),
])
def test_a_placed_stain_is_not_boilerplate(desc, blocked):
    reason = engine.condition_hard_fail_reason("Zegna sweater", f"Zegna sweater {desc}")
    assert bool(reason) is blocked
