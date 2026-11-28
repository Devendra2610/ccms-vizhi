from datetime import date, datetime

import pytest

from ccms import analytics, history
from ccms import workflow as wf
from ccms.ingest import CsvSnapshot, run_fetch, upsert_record
from ccms.legacy_import import import_all

SNAPSHOT = datetime(2026, 11, 24, 9, 0)


@pytest.fixture
def migrated(db):
    stats = import_all(db, now=SNAPSHOT)
    run_fetch(db, CsvSnapshot(), now=SNAPSHOT, mode="BACKFILL", announce=False)
    return db, stats


def one(db, case_no):
    with db.tx() as c:
        rows = c.all("SELECT * FROM cases WHERE case_no = ?", (case_no,))
    assert len(rows) == 1, rows
    return rows[0]


# ---------------------------------------------------------------- migration of the real old CCMS

def test_real_data_migration_one_row_per_proceeding(migrated):
    db, stats = migrated
    assert stats["legacy_rows"] == 6528 and stats["proceedings"] == 6179
    assert stats["duplicates_merged"] == 349 and stats["double_aso"] == 259
    with db.tx() as c:
        assert c.scalar("SELECT COUNT(*) FROM cases") == 6198            # + the 19 never fetched
        assert c.scalar("SELECT COUNT(DISTINCT sr_no) FROM cases") == 6198
        assert c.scalar("SELECT COUNT(*) FROM cases WHERE status = 'NOT_DECIDED'") == 0


def test_real_data_tickets_are_resolved(migrated):
    db, _ = migrated
    # T-101 Mr. Senthil's case: in CCMS, routed to Public
    senthil = one(db, "WP/47321/2026")
    assert senthil["department"] == "Public" and senthil["status"] == "WITH_DEPARTMENT"
    # T-102 the same contempt petition with two ASOs: now one case, one ASO
    cont = one(db, "CONT P/1864/2026")
    assert cont["aso_user_id"] in ("U1145", "U1152")
    # T-103 petitioner name no longer cut off
    assert one(db, "WP/35839/2026")["petitioner_name"] != "நா. ராஜேஸ்வ"
    # T-104 first hearing read day-first
    assert one(db, "WP/31885/2026")["first_hearing_date"] == date(2026, 12, 2)
    # T-105 a Municipality case is with Municipal Administration
    assert one(db, "WP/41118/2026")["department"] == "Municipal Administration and Water Supply"
    # T-106 the case HRM rejected is waiting for its nodal officer, not lost in a menu
    assert one(db, "WP/30456/2026")["status"] in ("RETURNED_BY_SECTION", "WITH_ASO", "IN_VETTING", "VETTED", "SECRETARY_APPROVED", "CA_FILED")


def test_real_data_dashboard_numbers_are_computed(migrated):
    db, _ = migrated
    with db.tx() as c:
        d = analytics.dashboard(c, today=SNAPSHOT.date())
    assert d["status"]["total"] == 6198
    assert d["legacy_fetch"]["failed_runs"] == 151
    assert d["legacy_fetch"]["missed"] == 637
    assert "WP/47321/2026" in d["legacy_fetch"]["missed_case_nos"]
    assert d["senthil"]["case"]["case_no"] == "WP/47321/2026"
    stage = {s["key"]: s for s in d["stages"]}
    assert stage["routing:CCMS_CELL"]["median"] > 10 > stage["routing:AUTO"]["median"]


def test_real_data_assistant_documents_explain_the_delay(migrated):
    db, _ = migrated
    case = one(db, "WP/47321/2026")
    with db.tx() as c:
        docs = history.assistant_documents(c, case)
    text = " ".join(d["text"] for d in docs)
    assert "T-101" in text and "manual sync" in text and "16:07" in text


# ---------------------------------------------------------------- workflow

def _new_case(db):
    with db.tx() as c:
        upsert_record(c, {"cnr": "C1", "sr_no": "SR/9/2026", "case_no": "WP/9/2026", "case_type": "WP", "court": "Madras",
                          "petitioner_name": "A", "respondents": "R-1 The Secretary to Government, Public Department, Secretariat",
                          "marked_government_case_at": "2026-11-20 10:00:00", "first_hearing_date": "26/11/2026",
                          "updated_at": "2026-11-20 10:05:00"}, SNAPSHOT, "AUTO_FETCH")
        return c.scalar("SELECT id FROM cases WHERE sr_no = 'SR/9/2026'")


def test_case_moves_received_to_counter_filed(users):
    cid = _new_case(users)
    with users.tx() as c:
        wf.assign_aso(c, cid, "U1134", "U1133")
        wf.mark_viewed(c, cid, {"user_id": "U1134"})
        for step in ("send_for_vetting", "lo_return", "send_for_vetting", "vetted", "secretary_approved", "ca_filed"):
            wf.step(c, cid, step, "U1134")
        case = wf.get_case(c, cid)
        kinds = [e["kind"] for e in c.all("SELECT kind FROM case_events WHERE case_id = ? ORDER BY id", (cid,))]
    assert case["status"] == wf.CA_FILED and case["aso_first_viewed_at"] and case["lo_returned_at"]
    assert kinds[:3] == ["RECEIVED", "ROUTED", "ASSIGNED"] and kinds[-1] == "CA_FILED"


def test_a_case_cannot_be_with_two_asos(users):
    cid = _new_case(users)
    with users.tx() as c:
        wf.assign_aso(c, cid, "U1134", "U1133")
        wf.assign_aso(c, cid, "U1135", "U1133")   # reassignment replaces, never duplicates
        assert wf.get_case(c, cid)["aso_user_id"] == "U1135"
        with pytest.raises(wf.Conflict):
            wf.assign_aso(c, cid, "U1200", "U1133")  # ASO of another department


def test_out_of_order_step_is_refused(users):
    cid = _new_case(users)
    with users.tx() as c:
        with pytest.raises(wf.Conflict):
            wf.step(c, cid, "ca_filed", "U1134")


def test_section_rejection_comes_back_to_the_nodal_officer_with_a_message(users):
    cid = _new_case(users)
    with users.tx() as c:
        wf.assign_aso(c, cid, "U1134", "U1133")
        wf.reject_by_section(c, cid, "U1134", "Pension matter, belongs to Finance")
        assert wf.get_case(c, cid)["status"] == wf.RETURNED_BY_SECTION
        msg = c.one("SELECT * FROM notifications WHERE template = 'CCMS_RETURNED'")
        assert msg["user_id"] == "U1133"
        wf.assign_aso(c, cid, "U1135", "U1133")
        assert wf.get_case(c, cid)["reassigned_at"] is not None


def test_hearing_radar_escalates_once_per_day(users):
    cid = _new_case(users)  # hearing 26 Nov, no ASO yet
    with users.tx() as c:
        assert wf.hearing_radar(c, date(2026, 11, 24)) == 1
        assert wf.hearing_radar(c, date(2026, 11, 24)) == 0
        assert wf.hearing_radar(c, date(2026, 11, 25)) == 1
        assert wf.hearing_radar(c, date(2026, 11, 10)) == 0  # too early to bother anyone
