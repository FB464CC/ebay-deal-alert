"""Small Node-backed regression tests for security-critical web API helpers."""

import base64
import hashlib
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent
TELEGRAM_MODULE = (ROOT / "web" / "api" / "telegram.js").as_posix()
URL_UTILS_MODULE = (ROOT / "chrome-extension" / "url-utils.js").as_posix()
SCOUT_MODULE = (ROOT / "web" / "api" / "scout-ingest.js").as_posix()
CONFIG_MODULE = (ROOT / "web" / "api" / "config.js").as_posix()
LEDGER_MODULE = (ROOT / "web" / "api" / "ledger.js").as_posix()
DELETION_MODULE = (ROOT / "web" / "api" / "ebay-account-deletion.js").as_posix()
HISTORY_MODULE = (ROOT / "web" / "api" / "history.js").as_posix()
INDEX_HTML = ROOT / "web" / "index.html"
BACKGROUND_JS = ROOT / "chrome-extension" / "background.js"
ROOT_CONFIG = ROOT / "config.json"
POLL_WORKFLOW = ROOT / ".github" / "workflows" / "poll.yml"


def run_node(expression):
    # Piped via stdin (node -), NOT passed as a `-e` command-line argument.
    # A script containing json.dumps()-escaped quotes/backslashes (real
    # test inputs do: HTML entities, embedded double quotes) round-trips
    # through Windows' CreateProcess argv quoting differently than POSIX
    # shells expect, and node's own argv parser can end up seeing a
    # mangled string - the exact same function called the same way via
    # stdin works correctly. Mirrors run_node_script() below.
    script = (
        f"const t=require({json.dumps(TELEGRAM_MODULE)})._test;"
        f"Promise.resolve({expression}).then(v=>process.stdout.write(JSON.stringify(v)))"
        ".catch(e=>{process.stderr.write(e.message);process.exit(2)})"
    )
    completed = subprocess.run(
        ["node", "-"], cwd=ROOT, input=script, capture_output=True, text=True, check=True
    )
    return json.loads(completed.stdout)


