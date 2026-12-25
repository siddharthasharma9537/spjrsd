from fastapi import FastAPI, APIRouter, BackgroundTasks, HTTPException, Depends, Query, UploadFile, File, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
import json
import os
import io
import re
import asyncio
import calendar
import logging
from urllib.parse import urlencode
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List, Optional
import uuid
import secrets
import hashlib
import hmac
import time
import bcrypt
import jwt
import requests
import pandas as pd
from pymongo import UpdateOne
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from app.routes import volunteer
from app.database.db import db
from app.routes import contact
from app.routes import whatsapp
from app.routes import chat
from app.services import blessings
from app.services import syndication

IST = ZoneInfo("Asia/Kolkata")

# ===== FILE INDEX =====
# 1. Setup & DB
# 2. Security
# 3. Models
# 4. Auth
# 5. Sevas
# 6. Slots
# 7. Bookings
# 8. Donations
# 9. Accommodation
# 10. News & Gallery
# 11. Admin
# 12. Volunteer / Newsletter / Contact
# 13. Visitor Stats
# 14. Live Streams
# 15. Panchangam
# 16. Live Blog
# 17. Seed & Root
# ======================

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

JWT_SECRET = os.environ.get('JWT_SECRET')
if not JWT_SECRET:
    raise ValueError('JWT_SECRET is not set in environment variables')

# OTP login and admin alerts: MSG91 for SMS/Email, direct Meta WhatsApp Cloud API for WhatsApp.
MSG91_AUTH_KEY = os.environ.get('MSG91_AUTH_KEY')
MSG91_EMAIL_DOMAIN = os.environ.get('MSG91_EMAIL_DOMAIN')
MSG91_EMAIL_FROM = os.environ.get('MSG91_EMAIL_FROM')
# Generic template with {{subject}} and {{message}} variables, created once in the MSG91 dashboard.
MSG91_EMAIL_TEMPLATE_SLUG = os.environ.get('MSG91_EMAIL_TEMPLATE_SLUG', 'spjrsd_generic_transactional')
WHATSAPP_TOKEN = os.environ.get('WHATSAPP_TOKEN')
WHATSAPP_PHONE_NUMBER_ID = os.environ.get('WHATSAPP_PHONE_NUMBER_ID')
# Must match the name of an approved Meta "authentication" category template.
WHATSAPP_OTP_TEMPLATE_NAME = os.environ.get('WHATSAPP_OTP_TEMPLATE_NAME', 'otp_verification')
OTP_TTL_MINUTES = 5
# Shared secret for the external scheduler (GitHub Actions) that triggers the
# weekly panchangam digest - no browser session exists to hold an admin JWT.
CRON_SECRET = os.environ.get('CRON_SECRET')
# Shared secret gating POST /seed - it creates the very first EO account
# (before any admin login exists to protect it with), so it can't require an
# admin JWT the way every other admin route does. Leaving it unset disables
# the endpoint entirely rather than falling back to no protection.
SEED_SECRET = os.environ.get('SEED_SECRET')
# OAuth 2.0 Client ID from Google Cloud Console (APIs & Services > Credentials),
# with the site's origin added under "Authorized JavaScript origins". Devotee
# Google Sign-In is inactive until this is set.
GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID')

app = FastAPI()
origins = [
    "https://cheruvugattu.online",
    "https://www.cheruvugattu.online",
]
# Local development only (e.g. http://localhost:3000); unset in production.
origins += [o.strip() for o in os.environ.get("CORS_EXTRA_ORIGINS", "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
api_router = APIRouter(prefix="/api")

# Capability manifest for the SoHum/Vani API contract (see
# github.com/SoHum-Digital-Services/sohum-contracts,
# docs/SOHUM_VANI_CONTRACT.md) -- lets a cross-product assistant discover
# this API's actions without hardcoding them.
#
# book_seva is listed with status "blocked_on_auth" and no live
# propose/confirm endpoints -- it's documentation of the intended design,
# not a callable action yet. POST /api/bookings requires an authenticated
# devotee (get_current_devotee, a Darshan-issued JWT); there's no SoHum-
# wide shared identity yet, so Vani has no way to obtain a given person's
# Darshan session to book on their behalf. Design, once unblocked: propose
# returns the seva/slot summary plus the UPI payment details (this temple
# uses manual UPI payment reconciled by staff, not a gateway -- the
# website's own booking flow already marks payment_status "Paid" on
# submission without verifying the transfer landed, so confirm would
# inherit that same trust level, not a new one) with
# requires_payment_confirmation=true and explicit text that payment is
# not verified automatically; confirm calls the existing POST
# /api/bookings, inheriting its slot-quota race protection for free.
DARSHAN_MANIFEST = {
    "product": "darshan",
    "version": "1.0",
    "actions": [
        {
            "name": "list_sevas",
            "kind": "read",
            "description": "List sevas offered by the temple",
            "method": "GET",
            "path": "/api/sevas",
            "params": {
                "active_only": "boolean (optional, default true)",
                "paroksha": "boolean (optional) -- filter to remote/proxy-performable sevas",
            },
        },
        {
            "name": "get_seva",
            "kind": "read",
            "description": "Get a single seva's details (price, duration, prasadam entitlement, etc.)",
            "method": "GET",
            "path": "/api/sevas/{seva_id}",
            "params": {"seva_id": "string"},
        },
        {
            "name": "list_schedule_slots",
            "kind": "read",
            "description": "List schedule slots, optionally filtered by seva or day profile",
            "method": "GET",
            "path": "/api/schedule-slots",
            "params": {
                "seva_id": "string (optional)",
                "profile_id": "string (optional)",
            },
        },
        {
            "name": "get_available_slots",
            "kind": "read",
            "description": "Get open (non-full) slots for a seva on a given date",
            "method": "GET",
            "path": "/api/slots/available",
            "params": {"seva_id": "string", "date": "string (YYYY-MM-DD)"},
        },
        {
            "name": "book_seva",
            "kind": "write",
            "status": "blocked_on_auth",
            "blocked_reason": (
                "Requires an authenticated devotee (Darshan-issued JWT via "
                "get_current_devotee). No SoHum-wide shared identity exists "
                "yet for Vani to obtain a given person's Darshan session. "
                "Not callable until that's resolved."
            ),
            "description": "Book a seva for a devotee at a specific slot",
            "propose": {"method": "POST", "path": "/api/bookings/propose"},
            "confirm": {"method": "POST", "path": "/api/bookings/confirm"},
            "params": {
                "seva_id": "string",
                "slot_id": "string",
                "for_date": "string (YYYY-MM-DD)",
                "number_of_persons": "integer (optional, default 1)",
                "gotram": "string",
                "is_paroksha": "boolean (optional, default false)",
                "nakshatra": "string (optional)",
                "rashi": "string (optional)",
            },
            "requires_payment_confirmation": True,
        },
    ],
}


@api_router.get("/manifest")
async def manifest() -> dict:
    return DARSHAN_MANIFEST


security = HTTPBearer(auto_error=False)

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# hash_password/verify_password below are plain sha256 - fine for their
# actual uses here (a short-TTL, attempt-limited OTP code, and a 32-byte
# random URL-safe token that's already unguessable on its own), but NOT
# appropriate for real login passwords: no salt, and sha256 is fast, so a
# leaked password_hash column would be crackable at scale. hash_pw/verify_pw
# below use bcrypt (salted, deliberately slow) for actual password storage -
# devotee and admin login only. Kept as separate functions rather than
# changing these, since bcrypt truncates at 72 bytes and its random salting
# would break the whatsapp.py registration flow's confirm-password equality
# check, neither of which apply to those two other use cases.

def hash_password(pw: str) -> str:
    return hashlib.sha256(pw.encode()).hexdigest()

def verify_password(pw: str, hashed: str) -> bool:
    return hash_password(pw) == hashed

def hash_pw(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()

def verify_pw(pw: str, hashed: str) -> bool:
    """Verifies a login password against its stored hash. Accepts both a
    bcrypt hash (current) and a legacy plain-sha256 hexdigest (every
    password_hash created before this migration) - callers that get a
    successful legacy-format verify are expected to re-hash and save the
    password with hash_pw() immediately after, so each account upgrades the
    moment its owner next logs in rather than needing a bulk migration
    (impossible anyway - the plaintext isn't available to rehash offline)."""
    if hashed.startswith(("$2a$", "$2b$", "$2y$")):
        try:
            return bcrypt.checkpw(pw.encode(), hashed.encode())
        except ValueError:
            return False
    return hash_password(pw) == hashed

def is_legacy_hash(hashed: str) -> bool:
    return not hashed.startswith(("$2a$", "$2b$", "$2y$"))

def generate_otp_code() -> str:
    return f"{secrets.randbelow(1000000):06d}"

# These four all call out to a third-party API via the blocking `requests`
# library. Wrapped in asyncio.to_thread so that blocking call runs off the
# event loop's thread - otherwise, on this single-worker backend, one
# devotee's OTP/email request would freeze every other in-flight request
# (bookings, page loads, everything) for the full round trip.

async def send_sms_otp(mobile: str, code: str):
    if not MSG91_AUTH_KEY:
        raise HTTPException(status_code=500, detail="SMS OTP is not configured (missing MSG91_AUTH_KEY)")
    resp = await asyncio.to_thread(
        requests.post,
        "https://api.msg91.com/api/v5/otp",
        params={"otp": code, "mobile": f"91{mobile}", "authkey": MSG91_AUTH_KEY},
        timeout=15,
    )
    if resp.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"MSG91 SMS error ({resp.status_code}): {resp.text}")

async def send_email_via_msg91(recipients: list, subject: str, message: str):
    """recipients: list of {"email": ...} dicts. Uses the shared generic template
    (subject/message as {{variables}}), so no per-use-case template is needed."""
    if not MSG91_AUTH_KEY or not MSG91_EMAIL_DOMAIN or not MSG91_EMAIL_FROM:
        raise HTTPException(status_code=500, detail="Email is not configured (missing MSG91_AUTH_KEY/MSG91_EMAIL_DOMAIN/MSG91_EMAIL_FROM)")
    resp = await asyncio.to_thread(
        requests.post,
        "https://control.msg91.com/api/v5/email/send",
        headers={"authkey": MSG91_AUTH_KEY, "Content-Type": "application/json"},
        json={
            "recipients": [
                {"to": [{"email": r["email"]}], "variables": {"subject": subject, "message": message}}
                for r in recipients
            ],
            "from": {"email": MSG91_EMAIL_FROM, "name": "Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam"},
            "domain": MSG91_EMAIL_DOMAIN,
            "template_id": MSG91_EMAIL_TEMPLATE_SLUG,
        },
        timeout=15,
    )
    if resp.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"MSG91 Email error ({resp.status_code}): {resp.text}")

async def send_email_otp(email: str, code: str):
    # Used to call MSG91's "global_otp" template directly, on the assumption
    # it was pre-approved and needed no setup - live testing (2026-09-09)
    # showed that's not true for this account: MSG91's API returns 200 but
    # nothing is ever delivered. Switched to send_email_via_msg91's own
    # generic template instead, which IS confirmed working (it's what
    # delivers the email-verification link on registration).
    await send_email_via_msg91(
        [{"email": email}],
        subject="Your password reset code",
        message=(
            f"Namaste,\n\nYour password reset code is: {code}\n\n"
            f"This code expires in {OTP_TTL_MINUTES} minutes. If you didn't request this, "
            "you can safely ignore this email."
        ),
    )

async def send_whatsapp_otp(mobile: str, code: str):
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        raise HTTPException(status_code=500, detail="WhatsApp OTP is not configured (missing WHATSAPP_TOKEN/WHATSAPP_PHONE_NUMBER_ID)")
    resp = await asyncio.to_thread(
        requests.post,
        f"https://graph.facebook.com/v18.0/{WHATSAPP_PHONE_NUMBER_ID}/messages",
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}", "Content-Type": "application/json"},
        json={
            "messaging_product": "whatsapp",
            "to": f"91{mobile}",
            "type": "template",
            "template": {
                "name": WHATSAPP_OTP_TEMPLATE_NAME,
                "language": {"code": "en"},
                "components": [
                    {"type": "body", "parameters": [{"type": "text", "text": code}]},
                ],
            },
        },
        timeout=15,
    )
    if resp.status_code >= 300:
        raise HTTPException(status_code=502, detail=f"WhatsApp OTP error ({resp.status_code}): {resp.text}")

def create_token(payload: dict, hours: int = 24) -> str:
    payload["exp"] = datetime.now(timezone.utc) + timedelta(hours=hours)
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")

def decode_token(token: str) -> dict:
    return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])

async def get_current_devotee(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = decode_token(credentials.credentials)
        if payload.get("role") != "devotee":
            raise HTTPException(status_code=403, detail="Not a devotee")
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

async def get_current_admin(credentials: HTTPAuthorizationCredentials = Depends(security)):
    """"Is this any kind of staff member at all" - intentionally not
    permission-specific. Reserved for the couple of endpoints that are the
    same for every role by nature (changing your own password, the
    dashboard's aggregate stats) - everything that touches one resource's
    data uses require_permission(...) instead. Checks role existence
    against the roles collection, not a fixed list, so a role the EO
    creates later (e.g. Accountant) isn't locked out of these either."""
    if not credentials:
        raise HTTPException(status_code=401, detail="Not authenticated")
    try:
        payload = decode_token(credentials.credentials)
        if not await db.roles.find_one({"name": payload.get("role")}):
            raise HTTPException(status_code=403, detail="Not an admin")
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid token")

def require_permission(*permissions: str):
    """Dependency factory: gates an endpoint on a resource:action grant
    (e.g. "bookings:create"), looked up fresh from the role's document on
    every request - see docs/ROLES_AND_PERMISSIONS.md. Given several, any one
    of them is enough. EO (is_superuser) always passes, without needing every
    permission enumerated on its role, so EO can never be accidentally locked
    out as new permissions are added."""
    async def check(credentials: HTTPAuthorizationCredentials = Depends(security)):
        if not credentials:
            raise HTTPException(status_code=401, detail="Not authenticated")
        try:
            payload = decode_token(credentials.credentials)
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token expired")
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid token")
        role = await db.roles.find_one({"name": payload.get("role")}, {"_id": 0})
        if not role:
            raise HTTPException(status_code=403, detail="Role not found")
        granted = role.get("permissions", [])
        if role.get("is_superuser") or any(p in granted for p in permissions):
            return payload
        raise HTTPException(status_code=403, detail=f"Missing permission: {' or '.join(permissions)}")
    return check

def require_superuser():
    """Stricter than require_permission: only EO/SysAdmin (is_superuser
    roles) pass, even if a custom role has been granted bookings:edit.
    Used for actually cancelling a booking - the EO wants that authority
    kept to superusers only, with every other bookings:edit role limited
    to *requesting* a cancellation (see request_booking_cancellation)."""
    async def check(credentials: HTTPAuthorizationCredentials = Depends(security)):
        if not credentials:
            raise HTTPException(status_code=401, detail="Not authenticated")
        try:
            payload = decode_token(credentials.credentials)
        except jwt.ExpiredSignatureError:
            raise HTTPException(status_code=401, detail="Token expired")
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid token")
        role = await db.roles.find_one({"name": payload.get("role")}, {"_id": 0})
        if not role or not role.get("is_superuser"):
            raise HTTPException(status_code=403, detail="Only EO/SysAdmin can do this")
        return payload
    return check

async def get_optional_devotee(credentials: HTTPAuthorizationCredentials = Depends(security)):
    if not credentials:
        return None
    try:
        payload = decode_token(credentials.credentials)
        return payload
    except Exception:
        return None

# --- Pydantic Models ---
class DevoteeLogin(BaseModel):
    identifier: str  # mobile or email
    password: str

class DevoteeUpdate(BaseModel):
    name: Optional[str] = None
    mobile: Optional[str] = None
    email: Optional[str] = None
    gotram: Optional[str] = None

class DevoteePasswordResetSend(BaseModel):
    identifier: str  # mobile or email of an existing devotee
    channel: str  # "sms" | "whatsapp" | "email"

class DevoteePasswordResetVerify(BaseModel):
    identifier: str
    code: str
    new_password: str

class DevoteeRegister(BaseModel):
    # Account is created immediately (not gated behind an OTP) - the devotee
    # is logged in right away and a verification link is emailed separately;
    # create_booking/create_accommodation_booking are what actually require
    # email_verified. SMS is skipped here (needs DLT sender/template
    # registration, not done) and so is WhatsApp's Authentication template
    # (needs Meta business verification, also not done) - email, via MSG91's
    # already-working generic transactional template, is what actually sends.
    name: str
    email: str
    mobile: Optional[str] = ""
    gotram: Optional[str] = ""
    password: str
    subscribe_newsletter: bool = False

class EmailVerificationResend(BaseModel):
    email: str

class DevoteeGoogleAuth(BaseModel):
    credential: str  # Google Identity Services ID token (JWT)

class AdminLogin(BaseModel):
    username: str
    password: str

class AdminChangePassword(BaseModel):
    current_password: str
    new_password: str

# The 2 roles every deployment starts with, both full superusers - one for
# the temple EO, one for whoever administers the system itself. Seeded into
# the `roles` collection at startup (see ensure_system_roles) rather than
# kept as a fixed list here. Both are protected (is_system) since staff
# accounts reference them by name; anything more specific (Cashier, Clerk,
# a future Accountant, ...) is created afterward via /admin/roles rather
# than pre-seeded. See docs/ROLES_AND_PERMISSIONS.md.
SYSTEM_ROLES = [
    {"name": "EO", "permissions": [], "is_superuser": True},
    {"name": "SysAdmin", "permissions": [], "is_superuser": True},
]

class RoleCreate(BaseModel):
    name: str
    permissions: List[str] = []

class RoleUpdate(BaseModel):
    name: Optional[str] = None
    permissions: Optional[List[str]] = None

class StaffCreate(BaseModel):
    name: str
    username: str
    password: str
    role: str
    # Which physical counter (Main Booking Counter, MGBC1, ...) this login
    # sells tickets at - None for office/admin roles (EO, SysAdmin,
    # Accountant) that aren't tied to one. See CounterCreate below.
    counter_id: Optional[str] = None

class StaffUpdate(BaseModel):
    name: Optional[str] = None
    username: Optional[str] = None
    role: Optional[str] = None
    active_flag: Optional[bool] = None
    # "" explicitly unassigns the counter; omitted (None) leaves it
    # unchanged - see the model_dump handling in update_staff.
    counter_id: Optional[str] = None

class CounterCreate(BaseModel):
    name: str

class CounterUpdate(BaseModel):
    name: Optional[str] = None

class StaffPasswordReset(BaseModel):
    password: str

class PrasadamItem(BaseModel):
    name: str
    quantity: int

class SevaCreate(BaseModel):
    name_english: str
    name_telugu: str
    description: Optional[str] = ""
    description_telugu: Optional[str] = ""
    base_price: float
    duration_minutes: int = 30
    is_online_bookable: bool = True
    is_paroksha_available: bool = False
    max_per_slot_default: int = 20
    max_persons_per_ticket: int = 4
    special_instructions: Optional[str] = ""
    location_categories: Optional[List[str]] = []  # "gattupaina", "ammavari" - can be both, or neither ("Other Sevas")
    active_flag: bool = True
    # Free prasadam entitlement for a booking of this seva (e.g. 2 Laddu, 1
    # Pulihora Packet) - redeemed at the Prasadam Counter, not printed as a
    # fixed rule since it varies per seva and the EO needs to change it
    # without a code deploy. prasadam_items is only meaningful when
    # prasadam_eligible is True.
    prasadam_eligible: bool = False
    prasadam_items: List[PrasadamItem] = []

class SevaUpdate(BaseModel):
    name_english: Optional[str] = None
    name_telugu: Optional[str] = None
    description: Optional[str] = None
    description_telugu: Optional[str] = None
    base_price: Optional[float] = None
    duration_minutes: Optional[int] = None
    is_online_bookable: Optional[bool] = None
    is_paroksha_available: Optional[bool] = None
    max_per_slot_default: Optional[int] = None
    max_persons_per_ticket: Optional[int] = None
    special_instructions: Optional[str] = None
    location_categories: Optional[List[str]] = None
    active_flag: Optional[bool] = None
    prasadam_eligible: Optional[bool] = None
    prasadam_items: Optional[List[PrasadamItem]] = None

class DayProfileCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    is_special_day_flag: bool = False

class DayProfileUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    is_special_day_flag: Optional[bool] = None

class SlotCreate(BaseModel):
    seva_id: str
    profile_id: str
    date: Optional[str] = None
    start_time: str
    end_time: str
    max_bookings: int = 20
    online_quota: int = 10
    counter_quota: int = 10

class SlotUpdate(BaseModel):
    seva_id: Optional[str] = None
    profile_id: Optional[str] = None
    date: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    max_bookings: Optional[int] = None
    online_quota: Optional[int] = None
    counter_quota: Optional[int] = None

class BookingCreate(BaseModel):
    seva_id: str
    slot_id: str
    for_date: str
    number_of_persons: int = 1
    gotram: str
    is_paroksha: bool = False
    nakshatra: Optional[str] = ""
    rashi: Optional[str] = ""

class BookingStatusUpdate(BaseModel):
    status: str

class CancellationRequestCreate(BaseModel):
    reason: str

class CancellationReview(BaseModel):
    note: Optional[str] = ""

class TicketScan(BaseModel):
    booking_number: str
    # Set when completing from a row on the Bookings screen: the scanned or
    # typed number must belong to that row's booking.
    booking_id: Optional[str] = None

class CounterBookingCreate(BaseModel):
    seva_id: str
    slot_id: str
    for_date: str
    number_of_persons: int = 1
    devotee_name: str
    devotee_mobile: str
    gotram: str = ""
    nakshatra: Optional[str] = ""
    rashi: Optional[str] = ""
    payment_method: str  # "cash" | "card" | "upi_counter"

class DonationCreate(BaseModel):
    donation_type: str  # e-Hundi, AnnaPrasadam
    amount: float
    donor_name: str
    donor_mobile: str
    donor_email: Optional[str] = ""
    donor_gotram: Optional[str] = ""
    message: Optional[str] = ""
    is_anonymous: bool = False

class AccommodationCreate(BaseModel):
    name: str
    name_telugu: Optional[str] = ""
    description: Optional[str] = ""
    description_telugu: Optional[str] = ""
    room_type: str  # AC, Non-AC, Cottage, Guest House, Dormitory
    capacity: int = 2
    price_per_day: float
    amenities: Optional[str] = ""
    total_rooms: int = 10
    active_flag: bool = True

class AccommodationUpdate(BaseModel):
    name: Optional[str] = None
    name_telugu: Optional[str] = None
    description: Optional[str] = None
    description_telugu: Optional[str] = None
    room_type: Optional[str] = None
    capacity: Optional[int] = None
    price_per_day: Optional[float] = None
    amenities: Optional[str] = None
    total_rooms: Optional[int] = None
    active_flag: Optional[bool] = None

class AccommodationBookingCreate(BaseModel):
    accommodation_id: str
    check_in_date: str
    check_out_date: str
    num_rooms: int = 1
    num_guests: int = 1
    special_requests: Optional[str] = ""

class NewsCreate(BaseModel):
    title: str
    title_telugu: Optional[str] = ""
    content: str
    content_telugu: Optional[str] = ""
    is_important: bool = False
    active_flag: bool = True
    # The date this announcement is ABOUT (e.g. a festival day), not when it was
    # posted. Once this date is in the past, the item is auto-excluded from the
    # public news list and the weekly digest even if active_flag is still true -
    # so a "Tomorrow is the main day" announcement can't outlive its own event.
    event_date: Optional[str] = None
    # Per-post choice of which outside channels to mirror to. Not stored on the
    # news item - they only steer the one-off syndication at creation time.
    post_to_google: bool = True
    post_to_facebook: bool = True

class NewsUpdate(BaseModel):
    title: Optional[str] = None
    title_telugu: Optional[str] = None
    content: Optional[str] = None
    content_telugu: Optional[str] = None
    is_important: Optional[bool] = None
    active_flag: Optional[bool] = None
    event_date: Optional[str] = None

class GalleryCreate(BaseModel):
    title: str
    image_url: str
    category: Optional[str] = "Temple"
    active_flag: bool = True

class GalleryUpdate(BaseModel):
    title: Optional[str] = None
    image_url: Optional[str] = None
    category: Optional[str] = None
    active_flag: Optional[bool] = None

class StotramCreate(BaseModel):
    title: str
    title_telugu: str
    text_telugu: str = ""
    deity: Optional[str] = "Shiva"
    # Set when the stotram accompanies a particular seva, so a devotee can read
    # along with what is being chanted. Ordering is curated, not chronological.
    seva_id: Optional[str] = None
    display_order: int = 0
    active_flag: bool = True
    # Auto-derived from title if left blank - see slugify_stotram_title().
    slug: Optional[str] = None

class StotramUpdate(BaseModel):
    title: Optional[str] = None
    title_telugu: Optional[str] = None
    text_telugu: Optional[str] = None
    deity: Optional[str] = None
    seva_id: Optional[str] = None
    display_order: Optional[int] = None
    slug: Optional[str] = None
    active_flag: Optional[bool] = None

class DonationReceiptRequest(BaseModel):
    donation_id: str

class VolunteerRegister(BaseModel):
    name: str
    mobile: str
    email: Optional[str] = ""
    city: Optional[str] = ""
    skills: Optional[str] = ""
    availability: Optional[str] = ""
    message: Optional[str] = ""

class NewsletterSubscribe(BaseModel):
    email: str

class NewsletterAlert(BaseModel):
    subject: str
    message: str

class AdminSendEmail(BaseModel):
    to: str
    subject: str
    message: str

class AashirvachanamCreate(BaseModel):
    name: str
    email: str
    occasion_type: str  # "Birthday" | "Wedding Anniversary"
    date: str  # YYYY-MM-DD

class FamilyMemberCreate(BaseModel):
    name: str
    relation: str  # e.g. "Spouse", "Son", "Daughter", "Father", "Mother", "Sibling", "Other"
    occasion_type: str  # "Birthday" | "Wedding Anniversary"
    date: str  # YYYY-MM-DD

class ContactMessage(BaseModel):
    name: str
    email: str
    mobile: Optional[str] = ""
    subject: str
    message: str

class ReviewDraftUpdate(BaseModel):
    draft_reply: str

class PanchangamCreate(BaseModel):
    date: str  # YYYY-MM-DD
    vaaram: Optional[str] = ""
    vaaram_telugu: Optional[str] = ""
    masa: Optional[str] = ""
    masa_telugu: Optional[str] = ""
    paksha: Optional[str] = ""
    paksha_telugu: Optional[str] = ""
    tithi: str
    tithi_telugu: Optional[str] = ""
    tithi_timing: Optional[str] = ""
    nakshatra: str
    nakshatra_telugu: Optional[str] = ""
    nakshatra_timing: Optional[str] = ""
    yoga: Optional[str] = ""
    yoga_telugu: Optional[str] = ""
    karana: Optional[str] = ""
    karana_telugu: Optional[str] = ""
    sunrise: Optional[str] = ""
    sunset: Optional[str] = ""
    rahu_kalam: Optional[str] = ""
    yamagandam: Optional[str] = ""
    gulika_kalam: Optional[str] = ""
    abhijit_muhurtam: Optional[str] = ""
    varjyam: Optional[str] = ""
    durmuhurtham: Optional[str] = ""
    special_note: Optional[str] = ""
    special_note_telugu: Optional[str] = ""

class PanchangamUpdate(BaseModel):
    vaaram: Optional[str] = None
    vaaram_telugu: Optional[str] = None
    masa: Optional[str] = None
    masa_telugu: Optional[str] = None
    paksha: Optional[str] = None
    paksha_telugu: Optional[str] = None
    tithi: Optional[str] = None
    tithi_telugu: Optional[str] = None
    tithi_timing: Optional[str] = None
    nakshatra: Optional[str] = None
    nakshatra_telugu: Optional[str] = None
    nakshatra_timing: Optional[str] = None
    yoga: Optional[str] = None
    yoga_telugu: Optional[str] = None
    karana: Optional[str] = None
    karana_telugu: Optional[str] = None
    sunrise: Optional[str] = None
    sunset: Optional[str] = None
    rahu_kalam: Optional[str] = None
    yamagandam: Optional[str] = None
    gulika_kalam: Optional[str] = None
    abhijit_muhurtam: Optional[str] = None
    varjyam: Optional[str] = None
    durmuhurtham: Optional[str] = None
    special_note: Optional[str] = None
    special_note_telugu: Optional[str] = None

class LiveBlogPostCreate(BaseModel):
    event_name: str
    event_name_telugu: Optional[str] = ""
    title: str
    title_telugu: Optional[str] = ""
    content: str
    content_telugu: Optional[str] = ""
    image_url: Optional[str] = ""
    is_pinned: bool = False
    active_flag: bool = True
    also_show_in_ticker: bool = False
    # "publish" (now), "schedule" (needs publish_at) or "draft" (saved, hidden, not shared).
    mode: str = "publish"
    # ISO date-time with timezone. With mode="publish" a future value still
    # schedules the post, for clients that predate `mode`.
    publish_at: Optional[str] = None
    post_to_facebook: bool = True
    post_to_google: bool = True
    post_to_instagram: bool = True
    # Staff-only: never returned by the public API or mirrored anywhere.
    note: Optional[str] = ""

class LiveBlogPostUpdate(BaseModel):
    event_name: Optional[str] = None
    event_name_telugu: Optional[str] = None
    title: Optional[str] = None
    title_telugu: Optional[str] = None
    content: Optional[str] = None
    content_telugu: Optional[str] = None
    image_url: Optional[str] = None
    is_pinned: Optional[bool] = None
    active_flag: Optional[bool] = None
    also_show_in_ticker: Optional[bool] = None
    post_to_facebook: Optional[bool] = None
    post_to_google: Optional[bool] = None
    post_to_instagram: Optional[bool] = None
    note: Optional[str] = None

class LiveBlogSchedule(BaseModel):
    publish_at: str

# ==================== AUTH ROUTES ====================
async def _find_devotee_by_identifier(identifier: str):
    identifier = identifier.strip()
    return await db.devotees.find_one(
        {"$or": [{"mobile": identifier}, {"email": {"$regex": f"^{re.escape(identifier)}$", "$options": "i"}}]},
        {"_id": 0},
    )

@api_router.post("/auth/devotee/login")
async def devotee_login(data: DevoteeLogin):
    devotee = await _find_devotee_by_identifier(data.identifier)
    stored_hash = devotee.get("password_hash", "") if devotee else ""
    if not devotee or not verify_pw(data.password, stored_hash):
        raise HTTPException(status_code=401, detail="Invalid mobile/email or password")
    update = {"last_login_at": datetime.now(timezone.utc).isoformat()}
    if is_legacy_hash(stored_hash):
        update["password_hash"] = hash_pw(data.password)
    await db.devotees.update_one({"id": devotee["id"]}, {"$set": update})
    token = create_token({"sub": devotee["id"], "name": devotee["name"], "mobile": devotee["mobile"], "role": "devotee"})
    return {"token": token, "devotee": {k: v for k, v in devotee.items() if k not in ["_id", "password_hash"]}}

@api_router.post("/auth/devotee/password-reset/send-otp")
async def devotee_password_reset_send_otp(data: DevoteePasswordResetSend):
    if data.channel not in ("sms", "whatsapp", "email"):
        raise HTTPException(status_code=400, detail="channel must be one of: sms, whatsapp, email")
    devotee = await _find_devotee_by_identifier(data.identifier)
    if not devotee:
        raise HTTPException(status_code=404, detail="No devotee account found with that mobile number or email")
    if data.channel == "email" and not devotee.get("email"):
        raise HTTPException(status_code=400, detail="This account has no email on file to receive an OTP")
    if not devotee.get("mobile") and data.channel in ("sms", "whatsapp"):
        raise HTTPException(status_code=400, detail="This account has no mobile number on file for that channel")

    code = generate_otp_code()
    # OTP always goes to the ACCOUNT's own registered mobile/email, never to
    # whatever contact info the requester typed as the identifier.
    await db.otp_codes.update_one(
        {"mobile": devotee["mobile"] or devotee["id"]},
        {"$set": {
            "mobile": devotee["mobile"] or devotee["id"],
            "code_hash": hash_password(code),
            "channel": data.channel,
            "purpose": "password_reset",
            "reset_devotee_id": devotee["id"],
            "pending_registration": None,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES)).isoformat(),
            "attempts": 0,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )

    if data.channel == "sms":
        await send_sms_otp(devotee["mobile"], code)
    elif data.channel == "whatsapp":
        await send_whatsapp_otp(devotee["mobile"], code)
    elif data.channel == "email":
        await send_email_otp(devotee["email"], code)

    return {"message": "OTP sent", "channel": data.channel}

@api_router.post("/auth/devotee/password-reset/verify")
async def devotee_password_reset_verify(data: DevoteePasswordResetVerify):
    if len(data.new_password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters")
    devotee = await _find_devotee_by_identifier(data.identifier)
    if not devotee:
        raise HTTPException(status_code=404, detail="No devotee account found with that mobile number or email")

    otp_key = devotee["mobile"] or devotee["id"]
    record = await db.otp_codes.find_one({"mobile": otp_key})
    if not record or record.get("purpose") != "password_reset" or record.get("reset_devotee_id") != devotee["id"]:
        raise HTTPException(status_code=400, detail="No OTP was requested for this account")
    if datetime.now(timezone.utc) > datetime.fromisoformat(record["expires_at"]):
        await db.otp_codes.delete_one({"mobile": otp_key})
        raise HTTPException(status_code=400, detail="OTP expired, please request a new one")
    if record.get("attempts", 0) >= 5:
        await db.otp_codes.delete_one({"mobile": otp_key})
        raise HTTPException(status_code=400, detail="Too many attempts, please request a new OTP")
    if hash_password(data.code) != record["code_hash"]:
        await db.otp_codes.update_one({"mobile": otp_key}, {"$inc": {"attempts": 1}})
        raise HTTPException(status_code=400, detail="Incorrect OTP")

    await db.otp_codes.delete_one({"mobile": otp_key})
    await db.devotees.update_one({"id": devotee["id"]}, {"$set": {"password_hash": hash_pw(data.new_password)}})
    return {"message": "Password reset successful"}

EMAIL_VERIFICATION_TTL_HOURS = 24

async def _send_verification_email(email: str, name: str):
    token = secrets.token_urlsafe(32)
    await db.email_verifications.update_one(
        {"email": email},
        {"$set": {
            "email": email,
            "token_hash": hash_password(token),
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=EMAIL_VERIFICATION_TTL_HOURS)).isoformat(),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }},
        upsert=True,
    )
    link = f"https://cheruvugattu.online/verify-email?token={token}"
    await send_email_via_msg91(
        [{"email": email}],
        subject="Verify your email - Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam",
        message=(
            f"Namaste {name},\n\n"
            "Please confirm your email address to finish setting up your devotee account "
            f"and unlock seva/accommodation booking:\n{link}\n\n"
            f"This link expires in {EMAIL_VERIFICATION_TTL_HOURS} hours."
        ),
    )

