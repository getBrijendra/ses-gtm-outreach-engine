"""Per-job SQLite state: jobs/<job>.sqlite3.

One ``job`` row, one ``recipient`` row per Excel row, one ``event`` row per SES
event received from SQS. Every status change is committed immediately so an
aborted run can resume from exactly where it stopped.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

from . import config

JOB_STATUSES = ("created", "running", "paused", "quota_exhausted", "aborted", "completed")
RECIPIENT_STATUSES = (
    "pending", "sending", "sent", "failed", "render_failed", "invalid", "duplicate",
    "suppressed", "delivered", "bounced", "complained", "delayed",
)
SENDABLE = ("pending",)
# statuses that count as "the mail left SES successfully"
SENT_LIKE = ("sent", "delivered", "bounced", "complained", "delayed")

SCHEMA = """
CREATE TABLE IF NOT EXISTS job (
    name          TEXT PRIMARY KEY,
    template_path TEXT NOT NULL,
    template_sha  TEXT NOT NULL,
    xlsx_path     TEXT NOT NULL,
    sheet         TEXT,
    from_addr     TEXT NOT NULL,
    from_name     TEXT,
    reply_to      TEXT,
    config_set    TEXT,
    global_params TEXT DEFAULT '{}',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'created',
    last_error    TEXT
);
CREATE TABLE IF NOT EXISTS recipient (
    id          INTEGER PRIMARY KEY,
    row_no      INTEGER NOT NULL,
    email       TEXT NOT NULL,
    params_json TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'pending',
    message_id  TEXT,
    error       TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    sending_at  TEXT,
    sent_at     TEXT,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_recipient_status ON recipient(status);
CREATE INDEX IF NOT EXISTS ix_recipient_msgid  ON recipient(message_id);
CREATE INDEX IF NOT EXISTS ix_recipient_email  ON recipient(email);
CREATE TABLE IF NOT EXISTS event (
    id         INTEGER PRIMARY KEY,
    message_id TEXT,
    event_type TEXT NOT NULL,
    sub_type   TEXT,
    ts         TEXT NOT NULL,
    raw_json   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_event_msgid ON event(message_id);
"""

_JOB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def job_path(name: str) -> Path:
    if not _JOB_NAME_RE.match(name):
        raise ValueError(f"bad job name '{name}' (letters, digits, . _ - only)")
    return config.JOBS_DIR / f"{name}.sqlite3"


def list_jobs() -> list[str]:
    config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return sorted(p.stem for p in config.JOBS_DIR.glob("*.sqlite3") if p.stem != "suppression")


class JobStore:
    """Thread-safe (single lock) wrapper around the job database."""

    def __init__(self, name: str, create: bool = False):
        self.name = name
        self.path = job_path(name)
        if not create and not self.path.is_file():
            raise FileNotFoundError(f"job '{name}' not found ({self.path})")
        config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)

    # -- lifecycle ---------------------------------------------------------
    def close(self):
        with self._lock:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # -- job row -----------------------------------------------------------
    def create_job(self, *, template_path, template_sha, xlsx_path, sheet, from_addr,
                   from_name, reply_to, config_set, global_params: dict):
        ts = now_iso()
        with self._lock:
            self.conn.execute(
                "INSERT INTO job(name, template_path, template_sha, xlsx_path, sheet, from_addr, "
                "from_name, reply_to, config_set, global_params, created_at, updated_at, status) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'created')",
                (self.name, str(template_path), template_sha, str(xlsx_path), sheet, from_addr,
                 from_name, reply_to, config_set, json.dumps(global_params), ts, ts),
            )

    def job(self) -> sqlite3.Row:
        with self._lock:
            row = self.conn.execute("SELECT * FROM job WHERE name=?", (self.name,)).fetchone()
        if row is None:
            raise RuntimeError(f"job table empty in {self.path}")
        return row

    def set_job_status(self, status: str, error: str | None = None):
        assert status in JOB_STATUSES, status
        with self._lock:
            self.conn.execute(
                "UPDATE job SET status=?, last_error=COALESCE(?, last_error), updated_at=? WHERE name=?",
                (status, error, now_iso(), self.name),
            )

    # -- recipients --------------------------------------------------------
    def add_recipients(self, rows):
        """rows: iterable of (row_no, email, params_dict, status, error)."""
        ts = now_iso()
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO recipient(row_no, email, params_json, status, error, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                [(r, e, json.dumps(p, ensure_ascii=False, default=str), s, err, ts)
                 for r, e, p, s, err in rows],
            )
            self.conn.execute("COMMIT")

    def counts(self) -> dict[str, int]:
        with self._lock:
            cur = self.conn.execute("SELECT status, COUNT(*) FROM recipient GROUP BY status")
            return {k: v for k, v in cur.fetchall()}

    def count_where(self, statuses) -> int:
        q = ",".join("?" * len(statuses))
        with self._lock:
            return self.conn.execute(
                f"SELECT COUNT(*) FROM recipient WHERE status IN ({q})", tuple(statuses)
            ).fetchone()[0]

    def iter_sendable(self, include_inflight: bool = False, limit: int | None = None):
        statuses = ("pending", "sending") if include_inflight else ("pending",)
        q = ",".join("?" * len(statuses))
        sql = f"SELECT * FROM recipient WHERE status IN ({q}) ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self._lock:
            rows = self.conn.execute(sql, statuses).fetchall()
        for r in rows:
            yield r

    def get_recipient(self, rid: int | None = None, row_no: int | None = None):
        with self._lock:
            if rid is not None:
                return self.conn.execute("SELECT * FROM recipient WHERE id=?", (rid,)).fetchone()
            if row_no is not None:
                return self.conn.execute("SELECT * FROM recipient WHERE row_no=?", (row_no,)).fetchone()
            return self.conn.execute("SELECT * FROM recipient ORDER BY id LIMIT 1").fetchone()

    def all_recipients(self):
        with self._lock:
            return self.conn.execute("SELECT * FROM recipient ORDER BY id").fetchall()

    def mark_sending(self, rid: int):
        ts = now_iso()
        with self._lock:
            self.conn.execute(
                "UPDATE recipient SET status='sending', attempts=attempts+1, sending_at=?, "
                "updated_at=? WHERE id=?", (ts, ts, rid),
            )

    def mark_sent(self, rid: int, message_id: str):
        ts = now_iso()
        with self._lock:
            self.conn.execute(
                "UPDATE recipient SET status='sent', message_id=?, error=NULL, sent_at=?, "
                "updated_at=? WHERE id=?", (message_id, ts, ts, rid),
            )

    def mark_failed(self, rid: int, error: str, status: str = "failed"):
        assert status in RECIPIENT_STATUSES
        with self._lock:
            self.conn.execute(
                "UPDATE recipient SET status=?, error=?, updated_at=? WHERE id=?",
                (status, error[:1000], now_iso(), rid),
            )

    def reset_status(self, from_status: str, to_status: str = "pending") -> int:
        with self._lock:
            cur = self.conn.execute(
                "UPDATE recipient SET status=?, error=NULL, updated_at=? WHERE status=?",
                (to_status, now_iso(), from_status),
            )
            return cur.rowcount

    def find_by_message_id(self, message_id: str):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM recipient WHERE message_id=?", (message_id,)
            ).fetchone()

    def apply_event(self, rid: int, new_status: str | None, message_id: str,
                    event_type: str, sub_type: str | None, raw: dict):
        """Record an SES event and (optionally) move the recipient's status."""
        ts = now_iso()
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.execute(
                "INSERT INTO event(message_id, event_type, sub_type, ts, raw_json) VALUES (?,?,?,?,?)",
                (message_id, event_type, sub_type, ts, json.dumps(raw)[:20000]),
            )
            if new_status:
                self.conn.execute(
                    "UPDATE recipient SET status=?, error=?, updated_at=? WHERE id=?",
                    (new_status, sub_type, ts, rid),
                )
            self.conn.execute("COMMIT")

    def record_orphan_event(self, message_id, event_type, sub_type, raw):
        with self._lock:
            self.conn.execute(
                "INSERT INTO event(message_id, event_type, sub_type, ts, raw_json) VALUES (?,?,?,?,?)",
                (message_id, event_type, sub_type, now_iso(), json.dumps(raw)[:20000]),
            )

    def events_for(self, message_id: str):
        with self._lock:
            return self.conn.execute(
                "SELECT * FROM event WHERE message_id=? ORDER BY id", (message_id,)
            ).fetchall()

    # -- engagement (Open / Click events; status is never changed by them) --
    def engagement_by_message(self) -> dict[str, dict]:
        """message_id -> {opens, clicks, first_open, first_click}."""
        with self._lock:
            rows = self.conn.execute(
                "SELECT message_id, "
                "SUM(event_type='Open') AS opens, SUM(event_type='Click') AS clicks, "
                "MIN(CASE WHEN event_type='Open' THEN ts END) AS first_open, "
                "MIN(CASE WHEN event_type='Click' THEN ts END) AS first_click "
                "FROM event WHERE event_type IN ('Open','Click') GROUP BY message_id"
            ).fetchall()
        return {r["message_id"]: dict(r) for r in rows}

    def engagement_counts(self) -> dict[str, int]:
        """Unique recipients that opened / clicked, plus raw totals."""
        with self._lock:
            r = self.conn.execute(
                "SELECT COUNT(DISTINCT CASE WHEN e.event_type='Open' THEN e.message_id END), "
                "COUNT(DISTINCT CASE WHEN e.event_type='Click' THEN e.message_id END), "
                "SUM(e.event_type='Open'), SUM(e.event_type='Click') "
                "FROM event e JOIN recipient r ON r.message_id = e.message_id "
                "WHERE e.event_type IN ('Open','Click')"
            ).fetchone()
        return {"opened": r[0] or 0, "clicked": r[1] or 0,
                "opens": r[2] or 0, "clicks": r[3] or 0}
