"""Global suppression list shared by every job: jobs/suppression.sqlite3.

Fed automatically by permanent bounces and complaints (``poll-events``) and
manually via ``bulkmail.py suppress add``. ``create`` skips listed addresses.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from datetime import datetime, timezone

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS suppression (
    email      TEXT PRIMARY KEY,
    reason     TEXT NOT NULL,
    source_job TEXT,
    message_id TEXT,
    ts         TEXT NOT NULL
);
"""


class Suppression:
    def __init__(self, path=None):
        config.JOBS_DIR.mkdir(parents=True, exist_ok=True)
        self.path = Path(path) if path else config.SUPPRESSION_DB
        path = self.path
        self._lock = threading.Lock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def add(self, email: str, reason: str, source_job: str | None = None,
            message_id: str | None = None) -> bool:
        """Returns True if newly added, False if already present."""
        email = email.strip().lower()
        ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO suppression(email, reason, source_job, message_id, ts) "
                "VALUES (?,?,?,?,?)", (email, reason, source_job, message_id, ts),
            )
            return cur.rowcount == 1

    def remove(self, email: str) -> bool:
        with self._lock:
            cur = self.conn.execute("DELETE FROM suppression WHERE email=?", (email.strip().lower(),))
            return cur.rowcount == 1

    def contains(self, email: str) -> bool:
        with self._lock:
            return self.conn.execute(
                "SELECT 1 FROM suppression WHERE email=?", (email.strip().lower(),)
            ).fetchone() is not None

    def all_emails(self) -> set[str]:
        with self._lock:
            return {r[0] for r in self.conn.execute("SELECT email FROM suppression")}

    def rows(self):
        with self._lock:
            return self.conn.execute("SELECT * FROM suppression ORDER BY ts DESC").fetchall()
