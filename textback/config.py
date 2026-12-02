"""Configuration: loading, environment overrides and strict validation.

Design rules
  * Misconfiguration must be impossible to run live: every problem is collected and
    reported together, and the server refuses to start.
  * Safe defaults: dry run is ON unless explicitly switched off.
  * Secrets belong in environment variables; secrets found in the file are warned about.
  * Nothing fails open: signature checking can only be disabled in dry-run mode.
"""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, time, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .util import fmt_clock, is_e164, render_template, sms_segments, template_fields
from .validate import check_booking_url, to_e164

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
KNOWN_FIELDS = frozenset({"business", "hours", "booking_url"})
PLACEHOLDER_MARKERS = ("ACxxx", "your_", "your-", "https://your", "CHANGE_ME", "changeme")
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
SID_RE = re.compile(r"^AC[0-9a-fA-F]{32}$")
HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
MAX_SMS_SEGMENTS = 2

DEFAULT_TEMPLATES: dict[str, str] = {
    "missed_call": (
        "Hi, this is {business}. Sorry we missed your call, we're out on a job. "
        "Reply with your move date and from/to addresses for a quote, or reply CALL "
        "and we'll phone you back. Reply STOP to opt out."
    ),
    "missed_call_after_hours": (
        "Hi, this is {business}. You reached us after hours. Reply with your move date "
        "and from/to addresses and we'll text you a quote when we open. "
        "Reply STOP to opt out."
    ),
    "sms_quote": (
        "Got it. To price your move we need: 1) move date 2) from address 3) to address "
        "4) home size (studio/1bd/2bd/house). Reply with those and we'll send your quote."
    ),
    "sms_call_requested": (
        "On it. We'll call you back as soon as we can during business hours ({hours}). "
        "If it's urgent, tell us here and we'll jump on it."
    ),
    "sms_details_received": (
        "Thanks, we've got your details. {business} will text you a quote shortly. "
        "Reply CALL if you'd rather talk."
    ),
    "sms_default": (
        "Thanks for texting {business}! Tell us your move date and from/to addresses "
        "and we'll get you a quote, or reply CALL and we'll phone you."
    ),
    "sms_book": "Here is the {business} booking page: {booking_url}",
    "sms_optout": "You've been unsubscribed from {business} texts. Reply START to resubscribe.",
    "sms_optin": "You're resubscribed to {business} texts. Reply STOP to opt out.",
    "sms_help": (
        "{business}: reply with your move date and from/to addresses for a quote, "
        "or CALL for a callback. Reply STOP to opt out. Msg and data rates may apply."
    ),
    "voice_missed": (
        "Sorry we missed your call. We've sent you a text message. "
        "Just reply there and we'll get back to you shortly."
    ),
}


class ConfigError(Exception):
    """Raised with every problem found, so they can all be fixed in one pass."""

    def __init__(self, problems: list[str], warnings: list[str] | None = None) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems
        self.warnings = warnings or []


@dataclass(frozen=True)
class Limits:
    missed_call_cooldown_minutes: int = 60
    max_sms_per_number_per_hour: int = 6
    daily_send_cap_per_business: int = 300
    monthly_send_cap_per_business: int = 0  # optional 30-day rolling outbound SMS limit (0 = disabled)
    default_reply_cooldown_hours: int = 12
    owner_alerts_per_hour: int = 30
    max_send_attempts: int = 4
    alert_after_failures: int = 3


@dataclass(frozen=True)
class Hours:
    start: time
    end: time
    tz: tzinfo
    days: frozenset[int]  # 0 = Monday

    @property
    def label(self) -> str:
        return f"{fmt_clock(self.start)}-{fmt_clock(self.end)}"


@dataclass(frozen=True)
class Business:
    """One client business. Calls reach the Text-Back Number by conditional call-forwarding,
    so every call that arrives here is, by definition, one the owner did not answer."""

    name: str
    twilio_number: str
    owner_number: str  # where lead alerts are texted ("" = no text alerts)
    hours: Hours
    templates: Mapping[str, str]
    owner_email: str = ""  # a second alert channel that iPhone/carrier filters cannot hide
    booking_url: str = ""  # sent only after the caller replies BOOK; "" = feature off
    test_numbers: tuple[str, ...] = ()  # texted normally but never counted (demo phones)
    ignore_numbers: tuple[str, ...] = ()  # owner / staff: never texted back, never counted
    blocked_numbers: tuple[str, ...] = ()  # spam / robocalls: never texted back, never counted
    suspended: bool = False  # administrative pause (plays neutral voice prompt; stops automated texts)

    def render(self, key: str) -> str:
        return render_template(
            self.templates[key],
            {"business": self.name, "hours": self.hours.label, "booking_url": self.booking_url},
        )


