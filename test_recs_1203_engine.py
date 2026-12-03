"""Sweep 12-03 recs #9, #15, #21 (shared engine)."""
import pytest

import ebay_deal_alert as e


@pytest.mark.parametrize("text", [
    "Quilted jacket Peter Millar style",
    "Golf jacket similar to Peter Millar",
    "Peter Millar look alike quilted jacket",
])
def test_replica_comparison_wording_fails(text):
    assert e._text_safety_hard_fails(text.lower(), title=text)


@pytest.mark.parametrize("text", ["Peter Millar golf-style quarter zip", "Peter Millar quarter zip"])
def test_plain_brand_titles_pass(text):
    assert e._text_safety_hard_fails(text.lower(), title=text) is None


@pytest.mark.parametrize("text", [
    "thoroughly inspected for rips, tears, stains and functionality",
    "please message me for sizing changes, stains, or other issues that might be present",
    "check the exact condition, stain placement, and overall wear before buying",
])
def test_stain_boilerplate_not_a_fail(text):
    assert e.condition_hard_fail_keyword("polo", text) is None


@pytest.mark.parametrize("text", [
    "dark pit stains",
    "it has stains please see picture all stains",
    "ink stain below logo",
    "see stain and hole in back pocket",
    "has a few stains throughout including some yellowing",
])
def test_real_stain_still_fails(text):
    assert e.condition_hard_fail_keyword("polo", text) is not None


def test_gemini_429_cooldown_expires(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEYS", "k1")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    e._reset_gemini_key_pool_state()
    now = [1000.0]
    monkeypatch.setattr(e.time, "monotonic", lambda: now[0])
    posts = []

    class Resp:
        def __init__(self, code):
            self.status_code = code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise e.requests.exceptions.HTTPError("x")

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": '{"ok": true}'}]}}]}

    codes = iter([429, 200])
    monkeypatch.setattr(e.requests, "post", lambda *a, **k: posts.append(1) or Resp(next(codes)))
    assert e._call_gemini_json("p", [], timeout=1000) is None
    now[0] += e.GEMINI_429_COOLDOWN_SECONDS - 1
    assert e._call_gemini_json("p", [], timeout=1000) is None
    assert len(posts) == 1  # still cooling, no POST
    now[0] += 2
    assert e._call_gemini_json("p", [], timeout=1000) == {"ok": True}
    assert len(posts) == 2
    e._reset_gemini_key_pool_state()


@pytest.mark.parametrize("text", [
    "I checked for flaws, there are stains on the collar",
    "Checked for holes and found pit stains under both arms",
    "examined for damage - sadly coffee stains on front",
    "inspected for wear: small stains on cuff",
    "Checked for size accuracy, two small stains on the back",
    "has stains or other issues, see photos",
    "inspected for rips, stains on the sleeve",
])
def test_stain_boilerplate_does_not_swallow_reports(text):
    assert e.condition_hard_fail_keyword("polo", text) is not None


@pytest.mark.parametrize("text", [
    "Brand: Peter Millar\nStyle: Polo\nSize: L",
    "Peter Millar Style MS20K01 quarter zip",
    "Zegna style number 12345",
    "Loro Piana type: sweater",
    "Brioni - Style: classic suit",
    "fits like a Peter Millar medium",
])
def test_item_specifics_not_replica(text):
    assert e._text_safety_hard_fails(text.lower(), title=text) is None
