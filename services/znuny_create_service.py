"""Create a Znuny ticket for an ISP ticket from its formatted block.

Admin-triggered from the formatted-ticket page (/tickets/{id}/format). The
creation rules are ported from the sibling Znuny_API_TicketCreator project
(models/ticket_fields.py + controllers/sync_controller.py), which consumes
this app's own formatter output through /api/external/isp-tickets and
settled them against live Znuny tickets. Differences from that project are
called out where they apply; the main ones:

- Relocation vs New Service is decided by THIS app's formatter (NocBot-backed,
  see formatter/model/ticket_model.py), i.e. what the admin is looking at on
  the page. The TicketCreator trusts that same output as-is whenever it
  already has the New/Old Address shape (its extractor_already_relocated).
- The CustomerUser is looked up in the Agent UI first. An existing one must
  have the ticket's address as its CustomerID (customer_mismatch). A missing
  one is created there (services/znuny_customer_service.py, ported from the
  TicketCreator's browser fallback), but without its FSAN-sheet gate: this app
  has no FSAN data.
- The duplicate check uses REST TicketSearch (routed on the Znuny this app
  syncs from), not the TicketCreator's Customer Information Center scrape.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Optional

from database import Database, now_maldives
from utils.logger import get_logger

logger = get_logger("znuny_create")

# --------------------------------------------------------------------------- #
# Fixed field values (same as Znuny_API_TicketCreator's ticket_fields.py)
# --------------------------------------------------------------------------- #
PRIORITY_ID = 3                 # "Regular" -- must be numeric, a name string is rejected
DEFAULT_STATE = "Open"
SERVICE_NAME = "OAN"
SLA_NAME = "Residential Normal"
DEFAULT_TYPE = "New Service"
RELOCATION_TYPE = "Relocation"
ISP_TICKET_DYNAMIC_FIELD = "ISPTicket"

# Same mapping as controllers/api.py's PORTAL_QUEUE (the external export's
# suggested_queue, which is what the TicketCreator sends as Ticket.Queue).
PORTAL_QUEUE = {
    "dhiraagu": "*Dhiraagu",
    "ooredoo": "*Ooredoo",
    "medianet": "*Medianet",
    "rol": "*ROL",
}

# Every #TypeID option on Znuny's AgentTicketPhone form. A Type outside this
# set fails TicketCreate ("TypeID or Type parameter is invalid").
VALID_TYPE_NAMES = (
    "Batch Disconnection", "Batch Re-Connection", "Disconnect", "Fault",
    "New Service", "Ownership Change", "Package Change", "Re-Configuration",
    "Relocation", "S - Billing Queries", "S - SOP Queries", "T - OAN Site Visit",
    "T - Preventative Maintenance", "Unclassified", "Z-NOC Operations",
    "Z-SmartCom", "Z-Urban Glide", "Z-Urbanco",
)
_TYPE_BY_LOWER = {name.lower(): name for name in VALID_TYPE_NAMES}

# The formatter writes "<enter X>" where it had no value for a field.
_PLACEHOLDER_RE = re.compile(r"<enter ([^>]*)>")
_CONTRACT_STATUS_LINE_RE = re.compile(r"^ONT Contract Status\s*:.*\n?", re.MULTILINE)


# Identity lines every created ticket must carry, per portal, as
# (field name shown to the user, accepted labels in the formatted body).
# Ooredoo/ROL share one set; Dhiraagu names them Order/Service; Medianet's
# templates use "Ticket ID" (relocation) or "Ticket #" and have no bandwidth.
_REQUIRED_FIELDS = {
    "ooredoo": [
        ("Ticket ID", ("Ticket ID",)), ("Ticket URL", ("Ticket URL",)),
        ("Account #", ("Account #",)), ("Bandwidth", ("Bandwidth",)),
        ("Customer Name", ("Customer Name",)), ("Phone", ("Phone",)),
    ],
    "dhiraagu": [
        ("Order ID", ("Order ID",)), ("Order URL", ("Order URL",)),
        ("Service #", ("Service #",)), ("Service Profile", ("Service Profile",)),
        ("Customer Name", ("Customer Name",)), ("Phone", ("Phone",)),
    ],
    "medianet": [
        ("Ticket ID", ("Ticket ID", "Ticket #")), ("Ticket URL", ("Ticket URL",)),
        ("Account #", ("Account #",)),
        ("Customer Name", ("Customer Name",)), ("Phone", ("Phone",)),
    ],
}
_REQUIRED_FIELDS["rol"] = _REQUIRED_FIELDS["ooredoo"]
# Every portal: the service address ("New Address" on a relocation body).
for _fields in (_REQUIRED_FIELDS["ooredoo"], _REQUIRED_FIELDS["dhiraagu"], _REQUIRED_FIELDS["medianet"]):
    _fields.append(("Address", ("Address", "New Address")))


def _line_value(body: str, labels) -> Optional[str]:
    """Value of the first "{label} : value" line for any of `labels`, or None
    when no such line exists."""
    for label in labels:
        m = re.search(rf"^{re.escape(label)}\s*:(.*)$", body or "", re.MULTILINE)
        if m:
            return m.group(1).strip()
    return None


def missing_required_fields(portal: str, body: str) -> list[str]:
    """Required identity fields that are absent, empty or still a placeholder.
    A URL counts as missing when it ends in "/" or "=" -- the formatter builds
    it from the ticket/order id, so an empty id leaves a dangling URL. A value
    of only dashes (portals show "-" for an empty field) counts as missing."""
    missing = []
    for name, labels in _REQUIRED_FIELDS.get((portal or "").lower(), []):
        value = _line_value(body, labels)
        if not value or not value.strip("-– ") or value.startswith("<enter") or \
                (name.endswith("URL") and value.endswith(("/", "="))):
            missing.append(name)
    return missing


class CreateBlocked(Exception):
    """A rule says this ticket must not be created (as it currently stands)."""


@dataclass
class CreatePlan:
    """Exactly what would be sent to TicketCreate, plus why it may not be."""
    ticket: dict = field(default_factory=dict)
    article: dict = field(default_factory=dict)
    dynamic_fields: list = field(default_factory=list)
    body: str = ""        # the article as plain text; article["Body"] is its HTML
    type_name: str = ""
    relocation: bool = False
    blockers: list = field(default_factory=list)   # reasons creation is refused
    notes: list = field(default_factory=list)      # informational, shown before confirming
    missing_fields: list = field(default_factory=list)  # required identity lines absent/empty
    # Add Customer User form values, used only if Znuny has no customer user
    # for the account yet; None when one can't be created (customer_note says why).
    customer: Optional[dict] = None
    customer_note: str = ""
    # The admin may type the CustomerID (false for portals whose customer user
    # is never created here, i.e. ROL).
    customer_id_editable: bool = False

    @property
    def can_create(self) -> bool:
        return not self.blockers


# --------------------------------------------------------------------------- #
# Rules (pure)
# --------------------------------------------------------------------------- #
def article_html(body: str) -> str:
    """The article body as HTML, like the NOC's hand-made tickets: the
    "{ISP} - {Type}" heading in bold, URLs clickable, everything escaped.
    Same renderer as the format page's Copy button."""
    from formatter.services.clipboard import text_to_html
    return text_to_html(body, bold_lines=1)


