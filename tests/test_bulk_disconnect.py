"""Bulk disconnection tickets from an SMx bulk-delete report.

Every test uses a fake Znuny (FakeLookup): nothing here can reach a real one.
"""

import io

import openpyxl
import pytest

from services import bulk_disconnect_service as bd
from services.znuny_customer_service import parse_customer_info_text

HEADER = ["ONTID", "PortDescription", "Compared as", "Status", "Port status", "Services", "Details"]
SAMPLE = [
    ["H11-14-11", "40098164", None, "deleted", "g4 down", "g4: Ooredoo_SuperNet_Unlimited_25M",
     "Ooredoo_SuperNet_Unlimited_25M on g4"],
    ["V6-B-501", "M-130406", "130406", "deleted", "g3 down",
     "g3: Medianet_MGMT, Medianet_WIFI, Medianet_DHCP", "… on g3"],
    ["test-risal", "ghgf", None, "refused", None, None, "No service with exactly this port description"],
]


def xlsx(rows, header=HEADER, sheet="Status"):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append(header)
    for r in rows:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


CUSTOMERS = {
    "40098164": {"first_name": "40098164", "last_name": "Abdulla Arif", "login": "40098164",
                 "email": "40098164@ooredoo.mv", "phone": "7472511", "customer_id": "H11-14-11"},
    "130406": {"first_name": "130406", "last_name": "Ibrahim Shihab", "login": "130406",
               "email": "130406@medianet.mv", "phone": "9190701", "customer_id": "V6-B-501"},
}


class FakeLookup:
    """Stands in for ZnunyLookup (Agent UI + REST)."""

    def __init__(self, customers=None, recent=None, valid=True, can_invalidate=True,
                 create_error=None, close_error=None, invalidate_error=None, info_error=None):
        self.customers = dict(CUSTOMERS if customers is None else customers)
        self.recent = recent or {}
        self.valid = valid
        self._can_invalidate = can_invalidate
        self.create_error, self.close_error = create_error, close_error
        self.invalidate_error, self.info_error = invalidate_error, info_error
        self.created, self.closed, self.invalidated = [], [], []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def customer_info(self, login):
        if self.info_error:
            raise self.info_error
        return self.customers.get(login)

    def is_valid(self, login):
        return self.valid

    def recent_disconnects(self, login):
        return self.recent.get(login, [])

    def can_invalidate(self):
        return self._can_invalidate

    def invalidate(self, login):
        if self.invalidate_error:
            raise self.invalidate_error
        self.invalidated.append(login)

    def create_ticket(self, ticket, article):
        if self.create_error:
            raise self.create_error
        self.created.append((ticket, article))
        n = len(self.created)
        return {"TicketID": str(9000 + n), "TicketNumber": f"20261205280000{n:02d}"}

    def close_ticket(self, ticket_id, article):
        if self.close_error:
            raise self.close_error
        self.closed.append((ticket_id, article))
        return {"TicketID": ticket_id}

    def zoom_url(self, ticket_id):
        return f"https://znuny/otrs/index.pl?Action=AgentTicketZoom;TicketID={ticket_id}"


def jobs_with(lookup):
    return bd.BulkDisconnectJobs(lookup_factory=lambda: lookup)


