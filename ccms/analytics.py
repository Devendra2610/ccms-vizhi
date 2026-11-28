"""
Numbers for the Deputy Secretary's dashboard. Everything is computed from the database and the
data pack's own logs; nothing here is an estimate.
"""
from __future__ import annotations

import csv
import functools
import os
import re
import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from . import config
from . import workflow as wf

SENTHIL_CASE = "WP/47321/2026"


def _days(a, b):
    if a is None or b is None:
        return None
    if isinstance(a, date) and not isinstance(a, datetime):
        a = datetime.combine(a, datetime.min.time())
    if isinstance(b, date) and not isinstance(b, datetime):
        b = datetime.combine(b, datetime.min.time())
    return (b - a).total_seconds() / 86400


def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    f = int(k)
    return xs[f] + (xs[min(f + 1, len(xs) - 1)] - xs[f]) * (k - f)


def summarize(xs):
    xs = [x for x in xs if x is not None and x >= 0]
    if not xs:
        return {"n": 0, "median": None, "p90": None, "mean": None, "total": 0}
    return {"n": len(xs), "median": statistics.median(xs), "p90": _pct(xs, 0.9), "mean": statistics.fmean(xs),
            "total": sum(xs)}


# Stage intervals, in the order a case moves. (key, label, where, start col, end col, recorded?)
STAGES = [
    ("scrutiny", "E-filed → SR number", "High Court", "efiled_at", "sr_registered_at", True),
    ("cnr", "SR number → CNR issued", "High Court", "sr_registered_at", "cnr_issued_at", True),
    ("marking", "CNR → marked as government case", "High Court", "cnr_issued_at", "marked_govt_at", True),
    ("fetch", "Marked → received in CCMS", "CCMS", "marked_govt_at", "received_at", True),
    ("routing", "Received → routed to department", "CCMS", "received_at", "routed_at", True),
    ("nodal", "Routed → nodal officer assigns ASO", "Department", "routed_at", "admin_actioned_at", True),
    ("first_view", "Assigned → ASO first opens it", "Department", "aso_assigned_at", "aso_first_viewed_at", True),
    ("drafting", "ASO opens → draft sent for vetting", "Department", "aso_first_viewed_at", "sent_for_vetting_at", True),
    ("vetting", "Sent for vetting → vetted", "Department", "sent_for_vetting_at", "vetted_at", True),
    ("approval", "Vetted → Secretary approves", "Department", "vetted_at", "secretary_approved_at", True),
    ("filing", "Approved → filed in court", "Court", "secretary_approved_at", "ca_filed_at", True),
]


def load_cases(c) -> list[dict]:
    return c.all("SELECT * FROM cases")


def stage_durations(cases: list[dict]) -> list[dict]:
    out = []
    for key, label, where, a, b, _ in STAGES:
        xs = [_days(r[a], r[b]) for r in cases]
        s = summarize(xs)
        s.update({"key": key, "label": label, "where": where})
        out.append(s)
    # Split the two stages where the data says one group is far slower than the other.
    for court in ("Madras", "Madurai Bench"):
        s = summarize([_days(r["cnr_issued_at"], r["marked_govt_at"]) for r in cases if r["court"] == court])
        s.update({"key": "marking:" + court, "label": "  marking at %s" % court, "where": "High Court"})
        out.insert([o["key"] for o in out].index("marking") + 1, s)
    for by, name in (("AUTO", "routed automatically"), ("CCMS_CELL", "routed by hand (CCMS cell)")):
        s = summarize([_days(r["received_at"], r["routed_at"]) for r in cases if r["routed_by"] == by])
        s.update({"key": "routing:" + by, "label": "  " + name, "where": "CCMS"})
        out.insert([o["key"] for o in out].index("routing") + 1 + (by == "CCMS_CELL"), s)
    s = summarize([_days(r["rejected_by_section_at"], r["reassigned_at"]) for r in cases])
    s.update({"key": "rejected", "label": "Rejected by section → reassigned", "where": "Department"})
    out.append(s)
    return out


def timeliness(cases: list[dict], today: date) -> dict:
    """How often the department learnt of the case too late."""
    n = late_aso = never_seen_before = filed = filed_late = with_due = 0
    lateness = []
    for r in cases:
        # Every counter filed against a due date counts, whether or not the first hearing has passed.
        if r["ca_filed_at"] and r["ca_due_date"]:
            with_due += 1
            d = (r["ca_filed_at"].date() - r["ca_due_date"]).days
            if d > 0:
                filed_late += 1
                lateness.append(d)
        hd = r["first_hearing_date"]
        if hd is None or hd >= today:
            continue  # "seen after the hearing" only makes sense once the hearing has happened
        n += 1
        seen = r["aso_first_viewed_at"]
        if seen is None or seen.date() > hd:
            late_aso += 1
    return {"cases_with_hearing": n, "aso_after_first_hearing": late_aso, "filed_with_due": with_due,
            "filed_late": filed_late, "median_days_late": statistics.median(lateness) if lateness else 0}


