"""Weekly self-audit of the Vinted fast lane decision log.

Reads vinted_fast_log.jsonl, keeps the last 7 days, writes a markdown report
and pushes a short digest (ntfy + Telegram). Reports only; never changes a gate.
"""
import argparse
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

import vinted_fast as vf

ALERTS = {"ALERTED", "OFFER_ALERTED"}  # logger text only; real rows are REVIEW + delivered


def is_alert(r):
    return bool(r.get("delivered")) or r.get("verdict") == "OFFER_ALERTED"


def is_bar_reject(r):
    return r.get("verdict") == "REJECTED" and "of conservative" in str(r.get("reason") or "")
BLIND = ("STRONG_LOOK_UNAVAILABLE", "NO_AI_BUDGET", "DELIVERY_FAILED", "CRASHED")
NEAR_MISS_PCT = 0.10
STRONG_FRACTION = 0.4
PUSH_MAX = 900


def _ts(rec):
    raw = rec.get("timestamp")
    try:
        if raw:
            d = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
        if rec.get("tap_time"):
            return datetime.fromtimestamp(float(rec["tap_time"]), timezone.utc)
    except (ValueError, TypeError, OSError):
        pass
    return None


def load(path, days, now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            ts = _ts(rec) if isinstance(rec, dict) else None
            if ts and ts >= cutoff:
                out.append(rec)
    return out


def _num(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _result(rec):
    """Shape a log row like the lane's result dict so _price_table_row works."""
    return {"listing": {"title": rec.get("title", "")},
            "visible_brand_evidence": rec.get("vinted_brand") or "", "vinted_fabric_tag": rec.get("vinted_fabric_tag"),
            "vinted_ai_summary": rec.get("vinted_ai_summary") or "",
            "vinted_strong_logo_desc": rec.get("vinted_strong_logo_desc") or ""}


def table_row(rec):
    try:
        return vf._price_table_row(_result(rec))
    except Exception:  # a bad row must not kill the audit
        return None


def combo(rec):
    """(brand, piece) from the title; piece may be '?' when none matches."""
    title = str(rec.get("title") or "")
    brand = vf._price_table_brand(title) or rec.get("vinted_brand_key") or rec.get("vinted_brand") or "?"
    clean = vf._PRICE_TABLE_NOT_A_POLO.sub(" ", title)
    piece = next((p for p, pat in vf._PRICE_TABLE_PIECES if re.search(pat, clean, re.I)), "?")
    return str(brand).lower(), piece


def all_in(rec):
    return _num(rec.get("vinted_expected_paid")) or _num(rec.get("price"))


def conservative(rec):
    c = _num(rec.get("vinted_conservative_resale_value"))
    if c is not None:
        return c
    a, b = _num(rec.get("estimated_resale_value")), _num(rec.get("vinted_strong_estimated_resale_value"))
    return (a + b) / 2 if a is not None and b is not None else a


# Owner 12-25: "track all of the ones that missed bc of price ... esp if its like crazy".
_PRICE_MISS = re.compile(
    r"^price table:|^watch can't be a steal|exceeds \d+% of conservative|all-in cap for this brand"
    r"|over his \$|^over max price|^gap coat: (?:~?\$|\d+% off)|^coat too dear")
_USED_IN_REASON = re.compile(r"(?:half the ~?|conservative |of the ~)\$([\d.]+)")


def price_misses(rows):
    """[(share of used price, used, row)], cheapest first, once per item. Peter Millar, which
    he has enough of, comes last."""
    alerted = {r.get("item_id") for r in rows if is_alert(r)}
    best = {}
    for r in rows:
        reason, paid = str(r.get("reason") or ""), all_in(r)
        if r.get("verdict") != "REJECTED" or r.get("item_id") in alerted or not paid or not _PRICE_MISS.search(reason):
            continue
        said = _USED_IN_REASON.search(reason)
        used = _num(said.group(1).rstrip(".")) if said else (table_row(r) or (None,))[0]
        if used and (r.get("item_id") not in best or paid / used < best[r.get("item_id")][0]):
            best[r.get("item_id")] = (paid / used, used, r)
    return sorted(best.values(), key=lambda t: ("millar" in str(t[2].get("title")).lower(), t[0]))


def price_miss_line(miss):
    share, used, r = miss
    return f"{share * 100:.0f}% of {_money(used)} used | {_line(r)}"


def analyze(rows):
    decisions = [r for r in rows if r.get("type") != "feedback"]
    feedback = [r for r in rows if r.get("type") == "feedback"]
    alerts = [r for r in decisions if is_alert(r)]
    ai = [r for r in decisions if _num(r.get("estimated_resale_value")) is not None]
    rep = {"decisions": len(decisions), "alerts": len(alerts), "feedback": len(feedback),
           "blind": {v: sum(r.get("verdict") == v for r in decisions) for v in BLIND}}
    rep["by_category"] = Counter(r.get("category") or "?" for r in alerts).most_common()
    rep["by_combo"] = Counter("%s %s" % combo(r) for r in alerts).most_common(10)
    rep["ai_only"] = sorted(
        (r for r in alerts if table_row(r) is None),
        key=lambda r: -(_num(r.get("estimated_resale_value")) or 0))
    gaps = Counter(combo(r) for r in ai if table_row(r) is None and (is_alert(r) or r.get("verdict") == "REJECTED"))
    rep["gaps"] = gaps.most_common(8)
    near = []
    for r in ai:
        if not is_bar_reject(r):
            continue
        paid, cons = all_in(r), conservative(r)
        if not paid or not cons:
            continue
        bar = vf._steal_fraction(_result(r)) * cons
        miss = paid / bar - 1
        if 0 < miss <= NEAR_MISS_PCT:
            near.append((miss, r))
    rep["near"] = sorted(near, key=lambda t: t[0])[:10]
    cal = defaultdict(list)
    for r in ai:
        row = table_row(r)
        # The logged estimate is capped by the table; the raw AI number is
        # logged since 12-01. Older rows can't show an overestimate, so skip them.
        raw = _num(r.get("vinted_ai_raw_resale"))
        if row and raw is not None:
            cal[combo(r)].append((raw, row[0]))
    rep["calibration"] = []
    for key, vals in cal.items():
        if len(vals) >= 3:
            med, rowv = statistics.median(v for v, _ in vals), vals[0][1]
            if rowv:
                rep["calibration"].append((key, len(vals), med, rowv, (med / rowv - 1) * 100))
    rep["calibration"].sort(key=lambda c: -abs(c[4]))
    # Owner council 12-15: lane listings at <= 70% of a top house's row that
    # missed the Great/Steal bar; logged, never pinged.
    rep["good_band"] = [r for r in decisions if r.get("lane_good_band") is True]
    rep["price_misses"] = price_misses(decisions)
    return rep


def _money(v):
    return "?" if v is None else f"${v:.0f}"


def _line(r):
    return (f"{str(r.get('title'))[:60]} | list {_money(_num(r.get('item_price')))} | "
            f"all-in {_money(all_in(r))} | first {_money(_num(r.get('estimated_resale_value')))} | "
            f"strong {_money(_num(r.get('vinted_strong_estimated_resale_value')))} | {r.get('url', '')}")


def report_md(rep):
    L = ["# Vinted weekly self-audit (last 7 days)", "",
         f"Decisions {rep['decisions']}, alerts {rep['alerts']}, feedback taps {rep['feedback']}", "",
         "## Health", *(f"- {k}: {v}" for k, v in rep["blind"].items()), "",
         "## Alert mix", *(f"- {c}: {n}" for c, n in rep["by_category"]), "",
         "### Brand x piece", *(f"- {c}: {n}" for c, n in rep["by_combo"]), "",
         f"## AI-only alerts (no price-table row): {len(rep['ai_only'])}",
         *(f"- {_line(r)}" for r in rep["ai_only"]), "",
         "## Gaps: next eBay-sold rows to research",
         *(f"- {b} {p}: {n}" for (b, p), n in rep["gaps"]), "",
         "## Near-misses (all-in within 10% over the 40% bar)",
         *(f"- +{m * 100:.0f}% | {_line(r)}" for m, r in rep["near"]), "",
         "## Calibration (first-look AI vs table row, n>=3)",
         *(f"- {b} {p}: AI {'over' if d > 0 else 'under'}estimates by {abs(d):.0f}% "
           f"(median {_money(med)} vs row {_money(rowv)}, n={n})"
           for (b, p), n, med, rowv, d in rep["calibration"]), "",
         f"## Missed on price alone: {len(rep.get('price_misses', []))} (closest 40)",
         *(f"- {price_miss_line(m)}" for m in rep.get("price_misses", [])[:40]), "",
         f"## Coat/bag Good band (not pinged): {len(rep.get('good_band', []))}",
         *(f"- {good_band_line(r)}" for r in rep.get("good_band", []))]
    return "\n".join(L) + "\n"


def good_band_line(r):
    paid, row = all_in(r), _num(r.get("lane_row_value"))
    pct = f"{paid / row * 100:.0f}% of row" if paid and row else "?"
    return f"{str(r.get('title'))[:60]} | all-in {_money(paid)} | row {_money(row)} | {pct} | {r.get('url', '')}"


def push_body(rep):
    out = [f"{rep['decisions']} decisions, {rep['alerts']} alerts, {len(rep['ai_only'])} AI-only, "
           f"blind {sum(rep['blind'].values())}, taps {rep['feedback']}"]
    for r in rep["ai_only"][:3]:
        out.append(f"AI-only: {str(r.get('title'))[:35]} {_money(all_in(r))}/{_money(_num(r.get('estimated_resale_value')))} {r.get('url', '')}")
    if rep["gaps"]:
        out.append("Gaps: " + ", ".join(f"{b} {p} x{n}" for (b, p), n in rep["gaps"][:3]))
    for m, r in rep["near"][:3]:
        out.append(f"Near +{m * 100:.0f}%: {str(r.get('title'))[:30]} {r.get('url', '')}")
    out += [f"Price miss: {m[0] * 100:.0f}% {str(m[2].get('title'))[:35]} {_money(all_in(m[2]))} "
            f"{m[2].get('url', '')}" for m in rep.get("price_misses", [])[:3]]
    if rep.get("good_band"):
        out.append(f"Good band: {len(rep['good_band'])} (coat/bag, not pinged)")
        out += [f"GB: {good_band_line(r)}" for r in rep["good_band"][:3]]
    out.append("Reply in Claude: good/bad + why")
    text = "\n".join(out)
    while len(text) > PUSH_MAX and len(out) > 2:  # drop the lowest-value middle line
        out.pop(-2)
        text = "\n".join(out)
    return text[:PUSH_MAX]


def send(title, body):
    import requests
    import ebay_deal_alert as engine
    if engine.NTFY_TOPIC.startswith("REPLACE_ME"):
        print("NTFY_TOPIC unset; not sending")
        return
    # ntfy refuses some GitHub machines all day (429, 12-22); Telegram must still get it.
    failed = None
    try:
        requests.post(f"https://ntfy.sh/{engine.NTFY_TOPIC}", data=body.encode("utf-8"), timeout=10,
                      headers={"Title": engine._ascii_safe_header(title), "Priority": "3",
                               "Tags": "bar_chart"}).raise_for_status()
    except requests.exceptions.RequestException as exc:
        failed = exc
    if engine.TELEGRAM_BOT_TOKEN and engine.TELEGRAM_CHAT_ID:
        engine._telegram_send(f"{title}\n{body}", None, None, False)  # synchronous
    elif failed:
        raise failed


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default="vinted_fast_log.jsonl")
    ap.add_argument("--report", default="audit_report.md")
    ap.add_argument("--artifact-log", help="write last-30-day log rows here")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    import os
    if not os.path.exists(a.log):
        # 09b-F3: a restore miss used to pass green and skip the digest unseen.
        print(f"::error::no decision log restored ({a.log}); weekly audit did not run")
        return 1
    rows = load(a.log, 7)
    rep = analyze(rows)
    body = push_body(rep)
    if a.artifact_log:
        with open(a.artifact_log, "w", encoding="utf-8") as fh:
            for r in load(a.log, 30):
                if r.get("type") == "feedback":
                    continue  # taps reveal purchases
                fh.write(json.dumps(r) + "\n")
    if a.dry_run:
        print(body)
        return 0
    with open(a.report, "w", encoding="utf-8") as fh:
        fh.write(report_md(rep))
    # Owner 12-09: no push; read it at a Claude check-in from the
    # decision-log artifact with --dry-run.
    # public Actions log: counts only
    print(f"audit ok: {rep['decisions']} decisions, {rep['alerts']} alerts, {len(rep['ai_only'])} ai-only")
    return 0


if __name__ == "__main__":
    sys.exit(main())
