"""Car-electronics (radar detector / dash cam) lane: model table, caps, gate."""
import unittest
from unittest import mock

import ebay_deal_alert as m


def _key(text):
    model = m.car_electronics_model_match(text)
    return model and model["key"]


def _result(title, landed, description="", **ai):
    result = {
        "listing": {"title": title, "description": description},
        "price": landed,
        "category": "car-electronics",
    }
    if ai:
        result["car_electronics_ai_checked"] = True
        result["car_electronics_is_wanted_device"] = True
        for key, value in ai.items():
            result[f"car_electronics_{key}"] = value
    return result


def _gate(result):
    return m.is_blocked_by_steal_quality_gate(result, category="car-electronics")


class ModelMatching(unittest.TestCase):
    def test_table_models_match(self):
        cases = {
            "Uniden R3 Extreme Long Range Radar Detector": "uniden-r3",
            "UNIDEN R7 radar laser detector GPS": "uniden-r7",
            "Escort MAX 360c MKII Radar Detector": "escort-max360c-mkii",
            "Escort Max360c MK2 laser": "escort-max360c-mkii",
            "Escort MAX II Radar Detector": "escort-max2",
            "Escort Passport Max 2": "escort-max2",
            "Escort Redline Radar Detector": "escort-redline",
            "VIOFO A119 Mini 2 dash cam": "viofo-a119-mini-2",
            "Viofo A229 Plus 2CH front and rear": "viofo-a229-plus-2ch",
            "70mai Dash Cam Pro Plus+ A500S": "70mai-a500s",
            "Garmin Dash Cam 67W": "garmin-dash-cam-47-57-67w",
            "Garmin Dash Cam 47": "garmin-dash-cam-47-57-67w",
            "Garmin 57 Dash Cam": "garmin-dash-cam-47-57-67w",
        }
        for title, key in cases.items():
            with self.subTest(title=title):
                self.assertEqual(_key(title), key)

    def test_near_names_do_not_match(self):
        for title in (
            "Escort Redline EX radar detector",
            "Escort RedLine 360c",
            "Escort MAX 360c radar detector",
            "Escort MAX 360 laser",
            "Escort MAX 3 radar",
            "Escort MAX III",
            "Uniden R1 radar detector",
            "Uniden R4 radar detector",
            "Uniden R8 radar detector",
            "Uniden DFR7",
            "Viofo A119 V3 dash cam",
            "Viofo A119 Mini dash cam",
            "Viofo A119 Pro",
            "Viofo A229 Pro 2CH",
            "Viofo A229 dash cam 2ch",
            "70mai A500 dash cam",
            "Garmin Dash Cam Mini 2",
            "Garmin Dash Cam Tandem",
            "Garmin Dash Cam 66W",
            "Cobra RAD 480i radar detector",
            "radar detector",
        ):
            with self.subTest(title=title):
                self.assertIsNone(_key(title))

    def test_title_naming_two_models_with_excluded_one_is_ambiguous(self):
        self.assertIsNone(_key("Uniden R3 radar detector, upgraded to Uniden R8"))