def checked(lookup, rows=SAMPLE):
    jobs = jobs_with(lookup)
    job = jobs.start_check(bd.parse_report(xlsx(rows)), "bulk-delete-test.xlsx", wait=True)
    assert job["status"] == "done", job["error"]
    return jobs, job


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
class TestParse:
    def test_reads_status_sheet(self):
        rows = bd.parse_report(xlsx(SAMPLE))
        assert len(rows) == 3
        assert rows[1]["PortDescription"] == "M-130406" and rows[1]["Compared as"] == "130406"
        assert rows[2]["Port status"] == ""

    def test_numbers_read_as_text(self):
        rows = bd.parse_report(xlsx([["H1-01-01", 40098164, None, "deleted", "g4 down", "g4: Ooredoo_X", ""]]))
        assert rows[0]["PortDescription"] == "40098164"

    @pytest.mark.parametrize("data,msg", [
        (b"", "empty"),
        (b"not a workbook", "isn't an .xlsx"),
    ])
    def test_bad_files(self, data, msg):
        with pytest.raises(bd.BulkDisconnectError, match=msg):
            bd.parse_report(data)

    def test_wrong_columns(self):
        with pytest.raises(bd.BulkDisconnectError, match="missing column"):
            bd.parse_report(xlsx([["a", "b"]], header=["Name", "Other"]))

    def test_the_real_report_shape(self):
        """The four rows of bulk-delete-20261203-113842-ac7GDnIpit5V.xlsx."""
        rows = bd.parse_report(xlsx([
            ["test-risal", "Hhhhh", None, "deleted", "g1 down", "g1: Dhiraagu_BB_100M", "Dhiraagu_BB_100M on g1"],
            ["test-risal", "M-Hhhh", "Hhhh", "deleted", "g3 down",
             "g3: Medianet_MGMT, Medianet_WIFI, Medianet_DHCP, Medianet_Multicast", "…"],
            ["test-risal", "ghgf", None, "refused", None, None, "No service with exactly this port description"],
            ["test-risal", "fghfgh", None, "refused", None, None, "No service with exactly this port description"],
        ]))
        assert [bd.customer_user_of(r) for r in rows] == ["Hhhhh", "Hhhh", "ghgf", "fghfgh"]
        assert [bd.isps_of(r["Services"]) for r in rows] == [["dhiraagu"], ["medianet"], [], []]
        assert [bd.ports_of(r) for r in rows] == ["1", "3", "", ""]


class TestPrefixes:
    def test_parse(self):
        assert bd.parse_prefixes("M-, D-;C-  MN-") == ["MN-", "M-", "D-", "C-"]
        assert bd.parse_prefixes("m-, M-") == ["m-"]
        assert bd.parse_prefixes("") == []

    def test_strip(self):
        p = bd.parse_prefixes("M-, D-, C-")
        assert bd.strip_prefix("D-40098164", p) == "40098164"
        assert bd.strip_prefix("c-BB20052084", p) == "BB20052084"   # case ignored
        assert bd.strip_prefix("40098164", p) == "40098164"
        assert bd.strip_prefix("M-", p) == "M-"                      # never the whole value
        assert bd.strip_prefix("M-D-123", p) == "D-123"              # only one prefix

    def test_apply(self):
        rows = bd.parse_report(xlsx([
            ["A1", "D-40098164", None, "deleted", "g1 down", "g1: Dhiraagu_X", ""],
            ["A2", "M-130406", "130406", "deleted", "g3 down", "g3: Medianet_MGMT", ""],  # SMx already did
            ["A3", "C-555", "C-555", "deleted", "g1 down", "g1: Ooredoo_X", ""],
            ["A4", "777", None, "deleted", "g1 down", "g1: Ooredoo_X", ""],
        ]))
        bd.apply_prefixes(rows, bd.parse_prefixes("M-, D-, C-"))
        assert [bd.customer_user_of(r) for r in rows] == ["40098164", "130406", "555", "777"]
        assert rows[0]["PortDescription"] == "D-40098164"
        assert rows[3]["Compared as"] == ""

    def test_execute_uses_the_stripped_login(self):
        lookup = FakeLookup()
        jobs = jobs_with(lookup)
        rows = bd.apply_prefixes(bd.parse_report(xlsx(
            [["H11-14-11", "D-40098164", None, "deleted", "g4 down", "g4: Ooredoo_X", ""]])), ["D-"])
        check = jobs.start_check(rows, "r.xlsx", wait=True)
        assert check["rows"][0]["blockers"] == []
        run = jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        assert run["rows"][0]["status"] == "closed"
        assert lookup.created[0][0]["CustomerUser"] == "40098164"


