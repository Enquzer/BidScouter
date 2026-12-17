"""
BidScouter - FastAPI Backend (v2)
Adds: application tracking, link health, CPO refund reminders, improved stats.
"""
import json
import logging
import os
import re
import sys
import base64
import secrets
import threading
from time import monotonic
from datetime import datetime, timedelta
from typing import List, Optional

from io import BytesIO
from fastapi import FastAPI, Depends, Query, HTTPException, BackgroundTasks, Request, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, StreamingResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import or_, desc, asc, func

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from backend.database import (
    init_db, get_db, Bid, CrawlLog, AppSettings, SessionLocal, User,
    hash_password, verify_password,
    APPLICATION_STATUSES, CPO_REFUND_STATUSES
)
from backend.scheduler import start_scheduler, stop_scheduler, update_interval
from backend.crawler.engine import run_all_crawlers, check_reminders, CRAWL_LOCK
from backend.notifier import notify_new_bids, notify_deadline_reminder, notify_cpo_refund
from backend.linkchecker import check_all_links
from backend.document_requirements import get_required_documents_for_bid, get_docs_summary_for_bid

from backend.messenger import (
    get_messaging_settings, build_bids_report_summary, build_new_bids_message,
    send_telegram_message, send_telegram_document, build_whatsapp_link,
    send_whatsapp_cloud_message,
)

# Ensure logs directory exists
logs_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
os.makedirs(logs_dir, exist_ok=True)

_log_handlers = [
    logging.FileHandler(
        os.path.join(logs_dir, "bidscouter.log"),
        encoding="utf-8",
    ),
]
# Avoid crashing under pythonw.exe where stdout/stderr are None.
if sys.stderr is not None:
    _log_handlers.insert(0, logging.StreamHandler())
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    handlers=_log_handlers,
)
logger = logging.getLogger("bidscouter.main")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONTEND_DIR = os.path.join(BASE_DIR, "frontend")
SETTINGS_PATH = os.path.join(BASE_DIR, "config", "settings.json")

app = FastAPI(title="BidScouter API", version="2.0.0")

