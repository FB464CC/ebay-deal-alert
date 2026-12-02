"""Vinted purchases -> private labels for the deal bot. Outputs go outside the repo.

  python tools/purchases.py parse   receipts.jsonl -> purchases.jsonl
  python tools/purchases.py join    purchases.jsonl + decision log -> labels.jsonl + report

stdout prints counts only: outputs hold seller names and prices and stay private.
"""
import difflib
import json
import re
import statistics
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

AUDIT = Path(r"C:\tmp\claude\steal\audit")
RECEIPTS = AUDIT / "selfimprove" / "receipts.jsonl"
PURCHASES = AUDIT / "purchases.jsonl"
LOG = AUDIT / "selfimprove" / "decision-log" / "vinted_fast_log.jsonl"
LABELS = AUDIT / "labels.jsonl"
REPORT = AUDIT / "labels_report.md"
WINDOW = timedelta(days=3)
SLACK = timedelta(hours=1)  # receipt can be stamped just before the click-through
PIECES = ("sweatshirt", "polo", "quarter zip", "pullover", "sweater", "jacket", "vest", "shirt",
          "pants", "shorts", "hoodie", "shoes", "hat", "belt")

_REFUND = re.compile(r'^Your refund for "(.*)" is on its way', re.S)
_RECEIPT = re.compile(r'^Your receipt for "(.*)"$', re.S)
_BUNDLE = re.compile(r"^Bundle\s+\d+\s+items?", re.I)


def norm(title):
    t = unicodedata.normalize("NFKD", str(title or "")).casefold()
    # keep letters/digits only; emoji and punctuation become spaces
    t = "".join(c if c.isalnum() else " " for c in t)
    return " ".join(t.split())


def similar(a, b):
    a, b = norm(a), norm(b)
    return bool(a) and bool(b) and difflib.SequenceMatcher(None, a, b).ratio() >= 0.9


def _money(label, text):
    m = re.search(label + r"\s+\$([\d,]+(?:\.\d+)?)", text)
    return float(m.group(1).replace(",", "")) if m else None


def parse_dt(s):
    """Aware-UTC datetime from Z/offset/naive strings; None if missing or bad."""
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)


def read_jsonl(path):
    if not Path(path).exists():
        return []
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    return rows


def write_jsonl(path, rows):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def parse_receipts(receipts):
    purchases, refunds = {}, []
    for r in receipts:
        subj, snip = r.get("subject", ""), r.get("snippet", "")
        m = _REFUND.match(subj)
        if m:
            refunds.append((parse_dt(r.get("date")), m.group(1)))
            continue
        m = _RECEIPT.match(subj)
        if not m or not r.get("msg_id"):
            continue
        title = m.group(1)
        seller = re.search(r"Seller\s+(\S+)", snip)
        purchases[r["msg_id"]] = {
            "msg_id": r["msg_id"], "date": r.get("date"), "title": title,
            "seller": seller.group(1) if seller else None,
            "paid": _money("Paid", snip), "item": _money("Item", snip),
            "shipping": _money("Shipping", snip),
            "bundle": bool(_BUNDLE.match(title)), "refunded": False,
        }
    # One refund clears one purchase: the latest same-title buy before it
    # (the same title can be bought twice and refunded once).
    floor = datetime.min.replace(tzinfo=timezone.utc)
    for date, title in sorted(refunds, key=lambda x: x[0] or floor):
        hits = [(parse_dt(p["date"]), p) for p in purchases.values()
                if not p["refunded"] and similar(p["title"], title)]
        # an undated receipt/refund can't be ordered, so it never blocks a match
        hits = [(d, p) for d, p in hits if date is None or d is None or d <= date]
        if hits:
            max(hits, key=lambda h: h[0] or floor)[1]["refunded"] = True
    return list(purchases.values())


def cmd_parse():
    out = parse_receipts(read_jsonl(RECEIPTS))
    write_jsonl(PURCHASES, out)
    print(f"parsed {len(out)} purchases ({sum(p['bundle'] for p in out)} bundles, "
          f"{sum(p['refunded'] for p in out)} refunded)")


def piece_of(title):
    t = norm(title)
    return next((p for p in PIECES if re.search(rf"\b{re.escape(p)}\b", t)), "other")


def _brand(d):
    return d.get("vinted_brand") or d.get("vinted_brand_key")


def _resale(d):
    return d.get("vinted_strong_estimated_resale_value") or d.get("estimated_resale_value")


def alert_kind(d):
    """How the owner was pinged, or None. Offer and gift alerts are logged with
    delivered=False (vinted_fast._finish); a FAST ping can precede a REJECTED row."""
    if d.get("delivered"):
        return "alerted"
    if d.get("verdict") == "OFFER_ALERTED":
        return "offer"
    if d.get("verdict") == "ALERTED":
        return "gift"
    if d.get("vinted_instant_alerted"):
        return "fast"
    return None


