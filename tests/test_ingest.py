import importlib.util
import os
import threading
from datetime import datetime, timedelta
from http.server import ThreadingHTTPServer

import pytest

from ccms import config
from ccms.ingest import CsvSnapshot, FetchError, HttpMiddleware, replay, run_fetch, upsert_record


def rec(sr="SR/1/2026", case_no="WP/1/2026", name="நா. ராஜேஸ்வரி", hearing="02/12/2026",
        respondents="R-1 The Secretary to Government, Public Department, Secretariat, Chennai",
        marked="2026-11-12 15:52:10", updated="2026-11-12 16:07:11"):
    return {"cnr": "HCMA0001", "sr_no": sr, "case_no": case_no, "case_type": "WP", "court": "Madras",
            "petitioner_name": name, "respondents": respondents, "marked_government_case_at": marked,
            "first_hearing_date": hearing, "updated_at": updated}


class Scripted:
    """A source whose calls fail or return what the test says, in order."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def cases(self, since, until, by="marked"):
        self.calls.append((since, until, by))
        r = self.responses.pop(0) if self.responses else []
        if isinstance(r, Exception):
            raise r
        return r


def cases(db):
    with db.tx() as c:
        return c.all("SELECT * FROM cases ORDER BY id")


def cursor(db, by="marked"):
    with db.tx() as c:
        row = c.one("SELECT v FROM fetch_state WHERE k = ?", ("cursor:" + by,))
    return row and row["v"]


NOW = datetime(2026, 11, 12, 18, 0)


def test_failed_call_does_not_move_the_cursor_and_next_run_recovers(users, monkeypatch):
    monkeypatch.setattr(config, "FETCH_ATTEMPTS", 2)
    down = FetchError("HTTP 503")
    src = Scripted(down, down, down, down)          # both selectors, both attempts
    res = run_fetch(users, src, now=NOW, sleep=lambda s: None)
    assert res["status"] == "FAILED" and cursor(users) is None
    # the next run covers the whole gap and finds the case
    src2 = Scripted([rec()], [])
    res2 = run_fetch(users, src2, now=NOW + timedelta(hours=2), sleep=lambda s: None)
    assert res2["status"] == "OK" and res2["inserted"] == 1
    assert src2.calls[0][0] <= datetime(2026, 1, 1)  # it asked from the very beginning
    # and the CCMS cell was told about the failure
    with users.tx() as c:
        assert c.scalar("SELECT COUNT(*) FROM notifications WHERE template = 'CCMS_FETCH_FAILED'") == 1


def test_retry_succeeds_within_the_same_run(users):
    src = Scripted(FetchError("timed out"), [rec()], [])
    res = run_fetch(users, src, now=NOW, sleep=lambda s: None)
    assert res["status"] == "OK" and res["inserted"] == 1 and res["errors"] == []


def test_each_run_looks_back_so_late_records_are_caught(users):
    run_fetch(users, Scripted([], []), now=NOW, sleep=lambda s: None)
    src = Scripted([], [])
    run_fetch(users, src, now=NOW + timedelta(hours=2), sleep=lambda s: None)
    since, until, _ = src.calls[0]
    assert until - since >= timedelta(hours=2) + config.FETCH_LOOKBACK


def test_same_record_delivered_twice_is_stored_once(users):
    r = rec()
    run_fetch(users, Scripted([r, dict(r)], [dict(r)]), now=NOW, sleep=lambda s: None)
    run_fetch(users, Scripted([dict(r)], [dict(r)]), now=NOW + timedelta(hours=2), sleep=lambda s: None)
    assert len(cases(users)) == 1


def test_renumbering_from_sr_to_regular_number_updates_the_same_case(users):
    with users.tx() as c:
        upsert_record(c, rec(case_no="SR/1/2026", updated="2026-11-12 16:07:11"), NOW, "AUTO_FETCH")
        assert upsert_record(c, rec(case_no="WP/47321/2026", updated="2026-11-16 11:00:00"), NOW, "AUTO_FETCH") == "updated"
        # a late re-delivery of the old version must not undo it
        assert upsert_record(c, rec(case_no="SR/1/2026", updated="2026-11-12 16:07:11"), NOW, "AUTO_FETCH") == "stale"
    rows = cases(users)
    assert len(rows) == 1 and rows[0]["case_no"] == "WP/47321/2026"


def test_wmp_inside_a_wp_is_its_own_proceeding(users):
    with users.tx() as c:
        upsert_record(c, rec(sr="SR/1/2026", case_no="WP/1/2026"), NOW, "AUTO_FETCH")
        upsert_record(c, rec(sr="SR/2/2026", case_no="WMP/9/2026"), NOW, "AUTO_FETCH")  # same CNR
    assert [r["case_no"] for r in cases(users)] == ["WP/1/2026", "WMP/9/2026"]


def test_dates_are_day_first_and_names_are_kept_whole(users):
    """T-104 (12-02 vs 2 Dec) and T-103 (Tamil names cut at 30 bytes)."""
    with users.tx() as c:
        upsert_record(c, rec(hearing="02/12/2026", name="நா. ராஜேஸ்வரி சுப்பிரமணியம்"), NOW, "AUTO_FETCH")
    row = cases(users)[0]
    assert row["first_hearing_date"].isoformat() == "2026-12-02"
    assert row["petitioner_name"] == "நா. ராஜேஸ்வரி சுப்பிரமணியம்"


def test_new_case_is_routed_and_its_nodal_officer_is_told(users):
    run_fetch(users, Scripted([rec()], []), now=NOW, sleep=lambda s: None)
    row = cases(users)[0]
    assert row["department"] == "Public" and row["status"] == "WITH_DEPARTMENT"
    with users.tx() as c:
        n = c.one("SELECT * FROM notifications WHERE case_id = ?", (row["id"],))
    assert n["user_id"] == "U1133" and n["template"] == "CCMS_NEW_CASE"


def test_unroutable_case_goes_to_the_ccms_cell_and_the_cell_is_told(users):
    run_fetch(users, Scripted([rec(respondents="R-1 The Secretary to Government, Xyzzy Department, Secretariat")], []),
              now=NOW, sleep=lambda s: None)
    row = cases(users)[0]
    assert row["status"] == "NOT_DECIDED"
    with users.tx() as c:
        assert c.one("SELECT user_id FROM notifications WHERE case_id = ?", (row["id"],))["user_id"] == "U0001"


# ---------------------------------------------------------------- against the real data

def test_real_data_senthils_case_is_caught_the_night_the_old_job_lost_it(users):
    """Replay 12 Nov as it happened: the 16:00 run ran before the record was stored (16:07),
    and the 18:00 run failed. The old job lost the case; this one has it by 20:00."""
    snap = CsvSnapshot()
    for t in ("2026-11-12 14:00", "2026-11-12 16:00"):
        run_fetch(users, snap, now=datetime.strptime(t, "%Y-%m-%d %H:%M"), sleep=lambda s: None)
    assert not [r for r in cases(users) if r["case_no"] == "WP/47321/2026"]

    down = FetchError("timed out")
    run_fetch(users, Scripted(*[down] * 6), now=datetime(2026, 11, 12, 18, 0), sleep=lambda s: None)
    run_fetch(users, snap, now=datetime(2026, 11, 12, 20, 0), sleep=lambda s: None)
    got = [r for r in cases(users) if r["case_no"] == "WP/47321/2026"]
    assert len(got) == 1
    assert got[0]["department"] == "Public" and got[0]["received_at"] == datetime(2026, 11, 12, 20, 0)


def test_real_data_a_month_of_runs_with_failures_and_resends_loses_and_duplicates_nothing(users):
    """Every 2 hours through November with 15% of calls failing and 5% of records re-sent."""
    snap = CsvSnapshot(fail_rate=0.15, resend_rate=0.05, seed=42)
    start, end = datetime(2026, 11, 1, 0, 0), datetime(2026, 11, 24, 8, 0)
    run_fetch(users, CsvSnapshot(), now=start, mode="BACKFILL", sleep=lambda s: None, announce=False)
    replay(users, snap, start + timedelta(hours=2), end)
    assert snap.failures > 20
    expected = {r["sr_no"]: r for r in snap.rows if snap.as_of(r, end)}
    rows = cases(users)
    assert len(rows) == len({r["sr_no"] for r in rows}) == len(expected)
    for r in rows:
        assert r["case_no"] == expected[r["sr_no"]]["case_no"]
    # nothing waited more than one run after it reached the middleware
    late = [r for r in rows if r["received_at"] > start and
            r["received_at"] - datetime.strptime(expected[r["sr_no"]]["created_at"], "%Y-%m-%d %H:%M:%S") > timedelta(hours=4)]
    assert len(late) <= snap.failures  # only where consecutive calls failed


@pytest.mark.skipif(os.environ.get("FULL_REPLAY") != "1", reason="set FULL_REPLAY=1 (about 2 minutes)")
def test_real_data_whole_year_replay(users):
    snap = CsvSnapshot(fail_rate=0.10, resend_rate=0.05, seed=7)
    replay(users, snap, datetime(2026, 1, 1, 0, 0), datetime(2026, 11, 24, 8, 0))
    rows = cases(users)
    assert len(rows) == len({r["sr_no"] for r in rows}) == 6198


def test_real_mock_middleware_over_http_with_failures(users, monkeypatch):
    """The pack's own mock server, 503s and hangs included, over real HTTP."""
    path = os.path.join(config.PACK, "code", "mock_hc_middleware.py")
    spec = importlib.util.spec_from_file_location("mock_hc", path)
    mock = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mock)
    mock.FAIL_RATE = 0.3
    real_sleep = mock.time.sleep
    monkeypatch.setattr(mock.time, "sleep", lambda s: real_sleep(min(s, 2.0)))  # the 35 s hang, shortened
    srv = ThreadingHTTPServer(("127.0.0.1", 0), mock.H)
    srv.RequestHandlerClass.log_message = lambda *a: None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(config, "FETCH_ATTEMPTS", 6)
        src = HttpMiddleware("http://127.0.0.1:%d" % srv.server_address[1], timeout=1.0)
        for t in ("2026-11-12 14:00", "2026-11-12 16:00", "2026-11-12 18:00", "2026-11-12 20:00", "2026-11-12 22:00"):
            run_fetch(users, src, now=datetime.strptime(t, "%Y-%m-%d %H:%M"), sleep=lambda s: None, announce=False)
        rows = cases(users)
        assert len(rows) == len({r["sr_no"] for r in rows})
        assert "WP/47321/2026" in {r["case_no"] for r in rows}
    finally:
        srv.shutdown()


def test_scheduler_runs_on_the_two_hour_grid_of_the_clock():
    """Runs land on 10:00, 12:00 ... of the (demo) clock, so a slept laptop or a paused container
    runs at the next boundary instead of drifting by however long it was away."""
    from datetime import datetime, timedelta
    from ccms.scheduler import next_boundary
    every = timedelta(hours=2)
    assert next_boundary(datetime(2026, 11, 24, 9, 0), every) == datetime(2026, 11, 24, 10, 0)
    assert next_boundary(datetime(2026, 11, 24, 10, 0), every) == datetime(2026, 11, 24, 12, 0)
    assert next_boundary(datetime(2026, 11, 24, 23, 30), every) == datetime(2026, 11, 25, 0, 0)