def test_customer_info_page_text():
    text = ("Customer User Information Center — \"40098164 Abdulla Arif\" <40098164@ooredoo.mv>\nSettings\n"
            "Customer User Information\nFirstname:\n\n40098164\n\nLastname:\n\nAbdulla Arif\n\nUsername:\n"
            "40098164\nEmail:\n\n40098164@ooredoo.mv\n\nPhone:\n\n7472511\n\nCustomer Information\n"
            "Customer:\n\nH11-14-11\n\nZip:\n\n24000\n")
    assert parse_customer_info_text(text) == CUSTOMERS["40098164"]
    one_line = ("Customer User Information\nFirstname:\t40098164\nLastname:\tAbdulla Arif\nUsername:\t40098164\n"
                "Email:\t40098164@ooredoo.mv\nPhone:\t7472511\nCustomer Information\nCustomer:\tH11-14-11\n")
    assert parse_customer_info_text(one_line) == CUSTOMERS["40098164"]
    unknown = "Customer User Information Center — \"\" <>\nSettings\nCustomer IDs\nCUSTOMER ID\tNAME\nnone"
    assert parse_customer_info_text(unknown) is None


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
class TestCheck:
    def test_ready_rows_and_refused_row(self):
        _, job = checked(FakeLookup())
        ooredoo, medianet, refused = job["rows"]
        assert ooredoo["blockers"] == [] and ooredoo["isp"] == "ooredoo"
        assert medianet["blockers"] == [] and medianet["customer_user"] == "130406"
        assert "Not deleted in SMx" in refused["blockers"][0]
        assert ooredoo["title"] == ("Ooredoo - Bulk Disconnect - H11-14-11 / Account #: 40098164 / "
                                    "Ooredoo_SuperNet_Unlimited_25M")
        assert medianet["title"] == "Medianet - Bulk Disconnect - V6-B-501 / Account #: 130406"
        assert "HDC ONT Port: 4" in ooredoo["body"] and "Customer Name: Abdulla Arif" in ooredoo["body"]

    def test_missing_customer_user(self):
        _, job = checked(FakeLookup(customers={}))
        assert "Znuny has no customer user '40098164'" in job["rows"][0]["blockers"][0]

    def test_ont_and_address_must_match(self):
        other = {**CUSTOMERS, "40098164": {**CUSTOMERS["40098164"], "customer_id": "H01-01-01"}}
        _, job = checked(FakeLookup(customers=other))
        assert "don't match" in job["rows"][0]["blockers"][0]
        assert "H01-01-01" in job["rows"][0]["blockers"][0]

    def test_match_ignores_case_and_spaces(self):
        assert bd.same_code("stelco-b-10-09", "STELCO-B-10-09 ")
        assert not bd.same_code("", "")

    def test_recent_disconnect_blocks(self):
        recent = {"40098164": [{"ticket_number": "2026120328000078", "created": "2026-12-03"}]}
        _, job = checked(FakeLookup(recent=recent))
        assert "#2026120328000078" in job["rows"][0]["blockers"][0]

    def test_customer_of_another_isp_blocks(self):
        wrong = {**CUSTOMERS, "40098164": {**CUSTOMERS["40098164"], "email": "40098164@dhiraagu.mv"}}
        _, job = checked(FakeLookup(customers=wrong))
        assert "Dhiraagu customer" in job["rows"][0]["blockers"][0]

    def test_duplicate_customer_in_report(self):
        _, job = checked(FakeLookup(), rows=[SAMPLE[0], SAMPLE[0]])
        assert job["rows"][0]["blockers"] == []
        assert "more than once" in job["rows"][1]["blockers"][0]

    def test_refused_row_does_not_shadow_deleted_one(self):
        refused_same = ["H11-14-11", "40098164", None, "refused", None, None, "x"]
        _, job = checked(FakeLookup(), rows=[refused_same, SAMPLE[0]])
        assert job["rows"][1]["blockers"] == []

    def test_lookup_failure_blocks(self):
        _, job = checked(FakeLookup(info_error=RuntimeError("login failed\ncall log")))
        assert "Couldn't look up customer user" in job["rows"][0]["blockers"][0]
        assert "call log" not in job["rows"][0]["blockers"][0]

    def test_already_invalid_is_a_note(self):
        _, job = checked(FakeLookup(valid=False))
        assert job["rows"][0]["blockers"] == []
        assert "already not valid" in job["rows"][0]["notes"][0]

    def test_check_never_writes(self):
        lookup = FakeLookup()
        checked(lookup)
        assert lookup.created == lookup.closed == lookup.invalidated == []

    def test_all_blocked_report_needs_no_znuny(self):
        jobs = bd.BulkDisconnectJobs(lookup_factory=lambda: (_ for _ in ()).throw(AssertionError("no Znuny")))
        job = jobs.start_check(bd.parse_report(xlsx([SAMPLE[2]])), "r.xlsx", wait=True)
        assert job["status"] == "done" and job["rows"][0]["blockers"]


