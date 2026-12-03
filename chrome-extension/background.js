importScripts("url-utils.js");

const ALARM_NAME = "deal-scout-scan";
// 10: owner 12-02 retired the golf focus; GOLF_QUERIES now carries the car
//     (radar detector / dash cam) targets that match the focused car-* searches.
// 8: add generic poker-chip Marketplace targets that route to saved searches.
// 7: target labels corrected from a stale "+124mi" to the real radius.
const TARGETS_VERSION = 10;
const RETRY_QUEUE_KEY = "scoutRetryQueue";
const FAILURE_STATE_KEY = "scoutIngestFailures";
const MAX_INGEST_ATTEMPTS = 5;
const DEFAULT_RETRY_DELAY_MS = 10 * 60 * 1000;
const MAX_FAILURE_RECORDS = 100;
// chrome.storage.local has a 10MB quota (only "storage" permission, no
// unlimitedStorage) - neither of these grew a bound before. Oldest-first
// eviction once past the cap; simple array-length cap, not a byte-measuring
// system.
const MAX_RETRY_QUEUE_BATCHES = 300;
const MAX_ABANDONED_KEYS = 2000;

// Verified live 2026-08-28: Facebook IGNORES the /marketplace/<city>/ slug and
// redirects to /marketplace/category/search/, resolving location from
// lat/long+radius (or the account default). Five city-slug targets would have
// been five identical Columbia searches. `radius` is in KILOMETERS - 200km
// (~124mi) from Columbia covers Charlotte, Charleston, Augusta and Greenville
// in ONE tab per query instead of one per city.
// Radius corrected 2026-08-30: 200km (124mi) reached Charlotte (85mi away),
// which the user explicitly does NOT want to drive for golf clubs - "all of
// the golf stuff is in charlotte, im in columbia". 65km (~40mi) keeps the
// actual Columbia metro (Lexington, Irmo, Chapin, West Columbia, Elgin,
// Batesburg-Leesville - every listing that was actually verified as good
// tonight was in this ring) and drops Charlotte/Charleston/Augusta/Greenville
// entirely. Widen this again only if the user explicitly says they'll drive
// further - don't re-guess it.
const GOLF_ORIGIN = { latitude: 34.0007, longitude: -81.0348, radius: 65 };
// The label the user actually reads in the popup must track the radius above.
// It did not: the radius was corrected 200 -> 65 km for the reason spelled out
// in the comment above, but the label kept saying "+124mi" (the OLD 200km),
// advertising exactly the Charlotte-wide sweep the user said they did not
// want. Derived, not hand-written, so the two cannot drift apart again.
const GOLF_RADIUS_MILES = Math.round(GOLF_ORIGIN.radius / 1.609344);
// These strings MUST each match a saved search in the bot's config.json
// (compared after exclusion-stripping). A query with no matching saved
// search makes every listing it finds defer forever with "did not match
// an enabled saved search" - confirmed live 2026-08-28 by "golf clubs bag"
// vs the config's "golf bag clubs". Bump TARGETS_VERSION when editing.
// Owner 12-02: the golf lane is paused and FOCUS_SEARCH_IDS is car-* only, so
// golf targets would defer forever. The name GOLF_QUERIES is kept so ids,
// origin, and the migration merge stay unchanged; the contents are the car
// targets matching car-radar-detector / car-dash-cam. Golf targets were:
// "golf club set", "complete golf set", "golf irons set", "golf clubs and bag",
// "full golf set", "complete golf iron set", "golf set", "golf clubs",
// "callaway golf set", "taylormade golf set", "ping golf set", "cobra golf set".
const GOLF_QUERIES = [
  "radar detector",
  "dash cam"
];

