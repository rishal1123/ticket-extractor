"""
API Controller - Handles JSON API routes.

This module provides RESTful API endpoints for:
- Dashboard statistics
- Ticket management
- Staff performance metrics
- Znuny integration
"""

from fastapi import APIRouter, HTTPException, Query, Request, Depends, UploadFile, File, Header, Body
from fastapi.responses import JSONResponse, StreamingResponse
from typing import Optional, List, Dict, Any
from datetime import datetime

from database import Database, now_maldives
from services import StatsService, ZnunyService, ConfigService, NocBotService
from utils.ticket_formatter import format_ticket_dump, manual_from_ticket, extract_phone
from config import Config, APP_VERSION
from utils.logger import get_logger
from .dependencies import get_db, handle_errors, get_date_filter, DateFilterParams, verify_external_api_key
import threading

# Portal -> destination Znuny queue, informational only (used for the
# external export's "suggested_queue" field -- matches the queues already
# seen in synced Znuny data).
PORTAL_QUEUE = {
    "dhiraagu": "*Dhiraagu",
    "ooredoo": "*Ooredoo",
    "medianet": "*Medianet",
    "rol": "*ROL",
}

# API Router with OpenAPI tags
router = APIRouter(
    prefix="/api",
    tags=["API"],
    responses={
        500: {"description": "Internal server error"},
    }
)
logger = get_logger("api_controller")


def get_stats_service():
    """Get stats service instance."""
    return StatsService()


def get_znuny_service():
    """Get znuny service instance."""
    return ZnunyService()


def get_config_service():
    """Get config service instance."""
    return ConfigService()


# Health endpoint
@router.get(
    "/health",
    tags=["Health"],
    summary="Health Check",
    description="Check system health including database, scheduler, and storage status.",
    response_description="Health status with component checks",
    responses={
        200: {
            "description": "Health check successful",
            "content": {
                "application/json": {
                    "example": {
                        "status": "healthy",
                        "timestamp": "2026-02-07T12:00:00",
                        "version": "1.0.0",
                        "checks": {
                            "database": {"status": "healthy", "tickets_count": 10},
                            "scheduler": {"status": "healthy", "running": True},
                            "storage": {"status": "healthy", "database_size_mb": 0.5}
                        }
                    }
                }
            }
        }
    }
)
async def health_check():
    """
    Health check endpoint for monitoring.
    Returns system status, database connectivity, and service health.
    """
    import os

    health = {
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "version": APP_VERSION,
        "checks": {}
    }

    # Check database
    try:
        db = get_db()
        stats = db.get_stats()
        health["checks"]["database"] = {
            "status": "healthy",
            "tickets_count": stats.get("total", 0)
        }
    except Exception as e:
        health["checks"]["database"] = {
            "status": "unhealthy",
            "error": str(e)
        }
        health["status"] = "degraded"

    # Check scheduler
    try:
        from services import SchedulerService
        scheduler = SchedulerService()
        scheduler_status = scheduler.get_status()
        health["checks"]["scheduler"] = {
            "status": "healthy" if scheduler_status.get("running") else "stopped",
            "running": scheduler_status.get("running", False),
            "jobs_count": scheduler_status.get("jobs_count", 0)
        }
    except Exception as e:
        health["checks"]["scheduler"] = {
            "status": "unknown",
            "error": str(e)
        }

    # Check disk space (for database)
    try:
        db_path = Config.DATABASE_PATH
        if os.path.exists(db_path):
            db_size = os.path.getsize(db_path)
            health["checks"]["storage"] = {
                "status": "healthy",
                "database_size_mb": round(db_size / (1024 * 1024), 2)
            }
    except Exception as e:
        health["checks"]["storage"] = {
            "status": "unknown",
            "error": str(e)
        }

    return JSONResponse(content=health)


# External integration endpoints
@router.get(
    "/external/open-tickets",
    tags=["External Integration"],
    summary="Open Tickets Export",
    description=(
        "Returns ISP portal tickets currently open in Znuny (linked, not closed/resolved), "
        "for consumption by another application. Requires an X-API-Key header matching the "
        "key configured via POST /api/settings/external-api-key."
    ),
    responses={
        401: {"description": "Missing or invalid API key"},
        503: {"description": "External API key not configured"},
    }
)
@handle_errors("get open tickets export")
async def get_external_open_tickets(
    db: Database = Depends(get_db),
    _auth: None = Depends(verify_external_api_key),
):
    tickets = db.get_open_tickets_export()
    return JSONResponse(content={
        "success": True,
        "generated_at": now_maldives().isoformat(),
        "count": len(tickets),
        "tickets": tickets
    })


