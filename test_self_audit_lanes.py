"""Round 3 (12-15): the weekly self-audit lists the silent coat/bag Good band."""
import self_audit


def test_good_band_rows_get_their_own_report_section():
    rows = [
        {"timestamp": "2026-12-15T12:00:00+00:00", "verdict": "REJECTED", "title": "Kiton cashmere overcoat 52R",
         "vinted_expected_paid": 430.0, "lane_good_band": True, "lane_row_value": 716.0,
         "url": "https://www.vinted.com/items/1", "reason": "price table: over half"},
        {"timestamp": "2026-12-15T12:00:00+00:00", "verdict": "REJECTED", "title": "Isaia overcoat 52R",
         "vinted_expected_paid": 200.0, "url": "https://www.vinted.com/items/2"},
    ]
    md = self_audit.report_md(self_audit.analyze(rows))
    section = md.split("## Coat/bag Good band (not pinged): 1", 1)[1]
    assert "Kiton cashmere overcoat 52R | all-in $430 | row $716 | 60% of row | https://www.vinted.com/items/1" in section
    assert "Isaia" not in section


def test_no_good_band_rows_still_prints_the_heading():
    md = self_audit.report_md(self_audit.analyze([]))
    assert "## Coat/bag Good band (not pinged): 0" in md


def test_dry_run_digest_lists_the_good_band(capsys, tmp_path):
    import json
    from datetime import datetime, timezone
    row = {"timestamp": datetime.now(timezone.utc).isoformat(), "verdict": "REJECTED",
           "title": "Hermes leather briefcase", "vinted_expected_paid": 300.0, "lane_good_band": True,
           "lane_row_value": 691.0, "url": "https://www.vinted.com/items/9"}
    log = tmp_path / "log.jsonl"
    log.write_text(json.dumps(row) + "\n", encoding="utf-8")
    assert self_audit.main(["--log", str(log), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Good band: 1" in out
    assert "Hermes leather briefcase | all-in $300 | row $691 | 43% of row" in out
