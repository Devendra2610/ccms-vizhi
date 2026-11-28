# CCMS: Court Case Monitoring System (rebuild)

Every High Court case filed against the Tamil Nadu Government should reach the right officer
in time to reply. This repository finds out why that wasn't happening and replaces the parts that
broke: the fetch job, the router, the duplicate records, the silent hand-offs. Everything is
measured against the data pack.

- **Live app:** https://ccms-tpcw.onrender.com/ (Render free tier: the first request after a quiet spell can take about a minute to wake it). Sign in as **U0002 (Deputy Secretary)** for the dashboard,
  **U1133** (Public Dept. nodal officer), **U1134** (ASO) or **U0001** (CCMS cell).
- All data is the synthetic case-study pack in [`pack/`](pack/). WhatsApp delivery is simulated: messages are stored and logged, never sent.

---

## What was actually wrong (from the data)

| # | Finding | Evidence |
|---|---|---|
| 1 | **The fetch job saved its cursor before calling the middleware.** Each failed run threw its 2-hour window away. | Replaying `ccms_fetch.log` (3,929 runs, 151 failed) against the High Court data: **482 cases** were in a failed window. |
| 2 | **It only looked forward, selecting by the Registry's "marked" time.** A record reaches the middleware up to 90 min after it is marked (the clerk leaves the file open), so it lands behind a window that already ran. | **155 cases**, including **WP/47321/2026** (marked 15:52, stored 16:07, after the 16:00 run). Together with #1, that is 637 cases the job never fetched; 617 came in only through the CCMS cell's manual sync and 19 never arrived at all. |
| 3 | **No identity rule.** A re-delivered record became a second case, and the "full sync" re-added cases whose number had changed from `SR/…` to `WP/…`. | 6,528 CCMS rows for 6,179 proceedings; **259 cases were held by two ASOs at once** (T-102). |
| 4 | **The router only read `Secretary to Government, X Department,`.** `Dept.`, `&`, `Department of X`, typos (`Pbulic`) and every field office (Collector, Tahsildar, Municipality, SP…) fell to "Not Decided". | The old rule fails on 1,189 of the 6,198 High Court records. In CCMS that left 1,191 rows (1,186 proceedings once duplicates are merged) for the cell: it hand-routed 1,129 in a median of **12.8 days**, and 57 were still "Not Decided" at migration. Mr. Senthil's R-1 is `Public (Services.B) Dept.` |
| 5 | **Hearing dates parsed `mm/dd/yyyy` first**, although the High Court publishes `dd/mm/yyyy`. | **1,060** wrong first-hearing dates (T-104: 03/12 stored as 12 March). |
| 6 | **Petitioner names cut at 30 bytes**, which is 10 Tamil characters. | **1,523** names (T-103). |
| 7 | **Nobody is told anything.** | All **10,756** WhatsApp messages CCMS ever sent were login OTPs. ASOs log in every 3 days (median), so a new case waits **3.8 days** before its ASO opens it. |
| 8 | **Returned cases go into a menu nobody checks.** | Rejected → reassigned: median **13.3 days** (T-106). |
| 9 | **CNR is not a case key.** A WP and the WMPs filed inside it share one CNR; only the Registry's SR number is unique and stable. | 6,198 records, 4,997 CNRs, 6,198 SR numbers. |

**Where the days go** (median, computed on the dashboard): Registry marking 7.3 days (8.8 at the
Madurai Bench), ASO drafting + Under Secretary's paper review 13.9 days, Law Department + Secretary 9.1 days.
2,318 of 5,884 cases reached their ASO only after the first hearing, and 2,675 of 4,222 counters were filed after the court's due date.

**Mr. Senthil's case took six wrong turns** (late store, failed run, manual sync 8 days later, `Dept.`
not routed, no message, 7-day Registry marking). This system catches five of them. The sixth, the Registry's
marking backlog, is outside CCMS; the e-filing router (task 3) is the answer to it.

---

## What's built, by task

| Task | Where | Notes |
|---|---|---|
| 1. Reliable ingestion | [`ccms/ingest.py`](ccms/ingest.py) | Cursor moves **in the same transaction** as the data. Every run re-reads 6 h, and also asks for everything **updated** (catches late stores and renumbering). A daily 7-day reconcile. 3 retries with backoff. One row per proceeding, **upsert on SR number**; older re-deliveries are ignored. Every run is recorded; a failure alerts the CCMS cell. The scheduler runs inside the app on the 2-hour grid of the clock (10:00, 12:00, …), so the dashboard shows new runs as the demo clock moves. Works against the live mock (`HttpMiddleware`) or the CSV snapshot (`CsvSnapshot`). |
| 2. Route and track | [`ccms/routing.py`](ccms/routing.py), [`ccms/workflow.py`](ccms/workflow.py), screens | Department = **first State respondent** (not always R-1). Routes all 6,198 cases (5,012 automatically on arrival, the 57 left "Not Decided" on migration) and agrees with every one of the CCMS cell's 1,191 hand-routing decisions (1,129 proceedings). Status machine received → with department → with ASO → (vetting, approval) → counter filed, with conditional updates so two officers can't both act, and a full audit trail. Screens: **nodal officer** (returned cases first, assign in one click), **ASO** (unopened first, sorted by hearing/due date), **CCMS cell** (routing queue with suggestions, fetch health, outbox), **case page**. |
| 3. E-filing router | [`ai_service/`](ai_service/) (`POST /route`) | Rules + TF-IDF/logistic-regression model trained on the 2,000 labelled filings. The State decision is an **OR** of the two, with a low model threshold: recall first. 5-fold CV: **State recall 100%, precision 100%, department 100%**. Least sure on the unlabelled set: filings where the State appears only after Union of India, or only as a field office whose department must be inferred. The `/efilings` page lists them, least sure first. |
| 4. Case assistant | [`ai_service/assistant.py`](ai_service/assistant.py) (`POST /assistant/ask`) | A small per-case vector store (TF-IDF word + char n-gram embeddings, cosine search) over the case's facts, computed delays, every event, tickets, notes and WhatsApp messages. An LLM behind any OpenAI-compatible endpoint answers (the live app uses the **Gemini API**: `LLM_MODEL` lists `gemini-flash-lite-latest` first and two larger models as backups, tried in turn when one is busy; Ollama or hosted Llama work the same way) from the retrieved records only, citing them. With no LLM configured it returns the cited records instead of guessing. |
| 5. Dashboard | `/dashboard` | Where cases are; **WP/47321/2026 by name** with its wrong turns; days lost per step (median, P90, case-days) from the data; forensics of the old fetch job; departments; this week's at-risk cases. Server-rendered tables (charts are tables with bars), keyboard and screen-reader friendly, responsive, light/dark. |
| 6. Tests | [`tests/`](tests/) | 63 tests, many on the **real pack data**: Senthil's night replayed (old job loses it, new one has it by 20:00); a month of 2-hourly runs with 15% failures and 5% re-sends (nothing lost or duplicated); the pack's own mock over HTTP with 503s and hangs; full migration; router vs. all CCMS-cell decisions and all labelled e-filings. `FULL_REPLAY=1` replays the whole year (4,257 runs: 6,198/6,198, no duplicates). CI runs on SQLite and PostgreSQL. |
| 7. My call | `workflow.notify`, `workflow.hearing_radar` | **WhatsApp alerts + hearing radar**, below. |

