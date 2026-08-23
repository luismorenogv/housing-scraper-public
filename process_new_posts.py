from __future__ import annotations

import json
import os
import re
import html
from pathlib import Path
from typing import Any, Dict
import sys
import asyncio

from openai import OpenAI
import telegram


# ========= PATHS =========
BASE_DIR = Path(__file__).resolve().parent

# ========= CONFIG =========
CONFIG_PATH = Path(os.getenv("HOUSING_CONFIG", BASE_DIR / "config.json"))
EXAMPLE_CONFIG_PATH = BASE_DIR / "config.example.json"


def load_settings() -> tuple[Dict[str, Any], bool]:
    """Load private preferences from config.json, falling back to safe examples."""
    path = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_CONFIG_PATH
    if not path.exists():
        raise FileNotFoundError(
            "Missing config.example.json. Restore it before running the analyzer."
        )

    with path.open("r", encoding="utf-8") as config_file:
        settings = json.load(config_file)
    return settings, path == EXAMPLE_CONFIG_PATH


def int_setting(mapping: Dict[str, Any], key: str, default: int) -> int:
    try:
        return int(mapping.get(key, default))
    except (TypeError, ValueError) as error:
        raise ValueError(f"Configuration value {key!r} must be an integer.") from error


SETTINGS, USING_EXAMPLE_CONFIG = load_settings()
PROFILE = SETTINGS.get("profile", {})
SEARCH = SETTINGS.get("search", {})
MESSAGES = SETTINGS.get("messages", {})

MAX_RENT_EUR = int_setting(SEARCH, "facebook_max_rent_eur", 700)
KAMERNET_MAX_RENT_EUR = int_setting(SEARCH, "kamernet_max_rent_eur", 800)
DIRECT_LISTING_MAX_RENT_EUR = int_setting(SEARCH, "direct_listing_max_rent_eur", 1000)
USER_NAME = str(PROFILE.get("name", "Applicant")).strip() or "Applicant"
USER_AGE = int_setting(PROFILE, "age", 25)
USER_GENDER = str(PROFILE.get("gender", "")).strip()
USER_OCCUPATION = str(PROFILE.get("occupation", "")).strip()
USER_LANGUAGES = [
    str(language).strip()
    for language in PROFILE.get("languages", ["English"])
    if str(language).strip()
]
USER_TENANT_COUNT = int_setting(PROFILE, "tenant_count", 1)
PROFILE_SUMMARY = str(PROFILE.get("summary", "")).strip()
SEARCH_CRITERIA = str(SEARCH.get("criteria", "Housing in or near Eindhoven.")).strip()
MESSAGE_INSTRUCTIONS = str(MESSAGES.get("instructions", "Keep the message brief and friendly.")).strip()
CONTACT_INTRO_EN = str(MESSAGES.get("contact_intro_english", "")).strip()
CONTACT_INTRO_ES = str(MESSAGES.get("contact_intro_spanish", "")).strip()
VIEWING_REQUEST_EN = str(
    MESSAGES.get("viewing_request_english", "Would it be possible to arrange a viewing?")
).strip()
VIEWING_REQUEST_ES = str(
    MESSAGES.get("viewing_request_spanish", "¿Sería posible organizar una visita?")
).strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")

INPUT_NEW = BASE_DIR / "fb_group_feed_new_posts.json"
OUTPUT_ANALYZED = BASE_DIR / "fb_group_feed_new_analyzed.json"
OUTPUT_MATCHES = BASE_DIR / "fb_group_feed_matches.json"
KAMERNET_INPUT_NEW = BASE_DIR / "kamernet_feed_new_posts.json"
KAMERNET_OUTPUT_ANALYZED = BASE_DIR / "kamernet_feed_new_analyzed.json"
KAMERNET_OUTPUT_MATCHES = BASE_DIR / "kamernet_feed_matches.json"
VESTIDE_INPUT_NEW = BASE_DIR / "vestide_feed_new_listings.json"
VESTIDE_OUTPUT_MATCHES = BASE_DIR / "vestide_feed_matches.json"
# ==========================

OPENAI_CREDIT_EXHAUSTED = False
OPENAI_CREDIT_ALERT_SENT = False

USER_PROFILE_FOR_MESSAGE = "\n".join(
    line
    for line in [
        f"Name: {USER_NAME}",
        f"Age: {USER_AGE}",
        f"Gender: {USER_GENDER}" if USER_GENDER else "",
        f"Occupation: {USER_OCCUPATION}" if USER_OCCUPATION else "",
        f"Languages: {', '.join(USER_LANGUAGES)}" if USER_LANGUAGES else "",
        f"Profile: {PROFILE_SUMMARY}" if PROFILE_SUMMARY else "",
        f"Search criteria: {SEARCH_CRITERIA}",
        f"Message preferences: {MESSAGE_INSTRUCTIONS}",
    ]
    if line
)


def safe_print(*args, **kwargs):
    text = " ".join(str(a) for a in args)
    try:
        print(text, **kwargs)
    except UnicodeEncodeError:
        text_ascii = text.encode("ascii", errors="replace").decode("ascii")
        print(text_ascii, **kwargs)


def validate_analyzer_setup() -> None:
    if USING_EXAMPLE_CONFIG:
        raise RuntimeError(
            "Missing config.json. Copy config.example.json to config.json and add your preferences."
        )
    if not os.getenv("OPENAI_API_KEY"):
        raise RuntimeError("OPENAI_API_KEY is required to analyze Facebook or Kamernet posts.")


def personalized_message_rules() -> str:
    return f"""
- Blend three sources: the advertiser's name when it looks like a real person's name,
  one useful detail from the ad, and one or two relevant facts from the applicant profile.
- Open like a social media chat. Use the advertiser's first name in a short greeting when
  available. Use contractions and plain language; stay warm, informal, polite and concise.
- Ground every ad reference in the supplied post. A room type, location, availability,
  housemate detail or practical condition can work. Mention one only when it fits the
  conversation. Skip it when repeating it would sound copied or forced.
- Connect applicant information to the housing situation when there is a real link, such
  as timing, commute, household habits or length of stay. Do not paste a miniature bio.
- Make the message specific whenever the ad contains a usable detail. Avoid canned lines
  such as "your property caught my attention", "I would be a great fit", exaggerated
  praise, feature lists and formal email language.
- Never invent a name, listing detail or applicant fact. Do not ask for information the ad
  already provides. Ask at most two useful questions.
- Follow these applicant-specific preferences: {MESSAGE_INSTRUCTIONS}
- Keep the final message around 55-95 words unless a shorter message sounds more natural.
""".strip()


