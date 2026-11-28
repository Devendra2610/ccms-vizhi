"""
Migrate the old CCMS (data/ccms_cases.csv) into the new schema.

The old system holds 6,528 rows for 6,179 proceedings: the same case stored up to three times
(re-delivered by the fetch job, or added again by the "full sync" after its number changed from
SR/... to WP/...), often with a different ASO on each copy. The migration:

  * maps every old row to its High Court proceeding (by case_no, or by SR number for rows the
    old system stored before numbering) and keeps ONE row per proceeding: the copy that got
    furthest, with the earliest received time;
  * records every merge, and every pair of ASOs who were both holding the same case;
  * takes the case number, petitioner name and first-hearing date from the High Court record
    (the old job cut names at 30 bytes and misread dd/mm dates as mm/dd);
  * routes the cases the old router left "Not Decided" with the new router.

Tickets from tickets/helpdesk_tickets.md are loaded as case notes for the case assistant.
"""
from __future__ import annotations

import csv
import json
import os
import re
from collections import defaultdict
from datetime import datetime

from . import config
from . import workflow as wf
from .db import Database, get_db
from .ingest import parse_hearing_date, parse_ts
from .routing import DEPARTMENTS, route

STEP_COLS = ["admin_actioned_at", "aso_user_id", "aso_assigned_at", "aso_first_viewed_at", "rejected_by_section_at",
             "reassigned_at", "sent_for_vetting_at", "lo_returned_at", "vetted_at", "secretary_approved_at",
             "ca_filed_at"]

DEMO_USERS = [
    # The data pack has no account for the dashboard's audience; these are added for the demo.
    {"user_id": "U0002", "role": "DEPUTY_SECRETARY", "department": "(all)",
     "designation": "Deputy Secretary (CCMS oversight)", "mobile_whatsapp": "9000000002"},
]


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def legacy_status(r: dict) -> str:
    if r["ca_filed_at"]:
        return wf.CA_FILED
    if r["secretary_approved_at"]:
        return wf.SECRETARY_APPROVED
    if r["vetted_at"]:
        return wf.VETTED
    if r["sent_for_vetting_at"]:
        if r["lo_returned_at"] and r["lo_returned_at"] > r["sent_for_vetting_at"]:
            return wf.WITH_ASO
        return wf.IN_VETTING
    if r["rejected_by_section_at"] and not r["reassigned_at"]:
        return wf.RETURNED_BY_SECTION
    if r["aso_user_id"]:
        return wf.WITH_ASO
    if r["routed_department"]:
        return wf.WITH_DEPARTMENT
    return wf.NOT_DECIDED


def _rank(r: dict) -> int:
    return wf.STATUS_ORDER.index(legacy_status(r))


def parse_tickets(path: str) -> list[dict]:
    text = open(path, encoding="utf-8").read()
    out = []
    for block in re.split(r"\n---\n", text):
        m = re.search(r"\*\*(T-\d+)\*\*\s*·\s*([^·\n]+?)\s*·\s*([^·\n]+?)(?:\s*·\s*Priority:\s*(\w+))?\n(.*)", block, re.S)
        if not m:
            continue
        ref, when, who, prio, body = m.groups()
        body = re.sub(r"^>\s?", "", body.strip(), flags=re.M).strip()
        body = re.sub(r"\s*\n\s*", " ", body)  # hard-wrapped quote lines -> one paragraph
        when = when.strip()
        at = None
        for fmt in ("%d %b %Y %H:%M", "%d %b %Y"):
            try:
                at = datetime.strptime(when, fmt)
                break
            except ValueError:
                pass
        cases = re.findall(r"\b(?:WP|WMP|WA|CONT P|CRP)/\d+/\d{4}", body)
        out.append({"ref": ref, "at": at, "author": who.strip(), "priority": prio, "body": body, "case_nos": cases})
    return out


