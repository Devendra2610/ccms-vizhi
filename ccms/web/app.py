"""CCMS web app: screens for the CCMS cell, nodal officers, section ASOs and the Deputy Secretary."""
from __future__ import annotations

import csv
import functools
import logging
import os
from datetime import date, datetime

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .. import ai_client, analytics, config, history, scheduler
from .. import workflow as wf
from ..db import get_db
from ..routing import DEPARTMENTS

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("ccms.web")

app = FastAPI(title="CCMS", docs_url="/api/docs", redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=config.SECRET_KEY, same_site="lax", max_age=60 * 60 * 12)
app.mount("/static", StaticFiles(directory=os.path.join(HERE, "static")), name="static")
templates = Jinja2Templates(directory=os.path.join(HERE, "templates"))

HOME_FOR = {"CCMS_CELL": "/cell", "DEPT_ADMIN": "/nodal", "SECTION_ASO": "/aso", "DEPUTY_SECRETARY": "/dashboard"}


# ---------------------------------------------------------------- template helpers

def fmt_date(v):
    if isinstance(v, datetime):
        return v.strftime("%d %b %Y, %H:%M")
    if isinstance(v, date):
        return v.strftime("%d %b %Y")
    return "—"


def fmt_days(v, digits=1):
    if v is None:
        return "—"
    return ("%." + str(digits) + "f") % v


def days_until(d):
    if not d:
        return None
    return (d - config.ist_now().date()).days


def when_label(d):
    n = days_until(d)
    if n is None:
        return "not listed"
    if n < 0:
        return "%d day%s ago" % (-n, "" if n == -1 else "s")
    if n == 0:
        return "today"
    if n == 1:
        return "tomorrow"
    return "in %d days" % n


templates.env.filters.update(d=fmt_date, days=fmt_days, when=when_label, until=days_until)
templates.env.globals.update(STATUS_LABEL=wf.STATUS_LABEL, STAGE=wf.STAGE, DEPARTMENTS=DEPARTMENTS,
                             SENTHIL=analytics.SENTHIL_CASE)


def render(request: Request, name: str, **ctx):
    # The sign-in page is also where an officer switches accounts, so it never shows the app shell.
    user = None if name == "login.html" else current_user(request)
    flash = request.session.pop("flash", None)
    ctx.update(request=request, user=user, flash=flash, now=config.ist_now(), demo_clock=bool(config.CCMS_NOW),
               demo_start=fmt_date(datetime.strptime(config.CCMS_NOW, "%Y-%m-%d %H:%M")) if config.CCMS_NOW else "")
    return templates.TemplateResponse(request, name, ctx)


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


# ---------------------------------------------------------------- auth (demo sign-in)

def current_user(request: Request) -> dict | None:
    uid = request.session.get("uid")
    if not uid:
        return None
    with get_db().tx() as c:
        return c.one("SELECT * FROM users WHERE user_id = ?", (uid,))


def require(request: Request, *roles: str) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=303, headers={"Location": "/login?next=" + request.url.path})
    if roles and user["role"] not in roles:
        raise HTTPException(status_code=403, detail="This page is for %s" % ", ".join(roles))
    return user


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
    return render(request, "error.html", status=exc.status_code, detail=exc.detail)


@app.on_event("startup")
def _startup():
    get_db()
    scheduler.start()




@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = ""):
    with get_db().tx() as c:
        users = c.all("SELECT * FROM users ORDER BY role, department, user_id")
    by_dept: dict[str, list] = {}
    for u in users:
        if u["role"] in ("DEPT_ADMIN", "SECTION_ASO"):
            by_dept.setdefault(u["department"], []).append(u)
    special = [u for u in users if u["role"] in ("CCMS_CELL", "DEPUTY_SECRETARY")]
    return render(request, "login.html", by_dept=dict(sorted(by_dept.items())), special=special, next=next)


