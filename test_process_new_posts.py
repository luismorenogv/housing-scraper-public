import unittest
from unittest.mock import patch

import process_new_posts as processor
from process_new_posts import (
    default_failed_analysis,
    ensure_analysis_fields,
    is_openai_credit_error,
    local_scam_reasons,
    notify_openai_credit_exhausted,
    status_from_registration_text,
)


def strong_analysis():
    analysis = default_failed_analysis("test")
    analysis.update(
        {
            "category": "OFFER_INDIVIDUAL",
            "monthly_rent_eur": 600,
            "budget_status": "OK",
            "start_date_status": "OK",
            "duration_status": "OK",
            "male_allowed_status": "OK",
            "location_status": "OK",
            "language_status": "OK",
            "scam_risk": "LOW",
            "is_potential_match_for_budget": True,
            "notify_user": True,
        }
    )
    return analysis


class HousingScreeningTests(unittest.TestCase):
    def test_implausibly_cheap_furnished_studio_is_blocked(self):
        text = (
            "For rent in Eindhoven a furnished studio for 2 adults. "
            "Price is included 200 euro for heating, electricity and internet. "
            "PM when interested."
        )
        analysis = strong_analysis()
        analysis["monthly_rent_eur"] = 200
        post = {"text": text, "author_name": "Kylie"}

        result = ensure_analysis_fields(analysis, post)

        self.assertEqual(result["category"], "SCAM")
        self.assertEqual(result["scam_risk"], "HIGH")
        self.assertEqual(result["budget_status"], "UNKNOWN")
        self.assertFalse(result["notify_user"])

    def test_cheap_shared_room_is_not_rejected_on_price_alone(self):
        text = (
            "Furnished room available in a shared apartment in Eindhoven for "
            "325 euro including utilities. Registration possible."
        )

        self.assertEqual(local_scam_reasons(text), [])

    def test_external_email_flatshare_scam_is_blocked(self):
        text = (
            "I am reaching out to offer a spacious, modern, fully furnished 3-bedroom "
            "flatshare apartment for rent in the heart of Eindhoven, available starting "
            "July 2026. The apartment provides a bright bedroom with a private bathroom, "
            "a stylish open-plan kitchen, designer furnishings and terrace access. "
            "Rent: €650 per month including utilities, furniture and internet. "
            "Security deposit: Two months' rent. This is a unique opportunity in a prime "
            "location. For more details, including the pictures, please send your inquiry "
            "with a screenshot of this advertisement to Iagrimaldi899@emailn.eu."
        )
        post = {"text": text, "author_name": "", "permalink": ""}

        result = ensure_analysis_fields(strong_analysis(), post)

        self.assertEqual(result["category"], "SCAM")
        self.assertEqual(result["scam_risk"], "HIGH")
        self.assertEqual(result["budget_status"], "UNKNOWN")
        self.assertFalse(result["notify_user"])
        self.assertIn("multi-bedroom", result["reasoning"])

    def test_normal_room_with_direct_email_is_not_scam_by_email_alone(self):
        text = (
            "Room available in Eindhoven for €600 per month. Registration is possible. "
            "You can view it this week. Contact maria@gmail.com if interested."
        )

        self.assertEqual(local_scam_reasons(text), [])

    def test_registration_defaults_to_ok_but_explicit_refusal_rejects(self):
        self.assertEqual(status_from_registration_text("Nice room near the office"), "OK")
        self.assertEqual(status_from_registration_text("Registration possible"), "OK")
        self.assertEqual(status_from_registration_text("No registration possible"), "REJECT")
        self.assertEqual(status_from_registration_text("No registration fee"), "OK")

    def test_missing_registration_adds_configured_questions_to_message(self):
        post = {
            "text": "Quiet furnished room in a shared house with a large kitchen in Best.",
            "author_name": "Novi de Vries",
            "property_type": "room",
        }
        analysis = strong_analysis()
        analysis["location_text"] = "Best"

        with patch.multiple(
            processor,
            USER_NAME="Alex",
            USER_AGE=30,
            CONTACT_INTRO_EN="I am a tidy and respectful tenant.",
            VIEWING_REQUEST_EN="Would it be possible to arrange a viewing?",
        ):
            result = ensure_analysis_fields(analysis, post)

        self.assertEqual(result["registration_status"], "OK")
        self.assertTrue(result["suggested_contact_message"].startswith("Hi Novi!"))
        self.assertIn("room in Best", result["suggested_contact_message"])
        self.assertIn("tidy and respectful tenant", result["suggested_contact_message"])
        self.assertIn("arrange a viewing", result["suggested_contact_message"])
        self.assertIn("municipal registration", result["suggested_contact_message"])

    def test_generated_viewing_request_is_preserved(self):
        analysis = strong_analysis()
        analysis["suggested_contact_message"] = (
            "Hi! I am interested in the room. Would it be possible to arrange a viewing?"
        )
        post = {
            "text": "Room in Eindhoven. Registration possible.",
            "author_name": "Owner",
        }

        result = ensure_analysis_fields(analysis, post)

        self.assertIn("arrange a viewing", result["suggested_contact_message"])
        self.assertNotIn("video call", result["suggested_contact_message"])

    def test_generated_message_uses_advertiser_first_name_and_keeps_natural_detail(self):
        analysis = strong_analysis()
        analysis["suggested_contact_message"] = (
            "Hey! The shared kitchen sounds useful, and I'm a tidy tenant who enjoys cooking. "
            "Would it be possible to arrange a viewing?"
        )
        post = {
            "text": "Room in Eindhoven with a large shared kitchen. Registration possible.",
            "author_name": "Maria Janssen",
        }

        result = ensure_analysis_fields(analysis, post)

        self.assertTrue(result["suggested_contact_message"].startswith("Hi Maria!"))
        self.assertIn("shared kitchen", result["suggested_contact_message"])
        self.assertIn("enjoys cooking", result["suggested_contact_message"])
        self.assertNotIn("your property caught my attention", result["suggested_contact_message"])

    def test_message_prompts_require_grounded_informal_personalization(self):
        prompts = [
            processor.build_system_prompt(700),
            processor.build_kamernet_system_prompt(800),
        ]

        for prompt in prompts:
            self.assertIn("advertiser's name", prompt)
            self.assertIn("one useful detail from the ad", prompt)
            self.assertIn("social media chat", prompt)
            self.assertIn("Never invent a name, listing detail or applicant fact", prompt)

    def test_explicit_no_registration_blocks_notification(self):
        post = {
            "text": "Furnished room in Eindhoven. Registration is not possible.",
            "author_name": "Owner",
        }

        result = ensure_analysis_fields(strong_analysis(), post)

        self.assertEqual(result["registration_status"], "REJECT")
        self.assertFalse(result["notify_user"])
        self.assertEqual(result["suggested_contact_message"], "")

    def test_openai_credit_error_sends_one_telegram_alert(self):
        class CreditError(Exception):
            code = "insufficient_quota"

        processor.OPENAI_CREDIT_EXHAUSTED = False
        processor.OPENAI_CREDIT_ALERT_SENT = False

        with patch.object(processor, "send_telegram_operational_alert", return_value=True) as send_alert:
            self.assertTrue(notify_openai_credit_exhausted(CreditError("quota"), "Facebook"))
            self.assertTrue(notify_openai_credit_exhausted(CreditError("quota"), "Kamernet"))

        self.assertTrue(processor.OPENAI_CREDIT_EXHAUSTED)
        self.assertTrue(processor.OPENAI_CREDIT_ALERT_SENT)
        send_alert.assert_called_once()

    def test_regular_rate_limit_is_not_treated_as_credit_exhaustion(self):
        error = Exception("Rate limit reached for requests per minute. Please retry later.")

        self.assertFalse(is_openai_credit_error(error))


if __name__ == "__main__":
    unittest.main()
