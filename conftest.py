"""Keep every test off the repo's real state files (sweep 12-02).

Three strong-look tests settled paid-AI spend into the tracked ai_spend.db and
seen_items.db because the engine's ledger paths are relative to the cwd.
"""
import pytest

import ebay_deal_alert as engine


@pytest.fixture(autouse=True)
def _temp_ledgers(monkeypatch, tmp_path):
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "ai_spend.db"))
    monkeypatch.setattr(engine, "DB_PATH", str(tmp_path / "seen_items.db"))


@pytest.fixture(autouse=True)
def _older_price_limits(monkeypatch):
    """The rules written before 12-25 are tested at their own limits; the live $100
    limit and 40% coat line have their own tests in test_max_100.py."""
    import vinted_fast as fast
    monkeypatch.setattr(fast, "VINTED_MAX_ALL_IN", 0.0)
    monkeypatch.setattr(fast, "VINTED_GAP_COAT_MAX_SOLD_SHARE", 0.70)
