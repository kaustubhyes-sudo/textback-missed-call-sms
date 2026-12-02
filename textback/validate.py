"""Input validation shared by the web interface, the config loader and the wording editor."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

from .util import is_e164

# Carriers filter shortened links; require direct https URLs.
SHORTENERS = frozenset(
    {
        "bit.ly", "tinyurl.com", "t.co", "goo.gl", "ow.ly", "is.gd", "buff.ly", "rebrand.ly",
        "cutt.ly", "tiny.cc", "shorturl.at", "lnkd.in", "rb.gy", "s.id", "bit.do", "t.ly",
        "v.gd", "soo.gd", "shor.by", "tr.im", "x.co", "adf.ly", "qr.ae", "snip.ly",
    }
)  # fmt: skip
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9.-]{1,255}\.[A-Za-z]{2,}$")
MAX_URL_LENGTH = 120


def to_e164(text: str) -> str | None:
    """'250-555-0183' / '(250) 555 0183' / '+1 250 555 0183' -> '+12505550183' (NANP-friendly)."""
    cleaned = re.sub(r"[^\d+]", "", text or "")
    if cleaned.startswith("+"):
        candidate = cleaned
    elif len(cleaned) == 10:
        candidate = "+1" + cleaned
    elif len(cleaned) == 11 and cleaned.startswith("1"):
        candidate = "+" + cleaned
    else:
        return None
    return candidate if is_e164(candidate) else None


def parse_number_list(text: str) -> tuple[list[str], list[str]]:
    """Split a pasted list (commas, semicolons, new lines). Returns (valid, rejected)."""
    valid: list[str] = []
    rejected: list[str] = []
    for token in re.split(r"[,;\n]+", text or ""):
        token = token.strip()
        if not token:
            continue
        number = to_e164(token)
        if number is None:
            rejected.append(token)
        elif number not in valid:
            valid.append(number)
    return valid, rejected


def check_email(text: str) -> str | None:
    """Return an error message, or None when the address looks valid."""
    if not EMAIL_RE.match((text or "").strip()):
        return "that does not look like an email address"
    return None


def check_booking_url(url: str) -> str | None:
    """Return a plain-language problem with a booking link, or None if it is acceptable.

    Requires a full https link with no URL shorteners.
    """
    url = (url or "").strip()
    if not url:
        return "the link is empty"
    if len(url) > MAX_URL_LENGTH:
        return f"the link is longer than {MAX_URL_LENGTH} characters; use a shorter page address"
    if not url.isascii() or any(ch.isspace() or ord(ch) < 33 for ch in url):
        return "the link must be plain text with no spaces or special characters"
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        return "that does not look like a valid web address"
    if parts.scheme != "https":
        return "the link must start with https://"
    if not host or "." not in host:
        return "the link needs a full domain name, like https://example.com/book"
    if parts.username or parts.password:
        return "the link must not contain a username or password"
    if port not in (None, 443):
        return "the link must use the standard web port"
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return "use a domain name, not a numeric address"
    if any(host == s or host.endswith("." + s) for s in SHORTENERS):
        return "link shorteners are not allowed (phone carriers block them); use the full address"
    return None
