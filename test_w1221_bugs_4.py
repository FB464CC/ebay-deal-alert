"""12-21: alerts that reached no phone were logged as sent, or thrown away."""
from pathlib import Path
from unittest import mock

import ebay_deal_alert as engine
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT, _item, _run

HTTP429 = engine.requests.exceptions.HTTPError("429")


class _Mirror:
    def __init__(self, ok):
        self.sent = [ok]

    def join(self, timeout=None):
        pass


def _lane(tmp_path):
    return fast.VintedFastLane(searches=[COAT], state_path=tmp_path / "s", seen_db_path=tmp_path / "d",
                               log_path=tmp_path / "l", schedule=[])


def test_push_counts_as_sent_only_if_a_channel_took_it(tmp_path):
    for ok in (True, False):
        with mock.patch.object(engine, "NTFY_TOPIC", "topic-zz9"), mock.patch.object(fast.time, "sleep"), \
                mock.patch.object(engine, "telegram_mirror", return_value=_Mirror(ok)), \
                mock.patch.object(engine.requests, "post", side_effect=HTTP429):
            assert _lane(tmp_path)._ntfy("OFFER x", "body", "4", "moneybag") is ok


def test_telegram_tries_again_after_a_dropped_connection():
    good = mock.Mock(ok=True, raise_for_status=mock.Mock())
    with mock.patch.object(engine.time, "sleep"), mock.patch.object(
            engine.requests, "post", side_effect=[engine.requests.exceptions.ConnectionError(), good]) as post:
        assert engine._telegram_send("STEAL x") is True
    assert post.call_count == 2
    with mock.patch.object(engine.requests, "post", side_effect=engine.requests.exceptions.ReadTimeout()) as post:
        assert engine._telegram_send("STEAL x") is False
    assert post.call_count == 1  # it may have been delivered: no duplicate


def test_undelivered_steal_is_not_thrown_away(tmp_path):
    lanes = []
    real_init = fast.VintedFastLane.__init__

    def init(self, *a, **k):
        real_init(self, *a, **k)
        lanes.append(self)

    failing = mock.Mock(side_effect=HTTP429)
    item = _item("Brioni wool overcoat charcoal 42L", 75, "Brioni", size="42L")
    with mock.patch.object(fast.VintedFastLane, "__init__", init), \
            mock.patch("test_vinted_coat_bag_lanes.mock.patch.object", _patch_send(failing)):
        _s, _p, row = _run(tmp_path, item, COAT, ai_resale=600, tag="42L")
    assert row["verdict"] == "DELIVERY_FAILED"
    assert lanes[0]._retry_due == {row["item_id"]}
    conn = engine.init_db(lanes[0].seen_db_path)
    assert not fast._already_seen(conn, None, row["item_id"])
    conn.close()


def _patch_send(failing):
    real = mock.patch.object

    def patch(target, name, *a, **k):
        return real(target, name, failing) if name == "send_alert" else real(target, name, *a, **k)
    return patch


def test_poll_lane_has_the_second_channel():
    poll = (Path(engine.__file__).parent / ".github/workflows/poll.yml").read_text(encoding="utf-8")
    assert "TELEGRAM_BOT_TOKEN: ${{ secrets" in poll and "TELEGRAM_CHAT_ID: ${{ secrets" in poll