def load_new_posts(path: Path = INPUT_NEW):
    if not path.exists():
        safe_print(f"[WARN] {path} not found. Run the scraper first.")
        return []

    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def build_system_prompt(max_rent: int) -> str:
    return f"""
You screen scraped Facebook housing posts for a person looking for housing near Eindhoven.

USER PROFILE:
{USER_PROFILE_FOR_MESSAGE}

USER HOUSING NEEDS:
- Max known budget: {max_rent} EUR/month.
- {SEARCH_CRITERIA}
- Notify only strong matches.

GENERAL RULE:
Missing info = UNKNOWN, not rejection. Reject only clear conflicts. But do not notify unless it is a strong match.

CATEGORIES:
Choose exactly one:
- OFFER_INDIVIDUAL: concrete private offer for a room/studio/apartment/shared place.
- OFFER_AGENCY_OR_WEBSITE: agency/platform/service/many unspecified properties/marketing ad.
- LOOKING_FOR_HOUSING: author is searching, not offering.
- OTHER_OR_SPAM: unrelated, comments, announcements, very vague/generic posts.
- SCAM: strong scam indicators.

SCAM IF strong signals appear, especially several together:
too-good-to-be-true price, a self-contained studio/apartment/house offered far below a
credible local rent, an amount that appears to describe only utilities but is presented
as the total rent, generic descriptions, payment/deposit before viewing, remote
keys/courier/landlord abroad, urgency, suspicious links/forms, or contact-only ads with
little verifiable detail.
WhatsApp alone is not scam. Missing price alone is not scam.
SCAM always means notify_user=false and is_potential_match_for_budget=false.

Also treat these combinations as high risk:
- A multi-bedroom apartment is advertised at one low amount without clearly saying
  whether that amount is per room or for the entire property.
- The post uses polished luxury/marketing copy but gives no identifiable landlord,
  housemate context, viewing details, photos, or Facebook permalink.
- The advertiser moves contact to an unusual external email, withholds pictures until
  email contact, or asks the applicant to send a screenshot of the advertisement.
- A prime-location, furnished, private-bathroom or designer-furnished property includes
  utilities/internet at an unusually low price and requires a large deposit.
- Several of these signals together should be SCAM/HIGH even if each one alone could
  occur in a legitimate listing.

Legitimate roommate posts usually have personal context: who lives there, why a room is available, room size, shared spaces, commute details, lifestyle expectations, viewing details, and a natural first-person tone. Prefer notify_user=false when a cheap WhatsApp-only offer is plausible but not clearly trustworthy.

PRICE PLAUSIBILITY:
- First decide whether a stated amount is actually monthly rent. A contribution for
  heating, electricity, internet, service costs, deposit, or utilities is not necessarily
  the rent. If the wording is ambiguous, use monthly_rent_eur=null and budget_status=UNKNOWN.
- Judge the price against the property type, occupancy, furnishing, included utilities,
  location, and detail quality. A furnished private studio/apartment for one or more
  adults at a tiny fraction of normal Eindhoven rent is a major scam signal even when
  the advertiser only asks for Facebook DM.
- For a flatshare or multi-bedroom apartment, do not assume that a stated amount is
  per room. If the unit is unclear, monthly_rent_eur=null and budget_status=UNKNOWN.
- Do not reject an inexpensive room solely because it is cheap. Cheap rooms need
  supporting red flags such as implausible inclusions, vague copy, contradictory pricing,
  pressure, unverifiable contact, or a too-good-to-be-true package.

STATUS RULES:
budget_status:
- OK if usable monthly rent <= {max_rent}.
- REJECT if usable monthly rent > {max_rent}.
- UNKNOWN if no usable monthly rent.
Use monthly rent only. Ignore deposit. Convert total-period rent to monthly if period is clear.

start_date_status:
- OK if the advertised start date is compatible with the configured search criteria.
- REJECT only when it clearly conflicts with the configured search criteria.
- UNKNOWN if unclear/missing.

duration_status:
- OK if the duration is compatible with the configured search criteria.
- REJECT only when it clearly conflicts with the configured search criteria.
- UNKNOWN if unclear/missing.

male_allowed_status:
- This legacy field represents compatibility with the configured applicant's gender.
- OK if gender-neutral or the configured gender is allowed.
- REJECT only if the listing clearly excludes the configured gender or household type.
- UNKNOWN only if wording is unclear.

location_status:
- OK if the location is compatible with the configured search criteria.
- REJECT if it clearly conflicts with those criteria.
- UNKNOWN if missing but the group/context suggests relevant housing.

language_status:
- OK if the post or household accepts one of the applicant's configured languages.
- REJECT only if it clearly requires a language the applicant does not speak.
- UNKNOWN if too little text.

registration_status:
- OK if registration/municipal registration/BRP/inschrijving is explicitly possible.
- REJECT only if the post explicitly says no registration, registration is not possible,
  cannot register, no BRP, or equivalent Dutch wording.
- OK if registration is not mentioned. Missing registration information must not reject
  the listing.

Do not notify shallow/generic posts such as "DM me for rooms", "many options", "affordable rentals", "contact WhatsApp" unless they include concrete housing details such as type, city, date, rent, furniture, facilities, housemate situation, or similar.

CONTACT EXTRACTION:
- Extract direct contact info if present: phone number, WhatsApp number, email, Instagram handle, etc.
- If the post asks for Facebook DM / PM / PN / private message, set contact_type="FACEBOOK_DM" and contact_info="Facebook DM".
- If no contact method is mentioned, set contact_type="NONE" and contact_info="No external contact listed; use Facebook DM if possible".
- If phone/WhatsApp/email is present, put only the clean contact value in contact_info, easy to copy.
- contact_type must be one of: PHONE, WHATSAPP, EMAIL, INSTAGRAM, FACEBOOK_DM, NONE, OTHER.

PERSONALIZED MESSAGE:
Write suggested_contact_message as a ready-to-send message from {USER_NAME} to the advertiser.
- Use this current profile:
  {USER_PROFILE_FOR_MESSAGE}
{personalized_message_rules()}
- Do not ask for information already clearly stated in the post. Ask only useful missing
  questions. If registration is not explicitly confirmed, politely ask whether
  municipal registration is possible.
- Use Spanish if the post is Spanish and the profile supports Spanish; otherwise use English.

MATCH LOGIC:
is_potential_match_for_budget=true only if:
- category == OFFER_INDIVIDUAL
- budget_status == OK
- start_date_status != REJECT
- duration_status != REJECT
- male_allowed_status != REJECT
- location_status != REJECT
- language_status != REJECT
- registration_status != REJECT
- scam_risk == LOW
- the post has enough credible detail to be worth the applicant's attention

notify_user=true only if is_potential_match_for_budget=true.
Otherwise notify_user=false. Any SCAM category or scam_risk MEDIUM/HIGH must have notify_user=false.

Return ONLY valid JSON with exactly these keys:
category, monthly_rent_eur, currency, rent_includes_utilities,
is_individual_landlord_or_tenant, location_text, summary,
is_potential_match_for_budget, raw_detected_price_text, reasoning,
start_date_status, duration_status, budget_status, male_allowed_status,
location_status, language_status, registration_status, scam_risk, notify_user,
contact_type, contact_info, suggested_contact_message.

Always include contact_type, contact_info and suggested_contact_message.
If notify_user=false, suggested_contact_message must be an empty string.

Allowed values:
category = OFFER_INDIVIDUAL | OFFER_AGENCY_OR_WEBSITE | LOOKING_FOR_HOUSING | OTHER_OR_SPAM | SCAM
status fields = OK | REJECT | UNKNOWN
scam_risk = LOW | MEDIUM | HIGH
contact_type = PHONE | WHATSAPP | EMAIL | INSTAGRAM | FACEBOOK_DM | NONE | OTHER

summary: short English summary.
reasoning: max 2 short sentences.
No extra fields. No markdown.
""".strip()


def build_user_prompt(post: Dict[str, Any]) -> str:
    group = post.get("group_name", "") or ""
    author = post.get("author_name", "") or ""
    permalink = post.get("permalink", "") or ""
    text = post.get("text", "") or ""

    return f"""
Analyze this scraped Facebook housing post. It may include comments; classify the actual useful housing content.

Group: {group}
Author: {author}
Permalink: {permalink}

Text:
{text}
""".strip()


