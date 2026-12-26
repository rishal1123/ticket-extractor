"""Tests for the admin "Create in Znuny" feature (services/znuny_create_service.py).

The rules mirror the Znuny_API_TicketCreator project's ticket_fields.py and
approve flow; these pin them so the two can't silently drift.
"""

import html
import json
import re
from types import SimpleNamespace

import httpx
import pytest

from database import Database
from models.ticket import Ticket
from services import znuny_create_service as zc
from znuny_client import ZnunyAPIError, ZnunyClient, ZnunyCustomerNotFound

OOREDOO_NEW = (
    "Ooredoo - New Service - BLD-01-02 / Account #: 7001 / 50M/ Ticket ID:168001\n\n"
    "Ooredoo - New Service\n"
    "Ticket ID : 168001\n"
    "Ticket URL: https://www.ooredoo.mv/webapps/FMS/public/tickets/ticket_info/168001\n"
    "Bandwidth : SuperNet Unlimited 25M\n"
    "Account # : 7001\n"
    "Address: BLD-01-02\n"
    "Customer Name: Fathmath Test\n"
    "Phone : 7912550\n"
    "ONT Contract Status: Signed\n"
    "HDC ONT FSAN:\n"
    "Other info:"
)

OOREDOO_RELOCATION = (
    "Ooredoo - Relocation - BLD-01-02 / Account #: 7001 / 50M/ Ticket ID:168001\n\n"
    "Ooredoo - Relocation\n"
    "Ticket ID : 168001\n"
    "Ticket URL: https://www.ooredoo.mv/webapps/FMS/public/tickets/ticket_info/168001\n"
    "Account # : 7001\n"
    "Bandwidth : SuperNet Unlimited 25M\n"
    "Customer Name: Fathmath Test\n"
    "Phone : 7912550\n"
    "\n"
    "New Address: BLD-01-02\n"
    "HDC ONT FSAN (New):\n"
    "\n"
    "Old Address: OLD-09-09\n"
    "Old SVLAN | CVLAN : <enter Old SVLAN | CVLAN>\n"
    "HDC ONT FSAN (Old): ABC123"
)