def resolve_type(ticket_type: Optional[str], relocation: bool) -> str:
    """Znuny Type for a ticket.

    - Relocation only when the formatter actually formatted it as one -- the
      portal's own "Relocation" label is not trusted on its own (the
      TicketCreator learned this from real tickets created Type=Relocation
      with no old-address data). A portal "Relocation" that the formatter
      turned into New Service is sent as New Service.
    - Otherwise the portal's type passes through when it IS a Znuny Type
      (Dhiraagu order types, Ooredoo "Fault", ...), else New Service (covers
      Ooredoo "Installation", Medianet's CRM categories like "Customer
      Inquiry"/"New Connections"). Matched case-insensitively.

    One deliberate difference: the TicketCreator forces New Service for every
    Medianet ticket, but this formatter renders a Medianet "Fault" ticket with
    the Fault template, so the Type follows it rather than contradicting the
    body.
    """
    if relocation:
        return RELOCATION_TYPE
    resolved = _TYPE_BY_LOWER.get((ticket_type or "").strip().lower(), DEFAULT_TYPE)
    return DEFAULT_TYPE if resolved == RELOCATION_TYPE else resolved


def rewrite_type_wording(text: str, type_name: str) -> str:
    """Make the "{ISP} - {Type}" heading say `type_name`.

    Title shape: "{ISP} - {Type} - {address} / ..."; body's first line:
    "{ISP} - {Type}". The formatter's heading label and the Type sent can
    drift (e.g. Dhiraagu order types the formatter labels differently), and
    agents were found re-creating correctly-worded duplicates when they did --
    so the text is forced to agree with the Type. ISP names never contain
    " - ", so the first occurrence marks the end of "{ISP} - ".
    """
    if not text:
        return text
    first_sep = text.find(" - ")
    if first_sep == -1:
        return text
    prefix = text[:first_sep + 3]
    rest = text[first_sep + 3:]
    line_end = rest.find("\n")
    line = rest if line_end == -1 else rest[:line_end]
    tail = "" if line_end == -1 else rest[line_end:]
    sep_idx = line.find(" - ")
    after = line[sep_idx:] if sep_idx != -1 else ""
    return f"{prefix}{type_name}{after}{tail}"