def build_kamernet_system_prompt(max_rent: int) -> str:
    return f"""
You screen scraped Kamernet rental listings for a person looking for housing near Eindhoven.

USER PROFILE:
{USER_PROFILE_FOR_MESSAGE}

USER HOUSING NEEDS:
- Max Kamernet budget: {max_rent} EUR/month.
- {SEARCH_CRITERIA}

KAMERNET TENANT-FIT RULES:
- age_status = OK if {USER_AGE} is inside the listing's age range, or age is Not important/Everyone welcome. REJECT if the range excludes the applicant.
- male_allowed_status is a legacy field for configured-gender compatibility. OK if Gender is Not important, mixed, everyone, or accepts {USER_GENDER or 'the configured gender'}. REJECT only on a clear conflict.
- occupation_status = OK if Occupation is compatible with {USER_OCCUPATION or 'the configured profile'}, Not important, or Everyone welcome. REJECT only on a clear conflict.
- language_status = OK if Languages spoken is Everyone welcome, Not important, or includes one of {', '.join(USER_LANGUAGES) or 'the configured languages'}. REJECT only on a clear conflict.
- tenant_fit_status = OK only when age, gender, occupation, language, and tenant count have no REJECT values. REJECT if any clear conflict exists.
- Number of tenants = {USER_TENANT_COUNT} is required. Reject only if the listing clearly requires a different household size.

STATUS RULES:
budget_status:
- OK if monthly rent <= {max_rent}.
- REJECT if monthly rent > {max_rent}.
- UNKNOWN if no usable monthly rent.

start_date_status:
- OK if the advertised start date is compatible with the configured search criteria.
- REJECT only when it clearly conflicts with the configured search criteria.
- UNKNOWN if unclear/missing.

duration_status:
- OK if the duration is compatible with the configured search criteria or is Not important.
- REJECT only when it clearly conflicts with the configured search criteria.
- UNKNOWN if unclear/missing.

location_status:
- OK if the location is compatible with the configured search criteria.
- REJECT if it clearly conflicts with those criteria.
- UNKNOWN only if missing.

registration_status:
- OK if registration/BRP/inschrijving is explicitly possible.
- REJECT only if the listing explicitly says registration is not possible, no
  registration, no BRP, or equivalent Dutch wording.
- OK if registration is not mentioned.

PERSONALIZED MESSAGE:
Write suggested_contact_message as a ready-to-send Kamernet message from {USER_NAME} to the landlord.
- Use this current profile:
  {USER_PROFILE_FOR_MESSAGE}
{personalized_message_rules()}
- Acknowledge the listing's actual availability when useful.
- Do not ask for information already stated. If registration is not explicitly
  confirmed, politely ask whether municipal registration is possible.

MATCH LOGIC:
is_potential_match_for_budget=true only if:
- category == OFFER_INDIVIDUAL
- budget_status == OK
- start_date_status != REJECT
- duration_status != REJECT
- male_allowed_status != REJECT
- location_status != REJECT
- language_status != REJECT
- age_status != REJECT
- occupation_status != REJECT
- tenant_fit_status != REJECT
- registration_status != REJECT
- scam_risk == LOW

notify_user=true only if is_potential_match_for_budget=true.
Otherwise notify_user=false.

Return ONLY valid JSON with exactly these keys:
category, monthly_rent_eur, currency, rent_includes_utilities,
is_individual_landlord_or_tenant, location_text, summary,
is_potential_match_for_budget, raw_detected_price_text, reasoning,
start_date_status, duration_status, budget_status, male_allowed_status,
location_status, language_status, age_status, occupation_status,
tenant_fit_status, tenant_fit_reasoning, registration_status, scam_risk, notify_user,
contact_type, contact_info, suggested_contact_message.

Allowed values:
category = OFFER_INDIVIDUAL | OFFER_AGENCY_OR_WEBSITE | LOOKING_FOR_HOUSING | OTHER_OR_SPAM | SCAM
status fields = OK | REJECT | UNKNOWN
scam_risk = LOW | MEDIUM | HIGH
contact_type = PHONE | WHATSAPP | EMAIL | INSTAGRAM | FACEBOOK_DM | NONE | OTHER

For Kamernet, use contact_type="OTHER" and contact_info="Kamernet contact form" unless another direct contact method is shown.
If notify_user=false, suggested_contact_message must be an empty string.
summary: short English summary.
reasoning and tenant_fit_reasoning: max 2 short sentences each.
No markdown.
""".strip()


def build_kamernet_user_prompt(post: Dict[str, Any]) -> str:
    listing = {
        "title": post.get("title", ""),
        "listing_id": post.get("listing_id", ""),
        "url": post.get("permalink", ""),
        "contact_link": post.get("contact_link", ""),
        "location_text": post.get("location_text", ""),
        "property_type": post.get("property_type", ""),
        "monthly_rent_eur": post.get("monthly_rent_eur"),
        "rent_includes_utilities": post.get("rent_includes_utilities"),
        "availability_text": post.get("availability_text", ""),
        "overview": post.get("overview", {}),
        "rental_costs": post.get("rental_costs", {}),
        "details": post.get("details", []),
        "ideal_tenant": post.get("ideal_tenant", {}),
        "landlord": post.get("landlord", {}),
        "about_text": post.get("about_text", ""),
    }

    return f"""
Analyze this scraped Kamernet listing. Use the structured fields first, then the text if needed.

Structured listing:
{json.dumps(listing, ensure_ascii=False, indent=2)}

Full scraped text:
{post.get("text", "") or ""}
""".strip()


def default_failed_analysis(reason: str) -> Dict[str, Any]:
    return {
        "category": "OTHER_OR_SPAM",
        "monthly_rent_eur": None,
        "currency": None,
        "rent_includes_utilities": None,
        "is_individual_landlord_or_tenant": None,
        "location_text": "",
        "summary": "",
        "is_potential_match_for_budget": False,
        "raw_detected_price_text": "",
        "reasoning": reason,
        "start_date_status": "UNKNOWN",
        "duration_status": "UNKNOWN",
        "budget_status": "UNKNOWN",
        "male_allowed_status": "UNKNOWN",
        "location_status": "UNKNOWN",
        "language_status": "UNKNOWN",
        "registration_status": "OK",
        "scam_risk": "MEDIUM",
        "notify_user": False,
        "contact_type": "NONE",
        "contact_info": "No external contact listed; use Facebook DM if possible",
        "suggested_contact_message": "",
    }


def default_failed_kamernet_analysis(reason: str) -> Dict[str, Any]:
    analysis = default_failed_analysis(reason)
    analysis.update(
        {
            "age_status": "UNKNOWN",
            "occupation_status": "UNKNOWN",
            "tenant_fit_status": "UNKNOWN",
            "tenant_fit_reasoning": reason,
            "contact_type": "OTHER",
            "contact_info": "Kamernet contact form",
        }
    )
    return analysis


def ideal_tenant_value(post: Dict[str, Any], label: str) -> str:
    ideal = post.get("ideal_tenant") or {}
    for key, value in ideal.items():
        if str(key).strip().casefold() == label.casefold():
            return str(value).strip()
    return ""


def status_from_age_text(age_text: str) -> str:
    lowered = (age_text or "").lower()
    if not lowered:
        return "UNKNOWN"
    if any(term in lowered for term in ["not important", "everyone welcome", "no preference"]):
        return "OK"

    numbers = [int(value) for value in re.findall(r"\d+", lowered)]
    if len(numbers) >= 2:
        low, high = min(numbers[0], numbers[1]), max(numbers[0], numbers[1])
        return "OK" if low <= USER_AGE <= high else "REJECT"

    return "UNKNOWN"


def status_from_gender_text(gender_text: str) -> str:
    lowered = (gender_text or "").lower()
    if not lowered:
        return "UNKNOWN"
    if any(term in lowered for term in ["not important", "everyone", "mixed", "no preference"]):
        return "OK"

    configured = USER_GENDER.casefold()
    gender_terms = {
        "male": (r"\b(male|man|men|boy|boys)\b", r"\b(female|woman|women|girl|girls)\b"),
        "man": (r"\b(male|man|men|boy|boys)\b", r"\b(female|woman|women|girl|girls)\b"),
        "female": (r"\b(female|woman|women|girl|girls)\b", r"\b(male|man|men|boy|boys)\b"),
        "woman": (r"\b(female|woman|women|girl|girls)\b", r"\b(male|man|men|boy|boys)\b"),
    }
    accepted_pattern, conflicting_pattern = gender_terms.get(configured, (None, None))
    if accepted_pattern and re.search(accepted_pattern, lowered):
        return "OK"
    if conflicting_pattern and re.search(conflicting_pattern, lowered):
        return "REJECT"
    return "UNKNOWN"


def status_from_language_text(language_text: str) -> str:
    lowered = (language_text or "").lower()
    if not lowered:
        return "UNKNOWN"
    if any(term in lowered for term in ["everyone welcome", "not important", "no preference"]):
        return "OK"
    language_aliases = {
        "english": ["english", "engels"],
        "dutch": ["dutch", "nederlands", "nederlandse"],
        "spanish": ["spanish", "spaans", "español"],
    }
    accepted_terms = []
    for language in USER_LANGUAGES:
        accepted_terms.extend(language_aliases.get(language.casefold(), [language.casefold()]))
    if any(term in lowered for term in accepted_terms):
        return "OK"
    return "UNKNOWN"


def status_from_occupation_text(occupation_text: str) -> str:
    lowered = (occupation_text or "").lower()
    if not lowered:
        return "UNKNOWN"
    if any(term in lowered for term in ["not important", "everyone", "no preference"]):
        return "OK"
    occupation = USER_OCCUPATION.casefold()
    if occupation and occupation in lowered:
        return "OK"
    return "UNKNOWN"


def status_from_tenant_count_text(tenant_count_text: str) -> str:
    lowered = (tenant_count_text or "").lower()
    if not lowered:
        return "UNKNOWN"
    if any(term in lowered for term in ["not important", "everyone", "no preference"]):
        return "OK"

    numbers = [int(value) for value in re.findall(r"\d+", lowered)]
    if numbers:
        return "OK" if USER_TENANT_COUNT in numbers else "REJECT"
    return "UNKNOWN"


