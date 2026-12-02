"""Settings the web interface edits: business profile, wording, approvals, checklist, secrets.

Plain settings live in the SQLite `kv` table. Secrets (Twilio token, email password) live in a
separate file that only the service account can read; they are never written to the database,
logs, backups of the database, or shown again after saving.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets as pysecrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .db import Database
from .wording import FIELD_KEYS, clean, default_wording

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PROFILE_DEFAULTS: dict[str, Any] = {
    "business_name": "",
    "twilio_number": "",
    "owner_number": "",
    "owner_email": "",
    "provider_email": "",
    "timezone": "America/Vancouver",
    "hours_start": "08:00",
    "hours_end": "18:00",
    "days": list(DAYS),
    "test_numbers": [],
    "ignore_numbers": [],
    "blocked_numbers": [],
    "carrier": "",
    "forward_on": "",
    "forward_off": "",
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_security": "starttls",
    "smtp_user": "",
    "smtp_from": "",
    "weekly_report": False,
}
SECRET_KEYS = frozenset({"twilio_account_sid", "twilio_auth_token", "smtp_password"})

# Manual confirmations the provider ticks during setup. Each is recorded with a timestamp.
CHECKLIST: tuple[tuple[str, str], ...] = (
    ("alert_text_received", "The owner received the test text alert on their phone"),
    ("number_saved", "The owner saved the Text-Back Number as a contact (stops iPhone filtering it)"),
    ("alert_email_received", "The owner received the test email"),
    ("forwarding_done", "Carrier call-forwarding is switched on (no-answer and busy)"),
    ("test_call_text", "A test call from another phone got the automatic text"),
    ("test_book", "Replying BOOK to that text returned the booking link (skip if no booking link)"),
    ("test_stop", "Replying STOP stopped the texts and sent the confirmation"),
    ("shutoff_given", "The owner has written steps to switch forwarding off"),
)
METHODS = ("in person", "email", "text message", "phone call")


class Store:
    def __init__(self, db: Database, data_dir: Path, clock: Callable[[], float]) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self.clock = clock

    # ----------------------------------------------------------------- json kv ---
    def _get(self, key: str, default: Any) -> Any:
        raw = self.db.kv_get(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    def _set(self, key: str, value: Any) -> None:
        self.db.kv_set(key, json.dumps(value, sort_keys=True), self.clock())

    # ----------------------------------------------------------------- profile ---
    def profile(self) -> dict[str, Any]:
        saved = self._get("profile", {})
        return {**PROFILE_DEFAULTS, **{k: v for k, v in saved.items() if k in PROFILE_DEFAULTS}}

    def save_profile(self, updates: dict[str, Any], actor: str = "provider") -> dict[str, Any]:
        current = self.profile()
        changed = {k: v for k, v in updates.items() if k in PROFILE_DEFAULTS and current[k] != v}
        if changed:
            self._set("profile", {**current, **changed})
            self.db.audit_add(
                self.clock(), actor, "settings_changed", "fields: " + ", ".join(sorted(changed))
            )
        return changed

    # ----------------------------------------------------------------- wording ---
    @staticmethod
    def _wording_blob(fields: dict[str, Any], enabled: bool, url: str) -> dict[str, Any]:
        return {"fields": clean(fields), "booking_enabled": bool(enabled), "booking_url": url}

    def wording_published(self) -> dict[str, Any] | None:
        blob = self._get("wording_published", None)
        return self._wording_blob(**blob) if blob else None

    def wording_draft(self) -> dict[str, Any]:
        blob = self._get("wording_draft", None)
        if blob:
            return self._wording_blob(**blob)
        return self.wording_published() or self._wording_blob(default_wording(), False, "")

    def save_draft(
        self, fields: dict[str, Any], booking_enabled: bool, booking_url: str, actor: str = "provider"
    ) -> None:
        self._set(
            "wording_draft",
            {"fields": clean(fields), "enabled": booking_enabled, "url": booking_url},
        )
        self.db.audit_add(self.clock(), actor, "wording_draft_saved")

    def publish_wording(
        self, approved_by: str, method: str, note: str, actor: str = "provider"
    ) -> int:
        """Make the draft the wording that is actually sent, and keep the approval on record."""
        draft = self.wording_draft()
        snapshot = {
            "fields": draft["fields"],
            "enabled": draft["booking_enabled"],
            "url": draft["booking_url"],
        }
        self._set("wording_published", snapshot)
        self._set("wording_draft", snapshot)
        entry = self.db.wording_add(
            self.clock(), approved_by, method, note, json.dumps(snapshot, sort_keys=True)
        )
        self.db.audit_add(self.clock(), actor, "wording_published", f"approved by {approved_by}")
        return entry

    def draft_differs(self) -> bool:
        published = self.wording_published()
        return published is None or published != self.wording_draft()

    @staticmethod
    def snapshot_fields(snapshot_json: str) -> dict[str, str]:
        data = json.loads(snapshot_json)
        return {k: data.get("fields", {}).get(k, "") for k in FIELD_KEYS}

    # ----------------------------------------------------------------- secrets ---
    @property
    def secrets_path(self) -> Path:
        return self.data_dir / "secrets.json"

    def secrets(self) -> dict[str, str]:
        try:
            data = json.loads(self.secrets_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return {k: str(v) for k, v in data.items() if k in SECRET_KEYS}

    def _write_secrets(self, data: dict[str, str]) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.secrets_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh)
        os.replace(tmp, self.secrets_path)
        os.chmod(self.secrets_path, 0o600)

    def set_secrets(self, updates: dict[str, str], actor: str = "provider") -> None:
        accepted = {k: v for k, v in updates.items() if k in SECRET_KEYS}
        self._write_secrets({**self.secrets(), **accepted})
        self.db.audit_add(self.clock(), actor, "credentials_saved", ", ".join(sorted(accepted)))

    def clear_secrets(self, keys: set[str], actor: str = "provider") -> None:
        self._write_secrets({k: v for k, v in self.secrets().items() if k not in keys})
        self.db.audit_add(self.clock(), actor, "credentials_removed", ", ".join(sorted(keys)))

    # --------------------------------------------------------------- checklist ---
    def checklist(self) -> dict[str, float]:
        return {k: float(v) for k, v in self._get("checklist", {}).items()}

    def set_check(self, key: str, done: bool, actor: str = "provider") -> None:
        if key not in dict(CHECKLIST):
            raise KeyError(key)
        state = self.checklist()
        if done:
            state[key] = state.get(key) or self.clock()
        else:
            state.pop(key, None)
        self._set("checklist", state)
        self.db.audit_add(self.clock(), actor, "checklist", f"{key}={'done' if done else 'undone'}")

    # ---------------------------------------------------------------- live mode ---
    def live_override(self) -> bool | None:
        """None when never toggled in UI; explicit True/False once saved via UI."""
        raw = self.db.kv_get("live")
        if raw is None:
            return None
        try:
            return bool(json.loads(raw))
        except json.JSONDecodeError:
            return None

    def is_live(self) -> bool:
        return bool(self._get("live", False))

    def set_live(self, live: bool, actor: str = "provider") -> None:
        self._set("live", live)
        self.db.audit_add(self.clock(), actor, "live_on" if live else "live_off")

    def is_suspended(self) -> bool:
        return bool(self._get("suspended", False))

    def suspended_reason(self) -> str:
        return str(self._get("suspended_reason", ""))

    def set_suspended(self, suspended: bool, reason: str = "", actor: str = "provider") -> None:
        clean_reason = reason.strip()[:200]
        self._set("suspended", bool(suspended))
        self._set("suspended_reason", clean_reason if suspended else "")
        action = "service_suspended" if suspended else "service_reactivated"
        self.db.audit_add(self.clock(), actor, action, clean_reason)

    def go_live_ts(self) -> float | None:
        value = self._get("go_live_ts", None)
        return float(value) if value else None

    def set_go_live(self, ts: float | None, actor: str = "provider") -> None:
        self._set("go_live_ts", ts)
        self.db.audit_add(self.clock(), actor, "go_live_confirmed" if ts else "go_live_cleared")

    # ------------------------------------------------------------ misc records ---
    def last_checks(self) -> dict[str, Any]:
        return dict(self._get("last_checks", {}))

    def save_checks(self, data: dict[str, Any]) -> None:
        self._set("last_checks", data)

    def get_flag(self, key: str, default: float = 0.0) -> float:
        return float(self._get(f"flag:{key}", default))

    def set_flag(self, key: str, value: float) -> None:
        self._set(f"flag:{key}", value)

    def csrf_token(self, user: str) -> str:
        raw = self._get("csrf_secret", None)
        if not raw:
            raw = pysecrets.token_hex(32)
            self._set("csrf_secret", raw)
        return hmac.new(bytes.fromhex(raw), user.encode(), hashlib.sha256).hexdigest()
