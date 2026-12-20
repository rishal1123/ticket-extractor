"""Site-visit staff names: the normaliser, its write paths, and the startup repair."""
import glob
import os

import pytest

from database import Database, now_maldives
from scripts.fix_site_visit_staff_names import run
from utils.staff_names import normalize_assigned_to


def _visit(db, number, assigned_to, raw=False, **extra):
    fields = {
        "znuny_ticket_id": number, "article_id": 1, "site_type": "Fault",
        "service_provider": "Ooredoo", "scheduled_time": "10:00", "assigned_to": assigned_to,
        "visit_date": "2026-08-15", "article_created_at": now_maldives(), **extra,
    }
    db.upsert_site_visit(**fields)
    with db._get_connection() as conn:
        if raw:  # as stored before names were normalised
            conn.execute("UPDATE site_visits SET assigned_to = ? WHERE znuny_ticket_id = ?",
                         (assigned_to, number))
        return conn.execute("SELECT id FROM site_visits WHERE znuny_ticket_id = ?",
                            (number,)).fetchone()["id"]


def _names(db):
    with db._get_connection() as conn:
        return [r["assigned_to"] for r in conn.execute("SELECT assigned_to FROM site_visits ORDER BY id")]


@pytest.mark.parametrize("raw, expected", [
    ("maah", "Maah"), ("maaH", "Maah"), ("MAAH", "Maah"), ("@maah.", "Maah"),
    ("*maah*!", "Maah"), ("ma\u200bah\u00a0", "Maah"), ("(maah)", "Maah"),
    ("maah, Maah", "Maah"),
    ("@aslan  @ayan", "Aslan, Ayan"), ("aslan/ayan & raidh", "Aslan, Ayan, Raidh"),
    ("aslan and ayan", "Aslan, Ayan"), ("[1] raidh [2] ayan", "Raidh, Ayan"),
    ("ahmed.ali", "Ahmed Ali"), ("sandy", "Sandy"),
    ("N/A", ""), ("-", ""), ("", ""), (None, ""),
])
def test_normalize(raw, expected):
    assert normalize_assigned_to(raw) == expected
    assert normalize_assigned_to(expected) == expected


def test_keeps_thaana_vowel_signs():
    name = "\u0789\u07a7\u0780\u07ab"
    assert normalize_assigned_to(name) == name


def test_sync_edit_and_filter_use_one_spelling(client, isolated_db_path):
    db = Database(isolated_db_path)
    _visit(db, "Z1", "maaH")
    visit_id = _visit(db, "Z2", "ayan")
    client.put(f"/api/field-visits/{visit_id}", json={"assigned_to": "@maah"})

    assert _names(db) == ["Maah", "Maah"]
    assert client.get("/api/field-visits/assigned-staff").json()["staff"] == ["Maah"]
    assert client.get("/api/field-visits?assigned_to=MAAH").json()["total"] == 2


def test_visits_count_on_the_znuny_creators_row(isolated_db_path):
    db = Database(isolated_db_path)
    _visit(db, "Z1", "ahmed ali")
    with db._get_connection() as conn:
        conn.execute("INSERT INTO znuny_tickets (znuny_ticket_id, created_by, created_at) "
                     "VALUES ('Z9', 'Ahmed ALI', '2026-08-15 09:00:00')")

    row, = db.get_all_staff_names_with_counts()
    assert (row["name"], row["znuny_tickets"], row["site_visits"]) == ("Ahmed ALI", 1, 1)
    db.generate_staff_daily_snapshot("2026-08-15")
    with db._get_connection() as conn:
        snap = [tuple(r) for r in conn.execute(
            "SELECT staff_name, tickets_created, site_visits_total FROM staff_performance_daily")]
    assert snap == [("Ahmed ALI", 1, 1)]


class TestStartupRepair:
    @pytest.fixture
    def db(self, isolated_db_path):
        db = Database(isolated_db_path)
        for i, name in enumerate(["maah", "maaH", "Maah", "@Maah., ayan"]):
            _visit(db, f"Z{i}", name, raw=True)
        with db._get_connection() as conn:
            for name in ("maah", "maaH"):
                conn.execute("INSERT INTO staff_performance_daily (staff_name, date, site_visits_total) "
                             "VALUES (?, '2026-08-15', 1)", (name,))
        yield db
        for f in glob.glob(isolated_db_path + ".bak-*"):
            os.unlink(f)

    def test_dry_run_changes_nothing(self, db):
        before = _names(db)
        assert run(db)["rows_fixed"] == 3
        assert _names(db) == before
        assert not glob.glob(db.db_path + ".bak-*")

    def test_apply_fixes_names_and_snapshots_once(self, db):
        assert run(db, apply=True)["rows_fixed"] == 3
        assert _names(db) == ["Maah", "Maah", "Maah", "Maah, Ayan"]
        assert len(glob.glob(db.db_path + ".bak-*")) == 1
        with db._get_connection() as conn:
            snap = {r["staff_name"]: r["site_visits_total"] for r in conn.execute(
                "SELECT staff_name, site_visits_total FROM staff_performance_daily")}
        assert snap == {"Maah": 4, "Ayan": 1}
        assert run(db, apply=True) == {"skipped": True}
