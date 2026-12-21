"""12-21: a crashed check or an undelivered alert was invisible in the weekly audit."""
import json
from unittest import mock

import pytest

import self_audit
import vinted_fast as fast
from test_vinted_coat_bag_lanes import COAT, _item


def test_crashed_item_leaves_a_row_the_audit_counts(tmp_path):
    lane = fast.VintedFastLane(searches=[COAT], state_path=tmp_path / "s", seen_db_path=tmp_path / "d",
                               log_path=tmp_path / "l", main_seen_db_path=tmp_path / "m", schedule=[])
    item = _item("Zegna wool overcoat 42R", 70, "Zegna", size="42R", item_id="77")
    with mock.patch.object(lane, "_process_item", side_effect=KeyError("x")), pytest.raises(KeyError):
        lane._process_queued_item(item, COAT, None)
    row = json.loads((tmp_path / "l").read_text(encoding="utf-8"))
    assert row["verdict"] == "CRASHED" and row["search_id"] == COAT["id"] and "KeyError" in row["reason"]
    blind = self_audit.analyze([row, {**row, "verdict": "DELIVERY_FAILED"}])["blind"]
    assert blind["CRASHED"] == blind["DELIVERY_FAILED"] == 1