# --------------------------------------------------------------------------- #
# Execute (only approved rows)
# --------------------------------------------------------------------------- #
class TestExecute:
    def test_creates_and_closes_only_approved_rows(self, isolated_db_path):
        lookup = FakeLookup()
        jobs, check = checked(lookup)
        job = jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        assert job["status"] == "done"
        assert [r["status"] for r in job["rows"]] == ["closed"]
        assert len(lookup.created) == 1 and len(lookup.closed) == 1
        ticket, article = lookup.created[0]
        assert ticket["Type"] == "Disconnect" and ticket["Queue"] == "*Ooredoo"
        assert ticket["CustomerUser"] == "40098164" and ticket["State"] == "Open"
        assert article["From"] == '"40098164 Abdulla Arif" <40098164@ooredoo.mv>'
        tid, close = lookup.closed[0]
        assert tid == "9001" and close["Subject"] == "Close - Configured - Disconnect"
        assert "Configurations Removed from HDC ONT Port <strong>4</strong> on H11-14-11." in close["Body"]
        assert close["Body"].startswith("<strong>Disconnect - Configured - Closed</strong><br />")
        assert close["ContentType"].startswith("text/html") and article["ContentType"].startswith("text/html")
        assert article["Body"].startswith("<strong>Ooredoo - Disconnect</strong><br />")
        assert "invalid-temporarily" not in close["Body"]       # not claimed when not done
        assert lookup.invalidated == []

    def test_invalidate_is_claimed_only_when_done(self, isolated_db_path):
        lookup = FakeLookup()
        jobs, check = checked(lookup)
        job = jobs.start_execute(check["id"], [0, 1], invalidate=True, wait=True)
        assert lookup.invalidated == ["40098164", "130406"]
        assert all('"invalid-temporarily"' in a["Body"] for _, a in lookup.closed)
        assert all(r["invalidated"] for r in job["rows"])

    def test_invalidate_failure_still_closes_without_the_claim(self, isolated_db_path):
        lookup = FakeLookup(invalidate_error=RuntimeError("no rights"))
        jobs, check = checked(lookup)
        job = jobs.start_execute(check["id"], [0], invalidate=True, wait=True)
        assert job["rows"][0]["status"] == "closed"
        assert "Customer user not changed" in job["rows"][0]["message"]
        assert "invalid-temporarily" not in lookup.closed[0][1]["Body"]

    def test_rechecked_live_before_creating(self, isolated_db_path):
        lookup = FakeLookup()
        jobs, check = checked(lookup)
        lookup.recent["40098164"] = [{"ticket_number": "2026120599999999"}]   # someone did it meanwhile
        job = jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        assert job["rows"][0]["status"] == "skipped"
        assert lookup.created == []

    def test_create_failure_reported(self, isolated_db_path):
        lookup = FakeLookup(create_error=RuntimeError("TicketCreate.AccessDenied"))
        jobs, check = checked(lookup)
        job = jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        assert job["rows"][0]["status"] == "failed" and lookup.closed == []

    def test_close_failure_reported_with_link(self, isolated_db_path):
        lookup = FakeLookup(close_error=RuntimeError("TicketUpdate.AccessDenied"))
        jobs, check = checked(lookup)
        job = jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        row = job["rows"][0]
        assert row["status"] == "not_closed" and row["url"].endswith("TicketID=9001")
        assert "NOT closed" in row["message"]

    def test_blocked_row_cannot_be_approved(self):
        jobs, check = checked(FakeLookup())
        with pytest.raises(bd.BulkDisconnectError, match="passed the check"):
            jobs.start_execute(check["id"], [2], invalidate=False)

    def test_check_can_be_sent_only_once(self, isolated_db_path):
        lookup = FakeLookup()
        jobs, check = checked(lookup)
        jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        with pytest.raises(bd.BulkDisconnectError, match="already sent"):
            jobs.start_execute(check["id"], [1], invalidate=False)
        assert len(lookup.created) == 1

    def test_invalidate_refused_when_account_cannot(self):
        jobs, check = checked(FakeLookup(can_invalidate=False))
        with pytest.raises(bd.BulkDisconnectError, match="can't edit customer users"):
            jobs.start_execute(check["id"], [0], invalidate=True)
        assert check["executed"] is False

    def test_unknown_check(self):
        with pytest.raises(bd.BulkDisconnectError, match="expired"):
            bd.BulkDisconnectJobs().start_execute("nope", [0], invalidate=False)


