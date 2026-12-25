"""12-24: with the switch on, a listing over 10 minutes old gets no unchecked ping."""
from unittest import mock

import pytest

import test_recs_1203_vinted as recs
import vinted_fast as fast


@pytest.mark.parametrize(("limit", "age", "pings"), [
    (0, 600, True), (10, 600, False), (10, 11, False), (10, 10, True), (10, 0, True)])
def test_old_listing_waits_for_the_check(tmp_path, limit, age, pings):
    with mock.patch.object(fast, "VINTED_FAST_PING_MAX_AGE_MINUTES", limit):
        sent, ntfy = recs._instant(tmp_path, age)
    assert bool(sent) is pings and ntfy.called is pings


def test_ships_off():
    assert fast.VINTED_FAST_PING_MAX_AGE_MINUTES == 0
