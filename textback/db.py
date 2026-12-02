"""SQLite storage (stdlib). One shared connection guarded by a lock; WAL mode.

Replaces the v3 JSONL files: writes are transactional, queries are indexed, and
retention/export/delete are single statements.
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 2
SCHEMA_V1 = """
CREATE TABLE calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    business_number TEXT NOT NULL,
    call_sid TEXT NOT NULL DEFAULT '',
    number TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    dial_status TEXT NOT NULL DEFAULT '',
    sms_status TEXT NOT NULL DEFAULT ''
);
CREATE INDEX idx_calls_ts ON calls(ts);
CREATE INDEX idx_calls_biz_number ON calls(business_number, number, ts);

CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    business_number TEXT NOT NULL,
    direction TEXT NOT NULL,
    number TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    provider_sid TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_ts REAL,
    updated_ts REAL
);
CREATE INDEX idx_messages_ts ON messages(ts);
CREATE INDEX idx_messages_biz_number ON messages(business_number, number, ts);
CREATE INDEX idx_messages_pending ON messages(status, next_attempt_ts);

CREATE TABLE optouts (
    business_number TEXT NOT NULL,
    number TEXT NOT NULL,
    ts REAL NOT NULL,
    PRIMARY KEY (business_number, number)
);

CREATE TABLE processed (
    key TEXT PRIMARY KEY,
    ts REAL NOT NULL
);
"""

SCHEMA_V2 = """
ALTER TABLE calls ADD COLUMN reason TEXT NOT NULL DEFAULT '';
ALTER TABLE calls ADD COLUMN is_test INTEGER NOT NULL DEFAULT 0;
ALTER TABLE messages ADD COLUMN classification TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN review TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN delivery TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN call_id INTEGER;
CREATE INDEX idx_messages_sid ON messages(provider_sid);

CREATE TABLE kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    ts REAL NOT NULL
);

CREATE TABLE audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    actor TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT ''
);

