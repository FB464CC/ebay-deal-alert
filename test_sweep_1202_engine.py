"""Sweep 12-02 engine fixes: one regression test per bug (made-up listings)."""
import json
from unittest import mock

import pytest

import ebay_deal_alert as m


# 09c-F4: ranges and decimal commas were glued into one huge number.
@pytest.mark.parametrize("raw, expected", [
    ("150-200", 150.0),               # range: the conservative low end
    ("$150 - $200", 150.0),
    ("150 to 200", 150.0),
    ("300,00", 300.0),                # decimal comma
    ("1,200", 1200.0),                # thousands comma stays
    ("US$1,200 (retail $3,000)", 1200.0),
    ("$1,200.50", 1200.5),
])
def test_sane_ai_price_reads_first_number(raw, expected):
    assert m._sane_ai_price(raw) == expected


# 09c-F5: "X-Large" became "X- L " and matched an L-only search.
@pytest.mark.parametrize("title, size", [
    ("Peter Millar X-Large quarter zip", "XL"),
    ("Peter Millar XX-Large polo", "XXL"),
    ("Peter Millar Extra Large polo", ""),
])
def test_x_large_does_not_satisfy_l_search(title, size):
    listing = {"title": title, "size": size}
    assert m.listing_matches_size_filter({"size": ["L"]}, listing) is False


def test_large_still_satisfies_l_and_x_large_satisfies_xl():
    assert m.listing_matches_size_filter({"size": ["L"]}, {"title": "Men's Large polo"})
    assert m.listing_matches_size_filter({"size": ["XL"]}, {"title": "PM X-Large polo"})
    assert not m.listing_matches_size_filter({"size": ["XL"]}, {"title": "PM XX-Large polo"})


# 09c-F6: a cached 429 from the cheap photo check blocked the strong-look
# backup that passes cache_rate_limit=False.
def _gemini_response(value, status_code=200):
    response = mock.Mock()
    response.status_code = status_code
    response.raise_for_status.return_value = None
    response.json.return_value = {
        "candidates": [{"content": {"parts": [{"text": json.dumps({"value": value})}]}}]
    }
    return response


@pytest.fixture
def fresh_gemini_pool():
    m._reset_gemini_key_pool_state()
    yield
    m._reset_gemini_key_pool_state()


def test_uncached_caller_still_tries_a_key_another_caller_saw_429(fresh_gemini_pool):
    with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "only"}, clear=True), \
         mock.patch("requests.post", side_effect=[
             _gemini_response(0, 429), _gemini_response(2), _gemini_response(0, 429),
         ]) as post:
        assert m._call_gemini_json("p", []) is None              # caches the 429
        assert m._call_gemini_json("p", [], cache_rate_limit=False) == {"value": 2}
        assert m._call_gemini_json("p", []) is None              # cheap callers still skip it
    assert post.call_count == 2


# 09c-F7: non-dict Gemini answer skipped the fallback; DeepSeek null content
# raised AttributeError past every except tuple.
def test_photo_check_unwraps_one_item_list():
    with mock.patch.object(m, "AI_PHOTO_PROVIDER", "gemini"), \
         mock.patch.object(m, "_call_gemini_json", return_value=[{"looks_good": True}]), \
         mock.patch.object(m, "_call_deepseek_json") as deepseek:
        assert m._call_photo_check("p", [], timeout=5) == {"looks_good": True}
    deepseek.assert_not_called()


def test_photo_check_non_dict_falls_back():
    with mock.patch.object(m, "AI_PHOTO_PROVIDER", "gemini"), \
         mock.patch.object(m, "_call_gemini_json", return_value="looks fine"), \
         mock.patch.object(m, "_call_deepseek_json", return_value={"ok": 1}):
        assert m._call_photo_check("p", [], timeout=5) == {"ok": 1}


def test_deepseek_null_content_falls_back_to_gemini():
    response = mock.Mock()
    response.raise_for_status.return_value = None
    response.json.return_value = {"choices": [{"message": {"content": None}}]}
    with mock.patch.dict("os.environ", {"DEEPSEEK_API_KEY": "k"}), \
         mock.patch.object(m, "AI_PHOTO_PROVIDER", "deepseek"), \
         mock.patch.object(m, "_reserve_paid_ai_spend", return_value=True), \
         mock.patch.object(m, "_settle_paid_ai_spend"), \
         mock.patch("requests.post", return_value=response), \
         mock.patch.object(m, "_call_gemini_json", return_value={"ok": 1}):
        assert m._call_photo_check("p", [], timeout=5) == {"ok": 1}


