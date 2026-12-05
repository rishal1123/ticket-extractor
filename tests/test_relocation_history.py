"""Relocation old-service fields filled from the customer's earlier Znuny tickets."""

from services import relocation_history as rh

NEW_SERVICE_BODY = (
    "Ooredoo - New Service\n"
    "Ticket ID : 151985\n"
    "Ticket URL:\n[1]https://www.ooredoo.mv/webapps/FMS/public/tickets/ticket_info/151985\n"
    "Account # : 40097638\n"
    "Address: MACL-A-02-04\n"
    "Customer Name: Ajulaan Abdul Hannaan\n"
    "HDC ONT FSAN:\xa0D020B4\n"            # Znuny's &nbsp; after the colon
)
RELOCATION_BODY = (
    "Dhiraagu - Relocation\n"
    "Service # : BB20711035\n\n"
    "New Address: UD-02-15-06\n"
    "New SVLAN / CVLAN: 1119 | 61\n"
    "HDC ONT FSAN (New): E87724\n\n"
    "Old Address: DH-15-02-08\n"
    "Previous SVLAN / CVLAN: 1125 / 65\n"
    "ONT FSAN (Old): D89542\n"
)


class TestParse:
    def test_new_service(self):
        assert rh.parse_service_fields(NEW_SERVICE_BODY) == {
            "old_address": "MACL-A-02-04", "old_svlan": "", "old_cvlan": "", "old_fsan": "D020B4"}

    def test_relocation_uses_the_new_side(self):
        assert rh.parse_service_fields(RELOCATION_BODY) == {
            "old_address": "UD-02-15-06", "old_svlan": "1119", "old_cvlan": "61", "old_fsan": "E87724"}

    def test_placeholders_and_junk_are_blank(self):
        body = ("Address: <enter Address>\nSVLAN | CVLAN: 1123 | 0\nHDC ONT FSAN: ONT Photo\n")
        assert rh.parse_service_fields(body) == dict.fromkeys(rh.FIELDS, "")

    def test_empty_value_does_not_swallow_the_next_line(self):
        body = "HDC ONT FSAN:\nOther info: x\nAddress: H01-01-01\n"
        out = rh.parse_service_fields(body)
        assert out["old_fsan"] == "" and out["old_address"] == "H01-01-01"


def ticket(tid, number, created, type_="New Service", title="", body="", customer_id=""):
    return {"TicketID": tid, "TicketNumber": number, "Created": created, "Type": type_,
            "Title": title, "CustomerID": customer_id,
            "Article": [{"ArticleNumber": 1, "Body": body}] if body is not None else []}


class FakeZnuny:
    def __init__(self, tickets, fail=False):
        self.tickets, self.fail, self.searches = tickets, fail, []

    def ticket_search_strict(self, **criteria):
        self.searches.append(criteria)
        if self.fail:
            raise RuntimeError("down")
        return [t["TicketID"] for t in self.tickets]

    def _ticket_get(self, ids, with_articles=False):
        assert with_articles
        return [t for t in self.tickets if t["TicketID"] in ids]


class TestPreviousService:
    def test_newest_earlier_service_somewhere_else(self):
        z = FakeZnuny([
            ticket("1", "2026020228000053", "2026-02-02 04:39:00", body=NEW_SERVICE_BODY),
            ticket("2", "2026050528000001", "2026-05-05 10:00:00", type_="Fault", body="Address: X-1"),
            ticket("3", "2026120328000096", "2026-12-03 04:56:40", type_="Relocation",
                   title="Ooredoo - Relocation - MWSC-A-08-06 / Account #: 40097638 / Ticket ID:178137",
                   body="New Address: MWSC-A-08-06\n"),
        ])
        out = rh.previous_service(z, "40097638", new_address="MWSC-A-08-06", own_ticket_id="178137")
        assert out["old_address"] == "MACL-A-02-04" and out["old_fsan"] == "D020B4"
        assert out["source"] == "2026020228000053"
        assert z.searches == [{"CustomerUserLogin": "40097638"}]

    def test_ticket_at_the_new_address_is_not_an_old_service(self):
        z = FakeZnuny([ticket("1", "N1", "2026-12-03", body="Address: H09-11-19\n")])
        assert rh.previous_service(z, "110142", new_address="h09-11-19") is None

    def test_customer_id_when_the_body_has_no_address(self):
        z = FakeZnuny([ticket("1", "N1", "2026-01-01", body="HDC ONT FSAN: ABC123\n", customer_id="H01-02-03")])
        assert rh.previous_service(z, "7001", new_address="H09-09-09")["old_address"] == "H01-02-03"

    def test_znuny_failure_is_no_data(self):
        assert rh.previous_service(FakeZnuny([], fail=True), "7001") is None

    def test_no_account_no_search(self):
        z = FakeZnuny([])
        assert rh.previous_service(z, "  ") is None and z.searches == []