// Poker chips reuse the proven Columbia metro boundary. There is no explicit
// authorization to widen the search, even though sets are easier to carry.
const POKER_ORIGIN = GOLF_ORIGIN;
const POKER_RADIUS_MILES = Math.round(POKER_ORIGIN.radius / 1.609344);
// Keep Facebook's asking-price filter above the bot's $150 landed-price gate,
// so Marketplace never hides a candidate the bot could accept after review.
const POKER_MARKETPLACE_MAX_PRICE = 200;
// Like the deliberately vague golf searches above, these hunt listings from
// sellers who do not know the maker/value. Every string exactly matches an
// enabled poker-chips SAVED_SEARCHES query in config.json; do not casually
// reword one or Scout will defer every result as unmatched.
// Poker is deliberately OFF: the bot's FOCUS_SEARCH_IDS is golf-only, so none of
// these could match a focused saved search and every poker listing would defer
// forever while still costing a Facebook request per scan. To bring poker back,
// restore the queries below AND put the matching search ids back in
// FOCUS_SEARCH_IDS (config.json), then bump TARGETS_VERSION.
//   "casino poker chips set", "vintage \"casino chip\" set", "clay poker chips lot",
//   "\"poker chip\" set vintage", "ceramic poker chips set", "casino chips lot"
const POKER_QUERIES = [];

// Stable per-default id, independent of array order/text tweaks - the
// migration merge below matches on this, never on array position, so
// reordering/rewording GOLF_QUERIES can't misattribute a user's overrides.
const slugify = (value) => String(value).toLowerCase().trim().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

const DEFAULT_TARGETS = [
  ...GOLF_QUERIES.map((query) => ({
    id: `facebook-golf-${slugify(query)}`,
    label: `${query} — Columbia +${GOLF_RADIUS_MILES}mi`,
    platform: "facebook",
    // newest-first so a 10-min alarm sees fresh posts, not page-1 staleness
    searchUrl: "https://www.facebook.com/marketplace/category/search/"
      + `?query=${encodeURIComponent(query)}&maxPrice=350&sortBy=creation_time_descend`
      + `&latitude=${GOLF_ORIGIN.latitude}&longitude=${GOLF_ORIGIN.longitude}&radius=${GOLF_ORIGIN.radius}`,
    parser: "facebook-json",
    enabled: true
  })),
  ...POKER_QUERIES.map((query) => ({
    id: `facebook-poker-${slugify(query)}`,
    label: `${query} — Columbia +${POKER_RADIUS_MILES}mi`,
    platform: "facebook",
    searchUrl: "https://www.facebook.com/marketplace/category/search/"
      + `?query=${encodeURIComponent(query)}&maxPrice=${POKER_MARKETPLACE_MAX_PRICE}&sortBy=creation_time_descend`
      + `&latitude=${POKER_ORIGIN.latitude}&longitude=${POKER_ORIGIN.longitude}&radius=${POKER_ORIGIN.radius}`,
    parser: "facebook-json",
    enabled: true
  }))
];

let lastRunStatus = { startedAt: null, finishedAt: null, running: false, targets: {} };

const sleep = (milliseconds) => new Promise((resolve) => setTimeout(resolve, milliseconds));
const syncGet = (keys) => new Promise((resolve) => chrome.storage.sync.get(keys, resolve));
const localGet = (keys) => new Promise((resolve) => chrome.storage.local.get(keys, resolve));
const localSet = (values) => new Promise((resolve, reject) => {
  chrome.storage.local.set(values, () => {
    if (chrome.runtime.lastError) reject(new Error(chrome.runtime.lastError.message));
    else resolve();
  });
});