@dataclass(frozen=True)
class Settings:
    host: str
    port: int
    public_base_url: str
    twilio_account_sid: str
    twilio_auth_token: str = field(repr=False)
    dry_run: bool = True
    validate_signature: bool = True
    dashboard_user: str = "admin"
    dashboard_password: str = field(default="", repr=False)
    dashboard_timezone: tzinfo = field(default_factory=lambda: ZoneInfo("UTC"))
    data_dir: Path = Path("data")
    retention_days: int = 90
    backup_keep: int = 7
    trust_proxy: bool = False
    optout_confirmation: bool = True
    reply_window_hours: int = 24
    max_body_bytes: int = 65536
    alert_webhook_url: str = ""
    limits: Limits = field(default_factory=Limits)
    businesses: tuple[Business, ...] = ()
    warnings: tuple[str, ...] = ()


# ------------------------------------------------------------------ helpers ---


def _is_placeholder(value: str) -> bool:
    return any(marker.lower() in value.lower() for marker in PLACEHOLDER_MARKERS)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _int(
    raw: Mapping[str, Any],
    key: str,
    default: int,
    lo: int,
    hi: int,
    label: str,
    problems: list[str],
) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int | str):
        problems.append(f"{label}{key}: must be an integer")
        return default
    try:
        number = int(value)
    except ValueError:
        problems.append(f"{label}{key}: must be an integer")
        return default
    if not lo <= number <= hi:
        problems.append(f"{label}{key}: must be between {lo} and {hi}")
        return default
    return number


def _parse_hours(raw: Any, label: str, problems: list[str]) -> Hours:
    data: Mapping[str, Any] = raw if isinstance(raw, dict) else {}
    tz_name = str(data.get("timezone") or "America/Vancouver")
    tz: tzinfo
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        problems.append(
            f"{label}business_hours.timezone: unknown timezone {tz_name!r} "
            "(install the tzdata package if this is a valid name)"
        )
        tz = ZoneInfo("UTC") if _utc_available() else _fixed_utc()

    parsed: dict[str, time] = {}
    for key, default in (("start", "08:00"), ("end", "18:00")):
        text = str(data.get(key, default))
        match = HHMM_RE.match(text)
        if not match:
            problems.append(f"{label}business_hours.{key}: {text!r} is not HH:MM (24-hour)")
            parsed[key] = time(8, 0) if key == "start" else time(18, 0)
        else:
            parsed[key] = time(int(match.group(1)), int(match.group(2)))
    if parsed["start"] >= parsed["end"]:
        problems.append(f"{label}business_hours: start must be earlier than end")

    days_raw = data.get("days", list(DAY_NAMES))
    days: set[int] = set()
    if not isinstance(days_raw, list) or not days_raw:
        problems.append(f"{label}business_hours.days: must be a non-empty list of {DAY_NAMES}")
    else:
        for name in days_raw:
            if str(name).lower() not in DAY_NAMES:
                problems.append(f"{label}business_hours.days: unknown day {name!r}")
            else:
                days.add(DAY_NAMES.index(str(name).lower()))
    return Hours(parsed["start"], parsed["end"], tz, frozenset(days or range(7)))


def _utc_available() -> bool:
    try:
        ZoneInfo("UTC")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return False
    return True


def _fixed_utc() -> tzinfo:

    return UTC