# --------------------------------------------------------------------------- #
# Endpoints (admin only)
# --------------------------------------------------------------------------- #
class TestEndpoints:
    @pytest.fixture
    def fake_jobs(self, monkeypatch):
        lookup = FakeLookup()
        jobs = jobs_with(lookup)
        monkeypatch.setattr(bd, "_jobs", jobs)
        return jobs, lookup

    def _login(self, client):
        from services import admin_session
        admin_session.revoke_all()
        assert client.post("/api/admin/login", json={"password": "admin123"}).json()["success"]

    def _upload(self, client, data):
        return client.post("/api/admin/bulk-disconnect/check",
                           files={"file": ("bulk-delete-x.xlsx", data, "application/octet-stream")})

    def test_requires_admin(self, client, isolated_db_path, fake_jobs):
        jobs, lookup = fake_jobs
        assert self._upload(client, xlsx(SAMPLE)).status_code == 403
        res = client.post("/api/admin/bulk-disconnect/execute", json={"check_id": "x", "rows": [], "confirm_count": 0})
        assert res.status_code == 403
        assert client.get("/api/admin/bulk-disconnect/jobs/x").status_code == 403
        wrong = client.post("/api/admin/bulk-disconnect/check", headers={"X-Admin-Password": "guess"},
                            files={"file": ("b.xlsx", xlsx(SAMPLE), "application/octet-stream")})
        assert wrong.status_code == 403
        assert jobs._jobs == {} and lookup.created == []

    def test_password_header_is_accepted(self, client, isolated_db_path, fake_jobs):
        res = client.post("/api/admin/bulk-disconnect/check", headers={"X-Admin-Password": "admin123"},
                          files={"file": ("b.xlsx", xlsx(SAMPLE), "application/octet-stream")})
        assert res.status_code == 200

    def test_prefixes_are_ignored_when_matching(self, client, isolated_db_path, fake_jobs):
        jobs, lookup = fake_jobs
        rows = [["H11-14-11", "D-40098164", None, "deleted", "g4 down", "g4: Ooredoo_X", ""]]
        res = client.post("/api/admin/bulk-disconnect/check", headers={"X-Admin-Password": "admin123"},
                          data={"prefixes": "M-, D-"},
                          files={"file": ("b.xlsx", xlsx(rows), "application/octet-stream")})
        assert res.status_code == 200
        import time
        job = jobs.get(res.json()["job_id"])
        for _ in range(50):
            if job["status"] != "running":
                break
            time.sleep(0.05)
        row = job["rows"][0]
        assert row["customer_user"] == "40098164" and row["blockers"] == []
        assert row["PortDescription"] == "D-40098164"

    def test_bad_prefixes_rejected(self, client, isolated_db_path, fake_jobs):
        res = client.post("/api/admin/bulk-disconnect/check", headers={"X-Admin-Password": "admin123"},
                          data={"prefixes": "WAYTOOLONGPREFIX-"},
                          files={"file": ("b.xlsx", xlsx(SAMPLE), "application/octet-stream")})
        assert res.status_code == 400 and "too long" in res.json()["message"]

    def test_sign_out_revokes_access(self, client, isolated_db_path, fake_jobs):
        self._login(client)
        assert self._upload(client, xlsx(SAMPLE)).status_code == 200
        client.post("/api/admin/logout")
        assert self._upload(client, xlsx(SAMPLE)).status_code == 403

    def test_check_then_execute(self, client, isolated_db_path, fake_jobs):
        jobs, lookup = fake_jobs
        self._login(client)
        res = self._upload(client, xlsx(SAMPLE))
        assert res.status_code == 200
        check_id = res.json()["job_id"]
        jobs._jobs[check_id]  # created
        import time
        for _ in range(50):
            job = client.get(f"/api/admin/bulk-disconnect/jobs/{check_id}").json()
            if job["status"] != "running":
                break
            time.sleep(0.05)
        assert job["status"] == "done" and len(job["rows"]) == 3
        assert lookup.created == []

        bad = client.post("/api/admin/bulk-disconnect/execute",
                          json={"check_id": check_id, "rows": [0, 1], "confirm_count": 1})
        assert bad.status_code == 400 and lookup.created == []

        ok = client.post("/api/admin/bulk-disconnect/execute",
                         json={"check_id": check_id, "rows": [0], "confirm_count": 1})
        assert ok.status_code == 200
        for _ in range(50):
            run = client.get(f"/api/admin/bulk-disconnect/jobs/{ok.json()['job_id']}").json()
            if run["status"] != "running":
                break
            time.sleep(0.05)
        assert run["rows"][0]["status"] == "closed" and len(lookup.created) == 1

    def test_bad_upload_is_400(self, client, isolated_db_path, fake_jobs):
        self._login(client)
        res = self._upload(client, b"nope")
        assert res.status_code == 400 and "xlsx" in res.json()["message"]

    def test_page(self, client, isolated_db_path):
        res = client.get("/admin/bulk-disconnect", follow_redirects=False)
        assert res.status_code == 303
        assert res.headers["location"] == "/login?return=/admin/bulk-disconnect"
        self._login(client)
        assert 'id="bdUploadForm"' in client.get("/admin/bulk-disconnect").text


