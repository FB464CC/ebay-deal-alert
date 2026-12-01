"""OpenRouter model benchmark for the Vinted deal bot's three paid AI slots.

Runs only inside GitHub Actions (model-bench.yml): the Vinted catalog and
photos 403 from home. It reuses the lane's own catalog request, item-page
fetch, image download and prompt builders, so every model sees exactly what
the bot sends. It sends no alerts and touches no state file.

Usage: OPENROUTER_API_KEY=... python bench_models.py [--items 30] [--budget 1.5]
Writes bench_results.md and bench_results.jsonl.
"""
import argparse
import base64
import json
import math
import os
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
REFERENCE = "google/gemini-3.8-flash"
TIMEOUT_SECONDS = 30
BUDGET_USD = 1.50
CONCURRENCY = 4
DEFAULT_ITEMS = 30
MAX_CATALOG_REQUESTS = 9
PHOTOS_PER_ITEM = 3
FALLBACK_CALL_COST = 0.01  # budget charge when a response carries no usage.cost

# per_day: the bot's volume (prescreen+photo ~300/day each, strong ~20/day).
SLOTS = {
    "prescreen": {
        "current": "google/gemma-3-12b-it",
        "candidates": [
            "google/gemma-3-12b-it", "google/gemma-3-4b-it", "qwen/qwen3.7-flash",
            "z-ai/glm-5.3-flash", "google/gemini-3.1-flash-lite",
            "google/gemini-2.5-flash-lite",
        ],
        "max_tokens": 400,
        "per_day": 300,
    },
    "photo": {
        "current": "google/gemini-2.5-flash-lite",
        "candidates": [
            "google/gemini-2.5-flash-lite", "google/gemini-3.1-flash-lite",
            "google/gemini-3.5-flash-lite", "qwen/qwen3.7-flash", "z-ai/glm-5.3-flash",
            "mistralai/mistral-small-3.2-24b-instruct", "amazon/nova-lite-v1",
        ],
        "max_tokens": 1500,
        "per_day": 300,
    },
    "strong": {
        "current": "google/gemini-3.8-flash",
        "candidates": [
            "google/gemini-3.8-flash", "google/gemini-3.7-flash",
            "google/gemini-3.6-flash", "google/gemini-3.5-flash-lite",
            "qwen/qwen3.7-flash",
        ],
        "max_tokens": 1500,
        "per_day": 20,
    },
}
SLOT_ORDER = ("prescreen", "photo", "strong")

# Apparel searches only (the lane's real menswear text searches), spread by category.
BENCH_CATEGORIES = ("golf", "knitwear", "outerwear", "tailoring")


# ---------------------------------------------------------------- parsing

def usage_cost(payload):
    """usage.cost as a finite non-negative float, else None (lane's rule)."""
    try:
        cost = float((payload.get("usage") or {}).get("cost"))
    except (AttributeError, TypeError, ValueError):
        return None
    return cost if math.isfinite(cost) and cost >= 0 else None


def _num(value):
    from ebay_deal_alert import _sane_ai_price
    return _sane_ai_price(value)


def parse_answer(slot, text):
    """Parse a model reply the way the bot does; raise ValueError/JSON errors
    on anything the bot would reject. Returns the key-fields dict."""
    from ebay_deal_alert import _load_ai_json

    parsed = _load_ai_json(str(text or ""))
    if slot == "prescreen":
        # Lane: parsed.get("answer") must be a real bool (a list raises).
        answer = parsed.get("answer")
        if type(answer) is not bool:
            raise ValueError("prescreen JSON answer is not boolean")
        return {"pass": answer}
    # Lane (_openrouter_strong_look): unwrap a one-item list, require a dict.
    if isinstance(parsed, list) and len(parsed) == 1:
        parsed = parsed[0]
    if not isinstance(parsed, dict):
        raise ValueError("reply is not a JSON object")
    if slot == "photo":
        damage = parsed.get("damage_found") is True
        logo = parsed.get("weird_logo_found") is True
        fake = parsed.get("counterfeit_suspected") is True
        looks_good = bool(parsed.get("looks_good"))
        return {
            "pass": looks_good and not (damage or logo or fake),
            "looks_good": looks_good, "damage_found": damage,
            "weird_logo_found": logo, "counterfeit_suspected": fake,
            "damage_desc": str(parsed.get("damage_desc") or "")[:120],
            "logo_desc": str(parsed.get("logo_desc") or "")[:120],
            "retail": _num(parsed.get("estimated_retail_price")),
            "resale": _num(parsed.get("estimated_resale_value")),
        }
    other_brand = parsed.get("label_shows_different_brand") is True
    fake = parsed.get("counterfeit_indicators") is not False
    logo = parsed.get("third_party_logo_found") is True
    return {
        "pass": not (other_brand or fake or logo),
        "label_other_brand": other_brand, "counterfeit": fake,
        "third_party_logo": logo,
        "label_ok": parsed.get("brand_label_visible_and_consistent"),
        "condition": str(parsed.get("condition_grade") or "").strip().casefold(),
        "logo_desc": str(parsed.get("logo_desc") or "")[:120],
        "resale": _num(parsed.get("estimated_resale_value")),
    }


