"""
High Court middleware -> CCMS fetch job.

Why the previous job lost cases, and what this one does instead:

  * It saved the cursor *before* calling the middleware, so each of the 151 failed runs in
    ccms_fetch.log threw its 2-hour window away for good.
        -> The cursor moves only in the same transaction that stores the records.
  * It only ever looked forward from the cursor, selecting by `marked_government_case_at`.
    The Registry's marked time is set when the officer opens the file; the record reaches the
    middleware when she saves it, up to 90 minutes later. 164 records were stored after the
    run that covered their marked time had already finished (WP/47321/2026 was one).
        -> Every run re-reads FETCH_LOOKBACK (6 h) behind the cursor, and also asks for
           everything *updated* since the last run (catches late stores and renumbering
           SR/xxx -> WP/xxx). A daily reconcile re-reads 7 days.
  * It inserted every record it received, so a record sent twice became two cases, with two
    ASOs drafting two counters.
        -> One row per proceeding, keyed on the Registry SR number (unique, never changes);
           re-delivery is an idempotent upsert, older versions are ignored.
  * It parsed `dd/mm/yyyy` hearing dates as `mm/dd/yyyy` first, and cut Tamil petitioner names
    at 30 bytes.
        -> Strict dd/mm/yyyy, names stored whole.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import logging
import os
import random
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from . import config
from .db import Database, get_db
from .routing import route
from . import workflow as wf

START = datetime(2026, 1, 1)
TS = "%Y-%m-%d %H:%M:%S"
API_TS = "%Y-%m-%dT%H:%M"
HC_FIELDS = ("cnr", "case_no", "case_type", "court", "petitioner_name", "respondents", "first_hearing_date")

log = logging.getLogger("ccms.ingest")


class FetchError(Exception):
    pass


# ---------------------------------------------------------------- sources

class HttpMiddleware:
    """The High Court middleware (or the mock in pack/code) over HTTP."""

    def __init__(self, base_url: str | None = None, timeout: float | None = None):
        self.base = (base_url or config.MIDDLEWARE_URL).rstrip("/")
        self.timeout = timeout or config.FETCH_TIMEOUT

    def cases(self, since: datetime, until: datetime, by: str = "marked") -> list[dict]:
        url = "%s/api/cases?since=%s&until=%s" % (self.base, since.strftime(API_TS), until.strftime(API_TS))
        if by == "updated":
            url += "&by=updated"
        try:
            with urllib.request.urlopen(url, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise FetchError("HTTP %s %s" % (e.code, e.reason)) from e
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
            raise FetchError("unreachable: %s" % getattr(e, "reason", e)) from e
        except ValueError as e:
            raise FetchError("bad JSON: %s" % e) from e
        if not isinstance(body, list):
            raise FetchError("unexpected response: %r" % (body,)[:200])
        return body


class CsvSnapshot:
    """The same feed served in-process from data/hc_middleware_cases.csv, with the middleware's
    semantics (a record is returned as it stood at `until`). Used to ingest from the snapshot
    and, with fail_rate / resend_rate, to replay a year of runs in tests."""

    def __init__(self, path: str | None = None, fail_rate: float = 0.0, resend_rate: float = 0.0, seed: int = 0):
        path = path or os.path.join(config.PACK, "data", "hc_middleware_cases.csv")
        with open(path, encoding="utf-8") as fh:
            self.rows = list(csv.DictReader(fh))
        for r in self.rows:
            r["_marked"] = datetime.strptime(r["marked_government_case_at"], TS)
            r["_created"] = datetime.strptime(r["created_at"], TS)
            r["_updated"] = datetime.strptime(r["updated_at"], TS)
        self._idx = {f: sorted(self.rows, key=lambda r: r[f]) for f in ("_marked", "_updated")}
        self._keys = {f: [r[f] for r in rows] for f, rows in self._idx.items()}
        self.fail_rate, self.resend_rate = fail_rate, resend_rate
        self.rng = random.Random(seed)
        self._resend: list[dict] = []
        self.calls = 0
        self.failures = 0

    @staticmethod
    def as_of(r: dict, at: datetime) -> dict | None:
        if r["_created"] > at:
            return None
        current = r["_updated"] <= at
        return {
            "cnr": r["cnr"], "sr_no": r["sr_no"],
            "case_no": r["case_no"] if current else r["sr_no"],
            "case_type": r["case_type"], "court": r["court"],
            "petitioner_name": r["petitioner_name"], "respondents": r["respondents"],
            "marked_government_case_at": r["marked_government_case_at"],
            "first_hearing_date": r["first_hearing_date"],
            "updated_at": r["updated_at"] if current else r["created_at"],
        }

    def cases(self, since: datetime, until: datetime, by: str = "marked") -> list[dict]:
        self.calls += 1
        if self.rng.random() < self.fail_rate:
            self.failures += 1
            raise FetchError("HTTP 503 Service Unavailable (simulated)")
        since = since.replace(second=0, microsecond=0)
        until = until.replace(second=0, microsecond=0)
        field = "_updated" if by == "updated" else "_marked"
        keys, rows = self._keys[field], self._idx[field]
        out = []
        for r in rows[bisect.bisect_right(keys, since):bisect.bisect_right(keys, until)]:
            rec = self.as_of(r, until)
            if rec is not None:
                out.append(rec)
        extra, self._resend = self._resend, []
        for rec in out:
            if self.rng.random() < self.resend_rate:
                self._resend.append(rec)
        return out + extra


# ---------------------------------------------------------------- parsing

def parse_hearing_date(s: str | None):
    """The High Court publishes dd/mm/yyyy. Anything else is rejected, not guessed."""
    if not s:
        return None
    try:
        return datetime.strptime(s.strip(), "%d/%m/%Y").date()
    except ValueError:
        return None


def parse_ts(s: str | None):
    if not s:
        return None
    try:
        return datetime.strptime(s, TS)
    except ValueError:
        return None


def hc_fields(rec: dict) -> dict:
    return {
        "cnr": (rec.get("cnr") or "").strip() or None,
        "case_no": (rec.get("case_no") or rec.get("sr_no") or "").strip(),
        "case_type": rec.get("case_type"),
        "court": rec.get("court"),
        "petitioner_name": (rec.get("petitioner_name") or "").strip(),
        "respondents": (rec.get("respondents") or "").strip(),
        "first_hearing_date": parse_hearing_date(rec.get("first_hearing_date")),
    }


# ---------------------------------------------------------------- upsert

def find_existing(c, rec: dict) -> dict | None:
    if rec.get("sr_no"):
        row = c.one("SELECT * FROM cases WHERE sr_no = ?", (rec["sr_no"],))
        if row:
            return row
    if rec.get("cnr") and rec.get("case_no"):
        return c.one("SELECT * FROM cases WHERE cnr = ? AND case_no = ?", (rec["cnr"], rec["case_no"]))
    return None


def upsert_record(c, rec: dict, now: datetime, via: str, announce: bool = True) -> str:
    """Store one middleware record. Returns inserted / updated / unchanged / stale / invalid."""
    if not (rec.get("sr_no") or (rec.get("cnr") and rec.get("case_no"))):
        log.warning("record without sr_no or cnr+case_no skipped: %r", rec)
        return "invalid"
    f = hc_fields(rec)
    hc_updated = parse_ts(rec.get("updated_at"))
    existing = find_existing(c, rec)

    if existing is None:
        r = route(f["respondents"])
        data = dict(f)
        data.update({
            "sr_no": rec.get("sr_no") or "%s|%s" % (f["cnr"], f["case_no"]),
            "marked_govt_at": parse_ts(rec.get("marked_government_case_at")),
            "hc_updated_at": hc_updated,
            "received_at": now, "received_via": via,
            "department": r.department,
            "routed_by": "AUTO" if r.department else None,
            "routed_at": now if r.department else None,
            "routing_rule": r.rule, "routing_confidence": r.confidence, "routing_reason": r.reason,
            "status": wf.WITH_DEPARTMENT if r.department else wf.NOT_DECIDED,
            "updated_at": now,
        })
        case_id = c.insert("cases", data)
        wf.event(c, case_id, now, "fetch", "RECEIVED", "Received from the High Court middleware (%s)" % via)
        if r.department:
            wf.event(c, case_id, now, "router", "ROUTED", "Routed to %s (%s, confidence %.2f). %s"
                     % (r.department, r.rule, r.confidence, r.reason))
        else:
            wf.event(c, case_id, now, "router", "NOT_DECIDED", r.reason)
        if announce:
            wf.announce_new_case(c, wf.get_case(c, case_id))
        return "inserted"

    if hc_updated and existing["hc_updated_at"] and hc_updated < existing["hc_updated_at"]:
        return "stale"  # an older version arriving late (re-delivery); never overwrite newer data
    changes = {}
    for k in HC_FIELDS:
        new = f[k]
        if new in (None, "") and existing[k] not in (None, ""):
            continue  # never blank out a field because one delivery lacked it
        if new != existing[k]:
            changes[k] = new
    if not changes:
        if hc_updated and existing["hc_updated_at"] != hc_updated and (existing["hc_updated_at"] is None or hc_updated > existing["hc_updated_at"]):
            c.execute("UPDATE cases SET hc_updated_at = ? WHERE id = ?", (hc_updated, existing["id"]))
        return "unchanged"
    changes["hc_updated_at"] = hc_updated or existing["hc_updated_at"]
    changes["updated_at"] = now
    desc = []
    for k, v in changes.items():
        if k in ("hc_updated_at", "updated_at"):
            continue
        if k == "respondents":
            desc.append("respondents changed")
        else:
            desc.append("%s %s -> %s" % (k.replace("_", " "), existing[k], v))
    rerouted = None
    if "respondents" in changes and existing["status"] == wf.NOT_DECIDED:
        r = route(changes["respondents"])
        if r.department:
            changes.update({"department": r.department, "routed_by": "AUTO", "routed_at": now, "routing_rule": r.rule,
                            "routing_confidence": r.confidence, "routing_reason": r.reason, "status": wf.WITH_DEPARTMENT})
            rerouted = r
    c.update("cases", existing["id"], changes)
    wf.event(c, existing["id"], now, "fetch", "HC_UPDATED", "High Court record changed: " + "; ".join(desc))
    if rerouted:
        wf.event(c, existing["id"], now, "router", "ROUTED", "Routed to %s after the respondents changed" % rerouted.department)
        if announce:
            wf.announce_new_case(c, wf.get_case(c, existing["id"]))
    return "updated"


def upsert_many(c, records: list[dict], now: datetime, via: str, announce: bool = True) -> dict:
    stats = {"received": len(records), "inserted": 0, "updated": 0, "unchanged": 0, "stale": 0, "invalid": 0, "unrouted": 0}
    for rec in records:
        outcome = upsert_record(c, rec, now, via, announce)
        stats[outcome] += 1
        if outcome == "inserted" and not route(rec.get("respondents") or "").department:
            stats["unrouted"] += 1
    return stats


# ---------------------------------------------------------------- the run

def _get_state(c, k: str):
    row = c.one("SELECT v FROM fetch_state WHERE k = ?", (k,))
    return datetime.fromisoformat(row["v"]) if row else None


def _set_state(c, k: str, v: datetime):
    if c.one("SELECT v FROM fetch_state WHERE k = ?", (k,)):
        c.execute("UPDATE fetch_state SET v = ? WHERE k = ?", (v.isoformat(sep=" "), k))
    else:
        c.execute("INSERT INTO fetch_state (k, v) VALUES (?, ?)", (k, v.isoformat(sep=" ")))


def run_fetch(db: Database | None = None, source=None, now: datetime | None = None, mode: str = "SCHEDULED",
              sleep=time.sleep, announce: bool = True) -> dict:
    """One fetch run. Safe to run at any time, any number of times, concurrently or not."""
    db = db or get_db()
    source = source or HttpMiddleware()
    now = (now or config.ist_now()).replace(second=0, microsecond=0)
    via = {"SCHEDULED": "AUTO_FETCH", "RECONCILE": "RECONCILE", "BACKFILL": "BACKFILL"}[mode]
    started = config.ist_now()

    with db.tx() as c:
        run_id = c.insert("fetch_runs", {"run_at": now, "started_at": started, "mode": mode, "status": "RUNNING",
                                         "attempts": 0})
        cursors = {by: _get_state(c, "cursor:" + by) for by in ("marked", "updated")}

    totals = {"received": 0, "inserted": 0, "updated": 0, "unchanged": 0, "stale": 0, "invalid": 0, "unrouted": 0}
    errors, attempts, window_from = [], 0, None
    for by in ("marked", "updated"):
        if mode == "BACKFILL":
            since = START
        elif mode == "RECONCILE":
            since = now - timedelta(days=7)
        else:
            since = (cursors[by] or START) - config.FETCH_LOOKBACK
        since = max(START - timedelta(minutes=1), since)
        if since >= now:
            continue
        window_from = min(window_from or since, since)
        records, err = None, None
        for attempt in range(1, config.FETCH_ATTEMPTS + 1):
            attempts += 1
            try:
                records = source.cases(since, now, by)
                break
            except FetchError as e:
                err = e
                log.warning("run=%s by=%s attempt %d/%d failed: %s", run_id, by, attempt, config.FETCH_ATTEMPTS, e)
                if attempt < config.FETCH_ATTEMPTS:
                    sleep(min(60, 5 * 2 ** (attempt - 1)))
        if records is None:
            errors.append("by=%s: %s" % (by, err))
            continue  # cursor for this selector stays where it was; the next run covers the gap
        with db.tx() as c:
            stats = upsert_many(c, records, now, via, announce)
            if cursors[by] is None or now > cursors[by]:
                _set_state(c, "cursor:" + by, now)  # same transaction as the data
        for k in totals:
            totals[k] += stats[k]
        log.info("run=%s mode=%s by=%s window=(%s, %s] received=%d inserted=%d updated=%d unchanged=%d stale=%d",
                 run_id, mode, by, since.strftime(API_TS), now.strftime(API_TS), stats["received"],
                 stats["inserted"], stats["updated"], stats["unchanged"], stats["stale"])

    status = "OK" if not errors else ("FAILED" if len(errors) == 2 else "PARTIAL")
    with db.tx() as c:
        c.update("fetch_runs", run_id, {
            "finished_at": config.ist_now(), "status": status, "attempts": attempts,
            "window_from": window_from, "window_to": now,
            "received": totals["received"], "inserted": totals["inserted"], "updated": totals["updated"],
            "unchanged": totals["unchanged"] + totals["stale"], "unrouted": totals["unrouted"],
            "error": "; ".join(errors) or None})
        if errors:
            # A failed run is not silent: the CCMS cell is told, and the next run re-covers the window.
            wf.notify(c, wf.ccms_cell(c), None, "CCMS_FETCH_FAILED",
                      "Fetch run %s at %s failed (%s). The next run will re-read the missed window."
                      % (run_id, now.strftime("%d-%m %H:%M"), "; ".join(errors)),
                      dedupe_key="fetchfail:%s" % now.strftime("%Y-%m-%d"))
    if errors:
        log.error("run=%s %s: %s", run_id, status, "; ".join(errors))
    return {"run_id": run_id, "status": status, "errors": errors, **totals}


def replay(db: Database, source, start: datetime, end: datetime, every: timedelta = timedelta(hours=2),
           reconcile_at_hour: int | None = 2, sleep=lambda s: None, announce: bool = False) -> list[dict]:
    """Run the job as cron would have between two times (used by tests and for demos)."""
    out, t = [], start
    while t <= end:
        out.append(run_fetch(db, source, now=t, sleep=sleep, announce=announce))
        if reconcile_at_hour is not None and t.hour == reconcile_at_hour:
            out.append(run_fetch(db, source, now=t, mode="RECONCILE", sleep=sleep, announce=announce))
        t += every
    return out


def _setup_logging():
    class IST(logging.Formatter):
        def formatTime(self, record, datefmt=None):
            return datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S") + " IST"
    h = logging.StreamHandler(sys.stdout)
    h.setFormatter(IST("%(asctime)s %(levelname)-5s %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[h])


def main(argv=None):
    ap = argparse.ArgumentParser(description="CCMS fetch job")
    ap.add_argument("--now", help="run as if it were this IST time (YYYY-MM-DD HH:MM)")
    ap.add_argument("--mode", choices=["scheduled", "reconcile", "backfill"], default="scheduled")
    ap.add_argument("--source", choices=["http", "csv"], default="http")
    args = ap.parse_args(argv)
    _setup_logging()
    now = datetime.strptime(args.now, "%Y-%m-%d %H:%M") if args.now else None
    source = CsvSnapshot() if args.source == "csv" else HttpMiddleware()
    res = run_fetch(source=source, now=now, mode=args.mode.upper())
    print(json.dumps(res))
    return 0 if res["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(main())