class FakeNocBot:
    def __init__(self, data):
        self.data = data

    def lookup_relocation_data(self, account):
        return self.data


HISTORY = [ticket("1", "2026020228000053", "2026-02-01 20:30:00", body=NEW_SERVICE_BODY)]


class TestRelocationLookup:
    def test_complete_nocbot_answer_skips_znuny(self):
        full = {"old_address": "A-1", "old_svlan": "1", "old_cvlan": "2", "old_fsan": "F1"}
        z = FakeZnuny(HISTORY)
        lk = rh.RelocationLookup(FakeNocBot(full), z, new_address="N-1")
        assert lk.lookup_relocation_data("40097638") == full
        assert z.searches == [] and lk.filled_from == ""

    def test_znuny_fills_when_nocbot_has_nothing(self):
        lk = rh.RelocationLookup(FakeNocBot(None), FakeZnuny(HISTORY), new_address="MWSC-A-08-06")
        out = lk.lookup_relocation_data("40097638")
        assert out == {"old_address": "MACL-A-02-04", "old_svlan": "", "old_cvlan": "", "old_fsan": "D020B4"}
        assert lk.filled_from == "2026020228000053" and lk.filled == ["old_address", "old_fsan"]

    def test_znuny_fills_only_the_blanks_at_the_same_place(self):
        partial = {"old_address": "macl-a-02-04", "old_svlan": "110", "old_cvlan": "457", "old_fsan": ""}
        lk = rh.RelocationLookup(FakeNocBot(partial), FakeZnuny(HISTORY), new_address="MWSC-A-08-06")
        out = lk.lookup_relocation_data("40097638")
        assert out["old_address"] == "macl-a-02-04" and out["old_svlan"] == "110"
        assert out["old_fsan"] == "D020B4" and lk.filled == ["old_fsan"]

    def test_different_places_are_not_mixed(self):
        partial = {"old_address": "Z-9", "old_svlan": "", "old_cvlan": "", "old_fsan": ""}
        lk = rh.RelocationLookup(FakeNocBot(partial), FakeZnuny(HISTORY), new_address="MWSC-A-08-06")
        assert lk.lookup_relocation_data("40097638") == partial and lk.filled == []

    def test_nocbot_showing_the_new_address_is_ignored(self):
        moved = {"old_address": "MWSC-A-08-06", "old_svlan": "1", "old_cvlan": "2", "old_fsan": "F"}
        lk = rh.RelocationLookup(FakeNocBot(moved), FakeZnuny(HISTORY), new_address="MWSC-A-08-06")
        assert lk.lookup_relocation_data("40097638")["old_address"] == "MACL-A-02-04"

    def test_nothing_anywhere(self):
        lk = rh.RelocationLookup(FakeNocBot(None), FakeZnuny([]), new_address="N-1")
        assert lk.lookup_relocation_data("40097638") is None


def test_formatter_fills_and_notes_the_source(monkeypatch):
    """End to end through format_ticket_dump: a portal 'Relocation' NocBot knows
    nothing about is formatted as one from the Znuny history, with a note."""
    from utils import ticket_formatter as tf
    monkeypatch.setattr(tf, "_get_nocbot", lambda: FakeNocBot(None))     # NocBot: no such account
    monkeypatch.setattr(tf, "_get_znuny", lambda: type("Z", (FakeZnuny,), {
        "verify_address": lambda s, a: None, "account_exists": lambda s, a: True})(HISTORY))
    dump = "\n".join(["Ticket ID", "", "178137", "Ticket Type", "", "Relocation",
                      "Account Number", "", "40097638", "Address", "", "MWSC-A-08-06"])
    out = tf.format_ticket_dump(dump, "ooredoo", {}, ticket_type="Relocation",
                                new_address="MWSC-A-08-06", own_ticket_id="178137")
    assert out["relocation"] is True, out
    assert "Old Address: MACL-A-02-04" in out["text"]
    assert "HDC ONT FSAN (Old): D020B4" in out["text"]
    assert "<enter Old SVLAN | CVLAN>" in out["text"]            # history had no VLAN
    # The footnote is for the format page only, never part of the ticket
    # (text/html feed Copy and Create in Znuny). The source date is in Maldives
    # time: Znuny's 2026-02-01 20:30 UTC is 02 Feb at +05:00.
    assert out["footnote"] == (
        "Note: Account 40097638 was not found in NocBot. The old service details were taken "
        "from the previous ticket #2026020228000053 dated 02 Feb 2026.")
    assert "NocBot" not in out["text"] and "NocBot" not in out["html"]


