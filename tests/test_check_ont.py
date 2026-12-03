"""POST /api/tickets/{id}/check-ont -- the on-demand ONT-in-SMX button."""

import pytest

from database import Database
from models.ticket import Ticket
from services import nocbot_service


@pytest.fixture
def nocbot(monkeypatch):
    """NocBot configured, with check_ont answering from `answers` by address."""
    answers = {}
    calls = []
    monkeypatch.setattr(nocbot_service.Config, "get_nocbot_url", staticmethod(lambda: "https://nocbot"))
    monkeypatch.setattr(nocbot_service.Config, "get_nocbot_api_key", staticmethod(lambda: "key"))

    def fake_check(self, address):
        calls.append(address)
        return answers.get(address)

    monkeypatch.setattr(nocbot_service.NocBotService, "check_ont", fake_check)
    return answers, calls


def _ticket(address="BLD-01-02"):
    db = Database()
    db_id, _, _ = db.upsert_ticket(Ticket(portal="ooredoo", ticket_id="1", account="7", address=address))
    return db, db_id


@pytest.mark.parametrize("answer,message", [
    (True, "ONT confirmed in SMX."),
    (False, "ONT not found in SMX."),
    (None, "inconclusive"),
])
def test_check_saves_and_reports(client, isolated_db_path, nocbot, answer, message):
    answers, calls = nocbot
    answers["BLD-01-02"] = answer
    db, db_id = _ticket()
    data = client.post(f"/api/tickets/{db_id}/check-ont").json()
    assert data["ont_exists"] is answer
    assert message in data["message"]
    assert data["address"] == "BLD-01-02"
    assert calls == ["BLD-01-02"]
    status = db.get_ont_status(db_id)
    assert status["ont_exists"] is answer and status["ont_checked_at"] is not None


def test_not_configured(client, isolated_db_path, monkeypatch):
    monkeypatch.setattr(nocbot_service.Config, "get_nocbot_url", staticmethod(lambda: ""))
    _, db_id = _ticket()
    data = client.post(f"/api/tickets/{db_id}/check-ont").json()
    assert data["ont_exists"] is None and "isn't configured" in data["message"]


def test_no_address(client, isolated_db_path, nocbot):
    _, calls = nocbot
    _, db_id = _ticket(address=None)
    data = client.post(f"/api/tickets/{db_id}/check-ont").json()
    assert "no address" in data["message"] and calls == []


def test_unknown_ticket(client, isolated_db_path, nocbot):
    assert client.post("/api/tickets/999999/check-ont").status_code == 404


def test_format_page_has_button_with_saved_status(client, isolated_db_path, nocbot):
    db, db_id = _ticket()
    db.update_ont_status(db_id, True)
    html = client.get(f"/tickets/{db_id}/format").text
    assert 'id="checkOntBtn"' in html and "Confirmed" in html