def run_node_script(script):
    completed = subprocess.run(
        ["node", "-"],
        cwd=ROOT,
        input=script,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(completed.stdout)


def run_telegram_handler(message, deepseek_answer="Follow-up answer"):
    script = f"""
const calls = [];
global.fetch = async (url, options = {{}}) => {{
  calls.push({{url, options}});
  if (url.includes('api.deepseek.com')) {{
    return {{
      status: 200,
      ok: true,
      json: async () => ({{choices: [{{message: {{content: {json.dumps(deepseek_answer)}}}}}]}})
    }};
  }}
  if (url.includes('api.telegram.org')) {{
    return {{status: 200, ok: true, json: async () => ({{ok: true}})}};
  }}
  throw new Error(`Unexpected fetch URL: ${{url}}`);
}};
process.env.TELEGRAM_BOT_TOKEN = '12345:test-token';
process.env.DEEPSEEK_API_KEY = 'deepseek-test-key';
process.env.TELEGRAM_WEBHOOK_SECRET = 'webhook-test-secret';
process.env.TELEGRAM_ALLOWED_CHAT_ID = '77';
const handler = require({json.dumps(TELEGRAM_MODULE)});
const req = {{
  method: 'POST',
  headers: {{'x-telegram-bot-api-secret-token': 'webhook-test-secret'}},
  body: {{message: {json.dumps(message)}}}
}};
let responseText = '';
const res = {{
  statusCode: 0,
  headers: {{}},
  setHeader(name, value) {{ this.headers[name] = value; }},
  end(value) {{ responseText = Buffer.isBuffer(value) ? value.toString('utf8') : String(value); }}
}};
Promise.resolve(handler(req, res)).then(() => {{
  process.stdout.write(JSON.stringify({{
    status: res.statusCode,
    body: JSON.parse(responseText),
    calls
  }}));
}}).catch(error => {{ process.stderr.write(error.stack); process.exit(2); }});
"""
    return run_node_script(script)


def run_api_handler(module, body, fetch_responses):
    script = f"""
const calls = [];
const responses = {json.dumps(fetch_responses)};
global.fetch = async (url, options = {{}}) => {{
  calls.push({{url, options}});
  const next = responses.shift();
  if (!next) throw new Error('Unexpected fetch call');
  return {{
    status: next.status,
    ok: next.status >= 200 && next.status < 300,
    json: async () => next.body,
    text: async () => next.text
  }};
}};
process.env.GITHUB_TOKEN = 'test-token';
process.env.GITHUB_REPO = 'owner/repo';
process.env.SETTINGS_PASSWORD = 'test-password';
const handler = require({json.dumps(module)});
const req = {{
  method: 'POST',
  headers: {{'x-settings-password': 'test-password'}},
  body: {json.dumps(body)}
}};
let responseText = '';
const res = {{
  statusCode: 0,
  headers: {{}},
  setHeader(name, value) {{ this.headers[name] = value; }},
  end(value) {{ responseText = Buffer.isBuffer(value) ? value.toString('utf8') : String(value); }}
}};
Promise.resolve(handler(req, res)).then(() => {{
  process.stdout.write(JSON.stringify({{
    status: res.statusCode,
    body: JSON.parse(responseText),
    calls
  }}));
}}).catch(error => {{ process.stderr.write(error.stack); process.exit(2); }});
"""
    return run_node_script(script)


def run_history_handler(fetch_responses):
    script = f"""
const calls = [];
const responses = {json.dumps(fetch_responses)};
global.fetch = async (url, options = {{}}) => {{
  calls.push({{url, options}});
  const next = responses.shift();
  if (!next) throw new Error('Unexpected fetch call');
  return {{
    status: next.status,
    ok: next.status >= 200 && next.status < 300,
    json: async () => next.body,
    text: async () => next.text
  }};
}};
process.env.GITHUB_TOKEN = 'test-token';
process.env.GITHUB_REPO = 'owner/repo';
process.env.SETTINGS_PASSWORD = 'test-password';
const handler = require({json.dumps(HISTORY_MODULE)});
const req = {{
  method: 'GET',
  headers: {{'x-settings-password': 'test-password'}}
}};
let responseText = '';
const res = {{
  statusCode: 0,
  headers: {{}},
  setHeader(name, value) {{ this.headers[name] = value; }},
  end(value) {{ responseText = Buffer.isBuffer(value) ? value.toString('utf8') : String(value); }}
}};
Promise.resolve(handler(req, res)).then(() => {{
  process.stdout.write(JSON.stringify({{
    status: res.statusCode,
    body: JSON.parse(responseText),
    calls
  }}));
}}).catch(error => {{ process.stderr.write(error.stack); process.exit(2); }});
"""
    return run_node_script(script)


def github_file(records, sha):
    text = "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records)
    return {"sha": sha, "content": base64.b64encode(text.encode()).decode()}


def valid_config():
    return {
        "OWNER_TIMEZONE": "America/New_York",
        "QUIET_HOURS_START": "23:00",
        "QUIET_HOURS_END": "07:00",
        "SAVED_SEARCHES": [
            {
                "id": "outerwear-mens-jacket",
                "category": "outerwear",
                "query": "men's jacket",
                "size": ["M", "L"],
                "max_price": 50,
            }
        ],
        "GRAB_ON_SIGHT_BRANDS": ["Brioni"],
        "STANDARD_BRANDS": ["Brooks Brothers"],
        "PASS_BRANDS": ["Example"],
        "CORPORATE_LOGO_KEYWORDS": ["employee"],
        "CONDITION_HARD_FAIL_KEYWORDS": ["torn"],
        "CONDITION_FLAG_KEYWORDS": ["stain"],
        "FABRIC_GOOD_KEYWORDS": ["cashmere"],
        "GENDER_EXCLUDE_KEYWORDS": ["women"],
        "FABRIC_POLY_KEYWORD": "polyester",
        "PIT_TO_PIT_CAP_INCHES": 30,
    }


def index_javascript(start_marker, end_marker):
    source = INDEX_HTML.read_text(encoding="utf-8")
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


def background_javascript(start_marker, end_marker):
    """Slice one function out of the extension service worker.

    Same source-slicing approach index_javascript() already uses. background.js
    cannot be require()'d directly: line 1 is importScripts() and the module
    calls chrome.* APIs at load time.
    """
    source = BACKGROUND_JS.read_text(encoding="utf-8")
    start = source.index(start_marker)
    end = source.index(end_marker, start)
    return source[start:end]


class TelegramUrlSafetyTests(unittest.TestCase):
    def test_meta_attributes_keep_apostrophes_inside_double_quotes(self):
        html = (
            '<meta property="og:title" content="Men\'s Zegna Suit 42R">'
            "<meta name='og:description' content='Seller said &quot;it&#x27;s clean&#x2F;ready&quot;'>"
        )
        self.assertEqual(
            run_node(f"t.metas({json.dumps(html)})"),
            [
                ["og:title", "Men's Zegna Suit 42R"],
                ["og:description", 'Seller said "it\'s clean/ready"'],
            ],
        )

    def test_price_prefers_asking_context_then_last_amount(self):
        self.assertEqual(
            run_node("t.textAskingPrice('Retails for $1,200 — asking $180 OBO')"),
            "180",
        )
        self.assertEqual(
            run_node("t.textAskingPrice('Includes a $20 case; total $275')"),
            "275",
        )

    def test_meta_price_wins_and_preserves_non_usd_currency(self):
        meta = [
            ["product:price:amount", "150"],
            ["product:price:currency", "EUR"],
        ]
        expression = (
            f"(()=>{{const p=t.extractListingPrice({json.dumps(meta)},'Retail $1200','asking $180');"
            "return [p,t.formatListingPrice(p)]})()"
        )
        self.assertEqual(
            run_node(expression),
            [{"amount": "150", "currency": "EUR"}, "EUR 150"],
        )

    def test_itemprop_price_metadata_is_extracted(self):
        html = (
            '<meta itemprop="price" content="450.00">'
            '<meta itemprop="priceCurrency" content="USD">'
        )
        expression = (
            f"(()=>{{const m=t.metas({json.dumps(html)});"
            "return t.extractListingPrice(m,'Poker chip set','No price in description')})()"
        )
        self.assertEqual(
            run_node(expression),
            {"amount": "450.00", "currency": "USD"},
        )

    def test_ebay_itemprop_span_price_beats_title_denominations(self):
        html = (
            '<span itemprop="price">US $450.00</span>'
            '<meta itemprop="priceCurrency" content="USD">'
        )
        title = "Nevada Jacks set, 100 - $25, 400 - $5, 300 - $1"
        expression = (
            f"(()=>{{const m=t.metas({json.dumps(html)});"
            f"return t.extractListingPrice(m,{json.dumps(title)},'')}})()"
        )
        self.assertEqual(
            run_node(expression),
            {"amount": "450.00", "currency": "USD"},
        )

    def test_reply_to_own_bot_message_keeps_prior_analysis_context(self):
        message = {
            "message_id": 102,
            "chat": {"id": 77},
            "from": {"id": 88, "is_bot": False},
            "text": "Would you still buy it if the seller takes $100?",
            "reply_to_message": {
                "message_id": 101,
                "chat": {"id": 77},
                "from": {"id": 12345, "is_bot": True},
                "text": "Listed price: $150\nFAIR - reasonable, not a standout",
            },
        }
        result = run_telegram_handler(message, "Yes, $100 changes this to a buy.")

        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"], {"ok": True})
        self.assertEqual(len(result["calls"]), 2)
        deepseek_request = json.loads(result["calls"][0]["options"]["body"])
        prompt = deepseek_request["messages"][0]["content"][0]["text"]
        self.assertIn("Listed price: $150", prompt)
        self.assertIn("seller takes $100", prompt)
        self.assertNotIn("response_format", deepseek_request)
        self.assertEqual(deepseek_request["thinking"], {"type": "disabled"})
        self.assertEqual(deepseek_request["max_tokens"], 512)
        self.assertIn("signal", result["calls"][0]["options"])
        telegram_request = json.loads(result["calls"][1]["options"]["body"])
        self.assertEqual(telegram_request["text"], "Yes, $100 changes this to a buy.")
        self.assertEqual(telegram_request["reply_to_message_id"], 102)

    def test_structured_deepseek_call_disables_thinking_caps_output_and_has_timeout(self):
        answer = json.dumps({"verdict": "buy"})
        script = f"""
let captured;
global.fetch = async (_url, options) => {{
  captured = options;
  return {{
    status: 200,
    ok: true,
    json: async () => ({{choices: [{{message: {{content: {json.dumps(answer)}}}}}]}})
  }};
}};
process.env.DEEPSEEK_API_KEY = 'deepseek-test-key';
const t = require({json.dumps(TELEGRAM_MODULE)})._test;
t.callDeepSeek('Return JSON', [], true).then(value => process.stdout.write(JSON.stringify({{
  value,
  body: JSON.parse(captured.body),
  hasSignal: Boolean(captured.signal)
}}))).catch(error => {{ process.stderr.write(error.stack); process.exit(2); }});
"""
        result = run_node_script(script)
        self.assertEqual(result["value"], {"verdict": "buy"})
        self.assertEqual(result["body"]["thinking"], {"type": "disabled"})
        self.assertEqual(result["body"]["max_tokens"], 2048)
        self.assertEqual(result["body"]["response_format"], {"type": "json_object"})
        self.assertTrue(result["hasSignal"])

    def test_listing_images_start_concurrently_and_keep_the_four_image_cap(self):
        script = f"""
const t = require({json.dumps(TELEGRAM_MODULE)})._test;
const started = [];
const resolvers = [];
const pending = t.fetchListingImages(['a', 'b', 'c', 'd', 'e'], (url) => {{
  started.push(url);
  return new Promise((resolve) => resolvers.push(resolve));
}});
const startedBeforeAnySettled = started.slice();
resolvers[0]({{data: 'a'}});
resolvers[1](null);
resolvers[2]({{data: 'c'}});
resolvers[3]({{data: 'd'}});
pending.then(images => process.stdout.write(JSON.stringify({{
  startedBeforeAnySettled,
  images
}}))).catch(error => {{ process.stderr.write(error.stack); process.exit(2); }});
"""
        result = run_node_script(script)
        self.assertEqual(result["startedBeforeAnySettled"], ["a", "b", "c", "d"])
        self.assertEqual(result["images"], [{"data": "a"}, {"data": "c"}, {"data": "d"}])

    def test_reply_to_own_bot_caption_is_also_a_follow_up(self):
        message = {
            "message_id": 202,
            "chat": {"id": 77},
            "from": {"id": 88, "is_bot": False},
            "text": "What if it is missing one club?",
            "reply_to_message": {
                "message_id": 201,
                "chat": {"id": 77},
                "from": {"id": 12345, "is_bot": True},
                "caption": "Golf set analysis: playable starter set at $125.",
            },
        }
        result = run_telegram_handler(message, "A missing club makes it less attractive.")

        self.assertEqual(len(result["calls"]), 2)
        deepseek_request = json.loads(result["calls"][0]["options"]["body"])
        prompt = deepseek_request["messages"][0]["content"][0]["text"]
        self.assertIn("playable starter set at $125", prompt)
        self.assertIn("missing one club", prompt)

    def test_category_uses_search_query_from_listing_url(self):
        url = "https://www.ebay.com/itm/123?_skw=golf+club+set"
        expression = (
            f"(()=>{{const q=t.searchQueryFromUrl({json.dumps(url)},'Titleist listing {url}');"
            "return [q,t.classify(q),t.classify('Titleist AP1 712 irons'),"
            "t.classify('casino poker chips'),t.classify('shirt with free shipping')]})()"
        )
        self.assertEqual(
            run_node(expression),
            ["golf club set", "golf-equipment", "golf-equipment", "poker-chips", "other"],
        )

    def test_category_falls_back_to_user_text_not_seller_metadata(self):
        url = "https://example.com/listing/123"
        expression = (
            f"(()=>{{const q=t.searchQueryFromUrl({json.dumps(url)},'golf bag {url}');"
            "return [q,t.classify(q)]})()"
        )
        self.assertEqual(run_node(expression), ["golf bag", "golf-equipment"])

    def test_counterfeit_seller_disclosures_hard_fail(self):
        expression = (
            "['replica club heads','my own version of Bottega','handmade tribute watch',"
            "'reproduction casino chips','designer dupe','Rolex homage'].map(x=>"
            "t.counterfeitListingLanguage('Clean title',x))"
        )
        self.assertEqual(run_node(expression), [True] * 6)
        self.assertFalse(
            run_node("t.counterfeitListingLanguage('Vintage genuine watch','Original box included')")
        )

    def test_every_category_prompt_treats_seller_disclosure_as_decisive(self):
        expression = (
            "['golf-equipment','poker-chips','watches','other'].map(c=>"
            "t.buildPrompt(c,'Replica item','my own version handmade tribute','September',"
            "{amount:25,currency:'USD'}).includes('Seller authenticity disclosure is decisive'))"
        )
        self.assertEqual(run_node(expression), [True] * 4)

    def test_private_and_reserved_addresses_are_rejected(self):
        addresses = ["127.0.0.1", "10.2.3.4", "100.64.0.1", "169.254.1.1", "172.16.0.1", "192.168.1.1", "198.51.100.1", "203.0.113.1", "::1", "fc00::1", "fe80::1", "::ffff:127.0.0.1"]
        self.assertEqual(run_node(f"{json.dumps(addresses)}.map(t.isPrivateIp)"), [True] * len(addresses))

    def test_public_addresses_are_allowed(self):
        addresses = ["1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"]
        self.assertEqual(run_node(f"{json.dumps(addresses)}.map(t.isPrivateIp)"), [False] * len(addresses))

    def test_literal_private_url_and_embedded_credentials_fail_closed(self):
        expression = "Promise.allSettled([t.assertPublicUrl('http://127.0.0.1/x'),t.assertPublicUrl('https://user:pass@example.com/x')]).then(x=>x.map(v=>v.status))"
        self.assertEqual(run_node(expression), ["rejected", "rejected"])

    def test_webhook_secret_comparison_requires_exact_string(self):
        expression = "[t.secretMatches('abc','abc'),t.secretMatches('abc','abd'),t.secretMatches(undefined,undefined)]"
        self.assertEqual(run_node(expression), [True, False, False])


class ExtensionUrlValidationTests(unittest.TestCase):
    def test_urls_are_normalized_and_unsafe_schemes_or_credentials_rejected(self):
        script = (
            f"const u=require({json.dumps(URL_UTILS_MODULE)});"
            "const values=[];"
            "for(const [url,opts] of [['https://example.com/path',{}],['http://example.com',{}],['ftp://example.com',{}],['https://u:p@example.com',{}],['http://example.com',{requireHttps:true}]])"
            "{try{values.push(u.normalizeUrl(url,opts))}catch(e){values.push('rejected')}}"
            "process.stdout.write(JSON.stringify(values))"
        )
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(completed.stdout), ["https://example.com/path", "http://example.com/", "rejected", "rejected", "rejected"])