def same_item(p, d):
    """Item id / URL when both sides have one; else title, also with the brand tag
    the fast lane prepends stripped ('Ermenegildo Zegna Polo' logged, 'Polo' bought)."""
    for k in ("item_id", "url"):
        if p.get(k) and d.get(k):
            return p[k] == d[k]
    if similar(p["title"], d["title"]):
        return True
    t, b = f" {norm(d['title'])} ", norm(_brand(d))
    i = t.find(f" {b} ") if b else -1
    return i >= 0 and similar(p["title"], t[i + len(b) + 1:])


def label_purchases(purchases, log):
    """Returns label rows: one per non-bundle purchase, plus alerted_not_bought."""
    decisions = []
    for d in log:
        if d.get("type") == "feedback" or not d.get("title"):
            continue
        ts = parse_dt(d.get("timestamp"))
        if ts:
            decisions.append((ts, d))
    used, labels = set(), []
    for p in purchases:
        if p["bundle"]:
            continue
        pd = parse_dt(p["date"])
        if pd is None:
            continue
        hits = [(i, d) for i, (ts, d) in enumerate(decisions)
                if pd - WINDOW <= ts <= pd + SLACK and same_item(p, d)]
        used.update(i for i, _ in hits)
        alerted = [d for _, d in hits if alert_kind(d)]
        if alerted:
            label, d = "alerted_bought", alerted[-1]
        elif hits:
            label, d = "rejected_but_bought", hits[-1][1]
        else:
            label, d = "not_seen_bought", {}
        labels.append({
            "label": label, "alert_kind": alert_kind(d), "title": p["title"], "date": p["date"],
            "paid": p["paid"],
            "refunded": p["refunded"], "verdict": d.get("verdict"), "reason": d.get("reason"),
            "url": d.get("url"), "brand": _brand(d), "piece": piece_of(p["title"]),
            "ai_resale": _resale(d), "expected_paid": d.get("vinted_expected_paid"),
        })
    seen = set()
    for i, (ts, d) in enumerate(decisions):
        key = d.get("item_id") or d["title"]
        if i in used or not alert_kind(d) or key in seen:
            continue
        seen.add(key)
        labels.append({
            "label": "alerted_not_bought", "alert_kind": alert_kind(d), "title": d["title"],
            "date": d["timestamp"],
            "verdict": d.get("verdict"), "reason": d.get("reason"), "url": d.get("url"),
            "brand": _brand(d), "piece": piece_of(d["title"]), "paid": None,
            "ai_resale": _resale(d),
        })
    return labels


def build_report(labels):
    counts = {}
    for r in labels:
        counts[r["label"]] = counts.get(r["label"], 0) + 1
    out = ["# Purchase labels (private)", "", "## Counts"]
    out += [f"- {k}: {v}" for k, v in sorted(counts.items())]
    kinds = {}
    for r in labels:
        if r.get("alert_kind"):
            k = f"{r['label']} {r['alert_kind']}"
            kinds[k] = kinds.get(k, 0) + 1
    out += ["", "## Alerts by kind (alerted = delivered push, offer, gift, fast = instant ping only)"]
    out += [f"- {k}: {v}" for k, v in sorted(kinds.items())]
    out += ["", "## Misses: rejected_but_bought"]
    for r in labels:
        if r["label"] == "rejected_but_bought":
            out.append(f"- {r['title']} | {r['verdict']} | {r['reason']} | {r['url']}")
    out += ["", "## Misses: not_seen_bought (search gap?)"]
    out += [f"- {r['title']}" for r in labels if r["label"] == "not_seen_bought"]
    groups = {}
    for r in labels:
        if (r["label"] in ("alerted_bought", "rejected_but_bought") and not r["refunded"]
                and r.get("ai_resale") and r.get("paid") and r.get("brand")):
            groups.setdefault((r["brand"], r["piece"]), []).append(r)
    out += ["", "## AI resale vs paid, brand x piece (n>=3, report-only)"]
    for (b, pc), rs in sorted(groups.items()):
        if len(rs) >= 3:
            out.append(f"- {b} {pc}: n={len(rs)}, median AI resale "
                       f"{statistics.median(float(r['ai_resale']) for r in rs):.2f}, "
                       f"median paid {statistics.median(r['paid'] for r in rs):.2f}")
    return "\n".join(out) + "\n", counts


def cmd_join():
    labels = label_purchases(read_jsonl(PURCHASES), read_jsonl(LOG))
    write_jsonl(LABELS, labels)
    text, counts = build_report(labels)
    REPORT.write_text(text, encoding="utf-8")
    print("labels:", json.dumps(counts))


if __name__ == "__main__":
    cmds = {"parse": cmd_parse, "join": cmd_join}
    if len(sys.argv) != 2 or sys.argv[1] not in cmds:
        sys.exit("usage: purchases.py parse|join")
    cmds[sys.argv[1]]()