def _ticket(**kw):
    base = dict(portal="ooredoo", ticket_id="168001", account="7001", ticket_type="Installation",
                in_znuny=False, znuny_ticket_id=None, completed_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _formatted(text=OOREDOO_NEW, relocation=False, missing=None, ok=True):
    return {"ok": ok, "text": text, "relocation": relocation, "missing": missing or [], "error": None}


class TestResolveType:
    @pytest.mark.parametrize("portal_type,expected", [
        ("Installation", "New Service"),          # not a Znuny Type
        ("Fault", "Fault"),                       # passes through
        ("fault", "Fault"),                       # case-insensitive
        ("Package Change", "Package Change"),
        ("Customer Inquiry", "New Service"),      # Medianet CRM category
        (None, "New Service"),
        ("Relocation", "New Service"),            # portal label alone never makes a Relocation
    ])
    def test_non_relocation(self, portal_type, expected):
        assert zc.resolve_type(portal_type, relocation=False) == expected

    def test_formatter_relocation_wins(self):
        assert zc.resolve_type("Installation", relocation=True) == "Relocation"


class TestRewriteTypeWording:
    def test_title(self):
        assert zc.rewrite_type_wording("Ooredoo - Relocation - A / x", "New Service") == \
            "Ooredoo - New Service - A / x"

    def test_body_first_line_only(self):
        assert zc.rewrite_type_wording("Dhiraagu - Foo\nLine - 2", "Fault") == "Dhiraagu - Fault\nLine - 2"

    def test_unexpected_shape_untouched(self):
        assert zc.rewrite_type_wording("no separator", "Fault") == "no separator"


def test_contract_status_line_removed_without_merging_neighbours():
    assert zc.strip_contract_status_line("a\nONT Contract Status: Signed\nb") == "a\nb"


class TestBuildPlan:
    def test_new_service_payload(self):
        plan = zc.build_plan(_ticket(), _formatted())
        assert plan.can_create
        assert plan.ticket == {
            "Title": "Ooredoo - New Service - BLD-01-02 / Account #: 7001 / 50M/ Ticket ID:168001",
            "Queue": "*Ooredoo", "State": "Open", "PriorityID": 3, "Type": "New Service",
            "CustomerUser": "7001", "Service": "OAN", "SLA": "Residential Normal",
        }
        assert plan.article["Subject"] == plan.ticket["Title"]
        assert plan.article["CommunicationChannel"] == "Phone"
        assert plan.article["SenderType"] == "agent"
        assert plan.article["IsVisibleForCustomer"] == 0
        assert "ONT Contract Status" not in plan.body
        assert plan.dynamic_fields == [{"Name": "ISPTicket", "Value": "168001"}]

    def test_heading_follows_type(self):
        plan = zc.build_plan(_ticket(ticket_type="Fault"), _formatted())
        assert plan.ticket["Type"] == "Fault"
        assert plan.ticket["Title"].startswith("Ooredoo - Fault - ")
        assert plan.body.startswith("Ooredoo - Fault\n")

    def test_article_is_html_with_bold_heading_and_links(self):
        plan = zc.build_plan(_ticket(), _formatted())
        body = plan.article["Body"]
        assert plan.article["ContentType"].startswith("text/html")
        assert body.startswith("<div><b>Ooredoo - New Service</b><br>")
        assert body.count("<b>") == 1                      # only the heading
        for url in re.findall(r"https?://\S+", plan.body):
            assert f'<a href="{html.escape(url)}">' in body

    def test_article_html_escapes_values(self):
        out = zc.article_html("Ooredoo - New Service\nCustomer Name: <b>x</b> & co")
        assert "&lt;b&gt;x&lt;/b&gt; &amp; co" in out and out.count("<b>") == 1

    def test_portal_relocation_without_nocbot_is_new_service_with_note(self):
        plan = zc.build_plan(_ticket(ticket_type="Relocation"), _formatted())
        assert plan.ticket["Type"] == "New Service"
        assert plan.can_create
        assert any("NocBot has no existing service" in n for n in plan.notes)

    def test_relocation_trusted_and_placeholders_blanked(self):
        plan = zc.build_plan(_ticket(ticket_type="Relocation"),
                             _formatted(OOREDOO_RELOCATION, relocation=True))
        assert plan.can_create
        assert plan.ticket["Type"] == "Relocation"
        assert plan.ticket["Title"].startswith("Ooredoo - Relocation - ")
        assert "<enter" not in plan.body
        assert "Old SVLAN | CVLAN : \n" in plan.body
        assert any("Old SVLAN | CVLAN" in n for n in plan.notes)

    def test_relocation_without_old_address_blocked(self):
        text = OOREDOO_RELOCATION.replace("Old Address: OLD-09-09", "Old Address: <enter Old Address>")
        plan = zc.build_plan(_ticket(), _formatted(text, relocation=True))
        assert not plan.can_create
        assert any("old address is unknown" in b for b in plan.blockers)

    @pytest.mark.parametrize("kw,fragment", [
        ({"in_znuny": True, "znuny_ticket_id": "2026120110000123"}, "Already linked"),
        ({"completed_at": "2026-12-01"}, "no longer open"),
        ({"account": ""}, "No account number"),
        ({"portal": "unknown"}, "No Znuny queue"),
    ])
    def test_blockers(self, kw, fragment):
        plan = zc.build_plan(_ticket(**kw), _formatted())
        assert any(fragment in b for b in plan.blockers)

    def test_missing_manual_field_blocks(self):
        plan = zc.build_plan(_ticket(), _formatted(missing=["Order URL ID"]))
        assert any("Order URL ID" in b for b in plan.blockers)

    def test_unformattable_blocks(self):
        plan = zc.build_plan(_ticket(), {"ok": False, "error": "No captured portal data"})
        assert plan.blockers == ["No captured portal data"]


def test_rol_searches_by_display_id():
    assert zc.search_term_for(_ticket(portal="rol", ticket_id="555", account="ROL250141")) == "ROL250141"
    assert zc.search_term_for(_ticket()) == "168001"


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
class FakeZnuny:
    def __init__(self, existing=None, search_error=None, create_error=None, missing_customer=False):
        self.existing = existing or []
        self.search_error = search_error
        self.create_error = create_error
        self.missing_customer = missing_customer   # until a customer creator adds it
        self.created = []

    def find_existing_isp_tickets(self, term, account=None):
        if self.search_error:
            raise self.search_error
        return self.existing

    def create_ticket(self, ticket, article, dynamic_fields):
        if self.missing_customer:
            raise ZnunyCustomerNotFound("TicketCreate.InvalidParameter", "CustomerUser invalid")
        if self.create_error:
            raise self.create_error
        self.created.append((ticket, article, dynamic_fields))
        return {"TicketID": "9001", "TicketNumber": "2026120210000001"}

    def zoom_url(self, ticket_id):
        return f"https://znuny/otrs/index.pl?Action=AgentTicketZoom;TicketID={ticket_id}"

    def clear_cache(self):
        pass


@pytest.fixture
def db_ticket(isolated_db_path):
    db = Database()
    db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="168001", account="7001",
                                          address="BLD-01-02", ticket_type="Installation"))
    return db, db_id


class FakeCustomers:
    """Stands in for ZnunyCustomerCreator (the Agent-UI browser)."""

    def __init__(self, znuny=None, error=None, sticky=False, customer_id="BLD-01-02", lookup_error=None):
        self.znuny, self.error, self.sticky = znuny, error, sticky
        self.customer_id, self.lookup_error = customer_id, lookup_error   # an existing customer user's
        self.calls = []
        self.also_checked = []

    def lookup(self, login):
        if self.lookup_error:
            raise self.lookup_error
        if self.znuny is not None and self.znuny.missing_customer:
            return None
        return {"login": login, "customer_id": self.customer_id}

    def create(self, portal, fields, also_check=None):
        self.calls.append((portal, fields))
        self.also_checked.append(also_check)
        if self.error:
            raise self.error
        if self.znuny is not None and not self.sticky:
            self.znuny.missing_customer = False
        return "https://znuny/otrs/index.pl?Action=AdminCustomerUser"


def _service(db, fake, monkeypatch, formatted=None, customers=None):
    svc = zc.ZnunyCreateService(db, znuny=fake, customers=customers or FakeCustomers(fake))
    monkeypatch.setattr(svc, "_format", lambda t, r: formatted or _formatted())
    return svc


