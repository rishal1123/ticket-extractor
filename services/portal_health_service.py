"""Portal format health: does it look like an ISP portal's layout changed?

A portal that changes its HTML rarely makes extraction *fail* outright. The
selectors just stop matching, so the run still reports "success", but new
tickets come back with empty fields, values land in the wrong column, or the
list suddenly seems empty. Those are the symptoms checked here, per portal:

1. **Missing fields:** the newest tickets (first extracted in the last
   RECENT_DAYS days) are all missing a field this portal always provides.
2. **Unexpected shape:** the newest tickets' ticket_id or account doesn't look
   like this portal's (e.g. the Dhiraagu Order # / Service # swap).
3. **Suddenly empty:** the last ZERO_RUNS successful runs found no tickets,
   right after a run that found at least ZERO_AFTER_AT_LEAST.

Each needs the NEWEST new tickets (or ZERO_RUNS runs) to agree, so
one odd ticket doesn't raise it. The result is a caution, not proof: the
dashboard and admin portal cards show it with the reasons.
"""

from __future__ import annotations

import re
from datetime import timedelta

from database import Database, now_maldives

RECENT_DAYS = 14
# The newest NEWEST tickets must all agree. Two, not more: a quiet portal
# (Medianet has a few a day) would otherwise take a day to show it.
NEWEST = 2
MIN_TICKETS = NEWEST
ZERO_RUNS = 3
ZERO_AFTER_AT_LEAST = 5

FIELD_LABELS = {"account": "account", "customer_name": "customer name", "address": "address"}

# What each portal's extractor always fills, and what its ids look like
# (checked against the live data, Dec 2026). Patterns are deliberately loose:
# they're there to catch a field landing in the wrong column, not to validate.
PORTAL_RULES = {
    "dhiraagu": {
        "fields": ("account", "customer_name", "address"),
        "ticket_id": (r"\d{8,12}", "a numeric Order #"),
        "account": (r"[A-Za-z]{2,5}\d{4,10}", "a Service # like BB20052084"),
    },
    "ooredoo": {
        # Ooredoo's list often has no address, so it isn't expected.
        "fields": ("account", "customer_name"),
        "ticket_id": (r"\d{4,9}", "a numeric ticket #"),
        "account": (r"\d{5,10}", "a numeric account #"),
    },
    "rol": {
        "fields": ("account",),
        "ticket_id": (r"\d{1,9}", "a numeric internal id"),
        "account": (r"ROL\d+", "a display id like ROL250141"),
    },
    "medianet": {
        "fields": ("account", "customer_name", "address"),
        "ticket_id": (r"[A-Za-z]{1,3}\d{3,8}", "a ticket # like S42214"),
        "account": (r"\d{4,20}", "a numeric account #"),
    },
}


def _blank(v) -> bool:
    return not (v or "").strip()


def ticket_warnings(portal: str, tickets: list[dict]) -> list[str]:
    """Warnings from the portal's newest tickets (newest first). Pure."""
    rules = PORTAL_RULES.get(portal)
    if not rules or len(tickets) < MIN_TICKETS:
        return []
    n = len(tickets)
    out = []
    missing = [FIELD_LABELS[f] for f in rules["fields"] if all(_blank(t.get(f)) for t in tickets)]
    if missing:
        out.append(f"The last {n} new tickets have no {', '.join(missing)}.")
    for field, label in (("ticket_id", "ticket IDs"), ("account", "accounts")):
        pattern, expected = rules[field]
        values = [(t.get(field) or "").strip() for t in tickets]
        # A blank account is already reported above; only judge values that exist.
        if any(not v for v in values):
            continue
        if not any(re.fullmatch(pattern, v) for v in values):
            out.append(f"The last {n} new tickets' {label} ({', '.join(values)}) "
                       f"don't look like {expected}.")
    return out


def run_warnings(runs: list[dict]) -> list[str]:
    """Warning from the portal's extraction runs (newest first). Pure."""
    ok = [r for r in runs if r.get("status") == "success"]
    if len(ok) <= ZERO_RUNS:
        return []
    latest, earlier = ok[:ZERO_RUNS], ok[ZERO_RUNS:]
    if any((r.get("tickets_found") or 0) > 0 for r in latest):
        return []
    before = earlier[0].get("tickets_found") or 0
    if before < ZERO_AFTER_AT_LEAST:
        return []
    return [f"The last {ZERO_RUNS} runs found no tickets, right after a run that found {before}."]


def format_warnings(db: Database = None) -> dict:
    """{portal: [reasons]} for every portal; an empty list means it looks fine."""
    db = db or Database()
    since = str(now_maldives() - timedelta(days=RECENT_DAYS))
    out = {}
    for portal in PORTAL_RULES:
        warnings = ticket_warnings(portal, db.get_newest_extracted_tickets(portal, since, NEWEST))
        warnings += run_warnings(db.get_portal_extraction_logs(portal, 20))
        out[portal] = warnings
    return out
