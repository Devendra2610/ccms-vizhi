"""
Case status machine, audit trail and notifications.

    NOT_DECIDED ──route──▶ WITH_DEPARTMENT ──assign──▶ WITH_ASO ──send──▶ IN_VETTING ──vet──▶ VETTED
         ▲                   │      ▲                    │   ▲               │                    │
         └──not ours─────────┘      └──── reject ────────┘   └── LO return ──┘        secretary approves
                                     (RETURNED_BY_SECTION)                                        ▼
                                                                    CA_FILED ◀──file── SECRETARY_APPROVED

Every transition is a conditional UPDATE (`WHERE status IN (...)`), so two officers acting on the
same case at once cannot both win, and every change writes a case_events row.
"""
from __future__ import annotations

import os
from datetime import date, datetime

from . import config

NOT_DECIDED = "NOT_DECIDED"
WITH_DEPARTMENT = "WITH_DEPARTMENT"
RETURNED_BY_SECTION = "RETURNED_BY_SECTION"
WITH_ASO = "WITH_ASO"
IN_VETTING = "IN_VETTING"
VETTED = "VETTED"
SECRETARY_APPROVED = "SECRETARY_APPROVED"
CA_FILED = "CA_FILED"

STATUS_ORDER = [NOT_DECIDED, WITH_DEPARTMENT, RETURNED_BY_SECTION, WITH_ASO, IN_VETTING, VETTED,
                SECRETARY_APPROVED, CA_FILED]
STATUS_LABEL = {
    NOT_DECIDED: "Not decided (CCMS cell)",
    WITH_DEPARTMENT: "With department, awaiting ASO",
    RETURNED_BY_SECTION: "Returned by section",
    WITH_ASO: "With ASO, drafting",
    IN_VETTING: "With law officer",
    VETTED: "Vetted, with Secretary",
    SECRETARY_APPROVED: "Approved, to be filed",
    CA_FILED: "Counter filed",
}
# The four stages the brief names: received -> with department -> with ASO -> counter filed
STAGE = {
    NOT_DECIDED: "Received",
    WITH_DEPARTMENT: "With department",
    RETURNED_BY_SECTION: "With department",
    WITH_ASO: "With ASO",
    IN_VETTING: "With ASO",
    VETTED: "With ASO",
    SECRETARY_APPROVED: "With ASO",
    CA_FILED: "Counter filed",
}
STAGES = ["Received", "With department", "With ASO", "Counter filed"]
OPEN = [s for s in STATUS_ORDER if s != CA_FILED]


class Conflict(Exception):
    """The case was not in a state that allows this action (someone else got there first)."""


def event(c, case_id: int, at: datetime, actor: str, kind: str, detail: str = ""):
    c.execute("INSERT INTO case_events (case_id, at, actor, kind, detail) VALUES (?,?,?,?,?)",
              (case_id, at, actor, kind, detail))


def _transition(c, case_id: int, allowed: list[str], fields: dict, actor: str, kind: str, detail: str):
    now = fields.setdefault("updated_at", config.ist_now())
    sets = ", ".join("%s = ?" % k for k in fields)
    marks = ", ".join("?" * len(allowed))
    cur = c.execute("UPDATE cases SET %s WHERE id = ? AND status IN (%s)" % (sets, marks),
                    list(fields.values()) + [case_id] + allowed)
    if cur.rowcount != 1:
        row = c.one("SELECT status FROM cases WHERE id = ?", (case_id,))
        raise Conflict("Case is %s; this action needs %s" % (row and STATUS_LABEL.get(row["status"]), " or ".join(STATUS_LABEL[a] for a in allowed)))
    event(c, case_id, now, actor, kind, detail)
    return now


# ---------------------------------------------------------------- notifications (WhatsApp outbox)

def _mask(num: str | None) -> str:
    return (num[:2] + "XXXX" + num[-2:]) if num and len(num) >= 4 else "-"


