"""Create a missing Znuny CustomerUser through the Agent web UI.

Znuny's GenericTicketConnectorREST webservice has no operation to create a
CustomerUser, so the Create in Znuny flow (services/znuny_create_service.py)
looks the customer user up here first, and when there is none creates it
through the "Add Customer User" admin form before TicketCreate. Ported from the sibling Znuny_API_TicketCreator project:

- field mapping and the form submit: models/browser_fallback.py
- the same-address duplicate check: models/browser_dupcheck.py
  (find_address_conflicts / assert_no_conflicts)
- the saved-session login: models/browser_session.py

Not ported: the TicketCreator's FSAN-sheet gate (this app has no FSAN data).
So the address-conflict check is the only safety check before a customer is
created, and the admin sees the exact fields in the create dialog first.

Runs a short-lived headless Chromium in the calling (threadpool) thread. As
everywhere else in this app, Playwright is never shut down with pw.stop() (it
can hang) -- the driver process is killed by PID instead.
"""

from __future__ import annotations

import os
import re
from typing import Optional
from urllib.parse import urljoin

from utils.logger import get_logger

logger = get_logger("znuny_customer")

ADD_ACTION = "AdminCustomerUser;Subaction=Add"


def _state_file(username: str) -> str:
    """Saved Agent UI cookies, next to the portals' browser sessions. One file
    per agent login, so changing the creation account in Admin -> Config
    never reuses the previous account's session."""
    from config import Config
    base = os.path.dirname(os.path.abspath(Config.DATABASE_PATH))
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", username or "anonymous")
    return os.path.join(base, "browser_sessions", f"znuny_agent_{safe}.json")
PAGE_TIMEOUT_MS = 30000

# Znuny ticket titles carry "{Provider} - ..." and the account as
# "Service #:" (Dhiraagu) or "Account #:" (the rest).
ACCOUNT_RE = {
    "Dhiraagu": re.compile(r"Service #:\s*([A-Za-z0-9]+)"),
    "Ooredoo": re.compile(r"Account #:\s*([A-Za-z0-9]+)"),
    "Medianet": re.compile(r"Account #:\s*([A-Za-z0-9]+)"),
}
CLOSED_HINT = re.compile(r"\b(closed|merged|removed)\b", re.I)

EMAIL_DOMAIN = {"dhiraagu": "dhiraagu.mv", "ooredoo": "ooredoo.mv", "medianet": "medianet.mv"}
PROVIDER_TITLE = {"dhiraagu": "Dhiraagu", "ooredoo": "Ooredoo", "medianet": "Medianet"}


class UnsupportedProvider(Exception):
    """No known customer-field convention for this portal (ROL)."""


class AddressConflict(Exception):
    """Znuny already has a ticket from the same provider at this address under
    a different account -- likely the same premises, so no new customer."""

    def __init__(self, conflicts: list):
        self.conflicts = conflicts
        parts = []
        for c in conflicts:
            state = "closed" if c["closed"] else "open"
            parts.append(f"account {c['account'] or '?'} ({state})"
                         + (f" {c['znuny_url']}" if c.get("znuny_url") else ""))
        super().__init__("; ".join(parts))


class CustomerCreateFailed(Exception):
    """The Add Customer User form came back with errors, or couldn't be used."""


class CustomerEditFailed(Exception):
    """Changing an existing customer user (e.g. its validity) failed."""


# Labels on the Customer User Information Center page, in the order shown.
_CUIC_LABELS = {"Firstname": "first_name", "Lastname": "last_name", "Username": "login",
                "Email": "email", "Phone": "phone", "Customer": "customer_id"}


