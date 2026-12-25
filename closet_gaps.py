"""Owner's seven closet gaps as opt-in, quiet Vinted alerts.

Off unless config VINTED_CLOSET_GAPS names them, e.g. ["rain_jacket", "belt"] or
[{"gap": "belt", "max": 20, "query": "allen edmonds belt"}]. Judged from the feed
row only: no item page, no AI, no extra request. Anything the row does not state
(size, color) is a miss, not a guess. "max" is item + shipping + buyer fee, no tax
(the walk-away prices in the closet report).
"""
import logging
import re

logger = logging.getLogger(__name__)
_I = re.IGNORECASE


def _re(pattern):
    return re.compile(pattern, _I)


_JUNK = _re(
    r"\b(?:faux|vegan|pleather|leatherette|bonded|synthetic\s+leather|replica|inspired|lot|bundle|set\s+of"
    r"|wom[ae]n'?s?|ladies|girls?|boys?|youth|kids?|maternity|damaged|broken|flaws?|stain\w*|holes?|torn|ripped)\b"
)
_BOTTOM_JUNK = r"\b(?:shorts?|jacket|shirt|overalls?|big\s*(?:&|and)\s*tall)\b"
_WAIST_34_32 = _re(
    r"(?<![\d.$])34\s?(?:w\s?)?[x×/*]\s?32(?![\d.])|\bW\s?34\W{0,4}L\s?32\b|\b34\s?W\W{0,4}32\s?L\b"
)
_WAIST_34 = _re(r"^\s*(?:W\s?|US\s?)?34(?!\d)|\bwaist:?\s*34\b|\bW\s?34\b|\b34\s?W\b")
_INSEAM_32 = _re(r"\bL\s?32\b|\b32\s?L\b|\binseam:?\s*32\b|\b32\s?(?:\"|in(?:ch)?)?\s*inseam\b")
_PAIR = _re(r"(?<![\d.$])([2-5]\d)\s?(?:w\s?)?[x×/*]\s?([23]\d)(?![\d.])")

GAPS = {
    "chino": {
        "name": "Chino 34x32 khaki", "query": "khaki chinos 34x32", "max": 38, "target": 29,
        "kind": _re(r"\bchinos?\b|\bkhakis\b|\bkhaki\s+(?:pants|trousers)\b"),
        "not": _re(_BOTTOM_JUNK + r"|\bcargo\b|\bpleated\b"),
        "color": _re(r"\b(?:khaki(?!\s+green)|tan|stone)\b"),
        "brands": ("brooks brothers", "peter millar", "polo ralph lauren", "ralph lauren", "bills khakis",
                   "j. press", "j press", "faherty"),
    },
    "rain_jacket": {
        "name": "Rain jacket L navy/black", "query": "rain jacket", "max": 80, "target": 45,
        "kind": _re(r"\brain\s?(?:jacket|coat|shell)\b|\braincoat\b|\bwaterproof\b|\bgore-?tex\b"),
        "not": _re(r"\b(?:pants|trousers|puffer|down|insulated|fleece|quilted|vest|waxed|boots?|shoes?|hat|cover"
                   r"|michigan|wolverines|3\s?in\s?1)\b"),
        "color": _re(r"\b(?:navy|black)\b"),
        "brands": ("patagonia", "arc'teryx", "arcteryx", "the north face", "columbia", "marmot", "rei",
                   "rei co-op", "peter millar", "helly hansen", "mountain hardwear", "outdoor research", "barbour"),
    },
    "jeans": {
        "name": "Dark jeans 34x32", "query": "dark jeans 34x32", "max": 35, "target": 27,
        "kind": _re(r"\bjeans\b|\bdenim\s+(?:pants|jeans)\b"),
        "not": _re(_BOTTOM_JUNK + r"|\b(?:light|faded|distressed|destroyed|acid|bleach\w*|cargo|skinny|bootcut"
                   r"|relaxed|baggy|black|gr[ae]y)\b"),
        "color": _re(r"\b(?:dark|indigo|rinsed?|raw)\b"),
        "brands": ("levi's", "levis", "ag", "ag adriano goldschmied", "ag jeans", "7 for all mankind",
                   "citizens of humanity", "paige", "mott & bow", "lucky brand", "peter millar"),
    },
    "belt": {
        "name": "Dark brown belt 36", "query": "brown leather belt 36", "max": 35, "target": 20,
        "kind": _re(r"\bbelt\b"),
        "not": _re(r"\b(?:belted|coat|trench|bag|pants|jeans|canvas|braided|woven|stretch|western|golf|reversible"
                   r"|tan|cognac|light|suede)\b"),
        "color": _re(r"\b(?:brown|espresso|chocolate)\b"),
        "brands": ("allen edmonds", "brooks brothers", "trafalgar", "polo ralph lauren", "ralph lauren", "coach",
                   "peter millar", "martin dingman", "torino", "torino leather", "bosca"),
    },
    "laptop_bag": {
        "name": "Leather laptop bag", "query": "leather laptop bag", "max": 85, "target": 60,
        "kind": _re(r"\bbrief\s?case\b|\b(?:laptop|messenger)\s+bag\b|\battach[eé]\b"),
        "not": _re(r"\b(?:nylon|ballistic|canvas|backpack|polyester|neoprene|sleeve|tan|cognac)\b"),
        "color": _re(r"\b(?:black|brown|espresso|chocolate)\b"),
        "must": _re(r"\b(?:leather|calfskin|full[\s-]grain|saffiano|nappa)\b"),
        "brands": ("coach", "tumi", "filson", "bosca", "saddleback", "saddleback leather", "korchmar",
                   "hartmann", "allen edmonds"),
    },
    "shoe": {
        "name": "Dark brown rubber-sole shoe 13 D", "query": "brown shoes rubber sole 13", "max": 65, "target": 50,
        "kind": _re(r"\b(?:shoes?|loafers?|derby|derbies|oxfords?|chukkas?|boots?)\b"),
        "not": _re(r"\b(?:sneakers?|trees?|horn|laces?|wide|narrow|E{2,4}|[2-6]E|13\s?E|tan|cognac|light)\b"),
        "color": _re(r"\b(?:dark\s?brown|brown|chocolate|espresso)\b"),
        "must": _re(r"\b(?:rubber|vibram|dainite|commando|lug|crepe)\b"),
        "brands": ("allen edmonds", "alden", "ecco", "rockport", "florsheim", "samuel hubbard", "brooks brothers",
                   "clarks"),
    },
    "topcoat": {
        "name": "Wool topcoat 42L charcoal/navy", "query": "wool topcoat 42", "max": 90, "target": 35,
        "kind": _re(r"\b(?:top|over)[\s-]?coat\b"),
        "not": _re(r"\b(?:rain\w*|cotton|nylon|puffer|parka|quilted|blazer|sport\s?coat|nail|polyester)\b"),
        "color": _re(r"\b(?:charcoal|navy)\b"),
        "must": _re(r"\b(?:wool|cashmere)\b"),
        "brands": ("brooks brothers", "hickey freeman", "polo ralph lauren", "ralph lauren", "pendleton",
                   "j. press", "j press", "paul stuart"),
    },
}