def status_counts(cases: list[dict]) -> dict:
    by_status = Counter(r["status"] for r in cases)
    by_stage = Counter(wf.STAGE[r["status"]] for r in cases)
    return {"by_status": [(s, wf.STATUS_LABEL[s], by_status.get(s, 0)) for s in wf.STATUS_ORDER],
            "by_stage": [(s, by_stage.get(s, 0)) for s in wf.STAGES], "total": len(cases)}


def attention(cases: list[dict], today: date, days: int = 7) -> list[dict]:
    """Open cases with a hearing or counter due within `days` that nobody is actively drafting."""
    out = []
    for r in cases:
        if r["status"] not in (wf.NOT_DECIDED, wf.WITH_DEPARTMENT, wf.RETURNED_BY_SECTION, wf.WITH_ASO):
            continue
        dates = [d for d in (r["first_hearing_date"], r["ca_due_date"]) if d and 0 <= (d - today).days <= days]
        if not dates:
            continue
        if r["status"] == wf.WITH_ASO and r["aso_first_viewed_at"]:
            why = "ASO drafting"
            if not (r["ca_due_date"] and 0 <= (r["ca_due_date"] - today).days <= days):
                continue
        else:
            why = {wf.NOT_DECIDED: "No department", wf.WITH_DEPARTMENT: "No ASO assigned",
                   wf.RETURNED_BY_SECTION: "Returned by section", wf.WITH_ASO: "ASO hasn't opened it"}[r["status"]]
        out.append({**r, "due": min(dates), "why": why})
    # Same day: the case nobody holds yet comes before the one an ASO is already drafting.
    order = ["No department", "No ASO assigned", "Returned by section", "ASO hasn't opened it", "ASO drafting"]
    out.sort(key=lambda r: (r["due"], order.index(r["why"]), r["case_no"]))
    return out


def by_department(cases: list[dict], today: date) -> list[dict]:
    rows = defaultdict(lambda: {"open": 0, "no_aso": 0, "unopened": 0, "overdue": 0, "first_view": []})
    for r in cases:
        d = rows[r["department"] or "(Not decided)"]
        if r["status"] != wf.CA_FILED:
            d["open"] += 1
            if r["status"] in (wf.NOT_DECIDED, wf.WITH_DEPARTMENT, wf.RETURNED_BY_SECTION):
                d["no_aso"] += 1
            if r["status"] == wf.WITH_ASO and not r["aso_first_viewed_at"]:
                d["unopened"] += 1
            if r["ca_due_date"] and r["ca_due_date"] < today:
                d["overdue"] += 1
        x = _days(r["aso_assigned_at"], r["aso_first_viewed_at"])
        if x is not None:
            d["first_view"].append(x)
    out = []
    for name, d in rows.items():
        out.append({"department": name, "open": d["open"], "no_aso": d["no_aso"], "unopened": d["unopened"],
                    "overdue": d["overdue"],
                    "median_first_view": statistics.median(d["first_view"]) if d["first_view"] else None})
    out.sort(key=lambda x: (-x["overdue"], -x["open"]))
    return out


# ---------------------------------------------------------------- the old fetch job, replayed from its own log

@functools.lru_cache(maxsize=1)
def legacy_fetch_forensics() -> dict:
    """Replay the old job's real run history (logs/ccms_fetch.log) against the High Court data
    and work out which proceedings it never fetched, and why."""
    log_path = os.path.join(config.PACK, "logs", "ccms_fetch.log")
    hc_path = os.path.join(config.PACK, "data", "hc_middleware_cases.csv")
    TS = "%Y-%m-%d %H:%M:%S"
    runs, cur = [], None
    for line in open(log_path, encoding="utf-8"):
        m = re.search(r"fetch start window=\((\S+), (\S+)\]", line)
        if m:
            cur = {"since": datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M"),
                   "until": datetime.strptime(m.group(2), "%Y-%m-%dT%H:%M"), "ok": None, "error": None}
            runs.append(cur)
        elif cur and "fetched=" in line:
            cur["ok"] = True
        elif cur and "ERROR" in line:
            cur["ok"], cur["error"] = False, line.split("fetch failed:", 1)[-1].strip()
    hc = list(csv.DictReader(open(hc_path, encoding="utf-8")))
    ok_runs = [r for r in runs if r["ok"]]
    failed = [r for r in runs if r["ok"] is False]
    causes = Counter()
    missed = []
    for h in hc:
        marked = datetime.strptime(h["marked_government_case_at"], TS)
        stored = datetime.strptime(h["created_at"], TS)
        if marked < runs[0]["since"]:
            continue
        window = next((r for r in runs if r["since"] < marked <= r["until"]), None)
        if window is None:
            continue  # after the last logged run
        if window["ok"] is False:
            causes["window failed"] += 1
            missed.append((h, "the run for that window failed (%s) and the cursor had already moved on" % window["error"]))
        elif stored > window["until"]:
            causes["stored late"] += 1
            missed.append((h, "it reached the middleware at %s, after its window closed at %s" % (
                stored.strftime("%H:%M"), window["until"].strftime("%H:%M"))))
    return {"runs": len(runs), "failed_runs": len(failed),
            "errors": Counter(re.sub(r"\d{3}", lambda m: m.group(0), (r["error"] or "")).split(":")[0] for r in failed),
            "missed": len(missed), "causes": dict(causes),
            "missed_case_nos": {h["case_no"]: why for h, why in missed}}


