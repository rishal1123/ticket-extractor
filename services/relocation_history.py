"""A relocation ticket's "old service" from the customer's earlier Znuny tickets.

The formatter fills a Relocation's Old Address / Old SVLAN | CVLAN /
HDC ONT FSAN (Old) from NocBot (the account's currently provisioned service).
When NocBot has nothing, or only part of it, the customer's previous Znuny
ticket usually does: the account is the Znuny customer user, and its last
New Service ticket's first article lists the service it was set up with:

    Address: MACL-A-02-04              (or "New Address:" on a Relocation)
    SVLAN | CVLAN: 1123 | 0            (or "New SVLAN / CVLAN: 1119 / 0")
    HDC ONT FSAN: D020B4               (or "HDC ONT FSAN (New): ...")

The ticket's own CustomerID is the address code too, used when the body has
no address line.

RelocationLookup stands in for the NocBot service the formatter takes
(same lookup_relocation_data(account) method): NocBot first, then blanks
filled from Znuny. Only reads Znuny.
"""

from __future__ import annotations

import re
from typing import Optional

from utils.logger import get_logger

logger = get_logger("relocation_history")

SERVICE_TYPES = ("New Service", "Relocation")
MAX_TICKETS = 15          # newest tickets of the customer to read
FIELDS = ("old_address", "old_svlan", "old_cvlan", "old_fsan")

# "Label: value" lines; for a Relocation the "New ..." side is the service
# the customer had after it, so it's what a later relocation moves from.
# [^\S\n]* is "spaces but not a line break", including the non-breaking space
# Znuny's editor leaves after a colon ("HDC ONT FSAN:&nbsp;D020B4").
_ADDRESS = re.compile(r"^[^\S\n]*(?:New\s+)?Address[^\S\n]*:[^\S\n]*(\S.*?)\s*$", re.I | re.M)
_VLAN = re.compile(r"^[^\S\n]*(?:New\s+)?S\s?VLAN\s*[|/]\s*C\s?VLAN[^\S\n]*:[^\S\n]*(\S.*?)\s*$", re.I | re.M)
_FSAN = re.compile(r"^[^\S\n]*HDC\s+ONT\s+FSAN(?:\s*\(New\))?[^\S\n]*:[^\S\n]*(\S.*?)\s*$", re.I | re.M)


def _norm(code: str) -> str:
    return re.sub(r"\s+", "", code or "").upper()


def same_place(a: str, b: str) -> bool:
    return bool(_norm(a)) and _norm(a) == _norm(b)


def _clean(value: str) -> str:
    value = (value or "").replace("\xa0", " ").strip()
    if not value or value == "-" or value.startswith("<enter") or value.upper() in ("TBD", "N/A", "NA"):
        return ""
    return value


def parse_service_fields(body: str) -> dict:
    """{old_address, old_svlan, old_cvlan, old_fsan} from a New Service or
    Relocation ticket's first article (plain text). Pure; missing = ""."""
    body = body or ""
    out = dict.fromkeys(FIELDS, "")
    m = _ADDRESS.search(body)
    if m:
        out["old_address"] = _clean(m.group(1))
    m = _VLAN.search(body)
    if m:
        # A New Service ticket is often written before the VLANs are assigned:
        # "1123 | 0" -- the 0 is a placeholder, not a real CVLAN.
        # Only a complete pair: half a VLAN would read as a real value.
        parts = ["" if _clean(p) == "0" else _clean(p) for p in re.split(r"[|/]", m.group(1))]
        if len(parts) == 2 and all(re.fullmatch(r"\d{1,4}", p) for p in parts):
            out["old_svlan"], out["old_cvlan"] = parts
    m = _FSAN.search(body)
    if m and re.fullmatch(r"[A-Za-z0-9]{4,16}", _clean(m.group(1))):   # not "ONT Photo"
        out["old_fsan"] = _clean(m.group(1))
    return out


def _mentions(title: str, ticket_id: str) -> bool:
    return bool(ticket_id) and re.search(rf"(?<![\w]){re.escape(ticket_id)}(?![\w])", title or "") is not None