class PreAiRejects(unittest.TestCase):
    def test_junk_and_account_signals_reject(self):
        for title, description in (
            ("Uniden R3 for parts", ""),
            ("Uniden R3 radar detector", "Not working, untested"),
            ("Escort Max 360c MKII", "bound to account, needs account removed"),
            ("Mount for Uniden R3 radar detector", ""),
            ("Uniden R7 power cord only", ""),
            ("Viofo A119 Mini 2", "sold as is, untested"),
            ("Uniden R3", "as-is, not working"),
            ("Uniden R3", "as is for parts"),
            ("Uniden R3", "sold as is, broken screen"),
        ):
            with self.subTest(title=title):
                self.assertIsNotNone(
                    m.car_electronics_pre_ai_hard_fail_reason(title, description, 10)
                )

    def test_missing_cord_is_not_a_reject(self):
        self.assertIsNone(m.car_electronics_pre_ai_hard_fail_reason(
            "Uniden R3 radar detector", "Works great, no power cord, not broken", 100
        ))

    def test_as_is_alone_is_not_a_reject(self):
        self.assertIsNone(m.car_electronics_pre_ai_hard_fail_reason(
            "Uniden R3 radar detector", "Works great. Sold as is.", 100
        ))

    def test_shared_watch_apparel_keywords_do_not_reject_car_listings(self):
        listing = {
            "title": "Uniden R3 radar detector with warranty card",
            "description": (
                "Comes with the original book and warranty card. Mutes when the "
                "radio is loud. Small stain on the box, screen protector peeling. "
                "Used in my wife's car, kids never touched it. Sold as is."
            ),
            "price": {"value": "90"},
        }
        scored = m.score_listing(listing, None, category="car-electronics")
        self.assertEqual(scored["verdict"], "REVIEW", scored.get("reason"))
        # The same text still hard-fails an apparel listing.
        self.assertIsNotNone(m.condition_hard_fail_reason(
            listing["title"].lower(), listing["description"].lower()
        ))

    def test_device_relevant_condition_keywords_still_reject(self):
        for description in ("water damage on the back", "heavily damaged", "for parts or repair"):
            with self.subTest(description=description):
                scored = m.score_listing(
                    {"title": "Uniden R3 radar detector", "description": description,
                     "price": {"value": "90"}},
                    None, category="car-electronics",
                )
                self.assertEqual(scored["verdict"], "PASS")

    def test_late_pre_ai_recheck_uses_car_keyword_subset(self):
        listing = {"title": "Uniden R3 radar detector",
                   "description": "radio, book and warranty card included"}
        self.assertIsNone(m._late_pre_ai_hard_fail_reason(
            listing, {"price": 90}, "car-electronics", {"query": "uniden r3 radar detector"}
        ))

    def test_blocked_brand_rejects_and_generic_waits_for_ai(self):
        self.assertIn("cobra", m.car_electronics_pre_ai_hard_fail_reason(
            "Cobra radar detector", "", 20
        ))
        self.assertIsNone(m.car_electronics_pre_ai_hard_fail_reason("radar detector", "", 20))

    def test_text_model_over_cap_is_screened_before_ai(self):
        self.assertIsNone(m.car_electronics_pre_ai_hard_fail_reason("Uniden R3", "", 135))
        self.assertIn("exceeds", m.car_electronics_pre_ai_hard_fail_reason("Uniden R3", "", 135.01))

    def test_score_listing_uses_all_in_price(self):
        listing = {"title": "Uniden R3 radar detector", "price": {"value": "120"}}
        # 120 + 10 shipping = 130 * 1.08 = 140.40 > 135 cap
        scored = m.score_listing(listing, None, shipping_cost=10.0, category="car-electronics")
        self.assertEqual(scored["verdict"], "PASS")
        self.assertIn("exceeds", scored["reason"])
        scored = m.score_listing(listing, None, shipping_cost=0.0, category="car-electronics")
        self.assertEqual(scored["verdict"], "REVIEW")  # 129.60 all-in