// Merge shipped defaults into the user's live target collection instead of
// replacing it. `defaultsVersion` (schema version of DEFAULT_TARGETS) is
// stored separately from `watchTargets` (the user's actual, editable data)
// precisely so this same merge runs correctly on every future bump too.
//
// For each shipped default: if the user already has a record with that
// default's id, update its fields but keep the user's own enabled/disabled
// choice. If the id is new (never shipped before), add it. If the id was
// shipped in a prior version but the user's collection no longer has it,
// that means the user deleted it - leave it deleted, don't resurrect it.
// Any record that isn't a recognized default id (user-created) is left
// completely untouched.
//
// `defaultsSeenIds` is what lets us tell "new default" apart from "user
// deleted this one" - it's the full set of default ids that have ever been
// shipped, refreshed on every merge.
function mergeDefaultTargets(existing, previouslySeenIds) {
  const byId = new Map();
  // One-time bootstrap for installs upgrading from before defaults had
  // stable ids: match by label (the only stable identity those records
  // have) so an already-customized legacy default gets upgraded in place
  // instead of duplicated.
  const byLegacyLabel = new Map();
  for (const record of existing) {
    if (!record || typeof record !== "object") continue;
    if (typeof record.id === "string") byId.set(record.id, record);
    else if (typeof record.label === "string") byLegacyLabel.set(record.label, record);
  }

  const merged = existing.slice();
  for (const def of DEFAULT_TARGETS) {
    const current = byId.get(def.id) || byLegacyLabel.get(def.label);
    if (current) {
      merged[merged.indexOf(current)] = { ...def, enabled: current.enabled };
    } else if (!previouslySeenIds.has(def.id)) {
      merged.push({ ...def });
    }
  }
  return merged;
}

async function initialize() {
  const { watchTargets, defaultsVersion, defaultsSeenIds } = await syncGet([
    "watchTargets", "defaultsVersion", "defaultsSeenIds"
  ]);
  const seenIds = DEFAULT_TARGETS.map((target) => target.id);
  if (!Array.isArray(watchTargets)) {
    // First run: nothing to merge against, seed straight from defaults.
    await chrome.storage.sync.set({ watchTargets: DEFAULT_TARGETS, defaultsVersion: TARGETS_VERSION, defaultsSeenIds: seenIds });
  } else if ((defaultsVersion || 0) < TARGETS_VERSION) {
    const merged = mergeDefaultTargets(watchTargets, new Set(Array.isArray(defaultsSeenIds) ? defaultsSeenIds : []));
    await chrome.storage.sync.set({ watchTargets: merged, defaultsVersion: TARGETS_VERSION, defaultsSeenIds: seenIds });
  }
  await chrome.alarms.create(ALARM_NAME, { periodInMinutes: 10 });
  await updateUnsentBadge();
}

chrome.runtime.onInstalled.addListener(initialize);
chrome.runtime.onStartup.addListener(initialize);

// Chrome refuses tab mutations while the tab strip is in a transient state and
// throws "Tabs cannot be edited right now (user may be dragging a tab)". It is
// transient by definition, and the odds of hitting it scale with how many tabs
// a scan opens - going from 5 targets to 9 made it show up on every run. Retry
// with backoff rather than failing the whole target over a timing collision.
const TAB_BUSY_RE = /cannot be edited right now|dragging a tab/i;

async function withTabRetry(action, attempts = 4) {
  for (let attempt = 0; attempt < attempts; attempt += 1) {
    try {
      return await action();
    } catch (error) {
      const transient = TAB_BUSY_RE.test(error?.message || "");
      if (!transient || attempt === attempts - 1) throw error;
      await sleep(750 * (attempt + 1));
    }
  }
}

function waitForTab(tabId, timeoutMs = 30000) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => finish(new Error("Timed out waiting for page load")), timeoutMs);
    const listener = (changedId, changeInfo) => {
      if (changedId === tabId && changeInfo.status === "complete") finish();
    };
    function finish(error) {
      clearTimeout(timer);
      chrome.tabs.onUpdated.removeListener(listener);
      error ? reject(error) : resolve();
    }
    chrome.tabs.onUpdated.addListener(listener);
    chrome.tabs.get(tabId, (tab) => {
      if (chrome.runtime.lastError) finish(new Error(chrome.runtime.lastError.message));
      else if (tab.status === "complete") finish();
    });
  });
}

