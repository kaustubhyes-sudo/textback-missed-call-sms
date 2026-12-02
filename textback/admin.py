"""Web-interface routes: what each button does. Pages are drawn in ui_pages.py.

Safety rules applied to every change:
  * input is validated and explained in plain language, never silently fixed;
  * after a save the whole configuration is rebuilt and re-validated; if that fails, the change
    is rolled back and the reason shown;
  * going live is impossible while any readiness check is red.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .checks import (
    fix_webhooks,
    go_live_blockers,
    live_blockers,
    run_twilio_checks,
    save_results,
    summarize,
)
from .config import Business, ConfigError
from .reports import audit_csv, build_report, report_csv, summary_text
from .runtime import provider_email
from .store import CHECKLIST, METHODS
from .ui_base import Ctx
from .ui_pages import (
    DEMO_NUMBER,
    TIMEZONES,
    page_activity,
    page_demo,
    page_how,
    page_overview,
    page_report,
    page_settings,
    page_setup,
    page_wording,
)
from .validate import check_email, parse_number_list, to_e164
from .wording import FIELDS, clean, default_wording, render_previews, validate_wording

if TYPE_CHECKING:
    from .server import App

Form = dict[str, list[str]]
SID_RE = re.compile(r"^AC[0-9a-fA-F]{32}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
GROUPS = {
    "alerts": ["alert_text_received", "number_saved", "alert_email_received"],
    "forwarding": ["forwarding_done", "shutoff_given"],
    "tests": ["test_call_text", "test_book", "test_stop"],
}
assert {k for keys in GROUPS.values() for k in keys} == {k for k, _ in CHECKLIST}  # noqa: S101


@dataclass
class Response:
    status: int = 200
    body: str | bytes = ""
    ctype: str = "text/html; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)


def redirect(path: str, message: str = "", kind: str = "ok") -> Response:
    target = path
    if message:
        target += ("&" if "?" in path else "?") + f"m={quote(message[:300])}&k={'err' if kind == 'err' else 'ok'}"
    return Response(303, "", "text/plain; charset=utf-8", {"Location": target})


def _one(form: Form, key: str, default: str = "") -> str:
    values = form.get(key)
    return values[0].strip() if values else default


def _clean_text(value: str, limit: int) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", value).strip()[:limit]


class Admin:
    def __init__(self, app: App) -> None:
        self.app = app
        self.get_routes: dict[str, Callable[[Ctx, dict[str, str]], Response]] = {
            "/": lambda c, q: self._page(page_overview(c)),
            "/setup": lambda c, q: self._page(page_setup(c)),
            "/wording": lambda c, q: self._page(page_wording(c)),
            "/activity": lambda c, q: self._page(page_activity(c)),
            "/report": lambda c, q: self._page(page_report(c, q.get("range", "30"))),
            "/report.csv": self._report_csv,
            "/audit.csv": self._audit_csv,
            "/settings": lambda c, q: self._page(page_settings(c)),
            "/how": lambda c, q: self._page(page_how(c)),
            "/demo": lambda c, q: self._page(page_demo(c)),
            "/dashboard": lambda c, q: redirect("/"),
        }
        self.post_routes: dict[str, Callable[[Form], Response]] = {
            "/settings/business": self.settings_business,
            "/settings/numbers": self.settings_numbers,
            "/settings/email": self.settings_email,
            "/settings/email/test": self.settings_email_test,
            "/settings/forwarding": self.settings_forwarding,
            "/setup/twilio": self.setup_twilio,
            "/setup/twilio/test": self.setup_twilio_test,
            "/setup/twilio/fix": self.setup_twilio_fix,
            "/setup/test-text": self.setup_test_text,
            "/setup/test-email": self.setup_test_email,
            "/setup/check": self.setup_check,
            "/setup/live": self.setup_live,
            "/setup/suspend": self.setup_suspend,
            "/setup/confirm-golive": self.setup_confirm_golive,
            "/wording/draft": self.wording_draft,
            "/wording/publish": self.wording_publish,
            "/wording/reset": self.wording_reset,
            "/activity/review": self.activity_review,
            "/report/email": self.report_email,
            "/demo/call": self.demo_call,
            "/demo/reply": self.demo_reply,
            "/demo/clear": self.demo_clear,
            "/privacy/erase": self.privacy_erase,
        }

    # ------------------------------------------------------------------ plumbing ---
    @staticmethod
    def _page(html_text: str) -> Response:
        return Response(200, html_text)

    def get(self, path: str, query: dict[str, str], ctx: Ctx) -> Response | None:
        handler = self.get_routes.get(path)
        return handler(ctx, query) if handler else None

    def post(self, path: str, form: Form) -> Response | None:
        handler = self.post_routes.get(path)
        return handler(form) if handler else None

    def _apply(self, updates: dict[str, Any], back: str, ok_message: str) -> Response:
        """Save profile fields, rebuild the configuration, roll back if it no longer validates."""
        store = self.app.store
        before = {k: store.profile()[k] for k in updates}
        store.save_profile(updates)
        try:
            self.app.reload()
        except ConfigError as exc:
            store.save_profile(before)
            self.app.reload()
            return redirect(back, "That change was not saved: " + "; ".join(exc.problems[:2]), "err")
        return redirect(back, ok_message)

    @property
    def _biz(self) -> Business | None:
        businesses = self.app.settings.businesses
        return businesses[0] if businesses else None

    # ------------------------------------------------------------------- settings ---
    def settings_business(self, form: Form) -> Response:
        name = _clean_text(_one(form, "business_name"), 60)
        number = to_e164(_one(form, "twilio_number"))
        owner_raw = _one(form, "owner_number")
        owner = to_e164(owner_raw) if owner_raw else ""
        email = _one(form, "owner_email")
        tz = _one(form, "timezone")
        start, end = _one(form, "hours_start"), _one(form, "hours_end")
        days = [d for d in form.get("days", []) if d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")]
        problems = []
        if not name:
            problems.append("Enter the business name.")
        if number is None:
            problems.append("The Text-Back Number is not a valid phone number.")
        if owner is None:
            problems.append("The owner's mobile number is not a valid phone number.")
        if owner and owner == number:
            problems.append("The owner's number must be different from the Text-Back Number.")
        if email and (msg := check_email(email)):
            problems.append(f"Owner's email: {msg}.")
        if tz not in TIMEZONES:
            problems.append("Choose a time zone from the list.")
        if not (HHMM_RE.match(start) and HHMM_RE.match(end) and start < end):
            problems.append("Opening time must be earlier than closing time.")
        if not days:
            problems.append("Tick at least one open day.")
        if problems:
            return redirect("/settings", " ".join(problems), "err")
        return self._apply(
            {
                "business_name": name, "twilio_number": number, "owner_number": owner or "",
                "owner_email": email, "timezone": tz, "hours_start": start, "hours_end": end,
                "days": days,
            },
            "/settings",
            "Business details saved.",
        )  # fmt: skip

    def settings_numbers(self, form: Form) -> Response:
        updates: dict[str, Any] = {}
        for key in ("test_numbers", "ignore_numbers", "blocked_numbers"):
            valid, rejected = parse_number_list(_one(form, key))
            if rejected:
                return redirect("/settings", f"These are not valid phone numbers: {', '.join(rejected[:4])}", "err")
            updates[key] = valid
        own = self.app.store.profile()["twilio_number"]
        if own in updates["blocked_numbers"] or own in updates["test_numbers"]:
            return redirect("/settings", "The Text-Back Number cannot be in these lists.", "err")
        return self._apply(updates, "/settings", "Phone lists saved.")

    def settings_forwarding(self, form: Form) -> Response:
        return self._apply(
            {
                "carrier": _clean_text(_one(form, "carrier"), 60),
                "forward_on": _one(form, "forward_on")[:600],
                "forward_off": _one(form, "forward_off")[:600],
            },
            "/setup",
            "Carrier steps saved.",
        )

    def settings_email(self, form: Form) -> Response:
        host = _clean_text(_one(form, "smtp_host"), 120)
        try:
            port = int(_one(form, "smtp_port", "587"))
        except ValueError:
            port = 0
        security = _one(form, "smtp_security", "starttls")
        sender, mine = _one(form, "smtp_from"), _one(form, "provider_email")
        problems = []
        if host and not 1 <= port <= 65535:
            problems.append("The port must be a number such as 587 or 465.")
        if security not in ("starttls", "ssl"):
            problems.append("Choose a security option.")
        for label, value in (("Send from", sender), ("Your email", mine)):
            if value and (msg := check_email(value)):
                problems.append(f"{label}: {msg}.")
        if host and not sender:
            problems.append("Enter the address emails should be sent from.")
        if problems:
            return redirect("/settings", " ".join(problems), "err")
        password = _one(form, "smtp_password")
        if password:
            self.app.store.set_secrets({"smtp_password": password[:200]})
        return self._apply(
            {
                "smtp_host": host, "smtp_port": port or 587, "smtp_security": security,
                "smtp_user": _clean_text(_one(form, "smtp_user"), 120), "smtp_from": sender,
                "provider_email": mine, "weekly_report": "weekly_report" in form,
            },
            "/settings",
            "Email settings saved. Use \"Send a test email\" to check them.",
        )  # fmt: skip

    def settings_email_test(self, form: Form) -> Response:
        profile = self.app.store.profile()
        target = (
            profile["provider_email"]
            or provider_email(self.app.store, self.app.env)
            or profile["owner_email"]
            or (self._biz.owner_email if self._biz else "")
        )
        if not self.app.mailer.config.configured:
            return redirect("/settings", "Save the email settings first.", "err")
        if not target:
            return redirect("/settings", "Add your email address first.", "err")
        ok, detail = self.app.mailer.send(target, "Test email from your text-back service", "If you can read this, email alerts work.")
        return redirect("/settings", ("Test email " + detail) if ok else "Email failed: " + detail, "ok" if ok else "err")

    # ---------------------------------------------------------------------- setup ---
    def setup_twilio(self, form: Form) -> Response:
        sid = _one(form, "account_sid")
        token = _one(form, "auth_token")
        if not SID_RE.match(sid):
            return redirect("/setup", "The Account SID should start with AC followed by 32 letters and numbers.", "err")
        if token and (len(token) < 32 or re.search(r"\s", token)):
            return redirect("/setup", "That Auth Token does not look right (it is 32 characters with no spaces).", "err")
        if not token and not self.app.store.secrets().get("twilio_auth_token"):
            return redirect("/setup", "Paste the Auth Token too.", "err")
        update = {"twilio_account_sid": sid}
        if token:
            update["twilio_auth_token"] = token
        self.app.store.set_secrets(update)
        try:
            self.app.reload()
        except ConfigError as exc:
            return redirect("/setup", "Saved, but the configuration needs attention: " + "; ".join(exc.problems[:2]), "err")
        checks = run_twilio_checks(self.app)
        save_results(self.app, checks)
        note = " (The server already has Twilio details in its environment; those take priority.)" if self.app.env.get("TWILIO_AUTH_TOKEN") else ""
        if summarize(checks) == "ok":
            return redirect("/setup", "Twilio is connected." + note)
        return redirect("/setup", "Saved. The test found something to fix: see the list below." + note, "err")

    def setup_twilio_test(self, form: Form) -> Response:
        checks = run_twilio_checks(self.app)
        save_results(self.app, checks)
        ok = summarize(checks) == "ok"
        return redirect("/setup", "Everything checks out." if ok else "Something needs fixing: see the list.", "ok" if ok else "err")

    def setup_twilio_fix(self, form: Form) -> Response:
        ok, detail = fix_webhooks(self.app)
        save_results(self.app, run_twilio_checks(self.app))
        if ok:
            self.app.db.audit_add(self.app.clock(), "provider", "webhooks_updated", detail)
        return redirect("/setup", "Twilio now points at this server." if ok else detail, "ok" if ok else "err")

    def setup_test_text(self, form: Form) -> Response:
        biz = self._biz
        if biz is None or not biz.owner_number:
            return redirect("/setup", "Add the owner's mobile number first (Business details).", "err")
        if self.app.settings.dry_run:
            return redirect("/setup", "Test mode: no real text was sent. Switch to live mode (step 4) to test with a real phone.", "err")
        status = self.app.service.send_test_alert(biz)
        if status in ("sent", "pending"):
            return redirect("/setup", f"Test text sent to {biz.owner_number}. Ask the owner if it arrived.")
        return redirect("/setup", f"The test text was not sent ({status}). Check the Twilio connection.", "err")

    def setup_test_email(self, form: Form) -> Response:
        profile = self.app.store.profile()
        owner_email = profile["owner_email"] or (self._biz.owner_email if self._biz else "")
        biz_name = profile["business_name"] or (self._biz.name if self._biz else "TextBack Service")
        if not owner_email:
            return redirect("/setup", "Add the owner's email address first (Business details).", "err")
        if not self.app.mailer.config.configured:
            return redirect("/setup", "Set up email sending first (Settings).", "err")
        ok, detail = self.app.mailer.send(owner_email, f"Test alert for {biz_name}", "If you can read this, lead emails will reach you.")
        return redirect("/setup", ("Test email " + detail) if ok else "Email failed: " + detail, "ok" if ok else "err")

    def setup_check(self, form: Form) -> Response:
        group = _one(form, "group")
        keys = GROUPS.get(group)
        if keys is None:
            return redirect("/setup", "Unknown group.", "err")
        ticked = set(form.get("done", []))
        for key in keys:
            self.app.store.set_check(key, key in ticked)
        return redirect("/setup", "Saved.")

    def setup_live(self, form: Form) -> Response:
        store = self.app.store
        if _one(form, "action") == "off":
            store.set_live(False)
            self.app.reload()
            return redirect("/setup", "Paused: back to test mode. Remember to turn off call forwarding on the phone.")
        blockers = live_blockers(self.app)
        if blockers:
            return redirect("/setup", blockers[0], "err")
        store.set_live(True)
        self.app.reload()
        if self.app.live_blocked:  # the configuration validator refused: stay safe
            reason = self.app.live_blocked[0]
            store.set_live(False)
            self.app.reload()
            return redirect("/setup", "Live mode was refused: " + reason, "err")
        return redirect("/setup", "Live mode is on. Real texts will be sent. Now do the tests below.")

    def setup_suspend(self, form: Form) -> Response:
        action = _one(form, "action")
        if action == "suspend":
            reason = _clean_text(_one(form, "reason"), 200) or "Suspended by provider"
            self.app.store.set_suspended(True, reason)
            self.app.reload()
            return redirect(
                "/setup",
                "Service suspended: callers hear the neutral message and no automated texts or owner alerts will be sent.",
            )
        self.app.store.set_suspended(False)
        self.app.reload()
        return redirect("/setup", "Service reactivated.")

    def setup_confirm_golive(self, form: Form) -> Response:
        blockers = go_live_blockers(self.app)
        if blockers:
            return redirect("/setup", blockers[0], "err")
        store = self.app.store
        now = self.app.clock()
        store.set_go_live(now)
        profile = store.profile()
        owner_email = profile["owner_email"] or (self._biz.owner_email if self._biz else "")
        biz_name = profile["business_name"] or (self._biz.name if self._biz else "")
        if owner_email and self.app.mailer.config.configured:
            day = datetime.fromtimestamp(now, self.app.settings.dashboard_timezone).strftime("%B %d, %Y")
            self.app.mailer.send_async(
                owner_email,
                f"Go-live confirmed: {biz_name}",
                f"This confirms that the missed-call text-back service for {biz_name} passed "
                f"its live test and is active as of {day}. Your 30-day evaluation period starts today.",
                bcc=self.app.audit_bcc(owner_email),
            )
            self.app.db.audit_add(now, "provider", "go_live_email_queued", f"to={owner_email}")
        return redirect("/setup", "Go-live confirmed. The 30-day evaluation has started.")

    # -------------------------------------------------------------------- wording ---
    def _fields_from_form(self, form: Form) -> dict[str, str]:
        """Fields the form did not mention keep their current draft value (never silently blanked)."""
        current = self.app.store.wording_draft()["fields"]
        return clean({wf.key: _one(form, f"f_{wf.key}") if f"f_{wf.key}" in form else current[wf.key] for wf in FIELDS})

    def wording_draft(self, form: Form) -> Response:
        fields = self._fields_from_form(form)
        enabled = "booking_enabled" in form
        url = _one(form, "booking_url")
        self.app.store.save_draft(fields, enabled, url)
        profile = self.app.store.profile()
        hours = self._biz.hours.label if self._biz else "8am-6pm"
        problems, _ = validate_wording(fields, enabled, url, profile["business_name"], hours)
        if problems:
            return redirect("/wording", f"Draft saved, but {len(problems)} {'thing needs' if len(problems) == 1 else 'things need'} fixing before it can be approved.", "err")
        return redirect("/wording", "Draft saved. Review the preview, then approve it below.")

    def wording_publish(self, form: Form) -> Response:
        store = self.app.store
        who = _clean_text(_one(form, "approved_by"), 80)
        method = _one(form, "method")
        note = _clean_text(_one(form, "note"), 200)
        draft = store.wording_draft()
        profile = store.profile()
        hours = self._biz.hours.label if self._biz else "8am-6pm"
        problems, _ = validate_wording(draft["fields"], draft["booking_enabled"], draft["booking_url"], profile["business_name"], hours)
        if not who:
            return redirect("/wording", "Enter the name of the person who approved the wording.", "err")
        if method not in METHODS:
            return redirect("/wording", "Choose how the owner approved it.", "err")
        if problems:
            return redirect("/wording", "Fix the problems listed before approving.", "err")
        store.publish_wording(who, method, note)
        self.app.reload()
        return redirect("/wording", f"Approved by {who}. This wording is now the one that is sent.")

    def wording_reset(self, form: Form) -> Response:
        self.app.store.save_draft(default_wording(), False, "")
        return redirect("/wording", "Draft reset to the standard wording.")

    # ------------------------------------------------------------ activity/report ---
    def activity_review(self, form: Form) -> Response:
        review = _one(form, "review")
        try:
            message_id = int(_one(form, "id"))
        except ValueError:
            return redirect("/activity", "Unknown reply.", "err")
        if review not in ("job", "not_job") or not self.app.db.set_review(message_id, review):
            return redirect("/activity", "That reply could not be updated.", "err")
        self.app.store.db.audit_add(self.app.clock(), "provider", "reply_reviewed", f"message {message_id} = {review}")
        return redirect("/activity", "Saved.")

    def _report_range(self, rng: str) -> tuple[float, float]:
        now = self.app.clock()
        start = self.app.store.go_live_ts()
        if rng == "eval" and start:
            return start, start + 30 * 86400
        days = 7 if rng == "7" else 30
        return now - days * 86400, now + 1

    def _report_csv(self, ctx: Ctx, query: dict[str, str]) -> Response:
        since, until = self._report_range(query.get("range", "30"))
        text = report_csv(build_report(self.app, since, until))
        return Response(200, text, "text/csv; charset=utf-8", {"Content-Disposition": 'attachment; filename="missed-call-report.csv"'})

    def _audit_csv(self, ctx: Ctx, query: dict[str, str]) -> Response:
        text = audit_csv(self.app)
        return Response(200, text, "text/csv; charset=utf-8", {"Content-Disposition": 'attachment; filename="audit-trail.csv"'})

    def report_email(self, form: Form) -> Response:
        profile = self.app.store.profile()
        owner_email = profile["owner_email"] or (self._biz.owner_email if self._biz else "")
        biz_name = profile["business_name"] or (self._biz.name if self._biz else "Missed-call text-back")
        if not owner_email or not self.app.mailer.config.configured:
            return redirect("/report", "Set up email and the owner's address first.", "err")
        rng = _one(form, "range", "30")
        since, until = self._report_range(rng)
        rep = build_report(self.app, since, until)
        data = report_csv(rep).encode()
        ok, detail = self.app.mailer.send(
            owner_email,
            f"Missed-call report: {biz_name}",
            summary_text(self.app) + "\n\nThe full list is attached.",
            [("missed-call-report.csv", data, "text/csv")],
            bcc=self.app.audit_bcc(owner_email),
        )
        if ok:
            captured = rep["stats"].get("captured", 0)
            self.app.db.audit_add(
                self.app.clock(),
                "provider",
                "report_emailed",
                f"range={rng}, to={owner_email}, captured={captured}",
            )
        return redirect("/report", ("Report " + detail) if ok else "Email failed: " + detail, "ok" if ok else "err")

    # ----------------------------------------------------------------------- demo ---
    def _ensure_demo(self) -> bool:
        profile = self.app.store.profile()
        if DEMO_NUMBER not in profile["test_numbers"]:
            self.app.store.save_profile({"test_numbers": [*profile["test_numbers"], DEMO_NUMBER]})
            self.app.reload()
        return self.app.settings.dry_run and self._biz is not None

    def demo_call(self, form: Form) -> Response:
        if not self._ensure_demo() or self._biz is None:
            return redirect("/demo", "The demo only runs in test mode with business details filled in.", "err")
        self.app.service.handle_voice({"CallSid": "CAdemo" + uuid.uuid4().hex[:20], "From": DEMO_NUMBER, "To": self._biz.twilio_number})
        return redirect("/demo", "Missed call simulated. Nothing was really sent.")

    def demo_reply(self, form: Form) -> Response:
        if not self._ensure_demo() or self._biz is None:
            return redirect("/demo", "The demo only runs in test mode with business details filled in.", "err")
        text = _clean_text(_one(form, "text"), 160)
        if not text:
            return redirect("/demo", "Type a reply first.", "err")
        self.app.service.handle_sms({"MessageSid": "SMdemo" + uuid.uuid4().hex[:20], "From": DEMO_NUMBER, "To": self._biz.twilio_number, "Body": text})
        return redirect("/demo", "Reply sent.")

    def demo_clear(self, form: Form) -> Response:
        self.app.db.delete_number(DEMO_NUMBER, include_optout=True)
        return redirect("/demo", "Demo cleared.")

    # -------------------------------------------------------------------- privacy ---
    def privacy_erase(self, form: Form) -> Response:
        number = to_e164(_one(form, "number"))
        if number is None:
            return redirect("/settings", "That is not a valid phone number.", "err")
        counts = self.app.db.delete_number(number)
        self.app.db.audit_add(self.app.clock(), "provider", "erased_person", f"{counts['calls']} calls, {counts['messages']} texts")
        return redirect("/settings", f"Erased {counts['calls']} calls and {counts['messages']} texts. The opt-out record was kept.")

    # ----------------------------------------------------------------- JSON api ---
    def api_preview(self, payload: dict[str, Any]) -> Response:
        fields = clean(payload.get("fields") or {})
        enabled = bool(payload.get("booking_enabled"))
        url = str(payload.get("booking_url") or "").strip()
        profile = self.app.store.profile()
        hours = self._biz.hours.label if self._biz else "8am-6pm"
        problems, warnings = validate_wording(fields, enabled, url, profile["business_name"], hours)
        previews = render_previews(fields, enabled, url, profile["business_name"], hours)
        data = {
            "previews": [{"label": p.label, "text": p.text, "segments": p.segments, "gsm": p.gsm} for p in previews],
            "problems": problems,
            "warnings": warnings,
        }
        return Response(200, json.dumps(data), "application/json")
