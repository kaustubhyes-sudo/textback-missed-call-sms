"""Turn what the web interface saved into the validated Settings the service runs on.

config.json / environment variables keep the server-level facts (address, password, data folder).
Everything about the client (name, number, hours, wording, credentials, live switch) comes from
the Store, so it can change while the server runs.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

from .mailer import SmtpConfig
from .store import Store
from .wording import compose_templates, default_wording


def effective_env(
    env: Mapping[str, str], store: Store, force_test: bool = False
) -> dict[str, str]:
    """Environment plus stored credentials, with the live switch resolved safely.

    An environment DRY_RUN=true always wins (a safety lock for development). Once an operator
    toggles live/pause in the UI, that explicit choice overrides DRY_RUN=false in the environment
    so the UI Pause button always works; otherwise DRY_RUN=false boots directly into live mode.
    """
    merged = dict(env)
    secrets = store.secrets()
    if not merged.get("TWILIO_ACCOUNT_SID") and secrets.get("twilio_account_sid"):
        merged["TWILIO_ACCOUNT_SID"] = secrets["twilio_account_sid"]
    if not merged.get("TWILIO_AUTH_TOKEN") and secrets.get("twilio_auth_token"):
        merged["TWILIO_AUTH_TOKEN"] = secrets["twilio_auth_token"]
    forced_dry = str(merged.get("DRY_RUN", "")).strip().lower() in {"1", "true", "yes", "on"}
    forced_live = str(merged.get("DRY_RUN", "")).strip().lower() in {"0", "false", "no", "off"}
    has_env_creds = bool(merged.get("TWILIO_ACCOUNT_SID") and merged.get("TWILIO_AUTH_TOKEN"))
    ui_live = store.live_override()
    if forced_dry or force_test:
        live = False
    elif ui_live is not None:
        live = ui_live
    else:
        live = bool(forced_live and has_env_creds)
    merged["DRY_RUN"] = "false" if live else "true"
    if not merged.get("TWILIO_AUTH_TOKEN") and not live and "VALIDATE_SIGNATURE" not in merged:
        merged["VALIDATE_SIGNATURE"] = "false"  # nothing to verify with until a token is saved
    return merged


def effective_raw(
    base_raw: Mapping[str, Any], store: Store, env: Mapping[str, str] | None = None
) -> dict[str, Any]:
    raw = copy.deepcopy(dict(base_raw))
    env_map = env or {}
    profile = store.profile()
    env_twilio_num = (
        env_map.get("TWILIO_PHONE_NUMBER") or env_map.get("TWILIO_NUMBER") or ""
    ).strip()
    env_test_num = (
        env_map.get("MY_TEST_PHONE_NUMBER") or env_map.get("OWNER_NUMBER") or ""
    ).strip()
    env_biz_name = (env_map.get("BUSINESS_NAME") or "").strip()
    env_owner_email = (env_map.get("OWNER_EMAIL") or "").strip()

    business_name = profile["business_name"] or env_biz_name or ("TextBack Service" if env_twilio_num else "")
    twilio_number = profile["twilio_number"] or env_twilio_num
    owner_number = profile["owner_number"] or (
        env_test_num if env_test_num and env_test_num != twilio_number else ""
    )
    owner_email = (profile["owner_email"] or env_owner_email).strip()
    test_numbers = list(profile["test_numbers"])
    if env_test_num and env_test_num not in test_numbers and env_test_num != twilio_number:
        test_numbers.append(env_test_num)

    raw["dashboard_timezone"] = profile["timezone"]
    raw.pop("businesses", None)
    raw.pop("twilio_auth_token", None)
    if business_name and twilio_number:
        published = store.wording_published()
        fields = published["fields"] if published else default_wording()
        enabled = bool(published and published["booking_enabled"])
        url = published["booking_url"] if enabled and published else ""
        raw["businesses"] = [
            {
                "name": business_name,
                "twilio_number": twilio_number,
                "owner_number": owner_number,
                "owner_email": owner_email,
                "hours": {
                    "start": profile["hours_start"],
                    "end": profile["hours_end"],
                    "timezone": profile["timezone"],
                    "days": profile["days"],
                },
                "booking_url": url,
                "templates": compose_templates(fields, enabled),
                "test_numbers": test_numbers,
                "ignore_numbers": profile["ignore_numbers"],
                "blocked_numbers": profile["blocked_numbers"],
                "suspended": store.is_suspended(),
            }
        ]
    else:
        raw["businesses"] = []
    return raw


def smtp_config(store: Store, env: Mapping[str, str] | None = None) -> SmtpConfig:
    """Resolve SMTP settings from UI profile/secrets with Cloud Run env-var fallbacks."""
    profile = store.profile()
    env_map = env or {}
    ui_host = str(profile["smtp_host"] or "").strip()
    raw_port = str(
        (profile["smtp_port"] if ui_host else env_map.get("SMTP_PORT"))
        or profile["smtp_port"]
        or "587"
    ).strip()
    try:
        port = int(raw_port)
    except ValueError:
        port = 587
    security = str(
        (profile["smtp_security"] if ui_host else env_map.get("SMTP_SECURITY"))
        or profile["smtp_security"]
        or "starttls"
    ).strip().lower()
    if security not in ("starttls", "ssl", "none"):
        security = "starttls"
    return SmtpConfig(
        host=ui_host or str(env_map.get("SMTP_HOST") or "").strip(),
        port=port,
        security=security,
        username=str(profile["smtp_user"] or env_map.get("SMTP_USER") or "").strip(),
        password=str(store.secrets().get("smtp_password") or env_map.get("SMTP_PASSWORD") or ""),
        from_addr=str(profile["smtp_from"] or env_map.get("SMTP_FROM") or "").strip(),
    )


def provider_email(store: Store, env: Mapping[str, str] | None = None) -> str:
    env_map = env or {}
    return str(store.profile().get("provider_email") or env_map.get("PROVIDER_EMAIL") or "").strip()


def weekly_report_enabled(store: Store, env: Mapping[str, str] | None = None) -> bool:
    profile = store.profile()
    if profile.get("weekly_report"):
        return True
    env_map = env or {}
    return str(env_map.get("WEEKLY_REPORT", "")).strip().lower() in {"1", "true", "yes", "on"}
