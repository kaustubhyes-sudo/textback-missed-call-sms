"""Core behaviour, independent of HTTP. Every public handler takes Twilio's form
parameters and returns TwiML, so the whole flow is unit-testable with fakes.

How calls arrive: the client's carrier forwards UNANSWERED/BUSY calls to the Text-Back Number
(conditional call-forwarding). So every call that reaches us is, by definition, a missed call.

Rules this module enforces:
  * One automatic text per missed call, and only to a mobile caller who just phoned.
  * Calls from the owner, staff, blocked numbers or withheld caller ID are never texted.
  * Calls from registered test phones are texted but never counted in reports.
  * Replies are automatic only for people who called within the reply window, except
    STOP / START / HELP, which are always honoured.
  * The booking link is sent only after the caller replies BOOK; an opt-out always wins.
  * Replies are classified so job-related inquiries are counted cleanly and alerted.
  * Webhook retries never produce a second text; loops and runaway volume are capped.
"""

from __future__ import annotations

import html
import re
import threading
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from logging import ERROR, INFO, WARNING

from .config import Business, Settings
from .db import Database
from .logging_setup import event
from .providers import SMSProvider, SendResult
from .util import mask_number, normalize_number

OPTOUT_KEYWORDS = frozenset({"stop", "stopall", "unsubscribe", "cancel", "end", "quit"})
OPTIN_KEYWORDS = frozenset({"start", "unstop"})
HELP_KEYWORDS = frozenset({"help", "info"})
OPTOUT_PHRASE_RE = re.compile(
    r"\b(stop (texting|messaging|contacting|sending|texts)|remove me|opt ?out"
    r"|do not (text|contact|message)|dont (text|contact|message))\b"
)
QUOTE_RE = re.compile(r"\b(quote|price|cost|estimate|how much)\b")
CALL_RE = re.compile(r"\bcall\b")
BOOK_RE = re.compile(r"^(book|booking|book now|book online|book it|book a move)$")
WRONG_NUMBER_RE = re.compile(r"\b(wrong (number|person)|not my number|you have the wrong)\b")

OWNER_PURPOSES = ("owner_alert", "owner_callback_alert")
BYPASS_OPTOUT_PURPOSES = frozenset({"optout_confirm"})
DETAILS_REPLY_COOLDOWN_MINUTES = 30
BOOK_LINK_COOLDOWN_HOURS = 24
SENDING_STALE_SECONDS = 300
EMPTY_TWIML = "<Response/>"
NEUTRAL_VOICE = "Sorry we missed your call. Please try again later."

LeadFn = Callable[[Business, str, str], None]  # (business, subject, body)


class BadRequest(Exception):
    """The webhook payload is missing something required (HTTP 400)."""