class TestCreate:
    def test_creates_and_links(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny()
        result = _service(db, fake, monkeypatch).create(db_id)
        assert result["ticket_number"] == "2026120210000001"
        assert result["type"] == "New Service"
        assert len(fake.created) == 1
        t = db.get_ticket_by_id(db_id)
        assert t.in_znuny and t.znuny_ticket_id == "2026120210000001"
        assert t.znuny_url.endswith("TicketID=9001")
        assert t.znuny_created_at is not None

    def test_second_create_refused_once_linked(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny()
        svc = _service(db, fake, monkeypatch)
        svc.create(db_id)
        with pytest.raises(zc.CreateBlocked, match="Already linked"):
            svc.create(db_id)
        assert len(fake.created) == 1

    def test_existing_znuny_ticket_is_linked_not_duplicated(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(existing=[{"ticket_number": "2026113010000999", "href": "https://znuny/x"}])
        with pytest.raises(zc.CreateBlocked, match="already has a ticket"):
            _service(db, fake, monkeypatch).create(db_id)
        assert fake.created == []
        t = db.get_ticket_by_id(db_id)
        assert t.in_znuny and t.znuny_ticket_id == "2026113010000999"

    def test_failed_duplicate_check_creates_nothing(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(search_error=ZnunyAPIError("TicketSearch.AuthFail", "no"))
        with pytest.raises(zc.CreateBlocked, match="Could not check Znuny"):
            _service(db, fake, monkeypatch).create(db_id)
        assert fake.created == []
        assert not db.get_ticket_by_id(db_id).in_znuny

    def test_missing_customer_created_then_ticket(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake)
        result = _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert result["customer_created"] is True
        assert len(fake.created) == 1
        portal, fields = customers.calls[0]
        assert portal == "ooredoo"
        assert fields == {"UserFirstname": "7001", "UserLastname": "Fathmath Test", "UserLogin": "7001",
                          "UserEmail": "7001@ooredoo.mv", "UserPhone": "7912550",
                          "UserCustomerID": "BLD-01-02"}
        assert db.get_ticket_by_id(db_id).in_znuny

    def test_edited_customer_id_is_used(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake)
        _service(db, fake, monkeypatch, customers=customers).create(db_id, customer_id="  BLD-01-03 ")
        assert customers.calls[0][1]["UserCustomerID"] == "BLD-01-03"
        assert customers.also_checked == ["BLD-01-02"]   # the ticket's own address still checked

    @pytest.mark.parametrize("missing", [True, False])
    def test_edited_customer_id_is_the_ticket_address(self, db_ticket, monkeypatch, missing):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=missing)
        _service(db, fake, monkeypatch, customers=FakeCustomers(fake, customer_id="H7-18-03")).create(
            db_id, customer_id="H7-18-03")
        ticket, article, _ = fake.created[0]
        assert ticket["Title"].startswith("Ooredoo - New Service - H7-18-03 / Account #: 7001")
        assert article["Subject"] == ticket["Title"]
        assert "<br>Address: H7-18-03<br>" in article["Body"]
        assert "BLD-01-02" not in article["Body"] + ticket["Title"]

    def test_edited_customer_id_keeps_old_address(self):
        plan = zc.build_plan(_ticket(address="BLD-01-02"),
                             _formatted(OOREDOO_RELOCATION, relocation=True), "H7-18-03")
        assert "New Address: H7-18-03\n" in plan.body and "Old Address: OLD-09-09\n" in plan.body
        assert " - H7-18-03 / " in plan.ticket["Title"]

    @pytest.mark.parametrize("customer_id", [None, "", "-", "STORED-1"])
    def test_unedited_customer_id_leaves_ticket_text(self, customer_id):
        plan = zc.build_plan(_ticket(address="STORED-1"), _formatted(), customer_id)
        assert "Address: BLD-01-02\n" in plan.body and " - BLD-01-02 / " in plan.ticket["Title"]

    def test_blank_customer_id_creates_no_customer(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake)
        with pytest.raises(zc.CreateBlocked, match="No CustomerID was entered"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id, customer_id=" ")
        assert customers.calls == [] and fake.created == []

    @pytest.mark.parametrize("customer_id,searched", [
        ("BLD-01-03", ["BLD-01-03", "BLD-01-02"]),
        ("bld-01-02", ["bld-01-02"]),
    ])
    def test_conflict_check_covers_both_addresses(self, monkeypatch, customer_id, searched):
        from services import znuny_customer_service as cs
        seen = []

        class FakeUI:
            def __init__(self, *a): pass
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def address_conflicts(self, address, provider, own):
                seen.append(address)
                return [{"account": "6000", "closed": False}] if address == searched[-1] else []
            def add_customer_user(self, fields):
                raise AssertionError("must not create")

        monkeypatch.setattr(cs, "ZnunyAgentUI", FakeUI)
        with pytest.raises(cs.AddressConflict):
            cs.ZnunyCustomerCreator("u", "a", "b").create(
                "ooredoo", {"UserCustomerID": customer_id, "UserLogin": "7001"}, also_check="BLD-01-02")
        assert seen == searched

    @pytest.mark.parametrize("in_znuny", ["BLD-01-02", "bld-01-02 "])
    def test_existing_customer_at_ticket_address(self, db_ticket, monkeypatch, in_znuny):
        db, db_id = db_ticket
        fake = FakeZnuny()
        _service(db, fake, monkeypatch, customers=FakeCustomers(fake, customer_id=in_znuny)).create(db_id)
        assert len(fake.created) == 1

    @pytest.mark.parametrize("in_znuny", ["H7-18-03", "BLD-01-021", ""])
    def test_existing_customer_at_other_address_blocks(self, db_ticket, monkeypatch, in_znuny):
        db, db_id = db_ticket
        fake = FakeZnuny()
        customers = FakeCustomers(fake, customer_id=in_znuny)
        with pytest.raises(zc.CreateBlocked, match="must match"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert fake.created == [] and customers.calls == []
        assert not db.get_ticket_by_id(db_id).in_znuny

    @pytest.mark.parametrize("edit", [{"customer_id": "H7-18-03"}, {"address": "H7-18-03"}])
    def test_edited_address_is_the_one_compared(self, db_ticket, monkeypatch, edit):
        db, db_id = db_ticket
        fake = FakeZnuny()
        with pytest.raises(zc.CreateBlocked, match="'BLD-01-02'.*'H7-18-03'"):
            _service(db, fake, monkeypatch, customers=FakeCustomers(fake)).create(db_id, **edit)
        _service(db, fake, monkeypatch, customers=FakeCustomers(fake, customer_id="H7-18-03")).create(db_id, **edit)
        assert len(fake.created) == 1

    @pytest.mark.parametrize("in_znuny,ok", [("NEW-1", True), ("OLD-1", True), ("ELSE-1", False)])
    def test_relocating_customer_may_be_at_old_address(self, in_znuny, ok):
        plan = zc.CreatePlan(ticket={"CustomerUser": "7001"}, relocation=True,
                             body="Old Address: OLD-1\nNew Address: NEW-1")
        assert (zc.customer_mismatch(plan, {"customer_id": in_znuny}) == "") is ok

    def test_failed_customer_lookup_creates_nothing(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny()
        customers = FakeCustomers(fake, lookup_error=RuntimeError("login failed"))
        with pytest.raises(zc.CreateBlocked, match="Could not check customer user.*login failed"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert fake.created == [] and customers.calls == []

    def test_existing_customer_znuny_refuses(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(create_error=ZnunyCustomerNotFound("TicketCreate.InvalidParameter", "invalid"))
        customers = FakeCustomers(fake)
        with pytest.raises(zc.CreateBlocked, match="may be set to invalid"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert customers.calls == []

    def test_existing_customer_is_not_created_again(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        customers = FakeCustomers()
        result = _service(db, FakeZnuny(), monkeypatch, customers=customers).create(db_id)
        assert result["customer_created"] is False
        assert customers.calls == []

    def test_address_conflict_creates_nothing(self, db_ticket, monkeypatch):
        from services.znuny_customer_service import AddressConflict
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        conflict = AddressConflict([{"account": "6000", "closed": False, "row": "x", "znuny_url": "u"}])
        with pytest.raises(zc.CreateBlocked, match="under another account.*6000"):
            _service(db, fake, monkeypatch, customers=FakeCustomers(fake, error=conflict)).create(db_id)
        assert fake.created == []
        assert not db.get_ticket_by_id(db_id).in_znuny

    def test_customer_create_failure_reported(self, db_ticket, monkeypatch):
        from services.znuny_customer_service import CustomerCreateFailed
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        err = CustomerCreateFailed("Znuny rejected the new customer user (fields: UserCustomerID).")
        with pytest.raises(zc.CreateBlocked, match="creating it failed.*UserCustomerID"):
            _service(db, fake, monkeypatch, customers=FakeCustomers(fake, error=err)).create(db_id)
        assert fake.created == []

    def test_still_missing_after_create_is_reported_once(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake, sticky=True)
        with pytest.raises(zc.CreateBlocked, match="was created, but Znuny still"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert len(customers.calls) == 1   # retried TicketCreate once, no loop
        assert fake.created == []

    def test_rol_missing_customer_not_created(self, isolated_db_path, monkeypatch):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="rol", ticket_id="555", account="7001",
                                              address="BLD-01-02", ticket_type="Installation"))
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake)
        with pytest.raises(zc.CreateBlocked, match="no customer user '7001'.*portal 'rol'"):
            _service(db, fake, monkeypatch, customers=customers).create(db_id)
        assert customers.calls == []

    def test_blocked_plan_never_reaches_znuny(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(search_error=AssertionError("must not search"))
        with pytest.raises(zc.CreateBlocked, match="Order URL ID"):
            _service(db, fake, monkeypatch, _formatted(missing=["Order URL ID"])).create(db_id)


# --------------------------------------------------------------------------- #
# HTTP layer (ZnunyClient) and endpoint
# --------------------------------------------------------------------------- #
def _client(handler):
    return ZnunyClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))


class TestClientCreateTicket:
    def test_dynamic_field_is_top_level(self):
        sent = {}

        def handler(request):
            sent.update(json.loads(request.content))
            return httpx.Response(200, json={"TicketID": "1", "TicketNumber": "N1", "ArticleID": "2"})

        out = _client(handler).create_ticket({"Title": "t"}, {"Body": "b"}, [{"Name": "ISPTicket", "Value": "1"}])
        assert out["TicketNumber"] == "N1"
        assert sent["DynamicField"] == [{"Name": "ISPTicket", "Value": "1"}]
        assert "DynamicField" not in sent["Ticket"]
        assert sent["UserLogin"] is not None

    def test_unknown_customer_user(self):
        def handler(request):
            return httpx.Response(200, json={"Error": {
                "ErrorCode": "TicketCreate.InvalidParameter",
                "ErrorMessage": "TicketCreate: Ticket->CustomerUser is invalid!"}})

        with pytest.raises(ZnunyCustomerNotFound):
            _client(handler).create_ticket({}, {})

    def test_find_existing_raises_on_search_error(self):
        def handler(request):
            return httpx.Response(200, json={"Error": {"ErrorCode": "TicketSearch.AuthFail", "ErrorMessage": "x"}})

        with pytest.raises(ZnunyAPIError):
            _client(handler).find_existing_isp_tickets("168001", "7001")

    def test_find_existing_matches_whole_token_only(self):
        def handler(request):
            if request.url.path.endswith("/TicketSearch"):
                return httpx.Response(200, json={"TicketID": ["1", "2"]})
            return httpx.Response(200, json={"Ticket": [
                {"TicketID": "1", "TicketNumber": "N1", "Title": "Ooredoo - New Service - A / Ticket ID:168001"},
                {"TicketID": "2", "TicketNumber": "N2", "Title": "Ooredoo - Fault - A / Ticket ID:1680010"},
            ]})

        found = _client(handler).find_existing_isp_tickets("168001", "7001")
        assert [t["ticket_number"] for t in found] == ["N1"]


class TestEndpoint:
    def test_wrong_password_rejected(self, client, isolated_db_path):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        res = client.post(f"/api/tickets/{db_id}/create-in-znuny", headers={"X-Admin-Password": "nope"})
        assert res.status_code == 403

    def test_rule_refusal_is_409(self, client, isolated_db_path):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        db.update_znuny_status(db_id, True, "2026120110000123")
        res = client.post(f"/api/tickets/{db_id}/create-in-znuny", headers={"X-Admin-Password": "admin123"})
        assert res.status_code == 409
        assert "Already linked" in res.json()["message"]

    def test_format_page_renders_button(self, client, isolated_db_path):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        res = client.get(f"/tickets/{db_id}/format")
        assert res.status_code == 200
        assert "Create in Znuny" in res.text


class TestCustomerFields:
    """Same Add Customer User values as the TicketCreator's browser_fallback."""

    def test_portal_conventions(self):
        from services.znuny_customer_service import customer_fields
        d = customer_fields("dhiraagu", "BB1", "Ali", "9607771234", "Addr")
        assert d["UserEmail"] == "BB1@dhiraagu.mv" and d["UserPhone"] == "9607771234"
        o = customer_fields("Ooredoo", "7001", "Ali", "960 7771234", "Addr")
        assert o["UserEmail"] == "7001@ooredoo.mv" and o["UserPhone"] == "7771234"
        m = customer_fields("medianet", "282326", "Ali", "7771234", "Addr")
        assert m["UserEmail"] == "282326@medianet.mv"
        assert m["UserLogin"] == m["UserFirstname"] == "282326"
        assert m["UserLastname"] == "Ali" and m["UserCustomerID"] == "Addr"

    def test_rol_unsupported(self):
        from services.znuny_customer_service import UnsupportedProvider, customer_fields
        with pytest.raises(UnsupportedProvider):
            customer_fields("rol", "ROL1", "Ali", "7771234", "Addr")

    def test_address_conflicts_same_provider_other_account(self):
        from services.znuny_customer_service import conflicts_in_rows
        rows = [
            ("Ticket#1 » Ooredoo - New Service - BLD / Account #: 6000 / 50M", "u1"),
            ("Ticket#2 » Ooredoo - Fault - BLD / Account #: 7001 / 50M", "u2"),       # own account
            ("Ticket#3 » Dhiraagu - New Service - BLD / Service #: BB9/", "u3"),      # other ISP
            ("Ticket#4 » Ooredoo - New Service - BLD / Account #: 6000 / closed", "u4"),  # same account again
        ]
        found = conflicts_in_rows(rows, "Ooredoo", "7001")
        assert [(c["account"], c["znuny_url"]) for c in found] == [("6000", "u1")]

    @pytest.mark.parametrize("stored,body_name,expected", [
        ("Mohamed", "Mohamed Ali Hassan", "Mohamed Ali Hassan"),   # single word -> extracted full name
        ("Fathmath Test", "Fathmath", "Fathmath Test"),            # already full: kept
        ("Mohamed", "Mohamed", "Mohamed"),                         # nothing fuller available
        ("Mohamed", "<enter Customer Name>", "Mohamed"),           # placeholder ignored
        ("", "Aishath Riza", "Aishath Riza"),                      # nothing stored
        (None, "-", ""),
    ])
    def test_last_name_prefers_full_name(self, stored, body_name, expected):
        body = OOREDOO_NEW.split("\n\n", 1)[1].replace("Customer Name: Fathmath Test",
                                                        f"Customer Name: {body_name}")
        assert zc.customer_last_name(stored, body) == expected

    def test_plan_uses_full_name_for_single_word(self):
        formatted = _formatted(OOREDOO_NEW.replace("Fathmath Test", "Mohamed Ali Hassan"))
        plan = zc.build_plan(_ticket(account="40108339", address="BLD-01-02", customer_name="Mohamed"),
                             formatted)
        assert plan.customer["UserFirstname"] == "40108339"
        assert plan.customer["UserLastname"] == "Mohamed Ali Hassan"

    def test_plan_shows_customer_or_why_not(self):
        plan = zc.build_plan(_ticket(address="BLD-01-02", customer_name="Fathmath Test"), _formatted())
        assert plan.customer["UserCustomerID"] == "BLD-01-02"
        no_addr = zc.build_plan(_ticket(address="-", customer_name="X"), _formatted())
        assert no_addr.customer is None and "no address" in no_addr.customer_note
        assert no_addr.customer_id_editable
        typed = zc.build_plan(_ticket(address="-", customer_name="X"), _formatted(), "BLD-9")
        assert typed.customer["UserCustomerID"] == "BLD-9"
        assert no_addr.can_create   # only matters if Znuny turns out to lack the customer

    def test_dialog_lists_customer_values(self, client, isolated_db_path, monkeypatch):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="168001", account="7001",
                                              address="BLD-01-02", customer_name="Fathmath Test"))
        monkeypatch.setattr("controllers.pages.format_ticket_dump", lambda *a, **k: _formatted())
        html = client.get(f"/tickets/{db_id}/format").text
        assert 'id="customerPreview"' in html and "7001@ooredoo.mv" in html
        assert 'id="customerIdInput"' in html and 'value="BLD-01-02"' in html

    def test_endpoint_passes_customer_id(self, client, isolated_db_path, monkeypatch):
        seen = []
        monkeypatch.setattr(zc.ZnunyCreateService, "create",
                            lambda self, *a: seen.append(a) or {"ticket_number": "N1"})
        headers = {"X-Admin-Password": "admin123"}
        url = "/api/tickets/5/create-in-znuny"
        assert client.post(url, headers=headers, json={"customer_id": "BLD-9"}).status_code == 200
        assert client.post(url, headers=headers, json={}).status_code == 200
        assert client.post(url, headers=headers).status_code == 200
        assert client.post(url, headers=headers, json={"address": "H7"}).status_code == 200
        assert seen == [(5, None, "BLD-9", None), (5, None, None, None), (5, None, None, None),
                        (5, None, None, "H7")]


class TestEditedAddress:
    """The Address field on the formatted-ticket page (?address=)."""

    @pytest.fixture
    def page(self, client, isolated_db_path, monkeypatch):
        db_id, _, _ = Database().upsert_ticket(Ticket(
            portal="ooredoo", ticket_id="168001", account="7001", address="BLD-01-02",
            customer_name="Fathmath Test"))

        def get(text=OOREDOO_NEW, as_relocation=False, **params):
            monkeypatch.setattr("controllers.pages.format_ticket_dump",
                                lambda *a, **k: _formatted(text, as_relocation))
            res = client.get(f"/tickets/{db_id}/format", params=params)
            assert res.status_code == 200
            return res.text
        return get

    @staticmethod
    def _block(page_html):
        return html.unescape(re.search(r'<pre class="block" id="block">(.*?)</pre>', page_html, re.S).group(1))

    def test_page_uses_typed_address_everywhere(self, page):
        out = page(address=" H7-18-03 ")
        assert self._block(out) == OOREDOO_NEW.replace("BLD-01-02", "H7-18-03")
        copied = re.search(r'id="htmlBlock"[^>]*>(.*?)</div>', out, re.S).group(1)
        assert "Address: H7-18-03" in copied and "BLD-01-02" not in copied
        assert 'id="customerIdPreview">H7-18-03<' in out
        assert 'const editedAddress = "H7-18-03"' in out
        assert "From the portal: BLD-01-02." in out

    @pytest.mark.parametrize("address", ["", "-", "BLD-01-02"])
    def test_blank_or_same_address_changes_nothing(self, page, address):
        out = page(address=address)
        assert self._block(out) == OOREDOO_NEW and 'id="addressEdited"' not in out

    def test_relocation_keeps_old_address_and_edit(self, page):
        out = page(OOREDOO_RELOCATION, True, address="H7 & 3", relocation="1")
        assert "New Address: H7 & 3\n" in self._block(out) and "Old Address: OLD-09-09\n" in self._block(out)
        assert "?relocation=0&address=H7%20%26%203" in html.unescape(out)

    def test_typed_address_is_escaped(self, page):
        out = page(address='"><script>alert(1)</script>')
        assert "<script>alert(1)" not in out

    def test_missing_address_can_be_filled_in(self, page):
        out = page(OOREDOO_NEW.replace("BLD-01-02", ""), address="H7-18-03")
        assert self._block(out) == OOREDOO_NEW.replace("BLD-01-02", "H7-18-03")
        assert 'id="missingFieldsWarning"' not in out

    def test_create_sends_typed_address(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(missing_customer=True)
        customers = FakeCustomers(fake)
        _service(db, fake, monkeypatch, customers=customers).create(db_id, address="H7-18-03")
        ticket, article, _ = fake.created[0]
        assert " - H7-18-03 / " in ticket["Title"] and "Address: H7-18-03<" in article["Body"]
        assert customers.calls[0][1]["UserCustomerID"] == "H7-18-03"
        assert customers.also_checked == ["BLD-01-02"]
        assert db.get_ticket_by_id(db_id).address == "BLD-01-02"

    def test_customer_id_wins_over_typed_address(self):
        plan = zc.build_plan(_ticket(address="BLD-01-02"), zc.with_address(_formatted(), "H7-18-03"),
                             "BLD-01-02", "H7-18-03")
        assert "Address: BLD-01-02\n" in plan.body


class TestSignedInAdmin:
    """A signed-in admin (cookie from /api/admin/login) isn't asked for the
    password again on the formatted-ticket page."""

    @pytest.fixture(autouse=True)
    def _fresh_sessions(self):
        from services import admin_session
        admin_session.revoke_all()
        yield
        admin_session.revoke_all()

    def _linked_ticket(self):
        # Already linked, so a request that gets past auth stops at the 409
        # rule refusal and never reaches Znuny.
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        db.update_znuny_status(db_id, True, "2026120110000123")
        return db_id

    def _login(self, client, password="admin123"):
        return client.post("/api/admin/login", json={"password": password})

    def test_cookie_replaces_password(self, client, isolated_db_path):
        db_id = self._linked_ticket()
        assert self._login(client).json()["success"]
        res = client.post(f"/api/tickets/{db_id}/create-in-znuny")
        assert res.status_code == 409

    def test_no_cookie_no_password_rejected(self, client, isolated_db_path):
        db_id = self._linked_ticket()
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 403

    def test_failed_login_sets_no_cookie(self, client, isolated_db_path):
        db_id = self._linked_ticket()
        assert not self._login(client, "wrong").json()["success"]
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 403

    def test_forged_cookie_rejected(self, client, isolated_db_path):
        from services import admin_session
        db_id = self._linked_ticket()
        client.cookies.set(admin_session.COOKIE_NAME, "made-up")
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 403

    def test_logout_revokes(self, client, isolated_db_path):
        db_id = self._linked_ticket()
        self._login(client)
        client.post("/api/admin/logout")
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 403

    def test_password_change_signs_out_other_browsers(self, client, isolated_db_path):
        from services import admin_session
        db_id = self._linked_ticket()
        self._login(client)
        other = client.cookies.get(admin_session.COOKIE_NAME)
        client.post("/api/admin/change-password",
                    json={"current_password": "admin123", "new_password": "newpass"})
        assert not admin_session.is_valid(other)
        # The browser that made the change stays signed in.
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 409

    def test_sign_in_survives_restart(self, client, isolated_db_path):
        import importlib
        from services import admin_session
        db_id = self._linked_ticket()
        self._login(client)
        importlib.reload(admin_session)   # fresh process state; only the DB remains
        assert client.post(f"/api/tickets/{db_id}/create-in-znuny").status_code == 409

    def test_db_holds_no_usable_token(self, client, isolated_db_path):
        from services import admin_session
        self._login(client)
        token = client.cookies.get(admin_session.COOKIE_NAME)
        assert token not in (Database().get_setting(admin_session.SETTING_KEY) or "")

    def test_session_endpoint(self, client, isolated_db_path):
        assert client.get("/api/admin/session").json() == {"signed_in": False}
        self._login(client)
        assert client.get("/api/admin/session").json() == {"signed_in": True}
        client.post("/api/admin/logout")
        assert client.get("/api/admin/session").json() == {"signed_in": False}

    def test_page_knows_admin_is_signed_in(self, client, isolated_db_path):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        assert "let signedIn = false" in client.get(f"/tickets/{db_id}/format").text
        self._login(client)
        assert "let signedIn = true" in client.get(f"/tickets/{db_id}/format").text


class TestFormatterValidationsRemoved:
    """The atoll/street-zone rules and the Znuny address (CustomerID) check
    are off in this app; the account check (possible relocation) stays."""

    DUMP = "\n".join(["Ticket ID", "", "168001", "Ticket Type", "", "Installation",
                      "Account Number", "", "40102206", "Street", "",
                      "CUSTOMER INSTALLATION ADDRESS", "Address", "", "-", "Atoll", "", "K."])

    def test_no_address_warnings_and_relocation_hint_kept(self, monkeypatch):
        from utils import ticket_formatter

        class StubZnuny:
            def verify_address(self, _):
                raise AssertionError("address check must not run")

            def account_exists(self, _):
                return True

        monkeypatch.setattr(ticket_formatter, "_get_znuny", lambda: StubZnuny())
        monkeypatch.setattr(ticket_formatter, "_get_nocbot", lambda: None)
        out = ticket_formatter.format_ticket_dump(self.DUMP, "ooredoo")
        assert out["ok"]
        assert not any(w.startswith(("Atoll", "Street/zone", "Address")) for w in out["warnings"])
        assert out["relocation_possible"] is True


class TestRequiredFields:
    def test_complete_ooredoo_body_has_none_missing(self):
        _, body = zc.split_formatted(OOREDOO_NEW)
        assert zc.missing_required_fields("ooredoo", body) == []

    def test_relocation_new_address_counts(self):
        _, body = zc.split_formatted(OOREDOO_RELOCATION)
        assert zc.missing_required_fields("ooredoo", body) == []

    @pytest.mark.parametrize("line,replacement,name", [
        ("Phone : 7912550", "Phone : ", "Phone"),
        ("Customer Name: Fathmath Test", "", "Customer Name"),
        ("Bandwidth : SuperNet Unlimited 25M", "Bandwidth :", "Bandwidth"),
        ("Address: BLD-01-02", "Address: -", "Address"),
        ("ticket_info/168001", "ticket_info/", "Ticket URL"),
        ("Account # : 7001", "Account # : <enter Account #>", "Account #"),
    ])
    def test_missing_field_blocks_create(self, line, replacement, name):
        plan = zc.build_plan(_ticket(), _formatted(OOREDOO_NEW.replace(line, replacement)))
        assert plan.missing_fields == [name]
        assert not plan.can_create
        assert any(name in b for b in plan.blockers)

    def test_dhiraagu_labels(self):
        body = ("Dhiraagu - New Service\nOrder ID : 0129530729\n"
                "Order URL: https://afas.dhiraagu.com.mv/orders/hdc/12856?activeRelationManager=notes\n"
                "Service # : BB20052084\nAddress: X-1\nCustomer Name: A\nPhone : 7000000\n"
                "Service Profile : ")
        assert zc.missing_required_fields("dhiraagu", body) == ["Service Profile"]

    def test_medianet_ticket_hash_and_no_bandwidth(self):
        body = ("Medianet - New Service\nTicket # : 123\nTicket URL: https://app.crm.com/x/abc\n"
                "Account # : 7610\nAddress: Y-2\nCustomer Name: B\nPhone : 7111111")
        assert zc.missing_required_fields("medianet", body) == []

    def test_page_warns_everyone(self, client, isolated_db_path):
        db = Database()
        db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7"))
        db.set_ticket_raw_dump(db_id, "Ticket ID\n\n1\nAccount Number\n\n7")
        res = client.get(f"/tickets/{db_id}/format")
        assert 'id="missingFieldsWarning"' in res.text
        assert "Customer Name" in res.text


class TestCreationCredentials:
    @pytest.fixture(autouse=True)
    def _config_reads_test_db(self, isolated_db_path, monkeypatch):
        # config.py reads settings from $DATABASE_PATH (not Config.DATABASE_PATH),
        # so point it at this test's DB or it reads the real local config.
        monkeypatch.setenv("DATABASE_PATH", isolated_db_path)
        for key in ("ZNUNY_USERNAME", "ZNUNY_PASSWORD", "ZNUNY_CREATE_USERNAME", "ZNUNY_CREATE_PASSWORD"):
            monkeypatch.delenv(key, raising=False)

    def _capture(self):
        sent = []

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"TicketID": "1", "TicketNumber": "N1"})
        return sent, handler

    def test_dedicated_account_used_for_create(self, isolated_db_path):
        Database().set_config_settings({"ZNUNY_USERNAME": "syncbot", "ZNUNY_PASSWORD": "s",
                                        "ZNUNY_CREATE_USERNAME": "writerbot", "ZNUNY_CREATE_PASSWORD": "w"})
        sent, handler = self._capture()
        _client(handler).create_ticket({"Title": "t"}, {"Body": "b"})
        assert (sent[0]["UserLogin"], sent[0]["Password"]) == ("writerbot", "w")

    def test_search_still_uses_sync_account(self, isolated_db_path):
        Database().set_config_settings({"ZNUNY_USERNAME": "syncbot", "ZNUNY_PASSWORD": "s",
                                        "ZNUNY_CREATE_USERNAME": "writerbot", "ZNUNY_CREATE_PASSWORD": "w"})
        sent = []

        def handler(request):
            sent.append(json.loads(request.content))
            return httpx.Response(200, json={"TicketID": []})
        _client(handler).ticket_search_strict(Title="*1*")
        assert sent[0]["UserLogin"] == "syncbot"

    def test_falls_back_to_sync_account_when_incomplete(self, isolated_db_path):
        Database().set_config_settings({"ZNUNY_USERNAME": "syncbot", "ZNUNY_PASSWORD": "s",
                                        "ZNUNY_CREATE_USERNAME": "writerbot", "ZNUNY_CREATE_PASSWORD": ""})
        sent, handler = self._capture()
        _client(handler).create_ticket({"Title": "t"}, {"Body": "b"})
        assert (sent[0]["UserLogin"], sent[0]["Password"]) == ("syncbot", "s")

    def test_config_masks_creation_password(self, isolated_db_path):
        from services.config_service import ConfigService
        ConfigService().update_config({"ZNUNY_CREATE_USERNAME": "writerbot",
                                       "ZNUNY_CREATE_PASSWORD": "secret"})
        cfg = ConfigService().get_config(mask_passwords=True)
        assert cfg["ZNUNY_CREATE_USERNAME"] == "writerbot"
        assert cfg["ZNUNY_CREATE_PASSWORD"] == "********"
        assert "ZNUNY_CREATE_PASSWORD" in ConfigService().get_all_keys()
