# Secrets & Public-Release Redaction Scan Report

- **Date:** 2026-12-01
- **Scope:** All 33 code, container, HTML, config, and documentation files in `portfolio-github/` (excluding this report), plus a follow-up self-scan covering all 34 files including `SECRETS_SCAN.md`.
- **Result:** **PASS — 0 real credentials, 0 real phone numbers, 0 personal emails, 0 live cloud URLs/IDs, 0 commercial pricing figures beyond `$0 upfront + free trial`, and 0 restricted business/employer/prospect references found.**

---

## 1. Scan Method

An automated Python regex scanner (`re.finditer`, line-by-line across every file under `portfolio-github/`, excluding `__pycache__`) checked all files against 10 pattern categories, followed by manual review of every single match and a live Python compile + route smoke test (`compileall` + loading `app.py` and rendering all 10 admin/export routes plus `/health` in an isolated temporary directory).

### Categories Checked
1. **Credentials, API keys & Twilio SIDs:** 34-char Twilio `AC`/`SK`/`SM`/`CA`/`PN` SIDs, Google API keys (`AIza...`), GitHub tokens (`ghp_`, `gho_`, `github_pat_`), generic secret prefixes (`sk-`, `xox...`), and PEM private key headers (`BEGIN ... PRIVATE KEY`).
2. **Password / token assignments:** Any `PASSWORD=`, `AUTH_TOKEN=`, `SECRET=`, or `API_KEY=` assignments across code and config templates.
3. **Phone numbers:** All 10-digit NANP formats, E.164 strings (`+\d{8,15}`), partial real-number fragments, and alternative `555` placeholder variants.
4. **Email addresses:** All `user@domain.tld` patterns and personal mail domains.
5. **Cloud URLs & infrastructure identifiers:** Live Cloud Run URLs (`*.run.app`), GCP project IDs, GCS bucket names, and dashboard URLs.
6. **Dollar figures & commercial pricing:** All `$\d+` patterns plus post-trial commercial rate/cap terms, billing calculator constants, and paid-client status labels.
7. **Restricted documents & terminology:** References to private service agreements/section numbers, shutoff/termination clauses, internal decision/planning documents, internal test-gate statuses, employer names, and real prospect names/companies/addresses.

---

## 2. Scan Results (All Matches Audited)

| Category | Matches | Disposition |
|---|---:|---|
| Twilio SIDs / API keys / PEM private keys | **0** | Clean — no real keys or SIDs present. `.env.example` uses `ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx` (non-hex placeholder). |
| Password / token assignments | **11** | Verified benign: 3 dummy placeholders in `.env.example` (`replace-with-twilio-auth-token`, `replace-with-12plus-char-password`, `replace-with-smtp-app-password`) and 8 runtime variable reads in Python (`os.environ.get`, `store.secrets().get`, form parsing). |
| Phone numbers | **20** | Verified benign: 17 occurrences of the single allowed fictional placeholder **`250-555-0183`** (formatted or E.164 `+12505550183`), plus 3 Twilio non-dialable synthetic T9 carrier tokens in `textback/util.py` (`UNTEXTABLE`: withheld `ANONYMOUS` / `UNAVAILABLE` / `RESTRICTED` caller-ID constants). **0 real phone numbers.** |
| Real phone fragments & other `555` numbers | **0** | Clean — all other fictional `555` examples from internal code were normalized to `250-555-0183`. |
| Email addresses | **4** | Verified benign: RFC 2606 example placeholders in `.env.example` (`owner@example.com`, `alerts@example.com`). **0 personal/real emails.** |
| Personal domains / cloud IDs / live URLs | **1** | Verified benign: generic SMTP hostname hint `smtp.gmail.com` in `textback/ui_pages.py` (`"Example: smtp-relay.brevo.com or smtp.gmail.com"`). **0 personal addresses, 0 Cloud Run URLs, 0 GCP project IDs, 0 bucket names.** |
| HTTP/HTTPS URLs | **20** | Verified benign: standard public endpoints (`api.twilio.com`, `oauth2.googleapis.com`, `storage.googleapis.com`, `metadata.google.internal`, `github.com/benbjohnson/litestream`, `fonts.googleapis.com`, `fonts.gstatic.com`), RFC 2606 `example.com`, `127.0.0.1`, and runtime format strings (`https://{host_hdr}{path_qs}`). |
| Dollar amounts (`$\d+`) | **37** | Verified benign: 35 occurrences of `$0` (`$0 upfront + free trial` framing and `$0` calculator initial display) plus 2 JavaScript regex replacement tokens (`$1` in `call-assist-v4-public.html`). **0 commercial rate or fee-ceiling amounts.** |
| Commercial pricing / cap terms | **0** | Clean — all post-trial rate constants, cap ceilings, billing calculators, and paid-close labels were removed from `call-assist-v4-public.html` and sanitized in `textback/`. |
| Restricted docs / employer / prospect terms | **0** | Clean — zero references to legal agreements, internal planning docs, internal test gates, employer names, or real prospect names/addresses. |

---

## 3. Redactions & Cleanups Applied Before Packaging

- **Source code (`app.py` and `textback/`):**
  - Replaced all alternative example `555` phone numbers (`textback/__main__.py`, `config.py`, `ui_pages.py`, `util.py`, `validate.py`) with the single fictional `250-555-0183` / `+12505550183` placeholder.
  - Set `monthly_send_cap_per_business` default to `0` (optional configurable rate limit) in `textback/config.py` and removed commercial contract/section/allowance wording from comments, docstrings, and UI labels (`checks.py`, `db.py`, `reports.py`, `service.py`, `store.py`, `ui_pages.py`, `validate.py`, `wording.py`).
  - Replaced sample booking-link domains with RFC 2606 `https://example.com/book`.
  - Excluded `.env`, `secrets.json`, `data/`, `*.sqlite3`, `legal/`, `docs/`, `tests/`, and private prospect folders completely, and added strict ignore rules in `.gitignore`.
- **Call script (`call-assist-v4-public.html`):**
  - Stripped all post-trial pricing figures, fee ceilings, billing calculator constants, and paid-close labels while preserving the interactive decision tree, 26 categorized objection rebuttals, missed-call loss calculator, and 6 SMS follow-up templates framed strictly as `$0 upfront + free trial`.
  - Replaced a hardcoded prospect first name in the AI Call Screener prompt and sample company/street-address placeholders with generic fictional placeholders (`Example Moving Co.`, `123 Main St`, `250-555-0183`).
- **Verification after redaction:**
  - Compiled all Python modules in `portfolio-github/` with `compileall` and ran an isolated startup smoke test confirming `/health` and all 10 admin/CSV routes return HTTP `200`.
  - Re-ran the full regex scan over all 34 files (including this report) with zero unexpected matches.
