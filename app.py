#!/usr/bin/env python3
"""Production cloud-ready entry point for TextBack v5 (FastAPI + Uvicorn & CLI support).

Supports both:
- `uvicorn app:app --host 0.0.0.0 --port ${PORT:-8080}` (ASGI web server with /health, /trigger-test, /webhook/sms, /webhook/voice, plus the full TextBack v5 admin UI)
- `python app.py` (CLI / standard server entry point)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import secrets
import sys
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl

from dotenv import load_dotenv
from fastapi import FastAPI, Request, Response
from twilio.rest import Client
from twilio.twiml.messaging_response import MessagingResponse
from twilio.twiml.voice_response import VoiceResponse

from textback.__main__ import main
from textback.admin import Admin
from textback.config import load_raw_config, parse_settings
from textback.logging_setup import close_logging, event, setup_logging
from textback.security import check_basic_auth, valid_signature
from textback.server import App as TextBackApp
from textback.service import NEUTRAL_VOICE, BadRequest
from textback.ui_base import Ctx
from textback.util import mask_number
from textback.worker import Worker

load_dotenv()

_tb_lock = threading.RLock()
_tb_app: TextBackApp | None = None
_tb_admin: Admin | None = None
_tb_worker: Worker | None = None


def get_textback() -> tuple[TextBackApp, Admin]:
    """Lazily initialize the TextBack v5 application engine with environment variables."""
    global _tb_app, _tb_admin
    if _tb_app is None or _tb_admin is None:
        with _tb_lock:
            if _tb_app is None or _tb_admin is None:
                env = dict(os.environ)
                env.setdefault("PORT", "8080")
                if not env.get("PUBLIC_BASE_URL", "").strip():
                    env["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{env['PORT']}"
                if "TRUST_PROXY" not in env and env.get("K_SERVICE"):
                    env["TRUST_PROXY"] = "true"
                dash_pass = env.get("DASHBOARD_PASSWORD", "").strip()
                raw, base_dir = load_raw_config(env.get("CONFIG_PATH"), env, required=False)

                app_env = dict(env)
                # In Docker, HOST=0.0.0.0 is set for uvicorn, while config.py refuses
                # host != localhost with <12-char password even in dry_run fallback.
                # Uvicorn handles socket binding, so keep /health resilient while
                # preserving real dash_pass so live_blockers & live mode reject <12 chars.
                if len(dash_pass) < 12 and app_env.get("HOST"):
                    app_env["HOST"] = "127.0.0.1"

                first_env = {
                    **app_env,
                    "DRY_RUN": "true",
                    "VALIDATE_SIGNATURE": "false",
                }
                first = parse_settings(
                    raw,
                    first_env,
                    base_dir=base_dir,
                    allow_empty=True,
                )
                _tb_app = TextBackApp(first, runtime=raw, env=app_env, base_dir=base_dir)
                setup_logging(_tb_app.settings.data_dir, env.get("LOG_LEVEL", "INFO"))
                _tb_admin = Admin(_tb_app)
    return _tb_app, _tb_admin


def shutdown_textback() -> None:
    """Stop the background worker and close the SQLite engine cleanly."""
    global _tb_app, _tb_admin, _tb_worker
    with _tb_lock:
        worker = _tb_worker
        tb_app = _tb_app
        _tb_worker = None
        _tb_app = None
        _tb_admin = None
    if worker is not None:
        worker.stop()
        worker.join(timeout=5)
    if tb_app is not None:
        tb_app.close()
    close_logging()


@asynccontextmanager
async def lifespan(_fastapi_app: FastAPI):
    global _tb_worker
    tb_app, _ = get_textback()
    worker = Worker(tb_app)
    with _tb_lock:
        _tb_worker = worker
    worker.start()
    try:
        yield
    finally:
        shutdown_textback()


app = FastAPI(title="TextBack v5 Cloud Service", lifespan=lifespan)


def get_twilio_client() -> Client:
    sid = os.environ.get("TWILIO_ACCOUNT_SID")
    token = os.environ.get("TWILIO_AUTH_TOKEN")
    if not sid or not token:
        raise RuntimeError("Missing TWILIO_ACCOUNT_SID or TWILIO_AUTH_TOKEN")
    return Client(sid, token)


def _client_ip(request: Request, tb_app: TextBackApp) -> str:
    if tb_app.settings.trust_proxy:
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            return forwarded.split(",")[-1].strip() or "unknown"
    return request.client.host if request.client else "unknown"


def _require_dashboard_auth(request: Request) -> tuple[TextBackApp | None, Admin | None, Response | None]:
    configured_password = os.environ.get("DASHBOARD_PASSWORD", "").strip()
    if not configured_password:
        return (
            None,
            None,
            Response(
                content="Dashboard disabled: DASHBOARD_PASSWORD must be set in server environment variables.",
                status_code=403,
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                media_type="text/plain; charset=utf-8",
            ),
        )
    tb_app, tb_admin = get_textback()
    client_ip = _client_ip(request, tb_app)
    if tb_app.throttle.blocked(client_ip):
        wait_s = tb_app.throttle.retry_after(client_ip)
        event(
            logging.WARNING,
            "auth_throttled",
            ip=client_ip,
            path=request.url.path,
            retry_after=wait_s,
        )
        return (
            tb_app,
            tb_admin,
            Response(
                content="too many failed logins; try again later",
                status_code=429,
                headers={
                    "Retry-After": str(wait_s),
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
                media_type="text/plain; charset=utf-8",
            ),
        )
    auth_header = request.headers.get("authorization", "")
    if not check_basic_auth(auth_header, tb_app.settings.dashboard_user, configured_password):
        # Initial browser prompt or /favicon.ico fetch carries no Authorization header; only count
        # actual submitted credential attempts toward brute-force throttling.
        if auth_header.strip():
            tb_app.throttle.record_failure(client_ip)
            event(logging.WARNING, "auth_failed", ip=client_ip, path=request.url.path)
        return (
            tb_app,
            tb_admin,
            Response(
                content="authentication required",
                status_code=401,
                headers={
                    "WWW-Authenticate": 'Basic realm="textback", charset="UTF-8"',
                    "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff",
                },
                media_type="text/plain; charset=utf-8",
            ),
        )
    tb_app.throttle.reset(client_ip)
    return tb_app, tb_admin, None


def _admin_response(
    body: str | bytes,
    status: int,
    ctype: str,
    extra_headers: dict[str, str] | None = None,
    nonce: str = "",
) -> Response:
    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        **(extra_headers or {}),
    }
    if ctype.startswith("text/html"):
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
    return Response(content=body, status_code=status, media_type=ctype, headers=headers)


async def _parse_and_verify_webhook(
    request: Request, tb_app: TextBackApp
) -> tuple[dict[str, str] | None, Response | None]:
    settings = tb_app.settings
    raw_bytes = await request.body()
    if len(raw_bytes) > settings.max_body_bytes:
        return None, Response(
            content="request too large",
            status_code=413,
            media_type="text/plain; charset=utf-8",
        )
    ctype = request.headers.get("content-type", "").lower()
    if ctype.startswith("multipart/form-data"):
        form_data = await request.form()
        pairs = [(str(k), str(v)) for k, v in form_data.multi_items()]
    else:
        pairs = parse_qsl(raw_bytes.decode("utf-8", "replace"), keep_blank_values=True)

    if settings.validate_signature:
        path_qs = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        urls = [settings.public_base_url.rstrip("/") + path_qs]
        if settings.trust_proxy:
            host_hdr = request.headers.get("host", "").strip()
            if host_hdr:
                proto = (
                    request.headers.get("x-forwarded-proto", "")
                    .split(",")[0]
                    .strip()
                    or request.url.scheme
                    or "https"
                )
                for candidate in (f"{proto}://{host_hdr}{path_qs}", f"https://{host_hdr}{path_qs}"):
                    if candidate not in urls:
                        urls.append(candidate)
        sig = request.headers.get("x-twilio-signature", "")
        if not any(valid_signature(settings.twilio_auth_token, url, pairs, sig) for url in urls):
            logging.getLogger("textback").warning(
                "bad_signature path=%s ip=%s", request.url.path, _client_ip(request, tb_app)
            )
            return None, Response(
                content="invalid Twilio signature",
                status_code=403,
                media_type="text/plain; charset=utf-8",
            )

    params: dict[str, str] = {}
    for key, value in pairs:
        params.setdefault(key, value)
    return params, None


@app.get("/health")
@app.get("/healthz")
async def health(deep: int = 0):
    tb_app, _ = get_textback()
    code, data = await asyncio.to_thread(tb_app.health, bool(deep))
    payload = {"status": "ok" if code == 200 else "error", **data}
    return Response(
        content=json.dumps(payload),
        status_code=code,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        media_type="application/json",
    )


@app.post("/trigger-test")
async def trigger_test(request: Request):
    """Triggers an outbound SMS from TWILIO_PHONE_NUMBER to MY_TEST_PHONE_NUMBER."""
    tb_app, _, auth_resp = _require_dashboard_auth(request)
    if auth_resp is not None or tb_app is None:
        return auth_resp
    from_num = (
        os.environ.get("TWILIO_PHONE_NUMBER")
        or os.environ.get("TWILIO_NUMBER")
        or tb_app.store.profile()["twilio_number"]
    )
    to_num = (
        os.environ.get("MY_TEST_PHONE_NUMBER")
        or os.environ.get("OWNER_NUMBER")
        or tb_app.store.profile()["owner_number"]
    )
    if not from_num or not to_num:
        return Response(
            content=json.dumps(
                {"status": "error", "detail": "Missing TWILIO_PHONE_NUMBER or MY_TEST_PHONE_NUMBER"}
            ),
            status_code=400,
            media_type="application/json",
        )
    provider = tb_app.twilio_client()
    if provider is None:
        return Response(
            content=json.dumps({"status": "error", "detail": "Missing Twilio credentials"}),
            status_code=500,
            media_type="application/json",
        )
    event(
        logging.INFO,
        "trigger_test_sms_start",
        from_num=mask_number(from_num),
        to=mask_number(to_num),
    )
    res = await asyncio.to_thread(
        provider.send,
        from_num,
        to_num,
        "Live test from your cloud-deployed Twilio Python server (TextBack v5)!",
    )
    if res.status in ("sent", "dry_run"):
        event(
            logging.INFO,
            "trigger_test_sms_done",
            status=res.status,
            sid=res.provider_sid,
            to=mask_number(to_num),
        )
    else:
        event(
            logging.ERROR,
            "trigger_test_sms_failed",
            status=res.status,
            error=res.detail,
            to=mask_number(to_num),
        )
    code = 200 if res.status in ("sent", "dry_run") else 502
    return Response(
        content=json.dumps(
            {"status": res.status, "message_sid": res.provider_sid, "detail": res.detail}
        ),
        status_code=code,
        media_type="application/json",
    )


@app.post("/webhook/sms")
@app.post("/sms")
async def sms_webhook(request: Request):
    tb_app, _ = get_textback()
    params, err_resp = await _parse_and_verify_webhook(request, tb_app)
    if err_resp is not None or params is None:
        return err_resp
    From = params.get("From", "")
    Body = params.get("Body", "")
    params.setdefault("From", From)
    params.setdefault("To", params.get("To") or os.environ.get("TWILIO_PHONE_NUMBER", ""))
    params.setdefault("Body", Body)
    params.setdefault("MessageSid", params.get("MessageSid") or f"SM{secrets.token_hex(16)}")

    # Run TextBack v5 business logic (records inbound SMS, checks opt-out/STOP/BOOK/CALL/details, alerts owner)
    try:
        xml_body = await asyncio.to_thread(tb_app.service.handle_sms, params)
    except BadRequest as exc:
        return Response(content=str(exc), status_code=400, media_type="text/plain")
    except Exception as exc:
        logging.getLogger("textback").exception("Unexpected error in sms_webhook: %s", exc)
        xml_body = "<Response/>"

    # Optional fallback TwiML echo strictly for standalone debug checks; default OFF so live webhooks
    # respect handle_sms() silence rules (unsolicited, blocked, wrong number, and STOP opt-outs).
    if xml_body == "<Response/>" and os.environ.get("TWILIO_WEBHOOK_ECHO", "false").lower() in ("1", "true", "yes"):
        biz_name = tb_app.settings.businesses[0].name if tb_app.settings.businesses else "TextBack v5"
        resp = MessagingResponse()
        resp.message(
            f"[{biz_name}] Cloud Server received your message: '{Body}'. "
            "Reply CALL for a callback, quotes/details for an estimate, or STOP to opt out."
        )
        return Response(content=str(resp), media_type="application/xml")

    if not xml_body.startswith("<?xml"):
        xml_body = f'<?xml version="1.0" encoding="UTF-8"?>\n{xml_body}'
    return Response(content=xml_body, media_type="application/xml")


@app.post("/webhook/voice")
@app.post("/voice")
async def voice_webhook(request: Request):
    tb_app, _ = get_textback()
    params, err_resp = await _parse_and_verify_webhook(request, tb_app)
    if err_resp is not None or params is None:
        return err_resp
    params.setdefault("From", params.get("From", ""))
    params.setdefault("To", params.get("To") or os.environ.get("TWILIO_PHONE_NUMBER", ""))
    params.setdefault("CallSid", params.get("CallSid") or f"CA{secrets.token_hex(16)}")

    # Capture forwarded call headers for activity and debugging visibility (log only; no routing change)
    forwarded_from = params.get("ForwardedFrom") or request.headers.get("X-Forwarded-For-Number") or ""
    called_via = params.get("CalledVia") or request.headers.get("X-Twilio-CalledVia") or ""
    diversion = params.get("Diversion") or request.headers.get("Diversion") or ""
    event(
        logging.INFO,
        "voice_webhook_received",
        call_sid=params.get("CallSid", ""),
        caller=mask_number(params.get("From", "")),
        to=mask_number(params.get("To", "")),
        forwarded_from=mask_number(forwarded_from) if forwarded_from else "",
        called_via=mask_number(called_via) if called_via else "",
        diversion=diversion[:100],
    )
    if forwarded_from or called_via or diversion:
        logging.getLogger("textback").info(
            "voice_call_forwarded: call_sid=%s forwarded_from=%s called_via=%s diversion=%s",
            params.get("CallSid", ""),
            mask_number(forwarded_from) if forwarded_from else "",
            mask_number(called_via) if called_via else "",
            diversion[:100],
        )

    try:
        xml_body = await asyncio.to_thread(tb_app.service.handle_voice, params)
        return Response(content=xml_body, media_type="application/xml")
    except BadRequest as exc:
        event(logging.WARNING, "voice_bad_request", detail=str(exc))
        return Response(content=str(exc), status_code=400, media_type="text/plain")
    except Exception:
        logging.getLogger("textback").exception("Unexpected error in voice_webhook")
        resp = VoiceResponse()
        resp.say(NEUTRAL_VOICE)
        return Response(content=str(resp), media_type="application/xml")


@app.post("/webhook/sms-status")
@app.post("/sms-status")
async def sms_status_webhook(request: Request):
    tb_app, _ = get_textback()
    params, err_resp = await _parse_and_verify_webhook(request, tb_app)
    if err_resp is not None or params is None:
        return err_resp
    try:
        xml_body = await asyncio.to_thread(tb_app.service.handle_sms_status, params)
    except BadRequest as exc:
        return Response(content=str(exc), status_code=400, media_type="text/plain")
    except Exception:
        logging.getLogger("textback").exception("Unexpected error in sms_status_webhook")
        return Response(content="internal error", status_code=500, media_type="text/plain")
    return Response(content=xml_body, media_type="application/xml")


@app.api_route("/{full_path:path}", methods=["GET", "POST"])
async def admin_proxy(request: Request, full_path: str):
    """Serves the TextBack v5 Admin Web UI routes (/, /setup, /wording, /activity, /report, /settings, /demo)."""
    tb_app, tb_admin, auth_resp = _require_dashboard_auth(request)
    if auth_resp is not None or tb_app is None or tb_admin is None:
        return auth_resp

    path = "/" + full_path
    settings = tb_app.settings
    query = dict(request.query_params)
    if request.method == "GET":
        ctx = Ctx(
            app=tb_app,
            csrf=tb_app.store.csrf_token(settings.dashboard_user),
            nonce=secrets.token_urlsafe(16),
            path=path,
            flash=query.get("m", "")[:300],
            flash_kind="err" if query.get("k") == "err" else "ok",
        )
        res = await asyncio.to_thread(tb_admin.get, path, query, ctx)
        if res is None:
            return _admin_response("not found", 404, "text/plain; charset=utf-8")
        return _admin_response(res.body, res.status, res.ctype, res.headers, ctx.nonce)

    if request.headers.get("sec-fetch-site", "same-origin") == "cross-site":
        return _admin_response("cross-site request refused", 403, "text/plain; charset=utf-8")

    raw_bytes = await request.body()
    if len(raw_bytes) > settings.max_body_bytes:
        return _admin_response("request too large", 413, "text/plain; charset=utf-8")

    expected = tb_app.store.csrf_token(settings.dashboard_user)
    if path == "/api/preview":
        given = request.headers.get("x-csrf", "")
        if not hmac.compare_digest(given, expected):
            return _admin_response("bad security token", 403, "text/plain; charset=utf-8")
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return _admin_response("bad request", 400, "text/plain; charset=utf-8")
        res = await asyncio.to_thread(tb_admin.api_preview, payload if isinstance(payload, dict) else {})
        return _admin_response(res.body, res.status, res.ctype, res.headers)

    form = parse_qs(raw_bytes.decode("utf-8", "replace"), keep_blank_values=True)
    if not hmac.compare_digest((form.get("csrf") or [""])[0], expected):
        return _admin_response("bad security token", 403, "text/plain; charset=utf-8")
    res = await asyncio.to_thread(tb_admin.post, path, form)
    if res is None:
        return _admin_response("not found", 404, "text/plain; charset=utf-8")
    return _admin_response(res.body, res.status, res.ctype, res.headers)


if __name__ == "__main__":
    sys.exit(main())