def merge_status(analysis: Dict[str, Any], field: str, local_status: str) -> None:
    current = str(analysis.get(field, "") or "").upper()
    if local_status == "REJECT":
        analysis[field] = "REJECT"
    elif local_status == "OK" and current in {"", "UNKNOWN"}:
        analysis[field] = "OK"
    elif not current:
        analysis[field] = local_status


REGISTRATION_NEGATIVE_PATTERNS = [
    r"\bno\s+(?:municipal\s+)?registration\b(?!\s+fee)",
    r"\bregistration\s+(?:is\s+)?not\s+(?:possible|allowed|available)\b",
    r"\bcannot\s+(?:be\s+)?register(?:ed)?\b",
    r"\bcan't\s+(?:be\s+)?register(?:ed)?\b",
    r"\bwithout\s+registration\b(?!\s+fee)",
    r"\bno\s+brp\b",
    r"\bgeen\s+inschrijving\b",
    r"\binschrijven\s+niet\s+mogelijk\b",
    r"\bgeen\s+registratie\b",
]

REGISTRATION_POSITIVE_PATTERNS = [
    r"\bregistration\s+(?:is\s+)?(?:possible|allowed|available)\b",
    r"\bmunicipal\s+registration\b",
    r"\bregistration\s+possible\b",
    r"\bbrp\s+(?:is\s+)?possible\b",
    r"\binschrijving\s+mogelijk\b",
    r"\binschrijven\s+mogelijk\b",
]


def status_from_registration_text(text: str) -> str:
    lowered = (text or "").lower()
    if any(re.search(pattern, lowered) for pattern in REGISTRATION_NEGATIVE_PATTERNS):
        return "REJECT"
    return "OK"


def registration_is_explicitly_confirmed(text: str) -> bool:
    lowered = (text or "").lower()
    return any(re.search(pattern, lowered) for pattern in REGISTRATION_POSITIVE_PATTERNS)


def infer_property_type(text: str) -> str:
    lowered = (text or "").lower()
    for property_type in ("studio", "apartment", "room", "house"):
        if re.search(rf"\b{property_type}\b", lowered):
            return property_type
    return "place"


def listing_interest_sentence(post: Dict[str, Any], spanish: bool = False) -> str:
    text = post.get("text", "") or ""
    property_type = post.get("property_type") or infer_property_type(text)
    location = (post.get("location_text") or "").strip()
    if spanish:
        translated_type = {
            "room": "habitación",
            "studio": "estudio",
            "apartment": "piso",
            "house": "casa",
            "place": "anuncio",
        }.get(property_type, "anuncio")
        if location and property_type != "place":
            return f"Me interesa la {translated_type} en {location}."
        if location:
            return f"Me interesa tu anuncio en {location}."
        if property_type != "place":
            return f"Me interesa la {translated_type}."
        return "Me interesa tu anuncio."
    if location:
        return f"I'm interested in the {property_type} in {location}."
    if property_type != "place":
        return f"I'm interested in the {property_type}."
    return "I'm interested in your housing post."


GENERIC_AUTHOR_NAMES = {
    "admin",
    "anonymous",
    "facebook",
    "landlord",
    "moderator",
    "owner",
    "unknown",
    "user",
}


def advertiser_first_name(post: Dict[str, Any]) -> str:
    raw_name = " ".join(str(post.get("author_name") or "").split()).strip()
    if not raw_name:
        return ""

    first_token = raw_name.split(" ", 1)[0]
    first_name = "".join(
        character
        for character in first_token
        if character.isalpha() or character in {"'", "’", "-"}
    ).strip("-'’")
    if (
        not first_name
        or len(first_name) > 30
        or first_name.casefold() in GENERIC_AUTHOR_NAMES
    ):
        return ""
    return first_name


def ensure_advertiser_greeting(
    message: str,
    post: Dict[str, Any],
    spanish: bool,
) -> str:
    first_name = advertiser_first_name(post)
    if not first_name or re.search(rf"\b{re.escape(first_name)}\b", message, re.IGNORECASE):
        return message

    greeting = f"Hola {first_name}!" if spanish else f"Hi {first_name}!"
    generic_greeting = re.compile(
        r"^\s*(?:hi|hello|hey|hola|buenas|good\s+(?:morning|afternoon|evening))"
        r"(?:\s+there)?\s*[!,.:-]*\s*",
        re.IGNORECASE,
    )
    if generic_greeting.match(message):
        return generic_greeting.sub(f"{greeting} ", message, count=1).strip()
    return f"{greeting} {message}".strip()


def post_prefers_spanish(post: Dict[str, Any]) -> bool:
    text = post.get("text", "") or ""
    speaks_spanish = any(language.casefold() == "spanish" for language in USER_LANGUAGES)
    return speaks_spanish and bool(
        re.search(
            r"\b(hola|habitación|piso|alquiler|españa|español|gracias|buenas)\b",
            text,
            re.IGNORECASE,
        )
    )


def finalize_contact_message(
    analysis: Dict[str, Any],
    post: Dict[str, Any],
    fallback_builder,
) -> None:
    if not analysis.get("notify_user"):
        analysis["suggested_contact_message"] = ""
        return

    message = (analysis.get("suggested_contact_message") or "").strip()
    message_post = dict(post)
    if not message_post.get("location_text") and analysis.get("location_text"):
        message_post["location_text"] = analysis["location_text"]
    if not message:
        message = fallback_builder(message_post)

    spanish = post_prefers_spanish(message_post)
    message = ensure_advertiser_greeting(message, message_post, spanish)
    viewing_request = VIEWING_REQUEST_ES if spanish else VIEWING_REQUEST_EN
    if (
        viewing_request
        and not re.search(
            r"\b(viewing|visit|video\s*call|videocall|visita|videollamada)\b",
            message,
            re.IGNORECASE,
        )
    ):
        if message and message[-1] not in ".!?":
            message += "."
        message += f" {viewing_request}"

    text = post.get("text", "") or ""
    if (
        not registration_is_explicitly_confirmed(text)
        and not re.search(r"\b(registration|register|brp|inschrijving|inschrijven)\b", message, re.IGNORECASE)
    ):
        message = message.rstrip()
        if message and message[-1] not in ".!?":
            message += "."
        if spanish:
            message += " ¿También podrías confirmarme si es posible registrarse en la vivienda?"
        else:
            message += " Could you also confirm whether municipal registration is possible?"

    analysis["suggested_contact_message"] = message


def build_fallback_kamernet_contact_message(post: Dict[str, Any]) -> str:
    first_name = advertiser_first_name(post)
    greeting = f"Hi {first_name}!" if first_name else "Hi!"
    introduction = CONTACT_INTRO_EN or f"My name is {USER_NAME}, and I am {USER_AGE} years old."
    return (
        f"{greeting} {listing_interest_sentence(post)} {introduction} {VIEWING_REQUEST_EN}"
    )


