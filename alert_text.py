"""What a deal ping says on the phone (owner 12-23: "so i get what needs to be read in a second").

    [icon] $17 Gamecocks polo, L           <- price, thing, size: never cut off
    Pay ~$20 · sells used ~$45             <- the whole reason to tap
    New seller, no reviews                 <- only when there is a catch, worst first, two at most
    (blank line, link in Telegram, blank line)
    the small print: seller's own title, tag, condition, seller, price new

Icons carry the verdict, so no word has to: see ICONS.
"""
import re

ICONS = {
    "fire": "🔥",              # checked, a steal
    "white_check_mark": "✅",  # checked, a good buy
    "warning": "⚠️",           # good price, but read the catch
    "zap": "⚡",               # not checked yet
    "moneybag": "💰",          # make an offer
    "speech_balloon": "💬",    # message the seller
    "x": "❌",                 # skip it after all
    "gift": "🎁",
}
TITLE_MAX = 38  # an iPhone lock screen cuts the title a little after this
MAX_CATCHES = 2

_BRANDS = {
    "brunello cucinelli": "Cucinelli", "ralph lauren purple label": "Purple Label",
    "ermenegildo zegna": "Zegna", "salvatore ferragamo": "Ferragamo", "hickey freeman": "Hickey",
    "coach nyc": "Coach",
}
_STORES = (("barneys new york", "Barneys"), ("saks fifth avenue", "Saks"))
# A mill named after the maker is the cloth: "Daniel Cremieux brown Loro Piana wool suit".
_MILL = re.compile(
    r"\b(loro piana|zegna|scabal|holland (?:&|and) sherry)\b[^,]{0,12}\b(?:wool|cloth|fabric|cashmere|super|suit|tweed)",
    re.IGNORECASE)
_THINGS = (  # first hit wins, so the exact word comes before the loose one
    (r"(?:1/4|quarter|qtr)[\s-]*(?:zip\w*|button)", "quarter zip"), (r"(?:1/2|half)[\s-]*zip\w*", "half zip"),
    (r"full[\s-]*zip\w*", "full zip"), (r"over\s?coats?", "overcoat"), (r"top\s?coats?", "topcoat"),
    (r"pea\s?coats?", "peacoat"), (r"trench(?:\s?coats?)?", "trench coat"), (r"rain\s?coats?", "raincoat"),
    (r"tuxedos?", "tuxedo"), (r"suits?", "suit"), (r"sport(?:s)?\s?coats?|blazers?|sport(?:s)? jackets?", "blazer"),
    (r"polos?", "polo"), (r"cardigans?", "cardigan"), (r"turtle\s?necks?|roll\s?necks?", "turtleneck"),
    (r"(?:sweater\s)?vests?|gilets?", "vest"), (r"sweat\s?shirts?|hood(?:ie|y|ed)\w*", "sweatshirt"),
    (r"sweaters?|jumpers?|pull\s?overs?|crew\s?necks?|v[\s-]?necks?|knit(?:wear)?", "sweater"),
    (r"jackets?|bombers?", "jacket"), (r"coats?|parkas?", "coat"), (r"t-?shirts?|tees?", "tee"),
    (r"loafers?", "loafers"), (r"boots?", "boots"), (r"sneakers?|trainers?", "sneakers"),
    (r"oxfords?|derby|brogues?|monk\s?straps?|shoes?", "shoes"), (r"brief\s?cases?", "briefcase"),
    (r"messenger|satchel", "messenger bag"), (r"duffle?s?|weekender", "duffel"), (r"bags?|totes?|backpacks?", "bag"),
    (r"belts?", "belt"), (r"(?:neck|bow)?\s?ties?", "tie"), (r"scar(?:f|ves)", "scarf"), (r"wallets?", "wallet"),
    (r"(?:sun)?glasses|aviators?|eyeglasses", "sunglasses"), (r"(?:baseball\s)?caps?|hats?|beanies?", "hat"),
    (r"watch(?:es)?", "watch"), (r"jeans|denims?", "jeans"), (r"trousers?|pants?|slacks|chinos?", "pants"),
    (r"shirts?|button[\s-]?(?:up|down)s?", "shirt"),
)
_THINGS = tuple((re.compile(rf"(?<![\w/])(?:{p})(?!\w)", re.IGNORECASE), name) for p, name in _THINGS)
_CLOTH = re.compile(
    r"\b(vicu[nñ]a|cashmere|camel\s?hair|alpaca|silk|linen|suede|leather|corduroy|tweed|flannel|velvet|merino|wool)\b",
    re.IGNORECASE)