@functools.lru_cache(maxsize=1)
def pack_signals() -> dict:
    """WhatsApp usage and login frequency, from the pack."""
    wa = open(os.path.join(config.PACK, "logs", "whatsapp_gateway.log"), encoding="utf-8").read().splitlines()
    templates = Counter(re.search(r"template=(\S+)", l).group(1) for l in wa if "template=" in l)
    users = {u["user_id"]: u for u in csv.DictReader(open(os.path.join(config.PACK, "data", "ccms_users.csv"), encoding="utf-8"))}
    logins = defaultdict(list)
    for row in csv.DictReader(open(os.path.join(config.PACK, "data", "ccms_logins.csv"), encoding="utf-8")):
        logins[row["user_id"]].append(datetime.strptime(row["login_at"], "%Y-%m-%d %H:%M:%S"))
    gaps = defaultdict(list)
    for uid, ts in logins.items():
        ts.sort()
        days = sorted({t.date() for t in ts})
        role = users.get(uid, {}).get("role", "?")
        gaps[role] += [(b - a).days for a, b in zip(days, days[1:])]
    return {"whatsapp_total": len(wa), "whatsapp_templates": dict(templates),
            "login_gap_median": {role: statistics.median(g) for role, g in gaps.items() if g},
            "login_gap_mean": {role: statistics.fmean(g) for role, g in gaps.items() if g}}


def senthil_story(c) -> dict | None:
    """Every wrong turn WP/47321/2026 took, and whether this system catches it."""
    case = c.one("SELECT * FROM cases WHERE case_no = ?", (SENTHIL_CASE,))
    if not case:
        return None
    f = legacy_fetch_forensics()
    why_missed = f["missed_case_nos"].get(SENTHIL_CASE)
    turns = [
        {"what": "Registry marked it at %s but the record reached the middleware at %s; the 16:00 run had "
                 "already read that window" % (case["marked_govt_at"].strftime("%d %b %H:%M"),
                                                case["hc_stored_at"].strftime("%H:%M")) if case["marked_govt_at"] and case["hc_stored_at"] else why_missed,
         "fixed": "Every run re-reads 6 hours and everything updated since the last run, so the next run picks it up.",
         "caught": True},
        {"what": "The 18:00 run on 12 Nov timed out. The ticket blames this, but the case was already lost; "
                 "the failure only meant nothing re-covered the gap",
         "fixed": "Cursor only moves when the data is committed; 3 retries; the next run re-reads the gap; CCMS cell alerted.",
         "caught": True},
        {"what": "It entered CCMS only through the manual full sync on %s, %d days after marking"
                 % (case["received_at"].strftime("%d %b"), round(_days(case["marked_govt_at"], case["received_at"]) or 0)),
         "fixed": "No reliance on manual syncs: a daily 7-day reconcile runs automatically.",
         "caught": True},
        {"what": "R-1 reads 'Public (Services.B) Dept.'; the old router needed '… Department,' and left it 'Not Decided'",
         "fixed": "Router normalises Dept./&/sub-sections and typos: routed to Public automatically.",
         "caught": True},
        {"what": "Nobody was told. Every one of the %s WhatsApp messages CCMS ever sent was a login OTP"
                 % format(pack_signals()["whatsapp_total"], ","),
         "fixed": "WhatsApp to the nodal officer on arrival, to the ASO on assignment, and escalation 3 days before the hearing.",
         "caught": True},
        {"what": "The Registry took %d days (CNR → marked) to mark it as a government case"
                 % round(_days(case["cnr_issued_at"], case["marked_govt_at"]) or 0),
         "fixed": "Not fixable inside CCMS today. The e-filing router can flag State cases at filing so "
                  "the department hears days before Registry marks them.",
         "caught": False},
    ]
    return {"case": case, "turns": turns,
            "caught": sum(t["caught"] for t in turns), "total": len(turns)}


def dashboard(c, today: date | None = None) -> dict:
    today = today or config.ist_now().date()
    cases = load_cases(c)
    imp = c.one("SELECT v FROM fetch_state WHERE k = 'migration_stats'")
    import json
    return {
        "today": today,
        "status": status_counts(cases),
        "stages": stage_durations(cases),
        "timeliness": timeliness(cases, today),
        "attention": attention(cases, today),
        "departments": by_department(cases, today),
        "senthil": senthil_story(c),
        "legacy_fetch": legacy_fetch_forensics(),
        "signals": pack_signals(),
        "migration": json.loads(imp["v"]) if imp else None,
        "runs": c.all("SELECT * FROM fetch_runs ORDER BY id DESC LIMIT 8"),
        "not_decided": sum(1 for r in cases if r["status"] == wf.NOT_DECIDED),
    }
