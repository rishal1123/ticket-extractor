"""Tests for the admin "Create in Znuny" feature (services/znuny_create_service.py).

The rules mirror the Znuny_API_TicketCreator project's ticket_fields.py and
approve flow; these pin them so the two can't silently drift.
"""

import json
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
        assert "ONT Contract Status" not in plan.article["Body"]
        assert plan.dynamic_fields == [{"Name": "ISPTicket", "Value": "168001"}]

    def test_heading_follows_type(self):
        plan = zc.build_plan(_ticket(ticket_type="Fault"), _formatted())
        assert plan.ticket["Type"] == "Fault"
        assert plan.ticket["Title"].startswith("Ooredoo - Fault - ")
        assert plan.article["Body"].startswith("Ooredoo - Fault\n")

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
        assert "<enter" not in plan.article["Body"]
        assert "Old SVLAN | CVLAN : \n" in plan.article["Body"]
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
    def __init__(self, existing=None, search_error=None, create_error=None):
        self.existing = existing or []
        self.search_error = search_error
        self.create_error = create_error
        self.created = []

    def find_existing_isp_tickets(self, term, account=None):
        if self.search_error:
            raise self.search_error
        return self.existing

    def create_ticket(self, ticket, article, dynamic_fields):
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


def _service(db, fake, monkeypatch, formatted=None):
    svc = zc.ZnunyCreateService(db, znuny=fake)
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

    def test_missing_customer_user_reported(self, db_ticket, monkeypatch):
        db, db_id = db_ticket
        fake = FakeZnuny(create_error=ZnunyCustomerNotFound("TicketCreate.InvalidParameter", "CustomerUser"))
        with pytest.raises(zc.CreateBlocked, match="no customer user '7001'"):
            _service(db, fake, monkeypatch).create(db_id)
        assert not db.get_ticket_by_id(db_id).in_znuny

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