# ---------------------------------------------------------------- budget

class Budget:
    """Hard spend cap. Calls are refused once spent + in-flight estimates
    would reach the limit, and stay refused (exhausted is permanent)."""

    def __init__(self, limit=BUDGET_USD):
        self.limit = float(limit)
        self.spent = 0.0
        self.inflight = 0.0
        self.exhausted = False
        self._lock = threading.Lock()

    def reserve(self, estimate):
        with self._lock:
            if self.exhausted or self.spent + self.inflight + estimate >= self.limit:
                self.exhausted = True
                return False
            self.inflight += estimate
            return True

    def settle(self, estimate, cost):
        with self._lock:
            self.inflight = max(0.0, self.inflight - estimate)
            self.spent += FALLBACK_CALL_COST if cost is None else cost
            if self.spent >= self.limit:
                self.exhausted = True


# ---------------------------------------------------------------- calls

def call_model(task, api_key, budget, post=None):
    """One OpenRouter call -> record dict. Never raises."""
    post = post or requests.post
    base = {k: task[k] for k in ("slot", "model", "item_id", "url", "title")}
    est = FALLBACK_CALL_COST
    if not budget.reserve(est):
        return {**base, "status": "skipped_budget"}
    payload = {
        "model": task["model"],
        "messages": [{"role": "user", "content": task["content"]}],
        "max_tokens": SLOTS[task["slot"]]["max_tokens"],
        "temperature": 0,
        "usage": {"include": True},
    }
    started = time.monotonic()
    cost = None
    rec = {**base}
    try:
        response = post(
            OPENROUTER_URL,
            headers={"Authorization": f"Bearer {api_key}",
                     "Content-Type": "application/json"},
            json=payload, timeout=TIMEOUT_SECONDS,
        )
        rec["latency"] = time.monotonic() - started
        response.raise_for_status()
        body = response.json()
        cost = usage_cost(body)
        usage = body.get("usage") or {}
        rec["prompt_tokens"] = usage.get("prompt_tokens")
        rec["completion_tokens"] = usage.get("completion_tokens")
        choice = body["choices"][0]
        rec["finish_reason"] = choice.get("finish_reason")
        text = choice["message"]["content"]
        try:
            rec["fields"] = parse_answer(task["slot"], text)
            rec["status"] = "ok"
        except (ValueError, KeyError, TypeError, AttributeError, IndexError) as exc:
            rec["status"] = "parse_fail"
            rec["error"] = f"{type(exc).__name__}: {exc}"[:200]
            rec["raw"] = str(text or "")[:600]
    except requests.exceptions.Timeout:
        rec["latency"] = time.monotonic() - started
        rec["status"] = "timeout"
    except requests.exceptions.RequestException as exc:
        rec["latency"] = time.monotonic() - started
        rec["status"] = "http_error"
        status = getattr(getattr(exc, "response", None), "status_code", None)
        rec["error"] = f"HTTP {status}" if status else type(exc).__name__
    except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        # 200 with a body the bot's parser could not even open.
        rec["latency"] = time.monotonic() - started
        rec["status"] = "parse_fail"
        rec["error"] = f"{type(exc).__name__}: {exc}"[:200]
    finally:
        budget.settle(est, cost)
    rec["cost"] = cost
    return rec


def run_tasks(tasks, api_key, budget, post=None, concurrency=CONCURRENCY):
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        return list(pool.map(lambda t: call_model(t, api_key, budget, post), tasks))