def strip_contract_status_line(body: str) -> str:
    """Drop an "ONT Contract Status: ..." line (never carried into Znuny).
    Removes only the line and its own newline, so neighbours don't merge."""
    return _CONTRACT_STATUS_LINE_RE.sub("", body) if body else body


def replace_address(title: str, body: str, address: str) -> tuple[str, str]:
    """Put `address` in the body's "Address"/"New Address" line and in the
    title's address segment ("{ISP} - {Type} - {address} / ..."). A relocation's
    "Old Address" is left alone. The dialog's live preview (ticket_format.html)
    applies the same rule."""
    old = _line_value(body, ("New Address", "Address"))
    if old is None:
        return title, body
    body = re.sub(r"^((?:New )?Address\s*:)[^\n]*", lambda m: f"{m.group(1)} {address}",
                  body, count=1, flags=re.MULTILINE)
    if old:
        title = re.sub(rf"(?<= - ){re.escape(old)}(?=\s*(?:/|$))", lambda m: address, title, count=1)
    else:   # "{ISP} - {Type} -  / ...": the title's address segment is empty too
        title = re.sub(r" -\s+(?=/)", lambda m: f" - {address} ", title, count=1)
    return title, body


def formatted_address(formatted: dict) -> str:
    """The (new) address the formatted ticket shows, "" when it has none."""
    _, body = split_formatted(formatted.get("text") or "")
    return _line_value(body, ("New Address", "Address")) or ""


def with_address(formatted: dict, address: Optional[str]) -> dict:
    """The format_ticket_dump() result with `address` (typed on the format
    page) in place of the extracted one. Blank or unchanged: returned as is."""
    address = clean_address(address)
    if not address or not formatted.get("ok") or address == formatted_address(formatted):
        return formatted
    from formatter.services.clipboard import text_to_html
    title, body = replace_address(*split_formatted(formatted["text"]), address)
    text = f"{title}\n\n{body}"
    return {**formatted, "text": text, "html": text_to_html(text)}


def clean_address(address: Optional[str]) -> str:
    """One line, single spaces; "" for a blank or dashes-only value."""
    address = " ".join((address or "").split())[:150]
    return address if address.strip("-– ") else ""


