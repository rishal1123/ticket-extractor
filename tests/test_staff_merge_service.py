"""Tests for services/staff_merge_service.py -- the orchestration layer
(same-name validation, message-building, logging) that used to live directly
in controllers/admin.py's staff-merge-preview/staff-merge routes."""

from services.staff_merge_service import StaffMergeService


class TestPreview:
    def test_rejects_same_source_and_target(self, temp_db):
        result = StaffMergeService(temp_db).preview("Same Name", "Same Name")
        assert result == {"success": False, "message": "Source and target cannot be the same"}

    def test_returns_preview_dict_on_success(self, temp_db, sample_ticket, seed_ticket):
        seed_ticket(temp_db, sample_ticket, "1", "Source Staff", minutes_to_znuny_create=1)

        result = StaffMergeService(temp_db).preview("Source Staff", "Target Staff")

        assert result["success"] is True
        assert result["preview"]["source"] == "Source Staff"
        assert result["preview"]["affected"]["isp_tickets"] == 1


class TestMerge:
    def test_rejects_missing_source_or_target(self, temp_db):
        assert StaffMergeService(temp_db).merge("", "Target") == {
            "success": False, "message": "Both source and target names are required"
        }
        assert StaffMergeService(temp_db).merge("Source", "") == {
            "success": False, "message": "Both source and target names are required"
        }

    def test_rejects_same_source_and_target(self, temp_db):
        result = StaffMergeService(temp_db).merge("Same Name", "Same Name")
        assert result == {"success": False, "message": "Source and target cannot be the same"}

    def test_strips_whitespace_from_names(self, temp_db, sample_ticket, seed_ticket):
        seed_ticket(temp_db, sample_ticket, "1", "Old Name", minutes_to_znuny_create=1)

        result = StaffMergeService(temp_db).merge("  Old Name  ", "  New Name  ")

        assert result["success"] is True
        assert result["message"] == "Merged 'Old Name' into 'New Name'"

    def test_executes_merge_and_returns_result(self, temp_db, sample_ticket, seed_ticket):
        ticket_id = seed_ticket(temp_db, sample_ticket, "1", "Old Name", minutes_to_znuny_create=1)

        result = StaffMergeService(temp_db).merge("Old Name", "New Name")

        assert result["success"] is True
        assert result["result"]["updated"]["isp_tickets"] == 1
        ticket = temp_db.get_ticket_by_id(ticket_id)
        assert ticket.znuny_created_by == "New Name"