async def _send_welcome_email(email: str, name: str):
    # Best-effort only - a failure here must not block registration, unlike
    # _send_verification_email which is load-bearing (no verify link means
    # the account can never unlock booking).
    try:
        await send_email_via_msg91(
            [{"email": email}],
            subject="Welcome to the Sri Parvathi Jadala Ramalingeshwara Swamy Devotee Family",
            message=(
                f"Namaste {name},\n\n"
                "Welcome to the devotee family of Sri Parvathi Jadala Ramalingeshwara Swamy "
                "Devasthanam, Cheruvugattu. Your account is now set up.\n\n"
                "With your devotee account, you can:\n"
                "- Book sevas and poojas online in advance\n"
                "- Reserve accommodation for your temple visit\n"
                "- Track all your bookings and pull up digital tickets anytime from My Bookings\n"
                "- Get instant digital receipts for your donations\n"
                "- Save your family members' birthdays and anniversaries under My Family for timely reminders\n"
                "- Chat with our WhatsApp assistant (Telugu/English) for seva info, timings, and quick bookings\n"
                "- Ask our website chat assistant any question about the temple\n"
                "- Read the temple's Sthala Puranam and history, check the Panchangam, and browse our Stotrams library\n"
                "- Stay updated with temple news, festival announcements, and Live Blog updates\n"
                "- Watch Live TV darshan and browse our photo and video gallery\n\n"
                "Om Namo Bhagavate Ramalingaya\n\n"
                "Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam"
            ),
        )
    except HTTPException:
        pass