class ExtensionFacebookExtractionTests(unittest.TestCase):
    """extractFacebookListingsFromHtml() IS the Facebook scan after the
    tab->fetch rewrite (it replaced the content script that used to do this in
    a real tab, now deleted), and had no test at all."""

    def _extract(self, html):
        function_source = background_javascript(
            "function extractFacebookListingsFromHtml(html) {",
            "// Real live complaint: opening/closing a real Chrome tab",
        )
        script = (
            f"{function_source}\n"
            f"process.stdout.write(JSON.stringify(extractFacebookListingsFromHtml({json.dumps(html)})))"
        )
        return run_node_script(script)

    @staticmethod
    def _blob(payload):
        return f'<script type="application/json" data-sjs>{json.dumps(payload)}</script>'

    def test_walks_nested_hydration_blobs_and_normalizes_fields(self):
        node = {
            "id": 4242,
            "marketplace_listing_title": "Full golf set with bag",
            "listing_price": {"amount": "$185.00"},
            "primary_listing_photo": {"image": {"uri": "https://scontent.test/a.jpg"}},
            "location": {"reverse_geocode": {"city": "Irmo", "state": "SC"}},
        }
        html = (
            "<html>"
            + self._blob({"require": [["ScheduledServerJS", "handle", [{"result": {"edges": [{"node": node}]}}]]]})
            + '<script type="application/json">not json at all</script>'
            + "</html>"
        )
        self.assertEqual(self._extract(html), [{
            "platform": "facebook",
            "itemId": "4242",
            "title": "Full golf set with bag",
            "price": 185,
            "itemWebUrl": "https://www.facebook.com/marketplace/item/4242/",
            "imageUrl": "https://scontent.test/a.jpg",
            "description": "Location: Irmo, SC",
        }])

    def test_duplicate_ids_across_blobs_are_emitted_once(self):
        node = {"id": "7", "marketplace_listing_title": "Irons", "listing_price": {"amount": 90}}
        html = self._blob({"a": [node]}) + self._blob({"b": {"c": node}})
        self.assertEqual([x["itemId"] for x in self._extract(html)], ["7"])

    def test_unpriced_untitled_and_zero_price_listings_are_dropped(self):
        html = self._blob({"nodes": [
            {"id": "1", "marketplace_listing_title": "No price key"},
            {"id": "2", "marketplace_listing_title": "Free", "listing_price": {"amount": 0}},
            {"id": "3", "marketplace_listing_title": "", "listing_price": {"amount": 50}},
            {"id": "", "marketplace_listing_title": "No id", "listing_price": {"amount": 50}},
            {"id": "5", "marketplace_listing_title": "Good", "listing_price": {"amount": "1,250"}},
        ]})
        listings = self._extract(html)
        self.assertEqual([x["itemId"] for x in listings], ["5"])
        self.assertEqual(listings[0]["price"], 1250)

    def test_partial_location_does_not_produce_a_half_written_description(self):
        html = self._blob({"n": {
            "id": "9", "marketplace_listing_title": "Wedge", "listing_price": {"amount": 20},
            "location": {"reverse_geocode": {"city": "Chapin"}},
        }})
        self.assertEqual(self._extract(html)[0]["description"], "")

    def test_stalled_facebook_fetch_is_aborted(self):
        function_source = background_javascript(
            "const FACEBOOK_FETCH_TIMEOUT_MS = 20000;",
            "\nasync function scanTarget",
        )
        script = (
            "const FACEBOOK_BLOCKED_PATH_RE=/$a/;"
            "const extractFacebookListingsFromHtml=()=>[];"
            "let aborted=false;"
            "global.fetch=(_url,options)=>new Promise((_resolve,reject)=>{"
            "options.signal.addEventListener('abort',()=>{"
            "aborted=options.signal.aborted;const error=new Error('aborted');"
            "error.name='AbortError';reject(error);},{once:true});});"
            + function_source
            + "\nscanFacebookTargetViaFetch({platform:'facebook'},"
            "'https://www.facebook.com/marketplace/category/search/',5)"
            ".then(()=>{throw new Error('expected timeout')},error=>{"
            "process.stdout.write(JSON.stringify({message:error.message,aborted}));});"
        )
        self.assertEqual(
            run_node_script(script),
            {"message": "Facebook search request timed out after 5ms", "aborted": True},
        )