// A parser that returns [] because the query genuinely has no hits looks
// identical to one that returned [] because Facebook bounced the tab to a
// login/checkpoint/consent wall - unless we also look at where the tab
// actually ended up. Lightweight post-load URL check, not a full DOM signal.
const FACEBOOK_BLOCKED_PATH_RE = /\/(login|checkpoint|recover|two_step_verification|confirmemail|consent)(?:[/?]|$)/i;

const SCAN_WINDOW_ID_KEY = "scanWindowId";

// Real live complaint: reusing chrome.windows.getAll()[0] as the scan
// window meant every scheduled scan opened its tabs in whatever window
// happened to be first in Chrome's list - in practice, the owner's own
// actively-used window, since that's normally the only "normal" window
// open. Up to 9 targets create+remove a tab there every 10 minutes, so
// Facebook tabs kept visibly flickering open and closed in the owner's
// tab strip while they were using Chrome for something else entirely -
// "opening and closing 20 times... distracting from everything else."
// `active: false` stopped it from stealing focus, but never stopped the
// tab strip churn itself from being visible and disruptive.
//
// Fix: keep one dedicated, always-minimized window for scanning, reused
// across every target and every scan cycle (not recreated each time), and
// never touch the owner's own window(s) at all. Its id is persisted so it
// survives a service-worker restart; validated with a real windows.get()
// before reuse in case the owner (or Chrome) closed it, in which case a
// fresh one is created transparently.
async function getScanWindowId() {
  const stored = await localGet([SCAN_WINDOW_ID_KEY]);
  const storedId = stored[SCAN_WINDOW_ID_KEY];
  if (typeof storedId === "number") {
    const stillOpen = await chrome.windows.get(storedId).catch(() => null);
    if (stillOpen) return storedId;
  }
  const created = await chrome.windows.create({ focused: false, state: "minimized", url: "about:blank" });
  await localSet({ [SCAN_WINDOW_ID_KEY]: created.id });
  return created.id;
}

// THE Facebook extractor. A service worker has no `document`/DOMParser, so
// this walks Facebook's own server-rendered `<script type="application/json">`
// hydration blobs out of the raw HTML rather than the live DOM - which is why
// the scan never actually needed a real browser tab in the first place (see
// scanFacebookTargetViaFetch below). This logic used to live in a content
// script, content-scripts/facebook-parser.js, that was copied here during the
// tab->fetch rewrite and then left behind unreferenced; that file is deleted,
// so there is no second copy to hand-sync any more.
function extractFacebookListingsFromHtml(html) {
  const found = [];
  const seen = new Set();
  function walk(value) {
    if (!value || typeof value !== "object") return;
    if (!Array.isArray(value) && Object.prototype.hasOwnProperty.call(value, "marketplace_listing_title")) {
      const id = value.id != null ? String(value.id) : "";
      if (id && !seen.has(id)) {
        seen.add(id);
        const city = value.location?.reverse_geocode?.city;
        const state = value.location?.reverse_geocode?.state;
        const rawPrice = value.listing_price?.amount;
        const parsedPrice = typeof rawPrice === "number" ? rawPrice : Number(String(rawPrice || "").replace(/[^0-9.]/g, ""));
        found.push({
          platform: "facebook",
          itemId: id,
          title: value.marketplace_listing_title || "",
          price: Number.isFinite(parsedPrice) && parsedPrice > 0 ? parsedPrice : null,
          itemWebUrl: `https://www.facebook.com/marketplace/item/${encodeURIComponent(id)}/`,
          imageUrl: value.primary_listing_photo?.image?.uri || "",
          description: city && state ? `Location: ${city}, ${state}` : ""
        });
      }
    }
    for (const child of Array.isArray(value) ? value : Object.values(value)) walk(child);
  }
  const scriptRe = /<script type="application\/json"[^>]*>([\s\S]*?)<\/script>/g;
  let match;
  while ((match = scriptRe.exec(html)) !== null) {
    try { walk(JSON.parse(match[1])); } catch (_error) { /* unrelated/non-JSON block */ }
  }
  return found.filter((listing) => listing.title && listing.price !== null);
}