### 7. My call: tell people, and escalate before the hearing

CCMS already has every officer's WhatsApp number (it sends their OTPs), and it has never sent them a
case. This build sends a message to the nodal officer when a case arrives, to the ASO on assignment, to
the nodal officer when a section returns a case, and to the CCMS cell when a fetch fails or a case can't
be routed. Once a day, any case whose hearing or counter is due within 3 days while nobody is working on
it is escalated, at most one message per person per case per day.

**Why this over everything else:** the data says the biggest *fixable* delay inside CCMS is waiting for
someone to look. That is 3.8 days for the ASO to open a case, 13 days for a returned case, and 12.8 days
in "Not Decided". 2,318 cases reached the ASO after the hearing, and Mr. Senthil said it outright: *"I
don't want a dashboard. I want to be told."* It is small (two functions and a template set), and it acts
on every case, where most other options would only report on them.

---

## Architecture

```
High Court middleware ──HTTP──▶ fetch job (every 2 h, + daily reconcile)        ┌──────────────┐
   (pack mock :8025)            look-back + updated-since, upsert on SR no.  ──▶ │ PostgreSQL   │
                                                                                 │ cases        │
CCMS web app (FastAPI + Jinja, :PORT) ◀─────────────────────────────────────────▶│ case_events  │
  dashboard · nodal · ASO · cell · case page                                    │ case_notes   │
        │  REST                                                                  │ fetch_runs   │
        ▼                                                                        │ notifications│
AI service (FastAPI, :8100)                                                      └──────────────┘
  POST /route           e-filing → department (rules + model)
  POST /assistant/ask   vector store + LLM (Gemini API in the live app)
```

**Stack.** Python 3.12, FastAPI, server-rendered Jinja, PostgreSQL (SQLite for local runs and tests,
same SQL), scikit-learn. The brief prefers PHP + PostgreSQL + Python-for-AI. I built everything in
Python: it's the stack I'm fastest and most reliable in, and it lets the router run unchanged in the
fetch job, the app and the AI service. The database is PostgreSQL as asked.

## Run it locally

```bash
pip install -r requirements-dev.txt
CCMS_NOW="2026-11-24 09:00" python scripts/bootstrap.py      # schema, migrate old CCMS, backfill, train router
(cd pack/code && python mock_hc_middleware.py) &              # High Court mock on :8025
uvicorn ai_service.app:app --port 8100 &                      # AI service
CCMS_NOW="2026-11-24 09:00" uvicorn ccms.web.app:app --port 8000
python -m ccms.ingest --now "2026-11-12 20:00"                # one fetch run at any time (or --source csv)
pytest -q                                                     # tests (FULL_REPLAY=1 for the whole-year replay)
```

`CCMS_NOW` runs the app as of the snapshot (24 Nov 2026, 09:00 IST), so "hearing tomorrow" means what it
meant to Mr. Senthil. For the assistant's LLM, set `LLM_BASE_URL` (Gemini: `https://generativelanguage.googleapis.com/v1beta/openai`; Ollama:
`http://localhost:11434/v1`), `LLM_MODEL` and, if needed, `LLM_API_KEY`.

**Deploy:** `render.yaml` (Docker web service + PostgreSQL). The container runs the mock, the AI service and the app; see `start.sh`.

## Left out, and why

- **WhatsApp OTP sign-in.** The demo uses an officer picker. Real OTP login already exists in CCMS and isn't the problem.
- **Real WhatsApp delivery.** Messages go to an outbox and a log in the gateway's format. Wiring the actual gateway is a config change, and I must not message real numbers.
- **Digitising the paper steps** (Under Secretary's green-ink review, Law Department review). They're the longest delays, but changing how people work is a separate project. The ASO records the hand-offs, so they become measurable. T-108's wide-margin print is a cheap next step.
- **Registry marking delay** (7–9 days). Outside CCMS. The e-filing router shows departments their likely cases before marking.
- **Role-specific screens for law officer and Secretary.** The ASO records those steps for now.