# CORS: set BIDSCOUTER_CORS_ORIGINS=https://yourdomain.com (comma-separated) for production
_cors_origins = [o.strip() for o in os.environ.get("BIDSCOUTER_CORS_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=_cors_origins, allow_methods=["*"], allow_headers=["*"])

# Public mode supports a shared public instance with restricted admin actions.
PUBLIC_MODE = os.environ.get("BIDSCOUTER_PUBLIC_MODE", "").strip().lower() in ("1", "true", "yes")
PUBLIC_CRAWL_COOLDOWN_SECONDS = 15 * 60
ADMIN_EMAILS = {e.strip().lower() for e in os.environ.get("BIDSCOUTER_ADMIN_EMAILS", "").split(",") if e.strip()}
# Roles allowed to manage settings, crawl logs, link checks and sharing.
ADMIN_ROLES = {"admin", "developer"}
_public_crawl_rate_lock = threading.Lock()
_public_last_crawl_started = 0.0
AUTH_USER = os.environ.get("BIDSCOUTER_USER", "")
AUTH_PASS = os.environ.get("BIDSCOUTER_PASS", "")


def require_private_mode(action: str = "This action"):
    if PUBLIC_MODE:
        raise HTTPException(403, f"{action} is disabled on this public shared instance.")


@app.middleware("http")
async def basic_auth_middleware(request: Request, call_next):
    if PUBLIC_MODE or not AUTH_USER or not AUTH_PASS:
        return await call_next(request)
    # allow favicon without auth prompt noise
    if request.url.path == "/favicon.ico":
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(auth.split(" ", 1)[1]).decode("utf-8")
            user, pwd = decoded.split(":", 1)
            if secrets.compare_digest(user, AUTH_USER) and secrets.compare_digest(pwd, AUTH_PASS):
                return await call_next(request)
        except Exception:
            pass
    return Response(
        "Authentication required",
        status_code=401,
        headers={"WWW-Authenticate": 'Basic realm="BidScouter"'},
    )

app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


@app.on_event("startup")
async def on_startup():
    init_db()
    disable_scheduler = os.environ.get("BIDSCOUTER_DISABLE_SCHEDULER", "").strip().lower() in ("1", "true", "yes")
    if not disable_scheduler:
        start_scheduler()
    else:
        logger.info("Scheduler disabled by BIDSCOUTER_DISABLE_SCHEDULER.")
    logger.info("BidScouter v2 started.")


@app.on_event("shutdown")
async def on_shutdown():
    stop_scheduler()


@app.get("/", response_class=HTMLResponse)
async def root():
    with open(os.path.join(FRONTEND_DIR, "index.html"), encoding="utf-8") as f:
        return f.read()


@app.get("/api/app-config")
def get_public_app_config():
    return {"public_mode": PUBLIC_MODE}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    fav_path = os.path.join(FRONTEND_DIR, "favicon.ico")
    if os.path.exists(fav_path):
        return FileResponse(fav_path)
    raise HTTPException(404)


# ─── Pydantic schemas ────────────────────────────────────────────────────────

class BidOut(BaseModel):
    id: str
    title: str
    company: str
    category: str
    description: Optional[str] = ""
    bid_number: str
    posted_date: Optional[datetime]
    deadline: Optional[datetime]
    registration_fee: Optional[float]
    registration_fee_currency: str
    bid_security_type: str
    bid_security_amount: Optional[float]
    bid_security_currency: str
    location: str
    contact_name: str
    contact_phone: str
    contact_email: str
    source_url: str
    source_site: str
    source_site_id: str
    is_new: bool
    created_at: Optional[datetime]
    # Tracking
    application_status: str
    application_notes: str
    applied_date: Optional[datetime]
    doc_purchased_date: Optional[datetime]
    cpo_delivered_date: Optional[datetime]
    sample_delivered_date: Optional[datetime]
    result_date: Optional[datetime]
    cpo_refund_collected: bool
    prepared_documents: Optional[str] = "[]"
    required_docs_count: Optional[int] = 11
    prepared_docs_count: Optional[int] = 0
    docs_summary: Optional[str] = ""
    # Link health
    link_status: str
    link_checked_at: Optional[datetime]
    link_http_code: Optional[int]

    class Config:
        from_attributes = True


def _redact_tracking_data(data: dict) -> dict:
    """Force tracking fields to their default (untracked) values."""
    data["application_status"] = "not_applied"
    data["application_notes"] = ""
    data["applied_date"] = None
    data["doc_purchased_date"] = None
    data["cpo_delivered_date"] = None
    data["sample_delivered_date"] = None
    data["result_date"] = None
    data["cpo_refund_collected"] = False
    data["prepared_documents"] = "[]"
    data["prepared_docs_count"] = 0
    return data


def _serialize_bid(bid: Bid, current_user: Optional[User] = None) -> dict:
    """Serialize bid data, hiding per-owner tracking from non-owners.

    Tracking data is visible only to the user who owns the bid. In public
    mode (or when nobody is logged in) it is always redacted.
    """
    data = BidOut.model_validate(bid).model_dump()
    redact = PUBLIC_MODE or current_user is None or bid.user_id != current_user.id
    if redact:
        _redact_tracking_data(data)
    return data


def _bid_tracking_restricted(bid: Bid, current_user: Optional[User]) -> bool:
    """True when tracking data for this bid must not be exposed."""
    return PUBLIC_MODE or current_user is None or bid.user_id != current_user.id


def _require_auth(current_user: Optional[User]) -> User:
    if current_user is None:
        raise HTTPException(401, "Authentication required. Log in to track bids.")
    return current_user


def require_role(current_user: Optional[User], roles: set) -> User:
    """Require an authenticated user with one of the allowed roles."""
    if current_user is None:
        raise HTTPException(401, "Authentication required.")
    if current_user.role not in roles:
        raise HTTPException(
            403, f"Requires one of the following roles: {', '.join(sorted(roles))}"
        )
    return current_user


def _get_owned_bid(bid_id: str, db: Session, current_user: User) -> Bid:
    """Fetch a bid and claim it for the current user if unowned."""
    bid = db.query(Bid).filter(Bid.id == bid_id).first()
    if not bid:
        raise HTTPException(404, "Bid not found")
    if bid.user_id is not None and bid.user_id != current_user.id:
        raise HTTPException(403, "This bid belongs to another account.")
    if bid.user_id is None:
        bid.user_id = current_user.id
        db.commit()
    return bid


class AuthRegisterRequest(BaseModel):
    email: str
    password: str


class AuthLoginRequest(BaseModel):
    email: str
    password: str


def get_current_user(authorization: Optional[str] = Header(None, alias="Authorization")):
    """Extract the logged-in user from a Bearer token, if any."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(None, 1)[1].strip()
    db = SessionLocal()
    try:
        return db.query(User).filter(User.token == token).first()
    finally:
        db.close()


def _user_payload(user: User) -> dict:
    return {"id": user.id, "email": user.email, "role": user.role, "created_at": user.created_at}


@app.post("/api/auth/register")
def auth_register(payload: AuthRegisterRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(400, "Invalid email address")
    if len(payload.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    if db.query(User).filter(User.email == email).first():
        raise HTTPException(409, "Email already registered")
    user = User(
        email=email,
        password_hash=hash_password(payload.password),
        token=secrets.token_urlsafe(32),
        role="admin" if email in ADMIN_EMAILS else "user",
    )
    db.add(user)
    db.commit()
    return {"token": user.token, "user": _user_payload(user)}


@app.post("/api/auth/login")
def auth_login(payload: AuthLoginRequest, db: Session = Depends(get_db)):
    email = payload.email.strip().lower()
    user = db.query(User).filter(User.email == email).first()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(401, "Invalid email or password")
    if not user.token:
        user.token = secrets.token_urlsafe(32)
        db.commit()
    return {"token": user.token, "user": _user_payload(user)}


@app.get("/api/auth/me")
def auth_me(current_user: Optional[User] = Depends(get_current_user)):
    if current_user is None:
        raise HTTPException(401, "Not authenticated")
    return _user_payload(current_user)


class ApplicationUpdate(BaseModel):
    application_status: Optional[str] = None
    application_notes: Optional[str] = None
    applied_date: Optional[datetime] = None
    doc_purchased_date: Optional[datetime] = None
    cpo_delivered_date: Optional[datetime] = None
    sample_delivered_date: Optional[datetime] = None
    result_date: Optional[datetime] = None
    cpo_refund_collected: Optional[bool] = None


class DocumentsUpdate(BaseModel):
    prepared_document_ids: List[str]


# ─── Bids API ─────────────────────────────────────────────────────────────────

def _parse_date(s: str):
    if not s:
        return None
    try:
        return datetime.strptime(s.strip()[:10], "%Y-%m-%d")
    except Exception:
        return None


def _apply_deadline_filters(q, *, days: int = 0, show_expired: bool = False,
                            deadline_from: str = "", deadline_to: str = ""):
    df = _parse_date(deadline_from)
    dt = _parse_date(deadline_to)

    # Stored tender deadlines are naive Ethiopia-local times (UTC+3), matching
    # the times displayed in the browser. Use the same clock for expiration.
    now = datetime.utcnow() + timedelta(hours=3)

    # The Show closed checkbox applies regardless of whether a date range is set.
    # Keep bids with no deadline, but hide any bid whose deadline has passed.
    if not show_expired:
        q = q.filter(or_(Bid.deadline == None, Bid.deadline >= now))

    # Apply explicit deadline bounds as additional constraints (inclusive end date).
    if df:
        q = q.filter(Bid.deadline != None, Bid.deadline >= df)
    if dt:
        end = dt + timedelta(days=1) - timedelta(seconds=1)
        q = q.filter(Bid.deadline != None, Bid.deadline <= end)

    if not df and not dt and days > 0:
        q = q.filter(or_(Bid.deadline == None, Bid.deadline <= now + timedelta(days=days)))
    return q


@app.get("/api/bids", response_model=List[BidOut])
def get_bids(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
    search: str = Query(""),
    category: str = Query(""),
    site: str = Query(""),
    app_status: str = Query("", description="Filter by application_status"),
    sort_by: str = Query("deadline"),
    sort_dir: str = Query("asc"),
    days: int = Query(0),
    deadline_from: str = Query("", description="Filter deadline from YYYY-MM-DD (inclusive)"),
    deadline_to: str = Query("", description="Filter deadline to YYYY-MM-DD (inclusive)"),
    show_expired: bool = Query(False),
    hide_dead_links: bool = Query(False),
    limit: int = Query(500),
    offset: int = Query(0),
):
    q = db.query(Bid)
    # Tracking is only visible to the owner; if any bid is not owned by the
    # requester (or nobody is logged in), tracking fields are redacted.
    redact_all = PUBLIC_MODE or user is None or db.query(Bid).filter(Bid.user_id != user.id).count() > 0
    q = _apply_deadline_filters(q, days=days, show_expired=show_expired,
                                deadline_from=deadline_from, deadline_to=deadline_to)

    if search:
        like = f"%{search}%"
        q = q.filter(or_(
            Bid.title.ilike(like), Bid.company.ilike(like),
            Bid.category.ilike(like), Bid.description.ilike(like), Bid.location.ilike(like),
            Bid.bid_number.ilike(like), Bid.raw_text.ilike(like),
            Bid.source_site.ilike(like), Bid.source_site_id.ilike(like),
        ))

    if category:
        q = q.filter(Bid.category.ilike(f"%{category}%"))

    if site:
        q = q.filter(Bid.source_site_id == site)

    if app_status and not redact_all:
        q = q.filter(Bid.application_status == app_status)

    if hide_dead_links:
        q = q.filter(Bid.link_status != "dead")

    if sort_by == "application_status" and (redact_all or user is None):
        sort_by = "deadline"
    sort_col_map = {
        "deadline": Bid.deadline,
        "posted_date": Bid.posted_date,
        "company": Bid.company,
        "title": Bid.title,
        "bid_security_amount": Bid.bid_security_amount,
        "registration_fee": Bid.registration_fee,
        "created_at": Bid.created_at,
        "location": Bid.location,
        "application_status": Bid.application_status,
    }
    col = sort_col_map.get(sort_by, Bid.deadline)
    q = q.order_by(asc(col) if sort_dir == "asc" else desc(col))
    bids = q.offset(offset).limit(limit).all()
    return [_serialize_bid(bid, user) for bid in bids]


def _extract_fee_from_raw_text(raw_text: str, fee_keywords: list[str]) -> Optional[float]:
    """Extract a monetary amount from raw_text that appears near fee-related keywords.

    This is a smart fallback for bids where the DB fee columns are empty but the
    crawled raw_text contains the participation / document / bid security fee.
    Uses extract_amount_near_keyword which handles real-world formats like
    "fee of Birr.1000" and avoids grabbing unrelated numbers like section/lot numbers.
    """
    from backend.crawler.sites.base import extract_amount_near_keyword
    return extract_amount_near_keyword(raw_text, fee_keywords)


@app.get("/api/bids/export/excel")
def export_bids_excel(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
    search: str = Query(""),
    category: str = Query(""),
    site: str = Query(""),
    app_status: str = Query(""),
    sort_by: str = Query("deadline"),
    sort_dir: str = Query("asc"),
    days: int = Query(0),
    deadline_from: str = Query(""),
    deadline_to: str = Query(""),
    show_expired: bool = Query(True),
    hide_dead_links: bool = Query(False),
):
    """Export garment bids to a print-ready formatted Excel workbook (.xlsx)."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter
    from openpyxl.drawing.image import Image as XLImage

    q = db.query(Bid)
    # Tracking is redacted unless the requester owns every bid.
    redact_all = PUBLIC_MODE or user is None or db.query(Bid).filter(Bid.user_id != user.id).count() > 0
    q = _apply_deadline_filters(q, days=days, show_expired=show_expired,
                                deadline_from=deadline_from, deadline_to=deadline_to)
    if search:
        like = f"%{search}%"
        q = q.filter(or_(
            Bid.title.ilike(like), Bid.company.ilike(like),
            Bid.category.ilike(like), Bid.description.ilike(like), Bid.location.ilike(like),
            Bid.bid_number.ilike(like), Bid.raw_text.ilike(like),
            Bid.source_site.ilike(like), Bid.source_site_id.ilike(like),
        ))
    if category:
        q = q.filter(Bid.category.ilike(f"%{category}%"))
    if site:
        q = q.filter(Bid.source_site_id == site)
    if app_status and not redact_all:
        q = q.filter(Bid.application_status == app_status)
    if hide_dead_links:
        q = q.filter(Bid.link_status != "dead")

    sort_col_map = {
        "deadline": Bid.deadline,
        "posted_date": Bid.posted_date,
        "company": Bid.company,
        "title": Bid.title,
        "bid_security_amount": Bid.bid_security_amount,
        "registration_fee": Bid.registration_fee,
        "created_at": Bid.created_at,
        "location": Bid.location,
        "application_status": Bid.application_status,
    }
    col = sort_col_map.get(sort_by, Bid.deadline)
    bids = q.order_by(asc(col) if sort_dir == "asc" else desc(col)).all()

    # Bid date range for header when no filters are applied
    deadlines = [b.deadline for b in bids if b.deadline]
    if deadlines:
        date_min = min(deadlines).strftime("%Y-%m-%d")
        date_max = max(deadlines).strftime("%Y-%m-%d")
        date_range_text = f"Bid date range: {date_min} to {date_max}" if date_min != date_max else f"Bid date: {date_min}"
    else:
        date_range_text = "Bid date range: —"

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Garment Bids"
    ws.sheet_view.showGridLines = False

    headers = [
        "No.", "Status", "Bid Title", "Ref / Bid No", "Procuring Company / Entity",
        "Category", "Description", "Deadline", "Posted Date", "Doc Fee (ETB)",
        "Security Type", "Security Amount (ETB)", "Location / Apply At",
        "Contact Phone", "Contact Email", "Link Health", "Original Portal URL",
        "Source Site", "Milestones & Notes"
    ]
    last_col = len(headers)
    last_letter = get_column_letter(last_col)

    # --- Brand / print styles ---
    brand_fill = PatternFill(start_color="0F2D5C", end_color="0F2D5C", fill_type="solid")
    brand_fill2 = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    accent_fill = PatternFill(start_color="E8F1FF", end_color="E8F1FF", fill_type="solid")
    header_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=18, bold=True, color="FFFFFF")
    sub_font = Font(name="Calibri", size=10, color="D6E4FF")
    meta_font = Font(name="Calibri", size=9, color="D6E4FF", italic=True)
    thin = Side(style="thin", color="CBD5E1")
    med = Side(style="medium", color="1E3A8A")
    thin_border = Border(left=thin, right=thin, top=thin, bottom=thin)
    alt_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

    status_fills = {
        "not_applied": PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid"),
        "doc_purchased": PatternFill(start_color="FEF3C7", end_color="FEF3C7", fill_type="solid"),
        "cpo_delivered": PatternFill(start_color="DBEAFE", end_color="DBEAFE", fill_type="solid"),
        "applied": PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid"),
        "sample_delivered": PatternFill(start_color="E0E7FF", end_color="E0E7FF", fill_type="solid"),
        "secured": PatternFill(start_color="BBF7D0", end_color="BBF7D0", fill_type="solid"),
        "failed": PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid"),
        "cancelled": PatternFill(start_color="F3F4F6", end_color="F3F4F6", fill_type="solid"),
    }
    status_fonts = {
        "secured": Font(name="Calibri", size=10, bold=True, color="166534"),
        "failed": Font(name="Calibri", size=10, bold=True, color="B91C1C"),
        "applied": Font(name="Calibri", size=10, bold=True, color="166534"),
        "doc_purchased": Font(name="Calibri", size=10, bold=True, color="92400E"),
        "cpo_delivered": Font(name="Calibri", size=10, bold=True, color="1D4ED8"),
        "sample_delivered": Font(name="Calibri", size=10, bold=True, color="3730A3"),
        "cancelled": Font(name="Calibri", size=10, color="6B7280"),
        "not_applied": Font(name="Calibri", size=10, color="334155"),
    }

    # --- Header block (rows 1-3) ---
    ws.row_dimensions[1].height = 34
    ws.row_dimensions[2].height = 18
    ws.row_dimensions[3].height = 18
    for r in range(1, 4):
        for c in range(1, last_col + 1):
            cell = ws.cell(row=r, column=c)
            cell.fill = brand_fill if r == 1 else brand_fill2
            cell.font = sub_font

    # Logo
    logo_path = os.path.join(BASE_DIR, "frontend", "img", "logo.png")
    if os.path.exists(logo_path):
        try:
            img = XLImage(logo_path)
            img.height = 58
            img.width = 58
            img.anchor = "A1"
            ws.add_image(img)
        except Exception:
            pass

    ws.merge_cells(start_row=1, start_column=2, end_row=1, end_column=last_col - 3)
    tcell = ws.cell(row=1, column=2)
    tcell.value = "BidScouter ? Ethiopian Garment Tender Tracker"
    tcell.font = title_font
    tcell.alignment = Alignment(horizontal="left", vertical="center")
    tcell.fill = brand_fill

    ws.merge_cells(start_row=1, start_column=last_col - 2, end_row=1, end_column=last_col)
    rcell = ws.cell(row=1, column=last_col - 2)
    rcell.value = f"Generated: {datetime.utcnow().strftime('%Y-%m-%d %H:%M')} UTC"
    rcell.font = meta_font
    rcell.alignment = Alignment(horizontal="right", vertical="center")
    rcell.fill = brand_fill

    ws.merge_cells(start_row=2, start_column=2, end_row=2, end_column=10)
    s1 = ws.cell(row=2, column=2)
    s1.value = ""
    s1.font = sub_font
    s1.alignment = Alignment(horizontal="left", vertical="center")
    s1.fill = brand_fill2

    ws.merge_cells(start_row=2, start_column=11, end_row=2, end_column=last_col)
    s2 = ws.cell(row=2, column=11)
    s2.value = f"Total bids: {len(bids)}  |  Export: {'All' if show_expired else 'Active only'}"
    s2.font = sub_font
    s2.alignment = Alignment(horizontal="right", vertical="center")
    s2.fill = brand_fill2

    # Filter summary row
    filters = []
    if search: filters.append(f"Search: {search}")
    if category: filters.append(f"Category: {category}")
    if site: filters.append(f"Site: {site}")
    if app_status: filters.append(f"Status: {app_status}")
    if days > 0: filters.append(f"Within: {days} days")
    if hide_dead_links: filters.append("Hide dead links")
    filter_text = ("Filters: " + " | ".join(filters)) if filters else date_range_text

    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=last_col)
    fcell = ws.cell(row=3, column=1)
    fcell.value = filter_text
    fcell.font = Font(name="Calibri", size=9, italic=True, color="E2E8F0")
    fcell.alignment = Alignment(horizontal="left", vertical="center")
    fcell.fill = brand_fill2

    # --- Table header (row 4) ---
    header_row = 4
    ws.row_dimensions[header_row].height = 26
    for col_num, h in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=col_num, value=h)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(left=thin, right=thin, top=med, bottom=med)

    status_labels = {
        "not_applied": "Not Applied",
        "doc_purchased": "Doc Purchased",
        "cpo_delivered": "CPO Delivered",
        "applied": "Applied",
        "sample_delivered": "Sample Delivered",
        "secured": "Secured",
        "failed": "Failed",
        "cancelled": "Cancelled",
    }

    for i, b in enumerate(bids, start=1):
        row_idx = header_row + i
        deadline_str = b.deadline.strftime("%Y-%m-%d %H:%M") if b.deadline else "-"
        posted_str = b.posted_date.strftime("%Y-%m-%d %H:%M") if b.posted_date else "-"

        # Doc / participation fee: use DB value, else smart-parse from crawled raw_text
        fee_val = float(b.registration_fee) if b.registration_fee else ""
        if not fee_val:
            parsed_fee = _extract_fee_from_raw_text(
                b.raw_text or "",
                ["participation fee", "document fee", "registration fee",
                 "bid document price", "tender fee", "tender document fee",
                 "doc fee", "document price", "fee"],
            )
            fee_val = parsed_fee if parsed_fee is not None else ""

        # Bid security amount: use DB value, else smart-parse from crawled raw_text
        sec_val = float(b.bid_security_amount) if b.bid_security_amount else ""
        if not sec_val:
            parsed_sec = _extract_fee_from_raw_text(
                b.raw_text or "",
                ["bid security", "security amount", "security deposit",
                 "bid security amount", "performance security"],
            )
            sec_val = parsed_sec if parsed_sec is not None else ""
        st_key = (b.application_status or "not_applied").strip()
        if redact_all:
            st_key = "not_applied"
        st_label = "Not tracked" if (redact_all or PUBLIC_MODE) else status_labels.get(st_key, st_key)

        row_data = [
            i,
            st_label,
            b.title or "-",
            b.bid_number or "-",
            b.company or "-",
            b.category or "Garment",
            b.description or "-",
            deadline_str,
            posted_str,
            fee_val,
            b.bid_security_type or "-",
            sec_val,
            b.location or "-",
            b.contact_phone or "-",
            b.contact_email or "-",
            (b.link_status or "valid").capitalize(),
            b.source_url or "",
            b.source_site or "e-GP",
            "" if (redact_all or PUBLIC_MODE) else (b.application_notes or ""),
        ]
        for col_num, value in enumerate(row_data, start=1):
            ws.cell(row=row_idx, column=col_num, value=value)

        ws.row_dimensions[row_idx].height = 20
        is_alt = (i % 2 == 0)
        for col_num in range(1, last_col + 1):
            cell = ws.cell(row=row_idx, column=col_num)
            cell.font = Font(name="Calibri", size=10)
            cell.border = thin_border
            cell.fill = alt_fill if is_alt else PatternFill(fill_type=None)

            # Alignment & formats
            if col_num in (1, 2, 6, 8, 9, 10, 11, 12, 16):
                cell.alignment = Alignment(horizontal="center", vertical="top", wrap_text=True)
            elif col_num in (3, 5, 7, 13, 19):
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            else:
                cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)

            if col_num in (10, 12) and cell.value != "":
                cell.number_format = '#,##0.00'

            # Status color
            if col_num == 2:
                cell.fill = status_fills.get(st_key, alt_fill if is_alt else PatternFill(fill_type=None))
                cell.font = status_fonts.get(st_key, Font(name="Calibri", size=10, bold=True))
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

            # Deadline highlight for upcoming/past
            if col_num == 8 and b.deadline:
                try:
                    now = datetime.utcnow()
                    if b.deadline < now:
                        cell.font = Font(name="Calibri", size=10, color="B91C1C")
                    elif b.deadline <= now + timedelta(hours=30):
                        cell.font = Font(name="Calibri", size=10, bold=True, color="B45309")
                except Exception:
                    pass

            # URL as hyperlink
            if col_num == 17 and b.source_url:
                cell.hyperlink = b.source_url
                cell.value = "Open Link"
                cell.font = Font(name="Calibri", size=10, color="2563EB", underline="single")
                cell.alignment = Alignment(horizontal="center", vertical="top")

    # --- Column widths (print-friendly) ---
    widths = {
        1: 5,   # No
        2: 14,  # Status
        3: 42,  # Title
        4: 18,  # Ref
        5: 30,  # Company
        6: 14,  # Category
        7: 44,  # Description
        8: 17,  # Deadline
        9: 17,  # Posted
        10: 12, # Doc fee
        11: 14, # Security type
        12: 14, # Security amount
        13: 28, # Location
        14: 16, # Phone
        15: 24, # Email
        16: 10, # Link health
        17: 12, # URL
        18: 24, # Source
        19: 36, # Notes
    }
    for col_num, w in widths.items():
        ws.column_dimensions[get_column_letter(col_num)].width = w

    # --- Print setup ---
    ws.freeze_panes = ws.cell(row=header_row + 1, column=1)
    ws.auto_filter.ref = f"A{header_row}:{last_letter}{header_row + len(bids)}"
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.print_title_cols = "A:B"
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.page_setup.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.3
    ws.page_margins.right = 0.3
    ws.page_margins.top = 0.6
    ws.page_margins.bottom = 0.6
    ws.page_margins.header = 0.2
    ws.page_margins.footer = 0.2
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    try:
        ws.oddFooter.center.text = "BidScouter | Page &P of &N"
        ws.oddHeader.right.text = "&D &T"
    except Exception:
        pass

    # Footer note row
    footer_row = header_row + len(bids) + 2
    ws.merge_cells(start_row=footer_row, start_column=1, end_row=footer_row, end_column=8)
    foot = ws.cell(row=footer_row, column=1)
    foot.value = "BidScouter Garment Tender Tracker"
    foot.font = Font(name="Calibri", size=9, italic=True, color="1E3A8A")
    foot.alignment = Alignment(horizontal="left", vertical="center")

    # Credits & Metadata
    wb.properties.creator = "Enquzer Getachew"
    wb.properties.title = "BidScouter - Ethiopian Garment Tender Tracker"
    wb.properties.description = "Powered by GarmentFlow 2026. Created by Enquzer Getachew."
    wb.properties.company = "GarmentFlow 2026"

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"bidscouter_garment_bids_{datetime.utcnow().strftime('%Y-%m-%d')}.xlsx"
    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


