import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "tools"))
import purchases as P  # noqa: E402

SNIP = ("Hello x, Your payment has been received. Your Vinted purchase receipt: Seller bob "
        "Order Peter Millar Summer Comfort Size L Paid $21.04 Item $18.00 Shipping $5.53 Vinted fee $1.60")


def rec(i, subj, snip=SNIP, date="2026-11-20T23:30:54Z"):
    return {"msg_id": i, "date": date, "subject": subj, "snippet": snip}


def test_parse_normal_bundle_refund_idempotent():
    rs = [rec("1", 'Your receipt for "Peter Millar Summer Comfort Size L"'),
          rec("1", 'Your receipt for "Peter Millar Summer Comfort Size L"'),
          rec("2", 'Your receipt for "Bundle 3 items"'),
          rec("3", 'Your refund for "Peter Millar Summer Comfort Size L!" is on its way')]
    out = P.parse_receipts(rs)
    assert len(out) == 2
    a = next(p for p in out if p["msg_id"] == "1")
    assert (a["seller"], a["paid"], a["item"], a["shipping"]) == ("bob", 21.04, 18.0, 5.53)
    assert a["refunded"] and not a["bundle"]
    assert next(p for p in out if p["msg_id"] == "2")["bundle"]


def test_similar_edge_cases():
    assert P.similar("Polo \U0001F3CC️ Shirt!!", "polo shirt")
    assert not P.similar("Polo Shirt L", "Fleece Jacket M")
    assert not P.similar("", "")


def buy(title, date="2026-11-20T12:00:00+00:00"):
    return {"title": title, "date": date, "paid": 20.0, "refunded": False, "bundle": False}


def dec(title, ts, delivered=False, **kw):
    return {"title": title, "timestamp": ts, "delivered": delivered, "item_id": title + ts, **kw}


def labels(ps, log):
    return [r["label"] for r in P.label_purchases(ps, log)]


def test_label_types():
    t = "Peter Millar polo L"
    assert labels([buy(t)], [dec(t, "2026-11-19T12:00:00+00:00", True)]) == ["alerted_bought"]
    assert labels([buy(t)], [dec(t, "2026-11-19T12:00:00+00:00", reason="r")]) == ["rejected_but_bought"]
    assert labels([buy(t)], []) == ["not_seen_bought"]
    assert labels([], [dec(t, "2026-11-19T12:00:00+00:00", True)]) == ["alerted_not_bought"]


def test_three_day_window():
    t = "Peter Millar polo L"
    assert labels([buy(t)], [dec(t, "2026-11-17T13:00:00+00:00", True)]) == ["alerted_bought"]
    out = labels([buy(t)], [dec(t, "2026-11-17T11:00:00+00:00", True)])
    assert sorted(out) == ["alerted_not_bought", "not_seen_bought"]


def test_report_median_needs_n3():
    ls = [{"label": "alerted_bought", "refunded": False, "ai_resale": 50 + i, "paid": 20 + i,
           "brand": "pm", "piece": "polo", "title": "t"} for i in range(3)]
    text, counts = P.build_report(ls)
    assert counts == {"alerted_bought": 3} and "pm polo: n=3" in text


def test_one_refund_clears_one_of_two_same_title_buys():
    import tools.purchases as tp
    rows = [
        {"msg_id": "a", "date": "2026-11-01T00:00:00Z", "subject": 'Your receipt for "casino table toper"', "snippet": "Paid $10.00"},
        {"msg_id": "b", "date": "2026-11-03T00:00:00Z", "subject": 'Your receipt for "casino table toper"', "snippet": "Paid $10.00"},
        {"msg_id": "r", "date": "2026-11-02T00:00:00Z", "subject": 'Your refund for "casino table toper" is on its way', "snippet": ""},
    ]
    out = {p["msg_id"]: p["refunded"] for p in tp.parse_receipts(rows)}
    assert out == {"a": True, "b": False}


def test_piece_word_boundaries():
    assert P.piece_of("Nike Sweatshirt L") == "sweatshirt"
    assert P.piece_of("Polo Shirt") == "polo"
    assert P.piece_of("that investment") == "other"
    assert P.piece_of("Wool Vest") == "vest"


def test_undated_and_mixed_dates_do_not_crash():
    assert P.parse_dt(None) is None and P.parse_dt("junk") is None
    assert P.parse_dt("2026-11-01T00:00:00") == P.parse_dt("2026-11-01T00:00:00Z")
    t = "Peter Millar polo L"
    undated = dict(buy(t), date=None)
    assert labels([undated], [dec(t, "2026-11-19T12:00:00")]) == []
    naive = buy(t, "2026-11-20T12:00:00")
    assert labels([naive], [dec(t, "2026-11-19T12:00:00Z", True)]) == ["alerted_bought"]
    rows = [{"msg_id": "a", "date": None, "subject": 'Your receipt for "x thing"', "snippet": ""},
            {"msg_id": "r", "date": "2026-11-02T00:00:00", "subject": 'Your refund for "x thing" is on its way', "snippet": ""}]
    assert [p["refunded"] for p in P.parse_receipts(rows)] == [True]
