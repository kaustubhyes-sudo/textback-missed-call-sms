"""The pages. Each function takes a Ctx and returns the full HTML for that page."""

from __future__ import annotations

import time
from datetime import datetime
from typing import Any

from . import __version__
from .checks import (
    Check,
    evaluation,
    go_live_blockers,
    live_blockers,
    saved_results,
)
from .reports import CLASS_LABELS, REASON_LABELS, STATUS_LABELS, build_report
from .store import CHECKLIST, DAYS, METHODS
from .ui_base import (
    Ctx,
    check_row,
    e,
    field,
    fmt_date,
    fmt_time,
    form,
    layout,
    pill,
    table,
    textarea,
)
from .util import mask_number
from .wording import FIELDS, render_previews, validate_wording

DEMO_NUMBER = "+12505550183"  # fictional 555 number, used only by the Demo page
TIMEZONES = (
    "America/Vancouver", "America/Edmonton", "America/Winnipeg", "America/Toronto",
    "America/Halifax", "America/St_Johns", "America/Los_Angeles", "America/New_York",
)  # fmt: skip


def _biz_number(ctx: Ctx) -> str:
    saved = str(ctx.app.store.profile()["twilio_number"] or "").strip()
    if saved:
        return saved
    return ctx.app.settings.businesses[0].twilio_number if ctx.app.settings.businesses else ""


# ============================================================== Overview ===
def page_overview(ctx: Ctx) -> str:
    app, store = ctx.app, ctx.app.store
    profile = store.profile()
    biz = app.settings.businesses[0] if app.settings.businesses else None
    number = _biz_number(ctx)
    owner_num = profile["owner_number"] or (biz.owner_number if biz else "")
    owner_mail = profile["owner_email"] or (biz.owner_email if biz else "")
    now = app.clock()
    ts, checks = saved_results(app)
    twilio_state = "skip"
    if checks:
        twilio_state = "fail" if any(c.state == "fail" for c in checks) else "ok"
    cards = []
    label, cls = {"ok": ("Connected", "ok"), "fail": ("Problem", "fail"), "skip": ("Not tested yet", "idle")}[twilio_state]
    cards.append(
        f'<div class="c3"><div class="card" style="min-height:124px"><div class="cap">Twilio connection</div>'
        f'<div class="num">{pill(cls, label)}</div>'
        f'<div class="cap">{("Last tested " + fmt_time(ts, ctx)) if ts else "Run the test on the Setup page."}</div></div></div>'
    )
    published = store.wording_published()
    last = (app.db.wording_recent(1) or [None])[0]
    if published and last:
        w = f'{pill("ok", "Approved")}<div class="cap">by {e(last["approved_by"])}, {e(fmt_date(last["ts"], ctx))}</div>'
    else:
        w = f'{pill("warn", "Not approved yet")}<div class="cap">Approve the wording before going live.</div>'
    cards.append(f'<div class="c3"><div class="card" style="min-height:124px"><div class="cap">Message wording</div><div class="num">{w}</div></div></div>')
    channels = []
    channels.append("text to " + mask_number(owner_num) if owner_num else "")
    channels.append("email" if owner_mail and app.mailer.config.configured else "")
    channels = [c for c in channels if c]
    alert = pill("ok", " + ".join(channels)) if channels else pill("warn", "None set up")
    cards.append(f'<div class="c3"><div class="card" style="min-height:124px"><div class="cap">Lead alerts go to</div><div class="num">{alert}</div></div></div>')

    ev = evaluation(app)
    ev_html = _evaluation_card(ctx, ev)

    stats = app.db.stats(number, now - 7 * 86400, now + 1) if number else {}
    monthly_used = app.db.count_out(number, now - 30 * 86400) if number else 0
    monthly_cap = app.settings.limits.monthly_send_cap_per_business
    tiles = ""
    for key, text in (
        ("eligible_calls", "Missed calls"),
        ("texts_sent", "Texts sent"),
        ("delivered", "Delivered"),
        ("captured", "Customers replied"),
        ("needs_review", "Replies to review"),
        ("optouts", "Opt-outs"),
    ):
        tiles += f'<div class="c3"><div class="card"><div class="num">{stats.get(key, 0)}</div><div class="cap">{text} (last 7 days)</div></div></div>'
    monthly_display = f"{monthly_used} / {monthly_cap}" if monthly_cap > 0 else str(monthly_used)
    tiles += (
        f'<div class="c3"><div class="card"><div class="num">{monthly_display}</div>'
        '<div class="cap">Automated texts (last 30 days)</div></div></div>'
    )

    attention = []
    if biz and biz.suspended:
        why = store.suspended_reason()
        attention.append(f"Service is suspended ({why}). Calls hear a neutral message and no texts are sent." if why else "Service is suspended.")
    for problem in app.live_blocked:
        attention.append(f"Live mode is blocked: {problem}")
    if monthly_cap > 0 and monthly_used >= monthly_cap:
        attention.append(f"30-day outbound text limit reached ({monthly_used} / {monthly_cap} automated texts); automated replies paused.")
    failing = [c for c in checks if c.state == "fail"]
    for c in failing:
        attention.append(f"{c.label}: {c.detail or 'needs fixing'}")
    if stats.get("needs_review"):
        n = stats["needs_review"]
        attention.append(f'{n} {"reply needs" if n == 1 else "replies need"} your decision on the <a href="/activity">Activity</a> page.')
    if store.wording_published() and store.draft_differs():
        attention.append('There is wording you changed but have not approved yet (<a href="/wording">Wording</a>).')
    failed = app.db.problem_messages(now - 86400, 5)
    if failed:
        attention.append(f'{len(failed)} {"text" if len(failed) == 1 else "texts"} failed or {"is" if len(failed) == 1 else "are"} waiting to retry in the last 24 hours.')
    if attention:
        items = "".join(f"<li>{a if '<a ' in a else e(a)}</li>" for a in attention)
        att = f'<div class="card attn"><h2>Needs your attention</h2><ul class="plain">{items}</ul></div>'
    else:
        att = '<div class="card good"><h2>Nothing needs your attention</h2><p class="cap">Everything that can be checked automatically looks fine.</p></div>'

    events: list[tuple[float, str]] = []
    for c in app.db.recent_calls(8):
        what = REASON_LABELS.get(c["reason"], "Test call" if c["is_test"] else "Missed call")
        events.append((c["ts"], f"{e(what)} from {e(mask_number(c['number']) if c['number'] else 'withheld')}"))
    for m in app.db.recent_messages(8):
        who = mask_number(m["number"]) if m["number"] else "?"
        if m["direction"] == "out":
            events.append((m["ts"], f'Text to {e(who)}: {e(STATUS_LABELS.get(m["status"], m["status"]))}'))
        else:
            events.append((m["ts"], f'Reply from {e(who)}: {e(CLASS_LABELS.get(m["classification"], ""))}'))
    events.sort(reverse=True)
    recent = table(["When", "What happened"], [[e(fmt_time(t, ctx)), text] for t, text in events[:10]], "No calls yet.")
    name = profile["business_name"] or (biz.name if biz else "") or "Missed-call text-back"
    body = (
        f"<h1>{e(name)}</h1><p class=\"lead\">The state of the service at a glance.</p>"
        f'<div class="row">{"".join(cards)}</div>{att}{ev_html}'
        f'<h2 style="margin-top:20px">Last 7 days</h2><div class="row">{tiles}</div>'
        f'<div class="card"><h2>Recent activity</h2>{recent}<p class="cap"><a href="/activity">See everything</a></p></div>'
    )
    return layout(ctx, "Overview", body)