@router.get(
    "/external/isp-tickets",
    tags=["External Integration"],
    summary="Active ISP Tickets Export",
    description=(
        "Returns currently-open ISP portal tickets (not yet completed on the "
        "portal) with their Znuny linkage status, portal URL, and enough detail -- "
        "a pre-formatted title/body, suggested queue, phone number -- for another "
        "application to auto-create the matching Znuny ticket for the ones where "
        "in_znuny is false. By default returns all active tickets (linked and "
        "not-linked); pass ?in_znuny=false to get only the ones still needing a "
        "Znuny ticket, or ?in_znuny=true for only the already-linked ones. "
        "Requires an X-API-Key header matching the key configured via "
        "POST /api/settings/external-api-key."
    ),
    responses={
        401: {"description": "Missing or invalid API key"},
        503: {"description": "External API key not configured"},
    }
)
@handle_errors("get active ISP tickets export")
async def get_external_isp_tickets(
    in_znuny: Optional[bool] = Query(
        default=None,
        description="Filter by Znuny link status: false=only not yet linked "
                     "(need a Znuny ticket created), true=only already linked, "
                     "omit=all active tickets."
    ),
    db: Database = Depends(get_db),
    _auth: None = Depends(verify_external_api_key),
):
    from types import SimpleNamespace

    rows = db.get_active_isp_tickets_export(in_znuny=in_znuny)
    tickets = []
    for row in rows:
        portal = row.get("portal")
        raw_dump = row.get("raw_dump")

        # format_ticket_dump()/manual_from_ticket() take a ticket-like object
        # (attribute access), not a dict -- a lightweight stand-in avoids a
        # second DB round trip per row just to get a real Ticket instance.
        stub = SimpleNamespace(portal=portal, ticket_id=row.get("ticket_id"),
                                portal_url=row.get("portal_url"))
        formatted = format_ticket_dump(
            raw_dump, portal, manual_from_ticket(stub), verify_with_znuny=False,
            ticket_type=row.get("ticket_type")
        )
        title, _, body = (formatted.get("text") or "").partition("\n\n")

        tickets.append({
            "id": row.get("id"),
            "portal": portal,
            "ticket_id": row.get("ticket_id"),
            "portal_url": row.get("portal_url"),
            "address": row.get("address"),
            "znuny_address": row.get("znuny_address"),
            "account": row.get("account"),
            "customer_name": row.get("customer_name"),
            "ticket_type": row.get("ticket_type"),
            "service_type": row.get("service_type"),
            "status": row.get("status"),
            "phone": extract_phone(raw_dump, portal),
            "portal_created_at": row.get("portal_created_at"),
            "created_at": row.get("created_at"),
            "updated_at": row.get("updated_at"),
            "in_znuny": bool(row.get("in_znuny")),
            "znuny_ticket_id": row.get("znuny_ticket_id"),
            "znuny_created_at": row.get("znuny_created_at"),
            "znuny_created_by": row.get("znuny_created_by"),
            "znuny_url": row.get("znuny_url"),
            "znuny_state": row.get("znuny_state"),
            "znuny_queue": row.get("znuny_queue"),
            "znuny_owner": row.get("znuny_owner"),
            "suggested_queue": PORTAL_QUEUE.get((portal or "").lower()),
            "formatted_title": title.strip() if formatted.get("ok") else None,
            "formatted_body": body.strip() if formatted.get("ok") else None,
            "formatter_ok": formatted.get("ok", False),
            "formatter_missing": formatted.get("missing") or [],
            "formatter_error": formatted.get("error"),
        })

    return JSONResponse(content={
        "success": True,
        "generated_at": now_maldives().isoformat(),
        "count": len(tickets),
        "tickets": tickets
    })


# Stats endpoints
@router.get(
    "/stats",
    tags=["Statistics"],
    summary="Dashboard Statistics",
    description="Get comprehensive dashboard statistics including ticket counts, portal breakdown, and extraction status.",
    responses={
        200: {
            "description": "Dashboard statistics",
            "content": {
                "application/json": {
                    "example": {
                        "total": 25,
                        "completed": 10,
                        "by_portal": {"dhiraagu": 5, "ooredoo": 10, "rol": 5, "medianet": 5},
                        "not_in_znuny": 3,
                        "today_extracted": {"dhiraagu": 2, "ooredoo": 3}
                    }
                }
            }
        }
    }
)
@handle_errors("get stats")
async def get_stats():
    """Get dashboard statistics including ticket counts, portal breakdown, and sync status."""
    service = get_stats_service()
    stats = service.get_dashboard_stats()
    return JSONResponse(content=stats)


@router.get(
    "/portal-format-health",
    tags=["Statistics"],
    summary="Portal format health",
    description="Per portal, reasons it looks like the portal's layout changed (empty list = looks fine).",
)
@handle_errors("get portal format health")
async def get_portal_format_health():
    return JSONResponse(content=get_stats_service().get_format_warnings())