def import_all(db: Database | None = None, now: datetime | None = None) -> dict:
    db = db or get_db()
    now = now or config.ist_now()
    data = os.path.join(config.PACK, "data")
    hc = _read(os.path.join(data, "hc_middleware_cases.csv"))
    legacy = _read(os.path.join(data, "ccms_cases.csv"))
    users = _read(os.path.join(data, "ccms_users.csv")) + DEMO_USERS

    by_case = {h["case_no"]: h for h in hc}
    by_sr = {h["sr_no"]: h for h in hc}
    groups: dict[str, list[dict]] = defaultdict(list)
    orphans = []
    for r in legacy:
        h = by_case.get(r["case_no"]) or by_sr.get(r["case_no"])
        if h:
            groups[h["sr_no"]].append(r)
        else:
            orphans.append(r)

    stats = {"legacy_rows": len(legacy), "proceedings": len(groups), "duplicates_merged": 0,
             "double_aso": 0, "case_no_fixed": 0, "names_fixed": 0, "hearing_dates_fixed": 0,
             "rerouted_on_migration": 0, "orphans": len(orphans), "tickets": 0}

    with db.tx() as c:
        if c.scalar("SELECT COUNT(*) FROM cases"):
            raise RuntimeError("cases table is not empty; the legacy import runs once on a fresh database")
        c.executemany("INSERT INTO departments (name) VALUES (?)", [(d,) for d in DEPARTMENTS])
        c.executemany("INSERT INTO users (user_id, role, department, designation, mobile_whatsapp) VALUES (?,?,?,?,?)",
                      [(u["user_id"], u["role"], u["department"], u["designation"], u["mobile_whatsapp"]) for u in users])

        for sr, rows in groups.items():
            h = by_sr[sr]
            rows.sort(key=lambda r: (-_rank(r), r["received_at"]))
            primary = rows[0]
            first_received = min(rows, key=lambda r: r["received_at"])
            hearing = parse_hearing_date(h["first_hearing_date"])
            dept = primary["routed_department"] or None
            rec = {
                "sr_no": sr, "cnr": h["cnr"], "case_no": h["case_no"], "case_type": h["case_type"], "court": h["court"],
                "petitioner_name": h["petitioner_name"], "respondents": h["respondents"],
                "efiled_at": parse_ts(h["efiled_at"]), "sr_registered_at": parse_ts(h["registered_sr_at"]),
                "cnr_issued_at": parse_ts(h["cnr_issued_at"]), "marked_govt_at": parse_ts(h["marked_government_case_at"]),
                "hc_stored_at": parse_ts(h["created_at"]), "hc_updated_at": parse_ts(h["updated_at"]),
                "first_hearing_date": hearing,
                "ca_due_date": datetime.strptime(primary["ca_due_date"], "%Y-%m-%d").date() if primary["ca_due_date"] else None,
                "received_at": parse_ts(first_received["received_at"]), "received_via": first_received["received_via"],
                "department": dept, "routed_by": primary["routed_by"] or None, "routed_at": parse_ts(primary["routed_at"]),
                "routing_rule": "legacy" if dept else None, "routing_confidence": None,
                "routing_reason": "Routed in the old CCMS (%s)" % primary["routed_by"] if dept else None,
                "status": legacy_status(primary),
                "legacy_ids": ",".join(r["case_id"] for r in rows),
                "updated_at": now,
            }
            for col in STEP_COLS:
                rec[col] = primary[col] or None if col == "aso_user_id" else parse_ts(primary[col])
            case_id = c.insert("cases", rec)
            notes = []
            if len(rows) > 1:
                stats["duplicates_merged"] += len(rows) - 1
                asos = sorted({r["aso_user_id"] for r in rows if r["aso_user_id"]})
                detail = "Old CCMS held this proceeding %d times (ids %s). Kept id %s, the copy furthest along." % (
                    len(rows), rec["legacy_ids"], primary["case_id"])
                if len(asos) > 1:
                    stats["double_aso"] += 1
                    detail += " ASOs %s were each holding a copy; %s keeps it." % (", ".join(asos), primary["aso_user_id"] or "nobody")
                wf.event(c, case_id, now, "migration", "DUPLICATE_MERGED", detail)
            if any(r["case_no"] != h["case_no"] for r in rows):
                stats["case_no_fixed"] += 1
                notes.append("case number %s -> %s" % (sorted({r["case_no"] for r in rows if r["case_no"] != h["case_no"]})[0], h["case_no"]))
            if primary["petitioner_name"] != h["petitioner_name"]:
                stats["names_fixed"] += 1
                notes.append("petitioner name '%s' -> '%s'" % (primary["petitioner_name"], h["petitioner_name"]))
            if hearing and primary["first_hearing_date"] != hearing.isoformat():
                stats["hearing_dates_fixed"] += 1
                notes.append("first hearing %s -> %s (old system read dd/mm as mm/dd)" % (primary["first_hearing_date"], hearing.isoformat()))
            if notes:
                wf.event(c, case_id, now, "migration", "DATA_CORRECTED", "Corrected from the High Court record: " + "; ".join(notes))
            if not dept:
                r = route(h["respondents"])
                if r.department:
                    stats["rerouted_on_migration"] += 1
                    c.update("cases", case_id, {
                        "department": r.department, "routed_by": "MIGRATION", "routed_at": now, "routing_rule": r.rule,
                        "routing_confidence": r.confidence, "routing_reason": r.reason, "status": wf.WITH_DEPARTMENT})
                    wf.event(c, case_id, now, "router", "ROUTED",
                             "Was 'Not Decided' in the old CCMS. Routed to %s on migration (%s). %s"
                             % (r.department, r.rule, r.reason))

        for t in parse_tickets(os.path.join(config.PACK, "tickets", "helpdesk_tickets.md")):
            for case_no in t["case_nos"] or [None]:
                row = c.one("SELECT id FROM cases WHERE case_no = ?", (case_no,)) if case_no else None
                c.execute("INSERT INTO case_notes (case_id, case_no, source, ref, author, at, body) VALUES (?,?,?,?,?,?,?)",
                          (row and row["id"], case_no, "TICKET", t["ref"], t["author"], t["at"] or now,
                           ("[Priority: %s] " % t["priority"] if t["priority"] else "") + t["body"]))
                stats["tickets"] += 1
        c.execute("INSERT INTO fetch_state (k, v) VALUES (?, ?)", ("legacy_import", now.isoformat(sep=" ")))
        c.execute("INSERT INTO fetch_state (k, v) VALUES (?, ?)", ("migration_stats", json.dumps(stats)))
    return stats


if __name__ == "__main__":
    import json
    print(json.dumps(import_all(), indent=2))