@app.get("/api/bids/stats/summary")
def get_stats(db: Session = Depends(get_db),
              user: Optional[User] = Depends(get_current_user)):
    now = datetime.utcnow()
    total = db.query(Bid).count()
    # Tracking summaries are per-owner; redact them unless the requester
    # owns every bid (or nobody is logged in / public mode).
    redact_tracking = PUBLIC_MODE or user is None or db.query(Bid).filter(Bid.user_id != user.id).count() > 0
    if redact_tracking:
        active = db.query(Bid).filter(
            or_(Bid.deadline == None, Bid.deadline >= now)
        ).count()
    else:
        active = db.query(Bid).filter(
            or_(
                Bid.deadline == None,
                Bid.deadline >= now,
                Bid.application_status.in_(["not_applied", "doc_purchased", "cpo_delivered", "applied", "sample_delivered"])
            )
        ).count()
    new_today = db.query(Bid).filter(Bid.created_at >= now - timedelta(hours=24)).count()
    upcoming_30h = db.query(Bid).filter(
        Bid.deadline != None, Bid.deadline >= now,
        Bid.deadline <= now + timedelta(hours=30),
    ).count()
    unread = db.query(Bid).filter(Bid.is_new == True).count()
    dead_links = db.query(Bid).filter(Bid.link_status == "dead").count()

    # Tracking summaries are per-owner, so don't expose them in the public demo.
    if redact_tracking:
        cpo_pending = 0
        statuses = [("not_applied", total)]
    else:
        cpo_pending = db.query(Bid).filter(
            Bid.application_status.in_(list(CPO_REFUND_STATUSES)),
            Bid.cpo_refund_collected == False,
            Bid.bid_security_type.ilike("%cpo%"),
        ).count()
        statuses = db.query(Bid.application_status, func.count(Bid.id)).group_by(Bid.application_status).all()

    cats = db.query(Bid.category, func.count(Bid.id)).group_by(Bid.category).all()
    sites = db.query(Bid.source_site, func.count(Bid.id)).group_by(Bid.source_site).all()

    return {
        "total": total,
        "active": active,
        "new_today": new_today,
        "upcoming_30h": upcoming_30h,
        "unread": unread,
        "dead_links": dead_links,
        "cpo_refund_pending": cpo_pending,
        "by_category": [{"category": c, "count": n} for c, n in cats],
        "by_site": [{"site": s, "count": n} for s, n in sites],
        "by_status": [{"status": s, "count": n} for s, n in statuses],
    }


