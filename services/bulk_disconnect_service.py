"""Bulk disconnection tickets from an SMx bulk-delete report.

The SMxCreator's bulk delete writes a status workbook per run
(bulk-delete-YYYYMMDD-HHMMSS-<id>.xlsx, sheet "Status") with the columns
ONTID, PortDescription, Compared as, Status, Port status, Services, Details.
For every row SMx actually deleted, this creates the Znuny "Disconnect"
ticket the NOC would otherwise create by hand, and closes it -- the same
two-article shape as the hand-made ones (checked against ~400 live tickets,
2026-12): a Phone article describing the disconnect, then an internal
"Close - Configured - Disconnect" note, state Closed Successful.

Two steps, never one:

1. **Check** (read-only): for each row, the customer user (the port
   description, or "Compared as" when SMx stripped a prefix such as Medianet's
   "M-") must exist in Znuny, its CustomerID must be the row's ONT ID (in this
   Znuny the CustomerID is the ONT/address code), the services must belong to
   one known ISP, and the customer must not already have a Disconnect ticket
   from the last RECENT_DAYS days. Nothing is written anywhere.
2. **Execute**: only the rows the admin ticked on the check's results, and
   each row is checked again live right before its ticket is created.

Optional, per run: set each customer user to "invalid-temporarily", as the
NOC's standard close note says they do. It needs an agent with admin access
to Customer Users; the close note only claims it when it actually happened.
"""

from __future__ import annotations

import html
import io
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from utils.logger import get_logger

logger = get_logger("bulk_disconnect")

HEADERS = ("ONTID", "PortDescription", "Compared as", "Status", "Port status", "Services", "Details")
MAX_ROWS = 500
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
RECENT_DAYS = 30
JOB_TTL_SECONDS = 6 * 60 * 60
ROW_KEY = "_row"   # the row's spreadsheet row number in the uploaded workbook

DISCONNECT_TYPE = "Disconnect"
CLOSED_STATE = "Closed Successful"
OPEN_STATE = "Open"
INVALID_VALIDITY = "invalid-temporarily"
CLOSE_SUBJECT = "Close - Configured - Disconnect"

# ISP as SMx names it (service-name prefix) -> how Znuny tickets name it, and
# the label its tickets use for the customer user ("Service #" / "Account #").
ISPS = {
    "dhiraagu": ("Dhiraagu", "Service #"),
    "ooredoo": ("Ooredoo", "Account #"),
    "medianet": ("Medianet", "Account #"),
    "rol": ("ROL", "Service #"),
}
EMAIL_DOMAIN_ISP = {"dhiraagu.mv": "dhiraagu", "ooredoo.mv": "ooredoo", "medianet.mv": "medianet"}

_PORT_RE = re.compile(r"\bg(\d+)\b", re.I)


class BulkDisconnectError(Exception):
    """The upload can't be used (wrong file, wrong columns, too many rows)."""