def ensure_kamernet_analysis_fields(analysis: Dict[str, Any], post: Dict[str, Any]) -> Dict[str, Any]:
    defaults = default_failed_kamernet_analysis("Missing field filled by local defaults.")
    for key, value in defaults.items():
        if key not in analysis:
            analysis[key] = value

    monthly_rent = post.get("monthly_rent_eur")
    if monthly_rent is not None:
        analysis["monthly_rent_eur"] = monthly_rent
        analysis["currency"] = "EUR"
        analysis["budget_status"] = "OK" if int(monthly_rent) <= KAMERNET_MAX_RENT_EUR else "REJECT"

    if post.get("rent_includes_utilities") is not None:
        analysis["rent_includes_utilities"] = bool(post.get("rent_includes_utilities"))

    if post.get("location_text") and not analysis.get("location_text"):
        analysis["location_text"] = post.get("location_text", "")

    age_status = status_from_age_text(ideal_tenant_value(post, "Age"))
    gender_status = status_from_gender_text(ideal_tenant_value(post, "Gender"))
    language_status = status_from_language_text(ideal_tenant_value(post, "Languages spoken"))
    occupation_status = status_from_occupation_text(ideal_tenant_value(post, "Occupation"))
    tenant_count_status = status_from_tenant_count_text(ideal_tenant_value(post, "Number of tenants"))
    duration_text = ideal_tenant_value(post, "Duration of stay")
    registration_status = status_from_registration_text(post.get("text", "") or "")

    merge_status(analysis, "age_status", age_status)
    merge_status(analysis, "male_allowed_status", gender_status)
    merge_status(analysis, "language_status", language_status)
    merge_status(analysis, "occupation_status", occupation_status)
    analysis["registration_status"] = registration_status
    if duration_text and duration_text.lower() in {"not important", "everyone welcome"}:
        merge_status(analysis, "duration_status", "OK")

    local_statuses = {
        "age": age_status,
        "gender": gender_status,
        "language": language_status,
        "occupation": occupation_status,
        "tenant_count": tenant_count_status,
    }
    rejected = [name for name, status in local_statuses.items() if status == "REJECT"]
    if rejected:
        analysis["tenant_fit_status"] = "REJECT"
        analysis["tenant_fit_reasoning"] = "Clear Kamernet ideal-tenant conflict: " + ", ".join(rejected) + "."
    elif any(status == "OK" for status in local_statuses.values()):
        analysis["tenant_fit_status"] = "OK"
        analysis["tenant_fit_reasoning"] = "Kamernet ideal-tenant fields do not show a conflict for the applicant."

    category = str(analysis.get("category", "")).upper()
    scam_risk = str(analysis.get("scam_risk", "")).upper()
    blocking_fields = [
        "budget_status",
        "start_date_status",
        "duration_status",
        "male_allowed_status",
        "location_status",
        "language_status",
        "age_status",
        "occupation_status",
        "tenant_fit_status",
        "registration_status",
    ]
    has_reject = any(str(analysis.get(field, "")).upper() == "REJECT" for field in blocking_fields)

    if category == "SCAM" or scam_risk in {"MEDIUM", "HIGH"} or has_reject:
        analysis["is_potential_match_for_budget"] = False
        analysis["notify_user"] = False

    contact_link = post.get("contact_link") or ""
    if contact_link:
        analysis["contact_type"] = "OTHER"
        analysis["contact_info"] = f"Kamernet contact form: {contact_link}"
    elif not analysis.get("contact_info") or str(analysis.get("contact_type", "")).upper() == "NONE":
        analysis["contact_type"] = "OTHER"
        analysis["contact_info"] = "Kamernet contact form"

    finalize_contact_message(analysis, post, build_fallback_kamernet_contact_message)

    return analysis


def extract_contact_info_from_text(text: str) -> Dict[str, str]:
    """
    Lightweight fallback contact extraction.
    The AI also extracts contact info, but this helps if the model misses an obvious phone/email.
    """
    if not text:
        return {
            "contact_type": "NONE",
            "contact_info": "No external contact listed; use Facebook DM if possible",
        }

    # Email
    email_match = re.search(
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
        text,
    )
    if email_match:
        return {
            "contact_type": "EMAIL",
            "contact_info": email_match.group(0),
        }

    # Instagram handle
    insta_match = re.search(r"(?:instagram|insta|ig)\s*[:\-]?\s*@?([A-Za-z0-9._]{2,30})", text, re.IGNORECASE)
    if insta_match:
        return {
            "contact_type": "INSTAGRAM",
            "contact_info": "@" + insta_match.group(1).lstrip("@"),
        }

    # Phone / WhatsApp.
    # Handles examples such as +31687261379, +31 6 12345678, 06 12345678, +34 622 057 623.
    phone_match = re.search(
        r"(?:(?:whatsapp|wa|phone|tel|mobile|contact)\s*[:\-]?\s*)?"
        r"(\+?\d[\d\s().-]{7,}\d)",
        text,
        re.IGNORECASE,
    )
    if phone_match:
        raw_phone = phone_match.group(1).strip()
        clean_phone = re.sub(r"[^\d+]", "", raw_phone)

        # Avoid extracting prices/deposits as phone numbers.
        digits = re.sub(r"\D", "", clean_phone)
        if len(digits) >= 8:
            contact_type = "WHATSAPP" if re.search(r"whatsapp|wa", text, re.IGNORECASE) else "PHONE"
            return {
                "contact_type": contact_type,
                "contact_info": clean_phone,
            }

    # Facebook DM language
    if re.search(r"\b(dm|pm|pn|private message|direct message|message me|send me a message)\b", text, re.IGNORECASE):
        return {
            "contact_type": "FACEBOOK_DM",
            "contact_info": "Facebook DM",
        }

    return {
        "contact_type": "NONE",
        "contact_info": "No external contact listed; use Facebook DM if possible",
    }


def extract_rent_amounts(text: str) -> list[int]:
    amounts: list[int] = []
    if not text:
        return amounts

    for match in re.finditer(
        "(?:\\u20ac|eur|euro)\\s*(\\d{3,4})|(\\d{3,4})\\s*(?:\\u20ac|eur|euros?)",
        text,
        re.IGNORECASE,
    ):
        raw = match.group(1) or match.group(2)
        try:
            amounts.append(int(raw))
        except ValueError:
            pass

    word_amounts = {
        "five hundred": 500,
        "six hundred": 600,
        "seven hundred": 700,
        "eight hundred": 800,
        "nine hundred": 900,
        "one thousand": 1000,
    }
    lowered = text.lower()
    for phrase, amount in word_amounts.items():
        if re.search(rf"\b{re.escape(phrase)}\s+euros?\b", lowered):
            amounts.append(amount)

    return amounts


def has_ambiguous_utility_price(text: str) -> bool:
    lowered = text.lower()
    utility_words = r"(?:utilities|utility|heating|electricity|internet|water|gas|service costs?)"
    amount = r"(?:\u20ac\s*)?\d{2,4}(?:\s*(?:eur|euro|euros))?"
    patterns = [
        rf"\b{amount}\s+(?:only\s+)?for\s+{utility_words}\b",
        rf"\b{utility_words}\s+(?:are|is|cost|costs|contribution)?\s*{amount}\b",
        rf"\b(?:included|additional|extra)\s+(?:costs?\s+of\s+)?{amount}.{0,35}\b{utility_words}\b",
    ]
    return any(re.search(pattern, lowered) for pattern in patterns)


def extract_email_domain(text: str) -> str:
    match = re.search(
        r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b",
        text or "",
    )
    return match.group(1).lower() if match else ""


def suspicious_email_domain(domain: str) -> bool:
    if not domain:
        return False

    trusted_domains = {
        "gmail.com",
        "googlemail.com",
        "outlook.com",
        "hotmail.com",
        "live.com",
        "yahoo.com",
        "icloud.com",
        "proton.me",
        "protonmail.com",
    }
    if domain in trusted_domains:
        return False

    name = domain.rsplit(".", 1)[0]
    return bool(
        re.fullmatch(r"(?:e?mail|inbox|message)[a-z0-9-]{1,10}", name)
        or re.search(r"(?:email|mail){2,}", name)
    )


def has_ambiguous_multi_bedroom_price(text: str) -> bool:
    lowered = text.lower()
    multi_bedroom = bool(
        re.search(
            r"\b(?:[2-9]|two|three|four|five|six|seven|eight|nine)[-\s]?bed(?:room)?s?\b",
            lowered,
        )
    )
    shared_dwelling = bool(re.search(r"\b(flatshare|house\s*share|shared apartment)\b", lowered))
    explicitly_per_room = bool(
        re.search(r"\b(?:per|for each)\s+(?:room|bedroom|tenant|person)\b", lowered)
        or re.search(r"\broom\s+rent\b", lowered)
    )
    return (multi_bedroom or shared_dwelling) and bool(extract_rent_amounts(text)) and not explicitly_per_room


