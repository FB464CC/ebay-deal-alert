"""Non-eBay marketplace adapters.

Every adapter returns listings in the SAME SHAPE as eBay's Browse API
item_summary, so the entire downstream pipeline - score_listing(), the
Gemini photo check, fingerprint/relist dedupe, deal rating, ntfy alerts,
alerts_log.jsonl - works on them unchanged. Adding a marketplace means
adding one function here and nothing else.

Deliberately plain `requests` rather than a scraper framework: these are
JSON endpoints, the open-source wrappers around them are thin shims over
the same HTTP call that rot as soon as an endpoint moves, and the whole
GitHub Actions job has to finish inside the 60-second billing rounding
boundary (private repo = metered minutes, rounded UP per job).

OfferUp's own public GraphQL web endpoint supplies its complete modular feed;
the old __NEXT_DATA__ parser remains only as a no-extra-request fallback.
Craigslist likewise exposes the public positional JSON used by its own web
search. Depop still embeds data in its Next.js RSC flight stream. These lanes
use scrapling's plain-HTTP Fetcher (no browser), with the same listing shape
and never-raise contract as the other adapters.

READ-ONLY. These adapters only ever fetch public search results. Nothing
here logs in, creates accounts, bids, buys, offers, or messages.
"""

import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode

import requests


def _fold_accents(text):
    """Owner 11-25 (Hermes ties): "Hermès" tokenised as "herm", so an accented
    brand never matched its saved search. Titles are matched unaccented."""
    if not isinstance(text, str):
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))

logger = logging.getLogger("platforms")

# Batch HTML fetches run in a private daemon thread so a wedged scraper cannot
# hold the caller past its deadline.  A caller's threading.local health context
# cannot cross that thread boundary, so stamp the platform directly onto every
# LogRecord emitted by the batch thread.  Health handlers can then attribute
# transport and parser warnings without importing this module's caller.
_marketplace_log_context = threading.local()


class _MarketplaceLogContextFilter(logging.Filter):
    def filter(self, record):
        platform = getattr(_marketplace_log_context, "platform", None)
        if platform and not hasattr(record, "marketplace_platform"):
            record.marketplace_platform = platform
        return True


logger.addFilter(_MarketplaceLogContextFilter())

# A normal browser UA. These endpoints serve the sites' own public web
# frontends; a blank/python UA gets 403'd by ordinary WAF defaults. This is
# not fingerprint spoofing - there is no rotation, no proxying, no cookie
# laundering. One honest client string, one IP, polite pacing.
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 8


def _configured_marketplace_fetch_budget():
    """Mirror the caller's marketplace deadline without importing it.

    ``ebay_deal_alert`` imports this module, so importing the caller here would
    create a cycle.  Reading the same config value lets long-running batch
    adapters stop before the caller's daemon-thread hard stop instead of
    returning later and mutating results that have already been consumed.
    """
    try:
        with Path(__file__).resolve().with_name("config.json").open("r", encoding="utf-8") as config_file:
            value = float(json.load(config_file).get("MARKETPLACE_FETCH_BUDGET_SECONDS", 90))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return 90.0
    return max(0.0, value)


MARKETPLACE_BATCH_DEADLINE_SECONDS = _configured_marketplace_fetch_budget()


def _configured_local_search_values():
    """Read local-pickup coordinates without importing the main module."""
    defaults = (34.0007, -81.0348, 90.0)
    try:
        with Path(__file__).resolve().with_name("config.json").open(
            "r", encoding="utf-8"
        ) as config_file:
            config = json.load(config_file)
        values = (
            float(config.get("LOCAL_SEARCH_LAT", defaults[0])),
            float(config.get("LOCAL_SEARCH_LON", defaults[1])),
            float(config.get("LOCAL_PICKUP_MAX_MILES", defaults[2])),
        )
        if not all(math.isfinite(value) for value in values) or values[2] <= 0:
            raise ValueError("invalid local search coordinates/radius")
        return values
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return defaults


LOCAL_SEARCH_LAT, LOCAL_SEARCH_LON, LOCAL_PICKUP_MAX_MILES = (
    _configured_local_search_values()
)

# Minimum seconds between requests to the same platform, enforced process-wide
# across the thread pool. Keeps us a polite guest instead of hammering.
_MIN_INTERVAL = {
    "grailed": 0.35,
    "depop": 0.35,
    "offerup": 4.0,  # 3rd request 0.2s after the 2nd drew a 403 from Actions (2026-10-15)
    "craigslist": 0.50,
    # Tightened again from 0.35, live-tested this time rather than
    # inherited from Grailed's number: 55 real back-to-back requests
    # against the actual endpoint, explicit sleep intervals stepped down
    # 0.35 -> 0.25 -> 0.15 -> 0.08 -> 0.03s, then a genuine ZERO-sleep
    # 15-request burst using real config.json brand queries (zegna,
    # canali, loro piana, alden, edward green...). Zero 429s, zero
    # CAPTCHA/challenge pages at any interval, despite Vinted's Cloudflare
    # __cf_bm bot-management cookie being present and active. The
    # zero-sleep burst landed at a natural ~0.42s/call floor - that's
    # real network+server latency, not throttling. Landed on 0.15s
    # (4x that natural floor) rather than the tested edge, same
    # trust-but-verify margin this file already uses elsewhere - not
    # maximum-observed-safe, real headroom below it.
    # UPDATE: 429s did start showing up in the logs for real (43-62/run
    # measured live) - exponential backoff added (_register_rate_limit,
    # _backoff_multiplier below), this base number is untouched.
    "vinted": 0.15,
    "poshmark": 0.60,
    "mercari": 0.60,
    "vestiaire": 0.50,
    "shopgoodwill": 0.50,
}
_DEFAULT_MIN_INTERVAL = 0.5

_rate_lock = threading.Lock()
_last_call = {}
# Real live pattern this exists for: Vinted alone measured 43-62 429s per
# run out of ~86 calls (checked against 4 real GitHub Actions runs) at the
# fixed 0.15s pace tuned for a clean, uncontested single-threaded burst test
# - real production load is dozens of searches firing concurrently across
# threads, a condition that tuning number was never tested against. Was a
# known, explicitly named ceiling (see the "ponytail: no adaptive backoff
# on repeated 429s yet" comment on _MIN_INTERVAL above) until the 429s
# actually showed up in the logs for real. Doubling the effective pace on
# every 429 (capped at _MAX_BACKOFF_MULTIPLIER) means a run backs off for
# real instead of continuing to hammer the same wall at the same rate for
# every remaining call to that platform.
_backoff_multiplier = {}
_MAX_BACKOFF_MULTIPLIER = 32
# An adaptive multiplier must be able to recover while requests are succeeding.
# Live Actions runs on 2026-09-09 exposed the old failure mode: Vinted loaded a
# persisted 32x multiplier, returned only HTTP 200 responses, but stayed at a
# 4.8-second inter-request interval until the fixed 30-minute expiry.  Its
# workers then occupied the shared marketplace pool until the 90-second
# deadline, cutting Vinted coverage and starving later platforms.  Eight
# consecutive successes are enough evidence to halve one rung: at 32x that is
# still ~38 seconds of clean traffic before trying 16x, while a healthy run can
# descend the full 32 -> 1 ladder inside its fetch budget.
_BACKOFF_SUCCESS_DECAY_REQUESTS = 8
_backoff_success_streak = {}
_backoff_updated_ts = {}

# Comment above this dict used to read "resets naturally every run... so
# there's no cross-run decay logic needed." Real live GitHub Actions logs
# (checked across a full day, ~11 runs spread 03:40-21:10) falsified that:
# OfferUp - which, unlike Vinted/ShopGoodwill, has no persistent circuit
# breaker of its own - hit its first 429 and rode the SAME 2x/4x/8x/16x/32x
# ladder up from scratch in literally every single run, all day, every day.
# Each run threw away what the previous run just spent several real 429s
# learning. Persisting the multiplier (with a decay, so one bad stretch
# doesn't slow a platform forever) lets a run that starts 5 minutes after
# a heavily-throttled one start already paced down instead of re-earning
# that the hard way. Bounded to platforms already using _register_rate_limit
# - Vinted/ShopGoodwill's own dedicated circuit breakers are unaffected.
_BACKOFF_STATE_PATH = Path(__file__).resolve().with_name("platform_backoff_state.json")
_BACKOFF_DECAY_SECONDS = 30 * 60
_backoff_state_loaded = False

# OfferUp and Craigslist are low-volume local lanes, but a 403/429 still means
# stop for the run rather than continuing through the remaining saved searches.
# Persist the same 30/60/120-minute cooldown shape used by ShopGoodwill so the
# next five-minute Actions process does not immediately retry the same block.
LOCAL_MARKETPLACE_RATE_LIMIT_STATE_PATH = Path(__file__).resolve().with_name(
    "local_marketplace_rate_limit_state.json"
)
LOCAL_MARKETPLACE_BACKOFF_INITIAL_MINUTES = 30
LOCAL_MARKETPLACE_BACKOFF_MAX_MINUTES = 120
_local_marketplace_state_lock = threading.Lock()


def _read_local_marketplace_rate_limit_state():
    with _local_marketplace_state_lock:
        try:
            with LOCAL_MARKETPLACE_RATE_LIMIT_STATE_PATH.open(
                "r", encoding="utf-8"
            ) as state_file:
                state = json.load(state_file)
        except (OSError, ValueError, json.JSONDecodeError):
            return {}
    return state if isinstance(state, dict) else {}


def _write_local_marketplace_rate_limit_state(state):
    with _local_marketplace_state_lock:
        try:
            with LOCAL_MARKETPLACE_RATE_LIMIT_STATE_PATH.open(
                "w", encoding="utf-8"
            ) as state_file:
                json.dump(state, state_file)
                state_file.write("\n")
        except OSError as exc:
            logger.warning("Failed to persist local marketplace backoff: %s", exc)


def local_marketplace_circuit_breaker_allows_calls(platform):
    state = _read_local_marketplace_rate_limit_state().get(platform, {})
    if not isinstance(state, dict):
        return True
    now_ts = time.time()
    blocked_until = state.get("blocked_until_ts", 0)
    if not isinstance(blocked_until, (int, float)) or not math.isfinite(
        blocked_until
    ):
        return True
    if blocked_until > now_ts + LOCAL_MARKETPLACE_BACKOFF_MAX_MINUTES * 60:
        return True
    if now_ts < blocked_until:
        logger.warning(
            "%s circuit breaker cooldown active for ~%s more min; stopping its local lane",
            platform,
            round((blocked_until - now_ts) / 60),
        )
        return False
    return True


def _trip_local_marketplace_circuit_breaker(platform, status):
    state = _read_local_marketplace_rate_limit_state()
    entry = state.get(platform, {})
    streak = entry.get("consecutive_block_streak", 0) if isinstance(entry, dict) else 0
    if not isinstance(streak, int) or streak < 0:
        streak = 0
    streak += 1
    minutes = min(
        LOCAL_MARKETPLACE_BACKOFF_INITIAL_MINUTES * (2 ** (streak - 1)),
        LOCAL_MARKETPLACE_BACKOFF_MAX_MINUTES,
    )
    state[platform] = {
        "blocked_until_ts": time.time() + minutes * 60,
        "consecutive_block_streak": streak,
        "last_status": status,
    }
    _write_local_marketplace_rate_limit_state(state)
    logger.warning(
        "%s circuit breaker: HTTP %s, backing off %s min and stopping this run",
        platform,
        status,
        minutes,
    )


def _clear_local_marketplace_circuit_breaker(platform):
    state = _read_local_marketplace_rate_limit_state()
    if platform not in state:
        return
    state.pop(platform, None)
    _write_local_marketplace_rate_limit_state(state)


def _load_backoff_state_if_needed():
    """Lazily seed _backoff_multiplier from disk, once per process.

    Must be called with _rate_lock already held. A platform's persisted
    multiplier is only honored if it's recent (< _BACKOFF_DECAY_SECONDS
    old) - older than that, the platform gets a clean start rather than
    staying artificially throttled from a stretch that's long over.
    """
    global _backoff_state_loaded
    if _backoff_state_loaded:
        return
    _backoff_state_loaded = True
    try:
        with _BACKOFF_STATE_PATH.open("r", encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError, json.JSONDecodeError):
        return
    if not isinstance(state, dict):
        return
    now = time.time()
    for platform, entry in state.items():
        if not isinstance(entry, dict):
            continue
        multiplier = entry.get("multiplier")
        updated_ts = entry.get("updated_ts")
        # json.loads accepts non-standard NaN/Infinity values by default.
        # Do not let a corrupt state entry crash int() below, disable pacing
        # with a non-positive multiplier, or survive forever via a timestamp
        # arbitrarily far in the future.
        if type(multiplier) not in (int, float) or type(updated_ts) not in (int, float):
            continue
        if not math.isfinite(multiplier) or not math.isfinite(updated_ts):
            continue
        if multiplier < 1 or updated_ts > now:
            continue
        if now - updated_ts > _BACKOFF_DECAY_SECONDS:
            continue
        _backoff_multiplier[platform] = min(int(multiplier), _MAX_BACKOFF_MULTIPLIER)
        _backoff_updated_ts[platform] = updated_ts
        success_streak = entry.get("success_streak", 0)
        if type(success_streak) is int and 0 < success_streak < _BACKOFF_SUCCESS_DECAY_REQUESTS:
            _backoff_success_streak[platform] = success_streak


def _save_backoff_state():
    """Must be called with _rate_lock already held."""
    now = time.time()
    for platform in _backoff_multiplier:
        _backoff_updated_ts.setdefault(platform, now)
    state = {}
    for platform, multiplier in _backoff_multiplier.items():
        entry = {
            "multiplier": multiplier,
            # Keep each platform's own last-change time.  The old blanket
            # ``now`` refreshed Vinted's stale 32x penalty whenever an
            # unrelated platform (for example OfferUp) hit a 429.
            "updated_ts": _backoff_updated_ts[platform],
        }
        success_streak = _backoff_success_streak.get(platform, 0)
        if success_streak:
            # A max-backoff OfferUp/ShopGoodwill call is 16 seconds apart and
            # may complete fewer than eight requests in one 90-second job.
            # Carry clean-response evidence across five-minute processes so
            # low-volume adapters can recover too, without refreshing the
            # multiplier's own expiry timestamp.
            entry["success_streak"] = success_streak
        state[platform] = entry
    try:
        with _BACKOFF_STATE_PATH.open("w", encoding="utf-8") as f:
            json.dump(state, f)
            f.write("\n")
    except OSError as exc:
        logger.warning("Failed to persist platform backoff state: %s", exc)


def _register_rate_limit(platform):
    with _rate_lock:
        _load_backoff_state_if_needed()
        _backoff_success_streak.pop(platform, None)
        current = _backoff_multiplier.get(platform, 1)
        _backoff_multiplier[platform] = min(current * 2, _MAX_BACKOFF_MULTIPLIER)
        _backoff_updated_ts[platform] = time.time()
        _save_backoff_state()
        return _backoff_multiplier[platform]