def _evaluation_card(ctx: Ctx, ev: dict[str, Any]) -> str:
    if ev["state"] == "not_started":
        return (
            '<div class="card"><h2>30-day evaluation</h2><p>Not started. It begins on the go-live date, '
            'which you confirm on the <a href="/setup">Setup</a> page after the live test passes.</p></div>'
        )
    head = f'<h2>30-day evaluation: day {ev["day"]} of 30</h2>'
    facts = (
        f'<p class="cap">Started {e(fmt_date(ev["start"], ctx))}, ends {e(fmt_date(ev["end"], ctx))}. '
        f'{ev["eligible_calls"]} missed calls handled, {ev["captured"]} customers replied about a job.</p>'
    )
    state = ev["state"]
    if state == "running":
        status = pill("idle", "In progress")
        note = "A captured conversation is a customer who replied about a quote, price, availability or booking."
        cls = "card"
    elif state == "met":
        status, note, cls = pill("ok", "Captured leads recorded"), f'{ev["captured"]} captured conversation(s).', "card good"
    elif state == "review_needed":
        status = pill("warn", "Review replies first")
        note = f'{ev["needs_review"]} unclear reply(ies) must be reviewed before the result is known.'
        cls = "card attn"
    else:
        status = pill("fail", "No captured conversations")
        note = "No captured conversations were recorded during the 30-day evaluation window."
        cls = "card bad"
    return f'<div class="{cls}">{head}<p>{status}</p><p>{e(note)}</p>{facts}</div>'


# ================================================================= Setup ===
def _checks_list(checks: list[Check]) -> str:
    return '<ul class="ck plain">' + "".join(check_row(c.state, c.label, c.detail) for c in checks) + "</ul>"


def _step(n: int, title: str, state: str, inner: str) -> str:
    label = {"done": ("ok", "Done"), "todo": ("warn", "To do"), "wait": ("idle", "Waiting for earlier steps")}[state]
    return f'<div class="card"><h2>Step {n}: {e(title)} {pill(*label)}</h2>{inner}</div>'


