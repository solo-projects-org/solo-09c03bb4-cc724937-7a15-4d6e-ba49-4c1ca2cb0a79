"""SQLite storage for quotes (报价) and quote corrections (更正).

A quote is uniquely addressed by (month, ticket_no).  Every read of a month's
quotes is a single SELECT, so a trial always works on one committed snapshot;
corrections are single-row, all-or-nothing transactions.  WAL mode lets trials
keep reading while a correction commits (readers see either the old or the new
row, never a half-written one).
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from threading import Lock
from typing import Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "fx.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    month         TEXT    NOT NULL,
    ticket_no     TEXT    NOT NULL,
    base_ccy      TEXT    NOT NULL,
    quote_ccy     TEXT    NOT NULL,
    rate_min      TEXT    NOT NULL,  -- decimal string, > 0
    rate_max      TEXT    NOT NULL,  -- decimal string, >= rate_min
    revision      INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (month, ticket_no)
);
CREATE INDEX IF NOT EXISTS idx_quotes_month ON quotes(month);

-- Every value a quote had before it was corrected.
-- `restorable` is cleared when a value has been reverted to, so repeated
-- reverts walk back through corrections instead of toggling.
CREATE TABLE IF NOT EXISTS quote_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    month         TEXT    NOT NULL,
    ticket_no     TEXT    NOT NULL,
    base_ccy      TEXT    NOT NULL,
    quote_ccy     TEXT    NOT NULL,
    rate_min      TEXT    NOT NULL,
    rate_max      TEXT    NOT NULL,
    revision      INTEGER NOT NULL,
    restorable    INTEGER NOT NULL DEFAULT 1,
    replaced_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
CREATE INDEX IF NOT EXISTS idx_history_key
    ON quote_history(month, ticket_no, revision DESC);

-- ------------------------------------------------------------------ --
-- Quote-day archives (按报价日报送的整份日档).
-- A day report is the COMPLETE set of tickets submitted for one quote
-- date; re-reporting the same date replaces the whole document inside
-- one transaction.  The monthly `quotes` table above is the original
-- month+ticket interface and stays untouched.
-- ------------------------------------------------------------------ --
CREATE TABLE IF NOT EXISTS daily_quote_reports (
    quote_date    TEXT    PRIMARY KEY,              -- YYYY-MM-DD 报价日
    month         TEXT    NOT NULL,                -- YYYY-MM, derived
    ticket_count  INTEGER NOT NULL DEFAULT 0,
    version       INTEGER NOT NULL DEFAULT 1,       -- +1 on every same-day replace
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS daily_quotes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_date  TEXT    NOT NULL,
    position    INTEGER NOT NULL DEFAULT 0,         -- submission order within the day
    ticket_no   TEXT    NOT NULL,
    base_ccy    TEXT    NOT NULL,
    quote_ccy   TEXT    NOT NULL,
    rate_min    TEXT    NOT NULL,                  -- decimal string, > 0
    rate_max    TEXT    NOT NULL,                   -- decimal string, >= rate_min
    UNIQUE (quote_date, ticket_no)
);
CREATE INDEX IF NOT EXISTS idx_daily_quotes_date ON daily_quotes(quote_date);

-- Every whole-day document ever submitted, one row per version (audit).
CREATE TABLE IF NOT EXISTS daily_report_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    quote_date    TEXT    NOT NULL,
    version       INTEGER NOT NULL,
    ticket_count  INTEGER NOT NULL,
    payload_json  TEXT    NOT NULL,                 -- exact submitted bundle
    submitted_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (quote_date, version)
);
CREATE INDEX IF NOT EXISTS idx_daily_versions_date
    ON daily_report_versions(quote_date, version);
"""


def default_db_path() -> str:
    return os.environ.get("FX_DB_PATH", str(DEFAULT_DB_PATH))


class Database:
    """One SQLite connection per thread; write transactions are serialized.

    An in-memory database gets a single shared connection instead, because a
    new connection would otherwise see a different (empty) database.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = str(path or default_db_path())
        self._local = threading.local()
        self._lock = Lock()
        self._shared: sqlite3.Connection | None = None
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._shared = self._connect()
        with self.conn() as c:
            c.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        c = sqlite3.connect(
            self.path,
            isolation_level=None,
            check_same_thread=False,
            uri=self.path.startswith("file:"),
        )
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA journal_mode=WAL")
        c.execute("PRAGMA busy_timeout=5000")
        c.execute("PRAGMA synchronous=NORMAL")
        return c

    def conn(self) -> sqlite3.Connection:
        if self._shared is not None:
            return self._shared
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._connect()
            self._local.conn = c
        return c

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE serializes read-check-write, so a correction is atomic."""
        with self._lock:
            c = self.conn()
            c.execute("BEGIN IMMEDIATE")
            try:
                yield c
            except Exception:
                c.execute("ROLLBACK")
                raise
            else:
                c.execute("COMMIT")

    @contextmanager
    def read_transaction(self) -> Iterator[sqlite3.Connection]:
        """A deferred read transaction: every SELECT inside sees one committed
        snapshot (WAL), so a multi-day selection never stitches together
        archives from different commits even while re-reports land."""
        c = self.conn()
        c.execute("BEGIN")
        try:
            yield c
        except Exception:
            c.execute("ROLLBACK")
            raise
        else:
            c.execute("COMMIT")

    def close(self) -> None:
        if self._shared is not None:
            self._shared.close()
            self._shared = None
            return
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None