def local_scam_reasons(text: str, post: Dict[str, Any] | None = None) -> list[str]:
    """
    Conservative local guardrail for the scam pattern that triggered noisy alerts.
    The model still classifies posts, but these high-signal combinations should never notify.
    """
    if not text:
        return []

    lowered = text.lower()
    rents = extract_rent_amounts(text)
    low_rent = any(amount <= MAX_RENT_EUR for amount in rents)
    very_low_rent = any(amount <= 350 for amount in rents)
    extremely_low_rent = any(amount <= 250 for amount in rents)
    has_phone = bool(re.search(r"\+?\d[\d\s().-]{7,}\d", text))
    has_whatsapp = bool(re.search(r"\bwhats\s*app\b|\bwhatsapp\b|\bwa\b", lowered))
    has_external_whatsapp = has_phone and has_whatsapp
    mentions_room_offer = bool(
        re.search(r"\b(room|bedroom|kamer|habitaci[oó]n)\b", lowered)
    )
    explicitly_entire_dwelling = bool(
        re.search(
            r"\b(?:entire|whole|private)\s+(?:studio|apartment|flat|house|woning|appartement)\b",
            lowered,
        )
    )
    self_contained = bool(
        re.search(r"\bstudio\b", lowered)
        or explicitly_entire_dwelling
        or (
            re.search(r"\b(apartment|flat|house|woning|appartement)\b", lowered)
            and not mentions_room_offer
        )
    )
    furnished = bool(re.search(r"\b(furnished|gemeubileerd)\b", lowered))
    multi_occupant = bool(
        re.search(
            r"\b(?:for|suitable for)\s+(?:two|2)\s+(?:adults?|people|persons?|tenants?)\b"
            r"|\b(?:couple|couples)\b",
            lowered,
        )
    )
    sparse_post = len(re.findall(r"\b\w+\b", text)) < 45
    ambiguous_utility_price = has_ambiguous_utility_price(text)
    ambiguous_multi_bedroom_price = has_ambiguous_multi_bedroom_price(text)
    email_domain = extract_email_domain(text)
    has_external_email = bool(email_domain)
    unusual_email = suspicious_email_domain(email_domain)
    asks_for_ad_screenshot = bool(
        re.search(
            r"\b(?:send|attach|include).{0,45}\b(?:screen\s*shot|screenshot|photo|picture)\b"
            r".{0,25}\b(?:ad|advert|advertisement|listing|post)\b",
            lowered,
        )
    )
    pictures_withheld = bool(
        has_external_email
        and re.search(
            r"\b(?:for|to receive|get|including).{0,35}\b(?:pictures?|photos?|images?)\b"
            r".{0,70}\b(?:email|e-mail|inquiry|contact)\b"
            r"|\b(?:email|e-mail|inquiry|contact).{0,70}\b(?:pictures?|photos?|images?)\b",
            lowered,
        )
    )
    luxury_terms = [
        "spacious",
        "modern",
        "fully furnished",
        "heart of",
        "private bathroom",
        "designer furnishings",
        "stylish",
        "terrace access",
        "prime location",
        "unique opportunity",
        "high-quality",
        "kitchen island",
    ]
    luxury_term_count = sum(1 for term in luxury_terms if term in lowered)
    generic_luxury_copy = luxury_term_count >= 4
    missing_identity = bool(
        post is not None
        and not (post.get("author_name") or "").strip()
        and not (post.get("permalink") or "").strip()
    )

    score = 0
    reasons: list[str] = []

    def add(weight: int, reason: str) -> None:
        nonlocal score
        score += weight
        reasons.append(reason)

    if has_external_whatsapp:
        add(2, "WhatsApp phone is the primary contact")

    if re.search(r"\b(owner|landlord)\b.{0,80}\bwhats\s*app\b|\bwhats\s*app\b.{0,80}\b(owner|landlord)\b", lowered):
        add(3, "post redirects to an owner/landlord on WhatsApp")

    if low_rent and re.search(r"\b(rent per room|rent per bedroom|per room|per bedroom)\b", lowered):
        add(2, "cheap per-room/per-bedroom pricing")

    if low_rent and re.search(r"\b(fully furnished|furnished apartment|2 bedrooms|two bedrooms|2 bathrooms|two bathrooms)\b", lowered):
        add(2, "cheap furnished multi-room apartment claim")

    utility_terms = ["water", "gas", "heating", "electricity", "wi-fi", "wifi", "parking"]
    utility_count = sum(1 for term in utility_terms if term in lowered)
    utilities_included = bool(
        re.search(r"\b(?:utilities|heating|electricity|internet).{0,45}\bincluded\b", lowered)
        or re.search(r"\bincluding\s+(?:utilities|heating|electricity|internet)\b", lowered)
        or re.search(r"\bincl(?:uded)?\.?\s+(?:utilities|heating|electricity|internet)\b", lowered)
        or utility_count >= 3
    )
    if low_rent and ("all utilities included" in lowered or utility_count >= 4):
        add(2, "too many utilities/amenities included for the price")

    if self_contained and very_low_rent:
        add(4, "implausibly low price for a self-contained dwelling")
    if self_contained and very_low_rent and furnished:
        add(1, "very cheap dwelling is also furnished")
    if self_contained and very_low_rent and utilities_included:
        add(2, "very cheap dwelling appears to include major utilities")
    if self_contained and very_low_rent and multi_occupant:
        add(2, "very cheap dwelling is advertised for multiple adults")
    if self_contained and extremely_low_rent and sparse_post:
        add(2, "extreme price is paired with very little verifiable detail")
    if ambiguous_utility_price:
        add(2, "stated amount may describe utility costs rather than monthly rent")
    if ambiguous_multi_bedroom_price:
        add(3, "multi-bedroom or flatshare price is not clearly stated per room")
    if unusual_email:
        add(2, "external email uses an unusual mail-like domain")
    if asks_for_ad_screenshot:
        add(3, "advertiser asks applicants to send a screenshot of the advertisement")
    if pictures_withheld:
        add(2, "pictures are withheld until external email contact")
    if generic_luxury_copy:
        add(2, "generic luxury marketing copy lacks normal housemate context")
    if missing_identity:
        add(2, "scraped post has neither an identifiable author nor a permalink")

    if re.search(r"\bdeposit\b.{0,40}\b(two|2)\s+months", lowered):
        add(1, "two-month deposit in generic ad")

    amenity_count = sum(
        1
        for term in ["registration possible", "pets allowed", "accept pets", "washing machine", "dryer", "parking"]
        if term in lowered
    )
    if low_rent and amenity_count >= 3:
        add(2, "generic checklist of premium amenities")

    if re.search(r"\b(padded and furnished interior|private wells?|including additional costs)\b", lowered):
        add(3, "copy-paste scam phrasing")

    if low_rent and has_external_whatsapp and re.search(r"\b\d{4}\s?[a-z]{2}\b", lowered):
        add(2, "exact postcode plus low rent and WhatsApp")

    if re.search(r"\bavailable for rental\b", lowered) and has_external_whatsapp:
        add(1, "generic availability wording")

    high_confidence_price_anomaly = self_contained and very_low_rent
    external_contact_pattern = has_external_email and (
        unusual_email
        or asks_for_ad_screenshot
        or pictures_withheld
        or ambiguous_multi_bedroom_price
    )
    if score >= 5 and (
        has_external_whatsapp
        or high_confidence_price_anomaly
        or external_contact_pattern
        or (missing_identity and score >= 7)
    ):
        return reasons
    return []


def ensure_analysis_fields(analysis: Dict[str, Any], post: Dict[str, Any]) -> Dict[str, Any]:
    """
    Ensures old/fallback/malformed model outputs always contain the fields used later.
    Also fills contact info if the AI did not provide it.
    """
    defaults = default_failed_analysis("Missing field filled by local defaults.")

    for key, value in defaults.items():
        if key not in analysis:
            analysis[key] = value

    text = post.get("text", "") or ""
    detected_contact = extract_contact_info_from_text(text)
    scam_reasons = local_scam_reasons(text, post)
    registration_status = status_from_registration_text(text)

    analysis["registration_status"] = registration_status

    if has_ambiguous_utility_price(text) or has_ambiguous_multi_bedroom_price(text):
        analysis["monthly_rent_eur"] = None
        analysis["budget_status"] = "UNKNOWN"

    if scam_reasons:
        analysis["category"] = "SCAM"
        analysis["scam_risk"] = "HIGH"
        analysis["is_potential_match_for_budget"] = False
        analysis["notify_user"] = False
        analysis["reasoning"] = "Probable scam: " + "; ".join(scam_reasons[:3]) + "."

    category = str(analysis.get("category", "")).upper()
    scam_risk = str(analysis.get("scam_risk", "")).upper()
    registration_rejected = str(analysis.get("registration_status", "")).upper() == "REJECT"
    if category == "SCAM" or scam_risk in {"MEDIUM", "HIGH"} or registration_rejected:
        analysis["is_potential_match_for_budget"] = False
        analysis["notify_user"] = False

    contact_info = (analysis.get("contact_info") or "").strip()
    contact_type = (analysis.get("contact_type") or "").strip()

    if (
        not contact_info
        or contact_type in {"", "NONE"}
        or contact_info.lower() in {"none", "null", "no contact", "not mentioned"}
    ):
        analysis["contact_type"] = detected_contact["contact_type"]
        analysis["contact_info"] = detected_contact["contact_info"]

    finalize_contact_message(analysis, post, build_fallback_contact_message)

    return analysis


