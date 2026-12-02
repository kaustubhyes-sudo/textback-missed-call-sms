"""Status checks the interface shows (and the daily health check runs).

Each check answers one plain question with ok / fail / warn / skip and a sentence a non-technical
person can act on. Nothing here sends a text.
"""

from __future__ import annotations

import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from .store import CHECKLIST

if TYPE_CHECKING:
    from .server import App

EVAL_DAYS = 30


@dataclass
class Check:
    key: str
    label: str
    state: str  # ok | fail | warn | skip
    detail: str = ""


def probe_url(url: str, timeout: float = 5.0) -> tuple[bool, str]:
    """Can this server be reached at its public address? (Twilio needs that.)"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 (our own address)
            return resp.status == 200, f"answered with HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        return False, f"answered with HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return False, f"no answer ({getattr(exc, 'reason', exc)})"


def _active_twilio_number(app: App) -> str:
    saved = str(app.store.profile().get("twilio_number") or "").strip()
    if saved:
        return saved
    return app.settings.businesses[0].twilio_number if app.settings.businesses else ""


def run_twilio_checks(app: App) -> list[Check]:
    """Credentials, account, number, webhooks and the public address, in that order."""
    number = _active_twilio_number(app)
    base = app.base_url
    results: list[Check] = []
    client = app.twilio_client()
    if client is None:
        results.append(
            Check(
                "credentials",
                "Twilio login saved",
                "fail",
                "Paste the Account SID and Auth Token from the Twilio console.",
            )
        )
        for key, label in (
            ("account", "Twilio accepts the login"),
            ("number", "Text-Back Number is on this Twilio account"),
            ("voice_webhook", "Calls are sent to this server"),
            ("sms_webhook", "Replies are sent to this server"),
        ):
            results.append(Check(key, label, "skip"))
    else:
        results.append(Check("credentials", "Twilio login saved", "ok"))
        ok, account = client.fetch_account()
        if not ok or not isinstance(account, dict):
            results.append(Check("account", "Twilio accepts the login", "fail", str(account)))
            for key, label in (
                ("number", "Text-Back Number is on this Twilio account"),
                ("voice_webhook", "Calls are sent to this server"),
                ("sms_webhook", "Replies are sent to this server"),
            ):
                results.append(Check(key, label, "skip"))
        else:
            results.extend(_account_and_number_checks(client, account, number, base))
    # Probe /health (not /healthz: Google Cloud Run's frontend intercepts /healthz with HTTP 404).
    reachable, detail = app.url_probe(f"{base}/health") if base else (False, "no address set")
    if not base.startswith("https://"):
        state, detail = "warn", "Twilio needs a secure https:// address to go live. " + detail
    else:
        state = "ok" if reachable else "fail"
    results.append(Check("public_url", "This server answers at its public address", state, detail))
    return results


def _account_and_number_checks(
    client: Any, account: dict[str, Any], number: str, base: str
) -> list[Check]:
    out: list[Check] = []
    status = str(account.get("status", "")).lower()
    kind = str(account.get("type", "")).lower()
    if status != "active":
        out.append(Check("account", "Twilio accepts the login", "fail", f"account is {status}"))
    elif kind == "trial":
        out.append(
            Check(
                "account",
                "Twilio accepts the login",
                "warn",
                "This is a Trial account: it can only text numbers verified in Twilio and adds "
                "a trial notice to every text. Upgrade it before going live.",
            )
        )
    else:
        out.append(Check("account", "Twilio accepts the login", "ok", str(account.get("friendly_name", ""))))
    if not number:
        out.append(Check("number", "Text-Back Number is on this Twilio account", "fail", "Enter the number in Business details."))
        out.append(Check("voice_webhook", "Calls are sent to this server", "skip"))
        out.append(Check("sms_webhook", "Replies are sent to this server", "skip"))
        return out
    info = client.lookup_number(number)
    if info is None:
        out.append(
            Check(
                "number",
                "Text-Back Number is on this Twilio account",
                "fail",
                f"{number} was not found on this Twilio account. Check the number and the account.",
            )
        )
        out.append(Check("voice_webhook", "Calls are sent to this server", "skip"))
        out.append(Check("sms_webhook", "Replies are sent to this server", "skip"))
        return out
    caps = info.get("capabilities") or {}
    if caps.get("voice") and caps.get("sms"):
        out.append(Check("number", "Text-Back Number is on this Twilio account", "ok", "can take calls and send texts"))
    else:
        out.append(Check("number", "Text-Back Number is on this Twilio account", "fail", "this number cannot do both voice and SMS"))
    for key, label, field, accepted in (
        ("voice_webhook", "Calls are sent to this server", "voice_url", (f"{base}/voice", f"{base}/webhook/voice")),
        ("sms_webhook", "Replies are sent to this server", "sms_url", (f"{base}/sms", f"{base}/webhook/sms")),
    ):
        have = (info.get(field) or "").rstrip("/")
        if have in accepted:
            out.append(Check(key, label, "ok"))
        else:
            out.append(
                Check(key, label, "fail", f"Twilio currently points to {have or 'nothing'}. Use \"Fix it for me\".")
            )
    return out


def fix_webhooks(app: App) -> tuple[bool, str]:
    client = app.twilio_client()
    number = _active_twilio_number(app)
    if client is None or not number:
        return False, "Save the Twilio login and the Text-Back Number first."
    info = client.lookup_number(number)
    if info is None or not info.get("sid"):
        return False, "That number was not found on this Twilio account."
    return client.set_webhooks(str(info["sid"]), f"{app.base_url}/voice", f"{app.base_url}/sms")


def summarize(checks: list[Check]) -> str:
    """'ok' only when nothing failed (warnings are allowed)."""
    return "fail" if any(c.state == "fail" for c in checks) else "ok"


def save_results(app: App, checks: list[Check]) -> None:
    app.store.save_checks({"ts": app.clock(), "items": [asdict(c) for c in checks]})


def saved_results(app: App) -> tuple[float | None, list[Check]]:
    data = app.store.last_checks()
    items = [Check(**item) for item in data.get("items", [])]
    return data.get("ts"), items


def run_health_check(app: App) -> list[Check]:
    """The daily automatic check. Tells the PROVIDER (never callers) if something broke."""
    checks = run_twilio_checks(app)
    save_results(app, checks)
    failing = [c for c in checks if c.state == "fail"]
    if failing and app.store.is_live():
        app.service._alert(
            "Daily health check failed: " + "; ".join(f"{c.label} ({c.detail})" for c in failing),
            "health_check",
        )
    return checks


# ---------------------------------------------------------------- readiness ---
def live_blockers(app: App) -> list[str]:
    """Everything that must be true before real texts are allowed."""
    profile = app.store.profile()
    problems: list[str] = []
    if not profile["business_name"] or not profile["twilio_number"]:
        problems.append("Fill in the business name and the Text-Back Number (Business details).")
    if not profile["owner_number"]:
        problems.append("Add the owner's mobile number so lead alerts reach their phone.")
    if not app.store.wording_published():
        problems.append("Approve the message wording (Wording page).")
    if not app.base_url.startswith("https://"):
        problems.append("The server needs a secure https:// address (see the setup guide).")
    if len(app.base_settings_password) < 12:
        problems.append("The interface password must be set (12+ characters) before going live.")
    if str(app.env.get("VALIDATE_SIGNATURE", "")).strip().lower() in {"0", "false", "no", "off"}:
        problems.append("Webhook signature checking is switched off in the server settings.")
    _, saved = saved_results(app)
    by_key = {c.key: c for c in saved}
    needed = ("credentials", "account", "number", "voice_webhook", "sms_webhook", "public_url")
    if not saved or any(by_key.get(k) is None or by_key[k].state not in ("ok", "warn") for k in needed):
        problems.append("Run the Twilio connection test and fix anything red (Setup, step 2).")
    elif by_key["account"].state == "warn" and "Trial" in by_key["account"].detail:
        problems.append("Upgrade the Twilio account from Trial before going live.")
    return problems


def go_live_blockers(app: App) -> list[str]:
    done = app.store.checklist()
    wording = app.store.wording_published()
    required = [k for k, _ in CHECKLIST if k not in ("alert_email_received",)]
    if not (wording and wording["booking_enabled"]):
        required.remove("test_book")
    labels = dict(CHECKLIST)
    problems = [f"Tick: {labels[k]}" for k in required if k not in done]
    if not app.store.is_live():
        problems.insert(0, "Switch to live mode first (step 4).")
    return problems


# --------------------------------------------------------------- evaluation ---
def evaluation(app: App) -> dict[str, Any]:
    """30-day evaluation window tracker for eligible missed calls and captured leads."""
    start = app.store.go_live_ts()
    now = app.clock()
    biz_number = app.store.profile()["twilio_number"]
    if not start:
        return {"state": "not_started"}
    end = start + EVAL_DAYS * 86400
    stats = app.db.stats(biz_number, start, end)
    info: dict[str, Any] = {
        "start": start,
        "end": end,
        "day": min(EVAL_DAYS, int((now - start) // 86400) + 1),
        **stats,
    }
    if now < end:
        info["state"] = "running"
    elif stats["captured"] > 0:
        info["state"] = "met"
    elif stats["needs_review"] > 0:
        info["state"] = "review_needed"
    else:
        info["state"] = "no_captures"
    return info