def split_formatted(text: str) -> tuple[str, str]:
    """The formatter's block is "{title}\\n\\n{body}" (same split the external
    export uses for formatted_title/formatted_body)."""
    title, _, body = (text or "").partition("\n\n")
    return title.strip(), body.strip()


def build_plan(ticket, formatted: dict, customer_id: Optional[str] = None,
               address: Optional[str] = None) -> CreatePlan:
    """Apply every rule to a ticket + its format_ticket_dump() result.

    Pure (no network) so the page can show the exact payload before the
    admin confirms, and the create endpoint can re-run it server-side.
    `customer_id` is the CustomerID the admin typed in the dialog: used for a
    new customer user and, when it differs from the ticket's address, as the
    address in the ticket itself. None means the ticket's address.
    `address` is the address typed on the format page: `formatted` must already
    carry it (with_address), and it stands in for the ticket's address here.
    """
    address = clean_address(address) or " ".join((getattr(ticket, "address", None) or "").split())
    plan = CreatePlan()
    portal = (ticket.portal or "").lower()

    if ticket.in_znuny or ticket.znuny_ticket_id:
        plan.blockers.append(
            f"Already linked to Znuny ticket {ticket.znuny_ticket_id or '(number unknown)'}.")
    if ticket.completed_at:
        plan.blockers.append("This ticket is no longer open on the ISP portal.")
    if not formatted.get("ok"):
        plan.blockers.append(formatted.get("error") or "The ticket could not be formatted.")
        return plan
    if formatted.get("missing"):
        plan.blockers.append("Fill in before creating: " + ", ".join(formatted["missing"]))
    if not (ticket.account or "").strip():
        plan.blockers.append("No account number -- Znuny's CustomerUser is the account, so it is required.")

    queue = PORTAL_QUEUE.get(portal)
    if not queue:
        plan.blockers.append(f"No Znuny queue is configured for portal '{ticket.portal}'.")

    relocation = bool(formatted.get("relocation"))
    type_name = resolve_type(ticket.ticket_type, relocation)
    title, body = split_formatted(formatted.get("text") or "")

    if relocation:
        # The formatter's relocation block is already the New/Old Address
        # template, Relocation-worded -- trusted as-is (TicketCreator's
        # extractor_already_relocated rule). Without NocBot's old-service
        # data it can't name the old address, and a Relocation ticket whose
        # body doesn't describe the move is worse than none.
        if "<enter Old Address>" in body:
            plan.blockers.append(
                "Relocation without old-service data: NocBot has no existing service for account "
                f"{ticket.account or '?'}, so the old address is unknown. Switch to New Service, "
                "or create this one by hand.")
    else:
        title = rewrite_type_wording(title, type_name)
        body = rewrite_type_wording(body, type_name)
        if (ticket.ticket_type or "").strip().lower() == "relocation":
            plan.notes.append(
                "The portal calls this a Relocation, but NocBot has no existing service for the "
                "account, so it is being created as New Service.")

    body = strip_contract_status_line(body)

    # Remaining "<enter X>" placeholders (FSAN, VLAN) become blank, the same as
    # the TicketCreator leaves an unknown FSAN/VLAN line empty -- a literal
    # "<enter ...>" must never reach Znuny.
    blanked = _PLACEHOLDER_RE.findall(title) + _PLACEHOLDER_RE.findall(body)
    if blanked:
        title = _PLACEHOLDER_RE.sub("", title)
        body = _PLACEHOLDER_RE.sub("", body)
        plan.notes.append("Left blank (no value available): " + ", ".join(dict.fromkeys(blanked)))

    # In this Znuny the CustomerID is the address code, so an edited one is
    # also the address the ticket must show.
    typed_id = " ".join((customer_id or "").split())
    if typed_id.strip("-– ") and typed_id != address:
        title, body = replace_address(title, body, typed_id)

    if not title or not body:
        plan.blockers.append("The formatted ticket has no title or body.")

    plan.missing_fields = missing_required_fields(portal, body)
    if plan.missing_fields:
        plan.blockers.append("Missing required fields: " + ", ".join(plan.missing_fields) + ".")

    plan.relocation = relocation
    plan.type_name = type_name
    plan.ticket = {
        "Title": title,
        "Queue": queue,
        "State": DEFAULT_STATE,
        "PriorityID": PRIORITY_ID,
        "Type": type_name,
        "CustomerUser": (ticket.account or "").strip(),
        "Service": SERVICE_NAME,
        "SLA": SLA_NAME,
    }
    plan.body = body
    plan.article = {
        "Subject": title,
        "Body": article_html(body),
        "ContentType": "text/html; charset=utf8",
        "CommunicationChannel": "Phone",
        "SenderType": "agent",
        "IsVisibleForCustomer": 0,
    }
    plan.dynamic_fields = [{"Name": ISP_TICKET_DYNAMIC_FIELD, "Value": ticket.ticket_id}]
    _plan_customer(plan, ticket, body, address if customer_id is None else customer_id,
                   typed=customer_id is not None)
    return plan