// Real live complaint: opening/closing a real Chrome tab for every target
// visibly flickered in the owner's own tab strip even after moving it to a
// dedicated minimized window (Chrome's "minimized" window creation is not
// always instant/invisible on every platform). The Facebook parse only
// ever reads Facebook's server-rendered JSON hydration blobs from the raw
// HTML (see extractFacebookListingsFromHtml above) - it never needed a
// live, JS-executed page at all. A plain background fetch() with
// credentials:"include" sends the owner's facebook.com session cookies
// the same way a tab would (host_permissions already covers
// https://*.facebook.com/*), with zero visible UI. generic-og targets
// (not currently used by any default target, but supported for a future
// non-Facebook site) still use the tab-based path below, since arbitrary
// third-party domains aren't covered by this extension's host_permissions
// for a background fetch.
const FACEBOOK_FETCH_TIMEOUT_MS = 20000;

async function scanFacebookTargetViaFetch(target, targetUrl, timeoutMs = FACEBOOK_FETCH_TIMEOUT_MS) {
  // runScan() serializes targets and coalesces later alarms into the current
  // promise. Without an abort, one wedged Facebook connection therefore
  // blocks every remaining target and every future alarm for the lifetime of
  // the service worker. Keep the timer alive through response.text() too: a
  // response whose headers arrive but whose body stalls is still a timeout.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(targetUrl, {
      credentials: "include",
      signal: controller.signal
    });
    let finalPath = "";
    try { finalPath = new URL(response.url || targetUrl).pathname; } catch (_error) { /* leave blank */ }
    if (FACEBOOK_BLOCKED_PATH_RE.test(finalPath)) {
      throw new Error(`Facebook redirected to a login/checkpoint page (${finalPath}) - session likely logged out`);
    }
    if (!response.ok) {
      throw new Error(`Facebook search request failed: HTTP ${response.status}`);
    }
    const html = await response.text();
    return extractFacebookListingsFromHtml(html).map((listing) => ({ ...listing, platform: target.platform }));
  } catch (error) {
    if (error?.name === "AbortError") {
      throw new Error(`Facebook search request timed out after ${timeoutMs}ms`);
    }
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

async function scanTarget(target) {
  if (!target || typeof target !== "object" || typeof target.searchUrl !== "string") throw new Error("Invalid watch target");
  const targetUrl = DealScoutUrls.normalizeUrl(target.searchUrl);
  const isFacebookParser = target.parser !== "generic-og";
  if (isFacebookParser) {
    return scanFacebookTargetViaFetch(target, targetUrl);
  }
  let tab;
  try {
    const windowId = await getScanWindowId();
    tab = await withTabRetry(() => chrome.tabs.create({ url: targetUrl, active: false, windowId }));
    await waitForTab(tab.id);
    await sleep(2500);
    const file = "content-scripts/generic-og-parser.js";
    const results = await chrome.scripting.executeScript({ target: { tabId: tab.id }, files: [file] });
    const extracted = Array.isArray(results?.[0]?.result) ? results[0].result : [];
    return extracted.map((listing) => ({ ...listing, platform: target.platform }));
  } finally {
    // Only the tab is per-scan disposable - the scan window itself is
    // shared and persists across targets/cycles, never removed here.
    if (tab?.id) await withTabRetry(() => chrome.tabs.remove(tab.id)).catch(() => {});
  }
}

function retryDelayMs(response, body) {
  const retryAfter = response.headers?.get?.("Retry-After");
  if (retryAfter) {
    const seconds = Number(retryAfter);
    if (Number.isFinite(seconds) && seconds >= 0) return seconds * 1000;
    const dateDelay = Date.parse(retryAfter) - Date.now();
    if (Number.isFinite(dateDelay) && dateDelay > 0) return dateDelay;
  }
  const bodySeconds = Number(body?.retryAfterSeconds);
  return Number.isFinite(bodySeconds) && bodySeconds >= 0
    ? bodySeconds * 1000
    : DEFAULT_RETRY_DELAY_MS;
}

const POST_TIMEOUT_MS = 20000;

async function postListings(endpointUrl, secret, listings) {
  if (!listings.length) return { accepted: 0, dropped: 0 };
  const endpoint = DealScoutUrls.normalizeUrl(endpointUrl, { requireHttps: true });
  // A stalled fetch (retry POST or live-scan POST - this is shared by both)
  // must not be able to hang indefinitely and block everything behind it.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), POST_TIMEOUT_MS);
  let response;
  try {
    response = await fetch(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", "x-scout-secret": secret },
      body: JSON.stringify({ listings }),
      signal: controller.signal
    });
  } catch (error) {
    if (error.name === "AbortError") throw new Error(`Ingest request timed out after ${POST_TIMEOUT_MS}ms`);
    throw error;
  } finally {
    clearTimeout(timer);
  }
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(body.error || `Ingest returned HTTP ${response.status}`);
    error.status = response.status;
    error.retryAfterMs = retryDelayMs(response, body);
    throw error;
  }
  return body;
}