@app.get("/api/bids/{bid_id}", response_model=BidOut)
def get_bid(bid_id: str, db: Session = Depends(get_db),
            user: Optional[User] = Depends(get_current_user)):
    bid = db.query(Bid).filter(Bid.id == bid_id).first()
    if not bid:
        raise HTTPException(404, "Bid not found")
    if not _bid_tracking_restricted(bid, user):
        bid.is_new = False
        db.commit()
    return _serialize_bid(bid, user)


@app.get("/api/bids/{bid_id}/documents")
def get_bid_documents(bid_id: str, db: Session = Depends(get_db),
                      user: Optional[User] = Depends(get_current_user)):
    """Return tailored document requirements for this specific bid request."""
    bid = db.query(Bid).filter(Bid.id == bid_id).first()
    if not bid:
        raise HTTPException(404, "Bid not found")

    redacted = _bid_tracking_restricted(bid, user)
    docs = get_required_documents_for_bid(bid, [] if redacted else None)
    total_docs = len(docs)
    prepared_docs = sum(1 for d in docs if d.get("is_prepared"))
    mandatory_docs = sum(1 for d in docs if d.get("mandatory"))

    return {
        "bid_id": bid.id,
        "bid_number": bid.bid_number,
        "company": bid.company,
        "title": bid.title,
        "category": bid.category,
        "deadline": bid.deadline,
        "location": bid.location,
        "source_url": bid.source_url,
        "bid_security_amount": bid.bid_security_amount,
        "bid_security_currency": bid.bid_security_currency or "ETB",
        "registration_fee": bid.registration_fee,
        "registration_fee_currency": bid.registration_fee_currency or "ETB",
        "total_docs": total_docs,
        "prepared_docs": prepared_docs,
        "mandatory_docs": mandatory_docs,
        "progress_percent": round((prepared_docs / total_docs * 100)) if total_docs > 0 else 0,
        "documents": docs,
    }