def customer_last_name(stored: Optional[str], body: str) -> str:
    """The customer user's last name: the ticket's stored customer name, but
    when that is a single word (e.g. just "Mohamed" -- some portal list
    columns carry only part of the name) the full name from the formatted
    ticket's "Customer Name" line, which comes from the extracted detail page."""
    stored = " ".join((stored or "").split())
    extracted = " ".join((_line_value(body, ("Customer Name",)) or "").split())
    if extracted.startswith("<enter") or not extracted.strip("-– "):
        extracted = ""
    if len(stored.split()) <= 1 and len(extracted.split()) > len(stored.split()):
        return extracted
    return stored or extracted


def _plan_customer(plan: CreatePlan, ticket, body: str, customer_id: str, typed: bool) -> None:
    """The customer user created if Znuny has none for this account. Same
    inputs the TicketCreator gets from /api/external/isp-tickets: the
    ticket's address (the CustomerID, unless the admin typed another one:
    `typed`), customer name and phone."""
    from services.znuny_customer_service import UnsupportedProvider, customer_fields

    address = " ".join(customer_id.split())
    name = customer_last_name(getattr(ticket, "customer_name", None), body)
    phone = (_line_value(body, ("Phone",)) or "").strip()
    try:
        fields = customer_fields(ticket.portal, ticket.account, name, phone, address)
    except UnsupportedProvider as e:
        plan.customer_note = f"{e} Add the customer in Znuny by hand if it is missing."
        return
    if not fields["UserLogin"]:
        return
    plan.customer_id_editable = True
    if not address.strip("-– "):
        plan.customer_note = (
            "The ticket has no address to use as the CustomerID, so a missing customer user "
            "can't be created unless you enter one."
            if not typed else
            "No CustomerID was entered, so the customer user can't be created.")
        return
    plan.customer = fields


def customer_mismatch(plan: CreatePlan, customer: dict) -> str:
    """Why an existing customer user doesn't belong to this ticket's address,
    or "" when it does. In this Znuny the CustomerID is the address code, so
    the two must be equal (case and spaces ignored). A relocating customer may
    still be registered at the old address, so that one is accepted too."""
    from services.bulk_disconnect_service import same_code

    in_znuny = (customer.get("customer_id") or "").strip()
    address = _line_value(plan.body, ("New Address", "Address")) or ""
    accepted = [address]
    if plan.relocation:
        accepted.append(_line_value(plan.body, ("Old Address",)) or "")
    if any(same_code(in_znuny, a) for a in accepted):
        return ""
    shown = " or ".join(f"'{a}'" for a in accepted if a) or "(empty)"
    return (f"Customer user '{plan.ticket['CustomerUser']}' already exists in Znuny with CustomerID "
            f"'{in_znuny or '(empty)'}', but the ticket's address is {shown}. They must match. "
            "Correct the address here or the CustomerID in Znuny, then try again. Nothing was created.")