def parse_customer_info_text(text: str) -> Optional[dict]:
    """Customer user details from the Customer User Information Center page's
    visible text (AgentCustomerUserInformationCenter, open to any agent).

    The page lays each field out as a "Label:" line followed by its value on
    the next non-empty line. A login Znuny doesn't know renders the page with
    an empty header and no "Customer User Information" section: returns None.
    "Customer" is the CustomerID, which in this Znuny is the ONT/address code.
    """
    if "Customer User Information" not in (text or ""):
        return None
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    info = {}
    for i, line in enumerate(lines):
        label, sep, rest = line.partition(":")
        key = _CUIC_LABELS.get(label.strip()) if sep else None
        if not key or key in info:
            continue
        if rest.strip():                      # "Label:<tab>value" on one line
            info[key] = rest.strip()
        else:                                 # value on the next line
            nxt = lines[i + 1] if i + 1 < len(lines) else ""
            info[key] = "" if nxt.endswith(":") else nxt
    if not info.get("login"):
        return None
    return {k: info.get(k, "") for k in _CUIC_LABELS.values()}


# --------------------------------------------------------------------------- #
# Field mapping (pure)
# --------------------------------------------------------------------------- #
def local_phone(mobile: Optional[str]) -> str:
    """Strip a leading 960 country code from a 10-digit number."""
    m = (mobile or "").replace(" ", "")
    if m.startswith("960") and len(m) == 10:
        m = m[3:]
    return m


def customer_fields(portal: str, account: str, customer_name: str,
                    phone: str, address: str) -> dict:
    """The Add Customer User form values for this ticket, same convention as
    the TicketCreator: login and first name are the account number, last name
    the customer, a placeholder {account}@{isp}.mv email, and the address as
    the CustomerID (Znuny's company grouping). Ooredoo's phone drops a 960
    prefix. Raises UnsupportedProvider for ROL / unknown portals."""
    portal = (portal or "").lower()
    if portal not in EMAIL_DOMAIN:
        raise UnsupportedProvider(
            f"No customer-user convention for portal '{portal}' "
            "(only Dhiraagu, Ooredoo and Medianet are supported).")
    account = (account or "").strip()
    return {
        "UserFirstname": account,
        "UserLastname": (customer_name or "").strip(),
        "UserLogin": account,
        "UserEmail": f"{account}@{EMAIL_DOMAIN[portal]}",
        "UserPhone": local_phone(phone) if portal == "ooredoo" else (phone or "").strip(),
        "UserCustomerID": (address or "").strip(),
    }


def conflicts_in_rows(rows: list, provider: str, own_account: Optional[str]) -> list:
    """From search-result rows [(text, url)], the same-provider tickets for a
    DIFFERENT account (same rule as the TicketCreator's find_address_conflicts)."""
    conflicts, seen = [], set()
    for row, url in rows:
        if f"{provider} -" not in row:
            continue
        m = ACCOUNT_RE.get(provider, re.compile(r"$^")).search(row)
        account = m.group(1) if m else None
        if own_account and account == str(own_account):
            continue
        key = account or row[:60]
        if key in seen:
            continue
        seen.add(key)
        conflicts.append({"account": account, "closed": bool(CLOSED_HINT.search(row)),
                          "row": row, "znuny_url": url})
    return conflicts