def load(entries):
    """Config list -> {name: spec}. Unknown names are logged and skipped."""
    specs = {}
    for entry in entries or []:
        entry = {"gap": entry} if isinstance(entry, str) else dict(entry)
        name = entry.pop("gap", None)
        if name not in GAPS:
            logger.warning("vinted-fast closet gap %r unknown, skipped", name)
            continue
        spec = {**GAPS[name], **entry}
        try:  # a quoted "20" would end every run at this feed's first read
            spec["max"] = float(spec["max"])
        except (TypeError, ValueError):
            logger.warning("vinted-fast closet gap %r: max is not a number, skipped", name)
            continue
        specs[name] = spec
    return specs


def feeds(specs):
    """One background text feed per enabled gap."""
    return [
        {"id": f"feed-gap-{name}", "gap": name, "query": spec["query"], "max_price": spec["max"],
         "background": True}
        for name, spec in specs.items()
    ]


def _bottom_size_ok(size, title):
    pairs = _PAIR.findall(f"{size} {title}")
    if any(pair != ("34", "32") for pair in pairs):
        return False
    text = f"{size} {title}"
    return bool(_WAIST_34_32.search(text) or (
        (_WAIST_34.search(size) or _WAIST_34.search(title)) and _INSEAM_32.search(f"{size} | {title}")))


def _size_ok(name, size, title):
    size = size.strip()
    if name in ("chino", "jeans"):
        return _bottom_size_ok(size, title)
    if name == "rain_jacket":
        if size:
            return bool(re.match(r"(?:L|Large)\b(?!\s*/\s*US)", size, _I))
        return bool(re.search(r"\b(?:size|sz)\.?\s*(?:L|large)\b|\bmen'?s\s+large\b", title, _I))
    if name == "belt":
        if re.search(r"\d", size):
            return bool(re.match(r"(?:US\s?|W\s?)?36(?![\d.])(?!\s?[cm]m)", size, _I))
        return bool(re.search(r"(?<![\d.$])36(?:\s?(?:in\b|inch|\")|(?![\d.])(?!\s?[cm]m))", title, _I))
    if name == "shoe":
        if size:
            return bool(re.match(r"(?:US\s?)?13(?![\d.])", size, _I))
        return bool(re.search(r"\b(?:size|sz)\.?\s*13(?![\d.])|(?<![\d.$])13\s?[DM]\b", title, _I))
    if name == "topcoat":
        short = re.search(r"(?<!\d)(?:42|52)\s?S\b|\bshort\b", f"{size} {title}", _I)
        stated = size if re.search(r"\d{2}", size) else title
        return not short and bool(re.search(r"(?<![\d.$])(?:42|52)\s?(?:R|L|reg\w*|long)?\b(?!\s?%)", stated, _I))
    return True


def reason(spec_name, spec, *, title, brand, size, condition, price, shipping):
    """Why this feed row is not the gap item, or None when everything fits."""
    title, size = str(title or ""), str(size or "")
    brand = str(brand or "").strip().casefold()
    if brand not in spec["brands"]:
        return "brand not on this gap's quality list"
    # The brand tag is prefixed into titles; "ag"/"rei" must not count as words.
    if not spec["kind"].search(title):
        return "not the gap item"
    if _JUNK.search(title) or spec["not"].search(title):
        return "junk, wrong style or wrong color word"
    if "must" in spec and not spec["must"].search(title):
        return "title does not state the material or sole"
    if not spec["color"].search(title):
        return "color not stated or wrong"
    if not _size_ok(spec_name, size, title):
        return "size not stated or wrong"
    if not re.match(r"(?:new\b|very good|good)", str(condition or ""), _I):
        return "condition below Good"
    if not price or price + shipping > float(spec["max"]):
        return f"over ${float(spec['max']):g} with shipping and fee"
    return None