@app.post("/api/bids/{bid_id}/documents")
def update_bid_documents(bid_id: str, payload: DocumentsUpdate, db: Session = Depends(get_db),
                         user: Optional[User] = Depends(get_current_user)):
    """Save which required documents have been prepared for this bid."""
    require_private_mode("Document tracking")
    user = _require_auth(user)
    bid = _get_owned_bid(bid_id, db, user)

    bid.prepared_documents = json.dumps(payload.prepared_document_ids)
    bid.updated_at = datetime.utcnow()
    db.commit()

    docs = get_required_documents_for_bid(bid, payload.prepared_document_ids)
    total_docs = len(docs)
    prepared_docs = sum(1 for d in docs if d.get("is_prepared"))

    return {
        "success": True,
        "total_docs": total_docs,
        "prepared_docs": prepared_docs,
        "progress_percent": round((prepared_docs / total_docs * 100)) if total_docs > 0 else 0,
        "documents": docs,
    }


@app.patch("/api/bids/{bid_id}/application")
def update_application(bid_id: str, payload: ApplicationUpdate, db: Session = Depends(get_db),
                       user: Optional[User] = Depends(get_current_user)):
    """Update application tracking status and dates."""
    require_private_mode("Application tracking")
    user = _require_auth(user)
    bid = _get_owned_bid(bid_id, db, user)

    data = payload.model_dump(exclude_none=True)
    for k, v in data.items():
        setattr(bid, k, v)

    # Auto-set timestamps when status changes
    now = datetime.utcnow()
    if payload.application_status == "applied" and not bid.applied_date:
        bid.applied_date = now
    if payload.application_status == "doc_purchased" and not bid.doc_purchased_date:
        bid.doc_purchased_date = now
    if payload.application_status == "cpo_delivered" and not bid.cpo_delivered_date:
        bid.cpo_delivered_date = now
    if payload.application_status == "sample_delivered" and not bid.sample_delivered_date:
        bid.sample_delivered_date = now
    if payload.application_status in ("secured", "failed", "cancelled") and not bid.result_date:
        bid.result_date = now

    bid.updated_at = now
    db.commit()
    return {"ok": True, "status": bid.application_status}


