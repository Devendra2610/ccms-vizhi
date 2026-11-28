import os
import sys

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, ROOT)
os.environ.setdefault("SCHEDULER_ENABLED", "0")

from ccms import config, db as dbmod  # noqa: E402


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A fresh, empty database for each test (PostgreSQL if TEST_DATABASE_URL is set)."""
    monkeypatch.setattr(config, "ROOT", str(tmp_path))  # outbox log goes to the temp dir
    url = os.environ.get("TEST_DATABASE_URL") or "sqlite:///" + str(tmp_path / "test.db")
    d = dbmod.Database(url)
    if d.pg:
        with d.tx() as c:
            for t in ("notifications", "case_notes", "case_events", "fetch_runs", "fetch_state", "cases", "users", "departments"):
                c.execute("DROP TABLE IF EXISTS %s CASCADE" % t)
    d.init_schema()
    dbmod.set_db(d)
    yield d
    d.close()


@pytest.fixture
def users(db):
    with db.tx() as c:
        c.executemany("INSERT INTO users (user_id, role, department, designation, mobile_whatsapp) VALUES (?,?,?,?,?)", [
            ("U0001", "CCMS_CELL", "(all)", "CCMS Cell", "9000000001"),
            ("U1133", "DEPT_ADMIN", "Public", "Nodal Officer, Public", "9015305321"),
            ("U1134", "SECTION_ASO", "Public", "ASO, Public", "9600246169"),
            ("U1135", "SECTION_ASO", "Public", "ASO, Public", "9541676709"),
            ("U1200", "SECTION_ASO", "Finance", "ASO, Finance", "9541676700"),
        ])
    return db
