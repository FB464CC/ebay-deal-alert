"""w1221 speed: a runner whose session is refused at the homepage retried it
every second and the run never reported that it was blocked."""

import os
from unittest import mock

import pytest

import platforms as marketplaces
import vinted_fast as fast


class _Refused:
    def __init__(self, status):
        self.status, self.asked = status, 0

    def __call__(self, *_args, **_kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def get(self, *_args, **_kwargs):
        self.asked += 1
        return mock.Mock(status=self.status, cookies={})


def _run(tmp_path, status, seconds):
    clock = [0.0]
    lane = fast.VintedFastLane(
        state_path=tmp_path / "s.json", seen_db_path=tmp_path / "d.db",
        log_path=tmp_path / "l.jsonl", main_seen_db_path=tmp_path / "none.db",
        run_seconds=seconds, clock=lambda: clock[0],
        sleeper=lambda s: clock.__setitem__(0, clock[0] + s),
    )
    site = _Refused(status)
    marketplaces._discard_vinted_session(None)
    with (
        mock.patch("scrapling.fetchers.FetcherSession", site),
        mock.patch.object(lane, "_note") as note,
        mock.patch.object(lane, "_maybe_poll_feedback"),
        mock.patch.object(lane, "_maybe_heartbeat"),
        mock.patch.object(fast.faulthandler, "dump_traceback_later"),
        mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}),
    ):
        totals = lane.run()
    return site.asked, totals, note


@pytest.mark.parametrize("status", [403, 429])
def test_a_refused_homepage_backs_off_like_any_other_refusal(tmp_path, status):
    asked, totals, note = _run(tmp_path, status, 48 * 60)
    # 60, 120, 240, 480 s, then every 15 min; it was one a second (2,855 on 12-09).
    assert asked <= 15
    assert totals["backoffs"] >= 5
    assert "blocked by Vinted for" in note.call_args.args[1]


def test_a_homepage_hiccup_is_still_retried_at_once(tmp_path):
    asked, totals, _note = _run(tmp_path, 502, 30)
    assert asked >= 20 and not totals.get("backoffs")