const retryListingKey = (listing) => {
  if (!listing || typeof listing.platform !== "string" || typeof listing.itemId !== "string") return null;
  return `${listing.platform.trim().toLowerCase()}:${listing.itemId.trim()}`;
};

function normalizeFailureState(value) {
  const state = value && typeof value === "object" ? value : {};
  return {
    records: Array.isArray(state.records) ? state.records.slice(-MAX_FAILURE_RECORDS) : [],
    abandonedKeys: Array.isArray(state.abandonedKeys) ? state.abandonedKeys.filter((key) => typeof key === "string") : [],
    abandonedCount: Number.isInteger(state.abandonedCount) && state.abandonedCount >= 0 ? state.abandonedCount : 0,
    pendingCount: 0,
    unsentCount: 0,
    updatedAt: state.updatedAt || null
  };
}

async function readRetryState() {
  const stored = await localGet([RETRY_QUEUE_KEY, FAILURE_STATE_KEY]);
  return {
    queue: Array.isArray(stored[RETRY_QUEUE_KEY])
      ? stored[RETRY_QUEUE_KEY].filter((entry) => entry && Array.isArray(entry.listings) && entry.listings.length)
      : [],
    failures: normalizeFailureState(stored[FAILURE_STATE_KEY])
  };
}

function appendFailureRecord(failures, record) {
  failures.records.push({ at: new Date().toISOString(), ...record });
  failures.records = failures.records.slice(-MAX_FAILURE_RECORDS);
}

function countPendingListings(queue) {
  const keys = new Set();
  let unkeyed = 0;
  for (const entry of queue) {
    for (const listing of entry.listings) {
      const key = retryListingKey(listing);
      if (key) keys.add(key);
      else unkeyed += 1;
    }
  }
  return keys.size + unkeyed;
}

async function setUnsentBadge(unsentCount, hasAbandoned) {
  const badgeText = unsentCount > 999 ? "999+" : (unsentCount ? String(unsentCount) : "");
  await Promise.all([
    chrome.action.setBadgeText({ text: badgeText }),
    chrome.action.setBadgeBackgroundColor({ color: hasAbandoned ? "#b3261e" : "#b06000" }),
    chrome.action.setTitle({
      title: unsentCount
        ? `Deal Scout: ${unsentCount} listing${unsentCount === 1 ? "" : "s"} unsent`
        : "Deal Scout"
    })
  ]);
}

