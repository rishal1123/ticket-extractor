"""
Pages Controller - Handles HTML page routes.
"""

from typing import Optional

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, FileResponse
from fastapi.templating import Jinja2Templates
import os

from config import Config, APP_VERSION
from database import Database
from utils.ticket_formatter import format_ticket_dump, manual_from_ticket
from services.znuny_create_service import build_plan, clean_address, formatted_address, with_address
from services import admin_session

router = APIRouter()

# Setup templates
templates_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates")
templates = Jinja2Templates(directory=templates_dir)
templates.env.globals["app_version"] = APP_VERSION


def _get_portal_urls():
    """Get portal URLs from config."""
    return Config.get_portal_urls()


_APPLE_TOUCH_ICON = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                 "static", "apple-touch-icon.png")


# iOS asks for these at the site root on its own (e.g. a page saved before it
# loaded the <link rel="apple-touch-icon">), so serve the same PNG there.
@router.get("/apple-touch-icon.png", include_in_schema=False)
@router.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
async def apple_touch_icon():
    return FileResponse(_APPLE_TOUCH_ICON, media_type="image/png")


@router.get("/", response_class=HTMLResponse)
async def dashboard_page(request: Request):
    """Render the main dashboard page."""
    return templates.TemplateResponse(
        "dashboard.html",
        {
            "request": request,
            "active_page": "dashboard",
            "portal_urls": _get_portal_urls()
        }
    )


@router.get("/kiosk", response_class=HTMLResponse)
async def kiosk_page(request: Request):
    """Wall-board view for a 16:9 monitor: one screen, no navbar, auto-refreshing.
    Standalone (doesn't extend base.html); reads the same JSON APIs as the dashboard."""
    return templates.TemplateResponse("kiosk.html", {"request": request})


@router.get("/tickets", response_class=HTMLResponse)
async def tickets_page(request: Request):
    """Render the tickets list page."""
    return templates.TemplateResponse(
        "tickets.html",
        {"request": request, "active_page": "tickets"}
    )


@router.get("/tickets/{ticket_id}/format", response_class=HTMLResponse)
async def ticket_format_page(request: Request, ticket_id: int, relocation: Optional[bool] = None,
                             address: Optional[str] = None):
    """Standalone page (opened in a new tab) showing the standardized, formatted
    ticket block for an ISP ticket, generated from its captured portal dump.

    No ``?relocation=`` (the default): auto-decided -- a portal-reported
    Relocation ticket is checked against NocBot (does the account have an
    existing service to relocate from?) and formatted/filled accordingly,
    otherwise New Service. ``?relocation=1``/``?relocation=0`` force the
    Relocation/New Service template regardless (the manual toggle links, or
    the account already existing in Znuny).

    ``?address=`` shows the ticket with that address instead of the extracted
    one (the page's Address field). Nothing is saved."""
    db = Database()
    ticket = db.get_ticket_by_id(ticket_id)
    if not ticket:
        result = {"ok": False, "isp": None, "text": "", "missing": [], "warnings": [],
                  "relocation_possible": False, "relocation": False,
                  "error": "Ticket not found."}
        meta = {"ticket_id": ticket_id, "portal": ""}
    else:
        result = format_ticket_dump(
            ticket.raw_dump, ticket.portal, manual_from_ticket(ticket),
            relocation=relocation, ticket_type=ticket.ticket_type,
            new_address=ticket.address, own_ticket_id=ticket.ticket_id
        )
        meta = {"ticket_id": ticket.ticket_id, "portal": ticket.portal,
                "customer_name": ticket.customer_name or "",
                "znuny_ticket_id": ticket.znuny_ticket_id if ticket.in_znuny else None,
                "znuny_url": ticket.znuny_url if ticket.in_znuny else None,
                "address": ticket.address or "",
                "ont_exists": db.get_ont_status(ticket_id)["ont_exists"]}
    original_address = formatted_address(result)
    address = clean_address(address)
    if not result["ok"] or address == original_address:
        address = ""
    result = with_address(result, address)
    # What "Create in Znuny" would send, computed from the same formatted
    # result shown on the page (no extra network) -- the create endpoint
    # re-runs these rules server-side before anything is sent.
    plan = build_plan(ticket, result, address=address) if ticket else None
    # Same fallback as ZnunyClient.create_credentials(): the dedicated
    # creation account when both fields are set, else the sync account.
    create_as = (Config.get_znuny_create_username()
                 if Config.get_znuny_create_username() and Config.get_znuny_create_password()
                 else Config.get_znuny_username())
    # A signed-in admin (cookie set by /api/admin/login) isn't asked for the
    # password again; the create endpoint checks the same cookie.
    admin_signed_in = admin_session.is_valid(request.cookies.get(admin_session.COOKIE_NAME))
    return templates.TemplateResponse(
        "ticket_format.html",
        {"request": request, "result": result, "meta": meta, "db_id": ticket_id,
         "plan": plan, "relocation_param": relocation, "create_as": create_as,
         "admin_signed_in": admin_signed_in, "edited_address": address,
         "original_address": original_address}
    )