_CLOTH_ON = {"quarter zip", "half zip", "full zip", "overcoat", "topcoat", "peacoat", "trench coat", "suit", "blazer",
             "polo", "cardigan", "turtleneck", "vest", "sweater", "jacket", "coat", "scarf", "shirt", "pants"}
_USC = re.compile(r"\b(?:gamecocks?|south carolina|cocky)\b", re.IGNORECASE)
_NOISE = re.compile(
    r"\b(?:men'?s?|mens|man|authentic|genuine|vintage|vtg|nwt|nwot|euc|guc|new with tags?|excellent condition"
    r"|made in \w+|size\s*\S+|sz\s*\S+|x{0,3}l|medium|large|small|m|s)\b", re.IGNORECASE)


def money(value):
    return f"${float(value):,.2f}".removesuffix(".00") if value is not None else ""


def dollars(value):
    return f"${float(value):,.0f}"


def cut(text, limit):
    """Shorten at a word, never in the middle of one."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    head = text[:limit - 2]
    if " " in head and not text[limit - 2].isspace():
        head = head[:head.rfind(" ")]
    return head.rstrip(" ,.;:|-(") + ".."


def short_size(size):
    """"M / US 8-10" -> "M"; one-size things say nothing."""
    size = re.split(r"\s*[/|(]\s*", str(size or "").strip())[0]
    return "" if re.fullmatch(r"(?:one size.*|os|universal|\?)?", size, re.IGNORECASE) else size[:10]


def short_name(title, brand=None):
    """A long seller title as two to four words: "Zegna cashmere sweater"."""
    title = " ".join(str(title or "").replace("’", "'").split())
    for store, plain in _STORES:
        title = re.sub(store, plain, title, flags=re.IGNORECASE)
    mill = _MILL.search(title)
    if mill and str(brand or "").casefold() == mill[1].casefold() and not re.match(
            rf"(?:ermenegildo\s+)?{re.escape(mill[1])}", title, re.IGNORECASE):
        brand = None
    maker = _BRANDS.get(str(brand or "").casefold(), str(brand or ""))
    thing, at = next(((name, hit) for rx, name in _THINGS for hit in [rx.search(title)] if hit), ("", None))
    if _USC.search(title):
        return f"Gamecocks {thing or 'piece'}"
    if thing and maker:
        cloth = _CLOTH.search(title) if thing in _CLOTH_ON else None
        return " ".join(filter(None, (maker, cloth and re.sub(r"\s", " ", cloth[1].lower()), thing)))
    rest = title
    if brand:
        rest = re.sub(re.escape(brand), "", rest, flags=re.IGNORECASE)
    rest = " ".join(re.sub(r"[|*~!]+", " ", _NOISE.sub(" ", rest)).split()).strip(" -:,.")
    if thing and not maker:  # no house we know: the seller's first two words are the maker
        words = [w for w in rest[:rest.lower().find(at[0].lower())].split() if not _CLOTH.fullmatch(w)] or []
        while words and words[-1].casefold() in {"by", "for", "with", "in", "the", "and", "of", "&"} or len(words) > 2:
            words.pop()
        return " ".join((*words, thing))
    return " ".join(filter(None, (maker, rest))) or "item"


def headline(price, title, brand=None, size=None, lead=""):
    """"$17 Gamecocks polo, L". The name gives way, so the size is never cut."""
    start = f"{lead}{money(price)} " if price is not None else lead
    size = short_size(size)
    end = f", {size}" if size else ""
    return start + cut(short_name(title, brand), max(12, TITLE_MAX - len(start) - len(end))) + end


def scam_lead(result):
    """The one catch that outranks the price: it opens the headline."""
    return "SCAM? " if str(result.get("vinted_seller_note") or "").startswith("SCAM") else ""


def value_line(pay, used=None, *, sure=False, new=None, plus_shipping=False):
    """`sure`: real sold prices. An AI guess is worded as one."""
    return " · ".join(filter(None, (
        f"Pay ~{dollars(pay)}" + (" + shipping" if plus_shipping else "") if pay is not None else None,
        f"new ~{dollars(new)}" if new else None,
        (f"sells used ~{dollars(used)}" if sure else f"maybe worth ~{dollars(used)} used") if used else None,
    )))


def seller_catch(note):
    """The bot's seller note as a catch, or "" when the seller is fine."""
    note = str(note or "")
    young = re.search(r"account only ~(\d+) days? old", note)
    if note.startswith("SCAM"):
        ring = re.match(r"SCAM RISK: \d+ brand-new accounts listed .+? at \$\d[\d.]*", note)
        if ring:
            return ring[0]
        same = re.search(r"((?:all )?\d+(?: of \d+)?) closet items priced (\$[\d.]+)", note)
        stale = re.search(r"listing was made (~\d+ days)", note)
        why = f"{same[1]} of their items cost {money(same[2][1:])}" if same else (
            f"listed {stale[1]} ago, only now showing" if stale else "")
        return "SCAM RISK: no reviews" + (f", {why}" if why else "")
    if note.startswith("LOW"):
        stars = re.search(r"([\d.]+/5 \([^)]*\))", note)
        return "Low-rated seller" + (f", {stars[1]}" if stars else "")
    if note.startswith("new") or young:
        age = f"account {young[1]} days old" if young and int(young[1]) else "account made today" if young else ""
        return ", ".join(filter(None, ("New seller", "no reviews" if note.startswith("new") else "", age)))
    return ""


