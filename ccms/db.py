"""
Thin database layer: PostgreSQL in production, SQLite for local runs and tests.

SQL is written once with `?` placeholders and portable types (TIMESTAMP, DATE, TEXT, INTEGER,
REAL); both backends hand back datetime/date objects. Every write goes through a transaction
(`with db.tx() as c:`), committed on success and rolled back on any exception.
"""
from __future__ import annotations

import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS departments (
    name TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS users (
    user_id         TEXT PRIMARY KEY,
    role            TEXT NOT NULL,          -- CCMS_CELL, DEPT_ADMIN, SECTION_ASO, DEPUTY_SECRETARY
    department      TEXT,
    designation     TEXT,
    mobile_whatsapp TEXT
);

-- One row per High Court proceeding. The Registry's SR number is the identity: it is unique,
-- it exists from scrutiny onwards and it never changes. CNR is shared by a WP and the WMPs
-- filed inside it, and case_no starts life as the SR number and is replaced on numbering.
CREATE TABLE IF NOT EXISTS cases (
    id                    {pk},
    sr_no                 TEXT NOT NULL UNIQUE,
    cnr                   TEXT,
    case_no               TEXT NOT NULL,
    case_type             TEXT,
    court                 TEXT,
    petitioner_name       TEXT,
    respondents           TEXT,
    efiled_at             TIMESTAMP,
    sr_registered_at      TIMESTAMP,
    cnr_issued_at         TIMESTAMP,
    marked_govt_at        TIMESTAMP,
    hc_stored_at          TIMESTAMP,
    hc_updated_at         TIMESTAMP,
    first_hearing_date    DATE,
    ca_due_date           DATE,
    received_at           TIMESTAMP NOT NULL,
    received_via          TEXT NOT NULL,     -- AUTO_FETCH, MANUAL_SYNC, LEGACY_IMPORT
    department            TEXT,
    routed_by             TEXT,              -- AUTO, CCMS_CELL, MIGRATION
    routed_at             TIMESTAMP,
    routing_rule          TEXT,
    routing_confidence    REAL,
    routing_reason        TEXT,
    status                TEXT NOT NULL,
    admin_actioned_at     TIMESTAMP,
    aso_user_id           TEXT,
    aso_assigned_at       TIMESTAMP,
    aso_first_viewed_at   TIMESTAMP,
    rejected_by_section_at TIMESTAMP,
    rejected_reason       TEXT,
    reassigned_at         TIMESTAMP,
    sent_for_vetting_at   TIMESTAMP,
    lo_returned_at        TIMESTAMP,
    vetted_at             TIMESTAMP,
    secretary_approved_at TIMESTAMP,
    ca_filed_at           TIMESTAMP,
    legacy_ids            TEXT,
    updated_at            TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_cases_status ON cases(status);
CREATE INDEX IF NOT EXISTS ix_cases_dept ON cases(department, status);
CREATE INDEX IF NOT EXISTS ix_cases_aso ON cases(aso_user_id, status);
CREATE INDEX IF NOT EXISTS ix_cases_case_no ON cases(case_no);
CREATE INDEX IF NOT EXISTS ix_cases_cnr ON cases(cnr);

CREATE TABLE IF NOT EXISTS case_events (
    id       {pk},
    case_id  BIGINT NOT NULL REFERENCES cases(id),
    at       TIMESTAMP NOT NULL,
    actor    TEXT NOT NULL,
    kind     TEXT NOT NULL,
    detail   TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_case ON case_events(case_id, at);

-- What people wrote about a case: help-desk tickets, WhatsApp threads, officers' notes.
-- This is the corpus the case assistant searches.
CREATE TABLE IF NOT EXISTS case_notes (
    id       {pk},
    case_id  BIGINT REFERENCES cases(id),
    case_no  TEXT,
    source   TEXT NOT NULL,                 -- TICKET, WHATSAPP, NOTE
    ref      TEXT,
    author   TEXT,
    at       TIMESTAMP NOT NULL,
    body     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_notes_case ON case_notes(case_id);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id          {pk},
    run_at      TIMESTAMP NOT NULL,          -- the logical "now" of the run (IST)
    started_at  TIMESTAMP NOT NULL,
    finished_at TIMESTAMP,
    mode        TEXT NOT NULL,               -- SCHEDULED, RECONCILE, BACKFILL
    window_from TIMESTAMP,
    window_to   TIMESTAMP,
    status      TEXT NOT NULL,               -- RUNNING, OK, FAILED
    attempts    INTEGER NOT NULL DEFAULT 0,
    received    INTEGER NOT NULL DEFAULT 0,
    inserted    INTEGER NOT NULL DEFAULT 0,
    updated     INTEGER NOT NULL DEFAULT 0,
    unchanged   INTEGER NOT NULL DEFAULT 0,
    unrouted    INTEGER NOT NULL DEFAULT 0,
    error       TEXT
);

CREATE TABLE IF NOT EXISTS fetch_state (
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id         {pk},
    case_id    BIGINT REFERENCES cases(id),
    user_id    TEXT,
    to_number  TEXT,
    template   TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL,
    status     TEXT NOT NULL,
    dedupe_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_notif_user ON notifications(user_id, created_at);
CREATE TABLE IF NOT EXISTS notification_reads (
    user_id         TEXT NOT NULL,
    notification_id BIGINT NOT NULL,
    read_at         TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id, notification_id)
);
"""


def _adapt_dt(v: datetime) -> str:
    return v.isoformat(sep=" ", timespec="seconds")


def _conv_ts(b: bytes):
    s = b.decode()
    return datetime.fromisoformat(s) if len(s) > 10 else datetime.fromisoformat(s + " 00:00:00")


def _conv_date(b: bytes):
    return date.fromisoformat(b.decode()[:10])


sqlite3.register_adapter(datetime, _adapt_dt)
sqlite3.register_adapter(date, lambda d: d.isoformat())
sqlite3.register_converter("TIMESTAMP", _conv_ts)
sqlite3.register_converter("DATE", _conv_date)

_Q = re.compile(r"\?")


class Conn:
    """A connection inside one transaction."""

    def __init__(self, raw, pg: bool):
        self.raw = raw
        self.pg = pg

    def _sql(self, sql: str) -> str:
        return _Q.sub("%s", sql) if self.pg else sql

    def execute(self, sql: str, params=()):
        cur = self.raw.cursor()
        params = tuple(params)
        if params:
            cur.execute(self._sql(sql), params)
        else:
            cur.execute(sql)  # no placeholders: psycopg must not parse a literal % in it
        return cur

    def executemany(self, sql: str, rows):
        cur = self.raw.cursor()
        cur.executemany(self._sql(sql), [tuple(r) for r in rows])
        return cur

    def all(self, sql: str, params=()) -> list[dict]:
        cur = self.execute(sql, params)
        if cur.description is None:
            return []
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def one(self, sql: str, params=()) -> dict | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params=()):
        cur = self.execute(sql, params)
        row = cur.fetchone()
        return row[0] if row else None

    def insert(self, table: str, data: dict) -> int:
        cols = list(data)
        sql = "INSERT INTO %s (%s) VALUES (%s) RETURNING id" % (table, ", ".join(cols), ", ".join("?" * len(cols)))
        return self.execute(sql, [data[c] for c in cols]).fetchone()[0]

    def update(self, table: str, row_id: int, data: dict):
        sets = ", ".join("%s = ?" % c for c in data)
        self.execute("UPDATE %s SET %s WHERE id = ?" % (table, sets), list(data.values()) + [row_id])


class Database:
    def __init__(self, url: str | None = None):
        self.url = url or config.DATABASE_URL
        self.pg = self.url.startswith(("postgres://", "postgresql://"))
        self._lock = threading.Lock()
        self._pool = None
        if self.pg:
            from psycopg_pool import ConnectionPool
            url = self.url.replace("postgres://", "postgresql://", 1)
            self._pool = ConnectionPool(url, min_size=1, max_size=int(os.environ.get("DB_POOL", "5")), open=True)
        else:
            self.path = self.url.split("sqlite:///", 1)[1]

    def _sqlite(self):
        raw = sqlite3.connect(self.path, detect_types=sqlite3.PARSE_DECLTYPES, timeout=30, check_same_thread=False)
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA journal_mode = WAL")
        raw.execute("PRAGMA busy_timeout = 30000")
        return raw

    @contextmanager
    def tx(self):
        if self.pg:
            with self._pool.connection() as raw:
                c = Conn(raw, True)
                try:
                    yield c
                    raw.commit()
                except BaseException:
                    raw.rollback()
                    raise
        else:
            raw = self._sqlite()
            try:
                raw.execute("BEGIN IMMEDIATE")
                yield Conn(raw, False)
                raw.commit()
            except BaseException:
                raw.rollback()
                raise
            finally:
                raw.close()

    def init_schema(self):
        pk = "BIGSERIAL PRIMARY KEY" if self.pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        ddl = SCHEMA.replace("{pk}", pk)
        with self.tx() as c:
            for stmt in [s.strip() for s in ddl.split(";") if s.strip()]:
                c.execute(stmt)

    def close(self):
        if self._pool:
            self._pool.close()


_default: Database | None = None


def get_db() -> Database:
    global _default
    if _default is None:
        _default = Database()
        _default.init_schema()
    return _default


def set_db(db: Database):
    global _default
    _default = db