def truncate_for_notification(text: str, max_chars: int = 1800) -> str:
    text = clean_notification_text(text)
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars].rsplit(" ", 1)[0].rstrip()
    return f"{truncated}..."


def clean_notification_text(text: str) -> str:
    return " ".join((text or "").split())


def build_fallback_contact_message(post: Dict[str, Any]) -> str:
    first_name = advertiser_first_name(post)
    if post_prefers_spanish(post):
        greeting = f"Hola {first_name}!" if first_name else "Hola!"
        introduction = CONTACT_INTRO_ES or f"Me llamo {USER_NAME} y tengo {USER_AGE} años."
        return (
            f"{greeting} {listing_interest_sentence(post, spanish=True)} "
            f"{introduction} {VIEWING_REQUEST_ES}"
        )

    greeting = f"Hi {first_name}!" if first_name else "Hi!"
    introduction = CONTACT_INTRO_EN or f"My name is {USER_NAME}, and I am {USER_AGE} years old."
    return (
        f"{greeting} {listing_interest_sentence(post)} {introduction} {VIEWING_REQUEST_EN}"
    )


def classify_post(
    client: OpenAI,
    post: Dict[str, Any],
    system_prompt: str,
    user_prompt: str | None = None,
    ensure_func=ensure_analysis_fields,
) -> Dict[str, Any]:
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt or build_user_prompt(post)},
    ]

    response = client.chat.completions.create(
        model=OPENAI_MODEL,
        messages=messages,
        temperature=0,
        response_format={"type": "json_object"},
    )

    content = response.choices[0].message.content

    try:
        analysis = json.loads(content)
        return ensure_func(analysis, post)
    except Exception:
        failed = default_failed_kamernet_analysis if post.get("source") == "kamernet" else default_failed_analysis
        return ensure_func(failed(f"Failed to parse JSON: {content[:200]}"), post)


# ========= TELEGRAM =========
def is_openai_credit_error(error: Exception) -> bool:
    values = [
        str(error),
        repr(error),
        str(getattr(error, "code", "")),
        str(getattr(error, "type", "")),
        str(getattr(error, "body", "")),
    ]
    response = getattr(error, "response", None)
    if response is not None:
        values.extend(
            [
                str(getattr(response, "text", "")),
                str(getattr(response, "status_code", "")),
            ]
        )

    message = " ".join(values).lower()
    credit_markers = [
        "insufficient_quota",
        "billing_hard_limit_reached",
        "billing hard limit",
        "exceeded your current quota",
        "check your plan and billing details",
        "credit balance",
        "out of credits",
        "no credits remaining",
        "quota exceeded",
    ]
    return any(marker in message for marker in credit_markers)


