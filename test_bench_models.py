"""Offline tests for bench_models: requests mocked, no network, no key."""
import json

import requests

import bench_models as bm


class FakeResp:
    def __init__(self, body, status=200):
        self._body, self.status_code = body, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(response=self)

    def json(self):
        return self._body


def reply(text, cost=0.001):
    return FakeResp({"choices": [{"message": {"content": text}, "finish_reason": "stop"}],
                     "usage": {"cost": cost, "prompt_tokens": 2300, "completion_tokens": 20}})


def task(slot="prescreen", model="m", item="1"):
    return {"slot": slot, "model": model, "item_id": item, "url": f"u{item}",
            "title": f"t{item}", "content": [{"type": "text", "text": "hi"}]}


def rec(slot, model, item, ok=True, passed=True, resale=None, cost=0.001, lat=1.0, status=None):
    fields = {"pass": passed}
    if resale is not None:
        fields["resale"] = resale
    return {"slot": slot, "model": model, "item_id": item, "url": f"u{item}", "title": f"t{item}",
            "status": status or ("ok" if ok else "parse_fail"), "latency": lat, "cost": cost,
            "fields": fields if ok else None}


def test_budget_stops_calls():
    calls = []

    def post(url, **kw):
        calls.append(kw["json"])
        assert kw["json"]["usage"] == {"include": True} and kw["json"]["temperature"] == 0
        return reply('{"answer": true}', cost=0.4)

    budget = bm.Budget(1.0)
    out = bm.run_tasks([task(item=str(i)) for i in range(10)], "k", budget, post=post, concurrency=1)
    assert len(calls) == 3  # 0.4+0.4+0.4 >= 1.0 reached; the rest refused
    assert [r["status"] for r in out].count("skipped_budget") == 7
    assert budget.exhausted and 1.0 <= budget.spent < 1.3


def test_parse_failure_counted():
    out = bm.call_model(task(), "k", bm.Budget(), post=lambda *a, **k: reply('{"answer": "yes"}'))
    assert out["status"] == "parse_fail" and out["cost"] == 0.001  # still billed
    out = bm.call_model(task(), "k", bm.Budget(), post=lambda *a, **k: reply("not json"))
    assert out["status"] == "parse_fail"
    recs = [rec("prescreen", "m", "1"), rec("prescreen", "m", "2", ok=False),
            rec("prescreen", "bm", "1")]
    s = bm.summarize(recs, "prescreen", "m", ref_model="bm")
    assert s["n"] == 2 and s["parse_fail_pct"] == 50.0 and s["agree_n"] == 1


def test_timeout_and_http_error_recorded():
    def boom(*a, **k):
        raise requests.exceptions.Timeout()

    assert bm.call_model(task(), "k", bm.Budget(), post=boom)["status"] == "timeout"
    out = bm.call_model(task(), "k", bm.Budget(), post=lambda *a, **k: FakeResp({}, 429))
    assert out["status"] == "http_error" and out["error"] == "HTTP 429"


def test_photo_and_strong_parsing():
    good = json.dumps({"looks_good": True, "damage_found": False, "weird_logo_found": False,
                       "counterfeit_suspected": False, "estimated_resale_value": 80,
                       "estimated_retail_price": 200})
    assert bm.parse_answer("photo", good)["pass"] is True
    assert bm.parse_answer("photo", good)["resale"] == 80
    bad = json.dumps([{"looks_good": True, "damage_found": True}])  # one-item list unwrapped
    assert bm.parse_answer("photo", bad)["pass"] is False
    strong = json.dumps({"label_shows_different_brand": False, "counterfeit_indicators": False,
                         "third_party_logo_found": True, "estimated_resale_value": 50})
    assert bm.parse_answer("strong", strong)["pass"] is False  # logo veto
    # counterfeit_indicators missing counts as unresolved, like the bot's veto.
    assert bm.parse_answer("strong", "{}")["pass"] is False


def test_table_math():
    assert bm.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 50) == 5
    assert bm.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == 9
    ref = "google/gemini-3.8-flash"
    recs = []
    for i, (rp, mp) in enumerate([(True, True), (True, False), (False, False), (True, True)]):
        recs.append(rec("photo", ref, str(i), passed=rp, resale=100))
        recs.append(rec("photo", "cand", str(i), passed=mp, resale=100 - 10 * i, cost=0.002,
                        lat=float(i + 1)))
    s = bm.summarize(recs, "photo", "cand")
    assert s["n"] == 4 and s["agree_pct"] == 75.0 and s["agree_n"] == 4
    assert s["resale_median_diff"] == 15  # diffs 0,10,20,30
    assert abs(s["mean_cost"] - 0.002) < 1e-12
    assert abs(s["monthly"] - 0.002 * 300 * 30) < 1e-9  # photo: 300/day
    assert bm.summarize(recs, "photo", "cand")["p50"] == 2 and s["p90"] == 4
    strong = [rec("strong", ref, "1", resale=50), rec("strong", "c", "1", resale=50, cost=0.01)]
    assert abs(bm.summarize(strong, "strong", "c")["monthly"] - 0.01 * 20 * 30) < 1e-9
    diffs = bm.disagreements(recs, "photo")
    assert [(r["item_id"], r["model"]) for r, _f in diffs] == [("1", "cand")]
    md = bm.render_markdown(recs, {"items": 4, "spent": 0.01, "budget": 1.5, "exhausted": False})
    assert "u1" in md and "`cand`" in md and "75" in md