def notify(c, user: dict | None, case: dict | None, template: str, body: str, dedupe_key: str | None = None):
    """Queue a WhatsApp message. Delivery is simulated: the message is stored and written to
    logs/whatsapp_outbox.log in the gateway's own log format. Never contacts a real number."""
    if not user:
        return False
    now = config.ist_now()
    if dedupe_key and c.one("SELECT id FROM notifications WHERE dedupe_key = ?", (dedupe_key,)):
        return False
    c.execute(
        "INSERT INTO notifications (case_id, user_id, to_number, template, body, created_at, status, dedupe_key)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (case and case["id"], user["user_id"], user.get("mobile_whatsapp"), template, body, now, "SENT", dedupe_key))
    try:
        os.makedirs(os.path.join(config.ROOT, "logs"), exist_ok=True)
        with open(os.path.join(config.ROOT, "logs", "whatsapp_outbox.log"), "a", encoding="utf-8") as fh:
            fh.write("%s template=%s to=%s case=%s status=SENT\n" % (
                now, template, _mask(user.get("mobile_whatsapp")), case["case_no"] if case else "-"))
    except OSError:
        pass
    return True


def nodal_officer(c, department: str | None) -> dict | None:
    if not department:
        return None
    return c.one("SELECT * FROM users WHERE role = 'DEPT_ADMIN' AND department = ?", (department,))


def ccms_cell(c) -> dict | None:
    return c.one("SELECT * FROM users WHERE role = 'CCMS_CELL' ORDER BY user_id")


def _fmt(d) -> str:
    return d.strftime("%d-%m-%Y") if isinstance(d, (date, datetime)) else "not listed yet"


def announce_new_case(c, case: dict):
    """Tell the person who must act next that a new case exists."""
    hearing = _fmt(case.get("first_hearing_date"))
    if case.get("department"):
        notify(c, nodal_officer(c, case["department"]), case, "CCMS_NEW_CASE",
               "New case %s (%s) for %s. First hearing %s. Please assign an ASO in CCMS."
               % (case["case_no"], case.get("petitioner_name"), case["department"], hearing),
               dedupe_key="new:%s" % case["id"])
    else:
        notify(c, ccms_cell(c), case, "CCMS_UNROUTED",
               "Case %s could not be routed automatically. First hearing %s. Please route it."
               % (case["case_no"], hearing), dedupe_key="unrouted:%s" % case["id"])


# ---------------------------------------------------------------- actions

def get_case(c, case_id: int) -> dict:
    row = c.one("SELECT * FROM cases WHERE id = ?", (case_id,))
    if not row:
        raise KeyError(case_id)
    return row


def route_case(c, case_id: int, department: str, actor: str, reason: str = ""):
    now = _transition(c, case_id, [NOT_DECIDED],
                      {"department": department, "routed_by": "CCMS_CELL", "routed_at": config.ist_now(),
                       "routing_rule": "manual", "routing_confidence": 1.0, "routing_reason": reason or "Routed by CCMS cell",
                       "status": WITH_DEPARTMENT},
                      actor, "ROUTED", "Routed to %s by CCMS cell. %s" % (department, reason))
    case = get_case(c, case_id)
    announce_new_case(c, case)
    return now


def not_our_department(c, case_id: int, actor: str, reason: str):
    case = get_case(c, case_id)
    _transition(c, case_id, [WITH_DEPARTMENT, RETURNED_BY_SECTION],
                {"department": None, "status": NOT_DECIDED, "routed_by": None, "routed_at": None,
                 "routing_reason": "Returned by %s: %s" % (case["department"], reason)},
                actor, "NOT_OUR_DEPARTMENT", "%s says not theirs: %s" % (case["department"], reason))
    notify(c, ccms_cell(c), case, "CCMS_UNROUTED",
           "%s returned case %s as not theirs (%s). Please re-route." % (case["department"], case["case_no"], reason))


def assign_aso(c, case_id: int, aso_user_id: str, actor: str):
    case = get_case(c, case_id)
    aso = c.one("SELECT * FROM users WHERE user_id = ? AND role = 'SECTION_ASO'", (aso_user_id,))
    if not aso or aso["department"] != case["department"]:
        raise Conflict("%s is not an ASO of %s" % (aso_user_id, case["department"]))
    now = config.ist_now()
    fields = {"aso_user_id": aso_user_id, "aso_assigned_at": now, "aso_first_viewed_at": None, "status": WITH_ASO}
    if not case["admin_actioned_at"]:
        fields["admin_actioned_at"] = now
    if case["status"] == RETURNED_BY_SECTION:
        fields["reassigned_at"] = now
    detail = "Assigned to %s" % aso_user_id
    if case["aso_user_id"] and case["aso_user_id"] != aso_user_id:
        detail = "Reassigned from %s to %s" % (case["aso_user_id"], aso_user_id)
    _transition(c, case_id, [WITH_DEPARTMENT, RETURNED_BY_SECTION, WITH_ASO], fields, actor, "ASSIGNED", detail)
    case = get_case(c, case_id)
    notify(c, aso, case, "CCMS_ASSIGNED",
           "Case %s (%s) is assigned to you. First hearing %s%s. Open CCMS to start the counter."
           % (case["case_no"], case["petitioner_name"], _fmt(case["first_hearing_date"]),
              ", counter due %s" % _fmt(case["ca_due_date"]) if case["ca_due_date"] else ""),
           dedupe_key="assigned:%s:%s:%s" % (case_id, aso_user_id, now.isoformat()))


def mark_viewed(c, case_id: int, user: dict):
    case = get_case(c, case_id)
    if user["user_id"] == case["aso_user_id"] and not case["aso_first_viewed_at"]:
        now = config.ist_now()
        c.execute("UPDATE cases SET aso_first_viewed_at = ?, updated_at = ? WHERE id = ? AND aso_first_viewed_at IS NULL",
                  (now, now, case_id))
        event(c, case_id, now, user["user_id"], "VIEWED", "ASO opened the case for the first time")


def reject_by_section(c, case_id: int, actor: str, reason: str):
    case = get_case(c, case_id)
    _transition(c, case_id, [WITH_ASO], {"status": RETURNED_BY_SECTION, "rejected_by_section_at": config.ist_now(),
                                          "rejected_reason": reason},
                actor, "REJECTED_BY_SECTION", "Not our subject: %s" % reason)
    notify(c, nodal_officer(c, case["department"]), case, "CCMS_RETURNED",
           "ASO %s returned case %s as not their subject (%s). Please reassign it today."
           % (actor, case["case_no"], reason))


def set_ca_due_date(c, case_id: int, due: date, actor: str):
    now = config.ist_now()
    c.execute("UPDATE cases SET ca_due_date = ?, updated_at = ? WHERE id = ?", (due, now, case_id))
    event(c, case_id, now, actor, "CA_DUE_DATE", "Counter affidavit due on %s" % _fmt(due))


STEP_ACTIONS = {
    # action: (allowed from, new status, timestamp column, event kind, description)
    "send_for_vetting": ([WITH_ASO], IN_VETTING, "sent_for_vetting_at", "SENT_FOR_VETTING", "Draft counter sent to the law officer"),
    "lo_return": ([IN_VETTING], WITH_ASO, "lo_returned_at", "LO_RETURNED", "Law officer returned the draft for corrections"),
    "vetted": ([IN_VETTING], VETTED, "vetted_at", "VETTED", "Law officer vetted the counter"),
    "secretary_approved": ([VETTED], SECRETARY_APPROVED, "secretary_approved_at", "SECRETARY_APPROVED", "Secretary approved the counter"),
    "ca_filed": ([SECRETARY_APPROVED], CA_FILED, "ca_filed_at", "CA_FILED", "Counter affidavit filed in court"),
}


def step(c, case_id: int, action: str, actor: str, note: str = ""):
    allowed, new_status, col, kind, desc = STEP_ACTIONS[action]
    _transition(c, case_id, allowed, {"status": new_status, col: config.ist_now()}, actor, kind,
                desc + (": " + note if note else ""))


def add_note(c, case_id: int, author: str, body: str, source: str = "NOTE"):
    case = get_case(c, case_id)
    now = config.ist_now()
    c.execute("INSERT INTO case_notes (case_id, case_no, source, ref, author, at, body) VALUES (?,?,?,?,?,?,?)",
              (case_id, case["case_no"], source, None, author, now, body))


# ---------------------------------------------------------------- hearing radar (feature 7)

def hearing_radar(c, today: date | None = None, days: int = 3) -> int:
    """Escalate cases whose first hearing or counter due date is close while nobody is working on them.

    Sends at most one alert per case, recipient and day. Returns the number of alerts sent."""
    today = today or config.ist_now().date()
    sent = 0
    rows = c.all("SELECT * FROM cases WHERE status IN (?,?,?,?)",
                 (NOT_DECIDED, WITH_DEPARTMENT, RETURNED_BY_SECTION, WITH_ASO))
    for case in rows:
        targets = []
        hd, due = case["first_hearing_date"], case["ca_due_date"]
        hearing_close = hd is not None and 0 <= (hd - today).days <= days
        due_close = due is not None and 0 <= (due - today).days <= days
        if case["status"] == NOT_DECIDED and hearing_close:
            targets.append((ccms_cell(c), "still not routed to any department"))
        elif case["status"] in (WITH_DEPARTMENT, RETURNED_BY_SECTION) and (hearing_close or due_close):
            targets.append((nodal_officer(c, case["department"]), "no ASO is working on it"))
        elif case["status"] == WITH_ASO and not case["aso_first_viewed_at"] and (hearing_close or due_close):
            aso = c.one("SELECT * FROM users WHERE user_id = ?", (case["aso_user_id"],))
            targets.append((aso, "the assigned ASO has not opened it"))
            targets.append((nodal_officer(c, case["department"]), "the assigned ASO has not opened it"))
        elif case["status"] == WITH_ASO and due_close:
            aso = c.one("SELECT * FROM users WHERE user_id = ?", (case["aso_user_id"],))
            targets.append((aso, "the counter is not yet sent for vetting"))
        for user, why in targets:
            when = ("first hearing on %s" % _fmt(hd)) if hearing_close else ("counter due on %s" % _fmt(due))
            if notify(c, user, case, "CCMS_HEARING_ALERT",
                      "URGENT: %s has its %s and %s." % (case["case_no"], when, why),
                      dedupe_key="radar:%s:%s:%s" % (case["id"], user and user["user_id"], today.isoformat())):
                sent += 1
    return sent