def _parse_business(
    raw: Any, index: int, dry_run: bool, problems: list[str], warnings: list[str]
) -> Business | None:
    label = f"businesses[{index}]."
    if not isinstance(raw, dict):
        problems.append(f"businesses[{index}]: must be an object")
        return None
    name = str(raw.get("name") or "").strip()
    if not name or _is_placeholder(name):
        problems.append(f"{label}name: required")
    twilio_number = str(raw.get("twilio_number") or "").replace(" ", "")
    if not is_e164(twilio_number) or _is_placeholder(twilio_number):
        problems.append(f"{label}twilio_number: must be an E.164 number like +12505550183")
    owner = str(raw.get("owner_number") or "").replace(" ", "")
    if owner and not is_e164(owner):
        problems.append(f"{label}owner_number: must be E.164 or empty (no text alerts)")
    if owner and owner == twilio_number:
        problems.append(f"{label}owner_number: must differ from twilio_number (text loop)")
    owner_email = str(raw.get("owner_email") or "").strip()
    booking_url = str(raw.get("booking_url") or "").strip()
    if booking_url and (error := check_booking_url(booking_url)):
        problems.append(f"{label}booking_url: {error}")
    number_lists: dict[str, tuple[str, ...]] = {}
    for list_key in ("test_numbers", "ignore_numbers", "blocked_numbers"):
        items = raw.get(list_key) or []
        if not isinstance(items, list):
            problems.append(f"{label}{list_key}: must be a list of phone numbers")
            items = []
        cleaned = [to_e164(str(item)) for item in items]
        if any(n is None for n in cleaned):
            problems.append(f"{label}{list_key}: every entry must be a valid phone number")
        number_lists[list_key] = tuple(dict.fromkeys(n for n in cleaned if n))

    templates = dict(DEFAULT_TEMPLATES)
    custom = raw.get("templates") or {}
    if not isinstance(custom, dict):
        problems.append(f"{label}templates: must be an object")
        custom = {}
    for key, value in custom.items():
        if key.startswith("_"):
            continue
        if key not in DEFAULT_TEMPLATES:
            warnings.append(f"{label}templates.{key}: unknown template name, ignored")
            continue
        templates[key] = str(value)

    hours = _parse_hours(raw.get("hours", raw.get("business_hours")), label, problems)
    for key, text in templates.items():
        if not text.strip():
            problems.append(f"{label}templates.{key}: must not be empty")
            continue
        unknown = template_fields(text) - KNOWN_FIELDS
        if unknown:
            problems.append(
                f"{label}templates.{key}: unknown field(s) {sorted(unknown)}; "
                f"allowed: {sorted(KNOWN_FIELDS)}"
            )
            continue
        if key == "sms_book" and not booking_url:
            continue  # only ever sent when a booking link exists
        if "{booking_url}" in text and not booking_url:
            problems.append(f"{label}templates.{key}: uses {{booking_url}} but booking_url is empty")
            continue
        if key.startswith("voice_"):
            continue
        rendered = render_template(
            text,
            {"business": name or "Acme", "hours": hours.label, "booking_url": booking_url},
        )
        segments, gsm = sms_segments(rendered)
        if not gsm:
            warnings.append(
                f"{label}templates.{key}: contains non-GSM characters (curly quotes, em dash, "
                "emoji...). Texts switch to 70 chars/segment and cost more; use plain ASCII."
            )
        if segments > MAX_SMS_SEGMENTS:
            warnings.append(f"{label}templates.{key}: {segments} SMS segments (aim for <= 2)")

    return Business(
        name=name,
        twilio_number=twilio_number,
        owner_number=owner,
        hours=hours,
        templates=templates,
        owner_email=owner_email,
        booking_url=booking_url,
        test_numbers=number_lists["test_numbers"],
        ignore_numbers=number_lists["ignore_numbers"],
        blocked_numbers=number_lists["blocked_numbers"],
        suspended=_as_bool(raw.get("suspended"), False),
    )


# ------------------------------------------------------------------ parsing ---


