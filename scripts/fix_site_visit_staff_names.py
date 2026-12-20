"""One-time repair: make site-visit staff names consistent.

"maah", "maaH", "@Maah." and "Maah" were stored as typed in the Znuny article,
so one person showed up as several on the Site Visits and staff pages. This
rewrites site_visits.assigned_to with utils.staff_names.normalize_assigned_to
(the same rule new visits are stored with) and rebuilds the daily staff
snapshots of the affected days.

entrypoint.sh runs this with --apply on container start. A successful run sets
MIGRATION_FLAG in app_settings, so later restarts skip it. The database is
backed up first, only when there is something to change.

    python scripts/fix_site_visit_staff_names.py                  # dry-run
    python scripts/fix_site_visit_staff_names.py --apply
    python scripts/fix_site_visit_staff_names.py --apply --force  # run again
"""
import argparse
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import Database  # noqa: E402

MIGRATION_FLAG = "migration_normalize_site_visit_staff_names_v1"


def run(db: Database, apply: bool = False, force: bool = False) -> dict:
    with db._get_connection() as conn:
        done = conn.execute(
            "SELECT 1 FROM app_settings WHERE key = ?", (MIGRATION_FLAG,)).fetchone()
    if done and not force:
        print("Site-visit staff names already normalised; skipping (--force to run again).")
        return {"skipped": True}

    res = db.cleanup_site_visit_assignees(dry_run=True)
    if apply and (res["rows_fixed"] or res["dates_regenerated"]):
        backup = f"{db.db_path}.bak-visitnames-{datetime.now():%Y%m%d%H%M%S}"
        with closing(sqlite3.connect(db.db_path)) as src, closing(sqlite3.connect(backup)) as dst:
            src.backup(dst)
        print(f"Backup: {backup}")
        res = db.cleanup_site_visit_assignees()

    changes = sorted({(d["old"], d["new"]) for d in res["details"]})
    print(f"Site visits {'fixed' if apply else 'to fix'}: {res['rows_fixed']}")
    for old, new in changes:
        print(f"  {ascii(old)} -> {ascii(new)}")
    print(f"Staff snapshot days {'rebuilt' if apply else 'to rebuild'}: {len(res['dates_regenerated'])}")

    if apply:
        with db._get_connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value, description) VALUES (?, ?, ?)",
                (MIGRATION_FLAG, "1", "Normalised the staff names in site_visits.assigned_to"))
    else:
        print("Dry-run only; pass --apply to write.")
    return res


def main():
    ap = argparse.ArgumentParser(description="Normalise site-visit staff names.")
    ap.add_argument("--apply", action="store_true", help="Write the changes (default: dry-run).")
    ap.add_argument("--force", action="store_true", help="Run even if already completed.")
    args = ap.parse_args()
    run(Database(), apply=args.apply, force=args.force)


if __name__ == "__main__":
    main()