def previous_service(client, account: str, new_address: str = "", own_ticket_id: str = "") -> Optional[dict]:
    """The service the customer had before this ticket, from their newest
    earlier New Service / Relocation ticket in Znuny that is somewhere else
    than new_address. None when there's none or Znuny can't be read."""
    account = (account or "").strip()
    if not account:
        return None
    try:
        ids = client.ticket_search_strict(CustomerUserLogin=account)
        ids = sorted((str(i) for i in ids), key=lambda i: int(i) if i.isdigit() else 0, reverse=True)[:MAX_TICKETS]
        tickets = client._ticket_get(ids, with_articles=True) if ids else []
    except Exception as e:
        logger.warning(f"Znuny history lookup failed for account '{account}': {e}")
        return None

    for t in sorted(tickets, key=lambda t: t.get("Created") or "", reverse=True):
        if (t.get("Type") or "") not in SERVICE_TYPES:
            continue
        if _mentions(t.get("Title"), own_ticket_id):
            continue                      # this ticket's own Znuny ticket
        articles = sorted(t.get("Article") or [], key=lambda a: int(a.get("ArticleNumber") or 0))
        fields = parse_service_fields(articles[0].get("Body") if articles else "")
        if not fields["old_address"]:
            fields["old_address"] = _clean(t.get("CustomerID") or "")
        if not fields["old_address"] or same_place(fields["old_address"], new_address):
            continue                      # nothing to move from, or already at the new place
        fields["source"] = t.get("TicketNumber") or ""
        fields["source_created"] = t.get("Created") or ""      # UTC, as the API gives it
        return fields
    return None


class RelocationLookup:
    """NocBot's old service for an account, with any blank field filled from
    the customer's previous Znuny ticket. Drop-in for the formatter's
    ``nocbot`` argument. After a lookup, ``filled_from`` is the Znuny ticket
    number used (or "") and ``filled`` the fields it supplied."""

    def __init__(self, nocbot=None, znuny=None, new_address: str = "", own_ticket_id: str = ""):
        self.nocbot = nocbot
        self.znuny = znuny
        self.new_address = new_address or ""
        self.own_ticket_id = own_ticket_id or ""
        self._reset("")

    def _reset(self, account: str) -> None:
        self.account = (account or "").strip()
        self.filled_from = ""
        self.filled_created = ""
        self.filled: list = []
        # What NocBot said: "found", "partial", "none", "moved" (only at the
        # new address) or "unavailable" (not configured / failed).
        self.nocbot_state = "unavailable"

    def lookup_relocation_data(self, account: str) -> Optional[dict]:
        self._reset(account)
        found = None
        if self.nocbot is not None:
            try:
                found = self.nocbot.lookup_relocation_data(account)
                self.nocbot_state = "found" if found else "none"
            except Exception as e:
                logger.warning(f"NocBot relocation lookup failed for '{account}': {e}")
        if found and same_place(found.get("old_address"), self.new_address):
            # NocBot shows the service as it is *after* the move (already
            # configured at the new address): that's not what it moves from.
            found = None
            self.nocbot_state = "moved"
        if found and all((found.get(f) or "").strip() for f in FIELDS):
            return found
        if self.znuny is None:
            return found

        history = previous_service(self.znuny, account, self.new_address, self.own_ticket_id)
        if not history:
            return found
        if found and found.get("old_address") and not same_place(found["old_address"], history["old_address"]):
            return found                  # a different place: don't mix two services
        merged = dict(found or dict.fromkeys(FIELDS, ""))
        for f in FIELDS:
            if not (merged.get(f) or "").strip() and history.get(f):
                merged[f] = history[f]
                self.filled.append(f)
        if self.filled:
            self.filled_from = history.get("source", "")
            self.filled_created = history.get("source_created", "")
            if found:
                self.nocbot_state = "partial"
        return merged

    def footnote(self) -> str:
        """The line added to the end of the ticket when anything came from
        Znuny history, saying why and from which ticket; "" otherwise."""
        if not self.filled_from:
            return ""
        source = f"the previous ticket #{self.filled_from}"
        when = _mvt_date(self.filled_created)
        if when:
            source += f" dated {when}"
        acct = f"account {self.account}" if self.account else "this account"
        if self.nocbot_state == "partial":
            names = _join([FIELD_LABELS[f] for f in self.filled])
            verb = "was" if len(self.filled) == 1 else "were"
            return (f"Note: The {names} for {acct} {verb} not found in NocBot "
                    f"and {verb} taken from {source}.")
        why = {
            "none": f"{acct[0].upper()}{acct[1:]} was not found in NocBot.",
            "moved": f"NocBot only has {acct} at the new address.",
            "unavailable": f"NocBot could not be checked for {acct}.",
        }.get(self.nocbot_state, f"{acct[0].upper()}{acct[1:]} was not found in NocBot.")
        return f"Note: {why} The old service details were taken from {source}."


FIELD_LABELS = {"old_address": "old address", "old_svlan": "old SVLAN", "old_cvlan": "old CVLAN",
                "old_fsan": "old FSAN"}


def _join(names: list) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _mvt_date(utc: str) -> str:
    """Znuny's UTC "2026-02-02 04:39:00" as the Maldives date "02 Feb 2026"."""
    try:
        from znuny_client import _parse_dt
        dt = _parse_dt(utc)
    except Exception:
        dt = None
    return dt.strftime("%d %b %Y") if dt else ""