def parse_settings(
    raw_in: Mapping[str, Any],
    env: Mapping[str, str],
    base_dir: Path | None = None,
    allow_empty: bool = False,
) -> Settings:
    """Validate a config dict (plus environment overrides) into Settings.

    allow_empty: start with no business configured (the web interface sets it up).
    """
    problems: list[str] = []
    warnings: list[str] = []
    raw = {k: v for k, v in raw_in.items() if not str(k).startswith("_")}
    base = base_dir or Path.cwd()

    dry_run = _as_bool(env["DRY_RUN"] if "DRY_RUN" in env else raw.get("dry_run"), True)

    # --- businesses (the old flat single-business layout is still accepted) ---
    businesses_raw = raw.get("businesses")
    if businesses_raw is None and allow_empty:
        businesses_raw = []
    if businesses_raw is None:
        warnings.append(
            "legacy single-business config detected; move it into a 'businesses' list "
            "(see config.example.json)"
        )
        businesses_raw = [
            {
                "name": raw.get("business_name", ""),
                "twilio_number": raw.get("twilio_number", ""),
                "owner_number": raw.get("owner_number", ""),
                "hours": raw.get("business_hours", {}),
                "templates": raw.get("templates", {}),
            }
        ]
    if not isinstance(businesses_raw, list) or (not businesses_raw and not allow_empty):
        problems.append("businesses: must be a non-empty list")
        businesses_raw = []
    if len(businesses_raw) == 1 and isinstance(businesses_raw[0], dict):
        single = dict(businesses_raw[0])
        for env_key, key in (
            ("BUSINESS_NAME", "name"),
            ("TWILIO_NUMBER", "twilio_number"),
            ("TWILIO_PHONE_NUMBER", "twilio_number"),
            ("OWNER_NUMBER", "owner_number"),
            ("MY_TEST_PHONE_NUMBER", "owner_number"),
            ("OWNER_EMAIL", "owner_email"),
        ):
            if env.get(env_key):
                single[key] = env[env_key]
        businesses_raw = [single]
    businesses = [
        b
        for i, item in enumerate(businesses_raw)
        if (b := _parse_business(item, i, dry_run, problems, warnings)) is not None
    ]
    numbers = [b.twilio_number for b in businesses]
    for number in {n for n in numbers if numbers.count(n) > 1}:
        problems.append(f"businesses: twilio_number {number} is used more than once")

    # --- secrets: environment first, file tolerated with a warning ---
    sid = (env.get("TWILIO_ACCOUNT_SID") or str(raw.get("twilio_account_sid") or "")).strip()
    token_file = str(raw.get("twilio_auth_token") or "").strip()
    token = (env.get("TWILIO_AUTH_TOKEN") or token_file).strip()
    password_file = str(raw.get("dashboard_password") or "")
    password = env.get("DASHBOARD_PASSWORD") or password_file
    if (token_file and not env.get("TWILIO_AUTH_TOKEN")) or (
        password_file and not env.get("DASHBOARD_PASSWORD")
    ):
        warnings.append(
            "a secret is stored in the config file; prefer TWILIO_AUTH_TOKEN / "
            "DASHBOARD_PASSWORD environment variables"
        )

    host = env.get("HOST") or str(raw.get("host") or "127.0.0.1")
    port_raw: dict[str, Any] = {"port": env.get("PORT") or raw.get("port", 8000)}
    port = _int(port_raw, "port", 8000, 1, 65535, "", problems)
    public_base_url = (env.get("PUBLIC_BASE_URL") or str(raw.get("public_base_url") or "")).strip()
    public_base_url = public_base_url.rstrip("/")
    validate_signature = _as_bool(
        env["VALIDATE_SIGNATURE"] if "VALIDATE_SIGNATURE" in env else raw.get("validate_signature"),
        True,
    )

    # --- always-on checks ---
    if not public_base_url.startswith(("http://", "https://")):
        problems.append("public_base_url: required (e.g. https://textback.example.com)")
    if validate_signature and not token:
        problems.append(
            "twilio_auth_token: required for signature checking. Set TWILIO_AUTH_TOKEN, or set "
            "VALIDATE_SIGNATURE=false (allowed in dry-run mode only)"
        )
    if host not in LOOPBACK_HOSTS and len(password) < 12:
        problems.append(
            "dashboard_password: required (>= 12 chars) unless the server binds to localhost. "
            "Set DASHBOARD_PASSWORD"
        )

    # --- live-mode checks: refuse to send real texts on a doubtful setup ---
    if not dry_run:
        if not SID_RE.match(sid):
            problems.append("twilio_account_sid: must look like AC + 32 hex characters")
        if len(token) < 32 or _is_placeholder(token):
            problems.append("twilio_auth_token: missing or a placeholder (set TWILIO_AUTH_TOKEN)")
        if not public_base_url.startswith("https://") or _is_placeholder(public_base_url):
            problems.append("public_base_url: live mode needs a real https:// URL")
        if not validate_signature:
            problems.append("validate_signature: cannot be disabled when dry_run is false")
        if len(password) < 12:
            problems.append("dashboard_password: live mode needs >= 12 characters")

    limits_raw = raw.get("limits") or {}
    limits_raw = limits_raw if isinstance(limits_raw, dict) else {}
    defaults = Limits()
    limits = Limits(
        **{
            name: _int(limits_raw, name, getattr(defaults, name), 0, 100000, "limits.", problems)
            for name in Limits.__dataclass_fields__
        }
    )
    if limits.max_send_attempts < 1:
        problems.append("limits.max_send_attempts: must be >= 1")

    dash_tz_name = str(raw.get("dashboard_timezone") or "")
    dash_tz: tzinfo = businesses[0].hours.tz if businesses else ZoneInfo("UTC")
    if dash_tz_name:
        try:
            dash_tz = ZoneInfo(dash_tz_name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            problems.append(f"dashboard_timezone: unknown timezone {dash_tz_name!r}")

    data_dir = Path(env.get("DATA_DIR") or str(raw.get("data_dir") or "data"))
    if not data_dir.is_absolute():
        data_dir = base / data_dir

    alert_url = str(env.get("ALERT_WEBHOOK_URL") or raw.get("alert_webhook_url") or "")
    if alert_url and not alert_url.startswith("https://"):
        problems.append("alert_webhook_url: must be an https:// URL")

    settings = Settings(
        host=host,
        port=port,
        public_base_url=public_base_url,
        twilio_account_sid=sid,
        twilio_auth_token=token,
        dry_run=dry_run,
        validate_signature=validate_signature,
        dashboard_user=env.get("DASHBOARD_USER") or str(raw.get("dashboard_user") or "admin"),
        dashboard_password=password,
        dashboard_timezone=dash_tz,
        data_dir=data_dir,
        retention_days=_int(raw, "retention_days", 90, 1, 3650, "", problems),
        backup_keep=_int(raw, "backup_keep", 7, 1, 365, "", problems),
        trust_proxy=_as_bool(
            env["TRUST_PROXY"] if "TRUST_PROXY" in env else raw.get("trust_proxy"), False
        ),
        optout_confirmation=_as_bool(raw.get("optout_confirmation"), True),
        reply_window_hours=_int(raw, "reply_window_hours", 24, 1, 168, "", problems),
        max_body_bytes=_int(raw, "max_body_bytes", 65536, 1024, 1048576, "", problems),
        alert_webhook_url=alert_url,
        limits=limits,
        businesses=tuple(businesses),
        warnings=tuple(warnings),
    )
    if problems:
        raise ConfigError(problems, warnings)
    return settings


def load_raw_config(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    required: bool = True,
) -> tuple[dict[str, Any], Path]:
    """Read config.json (or {} when it is optional and missing). Returns (raw, directory)."""
    env = os.environ if env is None else env
    config_path = Path(path or env.get("CONFIG_PATH") or "config.json")
    if not config_path.exists():
        if required:
            raise ConfigError(
                [f"config file not found: {config_path}  (cp config.example.json config.json)"]
            )
        return {}, Path.cwd()
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError([f"{config_path}: invalid JSON: {exc}"]) from exc
    if not isinstance(raw, dict):
        raise ConfigError([f"{config_path}: top level must be a JSON object"])
    return raw, config_path.resolve().parent


def load_settings(
    path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    allow_empty: bool = False,
) -> Settings:
    """Load and validate. allow_empty: no config file and no business yet (web-interface setup)."""
    env = os.environ if env is None else env
    raw, base_dir = load_raw_config(path, env, required=not allow_empty)
    config_path = Path(path or env.get("CONFIG_PATH") or "config.json")
    try:
        settings = parse_settings(raw, env, base_dir=base_dir, allow_empty=allow_empty)
    except ConfigError as exc:
        _permission_warning(config_path, raw, exc.warnings)
        raise
    extra: list[str] = []
    _permission_warning(config_path, raw, extra)
    if extra:
        settings = Settings(**{**settings.__dict__, "warnings": (*settings.warnings, *extra)})
    return settings


def _permission_warning(path: Path, raw: Mapping[str, Any], warnings: list[str]) -> None:
    holds_secret = bool(raw.get("twilio_auth_token") or raw.get("dashboard_password"))
    try:
        mode = path.stat().st_mode
    except OSError:
        return
    if holds_secret and mode & stat.S_IROTH:
        warnings.append(f"{path} holds secrets and is world-readable; run: chmod 600 {path}")
