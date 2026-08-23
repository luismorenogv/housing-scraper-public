import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import process_new_posts as processor
from housing_scraper import detect_cloudflare_challenge, parse_eur_decimal


class FakeElement:
    def __init__(self, text=""):
        self.text = text


class FakeDriver:
    def __init__(self, title="", body="", selectors=None):
        self.title = title
        self.body = body
        self.selectors = selectors or set()

    def find_element(self, by, value):
        if value == "body":
            return FakeElement(self.body)
        raise LookupError(value)

    def find_elements(self, by, value):
        return [FakeElement()] if value in self.selectors else []


class ListingSourceTests(unittest.TestCase):
    def test_cloudflare_interstitial_is_detected(self):
        driver = FakeDriver(
            title="Just a moment...",
            body="Performing security verification",
        )

        challenged, reason = detect_cloudflare_challenge(driver)

        self.assertTrue(challenged)
        self.assertIn(reason, {"just a moment", "performing security verification"})

    def test_turnstile_widget_is_detected(self):
        driver = FakeDriver(selectors={".cf-turnstile"})

        challenged, reason = detect_cloudflare_challenge(driver)

        self.assertTrue(challenged)
        self.assertEqual(reason, ".cf-turnstile")

    def test_regular_listing_page_is_not_a_challenge(self):
        driver = FakeDriver(
            title="Residences",
            body="Available homes in Eindhoven",
        )

        challenged, reason = detect_cloudflare_challenge(driver)

        self.assertFalse(challenged)
        self.assertEqual(reason, "")

    def test_decimal_euro_prices_are_parsed(self):
        self.assertEqual(parse_eur_decimal("\u20ac1,395.00 per month"), 1395.0)
        self.assertEqual(parse_eur_decimal("\u20ac563.74 p/m"), 563.74)
        self.assertEqual(parse_eur_decimal("EUR 1.000,50"), 1000.5)
        self.assertEqual(parse_eur_decimal("\u00e2\u201a\u00ac499.43"), 499.43)

    def test_direct_listing_budget_is_inclusive(self):
        self.assertTrue(
            processor.direct_listing_is_within_budget({"monthly_rent_eur": 1000})
        )
        self.assertFalse(
            processor.direct_listing_is_within_budget({"monthly_rent_eur": 1000.01})
        )
        self.assertFalse(processor.direct_listing_is_within_budget({}))

    def test_direct_listing_message_shows_base_and_total_cost(self):
        message = processor.build_direct_listing_telegram_message(
            {
                "platform": "Example platform",
                "title": "Example listing, Eindhoven",
                "monthly_rent_eur": 933,
                "service_cost_eur": 149,
                "total_monthly_cost_eur": 1082,
                "availability_text": "Jul 22, 2026",
                "permalink": "https://example.com/listing",
            }
        )

        self.assertIn("\u20ac933", message)
        self.assertIn("Service costs", message)
        self.assertIn("\u20ac1,082", message)

    def test_only_new_offers_within_budget_are_notified(self):
        posts = [
            {"title": "Within", "monthly_rent_eur": 1000},
            {"title": "Above", "monthly_rent_eur": 1000.01},
            {"title": "Unknown"},
        ]

        with tempfile.TemporaryDirectory() as temp_dir:
            output = Path(temp_dir) / "matches.json"
            with patch.object(
                processor,
                "send_direct_listing_notification",
                return_value=True,
            ) as send:
                matches = processor.process_price_limited_source(
                    "Test source",
                    posts,
                    output,
                )

        self.assertEqual([post["title"] for post in matches], ["Within"])
        send.assert_called_once_with(posts[0])


if __name__ == "__main__":
    unittest.main()
