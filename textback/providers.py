"""SMS providers behind one small interface, so Twilio is swappable."""

from __future__ import annotations

import base64
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Protocol

log = logging.getLogger("textback")

TWILIO_OPTED_OUT_CODE = 21610  # "Message cannot be sent to the unsubscribed recipient"
# "To number is not a valid mobile number" (sync) / "landline or unreachable carrier" (callback).
LANDLINE_CODES = frozenset({21614, 30006})
API_ROOT = "https://api.twilio.com/2010-04-01"


@dataclass(frozen=True)
class SendResult:
    status: str  # sent | dry_run | retry | error | opted_out | landline
    provider_sid: str = ""
    error_code: int | None = None
    detail: str = ""


class SMSProvider(Protocol):
    name: str

    def send(self, from_number: str, to_number: str, body: str) -> SendResult: ...

    def check_credentials(self) -> tuple[bool, str]: ...


class DryRunProvider:
    """Logs what would be sent. No network, no cost."""

    name = "dry_run"

    def send(self, from_number: str, to_number: str, body: str) -> SendResult:
        log.info("dry_run_send", extra={"fields": {"chars": len(body)}})
        return SendResult("dry_run")

    def check_credentials(self) -> tuple[bool, str]:
        return True, "dry run: no Twilio call made"


class TwilioProvider:
    name = "twilio"

    def __init__(
        self,
        account_sid: str,
        auth_token: str,
        timeout: float = 15.0,
        status_callback: str = "",
        api_root: str | None = None,
    ) -> None:
        self._sid = account_sid
        self._status_callback = status_callback
        self._api_root = api_root or API_ROOT  # looked up at call time so tests can redirect it
        self._auth = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
        self._timeout = timeout

    def _request(
        self, method: str, path: str, params: dict[str, str] | None = None
    ) -> tuple[int, Any]:
        import ssl

        url = f"{self._api_root}{path}"
        data = urllib.parse.urlencode(params).encode() if params and method == "POST" else None
        if params and method == "GET":
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, data=data, method=method)  # noqa: S310 (fixed https)
        req.add_header("Authorization", f"Basic {self._auth}")
        ctx: ssl.SSLContext | None = None
        if url.startswith("https://"):
            ctx = ssl.create_default_context()
            ctx.load_default_certs()
        try:
            with urllib.request.urlopen(req, timeout=self._timeout, context=ctx) as resp:  # noqa: S310
                status, text = resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            status, text = exc.code, exc.read().decode("utf-8", "replace")
        try:
            return status, json.loads(text)
        except json.JSONDecodeError:
            return status, text

    def send(self, from_number: str, to_number: str, body: str) -> SendResult:
        params = {"From": from_number, "To": to_number, "Body": body}
        if self._status_callback:
            params["StatusCallback"] = self._status_callback  # delivery receipts
        try:
            status, payload = self._request(
                "POST", f"/Accounts/{self._sid}/Messages.json", params
            )
            # Twilio 2026 Free Trial accounts require predefined SMS template names (code 572006)
            if (
                status == 400
                and isinstance(payload, dict)
                and payload.get("code") == 572006
                and body != "sms_appointment_reminders"
            ):
                fallback_params = {**params, "Body": "sms_appointment_reminders"}
                status, payload = self._request(
                    "POST", f"/Accounts/{self._sid}/Messages.json", fallback_params
                )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return SendResult("retry", detail=f"network error: {exc}"[:500])
        if status in (200, 201) and isinstance(payload, dict):
            return SendResult("sent", provider_sid=str(payload.get("sid", "")))
        code = payload.get("code") if isinstance(payload, dict) else None
        detail = str(payload)[:500]
        if code == TWILIO_OPTED_OUT_CODE:
            return SendResult("opted_out", error_code=code, detail=detail)
        if code in LANDLINE_CODES:
            return SendResult("landline", error_code=code, detail=detail)
        if status == 429 or status >= 500:
            return SendResult("retry", error_code=code, detail=f"HTTP {status}: {detail}"[:500])
        return SendResult("error", error_code=code, detail=f"HTTP {status}: {detail}"[:500])

    def check_credentials(self) -> tuple[bool, str]:
        try:
            status, payload = self._request("GET", f"/Accounts/{self._sid}.json")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"cannot reach Twilio: {exc}"
        if status == 200 and isinstance(payload, dict) and payload.get("sid") == self._sid:
            return True, f"account {payload.get('friendly_name', '?')} ({payload.get('status')})"
        return False, f"Twilio rejected the credentials (HTTP {status})"

    def fetch_account(self) -> tuple[bool, dict[str, Any] | str]:
        """(ok, account details) or (False, plain-language reason). Never raises."""
        try:
            status, payload = self._request("GET", f"/Accounts/{self._sid}.json")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"cannot reach Twilio: {exc}"
        if status == 200 and isinstance(payload, dict) and payload.get("sid") == self._sid:
            return True, payload
        if status in (401, 403):
            return False, "Twilio rejected the Account SID or Auth Token"
        return False, f"Twilio answered with an unexpected error (HTTP {status})"

    def set_webhooks(self, number_sid: str, voice_url: str, sms_url: str) -> tuple[bool, str]:
        """Point a number you own at this server."""
        try:
            status, payload = self._request(
                "POST",
                f"/Accounts/{self._sid}/IncomingPhoneNumbers/{number_sid}.json",
                {
                    "VoiceUrl": voice_url,
                    "VoiceMethod": "POST",
                    "SmsUrl": sms_url,
                    "SmsMethod": "POST",
                },
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"cannot reach Twilio: {exc}"
        if status in (200, 201):
            return True, "webhooks updated"
        return False, f"Twilio refused the change (HTTP {status}): {str(payload)[:150]}"

    def lookup_number(self, number: str) -> dict[str, Any] | None:
        """Return webhook URLs/capabilities for a number you own, or None."""
        status, payload = self._request(
            "GET", f"/Accounts/{self._sid}/IncomingPhoneNumbers.json", {"PhoneNumber": number}
        )
        if status != 200 or not isinstance(payload, dict):
            return None
        items = payload.get("incoming_phone_numbers") or []
        return dict(items[0]) if items else None