# 09c-F8: a numeric price_confidence crashed the quality gate.
def test_quality_gate_accepts_non_string_confidence():
    result = {
        "listing": {"title": "Made-up cashmere crewneck"},
        "deal_rating": "Steal",
        "discount_pct": 80,
        "price_confidence": 0.7,
        "liquidity": 1,
    }
    m.is_blocked_by_steal_quality_gate(result)  # must not raise


# 02-F2: the gallery shows 5 tiles and the preload fallback adds the seller's
# avatar. Fixture shape copied from saved item pages (wave3/buyable): the item
# JSON is embedded with escaped quotes, "item_id":"<id>","photos":[...].
def _photo(n):
    url = f"https://images1.vinted.net/t/0{n}_aaaa{n}_madeup{n}/f800/abc{n}.webp?s=sig{n}"
    return {
        "id": f"0{n}_aaaa{n}_madeup{n}", "is_main": n == 1,
        "thumbnails": [
            {"type": "thumb70x100",
             "url": url.replace("/f800/", "/70x100/")},
            {"type": "thumb428x624", "url": url},
        ],
        "url": url,
    }


AVATAR = "https://images1.vinted.net/t/02_bbbbb_avatar/f800/zzz.webp?s=av"


def _item_page():
    photos = [_photo(n) for n in range(1, 9)]
    blob = json.dumps(
        {"is_closed": False, "item_id": "123456", "photos": photos,
         "user": {"name": "madeupseller", "photo": {"url": AVATAR}}},
        separators=(",", ":"),
    ).replace('"', '\\"')
    tiles = "".join(
        f'<figure><button data-testid="item-photo-{n}"><img src="{photos[n - 1]["url"]}" '
        f'alt="x {n}"/></button></figure>'
        for n in range(1, 6)
    )
    preloads = (
        f'<link rel="preload" as="image" href="{photos[0]["url"]}"/>'
        f'<link rel="preload" as="image" href="{AVATAR}"/>'
    )
    html_text = (
        f'<html><head>{preloads}</head><body>{tiles}'
        f'<script>self.__next_f.push([1,"{blob}"])</script></body></html>'
    )
    return html_text, [p["url"] for p in photos]


def test_item_page_reads_every_listing_photo_and_no_avatar():
    page, expected = _item_page()
    response = mock.Mock(status_code=200, text=page)
    response.raise_for_status.return_value = None
    with mock.patch("requests.get", return_value=response):
        details = m.fetch_vinted_item_page_details(
            "https://www.vinted.com/items/123456-made-up-blazer"
        )
    assert details["image_urls"] == expected
    assert AVATAR not in details["image_urls"]


def test_item_page_without_item_json_keeps_gallery_fallback():
    page, expected = _item_page()
    page = page.split("<script>")[0]
    response = mock.Mock(status_code=200, text=page)
    response.raise_for_status.return_value = None
    with mock.patch("requests.get", return_value=response):
        details = m.fetch_vinted_item_page_details("https://www.vinted.com/items/123456")
    assert details["image_urls"][:5] == expected[:5]


# 09c-F3 (engine half): the notice is safe for the Vinted lane: one ntfy
# POST per month and cap, durable in both ledger files (tmp here).
def test_budget_notice_sends_once_per_month(tmp_path):
    snapshot = {
        "month": "2026-12", "reserved_usd": 10.0, "calls": 5, "cap_usd": 10.0,
        "required_usd": 0.01, "exhausted": True, "reset_at": None,
        "event_key": "2026-12:10.000000",
    }
    ok = mock.Mock()
    ok.raise_for_status.return_value = None
    with mock.patch.object(m, "AI_SPEND_DB_PATH", str(tmp_path / "ai.db")), \
         mock.patch.object(m, "DB_PATH", str(tmp_path / "seen.db")), \
         mock.patch.object(m, "_ntfy_is_configured", return_value=True), \
         mock.patch("requests.post", return_value=ok) as post:
        assert m._notify_paid_ai_budget_exhausted_once(snapshot) is True
        assert m._notify_paid_ai_budget_exhausted_once(snapshot) is False
    assert post.call_count == 1
    assert post.call_args.kwargs["headers"]["Title"] == "[AI BUDGET EXHAUSTED]"