# Tickets endpoints
@router.get(
    "/tickets",
    tags=["Tickets"],
    summary="List Tickets",
    description="Retrieve tickets with optional filtering by portal, status, type, and more.",
    responses={
        200: {
            "description": "List of tickets with pagination",
            "content": {
                "application/json": {
                    "example": {
                        "total": 100,
                        "tickets": [
                            {
                                "id": 1,
                                "portal": "dhiraagu",
                                "ticket_id": "0125858440",
                                "customer_name": "Test Customer",
                                "status": "Open"
                            }
                        ]
                    }
                }
            }
        }
    }
)
@handle_errors("get tickets")
async def get_tickets(
    portal: Optional[str] = Query(None, description="Filter by portal (dhiraagu, ooredoo, rol, medianet)"),
    status: Optional[str] = None,
    ticket_type: Optional[str] = None,
    search: Optional[str] = None,
    in_znuny: Optional[bool] = None,
    ont_exists: Optional[bool] = None,
    include_completed: bool = False,
    completed_only: bool = False,
    staff: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    limit: int = Query(default=50, le=1000),
    offset: int = 0,
    sort: Optional[str] = Query(
        None,
        description=(
            "Sort order (whitelisted). 'not_in_znuny' (default on the dashboard) or "
            "'created_desc'/'created_asc' (extraction time), or '<column>_asc'/'<column>_desc' "
            "for column in: portal, ticket_id, customer, address, type, status, znuny, "
            "time_to_create, created_by. Defaults to 'created_desc'."
        )
    ),
    db: Database = Depends(get_db)
):
    """Get tickets with optional filters (SQL-level filtering)."""
    # Use database-level filtering for efficiency
    tickets, total = db.get_tickets_filtered(
        portal=portal,
        status=status,
        ticket_type=ticket_type,
        in_znuny=in_znuny,
        ont_exists=ont_exists,
        staff=staff,
        search=search,
        include_completed=include_completed or completed_only,
        completed_only=completed_only,
        date_from=date_from,
        date_to=date_to,
        limit=limit,
        offset=offset,
        sort=sort
    )

    # Enrich each ticket with the linked Znuny ticket's state (open/closed) + queue
    dicts = [_ticket_to_dict(t) for t in tickets]
    states = db.get_znuny_states_for([t.znuny_ticket_id for t in tickets if t.znuny_ticket_id])
    for d in dicts:
        zid = d.get("znuny_ticket_id")
        info = states.get(zid) if zid else None
        if info:
            d["znuny_state"] = info.get("state")
            d["znuny_queue"] = info.get("queue")

    return JSONResponse(content={
        "total": total,
        "tickets": dicts
    })


@router.get(
    "/tickets/znuny-open-isp-closed",
    tags=["Tickets"],
    summary="ISP-Linked Tickets Open in Znuny but Closed on Portal",
    description=(
        "ISP-linked tickets that disappeared from the ISP portal (completed) while "
        "their linked Znuny ticket is still open — the mirror of the 'closed in Znuny "
        "but still open on the portal' mismatch highlighted on the tickets table."
    ),
)
@handle_errors("get znuny-open-isp-closed tickets")
async def get_znuny_open_isp_closed(
    limit: int = Query(default=200, le=1000),
    db: Database = Depends(get_db)
):
    tickets = db.get_znuny_open_isp_closed(limit=limit)
    # Normalize stored "YYYY-MM-DD HH:MM:SS+TZ" strings to isoformat's "T" separator,
    # matching every other endpoint's date strings so the shared JS date parsing works.
    for t in tickets:
        for key in ("created_at", "completed_at", "znuny_created_at"):
            if t.get(key):
                t[key] = datetime.fromisoformat(t[key]).isoformat()
    return JSONResponse(content={"total": len(tickets), "tickets": tickets})


@router.get(
    "/tickets/znuny-closed-isp-open",
    tags=["Tickets"],
    summary="ISP-Linked Tickets Closed in Znuny but Open on Portal",
    description=(
        "ISP-linked tickets whose Znuny ticket was closed while the ticket is still "
        "active on the ISP portal — the same mismatch highlighted on the tickets "
        "table, aggregated here across all active tickets."
    ),
)
@handle_errors("get znuny-closed-isp-open tickets")
async def get_znuny_closed_isp_open(
    limit: int = Query(default=200, le=1000),
    db: Database = Depends(get_db)
):
    tickets = db.get_znuny_closed_isp_open(limit=limit)
    for t in tickets:
        for key in ("created_at", "updated_at", "znuny_created_at"):
            if t.get(key):
                t[key] = datetime.fromisoformat(t[key]).isoformat()
    return JSONResponse(content={"total": len(tickets), "tickets": tickets})