CREATE TABLE wording_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    approved_by TEXT NOT NULL,
    method TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    snapshot TEXT NOT NULL
);
"""

COUNTED_STATUSES = ("sent", "dry_run", "pending", "sending")
CAPTURE_CLASSES = ("call", "book", "details", "quote")
_MESSAGE_FIELDS = frozenset(
    {
        "status", "provider_sid", "error", "attempts", "next_attempt_ts", "body", "updated_ts",
        "classification", "review", "delivery", "call_id",
    }
)  # fmt: skip
_CALL_FIELDS = frozenset({"sms_status", "reason"})
Row = dict[str, Any]


class Database:
    def __init__(self, path: str | Path) -> None:
        self._lock = threading.RLock()
        self.on_change: Callable[[], None] | None = None
        self._on_close: Callable[[], None] | None = None
        self.path: Path | None = Path(path) if str(path) != ":memory:" else None
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        try:
            self._migrate()
        except Exception:
            self._conn.close()
            raise

    def _notify_change(self) -> None:
        cb = getattr(self, "on_change", None)
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    # -------------------------------------------------------------- plumbing ---
    def _migrate(self) -> None:
        with self._lock:
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"database schema v{version} is newer than this app (v{SCHEMA_VERSION}); "
                    "upgrade the app or restore an older backup"
                )
            if version < 1:
                self._conn.executescript(SCHEMA_V1)
                self._conn.execute("PRAGMA user_version=1")
            if version < 2:
                self._conn.executescript(SCHEMA_V2)
                self._conn.execute("PRAGMA user_version=2")

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[Row]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def _scalar(self, sql: str, args: tuple[Any, ...] = ()) -> int:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return int(row[0]) if row and row[0] is not None else 0

    def ping(self) -> bool:
        try:
            return self._scalar("SELECT 1") == 1
        except sqlite3.Error:
            return False

    def close(self) -> None:
        with self._lock:
            if getattr(self, "_on_close", None) is not None:
                try:
                    self._on_close()
                except Exception:
                    pass
            self._conn.close()

    # ----------------------------------------------------------- idempotency ---
    def claim(self, key: str, ts: float) -> bool:
        """True the first time a key is seen, False on replays (webhook retries)."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO processed(key, ts) VALUES (?, ?)", (key, ts)
            )
            claimed = cur.rowcount == 1
        if claimed:
            self._notify_change()
        return claimed

    def is_claimed(self, key: str) -> bool:
        return self._scalar("SELECT COUNT(*) FROM processed WHERE key=?", (key,)) > 0

    # ----------------------------------------------------------------- calls ---
    def add_call(
        self,
        ts: float,
        business_number: str,
        call_sid: str,
        number: str,
        kind: str,
        *,
        reason: str = "",
        is_test: bool = False,
        sms_status: str = "",
    ) -> int:
        """kind: 'missed' (a forwarded call we handle) or 'ignored' (reason says why)."""
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO calls(ts, business_number, call_sid, number, kind, reason, is_test,"
                " sms_status) VALUES (?,?,?,?,?,?,?,?)",
                (ts, business_number, call_sid, number, kind, reason, int(is_test), sms_status),
            )
            row_id = int(cur.lastrowid or 0)
        self._notify_change()
        return row_id

    def update_call(self, call_id: int, **fields: Any) -> None:
        unknown = set(fields) - _CALL_FIELDS
        if unknown:
            raise ValueError(f"cannot update call fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE calls SET {assignments} WHERE id=?",  # noqa: S608 (whitelisted names)
                (*fields.values(), call_id),
            )
        self._notify_change()

    def has_recent_eligible_call(self, business_number: str, number: str, since: float) -> bool:
        """Did this number call (and get handled) since `since`? Gate for automatic replies."""
        return (
            self._scalar(
                "SELECT COUNT(*) FROM calls WHERE business_number=? AND number=? AND ts>=?"
                " AND kind='missed' AND reason=''",
                (business_number, number, since),
            )
            > 0
        )

    def recent_calls(self, limit: int = 50) -> list[Row]:
        return self._rows("SELECT * FROM calls ORDER BY id DESC LIMIT ?", (limit,))

    def call_by_sid(self, call_sid: str) -> Row | None:
        rows = self._rows(
            "SELECT * FROM calls WHERE call_sid=? ORDER BY id DESC LIMIT 1", (call_sid,)
        )
        return rows[0] if rows else None

    # -------------------------------------------------------------- messages ---
    def add_message(
        self,
        ts: float,
        business_number: str,
        direction: str,
        number: str,
        body: str,
        purpose: str,
        status: str,
        provider_sid: str = "",
        error: str = "",
        attempts: int = 0,
        next_attempt_ts: float | None = None,
        classification: str = "",
        call_id: int | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO messages(ts, business_number, direction, number, body, purpose,"
                " status, provider_sid, error, attempts, next_attempt_ts, classification, call_id)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    business_number,
                    direction,
                    number,
                    body,
                    purpose,
                    status,
                    provider_sid,
                    error,
                    attempts,
                    next_attempt_ts,
                    classification,
                    call_id,
                ),
            )
            row_id = int(cur.lastrowid or 0)
        self._notify_change()
        return row_id

    def message_by_sid(self, provider_sid: str) -> Row | None:
        rows = self._rows(
            "SELECT * FROM messages WHERE provider_sid=? AND direction='out' LIMIT 1",
            (provider_sid,),
        )
        return rows[0] if rows else None

    def update_message(self, message_id: int, **fields: Any) -> None:
        unknown = set(fields) - _MESSAGE_FIELDS
        if unknown:
            raise ValueError(f"cannot update message fields: {sorted(unknown)}")
        if not fields:
            return
        assignments = ", ".join(f"{name}=?" for name in fields)
        with self._lock:
            self._conn.execute(
                f"UPDATE messages SET {assignments} WHERE id=?",  # noqa: S608 (whitelisted names)
                (*fields.values(), message_id),
            )
        self._notify_change()

    def count_out(
        self,
        business_number: str,
        since: float,
        number: str | None = None,
        purposes: tuple[str, ...] | None = None,
    ) -> int:
        marks = ",".join("?" * len(COUNTED_STATUSES))
        # Only constant "?" placeholders are interpolated; values are always bound.
        sql = (
            "SELECT COUNT(*) FROM messages WHERE business_number=? AND direction='out'"  # noqa: S608
            f" AND status IN ({marks}) AND ts>=?"
        )
        args: list[Any] = [business_number, *COUNTED_STATUSES, since]
        if number:
            sql += " AND number=?"
            args.append(number)
        if purposes:
            sql += f" AND purpose IN ({','.join('?' * len(purposes))})"
            args.extend(purposes)
        return self._scalar(sql, tuple(args))

    def due_pending(self, now: float, limit: int = 25) -> list[Row]:
        return self._rows(
            "SELECT * FROM messages WHERE direction='out' AND status='pending'"
            " AND next_attempt_ts<=? ORDER BY id LIMIT ?",
            (now, limit),
        )

    def fail_stale_sending(self, older_than: float, now: float) -> int:
        """A crash mid-send leaves 'sending' rows. Fail them rather than risk a duplicate."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET status='failed', error='interrupted', updated_ts=? "
                "WHERE status='sending' AND ts<?",
                (now, older_than),
            )
            return cur.rowcount

    def recent_messages(self, limit: int = 50) -> list[Row]:
        return self._rows("SELECT * FROM messages ORDER BY id DESC LIMIT ?", (limit,))

    def problem_messages(self, since: float, limit: int = 20) -> list[Row]:
        return self._rows(
            "SELECT * FROM messages WHERE direction='out' AND COALESCE(updated_ts, ts)>=?"
            " AND status IN ('failed','pending') ORDER BY id DESC LIMIT ?",
            (since, limit),
        )

    # -------------------------------------------------------------- opt-outs ---
    def is_opted_out(self, business_number: str, number: str) -> bool:
        return (
            self._scalar(
                "SELECT COUNT(*) FROM optouts WHERE business_number=? AND number=?",
                (business_number, number),
            )
            > 0
        )

    def add_optout(self, business_number: str, number: str, ts: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO optouts(business_number, number, ts) VALUES (?,?,?)",
                (business_number, number, ts),
            )
        self._notify_change()

    def remove_optout(self, business_number: str, number: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM optouts WHERE business_number=? AND number=?",
                (business_number, number),
            )
        self._notify_change()

    # ------------------------------------------------------ stats and reports ---
    _ELIGIBLE = "c.kind='missed' AND c.reason='' AND c.is_test=0"
    _CAPTURED = (
        "((m.classification IN ('call','book','details','quote') AND m.review!='not_job')"
        " OR (m.classification='other' AND m.review='job'))"
    )
    _REPLY_JOIN = (
        "JOIN messages m ON m.business_number=c.business_number AND m.number=c.number"
        " AND m.direction='in' AND m.ts>c.ts AND m.ts<=c.ts+86400"
        " AND c.id=("
        "SELECT c2.id FROM calls c2"
        " WHERE c2.business_number=m.business_number AND c2.number=m.number"
        " AND c2.kind='missed' AND c2.reason='' AND c2.is_test=0"
        " AND c2.ts<m.ts AND m.ts<=c2.ts+86400"
        " ORDER BY c2.ts DESC, c2.id DESC LIMIT 1)"
    )

    def stats(self, business_number: str, since: float, until: float = 1e18) -> dict[str, int]:
        """Counts for eligible missed calls and captured replies (test calls and landlines excluded)."""
        args = (business_number, since, until)
        window = "business_number=? AND ts>=? AND ts<?"
        return {
            "eligible_calls": self._scalar(
                f"SELECT COUNT(*) FROM calls c WHERE {window} AND {self._ELIGIBLE}",  # noqa: S608
                args,
            ),
            "texts_sent": self._scalar(
                "SELECT COUNT(*) FROM messages c LEFT JOIN calls k ON k.id=c.call_id"
                " WHERE c.business_number=? AND c.ts>=? AND c.ts<?"
                " AND c.direction='out' AND c.purpose='missed_call'"
                " AND c.status IN ('sent','dry_run') AND COALESCE(k.is_test,0)=0",
                args,
            ),
            "delivered": self._scalar(
                "SELECT COUNT(*) FROM messages c LEFT JOIN calls k ON k.id=c.call_id"
                " WHERE c.business_number=? AND c.ts>=? AND c.ts<?"
                " AND c.direction='out' AND c.purpose='missed_call' AND c.delivery='delivered'"
                " AND COALESCE(k.is_test,0)=0",
                args,
            ),
            "captured": self._scalar(
                f"SELECT COUNT(DISTINCT c.id) FROM calls c {self._REPLY_JOIN}"  # noqa: S608
                f" WHERE c.{window.replace(' AND ', ' AND c.')} AND {self._ELIGIBLE}"
                f" AND {self._CAPTURED}",
                args,
            ),
            "needs_review": self._scalar(
                f"SELECT COUNT(DISTINCT m.id) FROM calls c {self._REPLY_JOIN}"  # noqa: S608
                f" WHERE c.{window.replace(' AND ', ' AND c.')} AND {self._ELIGIBLE}"
                " AND m.classification='other' AND m.review=''",
                args,
            ),
            "landline": self._scalar(
                f"SELECT COUNT(*) FROM calls WHERE {window} AND kind='missed'"  # noqa: S608
                " AND reason='landline'",
                args,
            ),
            "ignored": self._scalar(
                f"SELECT COUNT(*) FROM calls WHERE {window} AND kind='ignored'",  # noqa: S608
                args,
            ),
            "test_calls": self._scalar(
                f"SELECT COUNT(*) FROM calls WHERE {window} AND is_test=1",  # noqa: S608
                args,
            ),
            "optouts": self._scalar(
                "SELECT COUNT(*) FROM optouts WHERE business_number=? AND ts>=? AND ts<?", args
            ),
        }

    def calls_between(self, business_number: str, since: float, until: float = 1e18) -> list[Row]:
        return self._rows(
            "SELECT * FROM calls WHERE business_number=? AND ts>=? AND ts<? ORDER BY ts",
            (business_number, since, until),
        )

    def messages_between(
        self, business_number: str, since: float, until: float = 1e18
    ) -> list[Row]:
        return self._rows(
            "SELECT * FROM messages WHERE business_number=? AND ts>=? AND ts<? ORDER BY ts",
            (business_number, since, until),
        )

    def replies_needing_review(self, business_number: str, limit: int = 50) -> list[Row]:
        return self._rows(
            "SELECT * FROM messages WHERE business_number=? AND direction='in'"
            " AND classification='other' AND review='' ORDER BY id DESC LIMIT ?",
            (business_number, limit),
        )

    def set_review(self, message_id: int, review: str) -> bool:
        if review not in ("", "job", "not_job"):
            raise ValueError("review must be '', 'job' or 'not_job'")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE messages SET review=? WHERE id=? AND direction='in'"
                " AND classification='other'",
                (review, message_id),
            )
            return cur.rowcount == 1

    # --------------------------------------------- settings, audit, approvals ---
    def kv_get(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM kv WHERE key=?", (key,))
        return str(rows[0]["value"]) if rows else None

    def kv_set(self, key: str, value: str, ts: float) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key, value, ts) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, ts=excluded.ts",
                (key, value, ts),
            )
        self._notify_change()

    def audit_add(self, ts: float, actor: str, action: str, detail: str = "") -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO audit(ts, actor, action, detail) VALUES (?,?,?,?)",
                (ts, actor, action, detail[:500]),
            )
        self._notify_change()

    def audit_recent(self, limit: int = 100) -> list[Row]:
        return self._rows("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))

    def wording_add(self, ts: float, approved_by: str, method: str, note: str, snapshot: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO wording_log(ts, approved_by, method, note, snapshot)"
                " VALUES (?,?,?,?,?)",
                (ts, approved_by, method, note, snapshot),
            )
            row_id = int(cur.lastrowid or 0)
        self._notify_change()
        return row_id

    def wording_recent(self, limit: int = 50) -> list[Row]:
        return self._rows("SELECT * FROM wording_log ORDER BY id DESC LIMIT ?", (limit,))

    def health_counts(self, now: float) -> dict[str, int]:
        return {
            "pending_sends": self._scalar(
                "SELECT COUNT(*) FROM messages WHERE direction='out' AND status='pending'"
            ),
            "failed_sends_last_hour": self._scalar(
                "SELECT COUNT(*) FROM messages WHERE direction='out' AND status='failed'"
                " AND COALESCE(updated_ts, ts)>=?",
                (now - 3600,),
            ),
        }

    # ------------------------------------------------- retention and privacy ---
    def purge(self, older_than: float, processed_older_than: float) -> dict[str, int]:
        """Delete aged call/message records. Opt-outs are never purged (they must be honoured)."""
        with self._lock:
            calls = self._conn.execute("DELETE FROM calls WHERE ts<?", (older_than,)).rowcount
            messages = self._conn.execute(
                "DELETE FROM messages WHERE ts<? AND status NOT IN ('pending','sending')",
                (older_than,),
            ).rowcount
            keys = self._conn.execute(
                "DELETE FROM processed WHERE ts<?", (processed_older_than,)
            ).rowcount
        return {"calls": calls, "messages": messages, "processed": keys}

    def export_number(self, number: str) -> dict[str, list[Row]]:
        return {
            "calls": self._rows("SELECT * FROM calls WHERE number=? ORDER BY id", (number,)),
            "messages": self._rows("SELECT * FROM messages WHERE number=? ORDER BY id", (number,)),
            "optouts": self._rows("SELECT * FROM optouts WHERE number=?", (number,)),
        }

    def delete_number(self, number: str, include_optout: bool = False) -> dict[str, int]:
        """Erase a person's call/message history. The opt-out record is kept by default,
        because deleting it would let us text someone who told us to stop."""
        with self._lock:
            calls = self._conn.execute("DELETE FROM calls WHERE number=?", (number,)).rowcount
            messages = self._conn.execute("DELETE FROM messages WHERE number=?", (number,)).rowcount
            optouts = 0
            if include_optout:
                optouts = self._conn.execute(
                    "DELETE FROM optouts WHERE number=?", (number,)
                ).rowcount
        return {"calls": calls, "messages": messages, "optouts": optouts}

    def backup(self, dest: str | Path) -> None:
        """Consistent online backup (safe while the server is running)."""
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        target = sqlite3.connect(str(dest))
        try:
            with self._lock:
                self._conn.backup(target)
        finally:
            target.close()
