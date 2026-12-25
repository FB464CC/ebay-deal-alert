import closet_gaps as gaps


def test_a_quoted_max_is_read_as_a_number_and_a_bad_one_is_skipped():
    assert gaps.feeds(gaps.load([{"gap": "belt", "max": "20"}]))[0]["max_price"] == 20
    assert gaps.load([{"gap": "belt", "max": "cheap"}]) == {}