class TestRememberedMerges:
    """A merge is remembered: later syncs store the kept name."""

    def test_merge_records_alias_and_history(self, temp_db, sample_ticket, seed_ticket):
        seed_ticket(temp_db, sample_ticket, "1", "Aslan", minutes_to_znuny_create=1)

        StaffMergeService(temp_db).merge("Aslan", "Ahmed Aslan")

        aliases = temp_db.get_staff_aliases()
        assert [(a["alias"], a["canonical"], a["records_merged"]) for a in aliases] == [
            ("Aslan", "Ahmed Aslan", 1)
        ]
        history = temp_db.get_staff_merge_history()
        assert history[0]["action"] == "merge"
        assert (history[0]["source"], history[0]["target"]) == ("Aslan", "Ahmed Aslan")

    def test_new_isp_ticket_creator_is_auto_merged(self, temp_db, sample_ticket, seed_ticket):
        StaffMergeService(temp_db).merge("Aslan", "Ahmed Aslan")

        ticket_id = seed_ticket(temp_db, sample_ticket, "2", "Aslan", minutes_to_znuny_create=1)

        assert temp_db.get_ticket_by_id(ticket_id).znuny_created_by == "Ahmed Aslan"

    def test_new_znuny_ticket_and_article_are_auto_merged(self, temp_db):
        StaffMergeService(temp_db).merge("Aslan", "Ahmed Aslan")

        temp_db.upsert_znuny_only_ticket({
            "znuny_ticket_id": "2026122310000001", "title": "t", "state": "open",
            "created_by": "Aslan", "last_article_by": "Aslan",
        })
        temp_db.upsert_znuny_article(
            ticket_id=None, znuny_ticket_id="2026122310000001", article_number=1,
            sender="agent", via="Phone", subject="s", created_by="Aslan",
        )

        with temp_db._get_connection() as conn:
            zt = conn.execute("SELECT created_by, last_article_by FROM znuny_tickets").fetchone()
            art = conn.execute("SELECT created_by FROM znuny_articles").fetchone()
        assert (zt["created_by"], zt["last_article_by"]) == ("Ahmed Aslan", "Ahmed Aslan")
        assert art["created_by"] == "Ahmed Aslan"

    def test_new_site_visit_assignee_is_auto_merged(self, temp_db):
        StaffMergeService(temp_db).merge("Maah", "Mohamed Maah")

        temp_db.upsert_site_visit(
            znuny_ticket_id="Z1", article_id=1, site_type="Home", service_provider="Ooredoo",
            scheduled_time="10:00", assigned_to="@maah, Mohamed Maah, ayan",
            visit_date="2026-12-23", article_created_at=None,
        )

        with temp_db._get_connection() as conn:
            row = conn.execute("SELECT assigned_to FROM site_visits").fetchone()
        assert row["assigned_to"] == "Mohamed Maah, Ayan"

    def test_chained_merges_point_at_final_name(self, temp_db):
        svc = StaffMergeService(temp_db)
        svc.merge("A", "B")
        svc.merge("B", "C")

        assert temp_db.resolve_staff_name("A") == "C"
        assert temp_db.resolve_staff_name("B") == "C"

    def test_merging_back_does_not_cycle(self, temp_db):
        svc = StaffMergeService(temp_db)
        svc.merge("A", "B")
        svc.merge("B", "A")  # rename back: A is kept, B is merged

        assert temp_db.resolve_staff_name("B") == "A"
        assert temp_db.resolve_staff_name("A") == "A"

    def test_target_that_is_an_alias_resolves_to_kept_name(self, temp_db):
        svc = StaffMergeService(temp_db)
        svc.merge("A", "B")

        result = svc.merge("X", "A")

        assert result["success"] is True
        assert temp_db.resolve_staff_name("X") == "B"
        assert temp_db.resolve_staff_name("A") == "B"

    def test_remove_alias_stops_auto_merge(self, temp_db):
        svc = StaffMergeService(temp_db)
        svc.merge("Aslan", "Ahmed Aslan")

        result = svc.remove_alias("Aslan")

        assert result["success"] is True
        assert temp_db.resolve_staff_name("Aslan") == "Aslan"
        assert temp_db.get_staff_merge_history()[0]["action"] == "unlink"
        assert svc.remove_alias("Aslan")["success"] is False

    def test_list_aliases_groups_by_kept_name(self, temp_db):
        svc = StaffMergeService(temp_db)
        svc.merge("A1", "Kept")
        svc.merge("A2", "Kept")

        result = svc.list_aliases()

        assert [a["alias"] for a in result["aliases"]["Kept"]] == ["A1", "A2"]
        assert len(result["history"]) == 2


class TestAliasEndpoints:
    def test_staff_list_includes_aliases(self, client, sample_ticket, seed_ticket):
        from controllers.dependencies import get_db
        db = get_db()
        seed_ticket(db, sample_ticket, "1", "Kept", minutes_to_znuny_create=1)
        StaffMergeService(db).merge("Old", "Kept")

        staff = client.get("/api/admin/staff-list").json()["staff"]
        kept = next(s for s in staff if s["name"] == "Kept")
        assert kept["aliases"] == ["Old"]

    def test_aliases_and_remove(self, client):
        from controllers.dependencies import get_db
        StaffMergeService(get_db()).merge("Old", "Kept")

        data = client.get("/api/admin/staff-aliases").json()
        assert data["aliases"]["Kept"][0]["alias"] == "Old"

        removed = client.post("/api/admin/staff-aliases/remove", json={"alias": "Old"}).json()
        assert removed["success"] is True
        assert client.get("/api/admin/staff-aliases").json()["aliases"] == {}


def test_staff_list_and_aliases_are_alphabetical(temp_db):
    for i, name in enumerate(["zara", "Ahmed", "maah", "Busy Person", "Busy Person"]):
        temp_db.upsert_znuny_only_ticket({"znuny_ticket_id": f"Z{i}", "title": "t", "created_by": name})
    svc = StaffMergeService(temp_db)
    svc.merge("Zed", "Kept")
    svc.merge("alpha", "Kept")

    names = [s["name"] for s in temp_db.get_all_staff_names_with_counts()]
    assert names == ["Ahmed", "Busy Person", "maah", "zara"]
    assert [a["alias"] for a in temp_db.get_staff_aliases()] == ["alpha", "Zed"]