@app.post("/api/bids/{bid_id}/mark_read")
def mark_read(bid_id: str, db: Session = Depends(get_db),
              user: Optional[User] = Depends(get_current_user)):
    require_private_mode("Read-state changes")
    user = _require_auth(user)
    bid = _get_owned_bid(bid_id, db, user)
    bid.is_new = False
    db.commit()
    return {"ok": True}


@app.post("/api/bids/mark_all_read")
def mark_all_read(db: Session = Depends(get_db),
                  user: Optional[User] = Depends(get_current_user)):
    require_private_mode("Read-state changes")
    user = _require_auth(user)
    db.query(Bid).filter(Bid.is_new == True, Bid.user_id == user.id).update({"is_new": False})
    db.commit()
    return {"ok": True}


@app.delete("/api/bids/{bid_id}")
def delete_bid(bid_id: str, db: Session = Depends(get_db),
                user: Optional[User] = Depends(get_current_user)):
    require_private_mode("Bid deletion")
    user = _require_auth(user)
    bid = _get_owned_bid(bid_id, db, user)
    db.delete(bid)
    db.commit()
    return {"ok": True}


@app.get("/api/bids/cpo/pending-refunds")
def get_cpo_pending(db: Session = Depends(get_db),
                    user: Optional[User] = Depends(get_current_user)):
    """Bids where CPO should be collected (failed/cancelled but not yet collected)."""
    if PUBLIC_MODE:
        return []
    redact = user is None or db.query(Bid).filter(Bid.user_id != user.id).count() > 0
    if redact:
        return []
    bids = db.query(Bid).filter(
        Bid.application_status.in_(list(CPO_REFUND_STATUSES)),
        Bid.cpo_refund_collected == False,
        or_(Bid.bid_security_type.ilike("%cpo%"), Bid.bid_security_type.ilike("%bond%")),
    ).all()
    return bids