def _group_form(ctx: Ctx, group: str, keys: list[str], ticks: dict[str, float]) -> str:
    labels = dict(CHECKLIST)
    boxes = ""
    for key in keys:
        when = f' <span class="cap">({e(fmt_time(ticks[key], ctx))})</span>' if key in ticks else ""
        boxes += (
            f'<label class="chk"><input type="checkbox" name="done" value="{e(key)}"'
            f'{" checked" if key in ticks else ""}> {e(labels[key])}{when}</label>'
        )
    inner = f'<input type="hidden" name="group" value="{e(group)}">{boxes}<div class="acts"><button class="sec">Save ticks</button></div>'
    return form(ctx, "/setup/check", inner)


def page_setup(ctx: Ctx) -> str:
    app, store = ctx.app, ctx.app.store
    profile = store.profile()
    ticks = store.checklist()
    ts, checks = saved_results(app)
    steps = []

    ok1 = bool(profile["business_name"] and profile["twilio_number"] and profile["owner_number"])
    steps.append(
        _step(
            1,
            "Business details",
            "done" if ok1 else "todo",
            f'<p>Business name, the Twilio number customers are forwarded to, and the owner\'s mobile for alerts. '
            f'{"<b>" + e(profile["business_name"]) + "</b> " + e(profile["twilio_number"]) if ok1 else ""}</p>'
            '<div class="acts"><a class="btn sec" href="/settings">Edit business details</a></div>',
        )
    )

    has_creds = app.twilio_client() is not None
    sid_now = app.store.secrets().get("twilio_account_sid") or app.settings.twilio_account_sid
    creds_form = form(
        ctx,
        "/setup/twilio",
        field("Twilio Account SID", "account_sid", sid_now, 'Starts with "AC". Find it on the first page of the Twilio console.', extra='autocomplete="off" spellcheck="false"')
        + field("Twilio Auth Token", "auth_token", "", "Saved privately and never displayed again. Leave blank to keep the saved one." if has_creds else "Click \"Show\" next to Auth Token in the Twilio console and paste it here.", kind="password", extra='autocomplete="off"')
        + '<div class="acts"><button>Save and test the connection</button></div>',
    )
    result = ""
    if checks:
        result = f'<h3>Connection test{(" (" + e(fmt_time(ts, ctx)) + ")") if ts else ""}</h3>' + _checks_list(checks)
        needs_fix = any(c.key in ("voice_webhook", "sms_webhook") and c.state == "fail" for c in checks)
        acts = f'{form(ctx, "/setup/twilio/test", "<button class=sec>Run the test again</button>")}'
        if needs_fix:
            acts += form(ctx, "/setup/twilio/fix", '<button>Fix it for me</button><div class="hint">Points your Twilio number at this server.</div>')
        result += f'<div class="acts">{acts}</div>'
    twilio_ok = bool(checks) and not any(c.state == "fail" for c in checks)
    steps.append(_step(2, "Connect Twilio", "done" if twilio_ok else "todo", creds_form + result))

    published = store.wording_published()
    steps.append(
        _step(
            3,
            "Approve the message wording",
            "done" if published else "todo",
            "<p>The owner reads the exact texts and approves them. The approval (who, when, how) is kept on record.</p>"
            '<div class="acts"><a class="btn sec" href="/wording">Open the wording page</a></div>',
        )
    )

    blockers = live_blockers(app)
    if app.settings.dry_run:
        inner = "<p>In test mode nothing is sent. Switch to live so you can test with real phones.</p>"
        if blockers:
            inner += '<ul class="plain">' + "".join(f"<li>{e(b)}</li>" for b in blockers) + "</ul>"
        inner += form(ctx, "/setup/live", '<input type="hidden" name="action" value="on"><div class="acts">'
                      f'<button{" disabled" if blockers else ""}>Switch to live mode</button></div>',
                      confirm="Real texts will now be sent to callers. Continue?")
        steps.append(_step(4, "Switch to live mode", "wait" if blockers else "todo", inner))
    else:
        inner = ('<p>Live since the last switch. Use this if you ever need to stop texting right now. '
                 '<b>Also turn off call forwarding on the phone</b>, or callers will hear the pause message.</p>'
                 + form(ctx, "/setup/live", '<input type="hidden" name="action" value="off"><div class="acts"><button class="danger">Pause: back to test mode</button></div>',
                        confirm="Texting will stop. Remember to switch off call forwarding too. Continue?"))
        steps.append(_step(4, "Live mode", "done", inner))

    if store.is_suspended():
        reason_txt = e(store.suspended_reason() or "Suspended by administrator")
        susp_html = (
            f'<div class="card bad"><h2>Service suspended {pill("fail", "Suspended")}</h2>'
            f'<p>Reason: <b>{reason_txt}</b>. Forwarded calls hear a neutral message and no automated texts or alerts are sent. '
            'STOP, START, and HELP replies remain active.</p>'
            + form(ctx, "/setup/suspend", '<input type="hidden" name="action" value="reactivate"><div class="acts"><button>Reactivate service</button></div>')
            + "</div>"
        )
    else:
        susp_html = (
            '<div class="card"><h2>Suspend automated responses</h2>'
            '<p>Stops automated texts and owner alerts immediately while playing a neutral call message to forwarded callers.</p>'
            + form(
                ctx,
                "/setup/suspend",
                '<input type="hidden" name="action" value="suspend">'
                + field("Reason (recorded in change log)", "reason", "", "Example: Seasonal pause requested by owner")
                + '<div class="acts"><button class="danger">Suspend service</button></div>',
                confirm="Stop all automated texts and owner alerts for this business?",
            )
            + "</div>"
        )
    steps.append(susp_html)

    alert_inner = (
        "<p>Send a real test alert to the owner's phone and email, then tick what the owner confirms.</p>"
        '<div class="acts">'
        + form(ctx, "/setup/test-text", "<button class=sec>Send test text to the owner</button>")
        + form(ctx, "/setup/test-email", "<button class=sec>Send test email to the owner</button>")
        + "</div>"
        + _group_form(ctx, "alerts", ["alert_text_received", "number_saved", "alert_email_received"], ticks)
        + '<p class="hint">Saving the number as a contact matters: iPhones can hide texts from unknown numbers.</p>'
    )
    live = not app.settings.dry_run
    steps.append(_step(5, "Check the lead alerts", "done" if {"alert_text_received", "number_saved"} <= set(ticks) else ("todo" if live else "wait"), alert_inner))

    fwd = form(
        ctx,
        "/settings/forwarding",
        field("Phone carrier", "carrier", profile["carrier"], "For example Rogers, Telus, Bell, Fido.")
        + textarea("How to switch forwarding ON", "forward_on", profile["forward_on"], "Write the exact steps for this owner's phone. Often a code such as **61*number# for no-answer and **67*number# for busy; confirm with the carrier and test it.")
        + textarea("How to switch forwarding OFF", "forward_off", profile["forward_off"], "Written dialer steps so the owner can turn off call forwarding anytime without needing assistance.")
        + '<div class="acts"><button class="sec">Save carrier steps</button></div>',
    )
    steps.append(
        _step(
            6,
            "Set up call forwarding",
            "done" if {"forwarding_done", "shutoff_given"} <= set(ticks) else "todo",
            "<p>Unanswered and busy calls must be forwarded to the Text-Back Number. "
            "<b>Tell the owner:</b> forwarded callers hear a short message and do not reach voicemail.</p>"
            + fwd
            + _group_form(ctx, "forwarding", ["forwarding_done", "shutoff_given"], ticks),
        )
    )

    tests = "<p>From a different phone, call the business number and let it ring out. Add that phone to <i>Test phones</i> in Settings first so the test is not counted in the evaluation.</p>"
    test_keys = ["test_call_text", "test_book", "test_stop"]
    steps.append(_step(7, "Test it from a customer's phone", "done" if all(k in ticks for k in ["test_call_text", "test_stop"]) else ("todo" if live else "wait"), tests + _group_form(ctx, "tests", test_keys, ticks)))

    gl = go_live_blockers(app)
    start = store.go_live_ts()
    if start:
        text = (f"Hello, this is to confirm that the missed-call text-back service for {profile['business_name']} "
                f"passed its live test and is active as of {fmt_date(start, ctx)}. Your 30-day evaluation period runs until "
                f"{fmt_date(start + 30 * 86400, ctx)}.")
        inner = f'<p>Confirmed on <b>{e(fmt_date(start, ctx))}</b>. Send this to the owner if you have not already (it is also emailed when email is set up):</p><div class="bubble">{e(text)}</div>'
        steps.append(_step(8, "Confirm go-live", "done", inner))
    else:
        inner = "<p>This starts the 30-day evaluation and records the Go-Live Date.</p>"
        if gl:
            inner += '<ul class="plain">' + "".join(f"<li>{e(b)}</li>" for b in gl) + "</ul>"
        inner += form(ctx, "/setup/confirm-golive", f'<div class="acts"><button{" disabled" if gl else ""}>Confirm go-live today</button></div>', confirm="Start the 30-day evaluation today?")
        steps.append(_step(8, "Confirm go-live", "todo" if not gl else "wait", inner))
    body = '<h1>Setup</h1><p class="lead">Work down the list. Each step turns green when it is really done.</p>' + "".join(steps)
    return layout(ctx, "Setup", body)