def body(top, details=()):
    """What he must read, a blank line, then the small print."""
    head = "\n".join(line for line in top if line)
    small = "\n".join(line for line in details if line)
    return f"{head}\n\n{small}" if small else head


def icon(tags):
    names = tags.split(",") if isinstance(tags, str) else tags or ()
    return next((ICONS[name] for name in names if name in ICONS), "")


def telegram(title, message, url=None, mark=""):
    """(text, entities): the headline in bold, the link before the small print."""
    first = f"{mark} {title}".strip()
    top, _, small = str(message).partition("\n\n")
    text = f"{first}\n{top[:3000]}" + (f"\n\n{url}" if url else "") + (f"\n\n{small[:700]}" if small else "")
    length = len(first.encode("utf-16-le")) // 2  # Telegram counts UTF-16 units
    return text, [{"type": "bold", "offset": 0, "length": length}]


LABEL_CUT = "Brand label is cut out: worth about half"
BRAND_UNSURE = "Seller isn't sure of the brand: worth about half"
NO_LABEL = "No brand label in the photos: ask for one first"
UNCHECKED = "Not checked yet: photos, seller"


def catches(result, notes=(), extra=()):
    """What is wrong with it, worst first. `notes`: vinted_fast._owner_notes."""
    seller = seller_catch(result.get("vinted_seller_note"))
    scam = seller if seller.startswith("SCAM") else ""
    label = (LABEL_CUT if result.get("vinted_label_cut") else BRAND_UNSURE if result.get("vinted_seller_unsure")
             else NO_LABEL if result.get("vinted_ask_for_label")
             else "No brand label in the photos"
             if result.get("vinted_strong_brand_label_visible_and_consistent") is False else "")
    notes = [n for n in notes or () if not (label and n in (LABEL_CUT, BRAND_UNSURE, NO_LABEL))]
    over = "Over your $175 max" if result.get("vinted_over_owner_max") else ""
    return list(dict.fromkeys(filter(None, (scam, label, "" if scam else seller, over, *extra, *notes))))


def small_print(result, listing, *, new=None, lines=()):
    """Everything he can do without: at most a few short lines under the link."""
    note = str(result.get("vinted_seller_note") or "")
    tag = result.get("vinted_strong_size_on_tag")
    crown = result.get("peter_millar_back_crown_visible")
    facts = (
        f"tag says {cut(tag, 20)}" if tag else None,
        str(result.get("vinted_strong_condition_grade") or listing.get("condition") or "").lower() or None,
        f"seller {note}" if note and not seller_catch(note) else None,
        cut(result["vinted_fabric_tag"], 60) if result.get("vinted_fabric_tag") else None,
        "crown on the back"
        if crown is True and re.search(r"peter\s*mill", str(listing.get("title") or ""), re.IGNORECASE) else None,
        f"new ~{dollars(new)}" if new else None,
        "price guesses disagree" if "disagree" in str(result.get("vinted_resale_basis") or "") else None,
        "shipping is a guess" if "guessed" in str(result.get("vinted_ship_words") or "") else None,
    )
    title = cut(listing.get("title"), 90)
    return [f'"{title}"' if title else "", " · ".join(filter(None, facts)), *lines]


def compose(value, found, fit="", small=()):
    """The body of every deal ping. Catches past the second go to the small print."""
    return body((value, *found[:MAX_CATCHES], fit), (*found[MAX_CATCHES:], *small))
