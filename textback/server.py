"""HTTP layer: authentication, size limits, routing, health. Logic lives in service.py."""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging import INFO, WARNING
from pathlib import Path
from typing import Any
from urllib.parse import SplitResult, parse_qs, parse_qsl, urlsplit

from . import __version__
from .admin import Admin, Response
from .checks import probe_url
from .config import Business, ConfigError, Settings, parse_settings
from .db import Database
from .logging_setup import event
from .mailer import Mailer
from .providers import DryRunProvider, SMSProvider, TwilioProvider
from .runtime import effective_env, effective_raw, provider_email, smtp_config
from .security import AuthThrottle, check_basic_auth, valid_signature
from .service import BadRequest, TextBackService
from .store import Store
from .ui_base import Ctx

WEBHOOK_ROUTES = frozenset(
    {"/voice", "/sms", "/sms-status", "/webhook/voice", "/webhook/sms", "/webhook/sms-status"}
)
DEEP_HEALTH_TTL = 60.0


def make_webhook_alert(url: str) -> Callable[[str], None]:
    """POST {"text": ...} to a Slack/Discord/ntfy-style webhook, off the request thread."""

    def post(message: str) -> None:
        req = urllib.request.Request(  # noqa: S310 (https enforced by config validation)
            url,
            data=json.dumps({"text": message}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5).close()  # noqa: S310
        except OSError as exc:
            event(WARNING, "alert_delivery_failed", error=str(exc))

    return lambda message: threading.Thread(target=post, args=(message,), daemon=True).start()


class App:
    """Wires settings, storage, provider and service together, and rebuilds them when the
    web interface changes a setting (no restart needed)."""

    def __init__(
        self,
        settings: Settings,
        provider: SMSProvider | None = None,
        clock: Callable[[], float] = time.time,
        alert_fn: Callable[[str], None] | None = None,
        db_path: str | Path | None = None,
        runtime: Mapping[str, Any] | None = None,
        env: Mapping[str, str] | None = None,
        base_dir: Path | None = None,
    ) -> None:
        """runtime: the raw config.json dict. When given, the business and credentials come
        from the web interface's settings and `settings` is only the first-boot fallback."""
        self.clock = clock
        self.env: dict[str, str] = dict(env if env is not None else os.environ)
        db_target = Path(db_path or settings.data_dir / "textback.sqlite3")
        # Production replication layer: Litestream in container.
        # replica.py is for Windows/local-dev only and gated OFF by default in production/container.
        # To enable replica.py for local development/testing, set ENABLE_PYTHON_REPLICA=true.
        enable_python_replica = (
            self.env.get("ENABLE_PYTHON_REPLICA") or os.environ.get("ENABLE_PYTHON_REPLICA", "")
        ).lower() in ("1", "true", "yes")
        replica_bucket = self.env.get("GCS_REPLICA_BUCKET") or os.environ.get("GCS_REPLICA_BUCKET")
        self.replica_mgr = None
        if enable_python_replica and replica_bucket and str(db_target) != ":memory:":
            from textback.replica import ReplicationManager, restore_from_gcs

            restore_from_gcs(db_target, replica_bucket)
            self.replica_mgr = ReplicationManager(db_target, replica_bucket)
        self.db = Database(db_target)
        if self.replica_mgr is not None:
            self.db.on_change = self.replica_mgr.trigger_sync
            self.db._on_close = self.replica_mgr.sync_now
        self.store = Store(self.db, settings.data_dir, clock)
        self.throttle = AuthThrottle(clock=clock)
        self.base_raw: dict[str, Any] | None = dict(runtime) if runtime is not None else None
        self.base_dir = Path(base_dir) if base_dir else settings.data_dir.parent
        self._fixed_provider = provider
        self._fixed_alert = alert_fn
        self.twilio_factory: Callable[[str, str], TwilioProvider] = (
            lambda sid, token: TwilioProvider(sid, token)
        )
        self.url_probe: Callable[[str], tuple[bool, str]] = probe_url
        self.live_blocked: list[str] = []
        self.settings = settings
        self._deep: tuple[float, bool, str] | None = None
        self.reload()

    # ------------------------------------------------------------ assembling ---
    @property
    def base_url(self) -> str:
        return self.settings.public_base_url

    @property
    def base_settings_password(self) -> str:
        return self.settings.dashboard_password

    def twilio_client(self) -> TwilioProvider | None:
        env = effective_env(self.env, self.store) if self.base_raw is not None else self.env
        sid = env.get("TWILIO_ACCOUNT_SID") or self.settings.twilio_account_sid
        token = env.get("TWILIO_AUTH_TOKEN") or self.settings.twilio_auth_token
        if not sid or not token:
            return None
        return self.twilio_factory(sid, token)

    def reload(self) -> None:
        """Rebuild settings, provider and service from the saved interface settings."""
        self.live_blocked = []
        if self.base_raw is not None:
            env = effective_env(self.env, self.store)
            raw = effective_raw(self.base_raw, self.store, self.env)
            try:
                self.settings = parse_settings(raw, env, self.base_dir, True)
            except ConfigError as exc:
                if env["DRY_RUN"] == "true":
                    raise
                # Never go live on a doubtful setup: fall back to test mode and say why.
                self.live_blocked = exc.problems
                env = effective_env(self.env, self.store, force_test=True)
                self.settings = parse_settings(raw, env, self.base_dir, True)
        settings = self.settings
        mailer = Mailer(smtp_config(self.store, self.env))
        self.mailer = mailer
        if self._fixed_provider is not None:
            self.provider: SMSProvider = self._fixed_provider
        elif settings.dry_run:
            self.provider = DryRunProvider()
        else:
            self.provider = TwilioProvider(
                settings.twilio_account_sid,
                settings.twilio_auth_token,
                status_callback=f"{settings.public_base_url}/sms-status",
            )
        self._deep = None
        self.service = TextBackService(
            settings, self.db, self.provider, self.clock, self._provider_alert, self._lead_alert
        )

    def audit_bcc(self, recipient: str) -> str:
        """Return provider_email for audit BCC when configured and distinct from recipient."""
        prov = provider_email(self.store, self.env)
        if prov and prov.lower() != recipient.strip().lower():
            return prov
        return ""

    def _provider_alert(self, message: str) -> None:
        """Problems go to the provider by email and (optionally) a chat webhook."""
        if self._fixed_alert is not None:
            self._fixed_alert(message)
        if self.settings.alert_webhook_url:
            make_webhook_alert(self.settings.alert_webhook_url)(message)
        target = provider_email(self.store, self.env)
        if target and self.mailer.config.configured:
            self.mailer.send_async(target, "Text-back service needs attention", message)

    def _lead_alert(self, biz: Business, subject: str, body: str) -> None:
        if self.mailer.config.configured and biz.owner_email:
            self.mailer.send_async(
                biz.owner_email,
                subject,
                body,
                bcc=self.audit_bcc(biz.owner_email),
            )

    # ---------------------------------------------------------------- health ---
    def health(self, deep: bool = False) -> tuple[int, dict[str, object]]:
        db_ok = self.db.ping()
        data: dict[str, object] = {
            "ok": db_ok,
            "version": __version__,
            "mode": "dry_run" if self.settings.dry_run else "live",
            **(self.db.health_counts(self.clock()) if db_ok else {}),
        }
        if deep:
            now = self.clock()
            if self._deep is None or now - self._deep[0] > DEEP_HEALTH_TTL:
                ok, detail = self.provider.check_credentials()
                self._deep = (now, ok, detail)
            data["provider_ok"], data["provider_detail"] = self._deep[1], self._deep[2]
            db_ok = db_ok and self._deep[1]
        data["ok"] = db_ok
        return (200 if db_ok else 503), data

    def close(self) -> None:
        self.db.close()


class TextBackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    app: App
    admin: Admin


class Handler(BaseHTTPRequestHandler):
    server: TextBackServer
    server_version = "TextBack"
    sys_version = ""
    timeout = 15  # drop slow/stalled clients instead of holding a thread forever

    @property
    def app(self) -> App:
        return self.server.app

    # ------------------------------------------------------------ plumbing ---
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        event(logging.DEBUG, "http", line=format % args)

    def _send(
        self, code: int, content_type: str, body: str | bytes, headers: dict[str, str] | None = None
    ) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _text(self, code: int, message: str) -> None:
        self._send(code, "text/plain; charset=utf-8", message)

    def _client_ip(self) -> str:
        if self.app.settings.trust_proxy:
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:  # the proxy appends the real client last
                return forwarded.split(",")[-1].strip()
        return str(self.client_address[0])

    def _authorized(self) -> bool:
        settings = self.app.settings
        if not settings.dashboard_password:
            return True  # only possible when bound to localhost (config validation)
        ip = self._client_ip()
        if self.app.throttle.blocked(ip):
            self._text(429, "too many failed logins; try again later")
            return False
        if not check_basic_auth(
            self.headers.get("Authorization", ""), settings.dashboard_user, settings.dashboard_password
        ):
            self.app.throttle.record_failure(ip)
            try:
                cl = int(self.headers.get("Content-Length") or 0)
                if 0 < cl <= self.app.settings.max_body_bytes:
                    self.rfile.read(cl)
            except Exception:
                pass
            self._send(
                401,
                "text/plain; charset=utf-8",
                "authentication required",
                {"WWW-Authenticate": 'Basic realm="textback", charset="UTF-8"'},
            )
            return False
        self.app.throttle.reset(ip)
        return True

    def _read_body(self) -> bytes | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._text(400, "bad Content-Length")
            return None
        if length < 0 or length > self.app.settings.max_body_bytes:
            self._text(413, "request too large")
            return None
        return self.rfile.read(length)

    # --------------------------------------------------------------- routes ---
    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        if parts.path in ("/healthz", "/health"):
            code, data = self.app.health(deep="deep=1" in parts.query)
            if parts.path == "/health":
                data = {"status": "ok" if code == 200 else "error", **data}
            self._send(code, "application/json", json.dumps(data))
            return
        if not self._authorized():
            return
        query = dict(parse_qsl(parts.query))
        ctx = self._ctx(parts.path, query)
        try:
            response = self.server.admin.get(parts.path, query, ctx)
        except Exception:
            logging.getLogger("textback").exception("admin_error")
            self._text(500, "internal error")
            return
        if response is None:
            self._text(404, "not found")
            return
        self._send_admin(response, ctx.nonce)

    def _ctx(self, path: str, query: dict[str, str]) -> Ctx:
        settings = self.app.settings
        return Ctx(
            app=self.app,
            csrf=self.app.store.csrf_token(settings.dashboard_user),
            nonce=secrets.token_urlsafe(16),
            path=path,
            flash=query.get("m", "")[:300],
            flash_kind="err" if query.get("k") == "err" else "ok",
        )

    def _send_admin(self, response: Response, nonce: str) -> None:
        headers = dict(response.headers)
        if response.ctype.startswith("text/html"):
            headers.update(
                {
                    "Content-Security-Policy": (
                        "default-src 'none'; style-src 'unsafe-inline'; "
                        f"script-src 'nonce-{nonce}'; connect-src 'self'; form-action 'self'; "
                        "base-uri 'none'; frame-ancestors 'none'"
                    ),
                    "X-Frame-Options": "DENY",
                    "Referrer-Policy": "no-referrer",
                }
            )
        self._send(response.status, response.ctype, response.body, headers)

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        if parts.path in WEBHOOK_ROUTES:
            self._webhook(parts)
            return
        if parts.path == "/trigger-test":
            self._trigger_test()
            return
        if not self._authorized():
            return
        raw = self._read_body()
        if raw is None:
            return
        if self.headers.get("Sec-Fetch-Site", "same-origin") == "cross-site":
            self._text(403, "cross-site request refused")
            return
        expected = self.app.store.csrf_token(self.app.settings.dashboard_user)
        admin = self.server.admin
        if parts.path == "/api/preview":
            given = self.headers.get("X-CSRF", "")
            if not hmac.compare_digest(given, expected):
                self._text(403, "bad security token; reload the page")
                return
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._text(400, "bad request")
                return
            self._send_admin(admin.api_preview(payload if isinstance(payload, dict) else {}), "")
            return
        form = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        if not hmac.compare_digest((form.get("csrf") or [""])[0], expected):
            self._text(403, "bad security token; go back, reload the page and try again")
            return
        try:
            response = admin.post(parts.path, form)
        except Exception:
            logging.getLogger("textback").exception("admin_error")
            self._text(500, "internal error")
            return
        if response is None:
            self._text(404, "not found")
            return
        self._send_admin(response, "")

    def _trigger_test(self) -> None:
        client = self.app.twilio_client()
        if client is None:
            self._send(500, "application/json", json.dumps({"status": "error", "detail": "Missing Twilio credentials"}))
            return
        from_num = (
            self.app.env.get("TWILIO_PHONE_NUMBER")
            or self.app.env.get("TWILIO_NUMBER")
            or self.app.store.profile()["twilio_number"]
        )
        to_num = (
            self.app.env.get("MY_TEST_PHONE_NUMBER")
            or self.app.env.get("OWNER_NUMBER")
            or self.app.store.profile()["owner_number"]
        )
        if not from_num or not to_num:
            self._send(400, "application/json", json.dumps({"status": "error", "detail": "Missing TWILIO_PHONE_NUMBER or MY_TEST_PHONE_NUMBER"}))
            return
        res = client.send(
            from_num,
            to_num,
            "Live test from your cloud-deployed Twilio Python server (TextBack v5)!",
        )
        code = 200 if res.status in ("sent", "dry_run") else 502
        self._send(
            code,
            "application/json",
            json.dumps({"status": res.status, "message_sid": res.provider_sid, "detail": res.detail}),
        )

    def _webhook(self, parts: SplitResult) -> None:
        settings = self.app.settings
        raw_bytes = self._read_body()
        if raw_bytes is None:
            return
        pairs = parse_qsl(raw_bytes.decode("utf-8", "replace"), keep_blank_values=True)
        if settings.validate_signature and not valid_signature(
            settings.twilio_auth_token,
            settings.public_base_url + self.path,
            pairs,
            self.headers.get("X-Twilio-Signature", ""),
        ):
            event(WARNING, "bad_signature", path=parts.path, ip=self._client_ip())
            self._text(403, "invalid Twilio signature")
            return
        params: dict[str, str] = {}
        for key, value in pairs:
            params.setdefault(key, value)
        service = self.app.service
        try:
            if parts.path in ("/voice", "/webhook/voice"):
                body = service.handle_voice(params)
            elif parts.path in ("/sms-status", "/webhook/sms-status"):
                body = service.handle_sms_status(params)
            else:
                body = service.handle_sms(params)
        except BadRequest as exc:
            event(INFO, "bad_request", path=parts.path, reason=str(exc))
            self._text(400, str(exc))
            return
        except Exception:
            logging.getLogger("textback").exception("handler_error")
            self._text(500, "internal error")
            return
        self._send(200, "application/xml; charset=utf-8", body)


def make_server(app: App, host: str | None = None, port: int | None = None) -> TextBackServer:
    server = TextBackServer(
        (host or app.settings.host, app.settings.port if port is None else port), Handler
    )
    server.app = app
    server.admin = Admin(app)
    return server


__all__ = ["App", "Handler", "TextBackServer", "make_server"]
