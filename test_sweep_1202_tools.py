"""Sweep 12-02 fixes: tools/purchases.py labeller, self_audit missing log,
platforms._vinted_item_to_listing bad photo entries. Made-up rows only."""
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent / "tools"))
import purchases as P  # noqa: E402
import platforms as p  # noqa: E402
import self_audit as sa  # noqa: E402

TS = "2026-11-19T12:00:00+00:00"


def buy(title, **kw):
    return {"title": title, "date": "2026-11-20T12:00:00+00:00", "paid": 20.0,
            "refunded": False, "bundle": False, **kw}


def dec(title, ts=TS, delivered=False, **kw):
    return {"title": title, "timestamp": ts, "delivered": delivered, "item_id": title + str(ts), **kw}


def one(ps, log):
    out = P.label_purchases(ps, log)
    return [(r["label"], r.get("alert_kind")) for r in out]


# 09b-F2 / 05-F2: offer, gift and FAST-ping alerts were labelled "rejected".
def test_offer_alert_counts_as_alerted():
    t = "Made Up House knit polo L"
    assert one([buy(t)], [dec(t, verdict="OFFER_ALERTED")]) == [("alerted_bought", "offer")]


def test_gift_alert_counts_as_alerted():
    t = "Made Up towel warmer"
    assert one([buy(t)], [dec(t, verdict="ALERTED", reason="gift watch alert")]) == [("alerted_bought", "gift")]


def test_fast_ping_counts_as_alerted():
    t = "Made Up House wool polo"
    log = [dec(t, verdict="REJECTED", reason="veto", vinted_instant_alerted=True)]
    assert one([buy(t)], log) == [("alerted_bought", "fast")]


def test_delivered_kind_and_plain_reject_unchanged():
    t = "Made Up House polo M"
    assert one([buy(t)], [dec(t, delivered=True, verdict="REVIEW")]) == [("alerted_bought", "alerted")]
    assert one([buy(t)], [dec(t, verdict="REJECTED")]) == [("rejected_but_bought", None)]


def test_unbought_offer_is_alerted_not_bought():
    assert one([], [dec("Made Up cardigan", verdict="OFFER_ALERTED")]) == [("alerted_not_bought", "offer")]
    assert one([], [dec("Made Up cardigan", verdict="REJECTED")]) == []


def test_report_splits_alert_kinds():
    t = "Made Up House knit polo L"
    labels = P.label_purchases([buy(t)], [dec(t, verdict="OFFER_ALERTED")])
    text, counts = P.build_report(labels)
    assert counts == {"alerted_bought": 1}
    assert "- alerted_bought offer: 1" in text


# 05-F1: the fast lane logs "<brand tag> <seller title>"; the receipt has the seller title.
def test_brand_prefixed_decision_title_matches_receipt():
    log = [dec("Made Up Millar Men's collared shirt", delivered=True, vinted_brand="Made Up Millar")]
    assert one([buy("Men's collared shirt")], log) == [("alerted_bought", "alerted")]
    # tag is the long house name, logged brand the short one
    log = [dec("Fakenzo Zeg Quarter button wool sweater", delivered=True, vinted_brand="Zeg")]
    assert one([buy("Quarter button wool sweater")], log) == [("alerted_bought", "alerted")]


def test_item_id_match_beats_title():
    log = [dec("Totally different title", delivered=True, item_id="vinted:5")]
    assert one([buy("Seller title", item_id="vinted:5")], log) == [("alerted_bought", "alerted")]
    log = [dec("Seller title", delivered=True, item_id="vinted:6")]
    assert sorted(one([buy("Seller title", item_id="vinted:5")], log)) == [
        ("alerted_not_bought", "alerted"), ("not_seen_bought", None)]


# 09b-F12: a present-but-unparsable timestamp crashed the join.
def test_bad_decision_timestamp_is_skipped():
    t = "Made Up House polo L"
    log = [dec(t, ts=None, delivered=True), dec(t, ts="", delivered=True), dec(t, ts="junk", delivered=True)]
    assert one([buy(t)], log) == [("not_seen_bought", None)]


# 09b-F3: a missing decision log must fail the weekly-audit job, not pass silently.
def test_self_audit_missing_log_is_loud(tmp_path, capsys):
    with mock.patch.object(sa, "send") as send:
        assert sa.main(["--log", str(tmp_path / "nope.jsonl"), "--dry-run"]) != 0
    send.assert_not_called()
    assert "no decision log" in capsys.readouterr().out


# 09b-F9: a non-dict photo entry crashed the live item conversion.
def test_vinted_item_to_listing_tolerates_bad_photos():
    item = {"id": 1, "title": "t", "price": {"amount": "5"}, "url": "/items/1",
            "photos": [None, "x", {"url": "https://img/2", "is_main": False}]}
    listing = p._vinted_item_to_listing(item)
    assert listing["additionalImages"] == [{"imageUrl": "https://img/2"}]