@router.get("/tickets/{ticket_id}")
@handle_errors("get ticket")
async def get_ticket(ticket_id: int, db: Database = Depends(get_db)):
    """Get a single ticket by ID, enriched with znuny_tickets metadata."""
    ticket = db.get_ticket_by_id(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    result = _ticket_to_dict(ticket)
    # Enrich with znuny_tickets metadata (queue, state, owner)
    if ticket.znuny_ticket_id:
        zt = db.get_znuny_ticket_metadata(ticket.znuny_ticket_id)
        if zt:
            result["znuny_state"] = zt.get("state")
            result["znuny_queue"] = zt.get("queue")
            result["znuny_owner"] = zt.get("owner")
            result["znuny_priority"] = zt.get("priority")
    # Customer phone number, parsed from the captured portal detail-page dump
    from utils.ticket_formatter import extract_phone
    result["phone"] = extract_phone(ticket.raw_dump, ticket.portal)
    result.update(db.get_ont_status(ticket_id))
    return JSONResponse(content=result)


@router.post("/tickets/{ticket_id}/check-znuny")
@handle_errors("check Znuny")
async def check_ticket_znuny(ticket_id: int, db: Database = Depends(get_db)):
    """Check if a ticket exists in Znuny, and (on demand, not waiting for the
    next scheduled batch) whether its ONT exists in SMX via NocBot -- so
    clicking "Check Znuny" for one ticket refreshes everything known about
    it in a single action."""
    service = get_znuny_service()
    result = service.check_ticket_in_znuny(ticket_id)

    # Re-fetch after the Znuny check: it may have just set in_znuny, which
    # controls whether the ONT check's Znuny-address fallback applies.
    ticket = db.get_ticket_by_id(ticket_id)
    if ticket:
        result["ont_exists"] = NocBotService(db).check_ticket(ticket)

    return JSONResponse(content=result)


@router.post("/tickets/{ticket_id}/check-ont")
@handle_errors("check ONT in SMX")
async def check_ticket_ont(ticket_id: int, db: Database = Depends(get_db)):
    """Check right now whether this ticket's ONT exists in SMX (via NocBot),
    on its own -- the same check the scheduler batches and "Check Znuny"
    bundles. Saves the result like they do."""
    from starlette.concurrency import run_in_threadpool

    ticket = db.get_ticket_by_id(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")
    service = NocBotService(db)
    if not service.enabled:
        return JSONResponse(content={"success": False, "ont_exists": None,
                                     "message": "NocBot isn't configured (Admin → Config → NocBot API)."})
    if not (ticket.address or "").strip():
        return JSONResponse(content={"success": False, "ont_exists": None,
                                     "message": "This ticket has no address to look up."})
    exists = await run_in_threadpool(service.check_ticket, ticket)
    status = db.get_ont_status(ticket_id)
    message = ("ONT confirmed in SMX." if exists is True
               else "ONT not found in SMX." if exists is False
               else "Check inconclusive: NocBot couldn't be reached or didn't accept the address.")
    return JSONResponse(content={"success": exists is not None, "address": ticket.address,
                                 "message": message, **status, "ont_exists": exists})


@router.post("/tickets/{ticket_id}/sync-znuny")
@handle_errors("sync Znuny")
async def sync_ticket_znuny(ticket_id: int):
    """Sync Znuny details for a ticket."""
    service = get_znuny_service()
    result = service.sync_ticket_details(ticket_id)
    return JSONResponse(content=result)


@router.post("/tickets/{ticket_id}/create-in-znuny")
@handle_errors("create Znuny ticket")
async def create_ticket_in_znuny(
    ticket_id: int,
    request: Request,
    relocation: Optional[bool] = Query(
        default=None,
        description="Same as the format page's ?relocation=: omit to auto-decide, "
                    "true/false to force the Relocation/New Service template."),
    customer_id: Optional[str] = Body(
        default=None, embed=True, max_length=150,
        description="CustomerID for the customer user, used only if Znuny has none for the "
                    "account yet. Omit to use the ticket's address."),
    address: Optional[str] = Body(
        default=None, embed=True, max_length=150,
        description="The format page's ?address=: use this address instead of the extracted one."),
    x_admin_password: str = Header(default=""),
    db: Database = Depends(get_db),
):
    """Create the Znuny ticket for an ISP ticket from its formatted block
    (admin only: a signed-in admin's session cookie, or the admin password in
    X-Admin-Password). Every creation rule is re-applied server-side -- see
    services/znuny_create_service.py."""
    from starlette.concurrency import run_in_threadpool
    from services import admin_session
    from services.znuny_create_service import ZnunyCreateService, CreateBlocked

    signed_in = admin_session.is_valid(request.cookies.get(admin_session.COOKIE_NAME))
    if not signed_in and x_admin_password != db.get_setting("admin_password", "admin123"):
        raise HTTPException(status_code=403, detail="Invalid admin password")
    try:
        created = await run_in_threadpool(ZnunyCreateService(db).create, ticket_id, relocation,
                                          customer_id, address)
    except CreateBlocked as e:
        return JSONResponse(status_code=409, content={"success": False, "message": str(e)})
    return JSONResponse(content={"success": True, **created})


@router.get("/tickets/{ticket_id}/znuny-articles")
@handle_errors("get Znuny articles")
async def get_ticket_znuny_articles(ticket_id: int, db: Database = Depends(get_db)):
    """Get Znuny articles for a ticket."""
    ticket = db.get_ticket_by_id(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    articles = db.get_znuny_articles(ticket_id=ticket_id)
    if not articles and ticket.znuny_ticket_id:
        articles = db.get_znuny_articles(znuny_ticket_id=ticket.znuny_ticket_id)
    service = get_stats_service()
    time_info = service.calculate_time_to_create(ticket.created_at, ticket.znuny_created_at)

    return JSONResponse(content={
        "znuny_ticket_id": ticket.znuny_ticket_id,
        "znuny_created_at": ticket.znuny_created_at.isoformat() if ticket.znuny_created_at else None,
        "znuny_created_by": ticket.znuny_created_by,
        "portal_created_at": ticket.portal_created_at.isoformat() if ticket.portal_created_at else None,
        **time_info,
        "articles": articles
    })


@router.get("/articles")
@handle_errors("get articles")
async def get_articles(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    staff: Optional[str] = None,
    limit: int = Query(default=50, le=500),
    offset: int = 0,
    db: Database = Depends(get_db)
):
    """Get articles with optional date and staff filters."""
    result = db.get_articles_filtered(
        date_from=date_from, date_to=date_to,
        staff=staff, limit=limit, offset=offset
    )
    return JSONResponse(content=result)


@router.get("/reopened-tickets")
@handle_errors("get reopened tickets")
async def get_reopened_tickets(
    portal: Optional[str] = None,
    days: Optional[int] = None,
    limit: int = Query(default=100, le=500),
    offset: int = 0,
    db: Database = Depends(get_db)
):
    """List reopen events: ISP tickets that were completed and then reappeared on
    the portal. Each reopen resets the ticket's extraction time (created_at)."""
    result = db.get_reopened_tickets(portal=portal, days=days, limit=limit, offset=offset)
    return JSONResponse(content=result)


@router.get("/tickets/{ticket_id}/site-visits")
@handle_errors("get site visits")
async def get_ticket_site_visits(ticket_id: int, db: Database = Depends(get_db)):
    """Get site visits for a ticket."""
    ticket = db.get_ticket_by_id(ticket_id)
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    visits = db.get_site_visits_for_ticket(ticket_id)
    return JSONResponse(content={"visits": visits})


@router.post("/tickets/check-all-znuny")
@handle_errors("check all Znuny status")
async def check_all_znuny_status():
    """Check Znuny status for all tickets not yet marked as in Znuny."""
    service = get_znuny_service()
    result = service.check_all_tickets_in_znuny()
    return JSONResponse(content=result)


# Znuny sync endpoints
@router.get("/znuny-sync-status")
@handle_errors("get Znuny sync status")
async def get_znuny_sync_status():
    """Get Znuny sync status."""
    service = get_znuny_service()
    return JSONResponse(content=service.get_sync_status())


@router.post("/sync-znuny-details")
@handle_errors("sync Znuny details")
async def sync_all_znuny_details():
    """Sync Znuny details for all tickets needing sync."""
    service = get_znuny_service()
    result = service.sync_all_znuny_details()
    return JSONResponse(content=result)


# Staff endpoints
@router.get("/staff-stats")
@handle_errors("get staff stats")
async def get_staff_stats(date_filter: DateFilterParams = Depends(get_date_filter)):
    """Get basic staff statistics."""
    service = get_stats_service()
    stats = service.get_staff_stats(date_from=date_filter.date_from, date_to=date_filter.date_to)
    return JSONResponse(content={"stats": stats})


@router.get("/staff-stats-detailed")
@handle_errors("get detailed staff stats")
async def get_staff_stats_detailed(
    date_filter: DateFilterParams = Depends(get_date_filter),
    exclude_negative: bool = True
):
    """Get detailed staff statistics with on-time metrics.

    Args:
        date_from: Optional start date filter (YYYY-MM-DD)
        date_to: Optional end date filter (YYYY-MM-DD)
        exclude_negative: If True (default), exclude tickets with negative time differences
                          (historical tickets where Znuny existed before extractor)
    """
    service = get_stats_service()
    stats = service.get_staff_stats_detailed(
        date_from=date_filter.date_from, date_to=date_filter.date_to, exclude_negative=exclude_negative
    )
    return JSONResponse(content={"stats": stats})


@router.get("/staff-summary")
@handle_errors("get staff summary")
async def get_staff_summary(date_filter: DateFilterParams = Depends(get_date_filter)):
    """Clean per-staff summary: tickets created, articles created, site visits
    assigned. Filterable by date range (date_from/date_to)."""
    service = get_stats_service()
    stats = service.get_staff_summary(
        date_from=date_filter.date_from, date_to=date_filter.date_to
    )
    return JSONResponse(content={"stats": stats})


@router.get("/staff/{name}/summary")
@handle_errors("get staff summary one")
async def get_staff_summary_one(
    name: str,
    date_filter: DateFilterParams = Depends(get_date_filter),
    db: Database = Depends(get_db),
):
    """Unified per-staff totals (tickets/articles/site visits) for one staff member,
    from the same hybrid (snapshots + live today) source as the staff page."""
    summary = db.get_staff_summary_snapshot(date_filter.date_from, date_filter.date_to)
    found = next((s for s in summary["staff"] if s["name"] == name), None)
    return JSONResponse(content=found or {
        "name": name, "tickets_created": 0, "articles_created": 0,
        "site_visits_total": 0, "site_visits_completed": 0,
    })


@router.get("/staff/{name}/daily")
@handle_errors("get staff daily breakdown")
async def get_staff_daily(
    name: str,
    date_filter: DateFilterParams = Depends(get_date_filter),
    db: Database = Depends(get_db),
):
    """Per-day Tickets/Articles/Site-visits breakdown for one staff member."""
    rows = db.get_staff_daily_breakdown(name, date_filter.date_from, date_filter.date_to)
    return JSONResponse(content={"days": rows})


@router.get("/staff/{name}/tickets")
@handle_errors("get staff tickets")
async def get_staff_tickets(
    name: str,
    date_filter: DateFilterParams = Depends(get_date_filter),
    limit: int = Query(default=50, le=500),
    offset: int = 0
):
    """Get tickets created by a specific staff member."""
    service = get_stats_service()
    result = service.get_staff_tickets(
        name, date_from=date_filter.date_from, date_to=date_filter.date_to,
        limit=limit, offset=offset
    )
    return JSONResponse(content={
        "total": result["total"],
        "tickets": [_ticket_to_dict(t) for t in result["tickets"]]
    })


@router.get("/staff/{name}/performance")
@handle_errors("get staff performance")
async def get_staff_performance(name: str, days: int = 14):
    """Get daily performance trend for a staff member."""
    service = get_stats_service()
    data = service.get_staff_performance(name, days=days)
    return JSONResponse(content={"performance": data})


@router.get("/staff-names")
@handle_errors("get staff names")
async def get_staff_names():
    """Get list of all staff names."""
    service = get_stats_service()
    names = service.get_staff_names()
    return JSONResponse(content={"staff": names})


@router.get("/staff/{name}/znuny-tickets")
@handle_errors("get staff znuny tickets")
async def get_staff_znuny_tickets(
    name: str,
    date_filter: DateFilterParams = Depends(get_date_filter),
    limit: int = Query(default=50, le=500),
    offset: int = 0,
    db: Database = Depends(get_db)
):
    """Get Znuny-only tickets created by a specific staff member."""
    result = db.get_staff_znuny_tickets(
        name, date_from=date_filter.date_from, date_to=date_filter.date_to,
        limit=limit, offset=offset
    )
    return JSONResponse(content=result)


@router.get("/staff/{name}/articles")
@handle_errors("get staff articles")
async def get_staff_articles(
    name: str,
    date_filter: DateFilterParams = Depends(get_date_filter),
    limit: int = Query(default=50, le=500),
    offset: int = 0,
    db: Database = Depends(get_db)
):
    """Get articles created by a specific staff member."""
    result = db.get_staff_articles(
        name, date_from=date_filter.date_from, date_to=date_filter.date_to,
        limit=limit, offset=offset
    )
    return JSONResponse(content=result)


@router.get("/staff-delays")
@handle_errors("get staff delays")
async def get_staff_delays(
    min_delay: int = Query(5, ge=1),
    date_filter: DateFilterParams = Depends(get_date_filter),
    db: Database = Depends(get_db)
):
    """Get delayed tickets grouped by staff."""
    delays = db.get_delayed_tickets_by_staff(min_delay, date_filter.date_from, date_filter.date_to)
    return JSONResponse(content={"delays": delays})


@router.get("/portals")
async def get_portals():
    """Get list of available portals."""
    portals = [
        {"name": "dhiraagu", "label": "Dhiraagu"},
        {"name": "ooredoo", "label": "Ooredoo"},
        {"name": "rol", "label": "ROL"},
        {"name": "medianet", "label": "Medianet"}
    ]
    return JSONResponse(content={"portals": portals})


# Export endpoints
@router.get("/reports/staff-csv")
@handle_errors("export staff CSV")
async def export_staff_csv(date_filter: DateFilterParams = Depends(get_date_filter)):
    """Export staff statistics as CSV."""
    service = get_stats_service()
    csv_content = service.export_staff_csv(date_from=date_filter.date_from, date_to=date_filter.date_to)
    filename = f"staff_report_{date_filter.date_from or 'all'}_{date_filter.date_to or 'all'}.csv"
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


@router.get("/tickets-csv")
@handle_errors("export tickets CSV")
async def export_tickets_csv(
    staff: Optional[str] = None,
    date_filter: DateFilterParams = Depends(get_date_filter)
):
    """Export tickets as CSV."""
    service = get_stats_service()
    csv_content = service.export_tickets_csv(
        staff=staff, date_from=date_filter.date_from, date_to=date_filter.date_to
    )
    filename = f"tickets_export_{date_filter.date_from or 'all'}_{date_filter.date_to or 'all'}.csv"
    return StreamingResponse(
        iter([csv_content]),
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


# Customer performance report (UD-/DH-) - generated on a schedule or on demand
@router.get("/reports/customer-performance/status")
@handle_errors("get customer report status")
async def customer_report_status():
    """Status of the UD-/DH- customer performance report (exists, generated_at, generating)."""
    from services.customer_report_service import CustomerReportService
    return CustomerReportService.status()


@router.post("/reports/customer-performance/generate")
@handle_errors("generate customer report")
async def customer_report_generate(request: Request):
    """Trigger an on-demand regeneration (runs in the background).

    Optional JSON body: {"prefixes": ["MPL-", "CREEKVIEW-"]}. When given, the
    prefixes are persisted and reused by the daily job; otherwise the currently
    configured prefixes are used.
    """
    from services.customer_report_service import CustomerReportService
    prefixes = None
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("prefixes"):
            prefixes = body["prefixes"]
            if isinstance(prefixes, str):
                prefixes = prefixes.split(",")
    except Exception:
        pass  # no/invalid body -> use configured prefixes
    started = CustomerReportService.start_generation(prefixes)
    return {
        "started": started,
        "generating": CustomerReportService.is_generating(),
        "prefixes": CustomerReportService.get_prefixes(),
    }


@router.get("/reports/customer-performance/data")
@handle_errors("get customer report data")
async def customer_report_data():
    """Return the generated report dataset ({generated_at, prefixes, records}) for native rendering."""
    from services.customer_report_service import CustomerReportService
    data = CustomerReportService.get_data()
    if data is None:
        return JSONResponse(content={"generated_at": None, "prefixes": [], "records": []})
    return JSONResponse(content=data)


@router.get("/reports/customer-performance/presets")
@handle_errors("list customer report presets")
async def customer_report_presets():
    """List saved report presets."""
    from services.customer_report_service import CustomerReportService
    return {"presets": CustomerReportService.get_presets()}


@router.post("/reports/customer-performance/presets")
@handle_errors("save customer report preset")
async def customer_report_save_preset(request: Request):
    """Create/update a preset. Body: {name, prefixes, date_from?, date_to?}."""
    from services.customer_report_service import CustomerReportService
    body = await request.json()
    presets = CustomerReportService.save_preset(
        name=body.get("name", ""),
        prefixes=body.get("prefixes", []),
        date_from=body.get("date_from", ""),
        date_to=body.get("date_to", ""),
    )
    return {"presets": presets}


@router.delete("/reports/customer-performance/presets/{name}")
@handle_errors("delete customer report preset")
async def customer_report_delete_preset(name: str):
    """Delete a preset by name."""
    from services.customer_report_service import CustomerReportService
    return {"presets": CustomerReportService.delete_preset(name)}


# Extraction logs endpoint
@router.get("/extraction-logs")
@handle_errors("get extraction logs")
async def get_extraction_logs(limit: int = 100):
    """Get extraction logs."""
    service = get_stats_service()
    logs = service.get_extraction_logs(limit=limit)
    return JSONResponse(content={"logs": logs})


# Config endpoints
@router.get("/config")
@handle_errors("get config")
async def get_config():
    """Get current configuration (passwords masked)."""
    service = get_config_service()
    config = service.get_config(mask_passwords=True)
    return JSONResponse(content={"config": config})


@router.get("/config/raw")
@handle_errors("get raw config")
async def get_config_raw():
    """Get raw configuration including passwords."""
    service = get_config_service()
    config = service.get_config(mask_passwords=False)
    return JSONResponse(content={"config": config})


# Section headers/comments for the exported .env, matching .env.example's
# layout so the file is readable and round-trips cleanly back through
# POST /api/config/upload (which just parses KEY=value lines, ignoring
# blank lines and '#' comments).
_EXPORT_SECTION_HEADERS = {
    'Dhiraagu Portal': '# Dhiraagu Portal',
    'Ooredoo Portal': '# Ooredoo Portal',
    'ROL Portal': '# ROL Portal',
    'Medianet Portal': '# Medianet Portal',
    'Znuny API': '# Znuny API (read-only sync)',
    'NocBot API (ONT lookup)': '# NocBot API - ONT-exists-in-SMX lookup',
    'FlareSolverr': '# Cloudflare bypass (FlareSolverr)',
    'Scheduler settings': '# Scheduler settings',
    'Dashboard settings': '# Dashboard settings',
}


@router.get("/config/export")
@handle_errors("export config")
async def export_config(x_admin_password: str = Header(default=""), db: Database = Depends(get_db)):
    """Download the current DB-stored config as a .env-formatted file --
    the inverse of POST /api/config/upload. Includes real passwords/API
    keys (not masked): this is meant as a real, usable backup/restore file
    for re-importing into a fresh deployment via Admin > Config > Upload .env,
    so a masked '********' value would be useless there. Admin password
    required via header (not query string), same as the DB backup download,
    since this is equally credential-bearing."""
    stored_password = db.get_setting("admin_password", "admin123")
    if x_admin_password != stored_password:
        raise HTTPException(status_code=403, detail="Invalid admin password")

    from datetime import datetime as _dt
    from services.config_service import ConfigService

    config = get_config_service().get_config(mask_passwords=False)

    lines = [
        f"# Ticket Extractor config export - {_dt.now().isoformat(timespec='seconds')}",
        "# Generated from Admin > Config > Export .env. Contains real credentials --",
        "# keep this file secure, don't commit it to git.",
    ]
    for section, keys in ConfigService.CONFIG_SECTIONS.items():
        lines.append("")
        lines.append(_EXPORT_SECTION_HEADERS.get(section, f"# {section}"))
        for key in keys:
            lines.append(f"{key}={config.get(key, '')}")

    content = "\n".join(lines) + "\n"
    filename = f"ticket-extractor-config-{_dt.now().strftime('%Y%m%d-%H%M%S')}.env"
    return StreamingResponse(
        iter([content]),
        media_type="text/plain",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )


def _restart_extractions():
    """Restart extraction and Znuny sync in background after config change."""
    from services.scheduler_service import get_scheduler
    try:
        scheduler = get_scheduler()
        logger.info("Config changed - restarting extractions with new credentials")

        scheduler._extraction_job()
        scheduler._znuny_sync_job()
    except Exception as e:
        logger.error(f"Error restarting extractions after config change: {e}")


@router.post("/config")
@handle_errors("update config")
async def update_config(request: Request):
    """Update configuration."""
    data = await request.json()
    service = get_config_service()
    result = service.update_config(data.get('config', {}))
    if result.get("success"):
        _restart_extractions()
    return JSONResponse(content=result)


@router.post("/config/upload")
@handle_errors("upload env file")
async def upload_env_file(file: UploadFile = File(...)):
    """Upload a .env file to replace current configuration."""
    content = await file.read()
    text = content.decode('utf-8')

    # Parse the uploaded .env content
    new_config = {}
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            new_config[key.strip()] = value.strip()

    if not new_config:
        return JSONResponse(content={"success": False, "message": "No valid key=value pairs found in file"})

    service = get_config_service()
    result = service.update_config(new_config)
    result["keys_count"] = len(new_config)
    if result.get("success"):
        _restart_extractions()
    return JSONResponse(content=result)


# Portal URL patterns for generating links
PORTAL_URL_PATTERNS = {
    "dhiraagu": "https://afas.dhiraagu.com.mv/orders/hdc/{ticket_id}?activeRelationManager=notes",
    "ooredoo": "https://www.ooredoo.mv/webapps/FMS/public/tickets/ticket_info/{ticket_id}",
    "rol": "https://support.rol.net.mv/staff/index.php?/Tickets/Ticket/View/{ticket_id}/inbox/55/-1/-1",
    # Medianet uses UUID-based URLs that must be captured during extraction
}


def _generate_portal_url(ticket) -> str | None:
    """Generate portal URL for a ticket if not already stored."""
    # If URL is already stored (e.g., Medianet), use it
    if ticket.portal_url:
        return ticket.portal_url

    # Generate URL from pattern for other portals
    pattern = PORTAL_URL_PATTERNS.get(ticket.portal)
    if pattern and ticket.ticket_id:
        return pattern.format(ticket_id=ticket.ticket_id)

    return None


# Helper functions
def _ticket_to_dict(ticket) -> dict:
    """Convert ticket object to dictionary."""
    return {
        "id": ticket.id,
        "portal": ticket.portal,
        "ticket_id": ticket.ticket_id,
        "address": ticket.address,
        "account": ticket.account,
        "customer_name": ticket.customer_name,
        "ticket_type": ticket.ticket_type,
        "portal_created_at": ticket.portal_created_at.isoformat() if ticket.portal_created_at else None,
        "service_type": ticket.service_type,
        "status": ticket.status,
        "kpi": ticket.kpi,
        "notes": ticket.notes,
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
        "completed_at": ticket.completed_at.isoformat() if ticket.completed_at else None,
        "in_znuny": ticket.in_znuny,
        "znuny_ticket_id": ticket.znuny_ticket_id,
        "znuny_created_at": ticket.znuny_created_at.isoformat() if ticket.znuny_created_at else None,
        "znuny_created_by": ticket.znuny_created_by,
        "znuny_address": ticket.znuny_address,
        "portal_url": _generate_portal_url(ticket),
        "znuny_url": ticket.znuny_url,
        "time_to_create_minutes": ticket.time_to_create_minutes
    }