class ExtensionConfigContractTests(unittest.TestCase):
    def test_every_shipped_target_has_one_enabled_matching_saved_search(self):
        query_source = background_javascript(
            "const GOLF_QUERIES =",
            "// Stable per-default id",
        )
        queries = run_node_script(
            "const GOLF_ORIGIN={radius:65};"
            + query_source
            + "process.stdout.write(JSON.stringify({golf:GOLF_QUERIES,poker:POKER_QUERIES}));"
        )
        config = json.loads(ROOT_CONFIG.read_text(encoding="utf-8"))

        def clean_query(search):
            return search.get("query", "").split(" -", 1)[0].strip()

        for category, target_queries in (
            # Owner 12-02: GOLF_QUERIES now carries the car targets.
            ("car-electronics", queries["golf"]),
            ("poker-chips", queries["poker"]),
        ):
            for query in target_queries:
                matches = [
                    search
                    for search in config["SAVED_SEARCHES"]
                    if search.get("enabled", True)
                    and "facebook" in (search.get("platforms") or [])
                    and clean_query(search) == query
                ]
                self.assertEqual(len(matches), 1, query)
                self.assertEqual(matches[0].get("category"), category, query)


class ExtensionFocusContractTests(unittest.TestCase):
    """Regression for a silent failure: the Scout matcher only considers the
    bot's FOCUSED searches, but the older contract test above checked every
    ENABLED search. Four of nine golf targets matched only searches that had
    left focus, so every listing they found deferred forever (the queue sat at
    104 rows that never drained) while the extension kept spending Facebook
    requests on them."""

    def test_every_shipped_target_matches_a_focused_saved_search(self):
        query_source = background_javascript(
            "const GOLF_QUERIES =",
            "// Stable per-default id",
        )
        queries = run_node_script(
            "const GOLF_ORIGIN={radius:65};"
            + query_source
            + "process.stdout.write(JSON.stringify({golf:GOLF_QUERIES,poker:POKER_QUERIES}));"
        )
        config = json.loads(ROOT_CONFIG.read_text(encoding="utf-8"))
        focus = set(config.get("FOCUS_SEARCH_IDS") or [])
        if not focus:
            self.skipTest("no FOCUS_SEARCH_IDS: every enabled search is in play")

        def clean_query(search):
            return search.get("query", "").split(" -", 1)[0].strip()

        shipped = list(queries["golf"]) + list(queries["poker"])
        self.assertTrue(shipped, "extension ships no targets at all")
        for query in shipped:
            matches = [
                search["id"]
                for search in config["SAVED_SEARCHES"]
                if search.get("enabled", True)
                and search.get("id") in focus
                and "facebook" in (search.get("platforms") or [])
                and clean_query(search) == query
            ]
            self.assertTrue(
                matches,
                f"Facebook target {query!r} matches no FOCUSED saved search, so every "
                "listing it finds would defer forever",
            )

    def test_poker_is_not_scanned_while_focus_is_golf_only(self):
        query_source = background_javascript(
            "const GOLF_QUERIES =",
            "// Stable per-default id",
        )
        queries = run_node_script(
            "const GOLF_ORIGIN={radius:65};"
            + query_source
            + "process.stdout.write(JSON.stringify({golf:GOLF_QUERIES,poker:POKER_QUERIES}));"
        )
        config = json.loads(ROOT_CONFIG.read_text(encoding="utf-8"))
        focus = set(config.get("FOCUS_SEARCH_IDS") or [])
        if focus and not any(
            s.get("id") in focus and s.get("category") == "poker-chips"
            for s in config["SAVED_SEARCHES"]
        ):
            self.assertEqual(queries["poker"], [])


class ExtensionNeverOpensFacebookTabsTests(unittest.TestCase):
    """The owner turned the extension off because Facebook tabs kept opening and
    closing all day. Facebook targets must be scanned with a background fetch:
    no tab, no window, nothing visible. Only the non-Facebook "generic-og" page
    type is allowed to open a tab, and no shipped default target uses it."""

    def _opened_by(self, parser, platform):
        scan_source = background_javascript("async function scanTarget", "\nfunction retryDelayMs")
        script = (
            "const opened=[];"
            "const DealScoutUrls={normalizeUrl:(u)=>u};"
            "const sleep=async()=>{};"
            "const waitForTab=async()=>{};"
            "const withTabRetry=async(fn)=>fn();"
            "const getScanWindowId=async()=>{opened.push('window');return 1;};"
            "const scanFacebookTargetViaFetch=async()=>[];"
            "const chrome={tabs:{create:async()=>{opened.push('tab');return {id:7};},remove:async()=>{}},"
            "windows:{create:async()=>{opened.push('window');return {id:2};}},"
            "scripting:{executeScript:async()=>[]}};"
            + scan_source
            + "(async()=>{await scanTarget({platform:%s,parser:%s,"
            "searchUrl:'https://www.facebook.com/marketplace/category/search/?query=golf'});"
            "process.stdout.write(JSON.stringify(opened));})();"
            % (json.dumps(platform), json.dumps(parser))
        )
        return run_node_script(script)

    def test_facebook_scans_never_open_a_tab_or_window(self):
        for parser in ("facebook-json", None, "anything-unrecognised"):
            with self.subTest(parser=parser):
                self.assertEqual(self._opened_by(parser, "facebook"), [])

    def test_control_the_tab_path_is_detected_for_generic_og(self):
        # Proves the harness can see a tab open, so the test above is not vacuous.
        self.assertIn("tab", self._opened_by("generic-og", "other"))

    def test_no_shipped_default_target_uses_the_tab_path(self):
        source = BACKGROUND_JS.read_text(encoding="utf-8")
        block = source[source.index("const DEFAULT_TARGETS = ["): source.index("let lastRunStatus")]
        self.assertNotIn("generic-og", block)
        self.assertIn('parser: "facebook-json"', block)