# --------------------------------------------------------------------------- #
# Znuny client calls (HTTP mocked)
# --------------------------------------------------------------------------- #
class TestClientCalls:
    def _client(self, handler):
        import httpx
        from znuny_client import ZnunyClient
        c = ZnunyClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
        c.username, c.password = "api", "pw"
        return c

    def test_update_ticket_is_a_patch_as_the_creation_account(self, isolated_db_path, monkeypatch):
        import json
        from config import Config
        monkeypatch.setattr(Config, "get_znuny_create_username", staticmethod(lambda: "writer"))
        monkeypatch.setattr(Config, "get_znuny_create_password", staticmethod(lambda: "wpw"))
        seen = {}

        def handler(request):
            seen["method"], seen["path"] = request.method, request.url.path
            seen["body"] = json.loads(request.content)
            import httpx
            return httpx.Response(200, json={"TicketID": "9001", "ArticleID": "1"})
        self._client(handler).update_ticket("9001", ticket={"State": "Closed Successful"},
                                             article={"Subject": "Close"})
        assert seen["method"] == "PATCH" and seen["path"].endswith("/Ticket/9001")
        assert seen["body"]["UserLogin"] == "writer"
        assert seen["body"]["Ticket"] == {"State": "Closed Successful"}

    def test_update_ticket_error_raises(self, isolated_db_path):
        import httpx
        from znuny_client import ZnunyAPIError
        c = self._client(lambda r: httpx.Response(200, json={"Error": {"ErrorCode": "TicketUpdate.AccessDenied",
                                                                        "ErrorMessage": "no"}}))
        with pytest.raises(ZnunyAPIError, match="AccessDenied"):
            c.update_ticket("1", ticket={"State": "Closed Successful"})

    def test_tickets_for_customer_user(self, isolated_db_path):
        import json
        import httpx
        searches = []

        def handler(request):
            if request.url.path.endswith("/TicketSearch"):
                searches.append(json.loads(request.content))
                return httpx.Response(200, json={"TicketID": ["77"]})
            return httpx.Response(200, json={"Ticket": [{"TicketID": "77", "TicketNumber": "N77", "Type": "Disconnect",
                                                         "Created": "2026-12-03 04:18:01", "State": "Closed Successful",
                                                         "Title": "t"}]})
        found = self._client(handler).tickets_for_customer_user("40098164", types=["Disconnect"],
                                                                created_after="2026-11-05 00:00:00")
        assert searches[0]["CustomerUserLogin"] == "40098164" and searches[0]["Types"] == ["Disconnect"]
        assert searches[0]["TicketCreateTimeNewerDate"] == "2026-11-05 00:00:00"
        assert found[0]["ticket_number"] == "N77" and found[0]["type"] == "Disconnect"

    def test_tickets_for_customer_user_search_error_raises(self, isolated_db_path):
        import httpx
        from znuny_client import ZnunyAPIError
        c = self._client(lambda r: httpx.Response(500))
        with pytest.raises(ZnunyAPIError):
            c.tickets_for_customer_user("x")


