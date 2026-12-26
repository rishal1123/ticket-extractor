"""
Znuny client using the Generic Interface REST API (GenericTicketConnectorREST).

Replaces the previous Playwright-based web-scraping implementation. All ticket
search and detail fetching now goes through Znuny's REST web service:

    POST {host}/otrs/nph-genericinterface.pl/Webservice/GenericTicketConnectorREST/TicketSearch
    GET  {host}/otrs/nph-genericinterface.pl/Webservice/GenericTicketConnectorREST/Ticket/:TicketID

Authentication: the agent UserLogin + Password (ZNUNY_USERNAME / ZNUNY_PASSWORD)
are sent with every request. The Znuny host uses a self-signed certificate, so
TLS verification is disabled.

This module keeps the same public surface as the old Playwright client so it is a
drop-in replacement for ZnunyService and the scheduler:
    - check_ticket_sync(portal_ticket_id) -> (bool, znuny_number | None)
    - search_by_title(term) -> list[dict]
    - get_open_tickets(force_refresh=False) -> list[dict]
    - get_ticket_details(ticket_number, skip_body_fetch=False, bypass_cache=False)
    - search_closed_by_account(account, ticket_id=None) -> list[dict]
    - extract_isp_ticket_id_from_title(title) -> dict
    - get_all_ticket_details() / get_site_visit_tickets()
    - clear_cache() / close() / force_close()

Creator names: the REST API returns the ticket/article creator as a numeric user
id (CreateBy), not a display name. Agent-authored articles, however, expose the
staff member's display name in the From field. We harvest a {user_id: name} map
from agent articles (persisted at class level across the whole sync) and use it to
resolve ticket/article creators. Owner login is used as a fallback when an id has
not been seen yet.
"""

import re
import threading
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import httpx

from config import Config
from models.znuny import SiteVisit, ZnunyArticle, ZnunyTicketDetails
from utils.logger import get_logger
from utils.staff_names import normalize_assigned_to

# Maldives timezone (UTC+5). Znuny's system timezone (OTRSTimeZone) is UTC, so the
# REST API returns timestamps in UTC -- they must be converted to Maldives time.
MALDIVES_TZ = timezone(timedelta(hours=5))

logger = get_logger("znuny")

# Cache TTL in seconds (6 minutes)
CACHE_TTL_SECONDS = 360

# Max entries in ticket details cache before eviction
MAX_DETAIL_CACHE_SIZE = 200

# Znuny REST web service
WEBSERVICE_PATH = "/otrs/nph-genericinterface.pl/Webservice/GenericTicketConnectorREST"

# The Znuny Service that ISP portal tickets belong to (service view replacement)
ISP_SERVICE_NAME = "OAN"

# Communication channel id -> human label (Znuny defaults)
CHANNEL_VIA = {1: "Email", 2: "Phone", 3: "Internal"}

# How many ticket ids to request per batched TicketGet call (URL length safety)
TICKETGET_BATCH_SIZE = 20

# After this many consecutive failed TicketGet attempts for a ticket (e.g. the
# configured agent lacks queue permission for it), stop retrying it.
MAX_GET_DETAILS_FAILURES = 5

# HTTP request timeout (seconds)
HTTP_TIMEOUT = 30.0