# ─── Crawler control ─────────────────────────────────────────────────────────

@app.post("/api/crawl/now")
async def crawl_now(background_tasks: BackgroundTasks):
    global _public_last_crawl_started

    if not CRAWL_LOCK.acquire(blocking=False):
        raise HTTPException(409, "A crawl is already running. Please wait for it to finish.")

    if PUBLIC_MODE:
        now = monotonic()
        with _public_crawl_rate_lock:
            elapsed = now - _public_last_crawl_started
            if elapsed < PUBLIC_CRAWL_COOLDOWN_SECONDS:
                CRAWL_LOCK.release()
                retry_after = max(1, int(PUBLIC_CRAWL_COOLDOWN_SECONDS - elapsed))
                raise HTTPException(429, f"Crawls are limited to once every 15 minutes. Try again in {retry_after} seconds.")
            _public_last_crawl_started = now

    def _run():
        try:
            if PUBLIC_MODE:
                # Public manual crawls must not notify externally or purge older shared records.
                run_all_crawlers(allow_notifications=False, purge_expired=False)
            else:
                run_all_crawlers(notify_callback=notify_new_bids)
                check_reminders(notify_callback=notify_deadline_reminder)
                check_all_links(limit=30)
        finally:
            CRAWL_LOCK.release()

    background_tasks.add_task(_run)
    return {"status": "crawl started", "cooldown_seconds": PUBLIC_CRAWL_COOLDOWN_SECONDS if PUBLIC_MODE else 0}


@app.post("/api/links/check")
async def check_links_now(background_tasks: BackgroundTasks,
                          user: Optional[User] = Depends(get_current_user)):
    """Trigger link health check."""
    require_private_mode("Manual link checking")
    user = require_role(user, ADMIN_ROLES)
    background_tasks.add_task(check_all_links, 100)
    return {"status": "link check started"}


@app.get("/api/crawl/logs")
def get_crawl_logs(db: Session = Depends(get_db), limit: int = 50,
                    user: Optional[User] = Depends(get_current_user)):
    require_private_mode("Crawl logs")
    user = require_role(user, ADMIN_ROLES)
    logs = db.query(CrawlLog).order_by(desc(CrawlLog.started_at)).limit(limit).all()
    return [{
        "id": l.id, "site_id": l.site_id, "site_name": l.site_name,
        "started_at": l.started_at, "finished_at": l.finished_at,
        "status": l.status, "bids_found": l.bids_found,
        "new_bids": l.new_bids, "error_message": l.error_message,
    } for l in logs]


# ─── Settings API ─────────────────────────────────────────────────────────────

@app.get("/api/settings")
def get_settings(user: Optional[User] = Depends(get_current_user)):
    user = require_role(user, ADMIN_ROLES)
    with open(SETTINGS_PATH, encoding="utf-8") as f:
        data = json.load(f)
    for site in data.get("credentials", {}).get("sites", []):
        if site.get("password"):
            site["password"] = "********"
    # mask messaging secrets
    msg = data.get("messaging", {}) or {}
    tg = msg.get("telegram", {}) or {}
    if tg.get("bot_token"):
        tg["bot_token"] = "********"
    wa = msg.get("whatsapp", {}) or {}
    if wa.get("access_token"):
        wa["access_token"] = "********"
    if PUBLIC_MODE:
        # Public shared users do not need private crawler credentials or integrations.
        data.pop("credentials", None)
        data.pop("messaging", None)
    return data