# =============================================================== Wording ===
def page_wording(ctx: Ctx) -> str:
    app, store = ctx.app, ctx.app.store
    profile = store.profile()
    draft = store.wording_draft()
    fields = draft["fields"]
    hours_label = app.settings.businesses[0].hours.label if app.settings.businesses else "8am-6pm"
    problems, warnings = validate_wording(fields, draft["booking_enabled"], draft["booking_url"], profile["business_name"], hours_label)
    previews = render_previews(fields, draft["booking_enabled"], draft["booking_url"], profile["business_name"], hours_label)
    bubbles = "".join(
        f'<h3>{e(p.label)}</h3><div class="bubble">{e(p.text)}</div><div class="meta">{p.segments} text segment{"" if p.segments == 1 else "s"} &middot; {"plain characters" if p.gsm else "special characters (costs more)"}</div>'
        for p in previews
    )
    inputs = ""
    for wf in FIELDS:
        inputs += textarea(wf.label, f"f_{wf.key}", fields[wf.key], e(wf.help), extra=f'data-field="{e(wf.key)}" maxlength="300"')
    locked = (
        '<p>These parts are added automatically and cannot be removed: '
        '<span class="locked">Hi, this is [business].</span> at the start of the first text, '
        '<span class="locked">Reply STOP to opt out.</span> at the end of it, and the STOP/START/HELP replies.</p>'
    )
    booking = (
        '<h3>Booking link</h3><p class="hint">Sent only after a customer replies BOOK. It must be a page on the business\'s own website, '
        "starting with https://, never a shortened link.</p>"
        f'<label class="chk"><input type="checkbox" name="booking_enabled" {"checked" if draft["booking_enabled"] else ""}> Offer the booking link (adds "Reply BOOK for our booking link." to the first text)</label>'
        + field("Booking page address", "booking_url", draft["booking_url"], "Example: https://example.com/book", kind="text", extra='autocomplete="off" spellcheck="false"')
    )
    left = form(
        ctx,
        "/wording/draft",
        locked + booking + "<h3>The messages</h3>" + inputs
        + '<div class="acts"><button>Save draft</button></div>',
        extra_attrs=f'id="wording-form" data-csrf="{e(ctx.csrf)}"',
    )
    prob_html = ""
    if problems or warnings:
        prob_html = '<ul class="plain">' + "".join(f"<li><b>Fix:</b> {e(p)}</li>" for p in problems) + "".join(f"<li>Tip: {e(w)}</li>" for w in warnings) + "</ul>"
    status = (
        pill("ok", "Approved wording is up to date") if store.wording_published() and not store.draft_differs()
        else pill("warn", "Draft not approved yet")
    )
    publish_form = form(
        ctx,
        "/wording/publish",
        '<p class="hint">Approval is recorded with the time, your name and how the owner approved it. The approved text is exactly what gets sent.</p>'
        + field("Approved by (owner's name)", "approved_by", "")
        + '<label for="method">How did they approve it?</label><select id="method" name="method">'
        + "".join(f'<option>{e(m)}</option>' for m in METHODS) + "</select>"
        + field("Note (optional)", "note", "", "For example: the date of the email.")
        + f'<div class="acts"><button{" disabled" if problems else ""}>Approve and use this wording</button></div>',
        confirm="Use this wording for all future texts?",
    )
    reset = form(ctx, "/wording/reset", '<button class="sec">Reset draft to the standard wording</button>', confirm="Throw away your draft?")
    hist = [
        [e(fmt_time(h["ts"], ctx)), e(h["approved_by"]), e(h["method"]), e(h["note"])]
        for h in app.db.wording_recent(10)
    ]
    body = (
        f'<h1>Message wording {status}</h1><p class="lead">Edit on the left, see exactly what customers get on the right.</p>'
        f'<div class="row"><div class="c2"><div class="card">{left}</div></div>'
        f'<div class="c2"><div class="card"><h2>What customers will see</h2><div id="problems">{prob_html}</div>'
        f'<div id="preview"><div class="phone">{bubbles}</div></div></div></div></div>'
        f'<div class="card"><h2>Approve the wording</h2>{publish_form}<div class="acts">{reset}</div></div>'
        f'<div class="card"><h2>Approval history</h2>{table(["When", "Approved by", "How", "Note"], hist, "No approvals yet.")}</div>'
    )
    return layout(ctx, "Wording", body)