async function writeRetryState(queue, failures) {
  // Drop oldest batches/keys past the cap rather than growing forever.
  if (queue.length > MAX_RETRY_QUEUE_BATCHES) queue = queue.slice(queue.length - MAX_RETRY_QUEUE_BATCHES);
  if (failures.abandonedKeys.length > MAX_ABANDONED_KEYS) {
    failures.abandonedKeys = failures.abandonedKeys.slice(failures.abandonedKeys.length - MAX_ABANDONED_KEYS);
  }
  failures.pendingCount = countPendingListings(queue);
  failures.unsentCount = failures.pendingCount + failures.abandonedCount;
  failures.updatedAt = new Date().toISOString();
  await localSet({ [RETRY_QUEUE_KEY]: queue, [FAILURE_STATE_KEY]: failures });
  await setUnsentBadge(failures.unsentCount, failures.abandonedCount > 0);
}

async function updateUnsentBadge() {
  const { queue, failures } = await readRetryState();
  await writeRetryState(queue, failures);
}

function retryBatchId() {
  return globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

async function persistFailedListings(listings, error) {
  if (!listings.length) return 0;
  const { queue, failures } = await readRetryState();
  const queuedKeys = new Set(queue.flatMap((entry) => entry.listings.map(retryListingKey).filter(Boolean)));
  const abandonedKeys = new Set(failures.abandonedKeys);
  const retryListings = listings.filter((listing) => {
    const key = retryListingKey(listing);
    if (!key) return true;
    if (queuedKeys.has(key) || abandonedKeys.has(key)) return false;
    queuedKeys.add(key);
    return true;
  });
  const batchId = retryBatchId();
  if (retryListings.length) {
    queue.push({
      id: batchId,
      listings: retryListings,
      attempts: 1,
      createdAt: new Date().toISOString(),
      nextAttemptAt: new Date(Date.now() + (error.retryAfterMs || DEFAULT_RETRY_DELAY_MS)).toISOString(),
      lastError: String(error.message || error).slice(0, 500),
      lastStatus: error.status || null
    });
  }
  appendFailureRecord(failures, {
    batchId,
    attempt: 1,
    status: error.status || null,
    listingCount: listings.length,
    queuedCount: retryListings.length,
    outcome: retryListings.length ? "queued" : "already-pending-or-abandoned",
    error: String(error.message || error).slice(0, 500)
  });
  await writeRetryState(queue, failures);
  return retryListings.length;
}

async function retryPendingListings(endpointUrl, secret) {
  const { queue, failures } = await readRetryState();
  const retained = [];
  const summary = { attempted: 0, delivered: 0, pending: 0, abandoned: 0 };
  const now = Date.now();

  for (const entry of queue) {
    const nextAttemptAt = Date.parse(entry.nextAttemptAt || 0);
    if (Number.isFinite(nextAttemptAt) && nextAttemptAt > now) {
      retained.push(entry);
      continue;
    }
    summary.attempted += entry.listings.length;
    try {
      await postListings(endpointUrl, secret, entry.listings);
      summary.delivered += entry.listings.length;
      appendFailureRecord(failures, {
        batchId: entry.id,
        attempt: entry.attempts + 1,
        listingCount: entry.listings.length,
        outcome: "delivered"
      });
    } catch (error) {
      const attempts = (Number.isInteger(entry.attempts) ? entry.attempts : 1) + 1;
      if (attempts >= MAX_INGEST_ATTEMPTS) {
        const abandonedKeys = new Set(failures.abandonedKeys);
        let newlyAbandoned = 0;
        for (const listing of entry.listings) {
          const key = retryListingKey(listing);
          if (key && !abandonedKeys.has(key)) {
            abandonedKeys.add(key);
            newlyAbandoned += 1;
          } else if (!key) newlyAbandoned += 1;
        }
        failures.abandonedKeys = [...abandonedKeys];
        failures.abandonedCount += newlyAbandoned;
        summary.abandoned += newlyAbandoned;
        appendFailureRecord(failures, {
          batchId: entry.id,
          attempt: attempts,
          status: error.status || null,
          listingCount: entry.listings.length,
          outcome: "abandoned",
          error: String(error.message || error).slice(0, 500)
        });
      } else {
        retained.push({
          ...entry,
          attempts,
          nextAttemptAt: new Date(Date.now() + (error.retryAfterMs || DEFAULT_RETRY_DELAY_MS)).toISOString(),
          lastError: String(error.message || error).slice(0, 500),
          lastStatus: error.status || null
        });
        appendFailureRecord(failures, {
          batchId: entry.id,
          attempt: attempts,
          status: error.status || null,
          listingCount: entry.listings.length,
          outcome: "retry-scheduled",
          error: String(error.message || error).slice(0, 500)
        });
      }
    }
  }
  await writeRetryState(retained, failures);
  summary.pending = failures.pendingCount;
  return summary;
}

async function runScan() {
  if (lastRunStatus.running) return lastRunStatus;
  lastRunStatus = { startedAt: new Date().toISOString(), finishedAt: null, running: true, targets: {} };
  const [{ watchTargets: storedTargets }, { ingestEndpoint = "", scoutSecret = "" }] = await Promise.all([
    syncGet(["watchTargets"]), localGet(["ingestEndpoint", "scoutSecret"])
  ]);
  const watchTargets = Array.isArray(storedTargets) ? storedTargets : DEFAULT_TARGETS;
  if (!ingestEndpoint || !scoutSecret) {
    lastRunStatus.running = false;
    lastRunStatus.finishedAt = new Date().toISOString();
    lastRunStatus.error = "Configure the ingest endpoint and secret in the popup.";
    return lastRunStatus;
  }

  try {
    lastRunStatus.retry = await retryPendingListings(ingestEndpoint, scoutSecret);
  } catch (error) {
    lastRunStatus.retry = { ok: false, error: error.message };
    console.error("Deal Scout retry processing failed", error);
  }

  for (const [index, target] of watchTargets.entries()) {
    if (!target || typeof target !== "object") {
      lastRunStatus.targets[`${index}:Invalid target`] = { ok: false, error: "Stored watch target is invalid" };
      continue;
    }
    if (!target.enabled) continue;
    const key = `${index}:${target.label || "Unnamed target"}`;
    let listings = [];
    try {
      // A short gap between targets keeps consecutive create/remove pairs from
      // landing inside the same transient tab-strip state.
      if (index > 0) await sleep(1500);
      listings = await scanTarget(target);
      const ingest = await postListings(ingestEndpoint, scoutSecret, listings);
      lastRunStatus.targets[key] = { ok: true, found: listings.length, accepted: ingest.accepted || 0, dropped: ingest.dropped || 0 };
      console.info("Deal Scout target complete", target.label, lastRunStatus.targets[key]);
    } catch (error) {
      let queued = 0;
      let persistenceError = null;
      if (listings.length) {
        try {
          queued = await persistFailedListings(listings, error);
        } catch (storageError) {
          persistenceError = storageError.message;
          console.error("Deal Scout could not persist failed listings", target.label, storageError);
        }
      }
      lastRunStatus.targets[key] = {
        ok: false,
        error: error.message,
        found: listings.length,
        queued,
        ...(persistenceError ? { persistenceError } : {})
      };
      console.error("Deal Scout target failed", target.label, error);
    }
  }
  lastRunStatus.running = false;
  lastRunStatus.finishedAt = new Date().toISOString();
  return lastRunStatus;
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) runScan().catch((error) => console.error("Deal Scout alarm failed", error));
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message?.type === "scan-now") {
    runScan().then(sendResponse);
    return true;
  }
  if (message?.type === "get-status") sendResponse(lastRunStatus);
  return false;
});

initialize().catch((error) => console.error("Deal Scout initialization failed", error));