@app.put("/api/settings")
def update_settings(payload: dict,
                    user: Optional[User] = Depends(get_current_user)):
    require_private_mode("Settings changes")
    user = require_role(user, ADMIN_ROLES)
    with open(SETTINGS_PATH, encoding="utf-8") as f:
        current = json.load(f)
    if "credentials" in payload:
        for ns in payload["credentials"].get("sites", []):
            if ns.get("password") in ("********", "?" * 8):
                for os_ in current.get("credentials", {}).get("sites", []):
                    if os_["id"] == ns["id"]:
                        ns["password"] = os_["password"]
                        break
    # preserve masked messaging secrets
    if "messaging" in payload:
        cur_msg = current.get("messaging", {}) or {}
        new_msg = payload.get("messaging", {}) or {}
        cur_tg = cur_msg.get("telegram", {}) or {}
        new_tg = new_msg.get("telegram", {}) or {}
        if new_tg.get("bot_token") in ("********", "") and cur_tg.get("bot_token"):
            # empty means keep? no - only mask means keep
            pass
        if new_tg.get("bot_token") == "********":
            new_tg["bot_token"] = cur_tg.get("bot_token", "")
        cur_wa = cur_msg.get("whatsapp", {}) or {}
        new_wa = new_msg.get("whatsapp", {}) or {}
        if new_wa.get("access_token") == "********":
            new_wa["access_token"] = cur_wa.get("access_token", "")
        payload["messaging"] = {"telegram": new_tg, "whatsapp": new_wa}
    current.update(payload)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(current, f, indent=2, ensure_ascii=False)
    new_hours = payload.get("crawler", {}).get("interval_hours")
    if new_hours:
        update_interval(int(new_hours))
    return {"ok": True}


@app.get("/api/messaging/settings")
def get_messaging_settings_api():
    settings = get_messaging_settings()
    if PUBLIC_MODE:
        return {
            "telegram": {"enabled": False},
            "whatsapp": {"enabled": False, "mode": "link"},
        }
    tg = settings.get("telegram", {})
    wa = settings.get("whatsapp", {})
    if tg.get("bot_token"):
        tg["bot_token"] = "********"
    if wa.get("access_token"):
        wa["access_token"] = "********"
    return settings


@app.post("/api/share/telegram")
def share_telegram(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
    search: str = Query(""),
    category: str = Query(""),
    site: str = Query(""),
    app_status: str = Query(""),
    sort_by: str = Query("deadline"),
    sort_dir: str = Query("asc"),
    days: int = Query(0),
    deadline_from: str = Query(""),
    deadline_to: str = Query(""),
    show_expired: bool = Query(True),
    hide_dead_links: bool = Query(False),
):
    """Generate the Excel export and send it to configured Telegram chat."""
    require_private_mode("Telegram sharing")
    user = require_role(user, ADMIN_ROLES)
    resp = export_bids_excel(db=db, user=user, search=search, category=category, site=site, app_status=app_status,
                             sort_by=sort_by, sort_dir=sort_dir, days=days, deadline_from=deadline_from,
                             deadline_to=deadline_to, show_expired=show_expired, hide_dead_links=hide_dead_links)
    body = b""
    if hasattr(resp, "body_iterator"):
        for chunk in resp.body_iterator:
            body += chunk if isinstance(chunk, (bytes, bytearray)) else str(chunk).encode()
    if not body:
        body = getattr(resp, "body", b"") or b""
    if not body:
        raise HTTPException(500, "Failed to generate Excel")
    filename = f"bidscouter_garment_bids_{datetime.utcnow().strftime('%Y-%m-%d')}.xlsx"
    summary = build_bids_report_summary(db, days=days, show_expired=show_expired,
                                        deadline_from=deadline_from, deadline_to=deadline_to)
    caption = summary[:900]
    result = send_telegram_document(body, filename, caption=caption)
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("error")))
    return {"ok": True, "message": "Excel sent to Telegram"}


@app.post("/api/share/whatsapp")
def share_whatsapp(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
    days: int = Query(0),
    deadline_from: str = Query(""),
    deadline_to: str = Query(""),
    show_expired: bool = Query(False),
):
    """Build a WhatsApp share link (and optionally send via Cloud API if configured)."""
    require_private_mode("WhatsApp sharing")
    user = require_role(user, ADMIN_ROLES)
    cfg = get_messaging_settings().get("whatsapp", {})
    summary = build_bids_report_summary(db, days=days, show_expired=show_expired,
                                        deadline_from=deadline_from, deadline_to=deadline_to)
    to = (cfg.get("to") or "").strip()
    link = build_whatsapp_link(summary, to=to)
    result = {"ok": True, "link": link, "mode": cfg.get("mode", "link")}
    # If cloud mode is configured and enabled, also send message
    if cfg.get("enabled") and cfg.get("mode") == "cloud":
        sent = send_whatsapp_cloud_message(summary, to=to)
        result["cloud_send"] = sent
        if not sent.get("ok"):
            # still return link as fallback
            result["warning"] = sent.get("error")
    return result


@app.post("/api/report/telegram-summary")
def report_telegram_summary(
    db: Session = Depends(get_db),
    user: Optional[User] = Depends(get_current_user),
    days: int = Query(0),
    deadline_from: str = Query(""),
    deadline_to: str = Query(""),
    show_expired: bool = Query(False),
):
    """Send a text summary report to Telegram."""
    require_private_mode("Telegram reports")
    user = require_role(user, ADMIN_ROLES)
    summary = build_bids_report_summary(db, days=days, show_expired=show_expired,
                                        deadline_from=deadline_from, deadline_to=deadline_to)
    result = send_telegram_message(summary)
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("error")))
    return {"ok": True, "message": "Summary sent to Telegram"}


@app.get("/api/meta/statuses")
def get_statuses():
    return {"statuses": APPLICATION_STATUSES}
