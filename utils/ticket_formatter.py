"""Adapter that reuses the standalone formatter's domain layer (formatter/model)
to turn a captured raw ISP detail-page dump into a standardized ticket block.

Kept thin on purpose: detection + formatting live in formatter/model/formatters.py
and are shared with the standalone formatter app, so output stays identical.
"""

from __future__ import annotations

import re
from typing import Optional

from utils.logger import get_logger

logger = get_logger("ticket_formatter")

# Map our portal keys to the keyword the formatter detects on, so detection is
# reliable even when the captured dump doesn't literally contain the ISP name.
_PORTAL_KEYWORD = {
    "dhiraagu": "dhiraagu",
    "ooredoo": "ooredoo",
    "medianet": "medianet",
    "rol": "raajje online",
}


def _get_znuny():
    """Return a Znuny client for the formatter's possible-relocation check
    (account_exists), or None when Znuny isn't configured. Reuses the app's
    own ZnunyClient against the same instance."""
    try:
        from config import Config
        if Config.get_znuny_url() and Config.get_znuny_username() and Config.get_znuny_password():
            from znuny_client import ZnunyClient
            return ZnunyClient()
    except Exception as e:  # pragma: no cover
        logger.warning(f"Znuny verification unavailable: {e}")
    return None


def _get_nocbot():
    """Return a NocBotService for relocation account lookups (see
    NocBotService.lookup_relocation_data), or None when NocBot isn't
    configured. NocBot's service-search is DB-only (no live SMX round trip),
    so unlike the Znuny cross-check this is left on regardless of
    verify_with_znuny -- it's only attempted for tickets whose portal
    ticket_type is "Relocation" anyway, not every ticket."""
    try:
        from services.nocbot_service import NocBotService
        service = NocBotService()
        return service if service.enabled else None
    except Exception as e:  # pragma: no cover
        logger.warning(f"NocBot lookup unavailable: {e}")
        return None


def manual_from_ticket(ticket) -> dict:
    """Auto-fill the formatter's manual fields from a ticket where we can.

    Dhiraagu's only manual field is "Order URL ID" — the /orders/hdc/{id} segment
    of the order URL. Derive it from the ticket's portal_url, falling back to the
    ticket_id, which holds the ORDER number (NOT ticket.account, which holds the
    Service # — see DhiraaguExtractor's FIELD MAPPING note); that's the same
    fallback DhiraaguExtractor.detail_url() uses.

    Medianet's "Ticket URL" is UUID-based (no template to rebuild it from a
    ticket id parsed out of the dump), so it's taken as-is from portal_url --
    captured directly during extraction, reliably present.
    """
    manual: dict = {}
    portal = (getattr(ticket, "portal", "") or "").lower()
    if portal == "dhiraagu":
        order_url_id = None
        portal_url = getattr(ticket, "portal_url", None)
        if portal_url:
            m = re.search(r"/orders/hdc/([^/?#]+)", portal_url)
            if m:
                order_url_id = m.group(1)
        order_url_id = order_url_id or getattr(ticket, "ticket_id", None)
        if order_url_id:
            manual["order_url_id"] = str(order_url_id)
    elif portal == "medianet":
        portal_url = getattr(ticket, "portal_url", None)
        if portal_url:
            manual["ticket_url"] = str(portal_url)
    return manual


def extract_phone(raw_dump: Optional[str], portal: str) -> Optional[str]:
    """Pull the customer's contact number out of a ticket's captured raw dump,
    reusing the same per-portal parsing the standalone formatter already does
    for its "Phone :" output line — just exposed here without needing to
    generate the full formatted block."""
    if not raw_dump or not raw_dump.strip():
        return None
    try:
        from formatter.model.formatters import detect_formatter
    except Exception as e:  # pragma: no cover - import/setup issue
        logger.error(f"Formatter model import failed: {e}")
        return None

    keyword = _PORTAL_KEYWORD.get((portal or "").lower(), portal or "")
    raw = f"{keyword}\n{raw_dump}"
    fmt = detect_formatter(raw)
    if fmt is None:
        return None
    try:
        return fmt.phone_for_display(raw)
    except Exception as e:  # pragma: no cover - defensive, parsing is regex-only
        logger.warning(f"Phone extraction failed for {portal}: {e}")
        return None