# =============================================================== Activity ===
def page_activity(ctx: Ctx) -> str:
    app = ctx.app
    number = _biz_number(ctx)
    review = app.db.replies_needing_review(number) if number else []
    rows = []
    for m in review:
        buttons = form(ctx, "/activity/review", f'<input type="hidden" name="id" value="{m["id"]}"><button name="review" value="job">About a job</button> <button class="sec" name="review" value="not_job">Not about a job</button>')
        rows.append([e(fmt_time(m["ts"], ctx)), e(mask_number(m["number"])), e(m["body"]), buttons])
    review_card = ""
    if rows:
        review_card = (
            '<div class="card attn"><h2>Replies that need your decision</h2>'
            '<p class="cap">Only replies about a quote, price, availability or booking count as captured leads. Please mark each one.</p>'
            + table(["When", "From", "Reply", "Decide"], rows) + "</div>"
        )
    calls = []
    for c in app.db.recent_calls(40):
        result = REASON_LABELS.get(c["reason"], "Test call (not counted)" if c["is_test"] else "Missed call")
        calls.append([e(fmt_time(c["ts"], ctx)), e(mask_number(c["number"]) if c["number"] else "withheld"), e(result), e(STATUS_LABELS.get(c["sms_status"], c["sms_status"]))])
    msgs = []
    for m in app.db.recent_messages(60):
        direction = "Sent" if m["direction"] == "out" else "Received"
        detail = STATUS_LABELS.get(m["status"], m["status"])
        if m["direction"] == "in":
            detail = CLASS_LABELS.get(m["classification"], m["classification"])
            if m["review"]:
                detail += " (you marked: " + ("job" if m["review"] == "job" else "not a job") + ")"
        elif m["delivery"]:
            detail += f", {m['delivery']}"
        msgs.append([e(fmt_time(m["ts"], ctx)), direction, e(mask_number(m["number"])), e(m["body"][:120]), e(detail)])
    body = (
        '<h1>Activity</h1><p class="lead">Every call and text, newest first. Caller numbers are partly hidden.</p>'
        + review_card
        + f'<div class="card"><h2>Calls</h2>{table(["When", "Caller", "What it was", "Text"], calls, "No calls yet.")}</div>'
        + f'<div class="card"><h2>Texts</h2>{table(["When", "", "Number", "Message", "Status"], msgs, "No texts yet.")}</div>'
    )
    return layout(ctx, "Activity", body)


