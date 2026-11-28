# CCMS Case Study: data pack

Everything here is synthetic. Names, case numbers and people are made up.
The data is a snapshot taken on **24 Nov 2026 at 09:00 IST**.

Read the case study document first. This file describes what is in the pack.

```
ccms-case-study/
├── data/
│   ├── hc_middleware_cases.csv   what the High Court middleware holds (records marked as government cases)
│   ├── ccms_cases.csv            what CCMS holds, one row per CCMS case record
│   ├── ccms_users.csv            CCMS users: department admins (nodal officers), section ASOs, CCMS cell
│   ├── ccms_logins.csv           every CCMS login, Jan to Nov 2026
│   └── ai/
│       ├── efilings_labelled.csv     2,000 raw e-filings, labelled
│       ├── efilings_unlabelled.csv   500 raw e-filings without labels; we hold the answers
│       └── departments.csv           the 38 departments
├── logs/
│   ├── ccms_fetch.log            output of the 2-hourly fetch job, as the CCMS server wrote it
│   └── whatsapp_gateway.log      every message CCMS sent through its WhatsApp gateway
├── code/
│   ├── ccms_fetch.py             the current fetch job, as left by the previous vendor
│   ├── mock_hc_middleware.py     a local stand-in for the High Court middleware (endpoints in its docstring)
│   └── departments.txt           department master used by the fetch job
├── people/conversations.md       what the people who use CCMS told us
└── tickets/helpdesk_tickets.md   open help-desk tickets
```

## Running the code (Python 3.9+, no extra packages)

```
cd code
python mock_hc_middleware.py                   # terminal 1, serves http://localhost:8025
python ccms_fetch.py --now "2026-03-02 12:00"  # terminal 2, one fetch run at a chosen time (IST)
```

The fetch job writes to `code/ccms.db` (SQLite). `--now` lets you replay runs at any time.
The mock middleware fails some calls on purpose, as the real one does. Set `FAIL_RATE=0` to switch that off.

## Data dictionary

All times in the CSV files are IST.

### hc_middleware_cases.csv (High Court side)
| column | meaning |
|---|---|
| cnr | the High Court's case number record (CNR) |
| sr_no | the number the Registry gave the filing at scrutiny, e.g. `SR/44201/2026` |
| case_no | e.g. `WP/47321/2026`. WP = writ petition, WMP = miscellaneous petition inside a WP, WA = writ appeal, CONT P = contempt, CRP = civil revision |
| case_type | WP, WMP, WA, CONT P or CRP |
| court | Madras (Principal Seat) or Madurai Bench |
| petitioner_name, respondents | as filed. R-1 is the main respondent |
| efiled_at | when the petitioner e-filed |
| registered_sr_at | when the Registry gave the SR number |
| cnr_issued_at | when the filing was confirmed and linked to a CNR |
| marked_government_case_at | the time the Registry recorded for marking it as a government case. The fetch job selects by this column |
| first_hearing_date | as published by the High Court, `dd/mm/yyyy` |
| created_at, updated_at | when the middleware first stored this record, and when it last changed it |

### ccms_cases.csv (CCMS side)
| column | meaning |
|---|---|
| case_id | CCMS internal id |
| cnr, case_no, case_type, court, petitioner_name, respondents | as CCMS stored them |
| received_at, received_via | when the record entered CCMS; `AUTO_FETCH` (2-hourly job) or `MANUAL_SYNC` (full sync run by the CCMS cell) |
| routed_department, routed_by, routed_at | department chosen; `AUTO` by the fetch job, or `CCMS_CELL` by hand. Empty means "Not Decided" |
| admin_actioned_at | when the department's nodal officer approved it and assigned it to a section ASO |
| aso_user_id, aso_assigned_at | the ASO currently holding the case |
| aso_first_viewed_at | first time that ASO opened CCMS after the assignment |
| rejected_by_section_at, reassigned_at | section said "not our subject"; when the admin reassigned it |
| sent_for_vetting_at | ASO uploaded the draft counter affidavit for the law officer |
| lo_returned_at | law officer sent the draft back for corrections (if it happened) |
| vetted_at | law officer approved the draft |
| secretary_approved_at | Secretary approved the final counter |
| ca_filed_at | counter affidavit filed in court |
| first_hearing_date | first hearing date as stored by CCMS |
| ca_due_date | date the court set for filing the counter affidavit (WMPs have none) |

Steps that happen on paper (for example the Under Secretary's review, and the Law Department's
review after vetting) are **not recorded** in CCMS.

### ccms_users.csv / ccms_logins.csv
One row per user and one row per login. `mobile_whatsapp` is the number OTPs are sent to.
