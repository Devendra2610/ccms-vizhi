"""One case's full history: milestones, audit events, notes, tickets and messages, in time order.

Used for the timeline on the case page and as the documents the case assistant searches."""
from __future__ import annotations

from datetime import date, datetime

from . import workflow as wf

MILESTONES = [
    ("efiled_at", "High Court", "Petitioner e-filed the case"),
    ("sr_registered_at", "High Court", "Registry gave the SR number after scrutiny"),
    ("cnr_issued_at", "High Court", "CNR issued; filing confirmed"),
    ("marked_govt_at", "High Court", "Registry marked it as a government case"),
    ("hc_stored_at", "High Court", "Record reached the High Court middleware"),
    ("received_at", "CCMS", "Case entered CCMS"),
    ("routed_at", "CCMS", "Routed to department"),
    ("admin_actioned_at", "Department", "Nodal officer approved it and assigned an ASO"),
    ("aso_first_viewed_at", "Department", "ASO opened the case for the first time"),
    ("rejected_by_section_at", "Department", "Section returned it as 'not our subject'"),
    ("reassigned_at", "Department", "Nodal officer reassigned it"),
    ("sent_for_vetting_at", "Department", "Draft counter sent to the law officer for vetting"),
    ("lo_returned_at", "Department", "Law officer returned the draft for corrections"),
    ("vetted_at", "Department", "Law officer vetted the counter"),
    ("secretary_approved_at", "Department", "Secretary approved the counter"),
    ("ca_filed_at", "Court", "Counter affidavit filed in court"),
]

# The migration and the fetch job write their own events for these, so the column milestone is
# only shown for cases that came from the old system.
_EVENT_KINDS_FOR = {"received_at": "RECEIVED", "routed_at": "ROUTED", "aso_first_viewed_at": "VIEWED",
                    "rejected_by_section_at": "REJECTED_BY_SECTION", "sent_for_vetting_at": "SENT_FOR_VETTING",
                    "lo_returned_at": "LO_RETURNED", "vetted_at": "VETTED", "secretary_approved_at": "SECRETARY_APPROVED",
                    "ca_filed_at": "CA_FILED"}


def _d(x) -> str:
    if isinstance(x, datetime):
        return x.strftime("%d-%m-%Y %H:%M")
    if isinstance(x, date):
        return x.strftime("%d-%m-%Y")
    return "—"


def facts(c, case: dict) -> str:
    aso = c.one("SELECT * FROM users WHERE user_id = ?", (case["aso_user_id"],)) if case["aso_user_id"] else None
    nodal = wf.nodal_officer(c, case["department"])
    parts = [
        "Case %s (%s, %s), SR %s, CNR %s." % (case["case_no"], case["case_type"], case["court"], case["sr_no"], case["cnr"]),
        "Petitioner: %s." % case["petitioner_name"],
        "Respondents: %s." % case["respondents"],
        "Current status: %s." % wf.STATUS_LABEL[case["status"]],
        "Department: %s%s." % (case["department"] or "not decided yet",
                               " (nodal officer %s)" % nodal["user_id"] if nodal else ""),
        "Assigned ASO: %s." % ("%s, %s" % (aso["user_id"], aso["designation"]) if aso else "none"),
        "First hearing date: %s." % _d(case["first_hearing_date"]),
        "Counter affidavit due: %s." % _d(case["ca_due_date"]),
        "Entered CCMS on %s via %s." % (_d(case["received_at"]), case["received_via"]),
    ]
    if case["routing_reason"]:
        parts.append("Routing: %s." % case["routing_reason"])
    return " ".join(parts)


