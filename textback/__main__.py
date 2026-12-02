"""Command line: serve (default), check-config, selftest, purge, backup, data export/delete."""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import FrameType

from . import __version__
from .checks import run_twilio_checks
from .config import ConfigError, load_raw_config, parse_settings
from .logging_setup import setup_logging
from .server import App, make_server
from .util import normalize_number
from .worker import Worker, run_maintenance

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _bootstrap(args: argparse.Namespace) -> App | None:
    """Build the App. config.json is optional: the web interface holds the client's settings."""
    env = dict(os.environ)
    env.setdefault("PORT", "8080")
    if not env.get("PUBLIC_BASE_URL"):
        env["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{env['PORT']}"
    try:
        raw, base_dir = load_raw_config(args.config, env, required=False)
        # First boot has no Twilio token yet; the real, strict validation runs in App.reload().
        first = parse_settings(
            raw,
            {**env, "DRY_RUN": "true", "VALIDATE_SIGNATURE": "false", "DASHBOARD_PASSWORD": env.get("DASHBOARD_PASSWORD", "x" * 12)},
            base_dir=base_dir,
            allow_empty=True,
        )
        app = App(first, runtime=raw, env=env, base_dir=base_dir)
        if raw.get("businesses"):
            print(
                "[warn] 'businesses' in config.json is ignored: the business is set up in the web "
                "interface now.",
                file=sys.stderr,
            )
    except ConfigError as exc:
        print("Configuration problems:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        print("Fix the environment variables / config.json and retry. See docs/SETUP-GUIDE.md.", file=sys.stderr)
        return None
    for warning in app.settings.warnings:
        print(f"[warn] {warning}", file=sys.stderr)
    return app


def cmd_check_config(app: App, args: argparse.Namespace) -> int:
    mode = "TEST MODE" if app.settings.dry_run else "LIVE"
    configured = "configured" if app.settings.businesses else "no business set up yet (use the web interface)"
    print(f"config OK ({mode}); {configured}")
    for problem in app.live_blocked:
        print(f"[blocked] {problem}")
    return 0


def cmd_selftest(app: App, args: argparse.Namespace) -> int:
    print(f"== textback {__version__} self-test ({'test mode' if app.settings.dry_run else 'live'}) ==")
    failures = 0
    for check in run_twilio_checks(app):
        mark = {"ok": "ok", "warn": "warn", "skip": "skip", "fail": "FAIL"}[check.state]
        print(f"[{mark}] {check.label}" + (f": {check.detail}" if check.detail else ""))
        failures += check.state == "fail"
    print("== self-test passed ==" if not failures else f"== {failures} problem(s) ==")
    return 1 if failures else 0


def cmd_purge(app: App, args: argparse.Namespace) -> int:
    print(json.dumps(run_maintenance(app), default=str))
    return 0


def cmd_backup(app: App, args: argparse.Namespace) -> int:
    dest = Path(args.out) if args.out else app.settings.data_dir / "backups" / f"manual-{int(time.time())}.sqlite3"
    app.db.backup(dest)
    print(f"backup written to {dest}")
    return 0


def _number_or_fail(args: argparse.Namespace) -> str | None:
    number = normalize_number(args.number)
    if number is None:
        print("invalid number; use E.164 like +12505550183", file=sys.stderr)
    return number


def cmd_export(app: App, args: argparse.Namespace) -> int:
    number = _number_or_fail(args)
    if number is None:
        return 2
    print(json.dumps(app.db.export_number(number), indent=2))
    return 0


def cmd_delete(app: App, args: argparse.Namespace) -> int:
    number = _number_or_fail(args)
    if number is None:
        return 2
    if not args.yes:
        print("refusing to delete without --yes", file=sys.stderr)
        return 2
    counts = app.db.delete_number(number, include_optout=args.include_optout)
    print(json.dumps(counts))
    if not args.include_optout:
        print("opt-out record kept so we never text this person again (use --include-optout to remove it)")
    return 0


def cmd_serve(app: App, args: argparse.Namespace) -> int:
    settings = app.settings
    setup_logging(settings.data_dir, args.log_level)
    server = make_server(app)
    worker = Worker(app)

    def shutdown(signum: int, frame: FrameType | None) -> None:
        print("\nshutting down...", file=sys.stderr)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    banner = "TEST MODE (no real texts)" if settings.dry_run else "LIVE (real texts will be sent)"
    print(f"textback {__version__} on {settings.host}:{server.server_address[1]} - {banner}")
    print(f"open {settings.public_base_url}/  (health: /healthz)")
    worker.start()
    try:
        server.serve_forever()
    finally:
        worker.stop()
        server.server_close()
        worker.join(timeout=5)
        app.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="textback", description=__doc__)
    parser.add_argument("--config", help="path to config.json (optional)")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--version", action="version", version=__version__)
    parser.set_defaults(cmd="serve")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="run the web interface and webhooks (default)")
    sub.add_parser("check-config", help="validate configuration only (no network)")
    sub.add_parser("selftest", help="check the Twilio connection, number and webhooks")
    sub.add_parser("purge", help="apply retention now, run health check, take a backup")
    backup = sub.add_parser("backup", help="write a consistent database backup")
    backup.add_argument("--out", help="destination file")
    export = sub.add_parser("export-data", help="print everything stored for a phone number")
    export.add_argument("--number", required=True)
    delete = sub.add_parser("delete-data", help="erase a person's call/message history")
    delete.add_argument("--number", required=True)
    delete.add_argument("--include-optout", action="store_true")
    delete.add_argument("--yes", action="store_true")
    return parser


COMMANDS = {
    "serve": cmd_serve,
    "check-config": cmd_check_config,
    "selftest": cmd_selftest,
    "purge": cmd_purge,
    "backup": cmd_backup,
    "export-data": cmd_export,
    "delete-data": cmd_delete,
}


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    app = _bootstrap(args)
    if app is None:
        return 2
    try:
        return COMMANDS[args.cmd](app, args)
    finally:
        if args.cmd != "serve":
            app.close()


if __name__ == "__main__":
    sys.exit(main())