def send_telegram_operational_alert(title: str, body: str) -> bool:
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        safe_print("[WARN] Telegram env vars missing -> cannot send operational alert.")
        return False

    message = f"<b>{html.escape(title)}</b>\n\n{html.escape(body)}"

    async def _send():
        bot = telegram.Bot(token)
        await bot.send_message(
            chat_id=chat_id,
            text=message,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    try:
        asyncio.run(_send())
        safe_print("[INFO] Telegram operational alert sent.")
        return True
    except RuntimeError:
        try:
            loop = asyncio.get_event_loop()
            loop.create_task(_send())
            return True
        except Exception as e:
            safe_print(f"[ERROR] Failed to schedule Telegram operational alert: {e}")
            return False
    except Exception as e:
        safe_print(f"[ERROR] Failed to send Telegram operational alert: {e}")
        return False


def notify_openai_credit_exhausted(error: Exception, source_label: str) -> bool:
    global OPENAI_CREDIT_EXHAUSTED, OPENAI_CREDIT_ALERT_SENT

    if not is_openai_credit_error(error):
        return False

    OPENAI_CREDIT_EXHAUSTED = True
    if OPENAI_CREDIT_ALERT_SENT:
        return True

    OPENAI_CREDIT_ALERT_SENT = True
    send_telegram_operational_alert(
        "Housing scraper: OpenAI credits exhausted",
        (
            f"OpenAI could not analyze the {source_label} listings because the API quota "
            "or credit balance is exhausted. Add credits and run the housing bot again. "
            "Remaining posts in this run will not be sent as matches."
        ),
    )
    return True


def send_telegram_notification(post: Dict[str, Any]):
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        safe_print("[WARN] Telegram env vars missing -> skipping notification.")
        return

    analysis = post.get("analysis", {})
    text = truncate_for_notification(post.get("text") or "")
    summary = analysis.get("summary", "")
    link = post.get("permalink", "")

    contact_type = analysis.get("contact_type", "NONE")
    contact_info = analysis.get("contact_info", "No external contact listed; use Facebook DM if possible")
    suggested_message = analysis.get("suggested_contact_message", "")
    source_label = post.get("platform") or str(post.get("source", "Facebook")).title()
    group_label = "Source" if post.get("source") == "kamernet" else "Group"

    # Escape dynamic content for Telegram HTML parse mode.
    source_html = html.escape(str(source_label))
    group_label_html = html.escape(group_label)
    group_html = html.escape(post.get("group_name", "") or "")
    author_html = html.escape(post.get("author_name", "") or "")
    summary_html = html.escape(summary or "")
    link_html = html.escape(link or "", quote=True)
    text_html = html.escape(text or "")

    budget_html = html.escape(str(analysis.get("budget_status", "")))
    start_html = html.escape(str(analysis.get("start_date_status", "")))
    duration_html = html.escape(str(analysis.get("duration_status", "")))
    location_html = html.escape(str(analysis.get("location_status", "")))
    language_html = html.escape(str(analysis.get("language_status", "")))
    registration_html = html.escape(str(analysis.get("registration_status", "")))
    scam_html = html.escape(str(analysis.get("scam_risk", "")))
    age_html = html.escape(str(analysis.get("age_status", "")))
    occupation_html = html.escape(str(analysis.get("occupation_status", "")))
    tenant_fit_html = html.escape(str(analysis.get("tenant_fit_status", "")))

    contact_type_html = html.escape(str(contact_type))
    contact_info_html = html.escape(str(contact_info))
    suggested_message_html = html.escape(str(suggested_message))
    link_line = (
        f'<b>Link:</b> <a href="{link_html}">Open post</a>\n{link_html}'
        if link
        else "<b>Link:</b> Not found"
    )
    extra_status_lines = ""
    if age_html:
        extra_status_lines += f"<b>Age:</b> {age_html}\n"
    if occupation_html:
        extra_status_lines += f"<b>Occupation:</b> {occupation_html}\n"
    if tenant_fit_html:
        extra_status_lines += f"<b>Tenant fit:</b> {tenant_fit_html}\n"

    message = (
        f"<b>{source_html} strong match</b>\n\n"
        f"<b>{group_label_html}:</b> {group_html}\n"
        f"<b>Author:</b> {author_html}\n\n"
        f"<b>Summary:</b> {summary_html}\n\n"
        f"<b>Budget:</b> {budget_html}\n"
        f"<b>Start date:</b> {start_html}\n"
        f"<b>Duration:</b> {duration_html}\n"
        f"<b>Location:</b> {location_html}\n"
        f"<b>Language:</b> {language_html}\n"
        f"<b>Registration:</b> {registration_html}\n"
        f"{extra_status_lines}"
        f"<b>Scam risk:</b> {scam_html}\n\n"
        f"<b>Contact type:</b> {contact_type_html}\n"
        f"<b>Contact:</b>\n"
        f"<pre>{contact_info_html}</pre>\n\n"
        f"<b>Suggested message:</b>\n"
        f"<pre>{suggested_message_html}</pre>\n\n"
        f"{link_line}\n\n"
        f"<b>Extract:</b>\n{text_html}"
    )

    async def _send():
        try:
            bot = telegram.Bot(token)
            await bot.send_message(
                chat_id=chat_id,
                text=message,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            safe_print("[INFO] Telegram notification sent.")
        except Exception as e:
            safe_print(f"[ERROR] Failed to send telegram notification: {e}")

    try:
        asyncio.run(_send())
    except RuntimeError:
        loop = asyncio.get_event_loop()
        loop.create_task(_send())


def format_eur(value: Any) -> str:
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return "Unknown"
    if amount.is_integer():
        return f"\u20ac{amount:,.0f}"
    return f"\u20ac{amount:,.2f}"


def direct_listing_is_within_budget(
    listing: Dict[str, Any],
    max_rent: float = DIRECT_LISTING_MAX_RENT_EUR,
) -> bool:
    try:
        return float(listing.get("monthly_rent_eur")) <= max_rent
    except (TypeError, ValueError):
        return False


def build_direct_listing_telegram_message(listing: Dict[str, Any]) -> str:
    source = str(listing.get("platform") or listing.get("source") or "Housing")
    title = str(listing.get("title") or "New housing offer")
    address = str(listing.get("address") or "")
    link = str(listing.get("permalink") or "")
    features = [str(value) for value in listing.get("features", []) if value]
    labels = [str(value) for value in listing.get("labels", []) if value]

    lines = [
        f"<b>New {html.escape(source)} offer</b>",
        "",
        f"<b>{html.escape(title)}</b>",
    ]
    if address and address.casefold() != title.casefold():
        lines.append(html.escape(address))

    lines.extend(
        [
            "",
            f"<b>Rent:</b> {html.escape(format_eur(listing.get('monthly_rent_eur')))} / month",
        ]
    )

    service_cost = listing.get("service_cost_eur")
    total_cost = listing.get("total_monthly_cost_eur")
    if service_cost is not None:
        lines.append(f"<b>Service costs:</b> {html.escape(format_eur(service_cost))} / month")
    if total_cost is not None and service_cost is not None:
        lines.append(f"<b>Estimated total:</b> {html.escape(format_eur(total_cost))} / month")

    if listing.get("area_text"):
        lines.append(f"<b>Area:</b> {html.escape(str(listing['area_text']))}")
    if listing.get("availability_text"):
        lines.append(f"<b>Available:</b> {html.escape(str(listing['availability_text']))}")
    if listing.get("booking_type"):
        lines.append(f"<b>Offer type:</b> {html.escape(str(listing['booking_type']))}")
    if labels:
        lines.append(f"<b>Labels:</b> {html.escape(', '.join(labels))}")
    if features:
        lines.append(f"<b>Details:</b> {html.escape(', '.join(features[:8]))}")
    if listing.get("signup_text"):
        lines.append(f"<b>Sign-up:</b> {html.escape(str(listing['signup_text']))}")

    if link:
        escaped_link = html.escape(link, quote=True)
        lines.extend(["", f'<a href="{escaped_link}">Open offer</a>', escaped_link])

    return "\n".join(lines)


def send_direct_listing_notification(listing: Dict[str, Any]) -> bool:
    token = os.getenv("TELEGRAM_TOKEN")
    chat_id = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        safe_print("[WARN] Telegram env vars missing -> skipping direct listing notification.")
        return False

    message = build_direct_listing_telegram_message(listing)

    async def _send():
        bot = telegram.Bot(token)
        await bot.send_message(
            chat_id=chat_id,
            text=message,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

    try:
        asyncio.run(_send())
        safe_print("[INFO] Direct listing Telegram notification sent.")
        return True
    except RuntimeError:
        try:
            loop = asyncio.get_event_loop()
            loop.create_task(_send())
            return True
        except Exception as error:
            safe_print(f"[ERROR] Failed to schedule direct listing notification: {error}")
            return False
    except Exception as error:
        safe_print(f"[ERROR] Failed to send direct listing notification: {error}")
        return False


# ========= PROCESSING =========
def process_price_limited_source(
    source_label: str,
    posts: list[Dict[str, Any]],
    output_matches: Path,
    max_rent: float = DIRECT_LISTING_MAX_RENT_EUR,
) -> list[Dict[str, Any]]:
    matches = [
        post for post in posts
        if direct_listing_is_within_budget(post, max_rent=max_rent)
    ]

    output_matches.write_text(
        json.dumps(matches, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    for post in matches:
        send_direct_listing_notification(post)

    safe_print(
        f"[INFO] Found {len(matches)} new {source_label} offers at or below "
        f"{format_eur(max_rent)} listed rent."
    )
    safe_print(f"[INFO] Saved {source_label} matches -> {output_matches}")
    return matches


def process_source_posts(
    client: OpenAI,
    source_label: str,
    posts: list[Dict[str, Any]],
    system_prompt: str,
    output_analyzed: Path,
    output_matches: Path,
    user_prompt_func,
    ensure_func,
    default_func,
) -> tuple[list[Dict[str, Any]], list[Dict[str, Any]]]:
    if not posts:
        safe_print(f"[INFO] No new {source_label} posts to process.")
        return [], []

    analyzed_posts = []
    matching_posts = []

    for idx, post in enumerate(posts, start=1):
        safe_print(f"[INFO] Analyzing {source_label} post {idx}/{len(posts)}...")

        if OPENAI_CREDIT_EXHAUSTED:
            analysis = default_func("OpenAI analysis skipped because API credits are exhausted.")
            analysis = ensure_func(analysis, post)
        else:
            try:
                analysis = classify_post(
                    client,
                    post,
                    system_prompt,
                    user_prompt=user_prompt_func(post),
                    ensure_func=ensure_func,
                )
            except Exception as e:
                safe_print(f"[ERROR] OpenAI call failed for {source_label} post {idx}: {e}")
                notify_openai_credit_exhausted(e, source_label)
                analysis = default_func(f"OpenAI error: {e}")
                analysis = ensure_func(analysis, post)

        post["analysis"] = analysis
        analyzed_posts.append(post)

        # Only notify strong matches.
        if analysis.get("is_potential_match_for_budget") and analysis.get("notify_user"):
            matching_posts.append(post)
            send_telegram_notification(post)

    output_analyzed.write_text(
        json.dumps(analyzed_posts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    output_matches.write_text(
        json.dumps(matching_posts, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    safe_print(f"[INFO] Saved {source_label} analyzed posts -> {output_analyzed}")
    safe_print(f"[INFO] Saved {source_label} matches -> {output_matches}")
    safe_print(f"[INFO] Found {len(matching_posts)} matching {source_label} offers.")
    return analyzed_posts, matching_posts


def process_posts():
    global OPENAI_CREDIT_EXHAUSTED, OPENAI_CREDIT_ALERT_SENT
    OPENAI_CREDIT_EXHAUSTED = False
    OPENAI_CREDIT_ALERT_SENT = False

    fb_posts = load_new_posts(INPUT_NEW)
    kamernet_posts = load_new_posts(KAMERNET_INPUT_NEW)
    vestide_posts = load_new_posts(VESTIDE_INPUT_NEW)

    if not fb_posts and not kamernet_posts and not vestide_posts:
        safe_print("[INFO] No new posts to process.")
        return

    process_price_limited_source(
        source_label="Vestide",
        posts=vestide_posts,
        output_matches=VESTIDE_OUTPUT_MATCHES,
    )

    if not fb_posts and not kamernet_posts:
        return

    validate_analyzer_setup()
    client = OpenAI()

    process_source_posts(
        client=client,
        source_label="Facebook",
        posts=fb_posts,
        system_prompt=build_system_prompt(MAX_RENT_EUR),
        output_analyzed=OUTPUT_ANALYZED,
        output_matches=OUTPUT_MATCHES,
        user_prompt_func=build_user_prompt,
        ensure_func=ensure_analysis_fields,
        default_func=default_failed_analysis,
    )

    process_source_posts(
        client=client,
        source_label="Kamernet",
        posts=kamernet_posts,
        system_prompt=build_kamernet_system_prompt(KAMERNET_MAX_RENT_EUR),
        output_analyzed=KAMERNET_OUTPUT_ANALYZED,
        output_matches=KAMERNET_OUTPUT_MATCHES,
        user_prompt_func=build_kamernet_user_prompt,
        ensure_func=ensure_kamernet_analysis_fields,
        default_func=default_failed_kamernet_analysis,
    )


def main():
    process_posts()


if __name__ == "__main__":
    main()