# ---------------------------------------------------------------- stats

def percentile(values, pct):
    """Nearest-rank percentile; None for no data."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)]


def summarize(records, slot, model, ref_model=REFERENCE):
    """Stats row for one slot x model against the reference model."""
    mine = {r["item_id"]: r for r in records if r["slot"] == slot and r["model"] == model
            and r["status"] != "skipped_budget"}
    ref = {r["item_id"]: r for r in records if r["slot"] == slot and r["model"] == ref_model
           and r["status"] == "ok"}
    rows = list(mine.values())
    n = len(rows)
    count = lambda status: sum(1 for r in rows if r["status"] == status)  # noqa: E731
    pct = lambda k: (100.0 * k / n) if n else None  # noqa: E731
    costs = [r["cost"] for r in rows if r.get("cost") is not None]
    lats = [r["latency"] for r in rows if r["status"] in ("ok", "parse_fail")]
    both = [(r, ref[i]) for i, r in mine.items() if r["status"] == "ok" and i in ref]
    agree = sum(1 for r, f in both if r["fields"]["pass"] == f["fields"]["pass"])
    diffs = [abs(r["fields"]["resale"] - f["fields"]["resale"]) for r, f in both
             if r["fields"].get("resale") is not None and f["fields"].get("resale") is not None]
    mean_cost = statistics.fmean(costs) if costs else None
    per_day = SLOTS[slot]["per_day"]
    return {
        "slot": slot, "model": model, "n": n,
        "mean_cost": mean_cost,
        "monthly": None if mean_cost is None else mean_cost * per_day * 30,
        "parse_fail_pct": pct(count("parse_fail")),
        "timeout_pct": pct(count("timeout")),
        "http_error_pct": pct(count("http_error")),
        "p50": percentile(lats, 50), "p90": percentile(lats, 90),
        "agree_pct": (100.0 * agree / len(both)) if both else None,
        "agree_n": len(both),
        "resale_median_diff": statistics.median(diffs) if diffs else None,
        "resale_n": len(diffs),
    }


def disagreements(records, slot, ref_model=REFERENCE):
    ref = {r["item_id"]: r for r in records if r["slot"] == slot and r["model"] == ref_model
           and r["status"] == "ok"}
    out = []
    for r in records:
        if r["slot"] != slot or r["model"] == ref_model or r["status"] != "ok":
            continue
        f = ref.get(r["item_id"])
        if f and r["fields"]["pass"] != f["fields"]["pass"]:
            out.append((r, f))
    return out


# ---------------------------------------------------------------- report

def _fmt(value, spec, none="-"):
    return none if value is None else format(value, spec)


def _why(fields):
    """Short reason text for a disagreement row."""
    bits = [k for k in ("damage_found", "weird_logo_found", "counterfeit_suspected",
                        "label_other_brand", "counterfeit", "third_party_logo")
            if fields.get(k)]
    for key in ("damage_desc", "logo_desc"):
        if fields.get(key):
            bits.append(f"{key.split('_')[0]}: {fields[key]}")
    return "; ".join(bits)


def _answer(fields):
    return ("PASS" if fields["pass"] else "FAIL") if "looks_good" in fields or "condition" in fields \
        else ("yes" if fields["pass"] else "no")


def _esc(text):
    return str(text).replace("|", "/").replace("\n", " ")


def render_markdown(records, meta, ref_model=REFERENCE):
    lines = [
        "# Vinted bot model benchmark", "",
        f"Items: {meta.get('items', 0)}; calls: {sum(1 for r in records if r['status'] != 'skipped_budget')}; "
        f"spent: ${meta.get('spent', 0):.4f} of ${meta.get('budget', BUDGET_USD):.2f}"
        + ("; **budget stop hit, later items skipped**" if meta.get("exhausted") else "")
        + f"; reference: `{ref_model}`.",
        "", "$/month = mean $/call x bot volume x 30 (prescreen 300/day, photo 300/day, strong 20/day). "
        "Agreement is on the yes/no (prescreen) or pass/fail (photo, strong) field over items where both "
        "models parsed. Resale diff is the median absolute dollar gap to the reference. "
        "p50/p90 over calls that got a reply.", "",
    ]
    for slot in SLOT_ORDER:
        info = SLOTS[slot]
        lines += [f"## {slot} (now `{info['current']}`)", "",
                  "| model | n | $/call | $/month | parse-fail % | timeout % | http-err % | p50 s | p90 s | agree % (n) | resale diff $ (n) |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
        models = list(dict.fromkeys([ref_model] + info["candidates"]
                                       + [r["model"] for r in records if r["slot"] == slot]))
        for model in models:
            s = summarize(records, slot, model, ref_model)
            if not s["n"]:
                continue
            tag = " (ref)" if model == ref_model else ""
            lines.append(
                f"| `{model}`{tag} | {s['n']} | {_fmt(s['mean_cost'], '.5f')} | {_fmt(s['monthly'], '.2f')} "
                f"| {_fmt(s['parse_fail_pct'], '.0f')} | {_fmt(s['timeout_pct'], '.0f')} "
                f"| {_fmt(s['http_error_pct'], '.0f')} | {_fmt(s['p50'], '.1f')} | {_fmt(s['p90'], '.1f')} "
                f"| {_fmt(s['agree_pct'], '.0f')} ({s['agree_n']}) "
                f"| {_fmt(s['resale_median_diff'], '.0f')} ({s['resale_n']}) |")
        lines.append("")
        diffs = disagreements(records, slot, ref_model)
        lines += [f"### {slot} disagreements ({len(diffs)})", ""]
        if diffs:
            lines += ["| item | title | model | its answer | reference answer |", "|---|---|---|---|---|"]
            for r, f in diffs:
                lines.append(
                    f"| {r['url']} | {_esc(r['title'])[:70]} | `{r['model']}` "
                    f"| {_answer(r['fields'])} {_esc(_why(r['fields']))} "
                    f"| {_answer(f['fields'])} {_esc(_why(f['fields']))} |")
        else:
            lines.append("None.")
        lines.append("")
    return "\n".join(lines) + "\n"


def write_outputs(records, meta, out_dir):
    out_dir = Path(out_dir)
    with open(out_dir / "bench_results.jsonl", "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"meta": meta}) + "\n")
        for r in records:
            fh.write(json.dumps(r, default=str) + "\n")
    (out_dir / "bench_results.md").write_text(render_markdown(records, meta), encoding="utf-8")


# ---------------------------------------------------------------- collection (Actions only)

def _image_part(content, mime_type):
    return {"type": "image_url", "image_url": {
        "url": f"data:{mime_type};base64," + base64.b64encode(content).decode("ascii")}}


def collect_items(count):
    """Fetch fresh menswear listings with the lane's own catalog/page/image code."""
    import ebay_deal_alert as engine
    import platforms as marketplaces
    import vinted_fast as vf

    searches = [s for s in vf.enabled_vinted_searches()
                if s.get("category") in BENCH_CATEGORIES and s.get("platforms") == ["vinted"]]
    by_cat = {c: [s for s in searches if s["category"] == c] for c in BENCH_CATEGORIES}
    picked = []
    while len(picked) < MAX_CATALOG_REQUESTS and any(by_cat.values()):
        for cat in BENCH_CATEGORIES:
            if by_cat[cat] and len(picked) < MAX_CATALOG_REQUESTS:
                picked.append(by_cat[cat].pop(0))
    tmp = Path(tempfile.mkdtemp(prefix="bench_lane_"))
    lane = vf.VintedFastLane(
        searches=picked, state_path=tmp / "state.json", seen_db_path=tmp / "seen.db",
        log_path=tmp / "log.jsonl", main_seen_db_path=tmp / "main.db", dry_run=True)

    pools = []
    for search in picked:
        status, items = lane._catalog_request(search)  # same session, headers, pacing
        print(f"catalog {search.get('id')}: HTTP {status} items={len(items or [])}", flush=True)
        if status in (401, 403, 429):
            print("blocked; stopping catalog requests", flush=True)
            break
        pools.append((search, items or []))

    # Round-robin over searches, newest first; one item-page request per item
    # (the catalog only carries the cover photo; the page carries the gallery).
    candidates, seen = [], set()
    for rank in range(24):
        for search, items in pools:
            if rank < len(items):
                listing = marketplaces._vinted_item_to_listing(items[rank])
                key = (listing or {}).get("itemId")
                if listing and key and key not in seen and listing.get("itemWebUrl"):
                    seen.add(key)
                    candidates.append((search, listing))

    cache = {}
    real_download = engine._download_listing_image

    def cached_download(url, hard_stop=None):
        if url not in cache:
            cache[url] = real_download(url, hard_stop=hard_stop)
        return cache[url]

    engine._download_listing_image = cached_download
    out = []
    try:
        for search, listing in candidates:
            if len(out) >= count:
                break
            lane._reserve_request()
            details = engine.fetch_vinted_item_page_details(listing["itemWebUrl"])
            status = details.get("_http_status")
            if status in (403, 429):
                print(f"item page HTTP {status}; stopping", flush=True)
                break
            if status in (401, 404, 410):
                continue
            top = (details.get("catalog_path") or [""])[0].lower()
            if top in {"women", "kids"} or any(details.get(k) for k in ("is_reserved", "is_hidden", "is_closed")):
                continue
            if details.get("description"):
                listing["description"] = details["description"]
            urls = [(listing.get("image") or {}).get("imageUrl")]
            urls += [u for u in (details.get("image_urls") or []) if u]
            urls = list(dict.fromkeys(u for u in urls if u))[:PHOTOS_PER_ITEM]
            if not urls:
                continue
            listing["image"] = {"imageUrl": urls[0]}
            listing["additionalImages"] = [{"imageUrl": u} for u in urls[1:]]
            category = search.get("category") or "other"
            photos = [d for d in (cached_download(u) for u in urls) if d]
            if not photos:
                continue
            result = {"listing": listing, "category": category}
            brand, _floor = vf._vinted_brand_and_floor(result)
            # Prescreen content: lane's own question + 512px prepared images (first 2).
            small = [p for p in (vf._prepare_vinted_prescreen_image(c) for c, _m in photos[:2]) if p]
            prescreen = [{"type": "text", "text": vf._vinted_prescreen_question(listing, category)}]
            prescreen += [_image_part(p, "image/jpeg") for p in small]
            prepared = engine.check_photos_with_gemini(
                listing, category=category, search_query=search.get("query"), prepare_only=True)
            if not (isinstance(prepared, dict) and "prompt" in prepared):
                continue
            photo = [{"type": "text", "text": prepared["prompt"]}]
            photo += [_image_part(c, m) for c, m in prepared["images"]]
            strong = [{"type": "text", "text": vf._vinted_strong_prompt(result, brand)}]
            strong += [_image_part(c, m) for c, m in photos]
            out.append({
                "item_id": str(listing["itemId"]), "url": listing["itemWebUrl"],
                "title": str(listing.get("title") or ""),
                "contents": {"prescreen": prescreen if small else None,
                             "photo": photo, "strong": strong},
            })
            print(f"item {len(out)}/{count}: {listing.get('title')!r}", flush=True)
    finally:
        engine._download_listing_image = real_download
    return out


