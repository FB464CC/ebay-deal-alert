"""A seller saying the camera is NOT tied to an account is good news, not a reject."""
import pytest

import ebay_deal_alert as engine


@pytest.mark.parametrize("text", [
    "Not registered to any account, ready to pair", "never linked to an account", "account removed, ready for a new owner",
    "isn't tied to my account"])
def test_freed_unit_is_kept(text):
    assert engine.car_electronics_pre_ai_hard_fail_reason("Garmin Dash Cam Mini 2", text, 40) is None


@pytest.mark.parametrize("text", [
    "still registered to my account", "locked to previous owner's account", "needs account removed", "account must be removed"])
def test_locked_unit_is_refused(text):
    assert engine.car_electronics_pre_ai_hard_fail_reason("Garmin Dash Cam Mini 2", text, 40)