def format_ticket_dump(raw_dump: Optional[str], portal: str, manual: Optional[dict] = None,
                       relocation: Optional[bool] = None, verify_with_znuny: bool = True,
                       ticket_type: Optional[str] = None, new_address: Optional[str] = None,
                       own_ticket_id: Optional[str] = None) -> dict:
    """Format a raw dump into a standardized block.

    Returns a dict: {ok, isp, text, missing, warnings, relocation_possible,
    relocation, error}. ``ok`` is False when there's no dump or the ISP couldn't be
    formatted.

    ``relocation``: None (default) auto-decides -- when ``ticket_type`` is
    "Relocation" (as reported by the ISP portal), NocBot is checked for an
    existing service on the account; found -> format as Relocation with the
    old-service fields auto-filled, not found -> format as New Service instead
    (the portal's own type label isn't always reliable). Pass True/False to
    force one or the other regardless of ticket_type (e.g. the formatter
    page's manual "Convert to Relocation" toggle).

    ``verify_with_znuny=False`` skips the live Znuny cross-check (address/account
    lookups) -- those are real network round trips per ticket, fine for a single
    formatter-page view but too slow when formatting many tickets at once (e.g.
    the external API's bulk export). The NocBot relocation lookup is unaffected
    by this flag (DB-only on NocBot's side, and only attempted for tickets
    actually typed "Relocation").

    With verify_with_znuny on, a Relocation's old-service fields NocBot
    doesn't have are filled from the customer's previous Znuny ticket
    (services/relocation_history.py). ``new_address`` (the ticket's address)
    and ``own_ticket_id`` (its portal ticket id) keep that from picking the
    ticket's own Znuny ticket or one at the new address. Such a find also
    counts as "has an old service", so a portal "Relocation" is formatted as one.
    """
    if not raw_dump or not raw_dump.strip():
        return {"ok": False, "isp": None, "text": "", "missing": [], "warnings": [],
                "relocation_possible": False, "relocation": False,
                "error": "No captured portal data for this ticket yet."}

    try:
        from formatter.model import TicketModel
    except Exception as e:  # pragma: no cover - import/setup issue
        logger.error(f"Formatter model import failed: {e}")
        return {"ok": False, "isp": None, "text": "", "missing": [], "warnings": [],
                "error": f"Formatter unavailable: {e}"}

    # Prefix the portal keyword so detect_formatter() reliably picks the right ISP.
    keyword = _PORTAL_KEYWORD.get((portal or "").lower(), portal or "")
    raw = f"{keyword}\n{raw_dump}"

    # Unlike the standalone formatter, this app does NOT run the atoll/street-
    # zone format rules or the Znuny "address exists as CustomerID" check --
    # removed on request: their warnings ("Atoll "K." is not valid", "Street/
    # zone ... is not recognized", "Address "-" not found in Znuny") were noise
    # on real portal data. Only the Znuny account check (possible relocation,
    # drives "Convert to Relocation") remains.
    znuny = _get_znuny() if verify_with_znuny else None
    nocbot = _get_nocbot()
    lookup = None
    if znuny is not None:
        from services.relocation_history import RelocationLookup
        lookup = RelocationLookup(nocbot, znuny, new_address=new_address or "",
                                  own_ticket_id=own_ticket_id or "")
    result = TicketModel().build(
        raw, manual or {},
        address_rules=None,
        znuny=znuny,
        verify_address=False,
        relocation=relocation,
        ticket_type=ticket_type,
        nocbot=lookup or nocbot,
    )
    if not result.detected:
        return {"ok": False, "isp": None, "text": result.text or "", "missing": [],
                "warnings": [], "relocation_possible": False, "relocation": False,
                "error": "Could not detect the ISP from the captured data."}

    text = result.text
    warnings = list(result.warnings)
    # Where the old service came from when it wasn't NocBot. Shown under the
    # ticket on the format page only: not part of the text, so neither Copy
    # nor Create in Znuny carries it into the Znuny ticket.
    footnote = ""
    if lookup is not None and lookup.filled_from and result.relocation:
        footnote = lookup.footnote()

    # Rich HTML (bold heading + clickable URLs), same as the standalone formatter,
    # so the Copy button can put rich text on the clipboard.
    try:
        from formatter.services.clipboard import text_to_html
        html = text_to_html(text)
    except Exception:
        html = ""

    return {
        "ok": True,
        "isp": result.isp,
        "text": text,
        "html": html,
        "missing": list(result.missing_labels()),
        "warnings": warnings,
        "footnote": footnote,
        "relocation_possible": result.relocation_possible,
        "relocation": result.relocation,
        "error": None,
    }