@router.get("/staff", response_class=HTMLResponse)
async def staff_page(request: Request):
    """Render the staff statistics page."""
    return templates.TemplateResponse(
        "staff_stats.html",
        {"request": request, "active_page": "staff"}
    )


@router.get("/staff/{name}", response_class=HTMLResponse)
async def staff_detail_page(request: Request, name: str):
    """Render the individual staff detail page."""
    return templates.TemplateResponse(
        "staff_detail.html",
        {"request": request, "active_page": "staff", "staff_name": name}
    )


@router.get("/field-visits", response_class=HTMLResponse)
async def field_visits_page(request: Request):
    """Render the field visits page."""
    return templates.TemplateResponse(
        "field_visits.html",
        {"request": request, "active_page": "field-visits"}
    )


@router.get("/znuny-tickets", response_class=HTMLResponse)
async def znuny_tickets_page(request: Request):
    """Render the Znuny-only tickets page."""
    return templates.TemplateResponse(
        "znuny_tickets.html",
        {"request": request, "active_page": "znuny-tickets"}
    )


@router.get("/reopened", response_class=HTMLResponse)
async def reopened_page(request: Request):
    """Render the reopened tickets tracking page."""
    return templates.TemplateResponse(
        "reopened.html",
        {"request": request, "active_page": "reopened"}
    )


@router.get("/reports", response_class=HTMLResponse)
async def reports_page(request: Request):
    """Render the reports page."""
    return templates.TemplateResponse(
        "reports.html",
        {"request": request, "active_page": "reports"}
    )


@router.get("/customer-report", response_class=HTMLResponse)
async def customer_report_page(request: Request):
    """Render the customer performance report page (its own tab)."""
    return templates.TemplateResponse(
        "customer_report.html",
        {"request": request, "active_page": "customer-report"}
    )


@router.get("/reports/customer-performance", response_class=HTMLResponse)
async def customer_performance_report_view(request: Request):
    """Serve the generated UD-/DH- customer performance report HTML (for the iframe)."""
    from services.customer_report_service import CustomerReportService
    html = CustomerReportService.get_html()
    if html is None:
        return HTMLResponse(
            "<!doctype html><body style='font-family:-apple-system,Segoe UI,sans-serif;"
            "padding:32px;color:#555'>The customer performance report has not been generated "
            "yet. Use the <b>Generate Now</b> button on the Reports page (it takes 1-2 minutes)."
            "</body>"
        )
    return HTMLResponse(html)


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request):
    """Render the admin panel page."""
    return templates.TemplateResponse(
        "admin.html",
        {"request": request, "active_page": "admin"}
    )


@router.get("/admin/bulk-disconnect", response_class=HTMLResponse)
async def bulk_disconnect_page(request: Request):
    """Bulk disconnection tickets from an SMx bulk-delete report. Admins only:
    anyone without a valid admin_session cookie is sent to the login page."""
    if not admin_session.is_valid(request.cookies.get(admin_session.COOKIE_NAME)):
        return RedirectResponse("/login?return=/admin/bulk-disconnect", status_code=303)
    return templates.TemplateResponse(
        "bulk_disconnect.html",
        {"request": request, "active_page": "admin", "admin_signed_in": True}
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    """Render the login page."""
    return templates.TemplateResponse(
        "login.html",
        {"request": request, "active_page": "login"}
    )