def test_article_values_are_html_escaped():
    row = {"ONTID": "H<1>", "Services": "g1: Dhiraagu_A&B", "Port status": "g1 down"}
    cust = {"login": "4010", "last_name": "<script>x</script>", "phone": "1", "email": "4010@dhiraagu.mv"}
    _, article = bd.build_ticket(row, cust, "dhiraagu", "r.xlsx")
    assert "<script>" not in article["Body"] and "&lt;script&gt;" in article["Body"]
    assert "Dhiraagu_A&amp;B" in article["Body"] and "H&lt;1&gt;" in article["Body"]
    text = bd.html_to_text(article["Body"])
    assert text.splitlines()[0] == "Dhiraagu - Disconnect" and "Customer Name: <script>x</script>" in text


# --------------------------------------------------------------------------- #
# Results workbook: the upload plus each row's check and ticket
# --------------------------------------------------------------------------- #
def _sheet(data, sheet="Status"):
    wb = openpyxl.load_workbook(io.BytesIO(data))
    ws = wb[sheet]
    rows = [[c.value for c in r] for r in ws.iter_rows()]
    return wb, ws, rows


def _checked_with_source(lookup, rows=SAMPLE):
    jobs = jobs_with(lookup)
    data = xlsx(rows)
    job = jobs.start_check(bd.parse_report(data), "bulk-delete-20261203-113842-abc.xlsx", wait=True,
                           source=data)
    assert job["status"] == "done", job["error"]
    return jobs, job