def search_term_for(ticket) -> str:
    """The id Znuny titles carry for this ticket -- ROL titles use the display
    id stored in `account`, every other portal the ticket_id (same rule as the
    Znuny sync's check_ticket_sync calls)."""
    if (ticket.portal or "").lower() == "rol" and ticket.account:
        return ticket.account
    return ticket.ticket_id


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(db_id: int) -> threading.Lock:
    """Per-ticket lock: a double-clicked Create must not make two Znuny
    tickets (a real bug the TicketCreator hit before it serialized approvals)."""
    with _locks_guard:
        return _locks.setdefault(db_id, threading.Lock())


class ZnunyCreateService:
    def __init__(self, db: Database = None, znuny=None, customers=None):
        self.db = db or Database()
        self._znuny = znuny
        self._customers = customers

    def _customer_creator(self, client):
        if self._customers is None:
            from services.znuny_customer_service import ZnunyCustomerCreator
            login, password = client.create_credentials()
            self._customers = ZnunyCustomerCreator(client.base_url, login, password)
        return self._customers

    def _create_customer(self, client, ticket, plan: CreatePlan) -> None:
        """Create the missing customer user, or raise CreateBlocked saying why not."""
        from services.znuny_customer_service import AddressConflict

        account = plan.ticket["CustomerUser"]
        if plan.customer is None:
            raise CreateBlocked(
                f"Znuny has no customer user '{account}'. "
                + (plan.customer_note or "") + " Add the customer in Znuny first, then try again.")
        try:
            # With an edited CustomerID, the ticket's own address is still
            # searched for another account's tickets.
            self._customer_creator(client).create(ticket.portal, plan.customer,
                                                  also_check=ticket.address)
        except AddressConflict as e:
            raise CreateBlocked(
                f"Znuny has no customer user '{account}', and it was not created: Znuny already "
                f"has {ticket.portal} ticket(s) at this address under another account ({e}). "
                "Check whether this is the same customer; nothing was created.")
        except Exception as e:  # login, missing permission, form rejected, browser failure
            logger.warning(f"Customer user create failed for {account}: {e}")
            reason = (str(e).splitlines() or [type(e).__name__])[0]  # Playwright appends a call log
            raise CreateBlocked(
                f"Znuny has no customer user '{account}', and creating it failed: {reason} "
                "Nothing was created.")
        message = (f"Created Znuny customer user {account} (CustomerID "
                   f"'{plan.customer['UserCustomerID']}') for {ticket.portal} {ticket.ticket_id}")
        logger.info(message)
        self.db.log_system("INFO", "znuny_create", message)

    def _customer_exists(self, client, plan: CreatePlan) -> bool:
        """Whether Znuny has the ticket's customer user. Raises CreateBlocked
        when its CustomerID isn't the ticket's address, or it can't be checked."""
        account = plan.ticket["CustomerUser"]
        try:
            customer = self._customer_creator(client).lookup(account)
        except Exception as e:  # login or browser failure
            logger.warning(f"Customer user lookup failed for {account}: {e}")
            reason = (str(e).splitlines() or [type(e).__name__])[0]
            raise CreateBlocked(
                f"Could not check customer user '{account}' in Znuny ({reason}). Nothing was created.")
        if customer is None:
            return False
        mismatch = customer_mismatch(plan, customer)
        if mismatch:
            raise CreateBlocked(mismatch)
        return True

    def _client(self):
        if self._znuny is None:
            from znuny_client import ZnunyClient
            self._znuny = ZnunyClient()
        return self._znuny

    def _format(self, ticket, relocation: Optional[bool]) -> dict:
        from utils.ticket_formatter import format_ticket_dump, manual_from_ticket
        return format_ticket_dump(ticket.raw_dump, ticket.portal, manual_from_ticket(ticket),
                                  relocation=relocation, ticket_type=ticket.ticket_type,
                                  new_address=ticket.address, own_ticket_id=ticket.ticket_id)

    def plan_for(self, db_id: int, relocation: Optional[bool] = None,
                 formatted: dict = None, customer_id: Optional[str] = None,
                 address: Optional[str] = None) -> tuple[object, CreatePlan]:
        ticket = self.db.get_ticket_by_id(db_id)
        if not ticket:
            raise CreateBlocked("Ticket not found.")
        if formatted is None:
            formatted = self._format(ticket, relocation)
        return ticket, build_plan(ticket, with_address(formatted, address), customer_id, address)

    def create(self, db_id: int, relocation: Optional[bool] = None,
               customer_id: Optional[str] = None, address: Optional[str] = None) -> dict:
        """Re-runs every rule server-side, checks Znuny live for a duplicate,
        creates the ticket and links it. Raises CreateBlocked with a
        user-facing reason when anything stops it."""
        from znuny_client import ZnunyAPIError, ZnunyCustomerNotFound

        lock = _lock_for(db_id)
        if not lock.acquire(blocking=False):
            raise CreateBlocked("A create for this ticket is already in progress.")
        try:
            # Re-read inside the lock so a create that just finished is seen.
            ticket, plan = self.plan_for(db_id, relocation, customer_id=customer_id, address=address)
            if plan.blockers:
                raise CreateBlocked(" ".join(plan.blockers))

            client = self._client()
            term = search_term_for(ticket)
            try:
                existing = client.find_existing_isp_tickets(term, ticket.account)
            except ZnunyAPIError as e:
                raise CreateBlocked(f"Could not check Znuny for an existing ticket ({e}). Nothing was created.")
            if existing:
                first = existing[0]
                # Link the ticket we found, so the page and dashboard stop
                # offering to create it; the sync fills in the details.
                self.db.update_znuny_status(db_id, True, first.get("ticket_number"))
                self.db.update_znuny_details(db_id, znuny_url=first.get("href"))
                numbers = ", ".join(t.get("ticket_number", "?") for t in existing)
                raise CreateBlocked(
                    f"Znuny already has a ticket for {ticket.portal} {term}: #{numbers} "
                    f"({first.get('href')}). It has been linked; nothing was created.")

            # REST can neither read nor create a customer user, so both go
            # through the Agent UI. A login the lookup wrongly missed is refused
            # by the add form as a duplicate, so it can't skip the address check.
            customer_created = False
            if not self._customer_exists(client, plan):
                self._create_customer(client, ticket, plan)
                customer_created = True
            try:
                result = client.create_ticket(plan.ticket, plan.article, plan.dynamic_fields)
            except ZnunyCustomerNotFound:
                if not customer_created:
                    raise CreateBlocked(
                        f"Customer user '{plan.ticket['CustomerUser']}' exists, but Znuny doesn't accept "
                        "it for the ticket (it may be set to invalid). Nothing was created; check the "
                        "customer in Znuny.")
                raise CreateBlocked(
                    f"The customer user '{plan.ticket['CustomerUser']}' was created, but Znuny still "
                    "doesn't accept it for the ticket. Nothing else was created; check the customer "
                    "in Znuny.")
            except ZnunyAPIError as e:
                extra = " (the customer user was created)" if customer_created else ""
                raise CreateBlocked(f"Znuny refused the ticket{extra}: {e}")

            number = str(result.get("TicketNumber") or "")
            url = client.zoom_url(str(result["TicketID"]))
            self.db.update_znuny_status(db_id, True, number or None)
            self.db.update_znuny_details(db_id, znuny_created_at=now_maldives(), znuny_url=url)
            try:
                client.clear_cache()
            except Exception:  # pragma: no cover - cache reset is best-effort
                pass
            message = (f"Created Znuny ticket #{number} ({plan.type_name}) for "
                       f"{ticket.portal} {ticket.ticket_id}")
            logger.info(message)
            self.db.log_system("INFO", "znuny_create", message, url)
            return {"ticket_number": number, "ticket_id": str(result["TicketID"]),
                    "url": url, "type": plan.type_name, "customer_created": customer_created}
        finally:
            lock.release()
