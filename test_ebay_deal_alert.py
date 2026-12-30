"""Regression tests for the highest-risk logic in this bot: the functions
that stand between a scraped listing and a "go spend money" push
notification, plus the dedupe machinery that decides whether a listing
gets a second look.

Every real bug found and fixed during the Aug 2026 audit session gets a
test here, named after what it guards against - so if one of these ever
regresses, it fails LOUD instead of shipping straight to production on a
5-minute cron and being discovered by a bad alert on someone's phone,
which is how every one of these was actually found the first time.

Pure stdlib unittest, no fixtures, no mocking framework - this repo's own
"deliberately plain `requests`, no scraper framework" philosophy (see
platforms.py's module docstring) applies here too. Run with:
    python test_ebay_deal_alert.py
or
    python -m unittest test_ebay_deal_alert -v
"""
import os
import re
import json
import pathlib
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest import mock

import requests

import ebay_deal_alert as m
import platforms as p

# Captured at module load, before any test's setUp() stubs
# m.prefetch_marketplaces to a no-op - the Scout tagging/merge logic lives
# INSIDE the real function, so a couple of tests need to restore it.
_REAL_PREFETCH_MARKETPLACES = m.prefetch_marketplaces


class ComputeDealRating(unittest.TestCase):
    def test_unclamped_discount_reports_true_magnitude(self):
        # Regression: discount_pct used to be clamped to [-1.0, 1.0], so a
        # listing at 2.5x resale value and one at 3x resale value both
        # logged as exactly -100%, destroying real signal. No clamp now.
        rating, discount = m.compute_deal_rating(price=250, estimated_resale_value=100)
        self.assertEqual(rating, "Marginal")
        self.assertLess(discount, -1.0, "a 2.5x-overpriced listing must report past -100%, not floor there")

    def test_rating_buckets(self):
        self.assertEqual(m.compute_deal_rating(30, 100)[0], "Steal")       # 70% under
        self.assertEqual(m.compute_deal_rating(50, 100)[0], "Great Deal")  # 50% under
        self.assertEqual(m.compute_deal_rating(70, 100)[0], "Good Deal")   # 30% under
        self.assertEqual(m.compute_deal_rating(100, 100)[0], "Marginal")   # 0%

    def test_missing_inputs_return_none(self):
        self.assertEqual(m.compute_deal_rating(None, 100), (None, None))
        self.assertEqual(m.compute_deal_rating(50, None), (None, None))
        self.assertEqual(m.compute_deal_rating(50, 0), (None, None))


class BrandMatching(unittest.TestCase):
    def test_whole_word_not_substring(self):
        # Regression: "arrow" (a PASS_BRANDS entry) used to substring-match
        # "Narrow", a standard shoe width - rejecting exactly the Alden/
        # Allen Edmonds listings the shoe searches exist to find.
        self.assertFalse(m.brand_in("allen edmonds 13 c narrow apron toe oxford", ["arrow"]))
        self.assertFalse(m.brand_in("barbour nautical astern quilted jacket", ["nautica"]))

    def test_real_brand_still_matches(self):
        self.assertTrue(m.brand_in("gap crewneck sweater", ["gap"]))
        self.assertTrue(m.brand_in("nautica mens polo", ["nautica"]))

    def test_multiword_brand_matches(self):
        self.assertTrue(m.brand_in("hart schaffner marx suit 42r", ["hart schaffner marx"]))


class CategoryClassification(unittest.TestCase):
    def test_explicit_category_wins_over_query_inference(self):
        search = {"query": "rolex watch", "category": "golf-equipment"}
        self.assertEqual(m.classify_search_category(search), "golf-equipment")

    def test_seiko_model_saved_searches_are_watches(self):
        required_searches = {
            "watch-king-seiko": "king seiko",
            "watch-seiko-6105": "seiko 6105",
            "watch-seiko-6139": "seiko 6139",
            "watch-seiko-alpinist": "seiko alpinist",
            "watch-seiko-cocktail-time": "seiko cocktail time",
        }
        configured = {search["id"]: search for search in m.SAVED_SEARCHES}
        for search_id, query in required_searches.items():
            with self.subTest(search_id=search_id, query=query):
                self.assertIn(search_id, configured)
                self.assertEqual(configured[search_id]["category"], "watches")
                self.assertEqual(m.classify_search_category(query), "watches")

    def test_bare_seiko_brand_match_is_token_bound_and_covers_future_models(self):
        self.assertEqual(m.classify_search_category("seiko presage"), "watches")
        self.assertEqual(m.classify_search_category("seikosha wall clock"), "other")

        disabled_6309 = next(
            search for search in m.SAVED_SEARCHES
            if search["query"].startswith("seiko 6309 ")
        )
        self.assertEqual(disabled_6309["category"], "watches")

    def test_every_saved_search_has_unique_stable_id_and_category(self):
        ids = [search.get("id") for search in m.SAVED_SEARCHES]
        self.assertTrue(all(ids))
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(search.get("category") for search in m.SAVED_SEARCHES))

    def test_every_enabled_golf_platform_search_uses_golf_equipment_rules(self):
        golf_searches = [
            search
            for search in m.SAVED_SEARCHES
            if search.get("enabled", True)
            and set(search.get("platforms") or []) == {"shopgoodwill", "facebook"}
            and re.search(
                r"(?i)\b(?:golf|irons?|driver|putter|wedge|taylormade|callaway|"
                r"ping\s+g\d|cobra\s+f\d|cleveland\s+rtx|odyssey)\b",
                search["query"],
            )
        ]
        self.assertGreaterEqual(len(golf_searches), 30)
        for search in golf_searches:
            with self.subTest(search_id=search.get("id"), query=search["query"]):
                self.assertEqual(
                    m.classify_search_category(search),
                    "golf-equipment",
                )

    def test_sport_coat_reaches_tailoring_not_outerwear(self):
        # Regression: "jacket"/"coat" (outerwear) was checked before
        # "blazer"/"suit"/"sport coat" (tailoring), so "sport coat"
        # - which contains the substring "coat" - could never reach the
        # tailoring branch at all.
        self.assertEqual(m.classify_search_category("brioni sport coat"), "tailoring")
        self.assertEqual(m.classify_search_category("canali suit jacket"), "tailoring")

    def test_real_outerwear_unaffected(self):
        self.assertEqual(m.classify_search_category("barbour jacket"), "outerwear")
        self.assertEqual(m.classify_search_category("cordings jacket"), "outerwear")

    def test_allen_edmonds_is_footwear(self):
        # Regression: no "shoes"/"loafers" word in this brand-only query,
        # so it fell through to "other" and lost the off-season flag.
        self.assertEqual(m.classify_search_category("allen edmonds"), "footwear")

    def test_watches_and_knitwear(self):
        self.assertEqual(m.classify_search_category("rolex watch"), "watches")
        self.assertEqual(m.classify_search_category("zegna sweater"), "knitwear")

    def test_golf_clubs_not_swallowed_by_apparel_golf_branch(self):
        # Regression risk: the apparel branch matches any query containing
        # "golf" (e.g. "peter millar golf polo"), which would swallow a
        # real clubs/equipment query into the clothing category+prompt+gate
        # if checked first.
        self.assertEqual(m.classify_search_category("golf club set"), "golf-equipment")
        self.assertEqual(m.classify_search_category("complete golf iron set"), "golf-equipment")
        self.assertEqual(m.classify_search_category("golf bag clubs"), "golf-equipment")
        self.assertEqual(m.classify_search_category("callaway strata golf set"), "golf-equipment")
        self.assertEqual(m.classify_search_category("peter millar golf polo"), "golf")

    def test_poker_chip_queries_reach_specialized_category(self):
        for query in (
            "casino poker chips set",
            "paulson poker chips",
            "vintage casino chip set",
            "clay poker chips lot",
            "poker chip set vintage",
        ):
            with self.subTest(query=query):
                self.assertEqual(m.classify_search_category(query), "poker-chips")


class RuntimeSearchFocus(unittest.TestCase):
    # Owner 12-02: the golf focus is retired; the shipped focus is the car lane.
    EXPECTED_IDS = [
        "car-uniden-r3",
        "car-uniden-r7",
        "car-escort-max360c-mkii",
        "car-escort-max2",
        "car-escort-redline",
        "car-viofo-a119-mini-2",
        "car-viofo-a229-plus",
        "car-70mai-a500s",
        "car-garmin-dash-cam",
        "car-radar-detector",
        "car-dash-cam",
    ]

    @staticmethod
    def _shipped_enabled_searches():
        config = m.load_config()
        return config, [
            search
            for search in config["SAVED_SEARCHES"]
            if search.get("enabled", True)
        ]

    def test_shipped_focus_selects_11_real_enabled_car_searches(self):
        config, enabled = self._shipped_enabled_searches()
        self.assertEqual(len(enabled), 217)  # 12-29: +8 Vinted sandals; 12-25: +6 Vinted watch searches; owner 12-02: 11 car-* searches; owner 12-03: T3 gift watch off (bought); owner 11-24/25: sneakers, Barbour, steal-only dress shoes, Hermes tie
        self.assertEqual(config["FOCUS_SEARCH_IDS"], self.EXPECTED_IDS)
        enabled_by_id = {search["id"]: search for search in enabled}
        self.assertEqual(
            set(config["FOCUS_SEARCH_IDS"]),
            set(config["FOCUS_SEARCH_IDS"]) & set(enabled_by_id),
        )
        with mock.patch.object(m, "FOCUS_SEARCH_IDS", config["FOCUS_SEARCH_IDS"]):
            focused = m._focus_filter(enabled)
        self.assertEqual(len(focused), 11)
        self.assertEqual({search["id"] for search in focused}, set(self.EXPECTED_IDS))
        self.assertEqual({search["category"] for search in focused}, {"car-electronics"})

    def test_empty_focus_restores_all_enabled_searches(self):
        _config, enabled = self._shipped_enabled_searches()
        with mock.patch.object(m, "FOCUS_SEARCH_IDS", []):
            self.assertEqual(m._focus_filter(enabled), enabled)

    def test_only_unknown_focus_ids_fail_open_with_warning(self):
        searches = [
            {"id": "synthetic-one", "query": "one", "enabled": True},
            {"id": "synthetic-two", "query": "two", "enabled": True},
        ]
        with mock.patch.object(m, "FOCUS_SEARCH_IDS", ["typo-does-not-exist"]), \
             self.assertLogs("ebay_deal_alert", level="WARNING") as captured:
            filtered = m._focus_filter(searches)
        self.assertEqual(filtered, searches)
        self.assertIn("matched none", "\n".join(captured.output))

    def test_shopgoodwill_prefetch_queue_is_empty_under_car_focus(self):
        config, _enabled = self._shipped_enabled_searches()

        def scheduled_count(focus_ids):
            health_snapshots = []

            def fake_shopgoodwill(_search):
                return [], 0

            def capture_health(_conn, _now, _active, _counts, health=None):
                health_snapshots.append(health)

            conn = sqlite3.connect(":memory:")
            try:
                with mock.patch.object(m, "SAVED_SEARCHES", config["SAVED_SEARCHES"]), \
                     mock.patch.object(m, "FOCUS_SEARCH_IDS", focus_ids), \
                     mock.patch.object(m, "MARKETPLACES_ENABLED", ["shopgoodwill"]), \
                     mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[]), \
                     mock.patch.object(p, "adapter_circuit_breaker_allows_calls", return_value=True), \
                     mock.patch.object(m, "_check_marketplace_anomalies", side_effect=capture_health), \
                     mock.patch.dict(p.ADAPTERS, {"shopgoodwill": fake_shopgoodwill}):
                    m.prefetch_marketplaces(
                        datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc), conn
                    )
            finally:
                conn.close()
            self.assertEqual(len(health_snapshots), 1)
            return health_snapshots[0]["shopgoodwill"]["scheduled_requests"]

        self.assertEqual(scheduled_count([]), 95)  # owner 11-08 dropped shoe and poker searches; 12-06 car searches off ShopGoodwill/OfferUp
        self.assertEqual(scheduled_count(config["FOCUS_SEARCH_IDS"]), 0)


class EbayRotationCapacity(unittest.TestCase):
    def test_rotation_run_number_is_continuous_across_utc_midnight(self):
        before_midnight = datetime(2026, 9, 23, 23, 55, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 9, 24, 0, 0, tzinfo=timezone.utc)

        self.assertEqual(
            m._ebay_rotation_run_number(after_midnight),
            m._ebay_rotation_run_number(before_midnight) + 1,
        )

    def test_circular_batch_fills_short_tail_without_losing_two_run_coverage(self):
        searches = [{"query": f"golf query {index}"} for index in range(23)]

        first = m._rotating_ebay_batch(searches, 14, 0)
        second = m._rotating_ebay_batch(searches, 14, 1)

        self.assertEqual(len(first), 14)
        self.assertEqual(len(second), 14, "the old tail contained only 9 searches")
        self.assertEqual(first | second, {search["query"] for search in searches})

        cycle = [
            m._rotating_ebay_batch(searches, 14, run)
            for run in range(23)
        ]
        for search in searches:
            appearances = [
                run
                for run, batch in enumerate(cycle)
                if search["query"] in batch
            ]
            self.assertEqual(len(appearances), 14)
            cyclic_gaps = [
                (appearances[(index + 1) % len(appearances)] - run) % len(cycle)
                for index, run in enumerate(appearances)
            ]
            self.assertLessEqual(max(cyclic_gaps), 2)

    def test_local_only_searches_never_enter_ebay_and_focused_cadence_is_every_run(self):
        # Owner 12-02: the four golf-local rows left focus with the golf lane.
        # The invariant stays: an ebay:false row never spends Browse quota,
        # focused or not, and every focused car search is visited every run.
        config = m.load_config()
        enabled = [
            search for search in config["SAVED_SEARCHES"]
            if search.get("enabled", True)
        ]
        local_ids = {search["id"] for search in enabled if search.get("ebay") is False}
        self.assertTrue(local_ids, "config should still carry local-only rows")
        self.assertFalse(
            local_ids & {search["id"] for search in m._ebay_eligible_searches(enabled)}
        )
        with mock.patch.object(m, "FOCUS_SEARCH_IDS", config["FOCUS_SEARCH_IDS"]):
            focused = m._focus_filter(enabled)
        eligible = m._ebay_eligible_searches(focused)
        self.assertFalse({search["id"] for search in eligible} & local_ids)
        self.assertEqual(
            {search["id"] for search in eligible},
            set(RuntimeSearchFocus.EXPECTED_IDS),
        )
        for run_number in range(11):
            batch = m._rotating_ebay_batch(
                eligible, m.EBAY_FAST_SEARCHES_PER_RUN, run_number
            )
            self.assertEqual(batch, {search["query"] for search in eligible})

    def test_full_official_lane_cycle_never_exceeds_sixteen_search_calls(self):
        config = m.load_config()
        enabled = [
            search
            for search in config["SAVED_SEARCHES"]
            if search.get("enabled", True)
        ]
        auction_rows = [
            {**search, "is_auction_search": True} for search in m.EBAY_AUCTION_SEARCHES
        ]
        with mock.patch.object(m, "FOCUS_SEARCH_IDS", config["FOCUS_SEARCH_IDS"]):
            focused = m._focus_filter(enabled + auction_rows)
        stable = [search for search in focused if not search.get("is_auction_search")]
        auction = [search for search in focused if search.get("is_auction_search")]
        # The golf auction lane and the golf-only synthetic lanes are dropped
        # with the golf focus (owner 12-02).
        self.assertEqual(auction, [])
        self.assertFalse(m._official_golf_lanes_active(stable))
        eligible = m._ebay_eligible_searches(stable)
        fast = [search for search in eligible if search.get("profile") == "fast"]
        slow = [search for search in eligible if search.get("profile") != "fast"]
        self.assertEqual(len(fast), 11)
        self.assertEqual(slow, [])

        for run_number in range(33):
            plan = m._build_ebay_search_plan(
                fast,
                slow,
                auction,
                run_number,
                include_golf_lanes=m._official_golf_lanes_active(stable),
            )
            self.assertLessEqual(
                plan["search_call_count"], m.EBAY_SEARCH_CALLS_PER_RUN_CAP
            )
            self.assertLessEqual(plan["search_call_count"], 16)
            self.assertEqual(plan["special"], [])
            self.assertEqual(plan["auctions"], [])
            self.assertEqual(
                {search["id"] for search in plan["regular"]},
                set(RuntimeSearchFocus.EXPECTED_IDS),
            )

        # The cap itself still holds when the golf lanes are switched back on.
        golf_auction = [{**m.GOLF_EBAY_AUCTION_SEARCH, "is_auction_search": True}]
        for run_number in range(33):
            plan = m._build_ebay_search_plan(
                fast, slow, golf_auction, run_number, include_golf_lanes=True
            )
            self.assertLessEqual(plan["search_call_count"], 16)

    def test_golf_auction_count_does_not_rotate_away_legacy_auction_lanes(self):
        regular = [
            {"id": f"regular-{index}", "query": f"query {index}", "profile": "fast"}
            for index in range(20)
        ]
        legacy = [
            {"query": "watch", "category_id": "31387"},
            {"query": "cardholder", "category_id": "260012"},
            {"query": "suit", "category_id": "3001"},
        ]
        golf = [{**m.GOLF_EBAY_AUCTION_SEARCH, "is_auction_search": True}]

        plan = m._build_ebay_search_plan(
            regular,
            [],
            legacy + golf,
            0,
            include_golf_lanes=True,
        )

        self.assertEqual(plan["auctions"], legacy + golf)
        self.assertEqual(plan["search_call_count"], 16)


class EbayOfficialGolfLaneRequests(unittest.TestCase):
    FIXED_NOW = datetime(2026, 10, 15, 12, 34, 56, tzinfo=timezone.utc)

    def _call(self, search, items=None):
        response = mock.Mock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "itemSummaries": list(items or []),
            "total": len(items or []),
        }
        with mock.patch("requests.get", return_value=response) as get:
            listings, total = m.search_ebay_official_golf_lane(
                "fake-token", search, now=self.FIXED_NOW
            )
        return listings, total, get.call_args.kwargs["params"]

    def test_fresh_bin_uses_exact_one_hour_fixed_price_filter(self):
        _listings, total, params = self._call(m.EBAY_FRESH_BIN_SEARCHES[0])

        self.assertEqual(total, 0)
        self.assertEqual(params["q"], "irons")
        self.assertEqual(params["category_ids"], "115280")
        self.assertEqual(params["sort"], "newlyListed")
        self.assertEqual(
            params["filter"],
            "buyingOptions:{FIXED_PRICE},"
            "itemStartDate:[2026-10-15T11:34:56.000Z..2026-10-15T12:34:56.000Z],"
            "price:[0..400],priceCurrency:USD,deliveryCountry:US,"
            "deliveryPostalCode:29201",
        )

    def test_local_pickup_uses_best_match_default_and_exact_radius_filter(self):
        _listings, _total, params = self._call(m.EBAY_LOCAL_PICKUP_SEARCHES[0])

        self.assertEqual(params["q"], "golf clubs")
        self.assertEqual(params["category_ids"], "115280")
        self.assertEqual(params["fieldgroups"], "EXTENDED")
        self.assertNotIn("sort", params, "omitted sort is Browse Best Match")
        self.assertEqual(
            params["filter"],
            "deliveryOptions:{SELLER_ARRANGED_LOCAL_PICKUP},pickupCountry:US,"
            "pickupPostalCode:29201,pickupRadius:90,pickupRadiusUnit:mi,"
            "price:[0..400],priceCurrency:USD",
        )

    def test_hidden_typo_query_disables_autocorrect_and_keeps_golf_category(self):
        _listings, _total, params = self._call(m.EBAY_HIDDEN_INVENTORY_SEARCHES[0])

        self.assertEqual(params["q"], "(calloway,callway) irons")
        self.assertEqual(params["category_ids"], "115280")
        self.assertNotIn("auto_correct", params)
        self.assertEqual(
            params["filter"],
            "price:[0..400],priceCurrency:USD,deliveryCountry:US,"
            "deliveryPostalCode:29201",
        )

    def test_hidden_broad_query_is_intentionally_uncategorized(self):
        broad = next(
            search
            for search in m.EBAY_HIDDEN_INVENTORY_SEARCHES
            if search["query"] == "golf bag with clubs"
        )
        _listings, _total, params = self._call(broad)

        self.assertNotIn("category_ids", params)
        self.assertNotIn("auto_correct", params)

    def test_pickup_shipping_is_zero_only_when_no_shippable_option_exists(self):
        pickup_only = {
            "itemId": "v1|pickup-only|0",
            "title": "Callaway Rogue Iron Set 5-PW Right Handed",
            "price": {"value": "100.00", "currency": "USD"},
            "itemLocation": {"city": "Columbia", "stateOrProvince": "SC"},
        }
        listings, _total, _params = self._call(
            m.EBAY_LOCAL_PICKUP_SEARCHES[0], [pickup_only]
        )
        listing = listings[0]
        result = {}
        m._refresh_result_shipping(result, listing, 100.0)
        self.assertTrue(listing["is_pickup_only"])
        self.assertTrue(result["shipping_cost_known"])
        self.assertEqual(result["shipping_cost"], 0.0)
        self.assertAlmostEqual(result["price"], 108.0)

        shippable = {
            **pickup_only,
            "itemId": "v1|pickup-and-ship|0",
            "shippingOptions": [
                {"shippingCost": {"value": "25.00", "currency": "USD"}}
            ],
        }
        listings, _total, _params = self._call(
            m.EBAY_LOCAL_PICKUP_SEARCHES[0], [shippable]
        )
        listing = listings[0]
        result = {}
        m._refresh_result_shipping(result, listing, 100.0)
        self.assertFalse(listing["is_pickup_only"])
        self.assertTrue(result["shipping_cost_known"])
        self.assertEqual(result["shipping_cost"], 25.0)
        self.assertAlmostEqual(result["price"], 135.0)


class FunnelAuditConfiguration(unittest.TestCase):
    @staticmethod
    def _search(search_id):
        return next(search for search in m.SAVED_SEARCHES if search["id"] == search_id)

    def test_outerwear_and_neckwear_use_verified_ebay_leaf_categories(self):
        # Current eBay taxonomy checked during the production funnel audit:
        # Men's Coats, Jackets & Vests = 57988; Men's Ties = 15662.
        expected = {
            "outerwear-loro-piana-jacket": "57988",
            "outerwear-brunello-cucinelli-jacket": "57988",
            "neckwear-marinella-tie": "15662",
            "neckwear-hermes-tie": "15662",
        }
        for search_id, category_id in expected.items():
            with self.subTest(search_id=search_id):
                self.assertEqual(self._search(search_id)["category_id"], category_id)

    def test_school_queries_require_both_brand_and_team_phrases(self):
        searches = [
            search for search in m.SAVED_SEARCHES
            if search.get("category") == "school-gear"
        ]
        self.assertEqual(len(searches), 5)
        for search in searches:
            with self.subTest(search_id=search["id"]):
                self.assertIn('"peter millar"', search["query"].lower())
                self.assertIn('"gamecocks"', search["query"].lower())
                self.assertFalse(m.is_relevant_marketplace_listing(
                    {
                        "platform": "poshmark",
                        "title": "Peter Millar Crown Sport Quarter Zip Pullover Men's XL",
                    },
                    search["query"],
                ))
                self.assertTrue(m.is_relevant_marketplace_listing(
                    {
                        "platform": "poshmark",
                        "title": "Peter Millar Gamecocks Quarter Zip Pullover Men's XL",
                    },
                    search["query"],
                ))

    def test_live_query_misses_are_excluded_without_blocking_real_items(self):
        cases = (
            (
                "footwear-vass-shoes",
                "Vass-tex all season fleece lined fishing boots size 12",
                "Vass Budapest Handmade Oxford Shoes Men's 13",
            ),
            (
                "knitwear-zegna-sweater",
                "Toscano Firenze Polo Sweater Blue Zegna Baruffa Merino Wool",
                "Ermenegildo Zegna Cashmere Crewneck Sweater Men's L",
            ),
            (
                "other-ralph-lauren-purple-label",
                "Ralph Lauren Purple Label Sheath Dress Women's 8",
                "Ralph Lauren Purple Label Polo Shirt Men's L",
            ),
            (
                "watch-breguet",
                "Eterna Watch Steel Breguet Dial Quartz",
                "Breguet Watch Classique Automatic 18K Gold",
            ),
            (
                "watch-grand-seiko",
                "Grand Seiko Watch Care Set 2pcs Men's Accessories",
                "Grand Seiko SBGN005 GMT Stainless Steel Watch",
            ),
            (
                "watch-seiko-6139",
                "Vintage stainless steel case back from a Seiko 6139 watch",
                "Seiko 6139 Automatic Chronograph Watch Pogue",
            ),
            (
                "watch-hamilton",
                "Peggy and Jim Hamilton Watch Ad",
                "Hamilton Khaki Field Automatic Watch Men's 38mm",
            ),
            (
                "watch-omega",
                "Orbis Omega collaboration bear",
                "Omega Seamaster Automatic Watch Men's 40mm",
            ),
            (
                "watch-heuer",
                "Vintage Heuer Stop Watch 60 Seconds Fully Working",
                "Heuer Carrera Automatic Watch Men's 39mm",
            ),
            (
                "watch-shinola",
                "Shinola Detroit 14mm Genuine Watch Band Cognac Brown",
                "Shinola Runwell Automatic Watch Men's 45mm",
            ),
            (
                "watch-tudor",
                "Limited Tudor leather card wallet",
                "Tudor Black Bay Automatic Watch Men's 41mm",
            ),
            (
                "watch-blancpain",
                "Lamborghini Automobili Blancpain Jacket Small",
                "Blancpain Villeret Automatic Watch Men's 40mm",
            ),
            (
                "watch-universal-geneve",
                "Mint Universal Geneve Triumph Watch Dial Part",
                "Universal Geneve Polerouter Automatic Watch Men's 35mm",
            ),
            (
                "watch-longines",
                "Orient Manual Winding Watch Seikoelginwaltham Longines",
                "Longines Conquest Automatic Watch Men's 39mm",
            ),
        )
        for search_id, junk_title, real_title in cases:
            query = self._search(search_id)["query"]
            with self.subTest(search_id=search_id, kind="junk"):
                self.assertFalse(m.is_relevant_marketplace_listing(
                    {"platform": "vinted", "title": junk_title}, query,
                ))
            with self.subTest(search_id=search_id, kind="real"):
                self.assertTrue(m.is_relevant_marketplace_listing(
                    {"platform": "vinted", "title": real_title}, query,
                ))

    def test_every_zegna_knitwear_query_excludes_yarn_maker_collision(self):
        searches = [
            search for search in m.SAVED_SEARCHES
            if search.get("category") == "knitwear"
            and search["id"].startswith("knitwear-zegna-")
        ]
        self.assertEqual(len(searches), 4)
        for search in searches:
            with self.subTest(search_id=search["id"]):
                self.assertIn('-"zegna baruffa"', search["query"].lower())


class ConfigPreflight(unittest.TestCase):
    def test_ebay_opt_out_must_be_boolean(self):
        safe, warnings = m.validate_config({"SAVED_SEARCHES": [{
            "id": "local-bad-ebay",
            "query": "iron set",
            "category": "golf-equipment",
            "profile": "fast",
            "max_price": 400,
            "platforms": ["craigslist"],
            "ebay": "false",
            "enabled": True,
        }]})

        self.assertFalse(safe[0]["enabled"])
        self.assertIn("ebay must be true/false", "\n".join(warnings))

    def test_bad_rows_are_disabled_and_recoverable_errors_are_reported(self):
        searches = [
            {
                "id": "golf-good", "query": "golf club set",
                "category": "golf-equipment", "profile": "fast",
                "max_price": 450, "platforms": ["shopgoodwill", "ghost-market"],
                "enabled": True,
            },
            {
                "id": "golf-duplicate", "query": " GOLF   CLUB SET ",
                "category": "golf-equipment", "profile": "slow",
                "max_price": 100, "enabled": True,
            },
            {
                "id": "bad-profile", "query": "rolex watch",
                "category": "watches", "profile": "turbo",
                "max_price": 100, "enabled": True,
            },
            {
                "id": "dead-category", "query": "mystery thing",
                "category": "unwired-category", "profile": "slow",
                "max_price": 10, "enabled": True,
            },
        ]
        safe, warnings = m.validate_config({"SAVED_SEARCHES": searches})
        self.assertEqual(safe[0]["platforms"], ["shopgoodwill"])
        self.assertTrue(safe[0]["enabled"])
        self.assertFalse(safe[1]["enabled"])
        self.assertFalse(safe[2]["enabled"])
        self.assertFalse(safe[3]["enabled"])
        warning_text = "\n".join(warnings)
        self.assertIn("unknown platform(s) ghost-market", warning_text)
        self.assertIn("duplicate active query", warning_text)
        self.assertIn("invalid profile", warning_text)
        self.assertIn("has no scoring/adapter path", warning_text)
        self.assertIn("exceeds golf-equipment hard gate $400", warning_text)


class CategoryProfileLoader(unittest.TestCase):
    def test_loads_every_known_category_key(self):
        profiles = m.load_category_profiles()
        for category in ("golf-equipment", "poker-chips", "watches"):
            self.assertIn(category, profiles)

    def test_get_category_profile_returns_empty_dict_for_unknown_category(self):
        self.assertEqual(m.get_category_profile("cars"), {})

    def test_get_category_profile_fails_open_on_missing_file(self):
        # Sweep 12-02: without this the empty cache leaked into later tests.
        self.addCleanup(m._reset_category_profiles_cache)
        with mock.patch.object(m, "_CATEGORY_PROFILES_PATH", "does-not-exist.json"):
            m._reset_category_profiles_cache()
            self.assertEqual(m.get_category_profile("golf-equipment"), {})

    def test_get_category_profile_fails_open_on_malformed_json(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("{not valid json")
            bad_path = fh.name
        try:
            with mock.patch.object(m, "_CATEGORY_PROFILES_PATH", bad_path):
                m._reset_category_profiles_cache()
                self.assertEqual(m.get_category_profile("golf-equipment"), {})
        finally:
            os.unlink(bad_path)
            m._reset_category_profiles_cache()

    def test_get_category_profile_fails_open_on_non_dict_top_level_value(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write("[]")
            bad_path = fh.name
        try:
            with mock.patch.object(m, "_CATEGORY_PROFILES_PATH", bad_path):
                m._reset_category_profiles_cache()
                self.assertEqual(m.get_category_profile("golf-equipment"), {})
        finally:
            os.unlink(bad_path)
            m._reset_category_profiles_cache()


class GolfBlockedBrandsMigration(unittest.TestCase):
    def test_profile_contains_every_previously_hardcoded_brand(self):
        # Exact set copied from the current GOLF_BLOCKED_BRANDS definition.
        previously_hardcoded = {
            "big brother", "confidence", "ram", "founders club", "precise golf",
            "tour edge", "intech", "dunlop", "northwestern", "spalding", "knight",
            "pinseeker", "alien", "macgregor", "golden bear", "top flite",
        }
        profile = m.get_category_profile("golf-equipment")
        self.assertEqual(set(profile["blocked_brands"]), previously_hardcoded)

    def test_golf_blocked_brand_still_rejects_a_known_brand(self):
        self.assertEqual(m.golf_blocked_brand("Spalding"), "spalding")

    def test_golf_blocked_brand_still_accepts_wilson(self):
        self.assertIsNone(m.golf_blocked_brand("Wilson"))


class PokerConstructionSignalMigration(unittest.TestCase):
    def test_profile_lists_every_previously_hardcoded_construction_term(self):
        profile = m.get_category_profile("poker-chips")
        # Exact fragments copied from the current
        # POKER_INELIGIBLE_CONSTRUCTION_SIGNALS definition.
        previously_hardcoded = {
            "plastic",
            "abs",
            r"clay\s+composite",
            r"metal[\s-]?core",
            r"iron[\s-]?core",
            r"metal[\s-]?slug(?:ged)?",
        }
        self.assertEqual(set(profile["blocked_subtypes"]), previously_hardcoded)

    def test_poker_pre_ai_hard_fail_still_rejects_plastic_chips(self):
        self.assertIsNotNone(
            m.poker_pre_ai_hard_fail_reason("200 plastic poker chips set")
        )


class PokerChipsGate(unittest.TestCase):
    def _result(self, price=100, **poker_fields):
        result = {
            "price": price,
            "search_query": "paulson poker chips",
            "listing": {"title": "Vintage Casino Poker Chip Set"},
            "poker_chips_ai_checked": True,
            "poker_chips_chip_type": "compression-molded clay",
            "poker_chips_is_genuine_clay": True,
            "poker_chips_is_genuine_ceramic": False,
            "poker_chips_has_inlay_not_sticker": True,
            "poker_chips_has_hot_stamp_not_sticker": False,
            "poker_chips_ceramic_design_embedded_not_sticker": False,
            "poker_chips_edge_spots_consistent": True,
            "poker_chips_recolor_suspected": False,
            "poker_chips_recolor_reason": "",
            "poker_chips_estimated_chip_count": 300,
            "poker_chips_chip_count_visually_supported": True,
            "poker_chips_is_complete_usable_set": True,
            "poker_chips_set_completeness_reason": (
                "300 visible matching chips in five populated denominations"
            ),
        }
        result.update(poker_fields)
        return result

    def test_genuine_clay_with_inlay_and_consistent_edges_passes(self):
        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(
                self._result(), category="poker-chips"
            )
        )

    def test_genuine_clay_with_hot_stamp_and_no_inlay_passes(self):
        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(
                self._result(
                    poker_chips_has_inlay_not_sticker=False,
                    poker_chips_has_hot_stamp_not_sticker=True,
                ),
                category="poker-chips",
            )
        )

    def test_genuine_ceramic_with_embedded_design_passes(self):
        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(
                self._result(
                    poker_chips_chip_type="ceramic",
                    poker_chips_is_genuine_clay=False,
                    poker_chips_is_genuine_ceramic=True,
                    poker_chips_has_inlay_not_sticker=False,
                    poker_chips_ceramic_design_embedded_not_sticker=True,
                ),
                category="poker-chips",
            )
        )

    def test_ceramic_with_unconfirmed_embedded_design_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                poker_chips_chip_type="ceramic",
                poker_chips_is_genuine_clay=False,
                poker_chips_is_genuine_ceramic=True,
                poker_chips_has_inlay_not_sticker=False,
            ),
            category="poker-chips",
        )
        self.assertEqual(
            reason,
            "poker-chips bar: ceramic design not confirmed embedded (sticker/label risk)",
        )

    def test_abs_novelty_chip_type_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                poker_chips_chip_type="ABS plastic/novelty",
                poker_chips_is_genuine_clay=False,
            ),
            category="poker-chips",
        )
        self.assertEqual(
            reason, "poker-chips bar: not confirmed compression clay or ceramic"
        )

    def test_sticker_not_inlay_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(poker_chips_has_inlay_not_sticker=False),
            category="poker-chips",
        )
        self.assertEqual(
            reason,
            "poker-chips bar: no confirmed molded inlay or authentic hot stamp "
            "(sticker/label risk)",
        )

    def test_inconsistent_edge_spots_block(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(poker_chips_edge_spots_consistent=False),
            category="poker-chips",
        )
        self.assertEqual(
            reason, "poker-chips bar: inconsistent edge treatment across the set"
        )

    def test_recolor_suspected_blocks_with_reason(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                poker_chips_recolor_suspected=True,
                poker_chips_recolor_reason="uneven saturated red patch on one face",
            ),
            category="poker-chips",
        )
        self.assertEqual(
            reason,
            "poker-chips bar: recolor suspected: uneven saturated red patch on one face",
        )

    def test_missing_or_non_boolean_recolor_assessment_blocks(self):
        for value in (None, "false", 0):
            with self.subTest(value=value):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(poker_chips_recolor_suspected=value),
                    category="poker-chips",
                )
                self.assertEqual(
                    reason, "poker-chips bar: recolor assessment missing/invalid"
                )

    def test_price_over_150_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=150.01), category="poker-chips"
        )
        self.assertEqual(
            reason,
            "poker-chips bar: price $150.01 exceeds $150 manual-research cap",
        )

    def test_exact_reported_handful_listings_are_not_usable_sets(self):
        reported = (
            ("poker chips", 5, 16),
            ("Tripp's HD Poker Chip", 1, 12.66),
            ("Set of 3 Rare Vintage Stockmen's Casino Poker Chips", 3, 63.55),
        )
        for title, count, price in reported:
            with self.subTest(title=title):
                result = self._result(
                    price=price,
                    poker_chips_estimated_chip_count=count,
                )
                result["listing"]["title"] = title
                reason = m.is_blocked_by_steal_quality_gate(
                    result, category="poker-chips"
                )
                self.assertIn("below 100-chip usable-set minimum", reason)

    def test_chip_count_fails_closed_when_missing_or_unknown(self):
        for count in (None, "unknown", True, float("nan")):
            with self.subTest(count=count):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(poker_chips_estimated_chip_count=count),
                    category="poker-chips",
                )
                self.assertIn("estimated chip count missing/unknown", reason)

    def test_one_hundred_chips_is_the_minimum_allowed_set_size(self):
        below = m.is_blocked_by_steal_quality_gate(
            self._result(poker_chips_estimated_chip_count=99),
            category="poker-chips",
        )
        self.assertIn("below 100-chip usable-set minimum", below)
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            self._result(poker_chips_estimated_chip_count=100),
            category="poker-chips",
        ))

    def test_seller_claimed_count_without_photo_support_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                poker_chips_estimated_chip_count=500,
                poker_chips_chip_count_visually_supported=False,
            ),
            category="poker-chips",
        )
        self.assertEqual(
            reason,
            "poker-chips bar: chip count not independently supported by the photos - "
            "at least 100 visible/countable chips required",
        )

    def test_incomplete_or_hodgepodge_group_blocks_despite_count_and_material(self):
        for completeness_reason in (
            "only one denomination is shown",
            "mixed unrelated casino chips with large empty case spaces",
        ):
            with self.subTest(completeness_reason=completeness_reason):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(
                        poker_chips_is_complete_usable_set=False,
                        poker_chips_set_completeness_reason=completeness_reason,
                    ),
                    category="poker-chips",
                )
                self.assertEqual(
                    reason,
                    "poker-chips bar: not a confirmed complete usable set: "
                    + completeness_reason,
                )

    def test_truthy_non_boolean_values_cannot_satisfy_positive_proof_fields(self):
        clay_fields = (
            "poker_chips_chip_count_visually_supported",
            "poker_chips_is_complete_usable_set",
            "poker_chips_is_genuine_clay",
            "poker_chips_has_inlay_not_sticker",
            "poker_chips_edge_spots_consistent",
        )
        for field in clay_fields:
            with self.subTest(field=field):
                result = self._result(**{field: "true"})
                if field == "poker_chips_has_inlay_not_sticker":
                    result["poker_chips_has_hot_stamp_not_sticker"] = False
                self.assertIsNotNone(
                    m.is_blocked_by_steal_quality_gate(result, category="poker-chips")
                )

        ceramic = self._result(
            poker_chips_chip_type="ceramic",
            poker_chips_is_genuine_clay=False,
            poker_chips_is_genuine_ceramic=True,
            poker_chips_has_inlay_not_sticker=False,
            poker_chips_ceramic_design_embedded_not_sticker=True,
        )
        for field in (
            "poker_chips_is_genuine_ceramic",
            "poker_chips_ceramic_design_embedded_not_sticker",
        ):
            with self.subTest(field=field):
                malformed = dict(ceramic, **{field: "true"})
                self.assertIsNotNone(
                    m.is_blocked_by_steal_quality_gate(
                        malformed, category="poker-chips"
                    )
                )

    def test_poker_scoring_bypasses_apparel_logo_and_fabric_rules(self):
        # Live dispatch leak: poker rows were evaluated as menswear before
        # reaching the specialized photo gate. "Nile Club" is a real chip
        # line, while "poly" describes chip material rather than apparel
        # fabric; neither belongs in an apparel rejection branch.
        for title in (
            "Nile Club 500 Clay Poker Chips Set",
            "500 Poly Poker Chips Set With Case",
        ):
            with self.subTest(title=title):
                result = m.score_listing(
                    {"title": title, "price": {"value": 50}},
                    gap_report=None,
                    category="poker-chips",
                )
                self.assertEqual(result["verdict"], "REVIEW")
                self.assertIn("construction", " ".join(result["flags"]))

    def test_poker_still_uses_universal_text_safety_filters(self):
        result = m.score_listing(
            {
                "title": "Women's Novelty Poker Chip Set",
                "price": {"value": 20},
            },
            gap_report=None,
            category="poker-chips",
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertEqual(
            result["reason"], "excluded gender keyword in title/description"
        )

    def test_specialized_prompt_contains_schema_and_conservative_rules(self):
        response = {
            "chip_type": "compression-molded clay",
            "is_genuine_clay": True,
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(
            m, "_call_photo_check", return_value=response
        ) as photo_check:
            actual = m.check_photos_with_gemini(
                {
                    "title": "Old casino poker chips",
                    "image": {"imageUrl": "https://example.test/chips.jpg"},
                },
                category="poker-chips",
                current_month_name="August",
            )

        self.assertEqual(actual, response)
        prompt = photo_check.call_args.args[0]
        for required_text in (
            '"chip_type": string',
            '"is_genuine_ceramic": bool',
            '"has_inlay_not_sticker": bool',
            '"has_hot_stamp_not_sticker": bool',
            '"ceramic_design_embedded_not_sticker": bool',
            '"edge_spots_consistent": bool',
            '"recolor_suspected": bool',
            '"chip_count_visually_supported": bool',
            '"is_complete_usable_set": bool',
            '"set_completeness_reason": string',
            "Every bool field must be an unquoted JSON true or false",
            "Paulson",
            "CHIPCO",
            "dye-sublimated CERAMIC",
            "Bud Jones and B&G",
            "obsolete casino-issued sets",
            "Do not estimate resale value",
            "use false for boolean fields",
            "unknown for applicable string fields rather than guessing",
            "injection-molded ABS/composite chip can weigh 11.5g",
            "semi-gloss UV coating with no sticker",
            "fully visible racks, rows, or stacks",
            "advertised case/rack capacity",
            "one-denomination rack",
            "Matching wear and edge treatment address authenticity",
        ):
            with self.subTest(required_text=required_text):
                self.assertIn(required_text, prompt)


class PokerChipsConfiguration(unittest.TestCase):
    def test_deterministic_text_prefilter_rejects_only_settled_gate_failures(self):
        rejected = (
            "Vintage Poker Chips Lot of 24",
            "500 Plastic Poker Chips Set",
            "Monte Carlo Poker Chip Sample Pack",
            "Wood Dining Table and Chairs",
        )
        for title in rejected:
            with self.subTest(title=title):
                self.assertIsNotNone(m.poker_pre_ai_hard_fail_reason(title))

        kept = (
            "Slowplay Poker Chips Set 500 Count",
            "Paulson TH&C vintage set",
            "The Classic Collection Poker Set with wooden case",
            "Vintage ceramic poker chip lot, count unknown",
            "Vintage clay poker chips lot 2.25lb",
            "Executive Texas Holdem set",
            "Texas holdem and blackjack set",
            "Fichas de poker",
        )
        for title in kept:
            with self.subTest(title=title):
                self.assertIsNone(m.poker_pre_ai_hard_fail_reason(title))

    def test_saved_searches_have_requested_shape_and_implicit_ebay_lane(self):
        expected_queries = {
            "casino poker chips set",
            "paulson poker chips",
            "vintage \"casino chip\" set",
            "clay poker chips lot",
            "\"poker chip\" set vintage",
            "ceramic poker chips set",
            "casino chips lot",
            "chipco poker chips",
            "nevada jacks poker chips",
            "sunfly poker chips",
            "br pro poker chips",
            "asm poker chips",
            "classic poker chips",
            "cpc poker chips",
            "bcc poker chips",
            "\"tr king\" poker chips",
            "hot stamp poker chips",
            "top hat cane poker chips",
        }
        searches = {
            search["query"]: search
            for search in m.SAVED_SEARCHES
            if search["query"] in expected_queries
        }
        self.assertEqual(set(searches), expected_queries)
        for query, search in searches.items():
            with self.subTest(query=query):
                self.assertEqual(
                    set(search),
                    {
                        "id", "category", "category_id", "query", "size",
                        "max_price", "enabled", "profile", "platforms",
                    },
                )
                self.assertEqual(search["category"], "poker-chips")
                # eBay's real Poker Chips leaf (confirmed live 2026-09-08:
                # https://www.ebay.com/b/Poker-Chips/166570/). Every poker
                # saved search previously omitted category_id, so
                # search_ebay() fell back to its documented default 260012
                # (Men's Clothing) - the entire official Browse API lane was
                # searching the wrong category for every poker listing.
                self.assertEqual(search["category_id"], "166570")
                self.assertIsNone(search["size"])
                self.assertEqual(search["max_price"], 150)
                # Owner 11-08 dropped poker chips; the shape stays for a revival.
                self.assertFalse(search["enabled"])
                self.assertEqual(search["profile"], "fast")
                # `platforms` scopes non-eBay adapters only. The Browse API
                # lane consumes all enabled SAVED_SEARCHES independently.
                self.assertEqual(
                    search["platforms"],
                    ["shopgoodwill", "vinted", "offerup", "facebook"],
                )

    def test_loose_vintage_and_tr_king_queries_require_poker_phrases(self):
        queries = {
            search["id"]: search["query"]
            for search in m.SAVED_SEARCHES
            if search.get("category") == "poker-chips"
        }
        junk_cases = (
            ("poker-vintage-set", "Vintage 1960s Spotty Paisley Pointy Collar Dress"),
            ("poker-set-vintage", "Vintage game pieces Set"),
            ("poker-tr-king", "Time is Money UK Drill The Dope King Sweatshirt"),
        )
        for search_id, title in junk_cases:
            with self.subTest(search_id=search_id, title=title):
                self.assertFalse(m.is_relevant_marketplace_listing(
                    {"platform": "vinted", "title": title},
                    queries[search_id],
                ))

        real_cases = (
            ("poker-vintage-set", "Vintage Casino Chips Set 300 Piece Clay"),
            ("poker-set-vintage", "2 Boxes Vintage Mayer Poker Chips"),
            ("poker-tr-king", "Vintage TR King Poker Chips Set of 300"),
        )
        for search_id, title in real_cases:
            with self.subTest(search_id=search_id, title=title):
                self.assertTrue(m.is_relevant_marketplace_listing(
                    {"platform": "vinted", "title": title},
                    queries[search_id],
                ))


class GolfCatalogModels(unittest.TestCase):
    def test_real_history_titles_match_only_the_right_catalog_model(self):
        cases = (
            ("Callaway Rogue ST Max Fast Irons Right-Handed Wedge", "callaway rogue st"),
            ("Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed Excellent Condition", "callaway rogue"),
            ("Callaway Paradym Driver 10.5° Aldila Ascent", "callaway paradym"),
            ("Callaway Golf Elyte X Iron Set (5-9)", "callaway ai smoke"),
            ("Callaway Mavrik 6-PW AW Irons KBS Regular Steel 6 Club Golf Set", "callaway mavrik"),
            ("Callaway Apex Golf Iron Set 5-PW True Temper XP 95", "callaway apex"),
            ("Callaway Epic Max Fast Iron Set 5pcs 7-PW AW", "callaway epic"),
            ("Callaway Steelhead XR Iron Set Graphite 6,7,8,9,PW,AW,SW", "callaway xr"),
            ("Callaway X2 Hot Golf Irons Set AW-5 Iron", "callaway x2 hot"),
            ("TaylorMade Stealth 8 Iron AeroTech SteelFiber", "taylormade stealth"),
            ("TaylorMade Golf Clubs Qi10 LS Driver", "taylormade qi"),
            ("Taylormade Sim2 Max Irons Set KBS S85 Shafts", "taylormade sim"),
            ("TaylorMade M2 Iron Set 4-PW 7 Clubs", "taylormade m1-m6"),
            ("TaylorMade P790 Iron Set 4-9,P Stiff Flex Right-Handed", "taylormade p790"),
            ("TaylorMade P770 Iron Set 4 5 6 KBS Tour", "taylormade p770"),
            ("TaylorMade RSi 1 Iron Set 4-PW Stiff Steel", "taylormade rsi"),
            ("TaylorMade Golf SPEEDBLADE Iron Set 5-PW", "taylormade speedblade"),
            ("TaylorMade ROCKETBLADEZ TOUR Iron Set 7pcs", "taylormade rocketbladez"),
            ("TaylorMade RBZ RocketBallz Iron Set 5-PW", "taylormade rocketballz"),
            ("TaylorMade AeroBurner Iron Set 5-PW", "taylormade aeroburner"),
            ("Ping G425 Iron Set 4-PW Right Hand", "ping g425"),
            ("2x Ping Irons G400 & G25 Green Dot", "ping g400"),
            ("Ping G30 Iron Set 5pcs 7-W,U", "ping g30"),
            ("Ping i200 Forged 5-6-7-8-9 RH", "ping i200/i210/i230"),
            ("PING i25 Iron Set 6pcs 5,6,7,8,9,W", "ping i25"),
            ("PING i20 Iron Set 7pcs 4-PW", "ping i20"),
            ("Titleist T200 8 Iron", "titleist t200"),
            ("Titleist AP1 714 Iron Set 5-PW", "titleist 714/716/718"),
            ("Titleist U500 3-Iron RH", "titleist 620/u-series"),
            ("Mizuno JPX 921 Forged Golf Clubs", "mizuno jpx 921"),
            ("Mizuno JPX 825 Forged Iron Set 5pcs", "mizuno jpx 8xx"),
            ("Mizuno MP-54 Forged 6pcs 5-PW", "mizuno mp modern"),
            ("Cobra King F8 Carbon FT Iron 6,7 And 8", "cobra f6-f9/fmax"),
            ("Cobra LTDx 6 Iron Aerotech i70", "cobra radspeed/ltdx/aerojet/darkspeed"),
            ("Cobra AMP CELL 12-Club Golf Set", "cobra fly-z/bio/amp cell"),
            ("Mint Cobra King CB 2023 Forged 4 Iron", "cobra king modern"),
            ("Srixon Z785 Forged Irons 6-PW", "srixon z/zx"),
            ("Cleveland Golf Launcher MAX 5-PW Iron Set", "cleveland launcher"),
            ("Cleveland CBX 2 Black Satin Wedge Set", "cleveland 588/cbx/halo"),
            ("Wilson Staff D7 RH Iron Golf Clubs 6-9 PW GW", "wilson d7/d9/c200/c300/launch pad"),
            ("PXG Sugar Daddy 0311 60* Lob Wedge", "pxg"),
            ("Tour Edge EXOTICS CBX FORGED Irons 4-PW", "tour edge hot launch/exotics"),
            ("Cobra AMP Iron Set 6pcs 5-PW", "cobra amp"),
            ("Ben Hogan Edge Forged Iron Set Apex 4", None),
            ("Aldila Rogue Pro 124 Regular 65g Golf Shaft", None),
            ("Acculine Probe Stealth III Bomber Golf Club", None),
            ("Titleist P-790 Vintage Iron Set", None),
            ("Ping G10 irons P-7 mixed lot", None),
            ("Camel Trail Golf Clubs and Bag", None),
            ("Vintage Wilson Dynapower Iron Set", None),
            ("SIM Golf Training Membership Card", None),
            ("RH Titleist DCI 6 Iron PXG PING Set Taylormade Putter", None),
        )
        self.assertGreaterEqual(len(cases), 40)
        for title, expected in cases:
            with self.subTest(title=title):
                match = m.golf_catalog_title_match(title)
                self.assertEqual(match["key"] if match else None, expected)

    def test_unambiguous_typo_brands_map_to_real_catalog_models(self):
        cases = (
            ("Calloway Rogue iron set 5-PW RH", "callaway rogue"),
            ("Taylormaid P790 irons 4-PW right handed", "taylormade p790"),
            ("Titliest T200 iron set 5-PW RH", "titleist t200"),
            ("Mizunno JPX 923 Hot Metal irons 5-GW", "mizuno jpx 923"),
            ("Pings G425 iron set 4-PW right hand", "ping g425"),
            ("Clevland Launcher iron set 5-PW RH", "cleveland launcher"),
            ("Srixen ZX5 forged irons 5-PW", "srixon zx"),
            (
                "Cobera LTDx iron set 5-PW right handed",
                "cobra radspeed/ltdx/aerojet/darkspeed",
            ),
        )
        for title, expected in cases:
            with self.subTest(title=title):
                match = m.golf_catalog_title_match(title)
                self.assertIsNotNone(match)
                self.assertEqual(match["key"], expected)

    def test_catalog_typo_normalization_does_not_change_the_listing_title(self):
        title = "Calloway Rogue iron set 5-PW RH"
        listing = {"title": title}
        m.golf_catalog_value({"listing": listing, "price": 150.0})
        self.assertEqual(listing["title"], title)

    def test_piece_count_scales_down_and_conflicting_ai_model_uses_lower_value(self):
        result = {
            "listing": {"title": "TaylorMade P790 Iron Set 5-PW Right Handed"},
            "price": 200.0,
            "golf_identified_brand": "Callaway",
            "golf_identified_model": "Rogue ST Max",
        }
        catalog = m.golf_catalog_value(result)
        self.assertEqual(result["golf_catalog_piece_count"], 6)
        self.assertEqual(result["golf_catalog_title_key"], "taylormade p790")
        self.assertEqual(result["golf_catalog_ai_key"], "callaway rogue st")
        self.assertEqual(catalog["key"], "callaway rogue st")
        self.assertAlmostEqual(catalog["value"], round(450 * 6 / 7, 2))

    def test_missing_and_corrupt_catalog_fail_open(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = pathlib.Path(directory) / "missing.json"
            corrupt = pathlib.Path(directory) / "corrupt.json"
            corrupt.write_text("{not json", encoding="utf-8")
            with self.assertLogs("ebay_deal_alert", level="WARNING"):
                self.assertEqual(m._load_golf_models(missing), [])
            with self.assertLogs("ebay_deal_alert", level="WARNING"):
                self.assertEqual(m._load_golf_models(corrupt), [])


class GolfStealLaneObservers(unittest.TestCase):
    @staticmethod
    def _candidate(item_id, ratio=None, *, fresh=False, category="golf-equipment",
                   auction=False):
        result = {
            "listing": {"itemId": item_id},
            "is_fresh_bin": fresh,
            "is_ending_soon_auction": auction,
        }
        if ratio is not None:
            result["golf_catalog_key"] = "test model"
            result["golf_steal_ratio"] = ratio
        return {"category": category, "result": result}

    def test_fresh_catalog_candidate_at_seventy_percent_jumps_ratio_order(self):
        candidates = [
            self._candidate("auction", 0.20, auction=True),
            self._candidate("ratio-40", 0.40),
            self._candidate("watch", category="watches"),
            self._candidate("fresh-69", 0.69, fresh=True),
            self._candidate("fresh-72", 0.72, fresh=True),
            self._candidate("unmatched"),
        ]

        ordered = m._prioritize_golf_photo_candidates(candidates)
        ordered_ids = [row["result"]["listing"]["itemId"] for row in ordered]

        self.assertEqual(
            ordered_ids,
            [
                "auction",
                "fresh-69",
                "watch",
                "ratio-40",
                "fresh-72",
                "unmatched",
            ],
        )

    @staticmethod
    def _p790_listing(item_id, landed):
        return {
            "itemId": item_id,
            "title": "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            "price": {"value": str(landed / 1.08), "currency": "USD"},
            "shippingOptions": [
                {"shippingCost": {"value": "0.00", "currency": "USD"}}
            ],
            "buyingOptions": ["FIXED_PRICE"],
        }

    def test_ten_percent_price_drop_recheck_records_new_steal_crossing(self):
        state = {"schema_version": 1, "items": {}}
        first = self._p790_listing("v1|price-drop|0", 300.0)
        dropped = self._p790_listing("v1|price-drop|0", 270.0)

        self.assertIsNone(
            m.observe_golf_item_price(
                state, first, now=datetime(2026, 10, 15, 12, tzinfo=timezone.utc)
            )
        )
        recheck = m.observe_golf_item_price(
            state, dropped, now=datetime(2026, 10, 15, 12, 5, tzinfo=timezone.utc)
        )

        self.assertAlmostEqual(recheck["previous_landed_price"], 300.0)
        self.assertAlmostEqual(recheck["current_landed_price"], 270.0)
        self.assertAlmostEqual(recheck["drop_fraction"], 0.10)
        self.assertEqual(recheck["steal_line"], 275.0)
        self.assertTrue(recheck["crossed_steal_line"])

    def test_price_observer_persists_only_small_bounded_json_state(self):
        state = {"schema_version": 1, "items": {}}
        m.observe_golf_item_price(
            state,
            self._p790_listing("v1|persisted-price|0", 300.0),
            now=datetime(2026, 10, 15, 12, tzinfo=timezone.utc),
        )
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "golf_price_state.json"
            self.assertTrue(m.save_golf_price_state(state, path))
            loaded = m.load_golf_price_state(path)
        self.assertEqual(loaded, state)

    @staticmethod
    def _best_offer_result():
        return {
            "listing": {
                "itemId": "v1|best-offer|0",
                "title": "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
                "itemWebUrl": "https://www.ebay.com/itm/best-offer",
                "platform": "ebay",
                "buyingOptions": ["FIXED_PRICE", "BEST_OFFER"],
            },
            "category": "golf-equipment",
            "profile": "fast",
            "price": 300.0,
            "item_price": 300 / 1.08,
            "shipping_cost": 0.0,
            "shipping_cost_known": True,
            "golf_ai_checked": True,
            "golf_handedness_confirmed": True,
            "golf_brand_claims_present": True,
            "golf_brand_claims_confirmed": True,
            "golf_is_left_handed": False,
            "golf_counterfeit_suspected": False,
            "damage_found": False,
        }

    def test_best_offer_target_is_advisory_and_never_clears_price_gate(self):
        result = self._best_offer_result()

        target = m.annotate_golf_best_offer_target(result)

        self.assertEqual(target, 254.62)
        self.assertEqual(result["golf_best_offer_steal_line"], 275.0)
        self.assertEqual(result["price"], 300.0)
        self.assertNotIn("golf_delivery_path", result)
        self.assertFalse(m.golf_catalog_steal_price_path_applies(result, 300.0))

    def test_best_offer_alert_line_states_the_actual_offer_target(self):
        result = self._best_offer_result()
        m.annotate_golf_best_offer_target(result)
        response = mock.Mock()
        response.raise_for_status.return_value = None
        captured = {}

        def capture_post(_url, data=None, **_kwargs):
            captured["message"] = data.decode("utf-8")
            return response

        with mock.patch("requests.post", side_effect=capture_post):
            m.send_alert(result)

        self.assertIn(
            "Best Offer: an offer of $254.62 (=55% line) would make this a steal",
            captured["message"],
        )


class GolfEquipmentGate(unittest.TestCase):
    def _result(self, price=200, **golf_fields):
        result = {
            "price": price,
            "search_query": "golf club set",
            "listing": {"title": "Golf Set"},
            # Default fixture is exactly 50% under value so tests focused on
            # playability/brand/handedness reach those later checks.
            "estimated_resale_value": 400 if price <= 200 else 600,
            "price_confidence": "medium",
            "golf_handedness_confirmed": True,
            "golf_brand_claims_confirmed": True,
            "golf_identified_brand": "Titleist",
        }
        result.update(golf_fields)
        return result

    def test_no_ai_check_yet_is_retry_eligible(self):
        reason = m.is_blocked_by_steal_quality_gate(self._result(), category="golf-equipment")
        self.assertIn("no AI price", reason)

    def test_over_price_cap_is_permanently_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=300.01, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False),
            category="golf-equipment",
        )
        self.assertIsNotNone(reason)
        self.assertNotIn("no AI price", reason)  # permanent, not retry-eligible

    def test_price_at_hard_cap_clears(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=300, golf_ai_checked=True, golf_is_playable_first_set=True,
                         golf_is_starter_kit=False, damage_found=False),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_playable_starter_kit_is_allowed(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=True, damage_found=False),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_unplayable_collection_is_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=False,
                          golf_is_starter_kit=False, damage_found=False),
            category="golf-equipment",
        )
        self.assertIsNotNone(reason)

    def test_incoherent_grab_bag_blocks_but_compatible_mixed_combo_passes(self):
        listings = (
            ({
                "title": "7 Right 6 irons. Taylormade aeroburner,R11,R9 TP,rocketballz",
                "description": (
                    "Seven individual irons from TaylorMade, Cleveland, and Mizuno "
                    "production lines and eras"
                ),
                "image": {"imageUrl": "https://example.test/grab-bag.jpg"},
            }, {
                "is_playable_first_set": False,
                "identified_brand": "TaylorMade / Cleveland / Mizuno",
                "summary": (
                    "Incoherent multi-brand, multi-era grab-bag with no matched-set logic"
                ),
            }),
            ({
                "title": "Ping Eye2 irons with Callaway Big Bertha driver and woods",
                "description": "Right-handed adult irons-and-woods combo",
                "image": {"imageUrl": "https://example.test/compatible-combo.jpg"},
            }, {
                "is_playable_first_set": True,
                "identified_brand": "Ping / Callaway",
                "summary": "Coherent Ping iron set with compatible Callaway woods",
            }),
        )
        ai_results = iter(ai_result for _, ai_result in listings)

        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(
            m, "_call_photo_check", side_effect=lambda *_args, **_kwargs: next(ai_results)
        ) as photo_check:
            gate_reasons = []
            for listing, expected_ai_result in listings:
                ai_result = m.check_photos_with_gemini(
                    listing, category="golf-equipment", current_month_name="August"
                )
                self.assertEqual(ai_result, expected_ai_result)
                gate_reasons.append(m.is_blocked_by_steal_quality_gate(
                    self._result(
                        listing=listing,
                        golf_ai_checked=True,
                        golf_is_playable_first_set=ai_result["is_playable_first_set"],
                        golf_is_starter_kit=False,
                        golf_is_left_handed=False,
                        golf_handedness_confirmed=True,
                        golf_brand_claims_confirmed=True,
                        golf_identified_brand=ai_result["identified_brand"],
                        golf_counterfeit_suspected=False,
                        damage_found=False,
                    ),
                    category="golf-equipment",
                ))

        self.assertIn("did not confirm a playable first set", gate_reasons[0])
        self.assertIsNone(gate_reasons[1])
        prompt = photo_check.call_args_list[0].args[0]
        self.assertIn("INCOHERENT GRAB-BAG", prompt)
        self.assertIn("different, unrelated manufacturers, product lines, or eras", prompt)
        self.assertIn("not sold or built together as a matched or reasonably-compatible set", prompt)
        self.assertIn("Ping Eye2 irons with Callaway Big Bertha woods", prompt)
        self.assertIn("distinct from mere incompleteness", prompt)
        self.assertIn("TaylorMade RBZ Tour drivers", prompt)
        self.assertIn("$93.49 on April 9", prompt)
        self.assertIn("PXG 0211 Z replacement 8- and 9-irons", prompt)
        self.assertIn("itemize every visually verified club", prompt)
        self.assertIn("calibration evidence, not automatic values", prompt)

    def test_playable_partial_set_under_cap_clears_the_gate(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=250, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_price_over_ai_resale_estimate_is_blocked_even_under_the_cap(self):
        # Loosening golf relaxed COMPLETENESS and brand tier, NOT price
        # discipline - the goal is still "a fire deal on a set". Paying over
        # the AI's own resale estimate is a bad buy even for a playable,
        # right-handed, under-cap set.
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=159, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          estimated_resale_value=120.0),
            category="golf-equipment",
        )
        self.assertIsNotNone(reason)
        self.assertIn("resale estimate", reason)

    def test_positive_but_sub_50_percent_discount_is_not_a_delivered_deal(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=100, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          estimated_resale_value=120.0),
            category="golf-equipment",
        )
        self.assertIn("needs at least 50%", reason)

    def test_clean_modern_set_under_200_bypasses_only_relative_price_test(self):
        result = self._result(
            price=190.0,
            listing={
                "title": "Callaway Rogue CF18 4-9 Irons Right Handed",
                "shippingOptions": [{"shippingCost": {"value": "9.99"}}],
            },
            shipping_cost_known=True,
            estimated_resale_value=150.0,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=False,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Callaway",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )

        self.assertIsNone(m.golf_full_set_only_reason(result))
        self.assertTrue(m.golf_modern_set_absolute_price_path_applies(result, 190.0))
        self.assertIsNotNone(
            m.is_blocked_by_steal_quality_gate(result, category="golf-equipment")
        )
        self.assertNotIn("golf_delivery_path", result)

    def test_modern_absolute_path_preserves_every_non_relative_veto(self):
        base = self._result(
            price=190.0,
            listing={"title": "Callaway Rogue CF18 4-9 Irons Right Handed"},
            shipping_cost_known=True,
            estimated_resale_value=150.0,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=False,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Callaway",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        controls = {
            "unknown shipping": {"shipping_cost_known": False},
            "over ceiling": {"price": 225.01},
            "left handed": {"golf_is_left_handed": True},
            "handedness unknown": {
                "listing": {"title": "Callaway Rogue CF18 4-9 Irons"},
                "golf_handedness_confirmed": False,
            },
            "brand claim unconfirmed": {"golf_brand_claims_confirmed": False},
            "counterfeit": {"golf_counterfeit_suspected": True},
            "damage": {"damage_found": True},
            "not playable": {"golf_is_playable_first_set": False},
            "vintage": {
                "listing": {"title": "Callaway X-20 4-9 Irons Right Handed"}
            },
            "junk": {
                "listing": {"title": "Assorted Callaway Rogue 4-9 Irons Right Handed"}
            },
            "blade": {
                "listing": {"title": "Callaway Rogue Muscle Back Blade Irons 4-9 RH"}
            },
            "too few irons": {
                "listing": {"title": "Callaway Rogue Iron Set 7-PW Right Handed"}
            },
            "obscure brand": {"golf_identified_brand": "Unknown House Brand"},
        }
        for label, changes in controls.items():
            with self.subTest(label=label):
                result = dict(base)
                result.update(changes)
                reason = m.is_blocked_by_steal_quality_gate(
                    result, category="golf-equipment"
                )
                if reason is None:
                    reason = m.golf_full_set_only_reason(result)
                self.assertIsNotNone(reason)
                self.assertNotEqual(
                    result.get("golf_delivery_path"), "modern-set-under-200"
                )

        low_confidence = dict(base, price_confidence="low")
        self.assertTrue(m.golf_modern_set_absolute_price_path_applies(
            low_confidence, 190.0
        ))
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(
            low_confidence, category="golf-equipment"
        ))
        self.assertNotIn("golf_delivery_path", low_confidence)

    def test_modern_absolute_225_boundary_with_known_shipping(self):
        base = self._result(
            listing={
                "title": "Callaway Rogue CF18 4-9 Irons Right Handed",
                "shippingOptions": [{"shippingCost": {"value": "10.00"}}],
            },
            shipping_cost_known=True,
            estimated_resale_value=150.0,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=False,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Callaway",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )

        under = dict(base, price=210.0)
        self.assertTrue(m.golf_modern_set_absolute_price_path_applies(under, 210.0))
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(
            under, category="golf-equipment"
        ))
        self.assertNotIn("golf_delivery_path", under)

        over = dict(base, price=230.0)
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(
            over, category="golf-equipment"
        ))
        self.assertNotIn("golf_delivery_path", over)

        low_confidence = dict(base, price=210.0, price_confidence="low")
        self.assertTrue(m.golf_modern_set_absolute_price_path_applies(
            low_confidence, 210.0
        ))
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(
            low_confidence, category="golf-equipment"
        ))
        self.assertNotIn("golf_delivery_path", low_confidence)

    def test_relative_steal_path_is_unchanged_when_shipping_is_unknown(self):
        result = self._result(
            price=140.45,
            listing={"title": "Callaway Rogue Irons 5-PW AW Right Handed"},
            shipping_cost_known=False,
            estimated_resale_value=450.0,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Callaway",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(result, category="golf-equipment")
        )
        self.assertNotIn("golf_delivery_path", result)

    def test_ebay_zero_shipping_is_known_only_when_explicit(self):
        self.assertFalse(m.is_shipping_cost_known({"platform": "ebay_scraped"}))
        self.assertFalse(m.is_shipping_cost_known({"platform": "ebay"}))
        self.assertTrue(m.is_shipping_cost_known({
            "platform": "ebay",
            "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
        }))
        self.assertTrue(m.is_shipping_cost_known({
            "platform": "ebay_scraped",
            "shippingOptions": [{"shippingCost": {"value": "38.05"}}],
        }))
        self.assertTrue(m.is_shipping_cost_known({"platform": "shopgoodwill"}))

    def test_ebay_detail_shipping_refreshes_tax_inclusive_landed_price(self):
        listing = {
            "platform": "ebay",
            "shippingOptions": [{"shippingCost": {"value": "38.05"}}],
        }
        result = {}
        item_plus_shipping = m._refresh_result_shipping(result, listing, 170.0)
        self.assertAlmostEqual(item_plus_shipping, 208.05)
        self.assertAlmostEqual(result["price"], 224.694)
        self.assertEqual(result["shipping_cost"], 38.05)
        self.assertIs(result["shipping_cost_known"], True)

    def test_modern_model_evidence_is_brand_paired_or_ai_year_confirmed(self):
        base = {
            "listing": {"title": "Callaway Rogue CF18 4-9 Irons"},
            "golf_identified_brand": "Callaway",
        }
        self.assertTrue(m.golf_has_modern_model_evidence(base))
        self.assertTrue(m.golf_has_modern_model_evidence({
            "listing": {"title": "Cobra Aerojet 5-PW Irons"},
            "golf_identified_brand": "Cobra",
            "golf_identified_model": "Aerojet",
            "golf_model_release_year": 2023,
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "Ben Hogan Apex 3-PW Irons"},
            "golf_identified_brand": "Ben Hogan",
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "AcuLine Stealth III Iron Set"},
            "golf_identified_brand": "AcuLine",
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "Callaway X-14 Iron Set"},
            "golf_identified_brand": "Callaway",
            "golf_model_release_year": 2000,
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "Generic cavity-back iron set"},
            "golf_identified_brand": "Callaway",
            "golf_model_release_year": 2020,
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "Mizuno JPX 800 4-PW Iron Set"},
            "golf_identified_brand": "Mizuno",
        }))
        self.assertFalse(m.golf_has_modern_model_evidence({
            "listing": {"title": "Titleist AP2 Iron Set"},
            "golf_identified_brand": "Titleist",
        }))
        self.assertTrue(m.golf_has_modern_model_evidence({
            "listing": {"title": "Titleist AP1 714 5-PW Iron Set"},
            "golf_identified_brand": "Titleist",
        }))

    def test_no_resale_estimate_is_retry_eligible_instead_of_alerting_unpriced(self):
        # Real production fixture: the $265 complete set was sent even though
        # its completed AI check returned no usable value. That cannot support
        # the claim that it is a deal, so keep it pending for a priced check.
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=265, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          estimated_resale_value=None),
            category="golf-equipment",
        )
        self.assertIn("no AI price estimate", reason)
        self.assertIn("no usable resale value", reason)
        self.assertEqual(m.disposition_code_for({"reason": reason}), "AI_NO_PRICE")

    def test_real_review_examples_use_honest_existing_rating_buckets(self):
        fixtures = (
            # Reported estimate was conservative; it is only Good Deal as-is.
            ("Wilson Patty Berg 8-piece", 20.66, 30.0, "Good Deal", True),
            # The user's strongest reported candidate clears the normal bar.
            ("Warrior six irons", 25.96, 60.0, "Great Deal", False),
            # Completed-sales evidence says these estimates are fair/generous,
            # so neither ordinary Cleveland wedge is a 50%-under-market deal.
            ("Cleveland RTX-3 56", 42.35, 60.0, "Fair", True),
            ("Cleveland 588 RTX 2.0 56", 38.15, 45.0, "Fair", True),
        )
        for title, price, resale, expected_rating, should_block in fixtures:
            with self.subTest(title=title):
                rating, _discount = m.compute_deal_rating(price, resale)
                self.assertEqual(rating, expected_rating)
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(
                        price=price,
                        listing={"title": title},
                        golf_ai_checked=True,
                        golf_is_playable_first_set=True,
                        estimated_resale_value=resale,
                        damage_found=False,
                    ),
                    category="golf-equipment",
                )
                self.assertEqual(reason is not None, should_block)
                if should_block:
                    self.assertEqual(
                        m.disposition_code_for({"reason": reason}),
                        "BELOW_MARGIN",
                    )

    def test_wilson_patty_berg_completed_comp_changes_reported_buy_to_steal(self):
        rating, discount = m.compute_deal_rating(20.66, 74.39)
        self.assertEqual((rating, discount), ("Steal", 72))
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                price=20.66,
                listing={"title": "Wilson Patty Berg Cup Defender Golf Club Set Of 8 Pcs"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Wilson Patty Berg Cup Defender",
                estimated_resale_value=74.39,
                damage_found=False,
            ),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_left_handed_clubs_are_blocked(self):
        # Real live miss: right-handed buyer, AI now identifies handedness
        # from the photos as a backstop to the query-level "-lefty" exclude.
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_is_left_handed=True),
            category="golf-equipment",
        )
        self.assertIsNotNone(reason)
        self.assertIn("left-handed", reason)

    def test_right_handed_clubs_clear_the_handedness_check(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(price=250, golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_is_left_handed=False),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_unconfirmed_handedness_is_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_is_left_handed=False, golf_handedness_confirmed=False),
            category="golf-equipment",
        )
        self.assertEqual(
            reason,
            "golf-equipment bar: AI could not visually confirm right-handed clubs",
        )

    def test_unconfirmed_brand_claims_are_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_is_left_handed=False, golf_brand_claims_confirmed=False),
            category="golf-equipment",
        )
        self.assertEqual(
            reason,
            "golf-equipment bar: AI could not confirm the clubs match their claimed brand/model",
        )

    def test_blocked_brands_are_rejected_even_when_every_other_check_passes(self):
        for brand in (
            "Golden Bear boxed set",
            "GS.1",
            "GS-1",
            "Tour Edge base/non-Exotics line",
            "Top Flite",
            "Top-Flite",
        ):
            with self.subTest(brand=brand):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(
                        golf_ai_checked=True,
                        golf_is_playable_first_set=True,
                        golf_is_starter_kit=False,
                        golf_is_left_handed=False,
                        golf_handedness_confirmed=True,
                        golf_brand_claims_confirmed=True,
                        golf_identified_brand=brand,
                        golf_counterfeit_suspected=False,
                        damage_found=False,
                    ),
                    category="golf-equipment",
                )
                self.assertIn("blocked brand", reason)
                self.assertIn(brand.lower(), reason.lower())

    def test_acceptable_first_set_brands_and_free_text_are_not_blocked(self):
        for brand in (
            "Wilson",
            "Wilson Staff",
            "Wilson Staff Model",
            "Callaway/Strata",
            "Titleist (precise model illegible)",
        ):
            with self.subTest(brand=brand):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._result(
                        golf_ai_checked=True,
                        golf_is_playable_first_set=True,
                        golf_is_starter_kit=True,
                        golf_is_left_handed=False,
                        golf_handedness_confirmed=True,
                        golf_brand_claims_confirmed=True,
                        golf_identified_brand=brand,
                        golf_counterfeit_suspected=False,
                        damage_found=False,
                    ),
                    category="golf-equipment",
                )
                self.assertIsNone(reason)

    def test_tour_edge_exotics_preserves_the_premium_line_carve_out(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_is_left_handed=False,
                          golf_identified_brand="Tour Edge Exotics"),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_confirmed_exotics_title_survives_lossy_ai_parent_brand(self):
        # Exact production shape: vision confirmed the listing's claims but
        # returned only the parent "Tour Edge" in identified_brand. The row
        # is still not a deal ($296.80 versus $250), but its rejection must be
        # the honest margin reason rather than misclassifying Exotics as the
        # blocked base tier.
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                price=296.8,
                listing={
                    "title": (
                        "Tour Edge EXOTICS CBX FORGED Blade Golf Clubs set "
                        "Irons 4-PW w X Flex KBS Tour"
                    )
                },
                estimated_resale_value=250,
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_left_handed=False,
                golf_handedness_confirmed=True,
                golf_brand_claims_confirmed=True,
                golf_identified_brand="Tour Edge",
                golf_counterfeit_suspected=False,
                damage_found=False,
            ),
            category="golf-equipment",
        )
        self.assertIn("resale estimate", reason)
        self.assertNotIn("blocked brand", reason)

    def test_exotics_title_alone_cannot_bypass_unconfirmed_brand_claim(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                listing={"title": "Tour Edge EXOTICS CBX Forged iron set"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_brand_claims_confirmed=False,
                golf_identified_brand="Tour Edge",
                damage_found=False,
            ),
            category="golf-equipment",
        )
        self.assertIn("blocked brand", reason)

    def test_tour_edge_exotics_does_not_hide_another_blocked_brand_tier(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                         golf_is_starter_kit=True, golf_is_left_handed=False,
                         golf_handedness_confirmed=True, golf_brand_claims_confirmed=True,
                         golf_identified_brand="Golden Bear / Tour Edge Exotics",
                         golf_counterfeit_suspected=False, damage_found=False),
            category="golf-equipment",
        )
        self.assertIn("blocked brand", reason)

    def test_counterfeit_suspected_is_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(golf_ai_checked=True, golf_is_playable_first_set=True,
                          golf_is_starter_kit=False, damage_found=False,
                          golf_counterfeit_suspected=True),
            category="golf-equipment",
        )
        self.assertIsNotNone(reason)
        self.assertIn("counterfeit", reason)

    def test_golf_club_title_bypasses_apparel_corporate_logo_filter(self):
        listing = {
            "title": "Mens Right Hand Golf Club Set Bag 5 Irons Putter",
            "description": "Local pickup",
            "price": {"value": 250},
        }
        result = m.score_listing(listing, gap_report=None, category="golf-equipment")
        self.assertEqual(result["verdict"], "REVIEW")

    def test_golf_still_hard_blocks_youth_title(self):
        listing = {
            "title": "Youth Golf Club Set",
            "description": "",
            "price": {"value": 50},
        }
        result = m.score_listing(listing, gap_report=None, category="golf-equipment")
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("excluded gender", result["reason"])

    def test_title_prefilter_rejects_real_production_wrong_items(self):
        cases = (
            ("Golf club set", "Crooks & Creed Golf Clubs Silk Necktie"),
            ("golf clubs", "Silver Metal Crossed Golf Clubs Belt Buckle"),
            ("golf clubs", "Peter Millar Skull Golf Clubs Embroidered Web Belt"),
            ("golf clubs", "Gildan Golf Skull Crossed Clubs Graphic Hoodie"),
            ("complete golf iron set", "3 Pc. Cast Iron Frying Pans"),
            ("golf clubs garage", "Wooden Golf Bag Organizer Holds 2 Bags"),
            ("Callaway Mavrik irons", "CALLAWAY MAVRIK IRONS 6 IRON STEEL REGULAR"),
            ("TaylorMade driver", "TaylorMade British Open Fairway Wood Headcover"),
            ("Ping G400 irons", "Ping G400 replacement 7 iron"),
        )
        for query, title in cases:
            with self.subTest(query=query, title=title):
                self.assertIsNotNone(m.golf_wrong_item_title_reason(title, query))

    def test_title_prefilter_keeps_real_sets_and_requested_components(self):
        cases = (
            ("golf club set", "Golf clubs and bag"),
            ("complete golf iron set", "Ping G410 iron set"),
            ("golf club set", "Cleaveland CG RED 3-PW + CG10 56"),
            ("golf club set", "Cleveland TA7 4i-PW"),
            ("TaylorMade RBZ irons", "Lot Of TaylorMade And One RBZ Golf Irons"),
            ("golf clubs", "Callaway Mixed Woods and Hybrids Golf Clubs Right Handed (3)"),
            ("TaylorMade driver", "TaylorMade Burner 9.5 Driver Reax shaft with cover"),
            ("odyssey white hot putter", "Odyssey White Hot Mid Putter 37 Inch RH"),
            ("cleveland rtx wedge 56", "Cleveland RTX 56 Degree Wedge Right Hand"),
            ("sun mountain OR ogio golf stand bag", "OGIO Golf Stand Bag 5-Way Divider"),
        )
        for query, title in cases:
            with self.subTest(query=query, title=title):
                self.assertIsNone(m.golf_wrong_item_title_reason(title, query))

    def test_title_prefilter_drops_per_club_listings_and_iron_weights(self):
        # Real 2026-10-13 rows that jumped the steal-ratio photo queue.
        rejected = (
            "Mizuno JPX 921 Tour Individual Irons - Choose Club 4-PW + GAP Wedge",
            "2023 Mizuno JPX 923 HM Indivdual Irons- -Choose Hand, Shaft,Flex and Loft",
            "Callaway Apex Ai 300 Single Irons - New 2024 - Choose Set & Shaft",
            "(YOU PICK) Callaway Apex Forged Irons, KBS Tour C-Taper 120 S Flex",
            "（Dunlop Srixon ZX5 MkII Irons (Single) Dynamic Gold DST [SW]Golf RH Set）",
            "Golf Weight Fit PING G440/G730/G430/G425/G410/G730/I230/I525/i59/Gle3",
            "Ping Toe Weights Ping Irons i230 G425 i525 i59 G410 G710 G740 G L",
        )
        for title in rejected:
            with self.subTest(title=title):
                self.assertIsNotNone(m.golf_wrong_item_title_reason(title, "ping g425 irons"))
        kept = (
            "Principle Golf Flow Weight System HMG40 Iron Set 3-PW 8pc RH Steel",
            "Callaway Rogue ST Max 5-6-7-8-9-Pw-Aw-Sw 8pcs RH Constant Weight Golf Iron Set",
            "Titleist T100 2019 Irons / 4-9i / Stiff Flex AMT Tour White S300 Shafts",
            "Ping i500 Irons / 5-9i / Red Dot / Regular Flex UST Mamiya Recoil ES 780 Shafts",
            "Finesse Square Two Golf Clubs (10PCS) - LIGHT WEIGHT HIGH LAUNCH SHAFTS",
        )
        for title in kept:
            with self.subTest(title=title):
                self.assertIsNone(m.golf_wrong_item_title_reason(title, "golf club set"))

    def test_counted_singular_group_does_not_bypass_the_iron_set_shape_gate(self):
        title = (
            "Callaway RAZR EDGE Set (5ct) Iron 5, 7-9, S Uni-flex Steel RH "
            "Golf Club"
        )
        self.assertIsNone(
            m.golf_wrong_item_title_reason(title, "callaway golf set")
        )
        for variant in (
            "Callaway Rogue 5pc Iron RH",
            "Ping G400 5 piece Iron RH",
            "Cobra Fly-XL 13-Piece Golf Club RH",
        ):
            with self.subTest(variant=variant):
                self.assertIsNone(
                    m.golf_wrong_item_title_reason(variant, "golf club set")
                )
        result = self._result(
            listing={"title": title},
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Callaway",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        self.assertIn("gapped/non-contiguous", m.golf_full_set_only_reason(result))

    def test_title_prefilter_moves_deterministic_final_golf_rejects_before_ai(self):
        rejected = (
            ("golf club set", "RAM Golf Right Hand Club Set With Bag"),
            ("golf club set", "Callaway Complete Golf Set Left Handed LH"),
        )
        for query, title in rejected:
            with self.subTest(title=title):
                self.assertIsNotNone(m.golf_wrong_item_title_reason(title, query))

        # Conflicting seller shorthand is ambiguous and the settled premium
        # Tour Edge sub-line remains eligible for the photo gate.
        self.assertIsNone(m.golf_wrong_item_title_reason(
            "Ping PAL Putter LH Steel Right Handed", "ping putter"
        ))
        self.assertIsNone(m.golf_wrong_item_title_reason(
            "Tour Edge Exotics CBX Forged 4-PW Iron Set RH", "golf iron set"
        ))

    def test_real_top_flite_and_wilson_blade_deliveries_fail_closed(self):
        # Exact production titles/queries from delivered ShopGoodwill rows
        # 276873033 and 277016153. Both facts are explicit before vision, so
        # neither may consume an AI slot or depend on its resale guess.
        cases = (
            (
                "golf club set -junior -youth -kids -ladies -womens "
                "-\"only\" -\"left hand\" -lefty -\"left handed\" -scarf",
                "Top-Flite Golf Club Set with Bag 3,5,7,9 Irons, Putter, "
                "3 Wood, Driver",
                "blocked golf brand 'top flite'",
            ),
            (
                "golf clubs -junior -youth -kids -ladies -womens "
                "-\"left hand\" -lefty -\"left handed\" -scarf",
                "Vintage 5 Wilson X31 Muscle-Back Blade Iron Golf Clubs",
                "beginner-unsuitable iron type",
            ),
        )
        for query, title, expected in cases:
            with self.subTest(title=title):
                reason = m.golf_wrong_item_title_reason(title, query)
                self.assertIsNotNone(reason)
                self.assertIn(expected, reason)

        # Backtest controls: Wilson remains a valid major brand, and the word
        # Blade on a putter must not turn into an all-club exclusion.
        self.assertIsNone(m.golf_wrong_item_title_reason(
            "Wilson Staff D9 Forged 5-PW Iron Set RH", "golf iron set"
        ))
        self.assertIsNone(m.golf_wrong_item_title_reason(
            'Vintage PING KARSTEN J-BLADE 35" PUTTER RH', "ping putter"
        ))
        self.assertIsNone(m.golf_wrong_item_title_reason(
            "Top-flite Golf Bag With Assorted Wilson, Callaway, and Lynx Golf Clubs",
            "golf clubs",
        ))

    def test_requested_single_component_can_clear_without_being_a_set(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                price=29.15,
                search_query="odyssey white hot putter -lefty",
                listing={"title": "Odyssey White Hot Mid Putter 37 Inch RH"},
                golf_ai_checked=True,
                golf_is_playable_first_set=False,
                golf_is_wanted_component=True,
                golf_is_left_handed=False,
                golf_handedness_confirmed=True,
                golf_brand_claims_present=True,
                golf_brand_claims_confirmed=True,
                golf_identified_brand="Odyssey",
                golf_counterfeit_suspected=False,
                damage_found=False,
                estimated_resale_value=75,
            ),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_stand_bag_component_does_not_require_handedness(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                price=40,
                search_query="golf stand bag -junior",
                listing={"title": "Golf Stand Bag"},
                golf_ai_checked=True,
                golf_is_playable_first_set=False,
                golf_is_wanted_component=True,
                golf_handedness_confirmed=False,
                golf_brand_claims_present=False,
                golf_brand_claims_confirmed=False,
                golf_identified_brand="unknown",
                golf_counterfeit_suspected=False,
                damage_found=False,
                estimated_resale_value=80,
            ),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_generic_set_without_a_brand_claim_is_not_a_fake_mismatch(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._result(
                search_query="golf club set",
                listing={"title": "Golf clubs and bag"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_wanted_component=False,
                golf_is_left_handed=False,
                golf_handedness_confirmed=True,
                golf_brand_claims_present=False,
                golf_brand_claims_confirmed=False,
                golf_identified_brand="unknown",
                golf_counterfeit_suspected=False,
                damage_found=False,
            ),
            category="golf-equipment",
        )
        self.assertIsNone(reason)

    def test_real_low_confidence_callaway_and_adams_full_sets_now_clear(self):
        # Exact production rows 277179272 and 277097903. Both already cleared
        # the established >=50%-under bar; the bounded <=$40 full-set exception
        # must remove only the low-confidence/uncertain-metadata leaks.
        rows = (
            self._result(
                price=35.4994,
                search_query=(
                    'golf club set -junior -youth -kids -ladies -womens '
                    '-"only" -"left hand" -lefty -"left handed" -scarf'
                ),
                listing={
                    "itemId": "shopgoodwill:277179272",
                    "title": "Lot Callaway Big Bertha Golf Club Set With Stand Bag",
                },
                estimated_resale_value=120.0,
                price_confidence="low",
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_wanted_component=False,
                golf_is_starter_kit=True,
                golf_is_left_handed=False,
                golf_handedness_confirmed=False,
                golf_brand_claims_present=True,
                golf_brand_claims_confirmed=True,
                golf_identified_brand="Callaway",
                golf_counterfeit_suspected=False,
                damage_found=False,
            ),
            self._result(
                price=20.6594,
                search_query=(
                    'golf stand bag -junior -youth -kids -ladies -womens '
                    '-"left hand" -lefty -"left handed" -senior'
                ),
                listing={
                    "itemId": "shopgoodwill:277097903",
                    "title": (
                        "Adams Golf Tight Lies Right Handed Golf Club Set With "
                        "Stand Bag Woods Irons"
                    ),
                },
                estimated_resale_value=75.0,
                price_confidence="low",
                golf_ai_checked=True,
                golf_component_kind="stand-bag",
                golf_is_playable_first_set=True,
                golf_is_wanted_component=True,
                golf_is_starter_kit=True,
                golf_is_left_handed=False,
                golf_handedness_confirmed=False,
                golf_brand_claims_present=True,
                golf_brand_claims_confirmed=False,
                golf_identified_brand="Adams",
                golf_counterfeit_suspected=False,
                damage_found=False,
            ),
        )
        for result in rows:
            with self.subTest(item_id=result["listing"]["itemId"]):
                self.assertIsNone(m.golf_full_set_only_reason(result))
                self.assertIsNone(m.is_blocked_by_steal_quality_gate(
                    result, category="golf-equipment"
                ))

    def test_full_set_only_exact_junk_rows_and_controls(self):
        suppressed = (
            self._result(
                price=23.8394,
                listing={
                    "itemId": "shopgoodwill:277487924",
                    "title": (
                        "Lot Of Assorted Wilson Prostaff Ultra Mixed Variety "
                        "Golf Clubs In Case"
                    ),
                },
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_starter_kit=True,
                golf_identified_brand="Wilson",
                damage_found=False,
            ),
            self._result(
                price=33.92,
                search_query="TaylorMade driver -lefty",
                listing={
                    "itemId": "v1|318895920289|0",
                    "title": "Taylormade Jetspeed RH Driver 10.5 Matrix 49 Grams Shaft",
                },
                golf_ai_checked=True,
                golf_component_kind="driver",
                golf_is_playable_first_set=False,
                golf_is_wanted_component=True,
                golf_identified_brand="TaylorMade",
                damage_found=False,
            ),
            self._result(
                price=36.57,
                listing={
                    "itemId": "shopgoodwill:277348678",
                    "title": (
                        "Vintage PING Eye Golf Irons Set Chrome Steel Shafts "
                        "Black Grips Right Handed"
                    ),
                },
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_starter_kit=False,
                golf_identified_brand="Ping",
                damage_found=False,
            ),
            self._result(
                price=19.5994,
                search_query="TaylorMade driver -lefty",
                listing={
                    "itemId": "shopgoodwill:277745023",
                    "title": (
                        "TaylorMade Titanium Driver 9.5 Degree Loft S-90 Plus "
                        "Shaft Right Hand"
                    ),
                },
                golf_ai_checked=True,
                golf_component_kind="driver",
                golf_is_playable_first_set=False,
                golf_is_wanted_component=True,
                golf_identified_brand="TaylorMade",
                damage_found=False,
            ),
            self._result(
                price=24.38,
                search_query="ping karsten putter -lefty",
                listing={
                    "itemId": "v1|366660632022|0",
                    "title": (
                        "Original VTG Ping Anser Karsten RH Slotted Putter, "
                        "Box 9990 Phoenix AZ 85068"
                    ),
                },
                golf_ai_checked=True,
                golf_component_kind="putter",
                golf_is_playable_first_set=False,
                golf_is_wanted_component=True,
                golf_identified_brand="Ping",
                damage_found=False,
            ),
        )
        for result in suppressed:
            with self.subTest(item_id=result["listing"]["itemId"]):
                reason = m.golf_full_set_only_reason(result)
                self.assertIsNotNone(reason)
                self.assertEqual(
                    m.disposition_code_for({"reason": reason}),
                    "GOLF_FULL_SET_ONLY_REJECT",
                )

        wilson_prestige = self._result(
            price=35.4782,
            search_query="golf irons set -lefty",
            listing={
                "itemId": "shopgoodwill:277513478",
                "title": (
                    "Wilson Prestige Irons PW Hybrid Putters & SW Golf Club Set "
                    "w/ Jones Sports Bag"
                ),
            },
            estimated_resale_value=75.0,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=True,
            golf_identified_brand="Wilson",
            damage_found=False,
        )
        # Owner decision 2026-09-21: Wilson Prestige is too low-tier. Plain
        # "Wilson" is not a mainstream full-set brand; only "Wilson Staff" is.
        self.assertEqual(
            m.golf_full_set_only_reason(wilson_prestige),
            "golf full-set-only: no recognizable mainstream club brand identified",
        )
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            wilson_prestige, category="golf-equipment"
        ))

        # Must-not-alert controls: cheap is never enough to override an
        # affirmative LH/damage/counterfeit veto or an obscure/incomplete set.
        callaway = self._result(
            price=35.4994,
            listing={"title": "Callaway Complete Golf Set With Bag"},
            estimated_resale_value=120.0,
            price_confidence="low",
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=True,
            golf_identified_brand="Callaway",
            golf_is_left_handed=False,
            golf_handedness_confirmed=False,
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        for field in ("golf_is_left_handed", "golf_counterfeit_suspected", "damage_found"):
            candidate = dict(callaway, **{field: True})
            with self.subTest(veto=field):
                self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(
                    candidate, category="golf-equipment"
                ))
        obscure = dict(callaway, golf_identified_brand="Acculine")
        self.assertIsNotNone(m.golf_full_set_only_reason(obscure))

    def test_pre_2012_named_models_are_vintage_gate_rejects(self):
        old_models = (
            ("TaylorMade Burner 2.0", "TaylorMade"),
            ("Callaway X-20", "Callaway"),
            ("Callaway X-22", "Callaway"),
            ("Callaway X-24", "Callaway"),
            ("Callaway Diablo Edge", "Callaway"),
            ("Ping G10", "Ping"),
            ("Ping G15", "Ping"),
            ("Ping G20", "Ping"),
        )
        for model, brand in old_models:
            result = self._result(
                listing={"title": f"{model} 5-PW Iron Set RH"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand=brand,
            )
            with self.subTest(model=model):
                reason = m.golf_full_set_only_reason(result)
                self.assertIn("pre-2012 vintage model", reason)
                self.assertEqual(
                    m.disposition_code_for({"reason": reason}),
                    "GOLF_FULL_SET_ONLY_REJECT",
                )

        description_only = self._result(
            listing={
                "title": "Callaway 5-PW Iron Set RH",
                "description": "Matching Callaway X-22 irons.",
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Callaway",
        )
        self.assertIn(
            "pre-2012 vintage model",
            m.golf_full_set_only_reason(description_only),
        )

    def test_confirmed_modern_models_are_not_vintage_gate_rejects(self):
        modern_models = (
            ("TaylorMade M2", "TaylorMade"),
            ("TaylorMade M4", "TaylorMade"),
            ("Callaway Rogue", "Callaway"),
            ("Callaway Mavrik", "Callaway"),
            ("Ping G30", "Ping"),
            ("Ping G400", "Ping"),
            ("Cobra F8", "Cobra"),
            ("TaylorMade RBZ", "TaylorMade"),
        )
        for model, brand in modern_models:
            result = self._result(
                listing={"title": f"{model} 5-PW Iron Set RH"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand=brand,
            )
            with self.subTest(model=model):
                self.assertIsNone(m.golf_full_set_only_reason(result))

    def test_researched_pre_2012_model_families_and_ai_year_are_rejected(self):
        old_models = (
            ("PING Eye2", "Ping"),
            ("PING Zing 2", "Ping"),
            ("PING ISI-K", "Ping"),
            ("PING IST", "Ping"),
            ("PING i3+", "Ping"),
            ("PING i5", "Ping"),
            ("PING i10", "Ping"),
            ("PING i15", "Ping"),
            ("Titleist DCI 962", "Titleist"),
            ("Titleist 690 CB", "Titleist"),
            ("Titleist AP1 712", "Titleist"),
            ("Callaway Steelhead X-14", "Callaway"),
            ("Callaway Golf Steelhead X-14", "Callaway"),
            ("Callaway Steelhead Pro Series X-14", "Callaway"),
            ("Callaway Hawk Eye", "Callaway"),
            ("TaylorMade Burner", "TaylorMade"),
            ("TaylorMade r7 Draw", "TaylorMade"),
            ("TaylorMade RAC OS", "TaylorMade"),
            ("TaylorMade Tour Preferred TP", "TaylorMade"),
            ("Cobra S3 Pro", "Cobra"),
            ("Mizuno JPX 800", "Mizuno"),
            ("Mizuno MX-23", "Mizuno"),
            ("Mizuno MP-60", "Mizuno"),
            ("Wilson Staff 1200 LT", "Wilson Staff"),
            ("Adams Tight Lies GT iron set", "Adams"),
            ("Adams Idea a7OS", "Adams"),
            ("Ben Hogan Radial", "Ben Hogan"),
        )
        for model, brand in old_models:
            result = self._result(
                listing={"title": f"{model} 5-PW RH"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand=brand,
            )
            with self.subTest(model=model):
                self.assertIn(
                    "pre-2012 vintage model",
                    m.golf_full_set_only_reason(result),
                )

        ai_dated = self._result(
            listing={"title": "Cleveland Tour Action 5-PW RH Iron Set"},
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Cleveland",
            golf_identified_model="Tour Action TA5",
            golf_model_release_year=2001,
        )
        self.assertIn("AI identified pre-2012 model", m.golf_full_set_only_reason(ai_dated))

    def test_era_gate_protects_2012_boundary_and_classic_prose_controls(self):
        controls = (
            ("Adams Idea Black CB3 4-PW RH Iron Set", "Adams", 2012),
            ("PING i20 4-PW RH Iron Set", "Ping", 2012),
            ("PING i25 4-PW RH Iron Set", "Ping", 2014),
            ("Mizuno JPX 800 Pro 4-PW RH Iron Set", "Mizuno", 2012),
            ("Titleist AP1 714 4-PW RH Iron Set", "Titleist", 2013),
            ("Callaway Rogue 5-PW RH Classic Fit Iron Set", "Callaway", 2018),
            ("Callaway Rogue 5-PW RH classic condition Iron Set", "Callaway", 2018),
            ("TaylorMade Tour Preferred CB 4-PW RH Iron Set", "TaylorMade", 2013),
            ("Adams Tight Lies Plus 6-SW RH Iron Set", "Adams", 2015),
            ("Wilson Staff X31 6-SW RH Iron Set", "Wilson Staff", 2019),
        )
        for title, brand, year in controls:
            result = self._result(
                listing={"title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand=brand,
                golf_identified_model=title.split(" RH", 1)[0],
                golf_model_release_year=year,
            )
            with self.subTest(title=title):
                self.assertIsNone(m.golf_full_set_only_reason(result))

        for era_word in ("Classic", "Retro", "90s", "1990's", "80s", "Antique"):
            result = self._result(
                listing={"title": f"{era_word} Callaway 5-PW RH Iron Set"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Callaway",
            )
            with self.subTest(era_word=era_word):
                self.assertIn("junk wording", m.golf_full_set_only_reason(result))

        for release_year in (None, "2001", True, 2012.5):
            malformed = self._result(
                listing={"title": "Callaway Rogue 5-PW RH Iron Set"},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Callaway",
                golf_identified_model="Callaway Rogue",
                golf_model_release_year=release_year,
            )
            with self.subTest(release_year=release_year):
                self.assertIsNone(m.golf_full_set_only_reason(malformed))

    def test_explicit_missing_irons_mixed_fit_and_frankensets_are_hard_stops(self):
        bad_text = (
            "Callaway Rogue iron set missing 5 iron 6-PW RH",
            "Callaway Rogue iron set missing a 5 iron 6-PW RH",
            "TaylorMade M2 irons 5-PW RH - no 7 iron",
            "TaylorMade M2 irons 5-PW RH - lacks the 7 iron",
            "TaylorMade M2 irons 5-PW RH - does not come with the 7i",
            "Ping G400 5-PW RH, missing the PW",
            "Ping G400 5-PW RH, 5 iron omitted",
            "Ping G400 irons 5-PW green and black dots RH",
            "Ping G400 irons 5-PW green dot & black dot RH",
            "Ping G400 irons 5-PW mixed dots RH",
            "Ping G400 irons 5-PW different lie angles RH",
            "Titleist AP1 irons 5-PW mixed lofts RH",
            "Callaway Rogue 5-PW mismatched iron set RH",
            "Callaway Rogue 5-PW mixed iron set RH",
            "Callaway Rogue 5-PW assorted iron set RH",
            "Callaway Rogue 5-PW different iron models RH",
            "Callaway irons 5-PW and Ping irons 3-4 RH",
            "7 Right 6 irons. Taylormade aeroburner,R11,R9 TP,rocketballz",
        )
        for title in bad_text:
            result = self._result(
                listing={"title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Callaway",
            )
            with self.subTest(title=title):
                self.assertIsNotNone(m.golf_set_integrity_reason(result))
                self.assertIsNotNone(m.golf_full_set_only_reason(result))

        description_only = self._result(
            listing={
                "title": "Callaway Rogue 5-PW RH Iron Set",
                "description": "Please note: the 7 iron is missing.",
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Callaway",
        )
        self.assertIn("explicitly says an iron is missing", m.golf_full_set_only_reason(description_only))

        cosmetic_only = self._result(
            listing={"title": "Callaway Rogue 5-PW RH Iron Set mismatched grips"},
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Callaway",
        )
        self.assertIsNone(m.golf_set_integrity_reason(cosmetic_only))
        self.assertIsNone(m.golf_full_set_only_reason(cosmetic_only))

        spaced_gap = self._result(
            listing={
                "title": "Ben Hogan Radial Golf Irons Set 3 5 6 7 8 9 P Clubs"
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Ben Hogan",
        )
        self.assertEqual(
            m.golf_iron_set_title_reason(spaced_gap["listing"]["title"]),
            "gapped/non-contiguous loose irons are not an iron set",
        )
        self.assertIn(
            "gapped/non-contiguous",
            m.golf_full_set_only_reason(spaced_gap),
        )

        spaced_complete = self._result(
            listing={
                "title": "Callaway Rogue Golf Irons Set 4 5 6 7 8 9 P RH"
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Callaway",
        )
        self.assertIsNone(m.golf_iron_set_title_reason(
            spaced_complete["listing"]["title"]
        ))
        self.assertIsNone(m.golf_full_set_only_reason(spaced_complete))
        self.assertEqual(
            m._golf_club_run_text(spaced_complete["listing"]["title"]),
            "4 5 6 7 8 9 P (7 clubs)",
        )

    def test_small_assorted_lot_blocks_but_real_full_sets_still_pass(self):
        mixed_six = self._result(
            price=164.83,
            listing={
                "itemId": "shopgoodwill:278816330",
                "title": (
                    "Golf Club Lot 6 Clubs Taylormade M2 Driver Hybrid "
                    "Odyssey Putter Pinnacle Irons"
                ),
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=True,
            golf_identified_brand="TaylorMade / Odyssey / Pinnacle",
        )
        self.assertIn("assorted 6-club lot", m.golf_full_set_only_reason(mixed_six))

        controls = (
            (
                "Lot of 8 Clubs Callaway Rogue 5-PW Irons Driver Putter RH",
                "Callaway",
                False,
            ),
            (
                "Complete Golf Club Set TaylorMade Driver Ping G400 5-PW Irons Odyssey Putter Bag RH",
                "Ping / TaylorMade / Odyssey",
                True,
            ),
            (
                "Lot Of 14 Pieces TaylorMade Right Handed Golf Clubs And Black Bag Set",
                "TaylorMade",
                True,
            ),
            (
                "Complete Golf Set TaylorMade M2 Driver RocketBallz 5-PW Irons Putter Bag RH",
                "TaylorMade",
                True,
            ),
        )
        for title, brand, starter in controls:
            result = self._result(
                listing={"title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_starter_kit=starter,
                golf_identified_brand=brand,
            )
            with self.subTest(title=title):
                self.assertIsNone(m.golf_set_integrity_reason(result))
                self.assertIsNone(m.golf_full_set_only_reason(result))

    def test_golf_condition_and_length_modification_text_are_hard_stops(self):
        hard_stops = (
            "Callaway Rogue 5-PW dry rotted grips RH",
            "Callaway Rogue 5-PW needs grips RH",
            "Callaway Rogue 5-PW cracked RH",
            "Callaway Rogue 5-PW face pitting RH",
            "Callaway Rogue 5-PW rust RH",
            "Callaway Rogue 5-PW +1 inch RH",
            "Callaway Rogue 5-PW +1.5 inches RH",
            "Callaway Rogue 5-PW +2\" RH",
            "Callaway Rogue 5-PW plus 1 inch RH",
            "Callaway Rogue 5-PW 1 inch over standard RH",
            "Callaway Rogue 5-PW extended length RH",
        )
        for title in hard_stops:
            result = self._result(
                listing={"title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Callaway",
            )
            with self.subTest(title=title):
                self.assertIn("condition/spec hard stop", m.golf_full_set_only_reason(result))

        for title in (
            "Callaway Rogue 5-PW RH no rust, standard length",
            "Callaway Rogue 5-PW RH no visible pitting or rust",
            "Callaway Rogue 5-PW RH faces are not cracked",
        ):
            clean_negation = self._result(
                listing={"title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_identified_brand="Callaway",
            )
            with self.subTest(title=title):
                self.assertIsNone(m.golf_condition_spec_reason(clean_negation))

        warranty_text = self._result(
            listing={
                "title": "Callaway Rogue 5-PW RH standard length",
                "description": "Includes an extended manufacturer warranty.",
            }
        )
        self.assertIsNone(m.golf_condition_spec_reason(warranty_text))

        # Heads-only wording was already covered globally. Do not duplicate it
        # in the golf-only regex or disturb the established condition path.
        self.assertIsNotNone(m.matched_keyword("callaway rogue heads only", m.CONDITION_HARD_FAIL_KEYWORDS))
        self.assertIsNone(m.golf_condition_spec_reason(self._result(
            listing={"title": "Callaway Rogue heads only"}
        )))

    def test_zero_feedback_blocks_only_when_official_ebay_supplies_the_field(self):
        clean = self._result(
            price=100,
            listing={
                "title": "Callaway Rogue 5-PW RH Iron Set",
                "platform": "ebay",
            },
            estimated_resale_value=300,
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=False,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        zero = dict(clean, seller_feedback_score=0)
        self.assertIn(
            "zero feedback",
            m.is_blocked_by_steal_quality_gate(zero, category="golf-equipment"),
        )

        for candidate in (
            clean,
            dict(clean, seller_feedback_score=None),
            dict(clean, seller_feedback_score="0"),
            dict(clean, seller_feedback_score=False),
            dict(clean, listing={**clean["listing"], "platform": "ebay_scraped"}),
            dict(clean, listing={**clean["listing"], "platform": "shopgoodwill"}, seller_feedback_score=0),
        ):
            with self.subTest(candidate=candidate):
                self.assertIsNone(m.golf_zero_feedback_seller_reason(candidate))
                self.assertIsNone(m.is_blocked_by_steal_quality_gate(
                    candidate, category="golf-equipment"
                ))

    def test_missing_model_name_is_not_age_evidence(self):
        generic = self._result(
            listing={"title": "Callaway 5-PW Iron Set RH"},
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_identified_brand="Callaway",
        )
        self.assertIsNone(m.golf_full_set_only_reason(generic))

        vintage_word = dict(
            generic,
            listing={"title": "Vintage Callaway 5-PW Iron Set RH"},
        )
        reason = m.golf_full_set_only_reason(vintage_word)
        self.assertIn("junk wording", reason)
        self.assertNotIn("pre-2012 vintage model", reason)

    def test_explicit_right_hand_text_never_overrides_a_conflict(self):
        clean = self._result(
            listing={"title": "Wilson Full Golf Set RH With Bag"},
            golf_is_left_handed=False,
        )
        self.assertTrue(m.golf_has_explicit_right_handed_text(clean))
        self.assertFalse(m.golf_has_explicit_right_handed_text(dict(
            clean, golf_is_left_handed=True
        )))
        conflicting_text = dict(
            clean,
            listing={"title": "Wilson Golf Set RH and LH Clubs With Bag"},
        )
        self.assertFalse(m.golf_has_explicit_right_handed_text(conflicting_text))

    def test_real_nike_iron_set_qualifies_but_unknown_handedness_stays_blocked(self):
        # Exact eight-day row shopgoodwill:277314111. It is the only otherwise
        # clean, mainstream, >=50%-under iron-set candidate in the replay. The
        # new set-shape gate accepts it, but no rule invents RH evidence.
        nike = self._result(
            price=35.4994,
            search_query="golf set -lefty",
            listing={
                "itemId": "shopgoodwill:277314111",
                "title": (
                    "Nike Golf Slingshot 4D SS 4D Steel Shaft Irons Chrome "
                    "Black Yellow Set"
                ),
            },
            estimated_resale_value=85.0,
            price_confidence="medium",
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=False,
            golf_is_left_handed=False,
            golf_handedness_confirmed=False,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Nike",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        self.assertIsNone(m.golf_full_set_only_reason(nike))
        reason = m.is_blocked_by_steal_quality_gate(nike, category="golf-equipment")
        self.assertEqual(
            reason,
            "golf-equipment bar: AI could not visually confirm right-handed clubs",
        )

        # The same exact real listing/economics proves a qualifying iron set
        # reaches delivery once RH is actually established.
        confirmed_right_handed = dict(nike, golf_handedness_confirmed=True)
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            confirmed_right_handed, category="golf-equipment"
        ))
        self.assertIsNone(m.golf_full_set_only_reason(confirmed_right_handed))

        # Reversible switch restores the deployed full-set-only behavior.
        with mock.patch.object(m, "GOLF_ALLOW_IRON_SETS", False):
            self.assertIsNotNone(m.golf_full_set_only_reason(confirmed_right_handed))

    def test_iron_sets_do_not_inherit_the_cheap_full_set_confidence_exception(self):
        nike = self._result(
            price=35.4994,
            listing={
                "itemId": "shopgoodwill:277314111",
                "title": (
                    "Nike Golf Slingshot 4D SS 4D Steel Shaft Irons Chrome "
                    "Black Yellow Set"
                ),
            },
            estimated_resale_value=85.0,
            price_confidence="low",
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_left_handed=False,
            golf_handedness_confirmed=True,
            golf_brand_claims_present=True,
            golf_brand_claims_confirmed=True,
            golf_identified_brand="Nike",
            golf_counterfeit_suspected=False,
            damage_found=False,
        )
        self.assertIsNone(m.golf_full_set_only_reason(nike))
        self.assertEqual(
            m.is_blocked_by_steal_quality_gate(nike, category="golf-equipment"),
            "golf-equipment bar: AI price estimate confidence too low to trust",
        )

    def test_real_partial_single_blade_vintage_and_lh_rows_stay_rejected(self):
        # Exact production IDs/titles/landed prices. These cover each shape and
        # profile veto independently of the final >=50%-under calculation.
        rejected_shapes = (
            (
                "v1|157099596944|0", 63.5894,
                "Adams Golf Tight Lies Iron Set 3,4,5,7,8,PW Original Grips Steel Shafts Mid Flex",
                "Adams", "gapped/non-contiguous",
            ),
            (
                "shopgoodwill:277321569", 68.37,
                "TaylorMade 5 Iron 58 Degree Wedge Odyssey White Hot Putter Golf Clubs Set",
                "TaylorMade", "single/replacement iron",
            ),
            (
                "v1|205910704203|0", 264.9894,
                "Used Ping Black Dot i3 Blade Irons 3-PW Cushin Stiff Flex Steel Golf Club Set",
                "Ping", "muscle-back/blade",
            ),
            (
                "shopgoodwill:277348678", 36.57,
                "Vintage PING Eye Golf Irons Set Chrome Steel Shafts Black Grips Right Handed",
                "Ping", "junk wording",
            ),
        )
        for item_id, price, title, brand, expected in rejected_shapes:
            result = self._result(
                price=price,
                listing={"itemId": item_id, "title": title},
                golf_ai_checked=True,
                golf_is_playable_first_set=True,
                golf_is_left_handed=False,
                golf_handedness_confirmed=True,
                golf_brand_claims_present=True,
                golf_brand_claims_confirmed=True,
                golf_identified_brand=brand,
                golf_counterfeit_suspected=False,
                damage_found=False,
            )
            with self.subTest(item_id=item_id):
                reason = m.golf_full_set_only_reason(result)
                self.assertIsNotNone(reason)
                self.assertIn(expected, reason)

        lh_title = (
            "Spalding Molitor Oversize Golf Club Set 1 3 5 Woods 3-PW "
            "Irons Steel 11 Clubs LH"
        )
        self.assertEqual(
            m.golf_wrong_item_title_reason(lh_title, "golf club set"),
            "explicitly left-handed-only title for a right-handed buyer",
        )

    def test_iron_set_minimum_is_five_and_full_sets_are_unchanged_when_disabled(self):
        qualifying = (
            "Callaway X-20 4-PW",
            "Cobra F8 irons 6-PW",
            "Ping G10 set of 7 irons",
            "Nike Ignite Golf Irons Set",
            "Ping G10 5,6,7,8,9 Irons",
        )
        rejected = (
            "Ping G10 3-4 irons",
            "TaylorMade Iron Creek 4, 6, & 7 Irons",
            "King Cobra SS 7 Iron & SS-I 5 Iron",
            "Callaway Rogue 7 Iron Set",
            "Cleveland RTX PW-SW Wedges",
        )
        for title in qualifying:
            with self.subTest(title=title):
                self.assertIsNone(m.golf_iron_set_title_reason(title))
        for title in rejected:
            with self.subTest(title=title):
                self.assertIsNotNone(m.golf_iron_set_title_reason(title))

        callaway_full_set = self._result(
            price=35.4994,
            listing={
                "itemId": "shopgoodwill:277179272",
                "title": "Lot Callaway Big Bertha Golf Club Set With Stand Bag",
            },
            golf_ai_checked=True,
            golf_is_playable_first_set=True,
            golf_is_starter_kit=True,
            golf_identified_brand="Callaway",
        )
        with mock.patch.object(m, "GOLF_ALLOW_IRON_SETS", False):
            self.assertIsNone(m.golf_full_set_only_reason(callaway_full_set))

        self.assertTrue(m.load_config()["GOLF_ALLOW_IRON_SETS"])
        self.assertEqual(
            m.get_category_profile("golf-equipment")["iron_set_min_clubs"], 5
        )

    def test_component_prompt_uses_saved_search_intent(self):
        response = {"is_wanted_component": True, "summary": "whole putter"}
        listing = {
            "title": "Odyssey White Hot Mid Putter 37 Inch RH",
            "image": {"imageUrl": "https://example.test/putter.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value=response) as check:
            actual = m.check_photos_with_gemini(
                listing,
                category="golf-equipment",
                search_query="odyssey white hot putter -lefty",
            )
        self.assertEqual(actual, response)
        prompt = check.call_args.args[0]
        self.assertIn('Saved search intent: "odyssey white hot putter"', prompt)
        self.assertIn("one standalone putter", prompt)
        self.assertIn('"is_wanted_component": bool', prompt)
        self.assertIn('"brand_claims_present": bool', prompt)
        self.assertIn("Wilson Staff Patty Berg 3-PW 8-club set", prompt)
        self.assertIn("$74.39 shipped", prompt)
        self.assertIn("six-club Warrior iron group around $60 is plausible", prompt)
        self.assertIn("$40-$50", prompt)
        self.assertIn("never transfer a 2-PW/3-PW full-set comp unchanged", prompt)
        self.assertIn("older sparse entry-level boxed set", prompt)

    def test_golf_prompt_ties_model_year_to_the_irons_not_a_driver(self):
        listing = {
            "title": "TaylorMade M2 Driver with Callaway Rogue 5-PW Irons RH",
            "image": {"imageUrl": "https://example.test/full-set.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value={}) as check:
            m.check_photos_with_gemini(
                listing,
                category="golf-equipment",
                search_query="golf club set",
            )
        prompt = check.call_args.args[0]
        self.assertIn(
            "identified_model MUST describe the coherent IRON model family",
            prompt,
        )
        self.assertIn(
            "not a driver, wood, hybrid, putter, or bag",
            prompt,
        )


class GolfRampConfiguration(unittest.TestCase):
    def test_modern_set_ceiling_kept_and_golf_auction_lane_dropped_by_car_focus(self):
        config = m.load_config()
        self.assertEqual(config["GOLF_MODERN_SET_MAX_LANDED_PRICE"], 225)
        self.assertEqual(m.GOLF_MODERN_SET_MAX_LANDED_PRICE, 225)
        self.assertIs(config["GOLF_ABSOLUTE_PATH_DELIVERS"], False)
        self.assertEqual(config["GOLF_STEAL_MAX_LANDED_PRICE"], 400)
        self.assertEqual(config["GOLF_STEAL_FRACTION"], 0.55)
        self.assertEqual(m.GOLF_EBAY_AUCTION_SEARCH["max_price"], 400)
        self.assertIn(m.GOLF_EBAY_AUCTION_SEARCH, m.EBAY_AUCTION_SEARCHES)
        self.assertEqual(m.GOLF_EBAY_AUCTION_SEARCH["id"], "golf-irons")
        # Owner 12-02: golf lane paused, focus is car-only.
        self.assertNotIn("golf-irons", m.FOCUS_SEARCH_IDS)
        self.assertEqual(m.GOLF_EBAY_AUCTION_SEARCH["closing_soon_minutes"], 30)
        self.assertEqual(
            m.GOLF_EBAY_AUCTION_SEARCH["contested_closing_soon_minutes"], 30
        )

        auction_row = dict(m.GOLF_EBAY_AUCTION_SEARCH, is_auction_search=True)
        focused = m._focus_filter([*m.SAVED_SEARCHES, auction_row])
        self.assertNotIn(auction_row, focused)
        self.assertFalse(m._official_golf_lanes_active(focused))

    def test_no_box_set_brand_golf_searches_remain(self):
        # The buyer rejects box-set brands outright, so hunting them wastes the
        # capped AI budget on candidates that are disqualified by definition.
        for search in m.SAVED_SEARCHES:
            query = search["query"].lower()
            if "golf" not in query:
                continue
            for brand in ("strata", "wilson", "top flite", "topflite"):
                self.assertNotIn(brand, query, f"box-set brand hunt still present: {search['query']}")

    def test_irons_are_hunted_by_model_under_the_component_budget(self):
        # Irons are the only piece worth real money - the rest of the bag is
        # cheap to source separately, so they get their own model-level hunts.
        by_clean = {
            p.split_query_exclusions(s["query"])[0].lower(): s for s in m.SAVED_SEARCHES
        }
        for q in ("taylormade m2 irons", "callaway rogue irons", "ping g400 irons"):
            self.assertIn(q, by_clean, f"missing iron hunt: {q}")
            self.assertLessEqual(by_clean[q]["max_price"], 220)
            self.assertIs(by_clean[q]["enabled"], True)

    def test_all_golf_equipment_searches_use_verified_ebay_leaf_categories(self):
        # Current eBay taxonomy: Golf Clubs = 115280; Golf Bags = 30109.
        # Missing IDs silently default to Men's Clothing (260012) in
        # search_ebay() and omit _sacat entirely in the scrape adapter.
        searches = [
            search for search in m.SAVED_SEARCHES
            if search.get("category") == "golf-equipment"
        ]
        # 46 existing searches plus 16 premium-model hunts and 4 local lanes.
        self.assertEqual(len(searches), 66)
        bag_search_ids = {
            "golf-stand-bag",
            "golf-sun-mountain-or-ogio-stand-bag",
        }
        for search in searches:
            expected = "30109" if search["id"] in bag_search_ids else "115280"
            with self.subTest(search_id=search["id"]):
                self.assertEqual(search.get("category_id"), expected)

    def test_requested_golf_searches_have_exact_neighbor_schema_and_exclusions(self):
        expected_clean_queries = {
            "golf clubs",
            "golf set",
            "mens golf clubs",
            "golf irons set",
            "golf bag clubs",
            "complete golf set",
            # NOTE: no strata/wilson/top-flite hunts here on purpose - those are
            # box-set brands on the buyer's own reject list, so searching for them
            # only burns the capped AI budget on candidates that can never pass.
            "adams golf set",
            "cobra golf set",
            "ping golf set",
            "taylormade golf set",
        }
        searches_by_clean_query = {
            p.split_query_exclusions(search["query"])[0]: search
            for search in m.SAVED_SEARCHES
        }
        self.assertTrue(expected_clean_queries <= searches_by_clean_query.keys())
        for clean_query in expected_clean_queries:
            search = searches_by_clean_query[clean_query]
            self.assertEqual(
                set(search),
                {
                    "id", "category", "query", "size", "max_price",
                    "enabled", "profile", "platforms", "category_id",
                },
            )
            self.assertEqual(search["category"], "golf-equipment")
            self.assertEqual(search["category_id"], "115280")
            self.assertIsNone(search["size"])
            expected_max = 300 if clean_query in {
                "mens golf clubs", "golf bag clubs", "adams golf set"
            } else 400
            self.assertEqual(search["max_price"], expected_max)
            self.assertIs(search["enabled"], True)
            self.assertEqual(search["profile"], "fast")
            self.assertEqual(search["platforms"], ["shopgoodwill", "facebook"])
            for exclusion in (
                "-junior", "-youth", "-kids", "-ladies", "-womens",
                '-"left hand"', "-lefty", '-"left handed"', "-scarf",
            ):
                self.assertIn(exclusion, search["query"])

    def test_every_added_query_routes_to_golf_equipment(self):
        for search in m.SAVED_SEARCHES:
            clean_query = p.split_query_exclusions(search["query"])[0]
            if clean_query in {
                "golf clubs", "golf set", "mens golf clubs", "golf irons set",
                "golf bag clubs", "complete golf set", "callaway strata golf set",
                "wilson golf set", "top flite golf set", "adams golf set",
                "cobra golf set", "ping golf set", "taylormade golf set",
            }:
                self.assertEqual(m.classify_search_category(search["query"]), "golf-equipment")


class GolfSanityCheck(unittest.TestCase):
    def test_partial_set_rule_reaches_final_sanity_prompt(self):
        prompts = []
        response = {"is_complete_item": True, "is_part_or_accessory": False, "reason": "playable"}
        with mock.patch.object(
            m,
            "_call_deepseek_text_json",
            lambda prompt: prompts.append(prompt) or response,
        ):
            result = m._deepseek_alert_sanity_check(
                {"title": "Golf bag with 4 irons and putter", "description": "right handed"},
                {"summary": "usable irons and putter", "looks_good": True, "damage_found": False},
                "golf-equipment",
            )

        self.assertEqual(result, response)
        self.assertIn("irons-only/partial iron set can qualify", prompts[0])
        self.assertIn("Do not call clubs a part/accessory", prompts[0])

    def test_requested_component_is_complete_for_final_sanity_check(self):
        prompts = []
        response = {"is_complete_item": True, "is_part_or_accessory": False, "reason": "whole putter"}
        with mock.patch.object(
            m,
            "_call_deepseek_text_json",
            lambda prompt: prompts.append(prompt) or response,
        ):
            result = m._deepseek_alert_sanity_check(
                {"title": "Odyssey White Hot Putter", "description": "right handed"},
                {"summary": "whole usable putter", "looks_good": True, "damage_found": False},
                "golf-equipment",
                search_query="odyssey white hot putter -lefty",
            )

        self.assertEqual(result, response)
        self.assertIn("explicitly requested one standalone putter", prompts[0])
        self.assertIn("is not a part/accessory merely because it is not a set", prompts[0])


class JacketOnlySuitListing(unittest.TestCase):
    def test_tuxedo_jacket_with_no_pants_is_blocked(self):
        # Regression: "VTG Paul Stuart Tuxedo Jacket ... Union Coat" (no
        # pants) alerted for real - "tuxedo jacket" wasn't in the
        # jacket-only block list, and the title said "Suit" without ever
        # saying pants/trousers/2-piece, so the two-piece override never
        # fired either.
        self.assertTrue(m.is_jacket_only_suit_listing(
            "VTG Paul Stuart Tuxedo Jacket Size 42 Wool Black Suit Made In USA Union Coat"))
        self.assertTrue(m.is_jacket_only_suit_listing("Brioni Dinner Jacket Tuxedo Black 42R"))

    def test_two_piece_suit_always_allowed(self):
        self.assertFalse(m.is_jacket_only_suit_listing(
            "Canali Wool Suit Jacket + Pants 42R"))
        self.assertFalse(m.is_jacket_only_suit_listing(
            "Corbin Suit Mens 42 37x31 Blue Wool 2 Piece"))

    def test_plain_outerwear_never_matches(self):
        # Bare "jacket"/"coat" must never trip this - Barbour etc. is
        # genuine outerwear, not a mislabeled suit component.
        self.assertFalse(m.is_jacket_only_suit_listing("Barbour Bedale Waxed Jacket L"))
        self.assertFalse(m.is_jacket_only_suit_listing("Barbour Bradford Gilet Vest XL"))

    def test_blazer_alone_is_blocked(self):
        self.assertTrue(m.is_jacket_only_suit_listing(
            "Hickey Freeman Mens Blazer Size 42 Reg Blue Worsted Wool Jacket"))

    def test_bare_jacket_word_blocked_only_when_query_was_a_suit_search(self):
        # Real live miss: "Ermenegildo Zegna ... Soft 100% Silk Jacket Blue
        # Check Jacket" alerted from the "ermenegildo zegna suit" search -
        # bare "jacket" is deliberately never flagged on its own (see
        # test_plain_outerwear_never_matches), but a SUIT search returning
        # a title that never once says pants/trousers/2-piece is a
        # mismatched blazer, not a real suit.
        title = "Ermenegildo Zegna Italy EU 52R/US 42R Soft 100% Silk Jacket Blue Check Jacket"
        self.assertTrue(m.is_jacket_only_suit_listing(title, "ermenegildo zegna suit"))
        # With no originating category/query it remains ambiguous. Under a
        # jacket/outerwear search, however, 52R is suiting chest/cut language
        # and no matching trousers are mentioned, so it is an incomplete suit
        # component rather than the casual outerwear that search is for.
        self.assertFalse(m.is_jacket_only_suit_listing(title))
        self.assertTrue(m.is_jacket_only_suit_listing(title, "loro piana jacket"))

    def test_exact_reported_suiting_jacket_without_trousers_is_blocked(self):
        title = (
            "Loro Piana Hickey Freeman Wool Jacket Men 52L Blue Pinstripe "
            "Tasmanian Super 130"
        )
        self.assertTrue(m.is_jacket_only_suit_listing(
            title,
            "loro piana jacket -scarf",
            category="outerwear",
        ))

    def test_suiting_language_rule_is_scoped_and_respects_trousers(self):
        title = "Loro Piana Wool Jacket Men 52L Blue Pinstripe Super 130"
        self.assertFalse(m.is_jacket_only_suit_listing(
            title,
            "loro piana jacket",
            "Matching trousers are included.",
            category="outerwear",
        ))
        self.assertFalse(m.is_jacket_only_suit_listing(
            "Barbour Bedale Herringbone Waxed Jacket L",
            "barbour jacket",
            category="tailoring",
        ))
        self.assertFalse(m.is_jacket_only_suit_listing(
            "Barbour Bedale Waxed Jacket L",
            "barbour jacket",
            category="outerwear",
        ))

    def test_each_requested_suiting_marker_is_detected_for_outerwear_jackets(self):
        for marker in (
            "Pinstripe", "Herringbone", "Worsted", "Super 100s", "Super 150",
            "42L", "42R", "42S", "42 Long", "42 Regular", "42 Short",
        ):
            with self.subTest(marker=marker):
                self.assertTrue(m.is_jacket_only_suit_listing(
                    f"Hickey Freeman Wool Jacket Men {marker}",
                    "loro piana jacket",
                    category="outerwear",
                ))

    def test_bare_jacket_word_still_allowed_when_suit_search_has_pants(self):
        # A genuine 2-piece suit from a suit-worded search must still pass -
        # the new bare-word check only fires when NO pants signal exists at
        # all, same as every other branch of this function.
        self.assertFalse(m.is_jacket_only_suit_listing(
            "Ermenegildo Zegna Suit Jacket and Pants 42R", "ermenegildo zegna suit"))

    def test_description_disclaimer_blocks_a_complete_looking_suit_title(self):
        # Explicit user report: "i keep getting suit jackets that dont have
        # the full suits, just the jackets...maybe read the descriptions for
        # pants/trouser." Confirmed live: these titles pass EVERY title-only
        # check (they say "Suit" but never "pants"/"2-piece", and carry no
        # blazer/sport-coat/bare-jacket word), so the seller's disclaimer in
        # the description was the only available signal.
        title = "Canali Wool Suit 42R Navy"
        for description in (
            "Jacket only, pants not included.",
            "Blazer only. No pants.",
            "Canali suit jacket - pants sold separately",
            "Beautiful suit, however the trousers are not included",
            "Does not come with pants",
            "Missing the pants unfortunately",
            "Top only, no matching trousers included",
        ):
            self.assertTrue(
                m.is_jacket_only_suit_listing(title, "canali suit", description), description
            )

    def test_description_check_does_not_overblock_real_two_piece_suits(self):
        # "No pants POCKETS damage" on a genuine complete suit was a real
        # false positive caught in testing before shipping - a bare \b after
        # "no pants" matched it. The pattern is clause-boundary anchored now.
        title = "Canali Wool Suit 42R Navy"
        for description in (
            "Two piece suit, jacket and pants both included. Excellent condition.",
            "Suit with pants, 42R jacket 34W trousers. No pants pockets damage.",
            "Full suit. Pants hemmed. Smoke free home.",
            "Navy wool suit, includes trousers, minor wear",
            "Jacket and pants, no pants alterations needed",
        ):
            self.assertFalse(
                m.is_jacket_only_suit_listing(title, "canali suit", description), description
            )


class PantsOnlySuitListing(unittest.TestCase):
    def test_dress_pants_with_no_jacket_are_blocked_for_suit_search(self):
        # Real regression: "Santorelli Loro Piana 42 Dress Pants Gray Roma
        # Flat Front Wool Straight DA14" alerted from the "loro piana suit"
        # search even though it was just pants with no matching jacket.
        self.assertTrue(m.is_pants_only_suit_listing(
            "Santorelli Loro Piana 42 Dress Pants Gray Roma Flat Front Wool Straight DA14",
            "loro piana suit",
        ))
        self.assertTrue(m.is_pants_only_suit_listing(
            "Brioni Wool Trousers 34W Charcoal", "brioni suit"))
        self.assertTrue(m.is_pants_only_suit_listing(
            "Canali Flat Front Slacks 34x30 Navy", "canali suit"))

    def test_complete_suit_indications_are_allowed(self):
        for title in (
            "Canali Suit Jacket and Pants 42R",
            "Canali Blazer with Slacks 42R",
            "Canali Wool 2 Piece Suit Trousers 34W",
            "Canali Full Suit Pants 34W Navy",
        ):
            self.assertFalse(m.is_pants_only_suit_listing(title, "canali suit"), title)

    def test_pants_are_allowed_outside_suit_searches(self):
        title = "Ralph Lauren Purple Label Mens Wool Trousers Pants Size 32"
        self.assertFalse(m.is_pants_only_suit_listing(title))
        self.assertFalse(m.is_pants_only_suit_listing(title, 'ralph lauren "purple label"'))
        self.assertFalse(m.is_pants_only_suit_listing(title, "bills khakis trousers"))


class SuitBodySizeHardFail(unittest.TestCase):
    """Real live alert: a "loro piana suit" search sent "Hickey Freeman Loro
    Piana Tasmanian Super 150 Full Suit 46L 40x30 Pants Jacket" as a 76%-
    under-resale steal. The user's actual fit is 41L/42L/43L only (chest 42,
    "L" cut for tall) - 46L is a completely different body size. Zero suit
    body-size filtering existed anywhere before this."""

    def test_reported_46L_is_blocked(self):
        self.assertTrue(m.is_wrong_suit_body_size(
            "Hickey Freeman Loro Piana Tasmanian Super 150 Full Suit 46L 40x30 Pants Jacket"))
        # Same size disclosed only in the description (eBay's late-fetched
        # description re-check path) must also block.
        self.assertTrue(m.is_wrong_suit_body_size(
            "Hickey Freeman Loro Piana Tasmanian Super 150 Full Suit Pants Jacket",
            "Size 46L, chest measures 24 inches flat."))

    def test_41L_42L_43L_all_pass_the_size_gate(self):
        for size in ("41L", "42L", "43L", "42 L", "Size 42L", "42 Long"):
            self.assertFalse(
                m.is_wrong_suit_body_size(f"Hickey Freeman Suit {size} Navy Wool"), size
            )

    def test_right_chest_wrong_cut_is_blocked(self):
        # Same chest (42) the user fits, but "R"/"S" cut is a different body
        # shape entirely (Regular/Short torso, not the user's Long).
        self.assertTrue(m.is_wrong_suit_body_size("Canali Suit 42R Navy"))
        self.assertTrue(m.is_wrong_suit_body_size("Canali Suit 42S Navy"))
        self.assertTrue(m.is_wrong_suit_body_size("Canali Suit 42 Regular Navy"))
        self.assertTrue(m.is_wrong_suit_body_size("Canali Suit 42 Short Navy"))

    def test_no_parseable_size_is_not_blocked(self):
        # A suit listing with the size only in item specifics/photos, not
        # the text, can't be safely judged by this text-based filter - let
        # it flow through to normal handling instead of false-blocking it.
        self.assertFalse(m.is_wrong_suit_body_size("Hickey Freeman Suit Navy Wool Pinstripe"))
        self.assertFalse(m.is_wrong_suit_body_size(
            "Kiton Full Suit Pants Jacket", "Beautiful navy wool suit, minor wear"))
        # A bare two-digit number with no cut attached (e.g. a price or an
        # unrelated measurement) must not be treated as a confidently
        # parsed chest size either.
        self.assertFalse(m.is_wrong_suit_body_size("Canali Suit Navy $42 OBO"))

    def test_does_not_fire_outside_the_tailoring_category(self):
        # This is a suit/blazer-only filter - classify_search_category()
        # is the actual scoping mechanism the run loop gates on, so a shirt
        # or shoe search containing "42" must never be classified as
        # "tailoring" (which is what run() checks before calling
        # is_wrong_suit_body_size at all).
        self.assertNotEqual(m.classify_search_category("ralph lauren dress shirt 46L"), "tailoring")
        self.assertNotEqual(m.classify_search_category("alden shoes size 46"), "tailoring")
        self.assertEqual(m.classify_search_category("canali suit"), "tailoring")
        self.assertEqual(m.classify_search_category("hickey freeman blazer"), "tailoring")


class EmptyPackagingSignals(unittest.TestCase):
    def test_single_word_dustbag_only_is_caught(self):
        # Regression: dust\s+bag (requires a space) never matched the
        # extremely common single-word "Dustbag" spelling at all - only
        # the spaced "dust bag only" phrasing did. Real risk: a listing
        # like "Louis Vuitton Dustbag Only" (packaging, not the actual
        # bag) alerting as if it were the genuine item.
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search("Louis Vuitton Dustbag Only"))
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search("Authentic LV Dustbag Only, No Item"))
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search("Gucci dust bag only"))

    def test_genuine_item_with_dustbag_included_survives(self):
        # A real item that happens to come WITH its dust bag as an
        # accessory must never false-positive - only "only" phrasing means
        # the packaging is all that's for sale.
        self.assertFalse(m.EMPTY_PACKAGING_SIGNALS.search(
            "Louis Vuitton Neverfull with box and dustbag"))
        self.assertFalse(m.EMPTY_PACKAGING_SIGNALS.search(
            "Genuine LV bag with original dustbag included"))

    def test_no_watch_disclaimer_is_caught(self):
        # Real live miss: "Shinola Detroit Wooden box and accessories - no
        # watch" alerted as a "Great Deal" - the title says outright the
        # actual watch isn't included, just its box, but nothing read a
        # bare "no watch" negation before this.
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search(
            "Shinola Detroit Wooden box and accessories - no watch"))
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search(
            "Shinola watch box, no watch included"))

    def test_no_watch_disclaimer_does_not_false_positive_on_a_real_watch(self):
        # "no watch strap" (missing its original strap, watch itself is
        # fine) and "no watch box" (missing box, watch itself is fine) are
        # both genuine used watches worth alerting on, not empty listings -
        # clause-boundary anchoring must not catch these.
        self.assertFalse(m.EMPTY_PACKAGING_SIGNALS.search(
            "Rolex Submariner, no watch strap included, watch runs great"))
        self.assertFalse(m.EMPTY_PACKAGING_SIGNALS.search(
            "Vintage watch runs great, no watch box"))


class WatchAuthenticityRedFlags(unittest.TestCase):
    def test_fashion_watch_is_flagged(self):
        # Regression: "Cartier Fashion Watch" ($125 landed) alerted as a
        # 96% "Steal" - the AI described it as a genuine Pasha de Cartier
        # from photos. "Fashion watch" is standard resale terminology for
        # a non-luxury piece styled to resemble a designer one.
        self.assertTrue(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Cartier Fashion Watch"))
        self.assertTrue(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Michael Kors Watch Inspired by Rolex"))
        self.assertTrue(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Replica Watch Cartier Style"))

    def test_genuine_vintage_style_phrasing_survives(self):
        # Deliberately does NOT match bare "style watch" - common,
        # legitimate vintage phrasing that would otherwise cost real
        # listings.
        self.assertFalse(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Vintage 1960s Style Automatic Watch"))
        self.assertFalse(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Art Deco Style Pocket Watch"))
        self.assertFalse(m.WATCH_AUTHENTICITY_RED_FLAGS.search("Rolex Submariner 116610"))


class WatchLotSignals(unittest.TestCase):
    """Real live miss: "Bulova Emporio Armani Citizen Skagen Dress Watch
    Lot" (4 different brands bundled) alerted as a 65% "Great Deal" off a
    $600 AI "retail" estimate for the whole lot - the watch-pricing
    methodology has no coherent meaning applied to a grab-bag of unrelated
    watches, authenticity/condition unverifiable per-item."""

    def test_lot_listings_flagged(self):
        self.assertTrue(m.WATCH_LOT_SIGNALS.search("Bulova Emporio Armani Citizen Skagen Dress Watch Lot"))
        self.assertTrue(m.WATCH_LOT_SIGNALS.search("Lot of 5 Vintage Watches for Parts or Repair"))
        self.assertTrue(m.WATCH_LOT_SIGNALS.search("5 Piece Watch Lot Seiko Bulova Timex"))
        self.assertTrue(m.WATCH_LOT_SIGNALS.search("Assorted Watches Untested"))

    def test_single_watch_listings_untouched(self):
        self.assertFalse(m.WATCH_LOT_SIGNALS.search("Rolex Submariner 116610 Automatic"))
        self.assertFalse(m.WATCH_LOT_SIGNALS.search("Vintage Omega Seamaster Automatic Watch"))


class WatchNotAWatchSignals(unittest.TestCase):
    def test_packaging_display_literature_and_parts_are_flagged(self):
        bad_titles = (
            "AP Watch Presentation Set",
            "Rolex Green Presentation Box",
            "Luxury Watch Display Case",
            "Omega Watch Display",
            "Watch Display Stand",
            "Patek Philippe Watch Catalogue 2025",
            "Rolex Watch Catalog",
            "Omega Product Brochure",
            "Wolf Watch Winder",
            "Rolex Caliber Movement Only",
            "Omega Dial Only",
            "Sapphire Crystal Only",
            "Rolex Crown Only",
            "Rolex Watch Stainless Case Only",
            "Vintage Watch Parts Only",
            "Omega Seamaster For Parts",
            "Rolex Single Link",
            "Tissot Spare Gold Link",
            "Cartier Extra Bracelet Link",
            "Omega Replacement Steel Link",
            "Tissot - Just the Gold Link",
            "Rolex Oyster Watch Box",
            "Rolex Green Watch Box with Outer Card",
            "Omega Watch Roll Travel Pouch",
            "Rolex Watch Organizer Storage Case",
            "Watch Travel Case Empty",
            "Storage Case for Watches",
            "Omega Caseback Genuine Part",
            # Real live miss: "Patek Philippe Rose Gold Calatrava
            # Concessionaire Cufflinks" ($97.50) alerted with the watch
            # authenticity warning and a watch sold-comps verify link -
            # brand-adjacent accessories from a watch-brand search, same
            # failure mode as the box/case/link terms above.
            "Patek Philippe Rose Gold Calatrava Concessionaire Cufflinks",
            "Zenith x Bhindi Leather Watch Travel Case in Tiffany Blue",
            "Tiffany Tie Clip",
            "Cartier Money Clip",
            "Omega Keychain",
        )
        for title in bad_titles:
            with self.subTest(title=title):
                self.assertTrue(m.WATCH_NOT_A_WATCH_SIGNALS.search(title))

    def test_included_accessories_do_not_hide_a_real_watch(self):
        good_titles = (
            "Omega Seamaster - Comes With Original Presentation Box and Papers",
            "Rolex Submariner With Display Stand",
            "Cartier Tank Includes Original Catalog and Brochure",
            "Tissot PRX Includes One Extra Link",
            "Omega Seamaster Includes Original Watch Box and Watch Roll",
            "Rolex Submariner Comes With Travel Case and Watch Pouch",
            "Omega Speedmaster Automatic Watch With Signed Caseback",
            "Vintage Omega Seamaster Automatic Watch",
            "Leather Travel Case Only",
            "Rolex Datejust 41mm With Cufflinks Included",
        )
        for title in good_titles:
            with self.subTest(title=title):
                self.assertFalse(m.WATCH_NOT_A_WATCH_SIGNALS.search(title))


class WatchPackagingHardFailScoping(unittest.TestCase):
    REMOVED_GENERIC_TOKENS = {
        "watch box", "presentation box", "display case", "watch roll",
        "watch pouch", "watch organizer", "travel case", "storage case",
        "caseback",
    }

    def test_bare_packaging_tokens_are_not_generic_condition_failures(self):
        self.assertTrue(
            self.REMOVED_GENERIC_TOKENS.isdisjoint(m.CONDITION_HARD_FAIL_KEYWORDS)
        )
        genuine_watch = (
            "Omega Seamaster automatic watch with original watch box and "
            "presentation box, display case, travel case, watch roll, watch pouch, "
            "watch organizer, storage case, papers, and signed caseback"
        )
        self.assertIsNone(
            m.matched_keyword(genuine_watch, m.CONDITION_HARD_FAIL_KEYWORDS)
        )

    def test_accessory_only_wording_remains_covered_by_scoped_gates(self):
        self.assertTrue(
            m.WATCH_NOT_A_WATCH_SIGNALS.search("Omega Watch Presentation Box")
        )
        self.assertTrue(m.EMPTY_PACKAGING_SIGNALS.search("Rolex watch box only"))


class SharedNonfunctionalConditionSignal(unittest.TestCase):
    def test_watch_alias_is_the_generalized_pattern(self):
        self.assertIs(
            m.WATCH_NONFUNCTIONAL_TEXT_SIGNALS,
            m.NONFUNCTIONAL_CONDITION_TEXT_SIGNALS,
        )

    def test_matches_generic_nonfunctional_phrases_regardless_of_item(self):
        for phrase in (
            "not running",
            "does not run",
            "won't wind",
            "nonfunctional",
            "stopped working",
            "not keeping time",
            "dead movement",
        ):
            with self.subTest(phrase=phrase):
                self.assertTrue(
                    m.NONFUNCTIONAL_CONDITION_TEXT_SIGNALS.search(phrase)
                )

    def test_does_not_match_a_positive_repaired_claim(self):
        # Real false-positive risk already documented for the watch version:
        # "recently repaired and serviced" must NOT match, since it is the
        # opposite of a nonfunctional disclosure.
        self.assertIsNone(
            m.NONFUNCTIONAL_CONDITION_TEXT_SIGNALS.search(
                "recently repaired and serviced, runs great"
            )
        )


class WatchCategoryProfilePresence(unittest.TestCase):
    def test_watches_profile_entry_exists(self):
        self.assertIn("watches", m.load_category_profiles())

    def test_watch_pre_ai_hard_fail_unchanged_for_nonfunctional_listing(self):
        listing = {"title": "Seiko 5 automatic, not running, for parts"}
        self.assertIsNotNone(
            m.watch_pre_ai_hard_fail_reason(listing, landed_price=20)
        )

    def test_watch_pre_ai_hard_fail_unchanged_for_the_real_oris_reproduction(self):
        # Same real listing used in tonight's scraped-eBay condition-gap fix.
        # Structured eBay condition is intentionally handled by the generic
        # gate before watch-specific text/price math; preserve both parts of
        # that existing call-path contract.
        listing = {
            "title": (
                "Oris Gold Filled 10 Microns 17 Jewels Mesh Band Square Face "
                "Watch W/ Box 1960s C"
            ),
            "ebay_condition_id": "7000",
        }
        self.assertIsNotNone(
            m._late_pre_ai_hard_fail_reason(
                listing,
                {"price": 42.40},
                category="watches",
                saved_search={},
            )
        )
        self.assertIsNone(
            m.watch_pre_ai_hard_fail_reason(listing, landed_price=42.40)
        )


class WatchPriceBand(unittest.TestCase):
    def test_known_brand_returns_band(self):
        band = m.watch_price_band("Movado Museum Quartz Black Dial 40mm")
        self.assertIsNotNone(band)
        low, avg, high = band
        self.assertLess(low, avg)
        self.assertLess(avg, high)

    def test_unknown_brand_returns_none(self):
        self.assertIsNone(m.watch_price_band("Fossil Grant Chronograph 44mm"))

    def test_clamp_catches_the_movado_overestimate(self):
        # Regression: 3 real Movado listings alerted off AI resale guesses
        # of $595-795 against real comps of $150-550 for those exact
        # models. The clamp must actually bring an estimate like that back
        # down to the known band, not just widen the band to fit it.
        band = m.watch_price_band("Movado Bold Evolution 2.0 Chronograph")
        low, avg, high = band
        self.assertLess(high, 795, "band must be tight enough to catch the real live miss")
        self.assertEqual(m.clamp_watch_resale_estimate(795, band), high)

    def test_clamp_never_raises_a_low_estimate(self):
        # Live miss: "Bulova Watch Crystal CMT162 ... Dustproof Envelope" -
        # a watch-crystal storage envelope, not a watch - got an accurate
        # $10 AI estimate (the AI correctly recognized it wasn't a
        # complete watch). The old max(low, min(high, x)) clamp forced
        # that UP to the Bulova band's $60 floor, manufacturing a fake
        # 70% "Steal" that actually sent as a real push alert. The clamp
        # must never raise a below-floor estimate - a low estimate on a
        # "watches" listing is usually the AI correctly flagging that
        # it's an accessory/part, not a real watch.
        band = m.watch_price_band("Bulova Watch Crystal CMT162 Dustproof Envelope")
        low, avg, high = band
        self.assertEqual(low, 60, "sanity check against the real band that produced the live miss")
        self.assertEqual(m.clamp_watch_resale_estimate(10, band), 10, "must stay at the AI's real number, not jump to the floor")

    def test_nonfunctional_text_is_a_final_delivery_backstop(self):
        reason = m.is_blocked_by_steal_quality_gate({
            "listing": {"title": "Vintage Oris Watch - Not Running"},
            "price": 40,
            "deal_rating": "Steal",
            "discount_pct": 90,
            "price_confidence": "high",
            "watch_brand_mismatch": False,
        }, category="watches")
        self.assertIn("condition hard-fail", reason)


class WatchDescriptionValueEvidence(unittest.TestCase):
    def test_extracts_only_explicit_value_language_and_takes_highest(self):
        description = (
            "Reference 166.010. Recently serviced for $350. "
            "Appraised at $1,400; replacement value USD $2.5k with box and papers."
        )
        self.assertEqual(
            m.extract_watch_description_disclosed_value(description), 2500
        )

    def test_actual_asking_price_is_extracted_but_service_receipt_is_not(self):
        self.assertEqual(m.extract_watch_description_disclosed_value(
            "Omega reference 166.010. Asking $450 firm; service receipt was $300."
        ), 450)
        self.assertIsNone(m.extract_watch_description_disclosed_value(
            "Omega reference 166.010. Service receipt was $300."
        ))

    def test_higher_seller_claim_is_flagged_but_never_changes_bot_estimates(self):
        result = {
            "estimated_resale_value": 1000,
            "estimated_retail_price": 1500,
            "deal_rating": "Steal",
            "discount_pct": 84,
        }
        listing = {"description": "Independent appraisal value: $1,400."}

        self.assertEqual(m.annotate_watch_description_value(result, listing), 1400)
        self.assertEqual(result["watch_description_disclosed_value"], 1400)
        self.assertEqual(result["estimated_resale_value"], 1000)
        self.assertEqual(result["estimated_retail_price"], 1500)
        self.assertEqual(result["discount_pct"], 84)
        self.assertEqual(
            result["watch_description_value_basis"],
            "appraisal/current-market value",
        )
        self.assertIn("unverified", result["flags"][-1])

    def test_higher_description_asking_price_flags_structured_price_conflict(self):
        result = {
            "item_price": 53,
            "estimated_resale_value": 1000,
            "estimated_retail_price": 1500,
        }
        listing = {"description": "Actual asking price is $500, not the placeholder."}

        self.assertEqual(m.annotate_watch_description_value(result, listing), 500)
        self.assertEqual(
            result["watch_description_value_basis"], "actual asking price"
        )
        self.assertEqual(result["estimated_resale_value"], 1000)
        self.assertIn("above structured item price $53", result["flags"][-1])

    def test_lower_description_claim_is_ignored(self):
        result = {"estimated_resale_value": 1000}
        self.assertIsNone(m.annotate_watch_description_value(
            result, {"description": "Market value $800."}
        ))
        self.assertNotIn("watch_description_disclosed_value", result)

    def test_watch_prompt_reconciles_description_claims_without_trusting_them(self):
        listing = {
            "title": "Vintage Omega Geneve",
            "description": (
                "Ref. 166.010, appraised at $1,400, solid 9K gold, full box and papers."
            ),
            "price": {"value": "218.56", "currency": "USD"},
            "image": {"imageUrl": "https://example.test/watch.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value={}) as photo_check:
            m.check_photos_with_gemini(
                listing, category="watches", current_month_name="September"
            )

        prompt = photo_check.call_args.args[0]
        self.assertIn("appraised at $1,400", prompt)
        self.assertIn("Marketplace structured item price: $218.56", prompt)
        self.assertIn("conflicts with an actual asking price", prompt)
        self.assertIn("seller_stated_value", prompt)
        self.assertIn("model/reference number", prompt)
        self.assertIn("box-and-papers completeness claim", prompt)
        self.assertIn("never proves authenticity", prompt)
        self.assertIn("must not automatically become estimated_resale_value", prompt)


class ZegnaKnitwearValuationCalibration(unittest.TestCase):
    EXACT_TITLE = (
        "Ermenegildo Zegna Sweater Quarter Zip Wool Mens XL Black "
        "Made in Italy Luxury"
    )

    def test_exact_reported_mainline_wool_listing_cannot_keep_250_resale(self):
        listing = {"title": self.EXACT_TITLE}
        ai_result = {
            "fabric_from_tag": "100% wool",
            "visible_brand_evidence": "Ermenegildo Zegna neck label",
        }
        calibrated = m.clamp_zegna_mainline_knitwear_resale_estimate(
            250, listing, ai_result, "knitwear"
        )

        self.assertEqual(calibrated, 100)
        self.assertEqual(
            m.compute_deal_rating(72.06, calibrated),
            ("Fair", 28),
            "the delivered 71%-under-resale Steal must no longer be possible",
        )

    def test_ceiling_never_raises_a_lower_appraisal(self):
        calibrated = m.clamp_zegna_mainline_knitwear_resale_estimate(
            50, {"title": self.EXACT_TITLE}, {}, "knitwear"
        )
        self.assertEqual(calibrated, 50)

    def test_explicit_exceptional_line_or_fiber_evidence_opts_out(self):
        cases = (
            ({"title": "Ermenegildo Zegna Su Misura Wool Sweater"}, {}),
            ({"title": "Zegna Couture XXX Knit Cardigan"}, {}),
            ({"title": "Zegna Oasi Cashmere Sweater"}, {}),
            ({"title": "Zegna Crewneck Sweater"}, {"fabric_from_tag": "100% cashmere"}),
            ({"title": "Zegna 15 Milmil 15 Knit Pullover"}, {}),
        )
        for listing, ai_result in cases:
            with self.subTest(title=listing["title"], ai_result=ai_result):
                self.assertEqual(
                    m.clamp_zegna_mainline_knitwear_resale_estimate(
                        250, listing, ai_result, "knitwear"
                    ),
                    250,
                )

    def test_other_brands_and_other_zegna_categories_are_untouched(self):
        cases = (
            ({"title": "Loro Piana Wool Quarter Zip"}, "knitwear"),
            ({"title": "Ermenegildo Zegna Wool Two Piece Suit"}, "tailoring"),
        )
        for listing, category in cases:
            with self.subTest(title=listing["title"], category=category):
                self.assertEqual(
                    m.clamp_zegna_mainline_knitwear_resale_estimate(
                        250, listing, {}, category
                    ),
                    250,
                )

    def test_vision_prompt_requires_product_tier_evidence(self):
        listing = {
            "title": self.EXACT_TITLE,
            "image": {"imageUrl": "https://example.test/zegna.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value={}) as photo_check:
            m.check_photos_with_gemini(
                listing, category="knitwear", current_month_name="September"
            )

        prompt = photo_check.call_args.args[0]
        self.assertIn("ordinary mainline wool/merino knitwear", prompt)
        self.assertIn("Su Misura/couture/cashmere", prompt)
        self.assertIn("'Made in Italy'", prompt)


class SizeMatching(unittest.TestCase):
    """Size normalization and per-search footwear aliases."""

    def _normalize(self, title):
        return re.sub(r"\b(\d{2})\s?(R|L|S|XL|XS)\b", r"\1 \2", title, flags=re.IGNORECASE)

    def test_42R_matches_bare_42(self):
        # Regression: \b42\b can never match "42R" (R is a word char, no
        # boundary) - the entire suit-size fast lane was throwing away
        # every correctly-sized 2-piece suit as a result. Only 17 suit
        # listings had EVER been scored in the bot's whole history.
        normalized = self._normalize("Kiton Black Pinstripe Suit 42R")
        self.assertTrue(re.search(r"\b42\b", normalized))

    def test_42mm_and_1942_do_not_false_positive(self):
        self.assertFalse(re.search(r"\b42\b", self._normalize("Omega Seamaster Watch 42mm")))
        self.assertFalse(re.search(r"\b42\b", self._normalize("Vintage 1942 Advertisement")))

    def test_shoe_size_13_does_not_match_13_5(self):
        # Regression: "." is a word boundary, so \b13\b matched "13.5" -
        # a Gucci loafer in 13.5 alerted against a size ["13"] search.
        haystack = self._normalize("Gucci Horsebit Loafers Men's 13.5")
        self.assertFalse(re.search(r"\b13\b(?!\.\d)", haystack))
        haystack_real = self._normalize("Alden Cordovan 13 D")
        self.assertTrue(re.search(r"\b13\b(?!\.\d)", haystack_real))

    def test_uk_and_eu_shoe_size_aliases_match_us_13_search(self):
        search = {"size": ["13"], "size_equivalents": ["12", "46", "47"]}
        for title in (
            "Edward Green Chelsea Boot UK 12E",
            "Crockett & Jones Connaught UK 12 E",
            "John Lobb Oxford EU 46",
            "John Lobb Oxford 46 EU",
            "Carmina Rain Last EU 47",
            "Vass Budapest Size 13 D",
        ):
            with self.subTest(title=title):
                self.assertTrue(m.listing_matches_size_filter(search, {"title": title}))

    def test_shoe_aliases_do_not_accept_wrong_or_half_size(self):
        search = {"size": ["13"], "size_equivalents": ["12", "46", "47"]}
        for title in (
            "Edward Green UK 11E",
            "Carmina EU 45",
            "Gucci Loafer 13.5",
            "Crockett & Jones Coniston US 12 D",
            "Church's Consul Size 12 Mens US",
            "Berluti Alessandro US Size 12",
            "Vass Peter Last 12 US",
            "Edward Green 12 US D",
            "Crockett & Jones Coniston 12 D",
        ):
            with self.subTest(title=title):
                self.assertFalse(m.listing_matches_size_filter(search, {"title": title}))

    def test_only_uk_eu_maker_searches_receive_aliases(self):
        aliased = {
            "edward green", "john lobb", "crockett jones", "church's",
            "cheaney", "alfred sargent", "carmina", "vass", "gaziano", "berluti",
        }
        for search in m.SAVED_SEARCHES:
            query = search["query"].lower()
            if search.get("category_id") != "53120":
                continue
            if search["id"].endswith("-sandals"):  # owner 12-29: US 12 / EU 45, Italian 46
                self.assertEqual(search.get("size_equivalents")[:3], ["11", "45", "45.5"], query)
                continue
            if search["id"].startswith("vinted-"):
                # Vinted US 12-13 searches (10-28): every maker, since the
                # Italian houses tag UK/EU too. Aliases still need UK/EU.
                self.assertEqual(
                    search.get("size_equivalents"),
                    ["11", "11.5", "12", "45", "45.5", "46", "46.5", "47"],
                    query,
                )
                continue
            should_alias = any(maker in query for maker in aliased)
            if should_alias:
                self.assertEqual(search.get("size_equivalents"), ["12", "46", "47"], query)
            else:
                self.assertNotIn("size_equivalents", search, query)

    def test_single_e_width_is_excluded_only_as_us_size_suffix(self):
        search = {
            "query": "allen edmonds",
            "size": ["13"],
            "category_id": "53120",
        }
        for title in ("Allen Edmonds Park Avenue 13 E", "Allen Edmonds Leeds Size 13E"):
            with self.subTest(title=title):
                self.assertTrue(m.has_excluded_single_e_shoe_width(search, {"title": title}))

        for title in (
            "Edward Green Chelsea Boot UK 12E",
            "Allen Edmonds Size 13 D",
            "European Size 47 EU",
            "Model E Oxford Size 13 D",
        ):
            with self.subTest(title=title):
                self.assertFalse(m.has_excluded_single_e_shoe_width(search, {"title": title}))

    def test_single_e_width_rule_is_shoe_scoped(self):
        non_shoe = {"query": "vintage garment", "size": ["13"], "category_id": "11484"}
        self.assertFalse(
            m.has_excluded_single_e_shoe_width(non_shoe, {"title": "Vintage Model 13 E"})
        )

    def test_single_e_is_standard_for_uk_eu_sizing_makers(self):
        makers = (
            "edward green", "crockett jones", "church's", "cheaney", "john lobb",
            "alfred sargent", '"gaziano" "girling"', "carmina", "vass", "berluti",
        )
        for maker in makers:
            search = {
                "query": f"{maker} shoes -wide",
                "size": ["13"],
                "size_equivalents": ["12", "46", "47"],
                "category_id": "53120",
            }
            with self.subTest(maker=maker):
                self.assertFalse(
                    m.has_excluded_single_e_shoe_width(
                        search, {"title": f"{maker} Chelsea Boot 13E"}
                    )
                )


class OversizedFittedShirt(unittest.TestCase):
    def test_xl_dress_shirt_is_flagged(self):
        self.assertTrue(m.is_oversized_fitted_shirt("Charvet Dress Shirt Mens XL French Cuff"))
        self.assertTrue(m.is_oversized_fitted_shirt("Ralph Lauren Purple Label Button Down Shirt XL"))

    def test_xl_polo_is_flagged(self):
        # Real live miss: this exact title alerted before polo was added
        # to FITTED_SHIRT_SIGNALS - polo was wrongly grouped with knitwear
        # (assumed XL-correct) until the user corrected it live: they're L
        # in polos too, same as dress shirts.
        self.assertTrue(m.is_oversized_fitted_shirt(
            "Ralph Lauren Men's Green/White Striped Short Sleeve Polo Shirt XL purple label"))
        self.assertTrue(m.is_oversized_fitted_shirt("Peter Millar Crown Crafted Polo XL"))

    def test_l_polo_is_not_flagged(self):
        self.assertFalse(m.is_oversized_fitted_shirt("Ralph Lauren Purple Label Polo Shirt L"))

    def test_xl_knitwear_and_outerwear_untouched(self):
        # Standing rule: user is L in fitted collared shirts (dress
        # shirts/polos) but genuinely XL in knitwear/outerwear - must
        # never conflate the two.
        for title in (
            "Zegna Cashmere Sweater XL",
            "Peter Millar Quarter Zip XL",
            "Barbour Waxed Jacket XL",
            "Loro Piana Cashmere Cardigan XXL",
        ):
            self.assertFalse(m.is_oversized_fitted_shirt(title), title)


class ListingFingerprint(unittest.TestCase):
    def test_cross_platform_same_seller_matches(self):
        # Regression: make_listing() prefixes seller_username with
        # "platform:" for non-eBay marketplaces, and that prefix used to
        # leak into the relist fingerprint - so the same reseller
        # cross-posting one item to Poshmark and then eBay/Vinted under
        # the same handle hashed differently per platform and alerted
        # twice.
        ebay_listing = {"title": "Canali Wool Suit 42R", "seller": {"username": "izzysvintage"}}
        poshmark_listing = {"title": "Canali Wool Suit 42R", "seller": {"username": "poshmark:izzysvintage"}}
        vinted_listing = {"title": "Canali Wool Suit 42R", "seller": {"username": "vinted:izzysvintage"}}
        fps = {m.listing_fingerprint(l) for l in (ebay_listing, poshmark_listing, vinted_listing)}
        self.assertEqual(len(fps), 1, "same seller+title must fingerprint identically across platforms")

    def test_different_seller_does_not_collide(self):
        a = {"title": "Canali Wool Suit 42R", "seller": {"username": "poshmark:seller_a"}}
        b = {"title": "Canali Wool Suit 42R", "seller": {"username": "poshmark:seller_b"}}
        self.assertNotEqual(m.listing_fingerprint(a), m.listing_fingerprint(b))

    def test_size_width_and_relist_title_edits_still_collide(self):
        original = {
            "title": "NWT Edward Green Chelsea Boot 13D",
            "seller": {"username": "FineShoes"},
        }
        relist = {
            "title": "Edward Green Chelsea Boot Size 13 Medium - RELISTED",
            "seller": {"username": "fineshoes"},
        }
        self.assertEqual(m.listing_fingerprint(original), m.listing_fingerprint(relist))

    def test_no_seller_falls_back_to_platform_scoped_normalized_title(self):
        original = {"platform": "vinted", "title": "NWT Canali Wool Suit 42R"}
        relist = {"platform": "vinted", "title": "Canali Wool Suit 42R - relisted"}
        cross_platform = {"platform": "poshmark", "title": "Canali Wool Suit 42R"}
        self.assertEqual(m.listing_fingerprint(original), m.listing_fingerprint(relist))
        self.assertNotEqual(m.listing_fingerprint(original), m.listing_fingerprint(cross_platform))

    def test_no_seller_and_no_title_has_no_fingerprint(self):
        self.assertIsNone(m.listing_fingerprint({"platform": "vinted", "title": ""}))


class MarkSeenFingerprintTiming(unittest.TestCase):
    """The core bug: fingerprints written at COLLECTION time (before a
    listing ever reached a real verdict) instead of at final-disposition
    time. A listing that hit MAX_ALERTS_PER_RUN mid-run was already
    fingerprinted at that price, so on the very next run - same listing,
    same price - it collided with its OWN fingerprint and was silently
    dropped as "a relist at the same price", never actually retried."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.conn = sqlite3.connect(f"{self.tmpdir}/test.db")
        self.conn.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
        self.conn.execute(
            "CREATE TABLE fingerprints (fingerprint TEXT PRIMARY KEY, best_price REAL, seen_at TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE ai_pending "
            "(item_id TEXT PRIMARY KEY, first_seen_at TEXT, "
            "ai_no_price_attempts INTEGER NOT NULL DEFAULT 0)"
        )

    def test_fingerprint_not_written_without_mark_seen(self):
        # Merely computing a fingerprint (as PASS 1 does for every listing,
        # to check against past relists) must NOT write anything - only
        # mark_seen() at a real final disposition should.
        fingerprint = "abc123"
        best_price = m.get_fingerprint_best_price(self.conn, fingerprint)
        self.assertIsNone(best_price, "no write should have happened yet")

    def test_mark_seen_writes_both_atomically(self):
        m.mark_seen(self.conn, "item1", "fp1", 50.0)
        self.assertFalse(m.is_new(self.conn, "item1"))
        self.assertEqual(m.get_fingerprint_best_price(self.conn, "fp1"), 50.0)

    def test_mark_seen_without_fingerprint_only_marks_item(self):
        # Items without a resolvable seller (fingerprint=None) must still
        # get is_new()-deduped without touching the fingerprints table.
        m.mark_seen(self.conn, "item2", None, None)
        self.assertFalse(m.is_new(self.conn, "item2"))

    def test_upsert_fingerprint_only_lowers_best_price(self):
        m.upsert_fingerprint(self.conn, "fp1", 100.0)
        m.upsert_fingerprint(self.conn, "fp1", 150.0)  # higher - must NOT overwrite
        self.assertEqual(m.get_fingerprint_best_price(self.conn, "fp1"), 100.0)
        m.upsert_fingerprint(self.conn, "fp1", 80.0)  # lower - must overwrite
        self.assertEqual(m.get_fingerprint_best_price(self.conn, "fp1"), 80.0)

    def tearDown(self):
        self.conn.close()


class AiPendingBacklogAging(unittest.TestCase):
    """Real live bug: a Brooks Brothers suit was re-scored 49 times over
    ~4 hours, blocked every single run on "no AI price estimate," because
    _ai_check_priority's only tiebreak within the must-have-AI bucket was
    descending price with no memory of how long a candidate had already
    waited - any run producing enough pricier must-have-AI candidates
    bumped it back down forever. 154 distinct items hit this retry loop at
    least once; 14 retried more than 5 times; the worst went 57 rounds.
    These test the persistence primitives that let PASS 2 age a stuck
    candidate up instead of losing to fresh, pricier competitors
    indefinitely."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.conn = sqlite3.connect(f"{self.tmpdir}/test.db")
        self.conn.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
        self.conn.execute(
            "CREATE TABLE fingerprints (fingerprint TEXT PRIMARY KEY, best_price REAL, seen_at TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE ai_pending "
            "(item_id TEXT PRIMARY KEY, first_seen_at TEXT, "
            "ai_no_price_attempts INTEGER NOT NULL DEFAULT 0)"
        )

    def tearDown(self):
        self.conn.close()

    def test_untracked_item_has_no_pending_minutes(self):
        self.assertEqual(m.get_ai_pending_minutes(self.conn, ["item1"]), {})

    def test_mark_ai_pending_is_tracked_and_ages(self):
        past = (datetime.now(timezone.utc) - timedelta(minutes=42)).isoformat()
        self.conn.execute("INSERT INTO ai_pending (item_id, first_seen_at) VALUES (?, ?)", ("item1", past))
        minutes = m.get_ai_pending_minutes(self.conn, ["item1"])
        self.assertAlmostEqual(minutes["item1"], 42, delta=1)

    def test_mark_ai_pending_does_not_overwrite_original_timestamp(self):
        # A candidate stuck across multiple runs must keep its ORIGINAL
        # first-seen time, not get reset to "now" on every retry - that
        # would defeat aging entirely (it would look freshly-stuck forever).
        past = (datetime.now(timezone.utc) - timedelta(minutes=60)).isoformat()
        self.conn.execute("INSERT INTO ai_pending (item_id, first_seen_at) VALUES (?, ?)", ("item1", past))
        m.mark_ai_pending(self.conn, "item1")  # simulates a later run re-hitting the same block
        minutes = m.get_ai_pending_minutes(self.conn, ["item1"])
        self.assertGreater(minutes["item1"], 55)

    def test_only_completed_no_price_outcomes_increment_retry_count(self):
        self.assertEqual(m.mark_ai_pending(self.conn, "item1"), 0)
        self.assertEqual(m.mark_ai_pending(self.conn, "item1", ai_no_price=True), 1)
        self.assertEqual(
            m.mark_ai_pending(self.conn, "item1"),
            1,
            "a budget/provider deferral must not consume a completed-abstention retry",
        )
        self.assertEqual(m.mark_ai_pending(self.conn, "item1", ai_no_price=True), 2)
        self.assertEqual(m.get_ai_no_price_attempts(self.conn, ["item1"]), {"item1": 2})

    def test_init_db_migrates_legacy_pending_rows_without_counting_them(self):
        legacy_path = f"{self.tmpdir}/legacy.db"
        legacy = sqlite3.connect(legacy_path)
        legacy.execute(
            "CREATE TABLE ai_pending (item_id TEXT PRIMARY KEY, first_seen_at TEXT)"
        )
        legacy.execute(
            "INSERT INTO ai_pending (item_id, first_seen_at) VALUES (?, ?)",
            ("legacy-item", datetime.now(timezone.utc).isoformat()),
        )
        legacy.commit()
        legacy.close()

        with mock.patch.object(m, "DB_PATH", legacy_path):
            migrated = m.init_db()
        try:
            columns = {
                row[1] for row in migrated.execute("PRAGMA table_info(ai_pending)")
            }
            self.assertIn("ai_no_price_attempts", columns)
            self.assertEqual(
                m.get_ai_no_price_attempts(migrated, ["legacy-item"]),
                {"legacy-item": 0},
            )
        finally:
            migrated.close()

    def test_mark_seen_clears_pending_backlog_row(self):
        # Once an item reaches a genuine final disposition, it's resolved -
        # the backlog row must be cleaned up so it can't linger forever.
        m.mark_ai_pending(self.conn, "item1")
        self.assertIn("item1", m.get_ai_pending_minutes(self.conn, ["item1"]))
        m.mark_seen(self.conn, "item1")
        self.assertEqual(m.get_ai_pending_minutes(self.conn, ["item1"]), {})

    def test_mark_ai_pending_actually_commits(self):
        # Real live bug: mark_ai_pending() never called conn.commit(). A
        # read on the SAME connection sees its own uncommitted writes (so
        # every other test here would pass even with the bug present) -
        # the only way to catch it is a fresh connection to the same file,
        # exactly what run()'s conn.close() at the end of every run does.
        # Without the commit, that close silently rolled back every
        # pending row written that run unless something else (mark_seen)
        # happened to commit the same connection afterward - the common
        # case is PASS 3 calling this back-to-back with nothing else
        # committing in between, re-opening the exact starvation bug this
        # table exists to close.
        m.mark_ai_pending(self.conn, "item1")
        self.conn.close()
        reopened = sqlite3.connect(f"{self.tmpdir}/test.db")
        try:
            self.assertIn("item1", m.get_ai_pending_minutes(reopened, ["item1"]))
        finally:
            reopened.close()


class SeenTablePruning(unittest.TestCase):
    """Real live bug: seen_items.db grew to 57.66 MB (over GitHub's 50 MB
    warning threshold) - 264,822 rows in `seen` going back to Aug 7 with
    NO retention policy at all, committed to git on every run that
    touched it. Same class of problem as the binary-file git issues
    behind the Aug 9 outage."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.conn = sqlite3.connect(f"{self.tmpdir}/test.db")
        self.conn.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
        self.conn.execute(
            "CREATE TABLE fingerprints (fingerprint TEXT PRIMARY KEY, best_price REAL, seen_at TEXT)"
        )
        self.conn.execute(
            "CREATE TABLE ai_pending (item_id TEXT PRIMARY KEY, first_seen_at TEXT)"
        )

    def tearDown(self):
        self.conn.close()

    def test_old_rows_pruned_recent_rows_kept(self):
        old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.conn.execute("INSERT INTO seen VALUES ('old-item', ?)", (old,))
        self.conn.execute("INSERT INTO seen VALUES ('recent-item', ?)", (recent,))
        self.conn.execute("INSERT INTO fingerprints VALUES ('old-fp', 50.0, ?)", (old,))
        self.conn.execute("INSERT INTO fingerprints VALUES ('recent-fp', 50.0, ?)", (recent,))
        self.conn.commit()
        seen_deleted, fp_deleted = m.prune_old_seen_entries(self.conn)
        self.assertEqual((seen_deleted, fp_deleted), (1, 1))
        self.assertTrue(m.is_new(self.conn, "old-item"))
        self.assertFalse(m.is_new(self.conn, "recent-item"))
        self.assertIsNone(m.get_fingerprint_best_price(self.conn, "old-fp"))
        self.assertEqual(m.get_fingerprint_best_price(self.conn, "recent-fp"), 50.0)

    def test_no_deletions_returns_zero_without_vacuum_error(self):
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.conn.execute("INSERT INTO seen VALUES ('recent-item', ?)", (recent,))
        self.conn.commit()
        self.assertEqual(m.prune_old_seen_entries(self.conn), (0, 0))

    def test_stale_ai_pending_rows_pruned_recent_kept(self):
        """Real bug: ai_pending rows are only ever deleted by mark_seen() on
        final disposition. A candidate that keeps losing the AI-slot
        priority race and then simply stops appearing in search results
        (sold/delisted) never reaches final disposition, so its row was
        orphaned forever - unlike seen/fingerprints (row cap + age here)
        and marketplace_counts (its own age prune), ai_pending had no
        retention policy at all."""
        old = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()
        recent = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        self.conn.execute("INSERT INTO ai_pending VALUES ('old-item', ?)", (old,))
        self.conn.execute("INSERT INTO ai_pending VALUES ('recent-item', ?)", (recent,))
        self.conn.commit()
        m.prune_old_seen_entries(self.conn)
        pending = m.get_ai_pending_minutes(self.conn, ["old-item", "recent-item"])
        self.assertNotIn("old-item", pending)
        self.assertIn("recent-item", pending)


class PretriageScoring(unittest.TestCase):
    """_pretriage_score() is the pre-AI "how likely is this actually worth
    the slot" triage that decides which candidates spend the shared,
    money-limited AI-check budget first (see PRETRIAGE_DESIGN.txt for the
    real 2026-09-10 production evidence behind every weight below - 704
    real alerts_log.jsonl rows from that day, not invented numbers).

    Pure function, no I/O: (candidate dict, ai_no_price_attempts) ->
    (repeat_failure_tier, promise_score). _ai_check_priority sorts
    ascending on the tier and descending on the score. ai_no_price_attempts
    reuses the same counter AI_NO_PRICE_MAX_ATTEMPTS/mark_ai_pending()
    already persist for the hard retry cap - this is a second, independent
    use of that same evidence: deprioritizing a repeat-failure candidate in
    the run(s) BEFORE it hits the cap, not just cutting it off once it does.
    """

    def _sort_key(self, candidate, ai_no_price_attempts=0):
        tier, promise = m._pretriage_score(candidate, ai_no_price_attempts)
        return (tier, -promise)

    def test_missing_fields_do_not_crash_and_score_zero(self):
        # A bare candidate (no listing/result/saved_search enrichments)
        # must not raise - most candidates in any given run won't carry
        # every optional field.
        self.assertEqual(m._pretriage_score({}, 0), (0, 0.0))

    def test_repeat_ai_failures_move_to_a_later_tier_than_never_checked(self):
        # The one signal with hard evidence: real Facebook item_ids burned
        # dozens of real AI checks apiece before AI_NO_PRICE_MAX_ATTEMPTS
        # existed to cap them, every single one returning the identical
        # unusable result. A candidate that already failed a real AI check
        # must never sort ahead of one that hasn't been checked yet.
        never_checked_tier, _ = m._pretriage_score({}, 0)
        checked_once_tier, _ = m._pretriage_score({}, 1)
        checked_many_times_tier, _ = m._pretriage_score({}, 22)
        self.assertLess(never_checked_tier, checked_once_tier)
        self.assertLessEqual(checked_once_tier, checked_many_times_tier)

    def test_repeat_failure_tier_is_capped_at_the_hard_retry_cap(self):
        # Bounded by the same AI_NO_PRICE_MAX_ATTEMPTS a candidate can never
        # actually exceed - the 4th attempt never happens, mark_seen()
        # finalizes it first. One pathological item must not need an
        # unbounded number of distinct tiers.
        tier_at_10, _ = m._pretriage_score({}, 10)
        tier_at_70, _ = m._pretriage_score({}, 70)
        self.assertEqual(tier_at_10, tier_at_70)
        self.assertEqual(tier_at_10, m.AI_NO_PRICE_MAX_ATTEMPTS)

    def test_sold_comp_backing_raises_promise_score(self):
        with_comps = {"listing": {"sold_comp_median": 900.0, "sold_comp_count": 3}}
        without_comps = {"listing": {}}
        _, score_with = m._pretriage_score(with_comps, 0)
        _, score_without = m._pretriage_score(without_comps, 0)
        self.assertGreater(score_with, score_without)

    def test_sold_comp_count_of_zero_does_not_count_as_backing(self):
        # A median with no actual comps behind it isn't real evidence.
        candidate = {"listing": {"sold_comp_median": 900.0, "sold_comp_count": 0}}
        _, score = m._pretriage_score(candidate, 0)
        _, baseline = m._pretriage_score({}, 0)
        self.assertEqual(score, baseline)

    def test_strong_seller_feedback_raises_promise_score(self):
        strong = {"result": {"seller_feedback_score": 1200, "seller_feedback_percentage": 99.4}}
        weak = {"result": {"seller_feedback_score": 3, "seller_feedback_percentage": 60.0}}
        _, score_strong = m._pretriage_score(strong, 0)
        _, score_weak = m._pretriage_score(weak, 0)
        self.assertGreater(score_strong, score_weak)

    def test_poker_scrape_title_signal_prefers_evidence_shaped_set_over_obvious_novelty(self):
        # Directly modeled on fresh production evidence: the old isolated
        # slot chose a `Deluxe ... 300 Bulk Full Clay` item whose photos
        # showed ten ABS/sticker samples. Bare `clay`/`300` wording is not
        # enough. A known maker plus explicit usable-set-size and specific
        # material wording is only a rank signal--the real photo gate still
        # decides whether it is genuine and visually countable.
        novelty = {
            "category": "poker-chips",
            "listing": {
                "_from_scrape_lane": True,
                "title": (
                    "Deluxe 10gm Phoenix 300 Bulk Full Clay Poker Chips - "
                    "Great for Most Casino Games"
                ),
            },
        }
        evidence_shaped_set = {
            "category": "poker-chips",
            "listing": {
                "_from_scrape_lane": True,
                "title": (
                    "Paulson Top Hat & Cane Compression-Molded Clay Poker "
                    "Chip Set - 300 Chips"
                ),
            },
        }

        self.assertGreater(
            m._poker_scrape_title_quality_score(evidence_shaped_set), 0,
            "the stronger title must be recognized before a scarce slot is assigned",
        )
        self.assertLess(
            m._poker_scrape_title_quality_score(novelty), 0,
            "known bulk/sample wording must not win merely from a seller's clay/count claim",
        )
        claimed_sample = {
            "category": "poker-chips",
            "listing": {
                "_from_scrape_lane": True,
                "title": "Paulson Ceramic Poker Chip Sample Set - 300 Chips",
            },
        }
        self.assertLess(
            m._poker_scrape_title_quality_score(claimed_sample), 0,
            "sample wording must outrank seller-provided maker/material/count claims as a demotion",
        )

    def test_poker_title_signal_is_scoped_to_scrape_candidates(self):
        candidate = {
            "category": "poker-chips",
            "listing": {
                "title": "Paulson Compression-Molded Clay Poker Chip Set 300 Chips",
            },
        }
        self.assertEqual(m._poker_scrape_title_quality_score(candidate), 0.0)

    def test_price_vs_max_price_headroom_is_deliberately_not_scored(self):
        # Tried and DROPPED, not merely left weak: today's real worst
        # repeat-failure listing ($100 vs a $300 cap, 33% of ceiling) had
        # MORE headroom below its cap than the delivered watches (53-64%
        # of their caps) - "cheaper relative to the cap scores higher"
        # actively contradicts the existing, evidence-backed -price
        # tiebreak in _ai_check_priority (cheapest-matches-a-brand-token is
        # usually a part, not the item - the real "$14.73 Rolex crystal"
        # bug). Same saved_search/max_price either way must score
        # identically regardless of price.
        far_below_cap = {"result": {"price": 50.0}, "saved_search": {"max_price": 300}}
        at_cap = {"result": {"price": 300.0}, "saved_search": {"max_price": 300}}
        _, score_below = m._pretriage_score(far_below_cap, 0)
        _, score_at_cap = m._pretriage_score(at_cap, 0)
        self.assertEqual(score_below, score_at_cap)

    def test_promising_candidate_outranks_mediocre_and_repeat_failure_junk(self):
        # Modeled directly on today's real production evidence: a
        # "promising" candidate carries real sold-comp backing and strong
        # eBay seller feedback (like the profile _attach_seller_feedback
        # gives eBay candidates); "repeat_failure_junk" is shaped exactly
        # like the real facebook golf-bag listing ($100 vs a $300 cap, no
        # comps, no feedback, already failed at the hard retry cap);
        # "mediocre_fresh" has never been checked but carries none of the
        # corroborating evidence either. The scorer must rank them
        # promising > mediocre > repeat-failure junk.
        promising = {
            "listing": {"sold_comp_median": 900.0, "sold_comp_count": 4},
            "result": {"price": 90.0, "seller_feedback_score": 1200,
                       "seller_feedback_percentage": 99.4},
            "saved_search": {"max_price": 300},
        }
        mediocre_fresh = {
            "listing": {},
            "result": {"price": 280.0},
            "saved_search": {"max_price": 300},
        }
        repeat_failure_junk = {
            "listing": {},
            "result": {"price": 100.0},
            "saved_search": {"max_price": 300},
        }
        ranked = sorted(
            [
                ("promising", promising, 0),
                ("mediocre_fresh", mediocre_fresh, 0),
                ("repeat_failure_junk", repeat_failure_junk, m.AI_NO_PRICE_MAX_ATTEMPTS),
            ],
            key=lambda row: self._sort_key(row[1], row[2]),
        )
        self.assertEqual(
            [row[0] for row in ranked],
            ["promising", "mediocre_fresh", "repeat_failure_junk"],
        )


class ProfileDrivenPromiseScore(unittest.TestCase):
    def test_positive_signal_adds_its_configured_score(self):
        profile_patch = {
            "promise_score_signals": {
                "positive": [{"pattern": "mint condition", "score": 0.5}],
                "negative": [],
            }
        }
        candidate = {
            "listing": {"title": "Widget in mint condition"},
            "result": {},
            "category": "test-category",
        }
        with mock.patch.object(m, "get_category_profile", return_value=profile_patch):
            _, promise_score = m._pretriage_score(candidate, ai_no_price_attempts=0)
        self.assertEqual(promise_score, 0.5)

    def test_negative_signal_subtracts_its_configured_score(self):
        profile_patch = {
            "promise_score_signals": {
                "positive": [],
                "negative": [{"pattern": "assorted", "score": 0.5}],
            }
        }
        candidate = {
            "listing": {"title": "Assorted widget lot"},
            "result": {},
            "category": "test-category",
        }
        with mock.patch.object(m, "get_category_profile", return_value=profile_patch):
            _, promise_score = m._pretriage_score(candidate, ai_no_price_attempts=0)
        self.assertEqual(promise_score, -0.5)

    def test_empty_profile_signals_leave_promise_score_unchanged(self):
        # Zero-signal category must behave identically to today - proves this
        # task cannot regress a category with no evidenced signals yet,
        # including today's two existing promise-score contributions.
        candidate = {
            "listing": {
                "title": "anything",
                "sold_comp_median": 900.0,
                "sold_comp_count": 3,
            },
            "result": {
                "seller_feedback_score": 1200,
                "seller_feedback_percentage": 99.4,
            },
            "category": "watches",
        }
        _, promise_score = m._pretriage_score(candidate, ai_no_price_attempts=0)
        self.assertEqual(promise_score, 3.0)


class ScoreListingHardFails(unittest.TestCase):
    def _listing(self, title, price=50.0, description=None):
        listing = {"title": title, "price": {"value": price, "currency": "USD"}, "itemId": "t1"}
        if description is not None:
            listing["description"] = description
        return listing

    def test_gender_keyword_blocks(self):
        result = m.score_listing(self._listing("Women's Ralph Lauren Sweater M"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("gender", result["reason"])

    def test_obfuscated_brand_name_blocks(self):
        # Real live miss: "Go- Yard Men's Slim Luxury Leather Card Holder
        # Wallet blue" ($33 landed) alerted as a 91% "Steal" with HIGH
        # price confidence - real Grailed sold comps ($375 median) got
        # applied to it as if genuine. "Go- Yard" is a textbook eBay
        # counterfeit-listing evasion spelling.
        result = m.score_listing(self._listing("Go- Yard Men's Slim Luxury Leather Card Holder Wallet blue"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("obfuscated", result["reason"])

    def test_openly_non_genuine_language_hard_fails_every_category(self):
        disclosures = (
            "reproduction",
            "my own version",
            "our own version",
            "handmade tribute",
            "knock-off",
            "imitation",
            "designer dupe",
            "homage",
        )
        categories = ("leather-goods", "watches", "golf-equipment", "poker-chips")
        for category in categories:
            for disclosure in disclosures:
                with self.subTest(category=category, disclosure=disclosure):
                    result = m.score_listing(
                        self._listing(
                            "Luxury branded item",
                            description=f"Handmade {disclosure} of the famous original",
                        ),
                        gap_report=None,
                        category=category,
                    )
                    self.assertEqual(result["verdict"], "PASS")
                    self.assertIn("counterfeit/replica listing language", result["reason"])

    def test_clean_brand_spelling_not_flagged_as_obfuscated(self):
        result = m.score_listing(self._listing("Goyard Blue Card Holder Wallet Excellent Condition"), gap_report=None)
        self.assertNotIn("obfuscated", result.get("reason", ""))
        self.assertEqual(result["verdict"], "REVIEW")

    def test_swatch_collab_does_not_inherit_luxury_partner_tier(self):
        # Real live miss: "Swatch X Audemars Piguet Royal Pop Huit Blanc
        # Pocket Watch" ($125 landed) alerted as a 56% "Great Deal" with
        # brand_tier "grab_on_sight" - a Swatch collab piece is a genuine
        # Swatch (mass-produced, ~$50-300), not a real Audemars Piguet.
        result = m.score_listing(self._listing("Swatch X Audemars Piguet Royal Pop Huit Blanc Pocket Watch"), gap_report=None)
        self.assertIsNone(result.get("brand_tier"))

    def test_real_luxury_brand_still_gets_credit_without_swatch_collab(self):
        result = m.score_listing(self._listing("Audemars Piguet Royal Oak Chronograph", price=5000.0), gap_report=None)
        self.assertEqual(result.get("brand_tier"), "grab_on_sight")

    def test_condition_flag_caught_from_description_not_just_title(self):
        # Real live example: a Poshmark "Canali Travel Single Breasted...
        # Suit Blazer" listing's TITLE said nothing about damage, but its
        # description read "...Gently worn; FLAWS ... small hole on t...".
        # "hole" alone is CONDITION_FLAG_KEYWORDS (a soft flag, not
        # CONDITION_HARD_FAIL_KEYWORDS's "moth hole"), so this must surface
        # as a flag on the result rather than block it outright - but
        # before this fix it was invisible either way, since only the
        # title was ever checked and the title said nothing about it.
        result = m.score_listing(
            self._listing(
                "Canali Travel Single Breasted Wool Suit Blazer Men Size 44R",
                description="Gently worn; FLAWS: small hole on the left sleeve cuff.",
            ),
            gap_report=None,
        )
        self.assertIn("condition keyword flagged", " ".join(result.get("flags") or []))

    def test_condition_hard_fail_caught_from_description_too(self):
        # The hard-fail tier ("moth hole", not bare "hole") must also reach
        # into the description, not just the flag tier above.
        result = m.score_listing(
            self._listing("Canali Wool Suit Blazer Sz 44R", description="Has a small moth hole near the pocket."),
            gap_report=None,
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("condition hard-fail keyword", result["reason"])

    def test_reported_not_working_description_is_a_condition_hard_fail(self):
        result = m.score_listing(
            self._listing(
                "Vintage Longines watch",
                price=90,
                description="Vintage watch in nice cosmetic shape, but it is not working.",
            ),
            gap_report=None,
            category="watches",
        )

        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("condition hard-fail keyword", result["reason"])
        self.assertIn("not working", result["reason"])

    def test_watch_nonfunctional_phrases_missing_from_generic_list_hard_fail(self):
        for disclosure in (
            "Beautiful dial, not running",
            "Movement does not run",
            "This watch is nonfunctional",
            "Stopped working last year",
            "It is not keeping accurate time",
        ):
            with self.subTest(disclosure=disclosure):
                result = m.score_listing(
                    self._listing("Vintage Longines Watch", description=disclosure),
                    gap_report=None,
                    category="watches",
                )
                self.assertEqual(result["verdict"], "PASS")
                self.assertIn("condition hard-fail", result["reason"])

    def test_watch_impossible_configured_band_margin_skips_ai(self):
        result = m.score_listing(
            self._listing("Seiko Automatic Watch", price=1000.01),
            gap_report=None,
            category="watches",
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("50%-under Great Deal bar is impossible", result["reason"])

    def test_real_hamilton_title_still_blocks_via_description_keyword_path(self):
        # Preserve the existing text defense independently of the new
        # structured-field defense. The real title itself says nothing about
        # condition, so only this synthetic description supplies the phrase.
        result = m.score_listing(
            self._listing(
                "Hamilton Masterpiece 1892 to 1992 Centennial watch",
                price=25,
                description="For parts or not working; repair will be required.",
            ),
            gap_report=None,
            category="watches",
        )

        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("condition hard-fail keyword in title/description", result["reason"])

    def test_real_hamilton_title_blocks_via_structured_condition_without_text(self):
        # Exact production-miss shape: title/description contain no hard-fail
        # words, while the lightweight Browse item_summary carries the truth.
        listing = self._listing(
            "Hamilton Masterpiece 1892 to 1992 Centennial watch", price=25
        )
        listing.update({
            "condition": "For parts or not working",
            "conditionId": "7000",
        })

        result = m.score_listing(
            listing, gap_report=None, category="watches"
        )

        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("eBay structured condition hard-fail", result["reason"])
        self.assertIn("conditionId='7000'", result["reason"])

    def test_structured_nonfunctional_condition_display_variants_block(self):
        # eBay says display names vary by category. These are the additional
        # nonfunctional tiers found in its current public UI/help/metadata.
        for condition in (
            "Parts Only",
            "Damaged",
            "Salvage",
            "Non-working",
            "Restoration required",
        ):
            with self.subTest(condition=condition):
                listing = self._listing("Neutral listing title", price=25)
                listing["condition"] = condition
                result = m.score_listing(listing, gap_report=None)
                self.assertEqual(result["verdict"], "PASS")
                self.assertIn("structured condition hard-fail", result["reason"])

    def test_condition_id_7000_blocks_even_when_display_label_is_missing(self):
        for condition_id in ("7000", 7000):
            with self.subTest(condition_id=condition_id):
                listing = self._listing(
                    "Hamilton Masterpiece 1892 to 1992 Centennial watch", price=25
                )
                listing["conditionId"] = condition_id
                result = m.score_listing(
                    listing, gap_report=None, category="watches"
                )
                self.assertEqual(result["verdict"], "PASS")
                self.assertIn("conditionId='7000'", result["reason"])

    def test_structured_working_used_condition_is_not_blocked(self):
        listing = self._listing(
            "Hamilton Masterpiece 1892 to 1992 Centennial watch", price=25
        )
        listing.update({"condition": "Pre-owned - Good", "conditionId": "3000"})

        result = m.score_listing(listing, gap_report=None, category="watches")

        self.assertEqual(result["verdict"], "REVIEW")
        self.assertNotIn("structured condition hard-fail", result.get("reason", ""))

    def test_fabric_recognized_from_description_not_just_title(self):
        # Same principle, the other direction: a description that states
        # the fabric should clear the "fabric not stated" flag even when
        # the title itself says nothing about material.
        no_desc = m.score_listing(self._listing("Canali Suit Blazer Sz 44R"), gap_report=None)
        self.assertIn("fabric not stated", " ".join(no_desc.get("flags") or []))
        with_desc = m.score_listing(
            self._listing("Canali Suit Blazer Sz 44R", description="100% cashmere, made in Italy."),
            gap_report=None,
        )
        self.assertNotIn("fabric not stated", " ".join(with_desc.get("flags") or []))

    def test_gender_keyword_caught_from_description_too(self):
        result = m.score_listing(
            self._listing("Canali Suit Blazer Sz 44R", description="Beautiful women's blazer, great fit."),
            gap_report=None,
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("gender", result["reason"])

    def test_womens_size_crossref_blocks_even_with_no_gender_word(self):
        # Live miss: "Brunello Cuccinelli Water-Resistant Jacket | Size 46
        # (US 10)" alerted as a 59% "Great Deal" - no gender word anywhere
        # in the title (GENDER_EXCLUDE_KEYWORDS had nothing to match), but
        # "(US 10)" is exactly how European designer women's ready-to-wear
        # cross-references its size tag.
        result = m.score_listing(
            self._listing("Brunello Cuccinelli Water-Resistant Jacket | Size 46 (US 10)"), gap_report=None
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("women's size", result["reason"])

    def test_womens_size_crossref_does_not_false_positive_on_mens_shoe_size(self):
        # Must not fire on the extremely common men's-shoe phrasing this
        # bot's shoe searches are full of - "US 10" bare, not inside an
        # "EU size (US N)" parenthetical cross-reference.
        self.assertFalse(m.WOMENS_SIZE_CROSSREF_SIGNAL.search("alden cap toe boot us 10 d"))
        self.assertFalse(m.WOMENS_SIZE_CROSSREF_SIGNAL.search("allen edmonds park avenue size 10 us"))

    def test_uk_shoe_brand_size_crossref_does_not_false_positive(self):
        # Real false-positive risk: English shoemakers (Edward Green,
        # Crockett & Jones, Church's, Cheaney, Alfred Sargent, Gaziano &
        # Girling) write their own genuine men's UK-to-US size cross-
        # reference the exact same shape as the EU/IT women's convention -
        # "Edward Green Chelsea Boot UK 9 (US 10)" - which must not block.
        for title in (
            "Edward Green Chelsea Boot UK 9 (US 10)",
            "Church's Oxford UK 9 (US 10)",
            "Cheaney Brogue UK 8.5 (US 9.5)",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)
        # The original EU/IT-size live miss must still block.
        result = m.score_listing(
            self._listing("Brunello Cuccinelli Water-Resistant Jacket | Size 46 (US 10)"), gap_report=None
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("women's size", result["reason"])

    def test_pass_brand_blocks(self):
        # "travismathew" is a real PASS_BRANDS entry (mall-tier golf brand).
        result = m.score_listing(self._listing("TravisMathew Golf Polo Shirt M"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("pass list", result["reason"])

    def test_grab_on_sight_brand_produces_review_verdict(self):
        # "canali" is a real GRAB_ON_SIGHT_BRANDS entry.
        result = m.score_listing(
            self._listing("Canali Wool 2-Piece Suit Jacket + Pants 42R", price=80.0),
            gap_report=None,
        )
        self.assertEqual(result["verdict"], "REVIEW")
        self.assertEqual(result["brand_tier"], "grab_on_sight")

    def test_pet_product_blocks(self):
        # Live miss: "Barbour waxed dog jacket" ($20 landed) alerted as a
        # 54% "Great Deal" - it's a pet product, not menswear, and "dog" was
        # right there in the title the whole time.
        result = m.score_listing(self._listing("Barbour Waxed Dog Jacket XL"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("pet product", result["reason"])

    def test_pet_product_does_not_false_positive_on_petite_or_cat_brand(self):
        # PET_PRODUCT_SIGNALS is whole-word matched on purpose - it
        # deliberately does NOT include bare "pet" or "cat": "pet"
        # substring-hits "petite", and "cat" is a real workwear brand
        # (Caterpillar/"CAT boots").
        self.assertFalse(m.PET_PRODUCT_SIGNALS.search("ralph lauren petite sweater m"))
        self.assertFalse(m.PET_PRODUCT_SIGNALS.search("cat caterpillar steel toe boots 10"))

    def test_stainless_steel_does_not_false_positive_as_condition_hard_fail(self):
        # Live miss found auditing a night's alerts_log.jsonl: "stain" is a
        # CONDITION_HARD_FAIL_KEYWORDS entry (meant to catch "stain"/
        # "stains" damage callouts) and was raw-substring-matched, so
        # "Stainless Steel" - present in the overwhelming majority of real
        # watch titles - silently PASS'd dozens of perfectly good watches
        # every run under the misleading fixed reason string "moth/hole
        # keyword in title". Confirmed real titles that were wrongly killed:
        # "Seiko Kinetic 5M42-0K09 Two Tone Stainless Steel Watch White Dial
        # 97.4g" and "Bulova 96X003 Stainless Steel Bangle Watch".
        result = m.score_listing(
            self._listing("Seiko Kinetic Two Tone Stainless Steel Watch White Dial"), gap_report=None
        )
        self.assertNotEqual(result["verdict"], "PASS")

    def test_dustbag_envelope_hard_fails_before_reaching_ai(self):
        # Belt-and-suspenders companion to the clamp fix - catches this
        # class of accessory listing at the title stage so it never even
        # burns an AI call, not just relying on the clamp to defang a
        # false-positive result after the fact.
        result = m.score_listing(
            self._listing("Bulova Watch Crystal CMT162 12.0 x 11.7 G-S Dustproof Envelope"),
            gap_report=None,
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("condition hard-fail keyword", result["reason"])

    def test_watch_parts_accessory_hard_fails_before_reaching_ai(self):
        # Live miss: "Authentic Hamilton Watch Service Case Black Zip Around
        # w Insert & Watch Parts" - a watch service case/accessory bag, not
        # a complete watch - had no CONDITION_HARD_FAIL_KEYWORDS match at
        # all ("watch parts" wasn't in the list, only "for parts"/"for
        # repair" and specific container phrases), so it sailed through to
        # the AI price check, got priced as if it were a real watch, and
        # was blocked only for being "Good Deal" instead of "Steal" - a
        # correct block, but for a misleading reason that made it look like
        # a real watch that just wasn't a good enough deal.
        result = m.score_listing(
            self._listing("Authentic Hamilton Watch Service Case Black Zip Around w Insert & Watch Parts"),
            gap_report=None,
        )
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("condition hard-fail keyword", result["reason"])

    def test_real_condition_hard_fails_still_caught(self):
        # The whole-word fix must not lose real catches - these should
        # still hard-fail same as before.
        for title in (
            "Vintage Watch For Parts Or Repair",
            "Seiko Chronograph Watch For Repair",
            "Vintage Movado Watch Movement Gold Dial Untested",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertEqual(result["verdict"], "PASS", title)
            self.assertIn("condition hard-fail keyword", result["reason"])

    def test_classic_product_line_does_not_false_positive_as_corporate_logo(self):
        # Live miss: "Bulova Classic Blue Men's Watch - 96B334" hard-failed
        # as "corporate logo keyword match" off bare "classic" in
        # CORPORATE_LOGO_KEYWORDS. Unlike the "stain"/"stainless" bug this
        # wasn't a substring-match issue - "classic" really is a standalone
        # word there - it's just too generic a keyword: "Classic" is a real
        # Bulova/Movado/Seiko product-line name, not a corporate-event logo
        # signal like "tournament" or "invitational". Removed from
        # CORPORATE_LOGO_KEYWORDS entirely.
        result = m.score_listing(self._listing("Bulova Classic Blue Men's Watch - 96B334"), gap_report=None)
        self.assertNotEqual(result["verdict"], "PASS")

    def test_real_corporate_logo_still_caught(self):
        result = m.score_listing(self._listing("Peter Millar Pebble Beach Golf Tournament Polo M"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("corporate logo", result["reason"])

    # ---- EMPTY-PACKAGING HARD FAIL (real miss: a "literal box" alerted) ----

    def test_packaging_only_listings_hard_fail(self):
        for title in (
            "Rolex Box Only No Watch",
            "Empty Box",
            "Just The Box",
            "Box And Dust Bag Only",
            "Dust Bag Only",
            "Packaging Only",
            "Authenticity Card Only",
            "Receipt Only",
            "No Item Included",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertEqual(result["verdict"], "PASS", title)
            self.assertIn("packaging", result["reason"])

    def test_bag_only_with_box_or_dust_wording_hard_fails(self):
        # "bag only" is packaging-only evidence only when box/dust wording
        # is also present ("box and bag only", "dust bag + bag only") -
        # bare "bag only" is a real handbag, not an empty accessory.
        result = m.score_listing(self._listing("Box And Bag Only No Watch"), gap_report=None)
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("packaging", result["reason"])

    def test_included_packaging_mention_is_not_blocked(self):
        # A genuine item that merely MENTIONS included packaging is a
        # POSITIVE signal ("comes with box and papers", "with dust bag"),
        # not packaging-only - these must all still reach REVIEW.
        for title in (
            "Goyard Card Holder With Original Box And Papers",
            "Goyard Card Holder Includes Original Box",
            "Goyard Card Holder With Dust Bag",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)
            self.assertNotIn("packaging", result.get("reason", ""))

    def test_button_down_shirts_hard_fail_except_kiton(self):
        # Real live miss: "Ermenegildo Zegna Button Down Shirt 16.5 42 Pink
        # Purple Plaid Regular Fit Cotton" alerted through a "zegna sweater"
        # search - eBay's own search does loose relevance matching, not
        # literal phrase matching, and is_relevant_marketplace_listing()
        # explicitly exempts eBay listings, so a real, correctly-branded
        # item of the wrong garment type sailed through. Explicit user
        # instruction: "no button downs at all. except kiton". Owner 11-08
        # widened it: work days are dress shirts, and mainline Zegna is wanted.
        for title in (
            "Brooks Brothers Button-Down Oxford Shirt",
            "Charvet Button Up Dress Shirt",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertEqual(result["verdict"], "PASS", title)
            self.assertIn("button-down", result["reason"])

    def test_kiton_button_down_shirt_is_not_blocked(self):
        for title in (
            "Kiton Napoli Button Down Dress Shirt 16.5 Cotton",
            "Ermenegildo Zegna Button Down Shirt 16.5 42 Pink Purple Plaid Regular Fit Cotton",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)
            self.assertNotIn("button-down", result.get("reason", ""), title)

    # ---- STRENGTHENED DAMAGE DETECTION (real miss: "heavily damaged" LV wallet) ----

    def test_heavily_damaged_terms_hard_fail(self):
        for title in (
            "Heavily Damaged LV Wallet",
            "Goyard Wallet As-Is Damage",
            "Torn Lining Goyard Card Holder",
            "Ripped Leather Wallet",
            "Cracked Leather Goyard Wallet",
            "Peeling Leather Wallet",
            "Water Damage Goyard Card Holder",
            "Mold On Leather Wallet",
            "Mildew Goyard Wallet",
            "Restoration Project Goyard Wallet",
            "Parts Only Goyard Wallet",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertEqual(result["verdict"], "PASS", title)
            self.assertIn("condition hard-fail keyword", result["reason"])

    def test_ambiguous_damage_terms_flag_but_do_not_block(self):
        # "smells" (could be "smells like new") and "heavily worn" (could be
        # desirable patina) are CONDITION_FLAG_KEYWORDS, not hard-fails -
        # they must surface as a flag without blocking the listing.
        for title in (
            "Goyard Wallet Heavily Worn",
            "Goyard Card Holder Smells Like Smoke",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)
            self.assertIn("condition keyword flagged", " ".join(result.get("flags") or []))

    def test_normal_wear_and_patina_are_not_blocked(self):
        # Honest wear descriptions must keep passing - "minor wear" and
        # "light patina" are normal secondhand condition language, not
        # "heavily damaged".
        for title in (
            "Goyard Card Holder Minor Wear",
            "Goyard Wallet Light Patina",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)

    # ---- COUNTERFEIT SIGNALS (real miss: a "fake goyard wallet" alerted) ----

    def test_replica_language_hard_fails(self):
        for title in (
            "Goyard Replica Card Holder",
            "Card Holder Inspired By Goyard",
            "Goyard Mirror Quality Wallet",
            "Goyard 1:1 Wallet",
            "Unauthenticated Goyard Card Holder",
            "Not Authentic Goyard Wallet",
            "No Guarantee Of Authenticity Goyard Wallet",
            "AAA Quality Goyard Wallet",
            "Faux Designer Goyard Wallet",
        ):
            result = m.score_listing(self._listing(title), gap_report=None)
            self.assertEqual(result["verdict"], "PASS", title)
            self.assertIn("counterfeit/replica", result["reason"])

    def test_honest_authenticity_hedging_is_not_blocked(self):
        # Honest hedging a real reseller uses - a judgment call for the
        # buyer, not a seller openly advertising a fake. These must still
        # reach REVIEW (not hard-fail as counterfeit).
        cases = (
            ("Goyard Card Holder Guaranteed Authentic", None),
            ("Goyard Card Holder Please Authenticate Yourself", None),
            ("Goyard Card Holder", "authenticity not verified by me but purchased from authorized retailer"),
        )
        for title, description in cases:
            result = m.score_listing(self._listing(title, description=description), gap_report=None)
            self.assertNotEqual(result["verdict"], "PASS", title)
            self.assertNotIn("counterfeit", result.get("reason", ""))

    def test_faux_leather_is_not_blocked_as_counterfeit(self):
        # "faux leather" is a legitimate material (synthetic), not a
        # counterfeit claim - only the "faux designer" phrase is blocked.
        self.assertFalse(m.COUNTERFEIT_SIGNALS.search("faux leather card holder"))


class FixedPriceListingAge(unittest.TestCase):
    NOW = datetime(2026, 9, 9, 2, 0, tzinfo=timezone.utc)

    def test_canonical_source_timestamp_is_platform_agnostic(self):
        created = (self.NOW - timedelta(days=2, hours=3)).isoformat()
        for platform in ("ebay", "grailed", "poshmark", "vinted"):
            with self.subTest(platform=platform):
                self.assertEqual(
                    m.fixed_price_listing_age_days(
                        {"platform": platform, "itemCreationDate": created},
                        now=self.NOW,
                    ),
                    2,
                )

    def test_scout_discovery_is_an_observed_age_not_a_facebook_post_date(self):
        observed = (self.NOW - timedelta(days=3, minutes=1)).isoformat()
        scout_listing = {
            "platform": "facebook",
            "_from_scout_queue": True,
            "_scout_discovered_at": observed,
        }

        self.assertEqual(
            m.fixed_price_listing_age_days(scout_listing, now=self.NOW),
            3,
        )
        self.assertIsNone(
            m.fixed_price_listing_age_days(
                {"platform": "facebook", "_scout_discovered_at": observed},
                now=self.NOW,
            )
        )

    def test_sources_without_a_real_timestamp_fail_open(self):
        for platform in ("ebay_scraped", "offerup", "facebook", "depop"):
            with self.subTest(platform=platform):
                self.assertIsNone(
                    m.fixed_price_listing_age_days(
                        {"platform": platform}, now=self.NOW
                    )
                )

    def test_every_auction_form_is_exempt_even_with_an_old_timestamp(self):
        old = (self.NOW - timedelta(days=100)).isoformat()
        listings = (
            {"platform": "shopgoodwill", "itemCreationDate": old},
            {
                "platform": "ebay",
                "buyingOptions": ["AUCTION"],
                "itemCreationDate": old,
            },
            {
                "platform": "ebay_scraped",
                "is_ending_soon_auction": True,
                "itemCreationDate": old,
            },
        )
        for listing in listings:
            with self.subTest(listing=listing):
                self.assertIsNone(
                    m.fixed_price_listing_age_days(listing, now=self.NOW)
                )

    def test_bad_or_future_source_timestamps_fail_open(self):
        for value in ("not-a-date", (self.NOW + timedelta(seconds=1)).isoformat()):
            with self.subTest(value=value):
                self.assertIsNone(
                    m.fixed_price_listing_age_days(
                        {"platform": "ebay", "itemCreationDate": value},
                        now=self.NOW,
                    )
                )

    def test_one_full_day_is_the_stale_boundary(self):
        with mock.patch.object(m, "STALE_FIXED_PRICE_LISTING_DAYS", 1):
            fresh = {
                "listing": {
                    "platform": "vinted",
                    "itemCreationDate": (
                        self.NOW - timedelta(hours=23, minutes=59)
                    ).isoformat(),
                }
            }
            stale = {
                "listing": {
                    "platform": "vinted",
                    "itemCreationDate": (
                        self.NOW - timedelta(days=1)
                    ).isoformat(),
                }
            }

            self.assertIsNone(
                m.stale_fixed_price_listing_age_days(fresh, now=self.NOW)
            )
            self.assertEqual(
                m.stale_fixed_price_listing_age_days(stale, now=self.NOW),
                1,
            )

    def test_pending_queue_age_covers_timestamp_less_sources(self):
        result = {"listing": {"platform": "offerup"}}
        with mock.patch.object(m, "STALE_FIXED_PRICE_LISTING_DAYS", 1):
            self.assertIsNone(
                m.stale_fixed_price_listing_age_days(
                    result, pending_minutes=1439, now=self.NOW
                )
            )
            self.assertEqual(
                m.stale_fixed_price_listing_age_days(
                    result, pending_minutes=1440, now=self.NOW
                ),
                1,
            )

    def test_real_sold_comps_exempt_source_and_observed_age_before_ai(self):
        result = {
            "listing": {
                "platform": "grailed",
                "itemCreationDate": (
                    self.NOW - timedelta(days=100)
                ).isoformat(),
                "sold_comp_median": 200,
                "sold_comp_count": 8,
            }
        }

        self.assertIsNone(
            m.stale_fixed_price_listing_age_days(
                result, pending_minutes=200000, now=self.NOW
            )
        )


class StealQualityGate(unittest.TestCase):
    def _aged_zegna_result(self, age_days=45):
        created = datetime.now(timezone.utc) - timedelta(days=age_days)
        return {
            "deal_rating": "Steal",
            "discount_pct": 71,
            "price_confidence": "medium",
            "liquidity": "slow",
            "brand_tier": "grab_on_sight",
            "search_query": "zegna quarter zip",
            "listing": {
                "title": (
                    "Ermenegildo Zegna Sweater Quarter Zip Wool Mens XL Black "
                    "Made in Italy Luxury"
                ),
                "buyingOptions": ["FIXED_PRICE"],
                "itemCreationDate": created.isoformat().replace("+00:00", "Z"),
            },
        }

    def test_exact_old_slow_zegna_ai_only_steal_is_blocked(self):
        # Independent defense for the second half of the real complaint:
        # even if a future model bypasses the valuation calibration and again
        # says $250/Steal, 45 days of market exposure contradicts the urgency.
        reason = m.is_blocked_by_steal_quality_gate(
            self._aged_zegna_result(), category="knitwear"
        )
        self.assertIsNotNone(reason)
        self.assertIn("stale fixed-price listing", reason)
        self.assertIn("45 days", reason)

    def test_structured_condition_is_a_final_pre_alert_backstop(self):
        # Even a fully AI-vetted apparent steal cannot override eBay's own
        # explicit statement that the item is nonfunctional.
        result = {
            "deal_rating": "Steal",
            "discount_pct": 75,
            "price_confidence": "high",
            "liquidity": "fast",
            "brand_tier": "grab_on_sight",
            "search_query": "hamilton watch",
            "listing": {
                "title": "Hamilton Masterpiece 1892 to 1992 Centennial watch",
                "condition": "For parts or not working",
                "conditionId": "7000",
            },
        }

        reason = m.is_blocked_by_steal_quality_gate(result, category="watches")

        self.assertIn("eBay structured condition hard-fail", reason)
        self.assertIn("conditionId='7000'", reason)

    def test_fresh_listing_does_not_get_the_stale_market_block(self):
        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(
                self._aged_zegna_result(age_days=0.5), category="knitwear"
            )
        )

    def test_stale_slow_ai_only_great_deal_is_also_blocked(self):
        result = self._aged_zegna_result(age_days=2)
        result["deal_rating"] = "Great Deal"

        reason = m.is_blocked_by_steal_quality_gate(result, category="other")

        self.assertIn("stale fixed-price listing", reason)
        self.assertIn("Great Deal", reason)

    def test_stale_backstop_is_category_agnostic(self):
        categories = (
            "golf-equipment",
            "poker-chips",
            "watches",
            "knitwear",
            "tailoring",
            "footwear",
            "neckwear",
            "leather-goods",
            "outerwear",
            "school-gear",
            "other",
        )
        for category in categories:
            with self.subTest(category=category):
                reason = m.is_blocked_by_steal_quality_gate(
                    self._aged_zegna_result(age_days=2), category=category
                )
                self.assertIn("stale fixed-price listing", reason)

    def test_fast_liquidity_remains_the_stale_backstop_exception(self):
        result = self._aged_zegna_result(age_days=45)
        result["liquidity"] = "fast"

        self.assertIsNone(
            m.is_blocked_by_steal_quality_gate(result, category="other")
        )

    def test_real_sold_comps_override_listing_age_contradiction(self):
        result = self._aged_zegna_result()
        result["has_sold_comps"] = True
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

    def test_auction_and_unusable_age_fail_open(self):
        result = self._aged_zegna_result()
        result["listing"]["buyingOptions"] = ["AUCTION"]
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

        # Cached telemetry must not bypass the helper's auction exemption.
        result["listing_age_days"] = 45
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

        result = self._aged_zegna_result()
        result["listing"]["itemCreationDate"] = "not-a-date"
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

    def test_narrow_category_grab_on_sight_searches_never_blind_trust(self):
        # Root issue this mechanism exists for: "montblanc pen"
        # (grab_on_sight tier) fired alerts for an umbrella, perfume, an
        # empty leather gift box, a cosmetic bag, a sunglasses case, and
        # even AFTER adding a real exclusion list, STILL let through
        # "Montblanc red pen ink refills new" - Montblanc spans too many
        # product lines for a hand-curated exclusion list to ever fully
        # keep up with. Removed entirely afterward per explicit user
        # instruction ("i do NOT need a pen...dont waste ur time and
        # resources on those"), but the underlying mechanism (require a
        # real AI check for brand-new/narrow searches, same as a non-
        # grab_on_sight brand needs everywhere else) still protects the
        # remaining searches in this tuple - exercised here via
        # "smythson cardholder", a real live entry with no exclusion
        # terms attached.
        result = {"deal_rating": None, "brand_tier": "grab_on_sight", "search_query": "smythson cardholder"}
        reason = m.is_blocked_by_steal_quality_gate(result, category="other")
        self.assertIsNotNone(reason)
        self.assertIn("narrow-category bar", reason)
        # But once the AI DID actually check it and it clears the normal
        # bar, it must alert same as anything else.
        result["deal_rating"] = "Steal"
        result["discount_pct"] = 75
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_narrow_category_bar_survives_real_exclusion_terms_in_query(self):
        # search_query carries the RAW config query, "-exclusion" terms
        # and all (e.g. a real search might read "foo bar -baz -qux") -
        # the membership check must strip those first or it can never
        # match. Uses turnbull asser shirt's real shape as a stand-in
        # since it (like montblanc pen used to) has no exclusions of its
        # own today - constructing one here to guard against a future
        # search in this tuple gaining exclusions and silently breaking
        # this check the same way it broke on montblanc pen.
        result = {
            "deal_rating": None, "brand_tier": "grab_on_sight",
            "search_query": "turnbull asser shirt -logo -damaged",
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="other")
        self.assertIsNotNone(reason)
        self.assertIn("narrow-category bar", reason)

    def test_other_grab_on_sight_brands_still_blind_trust_normally(self):
        # This must be scoped ONLY to the specific narrow-category
        # searches, not grab_on_sight brands in general - e.g. Alden
        # (shoes-only, long track record) should be unaffected.
        result = {"deal_rating": None, "brand_tier": "grab_on_sight", "search_query": "alden shoes"}
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_watches_never_blind_trust(self):
        # No deal_rating at all (AI budget didn't reach it) must ALWAYS
        # block a watch, even on a grab_on_sight brand - counterfeit risk,
        # not a price question.
        result = {"deal_rating": None, "brand_tier": "grab_on_sight"}
        reason = m.is_blocked_by_steal_quality_gate(result, category="watches")
        self.assertIsNotNone(reason)
        self.assertIn("never blind-trust", reason)

    def test_watch_ai_abstention_is_not_mislabeled_as_budget_starvation(self):
        # Nine live watch rows contained fields written only after a real AI
        # response, but deal_rating stayed None because price was unusable.
        # They must remain retryable while recording AI_NO_PRICE, not NO_AI.
        result = {
            "deal_rating": None,
            "brand_tier": "grab_on_sight",
            "watch_brand_mismatch": False,
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="watches")
        self.assertIn("no AI price", reason)
        self.assertIn("AI check returned no usable resale value", reason)
        self.assertEqual(
            m.disposition_code_for({"verdict": "PASS", "reason": reason}),
            "AI_NO_PRICE",
        )

        # If that completed check positively found a brand mismatch, price
        # abstention cannot turn the permanent evidence into a retry.
        result["watch_brand_mismatch"] = True
        reason = m.is_blocked_by_steal_quality_gate(result, category="watches")
        self.assertIn("AI-confirmed brand/model mismatch", reason)
        self.assertNotIn("no AI price", reason)

    def test_watches_require_steal_or_great_deal(self):
        result = {"deal_rating": "Good Deal", "discount_pct": 35, "brand_tier": "grab_on_sight"}
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="watches"))
        result["deal_rating"] = "Great Deal"
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="watches"))

    def test_watch_brand_mismatch_blocks_even_with_a_great_deal_rating(self):
        # Real live miss: a genuine Oris was listed with its own eBay
        # item-specifics metadata mislabeled as "Seiko". A real AI check
        # confirmed the mismatch - must block regardless of how good the
        # price otherwise looks, and permanently (not retry-eligible).
        result = {
            "deal_rating": "Steal", "discount_pct": 80, "brand_tier": "grab_on_sight",
            "watch_brand_mismatch": True,
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="watches")
        self.assertIsNotNone(reason)
        self.assertNotIn("no AI price", reason)

    def test_watch_without_brand_mismatch_unaffected(self):
        result = {
            "deal_rating": "Steal", "discount_pct": 80, "brand_tier": "grab_on_sight",
            "watch_brand_mismatch": False,
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="watches"))

    def test_counterfeit_suspected_blocks_regardless_of_category_or_price(self):
        # Real live miss: "Card Holder Wallets Designer" - 4 Goyard card
        # holders shown in one photo at $40 - alerted as an 89%-off "Steal"
        # because the sold-comps override replaced the AI's own skeptical
        # $25 estimate with a $375 median sourced from GENUINE single card
        # holders. The vision model's own free-text summary already said
        # "Appears to be replica/counterfeit items given the low listing
        # price ($40) and presentation" but nothing structured read it.
        # Must block regardless of category and regardless of how good the
        # (comps-inflated) price looks, and permanently - a re-check next
        # run won't un-see a counterfeit.
        for category in ("other", "watches", "golf-equipment"):
            result = {
                "deal_rating": "Steal", "discount_pct": 89, "brand_tier": "grab_on_sight",
                "counterfeit_suspected": True,
                "counterfeit_reason": "4 identical card holders shown together, generic packaging",
            }
            reason = m.is_blocked_by_steal_quality_gate(result, category=category)
            self.assertIsNotNone(reason, category)
            self.assertIn("counterfeit", reason)
            self.assertNotIn("no AI price", reason)

    def test_counterfeit_not_suspected_unaffected(self):
        result = {
            "deal_rating": "Steal", "discount_pct": 80, "brand_tier": "grab_on_sight",
            "counterfeit_suspected": False,
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_suit_bar_retail_discount_path_requires_recognized_brand(self):
        # Live bug: 5 "Hunter Haig" suits (brand_tier None - totally
        # unrecognized, an eBay fuzzy-match on the "huntsman suit" query,
        # not the searched-for brand) all cleared the suit bar on the
        # retail-discount path despite Marginal/Fair resale ratings - the
        # AI's own retail guess for this unknown brand was self-
        # inconsistent ($250-600 for the same style of vintage suit).
        # Real fields from one: $58.82 landed, $250 "retail", Marginal.
        result = {
            "deal_rating": "Marginal", "discount_pct": -47, "price_confidence": "medium",
            "brand_tier": None, "search_query": "huntsman suit -hunter",
            "estimated_retail_price": 250.0, "price": 58.82,
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="tailoring")
        self.assertIsNotNone(reason)
        self.assertIn("suit bar", reason)
        # A brand the AI actually has pricing knowledge of (the Zegna case
        # the retail-discount path was built for) must still clear it.
        # discount_pct raised to 0 (break-even vs resale) to match the real
        # Zegna fixture this path exists for - $200 ask / $200 resale /
        # $2500 retail. The original -47 here is now correctly blocked by
        # the newer "don't pay MORE than resale" rule, so it can't double
        # as the passing case anymore; that rule has its own test below.
        result["brand_tier"] = "standard"
        result["discount_pct"] = 0
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="tailoring"))

    def test_suit_retail_path_rejects_paying_more_than_resale(self):
        # Real user report after the suit caps were raised to $200: a flood
        # of alerts like "$212 landed vs $130 resale" (-63%) and "$175 vs
        # $75" (-134%), all rated Marginal, all correctly identified as bad
        # by the AI, all alerted anyway. Luxury suit RETAIL is always
        # $1200-2500 while the used market is $75-300, so "70% off retail"
        # was trivially true for anything in range - a rubber stamp.
        result = {
            "deal_rating": "Marginal", "discount_pct": -63, "price_confidence": "medium",
            "brand_tier": "grab_on_sight", "search_query": "brooks brothers golden fleece suit",
            "estimated_retail_price": 1500.0, "price": 212.0,
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="tailoring")
        self.assertIsNotNone(reason)
        self.assertIn("suit bar", reason)
        # Break-even or better against resale still clears (the Zegna case).
        result["discount_pct"] = 0
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="tailoring"))

    def test_no_ai_candidate_is_never_permanently_discarded(self):
        # THE contract that makes the pre-AI skip safe. PASS 3 calls this
        # gate BEFORE spending an AI call and permanently mark_seen()s
        # anything whose reason lacks the "no AI price" retry marker. So
        # any bar that rejects purely because deal_rating is None (= "not
        # checked yet", the normal pre-AI state) silently throws the
        # candidate away before it is ever evaluated.
        #
        # Real bug this pins, caught by an independent audit and confirmed
        # live: the loro piana/cucinelli and knitwear bars both did
        # `if deal_rating != "Steal": return "...below Steal"`, which fires
        # on None - so every Loro Piana, Brunello Cucinelli and knitwear
        # candidate was discarded before its first AI check and those
        # searches could never alert at all.
        #
        # Exhaustive on purpose: a targeted test would only have covered
        # the bars someone thought to check.
        import itertools
        categories = ["other", "knitwear", "watches", "tailoring", "school-gear", "outerwear", "shoes"]
        tiers = ["grab_on_sight", "standard", None]
        queries = [
            "loro piana cashmere sweater", "brunello cucinelli jacket", "johnstons elgin cashmere",
            "canali suit", "omega watch", "peter millar gamecocks polo",
            "peter millar crown crafted polo", "smythson cardholder", "alden shoes", "zegna sweater",
        ]
        for category, tier, query in itertools.product(categories, tiers, queries):
            result = {
                "deal_rating": None, "brand_tier": tier, "price": 100.0, "search_query": query,
                "listing": {"title": "Test Item L"}, "peter_millar_back_crown_visible": None,
            }
            reason = m.is_blocked_by_steal_quality_gate(result, category=category)
            if reason is None or "no AI price" in reason:
                continue
            # The legitimate exceptions: a permanent block an AI check
            # could never resolve, because it doesn't depend on price at
            # all. brand_tier is fixed before the AI ever runs, and so is
            # whether the listing's own title names the brand that was
            # searched for (the generic "Test Item L" fixture here never
            # names loro piana/cucinelli, so that query legitimately hits
            # the title-mismatch bar added after a real live miss).
            self.assertTrue(
                "brand not grab_on_sight-tier" in reason
                or "title names neither brand" in reason
                or "school-gear bar" in reason,
                f"{category}/{tier}/{query} is permanently discarded before any AI check: {reason}",
            )

    def test_permanent_blocks_are_distinguishable_from_needs_ai(self):
        # PASS 3 relies on this split twice: it skips spending a scarce AI
        # call on anything permanently blocked, and _ai_check_priority uses
        # it to rank candidates that are one check away from alerting. Any
        # block an AI check could resolve MUST carry the shared "no AI
        # price" retry marker; anything else must not.
        needs_ai = {
            "deal_rating": None, "brand_tier": "grab_on_sight", "price": 200.0,
            "search_query": "omega watch", "listing": {"title": "Omega Seamaster"},
        }
        reason = m.is_blocked_by_steal_quality_gate(needs_ai, category="watches")
        self.assertIn("no AI price", reason)
        permanent = {
            "deal_rating": None, "brand_tier": "standard", "price": 40.0,
            "search_query": "zegna sweater", "listing": {"title": "Zegna Sweater L"},
        }
        reason = m.is_blocked_by_steal_quality_gate(permanent, category="knitwear")
        self.assertIsNotNone(reason)
        self.assertNotIn("no AI price", reason)

    def test_suit_blind_trust_has_a_price_ceiling(self):
        # 10 of 15 alerts in one real flood had deal_rating None - zero
        # price evidence, alerted purely on grab_on_sight brand tier, at
        # $126-$206 each. Blind-trusting a cheap suit is a reasonable bet;
        # blind-trusting a $200 one is paying for brand recognition alone.
        # User's stated comfort zone: "rather purchase suits for like
        # $80-150 tops...i just dont wanna filter out steal of lifetimes."
        base = {
            "deal_rating": None, "brand_tier": "grab_on_sight",
            "search_query": "hickey freeman suit", "listing": {"title": "Hickey Freeman Suit 42R"},
        }
        over = dict(base, price=206.0)
        reason = m.is_blocked_by_steal_quality_gate(over, category="tailoring")
        self.assertIsNotNone(reason)
        # Retry-eligible so it keeps competing for an AI slot on later runs.
        self.assertIn("no AI price", reason)
        # Inside the comfort zone, brand tier alone is still enough.
        under = dict(base, price=126.0)
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(under, category="tailoring"))

    def test_suit_bar_resale_path_unaffected_by_brand_recognition(self):
        # The retail-discount path is only ONE of two ways to clear the
        # bar - a genuinely good resale-based deal_rating must still pass
        # regardless of brand_tier, unrecognized brand included - as long
        # as the listing's own title actually names the brand searched for.
        result = {
            "deal_rating": "Good Deal", "discount_pct": 40, "price_confidence": "medium",
            "brand_tier": None, "search_query": "huntsman suit -hunter",
            "listing": {"title": "Huntsman Savile Row Suit 42R"},
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="tailoring"))

    def test_suit_bar_blocks_title_brand_mismatch_from_search(self):
        # Real live miss: "Jones New York...Black Pinstripe Cashmere Wool
        # Suit" ($14.99) cleared the resale path via eBay's own loose
        # search matching on a real target-brand query - discount math off
        # a near-zero price trivially clears 30%+ for ANY suit, brand
        # irrelevant, once nothing checks that the searched brand and the
        # actual listing agree.
        result = {
            "deal_rating": "Good Deal", "discount_pct": 60, "price_confidence": "medium",
            "brand_tier": None, "search_query": "gieves & hawkes suit",
            "listing": {"title": "Jones New York Black Pinstripe Suit 42R"},
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="tailoring")
        self.assertIsNotNone(reason)

    def test_knitwear_requires_grab_on_sight_and_steal(self):
        result = {"deal_rating": "Steal", "discount_pct": 75, "brand_tier": "standard"}
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))
        result["brand_tier"] = "grab_on_sight"
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

    def test_crown_crafted_bar_applies_to_quarter_zips_not_the_stricter_knitwear_bar(self):
        # Real gap: "peter millar crown crafted quarter zip" (added per
        # explicit user instruction - "$20 for a crown crafted polo and
        # $25 for a crown crafted quarter zip are a great deal...even just
        # a good deal, doesn't have to be crazy") classifies as "knitwear"
        # (quarter-zip triggers that classifier), and the knitwear check
        # used to run BEFORE the crown-crafted carve-out - so a standard-
        # tier, Good-Deal-rated crown crafted quarter zip would have been
        # silently caught by knitwear's much stricter grab_on_sight+Steal-
        # only bar instead. Same ordering bug already fixed once for the
        # gamecocks bar.
        result = {
            "deal_rating": "Good Deal", "discount_pct": 40, "price_confidence": "medium",
            "brand_tier": "standard", "search_query": "peter millar crown crafted quarter zip",
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))
        # Marginal/Fair still correctly blocked - the bar is looser, not gone.
        result["deal_rating"] = "Marginal"
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

    def _gamecocks_result(self, title, **kwargs):
        # peter_millar_back_crown_visible defaults to True so these tests
        # exercise the GAMECOCKS bar specifically, isolated from the newer,
        # stricter back-crown requirement (see PeterMillarBackCrownRequired) -
        # every Peter Millar title now needs the crown confirmed first,
        # regardless of which more specific bar it would otherwise hit.
        result = {
            "listing": {"title": title},
            "search_query": "peter millar gamecocks quarter zip",
            "peter_millar_back_crown_visible": True,
        }
        result.update(kwargs)
        return result

    def test_gamecocks_bar_requires_ai_check_to_have_run(self):
        # Live miss: a generic Peter Millar plaid shirt (no Gamecocks
        # branding at all) alerted with NO AI check having run - the
        # original "doesn't require an AI check" design meant nothing ever
        # looked at its photos for a corporate logo, which is exactly what
        # the user then reported ("bad peter millar alerts...with logos").
        # Must now fall back to the same "no AI price estimate and brand
        # not grab_on_sight-tier" rule every other scoped bar uses.
        result = self._gamecocks_result("Peter Millar Gamecocks Quarter Zip", deal_rating=None, brand_tier="standard")
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))
        result["brand_tier"] = "grab_on_sight"
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="knitwear"))

    def test_gamecocks_bar_requires_at_least_good_deal(self):
        result = self._gamecocks_result(
            "Peter Millar Gamecocks Polo", deal_rating="Fair", discount_pct=15, brand_tier="standard"
        )
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="other"))
        result["deal_rating"] = "Good Deal"
        result["discount_pct"] = 35
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_gamecocks_bar_is_scoped_to_peter_millar_not_all_usc(self):
        # Explicit correction: "the above is for PETER MILLAR USC, not just
        # all usc" - a bare "gamecocks" search (no "peter millar") must not
        # get the loose bar.
        result = self._gamecocks_result("Gamecocks Polo", deal_rating=None, brand_tier="standard")
        result["search_query"] = "gamecocks polo"
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_gamecocks_bar_does_not_apply_to_off_target_matches(self):
        # Live miss: "peter millar gamecocks jacket" alerted a Stanford
        # quarter-zip and generic plaid PM shirts with zero South Carolina
        # connection - is_relevant_marketplace_listing() only requires ONE
        # non-stopword query token in the title (satisfied by "peter"/
        # "millar" alone), so the saved search's query string matching
        # "gamecocks" isn't enough on its own. The listing's own title must
        # say "gamecocks" - anything else falls through to normal
        # (stricter) treatment instead of the loose bar. Deliberately does
        # NOT include "south carolina" - explicit user correction, that
        # phrase alone hits golf courses and plenty of other things with
        # no connection to the team ("Peter Millar South Carolina Country
        # Club Polo" would otherwise wrongly qualify).
        for title in (
            "Peter Millar Quarter Zip Stanford Men's L",
            "Peter Millar Shirt Plaid Check Button Down",
            "Peter Millar South Carolina Country Club Polo",
        ):
            result = self._gamecocks_result(title, deal_rating=None, brand_tier="standard")
            reason = m.is_blocked_by_steal_quality_gate(result, category="knitwear")
            self.assertIsNotNone(reason)
            self.assertNotIn("gamecocks bar", reason, f"{title!r} must not get the loose gamecocks bar")

    def test_school_gear_permanently_rejects_off_target_gamecocks_search_results(self):
        # All 29 live school rows lacked Gamecocks in the title; seven generic
        # Peter Millar results nevertheless consumed AI calls. School routing
        # must reject those misses before either the crown or AI retry path.
        for title in (
            "Peter Millar Perth Performance Quarter Zip Men's XL",
            "Peter Millar Crown Sport Pullover Men's L",
            "Peter Millar Stanford Quarter Zip Men's XL",
        ):
            with self.subTest(title=title):
                result = self._gamecocks_result(
                    title, deal_rating=None, brand_tier="grab_on_sight",
                )
                reason = m.is_blocked_by_steal_quality_gate(
                    result, category="school-gear",
                )
                self.assertIn("school-gear bar", reason)
                self.assertNotIn("no AI price", reason)

                other_reason = m.is_blocked_by_steal_quality_gate(
                    result, category="knitwear",
                )
                self.assertFalse(
                    other_reason and "school-gear bar" in other_reason,
                )

        on_target = self._gamecocks_result(
            "Peter Millar Gamecocks Quarter Zip Men's XL",
            deal_rating="Good Deal",
            discount_pct=35,
            price=40,
            brand_tier="standard",
        )
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            on_target, category="school-gear",
        ))

    def test_gamecocks_bar_requires_peter_millar_in_the_title_too(self):
        # Real gap: this bar enforced "peter millar" at the SEARCH-QUERY
        # level only, and "gamecocks" at the listing-title level - never
        # required the TITLE to actually say "peter millar". Same class of
        # miss as the suit/loro-piana/watch title-mismatch fixes. "Millar
        # Gamecocks Golf Polo" - the unrelated "Millar" golf-knitwear
        # brand - would pass relevance on "millar" alone and this bar on
        # "gamecocks" alone, getting the Peter Millar collegiate line's
        # loosened bar for a different brand entirely.
        result = self._gamecocks_result("Millar Gamecocks Golf Polo", deal_rating=None, brand_tier="standard")
        reason = m.is_blocked_by_steal_quality_gate(result, category="knitwear")
        self.assertIsNotNone(reason)
        self.assertNotIn("gamecocks bar", reason)

    def test_loro_piana_cucinelli_bar_requires_steal_tier(self):
        # Live miss: a $200 Brunello Cucinelli jacket alerted as a
        # well-evidenced 59% "Great Deal" (real Grailed sold comps) - not
        # what "still has to be a steal" meant. Scoped to these two
        # brands' searches specifically, not the whole knitwear category -
        # "brunello cucinelli jacket" doesn't trigger the knitwear
        # classifier at all.
        result = {
            "deal_rating": "Great Deal", "discount_pct": 59, "price_confidence": "high",
            "search_query": "brunello cucinelli jacket",
            "listing": {"title": "Brunello Cucinelli Cashmere Jacket 52"},
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="other")
        self.assertIsNotNone(reason)
        self.assertIn("below Steal", reason)
        result["deal_rating"] = "Steal"
        result["discount_pct"] = 72
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))
        result2 = {
            "deal_rating": "Steal", "discount_pct": 75, "price_confidence": "high",
            "search_query": "loro piana suit",
            "listing": {"title": "Loro Piana Wool Suit 42R"},
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result2, category="other"))

    def test_loro_piana_cucinelli_bar_blocks_title_brand_mismatch_from_search(self):
        # Same gap class as the suit bar's title-mismatch fix: a real Jones
        # New York suit cleared the suit bar via eBay's loose search
        # matching on a real target-brand query. This bar had the identical
        # hole - only the SEARCH query was ever checked, never the listing's
        # own title.
        result = {
            "deal_rating": "Steal", "discount_pct": 80, "price_confidence": "high",
            "search_query": "loro piana sweater",
            "listing": {"title": "Random Unbranded Cashmere Sweater L"},
        }
        reason = m.is_blocked_by_steal_quality_gate(result, category="other")
        self.assertIsNotNone(reason)
        self.assertNotIn("no AI price", reason)

    def test_outerwear_jacket_search_requires_an_outerwear_item_title(self):
        # Both delivered outerwear rows in the live snapshot were off-target
        # fuzzy matches and neither title claimed to be a jacket or coat.
        cases = (
            (
                "brunello cucinelli jacket",
                "Brunello Cucinelli white cotton long sleeve top L",
            ),
            (
                "loro piana jacket",
                "Brooks Brother made by Loro Piana",
            ),
        )
        for query, title in cases:
            with self.subTest(title=title):
                result = {
                    "deal_rating": "Steal",
                    "discount_pct": 75,
                    "price_confidence": "high",
                    "search_query": query,
                    "listing": {"title": title},
                }
                reason = m.is_blocked_by_steal_quality_gate(
                    result, category="outerwear",
                )
                self.assertIn("outerwear bar", reason)
                self.assertNotIn("no AI price", reason)

                self.assertIsNone(m.is_blocked_by_steal_quality_gate(
                    result, category="other",
                ))

        valid = {
            "deal_rating": "Steal",
            "discount_pct": 75,
            "price_confidence": "high",
            "search_query": "brunello cucinelli jacket",
            "listing": {"title": "Brunello Cucinelli Cashmere Jacket 52"},
        }
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            valid, category="outerwear",
        ))

    def test_default_category_no_ai_data_blind_trusts_grab_on_sight_only(self):
        result = {"deal_rating": None, "brand_tier": "grab_on_sight"}
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))
        result["brand_tier"] = "standard"
        self.assertIsNotNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_all_never_got_ai_check_reasons_share_the_no_ai_price_substring(self):
        # run() decides whether to mark_seen() a gate-blocked candidate by
        # checking "no AI price" in gate_reason - a candidate the AI never
        # actually evaluated (GEMINI_CALL_LIMIT exhausted) must be left
        # unseen so it gets a real shot on a later run, vs. one the AI DID
        # evaluate and reject, which should never be reconsidered. Live
        # miss: Vinted alone surfaces 5,000-6,500 listings/run against an
        # 8-call AI budget, so most "watches" candidates were hitting
        # exactly this path and then getting permanently thrown away
        # before ever being evaluated once - user report: "vinted watches
        # ... sell almost instantly before I could even do any research."
        # This test locks in the substring every "never evaluated" reason
        # must contain, across all 4 gate variants, so a future wording
        # change can't silently break that dispatch.
        never_evaluated = {
            "watches": {"deal_rating": None, "brand_tier": "standard"},
            "suit": {"deal_rating": None, "brand_tier": "standard"},
            "other": {"deal_rating": None, "brand_tier": "standard"},
        }
        for category, result in never_evaluated.items():
            reason = m.is_blocked_by_steal_quality_gate(result, category=category)
            self.assertIn("no AI price", reason, f"category={category}")
        crown_crafted_result = {"deal_rating": None, "brand_tier": "standard", "search_query": "peter millar crown crafted polo"}
        reason = m.is_blocked_by_steal_quality_gate(crown_crafted_result, category="other")
        self.assertIn("no AI price", reason)

    def test_ai_evaluated_rejections_do_not_share_the_no_ai_price_substring(self):
        # The flip side of the above - an AI-evaluated-and-rejected
        # candidate must NOT match "no AI price", or run() would wrongly
        # leave it unseen and re-attempt it forever.
        evaluated_reject = {"deal_rating": "Good Deal", "discount_pct": 35, "brand_tier": "grab_on_sight"}
        reason = m.is_blocked_by_steal_quality_gate(evaluated_reject, category="watches")
        self.assertNotIn("no AI price", reason)


class SellerFeedbackWatchGate(unittest.TestCase):
    """Real motivating case: a "Rolex Two-Tone Datejust" alerted at $208
    against the AI's own $7,500 retail estimate - a genuine Rolex never
    sells that cheap, and an established, high-feedback seller is far less
    likely to be running a counterfeit-listing scam than a brand-new/
    low-feedback account. This gate adds seller feedbackScore/
    feedbackPercentage as a trust signal ON TOP of the existing watches bar
    (which already requires a real AI check + Steal/Great Deal). It only
    ever fires on eBay listings that actually carry the fields - the
    motivating example itself was on Poshmark, which has no public
    seller-feedback field, so non-eBay listings (both fields None) must
    never be blocked here."""

    def _steal_watch(self, **kwargs):
        result = {
            "deal_rating": "Steal", "discount_pct": 75, "price_confidence": "high",
        }
        result.update(kwargs)
        return result

    def test_steal_watch_with_low_feedback_score_is_blocked(self):
        reason = m.is_blocked_by_steal_quality_gate(
            self._steal_watch(seller_feedback_score=5, seller_feedback_percentage=90.0),
            category="watches",
        )
        self.assertIsNotNone(reason)
        self.assertIn("watches bar", reason)
        self.assertNotIn("no AI price", reason)  # permanent reject, not retry-eligible

    def test_steal_watch_with_high_feedback_score_allowed(self):
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            self._steal_watch(seller_feedback_score=500, seller_feedback_percentage=99.5),
            category="watches",
        ))

    def test_high_percentage_or_high_score_alone_satisfies_the_bar(self):
        # The bar is "score >= 50 OR percentage >= 95.0" - either signal
        # on its own must rescue a watch the other would otherwise block.
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            self._steal_watch(seller_feedback_score=5, seller_feedback_percentage=99.8),
            category="watches",
        ))
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            self._steal_watch(seller_feedback_score=80, seller_feedback_percentage=90.0),
            category="watches",
        ))

    def test_absent_feedback_fields_do_not_block(self):
        # Non-eBay platform (Poshmark/Vinted/Grailed/ShopGoodwill) or an
        # eBay response that omitted seller feedback - both fields None, so
        # there's no signal to check against and the watch must clear the
        # existing watches bar unchanged.
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(
            self._steal_watch(), category="watches",
        ))

    def test_non_watch_categories_unaffected_regardless_of_feedback(self):
        # The gate is watches-only - a low-feedback seller on any other
        # category must still clear that category's normal bar, not be
        # newly blocked on feedback. brand_tier=grab_on_sight keeps the
        # knitwear case on its normal pass path so only the feedback signal
        # (which must be ignored) is being exercised here.
        for category in ("other", "tailoring", "knitwear", "golf"):
            self.assertIsNone(m.is_blocked_by_steal_quality_gate(
                self._steal_watch(
                    brand_tier="grab_on_sight",
                    seller_feedback_score=3, seller_feedback_percentage=80.0,
                ),
                category=category,
            ), category)


class MarketSaturationGate(unittest.TestCase):
    """Real live miss: "TRAFALGAR HANDMADE BLACK GLOVE LEATHER BELT" ($9.99)
    alerted as a 52% "Great Deal" against a $22 AI resale guess with zero
    real sold-comp backing - search_total_listings was 977 for that exact
    query, meaning ~1,000 near-identical belts were already live on eBay.
    User's own words: "trafalgar has like a billion items for like $15 on
    ebay, not special.\""""

    def _result(self, **kwargs):
        result = {
            "deal_rating": "Great Deal", "discount_pct": 52, "price_confidence": "medium",
            "brand_tier": "standard", "liquidity": "medium", "search_total_listings": 977,
            "flags": ["fabric not stated", "AI fabric tag: Leather (high confidence)"],
        }
        result.update(kwargs)
        return result

    def test_oversaturated_market_with_no_real_comps_blocks(self):
        reason = m.is_blocked_by_steal_quality_gate(self._result(), category="other")
        self.assertIsNotNone(reason)
        self.assertIn("oversaturated market", reason)

    def test_real_sold_comps_bypass_the_saturation_check(self):
        # Comps already reflect real completed sales in this same
        # saturated market - the AI-guess-specific risk doesn't apply.
        result = self._result(flags=["Grailed sold comps: median $25 across 8 recent sales"])
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_steal_tier_survives_saturation(self):
        # A genuine Steal is a big enough apparent gap to survive scrutiny
        # even in a saturated market - only "Great Deal" is the borderline
        # case this guards.
        result = self._result(deal_rating="Steal")
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_low_listing_count_unaffected(self):
        result = self._result(search_total_listings=50)
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_missing_listing_count_does_not_block(self):
        result = self._result(search_total_listings=None)
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))


class PeterMillarBackCrownRequired(unittest.TestCase):
    """Explicit, standing user instruction: "every incoming Peter Millar
    top (polo, quarter-zip, mid-layer) must feature the raised/metallic or
    silicone back crown below the rear collar. No back crown = automatic
    PASS...regardless of price or fabric...in general i need crowns in
    them all rn anyways." Runs before every other Peter Millar-specific
    bar - a stricter, universal precondition on top of them, not an
    alternate looser path."""

    def _pm_result(self, title="Peter Millar Green Polo L", **kwargs):
        result = {"listing": {"title": title}}
        result.update(kwargs)
        return result

    def test_no_ai_check_yet_blocks_and_is_retry_eligible(self):
        result = self._pm_result(deal_rating=None, brand_tier="grab_on_sight")
        reason = m.is_blocked_by_steal_quality_gate(result, category="other")
        self.assertIsNotNone(reason)
        self.assertIn("no AI price", reason)  # retry-eligible substring

    def test_crown_confirmed_present_clears_it(self):
        result = self._pm_result(
            deal_rating="Great Deal", discount_pct=50, brand_tier="grab_on_sight",
            peter_millar_back_crown_visible=True,
        )
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_priced_piece_without_a_crown_is_no_longer_blocked(self):
        # Owner 11-17: "not all need a crown but crown is better".
        for crown in (False, None):
            result = self._pm_result(
                deal_rating="Great Deal", discount_pct=50, brand_tier="grab_on_sight",
                peter_millar_back_crown_visible=crown,
            )
            self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_non_peter_millar_item_unaffected(self):
        result = self._pm_result(
            title="Ralph Lauren Polo L", deal_rating="Great Deal", discount_pct=50, brand_tier="grab_on_sight",
        )
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_non_top_garment_skips_the_crown_gate_entirely(self):
        # Real live bug: this used to key off "peter millar" appearing
        # ANYWHERE in the title, but the AI prompt only ever evaluates
        # crown visibility for a polo/quarter-zip/mid-layer - a jacket
        # always gets peter_millar_back_crown_visible=null (not applicable,
        # not "missing"), so the enabled "peter millar gamecocks jacket"
        # search could never alert on anything at all. Must fall through to
        # the gamecocks bar instead of being blocked here.
        result = self._pm_result(
            title="Peter Millar Gamecocks Full-Zip Jacket XL",
            deal_rating="Good Deal", discount_pct=30, brand_tier="grab_on_sight",
            search_query="peter millar gamecocks jacket",
            peter_millar_back_crown_visible=None,
        )
        self.assertIsNone(m.is_blocked_by_steal_quality_gate(result, category="other"))

    def test_quarter_zip_and_mid_layer_still_wait_for_a_crown_look(self):
        for title in ("Peter Millar Quarter Zip Pullover L", "Peter Millar 1/4 Zip Mid Layer L"):
            result = self._pm_result(
                title=title, deal_rating=None, brand_tier="grab_on_sight",
                peter_millar_back_crown_visible=None,
            )
            reason = m.is_blocked_by_steal_quality_gate(result, category="other")
            self.assertIsNotNone(reason, title)
            self.assertIn("back-crown", reason)

    def test_crew_neck_pullover_sweater_skips_the_crown_gate(self):
        # Live miss 11-17: a $20 merino/silk crew neck (resale $75) was
        # blocked because "pullover" matched. Sweaters never carry the back
        # crown and the AI is never asked about it for them.
        result = self._pm_result(
            title="Peter Millar Merino Wool & Silk LS Crew Neck Pullover Sweater in Blue size L",
            deal_rating=None, brand_tier="grab_on_sight",
            peter_millar_back_crown_visible=None,
        )
        self.assertNotIn("back-crown", m.is_blocked_by_steal_quality_gate(result, category="other") or "")
        result["listing"]["title"] = "Peter Millar Quarter Zip Sweater L"
        self.assertIn("back-crown", m.is_blocked_by_steal_quality_gate(result, category="other"))


class MarketplaceRelevanceTokenMatching(unittest.TestCase):
    """Real live bug: is_relevant_marketplace_listing()'s final fallback
    check used bare substring matching with no minimum token length -
    "n peal sweater" (enabled search) tokenized to ["n", "peal"] after
    "sweater" dropped as a stopword, and "n" in title matched virtually
    any English title, defeating the whole relevance check for that
    search. "tom james merino" had the same problem in a subtler form:
    "tom" (3 chars, looks like a real token) still substring-matched
    "custom"/"bottom"/"Tommy Hilfiger" - a different brand entirely."""

    def test_single_letter_token_no_longer_matches_everything(self):
        listing = {"platform": "vinted", "title": "Vintage brown wool cardigan sweater, knit"}
        self.assertFalse(m.is_relevant_marketplace_listing(listing, "n peal sweater"))

    def test_real_n_peal_listing_still_matches(self):
        listing = {"platform": "vinted", "title": "N.Peal Cashmere Crew Neck Sweater Navy"}
        self.assertTrue(m.is_relevant_marketplace_listing(listing, "n peal sweater"))

    def test_short_token_no_longer_substring_matches_a_different_brand(self):
        listing = {"platform": "poshmark", "title": "Custom Tommy Hilfiger merino sweater"}
        self.assertFalse(m.is_relevant_marketplace_listing(listing, "tom james merino"))

    def test_real_tom_james_listing_still_matches(self):
        listing = {"platform": "poshmark", "title": "Tom James Custom Merino Wool Sweater"}
        self.assertTrue(m.is_relevant_marketplace_listing(listing, "tom james merino"))

    def test_hat_synonym_check_is_whole_word_not_substring(self):
        # Real live bug: REQUIRED_ITEM_TYPE_SYNONYMS' "hat" set (hat/cap/
        # beanie/snapback/bucket hat/fitted) was checked with a bare `in`
        # substring test, the one spot in this function that missed the
        # \b whole-word fix everything else got. "cap" matched inside
        # "cape". Enabled search: `"maison margiela" hat`. NOTE: "fitted"
        # itself remains a genuine (if ambiguous - fitted cap vs fitted
        # blazer) whole-word synonym in this list; that ambiguity is
        # separate from and not fixed by this whole-word change.
        self.assertFalse(m.is_relevant_marketplace_listing(
            {"platform": "poshmark", "title": "Maison Margiela Cape"}, '"maison margiela" hat'))
        self.assertTrue(m.is_relevant_marketplace_listing(
            {"platform": "poshmark", "title": "Maison Margiela Wool Beanie Hat"}, '"maison margiela" hat'))


class GrailedPoshmarkQueryQualityConfiguration(unittest.TestCase):
    @staticmethod
    def _search(search_id):
        return next(search for search in m.SAVED_SEARCHES if search.get("id") == search_id)

    def test_enabled_gamecocks_searches_require_gamecocks_in_marketplace_title(self):
        # Production evidence: Poshmark produced 29 dispositions for the
        # quarter-zip search, but zero titles mentioned Gamecocks and only
        # three even described a quarter zip. Quoting the distinctive team
        # token activates the existing exact-positive-phrase relevance gate.
        for search_id, wanted_title in (
            ("school-peter-millar-polo", "Peter Millar Gamecocks Polo Shirt L"),
            ("school-peter-millar-quarter-zip", "Peter Millar Gamecocks Quarter-Zip XL"),
        ):
            with self.subTest(search_id=search_id):
                search = self._search(search_id)
                self.assertIs(search["enabled"], True)
                self.assertIn("grailed", search["platforms"])
                self.assertIn("poshmark", search["platforms"])
                self.assertIn('"gamecocks"', search["query"])
                self.assertFalse(m.is_relevant_marketplace_listing(
                    {"platform": "poshmark", "title": "Peter Millar Blue Plaid Button Down"},
                    search["query"],
                ))
                self.assertTrue(m.is_relevant_marketplace_listing(
                    {"platform": "grailed", "title": wanted_title}, search["query"]
                ))

    def test_zegna_sweater_search_excludes_zegna_baruffa_yarn_matches(self):
        # One of only two production Poshmark dispositions for the historical
        # equivalent query was a Toscano Firenze sweater that mentioned the
        # unrelated Zegna Baruffa yarn maker, not an Ermenegildo Zegna item.
        search = self._search("knitwear-zegna-sweater")
        self.assertIn('-"zegna baruffa"', search["query"])
        self.assertFalse(m.is_relevant_marketplace_listing(
            {
                "platform": "poshmark",
                "title": "Toscano Firenze Polo Sweater Men L Blue Zegna Baruffa Merino Wool",
            },
            search["query"],
        ))
        self.assertTrue(m.is_relevant_marketplace_listing(
            {"platform": "poshmark", "title": "Ermenegildo Zegna Cashmere Sweater L"},
            search["query"],
        ))


class MarketplaceQueryExclusions(unittest.TestCase):
    def test_exclusions_stripped_from_search_query(self):
        # Regression: "-term" is eBay-only search syntax. Every other
        # marketplace adapter was passing it straight through, so the
        # literal "-radio -canteen -mug" text was fed to their relevance
        # matching AS SEARCH TERMS, and the exclusions themselves did
        # nothing.
        clean, terms = p.split_query_exclusions("zenith watch -tv -radio -canteen -mug")
        self.assertEqual(clean, "zenith watch")
        self.assertEqual(set(terms), {"tv", "radio", "canteen", "mug"})

    def test_excluded_term_matches_title(self):
        self.assertTrue(p.title_matches_exclusion("Zenith radio", ["radio"]))
        self.assertTrue(p.title_matches_exclusion("Tudor watch brand canteen", ["canteen"]))

    def test_whole_word_exclusion_does_not_over_match(self):
        # "-hat" must not kill "Thatcher".
        self.assertFalse(p.title_matches_exclusion("Thatcher Wool Coat", ["hat"]))

    def test_garment_word_gate(self):
        # Regression: sold-comp data was being applied to brand-only
        # queries with no garment word ('ralph lauren "purple label"'),
        # blending comps across every garment type the brand makes (ties,
        # sweaters, suits) and applying that blended median to whatever
        # specific garment matched - e.g. a $120 median (dominated by
        # cashmere sweaters and a $420 suit) got forced onto a basic tee.
        self.assertFalse(m.GARMENT_TYPE_WORDS.search('ralph lauren "purple label"'))
        self.assertFalse(m.GARMENT_TYPE_WORDS.search("allen edmonds"))
        self.assertTrue(m.GARMENT_TYPE_WORDS.search("zegna sweater"))
        self.assertTrue(m.GARMENT_TYPE_WORDS.search("loro piana suit"))


class DescriptionOnlyDamageDisclosure(unittest.TestCase):
    """Real live near-miss (2026-08-28): a Ping G10 5-PW set listed at $124
    landed against a $199 sold comp for the identical config - a textbook
    "steal" to any value gate. The reason for the discount was disclosed only
    in the description prose: "The shafts appear to be snapped at the handles
    on all the clubs." No photo check can read that, and the discount is
    exactly what makes such a listing attractive to the resale gate."""

    def test_snapped_shafts_in_description_hard_fails(self):
        haystack = (
            "ping g10 iron set 5-pw white dot awt regular flex right handed read description "
            "the shafts appear to be snapped at the handles on all the clubs. "
            "therefore, they will need new shafts. selling as is and price reflects this."
        )
        self.assertIsNotNone(m.matched_keyword(haystack, m.CONDITION_HARD_FAIL_KEYWORDS))

    def test_head_only_and_reshaft_wording_hard_fails(self):
        for text in (
            "taylormade m2 2017 8 iron - head only - #8 single iron right hand rh",
            "callaway rogue iron set needs new shafts, otherwise clean",
            "ping g400 irons with a bent shaft on the 7 iron",
        ):
            self.assertIsNotNone(
                m.matched_keyword(text, m.CONDITION_HARD_FAIL_KEYWORDS), text
            )

    def test_positive_wording_is_not_over_blocked(self):
        # "broken in" is a POSITIVE signal on leather/denim and "sold as is" is
        # common boilerplate on sound items - neither may hard-fail. This is why
        # the keywords anchor on a damage noun rather than the bare adjective.
        for text in (
            "alden shell cordovan boots nicely broken in",
            "omega seamaster sold as is no returns, pristine, runs perfectly",
            "brooks brothers suit comes with original box and garment bag",
        ):
            self.assertIsNone(
                m.matched_keyword(text, m.CONDITION_HARD_FAIL_KEYWORDS), text
            )


class SeenDbSizeCeiling(unittest.TestCase):
    """The row cap is a PROXY for file size and it drifted: 100k rows was
    sized at ~0.45 KB/row (~45 MB) but measured 91.7 MB live, so the cap read
    as healthy while the file sat 8 MB from GitHub's 100 MB hard rejection.
    These exercise the real file on disk - real sqlite, real VACUUM."""

    def _make_db(self, rows, pad):
        import sqlite3, tempfile, os
        path = os.path.join(tempfile.mkdtemp(), "seen_items.db")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE seen (item_id TEXT PRIMARY KEY, seen_at TEXT)")
        conn.executemany(
            "INSERT INTO seen VALUES (?, ?)",
            [(f"{i:06d}" + "x" * pad, f"2026-08-{(i % 27) + 1:02d}T00:00:00+00:00")
             for i in range(rows)],
        )
        conn.commit()
        return conn, path

    def test_shrinks_the_actual_file_under_the_target(self):
        import os
        conn, path = self._make_db(6000, 400)
        start_mb = os.path.getsize(path) / (1024 * 1024)
        self.assertGreater(start_mb, 1.5, "fixture must start over the target")
        with mock.patch.object(m, "DB_PATH", path),              mock.patch.object(m, "SEEN_DB_TARGET_MB", 1),              mock.patch.object(m, "SEEN_DB_MIN_ROWS", 50):
            m._shrink_seen_db_to_target(conn)
        end_mb = os.path.getsize(path) / (1024 * 1024)
        self.assertLessEqual(end_mb, 1, f"file still {end_mb:.2f} MB after shrink")
        self.assertGreater(conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 0)

    def test_never_prunes_below_the_dedup_floor(self):
        # If the bulk is NOT the seen table, pruning it to nothing would break
        # dedup without fixing the size. Stop at the floor and say so instead.
        conn, path = self._make_db(500, 400)
        with mock.patch.object(m, "DB_PATH", path),              mock.patch.object(m, "SEEN_DB_TARGET_MB", 0.001),              mock.patch.object(m, "SEEN_DB_MIN_ROWS", 400):
            m._shrink_seen_db_to_target(conn)
        self.assertGreaterEqual(conn.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 400)

    def test_deletes_the_oldest_rows_first(self):
        conn, path = self._make_db(4000, 400)
        with mock.patch.object(m, "DB_PATH", path),              mock.patch.object(m, "SEEN_DB_TARGET_MB", 1),              mock.patch.object(m, "SEEN_DB_MIN_ROWS", 50):
            m._shrink_seen_db_to_target(conn)
        oldest = conn.execute("SELECT MIN(seen_at) FROM seen").fetchone()[0]
        self.assertIsNotNone(oldest)
        self.assertGreater(oldest, "2026-08-01T00:00:00+00:00")


class EbayBrowseConditionFilter(unittest.TestCase):
    @staticmethod
    def _response(body):
        response = mock.Mock()
        response.status_code = 200
        response.raise_for_status = lambda: None
        response.json = lambda: body
        return response

    def _assert_specific_functional_condition_filter(self, filter_value):
        expected_ids = "|".join(m.EBAY_ALLOWED_SECONDHAND_CONDITION_IDS)
        self.assertIn(f"conditionIds:{{{expected_ids}}}", filter_value)
        self.assertNotIn("conditions:{USED", filter_value)
        condition_clause = filter_value.split("conditionIds:{", 1)[1].split("}", 1)[0]
        self.assertNotIn("7000", condition_clause.split("|"))

    def test_regular_search_uses_specific_condition_ids_not_broad_used_bucket(self):
        with mock.patch(
            "requests.get", return_value=self._response({"itemSummaries": [], "total": 0})
        ) as request:
            m.search_ebay(
                "fake-token",
                {"query": "hamilton watch", "category_id": "31387", "max_price": 500},
            )

        self._assert_specific_functional_condition_filter(
            request.call_args.kwargs["params"]["filter"]
        )

    def test_regular_search_threads_structured_condition_for_hard_rejection(self):
        item = {
            "itemId": "v1|398378480317|0",
            "title": "Hamilton Masterpiece 1892 to 1992 Centennial watch",
            "price": {"value": "25.00", "currency": "USD"},
            "condition": "For parts or not working",
            "conditionId": "7000",
        }
        with mock.patch(
            "requests.get",
            return_value=self._response({"itemSummaries": [item], "total": 1}),
        ):
            listings, total = m.search_ebay(
                "fake-token",
                {"query": "hamilton watch", "category_id": "31387", "max_price": 500},
            )

        self.assertEqual(total, 1)
        self.assertEqual(listings[0]["ebay_condition"], "For parts or not working")
        result = m.score_listing(listings[0], gap_report=None, category="watches")
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("structured condition hard-fail", result["reason"])

    def test_auction_search_uses_same_specific_condition_id_filter(self):
        with mock.patch(
            "requests.get", return_value=self._response({"itemSummaries": [], "total": 0})
        ) as request:
            m.search_ebay_ending_soon_auctions(
                "fake-token",
                {"query": "watch", "category_id": "31387", "max_price": 500},
            )

        self._assert_specific_functional_condition_filter(
            request.call_args.kwargs["params"]["filter"]
        )


class EbayResponseShapeValidation(unittest.TestCase):
    """resp.raise_for_status() only guards the HTTP status, so eBay
    answering 200 with an error envelope (or drifting its JSON shape) used
    to come back as `body.get("itemSummaries", [])` -> an empty list
    indistinguishable from a real no-match, silently blanking the eBay lane
    run after run AND clearing the circuit breaker each time because the
    call "succeeded". Same silent-zero class as the ShopGoodwill and Vinted
    outages."""

    def test_genuine_empty_results_are_still_accepted(self):
        # Must stay conservative - eBay really does answer this way for a
        # real no-match, and turning those into failures would false-alarm
        # on every quiet search.
        for body in ({}, {"total": 0}, {"itemSummaries": [], "total": 0}):
            with self.subTest(body=body):
                self.assertEqual(m._ebay_items_from_body(body, "q", "search"), [])

    def test_normal_results_pass_through(self):
        body = {"itemSummaries": [{"itemId": "1"}], "total": 1}
        self.assertEqual(m._ebay_items_from_body(body, "q", "search"), [{"itemId": "1"}])

    def test_item_summary_condition_fields_are_threaded_to_listing_keys(self):
        # Shape copied from eBay Browse item_summary/search. This does not
        # need (and must never trigger) an additional getItem API call.
        raw_item = {
            "itemId": "v1|398378480317|0",
            "title": "Hamilton Masterpiece 1892 to 1992 Centennial watch",
            "condition": "For parts or not working",
            "conditionId": "7000",
        }

        items = m._ebay_items_from_body(
            {"itemSummaries": [raw_item], "total": 1},
            "hamilton watch",
            "search",
        )

        self.assertEqual(items[0]["ebay_condition"], "For parts or not working")
        self.assertEqual(items[0]["ebay_condition_id"], "7000")

    def test_error_envelope_raises_instead_of_looking_empty(self):
        body = {"errors": [{"errorId": 2001, "message": "Invalid filter"}]}
        with self.assertRaises(ValueError):
            m._ebay_items_from_body(body, "q", "search")

    def test_positive_total_with_no_items_raises(self):
        # The shape-drift case: eBay says it found 47 but the collection the
        # code reads is gone/renamed.
        with self.assertRaises(ValueError):
            m._ebay_items_from_body({"total": 47}, "q", "search")

    def test_wrong_types_raise(self):
        for body in ({"itemSummaries": "nope"}, "not a dict", None):
            with self.subTest(body=body):
                with self.assertRaises(ValueError):
                    m._ebay_items_from_body(body, "q", "search")

    def test_total_true_is_not_treated_as_a_positive_count(self):
        # bool is an int subclass - True must not read as total=1.
        self.assertEqual(m._ebay_items_from_body({"total": True}, "q", "search"), [])


class EbayRateLimitCheck(unittest.TestCase):
    """Previously the bot had NO visibility into its own eBay quota - it
    found the wall by 429ing into it repeatedly, which is what turned a
    busy day into a 13.5h outage (Aug 9). getRateLimits asks eBay directly
    instead."""

    def test_parses_real_response_shape(self):
        # This is the ACTUAL body eBay returns, captured live in production
        # - apiName is "Browse" (capital B, not the lowercase "browse" every
        # doc/writeup shows), and there are TWO resources under it:
        # buy.browse (what this bot calls) and buy.browse.item.bulk (a
        # different endpoint it never uses, with its own independent
        # remaining/limit). Both were real bugs caught only by deploying
        # and reading the live log - a body built from the documented shape
        # alone would have hidden both.
        body = {
            "rateLimits": [{
                "apiContext": "buy", "apiName": "Browse", "apiVersion": "v1",
                "resources": [
                    {"name": "buy.browse", "rates": [
                        {"count": 1170, "limit": 5000, "remaining": 3830,
                         "reset": "2026-08-14T07:00:00.000Z", "timeWindow": 86400},
                    ]},
                    {"name": "buy.browse.item.bulk", "rates": [
                        {"count": 0, "limit": 5000, "remaining": 5000,
                         "reset": "2026-08-14T07:00:00.000Z", "timeWindow": 86400},
                    ]},
                ],
            }],
        }
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: body
        with mock.patch("requests.get", return_value=fake_resp):
            remaining, limit = m.get_ebay_rate_limit_remaining("fake-token")
        self.assertEqual((remaining, limit), (3830, 5000), "must read buy.browse, not buy.browse.item.bulk")

    def test_failure_returns_none_never_raises(self):
        # Must be a safety net, not a hard dependency - a failed quota
        # check should never be able to block or crash a real run.
        with mock.patch("requests.get", side_effect=requests.exceptions.ConnectionError("boom")):
            remaining, limit = m.get_ebay_rate_limit_remaining("fake-token")
        self.assertEqual((remaining, limit), (None, None))


class EbayItemDescription(unittest.TestCase):
    """eBay's item_summary/search (search_ebay()) never returns a
    description, only this separate per-item call does - added per
    explicit user instruction to use descriptions for size/fabric/
    condition context the AI decides with. Must degrade gracefully:
    description enrichment is a nice-to-have, never worth failing or
    slowing down a run over."""

    def test_strips_html_and_unescapes_entities(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {"description": "<p>100% wool &amp; cashmere.</p><br/>Size 44R"}
        with mock.patch("requests.get", return_value=fake_resp):
            text = m.fetch_ebay_item_description("fake-token", "v1|123|0")
        self.assertEqual(text, "100% wool & cashmere. Size 44R")

    def test_failure_returns_none_never_raises(self):
        with mock.patch("requests.get", side_effect=requests.exceptions.ConnectionError("boom")):
            text = m.fetch_ebay_item_description("fake-token", "v1|123|0")
        self.assertIsNone(text)

    def test_missing_description_field_returns_none(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {"title": "no description key at all"}
        with mock.patch("requests.get", return_value=fake_resp):
            text = m.fetch_ebay_item_description("fake-token", "v1|123|0")
        self.assertIsNone(text)

    def test_item_details_return_description_and_structured_condition(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {
            "description": "<p>Movement does not run.</p>",
            "condition": "For parts or not working",
            "conditionId": "7000",
        }
        with mock.patch("requests.get", return_value=fake_resp):
            details = m.fetch_ebay_item_details("fake-token", "v1|287464714587|0")
        self.assertEqual(details["description"], "Movement does not run.")
        self.assertEqual(details["ebay_condition"], "For parts or not working")
        self.assertEqual(details["ebay_condition_id"], "7000")

    def test_item_details_request_buyer_location_and_preserve_shipping(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {
            "shippingOptions": [{"shippingCost": {"value": "38.05"}}],
        }
        with mock.patch("requests.get", return_value=fake_resp) as get:
            details = m.fetch_ebay_item_details(
                "fake-token", "v1|366678701129|0"
            )
        self.assertEqual(
            details["shippingOptions"],
            [{"shippingCost": {"value": "38.05"}}],
        )
        self.assertEqual(
            get.call_args.kwargs["headers"]["X-EBAY-C-ENDUSERCTX"],
            "contextualLocation=country=US,zip=29201",
        )


class EbayEndingSoonAuctions(unittest.TestCase):
    """Per explicit user instruction: "auctions that are underwatched and
    that I can get alerted like 15 min before it ends, do some research
    quick, and then immediately scoop it up last second." eBay auctions
    run 3-7 days - alerting the moment a search finds one means alerting
    on a bid nowhere near final, same reason search_shopgoodwill() gates
    on remaining time. Contested (bidCount > 0) gets a tighter window -
    a bid war means the price is already being pushed toward fair value,
    the opposite of "underwatched"."""

    def _item(self, minutes_from_now, bid_count=0, item_id="v1|1|0"):
        end = datetime.now(timezone.utc) + timedelta(minutes=minutes_from_now)
        return {
            "itemId": item_id, "title": "Rolex Datejust",
            "price": {"value": 200.0, "currency": "USD"},
            "itemWebUrl": "https://example.com/1",
            "itemEndDate": end.isoformat().replace("+00:00", "Z"),
            "bidCount": bid_count,
        }

    def _search(self, items):
        fake_resp = mock.Mock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {"itemSummaries": items, "total": len(items)}
        with mock.patch("requests.get", return_value=fake_resp):
            return m.search_ebay_ending_soon_auctions(
                "fake-token", {"query": "watch", "category_id": "31387", "max_price": 6000}
            )

    def test_uncontested_within_15min_window_included(self):
        listings, _ = self._search([self._item(10, bid_count=0)])
        self.assertEqual(len(listings), 1)
        self.assertTrue(listings[0]["is_ending_soon_auction"])
        self.assertEqual(listings[0]["bid_count"], 0)

    def test_uncontested_too_far_out_excluded(self):
        listings, _ = self._search([self._item(45, bid_count=0)])
        self.assertEqual(listings, [])

    def test_contested_uses_tighter_window(self):
        # 10 min out clears the 15-min uncontested bar but not the 6-min
        # contested one - a bid war means it's NOT underwatched anymore.
        listings, _ = self._search([self._item(10, bid_count=3)])
        self.assertEqual(listings, [])
        listings, _ = self._search([self._item(4, bid_count=3)])
        self.assertEqual(len(listings), 1)

    def test_golf_lane_accepts_exact_rogue_timeline_with_26_minutes_left(self):
        rogue = self._item(
            26.235,
            bid_count=7,
            item_id="v1|237080223566|0",
        )
        rogue["title"] = (
            "Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed "
            "Excellent Condition"
        )
        fake_resp = mock.Mock()
        fake_resp.status_code = 200
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {"itemSummaries": [rogue], "total": 1}
        with mock.patch("requests.get", return_value=fake_resp) as get:
            listings, _ = m.search_ebay_ending_soon_auctions(
                "fake-token", m.GOLF_EBAY_AUCTION_SEARCH
            )

        self.assertEqual(len(listings), 1)
        self.assertTrue(listings[0]["is_ending_soon_auction"])
        self.assertAlmostEqual(
            listings[0]["auction_minutes_remaining"], 26.235, delta=0.1
        )
        sent_filter = get.call_args.kwargs["params"]["filter"]
        self.assertIn("buyingOptions:{AUCTION}", sent_filter)
        self.assertIn("itemEndDate:[", sent_filter)

    def test_low_bid_golf_lane_uses_exact_two_hour_server_filter_and_sort(self):
        response = mock.Mock()
        response.status_code = 200
        response.raise_for_status.return_value = None
        response.json.return_value = {"itemSummaries": [], "total": 0}
        now = datetime(2026, 10, 15, 12, 34, 56, tzinfo=timezone.utc)

        with mock.patch("requests.get", return_value=response) as get:
            listings, total = m.search_ebay_ending_soon_auctions(
                "fake-token", m.GOLF_EBAY_AUCTION_SEARCH, now=now
            )

        self.assertEqual(listings, [])
        self.assertEqual(total, 0)
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["q"], "golf irons")
        self.assertEqual(params["category_ids"], "115280")
        self.assertEqual(params["sort"], "endingSoonest")
        self.assertEqual(
            params["filter"],
            f"{m.EBAY_SECONDHAND_CONDITION_FILTER},itemLocationCountry:US,"
            "price:[0..400],priceCurrency:USD,buyingOptions:{AUCTION},"
            "bidCount:[..1],"
            "itemEndDate:[2026-10-15T12:34:56.000Z..2026-10-15T14:34:56.000Z]",
        )

    def test_already_ended_excluded(self):
        listings, _ = self._search([self._item(-5)])
        self.assertEqual(listings, [])

    def test_missing_or_unparseable_end_date_excluded_not_crashed(self):
        item = self._item(10)
        del item["itemEndDate"]
        listings, _ = self._search([item])
        self.assertEqual(listings, [])
        item2 = self._item(10)
        item2["itemEndDate"] = "not-a-date"
        listings, _ = self._search([item2])
        self.assertEqual(listings, [])

    def test_auction_minutes_remaining_recorded(self):
        listings, _ = self._search([self._item(12)])
        self.assertAlmostEqual(listings[0]["auction_minutes_remaining"], 12, delta=1)

    def test_structured_for_parts_condition_survives_auction_lane_and_hard_fails(self):
        item = self._item(10)
        item.update({
            "title": "Hamilton Masterpiece 1892 to 1992 Centennial watch",
            "condition": "For parts or not working",
            "conditionId": "7000",
        })

        listings, _ = self._search([item])

        self.assertEqual(len(listings), 1)
        self.assertEqual(listings[0]["ebay_condition_id"], "7000")
        result = m.score_listing(listings[0], gap_report=None, category="watches")
        self.assertEqual(result["verdict"], "PASS")
        self.assertIn("structured condition hard-fail", result["reason"])


class StrayAuctionListing(unittest.TestCase):
    """Real live bug: search_ebay() (the regular per-search lane) has no
    buyingOptions filter, so a plain brand search returns live AUCTION
    listings too - user got alerted on an eBay auction with DAYS left at
    its current-bid price, nowhere near what it'll actually sell for.
    classify_stray_auction_listing() must catch these wherever they slip
    into the regular loop, same closing-window logic as the dedicated
    auction lane above."""

    def _item(self, minutes_from_now=None, bid_count=0, buying_options=("AUCTION",)):
        item = {
            "itemId": "v1|1|0", "title": "Rolex Datejust",
            "price": {"value": 200.0, "currency": "USD"},
            "buyingOptions": list(buying_options),
            "bidCount": bid_count,
        }
        if minutes_from_now is not None:
            end = datetime.now(timezone.utc) + timedelta(minutes=minutes_from_now)
            item["itemEndDate"] = end.isoformat().replace("+00:00", "Z")
        return item

    def test_fixed_price_listing_passes_through_untouched(self):
        listing = self._item(minutes_from_now=None, buying_options=("FIXED_PRICE",))
        self.assertTrue(m.classify_stray_auction_listing(listing))
        self.assertNotIn("is_ending_soon_auction", listing)

    def test_already_tagged_by_dedicated_lane_passes_through(self):
        listing = self._item(minutes_from_now=10)
        listing["is_ending_soon_auction"] = True
        listing["bid_count"] = 0
        self.assertTrue(m.classify_stray_auction_listing(listing))

    def test_auction_days_out_is_skipped_not_alerted(self):
        # The exact reported bug: days left, price is only the current bid.
        listing = self._item(minutes_from_now=60 * 24 * 3, bid_count=2)
        self.assertFalse(m.classify_stray_auction_listing(listing))
        self.assertNotIn("is_ending_soon_auction", listing)

    def test_auction_closing_soon_gets_tagged_and_proceeds(self):
        listing = self._item(minutes_from_now=10, bid_count=0)
        self.assertTrue(m.classify_stray_auction_listing(listing))
        self.assertTrue(listing["is_ending_soon_auction"])
        self.assertAlmostEqual(listing["auction_minutes_remaining"], 10, delta=1)

    def test_contested_auction_uses_tighter_window(self):
        # 10 min out clears the 15-min uncontested bar but not the 6-min
        # contested one - matches EbayEndingSoonAuctions' own asymmetry.
        listing = self._item(minutes_from_now=10, bid_count=3)
        self.assertFalse(m.classify_stray_auction_listing(listing))

    def test_missing_end_date_is_skipped_not_guessed(self):
        listing = self._item(minutes_from_now=None)
        self.assertFalse(m.classify_stray_auction_listing(listing))

    def test_unparseable_end_date_is_skipped_not_crashed(self):
        listing = self._item(minutes_from_now=10)
        listing["itemEndDate"] = "not-a-date"
        self.assertFalse(m.classify_stray_auction_listing(listing))

    def test_already_ended_is_skipped(self):
        listing = self._item(minutes_from_now=-5)
        self.assertFalse(m.classify_stray_auction_listing(listing))


class VintedItemDescription(unittest.TestCase):
    """search_vinted()'s catalog API never returns a description (confirmed
    live) - only the item's public page does, via its og:description meta
    tag. Live bug: "Vintage Seiko SQ gold-tone quartz watch" (gender-
    neutral title) blind-trust alerted, but its real page opened "This is
    a vintage women's Seiko SQ Gold-Tone Day-Date Quartz Watch..." -
    invisible to GENDER_EXCLUDE_KEYWORDS because Vinted had no description
    to check it against at all."""

    def test_extracts_and_unescapes_og_description(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.text = (
            '<html><head><meta property="og:description" '
            'content="This is a vintage women&#x27;s Seiko SQ watch.">'
            "</head></html>"
        )
        with mock.patch("requests.get", return_value=fake_resp):
            text = m.fetch_vinted_item_description("https://www.vinted.com/items/123-seiko")
        self.assertEqual(text, "This is a vintage women's Seiko SQ watch.")

    def test_failure_returns_none_never_raises(self):
        with mock.patch("requests.get", side_effect=requests.exceptions.ConnectionError("boom")):
            text = m.fetch_vinted_item_description("https://www.vinted.com/items/123-seiko")
        self.assertIsNone(text)

    def test_missing_meta_tag_returns_none(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.text = "<html><head></head></html>"
        with mock.patch("requests.get", return_value=fake_resp):
            text = m.fetch_vinted_item_description("https://www.vinted.com/items/123-seiko")
        self.assertIsNone(text)


class MakeListingDescription(unittest.TestCase):
    def test_description_passed_through_when_present(self):
        listing = p.make_listing(
            "poshmark", "abc123", "Canali Suit", 50.0, "https://example.com/x", description="Small hole on cuff."
        )
        self.assertEqual(listing["description"], "Small hole on cuff.")

    def test_no_description_key_when_absent(self):
        listing = p.make_listing("poshmark", "abc123", "Canali Suit", 50.0, "https://example.com/x")
        self.assertNotIn("description", listing)


class MultiUnitCounterfeitSignal(unittest.TestCase):
    def test_reads_only_ebay_estimated_availability(self):
        listing = {
            "estimatedAvailabilities": [
                {"estimatedAvailableQuantity": "3"},
                {"estimatedAvailableQuantity": 5},
            ]
        }
        self.assertEqual(m.get_listing_quantity_available(listing), 5)
        self.assertIsNone(m.get_listing_quantity_available({
            "estimatedAvailabilities": [{"estimatedSoldQuantity": 8}]
        }))
        self.assertIsNone(m.get_listing_quantity_available({
            "platform": "poshmark",
            "estimatedAvailabilities": [{"estimatedAvailableQuantity": 5}],
        }))

    def test_multi_unit_signal_reaches_all_counterfeit_prompts(self):
        listing = {
            "title": "Gucci Branded Item",
            "image": {"imageUrl": "https://example.test/item.jpg"},
            "estimatedAvailabilities": [{"estimatedAvailableQuantity": 4}],
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(
            m, "_call_photo_check", return_value={}
        ) as photo_check:
            for category in ("leather-goods", "watches", "golf-equipment"):
                with self.subTest(category=category):
                    m.check_photos_with_gemini(
                        listing, category=category, current_month_name="August"
                    )
                    prompt = photo_check.call_args.args[0]
                    self.assertIn("seller has 4 identical units listed", prompt)
                    self.assertIn("factor this into counterfeit_suspected", prompt)
                    self.assertIn("not conclusive on its own", prompt)

    def test_single_unit_does_not_create_a_counterfeit_flag(self):
        listing = {
            "title": "Gucci Leather Belt",
            "image": {"imageUrl": "https://example.test/belt.jpg"},
            "estimatedAvailabilities": [{"estimatedAvailableQuantity": 1}],
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(
            m, "_call_photo_check", return_value={}
        ) as photo_check:
            m.check_photos_with_gemini(
                listing, category="leather-goods", current_month_name="August"
            )
        self.assertNotIn("Marketplace inventory risk signal", photo_check.call_args.args[0])

    def test_seller_disclosure_rule_reaches_every_category_prompt(self):
        listing = {
            "title": "Designer item - my own version",
            "description": "Handmade tribute inspired by the original",
            "image": {"imageUrl": "https://example.test/item.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(
            m, "_call_photo_check", return_value={}
        ) as photo_check:
            for category in ("leather-goods", "watches", "golf-equipment", "poker-chips"):
                with self.subTest(category=category):
                    m.check_photos_with_gemini(
                        listing, category=category, current_month_name="September"
                    )
                    prompt = photo_check.call_args.args[0]
                    self.assertIn("Seller authenticity disclosure is decisive", prompt)
                    self.assertIn("seller's own version", prompt)
                    self.assertIn("handmade tribute", prompt)
                    self.assertIn("regardless of how convincing the photos look", prompt)
                    if category == "poker-chips":
                        self.assertIn(
                            "set both is_genuine_clay and is_genuine_ceramic false",
                            prompt,
                        )


class EvidenceBackedCategoryPromptCalibration(unittest.TestCase):
    @staticmethod
    def _capture_prompt(category):
        listing = {
            "title": "Representative secondhand item",
            "image": {"imageUrl": "https://example.test/item.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value={}) as photo_check:
            m.check_photos_with_gemini(
                listing, category=category, current_month_name="September"
            )
        return photo_check.call_args.args[0]

    def test_outerwear_prompt_uses_maker_not_fabric_mill_and_exposes_mismatch(self):
        prompt = self._capture_prompt("outerwear")

        self.assertIn("Outerwear-specific identity and pricing calibration", prompt)
        self.assertIn("GARMENT MAKER", prompt)
        self.assertIn("fabric-mill or material credit is not the garment maker", prompt)
        self.assertIn(
            "Brooks Brothers jacket made with Loro Piana Storm System fabric",
            prompt,
        )
        self.assertIn("set counterfeit_suspected true", prompt)
        self.assertIn("Do NOT flag a correctly described maker-plus-fabric", prompt)
        self.assertIn("$149.95 on February 5", prompt)
        self.assertIn("$119.49 on February 11", prompt)
        self.assertIn("$199.99 on March 29", prompt)
        self.assertIn("$199.95 on July 14", prompt)
        self.assertIn("ordinary example into a $450 item", prompt)
        self.assertIn("American Vintage must not inherit Brunello Cucinelli", prompt)
        self.assertNotIn("Leather-goods-specific completed-sale calibration", prompt)

    def test_leather_goods_prompt_anchors_ordinary_belts_but_preserves_exotics(self):
        prompt = self._capture_prompt("leather-goods")

        self.assertIn("Leather-goods-specific completed-sale calibration", prompt)
        self.assertIn("$19.99 for a size-36 brown Cortina on March 19", prompt)
        self.assertIn("$29.95 for a size-36 black Cortina", prompt)
        self.assertIn("$22 for a brown size-40 Cortina", prompt)
        self.assertIn("full-grain basketweave example displayed $31.45", prompt)
        self.assertIn("Do NOT default an ordinary used Trafalgar/Cortina belt to $40-$50", prompt)
        self.assertIn("alligator belts displayed $69.90 and $95", prompt)
        self.assertIn("Never transfer those exotic-leather prices", prompt)
        self.assertNotIn("Outerwear-specific identity and pricing calibration", prompt)

    def test_new_calibrations_do_not_leak_into_unsupported_categories(self):
        for category in (
            "tailoring", "footwear", "neckwear", "school-gear", "other", "knitwear"
        ):
            with self.subTest(category=category):
                prompt = self._capture_prompt(category)
                self.assertNotIn(
                    "Outerwear-specific identity and pricing calibration", prompt
                )
                self.assertNotIn(
                    "Leather-goods-specific completed-sale calibration", prompt
                )


class WatchCounterfeitPricePrompt(unittest.TestCase):
    def test_extreme_price_is_explicit_counterfeit_evidence_not_a_photo_only_rule(self):
        listing = {
            "title": "Longines Master Collection Full Set",
            "price": {"value": 88, "currency": "USD"},
            "image": {"imageUrl": "https://example.test/watch.jpg"},
        }
        with mock.patch.object(
            m, "_download_listing_image", return_value=(b"image", "image/jpeg")
        ), mock.patch.object(m, "_call_photo_check", return_value={}) as photo_check:
            m.check_photos_with_gemini(
                listing, category="watches", current_month_name="September"
            )

        prompt = photo_check.call_args.args[0]
        self.assertIn(
            f"{m.WATCH_EXTREME_DISCOUNT_WARNING_PCT}% or more below that estimate",
            prompt,
        )
        self.assertIn("itself real counterfeit/misrepresentation risk evidence", prompt)
        self.assertIn("not something that needs a second visual tell", prompt)
        self.assertIn("placeholder or auction starting bid unless", prompt)
        self.assertIn("evidence on its own even when compressed photos look plausible", prompt)
        self.assertIn("Set counterfeit_suspected false only", prompt)


class CounterfeitAssessmentParsing(unittest.TestCase):
    def test_null_or_omitted_verdict_stays_unknown_while_explicit_false_stays_false(self):
        # The raw historic Vinted records omitted the fields, while the
        # user's query path observes that absence as null. Neither may become
        # an implicit clean verdict during the AI-result merge.
        for ai_result in (
            {"counterfeit_suspected": None, "counterfeit_reason": None},
            {},
        ):
            with self.subTest(ai_result=ai_result):
                result = {}
                m._merge_ai_counterfeit_assessment(result, ai_result)
                self.assertIsNone(result["counterfeit_suspected"])
                self.assertIsNone(result["counterfeit_reason"])

        result = {}
        m._merge_ai_counterfeit_assessment(result, {
            "counterfeit_suspected": False,
            "counterfeit_reason": "",
        })
        self.assertIs(result["counterfeit_suspected"], False)
        self.assertIsNone(result["counterfeit_reason"])


class AsciiSafeHeader(unittest.TestCase):
    """Live miss: a genuine 72%-under-resale "Steal" (Allen Edmonds
    LaSalle, size 13) sat completely unsent for 6+ hours because its
    title's apostrophe was a curly U+2019 from "Men's", and
    UnicodeEncodeError building the ntfy Title header isn't a
    requests.exceptions.RequestException - send_alert()'s retry loop
    never caught it, so it failed identically on every 5-min run without
    ever getting marked seen."""

    def test_curly_apostrophe_becomes_straight_and_stays_ascii(self):
        title = "Allen Edmonds LaSalle Brown Leather Derby Dress Shoes Men’s US 13 Round Toe"
        safe = m._ascii_safe_header(f"[EBAY] {title[:60]}")
        safe.encode("ascii")  # must not raise - this is the actual live crash
        self.assertIn("Men's", safe)

    def test_common_smart_punctuation_translated_not_just_stripped(self):
        safe = m._ascii_safe_header("‘quoted’ – em—dash …")
        self.assertEqual(safe, "'quoted' - em-dash ...")

    def test_unknown_non_ascii_stripped_rather_than_crashing(self):
        safe = m._ascii_safe_header("Café Watch \U0001f600")
        safe.encode("ascii")  # must not raise
        self.assertIn("Watch", safe)


class SendAlertFacebookLocationLine(unittest.TestCase):
    """Facebook Marketplace is local pickup only - if the item is three
    hours away the alert is not actionable, so the location the extension
    already extracts belongs on the lock screen, not behind a tap."""

    def _send_and_capture(self, result):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        captured = {}

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["message"] = data.decode("utf-8")
            return fake_resp

        with mock.patch("requests.post", side_effect=fake_post):
            m.send_alert(result)
        return captured["message"]

    def _fb_result(self, description):
        return {
            "listing": {
                "title": "TaylorMade Irons", "itemWebUrl": "https://fb",
                "platform": "facebook", "description": description,
            },
            "price": 120.0,
        }

    def test_location_shown_for_facebook(self):
        message = self._send_and_capture(self._fb_result("Location: Austin, TX"))
        self.assertIn("Austin, TX", message)

    def test_location_pin_shown_for_offerup_and_craigslist(self):
        for platform in ("offerup", "craigslist"):
            with self.subTest(platform=platform):
                result = self._fb_result("Location: Columbia, SC (~4 mi)")
                result["listing"]["platform"] = platform
                message = self._send_and_capture(result)
                self.assertIn("\U0001f4cd Columbia, SC (~4 mi)", message)

    def test_ebay_pickup_uses_structured_city_state_and_pickup_suffix(self):
        result = {
            "listing": {
                "title": "Callaway Rogue Iron Set 5-PW Right Handed",
                "itemWebUrl": "https://www.ebay.com/itm/pickup",
                "platform": "ebay",
                "is_local_pickup": True,
                "is_pickup_only": True,
                "itemLocation": {
                    "city": "Columbia",
                    "stateOrProvince": "South Carolina",
                },
            },
            "price": 180.0,
            "category": "golf-equipment",
        }

        message = self._send_and_capture(result)

        self.assertIn("\U0001f4cd Columbia, SC pickup", message)

    def test_no_location_line_when_description_empty(self):
        message = self._send_and_capture(self._fb_result(""))
        self.assertNotIn("\U0001f4cd", message)

    def test_non_location_description_not_treated_as_location(self):
        message = self._send_and_capture(self._fb_result("Barely used, no scratches"))
        self.assertNotIn("\U0001f4cd", message)

    def test_other_platforms_unaffected(self):
        result = {
            "listing": {
                "title": "Canali Suit", "itemWebUrl": "https://x",
                "platform": "ebay", "description": "Location: Austin, TX",
            },
            "price": 120.0,
        }
        message = self._send_and_capture(result)
        self.assertNotIn("Austin", message)


class SendAlertRetailResaleLine(unittest.TestCase):
    """Per explicit user instruction: "it could be nice to see estimated
    retail + what its worth now etc. so i can see at a quick glance.\""""

    def _send_and_capture(self, result):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        captured = {}

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["message"] = data.decode("utf-8")
            captured["headers"] = headers
            return fake_resp

        with mock.patch("requests.post", side_effect=fake_post):
            m.send_alert(result)
        self.last_headers = captured["headers"]
        return captured["message"]

    def test_retail_and_resale_both_shown(self):
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "price": 100.0, "item_price": 90.0, "shipping_cost": 10.0,
            "estimated_retail_price": 800, "estimated_resale_value": 250,
            "deal_rating": "Steal", "discount_pct": 60,
        }
        message = self._send_and_capture(result)
        self.assertIn("retail ~$800", message)
        self.assertIn("resale ~$250", message)

    def test_gracefully_omitted_when_no_estimate_available(self):
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "price": 100.0, "item_price": 90.0, "shipping_cost": 10.0,
        }
        message = self._send_and_capture(result)
        self.assertNotIn("retail", message)
        self.assertNotIn("resale", message)

    def test_seller_feedback_line_appears_when_present(self):
        # Feature 1: seller feedback shown for EVERY eBay listing that
        # carries it, so the user can factor it in even outside watches.
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "price": 100.0, "item_price": 90.0, "shipping_cost": 10.0,
            "seller_feedback_score": 120, "seller_feedback_percentage": 99.2,
        }
        message = self._send_and_capture(result)
        self.assertIn("seller: 120 feedback, 99.2% positive", message)

    def test_seller_feedback_line_omitted_when_absent(self):
        # Non-eBay listings never carry the field - no stray "seller:"
        # line must appear in their alerts.
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "price": 100.0, "item_price": 90.0, "shipping_cost": 10.0,
        }
        message = self._send_and_capture(result)
        self.assertNotIn("seller:", message)

    def test_extreme_watch_discount_gets_prominent_nonblocking_warning(self):
        result = {
            "listing": {
                "title": "Vintage Omega Geneve 9K Solid Gold Full Set",
                "itemWebUrl": "https://x",
                "platform": "vinted",
            },
            "category_id": m.WATCH_CATEGORY_ID,
            "price": 218.56,
            "estimated_resale_value": 1400,
            "deal_rating": "Steal",
            "discount_pct": 84,
        }
        message = self._send_and_capture(result)
        # Owner 12-23: both warnings are in the lines he reads, before the small print.
        top = message.split("\n\n")[0].splitlines()
        self.assertEqual(top[1], "Very cheap for this watch: could be fake, and not verified")
        self.assertEqual(top[2], "The bot can't spot a fake watch: check serial and movement")

    def test_watch_below_extreme_threshold_keeps_standard_disclaimer_only(self):
        result = {
            "listing": {
                "title": "Seiko Automatic",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category_id": m.WATCH_CATEGORY_ID,
            "price": 50,
            "estimated_resale_value": 200,
            "deal_rating": "Steal",
            "discount_pct": m.WATCH_EXTREME_DISCOUNT_WARNING_PCT - 1,
        }
        message = self._send_and_capture(result)
        self.assertNotIn("EXTREME WATCH DISCOUNT", message)
        self.assertIn("bot cannot detect counterfeits", message)

    def test_unverified_vinted_extreme_watch_is_a_low_priority_review_but_vetted_one_is_urgent(self):
        # Exact production-shaped contrast: the noisy Vinted rows had a
        # completed AI check but no persisted/usable counterfeit verdict and
        # medium price confidence. A similarly discounted watch that the AI
        # explicitly did NOT suspect and priced at high confidence remains
        # reachable at normal Priority 5.
        common = {
            "listing": {
                "title": "Longines Master Collection Full Set",
                "itemWebUrl": "https://www.vinted.com/items/example",
                "platform": "vinted",
            },
            "category": "watches",
            "category_id": m.WATCH_CATEGORY_ID,
            "price": 99.74,
            "estimated_resale_value": 1400,
            "deal_rating": "Steal",
            "discount_pct": 93,
            "watch_ai_checked": True,
        }
        unverified = {
            **common,
            "counterfeit_suspected": None,
            "price_confidence": "medium",
        }
        vetted = {
            **common,
            "counterfeit_suspected": False,
            "price_confidence": "high",
        }

        unverified_message = self._send_and_capture(unverified)
        unverified_headers = dict(self.last_headers)
        vetted_message = self._send_and_capture(vetted)
        vetted_headers = dict(self.last_headers)

        self.assertEqual(m.alert_urgency(unverified)[0], 2)
        self.assertEqual(unverified_headers["Priority"], "2")
        self.assertTrue(unverified_headers["Tags"].startswith("warning"))
        self.assertIn("could be fake, and not verified", unverified_message)

        self.assertEqual(m.alert_urgency(vetted)[0], 5)
        self.assertEqual(vetted_headers["Priority"], "5")
        self.assertIn("could be fake", vetted_message)
        self.assertNotIn("not verified", vetted_message)

    def test_higher_description_disclosed_value_is_visible_as_unverified_claim(self):
        result = {
            "listing": {
                "title": "Vintage Oris Automatic",
                "itemWebUrl": "https://x",
                "platform": "depop",
            },
            "category_id": m.WATCH_CATEGORY_ID,
            "price": 53,
            "estimated_resale_value": 1000,
            "watch_description_disclosed_value": 1500,
            "watch_description_value_basis": "appraisal/current-market value",
            "deal_rating": "Steal",
            "discount_pct": 95,
        }
        message = self._send_and_capture(result)
        self.assertIn(
            "SELLER CLAIM: description says appraisal/current-market value ~$1500",
            message,
        )
        self.assertIn("unverified; deal math did not trust it", message)

    def test_extreme_discount_warning_is_watch_specific(self):
        result = {
            "listing": {
                "title": "Canali Suit",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category_id": "1059",
            "price": 50,
            "deal_rating": "Steal",
            "discount_pct": 95,
        }
        self.assertNotIn("EXTREME WATCH DISCOUNT", self._send_and_capture(result))

    def test_ntfy_actions_open_listing_and_sold_comps_without_raw_body_url(self):
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "price": 100.0, "item_price": 90.0, "shipping_cost": 10.0,
            "search_query": "canali suit -navy",
        }
        message = self._send_and_capture(result)
        self.assertNotIn("verify:", message)
        self.assertIn(
            "view, Open listing, https://x",
            self.last_headers["Actions"],
        )
        self.assertIn(
            "view, Check sold comps, https://www.ebay.com/sch/i.html?_nkw=canali+suit&LH_Sold=1&LH_Complete=1",
            self.last_headers["Actions"],
        )


class SendAlertShopGoodwillCloseRange(unittest.TestCase):
    """The live ShopGoodwill bid is not the final price. Measured on 1,738
    closed golf auctions: uncontested ones never moved, contested ones usually
    closed ~20% higher with a tail to ~45%+. Display only."""

    def _send_and_capture(self, result):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        captured = {}

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["message"] = data.decode("utf-8")
            return fake_resp

        with mock.patch("requests.post", side_effect=fake_post):
            m.send_alert(result)
        return captured["message"]

    def _result(self, bids, platform="shopgoodwill", price=40.0):
        return {
            "listing": {"title": "Callaway Rogue Iron Set 5-PW RH", "itemWebUrl": "https://x",
                        "platform": platform, "price": {"value": price}},
            "category": "golf-equipment",
            "price": 60.0,
            "item_price": price,
            "bid_count": bids,
        }

    def test_contested_auction_shows_expected_close_range(self):
        message = self._send_and_capture(self._result(7))
        self.assertIn("Bid is $40.00 now (7 bids)", message)
        self.assertIn("expect ~$48-$58 before shipping", message)

    def test_single_bid_uses_singular_wording(self):
        self.assertIn("(1 bid)", self._send_and_capture(self._result(1)))

    def test_uncontested_auction_says_no_bids_yet(self):
        message = self._send_and_capture(self._result(0))
        self.assertIn("No bids yet", message)
        self.assertNotIn("expect ~", message)

    def test_other_platforms_and_unknown_bids_show_nothing(self):
        self.assertNotIn("expect ~", self._send_and_capture(self._result(7, platform="ebay")))
        result = self._result(7)
        result.pop("bid_count")
        message = self._send_and_capture(result)
        self.assertNotIn("expect ~", message)
        self.assertNotIn("No bids yet", message)


class SendAlertGolfDecisionLines(unittest.TestCase):
    """Golf alerts need club run / handedness evidence / brand / a verify
    line so the owner can decide bid-or-skip in seconds. These lines are
    formatting only and must never change delivery (which items alert)."""

    def _send_and_capture(self, result):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        captured = {}

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["message"] = data.decode("utf-8")
            return fake_resp

        with mock.patch("requests.post", side_effect=fake_post):
            m.send_alert(result)
        return captured["message"]

    def test_club_run_title_handedness_and_brand_all_confirmed(self):
        result = {
            "listing": {
                "title": "Titleist AP2 5-PW Steel Shaft Irons RH",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 120.0,
            "golf_identified_brand": "Titleist AP2",
        }
        message = self._send_and_capture(result)
        self.assertIn("5-PW (6 clubs)", message)
        self.assertIn("RH: title confirms", message)
        self.assertIn("AI ID: Titleist AP2", message)
        self.assertNotIn("verify:", message)

    def test_unconfirmed_handedness_and_brand_produce_verify_line(self):
        result = {
            "listing": {
                "title": "Golf Iron Set 6-PW",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 80.0,
        }
        message = self._send_and_capture(result)
        self.assertIn("verify: handedness, brand/model", message)
        self.assertNotIn("RH: title confirms", message)
        self.assertNotIn("AI ID:", message)

    def test_ai_photo_confirmed_handedness_shown(self):
        result = {
            "listing": {
                "title": "Golf Iron Set 6-PW",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 80.0,
            "golf_handedness_confirmed": True,
        }
        message = self._send_and_capture(result)
        self.assertIn("RH: AI photo confirmed", message)
        self.assertIn("verify: brand/model", message)

    def test_strong_rescue_handedness_has_second_look_suffix(self):
        result = {
            "listing": {
                "title": "Nike Slingshot Iron Set 4-PW",
                "itemWebUrl": "https://x",
                "platform": "shopgoodwill",
            },
            "category": "golf-equipment",
            "price": 35.5,
            "golf_identified_brand": "Nike",
            "golf_handedness_confirmed": True,
            "golf_handedness_source": "strong-second-look",
        }
        message = self._send_and_capture(result)
        self.assertIn("RH: AI photo confirmed (second look)", message)

    def test_shadow_left_disagreement_is_visible_verify_note(self):
        result = {
            "listing": {
                "title": "Callaway Rogue Iron Set 5-PW RH",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 120.0,
            "golf_identified_brand": "Callaway",
            "golf_strong_left_handed_warning": True,
        }
        message = self._send_and_capture(result)
        self.assertIn("RH: title confirms", message)
        self.assertIn("verify: strong model thinks LEFT-handed", message)

    def test_senior_and_ladies_flex_are_visible_verify_notes_not_blocks(self):
        for flex_text, expected, shaft in (
            ("Senior A-Flex Graphite", "shaft flex Senior/A-flex", "Senior / Graphite"),
            ("Ladies L-Flex Steel", "shaft flex Ladies/L-flex", "Ladies / Steel"),
        ):
            result = {
                "listing": {
                    "title": f"Callaway Rogue 5-PW RH {flex_text}",
                    "itemWebUrl": "https://x",
                    "platform": "ebay",
                },
                "category": "golf-equipment",
                "price": 120.0,
                "golf_identified_brand": "Callaway",
            }
            with self.subTest(flex_text=flex_text):
                message = self._send_and_capture(result)
                self.assertIn(f"verify: {expected}", message)
                self.assertIn(f"shaft: {shaft}", message)
                self.assertIsNone(m.golf_condition_spec_reason(result))

    def test_shaft_flex_and_material_parse_from_title_or_description(self):
        fixtures = (
            (
                {"title": "Titleist AP2 5-PW S Flex Steel Shafts RH"},
                "Stiff / Steel",
            ),
            (
                {
                    "title": "Callaway Rogue 5-PW RH Iron Set",
                    "description": "Fitted with graphite shafts, Flex R.",
                },
                "Regular / Graphite",
            ),
            (
                {"title": "Mizuno JPX 921 5-PW RH S Shaft"},
                "Stiff",
            ),
            (
                {"title": "Ping G400 5-PW RH R Shaft"},
                "Regular",
            ),
        )
        for listing_text, expected in fixtures:
            result = {
                "listing": {
                    **listing_text,
                    "itemWebUrl": "https://x",
                    "platform": "ebay",
                },
                "category": "golf-equipment",
                "price": 120.0,
                "golf_identified_brand": "Mainstream brand",
            }
            with self.subTest(listing_text=listing_text):
                self.assertIn(
                    f"shaft: {expected}", self._send_and_capture(result)
                )

        wedge_s = {
            "listing": {
                "title": "Callaway Rogue Irons 5-PW,S RH",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 120.0,
            "golf_identified_brand": "Callaway",
        }
        self.assertNotIn("\nshaft:", self._send_and_capture(wedge_s))

    def test_golf_value_line_replaces_resale_margin_wording(self):
        result = {
            "listing": {
                "title": "Callaway Rogue 5-PW Regular Graphite RH",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 190.0,
            "item_price": 170.0,
            "shipping_cost": 9.25,
            "estimated_resale_value": 300.0,
            "deal_rating": "Great Deal",
            "discount_pct": 37,
            "golf_identified_brand": "Callaway",
        }
        message = self._send_and_capture(result)
        self.assertIn(
            "typical used price ~$300 (AI estimate) vs asking $170", message
        )
        self.assertEqual(message.count("typical used price"), 1)
        self.assertNotIn("under resale", message)
        self.assertNotIn("resale ~$", message)
        self.assertNotIn("\nGreat Deal", message)

    def test_golf_alert_drops_stale_flip_label(self):
        result = {
            "listing": {
                "title": "Golf Iron Set 6-PW",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "profile": "fast",
            "price": 80.0,
        }
        message = self._send_and_capture(result)
        self.assertNotIn("fast-flip", message)
        self.assertNotIn("slow-flip", message)

    def test_absolute_ceiling_alert_is_good_price_not_steal_framing(self):
        result = {
            "listing": {
                "title": "Callaway Rogue CF18 4-9 Irons Right Handed",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 190.0,
            "item_price": 170.0,
            "shipping_cost": 9.25,
            "estimated_resale_value": 150.0,
            "deal_rating": "Marginal",
            "discount_pct": -27,
            "golf_identified_brand": "Callaway",
            "golf_delivery_path": "modern-set-under-200",
        }
        message = self._send_and_capture(result)
        self.assertIn("GOOD PRICE: modern set under $225 landed", message)
        self.assertIn("absolute ceiling, not the steal test", message)
        self.assertIn(
            "typical used price ~$150 (AI estimate) vs asking $170", message
        )
        self.assertNotIn("under resale", message)
        self.assertNotIn("\nMarginal", message)

    def test_catalog_steal_leads_with_model_relative_value_line(self):
        result = {
            "listing": {
                "title": "TaylorMade P790 Iron Set 4-PW Right Handed",
                "itemWebUrl": "https://x",
                "platform": "ebay",
            },
            "category": "golf-equipment",
            "price": 330.0,
            "item_price": 311.32,
            "shipping_cost": 0.0,
            "golf_catalog_key": "taylormade p790",
            "golf_catalog_piece_count": 7,
            "golf_catalog_value": 600.0,
            "golf_steal_ratio": 0.55,
            "golf_delivery_path": "catalog-steal",
        }
        message = self._send_and_capture(result)
        self.assertEqual(
            message.splitlines()[0],
            "STEAL 45% off: taylormade p790 7pc - $330 landed vs ~$600 typical",
        )
        self.assertEqual(m.alert_urgency(result)[0], 4)

    def test_non_golf_alert_keeps_flip_label(self):
        result = {
            "listing": {"title": "Canali Suit", "itemWebUrl": "https://x", "platform": None},
            "profile": "fast",
            "price": 100.0,
        }
        message = self._send_and_capture(result)
        self.assertIn("[fast-flip]", message)


class AlertUrgencyTests(unittest.TestCase):
    def test_ending_soon_auction_is_max_priority_regardless_of_brand(self):
        priority, tags = m.alert_urgency({
            "is_ending_soon_auction": True,
            "brand_tier": "standard",
            "profile": "slow",
        })
        self.assertEqual(priority, 5)
        self.assertIn("alarm_clock", tags)

    def test_verified_extreme_discount_is_max_priority(self):
        self.assertEqual(m.alert_urgency({
            "discount_pct": 0.76, "price_confidence": "high", "profile": "slow",
        })[0], 5)

    def test_high_confidence_great_fast_deal_is_high_priority(self):
        self.assertEqual(m.alert_urgency({
            "deal_rating": "Great Deal", "discount_pct": 0.55,
            "price_confidence": "high", "profile": "fast",
        })[0], 4)

    def test_medium_confidence_golf_great_deal_is_high_priority(self):
        priority, tags = m.alert_urgency({
            "category": "golf-equipment",
            "deal_rating": "Great Deal",
            "discount_pct": 55,
            "price_confidence": "medium",
            "profile": "fast",
        })
        self.assertEqual(priority, 4)
        self.assertIn("fire", tags)

    def test_medium_confidence_non_golf_great_deal_keeps_existing_priority(self):
        self.assertEqual(m.alert_urgency({
            "category": "watches",
            "deal_rating": "Great Deal",
            "discount_pct": 55,
            "price_confidence": "medium",
            "profile": "fast",
        })[0], 3)

    def test_ordinary_slow_flip_stays_normal_priority(self):
        self.assertEqual(m.alert_urgency({
            "deal_rating": "Good Deal", "discount_pct": 0.35,
            "price_confidence": "medium", "profile": "slow",
        })[0], 3)

    def test_whole_number_one_percent_discount_is_not_max_priority(self):
        # Production always stores discount_pct as compute_deal_rating()'s
        # round(x * 100) whole-number percent, so a real 1% discount is the
        # literal int 1 - not the fraction 0.01. `discount > 1` let that
        # slip through unnormalized and get read as a 100% discount (max
        # "fire" priority). Must normalize at exactly 1, not only above it.
        priority, _tags = m.alert_urgency({
            "deal_rating": "Marginal", "discount_pct": 1,
            "price_confidence": "medium", "profile": "slow",
        })
        self.assertNotEqual(priority, 5)


class QuietHoursTests(unittest.TestCase):
    def _quiet_patch(self):
        return (
            mock.patch.object(m, "OWNER_TIMEZONE", "America/New_York"),
            mock.patch.object(m, "QUIET_HOURS_START", "23:00"),
            mock.patch.object(m, "QUIET_HOURS_END", "07:00"),
        )

    def test_cross_midnight_window_uses_owner_timezone(self):
        patches = self._quiet_patch()
        with patches[0], patches[1], patches[2]:
            self.assertTrue(m.is_quiet_hours(datetime(2026, 9, 1, 4, 30, tzinfo=timezone.utc)))  # 00:30 ET
            self.assertFalse(m.is_quiet_hours(datetime(2026, 9, 1, 13, 0, tzinfo=timezone.utc)))  # 09:00 ET

    def test_only_nonurgent_slow_alerts_queue(self):
        quiet_now = datetime(2026, 9, 1, 4, 30, tzinfo=timezone.utc)
        patches = self._quiet_patch()
        with patches[0], patches[1], patches[2]:
            self.assertTrue(m.should_queue_quiet_alert({"profile": "slow"}, quiet_now))
            self.assertFalse(m.should_queue_quiet_alert({"profile": "fast"}, quiet_now))
            self.assertFalse(m.should_queue_quiet_alert({"profile": "slow", "brand_tier": "grab_on_sight"}, quiet_now))
            self.assertFalse(m.should_queue_quiet_alert({"profile": "slow", "is_ending_soon_auction": True}, quiet_now))
            self.assertFalse(m.should_queue_quiet_alert({
                "profile": "slow", "discount_pct": 0.8, "price_confidence": "high",
            }, quiet_now))

    def test_queue_survives_reload_and_flush_logs_and_marks_seen_only_after_send(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        queue_path = tmpdir / "quiet_alert_queue.json"
        log_path = tmpdir / "alerts_log.jsonl"
        db_path = str(tmpdir / "seen.db")
        activity_path = tmpdir / "search_activity.json"
        result = {
            "listing": {
                "itemId": "ebay:quiet-1", "title": "Slow Canali Suit",
                "itemWebUrl": "https://example.test/quiet-1",
                "price": {"value": 80.0, "currency": "USD"},
            },
            "verdict": "REVIEW", "profile": "slow", "price": 90.0,
            "search_id": "tailoring-canali-suit", "category": "tailoring",
            "search_query": "canali suit",
        }
        with mock.patch.object(m, "DB_PATH", db_path), \
             mock.patch.object(m, "QUIET_ALERT_QUEUE_PATH", queue_path), \
             mock.patch.object(m, "ALERTS_LOG_PATH", log_path), \
             mock.patch.object(m, "SEARCH_ACTIVITY_STATE_PATH", activity_path):
            conn = m.init_db()
            self.assertTrue(m.enqueue_quiet_alert(result, datetime(2026, 9, 1, 4, tzinfo=timezone.utc)))
            self.assertEqual(len(m.load_quiet_alert_queue()), 1)
            self.assertFalse(log_path.exists(), "queue time must not write a delivered alert record")
            self.assertTrue(m.is_new(conn, result["listing"]["itemId"]), "queue time must not mark seen")
            with mock.patch.object(m, "send_alert") as send:
                delivered = m.flush_quiet_alert_queue(
                    conn, datetime(2026, 9, 1, 13, tzinfo=timezone.utc)
                )
            self.assertEqual(delivered, 1)
            send.assert_called_once()
            self.assertEqual(m.load_quiet_alert_queue(), [])
            self.assertFalse(m.is_new(conn, result["listing"]["itemId"]))
            record = json.loads(log_path.read_text(encoding="utf-8"))
            self.assertTrue(record["delivered"])
            self.assertEqual(record["disposition_code"], "DELIVERED")
            conn.close()

    def test_failed_morning_delivery_remains_persisted_and_unseen(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        result = {
            "listing": {"itemId": "quiet-fail", "title": "Queued item", "price": {"value": 10}},
            "verdict": "REVIEW", "profile": "slow", "price": 11.0,
        }
        with mock.patch.object(m, "DB_PATH", str(tmpdir / "seen.db")), \
             mock.patch.object(m, "QUIET_ALERT_QUEUE_PATH", tmpdir / "queue.json"), \
             mock.patch.object(m, "ALERTS_LOG_PATH", tmpdir / "log.jsonl"), \
             mock.patch.object(m, "SEARCH_ACTIVITY_STATE_PATH", tmpdir / "activity.json"):
            conn = m.init_db()
            m.enqueue_quiet_alert(result)
            with mock.patch.object(m, "send_alert", side_effect=RuntimeError("ntfy down")):
                self.assertEqual(m.flush_quiet_alert_queue(conn), 0)
            self.assertEqual(len(m.load_quiet_alert_queue()), 1)
            self.assertTrue(m.is_new(conn, "quiet-fail"))
            conn.close()

    def test_failed_queue_cleanup_does_not_redeliver_an_already_seen_item(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        result = {
            "listing": {
                "itemId": "quiet-cleanup-fail",
                "title": "Queued item",
                "price": {"value": 10},
            },
            "verdict": "REVIEW",
            "profile": "slow",
            "price": 11.0,
        }
        with mock.patch.object(m, "DB_PATH", str(tmpdir / "seen.db")), \
             mock.patch.object(m, "QUIET_ALERT_QUEUE_PATH", tmpdir / "queue.json"), \
             mock.patch.object(m, "ALERTS_LOG_PATH", tmpdir / "log.jsonl"), \
             mock.patch.object(m, "SEARCH_ACTIVITY_STATE_PATH", tmpdir / "activity.json"):
            conn = m.init_db()
            self.assertTrue(m.enqueue_quiet_alert(result))
            with mock.patch.object(m, "send_alert") as send, \
                 mock.patch.object(m, "save_quiet_alert_queue", return_value=False), \
                 mock.patch.object(m, "notify_bot_down") as notify:
                # This is a morning-flush test; pin morning explicitly so it
                # does not fail merely because pytest is run during the
                # configured 23:00-07:00 owner-time quiet window.
                morning = datetime(2026, 9, 1, 13, tzinfo=timezone.utc)
                self.assertEqual(m.flush_quiet_alert_queue(conn, morning), 1)
                self.assertFalse(m.is_new(conn, "quiet-cleanup-fail"))
                # The disk row is deliberately still present because both
                # simulated cleanup writes failed. Seen state must prevent a
                # second external push while cleanup keeps retrying.
                self.assertEqual(m.flush_quiet_alert_queue(conn, morning), 0)
            send.assert_called_once_with(result)
            notify.assert_called_once()
            self.assertEqual(len(m.load_quiet_alert_queue()), 1)
            conn.close()


class EbaySoldCompsUrl(unittest.TestCase):
    """Feature 2 helper: build eBay's public sold/completed-listings search
    URL so the AI's resale/retail estimates are independently checkable in
    one tap (per explicit user instruction) - a normal no-auth results page,
    not an API call."""

    def test_normal_query_strips_exclusions_and_url_encodes(self):
        url = m.ebay_sold_comps_url("zenith watch -tv -radio -canteen")
        self.assertEqual(
            url,
            "https://www.ebay.com/sch/i.html?_nkw=zenith+watch&LH_Sold=1&LH_Complete=1",
        )

    def test_quoted_phrase_is_percent_encoded(self):
        url = m.ebay_sold_comps_url('ralph lauren "purple label"')
        self.assertEqual(
            url,
            "https://www.ebay.com/sch/i.html?_nkw=ralph+lauren+%22purple+label%22&LH_Sold=1&LH_Complete=1",
        )

    def test_empty_or_falsy_query_returns_none(self):
        self.assertIsNone(m.ebay_sold_comps_url(""))
        self.assertIsNone(m.ebay_sold_comps_url(None))
        self.assertIsNone(m.ebay_sold_comps_url("   "))


class ShopGoodwillClosingSoon(unittest.TestCase):
    """currentPrice on a live ShopGoodwill auction isn't a real number until
    bidding is basically over - per explicit user instruction, only surface
    an auction once it's close enough to closing that the current price is
    close to final. Contested auctions (numBids > 0) get an even tighter
    window - a bid war is the strongest signal the price isn't done moving."""

    def _fake_response(self, items):
        # search_shopgoodwill goes through scrapling's Fetcher.post (TLS-
        # impersonation, to get past ShopGoodwill's WAF fingerprint check -
        # see platforms.ShopGoodwillProxyScoping), not plain requests.post -
        # .status not .status_code/.ok, matching scrapling's Response shape.
        resp = mock.Mock()
        resp.status = 200
        resp.json.return_value = {"searchResults": {"items": items, "itemCount": len(items)}}
        return resp

    def _item(self, item_id, remaining, num_bids=0):
        return {
            "itemId": item_id, "title": f"item {item_id}", "currentPrice": 20.0,
            "remainingTime": remaining, "numBids": num_bids,
            "imageURL": "http://x/img.jpg", "sellerName": "seller",
        }

    def test_uncontested_uses_wide_window_contested_uses_narrow_window(self):
        items = [
            self._item(1, "45m", num_bids=0),   # too early, uncontested (>30)
            self._item(2, "20m", num_bids=0),   # in window, uncontested
            self._item(3, "20m", num_bids=3),   # too early once contested (>15)
            self._item(4, "10m", num_bids=3),   # in window, contested
        ]
        fake_fetcher = mock.MagicMock()
        fake_fetcher.post.return_value = self._fake_response(items)
        with mock.patch.dict("sys.modules", {"scrapling.fetchers": mock.MagicMock(Fetcher=fake_fetcher)}):
            listings, _count = p.search_shopgoodwill({"query": "test watch"})
        surfaced_ids = {int(l["itemId"].split(":")[1]) for l in listings}
        self.assertEqual(surfaced_ids, {2, 4})


class GrailedBatching(unittest.TestCase):
    """172 sequential Algolia calls (86 enabled searches x 2 queries each)
    ate ~60s of the ~90s marketplace fetch budget - Grailed alone was
    eating two-thirds of it, which is why prefetch_marketplaces() needed a
    rotating start-offset just to spread which searches got cut off each
    run, rather than ever covering all of them. Batching replaces that with
    1-4 HTTP round trips total."""

    def test_batch_adapter_called_once_not_per_search(self):
        from datetime import datetime, timezone

        calls = []

        def fake_grailed_batch(saved_searches, deadline=None):
            calls.append(len(saved_searches))
            return {
                s["query"]: [{"itemId": f"grailed:{s['query']}", "title": s["query"], "seller": {}}]
                for s in saved_searches
            }

        def grailed_must_not_be_called_per_search(_saved_search):
            raise AssertionError("grailed must be dispatched via BATCH_ADAPTERS, not the per-task queue")

        orig_batch, orig_adapters = dict(p.BATCH_ADAPTERS), dict(p.ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        conn = sqlite3.connect(":memory:")
        conn.execute("CREATE TABLE marketplace_counts (platform TEXT, run_ts TEXT, count INTEGER)")
        conn.execute("CREATE TABLE marketplace_anomaly_notified (platform TEXT PRIMARY KEY, last_notified_ts TEXT)")
        try:
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["grailed"] = fake_grailed_batch
            p.ADAPTERS.clear()
            p.ADAPTERS["grailed"] = grailed_must_not_be_called_per_search
            p.ADAPTERS["poshmark"] = lambda s: (
                [{"itemId": f"poshmark:{s['query']}", "title": s["query"], "seller": {}}], 1
            )
            m.MARKETPLACES_ENABLED = ["grailed", "poshmark"]
            m.SAVED_SEARCHES = [
                {"query": "canali suit", "enabled": True, "platforms": ["grailed", "poshmark"]},
                {"query": "zegna sweater", "enabled": True, "platforms": ["grailed", "poshmark"]},
            ]
            result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual(calls, [2], "expected exactly one batch call covering both searches")
        for query in ("canali suit", "zegna sweater"):
            ids = {l["itemId"] for l in result.get(query, [])}
            self.assertIn(f"grailed:{query}", ids)
            self.assertIn(f"poshmark:{query}", ids)


class ScoutPrefetchIntegration(unittest.TestCase):
    def test_scout_listing_routes_to_best_matching_search_without_adapter(self):
        from datetime import datetime, timezone

        listing = p.make_listing("facebook", "123", "Titleist complete golf iron set", 175,
                                 "https://www.facebook.com/marketplace/item/123/")
        conn = sqlite3.connect(":memory:")
        old_searches, old_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            m.SAVED_SEARCHES = [
                {"query": "loro piana sweater", "enabled": True},
                {"query": "complete golf iron set -junior", "enabled": True, "platforms": ["facebook"]},
            ]
            m.MARKETPLACES_ENABLED = []
            with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[listing]), \
                 mock.patch.object(m.scout_queue, "scout_queue_has_data", return_value=True):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED = old_searches, old_enabled
        self.assertEqual(result, {"complete golf iron set -junior": [listing]})

    def test_explicit_scout_query_wins_over_title_word_overlap(self):
        listing = p.make_listing("facebook", "watch-1", "Rolex watch", 175,
                                 "https://www.facebook.com/marketplace/item/watch-1/")
        listing["_scout_search_query"] = "omega watch"
        conn = sqlite3.connect(":memory:")
        old_searches, old_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            m.SAVED_SEARCHES = [
                {"query": "rolex watch", "enabled": True, "platforms": ["facebook"]},
                {"query": "omega watch -strap", "enabled": True, "platforms": ["facebook"]},
            ]
            m.MARKETPLACES_ENABLED = []
            with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[listing]):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED = old_searches, old_enabled
        self.assertEqual(result, {"omega watch -strap": [listing]})

    def test_explicit_unknown_target_is_deferred_without_overlap_fallback(self):
        listing = p.make_listing("facebook", "watch-2", "Rolex watch", 175,
                                 "https://www.facebook.com/marketplace/item/watch-2/")
        listing["_scout_search_query"] = "deleted saved search"
        conn = sqlite3.connect(":memory:")
        old_searches, old_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            m.SAVED_SEARCHES = [{"query": "rolex watch", "enabled": True, "platforms": ["facebook"]}]
            m.MARKETPLACES_ENABLED = []
            with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[listing]):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED = old_searches, old_enabled
        self.assertEqual(result, {})

    def test_focus_defers_explicit_non_focus_scout_row_without_acknowledging_it(self):
        listing = p.make_listing(
            "facebook", "non-focus-driver", "TaylorMade RBZ Driver RH", 50,
            "https://www.facebook.com/marketplace/item/non-focus-driver/",
        )
        listing["_scout_search_query"] = "TaylorMade driver"
        focused = {
            "id": "golf-irons", "query": "golf irons set",
            "enabled": True, "platforms": ["facebook"],
        }
        non_focus = {
            "id": "golf-taylormade-driver", "query": "TaylorMade driver",
            "enabled": True, "platforms": ["facebook"],
        }
        conn = sqlite3.connect(":memory:")
        old_searches, old_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            m.SAVED_SEARCHES = [focused, non_focus]
            m.MARKETPLACES_ENABLED = []
            with mock.patch.object(m, "FOCUS_SEARCH_IDS", [focused["id"]]), \
                 mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[listing]), \
                 mock.patch.object(m.scout_queue, "remove_processed_scout_queue") as remove:
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED = old_searches, old_enabled
        self.assertEqual(result, {})
        remove.assert_not_called()

    def test_untagged_golf_club_range_uses_broad_set_not_weak_component_overlap(self):
        listing = p.make_listing(
            "facebook", "golf-range-1", "Cleaveland CG RED 3-PW + CG10 56", 250,
            "https://www.facebook.com/marketplace/item/golf-range-1/",
        )
        broad_query = (
            'golf club set -junior -youth -kids -ladies -womens '
            '-"left hand" -lefty -"left handed"'
        )
        conn = sqlite3.connect(":memory:")
        old_searches, old_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            m.SAVED_SEARCHES = [
                {
                    "id": "golf-golf-club-set", "query": broad_query,
                    "category": "golf-equipment", "enabled": True,
                    "platforms": ["facebook"],
                },
                {
                    "id": "golf-cleveland-rtx-wedge-56",
                    "query": "cleveland rtx wedge 56", "category": "golf-equipment",
                    "enabled": True, "platforms": ["facebook"],
                },
            ]
            m.MARKETPLACES_ENABLED = []
            with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[listing]):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), conn)
        finally:
            conn.close()
            m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED = old_searches, old_enabled
        self.assertEqual(result, {broad_query: [listing]})

    def test_golf_scout_fallback_rejects_non_golf_grouping_noise(self):
        searches = [{
            "id": "golf-golf-club-set", "query": "golf club set",
            "category": "golf-equipment", "enabled": True,
            "platforms": ["facebook"],
        }]
        self.assertIsNone(m.golf_scout_fallback_query(
            {"platform": "facebook", "title": "5pc Cast Iron Frying Pan Set"},
            searches,
        ))


class PaidAiSpendLedger(unittest.TestCase):
    def test_failed_mirror_claim_does_not_suppress_exhaustion_notification_forever(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            spend_path = root / "ai_spend.db"
            seen_path = root / "seen.db"
            event_key = "2026-09:10.000000"
            for path in (spend_path, seen_path):
                with closing(sqlite3.connect(path)) as ledger:
                    m._ensure_paid_ai_schema(ledger)
                    ledger.commit()
            with closing(sqlite3.connect(seen_path)) as ledger:
                ledger.execute(
                    "CREATE TRIGGER reject_budget_notification_claim "
                    "BEFORE INSERT ON ai_budget_exhaustion_notified "
                    "BEGIN SELECT RAISE(ABORT, 'simulated mirror write failure'); END"
                )
                ledger.commit()

            snapshot = {
                "event_key": event_key,
                "exhausted": True,
                "reserved_usd": 10.0,
                "cap_usd": 10.0,
                "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            }
            notifier = mock.Mock(return_value=True)
            with mock.patch.object(m, "AI_SPEND_DB_PATH", str(spend_path)), \
                 mock.patch.object(m, "DB_PATH", str(seen_path)), \
                 mock.patch.object(m, "_send_ntfy_notice", notifier):
                first_sent = m._notify_paid_ai_budget_exhausted_once(snapshot)
                with closing(sqlite3.connect(seen_path)) as ledger:
                    ledger.execute("DROP TRIGGER reject_budget_notification_claim")
                    ledger.commit()
                second_sent = m._notify_paid_ai_budget_exhausted_once(snapshot)

            self.assertFalse(first_sent)
            self.assertTrue(
                second_sent,
                "a failed mirror write must release the first claim so the next run can alert",
            )
            notifier.assert_called_once()
            for path in (spend_path, seen_path):
                with closing(sqlite3.connect(path)) as ledger:
                    claimed = ledger.execute(
                        "SELECT 1 FROM ai_budget_exhaustion_notified WHERE event_key = ?",
                        (event_key,),
                    ).fetchone()
                self.assertIsNotNone(claimed)

    def test_ledger_is_independent_of_seen_db_and_remains_fail_closed(self):
        tempdir = pathlib.Path(tempfile.mkdtemp())
        seen_path = tempdir / "seen.db"
        spend_path = tempdir / "ai_spend.db"
        # This test is about the legacy-ledger migration path specifically,
        # so it patches its own historical $18 fixture rather than depending
        # on config.json's operator-controlled live ceiling.
        with mock.patch.object(m, "DB_PATH", str(seen_path)), \
             mock.patch.object(m, "AI_SPEND_DB_PATH", str(spend_path)), \
             mock.patch.object(m, "AI_PAID_MONTHLY_BUDGET_USD", 18.0):
            conn = m.init_db()
            conn.close()
            seen_db = sqlite3.connect(seen_path)
            try:
                tables = seen_db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='ai_paid_spend'"
                ).fetchall()
            finally:
                seen_db.close()
            self.assertEqual(tables, [])

            month = datetime.now(timezone.utc).strftime("%Y-%m")
            legacy = sqlite3.connect(seen_path)
            try:
                legacy.execute(
                    "CREATE TABLE ai_paid_spend "
                    "(month TEXT PRIMARY KEY, reserved_usd REAL NOT NULL, calls INTEGER NOT NULL)"
                )
                legacy.execute("INSERT INTO ai_paid_spend VALUES (?, ?, ?)", (month, 10.0, 1))
                legacy.commit()
            finally:
                legacy.close()
            self.assertTrue(m._reserve_paid_ai_spend(8.0), "legacy reservations must migrate")
            seen_path.unlink()
            self.assertFalse(m._reserve_paid_ai_spend(m.AI_PAID_TEXT_RESERVATION_USD))

            with sqlite3.connect(spend_path) as ledger:
                reserved, calls = ledger.execute(
                    "SELECT reserved_usd, calls FROM ai_paid_spend"
                ).fetchone()
            self.assertAlmostEqual(reserved, m.AI_PAID_MONTHLY_BUDGET_USD)
            self.assertEqual(calls, 2)

    def test_full_legacy_ledger_is_persisted_when_new_reservation_is_rejected(self):
        # Same rationale as test_ledger_is_independent_of_seen_db_and_
        # remains_fail_closed above: patch an isolated historical fixture so
        # this "ledger already full" scenario does not depend on live config.
        tempdir = pathlib.Path(tempfile.mkdtemp())
        seen_path = tempdir / "seen.db"
        spend_path = tempdir / "ai_spend.db"
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        test_budget = 18.0
        with sqlite3.connect(seen_path) as legacy:
            legacy.execute(
                "CREATE TABLE ai_paid_spend "
                "(month TEXT PRIMARY KEY, reserved_usd REAL NOT NULL, calls INTEGER NOT NULL)"
            )
            legacy.execute(
                "INSERT INTO ai_paid_spend VALUES (?, ?, ?)",
                (month, test_budget, 99),
            )

        with mock.patch.object(m, "DB_PATH", str(seen_path)), \
             mock.patch.object(m, "AI_SPEND_DB_PATH", str(spend_path)), \
             mock.patch.object(m, "AI_PAID_MONTHLY_BUDGET_USD", test_budget):
            self.assertFalse(m._reserve_paid_ai_spend(m.AI_PAID_TEXT_RESERVATION_USD))
            with sqlite3.connect(spend_path) as ledger:
                reserved, calls = ledger.execute(
                    "SELECT reserved_usd, calls FROM ai_paid_spend WHERE month = ?", (month,)
                ).fetchone()
            self.assertEqual(reserved, m.AI_PAID_MONTHLY_BUDGET_USD)
            self.assertEqual(calls, 99)


class MarketplaceAnomalyDetection(unittest.TestCase):
    """The bot has gone completely silent before: a scraper's JSON shape
    drifted (a renamed field), it returned 0 listings for hours, and nobody
    noticed until a manual check. prefetch_marketplaces() records per-run
    counts per platform and must ntfy-alert on a real collapse - exactly
    once, only once there's history, only if it hasn't already notified
    recently, and never on a healthy run."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.conn = sqlite3.connect(f"{self.tmpdir}/test.db")
        self.conn.execute("CREATE TABLE marketplace_counts (platform TEXT, run_ts TEXT, count INTEGER)")
        self.conn.execute("CREATE TABLE marketplace_anomaly_notified (platform TEXT PRIMARY KEY, last_notified_ts TEXT)")
        # These tests pin single-run detection; the repeat rule has its own test.
        patcher = mock.patch.object(m, "MARKETPLACE_ANOMALY_REQUIRE_REPEAT", False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.conn.close()

    def test_one_sick_run_waits_for_the_next_before_paging(self):
        self._seed_history("vinted", [100] * 10)
        now = datetime.now(timezone.utc)
        sick = {"vinted": {"requests": 20, "rate_limits": 5}}
        with mock.patch.object(m, "MARKETPLACE_ANOMALY_REQUIRE_REPEAT", True), \
                mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(self.conn, now, ["vinted"], {"vinted": 100}, health=sick)
            mock_notify.assert_not_called()
            # A healthy run in between clears the pending blip.
            m._check_marketplace_anomalies(
                self.conn, now + timedelta(minutes=5), ["vinted"], {"vinted": 100}
            )
            m._check_marketplace_anomalies(
                self.conn, now + timedelta(minutes=10), ["vinted"], {"vinted": 100}, health=sick
            )
            mock_notify.assert_not_called()
            m._check_marketplace_anomalies(
                self.conn, now + timedelta(minutes=15), ["vinted"], {"vinted": 100}, health=sick
            )
            mock_notify.assert_called_once()

    def _seed_history(self, platform, counts):
        """Insert prior-run rows for a platform, newest last, all strictly
        before 'now' so they count as history for the current run."""
        m._ensure_marketplace_health_columns(self.conn)
        base = datetime.now(timezone.utc) - timedelta(minutes=10)
        for i, c in enumerate(counts):
            ts = (base - timedelta(minutes=i * 5)).isoformat()
            self.conn.execute(
                "INSERT INTO marketplace_counts "
                "(platform, run_ts, count, request_count) VALUES (?, ?, ?, ?)",
                (platform, ts, c, 1),
            )
        self.conn.commit()

    def _run_prefetch(self, platform, listings_per_search):
        """Drive a real prefetch_marketplaces() for one platform that returns
        exactly `listings_per_search` listings per search; returns the mocked
        notify_bot_down for assertions."""
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS[platform] = lambda s: (
                [{"itemId": f"{platform}:{i}", "title": "test item", "seller": {}} for i in range(listings_per_search)],
                listings_per_search,
            )
            m.MARKETPLACES_ENABLED = [platform]
            m.SAVED_SEARCHES = [
                {"query": "test watch", "enabled": True, "platforms": [platform]}
            ]
            with mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
            return mock_notify
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

    def test_zero_count_drop_with_history_notifies_once(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        mock_notify = self._run_prefetch("poshmark", 0)
        mock_notify.assert_called_once()
        msg = mock_notify.call_args[0][0]
        self.assertIn("poshmark", msg)
        self.assertIn("0 listings", msg)
        self.assertIn("baseline ~45", msg)

    def test_not_enough_history_never_notifies_even_on_zero(self):
        self._seed_history("poshmark", [45, 48, 47])  # only 3 prior rows < 5
        mock_notify = self._run_prefetch("poshmark", 0)
        mock_notify.assert_not_called()

    def test_already_notified_within_suppression_window_does_not_notify_again(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        self.conn.execute(
            "INSERT INTO marketplace_anomaly_notified (platform, last_notified_ts) VALUES (?, ?)",
            ("poshmark", (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()),
        )
        self.conn.commit()
        mock_notify = self._run_prefetch("poshmark", 0)
        mock_notify.assert_not_called()

    def test_notified_seven_hours_ago_still_suppressed_under_widened_window(self):
        # Real live complaint: several platforms each independently able to
        # trip this check meant a fresh "[ALERT-BOT DOWN]" ping roughly
        # every 10-20 minutes with the old 6h-per-platform window, since
        # each platform's suppression timer is independent. Widened to
        # MARKETPLACE_ANOMALY_SUPPRESS_HOURS (24) - 7h ago must now still
        # be suppressed, where it would have re-fired under the old 6h.
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        self.conn.execute(
            "INSERT INTO marketplace_anomaly_notified (platform, last_notified_ts) VALUES (?, ?)",
            ("poshmark", (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat()),
        )
        self.conn.commit()
        mock_notify = self._run_prefetch("poshmark", 0)
        mock_notify.assert_not_called()

    def test_notified_more_than_a_day_ago_notifies_again(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        self.conn.execute(
            "INSERT INTO marketplace_anomaly_notified (platform, last_notified_ts) VALUES (?, ?)",
            ("poshmark", (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()),
        )
        self.conn.commit()
        mock_notify = self._run_prefetch("poshmark", 0)
        mock_notify.assert_called_once()

    def test_normal_run_in_line_with_baseline_never_notifies(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        mock_notify = self._run_prefetch("poshmark", 45)
        mock_notify.assert_not_called()

    def test_gradual_decline_compares_against_full_seven_day_median(self):
        now = datetime.now(timezone.utc)
        # A trailing-20 baseline would have drifted down to ~295 and treated
        # 200 as normal. The seven-day reference remains anchored at 1000.
        for index in range(60):
            self.conn.execute(
                "INSERT INTO marketplace_counts (platform, run_ts, count) VALUES (?, ?, ?)",
                ("vinted", (now - timedelta(hours=index + 2)).isoformat(), 1000),
            )
        for index, count in enumerate(range(390, 190, -10)):
            self.conn.execute(
                "INSERT INTO marketplace_counts (platform, run_ts, count) VALUES (?, ?, ?)",
                ("vinted", (now - timedelta(minutes=(index + 1) * 5)).isoformat(), count),
            )
        self.conn.commit()

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn, now, ["vinted"], {"vinted": 200}
            )

        mock_notify.assert_called_once()
        self.assertIn("fixed 7-day median baseline ~1000", mock_notify.call_args[0][0])

    def test_healthy_count_but_five_429s_is_unhealthy(self):
        self._seed_history("vinted", [100] * 10)
        now = datetime.now(timezone.utc)
        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["vinted"],
                {"vinted": 100},
                health={"vinted": {"requests": 20, "rate_limits": 5}},
            )
        mock_notify.assert_called_once()
        self.assertIn("5 HTTP 429", mock_notify.call_args[0][0])

    def test_count_collapse_is_normalized_by_logical_search_volume(self):
        now = datetime.now(timezone.utc)
        # Ten listings per logical request is stable. The current run only
        # covered two requests, so its aggregate 20 is below half the old raw
        # baseline of 100 even though scraper yield is perfectly healthy.
        # This is the exact variable-coverage shape behind clean Poshmark runs
        # being called collapsed.
        m._ensure_marketplace_health_columns(self.conn)
        for index in range(10):
            self.conn.execute(
                "INSERT INTO marketplace_counts "
                "(platform, run_ts, count, request_count) VALUES (?, ?, ?, ?)",
                (
                    "poshmark",
                    (now - timedelta(minutes=(index + 1) * 5)).isoformat(),
                    100,
                    10,
                ),
            )
        self.conn.commit()

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["poshmark"],
                {"poshmark": 20},
                health={"poshmark": {"requests": 2}},
            )
        mock_notify.assert_not_called()

    def test_real_per_request_yield_collapse_still_notifies(self):
        now = datetime.now(timezone.utc)
        m._ensure_marketplace_health_columns(self.conn)
        for index in range(10):
            self.conn.execute(
                "INSERT INTO marketplace_counts "
                "(platform, run_ts, count, request_count) VALUES (?, ?, ?, ?)",
                (
                    "poshmark",
                    (now - timedelta(minutes=(index + 1) * 5)).isoformat(),
                    100,
                    10,
                ),
            )
        self.conn.commit()

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["poshmark"],
                {"poshmark": 10},
                health={"poshmark": {"requests": 10}},
            )
        mock_notify.assert_called_once()
        self.assertIn("1.0/request", mock_notify.call_args[0][0])
        self.assertIn("baseline ~10.0/request", mock_notify.call_args[0][0])

    def test_deadline_incomplete_zero_is_not_reported_as_parser_collapse(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        now = datetime.now(timezone.utc)

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["poshmark"],
                {"poshmark": 0},
                health={
                    "poshmark": {
                        "requests": 0,
                        "completed_requests": 0,
                        "scheduled_requests": 33,
                    }
                },
            )

        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("deadline coverage only 0/33", message)
        self.assertIn("count-collapse comparison suppressed", message)
        self.assertNotIn("fixed 7-day median", message)
        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count "
            "FROM marketplace_counts WHERE platform = 'poshmark' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (0, 0, 33))

    def test_completed_zero_responses_still_detect_parser_shape_collapse(self):
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        now = datetime.now(timezone.utc)

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["poshmark"],
                {"poshmark": 0},
                health={
                    "poshmark": {
                        "requests": 33,
                        "completed_requests": 33,
                        "scheduled_requests": 33,
                    }
                },
            )

        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("0 listings across 33 request(s)", message)
        self.assertIn("fixed 7-day median", message)
        self.assertNotIn("deadline coverage", message)

    def test_circuit_open_history_is_excluded_from_future_baselines(self):
        now = datetime.now(timezone.utc)
        m._ensure_marketplace_health_columns(self.conn)
        for index in range(5):
            self.conn.execute(
                "INSERT INTO marketplace_counts "
                "(platform, run_ts, count, request_count, completed_request_count, "
                "scheduled_request_count, circuit_breaker_open) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "vinted",
                    (now - timedelta(hours=index + 1)).isoformat(),
                    100,
                    10,
                    10,
                    10,
                    0,
                ),
            )
        for index in range(7):
            self.conn.execute(
                "INSERT INTO marketplace_counts "
                "(platform, run_ts, count, request_count, completed_request_count, "
                "scheduled_request_count, circuit_breaker_open) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "vinted",
                    (now - timedelta(hours=index + 10)).isoformat(),
                    0,
                    10,
                    10,
                    10,
                    1,
                ),
            )
        self.conn.commit()

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["vinted"],
                {"vinted": 0},
                health={
                    "vinted": {
                        "requests": 10,
                        "completed_requests": 10,
                        "scheduled_requests": 10,
                    }
                },
            )

        mock_notify.assert_called_once()
        self.assertIn("baseline ~10.0/request", mock_notify.call_args[0][0])

    def test_circuit_open_suppresses_collapse_even_if_all_tasks_were_completed(self):
        self._seed_history("vinted", [300] * 10)
        self.conn.execute(
            "UPDATE marketplace_counts SET request_count = 3 WHERE platform = 'vinted'"
        )
        self.conn.commit()
        now = datetime.now(timezone.utc) + timedelta(seconds=1)

        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn,
                now,
                ["vinted"],
                {"vinted": 0},
                health={
                    "vinted": {
                        "requests": 3,
                        "completed_requests": 3,
                        "scheduled_requests": 3,
                        "circuit_breaker_open": 1,
                    }
                },
            )

        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("circuit-breaker cooldown active", message)
        self.assertIn("count-collapse comparison suppressed", message)
        self.assertNotIn("fixed 7-day median", message)

    def test_timeout_error_rate_and_garbage_signals_are_persisted(self):
        now = datetime.now(timezone.utc)
        health = {
            "poshmark": {
                "requests": 8,
                "errors": 2,
                "timeouts": 1,
                "raw_listings": 12,
                "known_garbage": 12,
            }
        }
        with mock.patch.object(m, "notify_bot_down") as mock_notify:
            m._check_marketplace_anomalies(
                self.conn, now, ["poshmark"], {"poshmark": 0}, health=health
            )
        message = mock_notify.call_args[0][0]
        self.assertIn("timeout", message)
        self.assertIn("2/8 request errors", message)
        self.assertIn("all 12 raw listings", message)
        recorded = self.conn.execute(
            "SELECT request_count, error_count, timeout_count, raw_count, garbage_count "
            "FROM marketplace_counts WHERE platform = 'poshmark' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (8, 2, 1, 12, 12))

    def test_successful_request_straddling_shared_budget_is_not_a_timeout(self):
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def slow_but_successful(_search):
            time.sleep(0.3)
            return ([{"itemId": "poshmark:late", "title": "test item", "seller": {}}], 1)

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["poshmark"] = slow_but_successful
            m.MARKETPLACES_ENABLED = ["poshmark"]
            m.SAVED_SEARCHES = [
                {"query": "test watch", "enabled": True, "platforms": ["poshmark"]}
            ]
            # Margin widened from 0.1s: on a loaded CI runner, scheduling
            # jitter around the 0.03s sleep could occasionally exceed a
            # too-tight 0.1s collection margin and flip this from "succeeded
            # late" to "timed out" - a flaky test, not a real code bug. 0.5s
            # keeps the same intent (real budget exceeded, worker still
            # collected) with real headroom for thread-scheduling variance.
            # Sweep 12-02: a 0.01s budget is under one Windows monotonic tick
            # (15.6 ms), so the worker sometimes saw the deadline as already
            # passed and never ran (2% flake). 0.2s budget / 0.3s worker keeps
            # the straddle with tick-safe numbers.
            with mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 0.2), \
                 mock.patch.object(m, "HTTP_TIMEOUT_MARGIN", 1.0), \
                 mock.patch.object(m, "notify_bot_down") as mock_notify:
                found = m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual([item["itemId"] for item in found["test watch"]], ["poshmark:late"])
        mock_notify.assert_not_called()
        recorded = self.conn.execute(
            "SELECT request_count, timeout_count, count FROM marketplace_counts "
            "WHERE platform = 'poshmark' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (1, 0, 1))

    def test_deadline_noops_are_not_counted_as_real_requests(self):
        """Workers used to dequeue until deadline + HTTP_TIMEOUT_MARGIN.

        _fetch_marketplace() immediately no-op'd after the real deadline, so
        every queued task drained during the margin became a fake successful
        zero.  That is the exact mechanism capable of producing production's
        Poshmark ``0 listings across 33 requests`` without 33 HTTP calls.
        """
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)  # rotation offset 0
        clock = {"now": 0.0}
        adapter_calls = []
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def crosses_fetch_deadline(saved_search):
            adapter_calls.append(saved_search["query"])
            clock["now"] = 1.1
            return ([{
                "itemId": f"poshmark:{saved_search['query']}",
                "title": "test item",
                "seller": {},
            }], 1)

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["poshmark"] = crosses_fetch_deadline
            m.MARKETPLACES_ENABLED = ["poshmark"]
            m.SAVED_SEARCHES = [
                {"query": f"test item {index}", "enabled": True,
                 "platforms": ["poshmark"]}
                for index in range(3)
            ]
            with mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 1), \
                 mock.patch.object(m, "HTTP_TIMEOUT_MARGIN", 10), \
                 mock.patch.object(m, "MARKETPLACE_WORKERS_PER_PLATFORM", 1), \
                 mock.patch.object(m.time, "monotonic", side_effect=lambda: clock["now"]), \
                 mock.patch.object(m, "notify_bot_down") as mock_notify:
                found = m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual(adapter_calls, ["test item 0"])
        self.assertEqual(len(found["test item 0"]), 1)
        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count, count "
            "FROM marketplace_counts WHERE platform = 'poshmark' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (1, 1, 3, 1))
        message = mock_notify.call_args[0][0]
        self.assertIn("deadline coverage only 1/3", message)
        self.assertIn("count-collapse comparison suppressed", message)

    def test_slow_platform_cannot_starve_another_platforms_private_lane(self):
        """Eight backed-off Vinted jobs previously occupied all eight shared
        workers, leaving a healthy Poshmark queue untouched until deadline."""
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)  # rotation offset 0
        release = threading.Event()
        slow_returned = threading.Event()
        slow_return_count = 0
        slow_return_lock = threading.Lock()
        poshmark_calls = []
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def blocked_vinted(_saved_search):
            nonlocal slow_return_count
            release.wait(timeout=1)
            with slow_return_lock:
                slow_return_count += 1
                if slow_return_count == 2:
                    slow_returned.set()
            return [], None

        def healthy_poshmark(saved_search):
            poshmark_calls.append(saved_search["query"])
            return ([{
                "itemId": f"poshmark:{saved_search['query']}",
                "title": "test item",
                "seller": {},
            }], 1)

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS.update({
                "vinted": blocked_vinted,
                "poshmark": healthy_poshmark,
            })
            m.MARKETPLACES_ENABLED = ["vinted", "poshmark"]
            m.SAVED_SEARCHES = [
                {"query": f"slow {index}", "enabled": True,
                 "platforms": ["vinted"]}
                for index in range(8)
            ] + [
                {"query": f"fast {index}", "enabled": True,
                 "platforms": ["poshmark"]}
                for index in range(2)
            ]
            with mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 0.04), \
                 mock.patch.object(m, "HTTP_TIMEOUT_MARGIN", 0.01), \
                 mock.patch.object(m, "MARKETPLACE_WORKERS_PER_PLATFORM", 2), \
                 mock.patch.object(p, "adapter_circuit_breaker_allows_calls", return_value=True), \
                 mock.patch.object(m, "notify_bot_down"):
                found = m.prefetch_marketplaces(now, self.conn)
        finally:
            release.set()
            slow_returned.wait(timeout=1)
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual(poshmark_calls, ["fast 0", "fast 1"])
        self.assertEqual(
            sum(len(found.get(query, [])) for query in poshmark_calls),
            2,
        )
        poshmark_health = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count "
            "FROM marketplace_counts WHERE platform = 'poshmark' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        vinted_health = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count "
            "FROM marketplace_counts WHERE platform = 'vinted' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(poshmark_health, (2, 2, 2))
        self.assertEqual(vinted_health, (2, 0, 8))

    def test_open_circuit_does_not_become_completed_zero_result_requests(self):
        self._seed_history("vinted", [100] * 10)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        adapter = mock.Mock(return_value=([], None))
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["vinted"] = adapter
            m.MARKETPLACES_ENABLED = ["vinted"]
            m.SAVED_SEARCHES = [
                {"query": f"test item {index}", "enabled": True,
                 "platforms": ["vinted"]}
                for index in range(3)
            ]
            with mock.patch.object(
                    p, "adapter_circuit_breaker_allows_calls", return_value=False), \
                    mock.patch.object(m, "notify_bot_down") as mock_notify:
                found = m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual(found, {})
        adapter.assert_not_called()
        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count, "
            "circuit_breaker_open, count FROM marketplace_counts "
            "WHERE platform = 'vinted' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (0, 0, 3, 1, 0))
        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("circuit-breaker cooldown active", message)
        self.assertIn("0/3 scheduled request(s) completed", message)
        self.assertNotIn("fixed 7-day median", message)

    def test_final_request_that_trips_circuit_is_marked_in_health(self):
        self._seed_history("vinted", [100] * 10)
        now = datetime.now(timezone.utc) + timedelta(seconds=1)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def trips_circuit(_search):
            p.logger.warning(
                "Vinted circuit breaker: persistent HTTP 429 after retry; backing off"
            )
            return [], None

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["vinted"] = trips_circuit
            m.MARKETPLACES_ENABLED = ["vinted"]
            m.SAVED_SEARCHES = [
                {"query": "test item", "enabled": True, "platforms": ["vinted"]}
            ]
            with mock.patch.object(
                    p, "adapter_circuit_breaker_allows_calls", return_value=True), \
                    mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count, "
            "circuit_breaker_open FROM marketplace_counts "
            "WHERE platform = 'vinted' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (1, 1, 1, 1))
        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("circuit-breaker cooldown active", message)
        self.assertNotIn("fixed 7-day median", message)

    def test_prefetch_captures_adapter_429_warning_count(self):
        self._seed_history("vinted", [45] * 10)
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def rate_limited_but_populated(_search):
            for _ in range(5):
                p.logger.warning("vinted rate limited (429) during test")
            return ([{"itemId": "vinted:1", "title": "test item", "seller": {}}] * 45, 45)

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["vinted"] = rate_limited_but_populated
            m.MARKETPLACES_ENABLED = ["vinted"]
            m.SAVED_SEARCHES = [
                {"query": "test watch", "enabled": True, "platforms": ["vinted"]}
            ]
            with mock.patch.object(
                    p, "adapter_circuit_breaker_allows_calls", return_value=True), \
                    mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        mock_notify.assert_called_once()
        self.assertIn("5 HTTP 429", mock_notify.call_args[0][0])
        rate_limits = self.conn.execute(
            "SELECT rate_limit_count FROM marketplace_counts "
            "WHERE platform = 'vinted' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(rate_limits, 5)

    def test_html_batch_error_denominator_counts_logical_search_requests(self):
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def partly_failed_batch(searches, deadline=None):
            p.logger.warning("depop request failed: one transient test failure")
            return {
                search["query"]: [
                    {"itemId": f"depop:{index}", "title": "test item", "seller": {}}
                ]
                for index, search in enumerate(searches[1:], start=1)
            }

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["depop"] = partly_failed_batch
            m.MARKETPLACES_ENABLED = ["depop"]
            m.SAVED_SEARCHES = [
                {"query": f"test item {index}", "enabled": True, "platforms": ["depop"]}
                for index in range(5)
            ]
            with mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        request_count, error_count = self.conn.execute(
            "SELECT request_count, error_count FROM marketplace_counts "
            "WHERE platform = 'depop' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual((request_count, error_count), (5, 1))
        mock_notify.assert_not_called()

    def test_html_batch_partial_snapshot_persists_truthful_coverage(self):
        """A real OfferUp/Depop batch can return at its deadline after only
        some sequential query requests.  Its plain result size cannot prove
        whether missing keys were empty responses or searches never run."""
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def partial_batch(_searches, deadline=None):
            return p._HtmlBatchResult(
                {
                    "test item 0": [
                        {"itemId": "depop:0", "title": "test item", "seller": {}}
                    ]
                },
                started_requests=2,
                completed_requests=1,
                scheduled_requests=4,
                deadline_truncated=True,
            )

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["depop"] = partial_batch
            m.MARKETPLACES_ENABLED = ["depop"]
            m.SAVED_SEARCHES = [
                {"query": f"test item {index}", "enabled": True, "platforms": ["depop"]}
                for index in range(4)
            ]
            with mock.patch.object(m, "notify_bot_down") as mock_notify:
                found = m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertEqual(len(found["test item 0"]), 1)
        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count, count "
            "FROM marketplace_counts WHERE platform = 'depop' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (2, 1, 4, 1))
        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("deadline coverage only 1/4", message)
        self.assertIn("count-collapse comparison suppressed", message)

    def test_html_batch_exception_does_not_invent_per_query_requests(self):
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def failed_batch(_searches, deadline=None):
            raise RuntimeError("failed before per-query progress was reported")

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["offerup"] = failed_batch
            m.MARKETPLACES_ENABLED = ["offerup"]
            m.SAVED_SEARCHES = [
                {"query": f"test item {index}", "enabled": True, "platforms": ["offerup"]}
                for index in range(4)
            ]
            with mock.patch.object(
                    p, "adapter_circuit_breaker_allows_calls", return_value=True), \
                    mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        recorded = self.conn.execute(
            "SELECT request_count, completed_request_count, scheduled_request_count, error_count "
            "FROM marketplace_counts WHERE platform = 'offerup' ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()
        self.assertEqual(recorded, (0, 0, 4, 1))
        mock_notify.assert_called_once()
        message = mock_notify.call_args[0][0]
        self.assertIn("deadline coverage only 0/4", message)
        self.assertIn("1/? request errors", message)

    def test_late_outer_worker_cannot_mutate_returned_results_or_counts(self):
        started = threading.Event()
        release = threading.Event()
        adapter_returned = threading.Event()
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def late_adapter(_search):
            started.set()
            release.wait(timeout=1)
            adapter_returned.set()
            return ([{"itemId": "poshmark:late", "title": "late item", "seller": {}}], 1)

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["poshmark"] = late_adapter
            m.MARKETPLACES_ENABLED = ["poshmark"]
            m.SAVED_SEARCHES = [
                {"query": "test item", "enabled": True, "platforms": ["poshmark"]}
            ]
            with mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 0.02), \
                 mock.patch.object(m, "HTTP_TIMEOUT_MARGIN", 0.01):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), self.conn)
        finally:
            release.set()
            adapter_returned.wait(timeout=1)
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertTrue(started.is_set())
        self.assertEqual(result, {})
        recorded = self.conn.execute(
            "SELECT count FROM marketplace_counts WHERE platform = 'poshmark' "
            "ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(recorded, 0)

    def test_late_outer_batch_worker_discards_private_batch_result(self):
        started = threading.Event()
        release = threading.Event()
        adapter_returned = threading.Event()
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED

        def late_batch(_searches, deadline=None):
            started.set()
            release.wait(timeout=1)
            adapter_returned.set()
            return {
                "test item": [
                    {"itemId": "grailed:late", "title": "late item", "seller": {}}
                ]
            }

        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["grailed"] = late_batch
            m.MARKETPLACES_ENABLED = ["grailed"]
            m.SAVED_SEARCHES = [
                {"query": "test item", "enabled": True, "platforms": ["grailed"]}
            ]
            with mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 0.02), \
                 mock.patch.object(m, "HTTP_TIMEOUT_MARGIN", 0.01):
                result = m.prefetch_marketplaces(datetime.now(timezone.utc), self.conn)
        finally:
            release.set()
            adapter_returned.wait(timeout=1)
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertTrue(started.is_set())
        self.assertEqual(result, {})
        recorded = self.conn.execute(
            "SELECT count FROM marketplace_counts WHERE platform = 'grailed' "
            "ORDER BY run_ts DESC LIMIT 1"
        ).fetchone()[0]
        self.assertEqual(recorded, 0)

    def test_batch_only_platform_zero_drop_notifies(self):
        """A platform that lives only in BATCH_ADAPTERS is absent from
        `active`, so anomaly checks must still cover every enabled platform."""
        self._seed_history("grailed", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        now = datetime.now(timezone.utc)
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.ADAPTERS["poshmark"] = lambda s: (
                [{"itemId": "poshmark:1", "title": "test item", "seller": {}} for _ in range(45)],
                45,
            )
            p.BATCH_ADAPTERS["grailed"] = lambda searches, deadline=None: {}  # silent collapse
            m.MARKETPLACES_ENABLED = ["poshmark", "grailed"]
            m.SAVED_SEARCHES = [
                {"query": "test watch", "enabled": True, "platforms": ["poshmark", "grailed"]}
            ]
            with mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(now, self.conn)
            mock_notify.assert_called_once()
            self.assertIn("grailed", mock_notify.call_args[0][0])
            self.assertIn("0 listings", mock_notify.call_args[0][0])
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

    def test_deadline_clamped_to_global_hard_stop_and_threaded_to_batch_adapter(self):
        # Regression for the deadline-composition finding: prefetch_
        # marketplaces() used to compute its own independent deadline (now
        # + MARKETPLACE_FETCH_BUDGET_SECONDS) with no awareness of the
        # global run deadline, and the batch adapters (OfferUp/Depop via
        # _run_html_batch) computed yet another independent one - both
        # layers could keep working well past the ~390s global stop.
        # run_hard_stop must clamp prefetch's own deadline AND be the exact
        # same absolute value threaded down into the batch adapter.
        received = {}

        def capturing_batch(_searches, deadline=None):
            received["deadline"] = deadline
            return {}

        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS["grailed"] = capturing_batch
            m.MARKETPLACES_ENABLED = ["grailed"]
            m.SAVED_SEARCHES = [
                {"query": "test item", "enabled": True, "platforms": ["grailed"]}
            ]
            # A global run deadline 5s out - much tighter than the real
            # multi-minute MARKETPLACE_FETCH_BUDGET_SECONDS default, so a
            # clamp failure would be caught (deadline would be minutes away
            # instead of ~5s).
            run_hard_stop = time.monotonic() + 5
            m.prefetch_marketplaces(
                datetime.now(timezone.utc), self.conn, run_hard_stop=run_hard_stop
            )
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        self.assertIsNotNone(received.get("deadline"))
        self.assertLessEqual(received["deadline"], run_hard_stop)

    def test_anomaly_persistence_skipped_once_global_deadline_has_passed(self):
        # If the global run deadline already expired by the time
        # prefetch_marketplaces() finishes (e.g. slow startup/gap-report
        # work, or a batch still wrapping up), it must not still write
        # fresh anomaly/count rows to SQLite as if the run were still live.
        self._seed_history("poshmark", [40, 45, 50, 45, 48, 42, 46, 44, 47, 43])
        orig_adapters, orig_batch = dict(p.ADAPTERS), dict(p.BATCH_ADAPTERS)
        orig_searches, orig_enabled = m.SAVED_SEARCHES, m.MARKETPLACES_ENABLED
        try:
            p.ADAPTERS.clear()
            p.BATCH_ADAPTERS.clear()
            # Would normally anomaly-notify (a real collapse to 0) if the
            # gate didn't skip persistence first.
            p.ADAPTERS["poshmark"] = lambda s: ([], 0)
            m.MARKETPLACES_ENABLED = ["poshmark"]
            m.SAVED_SEARCHES = [
                {"query": "test watch", "enabled": True, "platforms": ["poshmark"]}
            ]
            with mock.patch.object(m, "notify_bot_down") as mock_notify:
                m.prefetch_marketplaces(
                    datetime.now(timezone.utc), self.conn,
                    run_hard_stop=time.monotonic() - 1,  # already expired
                )
            mock_notify.assert_not_called()
        finally:
            p.ADAPTERS.clear()
            p.ADAPTERS.update(orig_adapters)
            p.BATCH_ADAPTERS.clear()
            p.BATCH_ADAPTERS.update(orig_batch)
            m.SAVED_SEARCHES = orig_searches
            m.MARKETPLACES_ENABLED = orig_enabled

        rows = self.conn.execute(
            "SELECT COUNT(*) FROM marketplace_counts WHERE platform = 'poshmark'"
        ).fetchone()[0]
        self.assertEqual(rows, 10, "no new count row should be written past the global deadline")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SaneAiPrice(unittest.TestCase):
    """The AI's JSON price fields were trusted as-is. Two real risks:
    a string ("$1,200") flows into clamp_watch_resale_estimate()'s numeric
    comparison and raises TypeError, killing the ENTIRE run since nothing
    catches it; and a negative value inverts compute_deal_rating()'s math
    - (-100 - 50) / -100 = +1.5 - fabricating a 150% "Steal" out of
    nonsense."""

    def test_parses_real_near_miss_formats(self):
        self.assertEqual(m._sane_ai_price(1200), 1200.0)
        self.assertEqual(m._sane_ai_price("$1,200"), 1200.0)
        self.assertEqual(m._sane_ai_price("1200 USD"), 1200.0)
        self.assertEqual(m._sane_ai_price("  950  "), 950.0)

    def test_rejects_values_that_are_not_a_usable_price(self):
        for bad in (None, True, -100, 0, "abc", "", "1.2.3", float("inf"), float("nan")):
            self.assertIsNone(m._sane_ai_price(bad), repr(bad))

    def test_negative_resale_can_no_longer_fabricate_a_steal(self):
        # The raw arithmetic really does produce a bogus Steal...
        self.assertEqual(m.compute_deal_rating(50, -100), ("Steal", 150))
        # ...so the sanitizer must stop it ever reaching that call.
        self.assertEqual(
            m.compute_deal_rating(50, m._sane_ai_price(-100)), (None, None)
        )

    def test_string_price_does_not_crash_the_watch_clamp(self):
        band = m.watch_price_band("Movado Museum Watch")
        self.assertIsNotNone(band)
        with self.assertRaises(TypeError):
            m.clamp_watch_resale_estimate("$1,200", band)
        self.assertEqual(
            m.clamp_watch_resale_estimate(m._sane_ai_price("$1,200"), band), band[2]
        )


class CircuitBreakerResilience(unittest.TestCase):
    """The breaker decides whether the bot talks to eBay at all for the
    next 30-120 minutes, and its state file is committed by the workflow
    on every run - so a partial write during a rebase/conflict is a real
    way to get a corrupt file. Two failure modes, both silent-total-outage
    shaped (the Aug 9 incident): a non-dict state crashed every caller via
    state.get(), and an absurd blocked_until_ts locked eBay out forever
    with no recovery path."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = pathlib.Path(self.tmpdir) / "state.json"
        self._orig = m.EBAY_RATE_LIMIT_STATE_PATH
        m.EBAY_RATE_LIMIT_STATE_PATH = self.path

    def tearDown(self):
        m.EBAY_RATE_LIMIT_STATE_PATH = self._orig

    def test_corrupt_or_non_dict_state_never_crashes(self):
        for bad in ("[1,2]", '"hello"', "42", "null", "{bad json"):
            self.path.write_text(bad, encoding="utf-8")
            self.assertTrue(m.ebay_circuit_breaker_allows_calls("tok"), bad)

    def test_absurd_lockout_does_not_block(self):
        # This test previously asserted the OPPOSITE (that the first run
        # stays blocked) and so encoded the bug: the old clamp blocked for
        # a fresh full backoff on EVERY run without persisting anything,
        # which is a permanent lockout. An impossible timestamp is corrupt
        # data, not a real cooldown, so the correct behavior is to clear
        # it and allow calls. See CircuitBreakerCorruptTimestampSelfHeals
        # for the repeated-run coverage that would have caught it.
        far_future = time.time() + 10 * 365 * 24 * 3600
        self.path.write_text(
            json.dumps({"blocked_until_ts": far_future, "consecutive_429_streak": 1}),
            encoding="utf-8",
        )
        self.assertTrue(m.ebay_circuit_breaker_allows_calls("tok"))

    def test_normal_expired_lockout_allows_calls_again(self):
        self.path.write_text(
            json.dumps({"blocked_until_ts": time.time() - 60, "consecutive_429_streak": 2}),
            encoding="utf-8",
        )
        self.assertTrue(m.ebay_circuit_breaker_allows_calls("tok"))

    def test_invalid_json_valid_streak_does_not_crash_429_handler(self):
        # Before the fix, a valid state object containing a string streak
        # reached `"bad" + 1` and raised TypeError while handling the 429.
        self.path.write_text(
            json.dumps({"blocked_until_ts": 0, "consecutive_429_streak": "bad"}),
            encoding="utf-8",
        )
        m._trip_ebay_circuit_breaker()
        state = m._read_ebay_rate_limit_state()
        self.assertEqual(state["consecutive_429_streak"], 1)
        self.assertGreater(state["blocked_until_ts"], time.time())


class PersistedJsonShapeResilience(unittest.TestCase):
    """JSON-valid scalars/lists must not crash readers that expect objects."""

    def test_token_cache_non_object_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / "token.json"
            path.write_text("[]", encoding="utf-8")
            with mock.patch.object(m, "TOKEN_CACHE_PATH", path):
                self.assertIsNone(m._read_cached_ebay_token())

    def test_quiet_queue_legacy_list_loads_and_scalar_fails_open(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / "quiet.json"
            with mock.patch.object(m, "QUIET_ALERT_QUEUE_PATH", path):
                path.write_text('[{"result":{"listing":{"itemId":"q1"}}}]', encoding="utf-8")
                self.assertEqual(m.quiet_queue_item_id(m.load_quiet_alert_queue()[0]), "q1")
                path.write_text('"bad-shape"', encoding="utf-8")
                self.assertEqual(m.load_quiet_alert_queue(), [])

    def test_search_activity_non_object_fails_open(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = pathlib.Path(tmpdir) / "activity.json"
            path.write_text("[]", encoding="utf-8")
            with mock.patch.object(m, "SEARCH_ACTIVITY_STATE_PATH", path):
                self.assertEqual(m.load_search_activity(), {})

    def test_weekly_digest_state_non_object_does_not_crash(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            digest_path = pathlib.Path(tmpdir) / "digest.json"
            spend_path = pathlib.Path(tmpdir) / "spend.db"
            digest_path.write_text("[]", encoding="utf-8")
            with mock.patch.object(m, "WEEKLY_DIGEST_STATE_PATH", digest_path), \
                 mock.patch.object(m, "AI_SPEND_DB_PATH", spend_path):
                weekly, total = m._weekly_ai_spend(
                    datetime(2026, 9, 22, tzinfo=timezone.utc)
                )
            self.assertEqual((weekly, total), (0.0, 0.0))


class TextAiDeadlineClamping(unittest.TestCase):
    def test_final_sanity_text_call_is_clamped_to_run_deadline(self):
        response = {
            "is_complete_item": True,
            "is_part_or_accessory": False,
            "reason": "ok",
        }
        with mock.patch.object(m.time, "monotonic", return_value=95.5), \
             mock.patch.object(
                 m, "_call_deepseek_text_json", return_value=response
             ) as text_call:
            result = m._deepseek_alert_sanity_check(
                {"title": "Complete item"}, {}, "other", hard_stop=100
            )
        self.assertEqual(result, response)
        self.assertEqual(text_call.call_args.kwargs["timeout"], 4.5)

    def test_second_opinion_text_call_is_clamped_to_run_deadline(self):
        response = {"estimated_resale_value": 100, "reasoning": "comps"}
        with mock.patch.object(m.time, "monotonic", return_value=48.25), \
             mock.patch.object(
                 m, "_call_deepseek_text_json", return_value=response
             ) as text_call:
            result = m._deepseek_second_opinion(
                {"title": "Item"}, {}, "other", hard_stop=50
            )
        self.assertEqual(result["estimated_resale_value"], 100.0)
        self.assertEqual(text_call.call_args.kwargs["timeout"], 1.75)


class RunIntegration(unittest.TestCase):
    """run() is the orchestrator every other function in this file feeds
    into, and until now it had ZERO direct tests - which is exactly where
    the two worst production bugs of the Aug 2026 session lived, both
    shipping green:

    (a) the loro piana/cucinelli and knitwear gate bars returned a
        PERMANENT "below Steal" rejection for the pre-AI state
        (deal_rating None, meaning "not checked yet"), so PASS 3's
        pre-AI skip discarded and mark_seen'd every Loro Piana /
        Brunello Cucinelli / knitwear candidate before a single photo was
        ever looked at. Every unit test of the gate passed - none of them
        exercised the pre-AI state through the code path that acts on it.

    (b) review_candidates became a dict keyed by item_id (to dedupe an
        item arriving from both a brand search and the auction lane), but
        one line still iterated it as a list of dicts - an AttributeError
        that kills the entire run. Nothing caught it because run() was
        never called by anything but production.

    So these call the REAL run() with only its outer edges mocked: eBay,
    Gemini, ntfy, the gap report, and the three state files. Everything
    between - PASS 1's free filters, PASS 2's priority sort, PASS 3's
    budget/gate/alert logic - is the code under test."""

    # A real eBay Browse API item_summary, trimmed to the fields
    # search_ebay() actually parses (shape copied from a live response and
    # from the records in alerts_log.jsonl).
    def _ebay_item(self, item_id, title, price, *, seller="mensweardepot",
                   feedback_score=1204, feedback_pct="99.4", shipping=0.0):
        end_date = datetime.now(timezone.utc) + timedelta(hours=72)
        return m._attach_seller_feedback({
            "itemId": item_id,
            "title": title,
            "price": {"value": f"{price:.2f}", "currency": "USD"},
            "itemWebUrl": f"https://www.ebay.com/itm/{item_id.split('|')[1]}",
            "image": {"imageUrl": "https://i.ebayimg.com/images/g/9tkAAeSw/s-l1600.jpg"},
            "seller": {
                "username": seller,
                "feedbackScore": feedback_score,
                "feedbackPercentage": feedback_pct,
            },
            "buyingOptions": ["FIXED_PRICE"],
            "itemEndDate": end_date.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "shippingOptions": [
                {"shippingCost": {"value": f"{shipping:.2f}", "currency": "USD"}}
            ],
        })

    def _auction_item(self, item_id, title, price, minutes_remaining, bid_count=0):
        """A Browse API item_summary as search_ebay_ending_soon_auctions()
        returns it: a normal eBay item plus the closing-window tags run()
        reads to route it through the auction lane."""
        item = self._ebay_item(item_id, title, price)
        item["is_ending_soon_auction"] = True
        item["auction_minutes_remaining"] = minutes_remaining
        item["bid_count"] = bid_count
        return item

    # What check_photos_with_gemini() returns on a clean, well-priced item:
    # no damage, no third-party logo, and a resale estimate far above ask.
    AI_STEAL = {
        "damage_found": False,
        "weird_logo_found": False,
        "looks_good": True,
        "summary": "navy cashmere crewneck, no damage or third-party logos visible",
        "estimated_retail_price": 1495,
        "estimated_resale_value": 900,
        "price_confidence": "high",
        "fabric_from_tag": "100% cashmere",
        "fabric_confidence": "high",
        "liquidity": "fast",
        "peter_millar_back_crown_visible": None,
    }

    def _patch(self, name, value):
        patcher = mock.patch.object(m, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def setUp(self):
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        self.alerts = []       # send_alert() calls, instead of a real push
        self.ai_calls = []     # listings check_photos_with_gemini() saw

        self._patch("DB_PATH", str(self.tmpdir / "seen.db"))
        self._patch("AI_SPEND_DB_PATH", str(self.tmpdir / "ai_spend.db"))
        self._patch("ALERTS_LOG_PATH", self.tmpdir / "alerts_log.jsonl")
        self._patch("SEARCH_ACTIVITY_STATE_PATH", self.tmpdir / "search_activity_state.json")
        self._patch("QUIET_ALERT_QUEUE_PATH", self.tmpdir / "quiet_alert_queue.json")
        self._patch("QUIET_HOURS_START", None)
        self._patch("QUIET_HOURS_END", None)
        self._patch("EBAY_RATE_LIMIT_STATE_PATH", self.tmpdir / "rate_limit_state.json")
        # Fast and deterministic: no inter-call backoff, no config drift on
        # the AI budget, no auction lane unless a test asks for one.
        self._patch("GEMINI_INTER_CALL_SLEEP_SECONDS", 0)
        self._patch("GEMINI_CALL_LIMIT", 3)
        # Existing orchestration tests exercise the historical one-candidate
        # path unless they explicitly opt into and mock synchronous batching.
        self._patch("GEMINI_BATCH_SIZE", 1)
        self._patch("EBAY_AUCTION_SEARCHES", [])

        # Every external edge. Anything left unpatched here is a real
        # network call, which is what makes this suite safe to run anywhere.
        self._patch("get_ebay_token", lambda: "fake-oauth-token")
        self._patch("get_ebay_rate_limit_remaining", lambda token: (5000, 5000))
        self._patch("fetch_ebay_item_details", lambda token, item_id: None)
        self._patch("fetch_vinted_item_description", lambda url: None)
        self._patch("fetch_offerup_item_description", lambda url: None)
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {})
        self._patch("search_ebay_ending_soon_auctions", lambda token, search: ([], None))
        self._patch("notify_bot_down", lambda message: None)
        self._patch("send_alert", self.alerts.append)
        self._patch("check_photos_with_gemini", self._fake_ai)
        # The new pre-alert DeepSeek sanity pass runs against every alerting
        # candidate. Patch its text-only call so no existing run test makes a
        # real network call; the default verdict is "complete item", so the
        # pass is a no-op unless an individual test overrides it.
        self._patch("_call_deepseek_text_json",
                    lambda prompt: {"is_complete_item": True,
                                    "is_part_or_accessory": False,
                                    "reason": "test default: complete item"})

        self.ai_result = dict(self.AI_STEAL)

    def _fake_ai(
        self, listing, category="other", current_month_name=None, hard_stop=None
    ):
        self.ai_calls.append(listing.get("itemId"))
        return self.ai_result

    def _serve(self, saved_search, listings, total_listings=42):
        """Point the (single, so rotation is a no-op) saved search at a
        fixed set of listings. search_ebay() returns a (listings, total)
        tuple - the same shape run() unpacks.

        EBAY_SCRAPE_ENABLED off by default here: the scraped lane hits the
        live network (real regression - a first version of this fixture
        left it on and every RunIntegration test made a real HTTP call to
        eBay, pulling in dozens of uncontrolled real listings on top of the
        fixture's 3 and making assertions like "exactly 3 listings reached
        a disposition" fail nondeterministically). Tests that specifically
        want to exercise the scraped-lane wiring mock
        ebay_scrape.search_ebay_scraped directly and flip this back on."""
        self._patch("SAVED_SEARCHES", [saved_search])
        self._patch("search_ebay", lambda token, search: (list(listings), total_listings))
        self._patch("EBAY_SCRAPE_ENABLED", False)

    def _alert_log_records(self):
        path = m.ALERTS_LOG_PATH
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _db(self):
        """Fresh connection to the run's DB file - run() closes its own, and
        anything not committed by then is genuinely gone (see
        test_mark_ai_pending_actually_commits)."""
        conn = sqlite3.connect(m.DB_PATH)
        self.addCleanup(conn.close)
        return conn

    def test_runtime_focus_executes_only_focus_searches_across_ebay_lanes(self):
        config = m.load_config()
        focus_search = dict(next(
            search for search in config["SAVED_SEARCHES"]
            if search["id"] == "car-uniden-r3"
        ))
        non_focus_search = dict(next(
            search for search in config["SAVED_SEARCHES"]
            if search["id"] == "watch-rolex"
        ))
        official_calls = []
        scrape_calls = []
        auction_calls = []

        self._patch("SAVED_SEARCHES", [
            dict(search) for search in config["SAVED_SEARCHES"]
        ])
        self._patch("FOCUS_SEARCH_IDS", config["FOCUS_SEARCH_IDS"])
        self._patch("EBAY_FAST_SEARCHES_PER_RUN", 100)
        self._patch("EBAY_SEARCH_CALLS_PER_RUN_CAP", 100)
        self._patch("EBAY_SCRAPE_ENABLED", True)
        self._patch("EBAY_AUCTION_SEARCHES", [{
            "query": "watch -pocket",
            "category_id": "31387",
            "max_price": 6000,
            "enabled": True,
        }])
        self._patch(
            "search_ebay",
            lambda _token, search: (official_calls.append(search["id"]) or [], 0),
        )
        self._patch(
            "search_ebay_ending_soon_auctions",
            lambda _token, search: (auction_calls.append(search["query"]) or [], 0),
        )
        self._patch(
            "ebay_scrape",
            mock.Mock(search_ebay_scraped=lambda query, **_kwargs: (
                scrape_calls.append(query) or []
            )),
        )

        m.run()

        ebay_focus_ids = {
            search["id"] for search in config["SAVED_SEARCHES"]
            if search.get("id") in config["FOCUS_SEARCH_IDS"]
            and search.get("ebay", True)
        }
        self.assertEqual(set(official_calls), ebay_focus_ids)
        self.assertIn(focus_search["id"], official_calls)
        self.assertNotIn(non_focus_search["id"], official_calls)
        focused_queries = {
            search["query"] for search in config["SAVED_SEARCHES"]
            if search.get("id") in config["FOCUS_SEARCH_IDS"]
            and search.get("ebay", True)
        }
        self.assertEqual(set(scrape_calls), focused_queries)
        self.assertNotIn(non_focus_search["query"], scrape_calls)
        self.assertEqual(auction_calls, [])

    def test_run_completes_without_error_on_realistic_input(self):
        # The smoke test that would have caught bug (b): run() is called
        # end-to-end with candidates that actually reach PASS 2's sort and
        # PASS 3's spend loop, which is where the dict-iterated-as-a-list
        # AttributeError lived. A crash there kills the whole run, so
        # "completed AND every listing reached a disposition" is the assertion.
        listings = [
            self._ebay_item("v1|364512889011|0",
                            "Loro Piana Cashmere Crewneck Sweater Mens Medium Navy", 180.0),
            self._ebay_item("v1|297183440152|0",
                            "Loro Piana Merino Sweater Mens Medium - moth holes on sleeve",
                            95.0, seller="atticfinds77"),
            self._ebay_item("v1|156004112938|0",
                            "Brunello Cucinelli Cashmere Sweater Mens Large Grey",
                            250.0, seller="milanoresale", shipping=8.0),
        ]
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    listings)

        m.run()

        logged = {r["item_id"]: r for r in self._alert_log_records()}
        self.assertEqual(len(logged), 3, "every listing must reach a real disposition")
        # The moth-hole listing hard-fails in score_listing() before any AI
        # call; the other two are REVIEW candidates that reach PASS 3.
        self.assertEqual(logged["v1|297183440152|0"]["verdict"], "PASS")
        self.assertEqual(len(self.ai_calls), 2, "both REVIEW candidates get an AI check")
        self.assertFalse(m.is_new(self._db(), "v1|297183440152|0"),
                         "a hard-failed listing is a final disposition - mark it seen")

    def test_exhausted_paid_lane_batches_three_gemini_fallback_outcomes(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 10.0, "calls": 2232,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": True, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        self._patch("_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=False))
        prepared_ids = []
        batch_calls = []

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            self.assertTrue(prepare_only, "exhausted fallback candidates should be prepared, not sent singly")
            candidate_id = listing["itemId"]
            prepared_ids.append(candidate_id)
            return {"prompt": f"prompt for {candidate_id}",
                    "images": [(candidate_id.encode(), "image/jpeg")]}

        def batch_photo(requests_to_batch, timeout=20):
            ids = [request["candidate_id"] for request in requests_to_batch]
            batch_calls.append(ids)
            return {candidate_id: dict(self.AI_STEAL) for candidate_id in ids}

        self._patch("check_photos_with_gemini", prepare_photo)
        self._patch("_call_gemini_batch_json", batch_photo)
        listings = [
            p.make_listing("vinted", "batch-1", "Ermenegildo Zegna Cashmere Sweater Navy", 20,
                           "https://example.test/batch-1", image_url="https://example.test/1.jpg"),
            p.make_listing("vinted", "batch-2", "Ermenegildo Zegna Cashmere Sweater Grey", 21,
                           "https://example.test/batch-2", image_url="https://example.test/2.jpg"),
            p.make_listing("vinted", "batch-3", "Ermenegildo Zegna Cashmere Sweater Green", 22,
                           "https://example.test/batch-3", image_url="https://example.test/3.jpg"),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        expected_ids = {"vinted:batch-1", "vinted:batch-2", "vinted:batch-3"}
        self.assertEqual(set(prepared_ids), expected_ids)
        self.assertEqual(len(batch_calls), 1)
        self.assertEqual(set(batch_calls[0]), expected_ids)
        self.assertEqual(
            {alert["listing"]["itemId"] for alert in self.alerts}, expected_ids,
            "one Gemini request should safely produce three independently gated outcomes",
        )

    def test_failed_gemini_batch_falls_back_to_deepseek_per_listing(self):
        self._patch("AI_PHOTO_PROVIDER", "gemini")
        self._patch("GEMINI_CALL_LIMIT", 12)
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 1.0, "calls": 100,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": False, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            candidate_id = listing["itemId"]
            return {"prompt": f"prompt for {candidate_id}",
                    "images": [(candidate_id.encode(), "image/jpeg")]}

        self._patch("check_photos_with_gemini", prepare_photo)
        self._patch("_call_gemini_batch_json", mock.Mock(
            side_effect=requests.exceptions.ReadTimeout("gemini read timed out")
        ))
        deepseek = self._patch(
            "_call_deepseek_json", mock.Mock(side_effect=lambda *a, **k: dict(self.AI_STEAL))
        )
        listings = [
            p.make_listing("vinted", f"fallback-{i}", f"Ermenegildo Zegna Cashmere Sweater {c}",
                           20 + i, f"https://example.test/fallback-{i}",
                           image_url=f"https://example.test/{i}.jpg")
            for i, c in enumerate(("Navy", "Grey", "Green"), start=1)
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        self.assertEqual(deepseek.call_count, 3)
        self.assertEqual(
            {alert["listing"]["itemId"] for alert in self.alerts},
            {"vinted:fallback-1", "vinted:fallback-2", "vinted:fallback-3"},
        )

    def test_gemini_primary_batches_without_paid_exhaustion(self):
        self._patch("AI_PHOTO_PROVIDER", "gemini")
        self._patch("GEMINI_CALL_LIMIT", 12)
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 1.0, "calls": 100,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": False, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        prepared_ids = []
        batch_calls = []

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            self.assertTrue(
                prepare_only,
                "Gemini-primary candidates should enter the batch preparation path",
            )
            candidate_id = listing["itemId"]
            prepared_ids.append(candidate_id)
            return {"prompt": f"prompt for {candidate_id}",
                    "images": [(candidate_id.encode(), "image/jpeg")]}

        def batch_photo(requests_to_batch, timeout=20):
            ids = [request["candidate_id"] for request in requests_to_batch]
            batch_calls.append(ids)
            rejected = {
                **self.AI_STEAL,
                "damage_found": True,
                "damage_description": "visible hole",
                "looks_good": False,
            }
            return {candidate_id: dict(rejected) for candidate_id in ids}

        self._patch("check_photos_with_gemini", prepare_photo)
        self._patch("_call_gemini_batch_json", batch_photo)
        individual_photo = self._patch(
            "_call_photo_check", mock.Mock(side_effect=AssertionError(
                "three eligible Gemini-primary candidates must not be sent singly"
            ))
        )
        listings = [
            p.make_listing(
                "vinted", f"gemini-primary-{index}",
                f"Ermenegildo Zegna Cashmere Sweater Color {index}", 20 + index,
                f"https://example.test/gemini-primary-{index}",
                image_url=f"https://example.test/{index}.jpg",
            )
            for index in range(1, 15)
        ]
        searches = [
            {
                "query": query, "category": "knitwear", "max_price": 400,
                "category_id": "260012", "enabled": True, "profile": "fast",
            }
            for query in ("zegna sweater", "zegna cashmere")
        ]
        listings_by_query = {
            searches[0]["query"]: listings[:7],
            searches[1]["query"]: listings[7:],
        }
        self._patch("SAVED_SEARCHES", searches)
        self._patch(
            "search_ebay",
            lambda token, search: (list(listings_by_query[search["query"]]), 42),
        )
        self._patch("EBAY_SCRAPE_ENABLED", False)

        m.run()

        self.assertEqual(len(prepared_ids), 12)
        self.assertEqual(len(batch_calls), 4)
        self.assertTrue(all(len(candidate_ids) == 3 for candidate_ids in batch_calls))
        self.assertEqual(
            {candidate_id for batch in batch_calls for candidate_id in batch},
            set(prepared_ids),
        )
        individual_photo.assert_not_called()
        self.assertEqual(self.alerts, [])

    def test_gemini_primary_batch_size_one_keeps_single_candidate_calls(self):
        self._patch("AI_PHOTO_PROVIDER", "gemini")
        self._patch("GEMINI_CALL_LIMIT", 12)
        self._patch("GEMINI_BATCH_SIZE", 1)
        batch_photo = self._patch("_call_gemini_batch_json", mock.Mock())
        self.ai_result = {
            **self.AI_STEAL,
            "damage_found": True,
            "damage_description": "visible hole",
            "looks_good": False,
        }
        listings = [
            p.make_listing(
                "vinted", f"gemini-single-{index}",
                f"Ermenegildo Zegna Cashmere Sweater Color {index}", 20 + index,
                f"https://example.test/gemini-single-{index}",
                image_url=f"https://example.test/{index}.jpg",
            )
            for index in range(1, 15)
        ]
        searches = [
            {
                "query": query, "category": "knitwear", "max_price": 400,
                "category_id": "260012", "enabled": True, "profile": "fast",
            }
            for query in ("zegna sweater", "zegna cashmere")
        ]
        listings_by_query = {
            searches[0]["query"]: listings[:7],
            searches[1]["query"]: listings[7:],
        }
        self._patch("SAVED_SEARCHES", searches)
        self._patch(
            "search_ebay",
            lambda token, search: (list(listings_by_query[search["query"]]), 42),
        )
        self._patch("EBAY_SCRAPE_ENABLED", False)

        m.run()

        batch_photo.assert_not_called()
        self.assertEqual(len(self.ai_calls), 12)

    def test_available_paid_lane_keeps_one_deepseek_request_per_candidate(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 1.0, "calls": 100,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": False, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        batch_photo = self._patch("_call_gemini_batch_json", mock.Mock())
        listings = [
            p.make_listing("vinted", "paid-1", "Ermenegildo Zegna Cashmere Sweater Navy", 20,
                           "https://example.test/paid-1", image_url="https://example.test/1.jpg"),
            p.make_listing("vinted", "paid-2", "Ermenegildo Zegna Cashmere Sweater Grey", 21,
                           "https://example.test/paid-2", image_url="https://example.test/2.jpg"),
            p.make_listing("vinted", "paid-3", "Ermenegildo Zegna Cashmere Sweater Green", 22,
                           "https://example.test/paid-3", image_url="https://example.test/3.jpg"),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        batch_photo.assert_not_called()
        self.assertEqual(
            set(self.ai_calls), {"vinted:paid-1", "vinted:paid-2", "vinted:paid-3"}
        )

    def test_unpreparable_current_candidate_does_not_anchor_a_future_only_batch(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 10.0, "calls": 2232,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": True, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        self._patch("_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=False))

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            candidate_id = listing["itemId"]
            if candidate_id == "vinted:no-photos":
                return None
            return {"prompt": f"prompt for {candidate_id}",
                    "images": [(candidate_id.encode(), "image/jpeg")]}

        batches = []

        def batch_photo(requests_to_batch, timeout=20):
            ids = [request["candidate_id"] for request in requests_to_batch]
            batches.append(ids)
            return {candidate_id: dict(self.AI_STEAL) for candidate_id in ids}

        self._patch("check_photos_with_gemini", prepare_photo)
        self._patch("_call_gemini_batch_json", batch_photo)
        listings = [
            p.make_listing("vinted", "no-photos", "Ermenegildo Zegna Cashmere Sweater Navy", 20,
                           "https://example.test/no-photos"),
            p.make_listing("vinted", "photos-2", "Ermenegildo Zegna Cashmere Sweater Grey", 21,
                           "https://example.test/photos-2", image_url="https://example.test/2.jpg"),
            p.make_listing("vinted", "photos-3", "Ermenegildo Zegna Cashmere Sweater Green", 22,
                           "https://example.test/photos-3", image_url="https://example.test/3.jpg"),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        self.assertEqual(len(batches), 1)
        self.assertEqual(set(batches[0]), {"vinted:photos-2", "vinted:photos-3"})
        self.assertEqual(
            {alert["listing"]["itemId"] for alert in self.alerts},
            {"vinted:photos-2", "vinted:photos-3"},
        )
        first = {
            record["item_id"]: record for record in self._alert_log_records()
        }["vinted:no-photos"]
        self.assertEqual(first["disposition_code"], "MONTHLY_BUDGET_EXHAUSTED")
        self.assertTrue(m.is_new(self._db(), "vinted:no-photos"))

    def test_incomplete_gemini_batch_only_defers_affected_candidates(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        snapshot = {
            "month": "2026-09", "reserved_usd": 10.0, "calls": 2232,
            "cap_usd": 10.0, "required_usd": 0.01, "exhausted": True,
            "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            "event_key": "2026-09:10.000000",
        }
        self._patch("_paid_ai_budget_snapshot", lambda required_usd=0.0, now=None: dict(snapshot))
        self._patch("_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=False))

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            candidate_id = listing["itemId"]
            return {"prompt": f"prompt for {candidate_id}",
                    "images": [(candidate_id.encode(), "image/jpeg")]}

        self._patch("check_photos_with_gemini", prepare_photo)
        model_response = {
            "results": [
                {"candidate_id": "vinted:batch-good", "result": dict(self.AI_STEAL)},
                {"candidate_id": "vinted:batch-malformed", "result": "wrong shape"},
                # batch-missing is deliberately omitted.
            ]
        }
        gemini_request = self._patch(
            "_call_gemini_parts_json", mock.Mock(return_value=model_response)
        )
        listings = [
            p.make_listing("vinted", "batch-good", "Ermenegildo Zegna Cashmere Sweater Navy", 20,
                           "https://example.test/good", image_url="https://example.test/good.jpg"),
            p.make_listing("vinted", "batch-malformed", "Ermenegildo Zegna Cashmere Sweater Grey", 21,
                           "https://example.test/malformed", image_url="https://example.test/bad.jpg"),
            p.make_listing("vinted", "batch-missing", "Ermenegildo Zegna Cashmere Sweater Green", 22,
                           "https://example.test/missing", image_url="https://example.test/missing.jpg"),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        self.assertEqual(gemini_request.call_count, 1)
        self.assertEqual(
            [alert["listing"]["itemId"] for alert in self.alerts],
            ["vinted:batch-good"],
        )
        records = {record["item_id"]: record for record in self._alert_log_records()}
        self.assertEqual(records["vinted:batch-good"]["disposition_code"], "DELIVERED")
        for candidate_id in ("vinted:batch-malformed", "vinted:batch-missing"):
            self.assertEqual(
                records[candidate_id]["disposition_code"], "MONTHLY_BUDGET_EXHAUSTED"
            )
            self.assertTrue(
                m.is_new(self._db(), candidate_id),
                "an unusable per-item verdict must fail closed and remain retryable",
            )

    def test_ebay_candidates_are_batched_only_after_each_detail_gate(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 10.0, "calls": 2232,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": True, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        self._patch("_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=False))
        detail_calls = []

        def details(_token, item_id):
            detail_calls.append(item_id)
            return {
                "description": "Authentic cashmere sweater in clean used condition",
                "ebay_condition": "Used",
                "ebay_condition_id": "3000",
            }

        prepared_ids = []

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            self.assertTrue(prepare_only)
            self.assertEqual(listing.get("ebay_condition_id"), "3000")
            self.assertIn("clean used condition", listing.get("description", ""))
            prepared_ids.append(listing["itemId"])
            return {"prompt": f"prompt for {listing['itemId']}",
                    "images": [(listing["itemId"].encode(), "image/jpeg")]}

        batches = []

        def batch_photo(requests_to_batch, timeout=20):
            ids = [request["candidate_id"] for request in requests_to_batch]
            batches.append(ids)
            return {candidate_id: dict(self.AI_STEAL) for candidate_id in ids}

        self._patch("fetch_ebay_item_details", details)
        self._patch("check_photos_with_gemini", prepare_photo)
        self._patch("_call_gemini_batch_json", batch_photo)
        ids = ["v1|700000000001|0", "v1|700000000002|0", "v1|700000000003|0"]
        listings = [
            self._ebay_item(ids[0], "Ermenegildo Zegna Cashmere Sweater Navy", 20),
            self._ebay_item(ids[1], "Ermenegildo Zegna Cashmere Sweater Grey", 21),
            self._ebay_item(ids[2], "Ermenegildo Zegna Cashmere Sweater Green", 22),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        self.assertEqual(set(detail_calls), set(ids))
        self.assertEqual(len(detail_calls), 3, "look-ahead details must not be fetched twice")
        self.assertEqual(set(prepared_ids), set(ids))
        self.assertEqual(len(batches), 1)
        self.assertEqual(set(batches[0]), set(ids))

    def test_late_rejected_future_ebay_item_never_enters_a_batch(self):
        self._patch("AI_PHOTO_PROVIDER", "deepseek")
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                "month": "2026-09", "reserved_usd": 10.0, "calls": 2232,
                "cap_usd": 10.0, "required_usd": required_usd,
                "exhausted": True, "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
                "event_key": "2026-09:10.000000",
            },
        )
        self._patch("_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=False))
        rejected_id = "v1|710000000002|0"
        detail_calls = []

        def details(_token, item_id):
            detail_calls.append(item_id)
            if item_id == rejected_id:
                return {
                    "description": "For parts or repair",
                    "ebay_condition": "For parts or not working",
                    "ebay_condition_id": "7000",
                }
            return {
                "description": "Authentic cashmere sweater in clean used condition",
                "ebay_condition": "Used",
                "ebay_condition_id": "3000",
            }

        prepared_ids = []

        def prepare_photo(listing, category="other", current_month_name=None,
                          hard_stop=None, search_query=None, prepare_only=False):
            self.assertTrue(prepare_only)
            prepared_ids.append(listing["itemId"])
            return {"prompt": f"prompt for {listing['itemId']}",
                    "images": [(listing["itemId"].encode(), "image/jpeg")]}

        batch_photo = self._patch("_call_gemini_batch_json", mock.Mock())
        individual_photo = self._patch(
            "_call_photo_check", mock.Mock(return_value=dict(self.AI_STEAL))
        )
        self._patch("fetch_ebay_item_details", details)
        self._patch("check_photos_with_gemini", prepare_photo)
        ids = ["v1|710000000001|0", rejected_id, "v1|710000000003|0"]
        listings = [
            self._ebay_item(ids[0], "Ermenegildo Zegna Cashmere Sweater Navy", 20),
            self._ebay_item(ids[1], "Ermenegildo Zegna Cashmere Sweater Grey", 21),
            self._ebay_item(ids[2], "Ermenegildo Zegna Cashmere Sweater Green", 22),
        ]
        self._serve({
            "query": "zegna sweater", "category": "knitwear", "max_price": 400,
            "category_id": "260012", "enabled": True, "profile": "fast",
        }, listings)

        m.run()

        self.assertNotIn(rejected_id, prepared_ids)
        batch_photo.assert_not_called()
        self.assertEqual(individual_photo.call_count, 2)
        self.assertEqual(len(detail_calls), 3, "prefetched failed details must not be repeated")
        records = {record["item_id"]: record for record in self._alert_log_records()}
        self.assertEqual(records[rejected_id]["disposition_code"], "CONDITION_REJECT")
        self.assertFalse(m.is_new(self._db(), rejected_id))

    def test_real_hamilton_structured_for_parts_item_never_reaches_ai_or_alert(self):
        item_id = "v1|398378480317|0"
        listing = self._ebay_item(
            item_id,
            "Hamilton Masterpiece 1892 to 1992 Centennial watch",
            25.0,
            seller="laureyos7",
            feedback_score=228,
            feedback_pct="99.0",
        )
        listing.update({
            "condition": "For parts or not working",
            "conditionId": "7000",
        })
        m._attach_ebay_structured_condition(listing)
        self._serve(
            {
                "query": "hamilton watch",
                "max_price": 500,
                "category_id": "31387",
                "category": "watches",
                "enabled": True,
                "profile": "fast",
            },
            [listing],
            total_listings=711,
        )

        m.run()

        records = self._alert_log_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["item_id"], item_id)
        self.assertEqual(records[0]["verdict"], "PASS")
        self.assertEqual(records[0]["disposition_code"], "CONDITION_REJECT")
        self.assertEqual(records[0]["ebay_condition"], "For parts or not working")
        self.assertEqual(records[0]["ebay_condition_id"], "7000")
        self.assertIn("structured condition hard-fail", records[0]["reason"])
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), item_id))

    def test_alert_log_prune_is_checked_during_candidate_processing(self):
        listings = [
            self._ebay_item(
                f"v1|periodic-prune-{index}|0",
                f"Loro Piana Cashmere Sweater {index} - moth holes on sleeve",
                95.0 + index,
            )
            for index in range(3)
        ]
        self._serve(
            {
                "query": "loro piana sweater",
                "max_price": 400,
                "category_id": "11484",
                "enabled": True,
                "profile": "fast",
            },
            listings,
        )
        record_counts_at_prune = []

        def record_prune_check():
            record_counts_at_prune.append(len(self._alert_log_records()))

        self._patch("prune_alert_log_if_oversized", record_prune_check)

        m.run()

        self.assertIn(
            1,
            record_counts_at_prune,
            "the run must check log size after its own first candidate append",
        )
        self.assertIn(
            2,
            record_counts_at_prune,
            "periodic checks must continue while the candidate loop is still appending",
        )
        self.assertEqual(record_counts_at_prune[-1], 3)

    def test_global_deadline_stops_before_the_next_ebay_search(self):
        self._patch("RUN_BUDGET_SECONDS", 1.0)
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch("SAVED_SEARCHES", [
            {"query": "alden shoes", "max_price": 400, "category_id": "24087",
             "enabled": True, "profile": "fast"},
            {"query": "allen edmonds shoes", "max_price": 150, "category_id": "24087",
             "enabled": True, "profile": "fast"},
        ])
        clock = {"now": 0.0}
        search_calls = []

        def slow_first_search(token, search):
            search_calls.append(search["query"])
            clock["now"] = 2.0
            return [], 0

        self._patch("search_ebay", slow_first_search)
        with mock.patch.object(m.time, "monotonic", side_effect=lambda: clock["now"]):
            m.run()

        self.assertEqual(len(search_calls), 1)
        self.assertEqual(self.ai_calls, [])

    def test_global_deadline_stops_after_one_ai_call_without_disposition(self):
        self._patch("RUN_BUDGET_SECONDS", 1.0)
        item_id = "v1|deadline-ai|0"
        self._serve(
            {"query": "alden shoes", "max_price": 400, "category_id": "24087",
             "enabled": True, "profile": "fast"},
            [self._ebay_item(
                item_id,
                "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                200.0,
            )],
        )
        clock = {"now": 0.0}

        def ai_crossing_deadline(
            listing, category="other", current_month_name=None, hard_stop=None
        ):
            self.ai_calls.append(listing["itemId"])
            clock["now"] = 2.0
            return dict(self.AI_STEAL)

        self._patch("check_photos_with_gemini", ai_crossing_deadline)
        with mock.patch.object(m.time, "monotonic", side_effect=lambda: clock["now"]):
            m.run()

        self.assertEqual(self.ai_calls, [item_id])
        self.assertEqual(self.alerts, [])
        self.assertTrue(
            m.is_new(self._db(), item_id),
            "a candidate abandoned at the run deadline must retry next run",
        )

    def test_scout_acknowledgement_is_persisted_at_final_disposition(self):
        queue_path = self.tmpdir / "scout_queue.jsonl"
        row = {
            "platform": "facebook",
            "itemId": "incremental-ack",
            "title": "Loro Piana Cashmere Sweater",
            "price": 100,
            "itemWebUrl": "https://example.test/incremental-ack",
        }
        queue_path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        (listing,) = m.scout_queue.load_scout_queue(queue_path)
        item_id = listing["itemId"]
        queue_key = listing["_scout_queue_key"]
        m._SCOUT_QUEUE_KEYS_BY_ITEM_ID.clear()
        m._SCOUT_QUEUE_PROCESSED_KEYS.clear()
        m._SCOUT_QUEUE_KEYS_BY_ITEM_ID[item_id] = {queue_key}

        try:
            with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
                m._mark_scout_queue_item_processed(item_id)
        finally:
            m._SCOUT_QUEUE_KEYS_BY_ITEM_ID.clear()
            m._SCOUT_QUEUE_PROCESSED_KEYS.clear()

        self.assertEqual(
            queue_path.read_text(encoding="utf-8"),
            "",
            "Scout acknowledgements must not wait for the end of the run",
        )

    def test_token_failure_still_processes_marketplaces_then_exits_nonzero(self):
        saved_search = {
            "query": "loro piana sweater", "max_price": 400,
            "category_id": "11484", "enabled": True, "profile": "fast",
        }
        marketplace_item = p.make_listing(
            "shopgoodwill", "oauth-independent-1",
            "Loro Piana Cashmere Sweater Mens Medium Navy", 180,
            "https://shopgoodwill.example/items/oauth-independent-1",
        )
        self._serve(saved_search, [])
        self._patch("get_ebay_token", mock.Mock(side_effect=RuntimeError("oauth 503")))
        prefetch = mock.Mock(return_value={saved_search["query"]: [marketplace_item]})
        self._patch("prefetch_marketplaces", prefetch)

        with self.assertRaisesRegex(RuntimeError, "OAuth token unavailable"):
            m.run()

        prefetch.assert_called_once()
        self.assertEqual(
            [alert["listing"]["itemId"] for alert in self.alerts],
            ["shopgoodwill:oauth-independent-1"],
            "an eBay token outage must not blank an independent marketplace alert",
        )

    def test_vinted_description_blocks_jacket_only_suit_before_ai(self):
        saved_search = {
            "query": "canali suit", "max_price": 300, "size": ["42"],
            "category_id": "3001", "enabled": True, "profile": "fast",
        }
        listing = p.make_listing(
            "vinted", "jacket-only-1", "Canali Navy Wool Suit 42R", 95,
            "https://www.vinted.com/items/jacket-only-1",
            size="42R",
        )
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [listing]
        })
        fetch_description = mock.Mock(
            return_value="Sport jacket only; matching pants are not included."
        )
        self._patch("fetch_vinted_item_description", fetch_description)

        m.run()

        fetch_description.assert_called_once_with(listing["itemWebUrl"])
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), listing["itemId"]))

    def test_vinted_extreme_unknown_and_explicitly_clean_watch_diverge_end_to_end(self):
        # Regression for the exact production shape: Vinted watch, real AI
        # check, extreme discount, model counterfeit verdict absent/null.
        # It must stay visible as a P2 review, while a comparable watch with
        # an explicit false verdict and high-confidence valuation keeps P5.
        saved_search = {
            "query": "longines watch", "max_price": 500,
            "category_id": m.WATCH_CATEGORY_ID, "category": "watches",
            "enabled": True, "profile": "slow",
        }
        unknown_listing = p.make_listing(
            "vinted", "extreme-unknown", "Longines Master Collection", 88,
            "https://www.vinted.com/items/extreme-unknown",
        )
        vetted_listing = p.make_listing(
            "vinted", "extreme-vetted", "Longines Master Collection", 96,
            "https://www.vinted.com/items/extreme-vetted",
        )
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [unknown_listing, vetted_listing]
        })

        def watch_ai(listing, category="other", current_month_name=None, hard_stop=None):
            self.ai_calls.append(listing["itemId"])
            is_unknown = listing["itemId"] == unknown_listing["itemId"]
            return {
                **self.AI_STEAL,
                "summary": "Longines wristwatch; no visible damage.",
                "brand_mismatch": False,
                "estimated_resale_value": 1400,
                "price_confidence": "medium" if is_unknown else "high",
                "counterfeit_suspected": None if is_unknown else False,
                "counterfeit_reason": None if is_unknown else "",
            }

        self._patch("check_photos_with_gemini", watch_ai)

        m.run()

        sent = {entry["listing"]["itemId"]: entry for entry in self.alerts}
        logged = {entry["item_id"]: entry for entry in self._alert_log_records()}
        unknown_result = sent[unknown_listing["itemId"]]
        vetted_result = sent[vetted_listing["itemId"]]

        self.assertEqual(set(sent), {unknown_listing["itemId"], vetted_listing["itemId"]})
        self.assertTrue(logged[unknown_listing["itemId"]]["ai_checked"])
        self.assertIn("counterfeit_suspected", logged[unknown_listing["itemId"]])
        self.assertIsNone(logged[unknown_listing["itemId"]]["counterfeit_suspected"])
        self.assertIs(logged[vetted_listing["itemId"]]["counterfeit_suspected"], False)
        self.assertEqual(m.alert_urgency(unknown_result)[0], 2)
        self.assertEqual(m.alert_urgency(vetted_result)[0], 5)

    def test_wrong_suit_body_size_blocked_before_ai_end_to_end(self):
        # Exact reported live alert: a "loro piana suit" search sent this
        # 46L listing as a 76%-under-resale steal despite the user's real
        # fit being 41L/42L/43L only. Must never reach the AI vision check
        # or send an alert.
        saved_search = {
            "query": "loro piana suit", "max_price": 500,
            "category_id": "3001", "enabled": True, "profile": "fast",
        }
        listing = self._ebay_item(
            "v1|wrong-suit-size-1|0",
            "Hickey Freeman Loro Piana Tasmanian Super 150 Full Suit 46L 40x30 Pants Jacket",
            120.0,
        )
        self._serve(saved_search, [listing])

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), listing["itemId"]))

    def test_correct_suit_body_size_still_reaches_ai(self):
        # 41L/42L/43L must not be rejected by this new check specifically -
        # confirms the gate doesn't over-block a real fit end-to-end.
        saved_search = {
            "query": "loro piana suit", "max_price": 500,
            "category_id": "3001", "enabled": True, "profile": "fast",
        }
        listing = self._ebay_item(
            "v1|right-suit-size-1|0",
            "Hickey Freeman Loro Piana Full Suit 42L Navy Wool Pants Jacket",
            120.0,
        )
        self._serve(saved_search, [listing])

        m.run()

        self.assertEqual(self.ai_calls, [listing["itemId"]])

    def test_suit_body_size_filter_does_not_fire_outside_tailoring(self):
        # A shirt listing containing "42" (not a suit/blazer search, so
        # classify_search_category() never returns "tailoring") must be
        # completely unaffected by this filter, even with a "46L"-shaped
        # token in the title.
        saved_search = {
            "query": "ralph lauren dress shirt", "max_price": 200,
            "category_id": "57991", "enabled": True, "profile": "fast",
        }
        listing = self._ebay_item(
            "v1|shirt-not-suit-1|0",
            "Ralph Lauren Dress Shirt Size 46L Tall Fit White",
            40.0,
        )
        self._serve(saved_search, [listing])

        m.run()

        self.assertEqual(self.ai_calls, [listing["itemId"]])

    def test_offerup_one_dollar_watch_uses_450_description_ask(self):
        saved_search = {
            "query": "tissot watch", "max_price": 700,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }
        listing = p.make_listing(
            "offerup", "tissot-divers-automatic-watch",
            "Tissot Divers Automatic Watch", 1,
            "https://offerup.com/item/detail/tissot-divers-automatic-watch",
        )
        listing["offerup_placeholder_price"] = True
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [listing]
        })
        fetch_description = mock.Mock(return_value=(
            "Tissot divers automatic watch. Retail about $650; asking price is $450."
        ))
        self._patch("fetch_offerup_item_description", fetch_description)
        self.ai_result = dict(self.AI_STEAL, estimated_retail_price=650,
                              estimated_resale_value=250)

        m.run()

        fetch_description.assert_called_once_with(listing["itemWebUrl"])
        self.assertEqual(listing["price"]["value"], 450.0)
        self.assertEqual(listing["offerup_search_price"], 1.0)
        # $450 plus tax exceeds half Tissot's configured $900 ceiling, so
        # even a clamped best-case AI estimate cannot reach 50%-under.
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertIn("50%-under Great Deal bar is impossible",
                      self._alert_log_records()[0]["reason"])

    def test_offerup_zero_dollar_watch_uses_450_description_ask(self):
        # Regression for the $0-drop finding: a genuine $0/free-listing
        # OfferUp card price (real numeric 0 or string "$0") must reach the
        # exact same detail-page reconciliation path the $1 case already
        # gets, not vanish before make_listing() ever sees it.
        saved_search = {
            "query": "tissot watch", "max_price": 700,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }
        listing = p._offerup_to_listing({
            "listingId": "tissot-divers-automatic-watch-zero",
            "title": "Tissot Divers Automatic Watch",
            "price": 0,
        })
        self.assertIsNotNone(listing)
        self.assertTrue(listing["offerup_placeholder_price"])
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [listing]
        })
        fetch_description = mock.Mock(return_value=(
            "Tissot divers automatic watch. Retail about $650; asking price is $450."
        ))
        self._patch("fetch_offerup_item_description", fetch_description)
        self.ai_result = dict(self.AI_STEAL, estimated_retail_price=650,
                              estimated_resale_value=250)

        m.run()

        fetch_description.assert_called_once_with(listing["itemWebUrl"])
        self.assertEqual(listing["price"]["value"], 450.0)
        self.assertTrue(listing["offerup_price_from_description"])
        self.assertNotIn("offerup_placeholder_price", listing)
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertIn("50%-under Great Deal bar is impossible",
                      self._alert_log_records()[0]["reason"])

    def test_offerup_zero_dollar_watch_unresolved_hard_fails(self):
        # If the detail page never yields a real ask, the $0 card must be
        # hard-failed as a suspicious placeholder, not scored as a fake
        # 100%-off steal.
        saved_search = {
            "query": "tissot watch", "max_price": 700,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }
        listing = p._offerup_to_listing({
            "listingId": "tissot-divers-automatic-watch-zero-unresolved",
            "title": "Tissot Divers Automatic Watch",
            "price": "$0",
        })
        self.assertIsNotNone(listing)
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [listing]
        })
        self._patch("fetch_offerup_item_description", lambda url: None)

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), listing["itemId"]))

    def test_offerup_description_alone_blocks_reported_ladies_not_working_watch(self):
        saved_search = {
            "query": "longines watch", "max_price": 500,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }
        listing = p.make_listing(
            "offerup", "vintage-longines-watch",
            "Vintage Longines watch", 90,
            "https://offerup.com/item/detail/vintage-longines-watch",
        )
        self._serve(saved_search, [])
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            saved_search["query"]: [listing]
        })
        fetch_description = mock.Mock(return_value=(
            "This is a ladies' Longines watch. It is not working and is sold as-is."
        ))
        self._patch("fetch_offerup_item_description", fetch_description)

        m.run()

        fetch_description.assert_called_once_with(listing["itemWebUrl"])
        self.assertIn("ladies", listing["description"].lower())
        self.assertIn("not working", listing["description"].lower())
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), listing["itemId"]))

    def test_watch_not_a_watch_title_is_blocked_before_ai(self):
        item = self._ebay_item(
            "v1|100000000003|0",
            "Audemars Piguet AP Watch Presentation Set", 120,
        )
        self._serve({
            "query": "audemars piguet watch", "max_price": 2000,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }, [item])

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), item["itemId"]))

    def test_ebay_late_description_counterfeit_signal_skips_ai_call(self):
        # Regression for the paid-call-waste finding: PASS 1 scores an eBay
        # listing's title against an EMPTY description (the real one costs a
        # separate per-item call), so a counterfeit disclosure that only
        # exists in the description was invisible at PASS 1 and used to
        # reach check_photos_with_gemini() anyway once the description was
        # fetched - burning a scarce, real, paid vision call for nothing.
        item = self._ebay_item(
            "v1|100000000009|0", "Bottega Wallet", 40,
        )
        self._serve({
            "query": "bottega wallet", "max_price": 200,
            "category_id": "11484", "enabled": True, "profile": "fast",
        }, [item])
        self._patch(
            "fetch_ebay_item_details",
            lambda token, item_id: {
                "description": (
                    "This is my own version / inspired handmade tribute of the "
                    "classic design, not the real thing."
                )
            },
        )

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), item["itemId"]))
        (record,) = self._alert_log_records()
        self.assertEqual(record["verdict"], "PASS")
        self.assertIn("counterfeit", record["reason"])

    def test_real_delivered_oris_scrape_lane_condition_blocks_before_ai(self):
        # Exact production reproduction: the scraper supplied title/price but
        # no condition. eBay's item-detail response identifies the delivered
        # item as conditionId 7000, which must now stop it before vision.
        item = self._ebay_item(
            "v1|287464714587|0",
            "Oris Gold Filled 10 Microns 17 Jewels Mesh Band Square Face Watch W/ Box 1960s C",
            40,
        )
        item["platform"] = "ebay_scraped"
        item["_from_scrape_lane"] = True
        self._serve({
            "query": "oris watch", "category": "watches", "max_price": 400,
            "category_id": "31387", "enabled": True, "profile": "fast",
        }, [item])
        self._patch(
            "fetch_ebay_item_details",
            lambda token, item_id: {
                "description": "Vintage Oris offered for restoration.",
                "ebay_condition": "For parts or not working",
                "ebay_condition_id": "7000",
            },
        )

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertFalse(m.is_new(self._db(), item["itemId"]))
        (record,) = self._alert_log_records()
        self.assertEqual(record["disposition_code"], "CONDITION_REJECT")
        self.assertEqual(record["ebay_condition_id"], "7000")
        self.assertIn("structured condition hard-fail", record["reason"])

    def test_ebay_regular_and_auction_counts_reach_anomaly_history(self):
        regular = self._ebay_item(
            "v1|100000000001|0",
            "Loro Piana Cashmere Sweater Mens Medium Navy", 180,
        )
        auction = self._auction_item(
            "v1|100000000002|0",
            "Loro Piana Cashmere Sweater Mens Small Grey", 160, 8,
        )
        saved_search = {
            "query": "loro piana sweater", "max_price": 400,
            "category_id": "11484", "enabled": True, "profile": "fast",
        }
        self._serve(saved_search, [regular], total_listings=17)
        self._patch("EBAY_AUCTION_SEARCHES", [{
            "query": "loro piana sweater auction", "max_price": 400,
            "category_id": "11484", "enabled": True,
        }])
        self._patch(
            "search_ebay_ending_soon_auctions",
            lambda token, search: ([auction], 3),
        )

        m.run()

        ebay_counts = self._db().execute(
            "SELECT count FROM marketplace_counts WHERE platform = 'ebay'"
        ).fetchall()
        self.assertEqual(ebay_counts, [(20,)])

    def test_ebay_scrape_lane_merges_and_dedupes_against_official_api(self):
        # Covers the run()-loop WIRING specifically (mutation-tested:
        # commenting out the merge line makes this fail): the scraped
        # lane's results must actually reach the same pipeline as the
        # official API's, and an item sharing an itemId with one already
        # returned by search_ebay() must not get double-processed (that
        # part is the pipeline's existing item_id-keyed dedup doing its
        # normal job once both lanes present the same id - separately,
        # test_ebay_scrape.py's test_listing_shape_matches_make_listing_
        # output mutation-tests THAT ebay_scrape.py actually reformats a
        # scraped id into eBay's own "v1|<id>|0" convention in the first
        # place, which is what makes two lanes' ids collide at all).
        official_listings = [
            self._ebay_item("v1|364512889011|0",
                            "Loro Piana Cashmere Crewneck Sweater Mens Medium Navy", 180.0),
        ]
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    official_listings)
        self._patch("EBAY_SCRAPE_ENABLED", True)
        scraped_dup = self._ebay_item("v1|364512889011|0",
            "Loro Piana Cashmere Crewneck Sweater Mens Medium Navy", 180.0)
        scraped_new = self._ebay_item("v1|999888777000|0",
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 165.0)
        with mock.patch.object(m.ebay_scrape, "search_ebay_scraped",
                                lambda query, max_price=None, category_id=None: [scraped_dup, scraped_new]):
            m.run()

        logged = {r["item_id"]: r for r in self._alert_log_records()}
        self.assertIn("v1|999888777000|0", logged, "genuinely new scraped listing must be processed")
        self.assertEqual(len(self.ai_calls), 2,
            "2 distinct listings get an AI check - the scraped duplicate must NOT double-spend a check")

    def test_scrape_lane_ai_check_spends_own_budget_not_gemini_calls(self):
        # The core fix, mutation-tested. A scrape-lane candidate must draw
        # from its OWN EBAY_SCRAPE_AI_CHECK_LIMIT counter, never the shared
        # GEMINI_CALL_LIMIT pool. GEMINI_CALL_LIMIT=0 here is the probe: the
        # AI check that happens could ONLY have been granted by the separate
        # scrape budget - if the branch fell through to the shared counter
        # the check would be blocked and this test would fail.
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 1)
        item_id = "v1|999888777111|0"
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        scraped = self._ebay_item(item_id,
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 165.0)
        with mock.patch.object(m.ebay_scrape, "search_ebay_scraped",
                                lambda query, max_price=None, category_id=None: [scraped]):
            m.run()

        self.assertEqual(self.ai_calls, [item_id],
            "scrape-lane candidate gets its AI check from the separate budget "
            "even with GEMINI_CALL_LIMIT=0")

    def test_golf_scrape_candidates_use_bounded_shared_golf_budget(self):
        # Production evidence: 240/241 golf NO_AI_BUDGET rows came from the
        # scrape lane, where the isolated one-call cap meant they could never
        # use GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP. Set the scrape budget to zero
        # as a mutation probe: both checks below can only come from the shared
        # pool, while the golf cap still bounds their category share.
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 0)
        self._patch("GEMINI_CALL_LIMIT", 2)
        self._patch("GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP", 2)
        saved_search = {
            "query": "golf clubs -junior -youth -kids -ladies -womens -lefty",
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(saved_search, [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        scraped = [
            self._ebay_item(
                "v1|golf-shared-scrape-1|0",
                "TaylorMade Right Hand Golf Iron Set 5-PW Regular Steel",
                180,
            ),
            self._ebay_item(
                "v1|golf-shared-scrape-2|0",
                "Ping Right Hand Golf Iron Set 5-PW Regular Steel",
                160,
            ),
        ]
        with mock.patch.object(
            m.ebay_scrape,
            "search_ebay_scraped",
            lambda query, max_price=None, category_id=None: scraped,
        ):
            m.run()

        # Unmatched titles: no catalog price triage applies.
        self.assertCountEqual(
            self.ai_calls,
            ["v1|golf-shared-scrape-1|0", "v1|golf-shared-scrape-2|0"],
        )

    def test_poker_shared_reservation_spends_a_real_slot_during_golf_contention(self):
        # Exercise the actual PASS 2 -> PASS 3 handoff, not only the ordering
        # helper. Watches are deliberately higher-priced than poker, so the
        # old golf-vs-non-golf split would spend both non-golf slots on watches
        # after reserving golf's two. The poker reservation must reach a real
        # photo-check call while golf still spends its configured share.
        self._patch("GEMINI_CALL_LIMIT", 4)
        self._patch("GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP", 2)
        self._patch("POKER_CHIPS_SHARED_AI_SOFT_CAP", 1)
        self._patch("EBAY_SCRAPE_ENABLED", False)
        searches = [
            {
                "query": "golf club set -junior -youth -kids -ladies -womens -lefty",
                "category": "golf-equipment",
                "category_id": "115280",
                "max_price": 300,
                "enabled": True,
                "profile": "fast",
            },
            {
                "query": "omega watch",
                "category": "watches",
                "category_id": "31387",
                "max_price": 300,
                "enabled": True,
                "profile": "fast",
            },
            {
                "query": "casino chips lot",
                "category": "poker-chips",
                "category_id": "166570",
                "max_price": 150,
                "enabled": True,
                "profile": "fast",
            },
        ]
        listings_by_query = {
            searches[0]["query"]: [
                self._ebay_item(
                    f"v1|golf-shared-{index}|0",
                    f"TaylorMade Right Hand Complete Golf Club Set {index} Bag Irons Putter",
                    120 + index,
                )
                for index in range(3)
            ],
            searches[1]["query"]: [
                self._ebay_item(
                    f"v1|watch-shared-{index}|0",
                    f"Omega Seamaster Mens Watch {index}",
                    240 - index,
                )
                for index in range(2)
            ],
            searches[2]["query"]: [
                self._ebay_item(
                    "v1|poker-shared-1|0",
                    "Vintage Unmarked Casino Poker Chip Set 300 Chips With Case",
                    50,
                )
            ],
        }
        self._patch("SAVED_SEARCHES", searches)
        self._patch(
            "search_ebay",
            lambda token, search: (list(listings_by_query[search["query"]]), 42),
        )

        m.run()

        self.assertEqual(len(self.ai_calls), 4)
        self.assertIn("v1|poker-shared-1|0", self.ai_calls)
        self.assertEqual(
            sum(item_id.startswith("v1|golf-shared-") for item_id in self.ai_calls),
            2,
        )
        self.assertEqual(
            sum(item_id.startswith("v1|watch-shared-") for item_id in self.ai_calls),
            1,
        )

    def test_poker_scrape_candidates_use_existing_shared_poker_budget(self):
        # This is the poker counterpart to the golf scrape regression above.
        # EBAY_SCRAPE_AI_CHECK_LIMIT=0 is the mutation probe: the two calls
        # can only happen if poker scrape rows enter their pre-existing
        # two-slot shared reservation. No new per-run capacity is introduced.
        self._patch("GEMINI_CALL_LIMIT", 2)
        self._patch("GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP", 0)
        self._patch("POKER_CHIPS_SHARED_AI_SOFT_CAP", 2)
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 0)
        saved_search = {
            "query": "paulson poker chips",
            "category": "poker-chips",
            "category_id": "166570",
            "max_price": 150,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(saved_search, [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        self.ai_result = {"chip_type": "unknown"}
        scraped = [
            self._ebay_item(
                "v1|poker-scrape-shared-1|0",
                "Paulson Compression-Molded Clay Poker Chip Set - 300 Chips",
                90,
            ),
            self._ebay_item(
                "v1|poker-scrape-shared-2|0",
                "ChipCo Ceramic Poker Chip Set - 500 Chips",
                75,
            ),
        ]
        # The real HTML scrape does not carry Browse API seller feedback;
        # remove the integration fixture's convenience enrichment so this
        # uses the same pre-AI fields as production scrape rows.
        for item in scraped:
            item.pop("seller_feedback_score", None)
            item.pop("seller_feedback_percentage", None)

        with mock.patch.object(
            m.ebay_scrape,
            "search_ebay_scraped",
            lambda query, max_price=None, category_id=None: scraped,
        ):
            m.run()

        self.assertEqual(
            set(self.ai_calls),
            {"v1|poker-scrape-shared-1|0", "v1|poker-scrape-shared-2|0"},
            "poker scrape rows must use their existing shared two-slot share, not the zeroed isolated lane",
        )

    def test_poker_scrape_does_not_add_an_isolated_call_when_shared_budget_is_zero(self):
        # The complementary budget invariant: once poker scrape is routed to
        # the shared pool, it must not also fall through to the one extra
        # isolated scrape call. This keeps the change non-increasing for paid
        # AI spend even when another scrape category is absent.
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("POKER_CHIPS_SHARED_AI_SOFT_CAP", 1)
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 1)
        saved_search = {
            "query": "paulson poker chips",
            "category": "poker-chips",
            "category_id": "166570",
            "max_price": 150,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(saved_search, [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        item = self._ebay_item(
            "v1|poker-scrape-no-fallback|0",
            "Paulson Compression-Molded Clay Poker Chip Set - 300 Chips",
            90,
        )
        item.pop("seller_feedback_score", None)
        item.pop("seller_feedback_percentage", None)

        with mock.patch.object(
            m.ebay_scrape,
            "search_ebay_scraped",
            lambda query, max_price=None, category_id=None: [item],
        ):
            m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertTrue(
            m.is_new(self._db(), item["itemId"]),
            "a poker scrape row with no shared capacity remains retryable rather than taking an extra isolated call",
        )

    def test_poker_scrape_quality_tier_beats_older_novelty_for_shared_slot(self):
        # Fresh production picked this exact high-price Phoenix bulk wording
        # after it aged in ai_pending; vision then found ten ABS/sticker
        # samples. The lower-priced Paulson-shaped set is only prioritized,
        # not trusted: the fake AI below still rejects it as unknown.
        self._patch("GEMINI_CALL_LIMIT", 1)
        self._patch("GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP", 0)
        self._patch("POKER_CHIPS_SHARED_AI_SOFT_CAP", 1)
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 0)
        saved_search = {
            "query": "paulson poker chips",
            "category": "poker-chips",
            "category_id": "166570",
            "max_price": 150,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(saved_search, [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        self.ai_result = {"chip_type": "unknown"}
        novelty_id = "v1|poker-scrape-phoenix|0"
        evidence_id = "v1|poker-scrape-paulson|0"
        novelty = self._ebay_item(
            novelty_id,
            "Deluxe 10gm Phoenix 300 Bulk Full Clay Poker Chips - Great for Most Casino Games",
            125.99,
        )
        evidence_shaped_set = self._ebay_item(
            evidence_id,
            "Paulson Top Hat & Cane Compression-Molded Clay Poker Chip Set - 300 Chips",
            75.00,
        )
        for item in (novelty, evidence_shaped_set):
            item.pop("seller_feedback_score", None)
            item.pop("seller_feedback_percentage", None)

        conn = m.init_db()
        try:
            conn.execute(
                "INSERT INTO ai_pending (item_id, first_seen_at) VALUES (?, ?)",
                (
                    novelty_id,
                    (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(
            m.ebay_scrape,
            "search_ebay_scraped",
            lambda query, max_price=None, category_id=None: [novelty, evidence_shaped_set],
        ):
            m.run()

        self.assertEqual(
            self.ai_calls,
            [evidence_id],
            "the scarce poker scrape slot must favor the evidence-shaped set over an older obvious novelty row",
        )
        logged = {row["item_id"]: row for row in self._alert_log_records()}
        self.assertIn("no AI price", logged[novelty_id]["reason"])
        self.assertTrue(m.is_new(self._db(), novelty_id))

    def test_facebook_golf_queue_row_reaches_golf_gate_and_alerts(self):
        # Exercise the real queue loader, Scout router, run loop, golf merge,
        # golf gate, and alert path together. Only network/provider edges are
        # replaced; no function in that chain is mocked.
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {
            "query": "golf club set -junior -youth -kids -ladies -womens "
                     "-\"left hand\" -lefty -\"left handed\" -scarf",
            "size": None,
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
            "platforms": ["shopgoodwill", "facebook"],
        }
        self._serve(saved_search, [])
        self.ai_result = {
            "clubs_identified": "bag, putter, 5 mixed-brand irons",
            "identified_brand": "Titleist",
            "brand_claims_confirmed": True,
            "is_playable_first_set": True,
            "is_starter_kit_quality": True,
            "is_left_handed": False,
            "handedness_confirmed": True,
            "damage_found": False,
            "damage_desc": "",
            "looks_good": True,
            "counterfeit_suspected": False,
            "counterfeit_reason": "",
            "summary": "right-handed adult bag with five usable irons and a putter",
            "estimated_resale_value": 320,
            "price_confidence": "medium",
        }
        queue_path = self.tmpdir / "scout_queue.jsonl"
        queue_path.write_text(json.dumps({
            "platform": "facebook",
            "itemId": "fb-golf-1",
            "title": "Titleist Mens Right Hand Golf Club Set Bag 5 Irons Putter",
            # 8% tax: $147 lands $158.76, 50.4% under $320 ($150 now misses Great Deal).
            "price": 147,
            "itemWebUrl": "https://www.facebook.com/marketplace/item/fb-golf-1/",
            "imageUrl": "https://example.test/golf.jpg",
            "description": "Local pickup in Columbia, SC",
            "scoutSearchQuery": "golf club set",
            "scoutSearchLabel": "Golf club sets - Columbia, SC",
        }) + "\n", encoding="utf-8")

        with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
            m.run()

        self.assertEqual(self.ai_calls, ["facebook:fb-golf-1"])
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["listing"]["itemId"], "facebook:fb-golf-1")
        self.assertEqual(self.alerts[0]["deal_rating"], "Great Deal")
        self.assertEqual(self.alerts[0]["discount_pct"], 50)
        self.assertEqual(queue_path.read_text(encoding="utf-8"), "",
                         "successfully alerted Scout row must be acknowledged")

    def test_real_facebook_no_price_loop_is_capped_after_three_completed_calls(self):
        """Replay the 22-call production failure against the real run loop."""
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {
            "id": "golf-golf-club-set",
            "query": "golf club set -junior -youth -kids -ladies -womens "
                     "-\"left hand\" -lefty -\"left handed\" -scarf",
            "category": "golf-equipment",
            "category_id": "115280",
            "size": None,
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
            "platforms": ["facebook"],
        }
        self._serve(saved_search, [])
        self.ai_result = {
            "clubs_identified": "mixed clubs, bag, and range balls",
            "identified_brand": "unknown",
            "brand_claims_present": False,
            "brand_claims_confirmed": False,
            "is_playable_first_set": True,
            "is_starter_kit_quality": True,
            "is_left_handed": False,
            "handedness_confirmed": True,
            "damage_found": False,
            "weird_logo_found": False,
            "looks_good": True,
            "counterfeit_suspected": False,
            "counterfeit_reason": "",
            "summary": "usable mixed right-handed set, but not enough detail to price",
            "estimated_resale_value": None,
            "price_confidence": "low",
        }
        queue_path = self.tmpdir / "scout_queue.jsonl"
        production_row = {
            "platform": "facebook",
            "itemId": "1058342503583019",
            "title": "Golf Clubs Complete Set with Golf Bag and Range Balls",
            "price": 100,
            "itemWebUrl": (
                "https://www.facebook.com/marketplace/item/1058342503583019/"
            ),
            "imageUrl": "https://example.test/1058342503583019.jpg",
            "description": "Location: West Columbia, SC",
        }
        queue_path.write_text(json.dumps(production_row) + "\n", encoding="utf-8")

        with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
            # One miss and one retry retain the old behavior: two real calls,
            # still unseen, still queued, and therefore eligible for attempt 3.
            m.run()
            m.run()
            item_id = "facebook:1058342503583019"
            self.assertEqual(self.ai_calls, [item_id, item_id])
            with sqlite3.connect(m.DB_PATH) as conn:
                self.assertTrue(m.is_new(conn, item_id))
                self.assertEqual(
                    m.get_ai_no_price_attempts(conn, [item_id]),
                    {item_id: 2},
                )
            self.assertTrue(queue_path.read_text(encoding="utf-8").strip())

            # Continue the exact 22-run failure. Attempt 3 reaches the cap;
            # the next 19 runs must spend no further AI budget on this id.
            for _ in range(20):
                m.run()

            self.assertEqual(
                self.ai_calls,
                [item_id] * m.AI_NO_PRICE_MAX_ATTEMPTS,
                "22 identical abstaining runs must spend only the capped 3 calls",
            )
            with sqlite3.connect(m.DB_PATH) as conn:
                self.assertFalse(m.is_new(conn, item_id))
                self.assertEqual(m.get_ai_no_price_attempts(conn, [item_id]), {})
            self.assertEqual(
                queue_path.read_text(encoding="utf-8"),
                "",
                "the capped final disposition must acknowledge the Scout row",
            )

            target_records = [
                row for row in self._alert_log_records()
                if row["item_id"] == item_id
            ]
            self.assertEqual(
                [row["disposition_code"] for row in target_records],
                ["AI_NO_PRICE", "AI_NO_PRICE", "AI_NO_PRICE_CAPPED"],
            )

            # A genuinely new id still gets its normal first attempt and stays
            # retry-eligible after that single abstention.
            fresh_row = dict(
                production_row,
                itemId="fresh-golf-set",
                title="Ping G30 Right Hand Golf Club Set 5-PW with Bag",
                itemWebUrl=(
                    "https://www.facebook.com/marketplace/item/fresh-golf-set/"
                ),
            )
            queue_path.write_text(json.dumps(fresh_row) + "\n", encoding="utf-8")
            m.run()
            fresh_id = "facebook:fresh-golf-set"
            self.assertEqual(self.ai_calls[-1], fresh_id)
            with sqlite3.connect(m.DB_PATH) as conn:
                self.assertTrue(m.is_new(conn, fresh_id))
                self.assertEqual(
                    m.get_ai_no_price_attempts(conn, [fresh_id]),
                    {fresh_id: 1},
                )

    def test_golf_set_over_cap_after_tax_skips_ai(self):
        # $329.90 + $65 ship = $394.90 untaxed but $426.49 with 8% tax.
        saved_search = {
            "query": "complete golf iron set -junior -youth -kids -ladies -womens",
            "category": "golf-equipment",
            "size": None,
            "max_price": 400,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(saved_search, [self._ebay_item(
            "v1|xxio-set|0", "XXIO Forged Iron Set 6 Clubs 5-PW Flex Regular RH",
            329.90, shipping=65.0,
        )])

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])

    def test_golf_wrong_item_is_logged_without_spending_ai(self):
        item_id = "v1|golf-tie|0"
        saved_search = {
            "query": "golf clubs -junior -youth -kids -ladies -womens -lefty",
            "category": "golf-equipment",
            "size": None,
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
        }
        self._serve(
            saved_search,
            [self._ebay_item(item_id, "Vintage Silk Necktie Golf Clubs Print", 20)],
        )

        m.run()

        self.assertEqual(self.ai_calls, [])
        records = self._alert_log_records()
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["disposition_code"], "GOLF_WRONG_ITEM")
        self.assertIn("non-club merchandise", records[0]["reason"])

    def test_real_low_confidence_shopgoodwill_full_sets_deliver_end_to_end(self):
        callaway_query = (
            'golf club set -junior -youth -kids -ladies -womens -"only" '
            '-"left hand" -lefty -"left handed" -scarf'
        )
        adams_query = (
            'golf stand bag -junior -youth -kids -ladies -womens '
            '-"left hand" -lefty -"left handed" -senior'
        )
        searches = [
            {
                "id": "golf-golf-club-set", "query": callaway_query,
                "category": "golf-equipment", "category_id": "115280",
                "max_price": 300, "enabled": True, "profile": "fast",
                "platforms": ["shopgoodwill"],
            },
            {
                "id": "golf-stand-bag", "query": adams_query,
                "category": "golf-equipment", "category_id": "30109",
                "max_price": 300, "enabled": True, "profile": "fast",
                "platforms": ["shopgoodwill"],
            },
        ]
        listings = {
            callaway_query: [p.make_listing(
                "shopgoodwill", "277179272",
                "Lot Callaway Big Bertha Golf Club Set With Stand Bag",
                19.99, "https://shopgoodwill.com/item/277179272",
                image_url="https://example.test/277179272.jpg", shipping=13.5,
            )],
            adams_query: [p.make_listing(
                "shopgoodwill", "277097903",
                "Adams Golf Tight Lies Right Handed Golf Club Set With Stand Bag Woods Irons",
                5.99, "https://shopgoodwill.com/item/277097903",
                image_url="https://example.test/277097903.jpg", shipping=13.5,
            )],
        }
        ai_by_id = {
            "shopgoodwill:277179272": {
                "identified_brand": "Callaway",
                "brand_claims_present": True,
                "brand_claims_confirmed": True,
                "is_playable_first_set": True,
                "is_wanted_component": False,
                "is_starter_kit_quality": True,
                "is_left_handed": False,
                "handedness_confirmed": False,
                "damage_found": False,
                "looks_good": True,
                "counterfeit_suspected": False,
                "estimated_resale_value": 120.0,
                "price_confidence": "low",
                "summary": "playable Callaway set with stand bag",
            },
            "shopgoodwill:277097903": {
                "identified_brand": "Adams",
                "brand_claims_present": True,
                "brand_claims_confirmed": False,
                "is_playable_first_set": True,
                "is_wanted_component": True,
                "is_starter_kit_quality": True,
                "is_left_handed": False,
                "handedness_confirmed": False,
                "damage_found": False,
                "looks_good": True,
                "counterfeit_suspected": False,
                "estimated_resale_value": 75.0,
                "price_confidence": "low",
                "summary": "playable Adams woods and irons set with stand bag",
            },
        }
        self._patch("SAVED_SEARCHES", searches)
        self._patch("search_ebay", lambda token, search: ([], 0))
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch(
            "prefetch_marketplaces",
            lambda now, conn, **kwargs: listings,
        )

        def golf_ai(listing, **_kwargs):
            self.ai_calls.append(listing["itemId"])
            return ai_by_id[listing["itemId"]]

        self._patch("check_photos_with_gemini", golf_ai)
        m.run()

        self.assertEqual(set(self.ai_calls), set(ai_by_id))
        self.assertEqual(
            {alert["listing"]["itemId"] for alert in self.alerts},
            set(ai_by_id),
        )
        records = {row["item_id"]: row for row in self._alert_log_records()}
        self.assertEqual(set(records), set(ai_by_id))
        self.assertTrue(all(row["disposition_code"] == "DELIVERED" for row in records.values()))
        self.assertAlmostEqual(records["shopgoodwill:277179272"]["price"], 36.1692)
        self.assertAlmostEqual(records["shopgoodwill:277097903"]["price"], 21.0492)
        self.assertTrue(all(row["price_confidence"] == "low" for row in records.values()))

    def test_real_nike_iron_set_delivers_end_to_end_once_rh_is_confirmed(self):
        # Exact item/title/item-price/shipping/resale evidence from 277314111.
        # Production had handedness_confirmed=False and remains blocked; this
        # control changes only that required fact to prove the iron-set mode's
        # complete run path can deliver a genuine qualifying iron set.
        query = (
            'golf set -junior -youth -kids -ladies -womens '
            '-"left hand" -lefty -"left handed" -scarf'
        )
        search = {
            "id": "golf-golf-set", "query": query,
            "category": "golf-equipment", "category_id": "115280",
            "max_price": 300, "enabled": True, "profile": "fast",
            "platforms": ["shopgoodwill"],
        }
        listing = p.make_listing(
            "shopgoodwill", "277314111",
            "Nike Golf Slingshot 4D SS 4D Steel Shaft Irons Chrome Black Yellow Set",
            19.99, "https://shopgoodwill.com/item/277314111",
            image_url="https://example.test/277314111.jpg", shipping=13.5,
        )
        self._patch("SAVED_SEARCHES", [search])
        self._patch("search_ebay", lambda token, saved_search: ([], 0))
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch(
            "prefetch_marketplaces", lambda now, conn, **kwargs: {query: [listing]}
        )
        self.ai_result = {
            "identified_brand": "Nike",
            "brand_claims_present": True,
            "brand_claims_confirmed": True,
            "is_playable_first_set": True,
            "is_wanted_component": False,
            "is_starter_kit_quality": False,
            "is_left_handed": False,
            "handedness_confirmed": True,
            "damage_found": False,
            "looks_good": True,
            "counterfeit_suspected": False,
            "estimated_resale_value": 85.0,
            "price_confidence": "medium",
            "summary": "matched playable Nike Slingshot iron set, right-handed",
        }

        m.run()

        self.assertEqual(self.ai_calls, ["shopgoodwill:277314111"])
        self.assertEqual(
            [alert["listing"]["itemId"] for alert in self.alerts],
            ["shopgoodwill:277314111"],
        )
        record = self._alert_log_records()[0]
        self.assertEqual(record["disposition_code"], "DELIVERED")
        self.assertAlmostEqual(record["price"], 36.1692)
        self.assertEqual(record["estimated_resale_value"], 85.0)
        self.assertEqual(record["discount_pct"], 57)

    def test_wilson_staff_is_mainstream_but_plain_wilson_budget_lines_are_not(self):
        brands = m.get_category_profile("golf-equipment")["full_set_mainstream_brands"]
        self.assertIn("wilson staff", brands)
        self.assertNotIn("wilson", brands)

    def test_real_junk_golf_deliveries_are_full_set_only_rejects(self):
        searches_and_listings = (
            (
                "golf clubs -junior -youth -kids -ladies -womens -lefty",
                p.make_listing(
                    "shopgoodwill", "277487924",
                    "Lot Of Assorted Wilson Prostaff Ultra Mixed Variety Golf Clubs In Case",
                    8.99, "https://shopgoodwill.com/item/277487924",
                    image_url="https://example.test/277487924.jpg", shipping=13.5,
                ),
            ),
            (
                "TaylorMade driver -junior -youth -kids -ladies -womens -lefty",
                self._ebay_item(
                    "v1|318895920289|0",
                    "Taylormade Jetspeed RH Driver 10.5 Matrix 49 Grams Shaft",
                    32.0,
                ),
            ),
            (
                "golf set -junior -youth -kids -ladies -womens -lefty",
                p.make_listing(
                    "shopgoodwill", "277348678",
                    "Vintage PING Eye Golf Irons Set Chrome Steel Shafts Black Grips Right Handed",
                    21.0, "https://shopgoodwill.com/item/277348678",
                    image_url="https://example.test/277348678.jpg", shipping=13.5,
                ),
            ),
            (
                "TaylorMade driver -junior -youth -kids -ladies -womens -lefty -senior",
                p.make_listing(
                    "shopgoodwill", "277745023",
                    "TaylorMade Titanium Driver 9.5 Degree Loft S-90 Plus Shaft Right Hand",
                    4.99, "https://shopgoodwill.com/item/277745023",
                    image_url="https://example.test/277745023.jpg", shipping=13.5,
                ),
            ),
            (
                "ping karsten putter -junior -youth -kids -ladies -womens -lefty",
                self._ebay_item(
                    "v1|366660632022|0",
                    "Original VTG Ping Anser Karsten RH Slotted Putter, Box 9990 Phoenix AZ 85068",
                    23.0,
                ),
            ),
            (
                "golf irons set -junior -youth -kids -ladies -womens -lefty",
                p.make_listing(
                    "shopgoodwill", "277513478",
                    "Wilson Prestige Irons PW Hybrid Putters & SW Golf Club Set w/ Jones Sports Bag",
                    19.97, "https://shopgoodwill.com/item/277513478",
                    image_url="https://example.test/277513478.jpg", shipping=13.5,
                ),
            ),
        )
        searches = []
        listings_by_query = {}
        for index, (query, listing) in enumerate(searches_and_listings):
            searches.append({
                "id": f"golf-full-set-regression-{index}",
                "query": query,
                "category": "golf-equipment",
                "category_id": "115280",
                "max_price": 300,
                "enabled": True,
                "profile": "fast",
                "platforms": [listing.get("platform") or "ebay"],
            })
            listings_by_query[query] = [listing]

        ai_by_id = {
            "shopgoodwill:277487924": ("Wilson", True, True, False, 75.0),
            "v1|318895920289|0": ("TaylorMade", False, False, True, 75.0),
            "shopgoodwill:277348678": ("Ping", True, False, False, 75.0),
            "shopgoodwill:277745023": ("TaylorMade", False, False, True, 40.0),
            "v1|366660632022|0": ("Ping", False, False, True, 55.0),
            "shopgoodwill:277513478": ("Wilson", True, True, False, 75.0),
        }
        self._patch("SAVED_SEARCHES", searches)
        self._patch("GEMINI_CALL_LIMIT", 6)
        self._patch("GOLF_EQUIPMENT_SHARED_AI_SOFT_CAP", 6)
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch(
            "search_ebay",
            lambda token, search: (
                list(listings_by_query.get(search["query"], [])), 1
            ) if (listings_by_query.get(search["query"], [{}])[0].get("platform") or "ebay") == "ebay" else ([], 0),
        )
        self._patch(
            "prefetch_marketplaces",
            lambda now, conn, **kwargs: {
                query: items for query, items in listings_by_query.items()
                if (items[0].get("platform") or "ebay") != "ebay"
            },
        )

        def golf_ai(listing, **_kwargs):
            self.ai_calls.append(listing["itemId"])
            brand, playable, starter, wanted_component, resale = ai_by_id[listing["itemId"]]
            return {
                "identified_brand": brand,
                "brand_claims_present": True,
                "brand_claims_confirmed": True,
                "is_playable_first_set": playable,
                "is_wanted_component": wanted_component,
                "is_starter_kit_quality": starter,
                "is_left_handed": False,
                "handedness_confirmed": True,
                "damage_found": False,
                "looks_good": True,
                "counterfeit_suspected": False,
                "estimated_resale_value": resale,
                "price_confidence": "medium",
                "summary": "exact production regression fixture",
            }

        self._patch("check_photos_with_gemini", golf_ai)
        m.run()

        # The "Vintage PING Eye" title is now a pre-AI vintage reject.
        self.assertEqual(len(self.ai_calls), 5)
        # Owner decision 2026-09-21: Wilson Prestige is too low-tier, so all six
        # real rows (incl. Wilson Prestige) are full-set-only rejects.
        self.assertEqual([alert["listing"]["itemId"] for alert in self.alerts], [])
        records = {row["item_id"]: row for row in self._alert_log_records()}
        self.assertIn("vintage", records["shopgoodwill:277348678"]["reason"])
        for item_id in set(ai_by_id) - {"shopgoodwill:277348678"}:
            self.assertEqual(
                records[item_id]["disposition_code"],
                "GOLF_FULL_SET_ONLY_REJECT",
                item_id,
            )

    def test_real_top_flite_and_wilson_blade_rows_spend_no_ai(self):
        query = (
            "golf clubs -junior -youth -kids -ladies -womens "
            "-\"left hand\" -lefty -\"left handed\" -scarf"
        )
        saved_search = {
            "id": "golf-golf-clubs",
            "query": query,
            "category": "golf-equipment",
            "category_id": "115280",
            "size": None,
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
            "platforms": ["shopgoodwill"],
        }
        listings = [
            p.make_listing(
                "shopgoodwill",
                "276873033",
                "Top-Flite Golf Club Set with Bag 3,5,7,9 Irons, Putter, "
                "3 Wood, Driver",
                12.99,
                "https://shopgoodwill.com/item/276873033",
                image_url="https://example.test/276873033.jpg",
                shipping=13.5,
            ),
            p.make_listing(
                "shopgoodwill",
                "277016153",
                "Vintage 5 Wilson X31 Muscle-Back Blade Iron Golf Clubs",
                9.99,
                "https://shopgoodwill.com/item/277016153",
                image_url="https://example.test/277016153.jpg",
                shipping=13.5,
            ),
        ]
        self._serve(saved_search, [])
        self._patch(
            "prefetch_marketplaces",
            lambda now, conn, **kwargs: {query: listings},
        )

        m.run()

        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        records = {row["item_id"]: row for row in self._alert_log_records()}
        self.assertEqual(set(records), {
            "shopgoodwill:276873033",
            "shopgoodwill:277016153",
        })
        self.assertTrue(all(
            row["disposition_code"] == "GOLF_WRONG_ITEM"
            and row["ai_checked"] is False
            for row in records.values()
        ))

    def test_scout_candidate_spends_own_budget_not_gemini_calls(self):
        # Corrected after review: a single healthy extension scan (one
        # Facebook search easily returns 20-60 listings) can flood far more
        # candidates into one run than GEMINI_CALL_LIMIT could ever check -
        # the exact eBay-scrape-lane starvation shape, just from a different
        # source. Scout must draw from its OWN SCOUT_AI_CHECK_LIMIT counter,
        # mutation-tested the same way as the scrape lane's own test:
        # GEMINI_CALL_LIMIT=0 is the probe - the check below could ONLY have
        # been granted by the separate scout budget. prefetch_marketplaces()
        # is stubbed to a no-op by setUp() for every test in this class, but
        # scout's merge/tagging code lives INSIDE the real function - must
        # un-stub it here (Codex's original version of this test never did,
        # so it silently never exercised the real tagging path at all).
        # MARKETPLACES_ENABLED=[] keeps the real prefetch_marketplaces from
        # attempting any live non-eBay marketplace call.
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast"}
        self._serve(saved_search, [])
        scout = p.make_listing("facebook", "scout-1",
            "Loro Piana Cashmere Sweater Mens Medium Navy", 180,
            "https://www.facebook.com/marketplace/item/scout-1/")
        with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[scout]):
            m.run()

        self.assertEqual(self.ai_calls, ["facebook:scout-1"],
            "Scout candidate gets its AI check from the separate budget even with GEMINI_CALL_LIMIT=0")

    def test_scout_budget_exhaustion_defers_later_scout_candidates(self):
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("GEMINI_CALL_LIMIT", 3)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast"}
        self._serve(saved_search, [])
        checked = p.make_listing("facebook", "scout-checked",
            "Loro Piana Cashmere Sweater Mens Medium Grey", 185,
            "https://www.facebook.com/marketplace/item/scout-checked/")
        deferred = p.make_listing("facebook", "scout-deferred",
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 165,
            "https://www.facebook.com/marketplace/item/scout-deferred/")
        with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[checked, deferred]):
            m.run()

        self.assertIn("facebook:scout-checked", self.ai_calls)
        self.assertNotIn("facebook:scout-deferred", self.ai_calls,
            "second Scout candidate must be deferred, not fall through to the shared budget")
        self.assertTrue(m.is_new(self._db(), "facebook:scout-deferred"),
            "a Scout candidate starved of its own budget stays retry-eligible, not discarded")

    def test_fresh_scout_candidate_gets_isolated_slot_ahead_of_old_backlog(self):
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast"}
        self._serve(saved_search, [])
        old = p.make_listing("facebook", "scout-old",
            "Loro Piana Cashmere Sweater Mens Medium Grey", 300,
            "https://www.facebook.com/marketplace/item/scout-old/")
        old["_scout_discovered_at"] = (
            datetime.now(timezone.utc) - timedelta(hours=1)
        ).isoformat()
        fresh = p.make_listing("facebook", "scout-fresh",
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 150,
            "https://www.facebook.com/marketplace/item/scout-fresh/")
        fresh["_scout_discovered_at"] = datetime.now(timezone.utc).isoformat()

        with mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[old, fresh]):
            m.run()

        self.assertEqual(
            self.ai_calls,
            ["facebook:scout-fresh"],
            "recent discovery must beat a higher-priced old Scout row for the isolated slot",
        )

    def test_scout_queue_keeps_deferred_unmatched_and_malformed_rows(self):
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast",
                        "platforms": ["facebook"]}
        self._serve(saved_search, [])
        rows = [
            {"platform": "facebook", "itemId": "checked", "title": "Loro Piana Cashmere Sweater Mens Medium",
             "price": 185, "itemWebUrl": "https://example.test/checked", "imageUrl": "", "description": "",
             "scoutSearchQuery": "loro piana sweater"},
            {"platform": "facebook", "itemId": "deferred", "title": "Loro Piana Cashmere Sweater Mens Small",
             "price": 165, "itemWebUrl": "https://example.test/deferred", "imageUrl": "", "description": "",
             "scoutSearchQuery": "loro piana sweater"},
            {"platform": "facebook", "itemId": "unmatched", "title": "Loro Piana Cashmere Sweater Mens Large",
             "price": 155, "itemWebUrl": "https://example.test/unmatched", "imageUrl": "", "description": "",
             "scoutSearchQuery": "removed target"},
        ]
        queue_path = self.tmpdir / "scout_queue.jsonl"
        queue_path.write_text("\n".join(json.dumps(row) for row in rows) + "\nnot-json\n", encoding="utf-8")

        with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
            m.run()

        remaining = queue_path.read_text(encoding="utf-8").splitlines()
        remaining_ids = {
            json.loads(line)["itemId"] for line in remaining if line.startswith("{")
        }
        self.assertEqual(remaining_ids, {"deferred", "unmatched"})
        self.assertIn("not-json", remaining)

    def test_scout_alert_send_failure_stays_in_queue(self):
        self._patch("SCOUT_AI_CHECK_LIMIT", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        self._patch("send_alert", mock.Mock(side_effect=RuntimeError("ntfy unavailable")))
        notify_failure = self._patch("notify_bot_down", mock.Mock())
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast",
                        "platforms": ["facebook"]}
        self._serve(saved_search, [])
        row = {"platform": "facebook", "itemId": "send-failed",
               "title": "Loro Piana Cashmere Sweater Mens Medium", "price": 185,
               "itemWebUrl": "https://example.test/send-failed", "imageUrl": "", "description": "",
               "scoutSearchQuery": "loro piana sweater"}
        queue_path = self.tmpdir / "scout_queue.jsonl"
        queue_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

        with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
            with self.assertRaisesRegex(RuntimeError, "alert delivery failure"):
                m.run()

        self.assertEqual(json.loads(queue_path.read_text(encoding="utf-8"))["itemId"], "send-failed")
        notify_failure.assert_called_once()
        (failure_record,) = self._alert_log_records()
        self.assertEqual(failure_record["verdict"], "DELIVERY_FAILED")
        self.assertIs(failure_record["delivered"], False)
        self.assertIn("ntfy unavailable", failure_record["delivery_error"])

    def test_seen_db_failure_after_send_is_not_a_delivery_failure(self):
        # A single transient hiccup (SQLite momentarily locked) must be
        # absorbed by mark_seen()'s retry-with-backoff, so the seen marker
        # still lands and no loud notify_bot_down fires for a blip that
        # recovered on its own.
        item_id = "v1|555444333222|0"
        item = self._ebay_item(
            item_id, "Loro Piana Cashmere Sweater Mens Medium Navy", 180.0
        )
        self._serve({
            "query": "loro piana sweater", "max_price": 400,
            "category_id": "11484", "enabled": True, "profile": "fast",
        }, [item])
        real_mark_seen = m.mark_seen
        hiccup_calls = {"count": 0}

        def mark_seen_with_one_db_hiccup(conn, seen_item_id, *args):
            if seen_item_id == item_id and hiccup_calls["count"] == 0:
                hiccup_calls["count"] += 1
                raise sqlite3.OperationalError("database is temporarily locked")
            return real_mark_seen(conn, seen_item_id, *args)

        self._patch("mark_seen", mark_seen_with_one_db_hiccup)
        notify_failure = self._patch("notify_bot_down", mock.Mock())

        with mock.patch.object(m.time, "sleep"):
            m.run()

        self.assertEqual([alert["listing"]["itemId"] for alert in self.alerts], [item_id])
        notify_failure.assert_not_called()
        self.assertFalse(m.is_new(self._db(), item_id))
        (record,) = self._alert_log_records()
        self.assertEqual(record["verdict"], "REVIEW")
        self.assertIs(record["delivered"], True)
        self.assertNotIn("delivery_error", record)

    def test_seen_db_failure_persisting_after_retries_notifies_loudly(self):
        # If mark_seen() is STILL failing after all retries, the item never
        # actually got marked seen even though the alert log says
        # delivered=True. That's the exact double-send gap - it must not
        # pass silently, so notify_bot_down has to fire.
        item_id = "v1|666555444333|0"
        item = self._ebay_item(
            item_id, "Loro Piana Cashmere Sweater Mens Medium Navy", 180.0
        )
        self._serve({
            "query": "loro piana sweater", "max_price": 400,
            "category_id": "11484", "enabled": True, "profile": "fast",
        }, [item])
        real_mark_seen = m.mark_seen

        def mark_seen_always_locked(conn, seen_item_id, *args):
            if seen_item_id == item_id:
                raise sqlite3.OperationalError("database is temporarily locked")
            return real_mark_seen(conn, seen_item_id, *args)

        self._patch("mark_seen", mark_seen_always_locked)
        notify_failure = self._patch("notify_bot_down", mock.Mock())

        with mock.patch.object(m.time, "sleep"):
            with self.assertLogs("ebay_deal_alert", level="ERROR") as captured:
                m.run()

        self.assertEqual([alert["listing"]["itemId"] for alert in self.alerts], [item_id])
        notify_failure.assert_called_once()
        self.assertIn("failed to persist seen marker", notify_failure.call_args[0][0])
        self.assertTrue(m.is_new(self._db(), item_id))
        self.assertTrue(any("failed to persist seen marker" in line for line in captured.output))

    def test_alert_log_failure_after_send_still_marks_exact_item_seen(self):
        # Regression for the live duplicate shape: delivery succeeded, but
        # append_alert_log used to run before mark_seen and an I/O failure
        # therefore left the exact canonical marketplace item eligible next
        # run. A second AI pass could then give the same title/price a new
        # estimate and send it again.
        item_id = "depop:854045330"
        listing = {
            "itemId": item_id,
            "platform": "depop",
            "title": "Vintage Salvatore Ferragamo red leather continental wallet",
            "description": "Vintage Salvatore Ferragamo red leather continental wallet",
            "price": {"value": 28.0, "currency": "USD"},
            "itemWebUrl": "https://www.depop.com/products/example-wallet/",
            "image": {"imageUrl": "https://media-photos.depop.com/P0.jpg"},
        }
        self._patch("SAVED_SEARCHES", [{
            "query": "ferragamo wallet", "max_price": 60,
            "category_id": "11484", "enabled": True, "profile": "slow",
            "platforms": ["depop"],
        }])
        self._patch("search_ebay", lambda token, search: ([], 0))
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            "ferragamo wallet": [listing]
        })
        self._patch(
            "append_alert_log",
            mock.Mock(side_effect=OSError("alerts log disk write failed")),
        )
        notify_failure = self._patch("notify_bot_down", mock.Mock())

        with self.assertLogs("ebay_deal_alert", level="ERROR") as captured:
            m.run()

        self.assertEqual([alert["listing"]["itemId"] for alert in self.alerts], [item_id])
        self.assertFalse(m.is_new(self._db(), item_id))
        # Delivery and dedupe still succeeded, so this must not be reported
        # as a delivery failure or make the item alertable again - but it
        # must not be silent either: the digest just lost a history row.
        notify_failure.assert_called_once()
        self.assertIn("alert-log record failed to write", notify_failure.call_args[0][0])
        self.assertTrue(any("failed to append the delivered alert log" in line
                            for line in captured.output))

    def test_append_alert_log_real_write_failure_after_send_notifies_loudly(self):
        # Regression for the swallowed-OSError gap: append_alert_log() used
        # to catch every OSError internally and just log a warning, so this
        # exact scenario (a REAL disk write failure, not a mocked function)
        # could never be observed by the post-delivery call site at all.
        # Force a genuine OSError by pointing ALERTS_LOG_PATH at a directory
        # - opening a directory for append raises a real OSError, no mocking
        # of append_alert_log itself.
        item_id = "depop:900111222"
        listing = {
            "itemId": item_id,
            "platform": "depop",
            "title": "Vintage Salvatore Ferragamo red leather continental wallet",
            "description": "Vintage Salvatore Ferragamo red leather continental wallet",
            "price": {"value": 28.0, "currency": "USD"},
            "itemWebUrl": "https://www.depop.com/products/example-wallet/",
            "image": {"imageUrl": "https://media-photos.depop.com/P0.jpg"},
        }
        self._patch("SAVED_SEARCHES", [{
            "query": "ferragamo wallet", "max_price": 60,
            "category_id": "11484", "enabled": True, "profile": "slow",
            "platforms": ["depop"],
        }])
        self._patch("search_ebay", lambda token, search: ([], 0))
        self._patch("EBAY_SCRAPE_ENABLED", False)
        self._patch("prefetch_marketplaces", lambda now, conn, **kwargs: {
            "ferragamo wallet": [listing]
        })
        bad_log_path = self.tmpdir / "alerts_log_is_a_dir.jsonl"
        bad_log_path.mkdir()
        self._patch("ALERTS_LOG_PATH", bad_log_path)
        notify_failure = self._patch("notify_bot_down", mock.Mock())

        with self.assertLogs("ebay_deal_alert", level="WARNING") as captured:
            m.run()

        self.assertEqual([alert["listing"]["itemId"] for alert in self.alerts], [item_id])
        self.assertFalse(m.is_new(self._db(), item_id))
        notify_failure.assert_called_once()
        self.assertIn("alert-log record failed to write", notify_failure.call_args[0][0])
        self.assertTrue(any("Failed to write alerts log" in line for line in captured.output))

    def test_max_alerts_exit_only_acknowledges_scout_rows_already_sent(self):
        self._patch("SCOUT_AI_CHECK_LIMIT", 2)
        self._patch("MAX_ALERTS_PER_RUN", 1)
        self._patch("MARKETPLACES_ENABLED", [])
        self._patch("prefetch_marketplaces", _REAL_PREFETCH_MARKETPLACES)
        saved_search = {"query": "loro piana sweater", "max_price": 400,
                        "category_id": "11484", "enabled": True, "profile": "fast",
                        "platforms": ["facebook"]}
        self._serve(saved_search, [])
        rows = [
            {"platform": "facebook", "itemId": "first", "title": "Loro Piana Cashmere Sweater Mens Medium",
             "price": 200, "itemWebUrl": "https://example.test/first", "imageUrl": "", "description": "",
             "scoutSearchQuery": "loro piana sweater"},
            {"platform": "facebook", "itemId": "later", "title": "Loro Piana Cashmere Sweater Mens Small",
             "price": 150, "itemWebUrl": "https://example.test/later", "imageUrl": "", "description": "",
             "scoutSearchQuery": "loro piana sweater"},
        ]
        queue_path = self.tmpdir / "scout_queue.jsonl"
        queue_path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

        with mock.patch.object(m.scout_queue, "SCOUT_QUEUE_PATH", queue_path):
            m.run()

        remaining = [json.loads(line)["itemId"] for line in queue_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(remaining, ["later"])

    def test_official_api_candidates_ignore_scrape_budget(self):
        # EBAY_SCRAPE_AI_CHECK_LIMIT being exhausted must NOT leak into the
        # main pipeline: an official-API candidate still gets its check
        # against GEMINI_CALL_LIMIT as usual, while a scrape-lane candidate
        # sharing the same run is deferred instead of stealing a main-budget
        # slot.
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 0)
        self._patch("GEMINI_CALL_LIMIT", 1)
        official_id = "v1|364512889011|0"
        scrape_id = "v1|999888777222|0"
        official = self._ebay_item(official_id,
            "Loro Piana Cashmere Crewneck Sweater Mens Medium Navy", 180.0)
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    [official])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        scraped = self._ebay_item(scrape_id,
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 165.0)
        with mock.patch.object(m.ebay_scrape, "search_ebay_scraped",
                                lambda query, max_price=None, category_id=None: [scraped]):
            m.run()

        self.assertIn(official_id, self.ai_calls,
            "official-API candidate is checked against GEMINI_CALL_LIMIT normally, "
            "unaffected by the exhausted scrape budget")
        self.assertNotIn(scrape_id, self.ai_calls,
            "scrape-lane candidate must NOT consume the main budget as a fallback")
        self.assertTrue(m.is_new(self._db(), scrape_id),
            "scrape-lane candidate starved of its own budget is left retry-eligible, not discarded")

    def test_scrape_lane_budget_exhaustion_defers_later_scrape_candidates(self):
        # Once EBAY_SCRAPE_AI_CHECK_LIMIT checks are used up in a run,
        # further scrape-lane candidates get the shared retry-eligible
        # "no AI price" marker (same contract as every other starved
        # candidate) rather than being silently dropped OR falling through
        # to the main budget. GEMINI_CALL_LIMIT is left HIGH here
        # specifically to prove no fallback happens - 3 free main-budget
        # slots go unused while the second scrape-lane candidate is deferred.
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 1)
        self._patch("GEMINI_CALL_LIMIT", 3)
        checked_id = "v1|999888777333|0"
        deferred_id = "v1|999888777444|0"
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    [])
        self._patch("EBAY_SCRAPE_ENABLED", True)
        checked = self._ebay_item(checked_id,
            "Loro Piana Cashmere Sweater Mens Medium Grey", 185.0)
        deferred = self._ebay_item(deferred_id,
            "Loro Piana Cashmere Sweater Mens Small Charcoal", 165.0)
        with mock.patch.object(m.ebay_scrape, "search_ebay_scraped",
                                lambda query, max_price=None, category_id=None: [checked, deferred]):
            m.run()

        self.assertEqual(len(self.ai_calls), 1,
            "exactly ONE scrape-lane AI check for two scrape candidates - the "
            "second must NOT fall through to the free main budget")
        self.assertIn(checked_id, self.ai_calls,
            "the priority-first scrape candidate gets the run's single scrape check")
        conn = self._db()
        self.assertTrue(m.is_new(conn, deferred_id),
            "starved scrape-lane candidate is retry-eligible, not marked seen")
        logged = {r["item_id"]: r for r in self._alert_log_records()}
        self.assertIn("no AI price", logged[deferred_id]["reason"],
            "deferred scrape-lane candidate carries the shared 'no AI price' retry marker")

    def test_remaining_isolated_scrape_slot_uses_pretriage_not_scrape_return_order(self):
        # Poker scrape rows now use their existing shared reservation. This
        # locks down the remaining one-call scrape lane itself: a completed
        # no-price retry must not take its slot merely because it was returned
        # first and costs more than a never-checked candidate. That is the
        # hard-evidence repeat_failure_tier in _pretriage_score().
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("EBAY_SCRAPE_AI_CHECK_LIMIT", 1)
        repeat_id = "v1|isolated-repeat-watch|0"
        fresh_id = "v1|isolated-fresh-watch|0"
        self._serve(
            {
                "query": "omega watch",
                "category": "watches",
                "category_id": "31387",
                "max_price": 400,
                "enabled": True,
                "profile": "fast",
            },
            [],
        )
        self._patch("EBAY_SCRAPE_ENABLED", True)
        repeat = self._ebay_item(
            repeat_id, "Omega Seamaster Automatic Watch", 300.0,
        )
        fresh = self._ebay_item(
            fresh_id, "Omega Speedmaster Professional Watch", 150.0,
        )
        conn = m.init_db()
        try:
            conn.execute(
                "INSERT INTO ai_pending (item_id, first_seen_at, ai_no_price_attempts) "
                "VALUES (?, ?, ?)",
                (
                    repeat_id,
                    (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
                    1,
                ),
            )
            conn.commit()
        finally:
            conn.close()

        with mock.patch.object(
            m.ebay_scrape,
            "search_ebay_scraped",
            lambda query, max_price=None, category_id=None: [repeat, fresh],
        ):
            m.run()

        self.assertEqual(
            self.ai_calls,
            [fresh_id],
            "the isolated scrape slot must reach the never-checked watch, not the first/older retry",
        )

    def test_knitwear_candidate_needing_ai_is_also_not_discarded(self):
        # Sibling of the test below, deliberately routed through a DIFFERENT
        # gate bar. "loro piana sweater" hits the loro piana/cucinelli bar,
        # which is checked BEFORE the knitwear bar - so that test alone
        # leaves the knitwear path completely unguarded. Proven by mutation
        # testing: deleting the knitwear fix left the whole suite green,
        # while deleting the loro piana fix correctly failed it. Both bars
        # had the identical defect and both need their own regression.
        self._patch("GEMINI_CALL_LIMIT", 0)
        item_id = "v1|364512889022|0"
        self._serve({"query": "johnstons elgin cashmere", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Johnstons of Elgin Cashmere Sweater Mens Large Grey",
                                     120.0)])

        m.run()

        self.assertEqual(self.ai_calls, [], "budget was zero - no AI call should have happened")
        conn = self._db()
        self.assertTrue(
            m.is_new(conn, item_id),
            "a knitwear candidate that never got its AI check must NOT be marked "
            "seen - that discards it forever after zero evaluation",
        )
        self.assertIn(
            item_id, m.get_ai_pending_minutes(conn, [item_id]),
            "it must be parked in the ai_pending backlog to win an AI slot later",
        )

    def test_candidate_needing_ai_is_not_discarded_before_being_checked(self):
        # Regression for bug (a). With the AI budget at zero, a Loro Piana
        # knitwear candidate gets NO photo check this run - and must
        # therefore stay retryable, not be thrown away permanently. The bug
        # was the gate returning a permanent "deal_rating 'None' below
        # Steal" for the not-checked-yet state, which PASS 3's pre-AI skip
        # then acted on: verdict PASS, mark_seen, gone forever. Every
        # Loro Piana / Cucinelli / knitwear search could never alert at all.
        self._patch("GEMINI_CALL_LIMIT", 0)
        item_id = "v1|364512889011|0"
        self._serve({"query": "loro piana sweater", "max_price": 400,
                     "category_id": "11484", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Loro Piana Cashmere Crewneck Sweater Mens Medium Navy",
                                     180.0)])

        m.run()

        self.assertEqual(self.ai_calls, [], "budget was zero - no AI call should have happened")
        conn = self._db()
        self.assertTrue(
            m.is_new(conn, item_id),
            "a candidate that never got its AI check must NOT be marked seen - "
            "marking it seen discards it forever after zero evaluation",
        )
        self.assertIn(
            item_id, m.get_ai_pending_minutes(conn, [item_id]),
            "it must be parked in the ai_pending backlog so PASS 2 can age it "
            "up and win it an AI slot on a later run",
        )
        # And it left a diagnosable trace with the retry-eligible marker,
        # not a permanent rejection reason.
        (record,) = self._alert_log_records()
        self.assertIn("no AI price", record["reason"])

    def test_known_stale_listing_is_finalized_before_any_spare_ai_slot(self):
        # Three shared slots are deliberately available for only two rows.
        # A priority demotion alone would still let both reach the provider;
        # the stale row must be removed before PASS 3 can spend the spare one.
        self._patch("GEMINI_CALL_LIMIT", 3)
        stale_id = "v1|stale-source-age|0"
        fresh_id = "v1|fresh-source-age|0"
        stale = self._ebay_item(
            stale_id,
            "Alden Shell Cordovan Longwing Shoes Mens 10 D",
            300.0,
        )
        stale["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(days=3)
        ).isoformat()
        fresh = self._ebay_item(
            fresh_id,
            "Alden Shell Cordovan Plain Toe Shoes Mens 10 D",
            180.0,
        )
        fresh["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        ).isoformat()
        self._serve(
            {
                "query": "alden shell cordovan shoes",
                "max_price": 400,
                "category_id": "24087",
                "category": "footwear",
                "enabled": True,
                "profile": "fast",
            },
            [stale, fresh],
        )

        m.run()

        self.assertEqual(self.ai_calls, [fresh_id])
        records = {record["item_id"]: record for record in self._alert_log_records()}
        self.assertEqual(records[stale_id]["disposition_code"], "STALE_LISTING")
        self.assertIn("suppressed before AI", records[stale_id]["reason"])
        self.assertGreaterEqual(records[stale_id]["listing_age_days"], 3)
        self.assertFalse(m.is_new(self._db(), stale_id))

    def test_pending_age_filters_timestamp_less_adapter_before_ai(self):
        self._patch("GEMINI_CALL_LIMIT", 3)
        stale = p.make_listing(
            "offerup",
            "stale-observed-age",
            "Alden Shell Cordovan Longwing Shoes Mens 10 D",
            300.0,
            "https://offerup.com/item/detail/stale-observed-age",
        )
        fresh_id = "v1|fresh-next-to-observed|0"
        fresh = self._ebay_item(
            fresh_id,
            "Alden Shell Cordovan Plain Toe Shoes Mens 10 D",
            180.0,
        )
        fresh["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(minutes=30)
        ).isoformat()
        self._serve(
            {
                "query": "alden shell cordovan shoes",
                "max_price": 400,
                "category_id": "24087",
                "category": "footwear",
                "enabled": True,
                "profile": "fast",
            },
            [stale, fresh],
        )
        conn = m.init_db()
        conn.execute(
            "INSERT INTO ai_pending (item_id, first_seen_at) VALUES (?, ?)",
            (
                stale["itemId"],
                (datetime.now(timezone.utc) - timedelta(days=2)).isoformat(),
            ),
        )
        conn.commit()
        conn.close()

        m.run()

        self.assertEqual(self.ai_calls, [fresh_id])
        records = {record["item_id"]: record for record in self._alert_log_records()}
        self.assertEqual(
            records[stale["itemId"]]["disposition_code"],
            "STALE_LISTING",
        )
        self.assertGreaterEqual(records[stale["itemId"]]["listing_age_days"], 2)

    def test_all_stale_drought_keeps_only_one_fast_liquidity_probe(self):
        # The post-AI gate intentionally allows fast-liquidity exceptions.
        # In an all-stale drought, probe only the least-stale row so that
        # exception remains reachable without burning every available slot.
        self._patch("GEMINI_CALL_LIMIT", 3)
        newer_id = "v1|stale-drought-newer|0"
        older_id = "v1|stale-drought-older|0"
        newer = self._ebay_item(
            newer_id,
            "Alden Shell Cordovan Longwing Shoes Mens 10 D",
            180.0,
        )
        newer["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(days=2)
        ).isoformat()
        older = self._ebay_item(
            older_id,
            "Alden Shell Cordovan Plain Toe Shoes Mens 10 D",
            300.0,
        )
        older["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(days=5)
        ).isoformat()
        self._serve(
            {
                "query": "alden shell cordovan shoes",
                "max_price": 400,
                "category_id": "24087",
                "category": "footwear",
                "enabled": True,
                "profile": "fast",
            },
            [older, newer],
        )

        m.run()

        self.assertEqual(self.ai_calls, [newer_id])
        records = {record["item_id"]: record for record in self._alert_log_records()}
        self.assertEqual(records[older_id]["disposition_code"], "STALE_LISTING")
        self.assertIn("drought fallback", records[older_id]["reason"])
        self.assertTrue(records[newer_id]["delivered"])

    def test_alert_requires_a_real_ai_check(self):
        # "every alert must be AI-vetted" - a failed/abstaining AI call
        # (None) is not a vetted check, so even a grab_on_sight-tier
        # candidate that would otherwise blind-trust straight through the
        # gate must not alert. Real report behind the rule: 10 of 15 suit
        # alerts in one flood had deal_rating None - zero price evidence,
        # alerted purely on brand tier.
        self.ai_result = None
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        self.assertEqual(len(self.ai_calls), 1, "the AI check must actually be attempted")
        self.assertEqual(self.alerts, [], "no AI verdict means no alert, brand tier notwithstanding")
        (record,) = self._alert_log_records()
        self.assertIn("no AI price", record["reason"])

    def test_alert_fires_when_ai_confirms_a_steal(self):
        # The other side of the same gate: a real AI check that confirms a
        # steal (900 resale vs a 212 landed cost, high confidence, no
        # damage) must actually reach send_alert - exactly once.
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])
        log_state_during_send = []

        def capture_send(result):
            log_state_during_send.append(self._alert_log_records())
            self.alerts.append(result)

        self._patch("send_alert", capture_send)

        m.run()

        self.assertEqual(log_state_during_send, [[]], "alert log must be empty until send succeeds")
        self.assertEqual(len(self.alerts), 1, "an AI-confirmed steal must alert exactly once")
        alerted = self.alerts[0]
        self.assertEqual(alerted["deal_rating"], "Steal")
        self.assertEqual(alerted["listing"]["itemId"], item_id)
        (delivered_record,) = self._alert_log_records()
        self.assertIs(delivered_record["delivered"], True)
        self.assertFalse(m.is_new(self._db(), item_id), "an alerted item is seen")

    def test_reported_zegna_wool_quarter_zip_false_steal_is_suppressed(self):
        # Faithful production regression: $67.99 + tax = $72.06, while the
        # vision result says $800 retail / $250 resale and slow liquidity.
        # The mainline-wool calibration must change the $250 estimate before
        # compute_deal_rating and the knitwear gate must suppress the alert.
        self.ai_result = {
            "damage_found": False,
            "weird_logo_found": False,
            "looks_good": True,
            "summary": "Black Ermenegildo Zegna wool quarter-zip in used condition",
            "visible_brand_evidence": "Ermenegildo Zegna neck label",
            "estimated_retail_price": 800,
            "estimated_resale_value": 250,
            "price_confidence": "medium",
            "fabric_from_tag": "100% wool",
            "fabric_confidence": "high",
            "liquidity": "slow",
            "peter_millar_back_crown_visible": None,
        }
        item_id = "v1|zegna-quarter-zip-regression|0"
        item = self._ebay_item(
            item_id,
            "Ermenegildo Zegna Sweater Quarter Zip Wool Mens XL Black Made in Italy Luxury",
            67.99,
        )
        item["itemCreationDate"] = (
            datetime.now(timezone.utc) - timedelta(days=45)
        ).isoformat().replace("+00:00", "Z")
        # A garment-matched query median still mixes ordinary wool with
        # couture/cashmere tiers. It must not undo the item-level ceiling.
        item["sold_comp_median"] = 250
        item["sold_comp_count"] = 6
        self._serve(
            {
                "query": "zegna quarter zip",
                "max_price": 100,
                "category_id": "11484",
                "category": "knitwear",
                "enabled": True,
                "profile": "slow",
            },
            [item],
        )

        m.run()

        self.assertEqual(self.alerts, [], "the reported false Steal must not send again")
        (record,) = self._alert_log_records()
        self.assertEqual(record["estimated_retail_price"], 800)
        self.assertEqual(record["estimated_resale_value"], 100)
        self.assertEqual(record["deal_rating"], "Fair")
        self.assertIs(record["has_sold_comps"], True)
        self.assertIn("knitwear bar", record["reason"])

    def test_deepseek_sanity_suppresses_part_accessory_only(self):
        # The vision AI check passed (self.ai_result is AI_STEAL), but the
        # cheap text-only DeepSeek pass catches what the photos don't
        # disclose - here a watch strap sold as if it were the watch. The
        # alert must be suppressed, logged as PASS, and the item marked seen.
        sanity_calls = []
        self._patch("_call_deepseek_text_json",
                    lambda prompt: sanity_calls.append(prompt) or {
                        "is_complete_item": False,
                        "is_part_or_accessory": True,
                        "reason": "listing is a watch strap only, not the watch",
                    })
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Shoe Strap - Accessory Only",
                                     200.0)])

        m.run()

        self.assertEqual(self.alerts, [], "a part/accessory-only listing must not alert")
        self.assertEqual(len(sanity_calls), 1,
                         "the sanity check must run on a candidate that reached the alert point")
        (record,) = self._alert_log_records()
        self.assertEqual(record["verdict"], "PASS")
        self.assertIn("DeepSeek sanity check", record["reason"])
        self.assertFalse(m.is_new(self._db(), item_id), "a suppressed listing is marked seen")

    def test_deepseek_sanity_passes_complete_item_still_alerts(self):
        # A complete, wearable item clears the sanity pass and alerts
        # exactly as before - the pass is a filter, not a new gate.
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        self.assertEqual(len(self.alerts), 1, "a complete item still alerts normally")
        self.assertEqual(self.alerts[0]["listing"]["itemId"], item_id)

    def test_deepseek_sanity_exception_fails_open(self):
        # A DeepSeek API hiccup must never be the reason a real steal gets
        # suppressed - this is a bonus filter, not a required gate. The text
        # call raising (timeout, 5xx, bad JSON) still lets the alert fire.
        self._patch("_call_deepseek_text_json",
                    mock.Mock(side_effect=requests.exceptions.Timeout("deepseek down")))
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        self.assertEqual(len(self.alerts), 1, "a failed sanity check fails OPEN - the alert still fires")
        self.assertEqual(self.alerts[0]["listing"]["itemId"], item_id)

    def test_deepseek_second_opinion_lowers_medium_confidence_estimate(self):
        # The vision AI's medium-confidence resale guess is the weakest link
        # in the alert path, so a text-only DeepSeek second opinion re-
        # estimates from the same evidence. When DeepSeek's number is more
        # conservative, it must win and drive the deal rating.
        self.ai_result = dict(self.AI_STEAL)
        self.ai_result["price_confidence"] = "medium"
        self.ai_result["estimated_resale_value"] = 900
        self.ai_result["visible_brand_evidence"] = "Leather insole stamps 'Alden'"

        def _dispatch(prompt):
            if "estimated_resale_value" in prompt:
                return {"estimated_resale_value": 600, "reasoning": "text evidence suggests lower"}
            return {"is_complete_item": True, "is_part_or_accessory": False, "reason": "ok"}
        self._patch("_call_deepseek_text_json", _dispatch)
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["estimated_resale_value"], 600,
                         "the more conservative second-opinion estimate must win")
        self.assertEqual(self.alerts[0]["deal_rating"], "Great Deal",
                         "600 resale vs 200 ask is a 66% discount - Great Deal, not the old Steal")
        self.assertTrue(
            any("second opinion" in (f or "").lower() for f in self.alerts[0].get("flags", [])),
            "the adjustment must leave a trace in the alert flags",
        )

    def test_deepseek_second_opinion_skipped_for_high_confidence(self):
        # A high-confidence vision result is not "borderline" - the second
        # opinion must not run at all, and the estimate passes through
        # untouched.
        second_opinion = self._patch("_deepseek_second_opinion", mock.Mock())
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        second_opinion.assert_not_called()
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["estimated_resale_value"], 900)
        self.assertEqual(self.alerts[0]["deal_rating"], "Steal")

    def test_deepseek_second_opinion_skipped_when_comp_overrides(self):
        # Real Grailed sold comps (median 700, n=6) already override a
        # medium-confidence AI guess before the rating is computed - a second
        # opinion on a number that's about to be replaced is wasted, so it
        # must not be called at all.
        self.ai_result = dict(self.AI_STEAL)
        self.ai_result["price_confidence"] = "medium"
        self.ai_result["estimated_resale_value"] = 900
        second_opinion = self._patch("_deepseek_second_opinion", mock.Mock())
        item_id = "v1|375288104417|0"
        item = self._ebay_item(item_id,
                               "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                               200.0)
        item["sold_comp_median"] = 700.0
        item["sold_comp_count"] = 6
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [item])

        m.run()

        second_opinion.assert_not_called()
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["estimated_resale_value"], 700,
                         "the real sold-comp median must win over the AI guess")

    def test_deepseek_second_opinion_exception_fails_open(self):
        # A DeepSeek API hiccup (timeout/5xx/bad JSON) must never change the
        # estimate or block an alert - the second opinion fails OPEN, exactly
        # like the sanity pass.
        self.ai_result = dict(self.AI_STEAL)
        self.ai_result["price_confidence"] = "medium"
        self.ai_result["estimated_resale_value"] = 900
        self._patch("_call_deepseek_text_json",
                    mock.Mock(side_effect=requests.exceptions.Timeout("deepseek down")))
        item_id = "v1|375288104417|0"
        self._serve({"query": "alden shoes", "max_price": 400,
                     "category_id": "24087", "enabled": True, "profile": "fast"},
                    [self._ebay_item(item_id,
                                     "Alden Shell Cordovan Longwing Blucher 10 D Color 8",
                                     200.0)])

        m.run()

        self.assertEqual(len(self.alerts), 1, "a failed second opinion fails OPEN - the alert still fires")
        self.assertEqual(self.alerts[0]["estimated_resale_value"], 900,
                         "the original estimate must be untouched")
        self.assertEqual(self.alerts[0]["deal_rating"], "Steal")

    def test_mid_run_429_also_stops_the_auction_lane(self):
        # ebay_circuit_closed is computed ONCE before PASS 1. A real 429 on
        # a regular search mid-loop trips the breaker and clears
        # ebay_this_run (stopping further REGULAR searches), but the local
        # ebay_circuit_closed flag was never updated - so the always-on
        # auction branch, which checks THAT flag, kept firing up to 3 more
        # eBay calls into the lockout that had just been declared.
        auction_calls = []
        self._patch("search_ebay_ending_soon_auctions",
                    lambda token, search: auction_calls.append(search["query"]) or ([], None))
        self._patch("EBAY_AUCTION_SEARCHES",
                    [{"query": "canali suit", "category_id": "11484",
                      "max_price": 400, "enabled": True}])
        self._patch("SAVED_SEARCHES",
                    [{"query": "canali suit", "max_price": 400,
                      "category_id": "11484", "enabled": True, "profile": "fast"}])

        def _raise_429(token, search):
            resp = mock.Mock()
            resp.status_code = 429
            raise requests.exceptions.HTTPError(response=resp)

        self._patch("search_ebay", _raise_429)

        m.run()

        self.assertEqual(auction_calls, [],
                         "a mid-run 429 must also stop the auction lane, not just the regular rotation")

    def test_exhausted_monthly_budget_overrides_category_no_ai_disposition(self):
        snapshot = {
            "month": "2026-09",
            "reserved_usd": 10.0,
            "calls": 1000,
            "cap_usd": 10.0,
            "required_usd": 0.01,
            "exhausted": True,
            "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            "event_key": "2026-09:10.000000",
        }
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: dict(snapshot),
        )
        budget_notify = self._patch(
            "_notify_paid_ai_budget_exhausted_once", mock.Mock(return_value=True)
        )
        self.ai_result = None
        item_id = "v1|budget-watch|0"
        self._serve(
            {
                "query": "omega watch",
                "category": "watches",
                "category_id": "31387",
                "max_price": 1000,
                "enabled": True,
                "profile": "fast",
            },
            [self._ebay_item(item_id, "Omega Seamaster Automatic Mens Watch", 500)],
        )

        m.run()

        (record,) = self._alert_log_records()
        self.assertEqual(record["disposition_code"], "MONTHLY_BUDGET_EXHAUSTED")
        self.assertTrue(record["monthly_ai_budget_exhausted"])
        self.assertEqual(record["ai_paid_reserved_usd"], 10.0)
        self.assertEqual(record["ai_paid_budget_cap_usd"], 10.0)
        self.assertEqual(record["ai_paid_budget_reset_at"], "2026-10-01T00:00:00+00:00")
        self.assertTrue(m.is_new(self._db(), item_id), "budget deferral must remain retryable")
        self.assertGreaterEqual(budget_notify.call_count, 1)

    def test_paid_cap_does_not_relabel_a_free_lane_slot_deferral(self):
        snapshot = {
            "month": "2026-09",
            "reserved_usd": 10.0,
            "calls": 1000,
            "cap_usd": 10.0,
            "required_usd": 0.01,
            "exhausted": True,
            "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            "event_key": "2026-09:10.000000",
        }
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("GEMINI_BATCH_SIZE", 3)
        self._patch(
            "_paid_ai_budget_snapshot",
            lambda required_usd=0.0, now=None: {
                **snapshot,
                "required_usd": required_usd,
            },
        )
        self._patch(
            "_notify_paid_ai_budget_exhausted_once",
            mock.Mock(return_value=False),
        )
        listings = [
            self._ebay_item(
                "v1|free-slot-deferred|0",
                "Ermenegildo Zegna Cashmere Sweater Grey",
                21,
            ),
        ]
        self._serve(
            {
                "query": "zegna sweater",
                "category": "knitwear",
                "category_id": "260012",
                "max_price": 400,
                "enabled": True,
                "profile": "fast",
            },
            listings,
        )

        m.run()

        records = {
            record["item_id"]: record for record in self._alert_log_records()
        }
        deferred = records["v1|free-slot-deferred|0"]
        self.assertEqual(deferred["disposition_code"], "NO_AI_BUDGET")
        self.assertNotIn("monthly_ai_budget_exhausted", deferred)
        self.assertEqual(self.ai_calls, [])
        self.assertIn(
            "v1|free-slot-deferred|0",
            m.get_ai_pending_minutes(self._db(), ["v1|free-slot-deferred|0"]),
        )

    def test_rogue_timeline_golf_auction_is_ai_vetted_with_26_minutes_left(self):
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("FOCUS_SEARCH_IDS", ["golf-irons"])
        self._patch("SAVED_SEARCHES", [{
            "id": "golf-irons",
            "query": "golf irons set",
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
        }])
        self._patch("EBAY_AUCTION_SEARCHES", [dict(m.GOLF_EBAY_AUCTION_SEARCH)])
        self._patch("search_ebay", lambda _token, _search: ([], 0))
        rogue = self._auction_item(
            "v1|237080223566|0",
            "Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed Excellent Condition",
            # Was the real $132.50; at 8% tax that projects to a Good Deal.
            130.0,
            26.235,
            bid_count=7,
        )
        self._patch(
            "search_ebay_ending_soon_auctions",
            lambda _token, _search: ([rogue], 1),
        )
        self.ai_result = {
            "identified_brand": "Callaway",
            "brand_claims_present": True,
            "brand_claims_confirmed": True,
            "is_playable_first_set": True,
            "is_wanted_component": False,
            "is_starter_kit_quality": False,
            "is_left_handed": False,
            "handedness_confirmed": True,
            "damage_found": False,
            "looks_good": True,
            "counterfeit_suspected": False,
            "estimated_resale_value": 450.0,
            "price_confidence": "medium",
            "summary": "clean Callaway Rogue 5-P/A set",
        }

        m.run()

        self.assertEqual(self.ai_calls, ["v1|237080223566|0"])
        self.assertEqual(len(self.alerts), 1)
        self.assertAlmostEqual(
            self.alerts[0]["auction_minutes_remaining"], 26.235, places=3
        )
        self.assertTrue(self.alerts[0]["golf_ai_checked"])

    def _catalog_golf_ai(self, brand, model, year, resale=500.0):
        return {
            "identified_brand": brand,
            "identified_model": model,
            "model_release_year": year,
            "brand_claims_present": True,
            "brand_claims_confirmed": True,
            "is_playable_first_set": True,
            "is_wanted_component": False,
            "is_starter_kit_quality": False,
            "is_left_handed": False,
            "handedness_confirmed": True,
            "damage_found": False,
            "weird_logo_found": False,
            "looks_good": True,
            "counterfeit_suspected": False,
            "estimated_resale_value": resale,
            "price_confidence": "high",
            "summary": "clean matched right-handed iron set",
        }

    def _catalog_golf_search(self, search_id="golf-taylormade-p790-irons", max_price=500):
        return {
            "id": search_id,
            "query": "TaylorMade P790 irons -lefty",
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": max_price,
            "enabled": True,
            "profile": "fast",
        }

    def test_craigslist_apex_pickup_flows_through_catalog_steal_path(self):
        self._patch("_configured_gemini_api_keys", lambda: [])
        self.ai_result = self._catalog_golf_ai("Callaway", "Apex", 2014, resale=300)
        search = {
            "id": "golf-local-iron-set",
            "query": "iron set -junior -ladies -lefty",
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": 400,
            "enabled": True,
            "profile": "fast",
            "platforms": ["offerup", "craigslist"],
            "ebay": False,
        }
        listing = p.make_listing(
            "craigslist",
            "7957000000",
            "Callaway Apex iron set 5-PW",
            120,
            "https://columbia.craigslist.org/spo/d/apex-set/7957000000.html",
            image_url="https://images.craigslist.org/apex_600x450.jpg",
            description="Location: Columbia, SC (~3 mi)",
        )
        self._patch("SAVED_SEARCHES", [search])
        self._patch("FOCUS_SEARCH_IDS", [search["id"]])
        self._patch("EBAY_SCRAPE_ENABLED", False)
        ebay_search = self._patch("search_ebay", mock.Mock())
        self._patch(
            "prefetch_marketplaces",
            lambda _now, _conn, **_kwargs: {search["query"]: [listing]},
        )

        m.run()

        ebay_search.assert_not_called()
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["listing"]["platform"], "craigslist")
        self.assertEqual(self.alerts[0]["golf_delivery_path"], "catalog-steal")
        self.assertTrue(self.alerts[0]["shipping_cost_known"])

    def test_catalog_p790_at_330_landed_delivers_and_420_does_not(self):
        self._patch("_configured_gemini_api_keys", lambda: [])
        self.ai_result = self._catalog_golf_ai("TaylorMade", "P790", 2017)
        steal = self._ebay_item(
            "v1|catalog-p790-330|0",
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            254.62,  # 275 landed at 8% tax, cents rounded down to stay on the line
        )
        self._serve(self._catalog_golf_search(), [steal])
        m.run()
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0]["golf_delivery_path"], "catalog-steal")
        self.assertAlmostEqual(self.alerts[0]["golf_steal_ratio"], 0.55, places=4)

        over = self._ebay_item(
            "v1|catalog-p790-420|0",
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            420 / 1.08,
        )
        self._serve(self._catalog_golf_search(), [over])
        m.run()
        self.assertEqual(len(self.alerts), 1)

    def test_seen_catalog_item_is_rechecked_after_drop_and_alerts_on_crossing(self):
        self._patch("_configured_gemini_api_keys", lambda: [])
        self.ai_result = self._catalog_golf_ai("TaylorMade", "P790", 2017)
        item_id = "v1|catalog-price-drop|0"
        dropped = self._ebay_item(
            item_id,
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            270 / 1.08,
        )
        self._serve(self._catalog_golf_search(), [dropped])

        conn = m.init_db()
        try:
            m.mark_seen(
                conn,
                item_id,
                m.listing_fingerprint(dropped),
                300 / 1.08,
            )
        finally:
            conn.close()
        state = {
            "schema_version": 1,
            "items": {
                item_id: {
                    "landed_price": 300.0,
                    "observed_at": "2026-10-15T11:00:00+00:00",
                    "catalog_key": "taylormade p790",
                }
            },
        }
        self.assertTrue(m.save_golf_price_state(state))

        m.run()

        self.assertEqual(len(self.alerts), 1)
        alerted = self.alerts[0]
        self.assertEqual(alerted["listing"]["itemId"], item_id)
        self.assertTrue(alerted["golf_price_drop_recheck"])
        self.assertTrue(alerted["golf_price_drop_crossed_steal_line"])
        self.assertEqual(alerted["golf_delivery_path"], "catalog-steal")
        persisted = m.load_golf_price_state()
        self.assertEqual(persisted["items"][item_id]["landed_price"], 270.0)

    def test_seen_price_drop_does_not_alert_until_it_crosses_catalog_line(self):
        self._patch("_configured_gemini_api_keys", lambda: [])
        self.ai_result = self._catalog_golf_ai(
            "TaylorMade", "P790", 2017, resale=1000
        )
        item_id = "v1|catalog-price-drop-above-line|0"
        dropped = self._ebay_item(
            item_id,
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            288 / 1.08,
        )
        self._serve(self._catalog_golf_search(), [dropped])
        conn = m.init_db()
        try:
            m.mark_seen(
                conn,
                item_id,
                m.listing_fingerprint(dropped),
                320 / 1.08,
            )
        finally:
            conn.close()
        self.assertTrue(m.save_golf_price_state({
            "schema_version": 1,
            "items": {
                item_id: {
                    "landed_price": 320.0,
                    "observed_at": "2026-10-15T11:00:00+00:00",
                    "catalog_key": "taylormade p790",
                }
            },
        }))

        m.run()

        self.assertEqual(self.alerts, [])
        self.assertEqual(
            self.ai_calls,
            [item_id],
            "a qualifying markdown gets one real re-check even above the line",
        )
        (record,) = self._alert_log_records()
        self.assertTrue(record["golf_price_drop_recheck"])
        self.assertFalse(record["golf_price_drop_crossed_steal_line"])
        self.assertEqual(record["disposition_code"], "BELOW_MARGIN")

    def test_catalog_amp_mid_price_does_not_deliver(self):
        self.ai_result = self._catalog_golf_ai("Cobra", "AMP", 2012, resale=160)
        item = self._ebay_item(
            "v1|catalog-amp-mid|0",
            "Cobra AMP Iron Set 5-PW 6pc Right Handed",
            221 / 1.08,
        )
        self._serve(self._catalog_golf_search("golf-cobra", 400), [item])
        m.run()
        self.assertEqual(self.alerts, [])
        self.assertEqual(self._alert_log_records()[0]["disposition_code"], "NOT_STEAL_PRICE")

    def test_catalog_g425_at_390_skips_before_photo_but_unmatched_is_checked(self):
        expensive = self._ebay_item(
            "v1|catalog-g425-390|0",
            "Ping G425 Iron Set 4-PW 7pc Right Handed",
            390 / 1.08,
        )
        unmatched = self._ebay_item(
            "v1|catalog-unmatched|0",
            "Right Handed Complete Golf Club Set 10pc",
            100,
        )
        self.ai_result = self._catalog_golf_ai("Titleist", "unknown", 2020)
        self._serve(self._catalog_golf_search("golf-golf-club-set", 600), [expensive, unmatched])
        m.run()
        self.assertNotIn(expensive["itemId"], self.ai_calls)
        self.assertIn(unmatched["itemId"], self.ai_calls)
        expensive_record = next(
            row for row in self._alert_log_records() if row["item_id"] == expensive["itemId"]
        )
        self.assertEqual(expensive_record["disposition_code"], "NOT_STEAL_PRICE")

    def test_catalog_photo_budget_orders_lowest_ratio_before_unmatched(self):
        self._patch("GEMINI_CALL_LIMIT", 1)
        listings = [
            self._ebay_item(
                "v1|catalog-order-p790|0",
                "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
                330 / 1.08,
            ),
            self._ebay_item(
                "v1|catalog-order-unmatched|0",
                "Right Handed Complete Golf Club Set 10pc",
                80,
            ),
            self._ebay_item(
                "v1|catalog-order-g430|0",
                "Ping G430 Iron Set 4-PW 7pc Right Handed",
                350 / 1.08,
            ),
        ]
        self.ai_result = self._catalog_golf_ai("Ping", "G430", 2023, resale=750)
        self._serve(self._catalog_golf_search("golf-golf-club-set", 400), listings)
        m.run()
        self.assertEqual(self.ai_calls, ["v1|catalog-order-g430|0"])

    def test_catalog_steal_is_still_vetoed_by_strong_second_look(self):
        item = self._ebay_item(
            "v1|catalog-strong-veto|0",
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            270 / 1.08,
        )
        cheap_result = self._catalog_golf_ai("TaylorMade", "P790", 2017)
        self._wire_strong_golf(
            {item["itemId"]: cheap_result},
            lambda *args, **kwargs: {**cheap_result, "damage_found": True},
        )
        self._serve(self._catalog_golf_search(), [item])
        m.run()
        self.assertEqual(self.alerts, [])
        self.assertIn("strong second look", self._alert_log_records()[0]["reason"])

    def test_empty_catalog_from_missing_or_corrupt_file_keeps_run_alive(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = pathlib.Path(directory) / "missing.json"
            corrupt = pathlib.Path(directory) / "corrupt.json"
            corrupt.write_text("[", encoding="utf-8")
            for index, path in enumerate((missing, corrupt)):
                with self.subTest(path=path.name):
                    self._patch("GOLF_MODELS", m._load_golf_models(path))
                    item = self._ebay_item(
                        f"v1|catalog-fail-open-{index}|0",
                        "Right Handed Complete Golf Club Set 10pc",
                        100,
                    )
                    self.ai_result = None
                    self._serve(self._catalog_golf_search("golf-golf-club-set", 400), [item])
                    m.run()
                    self.assertIn(item["itemId"], self.ai_calls)

    def _jev_response(self, score=None, *, status=200, body=None, json_error=None):
        response = mock.Mock()
        response.status_code = status
        if status >= 400:
            response.raise_for_status.side_effect = requests.exceptions.HTTPError(
                f"HTTP {status}", response=response
            )
        else:
            response.raise_for_status.return_value = None
        if json_error is not None:
            response.json.side_effect = json_error
        elif body is not None:
            response.json.return_value = body
        else:
            response.json.return_value = {
                "answers": {"iron_set": {"type": "noul", "noul": score}}
            }
        return response

    def _wire_jev(self, responder, *, max_calls=80):
        self._patch("JEV_PREFILTER_ENABLED", True)
        self._patch("JEV_SKIP_THRESHOLD", 0.05)
        self._patch("JEV_MAX_CALLS_PER_RUN", max_calls)
        self._patch("_JEV_MISSING_KEY_INFO_LOGGED", False)
        self._patch("_JEV_FAILURE_WARNED", False)
        self._patch("_JEV_DISABLED_FOR_RUN", None)
        self._patch("_JEV_CALLS_THIS_RUN", 0)
        env_patcher = mock.patch.dict(
            os.environ, {"OPENROUTER_API_KEY": "test-openrouter-key"}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        post_patcher = mock.patch.object(m.requests, "post", side_effect=responder)
        post = post_patcher.start()
        self.addCleanup(post_patcher.stop)
        return post

    def _golf_search(self, query="golf irons set"):
        return {
            "id": "golf-jev-test",
            "query": query,
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
        }

    def test_jev_is_inert_without_environment_key_and_logs_once(self):
        self._patch("JEV_PREFILTER_ENABLED", True)
        self._patch("_JEV_MISSING_KEY_INFO_LOGGED", False)
        env_patcher = mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": ""})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        post_patcher = mock.patch.object(m.requests, "post")
        post = post_patcher.start()
        self.addCleanup(post_patcher.stop)
        self.ai_result = None
        item = self._ebay_item(
            "v1|jev-no-key|0",
            "Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed Excellent Condition",
            120.0,
        )
        self._serve(self._golf_search(), [item])

        with self.assertLogs("ebay_deal_alert", level="INFO") as cm:
            m.run()
            m.run()

        self.assertEqual(post.call_count, 0)
        inert_lines = [
            line for line in cm.output if "Jev pre-photo screen is inert" in line
        ]
        self.assertEqual(len(inert_lines), 1)
        self.assertEqual(self.ai_calls, [item["itemId"], item["itemId"]])

    def test_jev_run_path_skips_at_threshold_logs_and_marks_seen(self):
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.05)
        )
        item_id = "v1|jev-driver|0"
        item = self._ebay_item(
            item_id,
            "TaylorMade R7 460cc Driver 9.5 Graphite Shaft Stiff Flex",
            39.0,
        )
        self._serve(self._golf_search("taylormade driver"), [item])

        m.run()

        records = self._alert_log_records()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.ai_calls, [])
        self.assertEqual(self.alerts, [])
        self.assertEqual(records[0]["disposition_code"], "JEV_NOT_A_SET")
        self.assertEqual(records[0]["jev_iron_set"], 0.05)
        self.assertFalse(m.is_new(self._db(), item_id))

    def test_jev_score_above_threshold_still_requires_photo_and_cannot_deliver(self):
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.06)
        )
        self.ai_result = None
        item_id = "v1|jev-rogue-keep|0"
        item = self._ebay_item(
            item_id,
            "Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed Excellent Condition",
            120.0,
        )
        self._serve(self._golf_search(), [item])

        m.run()

        records = self._alert_log_records()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.ai_calls, [item_id])
        self.assertEqual(self.alerts, [])
        self.assertEqual(records[0]["jev_iron_set"], 0.06)
        self.assertEqual(records[0]["disposition_code"], "NO_AI_BUDGET")

    def test_jev_cache_survives_runs_and_changed_title_rescores(self):
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.95)
        )
        self.ai_result = None
        item_id = "v1|jev-rbz-cache|0"
        title = "TaylorMade RH RBZ Rocketballz Iron Golf Club Set"
        item = self._ebay_item(item_id, title, 80.0)
        self._serve(self._golf_search(), [item])

        m.run()
        m.run()
        changed = self._ebay_item(item_id, title + " Excellent", 80.0)
        self._serve(self._golf_search(), [changed])
        m.run()

        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.ai_calls, [item_id, item_id, item_id])
        row = self._db().execute(
            "SELECT title_sha, score, scored_at FROM jev_prefilter_cache "
            "WHERE item_id = ?",
            (item_id,),
        ).fetchone()
        self.assertEqual(row[0], m._jev_title_sha(changed["title"]))
        self.assertEqual(row[1], 0.95)
        self.assertTrue(row[2])

    def test_jev_payload_uses_only_title_condition_and_measured_fixtures(self):
        scores = {
            "TaylorMade R7 460cc Driver 9.5 Graphite Shaft Stiff Flex": 0.02,
            "Odyssey White Hot #4 Right-Handed Putter 35 Inch": 0.02,
            "Golf Lightweight Stand Bag, Small Sunday Carry Bags": 0.02,
            "Callaway Rogue Irons 5-P A Stiff Flex Steel Right Handed Excellent Condition": 0.95,
            "TaylorMade RH RBZ Rocketballz Iron Golf Club Set": 0.95,
        }
        payloads = []

        def respond(*args, **kwargs):
            payload = kwargs["json"]
            payloads.append(payload)
            return self._jev_response(scores[payload["state"]["title"]])

        post = self._wire_jev(respond)
        conn = m.init_db()
        self.addCleanup(conn.close)
        observed = {}
        for index, (title, expected) in enumerate(scores.items()):
            listing = {
                "itemId": f"fixture-{index}",
                "title": title,
                "ebay_condition": "Pre-owned - Good" if index == 3 else None,
                "itemWebUrl": "https://must-not-be-sent.example/item",
                "seller": {"username": "must-not-be-sent"},
                "description": "must not be sent",
            }
            observed[title] = m._jev_iron_set_score(conn, listing)
            self.assertEqual(observed[title], expected)

        self.assertEqual(post.call_count, 5)
        for payload in payloads:
            self.assertEqual(set(payload), {"model", "state", "questions"})
            self.assertEqual(
                set(payload["state"]), {"title", "listing_condition"}
            )
            self.assertEqual(payload["questions"], m._JEV_IRON_SET_QUESTION)
            self.assertNotIn("must-not-be-sent", json.dumps(payload))
        self.assertEqual(payloads[3]["state"]["listing_condition"], "Pre-owned - Good")
        self.assertEqual(payloads[0]["state"]["listing_condition"], "not stated")

    def test_jev_failures_fail_open_once_for_many_candidates(self):
        self._wire_jev(lambda *args, **kwargs: self._jev_response(0.95))
        conn = m.init_db()
        self.addCleanup(conn.close)

        def timeout(*args, **kwargs):
            raise requests.exceptions.Timeout("timed out")

        cases = {
            "timeout": timeout,
            "500": lambda *args, **kwargs: self._jev_response(status=500),
            "429": lambda *args, **kwargs: self._jev_response(status=429),
            "garbage": lambda *args, **kwargs: self._jev_response(
                json_error=json.JSONDecodeError("bad json", "x", 0)
            ),
            "missing-answer": lambda *args, **kwargs: self._jev_response(body={}),
            "out-of-range": lambda *args, **kwargs: self._jev_response(1.01),
        }
        for case_index, (name, failure) in enumerate(cases.items()):
            with self.subTest(name=name):
                m._JEV_DISABLED_FOR_RUN = None
                m._JEV_FAILURE_WARNED = False
                m._JEV_CALLS_THIS_RUN = 0
                with mock.patch.object(m.requests, "post", side_effect=failure) as post:
                    with self.assertLogs("ebay_deal_alert", level="WARNING") as cm:
                        scores = [
                            m._jev_iron_set_score(
                                conn,
                                {
                                    "itemId": f"failure-{case_index}-{candidate}",
                                    "title": (
                                        "Callaway Rogue Irons 5-P A Stiff Flex Steel "
                                        f"Right Handed {name} {candidate}"
                                    ),
                                },
                            )
                            for candidate in range(5)
                        ]
                self.assertEqual(scores, [None] * 5)
                self.assertEqual(post.call_count, 1)
                warnings = [
                    line for line in cm.output if "Jev pre-photo screen failed open" in line
                ]
                self.assertEqual(len(warnings), 1)
                self.assertIn("HTTP status", warnings[0])
                if name in {"500", "429"}:
                    self.assertIn(name, warnings[0])

    def test_jev_cap_and_deadline_guard_fail_open_without_extra_http(self):
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.95), max_calls=2
        )
        conn = m.init_db()
        self.addCleanup(conn.close)
        with self.assertLogs("ebay_deal_alert", level="WARNING"):
            scores = [
                m._jev_iron_set_score(
                    conn,
                    {"itemId": f"cap-{index}", "title": f"Golf Iron Set 5-PW {index}"},
                )
                for index in range(5)
            ]
        self.assertEqual(scores, [0.95, 0.95, None, None, None])
        self.assertEqual(post.call_count, 2)

        m._JEV_DISABLED_FOR_RUN = None
        m._JEV_FAILURE_WARNED = False
        m._JEV_CALLS_THIS_RUN = 0
        with self.assertLogs("ebay_deal_alert", level="WARNING") as cm:
            score = m._jev_iron_set_score(
                conn,
                {"itemId": "deadline", "title": "Golf Iron Set 5-PW Deadline"},
                hard_stop=time.monotonic() + 0.001,
            )
        self.assertIsNone(score)
        self.assertEqual(post.call_count, 2)
        self.assertIn("HTTP status", cm.output[0])

    def test_non_golf_run_never_calls_jev(self):
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.01)
        )
        item_id = "v1|jev-non-golf|0"
        item = self._ebay_item(
            item_id, "Loro Piana Cashmere Crewneck Sweater Mens Large Navy", 100.0
        )
        self._serve(
            {
                "id": "knitwear-jev-control",
                "query": "loro piana sweater",
                "category": "knitwear",
                "category_id": "11484",
                "max_price": 400,
                "enabled": True,
                "profile": "fast",
            },
            [item],
        )

        m.run()

        self.assertEqual(post.call_count, 0)
        self.assertEqual(self.ai_calls, [item_id])

    def test_ending_soon_auction_gets_a_reserved_ai_slot(self):
        # Every alert needs a real AI check, and GEMINI_CALL_LIMIT paces
        # that to a handful per run. An auction closing in minutes that
        # loses that budget race is mark_ai_pending()'d to a "next run"
        # that, for something closing in under 5 minutes, never arrives -
        # the one thing the auction lane exists to catch, silently lost.
        # The reserved slot guarantees at least one AI call still reaches an
        # ending-soon auction even once the normal budget is spent.
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("SAVED_SEARCHES", [])
        self._patch("EBAY_AUCTION_SEARCHES",
                    [{"query": "canali suit", "category_id": "11484",
                      "max_price": 400, "enabled": True}])
        self._patch("search_ebay_ending_soon_auctions",
                    lambda token, search: (
                        [self._auction_item("v1|1|0", "Canali Suit 42L", 200.0, 3)], None
                    ))

        m.run()

        self.assertEqual(len(self.ai_calls), 1,
                         "a closing auction must get an AI check even when the normal budget is zero")
        self.assertEqual(len(self.alerts), 1, "an AI-confirmed closing auction must alert")

    def test_reserved_auction_slot_is_capped_and_lost_auctions_logged(self):
        # The reservation must NOT let auctions eat the whole AI budget when
        # several are closing at once - it's capped at AUCTION_AI_RESERVED_CALLS,
        # and the auctions that still get deferred past their closing time
        # are logged (a permanent miss, not a silent drop).
        self._patch("GEMINI_CALL_LIMIT", 0)
        self._patch("SAVED_SEARCHES", [])
        self._patch("EBAY_AUCTION_SEARCHES",
                    [{"query": "canali suit", "category_id": "11484",
                      "max_price": 400, "enabled": True}])
        self._patch("search_ebay_ending_soon_auctions",
                    lambda token, search: (
                        [
                            self._auction_item("v1|1|0", "Canali Suit 42L", 200.0, 1),
                            self._auction_item("v1|2|0", "Canali Suit 42L", 200.0, 2),
                            self._auction_item("v1|3|0", "Canali Suit 42L", 200.0, 3),
                        ], None
                    ))

        with self.assertLogs("ebay_deal_alert", level="WARNING") as cm:
            m.run()

        self.assertEqual(len(self.ai_calls), 1,
                         "the reserved slot is capped at one - many auctions must not eat the whole budget")
        self.assertEqual(self.ai_calls, ["v1|1|0"],
                         "only the soonest-closing auction gets the reserved check")
        self.assertTrue(
            any("Losing ending-soon auction" in line for line in cm.output),
            "an auction deferred past its closing time must be logged, not silently dropped",
        )

    def _strong_golf_search(self):
        return {
            "id": "golf-golf-set",
            "query": (
                'golf set -junior -youth -kids -ladies -womens '
                '-"left hand" -lefty -"left handed" -scarf'
            ),
            "category": "golf-equipment",
            "category_id": "115280",
            "max_price": 300,
            "enabled": True,
            "profile": "fast",
        }

    def _strong_golf_item(self, suffix, *, auction_minutes=None):
        item = self._ebay_item(
            f"v1|strong-{suffix}|0",
            f"Nike Golf Slingshot 4D Iron Set 4-PW Steel Right Fit {suffix}",
            35.0,
        )
        if auction_minutes is not None:
            item["is_ending_soon_auction"] = True
            item["auction_minutes_remaining"] = auction_minutes
            item["bid_count"] = 3
        return item

    def _cheap_golf_result(self, *, handedness=False, brand="Nike"):
        return {
            "clubs_identified": "Nike Slingshot irons 4-PW",
            "identified_brand": brand,
            "identified_model": "Slingshot 4D",
            "model_release_year": 2012,
            "brand_claims_present": True,
            "brand_claims_confirmed": True,
            "is_playable_first_set": True,
            "is_wanted_component": False,
            "is_starter_kit_quality": False,
            "is_left_handed": False,
            "handedness_confirmed": handedness,
            "damage_found": False,
            "looks_good": True,
            "counterfeit_suspected": False,
            "estimated_resale_value": 100.0,
            "price_confidence": "medium",
            "summary": "matched playable Nike Slingshot iron set",
        }

    def _strong_golf_result(self, *, left=False, confirmed=True, damage=False):
        return {
            **self._cheap_golf_result(handedness=confirmed),
            "is_left_handed": left,
            "handedness_confirmed": confirmed,
            "damage_found": damage,
        }

    def _wire_strong_golf(self, cheap_by_id, strong_call):
        self._patch("_configured_gemini_api_keys", lambda: ["fake-key"])
        self._patch("_GOLF_STRONG_VISION_FAILURE_WARNED", False)
        self._patch("_GOLF_STRONG_VISION_DISABLED_FOR_RUN", None)

        def photo_check(
            listing, category="other", current_month_name=None, hard_stop=None,
            search_query=None, prepare_only=False,
        ):
            if prepare_only:
                return {
                    "prompt": f"same golf prompt for {listing['itemId']}",
                    "images": [(b"image", "image/jpeg")],
                }
            self.ai_calls.append(listing["itemId"])
            return cheap_by_id[listing["itemId"]]

        self._patch("check_photos_with_gemini", photo_check)
        self._patch("_call_gemini_json", strong_call)

    def test_strong_rescue_delivers_real_nike_like_unknown_hand_candidate(self):
        item = self._strong_golf_item("rescue")
        cheap = {item["itemId"]: self._cheap_golf_result(handedness=False)}
        strong_calls = []

        def strong(prompt, parts, **kwargs):
            strong_calls.append(kwargs)
            return self._strong_golf_result(left=False, confirmed=True)

        self._wire_strong_golf(cheap, strong)
        self._serve(self._strong_golf_search(), [item])

        m.run()

        self.assertEqual(len(self.alerts), 1)
        rescued = self.alerts[0]
        self.assertEqual(rescued["golf_handedness_source"], "strong-second-look")
        self.assertTrue(rescued["golf_handedness_confirmed"])
        self.assertEqual(strong_calls[0]["model"], "gemini-3.8-flash")
        self.assertEqual(strong_calls[0]["timeout"], 35)
        self.assertFalse(strong_calls[0]["cache_rate_limit"])
        record = self._alert_log_records()[0]
        self.assertEqual(record["disposition_code"], "DELIVERED")
        self.assertTrue(record["golf_strong_checked"])
        self.assertIs(record["golf_strong_is_left_handed"], False)

    def test_strong_rescue_fails_closed_for_left_unknown_and_error(self):
        items = [self._strong_golf_item(kind) for kind in ("left", "unknown", "error")]
        cheap = {
            item["itemId"]: self._cheap_golf_result(handedness=False)
            for item in items
        }
        outcomes = [
            self._strong_golf_result(left=True, confirmed=True),
            self._strong_golf_result(left=False, confirmed=False),
            requests.exceptions.Timeout("strong timeout"),
        ]
        calls = []

        def strong(prompt, parts, **kwargs):
            calls.append(prompt)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        self._wire_strong_golf(cheap, strong)
        self._serve(self._strong_golf_search(), items)

        m.run()

        self.assertEqual(len(calls), 3)
        self.assertEqual(self.alerts, [])
        records = self._alert_log_records()
        self.assertEqual(len(records), 3)
        self.assertTrue(all("could not visually confirm" in row["reason"] for row in records))

    def test_strong_rescue_rechecks_every_existing_veto_conservatively(self):
        self._patch("GEMINI_CALL_LIMIT", 6)
        suffixes = ("veto-a", "veto-b", "veto-c", "veto-d", "veto-e", "veto-f")
        items = [self._strong_golf_item(suffix) for suffix in suffixes]
        cheap = {
            item["itemId"]: self._cheap_golf_result(handedness=False)
            for item in items
        }
        # Keep the price-veto control off the separate modern-set absolute
        # ceiling path so its lowered appraisal is judged by the normal
        # Great-Deal-or-better rule.
        cheap[items[5]["itemId"]]["identified_model"] = None
        cheap[items[5]["itemId"]]["model_release_year"] = None
        strong_by_id = {}
        for item in items:
            strong_by_id[item["itemId"]] = self._strong_golf_result(
                left=False, confirmed=True
            )
        strong_by_id[items[0]["itemId"]]["damage_found"] = True
        strong_by_id[items[1]["itemId"]]["counterfeit_suspected"] = True
        strong_by_id[items[2]["itemId"]]["is_playable_first_set"] = False
        strong_by_id[items[3]["itemId"]].update({
            "identified_model": "Nike Machspeed",
            "model_release_year": 2010,
        })
        strong_by_id[items[4]["itemId"]]["identified_brand"] = "Top Flite"
        strong_by_id[items[5]["itemId"]]["estimated_resale_value"] = 45.0
        calls = []

        def strong(prompt, parts, **kwargs):
            item_id = next(item["itemId"] for item in items if item["itemId"] in prompt)
            calls.append(item_id)
            return strong_by_id[item_id]

        self._wire_strong_golf(cheap, strong)
        self._serve(self._strong_golf_search(), items)

        m.run()

        self.assertEqual(set(calls), set(strong_by_id))
        self.assertEqual(self.alerts, [])
        reasons = "\n".join(row["reason"] for row in self._alert_log_records())
        for expected in (
            "damage", "counterfeit", "playable first set", "pre-2012",
            "blocked brand", "below Great Deal",
        ):
            self.assertIn(expected, reasons)

    def test_strong_rescue_daily_cap_is_durable_and_fail_closed(self):
        self._patch("GOLF_STRONG_VISION_DAILY_LIMIT", 1)
        items = [self._strong_golf_item("quota-a"), self._strong_golf_item("quota-b")]
        cheap = {
            item["itemId"]: self._cheap_golf_result(handedness=False)
            for item in items
        }
        calls = []

        def strong(prompt, parts, **kwargs):
            calls.append(prompt)
            return self._strong_golf_result(left=False, confirmed=True)

        self._wire_strong_golf(cheap, strong)
        self._serve(self._strong_golf_search(), items)

        m.run()

        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(m._golf_strong_vision_daily_count(), 1)
        records = {row["item_id"]: row for row in self._alert_log_records()}
        blocked = next(row for row in records.values() if not row["delivered"])
        self.assertEqual(blocked["golf_strong_skipped_reason"], "daily limit reached")
        # Re-opened SQLite connections still see the cap; it is not a
        # process-local/run-local counter.
        claimed, reason = m._claim_golf_strong_vision_call()
        self.assertFalse(claimed)
        self.assertEqual(reason, "daily limit reached")
        tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
        claimed, reason = m._claim_golf_strong_vision_call(now=tomorrow)
        self.assertTrue(claimed)
        self.assertIsNone(reason)
        self.assertEqual(m._golf_strong_vision_daily_count(now=tomorrow), 1)

    def test_strong_rescue_skips_when_less_than_45_seconds_remain(self):
        self._patch("RUN_BUDGET_SECONDS", 44)
        item = self._strong_golf_item("deadline")
        cheap = {item["itemId"]: self._cheap_golf_result(handedness=False)}
        calls = []
        self._wire_strong_golf(
            cheap,
            lambda *args, **kwargs: calls.append(args) or self._strong_golf_result(),
        )
        self._serve(self._strong_golf_search(), [item])

        m.run()

        self.assertEqual(calls, [])
        self.assertEqual(self.alerts, [])
        record = self._alert_log_records()[0]
        self.assertIn("less than 45 seconds", record["golf_strong_skipped_reason"])

    def test_strong_damage_vetoes_delivery(self):
        item = self._strong_golf_item("dmg")
        cheap = {item["itemId"]: self._cheap_golf_result(handedness=True)}
        self._wire_strong_golf(cheap, lambda *a, **k: self._strong_golf_result(damage=True))
        self._serve(self._strong_golf_search(), [item])
        m.run()
        self.assertEqual(self.alerts, [])
        self.assertIn("strong second look", self._alert_log_records()[0]["reason"])

    def test_shadow_left_disagreement_is_visible_but_never_suppresses(self):
        item = self._strong_golf_item("shadow-left")
        cheap = {item["itemId"]: self._cheap_golf_result(handedness=True)}
        self._wire_strong_golf(
            cheap,
            lambda *args, **kwargs: self._strong_golf_result(
                left=True, confirmed=True
            ),
        )
        self._serve(self._strong_golf_search(), [item])

        m.run()

        self.assertEqual(len(self.alerts), 1)
        self.assertTrue(self.alerts[0]["golf_strong_left_handed_warning"])
        self.assertEqual(self._alert_log_records()[0]["disposition_code"], "DELIVERED")

    def test_no_strong_call_for_non_golf_cheap_gate_failure_or_near_close(self):
        calls = []
        self._patch("_configured_gemini_api_keys", lambda: ["fake-key"])
        self._patch(
            "_call_gemini_json",
            lambda *args, **kwargs: calls.append(args) or self._strong_golf_result(),
        )

        # Non-golf delivery: no golf second-look branch exists.
        non_golf = self._ebay_item(
            "v1|strong-non-golf|0", "Canali Cashmere Sport Coat Mens 42L", 100.0
        )
        self._serve(
            {"query": "canali sport coat", "category": "tailoring", "max_price": 400,
             "category_id": "3001", "enabled": True, "profile": "fast"},
            [non_golf],
        )
        m.run()

        # Golf candidate that fails an existing cheap post-AI brand gate.
        blocked = self._strong_golf_item("blocked-brand")
        cheap = {blocked["itemId"]: self._cheap_golf_result(handedness=True, brand="Top Flite")}
        self._wire_strong_golf(cheap, lambda *args, **kwargs: calls.append(args))
        self._serve(self._strong_golf_search(), [blocked])
        m.run()

        # A deliverable golf auction under four minutes keeps lead time and
        # skips shadow mode without spending a call.
        closing = self._strong_golf_item("near-close", auction_minutes=3.5)
        cheap = {closing["itemId"]: self._cheap_golf_result(handedness=True)}
        self._wire_strong_golf(cheap, lambda *args, **kwargs: calls.append(args))
        self._serve(self._strong_golf_search(), [closing])
        m.run()

        self.assertEqual(calls, [])
        closing_record = next(
            row for row in self._alert_log_records()
            if row["item_id"] == closing["itemId"]
        )
        self.assertTrue(closing_record["delivered"])
        self.assertIn("under 4 minutes", closing_record["golf_strong_skipped_reason"])

    def test_one_strong_failure_warns_once_and_shadow_still_delivers_many(self):
        items = [self._strong_golf_item("warn-a"), self._strong_golf_item("warn-b")]
        cheap = {
            item["itemId"]: self._cheap_golf_result(handedness=True)
            for item in items
        }
        calls = []

        def unavailable(prompt, parts, **kwargs):
            calls.append(prompt)
            response = requests.Response()
            response.status_code = 503
            error = requests.exceptions.HTTPError("503 Server Error", response=response)
            raise error

        self._wire_strong_golf(cheap, unavailable)
        self._serve(self._strong_golf_search(), items)

        with self.assertLogs("ebay_deal_alert", level="WARNING") as captured:
            m.run()

        warnings = [line for line in captured.output if "Golf strong vision unavailable" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("HTTP 503", warnings[0])
        self.assertEqual(len(calls), 2, "primary + one fallback, then cached for the rest of the run")
        self.assertEqual(len(self.alerts), 2, "shadow failure must fail open")

    def test_daily_digest_hook_does_not_change_normal_golf_delivery(self):
        item = self._strong_golf_item("daily-digest-control")
        cheap = {item["itemId"]: self._cheap_golf_result(handedness=True)}
        self._wire_strong_golf(
            cheap,
            lambda prompt, parts, **kwargs: self._strong_golf_result(
                left=False, confirmed=True
            ),
        )
        self._patch("JEV_PREFILTER_ENABLED", False)
        digest = self._patch(
            "maybe_send_daily_golf_digest", mock.Mock(return_value=True)
        )
        self._serve(self._strong_golf_search(), [item])

        m.run()

        self.assertEqual(len(self.alerts), 1)
        digest.assert_not_called()  # owner 12-09: golf digest push retired
        delivered = next(
            row for row in self._alert_log_records()
            if row["item_id"] == item["itemId"]
        )
        self.assertTrue(delivered["delivered"])
        self.assertTrue(delivered["golf_cleared_all_gates"])

    def test_jev_audit_sample_runs_real_photo_path_and_logs_would_skip(self):
        self._patch("JEV_AUDIT_SAMPLE_RATE", 0.05)
        sample_id = next(
            f"v1|jev-audit-{index}|0" for index in range(1000)
            if m._jev_should_audit(f"v1|jev-audit-{index}|0")
        )
        skipped_id = next(
            f"v1|jev-skip-{index}|0" for index in range(1000)
            if not m._jev_should_audit(f"v1|jev-skip-{index}|0")
        )
        post = self._wire_jev(
            lambda *args, **kwargs: self._jev_response(0.01)
        )
        self.ai_result = None
        items = [
            self._ebay_item(
                sample_id,
                "TaylorMade R7 Driver Graphite Shaft Right Handed Audit",
                39.0,
            ),
            self._ebay_item(
                skipped_id,
                "TaylorMade R7 Driver Graphite Shaft Right Handed Skip",
                39.0,
            ),
        ]
        self._serve(self._golf_search("taylormade driver"), items)

        m.run()

        records = {row["item_id"]: row for row in self._alert_log_records()}
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.ai_calls, [sample_id])
        self.assertTrue(records[sample_id]["jev_would_skip"])
        self.assertEqual(records[sample_id]["jev_iron_set"], 0.01)
        self.assertEqual(records[skipped_id]["disposition_code"], "JEV_NOT_A_SET")
        self.assertNotIn("jev_would_skip", records[skipped_id])

    def test_jev_audit_never_changes_scores_above_skip_threshold(self):
        self._patch("JEV_AUDIT_SAMPLE_RATE", 1.0)
        self._wire_jev(lambda *args, **kwargs: self._jev_response(0.06))
        self.ai_result = None
        item_id = "v1|jev-above-threshold-audit-control|0"
        item = self._ebay_item(
            item_id,
            "Callaway Rogue Irons 5-P A Right Handed Audit Control",
            120.0,
        )
        self._serve(self._golf_search(), [item])

        m.run()

        record = next(row for row in self._alert_log_records() if row["item_id"] == item_id)
        self.assertEqual(self.ai_calls, [item_id])
        self.assertEqual(record["jev_iron_set"], 0.06)
        self.assertNotIn("jev_would_skip", record)


class WeeklyDigestCountsOnlyReviewAlerts(unittest.TestCase):
    """send_weekly_digest() counted EVERY record in alerts_log.jsonl as an
    "alert", but append_alert_log() writes both sent alerts (verdict REVIEW)
    and blocked/rejected candidates (verdict PASS). The weekly headline
    could therefore present a week heavy on blocked junk as if it were
    alerts the user actually received."""

    def _digest_message(
        self, records, weekly_spend=(0.0, 0.0), starved=(),
        budget_snapshot=None, vinted_records=(),
    ):
        captured = {}
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        if budget_snapshot is None:
            budget_snapshot = {
                "reserved_usd": weekly_spend[1],
                "cap_usd": m.AI_PAID_MONTHLY_BUDGET_USD,
                "exhausted": False,
                "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            }

        def fake_post(url, data=None, headers=None, timeout=None):
            captured["message"] = data.decode("utf-8")
            return fake_resp

        with mock.patch.object(m, "_read_alert_log_records", return_value=records), \
             mock.patch.object(m, "_read_vinted_fast_log_records", return_value=vinted_records), \
             mock.patch.object(m, "_weekly_ai_spend", return_value=weekly_spend), \
             mock.patch.object(m, "_paid_ai_budget_snapshot", return_value=budget_snapshot), \
             mock.patch.object(m, "_persist_weekly_ai_spend_snapshot"), \
             mock.patch.object(m, "starved_searches", return_value=list(starved)), \
             mock.patch("requests.post", side_effect=fake_post):
            m.send_weekly_digest()
        return captured["message"]

    def test_digest_includes_cached_vinted_alerts_by_type(self):
        ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        old_ts = (datetime.now(timezone.utc) - timedelta(days=8)).isoformat()
        rows = [
            {"timestamp": ts, "vinted_fast_lane": True, "verdict": "REVIEW",
             "delivered": True, "price": 42.5, "title": "Wool coat",
             "url": "https://www.vinted.com/items/123"},
            {"timestamp": ts, "vinted_fast_lane": True, "verdict": "REJECTED",
             "delivered": False, "vinted_instant_alerted": True},
            {"timestamp": ts, "vinted_fast_lane": True, "verdict": "OFFER_ALERTED",
             "delivered": False},
            {"timestamp": old_ts, "vinted_fast_lane": True, "verdict": "REVIEW",
             "delivered": True, "title": "Old coat"},
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = pathlib.Path(tmpdir) / "vinted_fast_log.jsonl"
            log_path.write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
            )
            with mock.patch.object(m, "VINTED_FAST_LOG_PATH", log_path):
                vinted_records = m._read_vinted_fast_log_records()
        message = self._digest_message([], vinted_records=vinted_records)
        self.assertIn("Vinted: 1 verified, 1 FAST, 1 offer/message", message)
        self.assertIn("$42.50 Wool coat https://www.vinted.com/items/123", message)
        self.assertNotIn("Old coat", message)
        self.assertIn("3 alerts this week", message)

    def test_blocked_records_are_not_counted_as_alerts(self):
        ts = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        records = [
            {"timestamp": ts, "verdict": "REVIEW", "deal_rating": "Steal", "query": "canali suit"},
            {"timestamp": ts, "verdict": "REVIEW", "deal_rating": "Great Deal", "query": "alden shoes"},
            {"timestamp": ts, "verdict": "PASS", "reason": "excluded gender keyword", "query": "canali suit"},
            {"timestamp": ts, "verdict": "PASS", "reason": "pet product, not menswear", "query": "barbour jacket"},
            {"timestamp": ts, "verdict": "PASS", "reason": "brand on pass list", "query": "canali suit"},
        ]
        message = self._digest_message(records)
        self.assertIn("2 alerts", message)
        self.assertNotIn("5 alerts", message)
        self.assertIn("3 blocked", message)

    def test_all_blocked_week_reports_zero_alerts(self):
        ts = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        records = [
            {"timestamp": ts, "verdict": "PASS", "reason": "excluded gender keyword", "query": "canali suit"},
            {"timestamp": ts, "verdict": "PASS", "reason": "pet product, not menswear", "query": "barbour jacket"},
        ]
        message = self._digest_message(records)
        self.assertIn("0 alerts", message)
        self.assertIn("2 blocked", message)

    def test_delivery_failures_are_separate_and_loudest_bucket(self):
        ts = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        records = [
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "deal_rating": "Steal", "query": "canali suit"},
            {"timestamp": ts, "verdict": "DELIVERY_FAILED", "delivered": False,
             "delivery_error": "ntfy HTTP 503", "deal_rating": "Great Deal",
             "query": "alden shoes"},
            {"timestamp": ts, "verdict": "REVIEW", "delivered": False,
             "delivery_error": "ntfy rate limited", "deal_rating": "Good Deal",
             "query": "omega watch"},
            {"timestamp": ts, "verdict": "PASS", "delivered": False,
             "reason": "excluded gender keyword", "query": "canali suit"},
            {"timestamp": ts, "verdict": "PASS", "delivered": False,
             "reason": "brand on pass list", "query": "barbour jacket"},
        ]

        message = self._digest_message(records)

        self.assertTrue(message.startswith("2 DELIVERY FAILURES - 1 alerts"), message)
        self.assertIn("(2 blocked)", message)
        self.assertIn("1 Steal", message)
        self.assertNotIn("Great Deal", message)
        self.assertNotIn("Good Deal", message)
        self.assertIn("Verdicts: REVIEW: 1", message)
        self.assertNotIn("DELIVERY_FAILED:", message)
        self.assertIn("Latest delivery error: ntfy rate limited", message)

    def test_digest_includes_ranked_deals_verified_discount_and_zero_alert_ai_searches(self):
        ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        records = [
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "title": "Verified Omega", "discount_pct": 0.80,
             "price_confidence": "high", "search_id": "watch-omega", "query": "omega watch"},
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "title": "Canali Suit", "discount_pct": 0.60,
             "search_id": "tailoring-canali", "query": "canali suit"},
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "title": "Alden Shoes", "discount_pct": 0.40,
             "search_id": "footwear-alden", "query": "alden shoes"},
            {"timestamp": ts, "verdict": "PASS", "delivered": False,
             "ai_checked": True, "search_id": "watch-tudor", "query": "tudor watch",
             "disposition_code": "BELOW_MARGIN"},
        ]
        message = self._digest_message(records, weekly_spend=(1.23, 4.56))
        self.assertIn("AI dollars spent: $1.23", message)
        self.assertIn("Biggest verified discount: 80% - Verified Omega", message)
        self.assertIn("Top delivered deals: 80% Verified Omega | 60% Canali Suit | 40% Alden Shoes", message)
        self.assertIn("AI checked, zero alerts: tudor watch", message)

    def test_digest_normalizes_production_and_legacy_discount_units_before_ranking(self):
        ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        records = [
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "title": "Production Eighty", "discount_pct": 80,
             "price_confidence": "high", "query": "omega watch"},
            {"timestamp": ts, "verdict": "REVIEW", "delivered": True,
             "title": "Legacy Ninety", "discount_pct": 0.90,
             "query": "canali suit"},
        ]

        message = self._digest_message(records)

        self.assertIn("Biggest verified discount: 80% - Production Eighty", message)
        self.assertIn(
            "Top delivered deals: 90% Legacy Ninety | 80% Production Eighty",
            message,
        )
        self.assertNotIn("8000%", message)

    def test_weekly_ai_spend_uses_persisted_monthly_delta_without_changing_reservations(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        spend_db = tmpdir / "ai_spend.db"
        state_path = tmpdir / "weekly_digest_state.json"
        now = datetime(2026, 9, 1, tzinfo=timezone.utc)
        with sqlite3.connect(spend_db) as ledger:
            ledger.execute(
                "CREATE TABLE ai_paid_spend (month TEXT PRIMARY KEY, reserved_usd REAL, calls INTEGER)"
            )
            ledger.execute("INSERT INTO ai_paid_spend VALUES ('2026-09', 3.50, 7)")
        state_path.write_text(
            json.dumps({"month": "2026-09", "paid_ai_reserved_usd": 1.25}),
            encoding="utf-8",
        )
        with mock.patch.object(m, "AI_SPEND_DB_PATH", str(spend_db)), \
             mock.patch.object(m, "WEEKLY_DIGEST_STATE_PATH", state_path):
            weekly, current = m._weekly_ai_spend(now)
        self.assertAlmostEqual(weekly, 2.25)
        self.assertAlmostEqual(current, 3.50)

    def test_digest_calls_out_system_wide_monthly_budget_exhaustion(self):
        message = self._digest_message(
            [],
            weekly_spend=(0.0, 10.0),
            budget_snapshot={
                "reserved_usd": 10.0,
                "cap_usd": 10.0,
                "exhausted": True,
                "reset_at": datetime(2026, 10, 1, tzinfo=timezone.utc),
            },
        )
        self.assertIn("AI monthly budget: EXHAUSTED", message)
        self.assertIn("$10.000/$10.00", message)
        self.assertIn("blocked until 2026-10-01 00:00 UTC", message)

    def test_starved_searches_are_surfaced_separately(self):
        message = self._digest_message([], starved=[{
            "id": "golf-taylormade-m2-irons",
            "query": "TaylorMade M2 irons",
            "hours_empty": 60,
            "threshold_hours": 36,
        }])
        self.assertIn("Starved searches: TaylorMade M2 irons (2.5d empty)", message)


class SearchStarvationTracking(unittest.TestCase):
    def test_activity_timestamps_round_trip_in_persisted_state(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        path = tmpdir / "search_activity_state.json"
        now = datetime(2026, 9, 1, 12, tzinfo=timezone.utc)
        activity = {}
        search = {
            "id": "golf-taylormade-m2-irons",
            "query": "TaylorMade M2 irons -lefty",
            "category": "golf-equipment",
        }
        m.record_search_activity(activity, search, now, candidate_count=3)
        m.record_search_activity(activity, search, now + timedelta(minutes=1), alerted=True)
        with mock.patch.object(m, "SEARCH_ACTIVITY_STATE_PATH", path):
            m.save_search_activity(activity)
            loaded = m.load_search_activity()
        entry = loaded[search["id"]]
        self.assertEqual(entry["last_attempted_at"], now.isoformat())
        self.assertEqual(entry["last_nonzero_at"], now.isoformat())
        self.assertEqual(entry["last_alert_at"], (now + timedelta(minutes=1)).isoformat())

    def test_starvation_threshold_is_category_aware(self):
        now = datetime(2026, 9, 10, tzinfo=timezone.utc)
        started = (now - timedelta(hours=60)).isoformat()
        searches = [
            {"id": "golf-one", "query": "TaylorMade M2 irons", "category": "golf-equipment", "enabled": True},
            {"id": "watch-one", "query": "rare watch", "category": "watches", "enabled": True},
        ]
        activity = {
            search["id"]: {
                "tracking_started_at": started,
                "last_attempted_at": now.isoformat(),
            }
            for search in searches
        }
        starved = m.starved_searches(now, searches=searches, activity=activity)
        self.assertEqual([item["id"] for item in starved], ["golf-one"])


class EbayTokenCacheWriteFailure(unittest.TestCase):
    """A token-cache WRITE failure used to propagate straight out of
    get_ebay_token() (read-only filesystem / full disk / permissions), and
    run() read it as a fatal token failure - "bot down" alert, early return
    - even though a perfectly valid token was already in hand. Caching is an
    optimization, never a hard requirement."""

    def test_write_failure_does_not_raise(self):
        # FileNotFoundError (a missing parent dir) is an OSError, the same
        # class as read-only/permission/disk-full on a real write.
        missing_parent = pathlib.Path(tempfile.mkdtemp()) / "does_not_exist" / "cache.json"
        with mock.patch.object(m, "TOKEN_CACHE_PATH", missing_parent):
            m._write_cached_ebay_token("fake-token", 7200)  # must not raise

    def test_token_fetch_returns_token_when_cache_write_fails(self):
        fake_resp = mock.Mock()
        fake_resp.raise_for_status = lambda: None
        fake_resp.json = lambda: {"access_token": "tok-123", "expires_in": 7200}
        missing_parent = pathlib.Path(tempfile.mkdtemp()) / "does_not_exist" / "cache.json"
        with mock.patch.object(m, "_read_cached_ebay_token", return_value=None), \
             mock.patch.object(m, "TOKEN_CACHE_PATH", missing_parent), \
             mock.patch("requests.post", return_value=fake_resp), \
             mock.patch.dict("os.environ", {"EBAY_CLIENT_ID": "client", "EBAY_CLIENT_SECRET": "secret"}):
            self.assertEqual(m.get_ebay_token(), "tok-123")


class AlertLogPriceSemantics(unittest.TestCase):
    """append_alert_log()'s `price` field meant two different things -
    landed cost (item + shipping + tax) on a REVIEW record, but the raw
    item price (no shipping/tax) on an early hard-fail PASS record that had
    no landed cost. Downstream readers (mobile app, weekly digest) couldn't
    tell which they were looking at."""

    def _write_and_read(self, result, delivered=False):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        orig = m.ALERTS_LOG_PATH
        m.ALERTS_LOG_PATH = tmpdir / "alerts_log.jsonl"
        try:
            m.append_alert_log(result, delivered=delivered)
            with m.ALERTS_LOG_PATH.open("r", encoding="utf-8") as f:
                return json.loads(f.read().strip())
        finally:
            m.ALERTS_LOG_PATH = orig

    def test_failed_delivery_never_logs_the_ntfy_topic_or_bot_token(self):
        # requests puts the full URL in its error text, and this log is public.
        result = {"listing": {"itemId": "v1|1|0", "title": "x", "price": {"value": 1.0}},
                  "verdict": "DELIVERY_FAILED",
                  "reason": "failed: https://ntfy.sh/fake-topic-1 /botfake:token-2/sendMessage"}
        with mock.patch.object(m, "NTFY_TOPIC", "fake-topic-1"),                 mock.patch.object(m, "TELEGRAM_BOT_TOKEN", "fake:token-2"):
            record = self._write_and_read(result)
        self.assertEqual(record["reason"], "failed: https://ntfy.sh/*** /bot***/sendMessage")

    def test_pass_record_price_is_none_item_price_is_raw(self):
        # Early hard-fail PASS: no landed cost computed. `price` must be
        # None (not silently the raw item price), and the raw item price
        # must be carried by item_price instead.
        result = {
            "listing": {"itemId": "v1|1|0", "title": "Women's Canali Sweater",
                        "price": {"value": 40.0, "currency": "USD"}},
            "verdict": "PASS",
            "reason": "excluded gender keyword in title/description",
        }
        record = self._write_and_read(result)
        self.assertIsNone(record["price"])
        self.assertEqual(record["item_price"], 40.0)

    def test_review_record_keeps_landed_price_and_raw_item_price(self):
        result = {
            "listing": {"itemId": "v1|2|0", "title": "Canali Suit",
                        "price": {"value": 80.0, "currency": "USD"}},
            "verdict": "REVIEW",
            "price": 100.0,      # landed cost
            "item_price": 80.0,  # raw item price
            "shipping_cost": 14.0,
        }
        record = self._write_and_read(result)
        self.assertEqual(record["price"], 100.0)
        self.assertEqual(record["item_price"], 80.0)

    def test_auction_log_preserves_real_lead_time_fields(self):
        result = {
            "listing": {
                "itemId": "v1|auction-telemetry|0",
                "title": "Callaway Rogue Iron Set",
                "price": {"value": 132.5, "currency": "USD"},
            },
            "category": "golf-equipment",
            "verdict": "REVIEW",
            "price": 140.45,
            "item_price": 132.5,
            "is_ending_soon_auction": True,
            "auction_minutes_remaining": 26.235,
            "bid_count": 17,
        }
        record = self._write_and_read(result, delivered=True)
        self.assertIs(record["is_ending_soon_auction"], True)
        self.assertEqual(record["auction_minutes_remaining"], 26.235)
        self.assertEqual(record["bid_count"], 17)

    def test_ai_checked_watch_log_preserves_unknown_and_explicit_false_counterfeit_verdicts(self):
        # Old production rows omitted these keys entirely, making a real AI
        # null indistinguishable from an explicit clean verdict. Both must be
        # serialized for the next audit, including JSON null.
        base = {
            "listing": {
                "itemId": "vinted:watch-counterfeit-telemetry",
                "title": "Longines Master Collection",
                "platform": "vinted",
                "price": {"value": 88.0, "currency": "USD"},
            },
            "category": "watches",
            "verdict": "REVIEW",
            "price": 99.74,
            "item_price": 88.0,
            "price_confidence": "medium",
            "watch_ai_checked": True,
        }
        unknown = self._write_and_read({
            **base,
            "counterfeit_suspected": None,
            "counterfeit_reason": None,
        }, delivered=True)
        explicitly_not_suspected = self._write_and_read({
            **base,
            "listing": {**base["listing"], "itemId": "vinted:watch-counterfeit-clean"},
            "counterfeit_suspected": False,
            "counterfeit_reason": None,
        }, delivered=True)

        self.assertTrue(unknown["ai_checked"])
        self.assertIn("counterfeit_suspected", unknown)
        self.assertIn("counterfeit_reason", unknown)
        self.assertIsNone(unknown["counterfeit_suspected"])
        self.assertIsNone(unknown["counterfeit_reason"])
        self.assertIs(explicitly_not_suspected["counterfeit_suspected"], False)
        self.assertIsNone(explicitly_not_suspected["counterfeit_reason"])

    def test_versioned_disposition_and_search_metadata_are_always_written(self):
        search = next(search for search in m.SAVED_SEARCHES if search["id"] == "golf-taylormade-m2-irons")
        result = {
            "listing": {
                "itemId": "facebook:club-1",
                "title": "TaylorMade M2 iron set",
                "platform": "facebook",
                "price": {"value": 180.0, "currency": "USD"},
            },
            "search_query": search["query"],
            "verdict": "PASS",
            "reason": "excluded gender keyword in title/description",
        }
        record = self._write_and_read(result)
        self.assertEqual(record["schema_version"], m.ALERT_LOG_SCHEMA_VERSION)
        self.assertEqual(record["disposition_code"], "GENDER_EXCLUDE")
        self.assertEqual(record["search_id"], search["id"])
        self.assertEqual(record["category"], "golf-equipment")
        self.assertEqual(record["platform"], "facebook")
        self.assertEqual(len(record["config_hash"]), 12)

    def test_disposition_codes_map_existing_real_gate_reasons(self):
        cases = {
            "no AI price estimate - every alert must be AI-vetted": "NO_AI_BUDGET",
            "golf-equipment bar: no AI price estimate - AI check returned no usable resale value": "AI_NO_PRICE",
            "AI no-price retry cap reached after 3 completed attempts": "AI_NO_PRICE_CAPPED",
            "counterfeit/replica disclosure": "COUNTERFEIT",
            "over max price: $400 landed": "OVER_MAX_PRICE",
            "wrong size filter": "SIZE_MISMATCH",
            "deal_rating 'Marginal' below steal bar": "BELOW_MARGIN",
            "condition hard-fail keyword in title": "CONDITION_REJECT",
            "golf wrong-item title: set-oriented search matched a single club": "GOLF_WRONG_ITEM",
            "stale fixed-price listing (2 days old) suppressed before AI": "STALE_LISTING",
        }
        for reason, expected in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(
                    m.disposition_code_for({"verdict": "PASS", "reason": reason}),
                    expected,
                )
        self.assertEqual(
            m.disposition_code_for({"verdict": "REVIEW"}, delivered=True),
            "DELIVERED",
        )
        self.assertEqual(
            m.disposition_code_for({"verdict": "DELIVERY_FAILED"}),
            "DELIVERY_FAILED",
        )
        self.assertEqual(
            m.disposition_code_for({
                "verdict": "PASS",
                "reason": "monthly paid AI budget exhausted",
                "monthly_ai_budget_exhausted": True,
            }),
            "MONTHLY_BUDGET_EXHAUSTED",
        )
        self.assertTrue(m._ai_gate_is_retry_eligible(
            "monthly paid AI budget exhausted",
            {"monthly_ai_budget_exhausted": True},
        ))

    def test_golf_ai_gate_inputs_are_logged_for_masked_failure_analysis(self):
        result = {
            "listing": {
                "itemId": "facebook:golf-telemetry",
                "title": "Golf clubs and bag",
                "platform": "facebook",
                "price": {"value": 100.0, "currency": "USD"},
            },
            "search_query": "golf club set",
            "category": "golf-equipment",
            "verdict": "PASS",
            "reason": "blocked by steal-quality gate: golf-equipment bar: AI did not confirm a playable first set or useful partial set",
            "golf_ai_checked": True,
            "golf_component_kind": None,
            "golf_is_playable_first_set": False,
            "golf_is_wanted_component": False,
            "golf_is_left_handed": False,
            "golf_handedness_confirmed": True,
            "golf_brand_claims_present": False,
            "golf_brand_claims_confirmed": False,
            "golf_counterfeit_suspected": False,
            "golf_identified_brand": "unknown",
            "damage_found": False,
        }
        record = self._write_and_read(result)
        self.assertTrue(record["ai_checked"])
        self.assertFalse(record["golf_is_playable_first_set"])
        self.assertFalse(record["golf_brand_claims_present"])
        self.assertFalse(record["golf_brand_claims_confirmed"])
        self.assertTrue(record["golf_handedness_confirmed"])
        self.assertIn("damage_found", record)

    def test_poker_ai_gate_inputs_are_logged_for_delivered_and_blocked_rows(self):
        delivered_details = {
            "poker_chips_chip_type": "compression-molded clay",
            "poker_chips_is_genuine_clay": True,
            "poker_chips_is_genuine_ceramic": False,
            "poker_chips_has_inlay_not_sticker": True,
            "poker_chips_has_hot_stamp_not_sticker": False,
            "poker_chips_ceramic_design_embedded_not_sticker": False,
            "poker_chips_edge_spots_consistent": True,
            "poker_chips_recolor_suspected": False,
            "poker_chips_recolor_reason": "",
            "poker_chips_identified_casino_or_maker": "Paulson",
            "poker_chips_estimated_chip_count": 300,
            "poker_chips_chip_count_visually_supported": True,
            "poker_chips_is_complete_usable_set": True,
            "poker_chips_set_completeness_reason": (
                "six full visible racks in a coherent denomination breakdown"
            ),
            "poker_chips_summary": "Mold, inlay, edge inserts, and count visible.",
        }
        blocked_details = {
            "poker_chips_chip_type": "ABS plastic/novelty",
            "poker_chips_is_genuine_clay": False,
            "poker_chips_is_genuine_ceramic": False,
            "poker_chips_has_inlay_not_sticker": False,
            "poker_chips_has_hot_stamp_not_sticker": False,
            "poker_chips_ceramic_design_embedded_not_sticker": False,
            "poker_chips_edge_spots_consistent": True,
            "poker_chips_recolor_suspected": False,
            "poker_chips_recolor_reason": "",
            "poker_chips_identified_casino_or_maker": "unknown",
            "poker_chips_estimated_chip_count": None,
            "poker_chips_chip_count_visually_supported": False,
            "poker_chips_is_complete_usable_set": False,
            "poker_chips_set_completeness_reason": "closed case hides the chip count",
            "poker_chips_summary": "Glossy injection-molded chips; count obscured.",
        }
        cases = (
            (True, "REVIEW", "manual research target", delivered_details),
            (
                False,
                "PASS",
                "blocked by steal-quality gate: poker-chips bar: not confirmed "
                "compression clay or ceramic",
                blocked_details,
            ),
        )

        for delivered, verdict, reason, details in cases:
            with self.subTest(delivered=delivered):
                result = {
                    "listing": {
                        "itemId": f"vinted:poker-{delivered}",
                        "title": "Poker chips",
                        "platform": "vinted",
                        "price": {"value": 25.0, "currency": "USD"},
                    },
                    "search_query": "clay poker chips lot",
                    "category": "poker-chips",
                    "verdict": verdict,
                    "reason": reason,
                    "poker_chips_ai_checked": True,
                    **details,
                }
                record = self._write_and_read(result, delivered=delivered)

                self.assertEqual(record["schema_version"], m.ALERT_LOG_SCHEMA_VERSION)
                self.assertTrue(record["ai_checked"])
                self.assertEqual(record["delivered"], delivered)
                self.assertEqual(
                    record["disposition_code"],
                    "DELIVERED" if delivered else "GATE_REJECTED",
                )
                for key, expected in details.items():
                    with self.subTest(field=key):
                        self.assertIn(key, record)
                        self.assertEqual(record[key], expected)

    def test_poker_no_ai_budget_reason_does_not_claim_ai_was_checked(self):
        result = {
            "listing": {
                "itemId": "vinted:no-ai-poker",
                "title": "Plastic poker play chips",
                "platform": "vinted",
                "price": {"value": 6.0, "currency": "USD"},
            },
            "search_query": "clay poker chips lot",
            "category": "poker-chips",
            "verdict": "PASS",
            "reason": (
                "blocked by steal-quality gate: poker-chips bar: no AI price "
                "estimate yet - needs a real AI photo check"
            ),
        }
        record = self._write_and_read(result)

        self.assertEqual(record["disposition_code"], "NO_AI_BUDGET")
        self.assertFalse(record["ai_checked"])
        self.assertNotIn("poker_chips_chip_type", record)

    def test_append_preserves_existing_history_bytes(self):
        tmpdir = pathlib.Path(tempfile.mkdtemp())
        log_path = tmpdir / "alerts_log.jsonl"
        existing = b'{"historic":1}\n\nnot-json-but-still-history\n'
        log_path.write_bytes(existing)
        result = {
            "listing": {
                "itemId": "v1|3|0", "title": "Canali Suit",
                "price": {"value": 80.0, "currency": "USD"},
            },
            "verdict": "PASS",
            "reason": "test record",
        }

        with mock.patch.object(m, "ALERTS_LOG_PATH", log_path):
            m.append_alert_log(result)

        after = log_path.read_bytes()
        self.assertTrue(after.startswith(existing))
        self.assertGreater(len(after), len(existing))
        self.assertEqual(json.loads(after[len(existing):].decode("utf-8"))["item_id"], "v1|3|0")


class CircuitBreakerCorruptTimestampSelfHeals(unittest.TestCase):
    """The clamp added to stop a permanent lockout CAUSED one. It clamped
    an impossible blocked_until_ts to now+max_backoff but never persisted
    it, so every later run re-read the same stale far-future value and
    re-clamped it to another full window - blocking eBay forever while
    logging a reassuring '~120 more min' each time. Worse than no clamp,
    which at least self-heals once real time passes.

    The original test only asserted the FIRST run was blocked, so it
    passed while the bug was live. This one runs the check repeatedly,
    which is the only thing that could have caught it."""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.path = pathlib.Path(self.tmpdir) / "state.json"
        self._orig = m.EBAY_RATE_LIMIT_STATE_PATH
        m.EBAY_RATE_LIMIT_STATE_PATH = self.path

    def tearDown(self):
        m.EBAY_RATE_LIMIT_STATE_PATH = self._orig

    def test_corrupt_far_future_timestamp_does_not_block_forever(self):
        # Milliseconds written where seconds were expected - one of the
        # real triggers named in the code comment.
        self.path.write_text(
            json.dumps({"blocked_until_ts": 1750000000000, "consecutive_429_streak": 1}),
            encoding="utf-8",
        )
        # Must not block on ANY run, including repeated ones.
        for attempt in range(3):
            self.assertTrue(
                m.ebay_circuit_breaker_allows_calls("tok"),
                f"run {attempt + 1}: a corrupt timestamp must not lock eBay out",
            )

    def test_corrupt_state_is_cleared_so_it_cannot_recur(self):
        self.path.write_text(
            json.dumps({"blocked_until_ts": 1750000000000, "consecutive_429_streak": 4}),
            encoding="utf-8",
        )
        m.ebay_circuit_breaker_allows_calls("tok")
        state = m._read_ebay_rate_limit_state()
        self.assertEqual(state.get("blocked_until_ts"), 0)
        self.assertEqual(state.get("consecutive_429_streak"), 0)

    def test_a_genuine_backoff_is_still_respected(self):
        # A real, in-range cooldown must still block - the fix must not
        # have disabled the breaker outright.
        self.path.write_text(
            json.dumps({"blocked_until_ts": time.time() + 600, "consecutive_429_streak": 1}),
            encoding="utf-8",
        )
        self.assertFalse(m.ebay_circuit_breaker_allows_calls("tok"))


class SaneAiPriceNegativeStrings(unittest.TestCase):
    r"""_sane_ai_price stripped non-digits with re.sub(r"[^\d.]"), which
    ate the minus sign - so the STRING "-100" became 100.0, silently
    reintroducing the exact fabricated-"Steal" bug the function was
    written to prevent. Only the string path had the hole; the numeric
    branch was already correct, which is why the original tests (which
    only passed a numeric -100) missed it."""

    def test_negative_strings_are_rejected(self):
        for bad in ("-100", "-$1,200", "-0.5", "  -75 USD"):
            self.assertIsNone(m._sane_ai_price(bad), bad)

    def test_positive_strings_still_parse(self):
        self.assertEqual(m._sane_ai_price("$1,200"), 1200.0)
        self.assertEqual(m._sane_ai_price("1200 USD"), 1200.0)


class GluedSizeDefeatsJacketOnlyFilter(unittest.TestCase):
    r"""Real live miss, reported by the user: "Brioni Roma Wool Palatino
    Blazer42R Italy 3 Button Flaws" ALERTED as a Steal despite being a
    blazer with no pants - a standing no-standalone-jackets violation.

    Cause: SUIT_JACKET_ONLY_SIGNALS matches \bblazer\b, and the trailing
    word boundary cannot match when a digit is glued straight onto the
    word ("4" is a word character, so there is no boundary there).
    Sellers run the size onto the garment word constantly. This defeated
    EVERY jacket-only pattern at once, and is the same defect class as
    the old \b42\b-vs-"42R" size-matching bug."""

    def test_glued_size_no_longer_hides_a_jacket_only_listing(self):
        for title in (
            "Brioni Roma Wool Palatino Blazer42R Italy 3 Button Flaws",
            "Zegna Sport Coat42R Wool",
            "Kiton SuitJacket42R",
        ):
            self.assertTrue(
                m.is_jacket_only_suit_listing(title, "brioni suit"), title
            )

    def test_spaced_size_still_blocked(self):
        self.assertTrue(
            m.is_jacket_only_suit_listing("Canali Blazer 42R Navy", "canali suit")
        )

    def test_real_two_piece_suits_still_pass_with_glued_sizes(self):
        for title in (
            "Brioni Suit42R Wool Two Piece with Pants",
            "Loro Piana Suit42R pants included",
            "Kiton Suit 42R Jacket and Trousers",
        ):
            self.assertFalse(
                m.is_jacket_only_suit_listing(title, "kiton suit"), title
            )


class PhotoCheckProviderFallback(unittest.TestCase):
    def test_gallery_includes_late_damage_photos_up_to_eight_image_cost_cap(self):
        listing = {
            "image": {"imageUrl": "https://images.example/primary.jpg"},
            "additionalImages": [
                {"imageUrl": f"https://images.example/{index}.jpg"}
                for index in range(1, 10)
            ],
        }

        urls = m._collect_listing_image_urls(listing)

        self.assertEqual(len(urls), 8)
        self.assertEqual(urls[0], "https://images.example/primary.jpg")
        self.assertIn("https://images.example/6.jpg", urls)
        self.assertNotIn("https://images.example/8.jpg", urls)

    def test_gemini_primary_falls_back_to_deepseek_on_failure(self):
        deepseek_result = {"damage_found": False, "looks_good": True}
        with mock.patch.object(m, "AI_PHOTO_PROVIDER", "gemini"), \
             mock.patch.object(m, "_call_gemini_json",
                               side_effect=requests.exceptions.RequestException("gemini down")) as gemini_mock, \
             mock.patch.object(m, "_call_deepseek_json", return_value=deepseek_result) as deepseek_mock:
            result = m._call_photo_check("prompt", [(b"img-bytes", "image/jpeg")], timeout=10)

        self.assertIs(result, deepseek_result)
        gemini_mock.assert_called_once()
        deepseek_mock.assert_called_once()

    def test_deepseek_vision_uses_longer_provider_timeout_then_gemini_fallback(self):
        gemini_result = {"damage_found": False, "looks_good": True}
        with mock.patch.object(m, "AI_PHOTO_PROVIDER", "deepseek"), \
             mock.patch.object(m, "DEEPSEEK_VISION_TIMEOUT_SECONDS", 30), \
             mock.patch.object(m, "GEMINI_VISION_TIMEOUT_SECONDS", 20), \
             mock.patch.object(
                 m,
                 "_call_deepseek_json",
                 side_effect=requests.exceptions.Timeout("deepseek slow"),
             ) as deepseek_mock, \
             mock.patch.object(
                 m, "_call_gemini_json", return_value=gemini_result
             ) as gemini_mock:
            result = m._call_photo_check("prompt", [(b"img-bytes", "image/jpeg")])

        self.assertIs(result, gemini_result)
        self.assertEqual(deepseek_mock.call_args.kwargs["timeout"], 30)
        self.assertEqual(gemini_mock.call_args.kwargs["timeout"], 20)
        deepseek_mock.assert_called_once()
        gemini_mock.assert_called_once()

    def test_explicit_photo_timeout_remains_an_all_provider_override(self):
        with mock.patch.object(m, "AI_PHOTO_PROVIDER", "deepseek"), \
             mock.patch.object(
                 m,
                 "_call_deepseek_json",
                 side_effect=requests.exceptions.Timeout("deepseek slow"),
             ) as deepseek_mock, \
             mock.patch.object(m, "_call_gemini_json", return_value={}) as gemini_mock:
            m._call_photo_check(
                "prompt", [(b"img-bytes", "image/jpeg")], timeout=7
            )

        self.assertEqual(deepseek_mock.call_args.kwargs["timeout"], 7)
        self.assertEqual(gemini_mock.call_args.kwargs["timeout"], 7)

    def test_deepseek_vision_timeout_is_clamped_to_run_deadline(self):
        deepseek_result = {"damage_found": False, "looks_good": True}
        with mock.patch.object(m, "AI_PHOTO_PROVIDER", "deepseek"), \
             mock.patch.object(m, "DEEPSEEK_VISION_TIMEOUT_SECONDS", 30), \
             mock.patch.object(m.time, "monotonic", return_value=95.5), \
             mock.patch.object(
                 m, "_call_deepseek_json", return_value=deepseek_result
             ) as deepseek_mock, \
             mock.patch.object(m, "_call_gemini_json") as gemini_mock:
            result = m._call_photo_check(
                "prompt", [(b"img-bytes", "image/jpeg")], hard_stop=100
            )

        self.assertIs(result, deepseek_result)
        self.assertEqual(deepseek_mock.call_args.kwargs["timeout"], 4.5)
        gemini_mock.assert_not_called()


class SharedAiCategoryFairness(unittest.TestCase):
    @staticmethod
    def _candidate(name, category, *, ending=False, scout=False, scrape=False):
        listing = {"name": name}
        if scout:
            listing["_from_scout_queue"] = True
        if scrape:
            listing["_from_scrape_lane"] = True
        return {
            "name": name,
            "category": category,
            "listing": listing,
            "result": {"is_ending_soon_auction": ending},
        }

    def test_golf_is_soft_capped_when_six_non_golf_candidates_are_waiting(self):
        candidates = [
            self._candidate(f"golf-{index}", "golf-equipment")
            for index in range(12)
        ] + [
            self._candidate(f"watch-{index}", "watches")
            for index in range(6)
        ]

        ordered = m._apply_shared_ai_category_fairness(candidates, 12, 6)
        first_window = ordered[:12]

        self.assertEqual(
            sum(row["category"] == "golf-equipment" for row in first_window), 6
        )
        self.assertEqual(sum(row["category"] == "watches" for row in first_window), 6)
        self.assertEqual(
            [row["name"] for row in first_window],
            [name for index in range(6) for name in (f"golf-{index}", f"watch-{index}")],
            "the executable prefix must alternate categories while preserving "
            "priority within each category",
        )

    def test_poker_share_reaches_executable_prefix_while_golf_uses_its_share(self):
        # Poker scrape rows are deliberately last in the incoming priority
        # order here. Without the shared-scrape exception, the old isolated
        # lane leaves them outside this window entirely; without poker's
        # existing share, the old golf-vs-non-golf helper selects the two
        # earlier watches as all available non-golf capacity.
        candidates = [
            self._candidate(f"watch-{index}", "watches")
            for index in range(8)
        ] + [
            self._candidate(f"golf-{index}", "golf-equipment")
            for index in range(8)
        ] + [
            self._candidate(f"poker-{index}", "poker-chips", scrape=True)
            for index in range(4)
        ]

        without_reservation = m._apply_shared_ai_category_fairness(
            candidates, 6, 3
        )
        self.assertFalse(
            any(
                row["category"] == "poker-chips"
                for row in without_reservation[:6]
            ),
            "the control demonstrates why poker needs a distinct shared share",
        )

        ordered = m._apply_shared_ai_category_fairness(
            candidates, 6, 3, poker_soft_cap=1
        )
        first_window = ordered[:6]

        self.assertEqual(
            sum(row["category"] == "golf-equipment" for row in first_window), 3
        )
        self.assertEqual(
            sum(row["category"] == "poker-chips" for row in first_window), 1
        )
        self.assertEqual(sum(row["category"] == "watches" for row in first_window), 2)
        self.assertEqual(first_window[2]["name"], "poker-0")

    def test_golf_share_is_reachable_when_non_golf_was_sorted_first(self):
        candidates = [
            self._candidate(f"watch-{index}", "watches")
            for index in range(12)
        ] + [
            self._candidate(f"golf-{index}", "golf-equipment")
            for index in range(3)
        ]

        ordered = m._apply_shared_ai_category_fairness(candidates, 12, 6)
        first_window = ordered[:12]

        self.assertEqual(
            sum(row["category"] == "golf-equipment" for row in first_window),
            3,
            "available golf rows must not sit behind all twelve shared slots",
        )
        self.assertEqual(
            [row["category"] for row in first_window[:2]],
            ["watches", "golf-equipment"],
            "keep the absolute top candidate first, then expose golf before a "
            "slow provider can exhaust the run deadline",
        )

    def test_golf_backfills_capacity_after_all_non_golf_is_promoted(self):
        candidates = [
            self._candidate(f"golf-{index}", "golf-equipment")
            for index in range(15)
        ] + [
            self._candidate(f"watch-{index}", "watches")
            for index in range(2)
        ]

        ordered = m._apply_shared_ai_category_fairness(candidates, 12, 6)
        first_window = ordered[:12]

        self.assertEqual(len(first_window), 12)
        self.assertEqual(sum(row["category"] == "watches" for row in first_window), 2)
        self.assertEqual(
            sum(row["category"] == "golf-equipment" for row in first_window), 10
        )

    def test_ending_soon_and_isolated_lane_positions_are_untouched(self):
        ending = self._candidate("ending", "golf-equipment", ending=True)
        scout = self._candidate("scout", "golf-equipment", scout=True)
        isolated_scrape = self._candidate("scrape", "watches", scrape=True)
        golf_scrape = self._candidate("golf-scrape", "golf-equipment", scrape=True)
        candidates = [ending, scout, isolated_scrape, golf_scrape] + [
            self._candidate(f"golf-{index}", "golf-equipment")
            for index in range(12)
        ] + [
            self._candidate(f"watch-{index}", "watches")
            for index in range(6)
        ]

        ordered = m._apply_shared_ai_category_fairness(candidates, 12, 6)

        self.assertIs(ordered[0], ending)
        self.assertIs(ordered[1], scout)
        self.assertIs(ordered[2], isolated_scrape)
        self.assertIn(
            golf_scrape,
            ordered[3:14],
            "golf scrape is intentionally movable inside the shared window",
        )
        self.assertEqual(
            sum(
                row["category"] == "golf-equipment"
                for row in ordered[3:14]
            ),
            6,
            "the ending auction consumes one normal shared slot but is exempt from the cap",
        )


class DailyGolfClosestMissesDigest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        self.state_path = self.tmpdir / "weekly_digest_state.json"
        self.log_path = self.tmpdir / "alerts_log.jsonl"
        self.patchers = [
            mock.patch.object(m, "WEEKLY_DIGEST_STATE_PATH", self.state_path),
            mock.patch.object(m, "ALERTS_LOG_PATH", self.log_path),
            mock.patch.object(m, "OWNER_TIMEZONE", "America/New_York"),
            mock.patch.object(m, "QUIET_HOURS_START", "23:00"),
            mock.patch.object(m, "QUIET_HOURS_END", "07:00"),
            mock.patch.object(m, "NTFY_TOPIC", "test-golf-digest-topic"),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _now(self, hour=8):
        return datetime(
            2026, 10, 6, hour, tzinfo=m.ZoneInfo("America/New_York")
        ).astimezone(timezone.utc)

    def _clean_miss(self, now, item_id="clean", title=None, price=263.0):
        return {
            "schema_version": m.ALERT_LOG_SCHEMA_VERSION,
            "timestamp": (now - timedelta(hours=1)).isoformat(),
            "item_id": item_id,
            "title": title or "Callaway Rogue CF18 Irons 5-PW Right Handed",
            "url": f"https://example.test/{item_id}",
            "platform": "shopgoodwill",
            "category": "golf-equipment",
            "price": price,
            "item_price": price - 23,
            "shipping_cost": 23.0,
            "shipping_cost_known": True,
            "estimated_resale_value": 400.0,
            "price_confidence": "medium",
            "ai_checked": True,
            "golf_is_playable_first_set": True,
            "golf_is_wanted_component": False,
            "golf_is_left_handed": False,
            "golf_handedness_confirmed": True,
            "golf_brand_claims_present": True,
            "golf_brand_claims_confirmed": True,
            "golf_counterfeit_suspected": False,
            "damage_found": False,
            "golf_identified_brand": "Callaway",
            "golf_identified_model": "Rogue CF18",
            "golf_model_release_year": 2018,
            "verdict": "PASS",
            "delivered": False,
            "disposition_code": "BELOW_MARGIN",
            "reason": (
                "blocked by steal-quality gate: deal_rating 'Good Deal' "
                "below Great Deal"
            ),
        }

    def _write_rows(self, rows):
        self.log_path.write_text(
            "".join(json.dumps(row) + "\n" for row in rows),
            encoding="utf-8",
        )

    def test_trigger_sends_exactly_once_across_every_five_minute_run(self):
        self.log_path.write_text("", encoding="utf-8")
        sender = mock.Mock(return_value=True)
        local_start = datetime(
            2026, 10, 6, tzinfo=m.ZoneInfo("America/New_York")
        )
        with mock.patch.object(m, "_send_ntfy_notice", sender):
            outcomes = [
                m.maybe_send_daily_golf_digest(
                    (local_start + timedelta(minutes=5 * index)).astimezone(timezone.utc)
                )
                for index in range(24 * 12)
            ]

        self.assertEqual(sum(outcomes), 1)
        self.assertEqual(
            [index for index, sent in enumerate(outcomes) if sent],
            [8 * 12],
            "the first eligible five-minute run is 08:00 owner time",
        )
        sender.assert_called_once()
        _message, title = sender.call_args.args
        self.assertEqual(title, "Golf watch: closest misses")
        self.assertEqual(sender.call_args.kwargs["priority"], 2)
        self.assertEqual(
            m._load_weekly_digest_state()["golf_closest_misses_sent_date"],
            "2026-10-06",
        )

    def test_empty_or_corrupt_log_still_sends_interpretable_heartbeat(self):
        self.log_path.write_text("not-json\n{broken\n", encoding="utf-8")
        sender = mock.Mock(return_value=True)
        with mock.patch.object(m, "_send_ntfy_notice", sender):
            self.assertTrue(m.maybe_send_daily_golf_digest(self._now()))

        message = sender.call_args.args[0]
        self.assertIn("0 golf listings seen", message)
        self.assertIn("0 looked like real iron/full sets", message)
        self.assertIn("0 cleared every gate", message)
        self.assertIn("0 skipped by Jev", message)
        self.assertNotIn("Closest misses:", message)

    def test_only_clean_modern_price_miss_is_listed(self):
        now = self._now()
        clean = self._clean_miss(now)
        left = self._clean_miss(
            now, "left", "Callaway Rogue CF18 Irons 5-PW Left Handed"
        )
        left["golf_is_left_handed"] = True
        vintage = self._clean_miss(
            now, "vintage", "Callaway X-18 Irons 3-PW Right Handed"
        )
        vintage["golf_identified_model"] = "X-18"
        vintage["golf_model_release_year"] = 2006
        assorted = self._clean_miss(
            now,
            "assorted",
            "Lot Of Assorted Mixed TaylorMade Callaway Golf Clubs",
        )
        non_set = self._clean_miss(
            now, "driver", "Callaway Rogue Driver Right Handed"
        )
        damaged = self._clean_miss(
            now, "damaged", "Callaway Rogue CF18 Irons 4-PW Cracked Shaft"
        )
        damaged["damage_found"] = True
        self._write_rows([left, vintage, assorted, non_set, damaged, clean])
        sender = mock.Mock(return_value=True)

        with mock.patch.object(m, "_send_ntfy_notice", sender):
            m.maybe_send_daily_golf_digest(now)

        message = sender.call_args.args[0]
        self.assertIn(clean["title"], message)
        self.assertIn("$263 landed — shopgoodwill", message)
        self.assertIn(clean["url"], message)
        self.assertIn("$38 over the $225 line", message)
        for rejected in (left, vintage, assorted, non_set, damaged):
            self.assertNotIn(rejected["title"], message)

    def test_misses_are_limited_to_three_and_sorted_by_landed_price(self):
        now = self._now()
        rows = [
            self._clean_miss(
                now,
                f"sorted-{price}",
                f"Callaway Rogue CF18 Irons 5-PW RH ${price}",
                float(price),
            )
            for price in (270, 240, 260, 230)
        ]
        self._write_rows(rows)
        message = m._daily_golf_digest_message(now)

        positions = [message.index(f"RH ${price}") for price in (230, 240, 260)]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("RH $270", message)

    def test_misses_rank_by_catalog_ratio_and_heartbeat_counts_price_triage(self):
        now = self._now()
        p790 = self._clean_miss(
            now,
            "ratio-p790",
            "TaylorMade P790 Iron Set 4-PW 7pc Right Handed",
            360.0,
        )
        p790.update({
            "golf_identified_brand": "TaylorMade",
            "golf_identified_model": "P790",
            "golf_model_release_year": 2017,
        })
        rogue = self._clean_miss(now, "ratio-rogue", price=200.0)
        skipped = self._clean_miss(now, "price-skip", price=500.0)
        skipped.update({
            "ai_checked": False,
            "disposition_code": "NOT_STEAL_PRICE",
            "reason": "catalog pre-photo price screen: too expensive",
        })
        self._write_rows([rogue, skipped, p790])

        message = m._daily_golf_digest_message(now)

        self.assertLess(message.index(p790["title"]), message.index(rogue["title"]))
        self.assertIn("2 steal-priced checked / 1 NOT_STEAL_PRICE skipped", message)

    def test_heartbeat_counts_audited_jev_item_that_cleared_every_gate(self):
        now = self._now()
        row = self._clean_miss(now, price=210.0)
        row.update({
            "delivered": True,
            "verdict": "REVIEW",
            "disposition_code": "DELIVERED",
            "jev_would_skip": True,
            "golf_cleared_all_gates": True,
        })
        self._write_rows([row])

        message = m._daily_golf_digest_message(now)

        self.assertIn("1 cleared every gate", message)
        self.assertIn("1 audited Jev skips cleared every gate", message)

    def test_existing_workflow_persists_the_reused_state_path(self):
        m._update_weekly_digest_state({"month": "2026-10", "paid_ai_reserved_usd": 1.5})
        m._update_weekly_digest_state({"golf_closest_misses_sent_date": "2026-10-06"})
        state = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["paid_ai_reserved_usd"], 1.5)
        self.assertEqual(state["golf_closest_misses_sent_date"], "2026-10-06")
        workflow = pathlib.Path(".github/workflows/poll.yml").read_text(encoding="utf-8")
        self.assertRegex(
            workflow,
            r"for file in [^\n]*weekly_digest_state\.json; do",
        )


class AdapterFailureCanaryIntegration(unittest.TestCase):
    def setUp(self):
        self.tmpdir = pathlib.Path(tempfile.mkdtemp())
        self.state_path = self.tmpdir / "weekly_digest_state.json"
        self.db_path = self.tmpdir / "seen.db"
        self.searches = [
            {
                "id": f"canary-{index}",
                "query": f"golf iron set canary {index}",
                "category": "golf-equipment",
                "enabled": True,
                "platforms": ["shopgoodwill"],
            }
            for index in range(23)
        ]

    def _patch_dispatch(self, adapter, sender):
        self.bot_down = mock.Mock()
        patchers = [
            mock.patch.object(m, "DB_PATH", str(self.db_path)),
            mock.patch.object(m, "WEEKLY_DIGEST_STATE_PATH", self.state_path),
            mock.patch.object(m, "SAVED_SEARCHES", self.searches),
            mock.patch.object(m, "FOCUS_SEARCH_IDS", []),
            mock.patch.object(m, "MARKETPLACES_ENABLED", ["shopgoodwill"]),
            mock.patch.object(m, "MARKETPLACE_WORKERS_PER_PLATFORM", 4),
            mock.patch.object(m, "MARKETPLACE_FETCH_BUDGET_SECONDS", 5),
            mock.patch.object(m, "NTFY_TOPIC", "test-canary-topic"),
            mock.patch.object(m.scout_queue, "load_scout_queue", return_value=[]),
            mock.patch.object(m, "_send_ntfy_notice", sender),
            mock.patch.object(m, "notify_bot_down", self.bot_down),
            mock.patch.object(
                p, "adapter_circuit_breaker_allows_calls", return_value=True
            ),
            mock.patch.dict(p.ADAPTERS, {"shopgoodwill": adapter}),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_bool_adapter_23_of_23_fires_once_and_realerts_after_three_hours(self):
        sender = mock.Mock(return_value=True)
        self._patch_dispatch(mock.Mock(return_value=True), sender)
        conn = m.init_db()
        self.addCleanup(conn.close)
        now = datetime(2026, 10, 6, 12, tzinfo=timezone.utc)

        _REAL_PREFETCH_MARKETPLACES(now, conn)
        _REAL_PREFETCH_MARKETPLACES(now + timedelta(hours=2), conn)
        # Owner 12-09: the canary is log-only now (notify_bot_down), no push.
        sender.assert_not_called()
        self.assertEqual(self.bot_down.call_count, 1)
        message, title = self.bot_down.call_args.args
        self.assertEqual(title, "Source failing: shopgoodwill")
        self.assertIn("23/23 searches raised TypeError", message)
        self.assertIn("cannot unpack non-iterable bool object", message)

        _REAL_PREFETCH_MARKETPLACES(
            now + timedelta(hours=3, minutes=1), conn
        )
        self.assertEqual(self.bot_down.call_count, 2)

    def test_one_transient_timeout_does_not_fire(self):
        sender = mock.Mock(return_value=True)
        calls = 0
        lock = threading.Lock()

        def adapter(_search):
            nonlocal calls
            with lock:
                calls += 1
                call_number = calls
            if call_number == 1:
                raise requests.exceptions.Timeout("one transient timeout")
            return [], 0

        self._patch_dispatch(adapter, sender)
        conn = m.init_db()
        self.addCleanup(conn.close)

        _REAL_PREFETCH_MARKETPLACES(
            datetime(2026, 10, 6, 12, tzinfo=timezone.utc), conn
        )

        self.assertEqual(calls, 23)
        sender.assert_not_called()
        self.bot_down.assert_not_called()

    def test_canary_sender_bug_is_logged_and_swallowed(self):
        sender = mock.Mock(side_effect=RuntimeError("canary sender bug"))
        self.searches = self.searches[:3]
        self._patch_dispatch(mock.Mock(return_value=True), sender)
        self.bot_down.side_effect = RuntimeError("canary sender bug")
        conn = m.init_db()
        self.addCleanup(conn.close)

        with self.assertLogs("ebay_deal_alert", level="ERROR") as captured:
            result = _REAL_PREFETCH_MARKETPLACES(
                datetime(2026, 10, 6, 12, tzinfo=timezone.utc), conn
            )

        self.assertEqual(result, {})
        self.assertEqual(self.bot_down.call_count, 1)
        self.assertTrue(
            any("Adapter-failure canary failed internally" in line for line in captured.output)
        )


class JevAuditSampling(unittest.TestCase):
    def test_stable_hash_samples_about_five_percent_and_skips_the_rest(self):
        with mock.patch.object(m, "JEV_AUDIT_SAMPLE_RATE", 0.05):
            first = [m._jev_should_audit(f"item-{index}") for index in range(4036)]
            second = [m._jev_should_audit(f"item-{index}") for index in range(4036)]
        self.assertEqual(first, second)
        sampled = sum(first)
        self.assertGreater(sampled, 4036 * 0.03)
        self.assertLess(sampled, 4036 * 0.07)
        self.assertGreater(sum(not value for value in first), 4036 * 0.93)


class StrongVetoTests(unittest.TestCase):
    def test_veto_rules_documented_in_source(self):
        src = open(os.path.join(os.path.dirname(__file__), "ebay_deal_alert.py"), encoding="utf-8").read()
        self.assertIn("strong second look: {strong_veto}", src)
        self.assertIn("GOLF_STRONG_VISION_FALLBACK_MODEL", src)


def test_alert_log_keeps_the_fast_ping_flag(tmp_path):
    log = tmp_path / "vinted_fast_log.jsonl"
    result = {
        "listing": {"itemId": "vinted:1", "title": "Loro Piana sweater", "itemWebUrl": "u", "platform": "vinted"},
        "verdict": "REJECTED", "vinted_fast_lane": True, "vinted_instant_alerted": True,
    }
    m.append_alert_log(result, log_path=log)
    record = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert record["vinted_instant_alerted"] is True
