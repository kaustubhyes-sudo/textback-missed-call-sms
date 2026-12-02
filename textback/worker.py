"""Background thread: retries failed sends and runs daily maintenance."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime
from logging import INFO

from .checks import run_health_check
from .logging_setup import event
from .reports import summary_text
from .runtime import weekly_report_enabled
from .server import App

PROCESSED_KEEP_SECONDS = 7 * 86400


def run_maintenance(app: App) -> dict[str, object]:
    """Purge records past retention, then take a rotated, consistent backup."""
    settings = app.settings
    now = app.clock()
    purged = app.db.purge(now - settings.retention_days * 86400, now - PROCESSED_KEEP_SECONDS)
    backup_dir = settings.data_dir / "backups"
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d")
    target = backup_dir / f"textback-{stamp}.sqlite3"
    app.db.backup(target)
    backups = sorted(backup_dir.glob("textback-*.sqlite3"))
    for old in backups[: -settings.backup_keep]:
        old.unlink(missing_ok=True)
    result: dict[str, object] = {"purged": purged, "backup": target.name}
    if app.twilio_client() is not None:
        checks = run_health_check(app)  # the daily automatic health check
        result["health"] = "ok" if all(c.state != "fail" for c in checks) else "problem"
    result["weekly_report"] = maybe_send_weekly_report(app)
    event(INFO, "maintenance", **result)
    return result


def maybe_send_weekly_report(app: App) -> bool:
    """Monday summary email to the owner (with audit BCC to provider), if enabled and live."""
    profile = app.store.profile()
    biz = app.settings.businesses[0] if app.settings.businesses else None
    owner_email = profile["owner_email"] or (biz.owner_email if biz else "")
    biz_name = profile["business_name"] or (biz.name if biz else "")
    if not (weekly_report_enabled(app.store, app.env) and owner_email and app.mailer.config.configured):
        return False
    if app.settings.dry_run or (biz and biz.suspended):
        return False
    now = app.clock()
    local = datetime.fromtimestamp(now, app.settings.dashboard_timezone)
    if local.weekday() != 0 or now - app.store.get_flag("weekly_report_ts") < 6 * 86400:
        return False
    ok, _ = app.mailer.send(
        owner_email,
        f"Weekly summary: {biz_name}",
        summary_text(app),
        bcc=app.audit_bcc(owner_email),
    )
    if ok:
        app.store.set_flag("weekly_report_ts", now)
        app.db.audit_add(now, "system", "weekly_report_emailed", f"to={owner_email}")
    return ok


class Worker(threading.Thread):
    def __init__(
        self, app: App, interval: float = 10.0, maintenance_every: float = 86400.0
    ) -> None:
        super().__init__(name="textback-worker", daemon=True)
        self.app = app
        self.interval = interval
        self.maintenance_every = maintenance_every
        self._halt = threading.Event()

    def stop(self) -> None:
        self._halt.set()

    def run(self) -> None:
        log = logging.getLogger("textback")
        self._safely(lambda: run_maintenance(self.app), log)
        waited = 0.0
        while not self._halt.wait(self.interval):
            self._safely(self.app.service.process_pending, log)
            waited += self.interval
            if waited >= self.maintenance_every:
                waited = 0.0
                self._safely(lambda: run_maintenance(self.app), log)

    @staticmethod
    def _safely(fn: object, log: logging.Logger) -> None:
        try:
            fn()  # type: ignore[operator]
        except Exception:
            log.exception("worker_error")