def test_footnote_is_on_the_page_but_not_in_the_ticket(monkeypatch, client, isolated_db_path):
    """The format page shows the note under the ticket; the ticket block
    (what Copy takes) and the Create in Znuny article don't contain it."""
    from database import Database
    from models.ticket import Ticket
    from services import znuny_create_service as zc
    from utils import ticket_formatter as tf
    monkeypatch.setattr(tf, "_get_nocbot", lambda: FakeNocBot(None))
    monkeypatch.setattr(tf, "_get_znuny", lambda: type("Z", (FakeZnuny,), {
        "verify_address": lambda s, a: None, "account_exists": lambda s, a: True})(HISTORY))
    dump = "\n".join(["Ticket ID", "", "178137", "Ticket Type", "", "Relocation",
                      "Account Number", "", "40097638", "Address", "", "MWSC-A-08-06"])
    db = Database()
    db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="178137", account="40097638",
                                          address="MWSC-A-08-06", customer_name="A", ticket_type="Relocation"))
    db.set_ticket_raw_dump(db_id, dump)

    page = client.get(f"/tickets/{db_id}/format").text
    block = page.split('id="block">', 1)[1].split("</pre>", 1)[0]
    assert "Old Address: MACL-A-02-04" in block and "NocBot" not in block
    footnote = page.split('id="formatFootnote">', 1)[1].split("</p>", 1)[0]
    assert "Account 40097638 was not found in NocBot" in footnote and "dated 02 Feb 2026" in footnote

    _, plan = zc.ZnunyCreateService().plan_for(db_id)       # what Create in Znuny would send
    assert plan.ticket["Type"] == "Relocation"
    assert "Old Address: MACL-A-02-04" in plan.body
    assert "NocBot" not in plan.body and "NocBot" not in plan.article["Body"]


class TestFootnote:
    def lookup(self, nocbot_data, nocbot=True):
        lk = rh.RelocationLookup(FakeNocBot(nocbot_data) if nocbot else None, FakeZnuny(HISTORY),
                                 new_address="MWSC-A-08-06")
        lk.lookup_relocation_data("40097638")
        return lk

    def test_not_in_nocbot(self):
        assert self.lookup(None).footnote() == (
            "Note: Account 40097638 was not found in NocBot. The old service details were taken "
            "from the previous ticket #2026020228000053 dated 02 Feb 2026.")

    def test_partly_in_nocbot(self):
        partial = {"old_address": "MACL-A-02-04", "old_svlan": "110", "old_cvlan": "457", "old_fsan": ""}
        assert self.lookup(partial).footnote() == (
            "Note: The old FSAN for account 40097638 was not found in NocBot and was taken "
            "from the previous ticket #2026020228000053 dated 02 Feb 2026.")

    def test_nocbot_only_at_the_new_address(self):
        moved = {"old_address": "MWSC-A-08-06", "old_svlan": "1", "old_cvlan": "2", "old_fsan": "F"}
        assert self.lookup(moved).footnote().startswith(
            "Note: NocBot only has account 40097638 at the new address. The old service details")

    def test_nocbot_not_configured(self):
        assert self.lookup(None, nocbot=False).footnote().startswith(
            "Note: NocBot could not be checked for account 40097638.")

    def test_nothing_from_znuny_no_footnote(self):
        full = {"old_address": "A-1", "old_svlan": "1", "old_cvlan": "2", "old_fsan": "F1"}
        assert self.lookup(full).footnote() == ""

    def test_undated_source(self):
        lk = rh.RelocationLookup(None, FakeZnuny([ticket("1", "N1", "", body=NEW_SERVICE_BODY)]),
                                 new_address="X-1")
        lk.lookup_relocation_data("7001")
        assert lk.footnote().endswith("taken from the previous ticket #N1.")