def parse_site_visit_article(article: ZnunyArticle, znuny_ticket_id: str) -> SiteVisit | None:
    """
    Parse an OAN Site Visit Arranged article to extract visit details.

    Expected format in article body:
    Site Type:  Fault ( no BB)
    Service Provider: ooredoo
    Time: 1130
    Assigned to: @maah
    """
    # Check if this is a site visit article (Arranged or Preventative Maintenance)
    # Note: "OAN Site Visit Pending" articles are skipped - they are status notifications
    # with empty assigned_to/scheduled_time that duplicate the "Arranged" articles
    subject_lower = article.subject.lower() if article.subject else ""
    is_site_visit = (
        "oan site visit arranged" in subject_lower
        or "preventative maintenance - site visit" in subject_lower
        or "preventative maintenance -" in subject_lower  # fallback for variations
    )
    if not is_site_visit:
        return None

    body = article.body or ""

    # Parse fields from body
    site_type = ""
    service_provider = ""
    scheduled_time = ""
    assigned_to = ""

    # Site Type (handles "Site Type:", "Site Type :", and "Type:" variations)
    site_match = re.search(r"(?:Site\s*)?Type\s*:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if site_match:
        site_type = site_match.group(1).strip()

    # Service Provider (from body, or infer from subject)
    provider_match = re.search(r"Service Provider:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if provider_match:
        service_provider = provider_match.group(1).strip()
    elif not service_provider:
        # Try to infer from subject (e.g., "Ooredoo OAN Site Visit Arranged")
        for provider in ("dhiraagu", "ooredoo", "rol", "medianet"):
            if provider in subject_lower:
                service_provider = provider.capitalize()
                break

    # Time - can be HHMM format or "now" (now = article creation time)
    time_match = re.search(r"Time:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if time_match:
        raw_time = time_match.group(1).strip().lower()
        if raw_time in ("now", "nnow") and article.created_at:
            scheduled_time = article.created_at.strftime("%H:%M")
        elif re.match(r'^\d{4}$', time_match.group(1).strip()):
            # Convert HHMM to HH:MM (e.g., 1130 -> 11:30)
            t = time_match.group(1).strip()
            scheduled_time = f"{t[:2]}:{t[2:]}"
        else:
            scheduled_time = time_match.group(1).strip()

    # Address
    address = ""
    address_match = re.search(r"Address:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if address_match:
        address = address_match.group(1).strip()

    # Customer Name
    customer_name = ""
    name_match = re.search(r"Customer Name:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if name_match:
        customer_name = name_match.group(1).strip()

    # Assigned to - may have multiple staff: "@maah", "@aslan @ayan", "aslan  @ayan"
    assigned_match = re.search(r"Assigned to:\s*(.+?)(?:\n|$)", body, re.IGNORECASE)
    if assigned_match:
        assigned_to = normalize_assigned_to(assigned_match.group(1))

    # Get visit date from article creation date
    visit_date = ""
    if article.created_at:
        visit_date = article.created_at.strftime("%Y-%m-%d")

    return SiteVisit(
        znuny_ticket_id=znuny_ticket_id,
        article_number=article.article_number,
        article_created_at=article.created_at,
        site_type=site_type,
        service_provider=service_provider,
        scheduled_time=scheduled_time,
        assigned_to=assigned_to,
        visit_date=visit_date,
        address=address,
        customer_name=customer_name
    )


def is_junk_queue(queue: str | None) -> bool:
    """A ticket in Znuny's Junk queue was discarded, so it never counts as the
    Znuny ticket of an ISP ticket."""
    return (queue or "").strip().lower() == "junk"


def _title_has_ticket_id(title: str, ticket_id: str) -> bool:
    """True if ticket_id appears in title as a complete token, not as a substring
    of a longer id (e.g. searching for "165" must not match a title containing
    "1650639" or "51650"). Znuny's own TicketSearch Title=*term* is itself a
    substring match, so every plain-`in` containment check downstream of it must
    be tightened to a full match before it's trusted."""
    if not title or not ticket_id:
        return False
    return re.search(rf"\b{re.escape(ticket_id)}\b", title, re.IGNORECASE) is not None


def _parse_dt(value: str) -> datetime | None:
    """Parse a Znuny REST timestamp ('YYYY-MM-DD HH:MM:SS').

    The API returns times in Znuny's system timezone (UTC), so they are parsed
    as UTC and converted to Maldives time (+05:00).
    """
    if not value:
        return None
    value = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=timezone.utc).astimezone(MALDIVES_TZ)
        except ValueError:
            continue
    return None


def _parse_from_name(from_str: str) -> str:
    """Extract a display name from an article From field.

    '"Mohamed Risal" <mohamed.risal@hdc.com.mv>' -> 'Mohamed Risal'
    'Aminath Shazra <a@b.mv>'                     -> 'Aminath Shazra'
    'someone@example.com'                          -> 'someone@example.com'
    """
    if not from_str:
        return ""
    from_str = from_str.strip()
    m = re.match(r'\s*"?([^"<]+?)"?\s*<', from_str)
    if m:
        return m.group(1).strip()
    return from_str.strip().strip('"')


class ZnunyAPIError(Exception):
    """A strict webservice call failed: unreachable, or an {"Error": ...} payload."""

    def __init__(self, error_code: str, message: str):
        self.error_code = error_code
        super().__init__(f"{error_code}: {message}")


class ZnunyCustomerNotFound(ZnunyAPIError):
    """TicketCreate rejected the CustomerUser -- no such customer user in Znuny."""


class ZnunyClient:
    """Client for searching/fetching Znuny tickets via the Generic Interface REST API."""

    # Base host (scheme://netloc), derived from the configured Znuny URL.
    BASE_URL = "https://10.241.1.110"

    # ---- Class-level state (persists across instances for reuse across sync cycles) ----
    # Shared HTTP client (connection pooling / keep-alive)
    _shared_http: httpx.Client | None = None

    # Legacy Playwright-era attributes kept so the scheduler's browser-nuke code
    # (which clears these) continues to work unchanged. They are unused by the REST
    # client but harmless to read/write.
    _shared_playwright = None
    _shared_context = None
    _shared_page = None
    _shared_browser_pid = None
    _shared_logged_in = False
    _shared_last_login_check = 0

    # Caches (persist across instances so sync cycles reuse cached data)
    _shared_open_tickets_cache = None
    _shared_cache_timestamp = None
    _shared_details_cache = {}  # {ticket_number: (ZnunyTicketDetails, timestamp)}

    # REST-specific caches
    _number_to_id_cache: dict[str, str] = {}  # {ticket_number: ticket_id}
    _user_names: dict[str, str] = {}  # {user_id (str): display name} harvested from agent articles

    # Known bot/integration Znuny agent logins whose own agent-typed articles set
    # From to the customer's identity instead of their own (e.g. an external
    # ticket-creation integration misconfiguring the article sender). Their
    # Owner field IS set correctly, so it's used directly instead of the
    # harvested/parsed article sender name -- and harvesting is skipped
    # entirely for their tickets so the bad name never poisons the id->name
    # cache in the first place.
    BOT_OWNER_LOGINS = {"writerbot"}

    # Per-ticket TicketGet failure tracking (e.g. persistent access-denied tickets).
    # After MAX_GET_DETAILS_FAILURES consecutive failures, the ticket is given up on.
    _get_details_fail_counts: dict[str, int] = {}  # {ticket_number: consecutive failure count}
    _get_details_gaveup: set = set()  # {ticket_number} no longer fetched

    # Thread safety: protects shared cache mutations
    _page_lock = threading.RLock()

    # Memory limit kept for interface compatibility (no browser -> always 0)
    MEMORY_LIMIT_MB = 800

    def __init__(self, http_client: httpx.Client = None):
        """
        http_client: optional injected httpx.Client, for tests that want to
        mock HTTP responses directly instead of monkeypatching _ticket_search/
        _ticket_get. Defaults to None, which preserves production behavior
        exactly: a lazily-created client shared at the CLASS level (see
        _http() below) -- same as every other piece of shared state on this
        class (caches, login state), so it survives the "new ZnunyService()
        per sync cycle" pattern the scheduler uses. Caches/login state are
        deliberately NOT made instance-level for the same reason: the
        scheduler's periodic cache-reset (_nuke_all_browsers in
        scheduler_service.py) clears them via ZnunyClient.<attr> directly, on
        the class, independent of any particular instance.
        """
        self._injected_http = http_client
        self.username = Config.get_znuny_username()
        self.password = Config.get_znuny_password()
        configured = Config.get_znuny_url() or ZnunyClient.BASE_URL
        parsed = urlparse(configured)
        if parsed.scheme and parsed.netloc:
            ZnunyClient.BASE_URL = f"{parsed.scheme}://{parsed.netloc}"
        self.base_url = ZnunyClient.BASE_URL
        self.ws_url = f"{self.base_url}{WEBSERVICE_PATH}"

    # ------------------------------------------------------------------ #
    # Cache accessors (kept from the old interface)
    # ------------------------------------------------------------------ #
    @property
    def _open_tickets_cache(self):
        return ZnunyClient._shared_open_tickets_cache

    @_open_tickets_cache.setter
    def _open_tickets_cache(self, value):
        ZnunyClient._shared_open_tickets_cache = value

    @property
    def _cache_timestamp(self):
        return ZnunyClient._shared_cache_timestamp

    @_cache_timestamp.setter
    def _cache_timestamp(self, value):
        ZnunyClient._shared_cache_timestamp = value

    @property
    def _ticket_details_cache(self):
        return ZnunyClient._shared_details_cache

    @_ticket_details_cache.setter
    def _ticket_details_cache(self, value):
        ZnunyClient._shared_details_cache = value

    # ------------------------------------------------------------------ #
    # HTTP plumbing
    # ------------------------------------------------------------------ #
    def _http(self) -> httpx.Client:
        """Return the injected client if one was given at construction,
        otherwise lazily create the shared class-level httpx client
        (self-signed cert -> verify=False)."""
        if self._injected_http is not None:
            return self._injected_http
        if ZnunyClient._shared_http is None:
            ZnunyClient._shared_http = httpx.Client(
                verify=False,
                timeout=HTTP_TIMEOUT,
                follow_redirects=True,
            )
        return ZnunyClient._shared_http

    def _auth(self) -> dict:
        return {"UserLogin": self.username, "Password": self.password}

    def _ticket_search(self, **criteria) -> list[str]:
        """POST /TicketSearch. Returns a list of TicketID strings (newest first)."""
        payload = {**self._auth(), **criteria}
        try:
            resp = self._http().post(f"{self.ws_url}/TicketSearch", json=payload)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.error(f"TicketSearch failed ({criteria}): {e}")
            return []
        if isinstance(data, dict) and data.get("Error"):
            logger.error(f"TicketSearch error: {data['Error']}")
            return []
        ids = data.get("TicketID") if isinstance(data, dict) else None
        if ids is None:
            return []
        if isinstance(ids, (str, int)):
            ids = [ids]
        return [str(i) for i in ids]

    def create_credentials(self) -> tuple[str, str]:
        """(login, password) used for TicketCreate: the dedicated creation
        account from Admin -> Config when both are set, else this client's own
        (sync) account. Searches/reads always use the sync account."""
        user = Config.get_znuny_create_username()
        password = Config.get_znuny_create_password()
        if user and password:
            return user, password
        return self.username, self.password

    def _ws_post_strict(self, operation: str, body: dict, auth: dict = None, method: str = "POST") -> dict:
        """Call a webservice operation, raising ZnunyAPIError on a transport
        failure or an {"Error": ...} payload. Unlike _ticket_search (which
        logs and returns [] so the sync keeps going), callers of this need to
        tell "nothing found" apart from "couldn't ask" -- the ticket-creation
        duplicate check must not read a failed search as "no duplicate"."""
        try:
            resp = self._http().request(method, f"{self.ws_url}/{operation}",
                                        json={**(auth or self._auth()), **body})
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            raise ZnunyAPIError(f"{operation}.Unreachable", str(e)) from e
        if not isinstance(data, dict):
            raise ZnunyAPIError(f"{operation}.BadResponse", f"unexpected response: {data!r}"[:300])
        if data.get("Error"):
            err = data["Error"]
            code = err.get("ErrorCode", f"{operation}.Error")
            message = err.get("ErrorMessage", "")
            if code.endswith(".InvalidParameter") and "CustomerUser" in message:
                raise ZnunyCustomerNotFound(code, message)
            raise ZnunyAPIError(code, message)
        return data

    def ticket_search_strict(self, **criteria) -> list[str]:
        """TicketSearch that raises ZnunyAPIError instead of returning [] on failure."""
        ids = self._ws_post_strict("TicketSearch", criteria).get("TicketID")
        if ids is None:
            return []
        if isinstance(ids, (str, int)):
            ids = [ids]
        return [str(i) for i in ids]

    def find_existing_isp_tickets(self, search_term: str, account: str = None) -> list[dict]:
        """Every Znuny ticket (any state, except the Junk queue) whose title
        carries this ISP ticket id as a whole token -- by title search, plus an account-number fulltext
        search filtered to the same id (titles are free text, so either path
        alone can miss one). Raises ZnunyAPIError if Znuny can't be searched."""
        ids = set(self.ticket_search_strict(Title=f"*{search_term}*"))
        if account:
            ids |= set(self.ticket_search_strict(Fulltext=f"*{account}*"))
        if not ids:
            return []
        tickets = self._ticket_get(sorted(ids), with_articles=False)
        if not tickets:
            # Search found candidates but none could be read back -- that's a
            # failed check, not proof there's no duplicate.
            raise ZnunyAPIError("TicketGet.Failed", f"could not read {len(ids)} matching ticket(s)")
        matches = []
        for t in tickets:
            if is_junk_queue(t.get("Queue")):
                continue
            title = t.get("Title") or ""
            if _title_has_ticket_id(title, search_term) or \
                    self.extract_isp_ticket_id_from_title(title).get("ticket_id") == search_term:
                matches.append(self._ticket_to_summary(t))
        return matches

    def create_ticket(self, ticket: dict, article: dict, dynamic_fields: list[dict] = None) -> dict:
        """POST /Ticket (TicketCreate). Returns {"TicketID", "TicketNumber", ...}.

        DynamicField MUST be a top-level array, sibling of Ticket/Article --
        nested inside Ticket it silently no-ops (confirmed live by the
        Znuny_API_TicketCreator project). Raises ZnunyCustomerNotFound when
        Znuny rejects the CustomerUser login, ZnunyAPIError otherwise."""
        body = {"Ticket": ticket, "Article": article}
        if dynamic_fields:
            body["DynamicField"] = dynamic_fields
        user, password = self.create_credentials()
        data = self._ws_post_strict("Ticket", body, auth={"UserLogin": user, "Password": password})
        if not data.get("TicketID"):
            raise ZnunyAPIError("TicketCreate.BadResponse", f"no TicketID in response: {data!r}"[:300])
        return data

    def update_ticket(self, ticket_id: str, ticket: dict = None, article: dict = None) -> dict:
        """PATCH /Ticket/:TicketID (TicketUpdate) as the creation account --
        e.g. a close article plus State. Raises ZnunyAPIError on any failure."""
        body = {}
        if ticket:
            body["Ticket"] = ticket
        if article:
            body["Article"] = article
        user, password = self.create_credentials()
        data = self._ws_post_strict(f"Ticket/{ticket_id}", body, method="PATCH",
                                    auth={"UserLogin": user, "Password": password})
        if not data.get("TicketID"):
            raise ZnunyAPIError("TicketUpdate.BadResponse", f"no TicketID in response: {data!r}"[:300])
        return data

    def tickets_for_customer_user(self, login: str, types: list = None,
                                  created_after: str = None) -> list[dict]:
        """Summaries of this customer user's tickets (any state), optionally of
        the given Types and created after "YYYY-MM-DD HH:MM:SS" (Znuny's UTC).
        Raises ZnunyAPIError if Znuny can't be searched."""
        criteria = {"CustomerUserLogin": login}
        if types:
            criteria["Types"] = types
        if created_after:
            criteria["TicketCreateTimeNewerDate"] = created_after
        ids = self.ticket_search_strict(**criteria)
        if not ids:
            return []
        tickets = self._ticket_get(ids, with_articles=False)
        if not tickets:
            raise ZnunyAPIError("TicketGet.Failed", f"could not read {len(ids)} matching ticket(s)")
        return [{**self._ticket_to_summary(t), "type": t.get("Type"), "created": t.get("Created"),
                 "state": t.get("State")} for t in tickets]

    def zoom_url(self, ticket_id: str) -> str:
        return self._zoom_url(ticket_id)

    def _customer_field_exists(self, field: str, value: str) -> "bool | None":
        """True if any ticket matches field==value (exact), False if none, None on
        error/unverifiable. Used by the ticket formatter's address/account checks
        (CustomerID holds the address in this Znuny instance)."""
        value = (value or "").strip()
        if not value:
            return None
        try:
            resp = self._http().post(
                f"{self.ws_url}/TicketSearch",
                json={**self._auth(), field: value},
            )
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            logger.warning(f"TicketSearch {field}={value} failed: {e}")
            return None
        if isinstance(data, dict) and data.get("Error"):
            return None
        ids = data.get("TicketID") if isinstance(data, dict) else None
        return bool(ids)

    def account_exists(self, account_id: str) -> "bool | None":
        """True if a ticket exists for this account (CustomerUserLogin) — possible relocation."""
        return self._customer_field_exists("CustomerUserLogin", account_id)

    def _ticket_get(self, ticket_ids: list[str], with_articles: bool = False) -> list[dict]:
        """GET /Ticket/:TicketID for one or more ids (batched, comma-separated)."""
        if not ticket_ids:
            return []

        params = {
            **self._auth(),
            "DynamicFields": 0,
        }
        if with_articles:
            params.update({"AllArticles": 1, "Extended": 1})

        results: list[dict] = []
        for i in range(0, len(ticket_ids), TICKETGET_BATCH_SIZE):
            chunk = ticket_ids[i:i + TICKETGET_BATCH_SIZE]
            url = f"{self.ws_url}/Ticket/{','.join(chunk)}"
            try:
                resp = self._http().get(url, params=params)
                resp.raise_for_status()
                data = resp.json()
            except Exception as e:
                logger.error(f"TicketGet failed for {chunk}: {e}")
                continue
            if isinstance(data, dict) and data.get("Error"):
                logger.error(f"TicketGet error for {chunk}: {data['Error']}")
                continue
            tickets = data.get("Ticket") if isinstance(data, dict) else None
            if isinstance(tickets, dict):
                tickets = [tickets]
            if tickets:
                results.extend(tickets)
        return results

    # ------------------------------------------------------------------ #
    # User name resolution
    # ------------------------------------------------------------------ #
    def _harvest_user_names(self, ticket: dict):
        """Map CreateBy ids -> display names from agent-authored articles."""
        if (ticket.get("Owner") or "") in self.BOT_OWNER_LOGINS:
            return
        for art in ticket.get("Article") or []:
            if str(art.get("SenderType")) == "agent":
                uid = art.get("CreateBy")
                name = _parse_from_name(art.get("From") or "")
                if uid is not None and name:
                    ZnunyClient._user_names[str(uid)] = name

    def _name_for(self, user_id, fallback: str = "") -> str:
        if user_id is None:
            return fallback
        return ZnunyClient._user_names.get(str(user_id), fallback)

    # ------------------------------------------------------------------ #
    # Helpers
    # ------------------------------------------------------------------ #
    def _zoom_url(self, ticket_id: str) -> str:
        return f"{self.base_url}/otrs/index.pl?Action=AgentTicketZoom;TicketID={ticket_id}"

    def _ticket_to_summary(self, t: dict) -> dict:
        """Build the open-ticket summary dict (matches the old service-view shape)."""
        tid = str(t.get("TicketID", ""))
        number = str(t.get("TicketNumber", ""))
        if number and tid:
            ZnunyClient._number_to_id_cache[number] = tid
        return {
            "ticket_number": number,
            "title": t.get("Title") or "",
            "href": self._zoom_url(tid),
            "state": t.get("State") or "",
            "queue": t.get("Queue") or "",
            "owner": t.get("Owner") or "",
            "priority": t.get("Priority") or "",
        }

    def _resolve_ticket_id(self, ticket_number: str) -> str | None:
        """Resolve a Znuny ticket number to its internal TicketID."""
        cached = ZnunyClient._number_to_id_cache.get(ticket_number)
        if cached:
            return cached
        ids = self._ticket_search(TicketNumber=ticket_number)
        if ids:
            ZnunyClient._number_to_id_cache[ticket_number] = ids[0]
            return ids[0]
        return None

    def _is_cache_valid(self) -> bool:
        if self._open_tickets_cache is None or self._cache_timestamp is None:
            return False
        return (time.time() - self._cache_timestamp) < CACHE_TTL_SECONDS

    def _evict_stale_cache(self):
        """Drop expired and overflowing entries from the details cache."""
        cache = ZnunyClient._shared_details_cache
        if not cache:
            return
        now = time.time()
        stale = [k for k, (_, ts) in cache.items() if now - ts > CACHE_TTL_SECONDS]
        for k in stale:
            cache.pop(k, None)
        # Hard cap: drop oldest entries if still over the limit
        if len(cache) > MAX_DETAIL_CACHE_SIZE:
            for k in sorted(cache, key=lambda kk: cache[kk][1])[:len(cache) - MAX_DETAIL_CACHE_SIZE]:
                cache.pop(k, None)

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #
    def get_open_tickets(self, force_refresh: bool = False) -> list[dict]:
        """Get all open ISP-service tickets from Znuny.

        Returns list of dicts with ticket_number, title, href, state, queue,
        owner, priority. TTL-cached (6 min) to avoid repeated fetches.
        """
        if not force_refresh and self._is_cache_valid():
            logger.debug(f"Using cached open tickets (age: {int(time.time() - self._cache_timestamp)}s)")
            return self._open_tickets_cache

        with ZnunyClient._page_lock:
            if not force_refresh and self._is_cache_valid():
                return self._open_tickets_cache

            ids = self._ticket_search(
                Services=[ISP_SERVICE_NAME],
                StateType="Open",
                Limit=2000,
            )
            if not ids:
                logger.info("Znuny: no open ISP tickets found")
                self._open_tickets_cache = []
                self._cache_timestamp = time.time()
                return []

            tickets = self._ticket_get(ids, with_articles=False)
            summaries = [self._ticket_to_summary(t) for t in tickets]
            logger.info(f"Znuny service: found {len(summaries)} open tickets")
            self._open_tickets_cache = summaries
            self._cache_timestamp = time.time()
            return summaries

    def clear_cache(self):
        """Clear all caches (class-level)."""
        ZnunyClient._shared_open_tickets_cache = None
        ZnunyClient._shared_cache_timestamp = None
        ZnunyClient._shared_details_cache = {}
        ZnunyClient._shared_last_login_check = 0

    def search_by_title(self, search_term: str) -> list[dict]:
        """Find tickets whose title contains search_term as a complete token
        (not as a substring of a longer id — e.g. ticket "165" must not match a
        title containing "1650639").

        Checks the cached open-ticket list first (zero requests for tickets that
        are currently open — the common case during sync), then falls back to a
        server-side TicketSearch by title for anything else (closed tickets or
        other services). The server-side search itself is substring-based
        (Title=*term*), so its candidates are re-filtered with the same exact
        check before being trusted. Junk-queue tickets are left out.

        Returns list of dicts with ticket_number, title, href, state, queue,
        owner, priority.
        """
        # 1) Serve from the already-loaded open-ticket cache when possible.
        cached_matches = [
            t for t in self.get_open_tickets()
            if _title_has_ticket_id(t.get("title", ""), search_term)
            and not is_junk_queue(t.get("queue"))
        ]
        if cached_matches:
            logger.info(f"Znuny search for '{search_term}': {len(cached_matches)} in open cache")
            return cached_matches

        # 2) Fall back to a server-side title search (any state / other services).
        ids = self._ticket_search(Title=f"*{search_term}*")
        if not ids:
            logger.info(f"Znuny search for '{search_term}': not found")
            return []

        tickets = self._ticket_get(ids, with_articles=False)
        matching = [
            self._ticket_to_summary(t)
            for t in tickets
            if _title_has_ticket_id(t.get("Title") or "", search_term)
            and not is_junk_queue(t.get("Queue"))
        ]
        if matching:
            logger.info(f"Znuny search for '{search_term}': found {len(matching)} via TicketSearch")
        else:
            logger.info(f"Znuny search for '{search_term}': {len(ids)} candidates but no title match")
        return matching

    def search_closed_by_account(self, account: str, ticket_id: str = None) -> list[dict]:
        """Search Znuny tickets (any state, except the Junk queue) by account
        number via Fulltext.

        Returns list of dicts with ticket_number, title, href, created_at, znuny_url.
        If ticket_id is provided, only returns results whose title contains it.
        """
        if not account:
            return []

        ids = self._ticket_search(Fulltext=f"*{account}*")
        if not ids:
            logger.info(f"Account search for '{account}': no results")
            return []

        tickets = self._ticket_get(ids, with_articles=False)
        results = []
        for t in tickets:
            tid = str(t.get("TicketID", ""))
            number = str(t.get("TicketNumber", ""))
            if not number or is_junk_queue(t.get("Queue")):
                continue
            znuny_url = self._zoom_url(tid)
            results.append({
                "ticket_number": number,
                "title": t.get("Title") or "",
                "href": znuny_url,
                "created_at": _parse_dt(t.get("Created") or ""),
                "znuny_url": znuny_url,
            })

        logger.info(f"Account search for '{account}': {len(results)} results")

        # Filter by ticket_id if provided
        if ticket_id and results:
            filtered = [r for r in results if _title_has_ticket_id(r["title"], ticket_id)]
            if filtered:
                logger.info(f"Account search: matched ticket_id {ticket_id} in {len(filtered)} results")
                return filtered
            # Fallback: try the title parser for each result
            for r in results:
                extracted = self.extract_isp_ticket_id_from_title(r["title"])
                if extracted["ticket_id"] == ticket_id:
                    logger.info(f"Account search: matched via title parser: {r['ticket_number']}")
                    return [r]
            logger.info(f"Account search: {len(results)} results for '{account}' but none match {ticket_id}")
            return []

        return results

    def _note_get_details_failure(self, ticket_number: str) -> None:
        """Track a failed TicketGet attempt; give up on the ticket after
        MAX_GET_DETAILS_FAILURES consecutive failures (e.g. persistent
        access-denied because the configured agent lacks queue permission)."""
        count = ZnunyClient._get_details_fail_counts.get(ticket_number, 0) + 1
        ZnunyClient._get_details_fail_counts[ticket_number] = count
        if count >= MAX_GET_DETAILS_FAILURES:
            ZnunyClient._get_details_gaveup.add(ticket_number)
            ZnunyClient._get_details_fail_counts.pop(ticket_number, None)
            logger.warning(
                f"Ticket {ticket_number}: TicketGet failed {count} times in a row "
                f"(likely access-denied) — giving up, will no longer be fetched from Znuny"
            )

    def get_ticket_details(self, ticket_number: str, skip_body_fetch: bool = False,
                           bypass_cache: bool = False) -> ZnunyTicketDetails | None:
        """Fetch detailed information about a Znuny ticket.

        TTL-cached: within CACHE_TTL_SECONDS a cached copy is returned with no
        request, unless bypass_cache is set. prefetch_open_ticket_details() can
        warm this cache for all open tickets in a few batched calls.

        Args:
            ticket_number: The Znuny ticket number
            skip_body_fetch: If True, article bodies are left empty (faster, less data)
            bypass_cache: If True, skip the TTL cache and always re-fetch
        """
        self._evict_stale_cache()

        if not bypass_cache:
            cached = self._ticket_details_cache.get(ticket_number)
            if cached and time.time() - cached[1] < CACHE_TTL_SECONDS:
                logger.debug(f"Using cached details for ticket {ticket_number}")
                return cached[0]

        if ticket_number in ZnunyClient._get_details_gaveup:
            return None

        with ZnunyClient._page_lock:
            ticket_id = self._resolve_ticket_id(ticket_number)
            if not ticket_id:
                logger.warning(f"Ticket {ticket_number} could not be resolved to a TicketID")
                self._note_get_details_failure(ticket_number)
                return None
            tickets = self._ticket_get([ticket_id], with_articles=True)
            if not tickets:
                logger.warning(f"Ticket {ticket_number}: TicketGet returned nothing")
                self._note_get_details_failure(ticket_number)
                return None
            ZnunyClient._get_details_fail_counts.pop(ticket_number, None)
            t = tickets[0]
            self._harvest_user_names(t)
            return self._build_details_from_ticket(ticket_number, ticket_id, t, skip_body_fetch)

    def prefetch_open_ticket_details(self) -> int:
        """Batch-refresh details for open tickets whose cache entry is missing/expired.

        Collapses the per-ticket TicketGet calls the sync makes in Step 2 into a
        few batched TicketGet calls (chunks of TICKETGET_BATCH_SIZE). Tickets that
        still have a valid TTL cache entry are skipped, so total data volume is
        unchanged — only the number of round-trips drops. Returns count fetched.
        """
        self._evict_stale_cache()
        open_tickets = self.get_open_tickets()
        if not open_tickets:
            return 0

        now = time.time()
        # {ticket_id: ticket_number} for open tickets that need a (re)fetch
        to_fetch: dict[str, str] = {}
        for summary in open_tickets:
            number = summary["ticket_number"]
            if number in ZnunyClient._get_details_gaveup:
                continue
            cached = self._ticket_details_cache.get(number)
            if cached and now - cached[1] < CACHE_TTL_SECONDS:
                continue
            tid = ZnunyClient._number_to_id_cache.get(number)
            if tid:
                to_fetch[tid] = number

        if not to_fetch:
            return 0

        with ZnunyClient._page_lock:
            tickets = self._ticket_get(list(to_fetch.keys()), with_articles=True)
            # Harvest names across the whole batch first, so a ticket created by an
            # agent who only appears in another ticket's article still resolves.
            for t in tickets:
                self._harvest_user_names(t)
            for t in tickets:
                number = str(t.get("TicketNumber", ""))
                if number:
                    self._build_details_from_ticket(number, str(t.get("TicketID", "")), t,
                                                    skip_body_fetch=False)
        logger.info(f"Prefetched details for {len(tickets)} open tickets ({len(to_fetch)} stale, batched)")
        return len(tickets)

    def get_tickets_by_creators(self, user_ids: list, changed_since: str = None) -> list[dict]:
        """Fetch tickets created by the given Znuny user ids, across every
        service and state (not limited to OAN/open like get_open_tickets).

        Used for the staff-scoped "creator sweep" so each tracked agent's full
        ticket set is ingested. When changed_since (a "YYYY-MM-DD HH:MM:SS" string
        in Znuny system time) is given, only tickets changed at/after that time
        are returned — used for cheap incremental runs after the initial backfill.

        Returns a list of dicts:
            {"details": ZnunyTicketDetails, "title": str,
             "state_type": str (e.g. "open"/"closed"), "closed_at": datetime|None}
        closed_at is the ticket's last-changed time when StateType is closed
        (Znuny TicketGet has no dedicated close timestamp), else None.
        """
        uids = [int(u) for u in user_ids if str(u).isdigit()]
        if not uids:
            return []

        criteria = dict(CreatedUserIDs=uids, Limit=20000)
        if changed_since:
            criteria["TicketChangeTimeNewerDate"] = changed_since
        ids = self._ticket_search(**criteria)
        out = self._fetch_and_build(ids)
        logger.info(f"Creator sweep: fetched {len(out)} tickets for {len(uids)} users")
        return out

    def get_tickets_changed_since(self, changed_since: str) -> list[dict]:
        """Fetch ALL Znuny tickets (every service/creator/state) changed at/after
        `changed_since` ("YYYY-MM-DD HH:MM:SS", Znuny system time). Used to keep
        the current day complete for every ticket type, not just OAN. Returns the
        same item dicts as get_tickets_by_creators."""
        if not changed_since:
            return []
        ids = self._ticket_search(TicketChangeTimeNewerDate=changed_since, Limit=20000)
        out = self._fetch_and_build(ids)
        logger.info(f"Changed-since sweep: fetched {len(out)} tickets since {changed_since}")
        return out

    def _fetch_and_build(self, ids: list) -> list[dict]:
        """Batched TicketGet(+articles) for the given TicketIDs -> item dicts
        {details, title, state_type, closed_at}. Harvests creator names per batch."""
        if not ids:
            return []
        out: list[dict] = []
        with ZnunyClient._page_lock:
            for i in range(0, len(ids), TICKETGET_BATCH_SIZE):
                chunk = ids[i:i + TICKETGET_BATCH_SIZE]
                tickets = self._ticket_get(chunk, with_articles=True)
                # Harvest names across the whole batch first so creators resolve.
                for t in tickets:
                    self._harvest_user_names(t)
                for t in tickets:
                    number = str(t.get("TicketNumber", ""))
                    tid = str(t.get("TicketID", ""))
                    if not number:
                        continue
                    details = self._build_details_from_ticket(number, tid, t, skip_body_fetch=False)
                    state_type = str(t.get("StateType", "")).lower()
                    closed_at = _parse_dt(t.get("Changed") or "") if state_type == "closed" else None
                    out.append({
                        "details": details,
                        "title": t.get("Title") or "",
                        "state_type": state_type,
                        "closed_at": closed_at,
                    })
        return out

    def _build_details_from_ticket(self, ticket_number: str, ticket_id: str, t: dict,
                                   skip_body_fetch: bool) -> ZnunyTicketDetails:
        """Build (and cache) a ZnunyTicketDetails from a TicketGet ticket dict.

        Assumes agent display names have already been harvested from `t` (and,
        ideally, from the rest of the same batch) via _harvest_user_names().
        """
        znuny_url = self._zoom_url(ticket_id)
        created_at = _parse_dt(t.get("Created") or "")
        # Display string must reflect the converted Maldives time, not the raw UTC API string.
        created_at_str = created_at.strftime("%Y-%m-%d %H:%M:%S") if created_at else ""
        owner = t.get("Owner") or ""
        state = t.get("State") or ""
        queue = t.get("Queue") or ""
        priority = t.get("Priority") or ""
        is_bot_owner = owner in self.BOT_OWNER_LOGINS
        created_by = owner if is_bot_owner else self._name_for(t.get("CreateBy"), fallback=owner)

        raw_articles = t.get("Article") or []
        total_on_page = len(raw_articles)

        articles: list[ZnunyArticle] = []
        for a in raw_articles:
            try:
                art_num = int(a.get("ArticleNumber", 0))
            except (TypeError, ValueError):
                continue
            from_str = a.get("From") or ""
            sender = _parse_from_name(from_str)
            try:
                via = CHANNEL_VIA.get(int(a.get("CommunicationChannelID")), "")
            except (TypeError, ValueError):
                via = ""
            art_created = _parse_dt(a.get("CreateTime") or "")
            art_created_str = art_created.strftime("%Y-%m-%d %H:%M:%S") if art_created else ""

            # Attribute notes to the staff who wrote them (agent-sender articles only).
            # The bot-owner fallback only applies to Phone-channel articles: that's
            # writerbot's own ticket-creation article, whose From header leaks the
            # customer's identity instead of the bot's. Confirmed against production
            # data that this is Phone-channel-specific (every Phone article on a
            # writerbot-owned ticket has the broken From; zero Internal articles do)
            # -- so scoping the fallback to `via` here, rather than blanket-applying
            # it to every article on the ticket, keeps other agents' genuine Internal
            # notes/closes on a bot-owned ticket attributed to themselves instead of
            # being overwritten with "writerbot".
            is_agent = str(a.get("SenderType")) == "agent"
            if is_agent:
                if is_bot_owner and via == "Phone":
                    art_created_by = owner
                else:
                    art_created_by = sender or self._name_for(a.get("CreateBy"), "")
            else:
                art_created_by = ""

            body = "" if skip_body_fetch else (a.get("Body") or "")

            articles.append(ZnunyArticle(
                article_number=art_num,
                sender=sender,
                via=via,
                subject=a.get("Subject") or "",
                created_at=art_created,
                created_at_str=art_created_str,
                created_by=art_created_by,
                body=body,
            ))

        # Sort newest-first (descending) to match the previous client's ordering.
        articles.sort(key=lambda a: a.article_number, reverse=True)

        # Extract address from the first phone article body
        address = ""
        for article in articles:
            if article.via == "Phone" and article.body:
                for line in article.body.split('\n'):
                    line_lower = line.lower().strip()
                    if line_lower.startswith('address:') or line_lower.startswith('location:'):
                        addr = line.split(':', 1)[1].strip() if ':' in line else ''
                        if addr:
                            address = addr
                            break
                    elif any(ind in line_lower for ind in
                             ['flat', 'floor', 'building', 'street', 'road', 'lane', 'magu', 'hingun']):
                        address = line.strip()
                        break
                if address:
                    break

        logger.info(
            f"Fetched details for ticket {ticket_number}: created by {created_by}, "
            f"{len(articles)} articles, address={address[:30] if address else 'none'}"
        )

        details = ZnunyTicketDetails(
            ticket_number=ticket_number,
            created_at=created_at,
            created_at_str=created_at_str,
            created_by=created_by,
            owner=owner,
            state=state,
            queue=queue,
            priority=priority,
            address=address,
            znuny_url=znuny_url,
            articles=articles,
            total_article_count=total_on_page,
        )

        self._ticket_details_cache[ticket_number] = (details, time.time())
        return details

    def get_all_ticket_details(self) -> list[ZnunyTicketDetails]:
        """Fetch details for all open tickets."""
        all_tickets = self.get_open_tickets()
        details = []
        for ticket in all_tickets:
            ticket_number = ticket.get("ticket_number")
            if ticket_number:
                detail = self.get_ticket_details(ticket_number)
                if detail:
                    details.append(detail)
        logger.info(f"Fetched details for {len(details)} tickets")
        return details

    def get_site_visit_tickets(self) -> list[dict]:
        """Get all open tickets that have 'site visit' in their title."""
        all_tickets = self.get_open_tickets()
        if not all_tickets:
            return []
        site_visit_tickets = [
            t for t in all_tickets
            if "site visit" in t.get("title", "").lower()
        ]
        logger.info(f"Found {len(site_visit_tickets)} site visit tickets")
        return site_visit_tickets

    def extract_isp_ticket_id_from_title(self, title: str) -> dict:
        """
        Extract ISP portal ticket ID from a Znuny ticket title.
        Returns dict with portal and ticket_id if found.

        Common title formats:
        - "Dhiraagu - New Service - TGR1A-802 / Service #: BB20213001 / Order ID: 0125858440"
        - "Ooredoo - Relocation - H09-15-07 / 152402"
        - "Ooredoo - Fault - H09-15-07 / Ticket #: 153021"
        - "ROL - Fault - ROL250141"
        - "Medianet - New Service - V3-A-1202 / Account #: 4662628672154865/ Ticket #: S34987"
        """
        result = {"portal": None, "ticket_id": None, "address": None}

        title_lower = title.lower()

        # Detect portal
        if "dhiraagu" in title_lower:
            result["portal"] = "dhiraagu"
            # Extract Order ID or Service #
            order_match = re.search(r"Order ID:\s*(\d+)", title, re.IGNORECASE)
            if order_match:
                result["ticket_id"] = order_match.group(1)
            else:
                service_match = re.search(r"Service #:\s*(\w+)", title, re.IGNORECASE)
                if service_match:
                    result["ticket_id"] = service_match.group(1)

        elif "ooredoo" in title_lower:
            result["portal"] = "ooredoo"
            # Extract ticket number from "Ticket ID: XXXXXX", "Ticket #: XXXXXX", or after /
            ooredoo_match = re.search(r"Ticket\s*ID\W*(\d{5,})", title, re.IGNORECASE)
            if not ooredoo_match:
                ooredoo_match = re.search(r"Ticket\s*#[:\s]*(\d{5,})", title, re.IGNORECASE)
            if not ooredoo_match:
                # Fallback: number directly after / (old format)
                ooredoo_match = re.search(r"/\s*(\d{5,})", title)
            if ooredoo_match:
                result["ticket_id"] = ooredoo_match.group(1)

        elif "rol" in title_lower:
            result["portal"] = "rol"
            # Extract ROL ticket ID (format: ROL + digits)
            rol_match = re.search(r"(ROL\d+)", title, re.IGNORECASE)
            if rol_match:
                result["ticket_id"] = rol_match.group(1)

        elif "medianet" in title_lower:
            result["portal"] = "medianet"
            # Extract Medianet ticket ID (formats: "Ticket #: S34851", "SR-12345", "S34851")
            medianet_match = re.search(r"Ticket\s*#[:\s]*(\S+)", title, re.IGNORECASE)
            if not medianet_match:
                medianet_match = re.search(r"(SR-\d+|S\d{4,})", title, re.IGNORECASE)
            if medianet_match:
                result["ticket_id"] = medianet_match.group(1).strip()

        # Try to extract address (usually between - and / or after specific patterns)
        addr_match = re.search(r"-\s+([A-Z0-9]+-[A-Z0-9]+(?:-\d+)?)\s*[/|]", title)
        if addr_match:
            result["address"] = addr_match.group(1)

        return result

    async def check_ticket_in_znuny(self, portal_ticket_id: str, customer_name: str = None) -> tuple[bool, str | None]:
        """Check if a portal ticket exists in Znuny by searching subject."""
        return self.check_ticket_sync(portal_ticket_id)

    def check_ticket_sync(self, portal_ticket_id: str) -> tuple[bool, str | None]:
        """Check if a portal ticket exists in Znuny. Returns (exists, znuny_number | None)."""
        results = self.search_by_title(portal_ticket_id)
        if results:
            return True, results[0].get("ticket_number")
        return False, None

    def _get_browser_memory_mb(self) -> float:
        """No browser in the REST client; kept for interface compatibility."""
        return 0.0

    def close(self, force: bool = False):
        """Close the HTTP session. By default keeps it alive for reuse."""
        if not force:
            logger.debug("Znuny close called but keeping HTTP session alive for reuse")
            return
        ZnunyClient.force_close()

    @classmethod
    def force_close(cls):
        """Close the shared HTTP client."""
        if cls._shared_http is not None:
            try:
                cls._shared_http.close()
            except Exception:
                pass
            cls._shared_http = None
        cls._shared_logged_in = False
        cls._shared_last_login_check = 0
        logger.info("Znuny HTTP session closed")

    def __del__(self):
        # Don't close on garbage collection - keep session alive
        pass


# Synchronous wrapper for backward compatibility
class ZnunyClientSync:
    """Synchronous Znuny client wrapper."""

    def __init__(self):
        self._client = None

    def _get_client(self) -> ZnunyClient:
        if not self._client:
            self._client = ZnunyClient()
        return self._client

    def check_ticket_in_znuny(self, portal_ticket_id: str, customer_name: str = None) -> tuple[bool, str | None]:
        """Check if ticket exists in Znuny."""
        return self._get_client().check_ticket_sync(portal_ticket_id)

    def close(self, force: bool = False):
        """Close the client. By default keeps session alive for reuse."""
        if self._client:
            self._client.close(force=force)
            self._client = None