@app.post("/login")
def login(request: Request, user_id: str = Form(...), next: str = Form("")):
    with get_db().tx() as c:
        u = c.one("SELECT * FROM users WHERE user_id = ?", (user_id.strip().upper(),))
    if not u:
        flash(request, "No officer has the user ID “%s”. Check the ID and try again." % user_id.strip()[:20], "error")
        return RedirectResponse("/login", status_code=303)
    request.session["uid"] = u["user_id"]
    dest = next if next.startswith("/") and not next.startswith("//") else HOME_FOR.get(u["role"], "/dashboard")
    return RedirectResponse(dest, status_code=303)


@app.post("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/")
def home(request: Request):
    user = current_user(request)
    if not user:
        return RedirectResponse("/login", status_code=303)
    return RedirectResponse(HOME_FOR.get(user["role"], "/dashboard"), status_code=303)


# ---------------------------------------------------------------- dashboard

@app.get("/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    require(request)
    with get_db().tx() as c:
        d = analytics.dashboard(c)
    worst = max((s for s in d["stages"] if not s["label"].startswith("  ") and s["median"] is not None),
                key=lambda s: s["median"])
    top_total = max((s["total"] for s in d["stages"] if not s["label"].startswith("  ")), default=1)
    return render(request, "dashboard.html", d=d, worst=worst, top_total=top_total,
                  max_median=max(s["median"] or 0 for s in d["stages"]))


# ---------------------------------------------------------------- worklists

def urgency(r: dict):
    """Overdue counters first, then the nearest upcoming hearing or counter due date."""
    today = config.ist_now().date()
    due, hd = r["ca_due_date"], r["first_hearing_date"]
    upcoming = [d for d in (hd, due) if d and d >= today]
    overdue = due is not None and due < today and r["status"] != wf.CA_FILED
    return (0 if overdue else 1, min(upcoming) if upcoming else date(2100, 1, 1), r["case_no"])


def _sort_urgent(rows):
    return sorted(rows, key=urgency)


@app.get("/nodal", response_class=HTMLResponse)
def nodal(request: Request, dept: str | None = None):
    user = require(request, "DEPT_ADMIN", "CCMS_CELL", "DEPUTY_SECRETARY")
    department = user["department"] if user["role"] == "DEPT_ADMIN" else (dept or "Public")
    with get_db().tx() as c:
        rows = c.all("SELECT * FROM cases WHERE department = ? AND status <> ?", (department, wf.CA_FILED))
        asos = c.all("SELECT * FROM users WHERE role = 'SECTION_ASO' AND department = ? ORDER BY user_id", (department,))
        load = {r["aso_user_id"]: r["n"] for r in c.all(
            "SELECT aso_user_id, COUNT(*) n FROM cases WHERE department = ? AND status IN (?,?) GROUP BY aso_user_id",
            (department, wf.WITH_ASO, wf.IN_VETTING))}
        filed = c.scalar("SELECT COUNT(*) FROM cases WHERE department = ? AND status = ?", (department, wf.CA_FILED))
    returned = _sort_urgent([r for r in rows if r["status"] == wf.RETURNED_BY_SECTION])
    new = _sort_urgent([r for r in rows if r["status"] == wf.WITH_DEPARTMENT])
    with_aso = _sort_urgent([r for r in rows if r["status"] not in (wf.RETURNED_BY_SECTION, wf.WITH_DEPARTMENT)])
    return render(request, "nodal.html", department=department, returned=returned, new=new, with_aso=with_aso,
                  asos=asos, load=load, filed=filed)


@app.get("/aso", response_class=HTMLResponse)
def aso(request: Request, uid: str | None = None):
    user = require(request, "SECTION_ASO", "DEPT_ADMIN", "CCMS_CELL", "DEPUTY_SECRETARY")
    who = user["user_id"] if user["role"] == "SECTION_ASO" else uid
    with get_db().tx() as c:
        me = c.one("SELECT * FROM users WHERE user_id = ?", (who,)) if who else None
        rows = c.all("SELECT * FROM cases WHERE aso_user_id = ? AND status <> ?", (who, wf.CA_FILED)) if who else []
        done = c.scalar("SELECT COUNT(*) FROM cases WHERE aso_user_id = ? AND status = ?", (who, wf.CA_FILED)) if who else 0
    rows = _sort_urgent(rows)
    return render(request, "aso.html", me=me, unopened=[r for r in rows if r["status"] == wf.WITH_ASO and not r["aso_first_viewed_at"]],
                  drafting=[r for r in rows if r["status"] == wf.WITH_ASO and r["aso_first_viewed_at"]],
                  later=[r for r in rows if r["status"] not in (wf.WITH_ASO,)], done=done)


@app.get("/cell", response_class=HTMLResponse)
def cell(request: Request):
    require(request, "CCMS_CELL", "DEPUTY_SECRETARY")
    with get_db().tx() as c:
        undecided = _sort_urgent(c.all("SELECT * FROM cases WHERE status = ?", (wf.NOT_DECIDED,)))
        runs = c.all("SELECT * FROM fetch_runs ORDER BY id DESC LIMIT 15")
        cursors = c.all("SELECT * FROM fetch_state WHERE k IN (?, ?)", ("cursor:marked", "cursor:updated"))
        notes = c.all("SELECT n.*, c2.case_no FROM notifications n LEFT JOIN cases c2 ON c2.id = n.case_id "
                      "ORDER BY n.id DESC LIMIT 200")
        merged = c.scalar("SELECT COUNT(*) FROM case_events WHERE kind = 'DUPLICATE_MERGED'")
    suggestions = {r["id"]: ai_client.suggest(r["respondents"]) for r in undecided[:50]}
    return render(request, "cell.html", undecided=undecided, suggestions=suggestions, runs=runs, cursors=cursors,
                  notes=notes, merged=merged, sched=scheduler.state, ai=ai_client.health())


@app.post("/cell/fetch")
def cell_fetch(request: Request, mode: str = Form("SCHEDULED")):
    require(request, "CCMS_CELL")
    try:
        res = scheduler.tick(None if mode == "SCHEDULED" else mode)
        flash(request, "Fetch run %s: %s. %s new, %s updated, %s unchanged. %s hearing alerts sent." % (
            res["run_id"], res["status"], res["inserted"], res["updated"], res["unchanged"], res.get("alerts", 0)),
              "ok" if res["status"] == "OK" else "error")
    except Exception as e:
        flash(request, "Fetch failed: %s" % e, "error")
    return RedirectResponse("/cell", status_code=303)


# ---------------------------------------------------------------- cases

@app.get("/cases", response_class=HTMLResponse)
def cases(request: Request, q: str = "", status: str = ""):
    require(request)
    rows = []
    with get_db().tx() as c:
        if q.strip():
            like = "%" + q.strip().lower() + "%"
            rows = c.all("SELECT * FROM cases WHERE LOWER(case_no) LIKE ? OR LOWER(sr_no) LIKE ? OR LOWER(cnr) LIKE ?"
                         " OR LOWER(petitioner_name) LIKE ? ORDER BY case_no LIMIT 100", (like, like, like, like))
        elif status in wf.STATUS_ORDER:
            rows = c.all("SELECT * FROM cases WHERE status = ? ORDER BY first_hearing_date LIMIT 200", (status,))
    if len(rows) == 1 and q:
        return RedirectResponse("/cases/%d" % rows[0]["id"], status_code=303)
    return render(request, "cases.html", rows=rows, q=q, status=status)


@app.get("/case")
def case_by_number(request: Request, no: str):
    require(request)
    with get_db().tx() as c:
        row = c.one("SELECT id FROM cases WHERE case_no = ? OR sr_no = ?", (no, no))
    if not row:
        raise HTTPException(404, "No case %s" % no)
    return RedirectResponse("/cases/%d" % row["id"], status_code=303)


def _case_page(request: Request, case_id: int, answer: dict | None = None, question: str = ""):
    user = require(request)
    db = get_db()
    with db.tx() as c:
        case = c.one("SELECT * FROM cases WHERE id = ?", (case_id,))
        if not case:
            raise HTTPException(404, "No such case")
        if user["role"] == "SECTION_ASO":
            wf.mark_viewed(c, case_id, user)
            case = wf.get_case(c, case_id)
        items = history.timeline(c, case)
        asos = c.all("SELECT * FROM users WHERE role = 'SECTION_ASO' AND department = ? ORDER BY user_id", (case["department"],))
        aso = c.one("SELECT * FROM users WHERE user_id = ?", (case["aso_user_id"],)) if case["aso_user_id"] else None
        nodal_u = wf.nodal_officer(c, case["department"])
        same_cnr = c.all("SELECT id, case_no, case_type, status FROM cases WHERE cnr = ? AND id <> ?", (case["cnr"], case_id))
    can = {
        "route": user["role"] == "CCMS_CELL" and case["status"] == wf.NOT_DECIDED,
        "assign": user["role"] == "DEPT_ADMIN" and user["department"] == case["department"]
                  and case["status"] in (wf.WITH_DEPARTMENT, wf.RETURNED_BY_SECTION, wf.WITH_ASO),
        "not_ours": user["role"] == "DEPT_ADMIN" and user["department"] == case["department"]
                    and case["status"] in (wf.WITH_DEPARTMENT, wf.RETURNED_BY_SECTION),
        "aso": user["role"] == "SECTION_ASO" and user["user_id"] == case["aso_user_id"],
        "due": (user["role"] in ("DEPT_ADMIN", "SECTION_ASO") and user["department"] == case["department"]) and case["status"] != wf.CA_FILED,
    }
    steps = [a for a, (allowed, *_r) in wf.STEP_ACTIONS.items() if case["status"] in allowed] if can["aso"] else []
    suggestion = ai_client.suggest(case["respondents"]) if can["route"] else None
    return render(request, "case.html", case=case, items=items, asos=asos, aso=aso, nodal=nodal_u, can=can, steps=steps,
                  suggestion=suggestion, answer=answer, question=question, same_cnr=same_cnr,
                  step_labels={k: v[4] for k, v in wf.STEP_ACTIONS.items()})


@app.get("/cases/{case_id}", response_class=HTMLResponse)
def case_page(request: Request, case_id: int):
    return _case_page(request, case_id)


def _act(request: Request, case_id: int, fn, ok: str):
    try:
        with get_db().tx() as c:
            fn(c)
        flash(request, ok)
    except wf.Conflict as e:
        flash(request, str(e), "error")
    return RedirectResponse("/cases/%d" % case_id, status_code=303)


@app.post("/cases/{case_id}/route")
def do_route(request: Request, case_id: int, department: str = Form(...), reason: str = Form("")):
    user = require(request, "CCMS_CELL")
    if department not in DEPARTMENTS:
        raise HTTPException(400, "Unknown department")
    return _act(request, case_id, lambda c: wf.route_case(c, case_id, department, user["user_id"], reason),
                "Routed to %s. The nodal officer has been sent a WhatsApp message." % department)


def _own_dept(request: Request, case_id: int, role: str) -> dict:
    user = require(request, role)
    with get_db().tx() as c:
        case = c.one("SELECT * FROM cases WHERE id = ?", (case_id,))
    if not case or case["department"] != user["department"]:
        raise HTTPException(403, "This case is not with your department")
    if role == "SECTION_ASO" and case["aso_user_id"] != user["user_id"]:
        raise HTTPException(403, "This case is not assigned to you")
    return user


@app.post("/cases/{case_id}/assign")
def do_assign(request: Request, case_id: int, aso_user_id: str = Form(...)):
    user = _own_dept(request, case_id, "DEPT_ADMIN")
    return _act(request, case_id, lambda c: wf.assign_aso(c, case_id, aso_user_id, user["user_id"]),
                "Assigned to %s. They have been sent a WhatsApp message." % aso_user_id)


@app.post("/cases/{case_id}/not-ours")
def do_not_ours(request: Request, case_id: int, reason: str = Form(...)):
    user = _own_dept(request, case_id, "DEPT_ADMIN")
    return _act(request, case_id, lambda c: wf.not_our_department(c, case_id, user["user_id"], reason),
                "Returned to the CCMS cell for re-routing.")


@app.post("/cases/{case_id}/reject")
def do_reject(request: Request, case_id: int, reason: str = Form(...)):
    user = _own_dept(request, case_id, "SECTION_ASO")
    return _act(request, case_id, lambda c: wf.reject_by_section(c, case_id, user["user_id"], reason),
                "Returned to your nodal officer, who has been told by WhatsApp.")


@app.post("/cases/{case_id}/step")
def do_step(request: Request, case_id: int, action: str = Form(...), note: str = Form("")):
    user = _own_dept(request, case_id, "SECTION_ASO")
    if action not in wf.STEP_ACTIONS:
        raise HTTPException(400, "Unknown step")
    return _act(request, case_id, lambda c: wf.step(c, case_id, action, user["user_id"], note.strip()),
                wf.STEP_ACTIONS[action][4] + ".")


@app.post("/cases/{case_id}/due-date")
def do_due(request: Request, case_id: int, due: str = Form(...)):
    user = require(request, "DEPT_ADMIN", "SECTION_ASO")
    _own_dept(request, case_id, user["role"])
    try:
        d = date.fromisoformat(due)
    except ValueError:
        flash(request, "Enter the date as YYYY-MM-DD", "error")
        return RedirectResponse("/cases/%d" % case_id, status_code=303)
    return _act(request, case_id, lambda c: wf.set_ca_due_date(c, case_id, d, user["user_id"]), "Counter due date saved.")


@app.post("/cases/{case_id}/note")
def do_note(request: Request, case_id: int, body: str = Form(...)):
    user = require(request)
    body = body.strip()[:2000]
    if not body:
        return RedirectResponse("/cases/%d" % case_id, status_code=303)
    return _act(request, case_id, lambda c: wf.add_note(c, case_id, "%s (%s)" % (user["user_id"], user["designation"]), body),
                "Note added to the case history.")


@app.post("/cases/{case_id}/ask", response_class=HTMLResponse)
def do_ask(request: Request, case_id: int, question: str = Form(...)):
    require(request)
    with get_db().tx() as c:
        case = wf.get_case(c, case_id)
        docs = history.assistant_documents(c, case)
    answer = ai_client.ask(case, question.strip()[:500], docs)
    return _case_page(request, case_id, answer=answer, question=question)


# ---------------------------------------------------------------- e-filings (pre-registry routing)

@functools.lru_cache(maxsize=1)
def _efilings() -> list[dict]:
    path = os.path.join(config.PACK, "data", "ai", "efilings_unlabelled.csv")
    with open(path, encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


_efiling_cache: list | None = None


def _efiling_predictions():
    """The pack's e-filings never change, so route them once and keep the answer."""
    global _efiling_cache
    if _efiling_cache is None:
        _efiling_cache = ai_client.route_batch(_efilings())
    return _efiling_cache


_evaluation_cache: dict | None = None


def _efiling_evaluation():
    global _evaluation_cache
    if _evaluation_cache is None:
        _evaluation_cache = ai_client.evaluation()
    return _evaluation_cache


@app.get("/efilings", response_class=HTMLResponse)
def efilings(request: Request, dept: str = "", show: str = "state"):
    user = require(request)
    rows = _efilings()
    preds = _efiling_predictions()
    service = "ai"
    if preds is None:
        service = "rules"
        preds = []
        for r in rows:
            s = ai_client.suggest(r["respondents"], r["prayer"])
            preds.append(s)
    items = [dict(f, p=p) for f, p in zip(rows, preds)]
    if user["role"] == "DEPT_ADMIN" and not dept:
        dept = user["department"]
    counts = {"state": sum(1 for i in items if i["p"]["is_state_respondent"]), "all": len(items),
              "review": sum(1 for i in items if i["p"].get("needs_review"))}
    if show == "state":
        items = [i for i in items if i["p"]["is_state_respondent"]]
    elif show == "review":
        items = [i for i in items if i["p"].get("needs_review")]
    if dept:
        items = [i for i in items if i["p"].get("department") == dept]
    items.sort(key=lambda i: (i["p"].get("confidence") or 0))
    return render(request, "efilings.html", items=items, dept=dept, show=show, counts=counts, service=service,
                  evaluation=_efiling_evaluation())


# ---------------------------------------------------------------- JSON API

@app.get("/api/llm-models")
def api_llm_models():
    """Which models the assistant's provider offers (for choosing LLM_MODEL); no secrets."""
    try:
        return ai_client._get("/llm/models")
    except Exception as e:
        return {"error": str(e)}


@app.get("/api/notifications")
def api_notifications(request: Request):
    """The signed-in officer's own WhatsApp notifications, newest first, for the header bell (read-only)."""
    user = require(request)
    with get_db().tx() as c:
        rows = c.all("SELECT n.id, n.case_id, n.template, n.body, n.created_at, r.read_at FROM notifications n "
                     "LEFT JOIN notification_reads r ON r.notification_id = n.id AND r.user_id = ? "
                     "WHERE n.user_id = ? ORDER BY n.created_at DESC, n.id DESC LIMIT 30", (user["user_id"], user["user_id"]))
    labels = {"CCMS_HEARING_ALERT": ("Hearing alert", "high"), "CCMS_FETCH_FAILED": ("Fetch failed", "high"),
              "CCMS_UNROUTED": ("Needs routing", "high"), "CCMS_ASSIGNED": ("Assigned to you", "normal"),
              "CCMS_NEW_CASE": ("New case", "normal"), "CCMS_RETURNED": ("Returned by section", "high")}
    out = []
    for r in rows:
        label, prio = labels.get(r["template"], (r["template"].replace("CCMS_", "").replace("_", " ").capitalize(), "normal"))
        at = r["created_at"]
        out.append({"id": r["id"], "case_id": r["case_id"], "category": label, "priority": prio, "body": r["body"], "read": r["read_at"] is not None,
                    "at": at.isoformat(sep=" ", timespec="minutes") if hasattr(at, "isoformat") else str(at)[:16]})
    return {"items": out}


@app.post("/api/notifications/read")
async def api_notifications_read(request: Request):
    """Mark the signed-in officer's own notifications as read (only theirs: other officers' ids are ignored)."""
    user = require(request)
    data = await request.json()
    with get_db().tx() as c:
        if data.get("all"):
            ids = [r["id"] for r in c.all("SELECT id FROM notifications WHERE user_id = ?", (user["user_id"],))]
        else:
            wanted = [int(i) for i in (data.get("ids") or [])][:200]
            ids = [r["id"] for r in c.all("SELECT id FROM notifications WHERE user_id = ?", (user["user_id"],)) if r["id"] in set(wanted)]
        done = {r["notification_id"] for r in c.all("SELECT notification_id FROM notification_reads WHERE user_id = ?", (user["user_id"],))}
        now = config.ist_now()
        for i in ids:
            if i not in done:
                c.execute("INSERT INTO notification_reads (user_id, notification_id, read_at) VALUES (?, ?, ?)", (user["user_id"], i, now))
    return {"marked": len(ids)}


@app.get("/api/health")
def api_health():
    with get_db().tx() as c:
        n = c.scalar("SELECT COUNT(*) FROM cases")
        last = c.one("SELECT id, run_at, status FROM fetch_runs ORDER BY id DESC LIMIT 1")
    return {"status": "ok", "cases": n, "last_fetch": last, "ai_service": ai_client.health() is not None,
            "clock": config.ist_now().isoformat(sep=" ")}


@app.get("/api/case")
def api_case(request: Request, no: str):
    require(request)
    with get_db().tx() as c:
        case = c.one("SELECT * FROM cases WHERE case_no = ? OR sr_no = ?", (no, no))
        if not case:
            raise HTTPException(404, "No case %s" % no)
        items = history.timeline(c, case)
    return {"case": case, "timeline": items}


@app.post("/api/fetch")
def api_fetch(request: Request):
    require(request, "CCMS_CELL")
    return scheduler.tick()
