"""One seller edit seen in two feeds' stored copies must not reopen a row over and over."""
from test_w1222_review import _item, _judge, _look, make  # noqa: F401


def test_two_copies_of_one_row_do_not_ping_pong(make):
    """Two feeds hold different copies of a row for up to 120 s (one before, one after a seller edit)."""
    lane = make(same_rules=True)
    lane._free_reason = lambda *a: None
    a, b = _item(title="Brunello Cucinelli Cashmere Sweater"), _item(title="Brunello Cucinelli Cashmere Crewneck Pullover")
    _judge(lane, a, "listing's description names a flaw")
    looks = 0
    for turn in range(40):
        now = (b, a)[turn % 2]
        for item in _look(lane, [now]):
            looks += 1
            _judge(lane, item, "listing's description names a flaw")
    assert looks <= 2, f"{looks} page opens for one listing"