def twiml(inner: str) -> str:
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>{inner}</Response>'


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def normalize_keyword(body: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", body.strip().lower()).strip()


def is_optout(body: str) -> bool:
    """Exact keywords or clear phrases. 'bus stop' must NOT match (v3 used substring)."""
    kw = normalize_keyword(body)
    if kw in OPTOUT_KEYWORDS or OPTOUT_PHRASE_RE.search(kw):
        return True
    words = kw.split()
    return bool(words) and words[0] in ("stop", "unsubscribe") and len(words) <= 4


def looks_like_details(body: str) -> bool:
    """A reply with some substance (a date or address usually contains digits)."""
    text = body.strip()
    return len(text) >= 20 and any(ch.isdigit() for ch in text)


def classify_reply(body: str, booking_enabled: bool = True) -> str:
    """Label a customer's reply. Only call/book/details/quote count as captured leads
    automatically; 'other' waits for a human review; 'not_job' (wrong number) never counts."""
    lowered = body.strip().lower()
    if WRONG_NUMBER_RE.search(lowered):
        return "not_job"
    if CALL_RE.search(lowered):
        return "call"
    if booking_enabled and BOOK_RE.match(normalize_keyword(body)):
        return "book"
    if looks_like_details(body):
        return "details"
    if QUOTE_RE.search(lowered):
        return "quote"
    return "other"


class TextBackService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        provider: SMSProvider,
        clock: Callable[[], float] = time.time,
        alert_fn: Callable[[str], None] | None = None,
        lead_fn: LeadFn | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.provider = provider
        self.clock = clock
        self.alert_fn = alert_fn
        self.lead_fn = lead_fn
        self.by_number: dict[str, Business] = {b.twilio_number: b for b in settings.businesses}
        self._consecutive_failures = 0
        self._last_alert: dict[str, float] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------- helpers ---
    def _business(self, params: Mapping[str, str]) -> Business | None:
        return self.by_number.get(params.get("To", ""))

    def _in_hours(self, biz: Business) -> bool:
        now = datetime.fromtimestamp(self.clock(), biz.hours.tz)
        return now.weekday() in biz.hours.days and biz.hours.start <= now.time() < biz.hours.end

    @staticmethod
    def _require(params: Mapping[str, str], key: str) -> str:
        value = params.get(key, "")
        if not value:
            raise BadRequest(f"missing {key}")
        return value

    # --------------------------------------------------------------- voice ---
    def handle_voice(self, params: Mapping[str, str]) -> str:
        sid = self._require(params, "CallSid")
        biz = self._business(params)
        if biz is None:
            event(WARNING, "unknown_number", to=mask_number(params.get("To", "")))
            return twiml("<Say>Sorry, this number is not in service.</Say><Hangup/>")

        forwarded_from = params.get("ForwardedFrom", "")
        called_via = params.get("CalledVia", "")
        diversion = params.get("Diversion", "")
        if forwarded_from or called_via or diversion:
            event(
                INFO,
                "call_forwarded",
                business=biz.name,
                call_sid=sid,
                forwarded_from=mask_number(forwarded_from) if forwarded_from else "",
                called_via=mask_number(called_via) if called_via else "",
                diversion=diversion[:100],
            )

        now = self.clock()
        caller = params.get("From", "")
        number = normalize_number(caller)
        if not self.db.claim(f"voice:{sid}", now):
            prev = self.db.call_by_sid(sid)
            sent_ok = (
                not self.settings.dry_run
                and prev is not None
                and prev.get("kind") == "missed"
                and prev.get("sms_status") == "sent"
            )
            said = biz.render("voice_missed") if sent_ok else NEUTRAL_VOICE
            return twiml(f"<Say>{esc(said)}</Say><Hangup/>")  # webhook retry: answer the same, do nothing twice

        reason = self._ineligible_reason(biz, number)
        if biz.suspended:
            self.db.add_call(now, biz.twilio_number, sid, caller, "ignored", reason="suspended")
            event(INFO, "call_suspended", business=biz.name, call_sid=sid)
            return twiml(f"<Say>{esc(NEUTRAL_VOICE)}</Say><Hangup/>")

        if reason or number is None:
            self.db.add_call(now, biz.twilio_number, sid, caller, "ignored", reason=reason)
            event(INFO, "call_ignored", business=biz.name, call_sid=sid, reason=reason)
            return twiml(f"<Say>{esc(NEUTRAL_VOICE)}</Say><Hangup/>")

        call_id = self.db.add_call(
            now, biz.twilio_number, sid, number, "missed", is_test=number in biz.test_numbers
        )
        result = self._text_back(biz, number, call_id)
        updates: dict[str, str] = {"sms_status": result}
        if result == "skipped_landline":
            updates["reason"] = "landline"  # not a mobile number: not an Eligible Missed Call
        self.db.update_call(call_id, **updates)
        event(INFO, "missed_call", business=biz.name, call_sid=sid, caller=mask_number(number), sms=result)
        # Only promise that a text was sent when live delivery actually succeeded (status == "sent").
        said = biz.render("voice_missed") if (not self.settings.dry_run and result == "sent") else NEUTRAL_VOICE
        return twiml(f"<Say>{esc(said)}</Say><Hangup/>")

    @staticmethod
    def _ineligible_reason(biz: Business, number: str | None) -> str:
        if number is None:
            return "no_caller_id"
        if number == biz.twilio_number:
            return "own_number"
        if number == biz.owner_number or number in biz.ignore_numbers:
            return "internal"
        if number in biz.blocked_numbers:
            return "blocked"
        return ""

    def _text_back(self, biz: Business, number: str, call_id: int) -> str:
        key = "missed_call" if self._in_hours(biz) else "missed_call_after_hours"
        # Allow registered test/demo phones to run back-to-back direct + forwarded checks without the 60m customer cooldown;
        # the per-number hourly SMS cap in send_sms still protects against retry/forwarding loops.
        cooldown = 0 if number in biz.test_numbers else self.settings.limits.missed_call_cooldown_minutes
        return self.send_sms(
            biz,
            number,
            biz.render(key),
            purpose="missed_call",
            cooldown_minutes=cooldown,
            call_id=call_id,
        )

    # ----------------------------------------------------------------- sms ---
    def handle_sms(self, params: Mapping[str, str]) -> str:
        sid = self._require(params, "MessageSid")
        biz = self._business(params)
        if biz is None:
            event(WARNING, "unknown_number", to=mask_number(params.get("To", "")))
            return EMPTY_TWIML
        now = self.clock()
        if not self.db.claim(f"sms:{sid}", now):
            return EMPTY_TWIML  # replay
        sender = params.get("From", "")
        body = params.get("Body", "") or ""
        number = normalize_number(sender)
        if number is None or number in (biz.twilio_number, biz.owner_number):
            self._log_inbound(biz, now, sender, body, sid, "ignored")
            return EMPTY_TWIML  # withheld/invalid sender, or our own numbers (loop)

        # 1) Opt-out, opt-in and HELP are honoured for anyone, always, and first.
        if is_optout(body):
            self._log_inbound(biz, now, sender, body, sid, "optout")
            self.db.add_optout(biz.twilio_number, number, now)
            event(INFO, "optout", business=biz.name, number=mask_number(number))
            if self.settings.optout_confirmation:
                self.send_sms(biz, number, biz.render("sms_optout"), "optout_confirm")
            return EMPTY_TWIML
        keyword = normalize_keyword(body)
        if keyword in OPTIN_KEYWORDS or (
            keyword == "yes" and self.db.is_opted_out(biz.twilio_number, number)
        ):
            self._log_inbound(biz, now, sender, body, sid, "optin")
            self.db.remove_optout(biz.twilio_number, number)
            self.send_sms(biz, number, biz.render("sms_optin"), "optin_confirm")
            return EMPTY_TWIML
        if keyword in HELP_KEYWORDS:
            self._log_inbound(biz, now, sender, body, sid, "help")
            self.send_sms(biz, number, biz.render("sms_help"), "help")
            return EMPTY_TWIML

        # 2) Blocked numbers or suspended service get no business replies or owner alerts.
        if number in biz.blocked_numbers:
            self._log_inbound(biz, now, sender, body, sid, "blocked")
            return EMPTY_TWIML
        if biz.suspended:
            self._log_inbound(biz, now, sender, body, sid, "suspended")
            event(INFO, "sms_ignored_suspended", business=biz.name, number=mask_number(number))
            return EMPTY_TWIML

        # 3) Automatic replies only go to people who called us recently.
        window = self.settings.reply_window_hours * 3600
        if not self.db.has_recent_eligible_call(biz.twilio_number, number, now - window):
            self._log_inbound(biz, now, sender, body, sid, "unsolicited")
            event(INFO, "unsolicited_text", business=biz.name, number=mask_number(number))
            self._alert_owner(
                biz,
                f"[{biz.name}] Text from {number} (no recent call, so no automatic reply "
                f"was sent): {body.strip()[:100]}",
                subject=f"Text from {number} (no automatic reply sent)",
            )
            return EMPTY_TWIML

        # 4) A real reply to a missed call.
        label = classify_reply(body, booking_enabled=bool(biz.booking_url))
        self._log_inbound(biz, now, sender, body, sid, label)
        self._respond(biz, number, body, label)
        return EMPTY_TWIML

    def _log_inbound(
        self, biz: Business, now: float, sender: str, body: str, sid: str, label: str
    ) -> None:
        self.db.add_message(
            now,
            biz.twilio_number,
            "in",
            sender,
            body[:500],
            "inbound",
            "received",
            provider_sid=sid,
            classification=label,
        )

    def _respond(self, biz: Business, number: str, body: str, label: str) -> None:
        limits = self.settings.limits
        snippet = body.strip()[:100]
        if label == "not_job":
            return
        if label == "call":
            self.send_sms(biz, number, biz.render("sms_call_requested"), "call_requested")
            self._alert_owner(
                biz,
                f"[{biz.name}] {number} asked for a callback.",
                "owner_callback_alert",
                subject=f"Callback requested by {number}",
            )
        elif label == "book":
            self.send_sms(
                biz,
                number,
                biz.render("sms_book"),
                "book_link",
                cooldown_minutes=BOOK_LINK_COOLDOWN_HOURS * 60,
            )
            self._alert_owner(
                biz,
                f"[{biz.name}] {number} asked for the booking link.",
                subject=f"{number} asked for your booking link",
            )
        elif label == "details":
            self.send_sms(
                biz,
                number,
                biz.render("sms_details_received"),
                "details",
                cooldown_minutes=DETAILS_REPLY_COOLDOWN_MINUTES,
            )
            self._alert_owner(
                biz,
                f"[{biz.name}] New lead {number}: {snippet}",
                subject=f"New lead from {number}",
            )
        elif label == "quote":
            self.send_sms(biz, number, biz.render("sms_quote"), "quote_keyword")
            self._alert_owner(
                biz,
                f"[{biz.name}] {number} asked about price/quote: {snippet}",
                subject=f"Quote inquiry from {number}",
            )
        else:
            self.send_sms(
                biz,
                number,
                biz.render("sms_default"),
                "default",
                cooldown_minutes=limits.default_reply_cooldown_hours * 60,
            )
            self._alert_owner(
                biz, f"[{biz.name}] Text from {number}: {snippet}", subject=f"Text from {number}"
            )

    def handle_sms_status(self, params: Mapping[str, str]) -> str:
        """Twilio delivery receipts: record delivered/undelivered, and learn about landlines."""
        sid = params.get("MessageSid", "")
        status = params.get("MessageStatus", "")
        row = self.db.message_by_sid(sid) if sid else None
        if row is None or status not in ("sent", "delivered", "undelivered", "failed"):
            return EMPTY_TWIML
        code = params.get("ErrorCode", "")
        fields: dict[str, object] = {"delivery": status, "updated_ts": self.clock()}
        if code:
            fields["error"] = f"delivery error {code}"[:200]
        self.db.update_message(row["id"], **fields)
        from .providers import LANDLINE_CODES  # local import keeps module graph simple

        if status in ("undelivered", "failed") and code.isdigit() and int(code) in LANDLINE_CODES:
            if row.get("call_id"):
                self.db.update_call(row["call_id"], reason="landline", sms_status="landline")
        return EMPTY_TWIML

    # ------------------------------------------------------------- alerts out ---
    def _alert_owner(
        self,
        biz: Business,
        text: str,
        purpose: str = "owner_alert",
        subject: str = "",
    ) -> None:
        """Tell the owner about a lead on every channel they set up (text and email)."""
        if biz.owner_number:
            try:
                self.send_sms(biz, biz.owner_number, text, purpose)
            except Exception as exc:
                event(WARNING, "owner_alert_sms_failed", business=biz.name, error=str(exc)[:200])
        if self.lead_fn and biz.owner_email and not self.settings.dry_run:
            try:
                stamp = datetime.fromtimestamp(self.clock(), biz.hours.tz).strftime("%a %b %d, %I:%M %p")
                self.lead_fn(
                    biz,
                    f"[{biz.name}] {subject or 'Update'}",
                    f"{text}\n\nTime: {stamp}\nThis is an automatic message from your missed-call "
                    "text-back service.",
                )
            except Exception as exc:
                event(WARNING, "owner_alert_email_failed", business=biz.name, error=str(exc)[:200])

    def send_test_alert(self, biz: Business) -> str:
        """A real text to the owner's own phone, used during setup."""
        if not biz.owner_number:
            return "skipped_invalid"
        return self.send_sms(
            biz,
            biz.owner_number,
            f"[{biz.name}] Test alert from your missed-call text-back service. If you can read "
            "this, lead alerts will reach you. Please save this number as a contact.",
            "owner_alert",
        )

    # ------------------------------------------------------------- sending ---
    def send_sms(
        self,
        biz: Business,
        to: str,
        body: str,
        purpose: str,
        cooldown_minutes: int = 0,
        call_id: int | None = None,
    ) -> str:
        """Apply every guard, record the outcome, and attempt delivery. Returns the status."""
        now = self.clock()
        limits = self.settings.limits
        number = normalize_number(to)

        def skip(status: str) -> str:
            self.db.add_message(
                now, biz.twilio_number, "out", to, body[:500], purpose, status, call_id=call_id
            )
            event(
                INFO,
                "sms_skipped",
                business=biz.name,
                call_id=call_id,
                to=mask_number(to),
                purpose=purpose,
                status=status,
            )
            return status

        if number is None:
            return skip("skipped_invalid")
        if biz.suspended and purpose not in BYPASS_OPTOUT_PURPOSES:
            return skip("skipped_suspended")
        if number == biz.twilio_number:
            return skip("skipped_loop")
        if purpose not in BYPASS_OPTOUT_PURPOSES and self.db.is_opted_out(
            biz.twilio_number, number
        ):
            return skip("skipped_optout")
        if cooldown_minutes and self.db.count_out(
            biz.twilio_number, now - cooldown_minutes * 60, number, (purpose,)
        ):
            return skip("skipped_cooldown")
        if purpose in OWNER_PURPOSES:
            if (
                self.db.count_out(biz.twilio_number, now - 3600, number, OWNER_PURPOSES)
                >= limits.owner_alerts_per_hour
            ):
                return skip("skipped_cap")
        elif (
            self.db.count_out(biz.twilio_number, now - 3600, number)
            >= limits.max_sms_per_number_per_hour
        ):
            event(WARNING, "loop_guard", business=biz.name, number=mask_number(number))
            return skip("skipped_loop")
        if self.db.count_out(biz.twilio_number, now - 86400) >= limits.daily_send_cap_per_business:
            self._alert(
                f"{biz.name}: daily send cap ({limits.daily_send_cap_per_business}) reached; "
                "texts are paused until the 24h window clears.",
                "daily_cap",
            )
            return skip("skipped_cap")
        if (
            purpose not in BYPASS_OPTOUT_PURPOSES
            and limits.monthly_send_cap_per_business > 0
            and self.db.count_out(biz.twilio_number, now - 30 * 86400)
            >= limits.monthly_send_cap_per_business
        ):
            msg = (
                f"{biz.name}: 30-day outbound send limit ({limits.monthly_send_cap_per_business} "
                "automated texts) reached; automated replies are paused for review."
            )
            if self._alert(msg, "monthly_cap"):
                self.db.audit_add(now, "system", "monthly_send_cap", msg)
            return skip("skipped_cap")

        message_id = self.db.add_message(
            now, biz.twilio_number, "out", number, body, purpose, "sending", call_id=call_id
        )
        event(
            INFO,
            "sms_send_start",
            business=biz.name,
            to=mask_number(number),
            purpose=purpose,
            message_id=message_id,
        )
        return self._attempt(message_id, biz, number, body, attempts=0)

    def _attempt(
        self, message_id: int, biz: Business, number: str, body: str, attempts: int
    ) -> str:
        try:
            result = self.provider.send(biz.twilio_number, number, body)
        except Exception as exc:
            result = SendResult("error", detail=f"{type(exc).__name__}: {exc}"[:500])
        attempts += 1
        if result.status in ("sent", "dry_run"):
            self.db.update_message(
                message_id,
                status=result.status,
                provider_sid=result.provider_sid,
                attempts=attempts,
                next_attempt_ts=None,
                error="",
                updated_ts=self.clock(),
            )
            with self._lock:
                self._consecutive_failures = 0
            event(
                INFO,
                "sms_sent",
                business=biz.name,
                to=mask_number(number),
                status=result.status,
                sid=result.provider_sid,
                attempts=attempts,
            )
            return result.status
        if result.status == "opted_out":  # Twilio blocked it: sync our list
            self.db.add_optout(biz.twilio_number, number, self.clock())
            self.db.update_message(
                message_id,
                status="skipped_optout",
                attempts=attempts,
                error=result.detail,
                updated_ts=self.clock(),
            )
            event(WARNING, "sms_opted_out", business=biz.name, to=mask_number(number), detail=result.detail)
            return "skipped_optout"
        if result.status == "landline":  # not a mobile number: no text, no retry, not an alarm
            self.db.update_message(
                message_id,
                status="skipped_landline",
                attempts=attempts,
                error=result.detail,
                updated_ts=self.clock(),
            )
            event(INFO, "sms_landline", business=biz.name, to=mask_number(number), detail=result.detail)
            return "skipped_landline"

        self._note_failure(result.detail)
        if result.status == "retry" and attempts < self.settings.limits.max_send_attempts:
            delay = min(60 * 2 ** (attempts - 1), 3600)  # 1m, 2m, 4m ... capped at 1h
            self.db.update_message(
                message_id,
                status="pending",
                attempts=attempts,
                next_attempt_ts=self.clock() + delay,
                error=result.detail,
                updated_ts=self.clock(),
            )
            event(
                WARNING,
                "sms_retry",
                business=biz.name,
                to=mask_number(number),
                attempt=attempts,
                delay=delay,
                error=result.detail,
            )
            return "pending"
        self.db.update_message(
            message_id,
            status="failed",
            attempts=attempts,
            next_attempt_ts=None,
            error=result.detail,
            updated_ts=self.clock(),
        )
        event(
            ERROR,
            "sms_failed",
            business=biz.name,
            to=mask_number(number),
            code=result.error_code,
            error=result.detail,
        )
        return "failed"

    def process_pending(self) -> int:
        """Retry due messages. Called by the background worker (and directly by tests)."""
        now = self.clock()
        self.db.fail_stale_sending(now - SENDING_STALE_SECONDS, now)
        handled = 0
        for row in self.db.due_pending(now):
            biz = self.by_number.get(row["business_number"])
            if biz is None:
                self.db.update_message(
                    row["id"], status="failed", error="unknown business", updated_ts=now
                )
                continue
            if row["purpose"] not in BYPASS_OPTOUT_PURPOSES and self.db.is_opted_out(
                biz.twilio_number, row["number"]
            ):
                self.db.update_message(row["id"], status="skipped_optout")
                continue
            self.db.update_message(row["id"], status="sending")
            self._attempt(row["id"], biz, row["number"], row["body"], row["attempts"])
            handled += 1
        return handled

    # -------------------------------------------------------------- alerts ---
    def _note_failure(self, detail: str) -> None:
        with self._lock:
            self._consecutive_failures += 1
            count = self._consecutive_failures
        if count >= self.settings.limits.alert_after_failures:
            self._alert(
                f"SMS sending is failing ({count} consecutive failures). Last error: {detail}",
                "send_failures",
            )

    def _alert(self, message: str, key: str) -> bool:
        """Tell the PROVIDER (not the client) something needs attention. Returns True when newly emitted."""
        now = self.clock()
        with self._lock:
            last = self._last_alert.get(key)
            if last is not None and now - last < 3600:
                return False  # at most one alert per hour per problem
            self._last_alert[key] = now
        event(ERROR, "alert", key=key, message=message)
        if self.alert_fn:
            self.alert_fn(message)
        return True
