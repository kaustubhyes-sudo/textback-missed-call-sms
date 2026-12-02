"""The message wording model.

Design rule: business identification and STOP opt-out instructions are locked and added
by the system, so no edit can remove them. Only the friendly middle of each message is editable.

  first text  =  "Hi, this is {business}."  +  <editable>  +  [contact line]
                 +  [Reply BOOK ...]  +  "Reply STOP to opt out."
                    ^ locked                                      ^ locked
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from .config import DEFAULT_TEMPLATES
from .util import render_template, sms_segments, template_fields
from .validate import check_booking_url

LOCKED_PREFIX = "Hi, this is {business}."
BOOK_PROMPT = "Reply BOOK for our booking link."
OPTOUT_SUFFIX = "Reply STOP to opt out."
MAX_FIELD_CHARS = 300
MAX_SEGMENTS = 2  # a first text longer than this is rejected, not just warned about
ALLOWED_FIELDS = frozenset({"business", "hours"})


@dataclass(frozen=True)
class WordingField:
    key: str
    label: str
    help: str
    default: str
    required: bool = True
    allow_booking_url: bool = False


FIELDS: tuple[WordingField, ...] = (
    WordingField(
        "missed_intro",
        "First text (open hours): opening line",
        "Sent right after a missed call during business hours. It follows \"Hi, this is "
        "[your business].\"",
        "Sorry we missed your call, we're out on a job.",
    ),
    WordingField(
        "missed_prompt",
        "First text (open hours): what to reply with",
        "Tell the customer exactly what to send back. Keep it about their call.",
        "Reply with your move date and from/to addresses for a quote, or reply CALL and "
        "we'll phone you back.",
    ),
    WordingField(
        "after_intro",
        "First text (after hours): opening line",
        "Used when the call came outside your business hours.",
        "You reached us after hours.",
    ),
    WordingField(
        "after_prompt",
        "First text (after hours): what to reply with",
        "Say what happens next.",
        "Reply with your move date and from/to addresses and we'll text you a quote when we open.",
    ),
    WordingField(
        "contact_line",
        "Contact details (optional)",
        "Only if the law or your lawyer says texts must carry them, for example a phone number. "
        "It goes into the first text, so it uses up space.",
        "",
        required=False,
    ),
    WordingField(
        "quote_reply",
        "Reply when they ask about price",
        "Sent when a customer replies with words like quote, price or how much.",
        DEFAULT_TEMPLATES["sms_quote"],
    ),
    WordingField(
        "call_reply",
        "Reply when they ask for a call",
        "Sent when a customer replies CALL. {hours} becomes your opening hours.",
        DEFAULT_TEMPLATES["sms_call_requested"],
    ),
    WordingField(
        "details_reply",
        "Reply when they send their details",
        "Sent when a customer replies with a date and addresses.",
        DEFAULT_TEMPLATES["sms_details_received"],
    ),
    WordingField(
        "default_reply",
        "Reply to anything else",
        "Sent once per customer for any other reply.",
        DEFAULT_TEMPLATES["sms_default"],
    ),
    WordingField(
        "book_reply",
        "Reply when they ask for the booking link",
        "Sent only when the customer replies BOOK. It must contain {booking_url}, which becomes "
        "your link from the Booking link box.",
        DEFAULT_TEMPLATES["sms_book"],
        allow_booking_url=True,
    ),
    WordingField(
        "voice_message",
        "What the caller hears on the phone",
        "A short spoken message before the call ends. Plain words, no web addresses.",
        DEFAULT_TEMPLATES["voice_missed"],
    ),
)
FIELD_KEYS = tuple(f.key for f in FIELDS)
_BY_KEY = {f.key: f for f in FIELDS}

# Promotional terms are blocked to keep messages strictly transactional.
_PROMO_RE = re.compile(
    r"(\d+\s*%\s*off|discount|\bsale\b|promo|coupon|limited[- ]time|special offer|"
    r"save\s+\$?\d|book now and save|act now|\bdeal of\b)",
    re.IGNORECASE,
)
_LINK_RE = re.compile(
    r"(https?://|www\.|\b[a-z0-9-]+\.(com|ca|net|org|io|co|app|me|ly|info|biz|us)\b)",
    re.IGNORECASE,
)


def default_wording() -> dict[str, str]:
    return {f.key: f.default for f in FIELDS}


def clean(fields: Mapping[str, object]) -> dict[str, str]:
    """Keep only known keys, as stripped single-spaced strings; fill gaps with defaults."""
    out = default_wording()
    for key in FIELD_KEYS:
        if key in fields and fields[key] is not None:
            out[key] = re.sub(r"[ \t]+", " ", str(fields[key])).strip()
    return out


def compose_templates(fields: Mapping[str, str], booking_enabled: bool) -> dict[str, str]:
    """Build the full template set the service uses from the editable fields."""
    book = f" {BOOK_PROMPT}" if booking_enabled else ""
    contact = f" {fields['contact_line']}" if fields.get("contact_line") else ""
    templates = {
        "missed_call": (
            f"{LOCKED_PREFIX} {fields['missed_intro']} {fields['missed_prompt']}"
            f"{contact}{book} {OPTOUT_SUFFIX}"
        ),
        "missed_call_after_hours": (
            f"{LOCKED_PREFIX} {fields['after_intro']} {fields['after_prompt']}"
            f"{contact}{book} {OPTOUT_SUFFIX}"
        ),
        "sms_quote": fields["quote_reply"],
        "sms_call_requested": fields["call_reply"],
        "sms_details_received": fields["details_reply"],
        "sms_default": fields["default_reply"],
        "sms_book": fields["book_reply"],
        "voice_missed": fields["voice_message"],
        # System texts: not editable, always carry the business name and opt-out words.
        "sms_optout": "You've been unsubscribed from {business} texts. Reply START to resubscribe.",
        "sms_optin": "You're resubscribed to {business} texts. Reply STOP to opt out.",
        "sms_help": (
            "{business}: reply with your move date and from/to addresses for a quote, "
            f"or CALL for a callback.{book} {OPTOUT_SUFFIX} Msg and data rates may apply."
        ),
    }
    return templates


@dataclass(frozen=True)
class Preview:
    key: str
    label: str
    text: str
    segments: int
    gsm: bool


PREVIEW_ITEMS = (
    ("missed_call", "First text, during business hours"),
    ("missed_call_after_hours", "First text, after hours"),
    ("sms_book", "Reply when the customer sends BOOK"),
    ("sms_quote", "Reply to a price question"),
    ("sms_call_requested", "Reply to CALL"),
    ("sms_details_received", "Reply to their details"),
    ("sms_default", "Reply to anything else"),
    ("sms_optout", "Confirmation after STOP"),
)


def render_previews(
    fields: Mapping[str, str],
    booking_enabled: bool,
    booking_url: str,
    business: str,
    hours_label: str,
) -> list[Preview]:
    templates = compose_templates(fields, booking_enabled)
    values = {
        "business": business or "Your Business",
        "hours": hours_label,
        "booking_url": booking_url or "https://example.com/book",
    }
    out: list[Preview] = []
    for key, label in PREVIEW_ITEMS:
        if key == "sms_book" and not booking_enabled:
            continue
        text = render_template(templates[key], values)
        segments, gsm = sms_segments(text)
        out.append(Preview(key, label, text, segments, gsm))
    return out


def validate_wording(
    fields: Mapping[str, str],
    booking_enabled: bool,
    booking_url: str,
    business: str,
    hours_label: str,
) -> tuple[list[str], list[str]]:
    """Return (problems, warnings). Any problem blocks publishing."""
    problems: list[str] = []
    warnings: list[str] = []
    for wf in FIELDS:
        text = fields.get(wf.key, "")
        if not text:
            if wf.required:
                problems.append(f"\"{wf.label}\" cannot be empty.")
            continue
        if len(text) > MAX_FIELD_CHARS:
            problems.append(f"\"{wf.label}\" is too long (limit {MAX_FIELD_CHARS} characters).")
        allowed = ALLOWED_FIELDS | ({"booking_url"} if wf.allow_booking_url else set())
        unknown = template_fields(text) - allowed
        if unknown:
            names = ", ".join("{" + n + "}" for n in sorted(unknown))
            problems.append(f"\"{wf.label}\" uses {names}, which is not available there.")
        if wf.allow_booking_url:
            if "{booking_url}" not in text:
                problems.append(f"\"{wf.label}\" must contain {{booking_url}}.")
            probe = text.replace("{booking_url}", "")
        else:
            probe = text
        if _LINK_RE.search(probe):
            problems.append(
                f"\"{wf.label}\" contains a web address. Links go in the Booking link box and are "
                "only sent after the customer replies BOOK."
            )
        if promo := _PROMO_RE.search(text):
            problems.append(
                f"\"{wf.label}\" looks like advertising (\"{promo.group(0)}\"). Texts must only "
                "answer the caller's inquiry."
            )
        if re.search(r"\bstop\b", text, re.IGNORECASE):
            warnings.append(
                f"\"{wf.label}\" mentions STOP. The opt-out line is added automatically; "
                "remove it to avoid confusing customers."
            )
        if "free" in text.lower():
            warnings.append(
                f"\"{wf.label}\" says \"free\". That is fine if it describes a quote, but avoid "
                "anything that reads as an offer."
            )
        if text != text.encode("ascii", "ignore").decode():
            warnings.append(
                f"\"{wf.label}\" has special characters (curly quotes, dashes, emoji). Texts "
                "using them cost more and may be split. Plain keyboard characters are best."
            )
    if booking_enabled:
        if error := check_booking_url(booking_url):
            problems.append(f"Booking link: {error}.")
    elif "{booking_url}" in fields.get("book_reply", "") and booking_url:
        warnings.append("A booking link is saved but switched off, so BOOK is not offered.")
    for preview in render_previews(fields, booking_enabled, booking_url, business, hours_label):
        if preview.key.startswith("missed_call") and preview.segments > MAX_SEGMENTS:
            problems.append(
                f"\"{preview.label}\" would be {preview.segments} text segments. Shorten it to "
                f"{MAX_SEGMENTS} or fewer so delivery stays cheap and reliable."
            )
    return problems, warnings