async def _register_devotee(data: DevoteeRegister) -> dict:
    """Shared by the web /auth/devotee/register route and the WhatsApp
    registration chat flow (see routes/whatsapp.py), so both create the same
    shape of record and go through the same email-verification step. Raises
    ValueError (translated by each caller into its own error format) if the
    email is already registered."""
    if await db.devotees.find_one({"email": data.email}, {"_id": 0}):
        raise ValueError("An account with this email already exists. Sign in instead.")
    if len(data.password) < 4:
        raise ValueError("Password must be at least 4 characters")

    devotee = {
        "id": str(uuid.uuid4()), "name": data.name, "mobile": data.mobile or "",
        "email": data.email, "gotram": data.gotram or "",
        "password_hash": hash_pw(data.password),
        "email_verified": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "last_login_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.devotees.insert_one(devotee)

    if data.subscribe_newsletter and not await db.newsletter.find_one({"email": data.email}):
        await db.newsletter.insert_one({"id": str(uuid.uuid4()), "email": data.email, "subscribed_at": datetime.now(timezone.utc).isoformat()})

    await _send_verification_email(data.email, data.name)
    await _send_welcome_email(data.email, data.name)

    return devotee

@api_router.post("/auth/devotee/register")
async def devotee_register(data: DevoteeRegister):
    try:
        devotee = await _register_devotee(data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    token = create_token({"sub": devotee["id"], "name": devotee["name"], "mobile": devotee["mobile"], "role": "devotee"})
    return {"token": token, "devotee": {k: v for k, v in devotee.items() if k not in ["_id", "password_hash"]}}

@api_router.get("/auth/devotee/verify-email")
async def devotee_verify_email(token: str):
    # Deliberately idempotent - not deleted on success, only ever replaced by
    # a fresh resend. A duplicate request for the same still-valid link (a
    # browser retry, a double-fired effect, opening the link twice) must
    # succeed again rather than 400 just because the first request already
    # consumed it.
    record = await db.email_verifications.find_one({"token_hash": hash_password(token)})
    if not record:
        raise HTTPException(status_code=400, detail="This verification link is invalid. Request a new one.")
    if datetime.now(timezone.utc) > datetime.fromisoformat(record["expires_at"]):
        await db.email_verifications.delete_one({"email": record["email"]})
        raise HTTPException(status_code=400, detail="This verification link has expired. Request a new one.")

    await db.devotees.update_one({"email": record["email"]}, {"$set": {"email_verified": True}})
    return {"message": "Email verified"}

@api_router.post("/auth/devotee/resend-verification")
async def devotee_resend_verification(data: EmailVerificationResend):
    devotee = await db.devotees.find_one({"email": data.email}, {"_id": 0})
    if not devotee:
        raise HTTPException(status_code=404, detail="No account found with this email")
    if devotee.get("email_verified"):
        return {"message": "This email is already verified"}
    await _send_verification_email(data.email, devotee.get("name", ""))
    return {"message": "Verification email sent"}

@api_router.post("/auth/devotee/google")
async def devotee_google_auth(data: DevoteeGoogleAuth):
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=503, detail="Google Sign-In is not configured")
    resp = await asyncio.to_thread(
        requests.get, "https://oauth2.googleapis.com/tokeninfo", params={"id_token": data.credential}, timeout=15
    )
    if resp.status_code >= 300:
        raise HTTPException(status_code=401, detail="Invalid Google credential")
    info = resp.json()
    if info.get("aud") != GOOGLE_CLIENT_ID:
        raise HTTPException(status_code=401, detail="Google credential was not issued for this site")
    email = (info.get("email") or "").strip().lower()
    if not email or info.get("email_verified") not in ("true", True):
        raise HTTPException(status_code=401, detail="Google account has no verified email")
    google_sub = info.get("sub", "")
    name = info.get("name") or email.split("@")[0]

    now = datetime.now(timezone.utc).isoformat()
    # A Google identity (sub) we have already linked is trusted on its own.
    devotee = await db.devotees.find_one({"google_sub": google_sub}, {"_id": 0})
    if devotee:
        update = {"last_login_at": now}
        # Accounts this route created before it set email_verified would
        # otherwise stay unable to book. Google has just vouched for this
        # address, so it is only safe to mark verified if it is the account's own.
        if (devotee.get("email") or "").strip().lower() == email:
            update["email_verified"] = True
        await db.devotees.update_one({"id": devotee["id"]}, {"$set": update})
        devotee.update(update)
    else:
        existing = await db.devotees.find_one({"email": email}, {"_id": 0})
        if existing:
            # Password registration logs people in before the address is
            # verified, so anyone can register someone else's e-mail with a
            # password of their own. Only link Google to an account whose
            # e-mail was actually verified, or the real owner would be signed
            # into the account of whoever registered it first. (Deliberately
            # no verification mail from here: that would steer the real owner
            # into verifying the squatter's account.)
            if not existing.get("email_verified"):
                raise HTTPException(status_code=409, detail="An account with this email already exists but its email was never verified, so Google sign-in cannot be linked to it. Verify that account's email first (you can request a new link on the verification page), or ask the temple office for help.")
            update = {"last_login_at": now, "google_sub": google_sub}
            await db.devotees.update_one({"id": existing["id"]}, {"$set": update})
            existing.update(update)
            devotee = existing
        else:
            devotee = {
                "id": str(uuid.uuid4()), "name": name, "mobile": "", "email": email, "gotram": "",
                "google_sub": google_sub,
                # Google already verified this address (checked above), and
                # booking refuses any devotee without it.
                "email_verified": True,
                "created_at": now, "last_login_at": now,
            }
            await db.devotees.insert_one(devotee)
            await _send_welcome_email(email, name)

    token = create_token({"sub": devotee["id"], "name": devotee["name"], "mobile": devotee.get("mobile", ""), "role": "devotee"})
    return {"token": token, "devotee": {k: v for k, v in devotee.items() if k not in ["_id", "password_hash"]}}

@api_router.post("/auth/admin/login")
async def admin_login(data: AdminLogin):
    user = await db.user_accounts.find_one({"username": data.username}, {"_id": 0})
    stored_hash = user.get("password_hash", "") if user else ""
    if not user or not verify_pw(data.password, stored_hash):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not user.get("active_flag", False):
        raise HTTPException(status_code=403, detail="Account disabled")
    if is_legacy_hash(stored_hash):
        await db.user_accounts.update_one({"id": user["id"]}, {"$set": {"password_hash": hash_pw(data.password)}})
    token = create_token({"sub": user["id"], "name": user["name"], "role": user["role"], "username": user["username"]})
    # Embedded here rather than requiring a second call so the frontend can
    # filter the admin nav immediately on login. Fetched fresh from the
    # roles collection every login, so a role's permissions are never more
    # than one login-cycle stale - see docs/ROLES_AND_PERMISSIONS.md.
    role_doc = await db.roles.find_one({"name": user["role"]}, {"_id": 0}) or {}
    user_out = {k: v for k, v in user.items() if k not in ["_id", "password_hash"]}
    user_out["permissions"] = role_doc.get("permissions", [])
    user_out["is_superuser"] = role_doc.get("is_superuser", False)
    return {"token": token, "user": user_out}

@api_router.post("/auth/admin/change-password")
async def admin_change_password(data: AdminChangePassword, admin=Depends(get_current_admin)):
    if len(data.new_password) < 4:
        raise HTTPException(status_code=400, detail="Password must be at least 4 characters")
    user = await db.user_accounts.find_one({"id": admin["sub"]}, {"_id": 0})
    if not user or not verify_pw(data.current_password, user.get("password_hash", "")):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    await db.user_accounts.update_one({"id": admin["sub"]}, {"$set": {"password_hash": hash_pw(data.new_password)}})
    return {"message": "Password changed successfully"}

# ==================== STAFF ACCOUNT ROUTES ====================
@api_router.get("/admin/staff")
async def list_staff(user=Depends(require_permission("staff:view"))):
    return await db.user_accounts.find({}, {"_id": 0, "password_hash": 0}).sort("name", 1).to_list(200)

@api_router.post("/admin/staff")
async def create_staff(data: StaffCreate, user=Depends(require_permission("staff:create"))):
    if not await db.roles.find_one({"name": data.role}):
        raise HTTPException(status_code=400, detail="Role does not exist")
    if len(data.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    if await db.user_accounts.find_one({"username": data.username}):
        raise HTTPException(status_code=400, detail="Username already taken")
    if data.counter_id and not await db.counters.find_one({"id": data.counter_id}):
        raise HTTPException(status_code=400, detail="Counter does not exist")
    staff = {
        "id": str(uuid.uuid4()), "name": data.name, "username": data.username,
        "password_hash": hash_pw(data.password), "role": data.role,
        "counter_id": data.counter_id,
        "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.user_accounts.insert_one(staff)
    return {k: v for k, v in staff.items() if k not in ["_id", "password_hash"]}

@api_router.put("/admin/staff/{staff_id}")
async def update_staff(staff_id: str, data: StaffUpdate, user=Depends(require_permission("staff:edit"))):
    if data.role is not None and not await db.roles.find_one({"name": data.role}):
        raise HTTPException(status_code=400, detail="Role does not exist")
    if staff_id == user["sub"] and data.active_flag is False:
        raise HTTPException(status_code=400, detail="You can't deactivate your own account")
    if data.counter_id and not await db.counters.find_one({"id": data.counter_id}):
        raise HTTPException(status_code=400, detail="Counter does not exist")
    if data.username is not None:
        existing = await db.user_accounts.find_one({"username": data.username})
        if existing and existing["id"] != staff_id:
            raise HTTPException(status_code=400, detail="Username already taken")
    # counter_id needs its own handling: "" means "unassign" and must reach
    # the $set, which the generic `v is not None` filter below would drop
    # since "" is falsy-but-not-None just fine, but an explicit None (field
    # omitted entirely) must still mean "leave unchanged".
    update_data = {k: v for k, v in data.model_dump().items() if v is not None and k != "counter_id"}
    if data.counter_id is not None:
        update_data["counter_id"] = data.counter_id or None
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    result = await db.user_accounts.update_one({"id": staff_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Staff account not found")
    return await db.user_accounts.find_one({"id": staff_id}, {"_id": 0, "password_hash": 0})

@api_router.delete("/admin/staff/{staff_id}")
async def delete_staff(staff_id: str, user=Depends(require_permission("staff:delete"))):
    if staff_id == user["sub"]:
        raise HTTPException(status_code=400, detail="You can't delete your own account")
    account = await db.user_accounts.find_one({"id": staff_id}, {"_id": 0})
    if not account:
        raise HTTPException(status_code=404, detail="Staff account not found")
    # Deleting a login still wired to a live counter would silently break
    # that counter's till - same protective pattern as delete_counter and
    # delete_role. Unassigning the counter or disabling the account (both
    # still allowed) are the ways out, named directly in the error so the
    # EO isn't left guessing.
    if account.get("counter_id"):
        counter = await db.counters.find_one({"id": account["counter_id"]}, {"_id": 0})
        counter_name = counter["name"] if counter else "a counter"
        raise HTTPException(status_code=400, detail=f"This account is assigned to '{counter_name}'. Unassign it from the counter, or disable the account instead of deleting it.")
    await db.user_accounts.delete_one({"id": staff_id})
    return {"message": "Staff account deleted"}

@api_router.put("/admin/staff/{staff_id}/password")
async def reset_staff_password(staff_id: str, data: StaffPasswordReset, user=Depends(require_permission("staff:edit"))):
    if len(data.password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    result = await db.user_accounts.update_one({"id": staff_id}, {"$set": {"password_hash": hash_pw(data.password)}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Staff account not found")
    return {"message": "Password updated"}

# ==================== COUNTER MANAGEMENT ROUTES ====================
# Physical ticket-selling stations (Main Booking Counter, MGBC1, Ammavari
# Gudi Booking Counter 1, ...), not staff themselves - a User Account is
# assigned to one via StaffCreate/StaffUpdate.counter_id, and each counter
# booking is tagged with it (see create_counter_booking) so sales can be
# reported per-counter as well as combined (see /admin/counters/today-summary).
@api_router.get("/admin/counters")
async def list_counters(user=Depends(require_permission("counters:view"))):
    return await db.counters.find({}, {"_id": 0}).sort("name", 1).to_list(100)

@api_router.post("/admin/counters")
async def create_counter(data: CounterCreate, user=Depends(require_permission("counters:create"))):
    if await db.counters.find_one({"name": data.name}):
        raise HTTPException(status_code=400, detail="A counter with this name already exists")
    counter = {"id": str(uuid.uuid4()), "name": data.name, "created_at": datetime.now(timezone.utc).isoformat()}
    await db.counters.insert_one(counter)
    return {k: v for k, v in counter.items() if k != "_id"}

@api_router.put("/admin/counters/{counter_id}")
async def update_counter(counter_id: str, data: CounterUpdate, user=Depends(require_permission("counters:edit"))):
    counter = await db.counters.find_one({"id": counter_id}, {"_id": 0})
    if not counter:
        raise HTTPException(status_code=404, detail="Counter not found")
    if data.name is None:
        raise HTTPException(status_code=400, detail="No fields to update")
    if data.name != counter["name"] and await db.counters.find_one({"name": data.name}):
        raise HTTPException(status_code=400, detail="A counter with this name already exists")
    await db.counters.update_one({"id": counter_id}, {"$set": {"name": data.name}})
    return await db.counters.find_one({"id": counter_id}, {"_id": 0})

@api_router.delete("/admin/counters/{counter_id}")
async def delete_counter(counter_id: str, user=Depends(require_permission("counters:delete"))):
    counter = await db.counters.find_one({"id": counter_id}, {"_id": 0})
    if not counter:
        raise HTTPException(status_code=404, detail="Counter not found")
    if await db.user_accounts.find_one({"counter_id": counter_id}):
        raise HTTPException(status_code=400, detail="Reassign staff off this counter before deleting it")
    await db.counters.delete_one({"id": counter_id})
    return {"message": "Counter deleted"}

# ==================== ROLE MANAGEMENT ROUTES ====================
@api_router.get("/admin/roles")
async def list_roles(user=Depends(require_permission("roles:view"))):
    return await db.roles.find({}, {"_id": 0}).sort("name", 1).to_list(100)

@api_router.post("/admin/roles")
async def create_role(data: RoleCreate, user=Depends(require_permission("roles:create"))):
    if await db.roles.find_one({"name": data.name}):
        raise HTTPException(status_code=400, detail="A role with this name already exists")
    role = {
        "id": str(uuid.uuid4()), "name": data.name, "permissions": data.permissions,
        "is_superuser": False, "is_system": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.roles.insert_one(role)
    return {k: v for k, v in role.items() if k != "_id"}

@api_router.put("/admin/roles/{role_id}")
async def update_role(role_id: str, data: RoleUpdate, user=Depends(require_permission("roles:edit"))):
    role = await db.roles.find_one({"id": role_id}, {"_id": 0})
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if data.name is None and data.permissions is None:
        raise HTTPException(status_code=400, detail="No fields to update")

    update_data = {}
    if data.permissions is not None:
        update_data["permissions"] = data.permissions
    if data.name is not None and data.name != role["name"]:
        # Only the name is locked for a system role (Staff's role dropdown and
        # every existing account still reference it by that exact string) -
        # its permissions stay editable, same as any other non-superuser role.
        if role.get("is_system"):
            raise HTTPException(status_code=400, detail="Built-in roles can't be renamed")
        if await db.roles.find_one({"name": data.name}):
            raise HTTPException(status_code=400, detail="A role with this name already exists")
        update_data["name"] = data.name
        # Staff accounts store the role as a plain name string, not this
        # role's id - without this, every account already on this role would
        # be silently locked out (require_permission looks its role up by
        # name and would find nothing under the old one).
        await db.user_accounts.update_many({"role": role["name"]}, {"$set": {"role": data.name}})

    await db.roles.update_one({"id": role_id}, {"$set": update_data})
    return await db.roles.find_one({"id": role_id}, {"_id": 0})

@api_router.delete("/admin/roles/{role_id}")
async def delete_role(role_id: str, user=Depends(require_permission("roles:delete"))):
    role = await db.roles.find_one({"id": role_id}, {"_id": 0})
    if not role:
        raise HTTPException(status_code=404, detail="Role not found")
    if role.get("is_system"):
        raise HTTPException(status_code=400, detail="Built-in roles can't be deleted")
    if await db.user_accounts.find_one({"role": role["name"]}):
        raise HTTPException(status_code=400, detail="Reassign staff off this role before deleting it")
    await db.roles.delete_one({"id": role_id})
    return {"message": "Role deleted"}

@api_router.get("/devotee/profile")
async def get_devotee_profile(user=Depends(get_current_devotee)):
    devotee = await db.devotees.find_one({"id": user["sub"]}, {"_id": 0, "password_hash": 0})
    if not devotee:
        raise HTTPException(status_code=404, detail="Devotee not found")
    return devotee

# ==================== FAMILY MEMBERS ROUTES ====================
# Lets a devotee register family members' (spouse/children/parents/etc.)
# birthdays and anniversaries, so Aashirvachanam blessings for those occasions
# also go out - to the devotee's own registered email, not a separate account.
@api_router.post("/devotee/family-members")
async def add_family_member(data: FamilyMemberCreate, user=Depends(get_current_devotee)):
    if data.occasion_type not in ("Birthday", "Wedding Anniversary"):
        raise HTTPException(status_code=400, detail="occasion_type must be 'Birthday' or 'Wedding Anniversary'")
    try:
        parsed_date = datetime.strptime(data.date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")

    entry = {
        "id": str(uuid.uuid4()), "devotee_id": user["sub"], "name": data.name,
        "relation": data.relation, "occasion_type": data.occasion_type, "date": data.date,
        "month": parsed_date.month, "day": parsed_date.day,
        "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.family_members.insert_one(entry)
    return {"message": "Family member added successfully"}

@api_router.get("/devotee/family-members")
async def list_family_members(user=Depends(get_current_devotee)):
    return await db.family_members.find({"devotee_id": user["sub"]}, {"_id": 0}).sort("created_at", -1).to_list(200)

@api_router.put("/devotee/family-members/{member_id}")
async def update_family_member(member_id: str, data: FamilyMemberCreate, user=Depends(get_current_devotee)):
    if data.occasion_type not in ("Birthday", "Wedding Anniversary"):
        raise HTTPException(status_code=400, detail="occasion_type must be 'Birthday' or 'Wedding Anniversary'")
    try:
        parsed_date = datetime.strptime(data.date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")

    update = {
        "name": data.name, "relation": data.relation, "occasion_type": data.occasion_type,
        "date": data.date, "month": parsed_date.month, "day": parsed_date.day,
    }
    result = await db.family_members.update_one({"id": member_id, "devotee_id": user["sub"]}, {"$set": update})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Family member not found")
    return {"message": "Family member updated successfully"}

@api_router.delete("/devotee/family-members/{member_id}")
async def delete_family_member(member_id: str, user=Depends(get_current_devotee)):
    result = await db.family_members.delete_one({"id": member_id, "devotee_id": user["sub"]})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Family member not found")
    return {"message": "Family member removed"}

# ==================== SEVA ROUTES ====================
@api_router.get("/sevas")
async def list_sevas(active_only: bool = True, paroksha: Optional[bool] = None):
    query = {}
    if active_only:
        query["active_flag"] = True
    if paroksha is not None:
        query["is_paroksha_available"] = paroksha
    sevas = await db.sevas.find(query, {"_id": 0}).to_list(100)
    return sevas

@api_router.get("/sevas/{seva_id}")
async def get_seva(seva_id: str):
    seva = await db.sevas.find_one({"id": seva_id}, {"_id": 0})
    if not seva:
        raise HTTPException(status_code=404, detail="Seva not found")
    return seva

# Samagri (materials) lists, as supplied by the temple: app/data/seva_samagri.json,
# keyed by seva id. Each item is {en, te, qty?, optional?, note?} or a group with
# children. Public and read-only; the site's seva pages and the Darshan gateway
# both read this endpoint, so there is one list.
_SAMAGRI_PATH = Path(__file__).parent / "data" / "seva_samagri.json"
SEVA_SAMAGRI = json.loads(_SAMAGRI_PATH.read_text(encoding="utf-8"))


@api_router.get("/sevas/{seva_id}/samagri")
async def get_seva_samagri(seva_id: str):
    items = SEVA_SAMAGRI.get(seva_id)
    if not items:
        raise HTTPException(status_code=404, detail="No samagri list for this seva")
    return {"seva_id": seva_id, "items": items}


@api_router.post("/admin/sevas")
async def create_seva(data: SevaCreate, user=Depends(require_permission("sevas:create"))):
    seva = {"id": str(uuid.uuid4()), **data.model_dump(), "created_at": datetime.now(timezone.utc).isoformat()}
    await db.sevas.insert_one(seva)
    return {k: v for k, v in seva.items() if k != "_id"}

@api_router.put("/admin/sevas/{seva_id}")
async def update_seva(seva_id: str, data: SevaUpdate, user=Depends(require_permission("sevas:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    result = await db.sevas.update_one({"id": seva_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Seva not found")
    return await db.sevas.find_one({"id": seva_id}, {"_id": 0})

@api_router.delete("/admin/sevas/{seva_id}")
async def delete_seva(seva_id: str, user=Depends(require_permission("sevas:delete"))):
    result = await db.sevas.delete_one({"id": seva_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Seva not found")
    return {"message": "Seva deleted"}

# ==================== DAY PROFILE ROUTES ====================
@api_router.get("/day-profiles")
async def list_day_profiles():
    return await db.day_profiles.find({}, {"_id": 0}).to_list(100)

@api_router.post("/admin/day-profiles")
async def create_day_profile(data: DayProfileCreate, user=Depends(require_permission("day_profiles:create"))):
    profile = {"id": str(uuid.uuid4()), **data.model_dump()}
    await db.day_profiles.insert_one(profile)
    return {k: v for k, v in profile.items() if k != "_id"}

@api_router.put("/admin/day-profiles/{profile_id}")
async def update_day_profile(profile_id: str, data: DayProfileUpdate, user=Depends(require_permission("day_profiles:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.day_profiles.update_one({"id": profile_id}, {"$set": update_data})
    return await db.day_profiles.find_one({"id": profile_id}, {"_id": 0})

@api_router.delete("/admin/day-profiles/{profile_id}")
async def delete_day_profile(profile_id: str, user=Depends(require_permission("day_profiles:delete"))):
    result = await db.day_profiles.delete_one({"id": profile_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Profile not found")
    return {"message": "Profile deleted"}

# ==================== SCHEDULE SLOT ROUTES ====================
@api_router.get("/schedule-slots")
async def list_schedule_slots(seva_id: Optional[str] = None, profile_id: Optional[str] = None):
    query = {}
    if seva_id: query["seva_id"] = seva_id
    if profile_id: query["profile_id"] = profile_id
    return await db.schedule_slots.find(query, {"_id": 0}).to_list(500)

@api_router.get("/slots/available")
async def get_available_slots(seva_id: str, date: str):
    slots = await db.schedule_slots.find({"seva_id": seva_id}, {"_id": 0}).to_list(100)
    available = []
    for slot in slots:
        if slot.get("date") and slot["date"] != date:
            continue
        # Excludes channel="counter" bookings so counter sales never eat into
        # online_quota - the two channels protect their own reserved
        # capacity. "$ne" (not strict equality to "online") also counts
        # bookings made before the channel field existed, which were all
        # created through this same online endpoint.
        booked = await db.bookings.count_documents({
            "slot_id": slot["id"], "for_date": date,
            "status": {"$nin": ["Cancelled"]}, "channel": {"$ne": "counter"},
        })
        remaining = slot.get("online_quota", 10) - booked
        if remaining > 0:
            slot["remaining_slots"] = remaining
            slot["booked_count"] = booked
            available.append(slot)
    return available

@api_router.get("/admin/slots/available-counter")
async def get_available_counter_slots(seva_id: str, date: str, user=Depends(require_permission("bookings:create"))):
    """Same shape as GET /slots/available, but against counter_quota and
    only counting this slot's own counter-channel bookings - so the number
    shown at the ticket counter is the counter's own remaining capacity, not
    the website's."""
    slots = await db.schedule_slots.find({"seva_id": seva_id}, {"_id": 0}).to_list(100)
    available = []
    for slot in slots:
        if slot.get("date") and slot["date"] != date:
            continue
        booked = await db.bookings.count_documents({
            "slot_id": slot["id"], "for_date": date,
            "status": {"$nin": ["Cancelled"]}, "channel": "counter",
        })
        remaining = slot.get("counter_quota", 10) - booked
        if remaining > 0:
            slot["remaining_slots"] = remaining
            slot["booked_count"] = booked
            available.append(slot)
    return available

@api_router.post("/admin/schedule-slots")
async def create_schedule_slot(data: SlotCreate, user=Depends(require_permission("slots:create"))):
    slot = {"id": str(uuid.uuid4()), **data.model_dump()}
    await db.schedule_slots.insert_one(slot)
    return {k: v for k, v in slot.items() if k != "_id"}

@api_router.put("/admin/schedule-slots/{slot_id}")
async def update_schedule_slot(slot_id: str, data: SlotUpdate, user=Depends(require_permission("slots:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.schedule_slots.update_one({"id": slot_id}, {"$set": update_data})
    return await db.schedule_slots.find_one({"id": slot_id}, {"_id": 0})

@api_router.delete("/admin/schedule-slots/{slot_id}")
async def delete_schedule_slot(slot_id: str, user=Depends(require_permission("slots:delete"))):
    result = await db.schedule_slots.delete_one({"id": slot_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Slot not found")
    return {"message": "Slot deleted"}

# ==================== BOOKING ROUTES ====================
@api_router.post("/bookings")
async def create_booking(data: BookingCreate, user=Depends(get_current_devotee)):
    return await _create_online_booking(user["sub"], data)

async def _create_online_booking(devotee_id: str, data: BookingCreate, idempotency_key: Optional[str] = None):
    devotee = await db.devotees.find_one({"id": devotee_id}, {"_id": 0, "password_hash": 0})
    if not devotee or not devotee.get("email_verified"):
        raise HTTPException(status_code=403, detail="Please verify your email before booking a seva. Check your inbox, or request a new verification link.")
    seva = await db.sevas.find_one({"id": data.seva_id}, {"_id": 0})
    if not seva:
        raise HTTPException(status_code=404, detail="Seva not found")
    slot = await db.schedule_slots.find_one({"id": data.slot_id}, {"_id": 0})
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")
    if data.number_of_persons < 1 or data.number_of_persons > seva.get("max_persons_per_ticket", 4):
        raise HTTPException(status_code=400, detail=f"Number of persons must be 1-{seva.get('max_persons_per_ticket', 4)}")
    booking = {
        "id": str(uuid.uuid4()),
        "booking_number": f"SPJRS-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{str(uuid.uuid4())[:6].upper()}",
        "devotee_id": devotee_id, "devotee_name": devotee.get("name", ""),
        "devotee_mobile": devotee.get("mobile", ""),
        "seva_id": data.seva_id, "seva_name_english": seva.get("name_english", ""),
        "seva_name_telugu": seva.get("name_telugu", ""),
        "slot_id": data.slot_id, "slot_start_time": slot.get("start_time", ""),
        "slot_end_time": slot.get("end_time", ""),
        "booking_date_time": datetime.now(timezone.utc).isoformat(),
        "for_date": data.for_date, "status": "Confirmed", "payment_status": "Paid",
        "channel": "online",
        "number_of_persons": data.number_of_persons, "gotram": data.gotram,
        "is_paroksha": data.is_paroksha,
        "nakshatra": data.nakshatra or "", "rashi": data.rashi or "",
        "amount": seva.get("base_price", 0),
        "note_to_devotee": seva.get("special_instructions", ""),
        # Denormalized from the seva at booking time, same as counter_id/
        # counter_name below - so a ticket's prasadam entitlement stays fixed
        # to what applied when it was booked, even if the seva's config is
        # changed later. See scan_redeem_prasadam.
        "prasadam_eligible": seva.get("prasadam_eligible", False),
        "prasadam_items": seva.get("prasadam_items", []),
        "prasadam_redeemed": False, "prasadam_redeemed_at": None,
    }
    if idempotency_key:
        booking["idempotency_key"] = idempotency_key
    # Reserve atomically: insert first, then check this booking's rank among all
    # non-cancelled bookings for the same slot+date, ordered by _id (MongoDB's
    # ObjectIds are strictly, globally ordered - a fresh one per insert, never
    # reused or tied). Two requests racing for the last seat can no longer both
    # pass a "count, then insert if under quota" check taken before either of
    # them committed - the check now runs after commit, against every racer's
    # real, ordered position, so exactly `online_quota` bookings win and the
    # rest are rolled back.
    insert_result = await db.bookings.insert_one(booking)
    rank = await db.bookings.count_documents({
        "slot_id": data.slot_id, "for_date": data.for_date,
        "status": {"$nin": ["Cancelled"]}, "_id": {"$lte": insert_result.inserted_id},
    })
    if rank > slot.get("online_quota", 10):
        await db.bookings.delete_one({"_id": insert_result.inserted_id})
        raise HTTPException(status_code=400, detail="No slots available")
    return {k: v for k, v in booking.items() if k != "_id"}

# Gateway-only booking, used by the SoHum Darshan gateway (see
# github.com/siddharthasharma9537/darshan-gateway). The gateway has already
# authenticated the person via SoHum's shared identity and linked them to
# this devotee_id; it authenticates to us with an HMAC of the request body
# using GATEWAY_SERVICE_SECRET. That secret can book as any devotee but
# can't read profiles or mint devotee sessions. Disabled when unset.
GATEWAY_SERVICE_SECRET = os.environ.get('GATEWAY_SERVICE_SECRET')
GATEWAY_MAX_SKEW_SECONDS = 300

class GatewayBookingCreate(BookingCreate):
    devotee_id: str
    idempotency_key: str

def _gateway_signature_ok(body: bytes, ts: str, signature: str) -> bool:
    if not GATEWAY_SERVICE_SECRET:
        return False
    try:
        if abs(time.time() - int(ts)) > GATEWAY_MAX_SKEW_SECONDS:
            return False
    except (TypeError, ValueError):
        return False
    expected = hmac.new(GATEWAY_SERVICE_SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")

@api_router.post("/service/bookings")
async def create_gateway_booking(request: Request):
    body = await request.body()
    if not _gateway_signature_ok(body, request.headers.get("X-Gateway-Timestamp", ""), request.headers.get("X-Gateway-Signature", "")):
        raise HTTPException(status_code=401, detail="Invalid gateway signature")
    try:
        data = GatewayBookingCreate.model_validate_json(body)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid booking payload")
    existing = await db.bookings.find_one(
        {"devotee_id": data.devotee_id, "idempotency_key": data.idempotency_key}, {"_id": 0})
    if existing:
        return existing
    return await _create_online_booking(data.devotee_id, data, data.idempotency_key)

@api_router.post("/admin/bookings/counter")
async def create_counter_booking(data: CounterBookingCreate, user=Depends(require_permission("bookings:create"))):
    seva = await db.sevas.find_one({"id": data.seva_id}, {"_id": 0})
    if not seva:
        raise HTTPException(status_code=404, detail="Seva not found")
    slot = await db.schedule_slots.find_one({"id": data.slot_id}, {"_id": 0})
    if not slot:
        raise HTTPException(status_code=404, detail="Slot not found")
    if data.number_of_persons < 1 or data.number_of_persons > seva.get("max_persons_per_ticket", 4):
        raise HTTPException(status_code=400, detail=f"Number of persons must be 1-{seva.get('max_persons_per_ticket', 4)}")

    # Counts only this slot's counter-channel bookings against counter_quota,
    # so online and counter each protect their own reserved capacity instead
    # of one channel silently starving the other (see PROJECT_SETU.md).
    counter_booked = await db.bookings.count_documents({
        "slot_id": data.slot_id, "for_date": data.for_date,
        "status": {"$nin": ["Cancelled"]}, "channel": "counter",
    })
    if counter_booked >= slot.get("counter_quota", 10):
        raise HTTPException(status_code=400, detail="No counter slots available for this time")

    # Tag the sale with whichever physical counter this login is assigned to
    # (see StaffCreate.counter_id) - denormalized onto the booking, not just
    # looked up via created_by, so a counter's name/history stays accurate
    # even if the account is later reassigned or removed. None for a login
    # with no counter assigned (e.g. an EO making a test sale).
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    counter_id = account.get("counter_id") if account else None
    counter_name = None
    if counter_id:
        counter_doc = await db.counters.find_one({"id": counter_id}, {"_id": 0})
        counter_name = counter_doc["name"] if counter_doc else None

    booking = {
        "id": str(uuid.uuid4()),
        "booking_number": f"SPJRS-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{str(uuid.uuid4())[:6].upper()}",
        "devotee_id": None, "devotee_name": data.devotee_name,
        "devotee_mobile": data.devotee_mobile,
        "seva_id": data.seva_id, "seva_name_english": seva.get("name_english", ""),
        "seva_name_telugu": seva.get("name_telugu", ""),
        "slot_id": data.slot_id, "slot_start_time": slot.get("start_time", ""),
        "slot_end_time": slot.get("end_time", ""),
        "booking_date_time": datetime.now(timezone.utc).isoformat(),
        "for_date": data.for_date, "status": "Confirmed",
        # Real "Paid" here, unlike the online flow's current mock - cash/card/
        # UPI was physically collected at the counter before this call is made.
        "payment_status": "Paid", "payment_method": data.payment_method,
        "channel": "counter", "created_by": user["sub"],
        "counter_id": counter_id, "counter_name": counter_name,
        "number_of_persons": data.number_of_persons, "gotram": data.gotram,
        "is_paroksha": False,
        "nakshatra": data.nakshatra or "", "rashi": data.rashi or "",
        "amount": seva.get("base_price", 0),
        "note_to_devotee": seva.get("special_instructions", ""),
        "prasadam_eligible": seva.get("prasadam_eligible", False),
        "prasadam_items": seva.get("prasadam_items", []),
        "prasadam_redeemed": False, "prasadam_redeemed_at": None,
    }
    await db.bookings.insert_one(booking)
    return {k: v for k, v in booking.items() if k != "_id"}

@api_router.get("/admin/counters/today-summary")
async def counters_today_summary(user=Depends(require_permission("bookings:reconcile"))):
    # Scoped by the caller's own account, not a query param: a login tied to
    # one counter (see StaffCreate.counter_id) only ever gets its own
    # counter's numbers back; a login with no counter of its own (EO,
    # SysAdmin, or an Accountant role granted just bookings:reconcile) gets
    # every counter, separately and combined - this is what makes "the
    # Accountant sees everything, a counter login sees only its own counter"
    # true from the server side, not just something the UI happens to filter.
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    own_counter_id = account.get("counter_id") if account else None
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    todays_bookings = await db.bookings.find({
        "channel": "counter",
        "booking_date_time": {"$regex": f"^{today_str}"},
    }, {"_id": 0}).sort("booking_date_time", -1).to_list(2000)

    if own_counter_id:
        scoped = [b for b in todays_bookings if b.get("counter_id") == own_counter_id]
        counter_doc = await db.counters.find_one({"id": own_counter_id}, {"_id": 0})
        return {
            "scope": "single",
            "counter": {"id": own_counter_id, "name": counter_doc["name"] if counter_doc else "Unknown Counter"},
            "bookings": scoped,
            "total_amount": sum(b.get("amount", 0) for b in scoped),
            "ticket_count": len(scoped),
        }

    all_counters = await db.counters.find({}, {"_id": 0}).sort("name", 1).to_list(200)
    groups = {}
    for b in todays_bookings:
        groups.setdefault(b.get("counter_id") or "unassigned", []).append(b)

    counters_out = [{
        "counter_id": c["id"], "counter_name": c["name"],
        "bookings": groups.get(c["id"], []),
        "total_amount": sum(b.get("amount", 0) for b in groups.get(c["id"], [])),
        "ticket_count": len(groups.get(c["id"], [])),
    } for c in all_counters]
    unassigned = groups.get("unassigned", [])

    return {
        "scope": "all",
        "counters": counters_out,
        "unassigned": {
            "bookings": unassigned,
            "total_amount": sum(b.get("amount", 0) for b in unassigned),
            "ticket_count": len(unassigned),
        },
        "grand_total_amount": sum(b.get("amount", 0) for b in todays_bookings),
        "grand_ticket_count": len(todays_bookings),
    }

# Drill-down from the Counter Reports grid: one counter, one day, past or
# present. Same "own counter or bust" scoping as today-summary above, just
# checked explicitly here since counter_id is now caller-supplied.
@api_router.get("/admin/counters/{counter_id}/bookings")
async def counter_bookings_for_date(counter_id: str, date: Optional[str] = None, user=Depends(require_permission("bookings:reconcile"))):
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    own_counter_id = account.get("counter_id") if account else None
    if own_counter_id and own_counter_id != counter_id:
        raise HTTPException(status_code=403, detail="Not authorized for this counter")

    counter_doc = await db.counters.find_one({"id": counter_id}, {"_id": 0})
    if not counter_doc:
        raise HTTPException(status_code=404, detail="Counter not found")

    target_date = date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", target_date):
        raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")

    bookings = await db.bookings.find({
        "channel": "counter",
        "counter_id": counter_id,
        "booking_date_time": {"$regex": f"^{target_date}"},
    }, {"_id": 0}).sort("booking_date_time", -1).to_list(2000)

    return {
        "counter": {"id": counter_id, "name": counter_doc["name"]},
        "date": target_date,
        "bookings": bookings,
        "total_amount": sum(b.get("amount", 0) for b in bookings),
        "ticket_count": len(bookings),
    }

@api_router.get("/bookings/my")
async def get_my_bookings(user=Depends(get_current_devotee)):
    return await db.bookings.find({"devotee_id": user["sub"]}, {"_id": 0}).sort("booking_date_time", -1).to_list(100)

@api_router.get("/bookings/{booking_id}")
async def get_booking(booking_id: str):
    booking = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    return booking

TICKET_EMAIL_COOLDOWN_MINUTES = 10

async def _email_tickets_for_mobile(mobile: str):
    """E-mail each devotee the tickets booked under this mobile number, to the
    address on the account that made the booking - never to the caller.
    Best-effort and silent: the endpoint's reply must not depend on whether
    anything matched or was sent. Walk-in (counter) tickets have no account to
    e-mail and are skipped."""
    try:
        bookings = await db.bookings.find(
            {"devotee_mobile": mobile},
            {"_id": 0, "id": 1, "booking_number": 1, "devotee_id": 1, "seva_name_english": 1,
             "for_date": 1, "slot_start_time": 1, "slot_end_time": 1, "status": 1},
        ).sort("booking_date_time", -1).to_list(20)
        by_devotee = {}
        for b in bookings:
            if b.get("devotee_id"):
                by_devotee.setdefault(b["devotee_id"], []).append(b)
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=TICKET_EMAIL_COOLDOWN_MINUTES)
        for devotee_id, rows in by_devotee.items():
            devotee = await db.devotees.find_one({"id": devotee_id}, {"_id": 0, "id": 1, "name": 1, "email": 1, "last_ticket_email_at": 1})
            if not devotee or not devotee.get("email"):
                continue
            last = devotee.get("last_ticket_email_at")
            if last and datetime.fromisoformat(last) > cutoff:
                continue
            lines = [
                f"- {b.get('seva_name_english', '')}, {b.get('for_date', '')} {b.get('slot_start_time', '')}-{b.get('slot_end_time', '')} ({b.get('status', '')})\n"
                f"  Booking number: {b['booking_number']}\n"
                f"  Ticket: https://cheruvugattu.online/ticket/{b['id']}"
                for b in rows
            ]
            await send_email_via_msg91(
                [{"email": devotee["email"]}],
                subject="Your seva tickets - Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam",
                message=(
                    f"Namaste {devotee.get('name', '')},\n\n"
                    "Someone asked on our website for the tickets booked with your mobile number. "
                    "Here they are:\n\n" + "\n\n".join(lines) +
                    "\n\nIf this wasn't you, you can ignore this email."
                ),
            )
            await db.devotees.update_one({"id": devotee_id}, {"$set": {"last_ticket_email_at": datetime.now(timezone.utc).isoformat()}})
    except Exception:
        logger.exception("Ticket e-mail for a mobile lookup failed")

@api_router.get("/bookings/lookup/ticket")
async def lookup_ticket(background_tasks: BackgroundTasks, booking_number: Optional[str] = None, mobile: Optional[str] = None):
    # booking_number is a full match on an auto-generated, high-entropy
    # reference (effectively a capability token, like an airline PNR) - safe
    # to return the full record, same as the id-keyed GET /bookings/{id} a
    # devotee's own ticket link points to.
    if booking_number:
        booking = await db.bookings.find_one({"booking_number": booking_number}, {"_id": 0})
        if booking:
            return [booking]
    # A mobile number is NOT a secret - nothing here proves the caller owns
    # it. Even a bare booking_number or id from this branch would be a key to
    # the full record (above, and GET /bookings/{id}), so it returns nothing
    # about the bookings at all: the tickets go by e-mail to the account that
    # made them, and the reply is identical whether or not any matched.
    if mobile:
        background_tasks.add_task(_email_tickets_for_mobile, mobile)
        return {"message": "If tickets were booked with this mobile number, we have e-mailed them to the email address of the account that made the booking."}
    raise HTTPException(status_code=400, detail="Provide booking_number or mobile")

@api_router.get("/admin/bookings")
async def admin_list_bookings(date: Optional[str] = None, seva_id: Optional[str] = None, status: Optional[str] = None, view: Optional[str] = None, user=Depends(require_permission("bookings:view"))):
    query = {}
    if date: query["for_date"] = date
    if seva_id: query["seva_id"] = seva_id
    if status: query["status"] = status
    # Views worked out from the ticket's date (IST) rather than a stored
    # status - matches frontend/src/lib/ticketBadge.js.
    #   prasadam_pending: pooja done, free prasadam still collectable today
    #   no_show: ticket date passed without the pooja scan (or marked NoShow)
    today = datetime.now(IST).date().isoformat()
    if view == "prasadam_pending":
        query.update({"status": "Completed", "prasadam_eligible": True, "prasadam_redeemed": {"$ne": True}, "for_date": today})
    elif view == "no_show":
        query.pop("status", None)
        query["$or"] = [{"status": "NoShow"}, {"status": "Confirmed", "for_date": {"$lt": today}}]
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    own_counter_id = account.get("counter_id") if account else None
    if own_counter_id:
        query["counter_id"] = own_counter_id
    bookings = await db.bookings.find(query, {"_id": 0}).sort("booking_date_time", -1).to_list(500)
    if bookings:
        booking_ids = [b["id"] for b in bookings]
        pending_ids = {r["booking_id"] for r in await db.cancellation_requests.find(
            {"booking_id": {"$in": booking_ids}, "status": "Pending"}, {"_id": 0, "booking_id": 1}
        ).to_list(len(booking_ids))}
        for b in bookings:
            b["cancellation_requested"] = b["id"] in pending_ids
    return bookings

# A clerk without bookings:edit can't cancel a booking outright (see
# update_booking_status below) - this lets them flag one for cancellation
# instead of having no recourse at all. Someone with bookings:edit reviews
# it via the endpoints further down and either approves (which actually
# cancels the booking) or rejects it. Gated on bookings:view since that's
# the same permission that lets an account see the booking in the first
# place - no new resource/permission needed.
@api_router.post("/admin/bookings/{booking_id}/request-cancellation")
async def request_booking_cancellation(booking_id: str, data: CancellationRequestCreate, user=Depends(require_permission("bookings:view"))):
    if not data.reason.strip():
        raise HTTPException(status_code=400, detail="A reason is required")
    booking = await db.bookings.find_one({"id": booking_id}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="Booking not found")
    if booking["status"] in ["Cancelled", "Completed"]:
        raise HTTPException(status_code=400, detail=f"Booking is already {booking['status']}")
    _refuse_expired_ticket(booking, "cancelled")

    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    own_counter_id = account.get("counter_id") if account else None
    if own_counter_id and booking.get("counter_id") != own_counter_id:
        raise HTTPException(status_code=403, detail="Not your counter's booking")

    if await db.cancellation_requests.find_one({"booking_id": booking_id, "status": "Pending"}):
        raise HTTPException(status_code=400, detail="A cancellation request is already pending for this booking")

    request_doc = {
        "id": str(uuid.uuid4()),
        "booking_id": booking_id,
        "booking_number": booking["booking_number"],
        "devotee_name": booking["devotee_name"],
        "counter_id": booking.get("counter_id"),
        "counter_name": booking.get("counter_name"),
        "reason": data.reason.strip(),
        "requested_by": user["sub"],
        "requested_by_name": account["name"] if account else user.get("name"),
        "status": "Pending",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reviewed_by": None,
        "reviewed_by_name": None,
        "reviewed_at": None,
        "review_note": None,
    }
    await db.cancellation_requests.insert_one(request_doc)
    request_doc.pop("_id", None)
    return request_doc

@api_router.get("/admin/cancellation-requests")
async def list_cancellation_requests(status: Optional[str] = None, user=Depends(require_permission("bookings:edit"))):
    query = {}
    if status: query["status"] = status
    return await db.cancellation_requests.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.put("/admin/cancellation-requests/{request_id}/approve")
async def approve_cancellation_request(request_id: str, user=Depends(require_superuser())):
    req = await db.cancellation_requests.find_one({"id": request_id}, {"_id": 0})
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    if req["status"] != "Pending":
        raise HTTPException(status_code=400, detail=f"Request is already {req['status']}")
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    await db.bookings.update_one({"id": req["booking_id"]}, {"$set": {"status": "Cancelled"}})
    await db.cancellation_requests.update_one({"id": request_id}, {"$set": {
        "status": "Approved", "reviewed_by": user["sub"],
        "reviewed_by_name": account["name"] if account else user.get("name"),
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
    }})
    return await db.cancellation_requests.find_one({"id": request_id}, {"_id": 0})

@api_router.put("/admin/cancellation-requests/{request_id}/reject")
async def reject_cancellation_request(request_id: str, data: CancellationReview, user=Depends(require_permission("bookings:edit"))):
    req = await db.cancellation_requests.find_one({"id": request_id}, {"_id": 0})
    if not req:
        raise HTTPException(status_code=404, detail="Request not found")
    if req["status"] != "Pending":
        raise HTTPException(status_code=400, detail=f"Request is already {req['status']}")
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    await db.cancellation_requests.update_one({"id": request_id}, {"$set": {
        "status": "Rejected", "reviewed_by": user["sub"],
        "reviewed_by_name": account["name"] if account else user.get("name"),
        "reviewed_at": datetime.now(timezone.utc).isoformat(),
        "review_note": data.note.strip() if data.note else None,
    }})
    return await db.cancellation_requests.find_one({"id": request_id}, {"_id": 0})

# Once a ticket's date has passed it has expired: it stays a No-show, and
# can no longer be completed (button or pooja scan) or cancelled.
def _refuse_expired_ticket(booking, action):
    if booking and booking.get("for_date") and booking["for_date"] < datetime.now(IST).date().isoformat():
        raise HTTPException(status_code=400, detail=f"This ticket was for {booking['for_date']} and has expired - it can't be {action}")

@api_router.put("/admin/bookings/{booking_id}/status")
async def update_booking_status(booking_id: str, data: BookingStatusUpdate, user=Depends(require_permission("bookings:edit"))):
    valid_statuses = ["Pending", "Confirmed", "Completed", "Cancelled", "NoShow"]
    if data.status not in valid_statuses:
        raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {valid_statuses}")
    # Completing always goes through the booking number (scanned or typed)
    # - see scan_complete_booking - never a bare status change.
    if data.status == "Completed":
        raise HTTPException(status_code=400, detail="To complete a ticket, scan it or enter its booking number")
    if data.status == "Cancelled":
        booking = await db.bookings.find_one({"id": booking_id}, {"_id": 0, "for_date": 1})
        _refuse_expired_ticket(booking, "cancelled")
    if data.status == "Cancelled":
        role = await db.roles.find_one({"name": user.get("role")}, {"_id": 0})
        if not role or not role.get("is_superuser"):
            raise HTTPException(status_code=403, detail="Only EO/SysAdmin can cancel a booking directly - use Request Cancellation instead")
        # A pending request for this booking would otherwise be stuck
        # "Pending" forever once it's cancelled by this direct path instead
        # of being approved through the request itself.
        account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
        await db.cancellation_requests.update_many({"booking_id": booking_id, "status": "Pending"}, {"$set": {
            "status": "Approved", "reviewed_by": user["sub"],
            "reviewed_by_name": account["name"] if account else user.get("name"),
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
            "review_note": "Cancelled directly, outside this request",
        }})
    await db.bookings.update_one({"id": booking_id}, {"$set": {"status": data.status}})
    return await db.bookings.find_one({"id": booking_id}, {"_id": 0})

# Each ticket prints a QR code encoding its booking_number (see
# frontend/src/components/TicketQRCode.jsx) - these two endpoints are what a
# handheld barcode/QR scanner at the seva location and the Prasadam Counter
# call into, by having the scanner act as a keyboard (types the scanned code
# then Enter) into a plain text input. No camera/scanning logic lives here or
# in the frontend - only lookup-by-code and a status transition.
@api_router.post("/admin/bookings/scan-complete")
async def scan_complete_booking(data: TicketScan, user=Depends(require_permission("bookings:edit"))):
    booking = await db.bookings.find_one({"booking_number": data.booking_number}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="No ticket found with that number")
    if data.booking_id and booking["id"] != data.booking_id:
        raise HTTPException(status_code=400, detail="That booking number belongs to a different ticket")
    if booking["status"] == "Completed":
        raise HTTPException(status_code=400, detail="This ticket was already marked Completed")
    if booking["status"] != "Confirmed":
        raise HTTPException(status_code=400, detail=f"This ticket is {booking['status']}, not Confirmed - it can't be completed")
    _refuse_expired_ticket(booking, "marked Completed")
    await db.bookings.update_one({"id": booking["id"]}, {"$set": {"status": "Completed"}})
    return await db.bookings.find_one({"id": booking["id"]}, {"_id": 0})

@api_router.post("/admin/bookings/scan-redeem-prasadam")
async def scan_redeem_prasadam(data: TicketScan, user=Depends(require_permission("bookings:edit"))):
    booking = await db.bookings.find_one({"booking_number": data.booking_number}, {"_id": 0})
    if not booking:
        raise HTTPException(status_code=404, detail="No ticket found with that number")
    if not booking.get("prasadam_eligible"):
        raise HTTPException(status_code=400, detail="This ticket is not eligible for free prasadam")
    # Collectable before or after the pooja, but only on the ticket's own
    # date - an old ticket can't be brought back for prasadam later.
    if booking.get("prasadam_redeemed"):
        at = datetime.fromisoformat(booking["prasadam_redeemed_at"]).astimezone(IST).strftime("%d %b %Y, %I:%M %p") if booking.get("prasadam_redeemed_at") else "an earlier time"
        raise HTTPException(status_code=400, detail=f"Prasadam was already collected for this ticket on {at}")
    if booking["status"] not in ("Confirmed", "Completed"):
        raise HTTPException(status_code=400, detail=f"This ticket is {booking['status']} - no prasadam")
    today = datetime.now(IST).date().isoformat()
    if booking.get("for_date") != today:
        raise HTTPException(status_code=400, detail=f"This ticket is for {booking.get('for_date')} - prasadam can only be collected on the ticket date")
    await db.bookings.update_one({"id": booking["id"]}, {"$set": {
        "prasadam_redeemed": True,
        "prasadam_redeemed_at": datetime.now(timezone.utc).isoformat(),
    }})
    return await db.bookings.find_one({"id": booking["id"]}, {"_id": 0})

# ==================== DONATION ROUTES (e-Hundi + AnnaPrasadam) ====================
@api_router.post("/donations")
async def create_donation(data: DonationCreate, user=Depends(get_optional_devotee)):
    donation = {
        "id": str(uuid.uuid4()),
        "donation_number": f"DON-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{str(uuid.uuid4())[:6].upper()}",
        "donation_type": data.donation_type,
        "amount": data.amount,
        "donor_name": data.donor_name if not data.is_anonymous else "Anonymous",
        "donor_mobile": data.donor_mobile,
        "donor_email": data.donor_email,
        "donor_gotram": data.donor_gotram,
        "message": data.message,
        "is_anonymous": data.is_anonymous,
        "devotee_id": user["sub"] if user else None,
        "payment_status": "Paid",
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.donations.insert_one(donation)
    return {k: v for k, v in donation.items() if k != "_id"}

@api_router.get("/donations/my")
async def get_my_donations(user=Depends(get_current_devotee)):
    return await db.donations.find({"devotee_id": user["sub"]}, {"_id": 0}).sort("created_at", -1).to_list(50)

@api_router.get("/admin/donations")
async def admin_list_donations(donation_type: Optional[str] = None, user=Depends(require_permission("donations:view"))):
    query = {}
    if donation_type: query["donation_type"] = donation_type
    return await db.donations.find(query, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.get("/admin/donation-stats")
async def admin_donation_stats(user=Depends(require_permission("donations:view"))):
    pipeline_hundi = [{"$match": {"donation_type": "e-Hundi", "payment_status": "Paid"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}, "count": {"$sum": 1}}}]
    pipeline_anna = [{"$match": {"donation_type": "AnnaPrasadam", "payment_status": "Paid"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}, "count": {"$sum": 1}}}]
    hundi = await db.donations.aggregate(pipeline_hundi).to_list(1)
    anna = await db.donations.aggregate(pipeline_anna).to_list(1)
    return {
        "e_hundi": {"total": hundi[0]["total"] if hundi else 0, "count": hundi[0]["count"] if hundi else 0},
        "anna_prasadam": {"total": anna[0]["total"] if anna else 0, "count": anna[0]["count"] if anna else 0}
    }

@api_router.get("/donations/{donation_id}/receipt")
async def get_donation_receipt(donation_id: str):
    donation = await db.donations.find_one({"id": donation_id}, {"_id": 0})
    if not donation:
        raise HTTPException(status_code=404, detail="Donation not found")
    if donation.get("payment_status") != "Paid":
        raise HTTPException(status_code=400, detail="Receipt only for paid donations")
    # donor_name is already stored as "Anonymous" at creation time when
    # is_anonymous is set, but donor_mobile/email/gotram are stored as
    # submitted regardless - mask those here too, or anonymity only hides
    # the name while still handing out the donor's phone, email, and gotram
    # to anyone with the receipt link.
    is_anonymous = donation.get("is_anonymous", False)
    receipt = {
        "receipt_number": f"80G-{donation.get('donation_number', '')[4:]}",
        "donation_number": donation.get("donation_number", ""),
        "donation_type": donation.get("donation_type", ""),
        "donor_name": donation.get("donor_name", ""),
        "donor_mobile": "" if is_anonymous else donation.get("donor_mobile", ""),
        "donor_email": "" if is_anonymous else donation.get("donor_email", ""),
        "donor_gotram": "" if is_anonymous else donation.get("donor_gotram", ""),
        "amount": donation.get("amount", 0),
        "amount_words": _amount_to_words(int(donation.get("amount", 0))),
        "payment_status": donation.get("payment_status", ""),
        "date": donation.get("created_at", ""),
        "temple_name": "Sri Parvati Jadala Ramalingeshwara Swamy Devastanam",
        "temple_name_telugu": "శ్రీ పార్వతీ జడల రామలింగేశ్వర స్వామి దేవస్థానం",
        "temple_address": "Cheruvugattu, Nalgonda, Telangana",
        "pan_number": "AAAXX0000X",
        "registration_number": "TE/END/REG/XXXX",
        "section": "Section 80G of Income Tax Act, 1961",
        "financial_year": f"{datetime.now(timezone.utc).year}-{datetime.now(timezone.utc).year+1}",
        "is_anonymous": donation.get("is_anonymous", False)
    }
    return receipt

def _amount_to_words(n: int) -> str:
    if n == 0: return "Zero"
    ones = ["","One","Two","Three","Four","Five","Six","Seven","Eight","Nine","Ten","Eleven","Twelve","Thirteen","Fourteen","Fifteen","Sixteen","Seventeen","Eighteen","Nineteen"]
    tens = ["","","Twenty","Thirty","Forty","Fifty","Sixty","Seventy","Eighty","Ninety"]
    def _convert(num):
        if num < 20: return ones[num]
        if num < 100: return tens[num//10] + (" " + ones[num%10] if num%10 else "")
        if num < 1000: return ones[num//100] + " Hundred" + (" and " + _convert(num%100) if num%100 else "")
        if num < 100000: return _convert(num//1000) + " Thousand" + (" " + _convert(num%1000) if num%1000 else "")
        if num < 10000000: return _convert(num//100000) + " Lakh" + (" " + _convert(num%100000) if num%100000 else "")
        return _convert(num//10000000) + " Crore" + (" " + _convert(num%10000000) if num%10000000 else "")
    return _convert(n) + " Rupees Only"

# ==================== ACCOMMODATION ROUTES ====================
@api_router.get("/accommodations")
async def list_accommodations(active_only: bool = True):
    query = {"active_flag": True} if active_only else {}
    return await db.accommodations.find(query, {"_id": 0}).to_list(50)

@api_router.get("/accommodations/{acc_id}")
async def get_accommodation(acc_id: str):
    acc = await db.accommodations.find_one({"id": acc_id}, {"_id": 0})
    if not acc:
        raise HTTPException(status_code=404, detail="Accommodation not found")
    return acc

@api_router.post("/admin/accommodations")
async def create_accommodation(data: AccommodationCreate, user=Depends(require_permission("accommodations:create"))):
    acc = {"id": str(uuid.uuid4()), **data.model_dump(), "created_at": datetime.now(timezone.utc).isoformat()}
    await db.accommodations.insert_one(acc)
    return {k: v for k, v in acc.items() if k != "_id"}

@api_router.put("/admin/accommodations/{acc_id}")
async def update_accommodation(acc_id: str, data: AccommodationUpdate, user=Depends(require_permission("accommodations:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.accommodations.update_one({"id": acc_id}, {"$set": update_data})
    return await db.accommodations.find_one({"id": acc_id}, {"_id": 0})

@api_router.delete("/admin/accommodations/{acc_id}")
async def delete_accommodation(acc_id: str, user=Depends(require_permission("accommodations:delete"))):
    result = await db.accommodations.delete_one({"id": acc_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Accommodation not found")
    return {"message": "Accommodation deleted"}

# ==================== ACCOMMODATION BOOKING ROUTES ====================
@api_router.post("/accommodation-bookings")
async def create_accommodation_booking(data: AccommodationBookingCreate, user=Depends(get_current_devotee)):
    acc = await db.accommodations.find_one({"id": data.accommodation_id}, {"_id": 0})
    if not acc:
        raise HTTPException(status_code=404, detail="Accommodation not found")
    devotee = await db.devotees.find_one({"id": user["sub"]}, {"_id": 0, "password_hash": 0})
    if not devotee or not devotee.get("email_verified"):
        raise HTTPException(status_code=403, detail="Please verify your email before booking accommodation. Check your inbox, or request a new verification link.")
    from datetime import date as dt_date
    check_in = datetime.strptime(data.check_in_date, "%Y-%m-%d").date()
    check_out = datetime.strptime(data.check_out_date, "%Y-%m-%d").date()
    num_days = (check_out - check_in).days
    if num_days < 1:
        raise HTTPException(status_code=400, detail="Check-out must be after check-in")
    total_rooms = acc.get("total_rooms", 10)
    if data.num_rooms < 1 or data.num_rooms > total_rooms:
        raise HTTPException(status_code=400, detail=f"Number of rooms must be 1-{total_rooms}")
    total_amount = acc["price_per_day"] * data.num_rooms * num_days
    booking = {
        "id": str(uuid.uuid4()),
        "booking_number": f"ACC-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{str(uuid.uuid4())[:6].upper()}",
        "devotee_id": user["sub"], "devotee_name": devotee.get("name", ""),
        "devotee_mobile": devotee.get("mobile", ""),
        "accommodation_id": data.accommodation_id,
        "accommodation_name": acc.get("name", ""),
        "room_type": acc.get("room_type", ""),
        "check_in_date": data.check_in_date, "check_out_date": data.check_out_date,
        "num_days": num_days, "num_rooms": data.num_rooms, "num_guests": data.num_guests,
        "special_requests": data.special_requests,
        "amount": total_amount, "payment_status": "Paid", "status": "Confirmed",
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    # Reserve atomically, same pattern as create_booking above: insert first,
    # then sum num_rooms across every non-cancelled booking for this
    # accommodation whose dates overlap this one (standard interval-overlap
    # check: existing.check_in < my.check_out AND existing.check_out > my.check_in)
    # that landed at or before this one in _id order. This is also the first
    # capacity check accommodation booking has ever had - previously nothing
    # compared num_rooms against acc["total_rooms"] at all, so any number of
    # rooms could be booked for the same dates with no limit.
    insert_result = await db.accommodation_bookings.insert_one(booking)
    overlap_totals = await db.accommodation_bookings.aggregate([
        {"$match": {
            "accommodation_id": data.accommodation_id,
            "status": {"$nin": ["Cancelled"]},
            "check_in_date": {"$lt": data.check_out_date},
            "check_out_date": {"$gt": data.check_in_date},
            "_id": {"$lte": insert_result.inserted_id},
        }},
        {"$group": {"_id": None, "total": {"$sum": "$num_rooms"}}},
    ]).to_list(1)
    committed_rooms = overlap_totals[0]["total"] if overlap_totals else 0
    if committed_rooms > total_rooms:
        await db.accommodation_bookings.delete_one({"_id": insert_result.inserted_id})
        raise HTTPException(status_code=400, detail="Not enough rooms available for these dates")
    return {k: v for k, v in booking.items() if k != "_id"}

@api_router.get("/accommodation-bookings/my")
async def get_my_accommodation_bookings(user=Depends(get_current_devotee)):
    return await db.accommodation_bookings.find({"devotee_id": user["sub"]}, {"_id": 0}).sort("created_at", -1).to_list(50)

@api_router.get("/admin/accommodation-bookings")
async def admin_list_accommodation_bookings(user=Depends(require_permission("accommodations:view"))):
    return await db.accommodation_bookings.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)

@api_router.put("/admin/accommodation-bookings/{booking_id}/status")
async def update_acc_booking_status(booking_id: str, data: BookingStatusUpdate, user=Depends(require_permission("accommodations:edit"))):
    await db.accommodation_bookings.update_one({"id": booking_id}, {"$set": {"status": data.status}})
    return await db.accommodation_bookings.find_one({"id": booking_id}, {"_id": 0})

# ==================== NEWS ROUTES ====================
@api_router.get("/news")
async def list_news(active_only: bool = True):
    query = {"active_flag": True} if active_only else {}
    items = await db.news.find(query, {"_id": 0}).sort("created_at", -1).to_list(50)
    if active_only:
        today = datetime.now(IST).date().isoformat()
        items = [n for n in items if not n.get("event_date") or n["event_date"] >= today]
    return items

@api_router.get("/news/{news_id}")
async def get_news(news_id: str):
    item = await db.news.find_one({"id": news_id}, {"_id": 0})
    if not item:
        raise HTTPException(status_code=404, detail="News not found")
    return item

@api_router.post("/admin/news")
async def create_news(data: NewsCreate, background_tasks: BackgroundTasks, user=Depends(require_permission("news:create"))):
    item = {"id": str(uuid.uuid4()), **data.model_dump(exclude={"post_to_google", "post_to_facebook"}), "created_at": datetime.now(timezone.utc).isoformat()}
    await db.news.insert_one(item)
    result = {k: v for k, v in item.items() if k != "_id"}
    # Mirror to the temple's other channels after the response is sent, so a slow
    # or failing channel never delays or breaks publishing here.
    if item.get("active_flag"):
        background_tasks.add_task(
            syndication.publish, result, f"/news/{item['id']}",
            facebook=data.post_to_facebook, google=data.post_to_google,
            # No Instagram checkbox on the News form yet, so News stays off it.
            instagram=False,
        )
    return result

@api_router.put("/admin/news/{news_id}")
async def update_news(news_id: str, data: NewsUpdate, user=Depends(require_permission("news:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.news.update_one({"id": news_id}, {"$set": update_data})
    return await db.news.find_one({"id": news_id}, {"_id": 0})

@api_router.delete("/admin/news/{news_id}")
async def delete_news(news_id: str, user=Depends(require_permission("news:delete"))):
    result = await db.news.delete_one({"id": news_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="News not found")
    return {"message": "News deleted"}

# ==================== PANCHANGAM ROUTES ====================
@api_router.get("/panchangam/today")
async def get_todays_panchangam():
    # Panchangam dates are calendar days in India, not UTC - using UTC's date
    # here would show yesterday's entry for the ~5.5 hours after midnight IST
    # each night, until UTC's own date rolls over.
    today = datetime.now(IST).strftime("%Y-%m-%d")
    item = await db.panchangam.find_one({"date": today}, {"_id": 0})
    if not item:
        raise HTTPException(status_code=404, detail="Panchangam not available for today")
    return _enrich_panchangam_item(item)

_PURNIMA_NAMES = {"purnima", "pournami", "paurnami", "poornima", "purnami"}
_AMAVASYA_NAMES = {"amavasya", "amavasye", "amavasi", "amavaasya"}

@api_router.get("/panchangam/next-purnima-amavasya")
async def get_next_purnima_amavasya(days: int = 45):
    today = datetime.now(IST).date()
    end = today + timedelta(days=days)
    docs = await db.panchangam.find(
        {"date": {"$gte": today.isoformat(), "$lte": end.isoformat()}},
        {"_id": 0, "date": 1, "tithi": 1, "tithi_telugu": 1, "tithi_timing": 1},
    ).sort("date", 1).to_list(days + 1)

    async def _find(names):
        for doc in docs:
            if (doc.get("tithi") or "").strip().lower() in names:
                prev_date = (datetime.strptime(doc["date"], "%Y-%m-%d").date() - timedelta(days=1)).isoformat()
                prev = await db.panchangam.find_one(
                    {"date": prev_date, "tithi": {"$exists": True}},
                    {"_id": 0, "date": 1, "tithi": 1, "tithi_telugu": 1, "tithi_timing": 1},
                )
                return {
                    "date": doc["date"],
                    "tithi": doc.get("tithi"),
                    "tithi_telugu": doc.get("tithi_telugu"),
                    "end_time": doc.get("tithi_timing") or "",
                    "start_date": prev["date"] if prev else None,
                    "start_time": (prev.get("tithi_timing") or "") if prev else "",
                    "start_tithi": prev.get("tithi") if prev else None,
                    "start_tithi_telugu": prev.get("tithi_telugu") if prev else None,
                }
        return None

    purnima = await _find(_PURNIMA_NAMES)
    amavasya = await _find(_AMAVASYA_NAMES)
    return {"purnima": purnima, "amavasya": amavasya}

# Leftovers from the printed book's symbols that ended up in special_note.
_NOTE_NOISE = ("star symbol", "blank circle")
_TE_MONTHS = ["జనవరి", "ఫిబ్రవరి", "మార్చి", "ఏప్రిల్", "మే", "జూన్", "జూలై", "ఆగస్టు", "సెప్టెంబర్", "అక్టోబర్", "నవంబర్", "డిసెంబర్"]
_TE_DAYS = ["సోమవారం", "మంగళవారం", "బుధవారం", "గురువారం", "శుక్రవారం", "శనివారం", "ఆదివారం"]

def _reminder_labels(doc: dict) -> list:
    """What a day is worth reminding devotees about, as [(english, telugu)].
    The day's own festival note first, then the days that matter most at a
    Shiva kshetram even when the note doesn't name them: Amavasya (the big
    darshan day here), Pournami, Masa Shivaratri and Karthika Somavaram."""
    labels = []
    for part in (doc.get("special_note") or "").split(";"):
        part = part.strip()
        if part and not part.lower().startswith(_NOTE_NOISE):
            labels.append((part, part))
    said = " ".join(en.lower() for en, _ in labels)
    tithi = (doc.get("tithi") or "").strip().lower()
    paksha = (doc.get("paksha") or "").strip().lower()
    if tithi in _AMAVASYA_NAMES and "amavasya" not in said:
        labels.append(("Amavasya", "అమావాస్య"))
    if tithi in _PURNIMA_NAMES and "pournami" not in said and "purnima" not in said:
        labels.append(("Pournami", "పౌర్ణమి"))
    if tithi == "chaturdashi" and paksha.startswith(("krishna", "bahula")) and "shivaratri" not in said:
        labels.append(("Masa Shivaratri", "మాస శివరాత్రి"))
    if (doc.get("masa") or "").lower().startswith(("kartika", "karthika")) and (doc.get("vaaram") or "").lower() == "monday" \
            and "somavaram" not in said:
        labels.append(("Karthika Somavaram", "కార్తీక సోమవారం"))
    return labels

@api_router.get("/panchangam/reminders")
async def get_panchangam_reminders():
    """Short "Today / Tomorrow" lines for the homepage news ticker, built from
    the panchangam itself so the important days are announced even when
    nobody posts a News item. Nothing is stored; each day drops off by itself."""
    today = datetime.now(IST).date()
    tomorrow = today + timedelta(days=1)
    docs = await db.panchangam.find(
        {"date": {"$in": [today.isoformat(), tomorrow.isoformat()]}}, {"_id": 0}
    ).to_list(2)
    out = []
    for when, day in (("today", today), ("tomorrow", tomorrow)):
        doc = next((d for d in docs if d.get("date") == day.isoformat()), None)
        labels = _reminder_labels(doc) if doc else []
        if not labels:
            continue
        en = ", ".join(e for e, _ in labels)
        te = ", ".join(t for _, t in labels)
        if when == "today":
            title, title_te = f"Today: {en}", f"ఈరోజు: {te}"
        else:
            title = f"Tomorrow ({day.strftime('%a')}, {day.day} {day.strftime('%b')}): {en}"
            title_te = f"రేపు ({day.day} {_TE_MONTHS[day.month - 1]}, {_TE_DAYS[day.weekday()]}): {te}"
        out.append({"id": f"panchangam-{day.isoformat()}", "date": day.isoformat(), "when": when,
                    "title": title, "title_telugu": title_te})
    return out

def _festivals_of(doc: dict) -> list:
    """A day's festivals as [(english, telugu)]: its non-recurring observances, so the recurring days the special note also lists
    (Ekadashi, Pradosham, the kartes ...) don't crowd them out. A day uploaded before observances existed falls back to its note."""
    if doc.get("observances") is not None:
        return [(o.get("name_en", ""), o.get("name_te") or o.get("name_en", "")) for o in doc["observances"] if not o.get("recurring")]
    en = [p.strip() for p in (doc.get("special_note") or "").split(";")]
    te = [p.strip() for p in (doc.get("special_note_telugu") or "").split(";")]
    te = te if len(te) == len(en) else en
    return [(e, t) for e, t in zip(en, te) if e and not e.lower().startswith(_NOTE_NOISE)]

@api_router.get("/panchangam/upcoming")
async def get_upcoming_festivals(date: Optional[str] = None, limit: int = Query(6, ge=1, le=20)):
    """The next festivals after a date (default today), for the full panchangam page."""
    start = date or datetime.now(IST).date().isoformat()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", start):
        raise HTTPException(status_code=400, detail="date must be YYYY-MM-DD")
    docs = await db.panchangam.find(
        {"date": {"$gt": start}, "$or": [{"observances.recurring": False},
                                         {"observances": {"$exists": False}, "special_note": {"$nin": [None, ""]}}]},
        {"_id": 0, "date": 1, "observances": 1, "special_note": 1, "special_note_telugu": 1},
    ).sort("date", 1).to_list(limit)
    out = []
    for doc in docs:
        for en, te in _festivals_of(doc):
            if len(out) < limit:
                out.append({"date": doc["date"], "name": en, "name_telugu": te})
    return out

@api_router.get("/panchangam")
async def get_panchangam_by_date(date: str):
    item = await db.panchangam.find_one({"date": date}, {"_id": 0})
    if not item:
        raise HTTPException(status_code=404, detail="Panchangam not available for this date")
    return _enrich_panchangam_item(item)

@api_router.get("/admin/panchangam")
async def admin_list_panchangam(user=Depends(require_permission("panchangam:view"))):
    items = await db.panchangam.find({}, {"_id": 0}).sort("date", -1).to_list(1000)
    return [_enrich_panchangam_item(item) for item in items]

@api_router.post("/admin/panchangam")
async def create_panchangam(data: PanchangamCreate, user=Depends(require_permission("panchangam:create"))):
    existing = await db.panchangam.find_one({"date": data.date})
    if existing:
        raise HTTPException(status_code=400, detail="Panchangam already exists for this date")
    item = {"id": str(uuid.uuid4()), **data.model_dump(), "created_at": datetime.now(timezone.utc).isoformat()}
    await db.panchangam.insert_one(item)
    return {k: v for k, v in item.items() if k != "_id"}

@api_router.put("/admin/panchangam/{item_id}")
async def update_panchangam(item_id: str, data: PanchangamUpdate, user=Depends(require_permission("panchangam:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    result = await db.panchangam.update_one({"id": item_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Panchangam entry not found")
    return await db.panchangam.find_one({"id": item_id}, {"_id": 0})

@api_router.delete("/admin/panchangam/{item_id}")
async def delete_panchangam(item_id: str, user=Depends(require_permission("panchangam:delete"))):
    result = await db.panchangam.delete_one({"id": item_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Panchangam entry not found")
    return {"message": "Panchangam entry deleted"}

_WEEKDAY_TELUGU = {
    "Sunday": "ఆదివారం", "Monday": "సోమవారం", "Tuesday": "మంగళవారం", "Wednesday": "బుధవారం",
    "Thursday": "గురువారం", "Friday": "శుక్రవారం", "Saturday": "శనివారం"
}
_PAKSHA_TELUGU = {"Shukla": "శుక్ల పక్షం", "Bahula": "బహుళ పక్షం", "Krishna": "బహుళ పక్షం"}

# Keyed on a normalized (lowercased, "masam"/"masamu" suffix stripped) form of
# whatever romanized name ends up in the masa field, since the bulk-import
# source spreadsheet only carries one (romanized) spelling per month, not a
# native-script one. Several common spelling variants are listed per month.
_MASA_TELUGU = {
    "chaitra": "చైత్రము", "chaitramu": "చైత్రము",
    "vaisakha": "వైశాఖము", "vaisakhamu": "వైశాఖము", "vaishakha": "వైశాఖము", "vaishakhamu": "వైశాఖము",
    "jyeshta": "జ్యేష్ఠము", "jyeshtamu": "జ్యేష్ఠము", "jyeshtha": "జ్యేష్ఠము", "jesta": "జ్యేష్ఠము",
    "ashadha": "ఆషాఢము", "ashadhamu": "ఆషాఢము", "asadha": "ఆషాఢము",
    "sravana": "శ్రావణము", "sravanamu": "శ్రావణము", "shravana": "శ్రావణము", "shravanamu": "శ్రావణము",
    "bhadrapada": "భాద్రపదము", "bhadrapadamu": "భాద్రపదము",
    "asvayuja": "ఆశ్వయుజము", "asvayujamu": "ఆశ్వయుజము", "aswayuja": "ఆశ్వయుజము", "ashwayuja": "ఆశ్వయుజము",
    "karthika": "కార్తీకము", "karthikamu": "కార్తీకము", "kartika": "కార్తీకము", "kartikamu": "కార్తీకము",
    "margasira": "మార్గశిరము", "margasiramu": "మార్గశిరము", "margashira": "మార్గశిరము", "margashiramu": "మార్గశిరము",
    "pushya": "పుష్యము", "pushyamu": "పుష్యము",
    "magha": "మాఘము", "maghamu": "మాఘము",
    "phalguna": "ఫాల్గుణము", "phalgunamu": "ఫాల్గుణము",
}

def _normalize_masa_key(masa: str) -> str:
    key = (masa or "").strip().lower()
    for suffix in (" masamu", " masam", "masamu", "masam"):
        if key.endswith(suffix):
            return key[: -len(suffix)].strip()
    return key

def _enrich_panchangam_item(item):
    """Backfills masa_telugu on read for entries imported before this field
    existed, so old data displays correctly without needing a re-import."""
    if item and not item.get("masa_telugu") and item.get("masa"):
        item["masa_telugu"] = _MASA_TELUGU.get(_normalize_masa_key(item["masa"]), "")
    return item

def _clean_cell(v) -> str:
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    return str(v).strip()

@api_router.post("/admin/panchangam/bulk-import")
async def bulk_import_panchangam(file: UploadFile = File(...), user=Depends(require_permission("panchangam:create"))):
    filename = (file.filename or "").lower()
    if not filename.endswith((".xlsx", ".xls", ".csv")):
        raise HTTPException(status_code=400, detail="Upload an Excel (.xlsx/.xls) or CSV file")
    contents = await file.read()
    try:
        df = pd.read_csv(io.BytesIO(contents)) if filename.endswith(".csv") else pd.read_excel(io.BytesIO(contents))
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Could not read file: {e}")

    if "gregorian_date" not in df.columns or "tithi_tithi_name_english" not in df.columns or "nakshatra_nakshatra_name_english" not in df.columns:
        raise HTTPException(status_code=400, detail="File is missing required columns (gregorian_date, tithi_tithi_name_english, nakshatra_nakshatra_name_english)")

    errors = []
    operations = []
    for idx, row in df.iterrows():
        row_num = idx + 2  # 1-indexed + header row
        try:
            date_val = _clean_cell(row.get("gregorian_date"))
            if not date_val:
                errors.append(f"Row {row_num}: missing date")
                continue
            date_val = str(pd.to_datetime(date_val).date())
            weekday = _clean_cell(row.get("weekday"))
            paksha = _clean_cell(row.get("pakshamu"))
            notes = [_clean_cell(row.get("festivals_or_notes")), _clean_cell(row.get("symbols_detected"))]
            doc = {
                "date": date_val,
                "vaaram": weekday, "vaaram_telugu": _WEEKDAY_TELUGU.get(weekday, ""),
                "masa": _clean_cell(row.get("telugu_masamu")),
                "masa_telugu": _MASA_TELUGU.get(_normalize_masa_key(_clean_cell(row.get("telugu_masamu")))) or "",
                "paksha": paksha, "paksha_telugu": _PAKSHA_TELUGU.get(paksha, ""),
                "tithi": _clean_cell(row.get("tithi_tithi_name_english")),
                "tithi_telugu": _clean_cell(row.get("tithi_tithi_name_telugu")),
                "tithi_timing": _clean_cell(row.get("tithi_source_text")),
                "nakshatra": _clean_cell(row.get("nakshatra_nakshatra_name_english")),
                "nakshatra_telugu": _clean_cell(row.get("nakshatra_nakshatra_name_telugu")),
                "nakshatra_timing": _clean_cell(row.get("nakshatra_source_text")),
                "varjyam": _clean_cell(row.get("varjyam_source_text")),
                "durmuhurtham": _clean_cell(row.get("durmuhurtham_source_text")),
                "sunrise": _clean_cell(row.get("suryodayam")),
                "sunset": _clean_cell(row.get("suryasthamayam")),
                "special_note": "; ".join(n for n in notes if n),
            }
            if not doc["tithi"] or not doc["nakshatra"]:
                errors.append(f"Row {row_num} ({date_val}): missing tithi or nakshatra")
                continue
            operations.append(UpdateOne(
                {"date": date_val},
                {
                    "$set": doc,
                    "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": datetime.now(timezone.utc).isoformat()}
                },
                upsert=True
            ))
        except Exception as e:
            errors.append(f"Row {row_num}: {e}")

    imported, updated = 0, 0
    if operations:
        result = await db.panchangam.bulk_write(operations, ordered=False)
        imported = result.upserted_count
        updated = result.modified_count
    return {"total_rows": len(df), "imported": imported, "updated": updated, "errors": errors}

# ==================== LIVE BLOG ROUTES ====================
# A post is in one of three states:
#   draft      - is_draft=True: saved but hidden everywhere and never mirrored.
#   scheduled  - publish_at in the future + syndication_pending=True: hidden
#                from every public read until then, so it appears on the site
#                at exactly that time with nothing having to run. Mirroring to
#                Facebook / Google / Instagram can't happen by itself on a
#                sleeping free-tier server, so /cron/live-blog-publish picks
#                it up (and "Publish now" can do it early).
#   published  - everything else.
# The channels it goes to (post_to_*), whether it's also added to the News
# ticker, and a staff-only note are stored on the post, so a draft or
# scheduled post goes out exactly as it was last saved.
PUBLIC_LIVE_BLOG_FIELDS = {"_id": 0, "note": 0}

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _published_filter() -> dict:
    return {
        "is_draft": {"$ne": True},
        "$or": [{"publish_at": {"$exists": False}}, {"publish_at": {"$lte": _now_iso()}}],
    }

def _parse_publish_at(value: str) -> str:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail="publish_at must be an ISO date-time")
    if dt.tzinfo is None:
        raise HTTPException(status_code=400, detail="publish_at must include a timezone")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")

def _future_publish_at(value: str) -> str:
    publish_at = _parse_publish_at(value)
    if publish_at <= _now_iso():
        raise HTTPException(status_code=400, detail="That time has already passed")
    return publish_at

async def _go_live(post: dict):
    """What happens once when a post is published, whether straight away, by
    "Publish now", or by the cron for a scheduled post."""
    if post.get("also_show_in_ticker"):
        await db.news.insert_one({
            "id": str(uuid.uuid4()),
            "title": post["title"],
            "title_telugu": post.get("title_telugu", ""),
            "content": post["content"],
            "content_telugu": post.get("content_telugu", ""),
            "is_important": False,
            "active_flag": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
    if post.get("active_flag"):
        await asyncio.to_thread(
            syndication.publish, post, f"/live-blog/{post['id']}",
            facebook=post.get("post_to_facebook", True),
            google=post.get("post_to_google", True),
            instagram=post.get("post_to_instagram", True),
        )

@api_router.get("/live-blog")
async def list_live_blog(active_only: bool = True, event_name: Optional[str] = None, limit: int = 50):
    query = _published_filter()
    if active_only:
        query["active_flag"] = True
    if event_name:
        query["event_name"] = event_name
    return await db.live_blog.find(query, PUBLIC_LIVE_BLOG_FIELDS).sort([("is_pinned", -1), ("posted_at", -1)]).to_list(limit)

@api_router.get("/live-blog/events")
async def list_live_blog_events():
    events = await db.live_blog.distinct("event_name", {"active_flag": True, **_published_filter()})
    return events

@api_router.get("/live-blog/{post_id}")
async def get_live_blog_post(post_id: str):
    item = await db.live_blog.find_one({"id": post_id, **_published_filter()}, PUBLIC_LIVE_BLOG_FIELDS)
    if not item:
        raise HTTPException(status_code=404, detail="Live blog post not found")
    return item

@api_router.get("/admin/live-blog")
async def admin_list_live_blog(user=Depends(require_permission("live_blog:view"))):
    return await db.live_blog.find({}, {"_id": 0}).sort([("is_pinned", -1), ("posted_at", -1)]).to_list(200)

@api_router.post("/admin/live-blog")
async def create_live_blog_post(data: LiveBlogPostCreate, background_tasks: BackgroundTasks, user=Depends(require_permission("live_blog:create"))):
    mode = data.mode
    if mode not in ("publish", "schedule", "draft"):
        raise HTTPException(status_code=400, detail="mode must be publish, schedule or draft")
    if mode == "publish" and data.publish_at and _parse_publish_at(data.publish_at) > _now_iso():
        mode = "schedule"
    if mode == "schedule" and not data.publish_at:
        raise HTTPException(status_code=400, detail="Choose a date and time to schedule the post")
    now = datetime.now(timezone.utc).isoformat()
    item = {
        "id": str(uuid.uuid4()), **data.model_dump(exclude={"mode", "publish_at"}),
        "posted_at": now, "posted_by": user.get("name", ""), "updated_at": now,
    }
    if mode == "draft":
        item["is_draft"] = True
    elif mode == "schedule":
        publish_at = _future_publish_at(data.publish_at)
        item.update({"publish_at": publish_at, "posted_at": publish_at, "syndication_pending": True})
    await db.live_blog.insert_one(item)
    result = {k: v for k, v in item.items() if k != "_id"}
    if mode == "publish":
        background_tasks.add_task(_go_live, result)
    return result

@api_router.put("/admin/live-blog/{post_id}")
async def update_live_blog_post(post_id: str, data: LiveBlogPostUpdate, user=Depends(require_permission("live_blog:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    update_data["updated_at"] = datetime.now(timezone.utc).isoformat()
    result = await db.live_blog.update_one({"id": post_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Live blog post not found")
    return await db.live_blog.find_one({"id": post_id}, {"_id": 0})

# Draft/scheduled -> other states. Each is a single conditional update, so a
# post can't be published twice by "Publish now" racing the cron.
_UNPUBLISHED = {"$or": [{"is_draft": True}, {"syndication_pending": True}]}

@api_router.post("/admin/live-blog/{post_id}/publish-now")
async def publish_live_blog_post_now(post_id: str, background_tasks: BackgroundTasks, user=Depends(require_permission("live_blog:edit"))):
    now = datetime.now(timezone.utc).isoformat()
    claim = await db.live_blog.update_one(
        {"id": post_id, **_UNPUBLISHED},
        {"$set": {"syndication_pending": False, "posted_at": now, "updated_at": now},
         "$unset": {"is_draft": "", "publish_at": ""}},
    )
    if claim.modified_count != 1:
        raise HTTPException(status_code=409, detail="This post isn't a draft or scheduled post (it may already be published)")
    post = await db.live_blog.find_one({"id": post_id}, {"_id": 0})
    background_tasks.add_task(_go_live, post)
    return post

@api_router.post("/admin/live-blog/{post_id}/schedule")
async def schedule_live_blog_post(post_id: str, data: LiveBlogSchedule, user=Depends(require_permission("live_blog:edit"))):
    """Schedule a draft, or move a scheduled post to a new time."""
    publish_at = _future_publish_at(data.publish_at)
    result = await db.live_blog.update_one(
        {"id": post_id, **_UNPUBLISHED},
        {"$set": {"publish_at": publish_at, "posted_at": publish_at, "syndication_pending": True,
                  "updated_at": datetime.now(timezone.utc).isoformat()},
         "$unset": {"is_draft": ""}},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=409, detail="Only drafts and scheduled posts can be scheduled")
    return await db.live_blog.find_one({"id": post_id}, {"_id": 0})

@api_router.post("/admin/live-blog/{post_id}/move-to-draft")
async def move_live_blog_post_to_draft(post_id: str, user=Depends(require_permission("live_blog:edit"))):
    """Cancel a schedule. Only while it's still in the future - once due, the
    post is live on the site and the cron may already be mirroring it."""
    result = await db.live_blog.update_one(
        {"id": post_id, "syndication_pending": True, "publish_at": {"$gt": _now_iso()}},
        {"$set": {"is_draft": True, "syndication_pending": False, "updated_at": datetime.now(timezone.utc).isoformat()},
         "$unset": {"publish_at": ""}},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=409, detail="Only a post that is still scheduled can be moved to drafts")
    return await db.live_blog.find_one({"id": post_id}, {"_id": 0})

@api_router.post("/admin/live-blog/upload")
async def upload_live_blog_image(file: UploadFile = File(...), user=Depends(require_permission("live_blog:create", "live_blog:edit"))):
    """A post's photo, uploaded from the post form (typically straight from a
    phone camera) to R2 under live-blog/. Anyone who can write or edit a post
    can upload - not gated on gallery permissions. The browser shrinks photos
    to a JPEG first, which also keeps them eligible for Instagram sharing;
    this enforces the same type and size rules as Staff To-do images."""
    if not R2_ACCOUNT_ID or not R2_ACCESS_KEY_ID or not R2_SECRET_ACCESS_KEY or not R2_PUBLIC_URL:
        raise HTTPException(status_code=500, detail="Image storage is not configured")
    extension = TASK_IMAGE_TYPES.get(file.content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG or WebP images can be uploaded")
    body = await file.read(TASK_IMAGE_MAX_BYTES + 1)
    if len(body) > TASK_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="Image is larger than 5 MB")
    key = f"live-blog/{uuid.uuid4()}{extension}"
    await asyncio.to_thread(_r2_client().upload_fileobj, io.BytesIO(body), R2_BUCKET_NAME, key, ExtraArgs={"ContentType": file.content_type})
    return {"url": f"{R2_PUBLIC_URL}/{key}"}

@api_router.delete("/admin/live-blog/{post_id}")
async def delete_live_blog_post(post_id: str, user=Depends(require_permission("live_blog:delete"))):
    result = await db.live_blog.delete_one({"id": post_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Live blog post not found")
    return {"message": "Live blog post deleted"}

@api_router.post("/cron/live-blog-publish")
async def cron_publish_due_live_blog_posts(request: Request):
    """Mirror scheduled posts whose time has come. Safe to call as often as
    you like: each post is claimed (syndication_pending True -> False) before
    it's mirrored, so overlapping calls never post it twice."""
    if not CRON_SECRET or request.headers.get("X-Cron-Secret") != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing cron secret")
    due = await db.live_blog.find(
        {"syndication_pending": True, "publish_at": {"$lte": _now_iso()}}, {"_id": 0}
    ).to_list(50)
    published = []
    for post in due:
        claim = await db.live_blog.update_one(
            {"id": post["id"], "syndication_pending": True}, {"$set": {"syndication_pending": False}}
        )
        if claim.modified_count != 1:
            continue
        await _go_live(post)
        published.append(post["id"])
    return {"published": published}

# ==================== GALLERY ROUTES ====================

R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "spjrsd-gallery")
R2_PUBLIC_URL = os.environ.get("R2_PUBLIC_URL", "").rstrip("/")
ALLOWED_GALLERY_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}

def _r2_client():
    import boto3
    from botocore.config import Config as BotoConfig
    return boto3.client(
        "s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        config=BotoConfig(signature_version="s3v4"),
        region_name="auto",
    )

@api_router.post("/admin/gallery/upload")
async def upload_gallery_image(file: UploadFile = File(...), user=Depends(require_permission("gallery:create"))):
    """Uploads an image straight to R2 and hands back its public URL, so the
    admin never has to place a file in the repo or know a path by hand."""
    if not R2_ACCOUNT_ID or not R2_ACCESS_KEY_ID or not R2_SECRET_ACCESS_KEY or not R2_PUBLIC_URL:
        raise HTTPException(status_code=500, detail="R2 storage is not configured")
    if file.content_type not in ALLOWED_GALLERY_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG, WebP, or GIF images are allowed")
    extension = Path(file.filename or "").suffix or ".jpg"
    key = f"gallery/{uuid.uuid4()}{extension}"
    _r2_client().upload_fileobj(file.file, R2_BUCKET_NAME, key, ExtraArgs={"ContentType": file.content_type})
    return {"url": f"{R2_PUBLIC_URL}/{key}"}

@api_router.get("/gallery")
async def list_gallery(active_only: bool = True, media_type: Optional[str] = None):
    query = {}
    if active_only:
        query["active_flag"] = True
    if media_type:
        query["media_type"] = media_type
    return await db.gallery.find(query, {"_id": 0}).sort("created_at", -1).to_list(50)

@api_router.post("/admin/gallery")
async def create_gallery(data: GalleryCreate, user=Depends(require_permission("gallery:create"))):
    item = {"id": str(uuid.uuid4()), **data.model_dump(), "created_at": datetime.now(timezone.utc).isoformat()}
    await db.gallery.insert_one(item)
    return {k: v for k, v in item.items() if k != "_id"}

@api_router.put("/admin/gallery/{item_id}")
async def update_gallery(item_id: str, data: GalleryUpdate, user=Depends(require_permission("gallery:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.gallery.update_one({"id": item_id}, {"$set": update_data})
    return await db.gallery.find_one({"id": item_id}, {"_id": 0})

@api_router.delete("/admin/gallery/{item_id}")
async def delete_gallery(item_id: str, user=Depends(require_permission("gallery:delete"))):
    result = await db.gallery.delete_one({"id": item_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Gallery item not found")
    return {"message": "Gallery item deleted"}

# ==================== STOTRAM ROUTES ====================
def slugify_stotram_title(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug or str(uuid.uuid4())[:8]

async def unique_stotram_slug(title: str, exclude_id: Optional[str] = None) -> str:
    base = slugify_stotram_title(title)
    slug = base
    suffix = 2
    while True:
        query = {"slug": slug}
        if exclude_id:
            query["id"] = {"$ne": exclude_id}
        if not await db.stotrams.find_one(query, {"id": 1}):
            return slug
        slug = f"{base}-{suffix}"
        suffix += 1

@api_router.get("/stotrams")
async def list_stotrams(active_only: bool = True, seva_id: Optional[str] = None):
    query = {}
    if active_only:
        query["active_flag"] = True
    if seva_id:
        query["seva_id"] = seva_id
    return await db.stotrams.find(query, {"_id": 0}).sort("display_order", 1).to_list(500)

@api_router.get("/stotrams/slug/{slug}")
async def get_stotram_by_slug(slug: str):
    item = await db.stotrams.find_one({"slug": slug, "active_flag": True}, {"_id": 0})
    if not item:
        raise HTTPException(status_code=404, detail="Stotram not found")
    return item

@api_router.get("/stotrams/{stotram_id}")
async def get_stotram(stotram_id: str):
    item = await db.stotrams.find_one({"id": stotram_id}, {"_id": 0})
    if not item:
        raise HTTPException(status_code=404, detail="Stotram not found")
    return item

@api_router.post("/admin/stotrams")
async def create_stotram(data: StotramCreate, user=Depends(require_permission("stotrams:create"))):
    payload = data.model_dump()
    payload["slug"] = await unique_stotram_slug(payload.get("slug") or payload["title"])
    item = {"id": str(uuid.uuid4()), **payload, "created_at": datetime.now(timezone.utc).isoformat()}
    await db.stotrams.insert_one(item)
    return {k: v for k, v in item.items() if k != "_id"}

@api_router.put("/admin/stotrams/{stotram_id}")
async def update_stotram(stotram_id: str, data: StotramUpdate, user=Depends(require_permission("stotrams:edit"))):
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    await db.stotrams.update_one({"id": stotram_id}, {"$set": update_data})
    return await db.stotrams.find_one({"id": stotram_id}, {"_id": 0})

@api_router.delete("/admin/stotrams/{stotram_id}")
async def delete_stotram(stotram_id: str, user=Depends(require_permission("stotrams:delete"))):
    result = await db.stotrams.delete_one({"id": stotram_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Stotram not found")
    return {"message": "Stotram deleted"}

# ==================== ADMIN DEVOTEES + STATS ====================
@api_router.get("/admin/devotees")
async def admin_list_devotees(user=Depends(require_permission("devotees:view"))):
    return await db.devotees.find({}, {"_id": 0, "password_hash": 0}).sort("created_at", -1).to_list(500)

@api_router.put("/admin/devotees/{devotee_id}")
async def admin_update_devotee(devotee_id: str, data: DevoteeUpdate, user=Depends(require_permission("devotees:edit"))):
    devotee = await db.devotees.find_one({"id": devotee_id}, {"_id": 0})
    if not devotee:
        raise HTTPException(status_code=404, detail="Devotee not found")
    update_data = {k: v for k, v in data.model_dump().items() if v is not None}
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")
    if "mobile" in update_data:
        clash = await db.devotees.find_one({"mobile": update_data["mobile"], "id": {"$ne": devotee_id}}, {"_id": 0})
        if clash:
            raise HTTPException(status_code=400, detail="Another devotee already uses this mobile number")
    await db.devotees.update_one({"id": devotee_id}, {"$set": update_data})
    return await db.devotees.find_one({"id": devotee_id}, {"_id": 0, "password_hash": 0})

@api_router.delete("/admin/devotees/{devotee_id}")
async def admin_delete_devotee(devotee_id: str, user=Depends(require_permission("devotees:delete"))):
    result = await db.devotees.delete_one({"id": devotee_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Devotee not found")
    return {"message": "Devotee deleted"}

@api_router.get("/admin/devotees/{devotee_id}/activity")
async def admin_devotee_activity(devotee_id: str, user=Depends(require_permission("devotees:view"))):
    devotee = await db.devotees.find_one({"id": devotee_id}, {"_id": 0, "password_hash": 0})
    if not devotee:
        raise HTTPException(status_code=404, detail="Devotee not found")
    mobile = devotee.get("mobile")
    email = devotee.get("email")

    # Seva/accommodation bookings and donations carry a real devotee_id (donations
    # only when the donor was logged in); contact messages and volunteer applications
    # have no such link, so those are matched by mobile/email instead.
    def contact_match(mobile, email):
        ors = []
        if mobile:
            ors.append({"mobile": mobile})
        if email:
            ors.append({"email": email})
        return {"$or": ors} if ors else {"id": None}

    donation_ors = [{"devotee_id": devotee_id}]
    if mobile:
        donation_ors.append({"donor_mobile": mobile})
    if email:
        donation_ors.append({"donor_email": email})

    bookings = await db.bookings.find({"devotee_id": devotee_id}, {"_id": 0}).sort("booking_date_time", -1).to_list(200)
    accommodation_bookings = await db.accommodation_bookings.find({"devotee_id": devotee_id}, {"_id": 0}).sort("created_at", -1).to_list(200)
    donations = await db.donations.find({"$or": donation_ors}, {"_id": 0}).sort("created_at", -1).to_list(200)
    contact_messages = await db.contact_messages.find(contact_match(mobile, email), {"_id": 0}).sort("created_at", -1).to_list(200)
    volunteer_applications = await db.volunteers.find(contact_match(mobile, email), {"_id": 0}).sort("created_at", -1).to_list(200)
    newsletter_subscribed = bool(email) and await db.newsletter.find_one({"email": email}) is not None

    return {
        "devotee": devotee,
        "bookings": bookings,
        "accommodation_bookings": accommodation_bookings,
        "donations": donations,
        "contact_messages": contact_messages,
        "volunteer_applications": volunteer_applications,
        "newsletter_subscribed": newsletter_subscribed,
    }

@api_router.get("/admin/stats")
async def admin_stats(user=Depends(get_current_admin)):
    account = await db.user_accounts.find_one({"id": user["sub"]}, {"_id": 0})
    own_counter_id = account.get("counter_id") if account else None
    today = datetime.now(IST).strftime("%Y-%m-%d")

    if own_counter_id:
        booking_filter = {"counter_id": own_counter_id}
        total_bookings = await db.bookings.count_documents(booking_filter)
        today_bookings = await db.bookings.count_documents({**booking_filter, "for_date": today})
        confirmed_bookings = await db.bookings.count_documents({**booking_filter, "status": "Confirmed"})
        pipeline = [{"$match": {**booking_filter, "payment_status": "Paid"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}}}]
        rev = await db.bookings.aggregate(pipeline).to_list(1)
        total_revenue = rev[0]["total"] if rev else 0
        return {
            "total_devotees": 0, "total_bookings": total_bookings,
            "today_bookings": today_bookings, "total_sevas": 0,
            "confirmed_bookings": confirmed_bookings, "total_revenue": total_revenue,
            "total_donations": 0, "total_donation_amount": 0,
            "total_acc_bookings": 0, "total_visitors": 0, "todays_visitors": 0,
        }

    total_devotees = await db.devotees.count_documents({})
    total_bookings = await db.bookings.count_documents({})
    today_bookings = await db.bookings.count_documents({"for_date": today})
    total_sevas = await db.sevas.count_documents({"active_flag": True})
    confirmed_bookings = await db.bookings.count_documents({"status": "Confirmed"})
    pipeline = [{"$match": {"payment_status": "Paid"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}}}]
    rev = await db.bookings.aggregate(pipeline).to_list(1)
    total_revenue = rev[0]["total"] if rev else 0
    total_donations = await db.donations.count_documents({})
    don_pipeline = [{"$match": {"payment_status": "Paid"}}, {"$group": {"_id": None, "total": {"$sum": "$amount"}}}]
    don_rev = await db.donations.aggregate(don_pipeline).to_list(1)
    total_donation_amount = don_rev[0]["total"] if don_rev else 0
    total_acc_bookings = await db.accommodation_bookings.count_documents({})
    visitor_stats = await db.visitor_stats.find_one({"key": "main"}, {"_id": 0}) or {}
    return {
        "total_devotees": total_devotees, "total_bookings": total_bookings,
        "today_bookings": today_bookings, "total_sevas": total_sevas,
        "confirmed_bookings": confirmed_bookings, "total_revenue": total_revenue,
        "total_donations": total_donations, "total_donation_amount": total_donation_amount,
        "total_acc_bookings": total_acc_bookings,
        "total_visitors": visitor_stats.get("total_visitors", 0),
        "todays_visitors": visitor_stats.get("todays_visitors", 0),
    }


# ==================== NEWSLETTER ROUTES ====================
@api_router.post("/newsletter/subscribe")
async def newsletter_subscribe(data: NewsletterSubscribe):
    existing = await db.newsletter.find_one({"email": data.email})
    if existing:
        return {"message": "Already subscribed"}
    await db.newsletter.insert_one({"id": str(uuid.uuid4()), "email": data.email, "subscribed_at": datetime.now(timezone.utc).isoformat()})
    return {"message": "Subscribed successfully"}

@api_router.get("/admin/newsletter/subscribers")
async def count_newsletter_subscribers(user=Depends(require_permission("newsletter:view"))):
    count = await db.newsletter.count_documents({})
    return {"count": count}

@api_router.post("/admin/newsletter/send-alert")
async def send_newsletter_alert(data: NewsletterAlert, user=Depends(require_permission("newsletter:create"))):
    subscribers = await db.newsletter.find({}, {"_id": 0, "email": 1}).to_list(None)
    if not subscribers:
        return {"message": "No subscribers to send to", "sent": 0}

    sent = 0
    # Each recipient gets their own "to"/variables entry in one request, so they
    # never see each other's addresses; batched conservatively per request.
    for i in range(0, len(subscribers), 500):
        batch = subscribers[i:i + 500]
        await send_email_via_msg91(batch, subject=data.subject, message=data.message)
        sent += len(batch)

    return {"message": "Alert sent", "sent": sent}

# ==================== AASHIRVACHANAM ROUTES ====================
@api_router.post("/aashirvachanam")
async def submit_aashirvachanam(data: AashirvachanamCreate):
    if data.occasion_type not in ("Birthday", "Wedding Anniversary"):
        raise HTTPException(status_code=400, detail="occasion_type must be 'Birthday' or 'Wedding Anniversary'")
    try:
        parsed_date = datetime.strptime(data.date, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(status_code=400, detail="date must be in YYYY-MM-DD format")

    entry = {
        "id": str(uuid.uuid4()), "name": data.name, "email": data.email,
        "occasion_type": data.occasion_type, "date": data.date,
        "month": parsed_date.month, "day": parsed_date.day,
        "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat(),
    }
    await db.aashirvachanam.insert_one(entry)

    # This is offered as a newsletter-subscriber perk, so signing up also
    # subscribes them if they aren't already on the list.
    if not await db.newsletter.find_one({"email": data.email}):
        await db.newsletter.insert_one({"id": str(uuid.uuid4()), "email": data.email, "subscribed_at": datetime.now(timezone.utc).isoformat()})

    return {"message": "Aashirvachanam request submitted successfully"}

@api_router.get("/admin/aashirvachanam")
async def admin_list_aashirvachanam(user=Depends(require_permission("aashirvachanam:view"))):
    return await db.aashirvachanam.find({}, {"_id": 0}).sort("created_at", -1).to_list(1000)

def _build_aashirvachanam_message(name: str, occasion_type: str, for_family_member: dict = None, late_for: str = None) -> str:
    """for_family_member (optional): {"name": ..., "relation": ...} - the email
    still goes to the devotee's own registered address (`name` = devotee name),
    but the blessing text is written about their family member's occasion.
    late_for (optional): the occasion's date, e.g. "22 December", when the
    email goes out after the day, so it never says "today" on the wrong day."""
    MAROON, GOLD, INK, MUTED, PAGE_BG, CARD_BG, BORDER = "#621B00", "#D4AF37", "#2D1B0E", "#8D6E63", "#FFFCF5", "#FFFFFF", "#E6DCCA"
    LOGO_URL = "https://cheruvugattu.online/Assets/Temple_Logo_Transparent.webp"
    occasion_noun = {"Birthday": "birthday", "Wedding Anniversary": "wedding anniversary"}.get(occasion_type, "special day")

    if for_family_member:
        member_name, relation = for_family_member["name"], for_family_member["relation"]
        day_line = f'{late_for} was' if late_for else 'Today is'
        body = (
            f'{day_line} the {occasion_noun} of your {relation}, <strong>{member_name}</strong>. '
            f'Sri Parvathi Jadala Ramalingeshwara Swamy and Sri Parvathi Devi '
            f'shower their choicest blessings upon {member_name} and your entire family.<br/><br/>'
            f'May {member_name} be blessed with good health, prosperity, and happiness in the year ahead.'
        )
    else:
        occasion_line = {
            "Birthday": "on the joyous occasion of your birthday",
            "Wedding Anniversary": "on this blessed occasion of your wedding anniversary",
        }.get(occasion_type, "on this special day")
        if late_for:
            occasion_line = f"This blessing reaches you a little late. For your {occasion_noun} on {late_for}"
        body = (
            f'{occasion_line}, Sri Parvathi Jadala Ramalingeshwara Swamy and Sri Parvathi Devi '
            'shower their choicest blessings upon you and your family.<br/><br/>'
            'May you be blessed with good health, prosperity, and happiness in the year ahead.'
        )

    return (
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:{PAGE_BG};">'
        f'<tr><td align="center" style="padding:24px 12px;">'
        f'<div style="font-family:Georgia,\'Times New Roman\',serif;max-width:600px;margin:0 auto;background-color:{PAGE_BG};">'
        f'<div style="text-align:center;padding-bottom:14px;margin-bottom:20px;border-bottom:2px solid {GOLD};">'
        f'<img src="{LOGO_URL}" width="90" alt="Sri Parvathi Jadala Ramalingeshwara Swamy" '
        f'style="width:90px;height:auto;border-radius:8px;display:block;margin:0 auto 8px;" />'
        f'<div style="font-size:17px;font-weight:bold;color:{MAROON};letter-spacing:1px;">AASHIRVACHANAM</div>'
        f'<div style="font-size:12px;color:{MUTED};">Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu</div>'
        '</div>'
        f'<div style="background:{CARD_BG};border:1px solid {BORDER};border-radius:10px;padding:24px;text-align:center;">'
        '<div style="font-size:30px;margin-bottom:10px;">\U0001F64F</div>'
        f'<div style="font-size:18px;color:{INK};margin-bottom:14px;">Dear <strong>{name}</strong>,</div>'
        f'<div style="font-size:15px;color:{INK};line-height:1.7;">{body}</div>'
        f'<div style="margin-top:20px;font-size:13px;color:{MUTED};font-style:italic;">'
        '&mdash; Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu</div>'
        '</div></div></td></tr></table>'
    )

def _compose_blessing(addressee: str, entry: dict, late: bool) -> tuple:
    """Subject and message for an `aashirvachanam` or `family_members` entry."""
    occasion = entry["occasion_type"]
    member = {"name": entry["name"], "relation": entry["relation"]} if "relation" in entry else None
    whose = f"your {entry['relation']}'s" if member else "your"
    late_for = f"{entry['day']} {calendar.month_name[entry['month']]}" if late else None
    subject = f"Aashirvachanam for {whose} {occasion} ({late_for})" if late else f"Aashirvachanam on {whose} {occasion}"
    return f"{subject} \U0001F64F", _build_aashirvachanam_message(addressee, occasion, for_family_member=member, late_for=late_for)

@api_router.post("/cron/aashirvachanam-blessings")
async def cron_send_aashirvachanam_blessings(request: Request):
    """Send today's blessings and any missed in the last few days. Safe to call
    late or more than once a day: see app/services/blessings.py."""
    if not CRON_SECRET or request.headers.get("X-Cron-Secret") != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing cron secret")

    today = datetime.now(IST).date()
    counts = await blessings.send_due_blessings(db, today, _compose_blessing, send_email_via_msg91)
    if counts["failed"] or counts["unconfirmed"]:
        # An error status, so the scheduler shows the run as failed. The next
        # run retries the failed ones; nobody who got theirs is emailed again.
        raise HTTPException(status_code=502, detail={"message": "Some blessings were not sent", **counts, "date": today.isoformat()})
    return {"message": "Blessings sent", **counts, "date": today.isoformat()}

@api_router.post("/admin/send-email")
async def admin_send_email(data: AdminSendEmail, user=Depends(require_permission("contact_messages:edit"))):
    await send_email_via_msg91([{"email": data.to}], subject=data.subject, message=data.message)
    return {"message": "Email sent"}

def _fmt_ist_date(date_str: str) -> str:
    return datetime.strptime(date_str, "%Y-%m-%d").strftime("%d %b %Y")

def _google_calendar_reminder_link(event_date_str: str, label: str) -> str:
    """Google's quick-add link can't set a custom reminder offset (only their
    full OAuth API can), so the 'reminder' is a separate all-day entry placed
    2 days before the real date, clearly labelled with the actual date."""
    event_date = datetime.strptime(event_date_str, "%Y-%m-%d").date()
    reminder_date = event_date - timedelta(days=2)
    reminder_end = reminder_date + timedelta(days=1)
    params = {
        "action": "TEMPLATE",
        "text": f"Reminder: {label} is in 2 days ({_fmt_ist_date(event_date_str)})",
        "dates": f"{reminder_date.strftime('%Y%m%d')}/{reminder_end.strftime('%Y%m%d')}",
        "details": f"{label} falls on {_fmt_ist_date(event_date_str)} at Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu.",
        "location": "Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu, Narketpally Mandal, Nalgonda District, Telangana",
    }
    return "https://calendar.google.com/calendar/render?" + urlencode(params)

    # The bulk-imported panchangam special_note field mixes traditional Hindu
    # panchangam symbol notation (Star/Circle markers - e.g. a blank/white circle
    # for Pournami, a solid/black circle for Amavasya - these are legitimate and
    # kept) with secular/other-religion calendar entries (national holidays,
    # Islamic dates, Christmas, etc.) mixed in with real Hindu festival names -
    # sometimes both on the same day, comma/semicolon separated (e.g. "Gauri
    # Tritiya, Ramzan (Eid-ul-Fitr)"). This is a Hindu temple's devotee
    # newsletter, so each item is filtered individually rather than
    # dropping/keeping a whole day's note as one unit.
_DIGEST_EXCLUDE_MARKERS = [
    "english new year", "new year's eve", "republic day", "independence day",
    "telangana formation day", "gandhi jayanti", "police martyrs",
    "sardar vallabhbhai patel", "may day", "christmas", "boxing day",
    "ramzan", "eid", "shab-e-miraj", "jamadi", "rajab",
    "dr. abdul kalam jayanti", "lal bahadur shastri",
]

def _clean_special_note(note: str) -> str:
    segments = [s.strip() for s in re.split(r"[;,]", note)]
    kept = [s for s in segments if s and not any(marker in s.lower() for marker in _DIGEST_EXCLUDE_MARKERS)]
    return ", ".join(kept)

async def _build_panchangam_digest():
    """Weekly newsletter content: next Amavasya/Pournami, any panchangam day in the
    next 2 weeks flagged with a special_note (how festivals are already tagged in
    admin-entered data), and current active News announcements."""
    today = datetime.now(IST).date()
    window_end = today + timedelta(days=14)

    next_dates = await get_next_purnima_amavasya(days=45)
    purnima = next_dates.get("purnima")
    amavasya = next_dates.get("amavasya")

    special_days_raw = await db.panchangam.find(
        {"date": {"$gte": today.isoformat(), "$lte": window_end.isoformat()}, "special_note": {"$nin": [None, ""]}},
        {"_id": 0, "date": 1, "special_note": 1},
    ).sort("date", 1).to_list(30)
    # Bare symbol markers (Star/Circle/Full Moon/Flower symbol - the print
    # calendar's own visual notation, meaningful on paper but not in an email)
    # are kept in the database per policy, but mean nothing to an email reader,
    # so they're dropped here at render time only - digest-only, not a DB write.
    _SYMBOL_ONLY_MARKERS = ["star symbol", "circle symbol", "blank circle", "solid black circle", "full moon symbol", "flower symbol"]
    special_days = []
    for d in special_days_raw:
        cleaned = _clean_special_note(d["special_note"])
        segments = [s.strip() for s in cleaned.split(",")]
        segments = [s for s in segments if s and not any(m in s.lower() for m in _SYMBOL_ONLY_MARKERS)]
        if segments:
            special_days.append({"date": d["date"], "note": ", ".join(segments)})

    news_items = await db.news.find({"active_flag": True}, {"_id": 0, "title": 1, "event_date": 1}).sort("created_at", -1).to_list(10)
    news_items = [n for n in news_items if not n.get("event_date") or n["event_date"] >= today.isoformat()][:5]

    # Inline-styled HTML matching the site's own maroon/gold palette, with the
    # real temple deity image (already hosted on the live site) as the header
    # logo. This is the {{message}} payload injected into the already-MSG91-
    # approved template, which supplies its own greeting/footer - so only the
    # digest content itself needs to look good.
    MAROON, GOLD, INK, MUTED, PAGE_BG, CARD_BG, BORDER = "#621B00", "#D4AF37", "#2D1B0E", "#8D6E63", "#FFFCF5", "#FFFFFF", "#E6DCCA"
    LOGO_URL = "https://cheruvugattu.online/Assets/Temple_Logo_Transparent.webp"

    def section_header(emoji, label):
        return (f'<div style="font-size:13px;font-weight:bold;color:{MAROON};text-transform:uppercase;'
                f'letter-spacing:0.5px;border-bottom:1px solid {BORDER};padding-bottom:6px;margin:20px 0 10px;">'
                f'{emoji} {label}</div>')

    def note_row(date_str, text, accent):
        cal_link = _google_calendar_reminder_link(date_str, text)
        return (f'<div style="padding:10px 14px;background:{CARD_BG};border-left:3px solid {accent};'
                f'border-radius:0 6px 6px 0;margin-bottom:8px;font-size:14px;color:{INK};">'
                f'<span style="font-weight:bold;">{_fmt_ist_date(date_str)}</span> &mdash; {text}'
                f'&nbsp;&nbsp;<a href="{cal_link}" style="font-size:11px;color:#C43E00;text-decoration:none;">\U0001F4C5 Remind me</a></div>')

    parts = [
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:{PAGE_BG};">'
        f'<tr><td align="center" style="padding:24px 12px;">'
        f'<div style="font-family:Georgia,\'Times New Roman\',serif;max-width:600px;margin:0 auto;background-color:{PAGE_BG};">',
        f'<div style="text-align:center;padding-bottom:14px;margin-bottom:16px;border-bottom:2px solid {GOLD};">',
        f'<img src="{LOGO_URL}" width="90" alt="Sri Parvathi Jadala Ramalingeshwara Swamy" '
        f'style="width:90px;height:auto;border-radius:8px;display:block;margin:0 auto 8px;" />',
        f'<div style="font-size:17px;font-weight:bold;color:{MAROON};letter-spacing:1px;">WEEKLY TEMPLE UPDATE</div>',
        f'<div style="font-size:12px;color:{MUTED};">Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam, Cheruvugattu</div>',
        '</div>',
    ]

    # Chronological order - whichever of Amavasya/Pournami falls first is shown first.
    moon_cards = sorted(
        [c for c in [
            {"label": "Pournami", "emoji": "\U0001F315", "data": purnima},
            {"label": "Amavasya", "emoji": "\U0001F311", "data": amavasya},
        ] if c["data"]],
        key=lambda c: c["data"]["date"],
    )
    if moon_cards:
        parts.append('<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:8px;"><tr>')
        for i, card in enumerate(moon_cards):
            is_first, is_last = i == 0, i == len(moon_cards) - 1
            radius = ("8px 0 0 8px" if is_first else "0 8px 8px 0") if len(moon_cards) > 1 else "8px"
            border_style = "border-left:none;" if not is_first else ""
            cal_link = _google_calendar_reminder_link(card["data"]["date"], card["label"])
            parts.append(
                f'<td style="width:50%;padding:14px;background:{CARD_BG};border:1px solid {BORDER};'
                f'{border_style}border-radius:{radius};text-align:center;">'
                f'<div style="font-size:22px;">{card["emoji"]}</div>'
                f'<div style="font-size:11px;letter-spacing:1px;color:{MUTED};text-transform:uppercase;">{card["label"]}</div>'
                f'<div style="font-size:15px;font-weight:bold;color:{INK};margin-bottom:6px;">{_fmt_ist_date(card["data"]["date"])}</div>'
                f'<a href="{cal_link}" style="font-size:10px;color:#C43E00;text-decoration:none;">\U0001F4C5 Remind me</a></td>'
            )
        parts.append('</tr></table>')

    if special_days:
        parts.append(section_header('\U0001FA94', 'Festivals &amp; Special Days (Next 2 Weeks)'))
        for d in special_days:
            parts.append(note_row(d["date"], d["note"], "#C43E00"))

    if news_items:
        parts.append(section_header('\U0001F4E2', 'Temple Announcements'))
        for n in news_items:
            parts.append(
                f'<div style="padding:10px 14px;background:{CARD_BG};border-left:3px solid {GOLD};'
                f'border-radius:0 6px 6px 0;margin-bottom:8px;font-size:14px;color:{INK};">{n["title"]}</div>'
            )

    if not (purnima or amavasya or special_days):
        parts.append(f'<p style="color:{MUTED};">No Amavasya, Pournami, or flagged festivals in the next two weeks.</p>')

    parts.append('</div></td></tr></table>')

    subject = f"Weekly Update - {today.strftime('%d %b %Y')}"
    return subject, "".join(parts)

@api_router.post("/cron/panchangam-digest")
async def cron_send_panchangam_digest(request: Request, test_email: Optional[str] = None):
    if not CRON_SECRET or request.headers.get("X-Cron-Secret") != CRON_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing cron secret")

    # test_email sends the real, current digest content to a single address only,
    # bypassing the newsletter list entirely - for previewing what subscribers
    # would actually receive without emailing them.
    if test_email:
        subject, message = await _build_panchangam_digest()
        await send_email_via_msg91([{"email": test_email}], subject=subject, message=message)
        return {"message": "Test digest sent", "sent": 1, "to": test_email, "subject": subject}

    subscribers = await db.newsletter.find({}, {"_id": 0, "email": 1}).to_list(None)
    if not subscribers:
        return {"message": "No subscribers to send to", "sent": 0}

    subject, message = await _build_panchangam_digest()
    sent = 0
    for i in range(0, len(subscribers), 500):
        batch = subscribers[i:i + 500]
        await send_email_via_msg91(batch, subject=subject, message=message)
        sent += len(batch)

    return {"message": "Digest sent", "sent": sent, "subject": subject}

# ==================== GOOGLE REVIEW REPLIES ====================
# AI-drafted replies are templated for now (see _draft_review_reply) rather
# than calling an LLM - easy to swap the template lookup for a real model
# call later without touching the sync/approve/reject flow around it.
STAR_RATING_MAP = {"FIVE": 5, "FOUR": 4, "THREE": 3, "TWO": 2, "ONE": 1}

REVIEW_REPLY_TEMPLATES = {
    5: "Namaste {name} garu, thank you for visiting Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam. We look forward to welcoming you again. Om Namo Bhagavate Ramalingaya \U0001F64F",
    4: "Namaste {name} garu, thank you for visiting Sri Parvathi Jadala Ramalingeshwara Swamy Devasthanam. We look forward to welcoming you again. Om Namo Bhagavate Ramalingaya \U0001F64F",
    3: "Thank you for your feedback, {name}. We appreciate you taking the time to share your experience and will work on improving where we can. Please feel free to contact the temple office on +91 94910 00701 with any specific concerns.",
    2: "We're sorry your experience didn't meet expectations, {name}. Please reach out to the temple office directly on +91 94910 00701 so we can understand and address your concerns.",
    1: "We're sorry to hear about your experience, {name}. Please contact the temple office on +91 94910 00701 so we can look into this and make it right.",
}

def _draft_review_reply(star_rating: int, reviewer_name: str) -> str:
    first_name = (reviewer_name or "").split(" ")[0] or "there"
    template = REVIEW_REPLY_TEMPLATES.get(star_rating, REVIEW_REPLY_TEMPLATES[3])
    return template.format(name=first_name)

@api_router.get("/admin/reviews")
async def admin_list_reviews(status: Optional[str] = None, user=Depends(require_permission("reviews:view"))):
    query = {"status": status} if status else {}
    return await db.google_reviews.find(query, {"_id": 0}).sort("create_time", -1).to_list(500)

@api_router.put("/admin/reviews/{review_id}/draft")
async def update_review_draft(review_id: str, data: ReviewDraftUpdate, user=Depends(require_permission("reviews:edit"))):
    result = await db.google_reviews.update_one({"id": review_id}, {"$set": {"draft_reply": data.draft_reply}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Review not found")
    return await db.google_reviews.find_one({"id": review_id}, {"_id": 0})

@api_router.post("/admin/reviews/sync")
async def sync_google_reviews(user=Depends(require_permission("reviews:edit"))):
    """Pull the latest reviews from Google Business Profile and cache them
    locally. Existing cached reviews are refreshed (in case the business
    owner replied directly from the Google app rather than through this
    screen) but never lose a draft that's still pending or rejected here."""
    try:
        # Several sequential HTTP calls to Google - keep them off the event loop.
        reviews = await asyncio.to_thread(syndication.fetch_reviews)
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Could not reach Google: {e}")

    # One lookup, one bulk update, one bulk insert - not a query or two per
    # review, which on the free-tier database took longer than the admin
    # site's 20 second request timeout for a 200 review sync.
    wanted = [r["name"] for r in reviews if r.get("name")]
    existing_by_id = {
        d["google_review_id"]: d
        for d in await db.google_reviews.find(
            {"google_review_id": {"$in": wanted}}, {"_id": 0, "google_review_id": 1, "status": 1}
        ).to_list(len(wanted) or 1)
    }
    updates, new_docs = [], []
    for r in reviews:
        google_review_id = r.get("name")
        if not google_review_id:
            continue
        star_rating = STAR_RATING_MAP.get(r.get("starRating"), 0)
        reviewer_name = (r.get("reviewer") or {}).get("displayName", "Devotee")
        existing_reply = r.get("reviewReply")
        existing = existing_by_id.get(google_review_id)
        if existing:
            update = {"comment": r.get("comment", ""), "synced_at": datetime.now(timezone.utc).isoformat()}
            if existing_reply and existing.get("status") not in ("approved", "already_replied"):
                update["status"] = "already_replied"
                update["posted_reply"] = existing_reply.get("comment", "")
                update["posted_at"] = existing_reply.get("updateTime")
            updates.append(UpdateOne({"google_review_id": google_review_id}, {"$set": update}))
            continue
        new_docs.append({
            "id": str(uuid.uuid4()),
            "google_review_id": google_review_id,
            "reviewer_name": reviewer_name,
            "reviewer_photo_url": (r.get("reviewer") or {}).get("profilePhotoUrl", ""),
            "star_rating": star_rating,
            "comment": r.get("comment", ""),
            "create_time": r.get("createTime", datetime.now(timezone.utc).isoformat()),
            "draft_reply": _draft_review_reply(star_rating, reviewer_name),
            "status": "already_replied" if existing_reply else "pending",
            "posted_reply": existing_reply.get("comment") if existing_reply else None,
            "posted_at": existing_reply.get("updateTime") if existing_reply else None,
            "synced_at": datetime.now(timezone.utc).isoformat(),
        })
    if updates:
        await db.google_reviews.bulk_write(updates, ordered=False)
    if new_docs:
        await db.google_reviews.insert_many(new_docs)
    new_count = len(new_docs)
    return {"fetched": len(reviews), "new": new_count}

@api_router.post("/admin/reviews/{review_id}/approve")
async def approve_review_reply(review_id: str, user=Depends(require_permission("reviews:edit"))):
    review = await db.google_reviews.find_one({"id": review_id}, {"_id": 0})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    if review["status"] in ("approved", "already_replied"):
        raise HTTPException(status_code=400, detail="This review already has a reply posted")
    if not (review.get("draft_reply") or "").strip():
        raise HTTPException(status_code=400, detail="Write a reply before approving")
    try:
        syndication.post_review_reply(review["google_review_id"], review["draft_reply"])
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except requests.RequestException as e:
        raise HTTPException(status_code=502, detail=f"Could not post reply to Google: {e}")
    await db.google_reviews.update_one({"id": review_id}, {"$set": {
        "status": "approved",
        "posted_reply": review["draft_reply"],
        "posted_at": datetime.now(timezone.utc).isoformat(),
    }})
    return await db.google_reviews.find_one({"id": review_id}, {"_id": 0})

@api_router.post("/admin/reviews/{review_id}/reject")
async def reject_review(review_id: str, user=Depends(require_permission("reviews:edit"))):
    result = await db.google_reviews.update_one({"id": review_id}, {"$set": {"status": "rejected"}})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Review not found")
    return await db.google_reviews.find_one({"id": review_id}, {"_id": 0})

# ==================== VISITOR STATS ROUTES ====================
@api_router.get("/visitor-stats")
async def get_visitor_stats():
    stats = await db.visitor_stats.find_one({"key": "main"}, {"_id": 0})
    if not stats:
        stats = {"total_visitors": 12847, "todays_visitors": 0, "last_reset_date": datetime.now(IST).strftime("%Y-%m-%d")}
    today = datetime.now(IST).strftime("%Y-%m-%d")
    if stats.get("last_reset_date") != today:
        await db.visitor_stats.update_one({"key": "main"}, {"$set": {"todays_visitors": 0, "last_reset_date": today}}, upsert=True)
        stats["todays_visitors"] = 0
    return stats

@api_router.post("/visitor-stats/track")
async def track_visitor():
    today = datetime.now(IST).strftime("%Y-%m-%d")
    result = await db.visitor_stats.find_one({"key": "main"})
    if not result:
        await db.visitor_stats.insert_one({"key": "main", "total_visitors": 12848, "todays_visitors": 1, "last_reset_date": today})
    else:
        update = {"$inc": {"total_visitors": 1, "todays_visitors": 1}}
        if result.get("last_reset_date") != today:
            update = {"$inc": {"total_visitors": 1}, "$set": {"todays_visitors": 1, "last_reset_date": today}}
        await db.visitor_stats.update_one({"key": "main"}, update)
    return {"message": "tracked"}

@api_router.get("/facebook-stats")
async def get_facebook_stats():
    return syndication.get_facebook_page_stats() or {}

# ==================== LIVE STREAM ROUTES ====================
@api_router.get("/live-streams")
async def get_live_streams():
    return await db.live_streams.find({}, {"_id": 0}).to_list(10)


# ==================== SEED DATA ====================
@api_router.post("/seed")
async def seed_data(request: Request):
    # Also a no-op once an admin exists (see below), but that alone isn't
    # enough: this creates the platform's first EO account with a hardcoded
    # username/password, so it must never be reachable by an unauthenticated
    # caller even on a fresh, unseeded database. Gated on a shared secret
    # rather than get_current_admin: requiring an existing admin JWT to
    # create the very first admin account is a bootstrap deadlock on any
    # fresh environment that hasn't been seeded yet.
    if not SEED_SECRET or request.headers.get("X-Seed-Secret") != SEED_SECRET:
        raise HTTPException(status_code=401, detail="Invalid or missing seed secret")
    admin_exists = await db.user_accounts.find_one({"username": "admin"})
    if admin_exists:
        return {"message": "Data already seeded"}
    admin = {"id": str(uuid.uuid4()), "name": "Temple EO", "mobile": "9000000001", "role": "EO", "username": "admin", "password_hash": hash_pw("admin123"), "active_flag": True}
    await db.user_accounts.insert_one(admin)
    sevas = [
        {"id": str(uuid.uuid4()), "name_english": "Abhishekam", "name_telugu": "అభిషేకం", "description": "Sacred bathing ritual of Sri Ramalingeshwara Swamy", "base_price": 200, "duration_minutes": 45, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "Please arrive 30 minutes before the scheduled time. Wear traditional attire.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Swamy Vari Masa Kalyanam", "name_telugu": "శ్రీ స్వామివారి మాసకళ్యాణం", "description": "Monthly celestial marriage ceremony of the Swamy, performed every Pournami", "base_price": 1116, "duration_minutes": 90, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 5, "max_persons_per_ticket": 4, "special_instructions": "Special occasion puja. Bring traditional items as instructed.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Ashtottaram", "name_telugu": "అష్టోత్తరం", "description": "Chanting of 108 sacred names of the deity", "base_price": 30, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 25, "max_persons_per_ticket": 4, "special_instructions": "Available on all days.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Swamy Vari Nija Abhishekam", "name_telugu": "శ్రీ స్వామివారి నిజాభిషేకం", "description": "Special abhishekam performed directly for the deity", "base_price": 1000, "duration_minutes": 60, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 8, "max_persons_per_ticket": 4, "special_instructions": "Full duration puja. Please be present throughout.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Kobbarikaya Mudupu", "name_telugu": "కొబ్బరికాయ ముడుపు", "description": "Offering of coconut as a vow to the deity", "base_price": 15, "duration_minutes": 10, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 30, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Swamy Vari Kalyanam", "name_telugu": "శ్రీ స్వామివారి కళ్యాణం", "description": "Celestial marriage ceremony of Lord Shiva and Goddess Parvathi", "base_price": 1000, "duration_minutes": 90, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 5, "max_persons_per_ticket": 4, "special_instructions": "Special occasion puja. Bring traditional items as instructed.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Kumkumarchana", "name_telugu": "కుంకుమార్చన", "description": "Special archana performed with sacred kumkum powder", "base_price": 30, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 25, "max_persons_per_ticket": 4, "special_instructions": "Special significance on Fridays.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Ammavari Alayam Pallaki Seva", "name_telugu": "శ్రీ అమ్మవారి ఆలయంలో పల్లకిసేవ", "description": "Palanquin procession seva at the Ammavari temple", "base_price": 350, "duration_minutes": 30, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Hanumanthudiki Abhishekam", "name_telugu": "హనుమంతుడికి అభిషేకం", "description": "Abhishekam for Sri Anjaneya Swamy", "base_price": 50, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Ammavari Alayam Vahana Seva", "name_telugu": "శ్రీ అమ్మవారి ఆలయంలో వాహనసేవ", "description": "Vehicle-borne procession seva at the Ammavari temple", "base_price": 500, "duration_minutes": 30, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Mokkubadi Samarpana", "name_telugu": "మొక్కుబడి సమర్పణ", "description": "Offering to fulfil a vow made to the deity", "base_price": 10, "duration_minutes": 10, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 30, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Yellamma Bonam", "name_telugu": "ఎల్లమ్మ బోనం", "description": "Bonam offering to Sri Yellamma Amma Vari", "base_price": 50, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Mokkubadi Kode Trippikattuta", "name_telugu": "మొక్కుబడి కోడె త్రిప్పికట్టుట", "description": "Offering of a young bull as a vow, traditionally after being blessed with children", "base_price": 500, "duration_minutes": 30, "is_online_bookable": False, "is_paroksha_available": False, "max_per_slot_default": 5, "max_persons_per_ticket": 4, "special_instructions": "Please contact the temple office in advance.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Odi Biyyam", "name_telugu": "ఒడిబియ్యం", "description": "Traditional rice offering ceremony", "base_price": 10, "duration_minutes": 10, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 30, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Vivaham", "name_telugu": "వివాహం", "description": "Wedding ceremony conducted at the temple", "base_price": 300, "duration_minutes": 120, "is_online_bookable": False, "is_paroksha_available": False, "max_per_slot_default": 2, "max_persons_per_ticket": 20, "special_instructions": "Please contact the temple office in advance to book.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Talaneelalu", "name_telugu": "తలనీలాలు", "description": "Tonsure offering as a vow to the deity", "base_price": 50, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 20, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Sri Satyanarayana Swamy Vratam", "name_telugu": "శ్రీ సత్యనారాయణ స్వామి వ్రతం", "description": "Traditional vratam of Sri Satyanarayana Swamy", "base_price": 300, "duration_minutes": 90, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 8, "max_persons_per_ticket": 6, "special_instructions": "Especially performed during Karthika Masam.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Vastu Samarpana", "name_telugu": "వస్తు సమర్పణ", "description": "Offering of items to the deity", "base_price": 5, "duration_minutes": 10, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 30, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Vahana Puja (4-Wheeler)", "name_telugu": "వాహనపూజ (నాలుగు చక్రాలు)", "description": "Puja for newly purchased four-wheelers", "base_price": 200, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Pratyeka Darshanam", "name_telugu": "ప్రత్యేక దర్శనం", "description": "Special expedited darshan of the deity", "base_price": 50, "duration_minutes": 15, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 40, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Bhari Vahana Puja (Lorry, JCB)", "name_telugu": "భారీ వాహనపూజ (లారీ, జెసిబి)", "description": "Puja for heavy vehicles such as lorries and JCBs", "base_price": 300, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Pancharathi", "name_telugu": "పంచహారతి", "description": "Five-lamp aarti offering to the deity", "base_price": 516, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Auto Puja", "name_telugu": "ఆటో పూజ", "description": "Puja for newly purchased auto-rickshaws", "base_price": 100, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Maha Abhishekam (Yellamma Alayam)", "name_telugu": "మహా అభిషేకం (ఎల్లమ్మ ఆలయం)", "description": "Grand abhishekam performed at the Yellamma temple", "base_price": 216, "duration_minutes": 45, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Vahana Puja (2-Wheeler)", "name_telugu": "వాహన పూజ (రెండు చక్రాలు)", "description": "Puja for newly purchased two-wheelers", "base_price": 50, "duration_minutes": 15, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 20, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Aakupuja (Anjaneya Swamy)", "name_telugu": "ఆకుపూజ (ఆంజనేయ స్వామివారికి)", "description": "Leaf-garland offering for Sri Anjaneya Swamy", "base_price": 216, "duration_minutes": 30, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "Especially performed on Sri Hanuman Jayanti.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Laksha Pushparchana", "name_telugu": "లక్ష పుష్పార్చన", "description": "Grand offering of one lakh flowers to the deity", "base_price": 1116, "duration_minutes": 90, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 5, "max_persons_per_ticket": 4, "special_instructions": "Conducted every Amavasya evening at 7 PM.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Mandala Pujalu", "name_telugu": "మండల పూజలు", "description": "41-day Mandala Deeksha pujas performed for devotees", "base_price": 216, "duration_minutes": 45, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Rudra Homam", "name_telugu": "రుద్రహోమం", "description": "Sacred fire ritual with Rudra Namakam Chamakam chanting", "base_price": 1116, "duration_minutes": 75, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 6, "max_persons_per_ticket": 4, "special_instructions": "Performed every month on Chaturdashi, the day before Amavasya.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Puttu Ventrukalu", "name_telugu": "పుట్టు వెంట్రుకలు", "description": "First-hair tonsure ceremony for infants", "base_price": 100, "duration_minutes": 20, "is_online_bookable": True, "is_paroksha_available": False, "max_per_slot_default": 15, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Chandi Homam", "name_telugu": "చండీ హోమం", "description": "Sacred fire ritual dedicated to Goddess Chandi, performed every Pournami", "base_price": 1116, "duration_minutes": 90, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 6, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Gotra Namarchana", "name_telugu": "గోత్ర నామార్చన", "description": "Archana performed by gotra and nakshatram", "base_price": 30, "duration_minutes": 15, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 25, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Sahasranamarchana", "name_telugu": "సహస్ర నామార్చన", "description": "Chanting of 1000 names of the deity during the puja", "base_price": 516, "duration_minutes": 60, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 8, "max_persons_per_ticket": 4, "special_instructions": "Full duration puja. Please be present throughout.", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Veda Ashirvachanam", "name_telugu": "వేద ఆశీర్వచనం", "description": "Vedic blessing ceremony by temple priests", "base_price": 516, "duration_minutes": 30, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Shanti Puja", "name_telugu": "శాంతి పూజ", "description": "Peace puja performed to ward off doshas", "base_price": 516, "duration_minutes": 45, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 10, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name_english": "Bhagavataradhana", "name_telugu": "భగవతారాధన", "description": "Devotional worship service dedicated to the Lord", "base_price": 1116, "duration_minutes": 60, "is_online_bookable": True, "is_paroksha_available": True, "max_per_slot_default": 8, "max_persons_per_ticket": 4, "special_instructions": "", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
    ]
    await db.sevas.insert_many(sevas)
    profiles = [
        {"id": str(uuid.uuid4()), "name": "Normal Day", "description": "Regular weekday schedule", "is_special_day_flag": False},
        {"id": str(uuid.uuid4()), "name": "Weekend", "description": "Saturday and Sunday schedule with extended hours", "is_special_day_flag": False},
        {"id": str(uuid.uuid4()), "name": "Pournami", "description": "Full moon day - special puja timings", "is_special_day_flag": True},
        {"id": str(uuid.uuid4()), "name": "Amavasya", "description": "New moon day", "is_special_day_flag": True},
        {"id": str(uuid.uuid4()), "name": "Maha Shivaratri", "description": "Annual grand festival of Lord Shiva", "is_special_day_flag": True},
    ]
    await db.day_profiles.insert_many(profiles)
    normal_id, weekend_id = profiles[0]["id"], profiles[1]["id"]
    slots = []
    for seva in sevas:
        for pid in [normal_id, weekend_id]:
            for st, et in [("06:00","07:00"),("08:00","09:00"),("10:00","11:00"),("16:00","17:00"),("18:00","19:00")]:
                slots.append({"id": str(uuid.uuid4()), "seva_id": seva["id"], "profile_id": pid, "date": None, "start_time": st, "end_time": et, "max_bookings": seva["max_per_slot_default"], "online_quota": seva["max_per_slot_default"]//2+2, "counter_quota": seva["max_per_slot_default"]//2})
    await db.schedule_slots.insert_many(slots)
    # Seed accommodations
    accommodations = [
        {"id": str(uuid.uuid4()), "name": "Siva Nilayam - AC Room", "name_telugu": "శివ నిలయం - ఏసీ రూమ్", "description": "Comfortable AC rooms with attached bathroom, hot water, and basic amenities", "room_type": "AC", "capacity": 3, "price_per_day": 800, "amenities": "AC, Attached Bathroom, Hot Water, TV, Bed Linen", "total_rooms": 10, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name": "Parvathi Sadanam - Non-AC Room", "name_telugu": "పార్వతి సదనం - నాన్ ఏసీ రూమ్", "description": "Clean non-AC rooms with fan and attached bathroom", "room_type": "Non-AC", "capacity": 3, "price_per_day": 400, "amenities": "Fan, Attached Bathroom, Hot Water, Bed Linen", "total_rooms": 15, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name": "Nandi Cottage", "name_telugu": "నంది కాటేజ్", "description": "Spacious cottage suitable for families with separate living area", "room_type": "Cottage", "capacity": 6, "price_per_day": 1500, "amenities": "AC, Kitchen, Living Room, 2 Bedrooms, Hot Water, TV", "total_rooms": 5, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "name": "Pilgrim Dormitory", "name_telugu": "యాత్రికుల డార్మిటరీ", "description": "Affordable dormitory beds for individual pilgrims", "room_type": "Dormitory", "capacity": 1, "price_per_day": 100, "amenities": "Fan, Common Bathroom, Locker", "total_rooms": 50, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
    ]
    await db.accommodations.insert_many(accommodations)
    # Seed news
    news_items = [
        {"id": str(uuid.uuid4()), "title": "Maha Shivaratri Brahmotsavams 2026", "title_telugu": "మహా శివరాత్రి బ్రహ్మోత్సవాలు 2026", "content": "Maha Shivaratri Brahmotsavams will be celebrated from February 20 to March 2, 2026. Special sevas and darshan timings will be announced soon. Devotees are requested to book accommodations in advance.", "content_telugu": "మహా శివరాత్రి బ్రహ్మోత్సవాలు ఫిబ్రవరి 20 నుండి మార్చి 2, 2026 వరకు జరుపబడతాయి. ప్రత్యేక సేవలు మరియు దర్శన సమయాలు త్వరలో ప్రకటించబడతాయి.", "is_important": True, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Online Booking Temporarily Paused", "title_telugu": "ఆన్‌లైన్ బుకింగ్ తాత్కాలికంగా నిలిపివేయబడింది", "content": "Online seva and accommodation booking is temporarily paused. Please contact the temple office directly to arrange sevas or accommodation until it resumes.", "content_telugu": "ఆన్‌లైన్ సేవ మరియు వసతి బుకింగ్ తాత్కాలికంగా నిలిపివేయబడింది. ఇది తిరిగి ప్రారంభమయ్యే వరకు దయచేసి నేరుగా దేవస్థాన కార్యాలయాన్ని సంప్రదించండి.", "is_important": True, "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
    ]
    await db.news.insert_many(news_items)
    # Seed gallery
    gallery_items = [
        {"id": str(uuid.uuid4()), "title": "Sri Jadala Ramalingeshwara Swamy", "image_url": "/Assets/Sri_Swamy_Varu_1.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Parvathi Devi Ammavaru", "image_url": "/Assets/Parvati_Devi_1.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Main Temple, Atop the Hill", "image_url": "/Assets/Main_Temple_Full_View_Up_Hill.webp", "category": "Temple", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Parvathi Devi Temple, Foot of the Hill", "image_url": "/Assets/Parvati_Devi_Temple_Panoramic_View_Down_Hill.webp", "category": "Temple", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Parvathi Devi Temple - Aerial View", "image_url": "/Assets/Parvati_Devi_Temple_Top_View_Down_Hill.webp", "category": "Temple", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Moodu Gundlu Shivalingam", "image_url": "/Assets/Mudu_Gundlu_Shivalingam_6.webp", "category": "Temple", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Moodu Gundlu - Abhishekam", "image_url": "/Assets/Mudu_Gundlu_Shivalingam_2.webp", "category": "Seva", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Moodu Gundlu - Alankaram", "image_url": "/Assets/Mudu_Gundlu_Shivalingam_5.webp", "category": "Seva", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Mallikarjuna Swamy", "image_url": "/Assets/Mallikharjuna_Swamy_Down_Hill_1.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Subrahmanya Swamy", "image_url": "/Assets/Subrahmanya_Swamy_Down_Hill.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Bhadrakali Ammavaru", "image_url": "/Assets/Bhadrakali_Ammavaru_Down_Hill.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Veerabhadra Swamy", "image_url": "/Assets/Veerabhadra_Swamy_Down_Hill.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Vighneshwara Swamy", "image_url": "/Assets/Ganapati_Swamy_Down_Hill.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Sri Anjaneya Swamy", "image_url": "/Assets/Anjaneya_Swamy_1.webp", "category": "Deities", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Brahmotsavam - Dhwajarohanam", "image_url": "/Assets/Brahmotsavam_Dhwajarohanam_1.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Brahmotsavam - Pavalimpu Seva", "image_url": "/Assets/Brahmotsavam_Pavalimpu_Seva_Decoratin_1.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Brahmotsavam - Pavalimpu Seva Mandapam", "image_url": "/Assets/Brahmotsavam_Pavalimpu_Seva_Decoratin_3.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Brahmotsavam - Alankara Ganapati", "image_url": "/Assets/Brahmotsavam_Alankara_Ganapati_2026.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Brahmotsavam - Cultural Performances", "image_url": "/Assets/Brahmotsavam_Cultural_Dance_1.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
        {"id": str(uuid.uuid4()), "title": "Utsava Murthulu", "image_url": "/Assets/Utsava_Murthulu_1.webp", "category": "Festival", "media_type": "PHOTO", "active_flag": True, "created_at": datetime.now(timezone.utc).isoformat()},
    ]
    await db.gallery.insert_many(gallery_items)
    # Seed live streams
    live_streams = [
        {"id": str(uuid.uuid4()), "name": "Temple Live Darshan", "description": "24x7 live darshan from the main sanctum", "stream_url": "", "platform": "YouTube", "is_live": False, "schedule_info": "Coming soon"},
        {"id": str(uuid.uuid4()), "name": "Temple TV Channel", "description": "Devotional programs, bhajans, and temple events", "stream_url": "", "platform": "YouTube", "is_live": False, "schedule_info": "Coming soon"},
    ]
    await db.live_streams.insert_many(live_streams)
    # Seed visitor stats
    await db.visitor_stats.insert_one({"key": "main", "total_visitors": 12847, "todays_visitors": 42, "last_reset_date": datetime.now(IST).strftime("%Y-%m-%d")})
    # Seed today's panchangam
    today_str = datetime.now(IST).strftime("%Y-%m-%d")
    panchangam_today = {
        "id": str(uuid.uuid4()), "date": today_str,
        "vaaram": datetime.now(IST).strftime("%A"), "vaaram_telugu": "",
        "masa": "Karthika Masam", "masa_telugu": "కార్తీక మాసం",
        "paksha": "Shukla Paksha", "paksha_telugu": "శుక్ల పక్షం",
        "tithi": "Panchami", "tithi_telugu": "పంచమి",
        "nakshatra": "Rohini", "nakshatra_telugu": "రోహిణి",
        "yoga": "Siddhi", "yoga_telugu": "సిద్ధి",
        "karana": "Bava", "karana_telugu": "బవ",
        "sunrise": "06:12 AM", "sunset": "06:02 PM",
        "rahu_kalam": "10:30 AM - 12:00 PM", "yamagandam": "07:30 AM - 09:00 AM",
        "gulika_kalam": "01:30 PM - 03:00 PM", "abhijit_muhurtam": "11:48 AM - 12:36 PM",
        "special_note": "Sample entry - update daily from the admin panel.",
        "special_note_telugu": "నమూనా వివరాలు - దయచేసి అడ్మిన్ ప్యానెల్ నుండి ప్రతిరోజూ నవీకరించండి.",
        "created_at": datetime.now(timezone.utc).isoformat()
    }
    await db.panchangam.insert_one(panchangam_today)
    # Seed live blog posts
    live_blog_posts = [
        {"id": str(uuid.uuid4()), "event_name": "Maha Shivaratri Brahmotsavams 2026", "event_name_telugu": "మహా శివరాత్రి బ్రహ్మోత్సవాలు 2026", "title": "Dhwajarohanam concludes successfully", "title_telugu": "ధ్వజారోహణం విజయవంతంగా ముగిసింది", "content": "The Brahmotsavams began this morning with the Dhwajarohanam ceremony atop the main temple, marking the formal start of the festival. Thousands of devotees gathered to witness the flag-hoisting ritual.", "content_telugu": "", "image_url": "/Assets/Brahmotsavam_Dhwajarohanam_1.webp", "is_pinned": True, "active_flag": True, "posted_at": datetime.now(timezone.utc).isoformat(), "posted_by": "Temple EO"},
        {"id": str(uuid.uuid4()), "event_name": "Maha Shivaratri Brahmotsavams 2026", "event_name_telugu": "మహా శివరాత్రి బ్రహ్మోత్సవాలు 2026", "title": "Evening cultural programs begin at 6 PM", "title_telugu": "", "content": "Cultural dance performances and devotional music programs will be held every evening at 6 PM near the Mukha Mandapam through the duration of the festival.", "content_telugu": "", "image_url": "/Assets/Brahmotsavam_Cultural_Dance_1.webp", "is_pinned": False, "active_flag": True, "posted_at": datetime.now(timezone.utc).isoformat(), "posted_by": "Temple EO"},
    ]
    await db.live_blog.insert_many(live_blog_posts)
    return {"message": "Seed data created successfully", "sevas": len(sevas), "profiles": len(profiles), "slots": len(slots), "accommodations": len(accommodations), "news": len(news_items), "gallery": len(gallery_items), "panchangam": 1, "live_blog": len(live_blog_posts)}

@api_router.post("/seed/stotrams")
async def seed_stotrams(user=Depends(require_permission("stotrams:create"))):
    """Create the stotram entries the temple chants, with their text left blank.

    Titles and seva links only - the text itself is entered by the Devasthanam
    from its own verified source, so nothing here asserts a wording.
    """
    if await db.stotrams.find_one({}):
        return {"message": "Stotrams already seeded"}

    async def seva_id_for(name_english):
        seva = await db.sevas.find_one({"name_english": name_english}, {"id": 1})
        return seva["id"] if seva else None

    entries = [
        ("Shiva Panchakshari Stotram", "శివ పంచాక్షరీ స్తోత్రం", "Shiva", None),
        ("Lingashtakam", "లింగాష్టకం", "Shiva", "Abhishekam"),
        ("Bilvashtakam", "బిల్వాష్టకం", "Shiva", "Abhishekam"),
        ("Rudrashtakam", "రుద్రాష్టకం", "Shiva", None),
        ("Sri Rudram - Namakam", "శ్రీ రుద్రం - నమకం", "Shiva", "Rudra Homam"),
        ("Sri Rudram - Chamakam", "శ్రీ రుద్రం - చమకం", "Shiva", "Rudra Homam"),
        ("Shiva Ashtottara Shatanamavali", "శివ అష్టోత్తర శతనామావళి", "Shiva", "Ashtottaram"),
        ("Shiva Sahasranama Stotram", "శివ సహస్రనామ స్తోత్రం", "Shiva", "Sahasranamarchana"),
        ("Shiva Tandava Stotram", "శివ తాండవ స్తోత్రం", "Shiva", None),
        ("Uma Maheswara Stotram", "ఉమా మహేశ్వర స్తోత్రం", "Shiva and Parvati", "Swamy Vari Kalyanam"),
        ("Ardhanarishvara Ashtakam", "అర్ధనారీశ్వర అష్టకం", "Shiva and Parvati", None),
        ("Parvati Ashtottara Shatanamavali", "పార్వతీ అష్టోత్తర శతనామావళి", "Parvati", "Kumkumarchana"),
    ]

    stotrams = []
    for order, (title, title_telugu, deity, seva_name) in enumerate(entries, start=1):
        stotrams.append({
            "id": str(uuid.uuid4()),
            "title": title,
            "title_telugu": title_telugu,
            "text_telugu": "",
            "deity": deity,
            "seva_id": await seva_id_for(seva_name) if seva_name else None,
            "display_order": order,
            "active_flag": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })

    await db.stotrams.insert_many(stotrams)
    linked = len([s for s in stotrams if s["seva_id"]])
    return {"message": "Stotrams seeded", "stotrams": len(stotrams), "linked_to_sevas": linked}

@api_router.head("/")
@api_router.get("/")
async def root():
    return {"message": "Sri Parvati Jadala Ramalingeshwara Swamy Devastanam API"}

@api_router.head("/health")
@api_router.get("/health")
async def health_check():
    services = {"backend": "ok"}
    overall_ok = True

    try:
        await db.command("ping")
        services["database"] = "ok"
    except Exception as e:
        services["database"] = f"error: {e}"
        overall_ok = False

    try:
        resp = await asyncio.to_thread(requests.get, "https://cheruvugattu.online", timeout=5)
        if resp.status_code < 400:
            services["frontend"] = "ok"
        else:
            services["frontend"] = f"error: HTTP {resp.status_code}"
            overall_ok = False
    except Exception as e:
        services["frontend"] = f"error: {e}"
        overall_ok = False

    # Live calls to these providers aren't made on every health check to avoid
    # burning OTP/messaging quota; this only reflects whether credentials are set.
    services["msg91"] = "configured" if os.environ.get("MSG91_AUTH_KEY") else "not configured"
    services["whatsapp"] = "configured" if os.environ.get("WHATSAPP_TOKEN") else "not configured"
    services["google_oauth"] = "configured" if os.environ.get("GOOGLE_CLIENT_ID") else "not configured"

    return {"status": "ok" if overall_ok else "degraded", "services": services}


# ==================== STAFF TO-DO (TASKS) ====================
# A small shared to-do list on the admin dashboard. The EO (and anyone with
# tasks:create) adds tasks for a staff member or a whole role; the person
# assigned answers with a status (Working on it / Completed / Need help) or a
# note, so the conversation about a task stays on the task. "Need help" flags
# it for the managers and emails TASK_ALERT_EMAIL when that is set.
TASK_ALERT_EMAIL = os.environ.get('TASK_ALERT_EMAIL', '')
TASK_STATUSES = {"in_progress", "completed", "need_help"}

class TaskCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    details: Optional[str] = ""
    due_date: Optional[str] = None          # YYYY-MM-DD, India date
    assigned_user_id: Optional[str] = None
    assigned_role: Optional[str] = None

class TaskUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    details: Optional[str] = None
    due_date: Optional[str] = None
    assigned_user_id: Optional[str] = None
    assigned_role: Optional[str] = None

TASK_IMAGE_TYPES = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
TASK_IMAGE_MAX_BYTES = 5 * 1024 * 1024
TASK_IMAGES_PER_MESSAGE = 4
# Voice messages: browsers record WebM/Ogg (Chrome, Firefox) or MP4 (Safari).
# The page stops recording at 2 minutes; 4 MB leaves room for that in any format.
TASK_AUDIO_TYPES = {"audio/webm": ".webm", "audio/ogg": ".ogg", "audio/mp4": ".m4a", "audio/mpeg": ".mp3"}
TASK_AUDIO_MAX_BYTES = 4 * 1024 * 1024

class TaskAudio(BaseModel):
    url: str
    seconds: int = Field(default=0, ge=0, le=600)

class TaskStatusUpdate(BaseModel):
    status: str
    text: Optional[str] = ""
    images: List[str] = []
    audio: Optional[TaskAudio] = None

class TaskMessage(BaseModel):
    text: Optional[str] = Field(default="", max_length=2000)
    images: List[str] = []
    audio: Optional[TaskAudio] = None

async def _task_permissions(admin: dict) -> tuple:
    role = await db.roles.find_one({"name": admin.get("role")}, {"_id": 0}) or {}
    perms = set(role.get("permissions", []))
    su = bool(role.get("is_superuser"))
    return su, (lambda perm: su or perm in perms)

def _is_task_assignee(task: dict, admin: dict) -> bool:
    if task.get("assigned_user_id"):
        return task["assigned_user_id"] == admin.get("sub")
    return bool(task.get("assigned_role")) and task["assigned_role"] == admin.get("role")

def _check_due_date(value: Optional[str]):
    if value:
        try:
            datetime.strptime(value, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="due_date must be YYYY-MM-DD")

async def _resolve_assignee(user_id: Optional[str], role: Optional[str]) -> dict:
    if user_id:
        user = await db.user_accounts.find_one({"id": user_id}, {"_id": 0, "id": 1, "name": 1, "role": 1})
        if not user:
            raise HTTPException(status_code=400, detail="That staff member was not found")
        return {"assigned_user_id": user["id"], "assigned_user_name": user["name"], "assigned_role": None}
    if role:
        if not await db.roles.find_one({"name": role}):
            raise HTTPException(status_code=400, detail="That role was not found")
        return {"assigned_user_id": None, "assigned_user_name": None, "assigned_role": role}
    return {"assigned_user_id": None, "assigned_user_name": None, "assigned_role": None}

def _thread_entry(admin: dict, kind: str, text: str = "", status: Optional[str] = None, images: Optional[list] = None, audio: Optional[dict] = None) -> dict:
    entry = {"id": str(uuid.uuid4()), "by_id": admin.get("sub"), "by_name": admin.get("name"),
             "kind": kind, "text": text, "at": _now_iso()}
    if status:
        entry["status"] = status
    if images:
        entry["images"] = images
    if audio:
        entry["audio"] = audio
    return entry

def _check_task_audio(task_id: str, audio: Optional[TaskAudio]) -> Optional[dict]:
    if not audio:
        return None
    if not R2_PUBLIC_URL or not audio.url.startswith(f"{R2_PUBLIC_URL}/tasks/{task_id}/"):
        raise HTTPException(status_code=400, detail="Voice message link must come from this task's uploads")
    return {"url": audio.url, "seconds": audio.seconds}

def _check_task_images(task_id: str, images: list) -> list:
    """Only links to this task's own uploads (see upload_task_image) are accepted."""
    if len(images) > TASK_IMAGES_PER_MESSAGE:
        raise HTTPException(status_code=400, detail=f"Up to {TASK_IMAGES_PER_MESSAGE} images per message")
    prefix = f"{R2_PUBLIC_URL}/tasks/{task_id}/"
    if any(not R2_PUBLIC_URL or not url.startswith(prefix) for url in images):
        raise HTTPException(status_code=400, detail="Image links must come from this task's uploads")
    return images

async def _visible_task(task_id: str, admin: dict) -> tuple:
    task = await db.tasks.find_one({"id": task_id}, {"_id": 0})
    _, can = await _task_permissions(admin)
    manager = can("tasks:view")
    if not task or not (manager or _is_task_assignee(task, admin) or task.get("created_by_id") == admin.get("sub")):
        raise HTTPException(status_code=404, detail="Task not found")
    return task, can

async def _email_need_help(task: dict, admin: dict, text: str):
    recipients = [{"email": e.strip()} for e in TASK_ALERT_EMAIL.split(",") if e.strip()]
    if not recipients:
        return
    message = (f"Namaste,\n\n{admin.get('name')} needs help with the task \"{task['title']}\".\n\n"
               f"Message: {text}\n\nOpen the admin dashboard to reply.")
    try:
        await send_email_via_msg91(recipients, f"Need help: {task['title']}", message)
    except Exception as e:
        logger.warning(f"Task help email failed for {task['id']}: {e}")

@api_router.get("/admin/tasks")
async def list_tasks(admin=Depends(get_current_admin)):
    _, can = await _task_permissions(admin)
    if can("tasks:view"):
        query = {}
    else:
        query = {"$or": [{"assigned_user_id": admin.get("sub")},
                         {"assigned_user_id": None, "assigned_role": admin.get("role")},
                         {"created_by_id": admin.get("sub")}]}
    tasks = await db.tasks.find(query, {"_id": 0}).to_list(500)
    for t in tasks:
        t["is_mine"] = _is_task_assignee(t, admin)
    # Unfinished first, soonest due first (no due date last); finished at the end, newest first.
    tasks.sort(key=lambda t: (t.get("status") == "completed", t.get("due_date") or "9999-12-31", t.get("created_at", "")))
    return {"tasks": tasks, "can_create": can("tasks:create"), "can_edit": can("tasks:edit"), "can_delete": can("tasks:delete")}

@api_router.get("/admin/tasks/assignees")
async def list_task_assignees(admin=Depends(require_permission("tasks:create"))):
    users = await db.user_accounts.find({"active_flag": True}, {"_id": 0, "id": 1, "name": 1, "role": 1}).sort("name", 1).to_list(500)
    roles = [r["name"] for r in await db.roles.find({}, {"_id": 0, "name": 1}).sort("name", 1).to_list(100)]
    return {"users": users, "roles": roles}

@api_router.post("/admin/tasks")
async def create_task(data: TaskCreate, admin=Depends(require_permission("tasks:create"))):
    _check_due_date(data.due_date)
    now = _now_iso()
    task = {"id": str(uuid.uuid4()), "title": data.title.strip(), "details": (data.details or "").strip(),
            "due_date": data.due_date or None, "status": "open",
            **(await _resolve_assignee(data.assigned_user_id, data.assigned_role)),
            "created_by_id": admin.get("sub"), "created_by_name": admin.get("name"),
            "created_at": now, "updated_at": now, "thread": [],
            "needs_attention": False, "new_for_managers": False, "new_for_assignee": True}
    await db.tasks.insert_one(dict(task))
    return task

@api_router.put("/admin/tasks/{task_id}")
async def update_task(task_id: str, data: TaskUpdate, admin=Depends(require_permission("tasks:edit"))):
    task = await db.tasks.find_one({"id": task_id}, {"_id": 0})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    fields = data.model_dump(exclude_unset=True)
    _check_due_date(fields.get("due_date"))
    changes, notes = {}, []
    for key in ("title", "details"):
        if key in fields and fields[key] is not None:
            changes[key] = fields[key].strip()
    if "due_date" in fields and (fields["due_date"] or None) != task.get("due_date"):
        changes["due_date"] = fields["due_date"] or None
        notes.append(f"Due date changed to {changes['due_date']}" if changes["due_date"] else "Due date removed")
    if "assigned_user_id" in fields or "assigned_role" in fields:
        who = await _resolve_assignee(fields.get("assigned_user_id"), fields.get("assigned_role"))
        if (who["assigned_user_id"], who["assigned_role"]) != (task.get("assigned_user_id"), task.get("assigned_role")):
            changes.update(who)
            notes.append(f"Reassigned to {who['assigned_user_name'] or who['assigned_role'] or 'nobody'}")
    if not changes:
        return task
    changes.update(updated_at=_now_iso(), new_for_assignee=True, needs_attention=False)
    update = {"$set": changes}
    if notes:
        update["$push"] = {"thread": {"$each": [_thread_entry(admin, "change", n) for n in notes]}}
    await db.tasks.update_one({"id": task_id}, update)
    return await db.tasks.find_one({"id": task_id}, {"_id": 0})

@api_router.delete("/admin/tasks/{task_id}")
async def delete_task(task_id: str, admin=Depends(require_permission("tasks:delete"))):
    result = await db.tasks.delete_one({"id": task_id})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"message": "Task deleted"}

@api_router.post("/admin/tasks/{task_id}/status")
async def set_task_status(task_id: str, data: TaskStatusUpdate, background_tasks: BackgroundTasks, admin=Depends(get_current_admin)):
    task, can = await _visible_task(task_id, admin)
    if data.status not in TASK_STATUSES:
        raise HTTPException(status_code=400, detail="Unknown status")
    if not (_is_task_assignee(task, admin) or can("tasks:edit")):
        raise HTTPException(status_code=403, detail="Only the person assigned can update this task")
    text = (data.text or "").strip()
    images = _check_task_images(task_id, data.images)
    audio = _check_task_audio(task_id, data.audio)
    if data.status == "need_help" and not text and not audio:
        raise HTTPException(status_code=400, detail="Please write what help you need")
    by_assignee = _is_task_assignee(task, admin)
    changes = {"status": data.status, "updated_at": _now_iso(),
               "needs_attention": data.status == "need_help"}
    if by_assignee:
        changes["new_for_managers"] = True
    else:
        changes["new_for_assignee"] = True
    await db.tasks.update_one({"id": task_id}, {"$set": changes, "$push": {"thread": _thread_entry(admin, "status", text, data.status, images, audio)}})
    if data.status == "need_help":
        background_tasks.add_task(_email_need_help, task, admin, text)
    return await db.tasks.find_one({"id": task_id}, {"_id": 0})

@api_router.post("/admin/tasks/{task_id}/messages")
async def add_task_message(task_id: str, data: TaskMessage, admin=Depends(get_current_admin)):
    task, _ = await _visible_task(task_id, admin)
    text = (data.text or "").strip()
    images = _check_task_images(task_id, data.images)
    audio = _check_task_audio(task_id, data.audio)
    if not text and not images and not audio:
        raise HTTPException(status_code=400, detail="Write a message, add an image or record a voice message")
    by_assignee = _is_task_assignee(task, admin)
    changes = {"updated_at": _now_iso()}
    if by_assignee:
        changes["new_for_managers"] = True
    else:
        # A manager's reply answers the "Need help" flag.
        changes.update(new_for_assignee=True, needs_attention=False)
    await db.tasks.update_one({"id": task_id}, {"$set": changes, "$push": {"thread": _thread_entry(admin, "note", text, images=images, audio=audio)}})
    return await db.tasks.find_one({"id": task_id}, {"_id": 0})

@api_router.post("/admin/tasks/{task_id}/images")
async def upload_task_image(task_id: str, file: UploadFile = File(...), admin=Depends(get_current_admin)):
    """Anyone who can see the task can attach images to its conversation - not
    gated on gallery permissions. Files go to R2 under tasks/<task id>/; the
    browser shrinks photos before upload, this just enforces type and size."""
    await _visible_task(task_id, admin)
    if not R2_ACCOUNT_ID or not R2_ACCESS_KEY_ID or not R2_SECRET_ACCESS_KEY or not R2_PUBLIC_URL:
        raise HTTPException(status_code=500, detail="Image storage is not configured")
    extension = TASK_IMAGE_TYPES.get(file.content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="Only JPEG, PNG or WebP images can be attached")
    body = await file.read(TASK_IMAGE_MAX_BYTES + 1)
    if len(body) > TASK_IMAGE_MAX_BYTES:
        raise HTTPException(status_code=400, detail="Image is larger than 5 MB")
    key = f"tasks/{task_id}/{uuid.uuid4()}{extension}"
    await asyncio.to_thread(_r2_client().upload_fileobj, io.BytesIO(body), R2_BUCKET_NAME, key, ExtraArgs={"ContentType": file.content_type})
    return {"url": f"{R2_PUBLIC_URL}/{key}"}

@api_router.post("/admin/tasks/{task_id}/audio")
async def upload_task_audio(task_id: str, file: UploadFile = File(...), admin=Depends(get_current_admin)):
    """Voice messages for a task's conversation, stored next to its images."""
    await _visible_task(task_id, admin)
    if not R2_ACCOUNT_ID or not R2_ACCESS_KEY_ID or not R2_SECRET_ACCESS_KEY or not R2_PUBLIC_URL:
        raise HTTPException(status_code=500, detail="Storage is not configured")
    content_type = (file.content_type or "").split(";")[0].strip()
    extension = TASK_AUDIO_TYPES.get(content_type)
    if not extension:
        raise HTTPException(status_code=400, detail="This recording format isn't supported")
    body = await file.read(TASK_AUDIO_MAX_BYTES + 1)
    if len(body) > TASK_AUDIO_MAX_BYTES:
        raise HTTPException(status_code=400, detail="Voice message is too long")
    key = f"tasks/{task_id}/{uuid.uuid4()}{extension}"
    await asyncio.to_thread(_r2_client().upload_fileobj, io.BytesIO(body), R2_BUCKET_NAME, key, ExtraArgs={"ContentType": content_type})
    return {"url": f"{R2_PUBLIC_URL}/{key}"}

@api_router.post("/admin/tasks/{task_id}/seen")
async def mark_task_seen(task_id: str, admin=Depends(get_current_admin)):
    task, _ = await _visible_task(task_id, admin)
    flag = "new_for_assignee" if _is_task_assignee(task, admin) else "new_for_managers"
    await db.tasks.update_one({"id": task_id}, {"$set": {flag: False}})
    return {"ok": True}

app.include_router(api_router)
app.include_router(volunteer.router)
app.include_router(contact.router)
app.include_router(whatsapp.router)
app.include_router(chat.router)

@app.on_event("startup")
async def ensure_system_roles():
    """Idempotently seeds the 4 built-in roles into the `roles` collection
    on every boot. Only inserts roles that don't exist yet - an is_system
    role's permissions are fixed by SYSTEM_ROLES above and can't be edited
    via the API, so there's nothing to reconcile on an existing document."""
    for role in SYSTEM_ROLES:
        if not await db.roles.find_one({"name": role["name"]}):
            await db.roles.insert_one({
                "id": str(uuid.uuid4()),
                "name": role["name"],
                "permissions": role["permissions"],
                "is_superuser": role["is_superuser"],
                "is_system": True,
                "created_at": datetime.now(timezone.utc).isoformat(),
            })

@app.on_event("shutdown")
async def shutdown_db_client():
    try:
        from app.database.db import client
        client.close()
    except Exception:
        pass
