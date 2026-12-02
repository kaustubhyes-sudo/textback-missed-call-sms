# TextBack — Missed-Call Text-Back for Local Movers

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Twilio](https://img.shields.io/badge/Twilio-F22F46?logo=twilio&logoColor=white)](https://www.twilio.com/)
[![Google Cloud Run](https://img.shields.io/badge/Google_Cloud_Run-4285F4?logo=googlecloud&logoColor=white)](https://cloud.google.com/run)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)
[![Status: Pilot testing](https://img.shields.io/badge/Status-Pilot_testing-yellow)](README.md#honest-status)

> When a mover can't answer a mobile call while on a job, the caller gets an instant SMS inviting them to reply for a quote — and the owner gets an instant SMS + email alert with the reply. No app to install, no number change, no porting: standard conditional call forwarding + Twilio webhooks.

Built as an independent personal project by **Kaustubh Joshi** (B.E. Mechanical Engineering + Automation Diploma).

## See it in action

<video src="https://raw.githubusercontent.com/kaustubhyes-sudo/textback-missed-call-sms/main/docs/textback-explainer.mp4" poster="https://raw.githubusercontent.com/kaustubhyes-sudo/textback-missed-call-sms/main/docs/textback-explainer-poster.png" controls preload="none" width="100%"></video>

*2-minute motion-graphics explainer — how TextBack works, end to end. [Download the video](docs/textback-explainer.mp4) (MP4, ~89 MB).*

| Call Assist — the field sales tool | Admin dashboard |
|---|---|
| ![Call Assist V4](docs/screenshots/call-assist.png) | ![Admin dashboard](docs/screenshots/dashboard.png) |

*Call Assist is a single-file, offline-capable HTML/JS decision tree used on live calls: objection rebuttals, a missed-call loss calculator, and SMS follow-up templates. The dashboard is the operator view for calls, replies, settings, and reports.*

## Contents

- [How it works](#how-it-works)
- [Key safeguards](#key-operational-safeguards)
- [Architecture & stack](#architecture--stack)
- [Quick start](#setup--configuration)
- [Field call script](#field-call-script-call-assist-v4-publichtml)
- [Honest status](#honest-status)
- [What's in / what's out](#what-is-and-isnt-in-this-repository)

## How It Works

```text
Caller dials mover's existing mobile number
  │
  ▼ (unanswered for 20 seconds — conditional call forwarding; same number, same carrier)
Twilio Phone Number ──► FastAPI /webhook/voice (Cloud Run, us-central1)
  │                       ├─ Plays short spoken prompt (no call recording)
  │                       ├─ Filters landlines, withheld IDs, owner/staff/blocked numbers
  │                       ├─ Enforces 1-hour cooldown per caller & webhook idempotency
  │                       └─ Sends 1 automated SMS from the business (locked ID + Reply STOP)
  │
  ▼ (caller replies within 24 hours with move details, quote question, CALL, or BOOK)
Twilio Messaging ──► FastAPI /webhook/sms
                       ├─ Classifies reply (quote, details, call, book, other, not_job)
                       ├─ Handles STOP / START / HELP immediately on every number
                       ├─ Sends owner instant SMS + email alert (with optional audit Bcc)
                       └─ Persists calls, messages, opt-outs, and audit logs to SQLite + Litestream
```

### Key Operational Safeguards
- **Same number, same carrier:** Uses standard carrier conditional call forwarding (no SIM change, no number porting, no mobile app to install).
- **20-second conditional forward:** Only fires when the crew does not answer; incoming calls ring normally first.
- **Mobile-only filtering:** Landline delivery errors and withheld/anonymous caller IDs are classified and excluded from lead counts.
- **1-hour cooldown per caller:** Prevents duplicate missed-call texts if the same caller dials repeatedly (`missed_call_cooldown_minutes = 60` in `textback/config.py`).
- **24-hour reply window:** Automated business replies only fire for callers who phoned within the last 24 hours (`reply_window_hours = 24`); unsolicited inbound texts are forwarded to the owner without auto-replying.
- **5-second dialer shutoff code:** The business owner can turn off conditional call forwarding directly from their phone keypad at any time.
- **Locked compliance framing:** First outbound texts automatically include business identification and `Reply STOP to opt out.`, and wording validation blocks promotional language and shortened URLs (`textback/wording.py`, `textback/validate.py`).

---

## Architecture & Stack

- **Runtime:** Python 3.11+, FastAPI + Uvicorn (`app.py`) wrapping a zero-third-party-dependency core package (`textback/`).
- **Telephony:** Twilio Voice and Messaging webhooks (`X-Twilio-Signature` HMAC-SHA1 verification) + Twilio REST API.
- **Cloud Hosting:** Google Cloud Run (`us-central1`, single-writer `--max-instances=1`) containerized via `Dockerfile` and `run.sh`.
- **Database & Durability:** SQLite in WAL mode (`textback/db.py`) continuously replicated to Google Cloud Storage via **Litestream (`v0.5.17`)** (`litestream.yml`, `run.sh`).
- **Email Alerts:** Python stdlib `smtplib` over SSL (port 465) or STARTTLS (port 587) (`textback/mailer.py`) with optional `Bcc` audit copies and Monday weekly summaries (`textback/worker.py`).
- **Field Sales Tool:** `call-assist-v4-public.html` — a single-file, offline-capable HTML/JS decision tree with 26 categorized objection rebuttals (plus 3 emergency recovery prompts and 4 discovery probes), a missed-call loss calculator, and 6 SMS follow-up templates (post-trial commercial terms redacted).

### Repository Layout

| Path | Role |
|---|---|
| `app.py` | FastAPI/Uvicorn cloud entry point: `/health`, `/webhook/voice` (`/voice`), `/webhook/sms` (`/sms`), `/webhook/sms-status` (`/sms-status`), `/trigger-test`, and the authenticated admin UI proxy |
| `textback/service.py` | Core call/SMS state machine, reply classification, cooldowns, rate/loop guards, opt-out handling, owner alerts, and retry queue |
| `textback/db.py` | SQLite WAL schema, idempotency claims, opt-out registry, single-call lead deduplication, retention purge, and backups |
| `textback/store.py` | Dashboard settings in SQLite `kv`, wording draft/publish snapshots, setup checklist, and file-isolated `secrets.json` |
| `textback/runtime.py` | Merges UI settings with Cloud Run environment variable fallbacks (`SMTP_*`, `OWNER_EMAIL`, `PROVIDER_EMAIL`, `WEEKLY_REPORT`) |
| `textback/config.py` | Strict configuration parsing, placeholder rejection, business hours, and outbound safety limits |
| `textback/checks.py` | Live Twilio credential/webhook checks, `/health` reachability probe, and go-live blocker validation |
| `textback/wording.py` | Template composer with locked compliance parts, SMS segment counter, and promotional-copy/link checks |
| `textback/validate.py` | E.164 phone normalization, email checks, and HTTPS booking-link validation (blocks URL shorteners) |
| `textback/providers.py` | Twilio REST client (with delivery-receipt callbacks and landline code detection) and safe dry-run provider |
| `textback/mailer.py` | Standard-library SMTP client (SSL/STARTTLS) with optional `Bcc` and plain-language error formatting |
| `textback/reports.py` | Masked-number call/reply reports, plain-text summaries, and formula-safe CSV + `/audit.csv` exports |
| `textback/admin.py` | Authenticated GET/POST admin routes with CSRF verification and rollback on invalid config changes |
| `textback/ui_base.py`, `textback/ui_pages.py` | Server-rendered 8-page web dashboard (`/`, `/setup`, `/wording`, `/activity`, `/report`, `/settings`, `/how`, `/demo`) with CSP nonce & strict headers |
| `textback/worker.py` | Background thread for pending SMS retries, daily retention/backup maintenance, health checks, and Monday summary emails |
| `textback/security.py`, `textback/server.py`, `textback/replica.py`, `textback/logging_setup.py`, `textback/util.py`, `textback/__main__.py` | Signature validation, Basic Auth with lockout, standalone HTTP server/CLI, GCS helper, structured JSON logging, and phone masking |
| `Dockerfile`, `run.sh`, `litestream.yml` | Cloud Run container build (Litestream v0.5.17 + Python 3.11-slim) and startup restore/replicate wrapper |
| `call-assist-v4-public.html` | Redacted public copy of the single-file browser call script (commercial pricing removed beyond `$0 upfront + free trial`) |
| `.env.example` | Annotated environment variable template using fictional placeholders only (`+12505550183`) |
| `SECRETS_SCAN.md` | Automated regex/grep scan report verifying no credentials, personal emails, real phone numbers, or restricted content exist in this package |

---

## Setup & Configuration

### 1. Local Quick Start (Test Mode — No Real SMS Sent)

Requires Python 3.11+.

```bash
python -m venv .venv
# Linux/macOS:
source .venv/bin/activate
# Windows PowerShell:
# .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
cp .env.example .env
```

Keep `DRY_RUN=true` and `VALIDATE_SIGNATURE=false` for local testing, set a 12+ character `DASHBOARD_PASSWORD`, and run:

```bash
uvicorn app:app --host 127.0.0.1 --port 8080
```

Open `http://127.0.0.1:8080` (default username `admin`, password from `DASHBOARD_PASSWORD`). In test mode, `/demo` lets you simulate a missed call and customer replies without contacting Twilio.

### 2. Environment Variables

All secrets are supplied via environment variables (or Secret Manager in production) and never committed to git. See `.env.example` for the full template:

| Variable | Required | Description |
|---|---|---|
| `TWILIO_ACCOUNT_SID` | Live mode | Twilio Account SID (`AC...`) |
| `TWILIO_AUTH_TOKEN` | Live mode | Twilio Auth Token (used for REST sends and webhook signature verification) |
| `TWILIO_PHONE_NUMBER` | Live mode | Twilio E.164 number (e.g., `+12505550183`) |
| `MY_TEST_PHONE_NUMBER` | Optional | Default owner/test mobile number in E.164 format (must differ from `TWILIO_PHONE_NUMBER`) |
| `PUBLIC_BASE_URL` | Live mode | Public HTTPS base URL of the Cloud Run service |
| `DASHBOARD_USER` | Optional | Basic Auth username for the admin dashboard (default: `admin`) |
| `DASHBOARD_PASSWORD` | Live / remote | Basic Auth password (minimum 12 characters required for live/remote binding) |
| `DRY_RUN` | Optional | `true` (default safe test mode) or `false` (live Twilio sending) |
| `VALIDATE_SIGNATURE` | Live mode | `true` to enforce Twilio `X-Twilio-Signature` validation on webhooks |
| `TRUST_PROXY` | Cloud Run | `true` behind Cloud Run / reverse proxy (`X-Forwarded-Proto` + `Host`) |
| `TWILIO_WEBHOOK_ECHO` | Optional | Keep `false` (default) so inbound webhooks obey silence rules |
| `BUSINESS_NAME` | Optional | Fallback business name before saving `/settings` |
| `OWNER_EMAIL` | Optional | Fallback owner email for lead alerts and reports |
| `PROVIDER_EMAIL` | Optional | Operator email for system health warnings and optional audit `Bcc` copies |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_SECURITY`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | Optional | Outgoing SMTP settings (`ssl` on `465` or `starttls` on `587`; use an App Password for Gmail) |
| `WEEKLY_REPORT` | Optional | `true` to enable automatic Monday summary emails |
| `DATA_DIR` | Optional | Local SQLite directory (container default: `/tmp/textback-data`) |
| `GCS_REPLICA_BUCKET` | Cloud Run | Google Cloud Storage bucket name for Litestream SQLite replication |

### 3. Container & Cloud Run Deployment

Build and deploy with `--max-instances=1` (required for single-writer SQLite + Litestream):

```bash
gcloud run deploy textback-service \
  --source . \
  --region us-central1 \
  --max-instances 1 \
  --memory 512Mi \
  --allow-unauthenticated
```

Point your Twilio number's Voice webhook to `https://<your-service>/webhook/voice` (or `/voice`) and Messaging webhook to `https://<your-service>/webhook/sms` (or `/sms`), then verify `GET /health` returns `200 OK`.

### 4. Field Call Script (`call-assist-v4-public.html`)

Open `call-assist-v4-public.html` directly in any modern browser (no build step or backend required; state persists in browser `localStorage`). Offer framing in the public copy is limited to `$0 upfront + free trial`, with post-trial commercial terms redacted.

---

## Honest Status

- **Engineering & live deployment:** Deployed live on Google Cloud Run (`us-central1`) with Twilio webhooks and Litestream SQLite replication to GCS.
- **Real-phone end-to-end verification (Nov 25, 2026):** Tested on a live mobile line with conditional call forwarding — missed call triggered the automated SMS, a quote reply triggered instant owner SMS + email alerts, and `STOP` / `START` opt-out and opt-in confirmations succeeded.
- **Field validation (Dec 1, 2026):** First live outreach session completed **9 dials and 0 owner conversations** so far. Because no moving-company owner has heard the offer yet, **this project is early-stage pilot testing, not a proven business.** There are currently no paying clients, no revenue, and no claimed conversion metrics.

---

## What Is and Isn't in This Repository

**Included here:**
- Full sanitized application source (`app.py` and the `textback/` package)
- Container, persistence, and configuration files (`Dockerfile`, `run.sh`, `litestream.yml`, `requirements.txt`, `pyproject.toml`, `.env.example`, `.gitignore`, `.dockerignore`)
- Redacted interactive call script (`call-assist-v4-public.html`)
- 2-minute motion-graphics explainer video (`docs/textback-explainer.mp4`)
- Automated secrets & redaction scan report (`SECRETS_SCAN.md`)

**Intentionally excluded (kept private):**
- All credentials, tokens, passwords, live dashboard URLs, cloud project IDs, bucket names, and real phone numbers or email addresses (`.env`, `secrets.json`, live database backups)
- Post-trial commercial pricing, fee structures, and billing calculators beyond `$0 upfront + free trial`
- Legal agreements, internal business decision docs, private test-gate logs, and mover prospect lists / outreach notes

## License

MIT — see [LICENSE](LICENSE).
