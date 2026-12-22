import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import self_audit as sa

NOW = datetime.now(timezone.utc)


def rec(title, verdict, days=1, price=20.0, first=60.0, strong=60.0, cons=None, **kw):
    r = {"timestamp": (NOW - timedelta(days=days)).isoformat(), "item_id": "vinted:1",
         "title": title, "url": "https://www.vinted.com/items/1", "price": price,
         "item_price": price - 5, "verdict": verdict, "category": "other",
         "estimated_resale_value": first, "vinted_strong_estimated_resale_value": strong,
         "vinted_ai_raw_resale": first}
    if cons is not None:
        r["vinted_conservative_resale_value"] = cons
    r.update(kw)
    return r


def rows():
    out = [
        rec("Isaia Polo Navy", "REVIEW", delivered=True, first=90),            # AI-only alert
        rec("Isaia Dress Shirt", "REJECTED", price=30, cons=70, reason="expected paid $30 exceeds 40% of conservative $70 resale"),  # gap, near miss: 30 vs 28 -> +7%
        rec("Isaia Dress Shirt", "REJECTED", price=60, cons=70, reason="expected paid $30 exceeds 40% of conservative $70 resale"),  # gap, not near
        rec("Zegna Dress Shirt", "REVIEW", delivered=True, first=50),          # row alert (35)
        rec("Zegna Shirt Blue", "REJECTED", first=45),
        rec("Zegna Shirt White", "REJECTED", first=40),
        rec("Peter Millar Polo", "OFFER_ALERTED", first=60),
        rec("Old Isaia Polo", "REVIEW", delivered=True, days=9),                # outside window
        rec("Canali Shirt", "STRONG_LOOK_UNAVAILABLE", first=None, strong=None),
        rec("Canali Shirt", "NO_AI_BUDGET", first=None, strong=None),
        {"type": "feedback", "outcome": "bought", "item_id": "vinted:1",
         "timestamp": (NOW - timedelta(days=2)).isoformat()},
    ]
    return out


def write(tmp_path, data=None):
    p = tmp_path / "log.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in (data or rows())), encoding="utf-8")
    return p


def test_window_and_counts(tmp_path):
    loaded = sa.load(write(tmp_path), 7)
    assert len(loaded) == 10  # old row dropped
    rep = sa.analyze(loaded)
    assert rep["decisions"] == 9 and rep["alerts"] == 3 and rep["feedback"] == 1
    assert rep["blind"] == {
        "STRONG_LOOK_UNAVAILABLE": 1, "NO_AI_BUDGET": 1, "CRASHED": 0, "DELIVERY_FAILED": 0}


def test_alert_mix(tmp_path):
    rep = sa.analyze(sa.load(write(tmp_path), 7))
    assert rep["by_category"] == [("other", 3)]
    assert ("isaia polo", 1) in rep["by_combo"]


def test_ai_only_recomputed_not_flag_trusted(tmp_path):
    data = rows()
    data[0]["vinted_price_table"] = True  # lying flag; no Isaia polo row exists
    data[3]["vinted_price_table"] = False  # Zegna shirt does have a row
    rep = sa.analyze(sa.load(write(tmp_path, data), 7))
    assert [r["title"] for r in rep["ai_only"]] == ["Isaia Polo Navy"]


def test_pm_plain_shirt_now_has_a_row():
    assert sa.table_row({"title": "Peter Millar Shirt"}) is not None


def test_gaps_ranked(tmp_path):
    rep = sa.analyze(sa.load(write(tmp_path), 7))
    assert rep["gaps"][0] == (("isaia", "shirt"), 2)
    assert (("isaia", "polo"), 1) in rep["gaps"]


def test_near_miss_math(tmp_path):
    rep = sa.analyze(sa.load(write(tmp_path), 7))
    assert len(rep["near"]) == 1
    miss, r = rep["near"][0]
    assert abs(miss - (30 / 28 - 1)) < 1e-9 and r["price"] == 30


