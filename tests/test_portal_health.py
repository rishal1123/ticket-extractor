"""Portal format health: cautions when a portal's layout looks changed."""

from datetime import timedelta

from database import Database, now_maldives
from services import portal_health_service as ph


def t(ticket_id, account="BB20052084", customer_name="Aishath", address="H01-02-03"):
    return {"ticket_id": ticket_id, "account": account, "customer_name": customer_name, "address": address}


# --------------------------------------------------------------------------- #
# Pure checks
# --------------------------------------------------------------------------- #
class TestTicketWarnings:
    def test_healthy_tickets_raise_nothing(self):
        tickets = [t("0129530729"), t("0129530730", account="FIB8780")]
        assert ph.ticket_warnings("dhiraagu", tickets) == []

    def test_one_ticket_is_not_enough(self):
        assert ph.ticket_warnings("dhiraagu", [t("0129530729", account=None)]) == []

    def test_missing_field_on_every_new_ticket(self):
        tickets = [t("0129530729", customer_name=""), t("0129530730", customer_name=None)]
        assert ph.ticket_warnings("dhiraagu", tickets) == ["The last 2 new tickets have no customer name."]

    def test_one_good_ticket_clears_it(self):
        tickets = [t("0129530729", address=""), t("0129530730")]
        assert ph.ticket_warnings("dhiraagu", tickets) == []

    def test_dhiraagu_id_account_swap_is_caught(self):
        # The real regression: Service # in ticket_id, Order # in account.
        tickets = [t("BB20052084", account="0129530729"), t("BB20052085", account="0129530730")]
        warnings = ph.ticket_warnings("dhiraagu", tickets)
        assert len(warnings) == 2
        assert "ticket IDs (BB20052084, BB20052085) don't look like a numeric Order #" in warnings[0]
        assert "accounts (0129530729, 0129530730) don't look like a Service #" in warnings[1]

    def test_ooredoo_blank_address_is_normal(self):
        tickets = [t("178148", account="40108391", address=""), t("178149", account="40108392", address=None)]
        assert ph.ticket_warnings("ooredoo", tickets) == []

    def test_blank_account_reported_once(self):
        tickets = [t("S42214", account=""), t("S42215", account="")]
        assert ph.ticket_warnings("medianet", tickets) == ["The last 2 new tickets have no account."]

    def test_rol_shapes(self):
        assert ph.ticket_warnings("rol", [t("1234", account="ROL250141"), t("1235", account="ROL250142")]) == []
        assert ph.ticket_warnings("rol", [t("1234", account="250141"), t("1235", account="250142")]) != []


class TestRunWarnings:
    def runs(self, *found, status="success"):
        return [{"status": status, "tickets_found": n} for n in found]   # newest first

    def test_sudden_empty_after_a_full_list(self):
        assert ph.run_warnings(self.runs(0, 0, 0, 8, 8)) == [
            "The last 3 runs found no tickets, right after a run that found 8."]

    def test_small_list_emptying_is_normal(self):
        assert ph.run_warnings(self.runs(0, 0, 0, 2, 2)) == []

    def test_long_empty_portal_is_normal(self):
        assert ph.run_warnings(self.runs(0, 0, 0, 0, 0)) == []     # e.g. ROL, nothing open

    def test_one_recent_find_clears_it(self):
        assert ph.run_warnings(self.runs(0, 4, 0, 8)) == []

    def test_failed_runs_are_ignored(self):
        runs = self.runs(0, 0) + [{"status": "failed", "tickets_found": 0}] + self.runs(0, 9)
        assert ph.run_warnings(runs) == ["The last 3 runs found no tickets, right after a run that found 9."]

    def test_too_few_runs(self):
        assert ph.run_warnings(self.runs(0, 0, 0)) == []


# --------------------------------------------------------------------------- #
# Against the DB, and through the API
# --------------------------------------------------------------------------- #
def _insert(db, portal, ticket_id, account, customer_name, address, age_days=0, n=0):
    created = str(now_maldives() - timedelta(days=age_days, minutes=n))
    with db._get_connection() as conn:
        conn.execute(
            "INSERT INTO tickets (portal, ticket_id, account, customer_name, address, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (portal, ticket_id, account, customer_name, address, created, created))


def test_format_warnings_reads_newest_recent_tickets(isolated_db_path):
    db = Database()
    # Old tickets with no account are outside the window and don't count.
    for i in range(3):
        _insert(db, "medianet", f"S1000{i}", None, "Old", "H1", age_days=30, n=i)
    assert ph.format_warnings(db)["medianet"] == []
    _insert(db, "medianet", "S42210", "186282", "Ok", "H1", n=10)
    _insert(db, "medianet", "S42211", None, "Ali", "H2", n=2)
    assert ph.format_warnings(db)["medianet"] == []      # the newest 2 include a good one
    _insert(db, "medianet", "S42212", "", "Ali", "H3", n=1)
    assert ph.format_warnings(db)["medianet"] == ["The last 2 new tickets have no account."]
    _insert(db, "medianet", "S42213", "186283", "Ali", "H4", n=0)
    assert ph.format_warnings(db)["medianet"] == []      # a good one clears it again
    assert ph.format_warnings(db)["dhiraagu"] == []


def test_format_warnings_reads_extraction_runs(isolated_db_path):
    db = Database()
    for found in (8, 7, 0, 0, 0):        # oldest first
        db.log_extraction("ooredoo", "success", tickets_found=found)
    assert ph.format_warnings(db)["ooredoo"] == [
        "The last 3 runs found no tickets, right after a run that found 7."]


def test_stats_and_endpoint_carry_the_warnings(client, isolated_db_path):
    db = Database()
    _insert(db, "dhiraagu", "BB20052084", "0129530729", "A", "H1", n=1)
    _insert(db, "dhiraagu", "BB20052085", "0129530730", "B", "H2", n=0)
    stats = client.get("/api/stats").json()
    assert len(stats["format_warnings"]["dhiraagu"]) == 2
    assert stats["format_warnings"]["ooredoo"] == []
    assert client.get("/api/portal-format-health").json() == stats["format_warnings"]


def test_a_broken_check_never_breaks_the_stats(client, isolated_db_path, monkeypatch):
    def boom(db=None):
        raise RuntimeError("db gone")
    monkeypatch.setattr(ph, "format_warnings", boom)
    res = client.get("/api/stats")
    assert res.status_code == 200 and res.json()["format_warnings"] == {}