# ================================================================ Report ===
def page_report(ctx: Ctx, rng: str = "30") -> str:
    app = ctx.app
    now = app.clock()
    start = app.store.go_live_ts()
    choices = [("7", "Last 7 days"), ("30", "Last 30 days")]
    if start:
        choices.insert(0, ("eval", "Evaluation period"))
    if rng == "eval" and start:
        since, until = start, start + 30 * 86400
    else:
        rng = rng if rng in ("7", "30") else "30"
        since, until = now - int(rng) * 86400, now + 1
    rep = build_report(app, since, until)
    s = rep["stats"]
    biz = app.settings.businesses[0] if app.settings.businesses else None
    number = _biz_number(ctx)
    monthly_used = app.db.count_out(number, now - 30 * 86400) if number else 0
    monthly_cap = app.settings.limits.monthly_send_cap_per_business
    tabs = " ".join(f'<a class="btn {"" if k == rng else "sec"}" href="/report?range={k}">{e(t)}</a>' for k, t in choices)
    summary = table(
        ["Measure", "Count"],
        [
            ["Eligible missed calls (texted or textable mobile callers, test calls excluded)", str(s.get("eligible_calls", 0))],
            ["Automatic texts sent", str(s.get("texts_sent", 0))],
            ["...confirmed delivered by the carrier", str(s.get("delivered", 0))],
            ["Captured conversations (customer replied about a job)", f"<b>{s.get('captured', 0)}</b>"],
            ["Replies still waiting for a decision", str(s.get("needs_review", 0))],
            ["Landline callers (no text possible)", str(s.get("landline", 0))],
            ["Ignored calls (owner, staff, blocked, withheld)", str(s.get("ignored", 0))],
            ["Test calls (not counted)", str(s.get("test_calls", 0))],
            ["Opt-outs", str(s.get("optouts", 0))],
            ["Automated texts (last 30 days)", f"{monthly_used} / {monthly_cap}" if monthly_cap > 0 else str(monthly_used)],
        ],
    )
    rows = []
    for r in rep["rows"][::-1][:200]:
        replies = "<br>".join(f'{e(fmt_time(x["ts"], ctx, False))}: {e(x["body"][:90])} <span class="cap">({e(x["label"])}{", counts" if x["counts"] else ""})</span>' for x in r["replies"]) or '<span class="cap">no reply</span>'
        rows.append([e(fmt_time(r["when"].timestamp(), ctx)), e(r["caller"]), e(r["result"]), e(r["text_status"] + (", " + r["delivery"] if r["delivery"] else "")), replies])
    mail = ""
    owner_email = app.store.profile()["owner_email"] or (biz.owner_email if biz else "")
    if owner_email and app.mailer.config.configured:
        mail = form(ctx, "/report/email", f'<input type="hidden" name="range" value="{e(rng)}"><button class="sec">Email this report to the owner</button>')
    body = (
        f'<h1>Report</h1><p class="lead">{e(rep["since"].strftime("%b %d"))} to {e(rep["until"].strftime("%b %d, %Y"))}.</p>'
        f'<div class="noprint acts">{tabs} <a class="btn sec" href="/report.csv?range={e(rng)}">Download spreadsheet (CSV)</a> '
        f'<a class="btn sec" href="/audit.csv">Download audit log (CSV)</a> '
        f'<button class="sec" onclick="window.print()">Print</button> {mail}</div>'
        f'<div class="card"><h2>Summary</h2>{summary}</div>'
        f'<div class="card"><h2>Every call</h2>{table(["Call", "Caller", "Result", "Text", "Reply"], rows, "No calls in this period.")}</div>'
    )
    return layout(ctx, "Report", body)