def test_calibration_min_samples_and_pct(tmp_path):
    rep = sa.analyze(sa.load(write(tmp_path), 7))
    (key, n, med, rowv, pct), = rep["calibration"]
    assert key == ("zegna", "shirt") and n == 3 and rowv == 35 and med == 45
    assert round(pct) == 29
    two = [r for r in rows() if r.get("title") != "Zegna Shirt White"]
    assert sa.analyze(sa.load(write(tmp_path, two), 7))["calibration"] == []


def test_push_body_cap_and_content(tmp_path):
    rep = sa.analyze(sa.load(write(tmp_path), 7))
    body = sa.push_body(rep)
    assert len(body) <= 900 and body.endswith("Reply in Claude: good/bad + why")
    assert "Isaia Polo" in body
    rep["ai_only"] = rep["ai_only"] * 20
    rep["gaps"] = [(("x" * 80, "y"), 1)] * 8
    assert len(sa.push_body(rep)) <= 900


def test_alert_filter_uses_delivered_flag():
    assert sa.is_alert({"verdict": "REVIEW", "delivered": True})
    assert not sa.is_alert({"verdict": "REVIEW", "delivered": False})
    assert sa.is_alert({"verdict": "OFFER_ALERTED"})


def test_near_miss_uses_expected_paid_gamecock_bar_and_reason(tmp_path):
    bar = "expected paid $x exceeds 40% of conservative $70 resale"
    data = [
        rec("Isaia Dress Shirt", "REJECTED", price=99, cons=70, vinted_expected_paid=30, reason=bar),
        # Gamecocks bar is 50%: 35 is exactly at 35 -> not a miss; 36 is +2.9%
        rec("Isaia Gamecocks Shirt", "REJECTED", price=36, cons=70, reason=bar),
        rec("Isaia Dress Shirt", "REJECTED", price=30, cons=70, reason="over the $20 all-in cap for this brand"),
    ]
    rep = sa.analyze(sa.load(write(tmp_path, data), 7))
    assert sorted(round(m, 3) for m, _ in rep["near"]) == [0.029, 0.071]


def test_missing_log_fails_loudly(tmp_path, capsys):
    with mock.patch.object(sa, "send") as send:
        assert sa.main(["--log", str(tmp_path / "nope.jsonl")]) == 1
    send.assert_not_called()


def test_artifact_drops_feedback(tmp_path):
    art = tmp_path / "a.jsonl"
    with mock.patch.object(sa, "send"):
        sa.main(["--log", str(write(tmp_path)), "--report", str(tmp_path / "r.md"), "--artifact-log", str(art)])
    assert "feedback" not in art.read_text()


def test_workflow_cache_paths_match_lane():
    import re
    def paths(f):
        m = re.search(r"cache/restore@v4\s+with:\s+path: \|((?:\s+\S+)+?)\s+key:", open(f).read())
        return m.group(1).split()
    assert paths(".github/workflows/weekly-audit.yml") == paths(".github/workflows/vinted-fast.yml")


def test_dry_run_sends_nothing(tmp_path, capsys):
    with mock.patch.object(sa, "send") as send:
        assert sa.main(["--log", str(write(tmp_path)), "--dry-run"]) == 0
    send.assert_not_called()
    assert "Reply in Claude" in capsys.readouterr().out


def test_real_run_writes_without_pushing(tmp_path):
    rpt = tmp_path / "r.md"
    art = tmp_path / "a.jsonl"
    with mock.patch.object(sa, "send") as send:
        sa.main(["--log", str(write(tmp_path)), "--report", str(rpt), "--artifact-log", str(art)])
    send.assert_not_called()  # owner 12-09: no weekly push
    assert "AI-only alerts" in rpt.read_text(encoding="utf-8")
    assert len(art.read_text().splitlines()) == 10  # 30-day window keeps the 9-day-old row; feedback dropped