class Gate(unittest.TestCase):
    def test_not_ai_checked_is_retry_eligible(self):
        reason = _gate(_result("Uniden R3 radar detector", 100))
        self.assertIn("no ai price", reason.lower())
        self.assertTrue(m._ai_gate_is_retry_eligible(reason, {}))

    def test_cap_math_is_all_in_and_inclusive(self):
        self.assertIsNone(_gate(_result("Uniden R3", 135, model_text_visible=False)))
        blocked = _gate(_result("Uniden R3", 135.01, model_text_visible=False))
        self.assertIn("exceeds", blocked)
        self.assertFalse(m._ai_gate_is_retry_eligible(blocked, {}))

    def test_generic_listing_uses_ai_identified_model_cap(self):
        result = _result(
            "radar detector", 200,
            identified_brand="Uniden", identified_model_text="R7", model_text_visible=True,
        )
        self.assertIsNone(_gate(result))
        self.assertEqual(result["car_electronics_model_key"], "uniden-r7")
        result["price"] = 261
        self.assertIn("exceeds", _gate(result))

    def test_unidentified_generic_rejects(self):
        for ai in (
            {"identified_brand": "unknown", "identified_model_text": "unknown", "model_text_visible": False},
            {"identified_brand": "Uniden", "identified_model_text": "R3", "model_text_visible": False},
            {"identified_brand": "Cobra", "identified_model_text": "RAD 480i", "model_text_visible": True},
            {"identified_brand": "Rexing", "identified_model_text": "V1", "model_text_visible": True},
            {"identified_brand": "Uniden", "identified_model_text": "R8", "model_text_visible": True},
        ):
            with self.subTest(ai=ai):
                reason = _gate(_result("radar detector", 30, **ai))
                self.assertIsNotNone(reason)
                self.assertNotIn("no ai price", reason.lower())

    def test_photos_of_other_model_conflict_uses_lower_cap(self):
        result = _result(
            "Uniden R7 radar detector", 200,
            identified_brand="Uniden", identified_model_text="R3", model_text_visible=True,
        )
        self.assertIn("exceeds", _gate(result))
        self.assertEqual(result["car_electronics_model_key"], "uniden-r3")

    def test_a229_needs_rear_camera(self):
        result = _result("Viofo A229 Plus dash cam", 70, rear_camera_included=False)
        self.assertIn("rear camera", _gate(result))
        result["car_electronics_rear_camera_included"] = True
        self.assertIsNone(_gate(result))

    def test_accessory_only_damage_and_account_lock_block(self):
        self.assertIsNotNone(_gate(_result("Uniden R3", 90, is_wanted_device=False)))
        self.assertIsNotNone(_gate(_result("Uniden R3", 90, account_lock_suspected=True)))
        damaged = _result("Uniden R3", 90)
        damaged["damage_found"] = True
        self.assertIsNotNone(_gate(damaged))

    def test_alert_text_shows_median_and_missing_note(self):
        result = _result("Uniden R3 radar detector", 100, power_cord_included=True,
                         description="no mount included. Sold as is.")
        result.update(item_price=92.59, shipping_cost=0.0, profile="fast")
        self.assertIsNone(_gate(result))
        response = mock.Mock()
        response.raise_for_status.return_value = None
        captured = {}

        def capture_post(_url, data=None, **_kwargs):
            captured["message"] = data.decode("utf-8")
            return response

        with mock.patch("requests.post", side_effect=capture_post):
            m.send_alert(result)
        message = captured["message"]
        self.assertIn("STEAL: Uniden R3", message)
        self.assertIn("used median ~$229", message)
        self.assertIn("cap $135", message)
        self.assertIn("note: may be missing mount", message)
        self.assertIn("note: seller says sold as-is", message)
        self.assertNotIn("power cord", message)
        self.assertNotIn("flip", message)


class Config(unittest.TestCase):
    def test_new_searches_validate_and_focus_is_exactly_car_ids(self):
        config = m.load_config()
        car = [s for s in config["SAVED_SEARCHES"] if str(s.get("id")).startswith("car-")]
        self.assertEqual(len(car), 11)
        self.assertEqual(config["FOCUS_SEARCH_IDS"], [s["id"] for s in car])
        safe, warnings = m.validate_config(config)
        self.assertFalse([w for w in warnings if "car-" in w], warnings)
        by_id = {s["id"]: s for s in safe}
        for search in car:
            row = by_id[search["id"]]
            self.assertTrue(row["enabled"])
            self.assertEqual(row["category"], "car-electronics")
            self.assertEqual(row["profile"], "fast")
            self.assertNotIn("ebay", search)
            self.assertEqual(
                set(row["platforms"]), {"shopgoodwill", "facebook", "offerup", "craigslist"}
            )
        self.assertEqual(by_id["car-radar-detector"]["max_price"], 135)
        self.assertEqual(by_id["car-dash-cam"]["max_price"], 80)

    def test_model_search_caps_match_profile_table(self):
        caps = {model["key"]: model["cap"] for model in m.get_category_profile("car-electronics")["models"]}
        self.assertEqual(caps, {
            "escort-max360c-mkii": 210, "escort-max2": 65, "escort-redline": 90,
            "uniden-r7": 260, "uniden-r3": 135, "viofo-a229-plus-2ch": 80,
            "viofo-a119-mini-2": 45, "70mai-a500s": 25, "garmin-dash-cam-47-57-67w": 50,
        })


if __name__ == "__main__":
    unittest.main()


class Staleness(unittest.TestCase):
    """Owner 12-02: car gear waits a week before it counts as stale; others a day."""

    def test_car_listing_stays_fresh_for_a_week(self):
        day = 24 * 60
        car = _result("Uniden R3 radar detector", 100)
        self.assertIsNone(m.stale_fixed_price_listing_age_days(car, pending_minutes=6 * day))
        self.assertEqual(m.stale_fixed_price_listing_age_days(car, pending_minutes=7 * day), 7)
        polo = {"listing": {"title": "polo"}, "category": "knitwear"}
        self.assertEqual(m.stale_fixed_price_listing_age_days(polo, pending_minutes=2 * day), 2)