# =============================================================== Settings ===
def page_settings(ctx: Ctx) -> str:
    app, store = ctx.app, ctx.app.store
    p = store.profile()
    tz_opts = "".join(f'<option{" selected" if t == p["timezone"] else ""}>{e(t)}</option>' for t in TIMEZONES)
    days = "".join(
        f'<label class="chk" style="display:inline-block;margin-right:14px"><input type="checkbox" name="days" value="{d}"{" checked" if d in p["days"] else ""}> {d.title()}</label>'
        for d in DAYS
    )
    business = form(
        ctx,
        "/settings/business",
        field("Business name", "business_name", p["business_name"], "Exactly as customers know it. It appears at the start of every text.")
        + field("Text-Back Number (the Twilio number)", "twilio_number", p["twilio_number"], "Example: 250-555-0183. Calls the owner misses are forwarded here.")
        + field("Owner's mobile number (lead alerts by text)", "owner_number", p["owner_number"], "Must be different from the Text-Back Number.")
        + field("Owner's email (lead alerts by email)", "owner_email", p["owner_email"], "A second channel that does not depend on iPhone or carrier filters.", kind="email")
        + '<label for="timezone">Time zone</label>'
        + f'<select id="timezone" name="timezone">{tz_opts}</select>'
        + f'<div class="row"><div class="c2">{field("Opens", "hours_start", p["hours_start"], kind="time")}</div><div class="c2">{field("Closes", "hours_end", p["hours_end"], kind="time")}</div></div>'
        + f'<label>Open days</label>{days}'
        + '<div class="acts"><button>Save business details</button></div>',
    )
    numbers = form(
        ctx,
        "/settings/numbers",
        textarea("Test phones", "test_numbers", "\n".join(p["test_numbers"]), "Your own phone and any phone you test with. They get the texts so you can see them, but are never counted in reports.")
        + textarea("Owner and staff phones", "ignore_numbers", "\n".join(p["ignore_numbers"]), "Calls from these are never texted back and never counted.")
        + textarea("Blocked numbers", "blocked_numbers", "\n".join(p["blocked_numbers"]), "Spam and robocall numbers. One per line.")
        + '<div class="acts"><button>Save phone lists</button></div>',
    )
    smtp_ready = app.mailer.config.configured
    has_pw = bool(store.secrets().get("smtp_password"))
    sec_opts = "".join(f'<option value="{v}"{" selected" if v == p["smtp_security"] else ""}>{t}</option>' for v, t in (("starttls", "STARTTLS (port 587)"), ("ssl", "SSL (port 465)")))
    email = form(
        ctx,
        "/settings/email",
        "<p>Needed to email each lead to the owner, send reports, and warn you if something breaks. Any email account that allows SMTP works (for example a free Brevo account, or Gmail with an app password).</p>"
        + field("Mail server", "smtp_host", p["smtp_host"], "Example: smtp-relay.brevo.com or smtp.gmail.com")
        + f'<div class="row"><div class="c2">{field("Port", "smtp_port", p["smtp_port"], kind="number")}</div><div class="c2"><label for="smtp_security">Security</label><select id="smtp_security" name="smtp_security">{sec_opts}</select></div></div>'
        + field("Username", "smtp_user", p["smtp_user"], extra='autocomplete="off"')
        + field("Password", "smtp_password", "", "Saved privately and never shown again. Leave blank to keep the saved one." if has_pw else "Use an app password, not your normal password.", kind="password", extra='autocomplete="off"')
        + field("Send from (email address)", "smtp_from", p["smtp_from"], kind="email")
        + field("Your email (service warnings go here)", "provider_email", p["provider_email"], kind="email")
        + f'<label class="chk"><input type="checkbox" name="weekly_report" {"checked" if p["weekly_report"] else ""}> Email the owner a short weekly summary</label>'
        + '<div class="acts"><button>Save email settings</button></div>',
    )
    privacy = form(
        ctx,
        "/privacy/erase",
        '<p>If a customer asks, erase everything stored about their phone number. Their opt-out is kept so they are never texted again.</p>'
        + field("Phone number", "number", "")
        + '<div class="acts"><button class="danger">Erase this person\'s history</button></div>',
        confirm="Erase all stored calls and texts for this number? This cannot be undone.",
    )
    audit = table(["When", "Who", "What"], [[e(fmt_time(a["ts"], ctx)), e(a["actor"]), e(a["action"] + (": " + a["detail"] if a["detail"] else ""))] for a in app.db.audit_recent(25)], "No changes yet.")
    body = (
        '<h1>Settings</h1><p class="lead">Everything you change here is recorded below.</p>'
        f'<div class="card"><h2>Business details</h2>{business}</div>'
        f'<div class="card"><h2>Phone lists</h2>{numbers}</div>'
        f'<div class="card"><h2>Email {pill("ok", "Set up") if smtp_ready else pill("idle", "Not set up")}</h2>{email}'
        f'<div class="acts">{form(ctx, "/settings/email/test", "<button class=sec>Send a test email</button>")}</div></div>'
        f'<div class="card"><h2>Privacy requests</h2>{privacy}</div>'
        f'<div class="card"><h2>Change log</h2>{audit}</div>'
    )
    return layout(ctx, "Settings", body)


