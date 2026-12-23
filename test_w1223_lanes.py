"""12-22: ntfy answered 429 to one GitHub machine for a whole run. What had no
Telegram copy was lost, and the weekly digest's numbers left Vinted out."""
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

import ebay_deal_alert as engine
from test_w1221_bugs_4 import _lane

ROOT = Path(__file__).resolve().parent
WORKFLOWS = ROOT / ".github" / "workflows"


class _Net:
    """ntfy refuses everything; Telegram answers `telegram_ok`."""

    def __init__(self, telegram_ok=True, ntfy_ok=False):
        self.ok, self.telegram, self.ntfy = {"t": telegram_ok, "n": ntfy_ok}, [], []

    def __call__(self, url, data=None, **_kwargs):
        telegram = "api.telegram.org" in url
        (self.telegram if telegram else self.ntfy).append(data)
        resp = mock.Mock(ok=self.ok["t" if telegram else "n"])
        if not resp.ok:
            resp.raise_for_status.side_effect = engine.requests.exceptions.HTTPError("429")
        return resp


@pytest.fixture
def net(monkeypatch):
    def use(**kwargs):
        fake = _Net(**kwargs)
        monkeypatch.setattr(engine.requests, "post", fake)
        return fake
    monkeypatch.setattr(engine, "NTFY_TOPIC", "topic-zz9")
    monkeypatch.setattr(engine, "TELEGRAM_BOT_TOKEN", "stub")
    monkeypatch.setattr(engine, "TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(engine.time, "sleep", lambda _s: None)
    return use


@pytest.mark.parametrize("priority", [3, 5])
def test_refused_notice_reaches_telegram_once_and_counts_as_sent(net, priority):
    fake = net()
    assert engine._send_ntfy_notice("Paid AI is out", "[AI BUDGET EXHAUSTED]", priority=priority) is True
    assert len(fake.telegram) == 1
    net(telegram_ok=False)
    assert engine._send_ntfy_notice("x", "y", priority=priority) is False


def test_notice_that_ntfy_took_stays_off_telegram(net):
    fake = net(ntfy_ok=True)
    assert engine._send_ntfy_notice("x", "y", priority=3) is True
    assert not fake.telegram


def test_refused_message_the_seller_ping_reaches_telegram(net, tmp_path):
    fake = net()
    assert _lane(tmp_path)._ntfy("MESSAGE Zegna $20", "body", "3", "speech_balloon") is True
    assert len(fake.telegram) == 1 and "disable_notification" not in fake.telegram[0]
    # CHECK UNFINISHED after a FAST ping: quiet, but it must arrive.
    assert _lane(tmp_path)._ntfy("CHECK UNFINISHED: x", "body", "2", "warning") is True
    assert fake.telegram[1]["disable_notification"] == "true"


def _digest(monkeypatch, rows):
    monkeypatch.setattr(engine, "_read_alert_log_records", lambda *a: [])
    monkeypatch.setattr(engine, "_read_vinted_fast_log_records", lambda: rows)
    monkeypatch.setattr(engine, "_weekly_ai_spend", lambda now: (1.0, 1.0))
    monkeypatch.setattr(engine, "_paid_ai_budget_snapshot", lambda **k: None)
    monkeypatch.setattr(engine, "starved_searches", lambda now: [])
    saved = mock.Mock()
    monkeypatch.setattr(engine, "_persist_weekly_ai_spend_snapshot", saved)
    engine.send_weekly_digest()
    return saved


def test_refused_digest_reaches_telegram(net, monkeypatch):
    fake = net()
    assert _digest(monkeypatch, []).called
    assert len(fake.telegram) == 1
    net(telegram_ok=False)
    with pytest.raises(engine.requests.exceptions.HTTPError):
        _digest(monkeypatch, [])


def test_digest_headline_counts_vinted_pings(net, monkeypatch):
    fake = net(ntfy_ok=True)
    now = datetime.now(timezone.utc)
    row = {"timestamp": (now - timedelta(hours=2)).isoformat(), "vinted_fast_lane": True, "delivered": False}
    _digest(monkeypatch, [
        {**row, "timestamp": (now - timedelta(days=9)).isoformat(), "verdict": "REJECTED"},
        {**row, "verdict": "REVIEW", "delivered": True, "vinted_instant_alerted": True},
        {**row, "verdict": "REJECTED", "vinted_instant_alerted": True},
        {**row, "verdict": "OFFER_ALERTED"},
        {**row, "verdict": "REJECTED"},
    ])
    assert fake.ntfy[0].decode().startswith("3 alerts this week")


def test_digest_adds_both_lanes_ai_ledgers(tmp_path, monkeypatch):
    now = datetime(2026, 12, 20, 18, tzinfo=timezone.utc)
    for name, usd in (("ai_spend.db", 1.5), ("ebay_ai_spend.db", 0.25)):
        with closing(sqlite3.connect(tmp_path / name)) as db:
            db.execute("CREATE TABLE ai_paid_spend (month TEXT, reserved_usd REAL)")
            db.execute("INSERT INTO ai_paid_spend VALUES ('2026-12', ?)", (usd,))
            db.commit()
    monkeypatch.setattr(engine, "AI_SPEND_DB_PATH", str(tmp_path / "ai_spend.db"))
    monkeypatch.setattr(engine, "_load_weekly_digest_state", lambda: {})
    assert engine._weekly_ai_spend(now)[1] == pytest.approx(1.75)


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("ntfy_ok", [True, False])
def test_lane_down_notice_falls_back_to_telegram(tmp_path, ntfy_ok):
    script = (ROOT / "tools" / "watch_lane.sh").read_text(encoding="utf-8")  # text mode: LF
    fakes = f"""
gh() {{ case "$*" in *".state"*) echo active;; *) :;; esac; }}
curl() {{ case "$*" in *ntfy.sh*) echo ntfy >> calls; {'true' if ntfy_ok else 'return 22'};; *telegram*) echo telegram >> calls;; esac; }}
"""
    (tmp_path / "w.sh").write_bytes((fakes + script).encode())
    env = {**os.environ, "GITHUB_REPOSITORY": "o/r", "WATCH_WAIT": "0", "TMPDIR": ".", "NTFY_TOPIC": "t",
           "TELEGRAM_BOT_TOKEN": "stub", "TELEGRAM_CHAT_ID": "42"}
    for _ in range(2):  # the second pass must stay quiet: he was told
        subprocess.run([shutil.which("bash"), "w.sh", "vinted-fast.yml"], cwd=tmp_path, env=env, check=False)
    assert (tmp_path / "calls").read_text().split() == (["ntfy"] if ntfy_ok else ["ntfy", "telegram"])


def test_every_step_that_can_ping_has_both_channels():
    for name in ("poll.yml", "vinted-fast.yml", "weekly-digest.yml"):
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert text.count("NTFY_TOPIC: ${{") == text.count("TELEGRAM_BOT_TOKEN: ${{") \
            == text.count("TELEGRAM_CHAT_ID: ${{"), name
