"""Prepare a fresh deployment. Idempotent: safe to run on every start.

  1. create the schema
  2. if the database is empty: migrate the old CCMS, then backfill from the High Court snapshot
     (brings in the cases the old system never fetched, and notifies their nodal officers)
  3. train the e-filing router if no model file exists
"""
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from ccms import config  # noqa: E402
from ccms.db import get_db  # noqa: E402
from ccms.ingest import CsvSnapshot, run_fetch  # noqa: E402
from ccms.legacy_import import import_all  # noqa: E402


def main():
    db = get_db()
    with db.tx() as c:
        n = c.scalar("SELECT COUNT(*) FROM cases")
    if not n:
        now = config.ist_now()
        print("migrating old CCMS ...", flush=True)
        print(json.dumps(import_all(db, now=now)), flush=True)
        print("backfilling from the High Court snapshot ...", flush=True)
        print(json.dumps(run_fetch(db, CsvSnapshot(), now=now, mode="BACKFILL")), flush=True)
    else:
        print("database already has %d cases; skipping migration" % n, flush=True)
    if "--no-model" not in sys.argv:
        from ai_service import router_model
        if not os.path.exists(router_model.MODEL_PATH):
            print("training e-filing router ...", flush=True)
            router_model.save(router_model.train())
    print("bootstrap done", flush=True)


if __name__ == "__main__":
    main()