# ================================================================ How it works ===
def page_how(ctx: Ctx) -> str:
    app = ctx.app
    p = app.store.profile()
    name = e(p["business_name"] or "your business")
    days = app.settings.retention_days
    body = f"""
<h1>How it works</h1><p class="lead">A plain-language page you can read with the business owner.</p>
<div class="card"><h2>What happens when a call is missed</h2><ol>
<li>A customer calls {name} and nobody answers, or the line is busy.</li>
<li>The phone company forwards that call to the Text-Back Number.</li>
<li>The customer hears a short message, and gets <b>one</b> text from {name} within seconds.</li>
<li>If they reply, the owner gets the reply on their phone{" and by email" if (p["owner_email"] or (app.settings.businesses and app.settings.businesses[0].owner_email)) else ""}.</li>
<li>The system answers common replies on its own (quote, call me, booking link). Everything else waits for the owner.</li></ol></div>
<div class="card"><h2>What it will never do</h2><ul class="plain">
<li>Text anyone who did not just phone the business (STOP, START and HELP are always answered).</li>
<li>Text a customer who replied STOP, ever again.</li>
<li>Send advertising, special offers, or links in the first text.</li>
<li>Record phone calls. No call audio is stored.</li>
<li>Share caller details with anyone else or sell them.</li></ul></div>
<div class="card"><h2>What the owner should know</h2><ul class="plain">
<li><b>Voicemail:</b> callers who are forwarded hear a short message, then the call ends. They do not reach the phone's voicemail. They can reply to the text instead.</li>
<li><b>Landlines</b> cannot receive texts, and some phones hide texts from unknown numbers. That is why leads are also sent by email.</li>
<li><b>Switch-off:</b> the owner can turn off call forwarding at any time using the written steps. No permission needed.</li>
<li><b>Setup &amp; texting:</b> no app, no separate Twilio account, and no number port needed. Conditional forwarding uses the owner's existing number and carrier, while automated texts run through the configured Twilio number.</li></ul></div>
<div class="card"><h2>What is stored, and for how long</h2>{table(["What", "Where", "Kept"], [
["Call times and caller numbers", "This server", f"{days} days, then deleted"],
["Texts sent and received", "This server", f"{days} days, then deleted"],
["Opt-out list (so nobody is texted after saying STOP)", "This server", "Until the service ends"],
["Message approvals and a change log (no caller details)", "This server", "For the life of the service"],
["Twilio login", "A private file on this server, never in the database or logs", "Until removed"]])}
<p class="cap">Version {e(__version__)}. Timezone {e(p["timezone"])}.</p></div>
"""
    return layout(ctx, "How it works", body)


# =================================================================== Demo ===
def page_demo(ctx: Ctx) -> str:
    app = ctx.app
    number = _biz_number(ctx)
    if not number:
        return layout(ctx, "Demo", '<h1>Demo</h1><div class="card attn"><p>Fill in the business details first (Settings).</p></div>')
    if not app.settings.dry_run:
        return layout(ctx, "Demo", '<h1>Demo</h1><div class="card"><p>The demo only works in test mode, so it can never text a real person. Pause the service first if you need it.</p></div>')
    convo = [m for m in reversed(app.db.recent_messages(60)) if m["number"] == DEMO_NUMBER or (m["direction"] == "out" and m["number"] == DEMO_NUMBER)]
    bubbles = ""
    for m in convo:
        mine = m["direction"] == "out"
        bubbles += f'<div class="bubble{" me" if mine else ""}">{e(m["body"])}</div><div class="meta">{"Service" if mine else "Customer"} &middot; {e(STATUS_LABELS.get(m["status"], m["status"]))}</div>'
    bubbles = bubbles or '<p class="cap">No demo conversation yet.</p>'
    buttons = "".join(
        form(ctx, "/demo/reply", f'<input type="hidden" name="text" value="{e(t)}"><button class="sec">{e(t)}</button>')
        for t in ("BOOK", "How much for a 2 bedroom?", "CALL", "STOP")
    )
    body = (
        '<h1>Demo</h1><p class="lead">Show the owner exactly what a customer would experience. Nothing is really sent in test mode.</p>'
        f'<div class="row"><div class="c2"><div class="card"><h2>1. Pretend a call was missed</h2>'
        + form(ctx, "/demo/call", '<button>Simulate a missed call</button>')
        + "<h2 style=\"margin-top:18px\">2. Pretend the customer replies</h2>"
        + f'<div class="acts">{buttons}</div>'
        + form(ctx, "/demo/reply", field("Or type your own reply", "text", "") + '<div class="acts"><button class="sec">Send reply</button></div>')
        + form(ctx, "/demo/clear", '<div class="acts"><button class="sec">Clear the demo</button></div>')
        + f'</div></div><div class="c2"><div class="card"><h2>The customer\'s phone</h2><div class="phone">{bubbles}</div></div></div></div>'
        f'<p class="cap">Demo uses the fictional number {DEMO_NUMBER}, which is never counted in reports.</p>'
    )
    return layout(ctx, "Demo", body)
