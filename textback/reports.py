"""Report rows, plain-text summaries, and formula-safe CSV exports with masked caller numbers."""

from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .util import mask_number

if TYPE_CHECKING:
    from .server import App

STATUS_LABELS = {
    "sent": "Sent",
    "dry_run": "Test mode (not sent)",
    "pending": "Waiting to retry",
    "sending": "Sending",
    "failed": "Failed",
    "received": "Received",
    "skipped_optout": "Not sent: opted out",
    "skipped_cooldown": "Not sent: already texted recently",
    "skipped_loop": "Not sent: too many texts to this number",
    "skipped_cap": "Not sent: daily limit reached",
    "skipped_invalid": "Not sent: number cannot be texted",
    "skipped_landline": "Not sent: landline",
    "skipped_suspended": "Not sent: service suspended",
}
REASON_LABELS = {
    "no_caller_id": "Ignored: caller ID withheld",
    "own_number": "Ignored: our own number",
    "internal": "Ignored: owner or staff number",
    "blocked": "Ignored: blocked number",
    "landline": "Landline: no text possible",
    "suspended": "Ignored: service suspended",
}
CLASS_LABELS = {
    "call": "Asked for a call",
    "book": "Asked for the booking link",
    "details": "Sent move details",
    "quote": "Asked about price",
    "other": "Other reply",
    "not_job": "Not job-related",
    "optout": "Opt-out (STOP)",
    "optin": "Opt-in (START)",
    "help": "Asked for help",
    "unsolicited": "Texted without calling",
    "blocked": "Blocked number",
    "suspended": "Ignored (suspended)",
    "ignored": "Ignored",
}
CAPTURE_CLASSES = ("call", "book", "details", "quote")


def reply_counts(classification: str, review: str) -> bool:
    if review == "not_job":
        return False
    return classification in CAPTURE_CLASSES or (classification == "other" and review == "job")


def _active_identity(app: App) -> tuple[str, str]:
    profile = app.store.profile()
    biz = app.settings.businesses[0] if app.settings.businesses else None
    number = str(profile.get("twilio_number") or (biz.twilio_number if biz else "") or "")
    name = str(profile.get("business_name") or (biz.name if biz else "") or "")
    return number, name


def build_report(app: App, since: float, until: float) -> dict[str, Any]:
    number, _ = _active_identity(app)
    tz = app.settings.dashboard_timezone
    calls = app.db.calls_between(number, since, until) if number else []
    msgs = app.db.messages_between(number, since, until + 86400) if number else []
    texts = {
        m["call_id"]: m
        for m in msgs
        if m["direction"] == "out" and m["purpose"] == "missed_call" and m["call_id"]
    }
    eligible_calls = [c for c in calls if c["kind"] == "missed" and c["reason"] == "" and not c["is_test"]]
    # Match db.stats() attribution: each inbound reply counts only toward its single latest prior eligible call in 24h.
    replies_by_call: dict[int, list[dict[str, Any]]] = {}
    inbound: dict[str, list[dict[str, Any]]] = {}
    for m in msgs:
        if m["direction"] != "in":
            continue
        inbound.setdefault(m["number"], []).append(m)
        prior = [c for c in eligible_calls if c["number"] == m["number"] and c["ts"] < m["ts"] <= c["ts"] + 86400]
        if prior:
            latest = max(prior, key=lambda c: (c["ts"], c["id"]))
            replies_by_call.setdefault(latest["id"], []).append(m)

    rows: list[dict[str, Any]] = []
    for c in calls:
        counted_call = c["kind"] == "missed" and c["reason"] == "" and not c["is_test"]
        text = texts.get(c["id"])
        source_replies = (
            replies_by_call.get(c["id"], [])
            if counted_call
            else [
                m
                for m in inbound.get(c["number"], [])
                if c["ts"] < m["ts"] <= c["ts"] + 86400
            ]
        )
        replies = [
            {
                "ts": m["ts"],
                "body": m["body"],
                "label": CLASS_LABELS.get(m["classification"], m["classification"]),
                "classification": m["classification"],
                "review": m["review"],
                "counts": counted_call and reply_counts(m["classification"], m["review"]),
            }
            for m in source_replies
        ]
        if c["kind"] == "ignored" or c["reason"]:
            result = REASON_LABELS.get(c["reason"], c["reason"])
        elif c["is_test"]:
            result = "Test call (not counted)"
        else:
            result = "Missed call"
        rows.append(
            {
                "when": datetime.fromtimestamp(c["ts"], tz),
                "caller": mask_number(c["number"]) if c["number"] else "withheld",
                "result": result,
                "counted": counted_call,
                "text_status": STATUS_LABELS.get(text["status"], text["status"]) if text else "",
                "delivery": (text["delivery"] if text else "") or "",
                "replies": replies,
            }
        )
    return {
        "rows": rows,
        "stats": app.db.stats(number, since, until) if number else {},
        "since": datetime.fromtimestamp(since, tz),
        "until": datetime.fromtimestamp(until, tz),
    }