# --------------------------------------------------------------------------- #
# Report parsing (pure)
# --------------------------------------------------------------------------- #
def _cell(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return str(v).strip()


def parse_report(data: bytes) -> list[dict]:
    """Rows of an SMx bulk-delete status workbook, as dicts keyed by HEADERS.
    Raises BulkDisconnectError when the file isn't one."""
    if not data:
        raise BulkDisconnectError("The file is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise BulkDisconnectError("The file is larger than 5 MB.")
    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise BulkDisconnectError("This isn't an .xlsx workbook.")
    try:
        ws = wb["Status"] if "Status" in wb.sheetnames else wb.worksheets[0]
        it = ws.iter_rows(values_only=True)
        header = [_cell(h) for h in next(it, ())]
        first_row = (ws.min_row or 1) + 1      # spreadsheet row of the first data row
        cols = {h.lower(): i for i, h in enumerate(header) if h}
        missing = [h for h in ("ONTID", "PortDescription", "Status", "Services") if h.lower() not in cols]
        if missing:
            raise BulkDisconnectError(
                "This isn't an SMx bulk-delete report: missing column(s) " + ", ".join(missing) + ".")
        rows = []
        for excel_row, values in enumerate(it, start=first_row):
            values = list(values or ())
            row = {h: _cell(values[cols[h.lower()]]) if h.lower() in cols and cols[h.lower()] < len(values)
                   else "" for h in HEADERS}
            if not any(row.values()):
                continue
            row[ROW_KEY] = excel_row
            rows.append(row)
            if len(rows) > MAX_ROWS:
                raise BulkDisconnectError(f"More than {MAX_ROWS} rows; split the report.")
    finally:
        wb.close()
    if not rows:
        raise BulkDisconnectError("The report has no rows.")
    return rows


def customer_user_of(row: dict) -> str:
    """The Znuny customer user login: the port description SMx matched
    ("Compared as", i.e. without a removed prefix like "M-"), else the file's."""
    return (row.get("Compared as") or row.get("PortDescription") or "").strip()


MAX_PREFIXES = 20
MAX_PREFIX_LEN = 10


def parse_prefixes(text: str) -> list[str]:
    """The port-description prefixes the admin typed in the upload form's
    textarea, comma separated ("M-, D-, C-"; they are not read from the
    report). Longest first so "MN-" wins over "M". Raises BulkDisconnectError
    on junk."""
    found = []
    for p in re.split(r"[,;\s]+", text or ""):
        p = p.strip()
        if p and p.upper() not in (f.upper() for f in found):
            found.append(p)
    if len(found) > MAX_PREFIXES:
        raise BulkDisconnectError(f"More than {MAX_PREFIXES} prefixes.")
    long = [p for p in found if len(p) > MAX_PREFIX_LEN]
    if long:
        raise BulkDisconnectError(f"Prefix too long: {long[0]} (at most {MAX_PREFIX_LEN} characters).")
    return sorted(found, key=len, reverse=True)


def strip_prefix(value: str, prefixes: list[str]) -> str:
    """`value` without the first of `prefixes` it starts with (case ignored).
    Only one prefix is removed, and never the whole value."""
    for p in prefixes:
        if len(value) > len(p) and value[:len(p)].upper() == p.upper():
            return value[len(p):].strip()
    return value


def apply_prefixes(rows: list[dict], prefixes: list[str]) -> list[dict]:
    """Ignore the admin's prefixes when matching a port description to the
    customer user (the account): the stripped value goes in "Compared as",
    which is what customer_user_of() reads, so it is carried into execute and
    the page still shows the file's original PortDescription beside it."""
    if not prefixes:
        return rows
    for row in rows:
        base = customer_user_of(row)
        stripped = strip_prefix(base, prefixes)
        if stripped and stripped != base:
            row["Compared as"] = stripped
    return rows


def isps_of(services: str) -> list[str]:
    """ISP keys named by the row's services ("g3: Medianet_MGMT, Medianet_WIFI")."""
    found = []
    for name in re.split(r"[,;]", re.sub(r"\bg\d+\s*:", ",", services or "", flags=re.I)):
        prefix = name.strip().split("_", 1)[0].lower()
        if prefix in ISPS and prefix not in found:
            found.append(prefix)
    return found


def ports_of(row: dict) -> str:
    """ONT port number(s) the services were on, from "g1 down" / "g3: ...": "1" or "1, 3"."""
    ports = []
    for text in (row.get("Port status"), row.get("Services")):
        for p in _PORT_RE.findall(text or ""):
            if p not in ports:
                ports.append(p)
    return ", ".join(ports)


def service_names(services: str) -> list[str]:
    return [n.strip() for n in re.split(r"[,;]", re.sub(r"\bg\d+\s*:", ",", services or "", flags=re.I))
            if n.strip()]


def same_code(a: str, b: str) -> bool:
    """ONT/address codes compare case-insensitively, ignoring spaces."""
    def norm(s):
        return re.sub(r"\s+", "", s or "").upper()
    return bool(norm(a)) and norm(a) == norm(b)


# --------------------------------------------------------------------------- #
# Ticket text (pure) -- shaped like the NOC's hand-made Disconnect tickets
# --------------------------------------------------------------------------- #
# Articles are HTML, like the hand-made ones (bold heading, bold port number).
HTML_CONTENT_TYPE = "text/html; charset=utf8"


def _html_body(lines: list) -> str:
    """Lines that are already HTML (values escaped, markup intended), joined
    the way Znuny's rich-text editor writes them."""
    return "<br />\n".join(lines)


def html_to_text(body: str) -> str:
    """Plain-text form of an article body."""
    return html.unescape(re.sub(r"<[^>]+>", "", body.replace("<br />\n", "\n")))


def build_ticket(row: dict, customer: dict, isp: str, report_name: str) -> tuple[dict, dict]:
    """(Ticket, first Article) for TicketCreate."""
    from services.znuny_create_service import PORTAL_QUEUE, PRIORITY_ID, SERVICE_NAME, SLA_NAME

    isp_name, label = ISPS[isp]
    login = customer["login"]
    ont = row["ONTID"]
    names = service_names(row.get("Services"))
    title = f"{isp_name} - Bulk Disconnect - {ont} / {label}: {login}"
    if isp != "medianet" and names:
        title += f" / {names[0]}"
    e = html.escape
    body = _html_body([
        f"<strong>{e(isp_name)} - Disconnect</strong>",
        f"{e(label)} : {e(login)}",
        f"Address: {e(ont)}",
        f"Customer Name: {e(customer.get('last_name') or '')}",
        f"Phone : {e(customer.get('phone') or '')}",
        f"HDC ONT Port: {e(ports_of(row))}",
        f"Services Removed: {e(', '.join(names))}",
        f"Disconnect Reason: Bulk disconnection, services removed from SMx ({e(report_name)})",
    ])
    ticket = {
        "Title": title,
        "Queue": PORTAL_QUEUE[isp],
        "State": OPEN_STATE,
        "PriorityID": PRIORITY_ID,
        "Type": DISCONNECT_TYPE,
        "CustomerUser": login,
        "Service": SERVICE_NAME,
        "SLA": SLA_NAME,
    }
    article = {
        "Subject": title,
        "Body": body,
        "ContentType": HTML_CONTENT_TYPE,
        "CommunicationChannel": "Phone",
        "SenderType": "customer",
        "IsVisibleForCustomer": 1,
    }
    if customer.get("email"):
        sender = f"{login} {customer.get('last_name') or ''}".strip()
        article["From"] = f'"{sender}" <{customer["email"]}>'
    return ticket, article


def close_article(row: dict, login: str, invalidated: bool) -> dict:
    e = html.escape
    ont = e(row["ONTID"])
    removed = "Configuration removed from SMX"
    if invalidated:
        removed += f' and Customer User Valid Changed to "{INVALID_VALIDITY}"'
    body = _html_body([
        "<strong>Disconnect - Configured - Closed</strong>",
        f"Address: {ont}",
        f"Service # : {e(login)}",
        "",
        f"Configurations Removed from HDC ONT Port <strong>{e(ports_of(row))}</strong> on {ont}.",
        "",
        removed + ".",
    ])
    return {
        "Subject": CLOSE_SUBJECT,
        "Body": body,
        "ContentType": HTML_CONTENT_TYPE,
        "CommunicationChannel": "Internal",
        "SenderType": "agent",
        "IsVisibleForCustomer": 1,
    }


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #
def static_blockers(row: dict) -> tuple[list, Optional[str]]:
    """Problems visible in the report itself: (blockers, isp)."""
    blockers = []
    if row.get("Status", "").lower() != "deleted":
        detail = f" ({row['Details']})" if row.get("Details") else ""
        blockers.append(f"Not deleted in SMx: status '{row.get('Status') or '-'}'{detail}.")
    if not row.get("ONTID"):
        blockers.append("No ONT ID.")
    if not customer_user_of(row):
        blockers.append("No port description (customer user).")
    isps = isps_of(row.get("Services"))
    isp = isps[0] if len(isps) == 1 else None
    if blockers:
        return blockers, isp          # not deleted: the ISP question doesn't arise
    if not isps:
        blockers.append("Can't tell the ISP: no Dhiraagu/Ooredoo/Medianet/ROL service in the Services column.")
    elif len(isps) > 1:
        blockers.append("Services from more than one ISP: " + ", ".join(ISPS[i][0] for i in isps) + ".")
    return blockers, isp


def recent_cutoff_utc() -> str:
    """Znuny stores times in UTC; TicketCreateTimeNewerDate takes that form."""
    return (datetime.now(timezone.utc) - timedelta(days=RECENT_DAYS)).strftime("%Y-%m-%d %H:%M:%S")


def check_row(row: dict, lookup, report_name: str, seen_logins: set) -> dict:
    """Everything known about one row, and whether it may be disconnected.
    `lookup` answers customer_info(login), is_valid(login) and
    recent_disconnects(login); it may raise, which blocks the row."""
    login = customer_user_of(row)
    result = {**row, "customer_user": login, "isp": None, "ports": ports_of(row),
              "customer": None, "customer_valid": None, "recent": [],
              "blockers": [], "notes": [], "title": "", "body": ""}
    blockers, isp = static_blockers(row)
    result["isp"] = isp
    if not blockers:
        # Only rows SMx actually deleted count: a refused row for the same
        # customer must not block the deleted one.
        if login in seen_logins:
            blockers.append(f"Customer user {login} appears more than once in this report.")
        seen_logins.add(login)
    if blockers:
        result["blockers"] = blockers
        return result

    try:
        customer = lookup.customer_info(login)
    except Exception as e:
        result["blockers"] = [f"Couldn't look up customer user {login} in Znuny: {_first_line(e)}"]
        return result
    if not customer:
        result["blockers"] = [f"Znuny has no customer user '{login}'."]
        return result
    result["customer"] = customer

    if not same_code(customer.get("customer_id"), row["ONTID"]):
        blockers.append(f"ONT ID and address don't match: the report's ONT is {row['ONTID']}, the customer "
                        f"user's CustomerID (address) in Znuny is {customer.get('customer_id') or '(empty)'}.")
    email_isp = EMAIL_DOMAIN_ISP.get((customer.get("email") or "").rsplit("@", 1)[-1].lower())
    if email_isp and email_isp != isp:
        blockers.append(f"The customer user is a {ISPS[email_isp][0]} customer ({customer.get('email')}), "
                        f"but the removed services are {ISPS[isp][0]}.")
    try:
        result["customer_valid"] = lookup.is_valid(login)
        if result["customer_valid"] is False:
            result["notes"].append(f"Customer user {login} is already not valid in Znuny.")
    except Exception as e:
        result["notes"].append(f"Couldn't read whether the customer user is valid: {_first_line(e)}")
    try:
        recent = lookup.recent_disconnects(login)
    except Exception as e:
        blockers.append(f"Couldn't check Znuny for an earlier Disconnect ticket: {_first_line(e)}")
        recent = []
    result["recent"] = recent
    if recent:
        nums = ", ".join(f"#{t.get('ticket_number')}" for t in recent)
        blockers.append(f"Already has a Disconnect ticket from the last {RECENT_DAYS} days: {nums}.")

    result["blockers"] = blockers
    if not blockers:
        ticket, article = build_ticket(row, customer, isp, report_name)
        result["title"], result["body"] = ticket["Title"], article["Body"]
    return result


def _first_line(e: Exception) -> str:
    return (str(e).splitlines() or [type(e).__name__])[0]


# --------------------------------------------------------------------------- #
# Znuny access (real), injectable for tests
# --------------------------------------------------------------------------- #
class ZnunyLookup:
    """customer_info / is_valid / recent_disconnects over one Agent-UI browser
    session plus the REST client; also does the writes for execute. Use as a
    context manager (the browser is opened on enter)."""

    def __init__(self, client=None):
        if client is None:
            from znuny_client import ZnunyClient
            client = ZnunyClient()
        self.client = client
        self._ui = None

    def __enter__(self):
        from services.znuny_customer_service import ZnunyAgentUI
        login, password = self.client.create_credentials()
        self._ui = ZnunyAgentUI(self.client.base_url, login, password).__enter__()
        return self

    def __exit__(self, *exc):
        if self._ui:
            self._ui.__exit__(*exc)
        return False

    def customer_info(self, login):
        return self._ui.customer_user_info(login)

    def is_valid(self, login):
        return self._ui.customer_user_is_valid(login)

    def recent_disconnects(self, login):
        return self.client.tickets_for_customer_user(login, types=[DISCONNECT_TYPE],
                                                     created_after=recent_cutoff_utc())

    def can_invalidate(self):
        return self._ui.can_edit_customer_users()

    def invalidate(self, login):
        self._ui.set_customer_user_valid(login, INVALID_VALIDITY)

    def create_ticket(self, ticket, article):
        return self.client.create_ticket(ticket, article)

    def close_ticket(self, ticket_id, article):
        return self.client.update_ticket(ticket_id, ticket={"State": CLOSED_STATE}, article=article)

    def zoom_url(self, ticket_id):
        return self.client.zoom_url(ticket_id)


# --------------------------------------------------------------------------- #
# Results workbook: the uploaded report, with the check and ticket columns added
# --------------------------------------------------------------------------- #
RESULT_HEADERS = ("Customer user", "ISP", "Customer name (Znuny)", "CustomerID (Znuny)", "Check",
                  "Check details", "Result", "Ticket #", "Ticket URL", "Ticket title",
                  "Customer user set invalid-temporarily", "Result details")
RESULT_LABELS = {
    "closed": "Created & closed",
    "not_closed": "Created, NOT closed",
    "skipped": "Skipped",
    "failed": "Failed",
    "pending": "Pending",
}


def results_filename(report_name: str) -> str:
    stem = re.sub(r"\.xlsx?$", "", report_name or "bulk-delete", flags=re.I)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "bulk-delete"
    return f"{stem}-tickets.xlsx"


def build_results_workbook(source: bytes, check_rows: list, execute: Optional[dict] = None) -> bytes:
    """The uploaded workbook, everything in it kept, with RESULT_HEADERS added
    to its report sheet: what the check found for each row and, once tickets
    were sent, each row's ticket. A column already headed with one of those
    names (a results file uploaded again) is overwritten, not duplicated."""
    import openpyxl
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = openpyxl.load_workbook(io.BytesIO(source))
    ws = wb["Status"] if "Status" in wb.sheetnames else wb.worksheets[0]
    header_row = ws.min_row or 1
    existing = {}
    for cell in ws[header_row]:
        name = _cell(cell.value)
        if name:
            existing[name.lower()] = cell.column
    next_col = ws.max_column + 1
    cols = {}
    for name in RESULT_HEADERS:
        col = existing.get(name.lower())
        if col is None:
            col, next_col = next_col, next_col + 1
            ws.column_dimensions[get_column_letter(col)].width = 45 if "details" in name.lower() or \
                name in ("Ticket URL", "Ticket title") else 20
        cols[name] = col
        head = ws.cell(row=header_row, column=col, value=name)
        head.font = Font(bold=True)

    def put(row, name, value, link=None):
        cell = ws.cell(row=row, column=cols[name])
        value = ILLEGAL_CHARACTERS_RE.sub("", value) if isinstance(value, str) else value
        cell.value = value if value not in ("", None) else None
        if isinstance(cell.value, str) and cell.value.startswith("="):
            cell.data_type = "s"          # text from the file or Znuny, never a formula
        if link:
            cell.hyperlink = link
            cell.font = Font(color="0563C1", underline="single")

    sent = {}
    if execute:
        sent = {r["index"]: r for r in execute.get("rows", [])}
    for i, r in enumerate(check_rows):
        row = r.get(ROW_KEY)
        if not row:
            continue
        c = r.get("customer") or {}
        put(row, "Customer user", r.get("customer_user"))
        put(row, "ISP", ISPS[r["isp"]][0] if r.get("isp") in ISPS else "")
        put(row, "Customer name (Znuny)", c.get("last_name"))
        put(row, "CustomerID (Znuny)", c.get("customer_id"))
        put(row, "Check", "Blocked" if r.get("blockers") else "Ready")
        put(row, "Check details", "\n".join(list(r.get("blockers") or []) + list(r.get("notes") or [])))
        out = sent.get(i)
        if not execute:
            result = "Not sent to Znuny"
        elif out is None:
            result = "Not selected"
        else:
            result = RESULT_LABELS.get(out.get("status"), out.get("status") or "")
        put(row, "Result", result)
        out = out or {}
        url = out.get("url") or ""
        number = out.get("ticket_number") or ""
        put(row, "Ticket #", number, link=url or None)
        put(row, "Ticket URL", url, link=url or None)
        put(row, "Ticket title", out.get("title") or ("" if execute else r.get("title")))
        put(row, "Customer user set invalid-temporarily",
            ("Yes" if out.get("invalidated") else "No") if number else "")
        put(row, "Result details", (out.get("message") or "").strip())

    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# Jobs (check / execute run in the background; the page polls)
# --------------------------------------------------------------------------- #
class BulkDisconnectJobs:
    def __init__(self, lookup_factory=None, db_factory=None):
        self._lookup_factory = lookup_factory or ZnunyLookup
        self._db_factory = db_factory
        self._jobs: dict = {}
        self._sources: dict = {}      # check id -> the uploaded workbook's bytes (not in the job JSON)
        self._lock = threading.Lock()
        self._execute_lock = threading.Lock()

    def _db(self):
        if self._db_factory:
            return self._db_factory()
        from database import Database
        return Database()

    def _new(self, kind: str, **extra) -> dict:
        with self._lock:
            now = time.time()
            for jid in [j for j, job in self._jobs.items() if now - job["started"] > JOB_TTL_SECONDS]:
                del self._jobs[jid]
                self._sources.pop(jid, None)
            job = {"id": uuid.uuid4().hex[:12], "kind": kind, "status": "running", "started": now,
                   "done": 0, "total": 0, "error": None, "rows": [], **extra}
            self._jobs[job["id"]] = job
            return job

    def get(self, job_id: str) -> Optional[dict]:
        return self._jobs.get(job_id)

    def _run(self, job, target, *args, wait: bool = False):
        def runner():
            try:
                target(job, *args)
                job["status"] = "done"
            except Exception as e:  # noqa: BLE001 -- surfaced to the page
                logger.error(f"Bulk disconnect {job['kind']} failed: {e}")
                job["status"], job["error"] = "failed", _first_line(e)
        t = threading.Thread(target=runner, name=f"bulk-disconnect-{job['kind']}", daemon=True)
        t.start()
        if wait:
            t.join()
        return job

    # -- step 1: read-only check -------------------------------------------
    def start_check(self, rows: list, report_name: str, user: str = "admin", wait: bool = False,
                    source: Optional[bytes] = None) -> dict:
        job = self._new("check", report_name=report_name, user=user, executed=False,
                        can_invalidate=None, execute_id=None, has_source=bool(source))
        job["total"] = len(rows)
        if source:
            self._sources[job["id"]] = source
        return self._run(job, self._check, rows, wait=wait)

    def _check(self, job, rows):
        seen = set()
        needs_znuny = any(not static_blockers(r)[0] for r in rows)
        if not needs_znuny:
            job["rows"] = [check_row(r, None, job["report_name"], seen) for r in rows]
            job["done"] = len(rows)
            return
        with self._lookup_factory() as lookup:
            try:
                job["can_invalidate"] = bool(lookup.can_invalidate())
            except Exception:
                job["can_invalidate"] = False
            for r in rows:
                job["rows"].append(check_row(r, lookup, job["report_name"], seen))
                job["done"] += 1

    # -- step 2: create + close the approved rows -----------------------------
    def start_execute(self, check_id: str, indexes: list, invalidate: bool, user: str = "admin",
                      wait: bool = False) -> dict:
        check = self.get(check_id)
        if not check or check["kind"] != "check" or check["status"] != "done":
            raise BulkDisconnectError("That check has expired or isn't finished. Upload the report again.")
        if check.get("executed"):
            raise BulkDisconnectError("These rows were already sent to Znuny. Upload the report again to "
                                      "check what's left.")
        indexes = sorted({int(i) for i in indexes})
        if not indexes:
            raise BulkDisconnectError("No rows were selected.")
        rows = check["rows"]
        bad = [i for i in indexes if i < 0 or i >= len(rows) or rows[i]["blockers"]]
        if bad:
            raise BulkDisconnectError("Only rows that passed the check can be selected.")
        if invalidate and not check.get("can_invalidate"):
            raise BulkDisconnectError("The Znuny account can't edit customer users, so they can't be set "
                                      f"to {INVALID_VALIDITY}.")
        if not self._execute_lock.acquire(blocking=False):
            raise BulkDisconnectError("Another bulk disconnection is running. Wait for it to finish.")
        check["executed"] = True
        job = self._new("execute", check_id=check_id, report_name=check["report_name"], user=user,
                        invalidate=bool(invalidate))
        job["total"] = len(indexes)
        check["execute_id"] = job["id"]
        job["rows"] = [{"index": i, "customer_user": rows[i]["customer_user"], "ONTID": rows[i]["ONTID"],
                        "isp": rows[i]["isp"], "status": "pending", "message": ""} for i in indexes]

        def target(job, source_rows, report_name):
            try:
                self._execute(job, source_rows, report_name)
            finally:
                self._execute_lock.release()
        return self._run(job, target, [rows[i] for i in indexes], check["report_name"], wait=wait)

    def _execute(self, job, source_rows, report_name):
        db = self._db()
        with self._lookup_factory() as lookup:
            seen = set()
            for out, src in zip(job["rows"], source_rows):
                self._execute_row(out, src, lookup, report_name, seen, job["invalidate"], db, job["user"])
                job["done"] += 1

    def _execute_row(self, out, src, lookup, report_name, seen, invalidate, db, user):
        original = {h: src.get(h, "") for h in HEADERS}
        fresh = check_row(original, lookup, report_name, seen)   # live, right before creating
        if fresh["blockers"]:
            out["status"], out["message"] = "skipped", " ".join(fresh["blockers"])
            return
        login = fresh["customer_user"]
        ticket, article = build_ticket(original, fresh["customer"], fresh["isp"], report_name)
        try:
            created = lookup.create_ticket(ticket, article)
        except Exception as e:
            out["status"], out["message"] = "failed", f"Znuny refused the ticket: {_first_line(e)}"
            return
        tid = str(created["TicketID"])
        out["ticket_number"] = str(created.get("TicketNumber") or "")
        out["title"] = ticket["Title"]
        out["url"] = lookup.zoom_url(tid)

        invalidated = False
        if invalidate:
            try:
                lookup.invalidate(login)
                invalidated = True
            except Exception as e:
                out["message"] = f"Customer user not changed: {_first_line(e)} "
        out["invalidated"] = invalidated
        try:
            lookup.close_ticket(tid, close_article(original, login, invalidated))
        except Exception as e:
            out["status"] = "not_closed"
            out["message"] += f"Created but NOT closed: {_first_line(e)}. Close it in Znuny."
            self._log(db, "WARNING", f"Bulk disconnect: #{out['ticket_number']} for {login} created but not "
                                     f"closed ({_first_line(e)})", out["url"])
            return
        out["status"] = "closed"
        self._log(db, "INFO", f"Bulk disconnect by {user}: created and closed #{out['ticket_number']} for "
                              f"{login} ({original['ONTID']})" + (", customer user set invalid-temporarily"
                                                                   if invalidated else ""), out["url"])

    # -- the uploaded report with the results added --------------------------
    def results_workbook(self, job_id: str) -> tuple[str, bytes]:
        """(filename, xlsx bytes) for a check job, or the execute job run from
        one: the uploaded workbook with each row's check and ticket added."""
        job = self.get(job_id)
        if job and job["kind"] == "execute":
            job = self.get(job["check_id"])
        if not job or job["kind"] != "check" or job["status"] != "done":
            raise BulkDisconnectError("That check has expired or isn't finished. Upload the report again.")
        source = self._sources.get(job["id"])
        if not source:
            raise BulkDisconnectError("The uploaded file is no longer available. Upload the report again.")
        execute = self.get(job["execute_id"]) if job.get("execute_id") else None
        return results_filename(job["report_name"]), build_results_workbook(source, job["rows"], execute)

    @staticmethod
    def _log(db, level, message, details=None):
        try:
            db.log_system(level, "bulk_disconnect", message, details)
        except Exception:
            pass


_jobs = BulkDisconnectJobs()


def get_jobs() -> BulkDisconnectJobs:
    return _jobs