class ScoutIngestValidationTests(unittest.TestCase):
    def test_duplicate_items_are_removed_against_queue_and_request(self):
        script = (
            f"const t=require({json.dumps(SCOUT_MODULE)})._test;"
            "const a={platform:' Facebook ',itemId:' 1 ',title:'A',price:1,itemWebUrl:'https://example.com/1',imageUrl:'',description:''};"
            "const b={...a,title:'duplicate'};const c={...a,itemId:'2'};"
            "const old=[JSON.stringify({...a,platform:'facebook',itemId:'1'})];"
            "process.stdout.write(JSON.stringify(t.withoutDuplicates([a,b,c],old).map(x=>x.itemId.trim())))"
        )
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(completed.stdout), ["2"])

    def test_duplicate_items_are_removed_against_durable_seen_keys(self):
        script = (
            f"const t=require({json.dumps(SCOUT_MODULE)})._test;"
            "const a={platform:'facebook',itemId:'1'};const b={...a,itemId:'2'};"
            "const durable=new Set(['facebook:1']);"
            "process.stdout.write(JSON.stringify(t.withoutDuplicates([a,b],[],durable).map(x=>x.itemId)))"
        )
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(completed.stdout), ["2"])

    def test_seen_database_lookup_uses_platform_namespaced_item_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "seen.db"
            connection = sqlite3.connect(database_path)
            connection.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
            connection.executemany(
                "INSERT INTO seen (item_id, seen_at) VALUES (?, '2026-08-31')",
                [("facebook:1",), ("poshmark:1",)],
            )
            connection.commit()
            connection.close()
            script = (
                f"const t=require({json.dumps(SCOUT_MODULE)})._test;"
                f"const found=[...t.findSeenKeysInDatabase({json.dumps(database_path.as_posix())},"
                "['facebook:1','facebook:2'])].sort();"
                "process.stdout.write(JSON.stringify(found))"
            )
            completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(completed.stdout), ["facebook:1"])

    def test_seen_dedup_happens_before_full_queue_rejection(self):
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "seen.db"
            connection = sqlite3.connect(database_path)
            connection.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
            connection.execute(
                "INSERT INTO seen (item_id, seen_at) VALUES ('facebook:1', '2026-08-31')"
            )
            connection.commit()
            connection.close()
            database_content = base64.b64encode(database_path.read_bytes()).decode()
        queue_content = base64.b64encode(("{}\n" * 2000).encode()).decode()
        listing = {
            "platform": "facebook",
            "itemId": "1",
            "title": "Already handled",
            "price": 10,
            "itemWebUrl": "https://example.com/1",
            "imageUrl": "",
            "description": "",
        }
        script = f"""
const calls = [];
const responses = [
  {{status: 200, body: {{sha: 'seen-sha', encoding: 'base64', content: {json.dumps(database_content)}}}}},
  {{status: 200, body: {{sha: 'queue-sha', content: {json.dumps(queue_content)}}}}}
];
global.fetch = async (url, options = {{}}) => {{
  calls.push(url);
  const next = responses.shift();
  return {{status: next.status, ok: true, json: async () => next.body}};
}};
process.env.GITHUB_TOKEN = 'test-token';
process.env.GITHUB_REPO = 'owner/repo';
process.env.SCOUT_INGEST_SECRET = 'test-secret';
const handler = require({json.dumps(SCOUT_MODULE)});
const req = {{method: 'POST', headers: {{'x-scout-secret': 'test-secret'}}, body: {{listings: [{json.dumps(listing)}]}}}};
let responseText = '';
const res = {{statusCode: 0, headers: {{}}, setHeader(name, value) {{this.headers[name] = value;}}, end(value) {{responseText = value.toString('utf8');}}}};
Promise.resolve(handler(req, res)).then(() => process.stdout.write(JSON.stringify({{
  status: res.statusCode, body: JSON.parse(responseText), calls
}}))).catch(error => {{process.stderr.write(error.stack);process.exit(2);}});
"""
        result = run_node_script(script)
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"]["accepted"], 0)
        self.assertEqual(result["body"]["duplicates"], 1)
        self.assertEqual(result["body"]["capacityDropped"], 0)
        self.assertTrue(result["calls"][0].endswith("/contents/scout_seen.db"))
        self.assertTrue(result["calls"][1].endswith("/contents/scout_queue.jsonl"))

    def test_queue_full_response_includes_retry_after_contract(self):
        script = (
            f"const t=require({json.dumps(SCOUT_MODULE)})._test;"
            "let text='';const res={statusCode:0,headers:{},setHeader(k,v){this.headers[k]=v},"
            "end(v){text=v.toString('utf8')}};"
            "t.sendQueueFull(res,{error:'full'});"
            "process.stdout.write(JSON.stringify({status:res.statusCode,headers:res.headers,body:JSON.parse(text)}))"
        )
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        result = json.loads(completed.stdout)
        self.assertEqual(result["status"], 429)
        self.assertEqual(result["headers"]["Retry-After"], "600")
        self.assertEqual(result["body"]["retryAfterSeconds"], 600)

    def test_existing_lines_reads_resolved_text_not_raw_base64_content(self):
        script = (
            f"const t=require({json.dumps(SCOUT_MODULE)})._test;"
            "process.stdout.write(JSON.stringify(["
            "t.existingLines(null),"
            "t.existingLines({text:'a\\nb\\n\\n  \\nc'}),"
            "t.existingLines({text:''})"
            "]))"
        )
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(completed.stdout), [[], ["a", "b", "c"], []])

    def test_oversized_queue_follows_download_url_instead_of_being_wiped(self):
        # Real bug this guards: GitHub's Contents API only inlines `content`
        # for files <=1MB - past that it returns 200 with encoding:"none", an
        # EMPTY content string and a download_url. The live queue measures
        # ~730 bytes/row, so the MAX_QUEUE_LINES=2000 cap permits ~1.46MB.
        # Reading it as empty defeated every duplicate check, skipped the
        # queue-full 429 gate, and made the PUT replace the WHOLE queue with
        # only this request's listings - with a 200 OK response.
        with tempfile.TemporaryDirectory() as directory:
            database_path = Path(directory) / "seen.db"
            connection = sqlite3.connect(database_path)
            connection.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
            connection.commit()
            connection.close()
            database_content = base64.b64encode(database_path.read_bytes()).decode()

        download_url = "https://raw.githubusercontent.test/owner/repo/scout_queue.jsonl"
        queued = [
            {"platform": "facebook", "itemId": "already-queued", "title": "Kept"},
            {"platform": "facebook", "itemId": "also-queued", "title": "Also kept"},
        ]
        raw_text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in queued)
        # One brand-new listing plus one that is already sitting in the queue.
        listings = [
            {"platform": "facebook", "itemId": "brand-new", "title": "New", "price": 10,
             "itemWebUrl": "https://example.com/new", "imageUrl": "", "description": ""},
            {"platform": "facebook", "itemId": "already-queued", "title": "Kept", "price": 20,
             "itemWebUrl": "https://example.com/dup", "imageUrl": "", "description": ""},
        ]
        big_file = {
            "sha": "queue-sha", "encoding": "none", "content": "", "download_url": download_url,
        }
        script = f"""
const calls = [];
const responses = [
  {{status: 200, body: {{sha: 'seen-sha', encoding: 'base64', content: {json.dumps(database_content)}}}}},
  {{status: 200, body: {json.dumps(big_file)}}},
  {{status: 200, text: {json.dumps(raw_text)}}},
  {{status: 200, body: {json.dumps(big_file)}}},
  {{status: 200, text: {json.dumps(raw_text)}}},
  {{status: 200, body: {{content: {{sha: 'saved'}}}}}}
];
global.fetch = async (url, options = {{}}) => {{
  calls.push({{url, options}});
  const next = responses.shift();
  if (!next) throw new Error('Unexpected fetch call');
  return {{status: next.status, ok: true, json: async () => next.body, text: async () => next.text}};
}};
process.env.GITHUB_TOKEN = 'test-token';
process.env.GITHUB_REPO = 'owner/repo';
process.env.SCOUT_INGEST_SECRET = 'test-secret';
const handler = require({json.dumps(SCOUT_MODULE)});
const req = {{method: 'POST', headers: {{'x-scout-secret': 'test-secret'}}, body: {{listings: {json.dumps(listings)}}}}};
let responseText = '';
const res = {{statusCode: 0, headers: {{}}, setHeader(name, value) {{this.headers[name] = value;}}, end(value) {{responseText = value.toString('utf8');}}}};
Promise.resolve(handler(req, res)).then(() => process.stdout.write(JSON.stringify({{
  status: res.statusCode, body: JSON.parse(responseText), calls
}}))).catch(error => {{process.stderr.write(error.stack);process.exit(2);}});
"""
        result = run_node_script(script)
        self.assertEqual(result["status"], 200)
        # The already-queued listing was recognised as a duplicate, which is
        # only possible if the >1MB queue was actually read.
        self.assertEqual(result["body"]["accepted"], 1)
        self.assertEqual(result["body"]["duplicates"], 1)
        self.assertEqual(result["body"]["queueLines"], 3)
        self.assertEqual(result["calls"][2]["url"], download_url)
        put = result["calls"][-1]
        self.assertEqual(put["options"]["method"], "PUT")
        written = base64.b64decode(json.loads(put["options"]["body"])["content"]).decode()
        written_ids = [json.loads(line)["itemId"] for line in written.splitlines()]
        self.assertEqual(written_ids, ["already-queued", "also-queued", "brand-new"])

    def test_listing_urls_reject_credentials_and_non_http_schemes(self):
        base = {"platform": "facebook", "itemId": "1", "title": "A", "price": 1, "itemWebUrl": "https://example.com/1", "imageUrl": "", "description": ""}
        payload = json.dumps(base)
        expression = (
            f"(()=>{{const s=require({json.dumps(SCOUT_MODULE)})._test;const a={payload};"
            "const good=s.validateListing(a,0);"
            "const badScheme=s.validateListing({...a,itemWebUrl:'file:///etc/passwd'},0);"
            "const badAuth=s.validateListing({...a,imageUrl:'https://user:pass@example.com/x'},0);"
            "return [good,badScheme,badAuth]})()"
        )
        script = f"Promise.resolve({expression}).then(v=>process.stdout.write(JSON.stringify(v)))"
        completed = subprocess.run(["node", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        values = json.loads(completed.stdout)
        self.assertIsNone(values[0])
        self.assertIn("HTTP(S)", values[1])
        self.assertIn("HTTP(S)", values[2])


class ConfigApiTests(unittest.TestCase):
    def test_repeated_bad_passwords_trigger_per_ip_backoff(self):
        script = f"""
process.env.GITHUB_TOKEN='test-token';process.env.GITHUB_REPO='owner/repo';process.env.SETTINGS_PASSWORD='right';delete process.env.NTFY_TOPIC;
const handler=require({json.dumps(CONFIG_MODULE)});
const invoke=async()=>{{let text='';const res={{statusCode:0,headers:{{}},setHeader(k,v){{this.headers[k]=v}},end(v){{text=v.toString('utf8')}}}};await handler({{method:'GET',headers:{{'x-settings-password':'wrong','x-forwarded-for':'203.0.113.4'}}}},res);return {{status:res.statusCode,headers:res.headers}}}};
(async()=>{{const results=[];for(let i=0;i<4;i++)results.push(await invoke());process.stdout.write(JSON.stringify(results))}})().catch(e=>{{process.stderr.write(e.stack);process.exit(2)}});
"""
        results = run_node_script(script)
        self.assertEqual([result["status"] for result in results], [401, 401, 401, 429])
        self.assertEqual(results[2]["headers"]["Retry-After"], "1")

    def test_saved_search_and_keyword_fields_are_strictly_validated(self):
        cases = []

        body = valid_config()
        body["SAVED_SEARCHES"][0]["query"] = "   "
        cases.append((body, "SAVED_SEARCHES[0].query must be a non-empty string"))

        body = valid_config()
        del body["SAVED_SEARCHES"][0]["max_price"]
        cases.append((body, "SAVED_SEARCHES[0].max_price must be a non-negative finite number"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["max_price"] = -1
        cases.append((body, "SAVED_SEARCHES[0].max_price must be a non-negative finite number"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["max_price"] = float("inf")
        cases.append((body, "SAVED_SEARCHES[0].max_price must be a non-negative finite number"))

        body = valid_config()
        body["STANDARD_BRANDS"].append(42)
        cases.append((body, "STANDARD_BRANDS[1] must be a string"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["size"] = "M"
        cases.append((body, "SAVED_SEARCHES[0].size must be a string array or null"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["size"] = ["M", 42]
        cases.append((body, "SAVED_SEARCHES[0].size[1] must be a string"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["profile"] = "turbo"
        cases.append((body, "SAVED_SEARCHES[0].profile must be fast or slow"))

        body = valid_config()
        body["SAVED_SEARCHES"][0]["platforms"] = ["ebay", "made-up-market"]
        cases.append((body, "SAVED_SEARCHES[0].platforms contains unknown platform made-up-market"))

        body = valid_config()
        body["SAVED_SEARCHES"].append({
            **body["SAVED_SEARCHES"][0],
            "id": "outerwear-mens-jacket-copy",
        })
        cases.append((body, "SAVED_SEARCHES[1].query duplicates active search outerwear-mens-jacket"))

        body = valid_config()
        body["SAVED_SEARCHES"][0].update({
            "id": "golf-club-set",
            "category": "golf-equipment",
            "query": "golf club set",
            "max_price": 301,
        })
        cases.append((body, "SAVED_SEARCHES[0].max_price exceeds golf-equipment hard gate 300"))

        for body, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                result = run_api_handler(
                    CONFIG_MODULE, {"config": body, "baseSha": "base-sha"}, []
                )
                self.assertEqual(result["status"], 400)
                self.assertEqual(result["body"]["error"], expected_error)
                self.assertEqual(result["calls"], [])

    def test_config_write_merges_unmodeled_current_keys(self):
        body = valid_config()
        body["PIT_TO_PIT_CAP_INCHES"] = 31
        current = valid_config()
        current["RUN_BUDGET_SECONDS"] = 390
        result = run_api_handler(
            CONFIG_MODULE,
            {"config": body, "baseSha": "base-sha"},
            [
                {"status": 200, "body": github_file([current], "base-sha") | {"content": base64.b64encode(json.dumps(current).encode()).decode()}},
                {"status": 200, "body": {"content": {"sha": "saved-sha"}}},
            ],
        )

        self.assertEqual(result["status"], 200)
        self.assertEqual([call["options"].get("method") for call in result["calls"]], ["GET", "PUT"])
        put = json.loads(result["calls"][1]["options"]["body"])
        saved = json.loads(base64.b64decode(put["content"]))
        self.assertEqual(put["sha"], "base-sha")
        self.assertEqual(saved["RUN_BUDGET_SECONDS"], 390)
        self.assertEqual(saved["PIT_TO_PIT_CAP_INCHES"], 31)
        self.assertEqual(result["body"]["sha"], "saved-sha")

    def test_config_write_rejects_stale_snapshot_without_put(self):
        current = valid_config()
        current_file = {
            "sha": "fresh-sha",
            "content": base64.b64encode(json.dumps(current).encode()).decode(),
        }
        result = run_api_handler(
            CONFIG_MODULE,
            {"config": valid_config(), "baseSha": "stale-sha"},
            [{"status": 200, "body": current_file}],
        )
        self.assertEqual(result["status"], 409)
        self.assertIn("changed since you loaded it", result["body"]["error"])
        self.assertEqual(len(result["calls"]), 1)

    def test_config_write_does_not_retry_a_put_conflict(self):
        current = valid_config()
        current_file = {
            "sha": "base-sha",
            "content": base64.b64encode(json.dumps(current).encode()).decode(),
        }
        result = run_api_handler(
            CONFIG_MODULE,
            {"config": valid_config(), "baseSha": "base-sha"},
            [
                {"status": 200, "body": current_file},
                {"status": 409, "body": {"message": "conflict"}},
            ],
        )
        self.assertEqual(result["status"], 409)
        self.assertIn("changed while you were saving", result["body"]["error"])
        self.assertEqual(len(result["calls"]), 2)


class HistoryApiTests(unittest.TestCase):
    def test_inline_base64_content_is_decoded(self):
        records = [{"item_id": "older"}, {"item_id": "newer"}]
        text = "".join(json.dumps(record) + "\n" for record in records)
        result = run_history_handler([
            {
                "status": 200,
                "body": {
                    "encoding": "base64",
                    "content": base64.b64encode(text.encode()).decode(),
                },
            }
        ])

        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"], {"history": list(reversed(records)), "skipped": 0})
        self.assertEqual(len(result["calls"]), 1)
        self.assertEqual(
            result["calls"][0]["url"],
            "https://api.github.com/repos/owner/repo/contents/alerts_log.jsonl",
        )

    def test_missing_inline_content_follows_download_url(self):
        download_url = "https://raw.githubusercontent.test/owner/repo/alerts_log.jsonl"
        records = [{"item_id": "large-file-record"}]
        raw_text = json.dumps(records[0]) + "\n"
        result = run_history_handler([
            {
                "status": 200,
                "body": {
                    "encoding": "none",
                    "content": None,
                    "download_url": download_url,
                },
            },
            {"status": 200, "text": raw_text},
        ])

        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"], {"history": records, "skipped": 0})
        self.assertEqual([call["url"] for call in result["calls"]], [
            "https://api.github.com/repos/owner/repo/contents/alerts_log.jsonl",
            download_url,
        ])

    def test_missing_content_and_download_url_returns_clear_error(self):
        result = run_history_handler([
            {
                "status": 200,
                "body": {"encoding": "none", "content": None},
            }
        ])

        self.assertEqual(result["status"], 502)
        self.assertEqual(
            result["body"]["error"],
            "alerts_log.jsonl has no inline content and no download_url - "
            "unexpected GitHub API response shape",
        )
        self.assertEqual(len(result["calls"]), 1)


class EbayAccountDeletionApiTests(unittest.TestCase):
    def test_public_get_challenge_does_not_require_ebay_api_credentials(self):
        challenge = "challenge-123"
        token = "verification-token"
        endpoint = "https://example.vercel.app/api/ebay-account-deletion"
        script = f"""
process.env.EBAY_DELETION_VERIFICATION_TOKEN = {json.dumps(token)};
process.env.EBAY_DELETION_ENDPOINT_URL = {json.dumps(endpoint)};
delete process.env.EBAY_CLIENT_ID;
delete process.env.EBAY_CLIENT_SECRET;
const handler = require({json.dumps(DELETION_MODULE)});
const req = {{method:'GET',headers:{{}},query:{{challenge_code:{json.dumps(challenge)}}},url:'/?challenge_code=x'}};
let text='';
const res={{statusCode:0,setHeader(){{}},end(value){{text=value.toString('utf8')}}}};
Promise.resolve(handler(req,res)).then(()=>process.stdout.write(JSON.stringify({{status:res.statusCode,body:JSON.parse(text)}})));
"""
        result = run_node_script(script)
        expected = hashlib.sha256(f"{challenge}{token}{endpoint}".encode()).hexdigest()
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"], {"challengeResponse": expected})

    def test_signed_notification_round_trips_with_ebay_public_key(self):
        script = f"""
const crypto=require('crypto');
const {{publicKey,privateKey}}=crypto.generateKeyPairSync('ec',{{namedCurve:'prime256v1'}});
const body={{notification:{{data:{{userId:'user-123'}}}}}};
const signer=crypto.createSign('sha1');signer.update(JSON.stringify(body));signer.end();
const signature=signer.sign(privateKey,'base64');
const header=Buffer.from(JSON.stringify({{alg:'ecdsa',digest:'SHA1',kid:'real-key',signature}})).toString('base64');
const key=publicKey.export({{type:'spki',format:'pem'}}).replace(/\\r?\\n/g,'');
const calls=[];
const responses=[
  {{status:200,body:{{access_token:'app-token',expires_in:7200}}}},
  {{status:200,body:{{key,algorithm:'ECDSA',digest:'SHA1'}}}}
];
global.fetch=async(url,options={{}})=>{{calls.push(url);const next=responses.shift();return {{status:next.status,ok:true,json:async()=>next.body}}}};
process.env.EBAY_DELETION_VERIFICATION_TOKEN='verification-token';
process.env.EBAY_DELETION_ENDPOINT_URL='https://example.test/api/ebay-account-deletion';
process.env.EBAY_CLIENT_ID='client';process.env.EBAY_CLIENT_SECRET='secret';
const handler=require({json.dumps(DELETION_MODULE)});
const req={{method:'POST',headers:{{'x-ebay-signature':header,'x-forwarded-for':'203.0.113.8'}},body}};
let text='';const res={{statusCode:0,headers:{{}},setHeader(k,v){{this.headers[k]=v}},end(v){{text=v.toString('utf8')}}}};
Promise.resolve(handler(req,res)).then(()=>process.stdout.write(JSON.stringify({{status:res.statusCode,body:JSON.parse(text),calls}}))).catch(e=>{{process.stderr.write(e.stack);process.exit(2)}});
"""
        result = run_node_script(script)
        self.assertEqual(result["status"], 200)
        self.assertEqual(result["body"], {"ok": True})
        self.assertEqual(len(result["calls"]), 2)

    def test_unknown_key_id_is_negative_cached_and_returns_precondition_failed(self):
        script = f"""
const calls=[];
const responses=[
  {{status:200,body:{{access_token:'app-token',expires_in:7200}}}},
  {{status:404,body:{{message:'not found'}}}}
];
global.fetch=async(url,options={{}})=>{{calls.push(url);const next=responses.shift();return {{status:next.status,ok:next.status<400,json:async()=>next.body}}}};
process.env.EBAY_DELETION_VERIFICATION_TOKEN='verification-token';
process.env.EBAY_DELETION_ENDPOINT_URL='https://example.test/api/ebay-account-deletion';
process.env.EBAY_CLIENT_ID='client';process.env.EBAY_CLIENT_SECRET='secret';
const handler=require({json.dumps(DELETION_MODULE)});
const header=Buffer.from(JSON.stringify({{alg:'ecdsa',digest:'SHA1',kid:'unknown-key',signature:'AA=='}})).toString('base64');
const invoke=async()=>{{let text='';const req={{method:'POST',headers:{{'x-ebay-signature':header,'x-forwarded-for':'203.0.113.9'}},body:{{notification:{{data:{{userId:'u'}}}}}}}};const res={{statusCode:0,setHeader(){{}},end(v){{text=v.toString('utf8')}}}};await handler(req,res);return res.statusCode}};
(async()=>{{const statuses=[await invoke(),await invoke()];process.stdout.write(JSON.stringify({{statuses,calls}}))}})().catch(e=>{{process.stderr.write(e.stack);process.exit(2)}});
"""
        result = run_node_script(script)
        self.assertEqual(result["statuses"], [412, 412])
        self.assertEqual(len(result["calls"]), 2)


class LedgerApiTests(unittest.TestCase):
    def test_prices_must_be_null_or_non_negative_finite_numbers(self):
        for field in ("bought_price", "sold_price"):
            for value in (-1, float("inf"), ""):
                with self.subTest(field=field, value=value):
                    result = run_api_handler(
                        LEDGER_MODULE, {"item_id": "123", field: value}, []
                    )
                    self.assertEqual(result["status"], 400)
                    self.assertEqual(
                        result["body"]["error"],
                        f"{field} must be a non-negative number or null",
                    )

    def test_ledger_conflict_refetches_and_reapplies_entry_merge(self):
        first_ledger = [{"item_id": "1", "title": "Original", "bought_price": 25}]
        concurrent_ledger = [
            {"item_id": "1", "title": "Concurrent", "bought_price": 25},
            {"item_id": "2", "title": "Other", "bought_price": 10},
        ]
        result = run_api_handler(
            LEDGER_MODULE,
            {"item_id": "1", "sold_price": 40, "sold_platform": "eBay"},
            [
                {"status": 200, "body": github_file(first_ledger, "old-sha")},
                {"status": 409, "body": {"message": "conflict"}},
                {"status": 200, "body": github_file(concurrent_ledger, "fresh-sha")},
                {"status": 200, "body": {"content": {"sha": "saved"}}},
            ],
        )

        self.assertEqual(result["status"], 200)
        self.assertEqual([call["options"].get("method") for call in result["calls"]], ["GET", "PUT", "GET", "PUT"])
        second_put = json.loads(result["calls"][3]["options"]["body"])
        self.assertEqual(second_put["sha"], "fresh-sha")
        saved_text = base64.b64decode(second_put["content"]).decode()
        saved_ledger = [json.loads(line) for line in saved_text.splitlines()]
        self.assertEqual(
            saved_ledger,
            [
                {
                    "item_id": "1",
                    "title": "Concurrent",
                    "bought_price": 25,
                    "sold_price": 40,
                    "sold_platform": "eBay",
                },
                {"item_id": "2", "title": "Other", "bought_price": 10},
            ],
        )
        self.assertEqual(result["body"], saved_ledger)

    def test_oversized_ledger_follows_download_url_instead_of_being_overwritten(self):
        # Real bug this guards: GitHub's Contents API only inlines `content`
        # for files <=1MB - past that it returns 200 with encoding:"none", an
        # EMPTY content string and a download_url. Buffer.from("", "base64") is
        # an empty buffer, not an error, so parseLedger() used to return [] and
        # the PUT below rewrote the file from that empty list - replacing the
        # ENTIRE ledger with the single entry being saved. ledger.jsonl grows
        # unbounded (one row per bought/sold item, never pruned).
        download_url = "https://raw.githubusercontent.test/owner/repo/ledger.jsonl"
        existing = [
            {"item_id": "1", "title": "Kept", "bought_price": 25},
            {"item_id": "2", "title": "Also kept", "bought_price": 10},
        ]
        raw_text = "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in existing)
        result = run_api_handler(
            LEDGER_MODULE,
            {"item_id": "3", "title": "New", "bought_price": 5},
            [
                {
                    "status": 200,
                    "body": {"sha": "big-sha", "encoding": "none", "content": "", "download_url": download_url},
                },
                {"status": 200, "text": raw_text},
                {"status": 200, "body": {"content": {"sha": "saved"}}},
            ],
        )

        self.assertEqual(result["status"], 200)
        self.assertEqual([call["url"] for call in result["calls"]][1], download_url)
        put = json.loads(result["calls"][2]["options"]["body"])
        self.assertEqual(put["sha"], "big-sha")
        saved = [json.loads(line) for line in base64.b64decode(put["content"]).decode().splitlines()]
        self.assertEqual(saved, existing + [{"item_id": "3", "title": "New", "bought_price": 5}])

    def test_oversized_ledger_without_download_url_fails_loudly(self):
        result = run_api_handler(
            LEDGER_MODULE,
            {"item_id": "3"},
            [{"status": 200, "body": {"sha": "big-sha", "encoding": "none", "content": ""}}],
        )
        self.assertEqual(result["status"], 502)
        self.assertEqual(result["body"]["error"], "ledger.jsonl has no inline content and no download_url")


class MobileSettingsUiTests(unittest.TestCase):
    def test_history_payload_is_unwrapped_before_activity_consumers_run(self):
        load_data = index_javascript(
            "    async function loadData", "    function ledgerMap"
        )
        result = run_node_script(
            "let historyItems=null;let ledgerItems=null;let historySkipped=0;"
            "const responses=["
            "{ok:true,json:async()=>({history:[{item_id:'1'}],skipped:2})},"
            "{ok:true,json:async()=>[]}];"
            "const apiFetch=async()=>responses.shift();"
            + load_data
            + "loadData().then(()=>process.stdout.write(JSON.stringify({historyItems,historySkipped})));"
        )
        self.assertEqual(result["historyItems"], [{"item_id": "1"}])
        self.assertEqual(result["historySkipped"], 2)

    def test_number_value_preserves_missing_values_and_local_date_is_used(self):
        number_function = index_javascript(
            "    function numberValue", "    function money"
        )
        values = run_node_script(
            number_function
            + "process.stdout.write(JSON.stringify([numberValue(null),numberValue(undefined),numberValue(''),numberValue('   '),numberValue('0'),numberValue(0)]));"
        )
        self.assertEqual(values, [None, None, None, None, 0, 0])

        date_function = index_javascript(
            "    function todayIsoDate", "    async function saveLedgerEntry"
        )
        value = run_node_script(
            "global.Date=class {getFullYear(){return 2026}getMonth(){return 7}getDate(){return 9}toISOString(){return '2099-01-01T00:00:00Z'}};"
            + date_function
            + "process.stdout.write(JSON.stringify(todayIsoDate()));"
        )
        self.assertEqual(value, "2026-08-09")

    def test_stats_count_only_review_alerts_and_only_sold_cost_basis(self):
        helpers = index_javascript("    function escapeHtml", "    function updateListCounts")
        render_stats = index_javascript(
            "    function renderStatsSection", "    function renderActivityFilters"
        )
        html = run_node_script(
            "const ratings=['Steal','Great Deal','Good Deal','Fair','Marginal'];"
            + helpers
            + render_stats
            + "const recent=new Date(Date.now()-1000).toISOString();"
            + "const items=["
            + "{timestamp:recent,verdict:'REVIEW',deal_rating:'Steal',discount_pct:50,price:25,estimated_resale_value:100},"
            + "{timestamp:recent,verdict:'PASS',deal_rating:'Great Deal',discount_pct:99,price:1,estimated_resale_value:1000}];"
            + "const ledger=[{bought_price:25,sold_price:40},{bought_price:100,sold_price:null}];"
            + "process.stdout.write(JSON.stringify(renderStatsSection(items,ledger,true)));"
        )
        self.assertEqual(html.count('<div class="stat-value">1</div>'), 3)
        self.assertIn("Avg discount: 50%", html)
        self.assertNotIn("Avg discount: 75%", html)
        self.assertIn("last 30 days were bought", html)
        self.assertIn('<div class="stat-value">$75</div>', html)
        self.assertIn('<div class="stat-value">$15</div>', html)
        self.assertIn("Gross sales $40 | sold cost basis $25", html)
        self.assertIn("Cost $100 | bought but not yet sold", html)

    def test_blank_and_negative_prompt_prices_are_rejected_before_save(self):
        mark_bought = index_javascript(
            "    async function markBought", "    async function markSold"
        )
        mark_sold = index_javascript(
            "    async function markSold", "    function renderActivity"
        )
        result = run_node_script(
            "let promptValue='';let statuses=[];let saves=0;"
            + "const window={prompt:()=>promptValue};"
            + "const ledgerMap=()=>new Map();const findHistoryItem=()=>({});"
            + "const showStatus=(message,kind)=>statuses.push([message,kind]);"
            + "const clearStatus=()=>{};const saveLedgerEntry=async()=>{saves+=1};"
            + mark_bought
            + mark_sold
            + "(async()=>{await markBought('1');promptValue='-1';await markSold('1');"
            + "return {statuses,saves}})().then(value=>process.stdout.write(JSON.stringify(value)));"
        )
        self.assertEqual(result["saves"], 0)
        self.assertEqual(
            result["statuses"],
            [
                ["Bought price must be a non-negative number.", "error"],
                ["Sold price must be a non-negative number.", "error"],
            ],
        )


class WorkflowStateSafetyTests(unittest.TestCase):
    def test_old_dedupe_caches_are_pruned_only_after_a_successful_save(self):
        workflow = POLL_WORKFLOW.read_text(encoding="utf-8")
        save_start = workflow.index("      - name: Save seen_items.db")
        prune_start = workflow.index(
            "      - name: Prune superseded seen_items.db caches", save_start
        )
        save_block = workflow[save_start:prune_start]
        prune_block = workflow[prune_start:workflow.index("        env:", prune_start)]

        self.assertIn("id: seen-cache-save", save_block)
        self.assertIn(
            "if: always() && steps.seen-cache-save.outcome == 'success'",
            prune_block,
        )


if __name__ == "__main__":
    unittest.main()