def _safe(cell: object) -> str:
    """Stop spreadsheet programs from running a customer's text as a formula."""
    text = str(cell)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def report_csv(report: dict[str, Any]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "Call time", "Caller (partly hidden)", "Result", "Counted as missed call",
            "Text sent", "Delivery", "Reply time", "Reply", "Reply type", "Counts as captured",
        ]
    )  # fmt: skip
    for row in report["rows"]:
        base = [
            row["when"].strftime("%Y-%m-%d %H:%M"),
            row["caller"],
            row["result"],
            "yes" if row["counted"] else "no",
            row["text_status"],
            row["delivery"],
        ]
        if not row["replies"]:
            writer.writerow([_safe(c) for c in [*base, "", "", "", ""]])
        for reply in row["replies"]:
            when = datetime.fromtimestamp(reply["ts"], row["when"].tzinfo)
            writer.writerow(
                [
                    _safe(c)
                    for c in [
                        *base,
                        when.strftime("%Y-%m-%d %H:%M"),
                        reply["body"],
                        reply["label"],
                        "yes" if reply["counts"] else "no",
                    ]
                ]
            )
    return buffer.getvalue()


def summary_text(app: App, days: int = 7) -> str:
    """A plain-language summary for the owner (weekly email / on request)."""
    number, name = _active_identity(app)
    now = app.clock()
    stats = app.db.stats(number, now - days * 86400, now + 1) if number else {}
    monthly_used = app.db.count_out(number, now - 30 * 86400) if number else 0
    monthly_cap = app.settings.limits.monthly_send_cap_per_business
    lines = [
        f"{name or 'Missed-call text-back'}: missed-call text-back, last {days} days",
        "",
        f"Missed calls handled: {stats.get('eligible_calls', 0)}",
        f"Automatic texts sent: {stats.get('texts_sent', 0)} (delivered: {stats.get('delivered', 0)})",
        f"Customers who replied about a job: {stats.get('captured', 0)}",
        f"Replies waiting for your review: {stats.get('needs_review', 0)}",
        f"Opt-outs: {stats.get('optouts', 0)}",
        f"Automated texts used (last 30 days): {monthly_used}" + (f" / {monthly_cap}" if monthly_cap > 0 else ""),
    ]
    return "\n".join(lines)


def audit_csv(app: App) -> str:
    """Export dispute-ready audit log and wording approval history as formula-safe CSV."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    tz = app.settings.dashboard_timezone
    writer.writerow(["Time", "Record type", "Actor / Approver", "Action / Method", "Detail / Snapshot"])
    rows: list[tuple[float, str, str, str, str]] = []
    for a in app.db.audit_recent(500):
        rows.append((float(a["ts"]), "audit", str(a["actor"]), str(a["action"]), str(a["detail"])))
    for w in app.db.wording_recent(200):
        detail = f"note={w['note']} snapshot={w['snapshot']}" if w["note"] else f"snapshot={w['snapshot']}"
        rows.append((float(w["ts"]), "wording_approval", str(w["approved_by"]), str(w["method"]), detail))
    rows.sort(key=lambda item: item[0], reverse=True)
    for ts, kind, actor, action, detail in rows:
        stamp = datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")
        writer.writerow([_safe(c) for c in (stamp, kind, actor, action, detail)])
    return buffer.getvalue()