class TestResultsWorkbook:
    def test_check_only_keeps_the_upload_and_adds_the_check(self):
        jobs, check = _checked_with_source(FakeLookup())
        name, data = jobs.results_workbook(check["id"])
        assert name == "bulk-delete-20261203-113842-abc-tickets.xlsx"
        _, ws, rows = _sheet(data)
        header = rows[0]
        assert header[:7] == HEADER and tuple(header[7:]) == bd.RESULT_HEADERS
        for original, got in zip(SAMPLE, rows[1:]):
            assert got[:7] == original
        col = {h: i for i, h in enumerate(header)}
        assert rows[1][col["Check"]] == "Ready" and rows[1][col["ISP"]] == "Ooredoo"
        assert rows[1][col["CustomerID (Znuny)"]] == "H11-14-11"
        assert rows[1][col["Result"]] == "Not sent to Znuny"
        assert rows[1][col["Ticket title"]].startswith("Ooredoo - Bulk Disconnect - H11-14-11")
        assert rows[3][col["Check"]] == "Blocked" and "Not deleted in SMx" in rows[3][col["Check details"]]
        assert rows[1][col["Ticket #"]] is None

    def test_after_execute_has_the_tickets(self, isolated_db_path):
        lookup = FakeLookup()
        jobs, check = _checked_with_source(lookup)
        run = jobs.start_execute(check["id"], [0], invalidate=True, wait=True)
        # the execute job id works too
        _, data = jobs.results_workbook(run["id"])
        _, ws, rows = _sheet(data)
        col = {h: i for i, h in enumerate(rows[0])}
        assert rows[1][col["Result"]] == "Created & closed"
        assert rows[1][col["Ticket #"]] == "2026120528000001"
        url = "https://znuny/otrs/index.pl?Action=AgentTicketZoom;TicketID=9001"
        assert rows[1][col["Ticket URL"]] == url
        assert ws.cell(row=2, column=col["Ticket #"] + 1).hyperlink.target == url
        assert rows[1][col["Customer user set invalid-temporarily"]] == "Yes"
        assert rows[1][col["Ticket title"]] == lookup.created[0][0]["Title"]
        assert rows[2][col["Result"]] == "Not selected" and rows[2][col["Ticket #"]] is None
        assert rows[3][col["Result"]] == "Not selected"

    def test_failures_are_written(self, isolated_db_path):
        lookup = FakeLookup(close_error=RuntimeError("boom"))
        jobs, check = _checked_with_source(lookup)
        jobs.start_execute(check["id"], [0], invalidate=False, wait=True)
        _, rows = _sheet(jobs.results_workbook(check["id"])[1])[1:]
        col = {h: i for i, h in enumerate(rows[0])}
        assert rows[1][col["Result"]] == "Created, NOT closed"
        assert "NOT closed: boom" in rows[1][col["Result details"]]
        assert rows[1][col["Customer user set invalid-temporarily"]] == "No"

    def test_other_sheets_blank_rows_and_reupload(self):
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Status"
        ws.append(HEADER)
        ws.append(SAMPLE[0])
        ws.append([None] * 7)                # blank row: row numbers must still line up
        ws.append(SAMPLE[1])
        wb.create_sheet("Notes")["A1"] = "keep me"
        buf = io.BytesIO()
        wb.save(buf)
        data = buf.getvalue()
        parsed = bd.parse_report(data)
        assert [r[bd.ROW_KEY] for r in parsed] == [2, 4]
        jobs = jobs_with(FakeLookup())
        check = jobs.start_check(parsed, "r.xlsx", wait=True, source=data)
        out = jobs.results_workbook(check["id"])[1]
        wb2, ws2, rows = _sheet(out)
        col = {h: i for i, h in enumerate(rows[0])}
        assert rows[1][col["Customer user"]] == "40098164" and rows[3][col["Customer user"]] == "130406"
        assert rows[2][col["Customer user"]] is None
        assert wb2["Notes"]["A1"].value == "keep me"
        # a results file uploaded again: same columns overwritten, not added twice
        again = bd.parse_report(out)
        check2 = jobs.start_check(again, "r-tickets.xlsx", wait=True, source=out)
        rows2 = _sheet(jobs.results_workbook(check2["id"])[1])[2]
        assert len(rows2[0]) == len(rows[0])

    def test_formula_like_text_stays_text(self):
        row = {"customer_user": '=HYPERLINK("http://x")', "blockers": ["=1+1"], "notes": [], bd.ROW_KEY: 2}
        _, ws, got = _sheet(bd.build_results_workbook(xlsx([SAMPLE[0]]), [row]))
        col = {h: i for i, h in enumerate(got[0])}
        for name in ("Customer user", "Check details"):
            cell = ws.cell(row=2, column=col[name] + 1)
            assert cell.value.startswith("=") and cell.data_type == "s"

    def test_unavailable(self):
        jobs = jobs_with(FakeLookup())
        with pytest.raises(bd.BulkDisconnectError, match="expired"):
            jobs.results_workbook("nope")
        check = jobs.start_check(bd.parse_report(xlsx(SAMPLE)), "r.xlsx", wait=True)   # no source kept
        with pytest.raises(bd.BulkDisconnectError, match="no longer available"):
            jobs.results_workbook(check["id"])

    def test_filename_is_safe(self):
        assert bd.results_filename('we"ird name.XLSX') == "we_ird_name-tickets.xlsx"
        assert bd.results_filename("") == "bulk-delete-tickets.xlsx"


class TestReportEndpoint:
    def test_download(self, client, isolated_db_path, monkeypatch):
        import time
        jobs = jobs_with(FakeLookup())
        monkeypatch.setattr(bd, "_jobs", jobs)
        hdr = {"X-Admin-Password": "admin123"}
        res = client.post("/api/admin/bulk-disconnect/check", headers=hdr,
                          files={"file": ("bulk-delete-x.xlsx", xlsx(SAMPLE), "application/octet-stream")})
        check_id = res.json()["job_id"]
        for _ in range(50):
            if jobs.get(check_id)["status"] != "running":
                break
            time.sleep(0.05)
        assert client.get(f"/api/admin/bulk-disconnect/jobs/{check_id}/report.xlsx").status_code == 403
        dl = client.get(f"/api/admin/bulk-disconnect/jobs/{check_id}/report.xlsx", headers=hdr)
        assert dl.status_code == 200
        assert 'filename="bulk-delete-x-tickets.xlsx"' in dl.headers["content-disposition"]
        assert _sheet(dl.content)[2][0][7] == "Customer user"
        assert client.get("/api/admin/bulk-disconnect/jobs/none/report.xlsx", headers=hdr).status_code == 404
