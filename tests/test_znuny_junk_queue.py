"""A Znuny ticket in the Junk queue must not mark its ISP ticket as created."""

from types import SimpleNamespace

import pytest

from database import Database, now_maldives
from models.ticket import Ticket
from services.znuny_service import ZnunyService
from znuny_client import ZnunyClient, is_junk_queue

TITLE = "Ooredoo - New Service - BLD-01-02 / Account #: 7001 / 50M/ Ticket ID:168001"


def _znuny_ticket(tid, queue):
    return {"TicketID": tid, "TicketNumber": f"N{tid}", "Title": TITLE, "Queue": queue,
            "State": "Open", "Created": "2026-12-01 05:00:00"}


def _client(monkeypatch, tickets, open_tickets=()):
    client = ZnunyClient()
    monkeypatch.setattr(client, "get_open_tickets",
                        lambda **k: [client._ticket_to_summary(t) for t in open_tickets])
    ids = [t["TicketID"] for t in tickets]
    monkeypatch.setattr(client, "_ticket_search", lambda **k: ids)
    monkeypatch.setattr(client, "ticket_search_strict", lambda **k: ids)
    monkeypatch.setattr(client, "_ticket_get", lambda i, with_articles=False: list(tickets))
    return client


@pytest.fixture
def linked(isolated_db_path):
    db = Database()
    db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="168001", account="7001"))
    db.update_znuny_status(db_id, True, "N1")
    db.update_znuny_details(db_id, znuny_created_at=now_maldives(), znuny_created_by="Ali", znuny_url="u")
    db.upsert_znuny_article(db_id, "N1", 1, "Ali", "Phone", "s", body="b")
    return db, db_id


def _details(queue):
    return SimpleNamespace(queue=queue, created_at=now_maldives(), created_by="Ali", address="",
                           znuny_url="u", articles=[], state="Open", priority="", owner="")


def _service(db, queue, found=(False, None)):
    svc = ZnunyService(db)
    svc._znuny_client = SimpleNamespace(
        get_ticket_details=lambda *a, **k: _details(queue),
        check_ticket_sync=lambda term: found)
    return svc


def test_is_junk_queue():
    assert is_junk_queue("Junk") and is_junk_queue(" junk ")
    assert not any(is_junk_queue(q) for q in ("*Ooredoo", "", None, "Junk Review"))


def test_searches_skip_junk(monkeypatch):
    junk = _znuny_ticket("1", "Junk")
    client = _client(monkeypatch, [junk], open_tickets=[junk])
    assert client.check_ticket_sync("168001") == (False, None)
    assert client.search_closed_by_account("7001", "168001") == []
    assert client.find_existing_isp_tickets("168001", "7001") == []


def test_searches_prefer_the_real_ticket(monkeypatch):
    junk, real = _znuny_ticket("1", "Junk"), _znuny_ticket("2", "*Ooredoo")
    client = _client(monkeypatch, [junk, real], open_tickets=[junk])
    assert client.check_ticket_sync("168001") == (True, "N2")
    assert [t["ticket_number"] for t in client.search_closed_by_account("7001", "168001")] == ["N2"]
    assert [t["ticket_number"] for t in client.find_existing_isp_tickets("168001", "7001")] == ["N2"]


def test_linked_ticket_moved_to_junk_is_unlinked(linked):
    db, db_id = linked
    result = _service(db, "Junk").quick_isp_znuny_check()
    assert result["refreshed"] == 0
    t = db.get_ticket_by_id(db_id)
    assert not t.in_znuny
    assert (t.znuny_ticket_id, t.znuny_created_at, t.znuny_created_by, t.znuny_url) == (None,) * 4
    assert db.get_znuny_articles(ticket_id=db_id) == []
    assert db.get_sync_status_counts()["not_in_znuny"] == 1


def test_other_queue_stays_linked(linked):
    db, db_id = linked
    assert _service(db, "*Ooredoo").sync_ticket_details(db_id)["success"]
    assert db.get_ticket_by_id(db_id).znuny_ticket_id == "N1"


def test_manual_check_relinks_to_the_real_ticket(linked):
    db, db_id = linked
    assert _service(db, "Junk", found=(True, "N2")).check_ticket_in_znuny(db_id)["in_znuny"]
    t = db.get_ticket_by_id(db_id)
    assert t.znuny_ticket_id == "N2" and t.znuny_created_by is None


def test_unlink_ignores_a_newer_link(linked):
    db, db_id = linked
    assert db.unlink_znuny_ticket(db_id, "N-old") is False
    assert db.get_ticket_by_id(db_id).in_znuny


def test_full_sync_does_not_link_open_junk_ticket(isolated_db_path, monkeypatch):
    db = Database()
    db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="168001", account="7001"))
    junk = {**_znuny_ticket("1", "Junk"), "Article": []}
    svc = ZnunyService(db)
    svc._znuny_client = _client(monkeypatch, [junk], open_tickets=[junk])
    monkeypatch.setattr(svc, "_sync_by_creators", lambda results: set())
    assert svc.sync_all_site_visits()["errors"] == 0
    assert not db.get_ticket_by_id(db_id).in_znuny
