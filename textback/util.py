"""Small pure helpers: phone numbers, masking, SMS segment maths, templates."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import time

E164_RE = re.compile(r"^\+[1-9]\d{7,14}$")

# Caller-ID placeholders carriers/Twilio use when the real number is withheld.
# Best effort: anything that is not valid E.164 is also rejected.
UNTEXTABLE = frozenset({"+266696687", "+86282452253532", "+7378742883", "+2442", "+464"})

_GSM7_BASIC = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
_GSM7_EXTENDED = frozenset("^{}\\[~]|€\f")

_FIELD_RE = re.compile(r"\{([^{}]*)\}")
_NUMBER_IN_TEXT_RE = re.compile(r"\+\d{8,15}")


def normalize_number(value: str) -> str | None:
    """Return a textable E.164 number, or None (invalid, withheld, or placeholder)."""
    cleaned = re.sub(r"[\s().-]", "", value or "")
    if E164_RE.match(cleaned) and cleaned not in UNTEXTABLE:
        return cleaned
    return None


def is_e164(value: str) -> bool:
    return bool(E164_RE.match(value or ""))


def mask_number(number: str) -> str:
    """'+12505550183' -> '+1******0183' (used in the dashboard and logs)."""
    if len(number) <= 6:
        return "***"
    return number[:2] + "*" * (len(number) - 6) + number[-4:]


def mask_numbers_in_text(text: str) -> str:
    """Mask any phone number that appears inside free text (e.g. an owner alert body)."""
    return _NUMBER_IN_TEXT_RE.sub(lambda m: mask_number(m.group(0)), text)


def sms_segments(text: str) -> tuple[int, bool]:
    """Estimate (segments, is_gsm7). One non-GSM character (e.g. an em dash) drops
    the limit from 160 to 70 characters per segment, which multiplies cost."""
    if all(c in _GSM7_BASIC or c in _GSM7_EXTENDED for c in text):
        length = sum(2 if c in _GSM7_EXTENDED else 1 for c in text)
        return (1 if length <= 160 else -(-length // 153)), True
    length = sum(2 if ord(c) > 0xFFFF else 1 for c in text)
    return (1 if length <= 70 else -(-length // 67)), False


def fmt_clock(t: time) -> str:
    """08:00 -> '8am', 18:30 -> '6:30pm'."""
    hour = t.hour % 12 or 12
    suffix = "am" if t.hour < 12 else "pm"
    return f"{hour}{suffix}" if t.minute == 0 else f"{hour}:{t.minute:02d}{suffix}"


def template_fields(template: str) -> set[str]:
    return set(_FIELD_RE.findall(template))


def render_template(template: str, values: Mapping[str, str]) -> str:
    """Replace {name} fields; unknown fields are left untouched (config validation
    rejects them up front, so this never raises at call time)."""
    return _FIELD_RE.sub(lambda m: values.get(m.group(1), m.group(0)), template)