# --------------------------------------------------------------------------- #
# Agent UI session
# --------------------------------------------------------------------------- #
class ZnunyAgentUI:
    """A logged-in Znuny Agent UI page, as a context manager.

    Logs in with the ticket-creation account (ZnunyClient.create_credentials()).
    Cookies are saved (_state_file()) and reused, because Znuny limits sessions
    per agent and a fresh login per customer would eventually exhaust it.
    """

    def __init__(self, base_url: str, username: str, password: str, headless: bool = True):
        self.index_url = f"{base_url.rstrip('/')}/otrs/index.pl"
        self.username = username
        self.password = password
        self.headless = headless
        self._pw = None
        self._browser = None
        self.page = None

    def __enter__(self):
        import utils.browser  # noqa: F401 -- applies the asyncio monkeypatch first
        from playwright.sync_api import sync_playwright

        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(headless=self.headless)
            state_file = _state_file(self.username)
            storage = state_file if os.path.exists(state_file) else None
            context = self._browser.new_context(ignore_https_errors=True, storage_state=storage)
            self.page = context.new_page()
            self.page.set_default_timeout(PAGE_TIMEOUT_MS)
            self.page.goto(self.index_url, wait_until="domcontentloaded")
            if not self._logged_in():
                self._login()
                if not self._logged_in():
                    raise CustomerCreateFailed(
                        f"Znuny web login failed for '{self.username}': wrong password, or the "
                        "agent's session limit was reached.")
                os.makedirs(os.path.dirname(state_file), exist_ok=True)
                context.storage_state(path=state_file)
        except Exception:
            self._shutdown()
            raise
        return self

    def __exit__(self, *exc):
        self._shutdown()
        return False

    def _logged_in(self) -> bool:
        return self.page.query_selector("#User") is None

    def _login(self) -> None:
        self.page.fill("#User", self.username)
        self.page.fill("#Password", self.password)
        self.page.click("#LoginButton")
        try:
            self.page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass  # the dashboard polls and never truly idles

    def _shutdown(self) -> None:
        try:
            if self._browser:
                self._browser.close()
        except Exception:
            pass
        # Never pw.stop() (can hang): kill the driver process by PID.
        try:
            if self._pw:
                import psutil
                psutil.Process(self._pw._impl_obj._connection._transport._proc.pid).kill()
        except Exception:
            pass
        self._browser = self._pw = self.page = None

    # -- the TicketCreator's browser_dupcheck._rows --------------------------
    def search_rows(self, term: str) -> list:
        """Dashboard fulltext search: [(row_text, ticket_url_or_None)]."""
        page = self.page
        page.goto(self.index_url + "?Action=AgentDashboard", wait_until="domcontentloaded")
        box = page.query_selector("#Fulltext")
        if box is None:
            raise CustomerCreateFailed("Znuny's search box was not found on the agent dashboard.")
        box.fill("")
        box.fill(term)
        box.press("Enter")
        try:
            page.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:
            pass
        page.wait_for_timeout(400)

        if "AgentTicketZoom" in page.url:
            # One match: Znuny jumps straight to the ticket.
            h = page.query_selector("h1, h2, .Headline, .TicketTitle")
            text = h.inner_text() if h else page.inner_text("body")[:300]
            return [(text, page.url)]
        # Several: each result's "Ticket#<no> » <subject>" link.
        links = page.query_selector_all(".MasterActionLink")
        if links:
            return [(l.inner_text(), urljoin(self.index_url, l.get_attribute("href") or ""))
                    for l in links]
        return [(r.inner_text(), None) for r in page.query_selector_all("table tbody tr")]

    def address_conflicts(self, address: str, provider: str, own_account: str) -> list:
        address = (address or "").strip()
        if not address or address == "-":
            return []
        return conflicts_in_rows(self.search_rows(address), provider, own_account)

    # -- customer users: read (any agent) / change validity (admin) ----------
    def customer_user_info(self, login: str) -> Optional[dict]:
        """The customer user's details, or None when Znuny has no such login.
        Read-only page; open to any agent."""
        from urllib.parse import quote
        self.page.goto(self.index_url + "?Action=AgentCustomerUserInformationCenter;CustomerUserID="
                       + quote(login), wait_until="domcontentloaded")
        info = parse_customer_info_text(self.page.inner_text("body"))
        if info and info["login"] != login:
            return None
        return info

    def customer_user_is_valid(self, login: str) -> bool:
        """Znuny's customer search lists only valid customer users, so an exact
        hit means valid; an existing login that isn't listed is invalid."""
        from urllib.parse import quote
        resp = self.page.request.get(self.index_url + "?Action=AgentCustomerSearch;MaxResults=20;Term="
                                     + quote(login))
        try:
            hits = resp.json() if resp.ok else []
        except Exception:
            hits = []
        return any(str(h.get("Value", "")) == login for h in hits or [])

    def can_edit_customer_users(self) -> bool:
        """Does this agent have the admin Customer Users screen?"""
        self.page.goto(self.index_url + "?Action=AdminCustomerUser", wait_until="domcontentloaded")
        return "No Permission to use this frontend module" not in self.page.inner_text("body")

    def set_customer_user_valid(self, login: str, valid_name: str = "invalid-temporarily") -> None:
        """Set an existing customer user's Validity (admin Customer Users form)."""
        from urllib.parse import quote
        page = self.page
        page.goto(self.index_url + f"?Action=AdminCustomerUser;Subaction=Change;ID={quote(login)}",
                  wait_until="domcontentloaded")
        if page.query_selector("#ValidID") is None:
            raise CustomerEditFailed(
                f"Znuny's customer user form did not open for '{self.username}' (needs admin access "
                "to Customer Users).")
        value = page.eval_on_selector(
            "#ValidID", "(el, name) => { const o = [...el.options].find(o => o.textContent.trim() === name);"
                        " return o ? o.value : null; }", valid_name)
        if value is None:
            raise CustomerEditFailed(f"Znuny has no validity called '{valid_name}'.")
        page.eval_on_selector(
            "#ValidID",
            "(el, v) => { el.value = v; el.dispatchEvent(new Event('change', {bubbles: true})); }", value)
        page.wait_for_timeout(300)
        page.click("#Submit")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        bad = page.eval_on_selector_all(
            ".Error, .ServerError", "(els) => els.map(e => e.id || e.className).filter(Boolean)")
        if bad:
            raise CustomerEditFailed(f"Znuny rejected the change to {login} (fields: {', '.join(bad)}).")

    # -- the TicketCreator's browser_fallback._create_customer_on_page ------
    def add_customer_user(self, fields: dict) -> str:
        page = self.page
        page.goto(self.index_url + f"?Action={ADD_ACTION}", wait_until="domcontentloaded")
        try:
            page.wait_for_selector("#Submit", timeout=15000)
        except Exception:
            raise CustomerCreateFailed(
                f"Znuny's Add Customer User form did not open for '{self.username}'. The account "
                "needs admin access to Customer Users.")
        for fid, val in fields.items():
            if val:
                page.fill(f"#{fid}", val)
        page.eval_on_selector(
            "#ValidID",
            "(el, v) => { el.value = v; el.dispatchEvent(new Event('change', {bubbles: true})); }",
            "1")
        page.wait_for_timeout(300)
        page.click("#Submit")
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        # A rejected submit re-renders the same form with the bad fields
        # flagged, rather than an HTTP error -- the URL alone proves nothing.
        bad = page.eval_on_selector_all(
            ".Error, .ServerError", "(els) => els.map(e => e.id || e.className).filter(Boolean)")
        if bad:
            hint = (" Znuny only accepts a CustomerID that already exists as a customer company."
                    if any("UserCustomerID" in b for b in bad) else "")
            raise CustomerCreateFailed(f"Znuny rejected the new customer user (fields: "
                                       f"{', '.join(bad)}).{hint}")
        return page.url


class ZnunyCustomerCreator:
    """Address-conflict check + Add Customer User, in one browser session."""

    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url
        self.username = username
        self.password = password

    def lookup(self, login: str) -> Optional[dict]:
        """The existing customer user's details (parse_customer_info_text), or
        None when Znuny has no such login. Raises when it can't be checked."""
        with ZnunyAgentUI(self.base_url, self.username, self.password) as ui:
            return ui.customer_user_info(login)

    def create(self, portal: str, fields: dict, also_check: Optional[str] = None) -> str:
        """`also_check`: the ticket's address, searched for conflicts too when
        the admin changed the CustomerID to something else."""
        provider = PROVIDER_TITLE.get((portal or "").lower(), (portal or "").capitalize())
        with ZnunyAgentUI(self.base_url, self.username, self.password) as ui:
            addresses = [fields["UserCustomerID"]]
            if (also_check or "").strip().lower() not in ("", addresses[0].lower()):
                addresses.append(also_check)
            for address in addresses:
                conflicts = ui.address_conflicts(address, provider, fields["UserLogin"])
                if conflicts:
                    raise AddressConflict(conflicts)
            url = ui.add_customer_user(fields)
        logger.info(f"Created Znuny customer user {fields['UserLogin']} ({provider})")
        return url