def _register_backoff_success(platform):
    """Halve an adaptive 429 backoff after sustained successful responses.

    A 429 doubles the inter-request delay immediately, while a run of clean
    responses cautiously halves it.  Persist each changed rung so five-minute
    Actions runs do not reload an obsolete 32x value.
    """
    changed_to = None
    with _rate_lock:
        _load_backoff_state_if_needed()
        current = _backoff_multiplier.get(platform, 1)
        if current <= 1:
            _backoff_success_streak.pop(platform, None)
            return 1
        successes = _backoff_success_streak.get(platform, 0) + 1
        if successes < _BACKOFF_SUCCESS_DECAY_REQUESTS:
            _backoff_success_streak[platform] = successes
            _save_backoff_state()
            return current
        _backoff_success_streak.pop(platform, None)
        changed_to = max(1, current // 2)
        if changed_to == 1:
            _backoff_multiplier.pop(platform, None)
            _backoff_updated_ts.pop(platform, None)
        else:
            _backoff_multiplier[platform] = changed_to
            _backoff_updated_ts[platform] = time.time()
        _save_backoff_state()
    logger.info(
        "%s adaptive 429 backoff recovered after %s successful responses; pacing %sx slower",
        platform,
        _BACKOFF_SUCCESS_DECAY_REQUESTS,
        changed_to,
    )
    return changed_to


def _pace(platform):
    """Block until this platform's minimum inter-request interval - scaled
    up by any live backoff multiplier from a recent 429 - has passed."""
    interval = _MIN_INTERVAL.get(platform, _DEFAULT_MIN_INTERVAL)
    while True:
        with _rate_lock:
            _load_backoff_state_if_needed()
            effective_interval = interval * _backoff_multiplier.get(platform, 1)
            now = time.monotonic()
            previous = _last_call.get(platform, 0.0)
            wait = effective_interval - (now - previous)
            if wait <= 0:
                _last_call[platform] = now
                return
        time.sleep(wait)


def get_json(platform, url, params=None, headers=None, session=None, timeout=HTTP_TIMEOUT):
    """Paced GET returning parsed JSON, or None on any failure.

    Adapters must never raise into the main loop - one dead marketplace can
    not be allowed to abort a polling run for the other five.

    Real live pattern this guards: unlike Vinted/ShopGoodwill (each hand-
    rolled a retry-once for their own picky WAF), every get_json()-based
    adapter (Poshmark, Grailed) had ZERO retry for anything - a single
    transient blip (connection reset, a momentary 502/503) blanked that
    whole query to 0 results for the run, which is indistinguishable from a
    genuine listing-count collapse to _check_marketplace_anomalies(). One
    retry after a short fixed delay for exactly the transient cases (a
    request exception, or a 5xx) - not for 429 (already has its own
    backoff path; hammering a rate-limited endpoint again immediately would
    be rude and pointless) and not for other 4xx (a real client-side
    problem retrying can't fix). Only the final failure logs a warning, so
    this doesn't inflate the health error counter beyond the one increment
    a hard failure already produced.
    """
    _pace(platform)
    request_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    getter = session.get if session is not None else requests.get
    for attempt in range(2):
        try:
            resp = getter(url, params=params, headers=request_headers, timeout=timeout)
        except requests.RequestException as exc:
            if attempt == 0:
                time.sleep(1)
                continue
            logger.warning("%s request failed: %s", platform, exc)
            return None
        if resp.status_code == 429:
            multiplier = _register_rate_limit(platform)
            logger.warning(
                "%s rate limited (429) - backing off, next calls to this platform "
                "paced %sx slower for the rest of this run",
                platform, multiplier,
            )
            return None
        if 500 <= resp.status_code < 600 and attempt == 0:
            time.sleep(1)
            continue
        if not resp.ok:
            logger.warning("%s returned HTTP %s", platform, resp.status_code)
            return None
        try:
            body = resp.json()
        except ValueError:
            logger.warning("%s returned non-JSON body", platform)
            return None
        _register_backoff_success(platform)
        return body
    return None


def _dig(obj, path):
    """Walk a dotted path through nested dicts/lists, returning None if absent."""
    current = obj
    for part in path.split("."):
        if current is None:
            return None
        if isinstance(current, list):
            try:
                current = current[int(part)]
                continue
            except (ValueError, IndexError):
                return None
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _dget(obj, key, default=None):
    """dict.get() that tolerates a non-dict receiver instead of raising.

    Several chained accesses here were written as ``(x or {}).get(k)``, which
    guards against absent/falsy values but NOT a truthy scalar - if an API
    ever returns a number or string where a dict is expected, ``or {}`` keeps
    the scalar and the ``.get`` raises AttributeError. _fetch_marketplace()
    swallows that, so the whole platform silently returns zero listings for
    the run. Route every chained-get through here so a scalar degrades to
    ``default`` exactly like a missing key."""
    if not isinstance(obj, dict):
        return default
    return obj.get(key, default)


def _dict_rows(obj, key):
    """The dict rows of a JSON collection field, tolerating every wrong shape.

    Same rationale as _dget(), one level up: ``for row in body.get("hits", [])``
    does NOT fall back to the default when the key is present-but-null (dict.get
    only uses the default for a MISSING key), so a ``{"hits": null}`` response
    raises TypeError, and a non-dict element raises AttributeError on the next
    ``.get()``.  _fetch_marketplace() swallows both, so the whole platform
    silently returns zero listings for the run.

    Vinted, ShopGoodwill, OfferUp and Depop each already guarded this their own
    way; Grailed and Poshmark were still on the raw ``.get(key, [])`` path.
    Route them through here so every adapter degrades identically."""
    value = _dget(obj, key)
    if not isinstance(value, list):
        return []
    return [row for row in value if isinstance(row, dict)]


def _to_float(value, allow_zero=False):
    """Coerce the many price shapes these APIs use ('$42.00', 4200, '42.5').

    allow_zero=True lets a literal 0 through instead of rejecting it like
    every other non-positive value - OfferUp is the one marketplace that
    permits a genuine $0/free-listing card whose real ask lives only in the
    description. Every other caller keeps the strict >0 default."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        raw = str(value).strip()
        negative = raw.startswith("-")
        cleaned = re.sub(r"[^\d.]", "", raw)
        if negative:
            cleaned = "-" + cleaned if cleaned else ""
        if not cleaned or cleaned.count(".") > 1:
            return None
        try:
            number = float(cleaned)
        except ValueError:
            return None
    if not math.isfinite(number):
        return None
    if number > 0 or (allow_zero and number == 0):
        return number
    return None


def haversine_miles(lat1, lon1, lat2, lon2):
    """Great-circle miles between two WGS84 points, or None if invalid."""
    try:
        values = tuple(float(value) for value in (lat1, lon1, lat2, lon2))
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(value) for value in values):
        return None
    lat1, lon1, lat2, lon2 = map(math.radians, values)
    delta_lat = lat2 - lat1
    delta_lon = lon2 - lon1
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 3958.8 * 2 * math.asin(min(1.0, math.sqrt(haversine)))


# OfferUp exposes a city/state label but not coordinates in GetModularFeed.
# These city centers cover the Columbia-radius feed observed live; exact item
# coordinates are intentionally not inferred. Unknown places retain the label
# without inventing a distance.
_LOCAL_PLACE_COORDS = {
    "aiken, sc": (33.5604, -81.7196),
    "blythewood, sc": (34.2143, -80.9739),
    "camden, sc": (34.2465, -80.6070),
    "cayce, sc": (33.9657, -81.0734),
    "chapin, sc": (34.1654, -81.3498),
    "columbia, sc": (33.9980, -81.0300),
    "elgin, sc": (34.1704, -80.7943),
    "gaston, sc": (33.8177, -81.1009),
    "irmo, sc": (34.0852, -81.1832),
    "lexington, sc": (33.9815, -81.2362),
    "lugoff, sc": (34.2274, -80.6892),
    "newberry, sc": (34.2746, -81.6187),
    "orangeburg, sc": (33.4918, -80.8556),
    "pelion, sc": (33.7632, -81.2457),
    "sumter, sc": (33.9204, -80.3415),
    "swansea, sc": (33.7382, -81.1015),
    "west columbia, sc": (33.9935, -81.0734),
    "winnsboro, sc": (34.3807, -81.0865),
}


def _offerup_location_miles(location_name):
    key = re.sub(r"\s+", " ", str(location_name or "")).strip().casefold()
    coordinates = _LOCAL_PLACE_COORDS.get(key)
    if coordinates is None:
        return None
    return haversine_miles(
        LOCAL_SEARCH_LAT, LOCAL_SEARCH_LON, coordinates[0], coordinates[1]
    )


def _local_pickup_description(location_name, miles, existing=None):
    location_name = re.sub(r"\s+", " ", str(location_name or "")).strip()
    if not location_name:
        return existing or None
    distance = f" (~{round(miles):g} mi)" if miles is not None else ""
    location_line = f"Location: {location_name}{distance}"
    existing = str(existing or "").strip()
    return f"{location_line}\n{existing}" if existing else location_line


def make_listing(
    platform,
    item_id,
    title,
    price,
    url,
    image_url=None,
    shipping=0.0,
    seller=None,
    extra_images=(),
    size=None,
    condition=None,
    currency="USD",
    description=None,
    item_creation_date=None,
    seller_title=None,
):
    """Normalize one marketplace listing into eBay Browse API item shape.

    Returns None if the listing is missing anything the pipeline requires -
    a half-populated listing is worse than no listing, since it would be
    scored and alerted on incomplete data.
    """
    price = _to_float(price)
    if not item_id or not title or price is None or price <= 0 or not url:
        return None

    # NOTE: itemId is namespaced "platform:id" so seen_items.db cannot collide
    # across marketplaces. eBay listings deliberately keep BARE ids (see
    # ebay_deal_alert.run) - namespacing those would make every
    # previously-seen eBay item look new and re-alert the entire backlog.
    listing = {
        "itemId": f"{platform}:{item_id}",
        "title": title,
        "price": {"value": price, "currency": currency},
        "itemWebUrl": url,
        "platform": platform,
    }
    if image_url:
        listing["image"] = {"imageUrl": image_url}
    additional = [{"imageUrl": u} for u in extra_images if u]
    if additional:
        listing["additionalImages"] = additional
    shipping_value = _to_float(shipping)
    if shipping_value is not None and shipping_value > 0:
        listing["shippingOptions"] = [{"shippingCost": {"value": shipping_value}}]
    if seller:
        listing["seller"] = {"username": f"{platform}:{seller}"}
    if size:
        listing["size"] = size
    if condition:
        listing["condition"] = condition
    # Per explicit user instruction: "not all sizes etc are in the titles.
    # take the descriptions as well." Poshmark and ShopGoodwill both return
    # a full description in the SAME search response already being fetched
    # - zero extra cost, just previously dropped on the floor. Confirmed
    # live: a real Poshmark listing's description had "Size: 54R(EU)
    # 44R(US)" and "small hole on..." - a disclosed flaw invisible to
    # every title-only check in score_listing(). Vinted/Grailed don't
    # return description at all in their search responses (checked live);
    # eBay's item_summary/search never has, only its separate per-item
    # get_item call does - see fetch_ebay_item_description().
    if description:
        listing["description"] = description
    # Canonical cross-marketplace creation field. eBay Browse already uses
    # this exact key, so downstream age handling needs one parser rather than
    # a platform-name switch and a collection of subtly different formats.
    # Adapters only pass a value sourced directly from their real response;
    # malformed/missing values remain fail-open in fixed_price_listing_age_days().
    if item_creation_date:
        listing["itemCreationDate"] = item_creation_date
    # Title as the seller typed it, before a brand tag was prepended.
    if seller_title:
        listing["sellerTitle"] = seller_title
    return listing


# ---------------------------------------------------------------------------
# ADAPTER REGISTRY
# ---------------------------------------------------------------------------

ADAPTERS = {}
# Platforms whose ADAPTERS entry handles ONE saved_search per call get
# dispatched by prefetch_marketplaces() through a per-(search, platform)
# task queue - fine when a search costs one HTTP call. Grailed cost TWO
# (a live-listing query and a sold-comps query) per search, so 86 enabled
# searches meant 172 sequential HTTP round trips eating most of the ~90s
# marketplace fetch budget. BATCH_ADAPTERS holds platforms that instead
# take the FULL LIST of enabled searches and return {query: [listings]}
# for all of them in one (or a few, chunk-limited) HTTP round trips -
# prefetch_marketplaces() calls these once, outside the normal task queue,
# and excludes them from it so there's no double-dispatch.
BATCH_ADAPTERS = {}


def adapter(name):
    def register(fn):
        ADAPTERS[name] = fn
        return fn
    return register


def batch_adapter(name):
    def register(fn):
        BATCH_ADAPTERS[name] = fn
        return fn
    return register


def available_platforms():
    """Return every registered fetch lane, regardless of dispatch strategy."""
    return sorted(ADAPTERS.keys() | BATCH_ADAPTERS.keys())


# "-term" in a saved search is eBay Browse search syntax meaning "exclude
# listings matching this". NO other marketplace understands it, and every
# adapter here was passing the raw query straight through - so on Poshmark,
# Grailed, Vinted and ShopGoodwill the exclusions did nothing at all, and
# the literal "-radio -canteen -mug" text was also being fed into their
# relevance matching as if it were something to search FOR.
#
# Confirmed against the real alert history: of 21 watch alerts ever sent,
# 15 were junk, and 12 of those came from Vinted - including "Zenith radio"
# ( -radio ), "Tudor watch brand canteen" ( -canteen ), "Hamilton Pullover
# Sweatshirt" ( -sweatshirt ), "Rolex Oyster Perpetual Bone China Coffee
# Mug" ( -mug ) and a Heath/Zenith doorbell. Every one of those was named
# explicitly in its own search's exclusion list and got through anyway.
_QUERY_EXCLUSION_RE = re.compile(
    r'(?:^|\s)-(?:"([^"]+)"|([A-Za-z0-9][\w\'-]*))'
)


def split_query_exclusions(query):
    """Split an eBay-style query into (clean_query, [excluded_terms]).

    Returns the query with all "-term" tokens removed (so marketplaces get
    a clean set of words to actually match on) plus the lowercased terms
    themselves, so the caller can enforce them on the results instead."""
    query = query or ""
    terms = [
        (match.group(1) or match.group(2)).lower()
        for match in _QUERY_EXCLUSION_RE.finditer(query)
    ]
    clean = re.sub(r"\s+", " ", _QUERY_EXCLUSION_RE.sub(" ", query)).strip()
    return clean, terms


def title_matches_exclusion(title, terms):
    """True if the listing title contains any excluded term as a whole word.

    Deliberately TITLE-only, matching how the eBay-side gender/logo filters
    work. eBay's own "-term" operator matches full listing text
    (title+description+aspects), which was previously confirmed to collapse
    real inventory by 90%+ on some searches when a description merely
    mentioned the word. Whole-word so "-hat" can't kill "Thatcher"."""
    if not terms:
        return False
    haystack = (title or "").lower()
    return any(
        re.search(rf"\b{re.escape(term)}\b", haystack) for term in terms
    )


def _slugify(text):
    return re.sub(r"-+", "-", re.sub(r"[^A-Za-z0-9]+", "-", text)).strip("-")


# ---------------------------------------------------------------------------
# GRAILED - public Algolia search key, served to every anonymous visitor in
# window.PUBLIC_CONFIG on grailed.com/shop/men. Best single fit for this
# bot's taste profile (Ivy-trad/tailored menswear).
# ---------------------------------------------------------------------------

GRAILED_APP_ID = "MNRWEFSS2Q"
GRAILED_SEARCH_KEY = "c89dbaddf15fe70e1941a109bf7c2a3d"
# created_at desc replica - the bot wants newest-first, not relevance.
GRAILED_INDEX = "Listing_by_date_added_production"


# Relevance-sorted sold index. Was "Listing_sold_by_high_price_production",
# which is sorted by PRICE DESCENDING - so pulling hitsPerPage=10 off it took
# the ten most expensive sales ever recorded for the query and called their
# median a typical resale value. Measured live, the overstatement was severe:
#   "alden shell cordovan"  $875 -> $270 real 180-day median  (3.2x too high)
#   "hermes tie"            $283 ->  $45 real 180-day median  (6.3x too high)
# That number feeds estimated_resale_value -> discount_pct -> the steal gate,
# so it was a systematic false-positive generator: it made ordinary listings
# look like steals against a fantasy resale price.
GRAILED_SOLD_INDEX = "Listing_sold_production"

# Only count sales from the last ~6 months. The old index mixed 2022 sales in
# with current ones; menswear resale prices move enough that a 4-year-old sale
# is not a comp for today.
SOLD_COMP_WINDOW_DAYS = 180
SOLD_COMP_HITS = 50


def _grailed_sold_price_stats(hits, excluded_terms=()):
    """Return a standard median/count from valid, in-scope sold hits.

    Grailed's sold index uses the same fuzzy text matching as its live index.
    Saved-search exclusions are enforced on live results by the caller, so
    they must be enforced here too or an explicitly unwanted diffusion line
    can still set the resale benchmark.  Coercing before sorting also keeps a
    malformed/string price from either producing a lexicographic median or
    dropping the entire batch with a mixed-type TypeError.
    """
    prices = []
    for hit in hits:
        if title_matches_exclusion(hit.get("title"), excluded_terms):
            continue
        price = _to_float(hit.get("sold_price"))
        if price is not None:
            prices.append(price)
    prices.sort()
    count = len(prices)
    if count < 3:
        return None, count
    midpoint = count // 2
    if count % 2:
        return prices[midpoint], count
    return (prices[midpoint - 1] + prices[midpoint]) / 2.0, count


def fetch_grailed_sold_comps(query):
    """Real recent sold prices for this query, straight from Grailed's own
    sold-comps index - genuine historical sale prices (sold_price field),
    not an estimate. Returns (median, count) or (None, count) if fewer than
    3 comps exist (too few to trust a median on). One extra call per search,
    same pacing/cost as the main search call. Saved-search exclusions are
    applied locally to the returned sold titles rather than sent as literal
    Algolia query terms."""
    clean_query, excluded_terms = split_query_exclusions(query)
    cutoff = int(time.time()) - SOLD_COMP_WINDOW_DAYS * 86400
    body = get_json(
        "grailed",
        f"https://mnrwefss2q-dsn.algolia.net/1/indexes/{GRAILED_SOLD_INDEX}",
        params={
            "query": clean_query,
            "hitsPerPage": SOLD_COMP_HITS,
            "numericFilters": f"sold_at_i>{cutoff}",
            # Algolia fuzzy-matches by default, which is fine for browsing
            # and actively dangerous for price evidence. Confirmed live:
            #   "oxxford suit" -> Taylor Stitch OXFORD shirts, median $28
            #   "vass shoes"   -> 49 of 50 hits were VANS sneakers
            #   "maison margiela hat" -> Supreme x MM6 collab caps
            # Those medians were then used as "genuine sold-price data" for
            # a completely different brand - so an Oxxford suit got priced
            # against $28 oxford shirts and was blocked forever, while
            # searches whose fuzzy match landed on pricier junk rated
            # anything in budget as a Steal.
            #
            # With both off, a brand Grailed barely carries returns too few
            # real comps and the >=3 floor makes the function correctly
            # ABSTAIN instead of inventing a number. Abstaining is the right
            # failure mode for price evidence.
            "typoTolerance": "false",
            "removeWordsIfNoResults": "none",
        },
        headers={
            "X-Algolia-Application-Id": GRAILED_APP_ID,
            "X-Algolia-API-Key": GRAILED_SEARCH_KEY,
        },
    )
    if not body:
        return None, 0
    return _grailed_sold_price_stats(_dict_rows(body, "hits"), excluded_terms)


def _grailed_hit_to_listing(hit, sold_median, sold_count):
    """One Algolia hit -> one normalized listing. Shared by both the
    single-search and batched adapters below so there's exactly one place
    that knows Grailed's hit shape, not two copies that can drift."""
    object_id = hit.get("objectID")
    cover = _dget(_dget(hit, "cover_photo"), "url")
    if cover:
        # Full-res covers are ~2.2MB; the resized form is ~160KB and
        # plenty for vision. Matters because every byte is downloaded
        # inside the job's 60-second billing window.
        cover += ("&" if "?" in cover else "?") + "w=800&fit=clip"
    user = _dget(hit, "user") or {}
    # Confirmed live: each hit carries a real per-listing "shipping.us"
    # block (amount + enabled) - a $50 item with $7.99 US shipping
    # enabled was showing as a flat $50 item with make_listing's 0.0
    # shipping default. enabled:false means the seller's price already
    # includes shipping (free-shipping listing), so 0.0 is correct there.
    us_shipping = _dget(_dget(hit, "shipping"), "us") or {}
    shipping_cost = (_dget(us_shipping, "amount") or 0.0) if _dget(us_shipping, "enabled") else 0.0
    listing = make_listing(
        "grailed",
        object_id,
        hit.get("title"),
        hit.get("price"),
        f"https://www.grailed.com/listings/{object_id}",
        image_url=cover,
        size=hit.get("size"),
        seller=_dget(user, "username"),
        shipping=shipping_cost,
        # Live Algolia hits expose both created_at and created_at_i. Keep the
        # direct ISO listing-creation field; bumped_at/price_updated_at are
        # activity timestamps and would make an old listing look fresh.
        item_creation_date=hit.get("created_at"),
    )
    if listing:
        # Real sold-comp data and seller trust signals, both sitting in
        # fields Grailed already returns - just never extracted before.
        if sold_median is not None:
            listing["sold_comp_median"] = sold_median
            listing["sold_comp_count"] = sold_count
        seller_score = _dget(user, "seller_score") or {}
        listing["seller_trusted"] = bool(_dget(user, "trusted_seller"))
        listing["seller_rating"] = _dget(seller_score, "rating_average")
        listing["seller_total_sales"] = _dget(user, "total_bought_and_sold")
    return listing


@adapter("grailed")
def search_grailed(saved_search):
    """Single-search fallback - kept working (and still directly testable
    in isolation) even though prefetch_marketplaces() routes real runs
    through search_grailed_batch() below via BATCH_ADAPTERS instead."""
    query, _excluded = split_query_exclusions(saved_search["query"])
    body = get_json(
        "grailed",
        f"https://mnrwefss2q-dsn.algolia.net/1/indexes/{GRAILED_INDEX}",
        params={
            "query": query,
            "hitsPerPage": 30,
            # Europe+Asia outnumber US ~2:1 on Grailed; without this the feed
            # is mostly items that ship internationally with import charges.
            "filters": 'location:"United States"',
        },
        headers={
            "X-Algolia-Application-Id": GRAILED_APP_ID,
            "X-Algolia-API-Key": GRAILED_SEARCH_KEY,
        },
    )
    if not body:
        return [], None
    sold_median, sold_count = fetch_grailed_sold_comps(saved_search["query"])
    listings = [_grailed_hit_to_listing(hit, sold_median, sold_count) for hit in _dict_rows(body, "hits")]
    return [x for x in listings if x], _dget(body, "nbHits")


# Confirmed live: a multi-query request with 60 sub-queries returns HTTP 400
# ("Too many queries in multi query request"); 50 is the real ceiling.
ALGOLIA_MAX_BATCH = 50
ALGOLIA_MULTI_QUERY_URL = f"https://{GRAILED_APP_ID.lower()}-dsn.algolia.net/1/indexes/*/queries"


def _algolia_multi_query(sub_requests):
    """POST up to ALGOLIA_MAX_BATCH sub-queries per HTTP call, chunking as
    needed, and return one result dict per sub-request in the SAME ORDER
    they were submitted (None for any that failed). Never raises - same
    "adapters must never break the run" contract as get_json()."""
    results = []
    for i in range(0, len(sub_requests), ALGOLIA_MAX_BATCH):
        chunk = sub_requests[i:i + ALGOLIA_MAX_BATCH]
        _pace("grailed")
        # One short retry on transient transport/5xx/429 failures. This POST
        # path bypasses get_json(), so it must preserve the same retry contract
        # itself; otherwise one connection reset can discard up to 50 paired
        # live/sold sub-queries while the single-search fallback recovers.
        for attempt in range(2):
            try:
                resp = requests.post(
                    ALGOLIA_MULTI_QUERY_URL,
                    json={"requests": chunk},
                    headers={
                        "User-Agent": USER_AGENT, "Accept": "application/json",
                        "X-Algolia-Application-Id": GRAILED_APP_ID,
                        "X-Algolia-API-Key": GRAILED_SEARCH_KEY,
                    },
                    timeout=HTTP_TIMEOUT,
                )
            except requests.RequestException as exc:
                if attempt == 0:
                    time.sleep(1)
                    continue
                logger.warning("grailed batch request failed: %s", exc)
                resp = None
                break
            if resp.status_code == 429:
                multiplier = _register_rate_limit("grailed")
                if attempt == 0:
                    logger.warning(
                        "grailed batch transient 429; retrying once after 2s and pacing %sx slower",
                        multiplier,
                    )
                    time.sleep(2)
                    continue
            if 500 <= resp.status_code < 600 and attempt == 0:
                time.sleep(1)
                continue
            break
        if resp is None:
            results.extend([None] * len(chunk))
            continue
        if resp.status_code == 429:
            logger.warning(
                "grailed batch rate limited (429) after retry, dropping %s sub-queries: %s",
                len(chunk), resp.text[:300],
            )
            results.extend([None] * len(chunk))
            continue
        if not resp.ok:
            logger.warning("grailed batch returned HTTP %s: %s", resp.status_code, resp.text[:300])
            results.extend([None] * len(chunk))
            continue
        try:
            body = resp.json()
        except ValueError:
            logger.warning("grailed batch returned non-JSON body")
            results.extend([None] * len(chunk))
            continue
        if not isinstance(body, dict) or not isinstance(body.get("results"), list):
            logger.warning("grailed batch returned JSON without a valid results array")
            results.extend([None] * len(chunk))
            continue
        _register_backoff_success("grailed")
        chunk_results = list(body["results"])
        # Defensive: if Algolia ever returns a different count than
        # requested, pad/truncate rather than let a later zip() misalign
        # and silently attribute one search's results to another.
        if len(chunk_results) != len(chunk):
            logger.warning(
                "grailed batch result count mismatch: sent %s sub-queries, got %s results back",
                len(chunk), len(chunk_results),
            )
            chunk_results += [None] * (len(chunk) - len(chunk_results))
            chunk_results = chunk_results[:len(chunk)]
        results.extend(chunk_results)
    return results


@batch_adapter("grailed")
def search_grailed_batch(saved_searches, deadline=None):
    """Same live-search + sold-comps pair per query as search_grailed(),
    but for EVERY grailed-enabled search in 1-4 HTTP round trips via
    Algolia's multi-query endpoint instead of one round trip PER search.

    Measured live: 86 enabled searches x 2 queries each (live + sold-comps)
    = 172 sequential calls, ~60s of the ~90s marketplace fetch budget -
    Grailed alone was eating two-thirds of it. That's why
    prefetch_marketplaces() needed a rotating start-offset in the first
    place: the budget cutoff was truncating the search list every run, and
    the offset only spread WHICH searches got cut, it never stopped it
    from happening. Batching frees that budget for every other platform
    and search instead of just moving the truncation point around.

    Returns {query: [listings]} covering every search passed in.

    deadline: accepted for call-site uniformity with the other
    BATCH_ADAPTERS entries (batch_worker() now passes it to all of them) -
    unused here, Grailed's Algolia batching already bounds itself with its
    own per-request timeout, not a wall-clock deadline."""
    cutoff = int(time.time()) - SOLD_COMP_WINDOW_DAYS * 86400
    query_parts = [split_query_exclusions(s["query"]) for s in saved_searches]

    sub_requests = []
    for query, _excluded_terms in query_parts:
        sub_requests.append({
            "indexName": GRAILED_INDEX,
            "params": urlencode({
                "query": query,
                "hitsPerPage": 30,
                "filters": 'location:"United States"',
            }),
        })
        sub_requests.append({
            "indexName": GRAILED_SOLD_INDEX,
            "params": urlencode({
                "query": query,
                "hitsPerPage": SOLD_COMP_HITS,
                "numericFilters": f"sold_at_i>{cutoff}",
                "typoTolerance": "false",
                "removeWordsIfNoResults": "none",
            }),
        })

    raw_results = _algolia_multi_query(sub_requests)

    out = {}
    for i, saved_search in enumerate(saved_searches):
        query = saved_search["query"]  # the ORIGINAL (unstripped) query - the
        # dict key prefetch_marketplaces() looks results up by everywhere else.
        live_result = raw_results[2 * i]
        sold_result = raw_results[2 * i + 1]

        sold_median, sold_count = _grailed_sold_price_stats(
            _dict_rows(sold_result, "hits"), query_parts[i][1]
        )

        if not live_result:
            out.setdefault(query, [])
            continue
        listings = [
            _grailed_hit_to_listing(hit, sold_median, sold_count)
            for hit in _dict_rows(live_result, "hits")
        ]
        out.setdefault(query, []).extend(x for x in listings if x)

    return out


# ---------------------------------------------------------------------------
# POSHMARK - the site's own frontend JSON endpoint, no auth of any kind.
# ---------------------------------------------------------------------------

# Poshmark charges every buyer this same flat rate regardless of item -
# there's no per-listing shipping field in the API to read instead (checked
# live). Confirmed against a real alert: a $22 item logged with $0.0
# shipping actually sold for a reported $30 total - $22 + $7.97 = $29.97.
POSHMARK_ASSUMED_SHIPPING = 7.97


@adapter("poshmark")
def search_poshmark(saved_search):
    request_filter = json.dumps({
        "filters": {"department": "Men", "inventory_status": ["available"]},
        "query_and_facet_filters": {},
        "query": split_query_exclusions(saved_search["query"])[0],
        "experience": "all",
        "sizeSystem": "us",
        "sort_by": "added_desc",
    })
    body = get_json(
        "poshmark",
        "https://poshmark.com/vm-rest/posts",
        params={
            "request": request_filter,
            "summarize": "true",
            "suggested_filters_count": "0",
        },
    )
    # A transport/non-JSON failure was already logged by get_json().  Keep it
    # distinct from a parsed-but-malformed body: production's 0-across-33
    # incident emitted no Poshmark warning at all, so the old ``if not body``
    # made an empty object, a wrong top-level JSON type, and a request that
    # never ran indistinguishable in Actions logs.
    if body is None:
        return [], None
    if not isinstance(body, dict):
        logger.warning(
            "poshmark parse failed: successful JSON response top level was %s, "
            "expected object",
            type(body).__name__,
        )
        return [], None

    top_level_keys = sorted(str(key) for key in body)[:20]
    more = _dget(body, "more")
    missing_metadata = object()
    raw_reported_total = _dget(more, "total", missing_metadata)
    if (
        type(raw_reported_total) in (int, float)
        and math.isfinite(raw_reported_total)
        and raw_reported_total >= 0
    ):
        reported_total = raw_reported_total
    else:
        reported_total = None
    reported_total_type = (
        "missing"
        if raw_reported_total is missing_metadata
        else type(raw_reported_total).__name__
    )
    raw_trace_id = body.get("trace_id", missing_metadata)
    trace_id_type = (
        "missing" if raw_trace_id is missing_metadata else type(raw_trace_id).__name__
    )
    missing_data = object()
    data = body.get("data", missing_data)
    if not isinstance(data, list):
        data_shape = "missing" if data is missing_data else type(data).__name__
        logger.warning(
            "poshmark parse failed: successful JSON response data collection was %s "
            "(top_level_keys=%s, reported_total=%r, reported_total_type=%s, "
            "trace_id_type=%s)",
            data_shape,
            top_level_keys,
            reported_total,
            reported_total_type,
            trace_id_type,
        )
        return [], None
    if not data:
        # INFO, not WARNING: an exact query can genuinely have zero current
        # listings.  This is still essential incident evidence.  If Poshmark
        # disappears from the aggregate summary and these lines exist, the
        # endpoint returned parsed 2xx JSON with an empty collection; if the
        # lines are absent, the shared worker queue never reached Poshmark.
        logger.info(
            "poshmark successful JSON response contained an empty data list "
            "(reported_total=%r, reported_total_type=%s, trace_id_type=%s, "
            "top_level_keys=%s)",
            reported_total,
            reported_total_type,
            trace_id_type,
            top_level_keys,
        )
    posts = _dict_rows(body, "data")
    rows_with_id = sum(bool(post.get("id")) for post in posts)
    rows_with_title = sum(bool(post.get("title")) for post in posts)
    rows_with_price = sum(
        _dget(_dget(post, "price_amount"), "val", _dget(post, "price")) is not None
        for post in posts
    )
    sample_row_keys = sorted({
        str(key)
        for post in posts[:3]
        for key in post
    })[:20]
    listings = []
    for post in posts:
        post_id = post.get("id")
        title = post.get("title") or ""
        if not post_id or not title:
            continue
        price = _dget(_dget(post, "price_amount"), "val", _dget(post, "price"))
        # Field name bug, confirmed live: the real key is "cover_shot"
        # (underscore) - "covershot" doesn't exist on the actual response,
        # so image_url has been None for EVERY Poshmark listing until now.
        # check_photos_with_gemini() returns None outright with zero
        # images (never a hallucinated fake result), but it means the AI
        # damage/logo/price check has never actually run on a single
        # Poshmark listing - a real, structural blind spot, not just a
        # missing-extra-angle gap. Also picking up "pictures", a full
        # gallery array sitting right there in the same response
        # (confirmed live: 6 real photos on a sample item) that was never
        # read at all.
        cover = _dget(post, "cover_shot")
        picture = _dget(cover, "url") or _dget(cover, "url_small") or _dget(post, "picture_url")
        # Confirmed live: entries are dicts with a "url" key, not plain
        # strings - an isinstance(p, str) filter here silently drops every
        # single one, which is exactly what shipped first and was caught
        # by testing the actual return value instead of trusting the diff.
        all_pictures = post.get("pictures") or []
        extra_images = [
            (p.get("url") if isinstance(p, dict) else p)
            for p in all_pictures
        ]
        extra_images = [u for u in extra_images if u and u != picture]
        size = _dget(_dget(_dget(post, "inventory"), "size_obj"), "display")
        listing = make_listing(
            "poshmark",
            post_id,
            title,
            price,
            # No url field exists; Poshmark's own anchors are slug-id.
            f"https://poshmark.com/listing/{_slugify(title)}-{post_id}",
            image_url=picture,
            extra_images=extra_images,
            size=size or post.get("size"),
            seller=(post.get("creator_id") or post.get("creator_username")),
            shipping=POSHMARK_ASSUMED_SHIPPING,
            description=post.get("description"),
            # Shares and edits move updated_at, while first_published_at
            # remains the source's original public-listing timestamp.
            item_creation_date=post.get("first_published_at"),
        )
        if listing:
            listings.append(listing)
    if data and not listings:
        # A nonempty collection that cannot produce even one listing is not a
        # genuine zero-result search.  Record field names and aggregate counts
        # only (never titles, IDs, or other response values) so a per-row API
        # rename is diagnosable without leaking listing content into logs.
        logger.warning(
            "poshmark parse failed: successful JSON response contained %s data "
            "row(s) but zero normalized listings (object_rows=%s, rows_with_id=%s, "
            "rows_with_title=%s, rows_with_price=%s, sample_row_keys=%s, "
            "reported_total=%r, reported_total_type=%s, trace_id_type=%s)",
            len(data),
            len(posts),
            rows_with_id,
            rows_with_title,
            rows_with_price,
            sample_row_keys,
            reported_total,
            reported_total_type,
            trace_id_type,
        )
    return listings, None


# ---------------------------------------------------------------------------
# SHOPGOODWILL - Goodwill's national auction site. Genuine thrift-price trad
# menswear; auction format means prices start low. Public POST search API.
# ---------------------------------------------------------------------------

# Only surface an auction once it's this close to ending - per explicit user
# instruction, currentPrice on a live auction isn't a real number until the
# bidding is basically over. Tightened 60 -> 30: even at 60 min out, live
# user report was still landing alerts on prices that had already moved on
# by the time they looked. Contested auctions (numBids > 0) get an even
# tighter window - a bid war is the strongest signal the current price is
# NOT close to final, so those only surface once truly down to the wire.
SHOPGOODWILL_CLOSING_SOON_MINUTES = 30
SHOPGOODWILL_CONTESTED_CLOSING_SOON_MINUTES = 15
# Flat assumed shipping+handling - per explicit user instruction, the API's
# own shippingPrice/handlingPrice fields don't reflect real cost. Midpoint
# of the $12-15 range given.
SHOPGOODWILL_ASSUMED_SHIPPING = 13.50
# Golf sets are heavy and ShopGoodwill computes real freight at checkout from
# weight and ZIP, so the flat $13.50 above understated golf landed cost. Measured
# 2026-10-05 against ShopGoodwill's own CalculateShipping endpoint for 14 real
# brand iron/club sets shipped to ZIP 29201: shipping+handling ran $12.87-$30.77,
# median ~$19.3 (mean ~$20.8). That figure is only the FALLBACK for golf when a
# live per-item quote cannot be obtained; other categories keep the flat value.
SHOPGOODWILL_GOLF_ASSUMED_SHIPPING = 20.00
SHOPGOODWILL_SHIPPING_CALC_URL = "https://buyerapi.shopgoodwill.com/api/ItemDetail/CalculateShipping"
SHOPGOODWILL_SHIP_TO_ZIP = os.environ.get("SHOPGOODWILL_SHIP_TO_ZIP", "29201")
# Only closing-soon auctions are admitted, so a handful of quotes per search is
# plenty; the cap keeps a surprise burst from hammering the endpoint.
SHOPGOODWILL_SHIPPING_LOOKUPS_PER_SEARCH = 6
_SHOPGOODWILL_SHIPPING_CACHE = {}
_SHOPGOODWILL_SHIPPING_TOTAL_RE = re.compile(
    r"Total\s+Shipping\s+and\s+Handling:\s*[^0-9<\-]{0,3}([0-9]+(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)
SHOPGOODWILL_RATE_LIMIT_STATE_PATH = Path(__file__).resolve().with_name("shopgoodwill_rate_limit_state.json")
SHOPGOODWILL_BACKOFF_INITIAL_MINUTES = 30
SHOPGOODWILL_BACKOFF_MAX_MINUTES = 120
SHOPGOODWILL_URL = "https://buyerapi.shopgoodwill.com/api/Search/ItemListing"
SHOPGOODWILL_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Content-Type": "application/json",
    "Origin": "https://shopgoodwill.com",
    "Referer": "https://shopgoodwill.com/",
}

_shopgoodwill_state_lock = threading.Lock()


def _read_shopgoodwill_rate_limit_state():
    with _shopgoodwill_state_lock:
        if not SHOPGOODWILL_RATE_LIMIT_STATE_PATH.exists():
            return {}
        try:
            with SHOPGOODWILL_RATE_LIMIT_STATE_PATH.open("r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring invalid ShopGoodwill rate-limit state: %s", exc)
            return {}
    if not isinstance(state, dict):
        logger.warning("ShopGoodwill rate-limit state is %s, not an object - ignoring", type(state).__name__)
        return {}
    return state


def _write_shopgoodwill_rate_limit_state(state):
    with _shopgoodwill_state_lock:
        try:
            with SHOPGOODWILL_RATE_LIMIT_STATE_PATH.open("w", encoding="utf-8") as f:
                json.dump(state, f)
                f.write("\n")
        except OSError as exc:
            logger.warning("Failed to write ShopGoodwill rate-limit state: %s", exc)


def shopgoodwill_circuit_breaker_allows_calls():
    state = _read_shopgoodwill_rate_limit_state()
    now_ts = time.time()
    blocked_until = state.get("blocked_until_ts", 0)
    if not isinstance(blocked_until, (int, float)) or blocked_until != blocked_until:
        blocked_until = 0
    if blocked_until > now_ts + SHOPGOODWILL_BACKOFF_MAX_MINUTES * 60:
        logger.warning("ShopGoodwill circuit breaker has an impossible future timestamp - clearing it")
        _write_shopgoodwill_rate_limit_state({"blocked_until_ts": 0, "consecutive_block_streak": 0})
        return True
    if now_ts < blocked_until:
        logger.info(
            "ShopGoodwill circuit breaker: cooldown active for ~%s more min (streak %s); blocked, not zero results",
            round((blocked_until - now_ts) / 60), state.get("consecutive_block_streak", 0),
        )
        return False
    return True


def _trip_shopgoodwill_circuit_breaker(status):
    state = _read_shopgoodwill_rate_limit_state()
    streak = state.get("consecutive_block_streak", 0)
    if not isinstance(streak, int) or streak < 0:
        streak = 0
    streak += 1
    minutes = min(SHOPGOODWILL_BACKOFF_INITIAL_MINUTES * (2 ** (streak - 1)), SHOPGOODWILL_BACKOFF_MAX_MINUTES)
    _write_shopgoodwill_rate_limit_state({
        "blocked_until_ts": time.time() + minutes * 60,
        "consecutive_block_streak": streak,
        "last_status": status,
    })
    logger.warning(
        "ShopGoodwill circuit breaker: persistent HTTP %s after retry (streak %s), backing off %s min",
        status, streak, minutes,
    )


def _clear_shopgoodwill_circuit_breaker_if_tripped():
    state = _read_shopgoodwill_rate_limit_state()
    if state.get("consecutive_block_streak"):
        logger.info("ShopGoodwill circuit breaker: request succeeded, clearing prior block streak")
        _write_shopgoodwill_rate_limit_state({"blocked_until_ts": 0, "consecutive_block_streak": 0})


def _retry_after_seconds(headers):
    value = (headers or {}).get("retry-after") or (headers or {}).get("Retry-After")
    if not value:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        try:
            return max(0, int(parsedate_to_datetime(value).timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError):
            return None


def _parse_shopgoodwill_remaining(remaining_str):
    """Parse ShopGoodwill's human-readable "2d 19h" / "45m" / "46s" countdown
    into total minutes (rounded down - a sub-minute remainder still counts
    as "0 minutes left", the most urgent case, not "unparseable"). Returns
    None if unparseable - callers should treat that as "unknown, don't
    trust it" rather than assuming it's safe.

    Real live bug: confirmed live values include bare "46s" with no d/h/m
    unit at all - with no seconds capture, that returned None and got
    thrown out as unparseable, silently dropping every auction in its
    final minute. That's exactly the down-to-the-wire case the closing-
    soon filter exists to catch; "1m46s" survived only because the minutes
    regex still found an "m" to match."""
    if not remaining_str:
        return None
    days_match = re.search(r"(\d+)\s*d", remaining_str)
    hours_match = re.search(r"(\d+)\s*h", remaining_str)
    minutes_match = re.search(r"(\d+)\s*m", remaining_str)
    seconds_match = re.search(r"(\d+)\s*s", remaining_str)
    if not (days_match or hours_match or minutes_match or seconds_match):
        return None
    days = int(days_match.group(1)) if days_match else 0
    hours = int(hours_match.group(1)) if hours_match else 0
    minutes = int(minutes_match.group(1)) if minutes_match else 0
    return days * 24 * 60 + hours * 60 + minutes


def _is_golf_search(saved_search):
    """True for the golf-equipment saved searches (id prefix or eBay category)."""
    sid = str((saved_search or {}).get("id") or "")
    return sid.startswith("golf") or str((saved_search or {}).get("category_id") or "") == "115280"


def _parse_shopgoodwill_shipping_total(payload):
    """Extract "Total Shipping and Handling" dollars from a calculator reply.

    The endpoint returns a JSON *string* of HTML, e.g.
    ``<b>Total Shipping and Handling: \u00a419.43</b>`` (the currency sign is
    rendered as a generic \u00a4). Anything unparseable or implausible is None so
    the caller falls back to the measured assumption rather than trusting junk.
    """
    if not isinstance(payload, str):
        return None
    match = _SHOPGOODWILL_SHIPPING_TOTAL_RE.search(payload)
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0 or value > 500:
        return None
    return round(value, 2)


def _shopgoodwill_calculated_shipping(item_id, proxy_url):
    """Real shipping+handling ShopGoodwill quotes to the owner's ZIP, or None.

    Fails open to None on any problem (no scrapling, breaker open, HTTP error,
    unparseable body); the caller then uses the measured golf assumption.
    Negative results are cached too so one bad item is not retried per query.
    """
    key = str(item_id)
    if key in _SHOPGOODWILL_SHIPPING_CACHE:
        return _SHOPGOODWILL_SHIPPING_CACHE[key]
    value = None
    try:
        from scrapling.fetchers import Fetcher
        if shopgoodwill_circuit_breaker_allows_calls():
            _pace("shopgoodwill")
            resp = Fetcher.post(
                SHOPGOODWILL_SHIPPING_CALC_URL,
                json={
                    "itemId": int(item_id), "country": "US",
                    "zipCode": SHOPGOODWILL_SHIP_TO_ZIP, "province": "",
                    "quantity": 1, "clientIP": "",
                },
                headers=SHOPGOODWILL_HEADERS,
                timeout=HTTP_TIMEOUT,
                proxy=os.environ.get("SHOPGOODWILL_PROXY_URL") or proxy_url,
            )
            if resp.status == 200:
                value = _parse_shopgoodwill_shipping_total(resp.json())
    except Exception as exc:
        logger.info("shopgoodwill shipping quote unavailable for %s: %s", item_id, exc)
    _SHOPGOODWILL_SHIPPING_CACHE[key] = value
    return value


@adapter("shopgoodwill")
def search_shopgoodwill(saved_search):
    payload = {
        "isSize": False, "isWeddingCatagory": "false", "isMultipleCategoryIds": False,
        "isFromHeaderMenuTab": False, "layout": "grid", "isFromHomePage": False,
        "searchText": split_query_exclusions(saved_search["query"])[0],
        "selectedGroup": "Keyword",
        "selectedCategoryIds": "", "selectedSellerIds": "",
        "lowPrice": "0", "highPrice": "999999",
        "searchBuyNowOnly": "", "searchPickupOnly": "false", "searchNoPickupOnly": "false",
        "searchOneCentShippingOnly": "false", "searchDescriptions": "false",
        "searchClosedAuctions": "false", "closedAuctionEndingDate": "1/1/2000",
        "closedAuctionDaysBack": "0", "searchCanadaShipping": "false",
        "searchInternationalShippingOnly": "false",
        # sortDescending was "true" - confirmed live this sorts by
        # remainingTime DESCENDING (ending latest first: 6-7 days out),
        # which is the exact opposite of useful against a 60-minute
        # closing-soon filter. "false" sorts ending-SOONEST first
        # (confirmed live: 46s, 1m46s, 2m46s remaining) - what
        # SHOPGOODWILL_CLOSING_SOON_MINUTES actually needs to find
        # anything. This is almost certainly why ShopGoodwill has been
        # pulling ~4 listings/run against thousands from every other
        # platform - it was showing this filter its least relevant page,
        # every single call.
        "sortColumn": "1", "page": "1", "pageSize": "40", "sortDescending": "false",
        "savedSearchId": 0, "useBuyerPrefs": "true", "searchUSOnlyShipping": "true",
        "categoryLevelNo": "1", "categoryLevel": 1, "categoryId": 0, "partNumber": "",
    }
    if not shopgoodwill_circuit_breaker_allows_calls():
        return [], None
    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        logger.warning("shopgoodwill skipped: scrapling is not installed")
        return [], None
    proxy_url = os.environ.get("SHOPGOODWILL_PROXY_URL")
    resp = None
    for attempt in range(2):
        _pace("shopgoodwill")
        # Another worker may have opened the process-wide breaker while this
        # one waited for pacing. Recheck immediately before touching the site.
        if not shopgoodwill_circuit_breaker_allows_calls():
            return [], None
        attempt_started = time.monotonic()
        try:
            resp = Fetcher.post(
                SHOPGOODWILL_URL,
                json=payload,
                headers=SHOPGOODWILL_HEADERS,
                timeout=HTTP_TIMEOUT,
                proxy=proxy_url,
            )
        except Exception as exc:
            elapsed = time.monotonic() - attempt_started
            # Real live evidence (GH Actions run 34167727565): "curl: (28)
            # Operation timed out after 8002 milliseconds" - a plain
            # connection-level timeout, not a 403/429 block. Every other
            # failure mode in this loop gets one retry before giving up;
            # this one used to return immediately on attempt 0, wasting the
            # loop's own retry and losing the whole query to one transient
            # timeout. One retry, same as the 403/429 path, before giving up.
            if attempt == 0:
                logger.warning(
                    "shopgoodwill request failed on attempt %s/2 after %.2fs "
                    "(proxy configured: %s): %s; retrying once after 2s",
                    attempt + 1,
                    elapsed,
                    "yes" if proxy_url else "no",
                    exc,
                )
                time.sleep(2)
                continue
            logger.warning(
                "shopgoodwill request failed on attempt %s/2 after %.2fs "
                "(proxy configured: %s): %s",
                attempt + 1,
                elapsed,
                "yes" if proxy_url else "no",
                exc,
            )
            return [], None
        status = resp.status
        if status not in (403, 429):
            break
        multiplier = _register_rate_limit("shopgoodwill") if status == 429 else None
        if attempt == 0:
            delay = _retry_after_seconds(getattr(resp, "headers", None))
            delay = 2 if delay is None else min(delay, SHOPGOODWILL_BACKOFF_MAX_MINUTES * 60)
            logger.warning(
                "shopgoodwill transient HTTP %s block on attempt %s/2 after %.2fs "
                "(proxy configured: %s); retrying once after %ss%s",
                status,
                attempt + 1,
                time.monotonic() - attempt_started,
                "yes" if proxy_url else "no",
                delay,
                f" and pacing {multiplier}x slower" if multiplier else "",
            )
            time.sleep(delay)
            continue
        _trip_shopgoodwill_circuit_breaker(status)
        return [], None
    if resp.status != 200:
        logger.warning("shopgoodwill request failed with HTTP %s; blocked/failed, not zero results", resp.status)
        return [], None
    _clear_shopgoodwill_circuit_breaker_if_tripped()
    try:
        body = resp.json()
    except Exception:
        logger.warning("shopgoodwill returned HTTP 200 with a non-JSON body; failed, not zero results")
        return [], None
    _register_backoff_success("shopgoodwill")
    results = _dget(_dget(body, "searchResults"), "items") or []
    listings = []
    skipped_too_early = 0
    golf_search = _is_golf_search(saved_search)
    ship_lookups_left = SHOPGOODWILL_SHIPPING_LOOKUPS_PER_SEARCH if golf_search else 0
    for item in results:
        item_id = item.get("itemId")
        # currentPrice is a LIVE AUCTION BID, not a buyable price - it climbs
        # until close, so alerting on it early is alerting on a number that
        # won't hold. Live user report: got an alert for a ShopGoodwill item
        # that was still bidding, nowhere near a price they could actually
        # buy at. Only surface items close enough to closing that the
        # current bid is close to being the FINAL price - same logic a
        # human sniper uses (watch it, don't bid until the last hour).
        remaining_minutes = _parse_shopgoodwill_remaining(item.get("remainingTime"))
        # _to_float, not a raw `or 0` - every other numeric field from this
        # response is routed through it before comparison (this request's
        # own payload is all-strings, e.g. "pageSize": "40", so a stringly-
        # typed "numBids" in the response is plausible). A raw string
        # compared with `> 0` raises TypeError, which propagates out of
        # this function uncaught and gets caught by _fetch_marketplace's
        # blanket except - silently discarding EVERY ShopGoodwill result
        # for the whole search, not just this one item.
        num_bids = _to_float(item.get("numBids")) or 0
        threshold = SHOPGOODWILL_CONTESTED_CLOSING_SOON_MINUTES if num_bids > 0 else SHOPGOODWILL_CLOSING_SOON_MINUTES
        if remaining_minutes is None or remaining_minutes > threshold:
            skipped_too_early += 1
            continue
        shipping_cost = SHOPGOODWILL_ASSUMED_SHIPPING
        if golf_search:
            shipping_cost = SHOPGOODWILL_GOLF_ASSUMED_SHIPPING
            if ship_lookups_left > 0:
                ship_lookups_left -= 1
                quoted = _shopgoodwill_calculated_shipping(item_id, proxy_url)
                if quoted is not None:
                    shipping_cost = quoted
        listings.append(
            make_listing(
                "shopgoodwill",
                item_id,
                item.get("title"),
                item.get("currentPrice"),
                f"https://shopgoodwill.com/item/{item_id}",
                image_url=item.get("imageURL") or item.get("imageUrlString"),
                # ShopGoodwill's own shippingPrice/handlingPrice fields are
                # frequently $0 or near-$0 placeholders that don't reflect
                # real cost - confirmed unreliable by direct user
                # instruction. Always assume a flat real-world estimate
                # instead of trusting what the API reports.
                shipping=shipping_cost,
                seller=item.get("sellerName") or item.get("sellerId"),
                description=item.get("description"),
            )
        )
        # Record the live bid count so alerts (and later analysis) can see how
        # contested the auction is. Display/logging only: deliberately NOT
        # auction_minutes_remaining, which doubles as an AI-priority sort key.
        if listings and listings[-1]:
            listings[-1]["bid_count"] = int(num_bids)
    if skipped_too_early:
        logger.info(
            "shopgoodwill: skipped %s auction(s) too far from closing "
            "(>%s min uncontested, >%s min with bids already on it)",
            skipped_too_early, SHOPGOODWILL_CLOSING_SOON_MINUTES, SHOPGOODWILL_CONTESTED_CLOSING_SOON_MINUTES,
        )
    item_count = _dget(_dget(body, "searchResults"), "itemCount")
    if item_count == 0:
        logger.info("shopgoodwill: genuine zero-result response for query %r", saved_search["query"])
    else:
        logger.info("shopgoodwill: HTTP 200 returned %s total result(s), %s on this page", item_count, len(results))
    return [x for x in listings if x], item_count


# ---------------------------------------------------------------------------
# VINTED - needs an anonymous session cookie (no account) obtained by first
# requesting the homepage; the API 401s without it. That is ordinary session
# handling, not an auth bypass.
# ---------------------------------------------------------------------------

# Checked live 2026-09-07: 116 current US catalog items exposed no shipping,
# delivery, postage, or carrier price anywhere in their item dicts. Vinted's
# Help Center says the exact rate depends on parcel size, buyer/seller location,
# and the provider chosen at checkout, so search_vinted() cannot read it from
# the response it already has. The broad US free-shipping subsidy changed on
# 2026-08-27 to $0.99 for the normal paid option across package sizes, while
# some provider/listing/first-order options remain free (current US buyer and
# seller reports, consistent with a live item page showing "from $0.00"). Use
# the current paid-option price as a conservative flat estimate, ON TOP of the
# real buyer-protection service fee below; the former $5.99 midpoint was stale.
# Owner (11-02): the $0.99 rate is a promo, not a given (heavier categories
# use seller-set shipping, and the promo can end), so budget $4.99.
# Owner 11-11: on discounted-shipping listings Vinted hides the price from
# logged-out pages. The 7 hidden prices checked signed in were $0-$3.99
# (1.99, 3.99, 2.99, 2.99, 0, 3.99, 2.99), so $3.99 stays at the top of them.
VINTED_ASSUMED_SHIPPING = 3.99
VINTED_RATE_LIMIT_STATE_PATH = Path(__file__).resolve().with_name("vinted_rate_limit_state.json")
VINTED_BACKOFF_INITIAL_MINUTES = 30
VINTED_BACKOFF_MAX_MINUTES = 120
VINTED_WEB_URL = "https://www.vinted.com"
# Vinted retired /api/v2/catalog/items in September 2026. The replacement
# web catalogue service uses the anonymous homepage access token and anon id
# issued by the existing bootstrap; no account or login is involved.
VINTED_CATALOG_URL = "https://api.vinted.com/svc-catalogue/items"
# Both are issued by a healthy anonymous homepage bootstrap and are required
# for catalog calls.  A Cloudflare cookie alone can also be present on a
# challenge page, so it is deliberately not enough to accept a session.
VINTED_REQUIRED_ANONYMOUS_COOKIES = frozenset({"anon_id", "access_token_web"})

_vinted_thread_state = threading.local()
_vinted_bootstrap_lock = threading.Lock()
_vinted_state_lock = threading.Lock()


def _read_vinted_rate_limit_state():
    with _vinted_state_lock:
        if not VINTED_RATE_LIMIT_STATE_PATH.exists():
            return {}
        try:
            with VINTED_RATE_LIMIT_STATE_PATH.open("r", encoding="utf-8") as f:
                state = json.load(f)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            logger.warning("Ignoring invalid Vinted rate-limit state: %s", exc)
            return {}
    if not isinstance(state, dict):
        logger.warning("Vinted rate-limit state is %s, not an object - ignoring", type(state).__name__)
        return {}
    return state


def _write_vinted_rate_limit_state(state):
    with _vinted_state_lock:
        try:
            with VINTED_RATE_LIMIT_STATE_PATH.open("w", encoding="utf-8") as f:
                json.dump(state, f)
                f.write("\n")
        except OSError as exc:
            logger.warning("Failed to write Vinted rate-limit state: %s", exc)


def vinted_circuit_breaker_allows_calls():
    state = _read_vinted_rate_limit_state()
    now_ts = time.time()
    blocked_until = state.get("blocked_until_ts", 0)
    if not isinstance(blocked_until, (int, float)) or blocked_until != blocked_until:
        blocked_until = 0
    if blocked_until > now_ts + VINTED_BACKOFF_MAX_MINUTES * 60:
        logger.warning("Vinted circuit breaker has an impossible future timestamp - clearing it")
        _write_vinted_rate_limit_state({"blocked_until_ts": 0, "consecutive_block_streak": 0})
        return True
    if now_ts < blocked_until:
        logger.info(
            "Vinted circuit breaker: cooldown active for ~%s more min (streak %s); blocked, not zero results",
            round((blocked_until - now_ts) / 60), state.get("consecutive_block_streak", 0),
        )
        return False
    return True


# A single query failing its own built-in one-retry (two 429s back to back)
# is normal load-shedding noise - every "healthy" run already sees 5-12 429s
# across ~90+ searches on 8 concurrent workers. Tripping the whole-lane
# breaker on that one query blanked the entire run (confirmed live: one
# streak-1 trip produced six straight 0-listing runs). Require several
# DISTINCT queries to fail in a row before treating it as a real block.
VINTED_TRIP_THRESHOLD = 5
_vinted_failure_lock = threading.Lock()
_vinted_consecutive_query_failures = 0


def _note_vinted_query_success():
    global _vinted_consecutive_query_failures
    with _vinted_failure_lock:
        _vinted_consecutive_query_failures = 0
    _clear_vinted_circuit_breaker_if_tripped()


def _note_vinted_query_failure(status):
    global _vinted_consecutive_query_failures
    with _vinted_failure_lock:
        _vinted_consecutive_query_failures += 1
        count = _vinted_consecutive_query_failures
    if count >= VINTED_TRIP_THRESHOLD:
        _trip_vinted_circuit_breaker(status)
    else:
        logger.info(
            "vinted query failed (HTTP %s) after retry - %s/%s consecutive before tripping breaker",
            status, count, VINTED_TRIP_THRESHOLD,
        )


def _trip_vinted_circuit_breaker(status):
    state = _read_vinted_rate_limit_state()
    streak = state.get("consecutive_block_streak", 0)
    if not isinstance(streak, int) or streak < 0:
        streak = 0
    streak += 1
    minutes = min(VINTED_BACKOFF_INITIAL_MINUTES * (2 ** (streak - 1)), VINTED_BACKOFF_MAX_MINUTES)
    _write_vinted_rate_limit_state({
        "blocked_until_ts": time.time() + minutes * 60,
        "consecutive_block_streak": streak,
        "last_status": status,
    })
    logger.warning(
        "Vinted circuit breaker: persistent HTTP %s after retry (streak %s), backing off %s min",
        status, streak, minutes,
    )


def _clear_vinted_circuit_breaker_if_tripped():
    state = _read_vinted_rate_limit_state()
    if state.get("consecutive_block_streak"):
        logger.info("Vinted circuit breaker: request succeeded, clearing prior block streak")
        _write_vinted_rate_limit_state({"blocked_until_ts": 0, "consecutive_block_streak": 0})


def _discard_vinted_session(session):
    if getattr(_vinted_thread_state, "session", None) is session:
        _vinted_thread_state.session = None
        _vinted_thread_state.catalog_headers = None
        manager = getattr(_vinted_thread_state, "session_manager", None)
        _vinted_thread_state.session_manager = None
        if manager is not None:
            try:
                manager.__exit__(None, None, None)
            except Exception:
                pass


def _get_vinted_session():
    # FetcherSession uses curl_cffi's browser TLS fingerprint and retains the
    # homepage cookies for catalog calls.  The caller runs eight marketplace
    # workers concurrently, so each worker owns and reuses only its own
    # session; the lock merely avoids an eight-request homepage bootstrap
    # burst at process start.
    session = getattr(_vinted_thread_state, "session", None)
    if session is not None:
        return session
    with _vinted_bootstrap_lock:
        session = getattr(_vinted_thread_state, "session", None)
        if session is not None:
            return session
        try:
            from scrapling.fetchers import FetcherSession
        except ImportError:
            logger.warning("vinted skipped: scrapling is not installed")
            return None
        manager = FetcherSession(timeout=HTTP_TIMEOUT, retries=1)
        session = None
        try:
            session = manager.__enter__()
            _vinted_thread_state.session = session
            _vinted_thread_state.session_manager = manager
            resp = session.get(f"{VINTED_WEB_URL}/", timeout=HTTP_TIMEOUT)
        except Exception as exc:
            logger.warning("vinted session bootstrap failed: %s", exc)
            if session is not None:
                _discard_vinted_session(session)
            return None
        if not 200 <= resp.status < 300:
            logger.warning("vinted session bootstrap failed with HTTP %s", resp.status)
            _vinted_thread_state.bootstrap_status = resp.status
            _discard_vinted_session(session)
            return None
        cookie_names = set(getattr(resp, "cookies", {}) or {})
        missing = VINTED_REQUIRED_ANONYMOUS_COOKIES - cookie_names
        if missing:
            logger.warning(
                "vinted session bootstrap returned no usable anonymous session cookies (missing %s)",
                ", ".join(sorted(missing)),
            )
            _discard_vinted_session(session)
            return None
        _vinted_thread_state.catalog_headers = {
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Platform": "web",
            "x-next-app": "marketplace-web",
            "Origin": VINTED_WEB_URL,
            "Referer": f"{VINTED_WEB_URL}/",
            "Locale": "en-US",
            "X-Anon-Id": str(resp.cookies.get("anon_id")),
            "Authorization": f"Bearer {resp.cookies.get('access_token_web')}",
        }
        return session


def _take_vinted_bootstrap_status():
    """HTTP status that refused this thread's last session bootstrap, once; else 0."""
    status = getattr(_vinted_thread_state, "bootstrap_status", 0)
    _vinted_thread_state.bootstrap_status = 0
    return status


def _vinted_catalog_headers():
    # The small fallback preserves compatibility for injected sessions in
    # tests/extensions. A production bootstrap always installs the complete
    # anonymous web-catalogue header set above.
    return getattr(_vinted_thread_state, "catalog_headers", None) or {
        "Accept": "application/json"
    }


def _get_vinted_catalog_page(session, params):
    """Fetch one catalog page, returning ``(body, live_session)``.

    A 429 is retried once after Vinted's Retry-After (or a short fallback),
    then persisted into the cross-run 30/60/120-minute circuit breaker.  A
    challenged/403 session is discarded and bootstrapped once from scratch.
    """
    for attempt in range(2):
        if not vinted_circuit_breaker_allows_calls():
            return None, session
        _pace("vinted")
        # Another worker may have tripped the process-wide breaker while this
        # one was sleeping in _pace().
        if not vinted_circuit_breaker_allows_calls():
            return None, session
        try:
            resp = session.get(
                VINTED_CATALOG_URL,
                params=params,
                headers=_vinted_catalog_headers(),
                timeout=HTTP_TIMEOUT,
            )
        except Exception as exc:
            logger.warning("vinted request failed: %s", exc)
            return None, session
        status = resp.status
        if status not in (401, 403, 429):
            if not 200 <= status < 300:
                logger.warning("vinted returned HTTP %s", status)
                return None, session
            try:
                body = resp.json()
            except ValueError:
                logger.warning("vinted returned non-JSON body")
                return None, session
            _note_vinted_query_success()
            _register_backoff_success("vinted")
            return body, session

        multiplier = _register_rate_limit("vinted") if status == 429 else None
        if status in (401, 403):
            _discard_vinted_session(session)
        if attempt == 0:
            delay = _retry_after_seconds(getattr(resp, "headers", None))
            delay = 2 if delay is None else min(delay, VINTED_BACKOFF_MAX_MINUTES * 60)
            logger.warning(
                "vinted transient HTTP %s block; retrying once after %ss%s",
                status, delay, f" and pacing {multiplier}x slower" if multiplier else "",
            )
            time.sleep(delay)
            if status in (401, 403):
                session = _get_vinted_session()
                if session is None:
                    return None, None
            continue
        _note_vinted_query_failure(status)
        return None, session
    return None, session


def _vinted_item_creation_date(item):
    """Return the earliest trustworthy item-photo upload time as UTC ISO.

    Older catalog rows did not expose a top-level created_at value, but their
    photo objects carried high_resolution.timestamp. The current public
    svc-catalogue shape may omit that timestamp, so missing/malformed data
    fails open and the fast lane falls back to Vinted's monotonic numeric id.
    """
    timestamps = []
    photos = item.get("photos") if isinstance(item, dict) else None
    if not isinstance(photos, list):
        photos = []
    main_photo = item.get("photo") if isinstance(item, dict) else None
    if isinstance(main_photo, dict):
        photos = [main_photo, *photos]
    for photo in photos:
        timestamp = _to_float(_dget(_dget(photo, "high_resolution"), "timestamp"))
        if timestamp is not None:
            timestamps.append(timestamp)
    if not timestamps:
        return None
    try:
        created = datetime.fromtimestamp(min(timestamps), timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    return created.isoformat().replace("+00:00", "Z")


# W1221: one shop titles its pieces "Ralph-lauren-purple-label Men's ...", so the
# "purple label" phrase never matched and the row was dropped unjudged.
_HYPHEN_HOUSE_RE = re.compile(r"\b(purple)-(?=label\b)", re.IGNORECASE)


def _vinted_item_to_listing(item):
    # The search response carries a full "photos" gallery array, not
    # just the single cover "photo" - confirmed live (4 real photos on
    # a sample item). Missed entirely until now: the AI damage check
    # was only ever seeing one angle per Vinted listing, which is
    # exactly how a real hole/damage on a different angle got past it.
    all_photos = item.get("photos") or []
    def photo_url(photo):
        if not isinstance(photo, dict):
            return None
        return photo.get("url") or photo.get("full_size_url")

    extra_images = [
        photo_url(photo)
        for photo in all_photos
        if photo_url(photo) and not photo.get("is_main")
    ]
    # The exact shipping cost is absent from the catalog item and resolved
    # later from buyer/seller location and provider. "total_item_price" IS
    # present and real (confirmed live): it is price + Vinted's mandatory
    # buyer-protection service fee. Add the current US flat shipping estimate
    # to that real fee so downstream landed-price math includes both costs.
    item_price = _to_float(_dget(_dget(item, "price"), "amount")) or 0.0
    total_price = _to_float(_dget(_dget(item, "total_item_price"), "amount"))
    service_fee = (total_price - item_price) if total_price is not None else 0.0
    item_box = item.get("item_box") if isinstance(item.get("item_box"), dict) else {}
    accessibility = str(item_box.get("accessibility_label") or "")
    size_match = re.search(r"(?:^|,\s*)Size:\s*([^,]+)", accessibility, re.IGNORECASE)
    condition_match = re.search(
        r"(?:^|,\s*)Condition:\s*([^,]+)", accessibility, re.IGNORECASE
    )
    size = item.get("size_title") or (size_match.group(1).strip() if size_match else None)
    condition = item.get("status") or (
        condition_match.group(1).strip() if condition_match else None
    )
    return make_listing(
        "vinted",
        item.get("id"),
        _HYPHEN_HOUSE_RE.sub(r"\1 ", _fold_accents(item.get("title")) or ""),
        _dget(_dget(item, "price"), "amount"),
        (
            f"{VINTED_WEB_URL}{item.get('url')}"
            if str(item.get("url") or "").startswith("/")
            else item.get("url")
        ),
        image_url=photo_url(_dget(item, "photo")),
        extra_images=extra_images,
        seller_title=item.get("seller_title"),
        size=size,
        condition=condition,
        seller=_dget(_dget(item, "user"), "login"),
        shipping=service_fee + VINTED_ASSUMED_SHIPPING,
        item_creation_date=_vinted_item_creation_date(item),
    )


@adapter("vinted")
def search_vinted(saved_search):
    if not vinted_circuit_breaker_allows_calls():
        return [], None
    session = _get_vinted_session()
    if session is None:
        return [], None
    query_text = split_query_exclusions(saved_search["query"])[0]
    listings = []
    # Confirmed live: Vinted's real per-page cap is 96 (100 gets silently
    # clamped down to 96). Two pages = ~192 results per search for one
    # extra HTTP call. User observation: Vinted sellers are systematically
    # underinformed/underpriced compared to the other platforms, worth
    # hounding harder specifically here - this is that "harder".
    for page in (1, 2):
        body, session = _get_vinted_catalog_page(
            session,
            {
                "search_text": query_text,
                "order": "newest_first",
                "per_page": 96,
                "page": page,
            },
        )
        if body is None:
            # Failed is not the same as an empty/short page.  Keep any page
            # already completed, but do not use the failure as pagination
            # evidence or report a genuine zero.
            return [x for x in listings if x], None
        items = body.get("items") if isinstance(body, dict) else None
        if not isinstance(items, list):
            logger.warning("vinted catalog response missing a valid items collection; failed, not zero results")
            return [x for x in listings if x], None
        listings.extend(_vinted_item_to_listing(item) for item in items)
        if len(items) < 96:
            # A short page means there's nothing left - don't waste a call
            # confirming an empty page 2 exists.
            break
    return [x for x in listings if x], None


def adapter_circuit_breaker_allows_calls(platform):
    """Whether a scheduler should start another logical adapter call.

    Vinted and ShopGoodwill already enforce their persistent breakers inside
    their adapters.  Exposing the same guard to the scheduler prevents a live
    cooldown from being miscounted as dozens of completed zero-result HTTP
    searches when workers rapidly drain that platform's private queue.
    """
    if platform == "vinted":
        return vinted_circuit_breaker_allows_calls()
    if platform == "shopgoodwill":
        return shopgoodwill_circuit_breaker_allows_calls()
    if platform in {"offerup", "craigslist"}:
        return local_marketplace_circuit_breaker_allows_calls(platform)
    return True


# ---------------------------------------------------------------------------
# OfferUp / Craigslist / Depop - public web adapters via scrapling's Fetcher.
#
# OfferUp now uses the site's own public GraphQL modular feed; the prior
# <script id="__NEXT_DATA__"> parser is retained as a zero-extra-request
# fallback only. Craigslist uses its public positional search JSON. Depop's
# listing data remains embedded in a Next.js App Router RSC flight stream (repeated
# self.__next_f.push([1,"<escaped string>"]) calls carrying a dehydrated React
# Query cache). Both are fetched with scrapling's plain-HTTP Fetcher
# (TLS-fingerprint spoofing, no browser), then parsed here. Same listing
# shape, same never-raise contract as every other adapter.
# ---------------------------------------------------------------------------

_OFFERUP_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL
)
_FLIGHT_PUSH_RE = re.compile(
    r'self\.__next_f\.push\(\[1,"((?:\\.|[^"\\])*)"\]\)', re.DOTALL
)
OFFERUP_PLACEHOLDER_MAX_PRICE = 1.50
# Not a real price - make_listing() requires price > 0, so a genuine $0/
# free-listing OfferUp card needs a non-authoritative stand-in to survive
# construction. It only ever reaches score_listing() tagged
# offerup_placeholder_price=True, which hard-fails it unless detail-page
# reconciliation finds a real ask in the description.
_OFFERUP_ZERO_PRICE_PLACEHOLDER = 0.01
_OFFERUP_CONTEXTUAL_PRICE_PATTERNS = (
    re.compile(
        r"\b(?:asking(?:\s+price)?|price(?:d)?(?:\s+at)?|listed(?:\s+at)?|"
        r"bin|buy\s+it\s+now)\s*(?:is|:|at|for)?\s*\$\s*"
        r"([\d,]+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\$\s*([\d,]+(?:\.\d{1,2})?)\s*(?:obo|or\s+best\s+offer)\b",
        re.IGNORECASE,
    ),
)
_OFFERUP_ANY_DOLLAR_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")


def offerup_text_asking_price(text):
    """Extract the seller's asking price from OfferUp free text."""
    text = text or ""
    contextual = []
    for pattern in _OFFERUP_CONTEXTUAL_PRICE_PATTERNS:
        contextual.extend(pattern.finditer(text))
    matches = contextual or list(_OFFERUP_ANY_DOLLAR_PRICE_RE.finditer(text))
    if not matches:
        return None
    match = max(matches, key=lambda candidate: candidate.start())
    return _to_float(match.group(1))


def reconcile_offerup_placeholder_price(listing):
    """Prefer a real description ask over a nominal OfferUp card price."""
    if not listing or listing.get("platform") != "offerup":
        return listing
    price = _to_float((listing.get("price") or {}).get("value"))
    if price is None or price > OFFERUP_PLACEHOLDER_MAX_PRICE:
        return listing
    listing["offerup_search_price"] = price
    asking_price = offerup_text_asking_price(listing.get("description"))
    if asking_price is not None and asking_price > OFFERUP_PLACEHOLDER_MAX_PRICE:
        listing["price"]["value"] = asking_price
        listing["offerup_price_from_description"] = True
        listing.pop("offerup_placeholder_price", None)
    else:
        listing["offerup_placeholder_price"] = True
    return listing


class _OfferUpDescriptionMetaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.description = None

    def handle_starttag(self, tag, attrs):
        if tag.lower() != "meta" or self.description is not None:
            return
        values = {str(key).lower(): value for key, value in attrs if key}
        meta_name = str(values.get("property") or values.get("name") or "").lower()
        if meta_name == "og:description" and values.get("content"):
            self.description = values["content"]


def fetch_offerup_listing_description(item_url):
    """Fetch one public OfferUp detail page and return its og description."""
    page = _fetch_page("offerup", item_url)
    if not page:
        return None
    parser = _OfferUpDescriptionMetaParser()
    try:
        parser.feed(page)
    except Exception as exc:
        logger.info("Could not parse OfferUp description for %s: %s", item_url, exc)
        return None
    description = re.sub(r"\s+", " ", parser.description or "").strip()
    return description or None


_FETCH_PAGE_NOT_STARTED = object()


def _fetch_page(
    platform,
    url,
    timeout=15,
    *,
    deadline=None,
    on_request_started=None,
):
    """Fetch an HTML page via Scrapling's TLS-spoofing Fetcher, or None.

    ``deadline`` is used by sequential batch adapters.  Pacing can itself
    sleep for several seconds under adaptive backoff, so calculate the real
    request timeout only after pacing and decline to dispatch if the budget
    expired meanwhile.  ``on_request_started`` lets batch health telemetry
    count a request at that exact boundary rather than before the sleep.  It
    may return ``False`` to veto dispatch if the shared deadline expired
    while acquiring its progress lock.
    """
    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        logger.warning("%s skipped: scrapling is not installed", platform)
        return _FETCH_PAGE_NOT_STARTED if deadline is not None else None
    _pace(platform)
    if deadline is not None:
        bounded_timeout = _batch_request_timeout(deadline)
        if bounded_timeout is None:
            return _FETCH_PAGE_NOT_STARTED
        timeout = min(timeout, bounded_timeout)
    try:
        if on_request_started is not None and on_request_started() is False:
            return _FETCH_PAGE_NOT_STARTED
        resp = Fetcher.get(url, timeout=timeout)
    except Exception as exc:
        logger.warning("%s request failed: %s", platform, exc)
        return None
    if resp.status == 429:
        multiplier = _register_rate_limit(platform)
        logger.warning(
            "%s rate limited (429) - backing off, next calls to this platform "
            "paced %sx slower for the rest of this run",
            platform, multiplier,
        )
        return None
    if resp.status != 200:
        logger.warning("%s returned HTTP %s", platform, resp.status)
        return None
    body = resp.body
    if isinstance(body, bytes):
        body = body.decode(resp.encoding or "utf-8", errors="replace")
    _register_backoff_success(platform)
    return body


# --- OfferUp ----------------------------------------------------------------

OFFERUP_GRAPHQL_URL = "https://offerup.com/api/graphql"
OFFERUP_GRAPHQL_QUERY = """query GetModularFeed($searchParams: [SearchParam]) {
  modularFeed(params: $searchParams) {
    looseTiles {
      __typename
      ... on ModularFeedTileListing {
        listing {
          listingId
          title
          price
          locationName
          flags
          isFirmPrice
          conditionText
          image { url }
        }
      }
    }
    pageCursor
  }
}"""
OFFERUP_GRAPHQL_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://offerup.com",
}


def _fetch_offerup_graphql(
    platform,
    query,
    timeout=15,
    *,
    deadline=None,
    on_request_started=None,
):
    """Fetch one complete OfferUp modular feed inside the shared deadline."""
    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        logger.warning("offerup skipped: scrapling is not installed")
        return _FETCH_PAGE_NOT_STARTED if deadline is not None else None
    if not local_marketplace_circuit_breaker_allows_calls("offerup"):
        return _FETCH_PAGE_NOT_STARTED if deadline is not None else None
    _pace("offerup")
    if deadline is not None:
        bounded_timeout = _batch_request_timeout(deadline)
        if bounded_timeout is None:
            return _FETCH_PAGE_NOT_STARTED
        timeout = min(timeout, bounded_timeout)
    payload = {
        "operationName": "GetModularFeed",
        "variables": {
            "searchParams": [
                {"key": "q", "value": query},
                {"key": "lat", "value": f"{LOCAL_SEARCH_LAT:g}"},
                {"key": "lon", "value": f"{LOCAL_SEARCH_LON:g}"},
                {"key": "limit", "value": "50"},
                {"key": "platform", "value": "web"},
                # Confirmed live: radius=5 reduced the feed from 49 to 37
                # Columbia-area rows. `sort=newest` changed order but the
                # response exposes no timestamp to prove that semantic, so it
                # is deliberately omitted rather than guessed.
                {"key": "radius", "value": f"{LOCAL_PICKUP_MAX_MILES:g}"},
            ]
        },
        "query": OFFERUP_GRAPHQL_QUERY,
    }
    try:
        if on_request_started is not None and on_request_started() is False:
            return _FETCH_PAGE_NOT_STARTED
        response = Fetcher.post(
            OFFERUP_GRAPHQL_URL,
            json=payload,
            headers=OFFERUP_GRAPHQL_HEADERS,
            timeout=timeout,
            # Direct: the shared ShopGoodwill proxy timed out in production
            # (2026-10-15) and both sites answer plain requests.
        )
    except Exception as exc:
        logger.warning("offerup request failed: %s", exc)
        return None
    if response.status in (403, 429):
        if response.status == 429:
            _register_rate_limit("offerup")
        _trip_local_marketplace_circuit_breaker("offerup", response.status)
        return None
    if response.status != 200:
        logger.warning("offerup returned HTTP %s", response.status)
        return None
    try:
        body = response.json()
    except Exception:
        # Cheap legacy fallback only: if a proxy ever hands back the search
        # HTML with a 200, parse that body without issuing a second request.
        body = response.body
        if isinstance(body, bytes):
            body = body.decode(response.encoding or "utf-8", errors="replace")
    _clear_local_marketplace_circuit_breaker("offerup")
    _register_backoff_success("offerup")
    return body


def _offerup_graphql_listings(payload):
    """LOCAL_PICKUP listing dicts from GraphQL, with cheap SSR fallback."""
    if isinstance(payload, str):
        return [
            listing
            for listing in _offerup_listings(payload)
            if "LOCAL_PICKUP" in (listing.get("flags") or [])
        ]
    if not isinstance(payload, dict):
        logger.warning("offerup: GraphQL response is not an object")
        return []
    if payload.get("errors"):
        logger.warning("offerup: GraphQL returned errors")
        return []
    tiles = _dig(payload, "data.modularFeed.looseTiles")
    if not isinstance(tiles, list):
        logger.warning("offerup: data.modularFeed.looseTiles missing")
        return []
    return [
        tile["listing"]
        for tile in tiles
        if isinstance(tile, dict)
        and tile.get("__typename") == "ModularFeedTileListing"
        and isinstance(tile.get("listing"), dict)
        and "LOCAL_PICKUP" in (tile["listing"].get("flags") or [])
    ]

def _offerup_listings(html):
    """OfferUp listing dicts from the page's __NEXT_DATA__ blob. [] on failure."""
    m = _OFFERUP_NEXT_DATA_RE.search(html)
    if not m:
        logger.warning("offerup: __NEXT_DATA__ tag not found")
        return []
    try:
        data = json.loads(m.group(1))
    except ValueError:
        logger.warning("offerup: __NEXT_DATA__ JSON parse failed")
        return []
    tiles = _dig(data, "props.pageProps.searchFeedResponse.looseTiles")
    if tiles is None:
        logger.warning("offerup: searchFeedResponse.looseTiles missing")
        return []
    return [
        tile["listing"] for tile in tiles
        if isinstance(tile, dict)
        and tile.get("__typename") == "ModularFeedTileListing"
        and isinstance(tile.get("listing"), dict)
    ]


def _offerup_to_listing(listing):
    image = listing.get("image")
    image_url = image.get("url") if isinstance(image, dict) else None
    location_name = listing.get("locationName")
    location_miles = _offerup_location_miles(location_name)
    description = _local_pickup_description(
        location_name, location_miles, listing.get("description")
    )
    # allow_zero: a literal $0 card price is real on OfferUp (free-listing/
    # placeholder cards whose real ask is only on the detail page) and must
    # not be conflated with a missing/invalid price.
    search_price = _to_float(listing.get("price"), allow_zero=True)
    description_price = (
        offerup_text_asking_price(description)
        if search_price is not None and search_price <= OFFERUP_PLACEHOLDER_MAX_PRICE
        else None
    )
    # make_listing() still requires price > 0, so a literal 0 needs the
    # placeholder stand-in to survive construction (see its definition).
    listing_price = description_price or search_price or (
        _OFFERUP_ZERO_PRICE_PLACEHOLDER if search_price == 0 else None
    )
    normalized = make_listing(
        "offerup",
        listing.get("listingId"),
        (listing.get("title") or "").strip(),
        listing_price,
        f"https://offerup.com/item/detail/{listing.get('listingId')}",
        image_url=image_url,
        condition=listing.get("conditionText"),
        description=description,
    )
    if normalized and location_name:
        normalized["local_pickup_location"] = str(location_name).strip()
        normalized["local_pickup_miles"] = (
            round(location_miles, 1) if location_miles is not None else None
        )
    if normalized and search_price is not None and search_price <= OFFERUP_PLACEHOLDER_MAX_PRICE:
        normalized["offerup_search_price"] = search_price
        if description_price is not None and description_price > OFFERUP_PLACEHOLDER_MAX_PRICE:
            normalized["offerup_price_from_description"] = True
        else:
            normalized["offerup_placeholder_price"] = True
    return normalized


def _batch_request_timeout(deadline):
    """Return a request timeout that cannot extend past a batch deadline."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(15, max(0.001, remaining))


class _HtmlBatchResult(dict):
    """A normal result mapping with truthful per-query coverage metadata.

    OfferUp and Depop expose a batch-shaped adapter contract, but internally
    make one HTTP request per saved search.  A plain partial dict cannot tell
    the scheduler whether omitted queries were genuine empty responses or
    work that never ran before the deadline.  Keeping this as a ``dict``
    subclass preserves every existing caller while giving health accounting
    the information it needs to suppress misleading count-collapse alerts.
    """

    def __init__(
        self,
        values,
        *,
        started_requests,
        completed_requests,
        scheduled_requests,
        deadline_truncated,
    ):
        super().__init__(values)
        self.started_requests = started_requests
        self.completed_requests = completed_requests
        self.scheduled_requests = scheduled_requests
        self.deadline_truncated = deadline_truncated


def _run_html_batch(
    platform,
    saved_searches,
    build_url,
    extract_objects,
    normalize_object,
    deadline=None,
    fetch_page=None,
):
    """Run a sequential web batch behind a hard, snapshotting deadline.

    Scrapling normally obeys its request timeout, but the outer marketplace
    caller intentionally uses daemon threads because a socket can still wedge.
    Keep any potentially late work in a private dict and return a copy at the
    deadline.  If the inner daemon eventually wakes up, it can no longer mutate
    the object the caller already merged and treated as final.

    deadline: an absolute time.monotonic() value to stop at, threaded down
    from prefetch_marketplaces() so this inner deadline can never outlive
    the global run deadline it was clamped against. Falls back to computing
    its own budget-only deadline when called with none (e.g. directly, or
    from a test).
    """
    if deadline is None:
        deadline = time.monotonic() + MARKETPLACE_BATCH_DEADLINE_SECONDS
    page_fetcher = fetch_page or _fetch_page
    working = {}
    progress = {
        "started_requests": 0,
        "completed_requests": 0,
        "deadline_truncated": False,
    }
    working_lock = threading.Lock()

    def run():
        _marketplace_log_context.platform = platform
        try:
            for saved_search in saved_searches:
                if _batch_request_timeout(deadline) is None:
                    with working_lock:
                        progress["deadline_truncated"] = True
                    return
                query = split_query_exclusions(saved_search["query"])[0]
                request_started = False

                def note_request_started():
                    nonlocal request_started
                    with working_lock:
                        if time.monotonic() >= deadline:
                            return False
                        request_started = True
                        progress["started_requests"] += 1
                    return True

                try:
                    html = page_fetcher(
                        platform,
                        build_url(query),
                        deadline=deadline,
                        on_request_started=note_request_started,
                    )
                except Exception:
                    # A request that fails promptly is still completed work;
                    # do not mislabel it as deadline truncation.  Continue so
                    # one malformed page/transport exception cannot prevent
                    # coverage of every remaining query.
                    with working_lock:
                        if time.monotonic() <= deadline:
                            progress["completed_requests"] += 1
                        else:
                            progress["deadline_truncated"] = True
                    logger.exception("%s batch fetch failed", platform)
                    if time.monotonic() > deadline:
                        return
                    continue
                if html is _FETCH_PAGE_NOT_STARTED:
                    # Most importantly, adaptive pacing may have consumed the
                    # remaining budget.  No HTTP request was dispatched, so
                    # leave both started and completed unchanged.
                    with working_lock:
                        progress["deadline_truncated"] = True
                    return
                if not request_started:
                    # Keep the long-standing test/extension seam where
                    # _fetch_page can be replaced by a simple callable.  The
                    # production implementation always invokes the callback
                    # immediately before network dispatch.
                    note_request_started()
                if html is None or time.monotonic() > deadline:
                    if time.monotonic() > deadline:
                        with working_lock:
                            progress["deadline_truncated"] = True
                        logger.warning(
                            "%s batch request exceeded the marketplace deadline; discarding its late result",
                            platform,
                        )
                        return
                    with working_lock:
                        progress["completed_requests"] += 1
                    continue
                try:
                    listings = [x for x in (normalize_object(obj) for obj in extract_objects(html)) if x]
                except Exception:
                    # The HTTP call completed and the parser failed before
                    # the deadline.  Count it as a completed error sample and
                    # continue; parser failure is not missing deadline work.
                    with working_lock:
                        if time.monotonic() <= deadline:
                            progress["completed_requests"] += 1
                        else:
                            progress["deadline_truncated"] = True
                    logger.exception("%s batch fetch failed", platform)
                    if time.monotonic() > deadline:
                        return
                    continue
                with working_lock:
                    if time.monotonic() > deadline:
                        progress["deadline_truncated"] = True
                        logger.warning(
                            "%s batch parsing exceeded the marketplace deadline; discarding its late result",
                            platform,
                        )
                        return
                    progress["completed_requests"] += 1
                    if listings:
                        working[saved_search["query"]] = listings
        except Exception:
            logger.exception("%s batch fetch failed", platform)
        finally:
            _marketplace_log_context.platform = None

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout=max(0.0, deadline - time.monotonic()))
    if worker.is_alive():
        logger.warning("%s batch hit the marketplace deadline; returning completed searches only", platform)
        with working_lock:
            progress["deadline_truncated"] = True
    with working_lock:
        snapshot = {query: list(listings) for query, listings in working.items()}
        return _HtmlBatchResult(
            snapshot,
            started_requests=progress["started_requests"],
            completed_requests=progress["completed_requests"],
            scheduled_requests=len(saved_searches),
            deadline_truncated=(
                progress["deadline_truncated"]
                or progress["completed_requests"] < len(saved_searches)
            ),
        )


@batch_adapter("offerup")
def search_offerup(saved_searches, deadline=None):
    """Fetch OfferUp's full public GraphQL feed once per clean query.

    Real bug caught in review before this ever shipped: this was built
    single-search (saved_search -> [listings]), but prefetch_marketplaces()'s
    batch_worker calls every BATCH_ADAPTERS entry with the FULL list of
    matching searches and expects {query: [listings]} back (see
    search_grailed_batch above, the pattern this must match) - confirmed
    live, calling this the way batch_worker actually does raised
    "TypeError: list indices must be integers or slices, not str" every
    time. One HTTP call per query (no combined multi-query operation is used)."""
    return _run_html_batch(
        "offerup",
        saved_searches,
        lambda query: query,
        _offerup_graphql_listings,
        _offerup_to_listing,
        deadline=deadline,
        fetch_page=_fetch_offerup_graphql,
    )


# --- Craigslist -------------------------------------------------------------

CRAIGSLIST_SEARCH_URL = "https://sapi.craigslist.org/web/v8/postings/search/full"
CRAIGSLIST_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://columbia.craigslist.org",
    "Referer": "https://columbia.craigslist.org/",
}
_CRAIGSLIST_MARKET_LABELS = {
    "asheville": ("Asheville", "NC"),
    "athensga": ("Athens", "GA"),
    "atlanta": ("Atlanta", "GA"),
    "augusta": ("Augusta", "GA"),
    "charleston": ("Charleston", "SC"),
    "charlotte": ("Charlotte", "NC"),
    "columbia": ("Columbia", "SC"),
    "greensboro": ("Greensboro", "NC"),
    "greenville": ("Greenville", "SC"),
    "hickory": ("Hickory", "NC"),
    "macon": ("Macon", "GA"),
    "myrtlebeach": ("Myrtle Beach", "SC"),
    "raleigh": ("Raleigh", "NC"),
    "wilmington": ("Wilmington", "NC"),
}
_CRAIGSLIST_CITY_STATES = {
    "aiken": "SC",
    "arden": "NC",
    "ballantyne": "NC",
    "berkeley lake": "GA",
    "blackville": "SC",
    "browns summit": "NC",
    "franklin": "NC",
    "greenville": "SC",
    "hillsborough": "NC",
    "lenoir": "NC",
    "longs": "SC",
    "matthews": "NC",
    "monroe": "NC",
    "montmorenci": "SC",
    "mooresville": "NC",
    "north myrtle beach": "SC",
    "summerville": "SC",
    "taylors": "SC",
    "weddington": "NC",
}


_CRAIGSLIST_CAR_QUERY = re.compile(
    r"radar|dash\s*cam|\b(?:uniden|escort|viofo|70mai)\b", re.IGNORECASE)


def _fetch_craigslist_json(
    platform,
    query,
    timeout=15,
    *,
    deadline=None,
    on_request_started=None,
):
    """Fetch Craigslist's public sporting-goods JSON inside the batch budget."""
    try:
        from scrapling.fetchers import Fetcher
    except ImportError:
        logger.warning("craigslist skipped: scrapling is not installed")
        return _FETCH_PAGE_NOT_STARTED if deadline is not None else None
    if not local_marketplace_circuit_breaker_allows_calls("craigslist"):
        return _FETCH_PAGE_NOT_STARTED if deadline is not None else None
    _pace("craigslist")
    if deadline is not None:
        bounded_timeout = _batch_request_timeout(deadline)
        if bounded_timeout is None:
            return _FETCH_PAGE_NOT_STARTED
        timeout = min(timeout, bounded_timeout)
    url = CRAIGSLIST_SEARCH_URL + "?" + urlencode(
        {
            "batch": "1-0-360-0-0",
            "cc": "US",
            "lang": "en",
            # Live comparison: sga returned golf/sporting-goods rows while
            # sss admitted unrelated box trucks for the same query.
            # Car gear (12-02) sits in electronics/auto parts, which sga leaves out.
            "searchPath": "sss" if _CRAIGSLIST_CAR_QUERY.search(query) else "sga",
            "query": query,
            "lat": f"{LOCAL_SEARCH_LAT:g}",
            "lon": f"{LOCAL_SEARCH_LON:g}",
            "search_distance": f"{LOCAL_PICKUP_MAX_MILES:g}",
        }
    )
    try:
        if on_request_started is not None and on_request_started() is False:
            return _FETCH_PAGE_NOT_STARTED
        response = Fetcher.get(
            url,
            headers=CRAIGSLIST_HEADERS,
            timeout=timeout,
            # Direct: the shared ShopGoodwill proxy timed out in production
            # (2026-10-15) and both sites answer plain requests.
        )
    except Exception as exc:
        logger.warning("craigslist request failed: %s", exc)
        return None
    if response.status in (403, 429):
        if response.status == 429:
            _register_rate_limit("craigslist")
        _trip_local_marketplace_circuit_breaker("craigslist", response.status)
        return None
    if response.status != 200:
        logger.warning("craigslist returned HTTP %s", response.status)
        return None
    try:
        body = response.json()
    except Exception:
        logger.warning("craigslist returned HTTP 200 with a non-JSON body")
        return None
    _clear_local_marketplace_circuit_breaker("craigslist")
    _register_backoff_success("craigslist")
    return body


def _indexed_decode(values, index):
    if not isinstance(values, list) or not isinstance(index, int):
        return None
    if index <= 0 or index >= len(values):
        return None
    return values[index]


def _craigslist_location_label(description, market_domain):
    description = re.sub(r"\s+", " ", str(description or "")).strip()
    explicit_state = re.search(r"(?:,|\s)\s*([A-Z]{2})\s*$", description)
    if explicit_state:
        city = re.sub(r"(?:,|\s)\s*[A-Z]{2}\s*$", "", description).strip()
        return f"{city}, {explicit_state.group(1)}"
    normalized_city = re.sub(r"[^a-z ]", "", description.casefold()).strip()
    normalized_city = re.sub(r"\s+", " ", normalized_city)
    state = _CRAIGSLIST_CITY_STATES.get(normalized_city)
    market_city, market_state = _CRAIGSLIST_MARKET_LABELS.get(
        market_domain, (market_domain.replace("-", " ").title(), "SC")
    )
    if description:
        return f"{description}, {state or market_state}"
    return f"{market_city}, {market_state}"


def _craigslist_listings(payload):
    """Decode Craigslist v8 positional rows and enforce a real mile radius."""
    data = _dget(payload, "data")
    if not isinstance(data, dict):
        logger.warning("craigslist: data object missing")
        return []
    decode = _dget(data, "decode")
    if not isinstance(decode, dict):
        logger.warning("craigslist: decode object missing")
        return []
    min_posting_id = decode.get("minPostingId")
    min_posted_date = decode.get("minPostedDate")
    locations = decode.get("locations")
    location_descriptions = decode.get("locationDescriptions")
    if not isinstance(min_posting_id, int) or not isinstance(locations, list):
        logger.warning("craigslist: required positional decode metadata missing")
        return []
    decoded = []
    for row in data.get("items") or []:
        if not isinstance(row, list) or len(row) < 7:
            continue
        try:
            posting_id = min_posting_id + int(row[0])
        except (TypeError, ValueError):
            continue
        price = _to_float(row[3])
        if price is None:
            continue
        location_token = next(
            (
                value
                for value in row
                if isinstance(value, str)
                and re.fullmatch(r"\d+:\d+~-?\d+(?:\.\d+)?~-?\d+(?:\.\d+)?", value)
            ),
            None,
        )
        if location_token is None:
            continue
        indices, lat_raw, lon_raw = location_token.split("~")
        area_index, description_index = (int(value) for value in indices.split(":"))
        miles = haversine_miles(
            LOCAL_SEARCH_LAT, LOCAL_SEARCH_LON, lat_raw, lon_raw
        )
        if miles is None or miles > LOCAL_PICKUP_MAX_MILES:
            continue
        location_decode = _indexed_decode(locations, area_index)
        if not isinstance(location_decode, list) or len(location_decode) < 2:
            continue
        market_domain = str(location_decode[1])
        location_description = _indexed_decode(
            location_descriptions, description_index
        )
        slug = None
        images = []
        for field in row:
            if not isinstance(field, list) or not field:
                continue
            if field[0] == 4:
                images = [str(value) for value in field[1:] if value]
            elif field[0] == 6 and len(field) > 1:
                slug = str(field[1])
        title = str(row[-1]).strip() if isinstance(row[-1], str) else ""
        if not title or not slug:
            continue
        image_urls = [
            "https://images.craigslist.org/"
            + image_key.removeprefix("3:")
            + "_600x450.jpg"
            for image_key in images
        ]
        location_name = _craigslist_location_label(
            location_description, market_domain
        )
        item_creation_date = None
        if isinstance(min_posted_date, int) and isinstance(row[1], int):
            try:
                item_creation_date = datetime.fromtimestamp(
                    min_posted_date + row[1], tz=timezone.utc
                ).isoformat().replace("+00:00", "Z")
            except (OSError, OverflowError, ValueError):
                pass
        decoded.append(
            {
                "posting_id": posting_id,
                "title": title,
                "price": price,
                "url": (
                    f"https://{market_domain}.craigslist.org/spo/d/"
                    f"{slug}/{posting_id}.html"
                ),
                "image_urls": image_urls,
                "location_name": location_name,
                "miles": miles,
                "item_creation_date": item_creation_date,
            }
        )
    # Reposts in adjacent Craigslist areas can share the exact title/price.
    # Keep the closest row; its URL remains a real posting URL.
    deduped = {}
    for item in decoded:
        key = (re.sub(r"\s+", " ", item["title"]).casefold(), item["price"])
        previous = deduped.get(key)
        if previous is None or item["miles"] < previous["miles"]:
            deduped[key] = item
    return list(deduped.values())


def _craigslist_to_listing(item):
    images = item.get("image_urls") or []
    listing = make_listing(
        "craigslist",
        item.get("posting_id"),
        item.get("title"),
        item.get("price"),
        item.get("url"),
        image_url=images[0] if images else None,
        extra_images=images[1:],
        description=_local_pickup_description(
            item.get("location_name"), item.get("miles")
        ),
        item_creation_date=item.get("item_creation_date"),
    )
    if listing:
        listing["local_pickup_location"] = item.get("location_name")
        listing["local_pickup_miles"] = round(item["miles"], 1)
    return listing


@batch_adapter("craigslist")
def search_craigslist(saved_searches, deadline=None):
    return _run_html_batch(
        "craigslist",
        saved_searches,
        lambda query: query,
        _craigslist_listings,
        _craigslist_to_listing,
        deadline=deadline,
        fetch_page=_fetch_craigslist_json,
    )


# --- Depop ------------------------------------------------------------------

def _flight_payload_strings(html):
    """Decode each self.__next_f.push([1,"..."]) payload string, in order."""
    for m in _FLIGHT_PUSH_RE.finditer(html):
        try:
            yield json.loads('"' + m.group(1) + '"')
        except ValueError:
            continue


def _depop_rows(html):
    """Parse every flight row ("<id>:<json>", newline-joined) into {id: json}.

    The pushes are chunks of one stream, so they are concatenated before
    splitting - a single row can span multiple pushes, and the client itself
    joins them before decoding.
    """
    full = "".join(_flight_payload_strings(html))
    rows = {}
    for line in full.split("\n"):
        if not line or ":" not in line:
            continue
        rid, _, body = line.partition(":")
        try:
            rows[rid] = json.loads(body)
        except ValueError:
            continue
    return rows


def _product_search_entry(obj):
    """Recursively find the React Query cache entry named 'product_search'."""
    if isinstance(obj, dict):
        qk = obj.get("queryKey")
        if (isinstance(qk, list) and qk and qk[0] == "product_search") or (
            isinstance(qk, str) and "product_search" in qk
        ):
            return obj
        for value in obj.values():
            found = _product_search_entry(value)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _product_search_entry(item)
            if found is not None:
                return found
    return None


def _resolve_flight_ref(ref, rows):
    """Best-effort resolution of a React Flight reference ("$40:props:...").

    A component row is ["$", id, props, children]; the pointed-to payload
    lives in element [3] and reference paths start from it with a "props:"
    prefix. Only reached when a query's state.data is stored by reference
    instead of inline - the live page had it inline, this is belt-and-
    suspenders. ponytail: not a full Flight decoder; if Depop moves to deeply
    nested cross-row references this returns None and the adapter degrades to
    an empty result rather than crash.
    """
    if not isinstance(ref, str) or not ref.startswith("$"):
        return None
    rid, _, path = ref[1:].partition(":")
    row = rows.get(rid)
    if row is None:
        return None
    obj = row
    for seg in path.split(":"):
        if obj is None:
            return None
        if isinstance(obj, list):
            if seg == "props" and len(obj) >= 4:
                obj = obj[3]
            else:
                try:
                    obj = obj[int(seg)]
                except (ValueError, IndexError):
                    return None
        elif isinstance(obj, dict):
            if ":" in seg:
                key, _, idx = seg.partition(":")
                obj = obj.get(key)
                if not isinstance(obj, list):
                    return None
                try:
                    obj = obj[int(idx)]
                except (ValueError, IndexError):
                    return None
            else:
                obj = obj.get(seg)
        else:
            return None
    return obj


def _depop_objects(html):
    """Depop search-result listing dicts from the RSC flight stream. [] on failure."""
    rows = _depop_rows(html)
    if not rows:
        logger.warning("depop: no flight rows parsed from page HTML")
        return []
    objects = []
    found_entry = False
    for row in rows.values():
        entry = _product_search_entry(row)
        if entry is None:
            continue
        found_entry = True
        state = entry.get("state") or {}
        data = state.get("data")
        if isinstance(data, str):
            data = _resolve_flight_ref(data, rows)
        if not isinstance(data, dict):
            continue
        for page in data.get("pages") or []:
            page_data = page.get("data") if isinstance(page, dict) else None
            page_objects = page_data.get("objects") if isinstance(page_data, dict) else None
            if page_objects:
                objects.extend(o for o in page_objects if isinstance(o, dict))
    if not found_entry:
        logger.warning("depop: product_search query cache not found in flight stream")
    return objects


def _depop_title(description, max_length=90):
    """Derive stable title-like text from Depop's description-only payload."""
    if not isinstance(description, str):
        return None
    first_line = next((line.strip() for line in description.splitlines() if line.strip()), "")
    # Reach hashtags belong in the searchable description, not in the title
    # used by relevance, exclusion, and fingerprint gates.
    title = re.sub(r"(?:^|\s)#[^\s#]+", " ", first_line)
    title = re.sub(r"\s+", " ", title).strip()
    if not title:
        return None
    if len(title) > max_length:
        title = title[: max_length - 3].rstrip() + "..."
    return title


def _depop_to_listing(obj):
    description = obj.get("description")
    pictures = obj.get("pictures") or []
    image_url = None
    if pictures and isinstance(pictures[0], dict):
        formats = pictures[0].get("formats")
        p0 = formats.get("P0") if isinstance(formats, dict) else None
        image_url = p0.get("url") if isinstance(p0, dict) else None
    pricing = obj.get("pricing")
    current = pricing.get("current_price") if isinstance(pricing, dict) else None
    price = current.get("total_price") if isinstance(current, dict) else None
    slug = obj.get("slug")
    item_id = obj.get("id")
    return make_listing(
        "depop",
        str(item_id) if item_id is not None else None,
        _depop_title(description),
        price,
        f"https://www.depop.com/products/{slug}/" if slug else None,
        image_url=image_url,
        description=description,
    )


@batch_adapter("depop")
def search_depop(saved_searches, deadline=None):
    """Same real contract fix as search_offerup above - was single-search,
    prefetch_marketplaces()'s batch_worker needs (list-in) -> {query:
    [listings]}. One HTTP call per query (no combined multi-query API)."""
    return _run_html_batch(
        "depop",
        saved_searches,
        lambda query: "https://www.depop.com/search/?" + urlencode({"q": query}),
        _depop_objects,
        _depop_to_listing,
        deadline=deadline,
    )