def timeline(c, case: dict) -> list[dict]:
    items = []
    events = c.all("SELECT * FROM case_events WHERE case_id = ? ORDER BY at, id", (case["id"],))
    event_times: dict[str, list[datetime]] = {}
    for e in events:
        event_times.setdefault(e["kind"], []).append(e["at"])
    for col, where, text in MILESTONES:
        v = case.get(col)
        if not v:
            continue
        same = event_times.get(_EVENT_KINDS_FOR.get(col, ""), [])
        if any(abs((t - v).total_seconds()) <= 5 for t in same):
            continue  # an audit event already tells this step, with more detail
        if col == "routed_at" and case["routed_by"]:
            text = "%s (%s, by %s)" % (text, case["department"], case["routed_by"])
        if col == "admin_actioned_at" and case["aso_user_id"]:
            text = "%s (now %s)" % (text, case["aso_user_id"])
        if col == "received_at":
            text = "%s via %s" % (text, case["received_via"])
        items.append({"at": v, "where": where, "kind": "MILESTONE", "actor": "", "text": text, "id": "m:" + col})
    for e in events:
        items.append({"at": e["at"], "where": "CCMS", "kind": e["kind"], "actor": e["actor"], "text": e["detail"] or e["kind"],
                      "id": "e:%s" % e["id"]})
    for n in c.all("SELECT * FROM case_notes WHERE case_id = ? ORDER BY at, id", (case["id"],)):
        label = {"TICKET": "Help-desk ticket %s from %s" % (n["ref"], n["author"]),
                 "WHATSAPP": "WhatsApp from %s" % n["author"], "NOTE": "Note by %s" % n["author"]}.get(n["source"], n["source"])
        items.append({"at": n["at"], "where": n["source"].title(), "kind": n["source"], "actor": n["author"],
                      "text": "%s: %s" % (label, n["body"]), "id": "n:%s" % n["id"]})
    for m in c.all("SELECT * FROM notifications WHERE case_id = ? ORDER BY created_at, id", (case["id"],)):
        items.append({"at": m["created_at"], "where": "WhatsApp", "kind": m["template"], "actor": "CCMS",
                      "text": "WhatsApp to %s: %s" % (m["user_id"], m["body"]), "id": "w:%s" % m["id"]})
    if case["first_hearing_date"]:
        items.append({"at": datetime.combine(case["first_hearing_date"], datetime.min.time()).replace(hour=10, minute=30),
                      "where": "Court", "kind": "HEARING", "actor": "", "text": "First hearing listed", "id": "m:hearing"})
    items.sort(key=lambda x: (x["at"], x["id"]))
    return items


def delays(case: dict) -> str:
    """Why this case was late, in plain words, computed from its own timestamps."""
    from .analytics import legacy_fetch_forensics

    def gap(a, b):
        x, y = case.get(a), case.get(b)
        return None if not (x and y) else round((y - x).total_seconds() / 86400, 1)

    parts = ["Delays and why this case reached officers late:"]
    for a, b, text in (("efiled_at", "marked_govt_at", "The High Court took %s days from e-filing to marking it as a government case"),
                       ("marked_govt_at", "received_at", "It took %s days from marking to entering CCMS"),
                       ("received_at", "routed_at", "It waited %s days in CCMS before being routed to a department"),
                       ("routed_at", "admin_actioned_at", "The nodal officer took %s days to assign an ASO"),
                       ("aso_assigned_at", "aso_first_viewed_at", "The ASO took %s days to open it after assignment")):
        g = gap(a, b)
        if g is not None:
            parts.append(text % g + ".")
    why = legacy_fetch_forensics()["missed_case_nos"].get(case["case_no"])
    if why:
        parts.append("The old 2-hourly fetch job never fetched it because %s; it arrived only by the CCMS cell's manual sync." % why)
    if case.get("routed_by") == "MIGRATION":
        parts.append("The old router could not read the respondent and left it 'Not Decided'; the new router routed it to %s." % case["department"])
    hd = case.get("first_hearing_date")
    if hd and case.get("received_at"):
        parts.append("It entered CCMS %s days before its first hearing on %s." % ((hd - case["received_at"].date()).days, _d(hd)))
    return " ".join(parts)


def assistant_documents(c, case: dict) -> list[dict]:
    docs = [{"id": "facts", "at": "", "source": "case facts", "text": facts(c, case)},
            {"id": "delays", "at": "", "source": "computed delays", "text": delays(case)}]
    for it in timeline(c, case):
        docs.append({"id": it["id"], "at": _d(it["at"]), "source": it["where"], "text": it["text"]})
    return docs