def build_tasks(items):
    tasks = []
    for item in items:  # item-major so a budget stop trims every model equally
        for slot in SLOT_ORDER:
            content = item["contents"].get(slot)
            if content is None:
                continue
            models = list(dict.fromkeys([REFERENCE] + SLOTS[slot]["candidates"]))
            for model in models:
                tasks.append({"slot": slot, "model": model, "content": content,
                              **{k: item[k] for k in ("item_id", "url", "title")}})
    return tasks


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", type=int, default=DEFAULT_ITEMS)
    parser.add_argument("--budget", type=float, default=BUDGET_USD)
    parser.add_argument("--out-dir", default=".")
    args = parser.parse_args(argv)
    api_key = (os.environ.get("OPENROUTER_API_KEY") or "").strip()
    if not api_key:
        print("OPENROUTER_API_KEY is not set", file=sys.stderr)
        return 2
    budget = Budget(args.budget)
    items = collect_items(args.items)
    records = []
    try:
        if items:
            records = run_tasks(build_tasks(items), api_key, budget)
    finally:
        meta = {"items": len(items), "spent": budget.spent, "budget": budget.limit,
                "exhausted": budget.exhausted}
        write_outputs(records, meta, args.out_dir)
    print(f"done: items={len(items)} spent=${budget.spent:.4f}", flush=True)
    return 0 if items else 1


if __name__ == "__main__":
    sys.exit(main())
