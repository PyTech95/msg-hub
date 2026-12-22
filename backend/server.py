"""
NSTU - FastAPI backend
Multi-channel communications platform (SMS, WhatsApp, RCS, Voice).
Mock provider adapters allow full end-to-end demo without live credentials.
"""
from dotenv import load_dotenv
from pathlib import Path
ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

import os
import io
import csv
import uuid
import json
import hmac
import hashlib
import random
import asyncio
import logging
import secrets
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Literal, Tuple

import bcrypt
import httpx
import jwt
import pyotp
import qrcode
import qrcode.image.svg
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Request, Response, BackgroundTasks, UploadFile, File, Form, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket
from pydantic import BaseModel, Field, EmailStr, ConfigDict

# ───────────────────────────── Setup ─────────────────────────────
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s — %(message)s")
log = logging.getLogger("cpaas")

MONGO_URL = os.environ["MONGO_URL"]
DB_NAME = os.environ["DB_NAME"]
JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALG = "HS256"
ACCESS_TTL_MIN = 60         # 1 hour access token
REFRESH_TTL_DAYS = 7        # 7 day refresh token

client = AsyncIOMotorClient(MONGO_URL)
db = client[DB_NAME]
media_fs = AsyncIOMotorGridFSBucket(db, bucket_name="wa_media")

app = FastAPI(title="tezsandesh.digital API", version="1.0.0")
api = APIRouter(prefix="/api")

# Per-IP rate limiter (in-memory for single-pod dev; use `storage_uri=redis://…`
# for multi-pod prod). Applied only on abuse-sensitive endpoints (auth, webhook).
limiter = Limiter(key_func=get_remote_address, default_limits=[])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# CORS: `allow_origins="*"` is incompatible with `allow_credentials=True` per the
# CORS spec (browsers reject credentialed requests when the ACAO header is `*`).
# When CORS_ORIGINS is unset we allow credentialed same-origin dev by echoing the
# Origin via a regex; production MUST set CORS_ORIGINS to explicit URLs.
_cors_origins_env = (os.environ.get("CORS_ORIGINS") or "").strip()
if _cors_origins_env and _cors_origins_env != "*":
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in _cors_origins_env.split(",") if o.strip()],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    app.add_middleware(
        CORSMiddleware,
        allow_origin_regex=".*",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# ─────────────────────── Prometheus metrics ───────────────────────
# Lightweight in-process counters + histograms. Scrape `/api/metrics`.
from prometheus_client import Counter, Histogram, Gauge, CONTENT_TYPE_LATEST, generate_latest
import time as _time

REQ_TOTAL = Counter("cpaas_http_requests_total", "HTTP requests", ["method", "path", "status"])
REQ_LATENCY = Histogram("cpaas_http_request_seconds", "HTTP request latency (s)",
                        ["method", "path"], buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
MSG_TOTAL = Counter("cpaas_messages_total", "Outbound messages sent",
                    ["channel", "status"])
BROADCAST_QUEUE_DEPTH = Gauge("cpaas_broadcast_queue_depth", "Pending broadcast task count")
CELERY_WORKERS = Gauge("cpaas_celery_workers_alive", "Number of alive Celery workers")
ACTIVE_TENANTS = Gauge("cpaas_active_tenants", "Active tenant companies")
WA_CONFIGS_LIVE = Gauge("cpaas_wa_configs_live", "Tenant WA configs live (mock=False)")


@app.middleware("http")
async def _prometheus_middleware(request: Request, call_next):
    start = _time.perf_counter()
    # Normalize path: replace /api/foo/<uuid>/bar → /api/foo/{id}/bar to avoid
    # metric-cardinality explosion. Only bucket by the route pattern.
    route_path = request.scope.get("route").path if request.scope.get("route") else request.url.path
    method = request.method
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        elapsed = _time.perf_counter() - start
        try:
            REQ_TOTAL.labels(method, route_path, str(status_code)).inc()
            REQ_LATENCY.labels(method, route_path).observe(elapsed)
        except Exception:
            pass


@app.get("/api/metrics", include_in_schema=False)
async def metrics():
    """Prometheus scrape endpoint. Emits process + platform gauges."""
    # Refresh gauges before rendering — cheap Mongo aggregates.
    try:
        ACTIVE_TENANTS.set(await db.companies.count_documents({"is_active": True}))
        WA_CONFIGS_LIVE.set(await db.company_whatsapp_configs.count_documents({"is_active": True, "mock": False}))
        # Broadcast queue depth via Redis LLEN on the celery default queue
        try:
            import redis  # noqa: WPS433 (local import — optional)
            r = redis.Redis.from_url(os.environ.get("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0"))
            BROADCAST_QUEUE_DEPTH.set(r.llen("celery"))
        except Exception:
            BROADCAST_QUEUE_DEPTH.set(-1)
        # Celery worker health
        try:
            from celery_app import celery_app as _capp
            insp = _capp.control.inspect(timeout=1)
            pong = insp.ping() or {}
            CELERY_WORKERS.set(len(pong))
        except Exception:
            CELERY_WORKERS.set(-1)
    except Exception as e:
        log.warning("metrics gauge refresh failed: %s", e)
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ─────────────────────── Security headers middleware ───────────────────────
# Adds baseline hardening headers on every response. CSP is intentionally
# permissive on connect-src / img-src because the SPA calls the same origin
# API and loads GridFS media inline. Tighten via env when going fully public.
_CSP_DEFAULT = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://connect.facebook.net https://checkout.razorpay.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data: blob: https:; "
    "media-src 'self' blob: https:; "
    "connect-src 'self' ws: wss: https:; "
    "frame-src https://www.facebook.com https://web.facebook.com https://api.razorpay.com https://checkout.razorpay.com; "
    "frame-ancestors 'self' https://developers.facebook.com https://business.facebook.com https://www.facebook.com; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_CSP = (os.environ.get("CSP_POLICY") or _CSP_DEFAULT).strip()


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    # Baseline OWASP-recommended headers
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy",
                                "camera=(), microphone=(), geolocation=(), payment=(self)")
    # HSTS only over https (browsers ignore it on http)
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security",
                                    "max-age=31536000; includeSubDomains")
    # Skip CSP on the docs & openapi endpoints so Swagger UI keeps working.
    path = request.url.path
    if not (path.startswith("/docs") or path.startswith("/redoc") or path == "/openapi.json"):
        response.headers.setdefault("Content-Security-Policy", _CSP)
    return response


# Harden auth cookies: on HTTPS we set Secure=True. Development on plain HTTP
# keeps Secure=False so cookies work locally. Controlled by COOKIE_SECURE env.
COOKIE_SECURE = (os.environ.get("COOKIE_SECURE") or "auto").lower()
def _cookie_secure(request: Request) -> bool:
    if COOKIE_SECURE == "true": return True
    if COOKIE_SECURE == "false": return False
    return request.url.scheme == "https"

# ───────────────────────── Helpers ─────────────────────────
def now_utc() -> datetime:
    return datetime.now(timezone.utc)

def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()

def new_id() -> str:
    return str(uuid.uuid4())

def hash_pw(p: str) -> str:
    return bcrypt.hashpw(p.encode(), bcrypt.gensalt()).decode()

def verify_pw(p: str, h: str) -> bool:
    try:
        return bcrypt.checkpw(p.encode(), h.encode())
    except Exception:
        return False

def make_token(user: dict) -> str:
    payload = {
        "sub": user["id"],
        "email": user["email"],
        "role": user["role"],
        "tv": user.get("token_version", 1),
        "type": "access",
        "exp": now_utc() + timedelta(minutes=ACCESS_TTL_MIN),
        "iat": now_utc(),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALG)


def make_refresh_token(user: dict) -> str:
    """Long-lived refresh token — same signing key, distinct `type` claim so it can never be
    used as an access token. Revocation happens automatically via `token_version` bump
    (change-password / disable-user)."""
    payload = {
        "sub": user["id"],
        "tv": user.get("token_version", 1),
        "type": "refresh",
        "exp": now_utc() + timedelta(days=REFRESH_TTL_DAYS),
        "iat": now_utc(),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALG)

def clean(doc: Optional[dict]) -> Optional[dict]:
    if not doc:
        return doc
    doc.pop("_id", None)
    doc.pop("password_hash", None)
    return doc

async def audit(action: str, target_type: str = "", target_id: str = "",
                actor: Optional[dict] = None, meta: Optional[dict] = None) -> None:
    """Record a structured audit event. Best-effort; never raises."""
    try:
        await db.audit_logs.insert_one({
            "id": new_id(),
            "action": action,
            "target_type": target_type,
            "target_id": target_id,
            "actor_id": (actor or {}).get("id"),
            "actor_email": (actor or {}).get("email"),
            "actor_role": (actor or {}).get("role"),
            "company_id": (actor or {}).get("company_id"),
            "meta": meta or {},
            "created_at": iso(now_utc()),
        })
    except Exception as e:
        log.warning(f"audit failed: {e}")

# ───────────────────────── Auth Dependencies ─────────────────────────
async def current_user(request: Request) -> dict:
    token = request.cookies.get("access_token")
    if not token:
        auth = request.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:]
    if not token:
        raise HTTPException(401, "Not authenticated")

    # API-key path: tokens shaped `tk_<8hex>_<secret>` are our developer API keys
    # (not JWT). Look them up and return a synthetic user tied to the tenant.
    if token.startswith("tk_") and "_" in token[3:]:
        parts = token.split("_", 2)
        if len(parts) == 3:
            prefix = f"{parts[0]}_{parts[1]}"
            secret_plain = parts[2]
            key = await db.api_keys.find_one({"key_prefix": prefix, "revoked_at": None}, {"_id": 0})
            if key and bcrypt.checkpw(secret_plain.encode(), key["hashed_secret"].encode()):
                await db.api_keys.update_one({"id": key["id"]},
                                             {"$set": {"last_used_at": iso(now_utc())}})
                return {
                    "id": f"apikey:{key['id']}",
                    "email": f"apikey:{prefix}@system",
                    "name": key["name"],
                    "role": "admin",
                    "company_id": key.get("company_id"),
                    "token_version": 1,
                    "auth_source": "api_key",
                    "scopes": key.get("scopes", []),
                }
        raise HTTPException(401, "Invalid API key")

    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token")
    # Refresh tokens must NEVER be accepted as access tokens (older tokens without
    # a `type` claim are treated as access for backwards compatibility).
    if payload.get("type") == "refresh":
        raise HTTPException(401, "Refresh token cannot be used for API calls")
    user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(401, "User not found")
    if payload.get("tv", 1) != user.get("token_version", 1):
        raise HTTPException(401, "Token revoked. Please log in again.")
    return user

def require_roles(*roles: str):
    """Allow user if their role is in `roles`, OR if their role level >= the min level of `roles`.
    super_admin always allowed. Enables role hierarchy (manager can do agent's actions)."""
    async def _dep(user: dict = Depends(current_user)) -> dict:
        r = user.get("role")
        if r == "super_admin" or r in roles:
            return user
        user_level = ROLE_LEVEL.get(r, 0)
        min_required = min((ROLE_LEVEL.get(x, 99) for x in roles), default=99)
        if user_level >= min_required:
            return user
        raise HTTPException(403, f"Requires role: {roles}")
    return _dep

def platform_only(*roles: str):
    """Role check + must be a platform user (no company_id). Blocks company-scoped users."""
    async def _dep(user: dict = Depends(require_roles(*roles))) -> dict:
        if user.get("company_id"):
            raise HTTPException(403, "Platform-level access required")
        return user
    return _dep

# ───────────────────────── Realtime WebSocket hub ─────────────────────────
class WSHub:
    """In-memory pub/sub keyed by company_id. Broadcasts events to all connected tenant clients.
    For horizontal scaling, swap to Redis pub/sub later (interface stays the same)."""

    def __init__(self) -> None:
        self._subs: Dict[str, set] = {}
        self._lock = asyncio.Lock()

    async def register(self, company_id: str, ws: WebSocket) -> None:
        async with self._lock:
            self._subs.setdefault(company_id, set()).add(ws)

    async def unregister(self, company_id: str, ws: WebSocket) -> None:
        async with self._lock:
            self._subs.get(company_id, set()).discard(ws)

    async def broadcast(self, company_id: Optional[str], event: Dict[str, Any]) -> None:
        if not company_id:
            return
        stale: List[WebSocket] = []
        for ws in list(self._subs.get(company_id, set())):
            try:
                await ws.send_json(event)
            except Exception:
                stale.append(ws)
        if stale:
            async with self._lock:
                for ws in stale:
                    self._subs.get(company_id, set()).discard(ws)


ws_hub = WSHub()

# ───────────────────────── Multi-tenant helpers ─────────────────────────
def cflt(user: dict, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Tenant filter: company users see only their company's data; platform super admin sees all."""
    flt: Dict[str, Any] = dict(extra or {})
    if user.get("company_id"):
        flt["company_id"] = user["company_id"]
    return flt

async def with_company(user: dict) -> dict:
    if user.get("company_id"):
        comp = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0, "name": 1})
        user["company_name"] = (comp or {}).get("name")
    return user

# ───────────────────────── Pydantic Models ─────────────────────────
Channel = Literal["sms", "whatsapp", "rcs", "voice", "email", "slack"]
Role = Literal["super_admin", "admin", "manager", "agent"]

# Role hierarchy (higher index = more privileges). Managers can do anything an agent can.
ROLE_LEVEL = {"agent": 1, "manager": 2, "admin": 3, "super_admin": 4}

class LoginIn(BaseModel):
    email: EmailStr
    password: str
    otp: Optional[str] = None

class RegisterIn(BaseModel):
    email: EmailStr
    password: str
    name: str
    role: Role = "agent"

class UserOut(BaseModel):
    id: str
    email: str
    name: str
    role: str
    created_at: str

class ContactIn(BaseModel):
    name: str
    phone: str
    email: Optional[str] = None
    tags: List[str] = []
    list_ids: List[str] = []
    dnd: bool = False
    notes: Optional[str] = None
    custom_fields: Dict[str, Any] = {}

class ContactUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    tags: Optional[List[str]] = None
    list_ids: Optional[List[str]] = None
    dnd: Optional[bool] = None
    opted_out: Optional[bool] = None
    notes: Optional[str] = None
    custom_fields: Optional[Dict[str, Any]] = None

class ListIn(BaseModel):
    name: str
    description: Optional[str] = None

class TemplateIn(BaseModel):
    name: str
    channel: Channel
    body: str
    variables: List[str] = []
    media_url: Optional[str] = None
    category: Optional[str] = None  # marketing, utility, authentication
    status: str = "approved"  # approved | pending | rejected

class CampaignIn(BaseModel):
    name: str
    channel: Channel
    template_id: Optional[str] = None    # optional when a WhatsApp Meta template is used
    list_ids: List[str] = []
    contact_ids: List[str] = []
    schedule_at: Optional[str] = None  # ISO; None = send now
    variables_map: Dict[str, Any] = {}
    # WhatsApp only: send an APPROVED Meta template (bypasses 24-hour session window)
    wa_template_name: Optional[str] = None
    wa_template_language: Optional[str] = "en_US"
    wa_template_components: Optional[List[Dict[str, Any]]] = None
    wa_template_body_preview: Optional[str] = None   # human-readable copy stored for the review step
    # NEW — per-variable mapping. Keys are unique per-component slot:
    #   header_1, header_2, ...           (variables inside HEADER text)
    #   body_1, body_2, body_3, ...       (variables inside BODY text)
    #   button_<i>_1                      (variable inside a URL button at index <i>)
    #   header_media_url                  (media URL for IMAGE/VIDEO/DOCUMENT header)
    # Each mapping value:
    #   { "source_type": "static" | "contact_field" | "custom_field",
    #     "field": "<contact key>",      (for contact_field / custom_field)
    #     "value": "<static value>",     (for static)
    #     "fallback": "<fallback text>"  (optional, used when the field is empty) }
    variable_mappings: Optional[Dict[str, Dict[str, Any]]] = None

class SendMessageIn(BaseModel):
    channel: Channel
    contact_id: str
    body: str = ""
    media_url: Optional[str] = None
    # WhatsApp-only: send an approved Meta template instead of free-form text.
    # Free-form text only delivers when the recipient messaged the business in the last 24h.
    # Templates (e.g. "hello_world") always deliver regardless.
    template_name: Optional[str] = None
    template_language: Optional[str] = "en_US"
    template_components: Optional[List[Dict[str, Any]]] = None
    # Multi-number: which WhatsApp phone_number_id to send from. None → tenant's primary number.
    phone_number_id: Optional[str] = None

class CallIn(BaseModel):
    contact_id: str
    notes: Optional[str] = None

class ProviderIn(BaseModel):
    name: str
    channel: Channel
    provider_key: str  # twilio | gupshup | exotel | rbm | mock
    config: Dict[str, Any] = {}
    is_active: bool = True
    mock: bool = True

class WebhookIn(BaseModel):
    channel: Channel
    payload: Dict[str, Any]

# ───────────────────────── Mock Provider Layer ─────────────────────────
# A unified adapter interface. Real provider adapters can subclass & swap.
class BaseAdapter:
    channel: Channel = "sms"
    provider_key: str = "mock"

    async def send(self, to: str, body: str, media_url: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        # Simulate provider response
        return {"provider_message_id": f"mock_{secrets.token_hex(8)}", "accepted": True}

    async def simulate_lifecycle(self, message_id: str):
        """Emit queued → sent → delivered (and maybe replied) events."""
        await asyncio.sleep(0.4)
        await emit_event(message_id, "sent")
        await asyncio.sleep(0.8)
        # 90% delivered, 10% failed
        if random.random() < 0.9:
            await emit_event(message_id, "delivered")
            # 25% chance of inbound reply for messaging channels
            if self.channel in ("sms", "whatsapp", "rcs") and random.random() < 0.25:
                await asyncio.sleep(1.2)
                await emit_inbound_reply(message_id)
        else:
            await emit_event(message_id, "failed", reason="carrier_rejected")

class SMSAdapter(BaseAdapter):
    channel = "sms"

class WhatsAppAdapter(BaseAdapter):
    channel = "whatsapp"

class RCSAdapter(BaseAdapter):
    channel = "rcs"

class VoiceAdapter(BaseAdapter):
    channel = "voice"

    async def simulate_lifecycle(self, message_id: str):
        # Voice: ringing → answered → completed | no-answer
        await asyncio.sleep(0.5)
        await emit_event(message_id, "ringing")
        await asyncio.sleep(1.0)
        outcomes = ["answered", "no-answer", "busy"]
        result = random.choices(outcomes, weights=[0.7, 0.2, 0.1])[0]
        if result == "answered":
            await emit_event(message_id, "answered")
            await asyncio.sleep(1.5)
            duration = random.randint(20, 240)
            recording = f"https://mock-recordings.cpaas.io/{message_id}.mp3"
            await db.call_logs.update_one(
                {"id": message_id},
                {"$set": {"status": "completed", "duration_sec": duration, "recording_url": recording, "ended_at": iso(now_utc())}},
            )
            await emit_event(message_id, "completed", duration=duration, recording_url=recording)
        else:
            await db.call_logs.update_one({"id": message_id}, {"$set": {"status": result, "ended_at": iso(now_utc())}})
            await emit_event(message_id, result)

class EmailAdapter(BaseAdapter):
    """Mock email adapter; swap with Resend/SendGrid later (creds via Providers UI)."""
    channel = "email"  # type: ignore
    async def send(self, to: str, body: str, media_url=None, **kwargs):
        log.info(f"[mock email] to={to} body={(body or '')[:80]} attachment={media_url}")
        return {"provider_message_id": f"email_{secrets.token_hex(8)}", "accepted": True}

class SlackAdapter(BaseAdapter):
    """Slack adapter.
    - When live credentials (bot_token) are configured on the Slack provider, calls
      chat.postMessage on Slack's Web API.
    - When mock=True (default) or no creds are set, simulates a full lifecycle so the
      Inbox / Analytics UX works end-to-end without a real Slack app.
    Real webhook events (Events API `message` payloads) land at /api/webhook/slack.
    """
    channel = "slack"  # type: ignore
    provider_key = "slack"

    async def _live_creds(self) -> Optional[Dict[str, str]]:
        p = await db.provider_accounts.find_one(
            {"provider_key": "slack", "is_active": True, "mock": False}, {"_id": 0})
        if not p:
            return None
        creds = (p or {}).get("credentials") or {}
        if not creds.get("bot_token"):
            return None
        return {"bot_token": creds["bot_token"], "default_channel": creds.get("default_channel", "")}

    async def send(self, to: str, body: str, media_url: Optional[str] = None, **kwargs) -> Dict[str, Any]:
        live = await self._live_creds()
        if not live:
            return {"provider_message_id": f"slack_mock_{secrets.token_hex(8)}", "accepted": True, "mode": "mock"}
        # Real Slack Web API call
        channel = to or live.get("default_channel") or ""
        if not channel:
            return {"provider_message_id": None, "accepted": False, "error": "No Slack channel/user id provided"}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    "https://slack.com/api/chat.postMessage",
                    headers={"Authorization": f"Bearer {live['bot_token']}", "Content-Type": "application/json; charset=utf-8"},
                    json={"channel": channel, "text": body or ""},
                )
                data = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
                if data.get("ok"):
                    return {"provider_message_id": data.get("ts") or data.get("message", {}).get("ts"), "accepted": True, "mode": "live"}
                return {"provider_message_id": None, "accepted": False, "error": data.get("error", "slack_send_failed"), "mode": "live"}
        except Exception as e:
            log.warning("Slack send failed: %s", e)
            return {"provider_message_id": None, "accepted": False, "error": str(e), "mode": "live"}

ADAPTERS: Dict[str, BaseAdapter] = {
    "sms": SMSAdapter(),
    "whatsapp": WhatsAppAdapter(),
    "rcs": RCSAdapter(),
    "voice": VoiceAdapter(),
    "email": EmailAdapter(),
    "slack": SlackAdapter(),
}

# ── Airtel IQ live adapters (transparent mock fallback when creds absent) ────
try:
    from adapters.airtel_iq import build_adapters as _aiq_build, AirtelIQConfig as _AIQCfg
    _aiq = _aiq_build(BaseAdapter)
    ADAPTERS["sms"] = _aiq["sms"]
    ADAPTERS["whatsapp"] = _aiq["whatsapp"]
    ADAPTERS["voice"] = _aiq["voice"]
    AIRTEL_IQ_CFG: Optional[_AIQCfg] = _aiq["cfg"]
    log.info("Airtel IQ adapters wired (live=%s)", AIRTEL_IQ_CFG.live)
except Exception as _e:
    log.warning("Airtel IQ adapter init skipped: %s", _e)
    AIRTEL_IQ_CFG = None

# ── Meta WhatsApp Cloud API adapter (per-tenant → vault → env; mock fallback) ──
from adapters import meta_whatsapp as meta_wa
from services import crypto_service as crypto

# Fields on `company_whatsapp_configs` that are encrypted at rest.
WA_CFG_ENCRYPTED_FIELDS = ["access_token", "app_secret"]

async def meta_wa_credentials(company_id: Optional[str] = None,
                              phone_number_id: Optional[str] = None) -> Optional[Dict[str, str]]:
    """Resolve live credentials for a specific WhatsApp phone number.
    Resolution order:
    1) Per-tenant number in `company_whatsapp_configs`:
       - If phone_number_id given: exact match. If matched row is mock or inactive,
         raise a 400 to avoid silently falling through to env creds (would surprise the caller
         with a completely different sender number).
       - Else: primary number (is_primary=True), fallback to first active
    2) Global Provider Vault (`provider_accounts` where provider_key='meta_whatsapp')
    3) Environment variables (WHATSAPP_ACCESS_TOKEN + WHATSAPP_PHONE_NUMBER_ID)
    Returns None → adapter runs in mock (demo) or hard-fails (production).
    Encrypted `access_token` values are decrypted transparently.
    """
    # 1) Per-tenant
    if company_id:
        if phone_number_id:
            cfg = await db.company_whatsapp_configs.find_one(
                {"company_id": company_id, "phone_number_id": phone_number_id}, {"_id": 0})
            crypto.decrypt_dict(cfg, WA_CFG_ENCRYPTED_FIELDS)
            if cfg:
                if not cfg.get("is_active", True):
                    raise HTTPException(400, f"Selected number {phone_number_id} is disabled for this tenant.")
                if cfg.get("mock", True):
                    raise HTTPException(400, f"Selected number {phone_number_id} is in Mock mode. Turn Mock off in WA Numbers to send live messages from this number.")
                if cfg.get("access_token") and cfg.get("phone_number_id"):
                    return {
                        "access_token": cfg["access_token"],
                        "phone_number_id": cfg["phone_number_id"],
                        "graph_version": cfg.get("graph_version") or os.environ.get("GRAPH_API_VERSION") or "v22.0",
                        "waba_id": cfg.get("waba_id") or "",
                    }
                raise HTTPException(400, f"Selected number {phone_number_id} is missing an access_token. Update it in WA Numbers.")
            raise HTTPException(400, f"Phone number {phone_number_id} is not configured for this tenant.")
        # No specific pnid requested → try primary first, then any active
        cfg = await db.company_whatsapp_configs.find_one(
            {"company_id": company_id, "is_active": True, "is_primary": True}, {"_id": 0}
        ) or await db.company_whatsapp_configs.find_one(
            {"company_id": company_id, "is_active": True}, {"_id": 0})
        crypto.decrypt_dict(cfg, WA_CFG_ENCRYPTED_FIELDS)
        if (cfg and not cfg.get("mock", True)
                and cfg.get("access_token") and cfg.get("phone_number_id")):
            return {
                "access_token": cfg["access_token"],
                "phone_number_id": cfg["phone_number_id"],
                "graph_version": cfg.get("graph_version") or os.environ.get("GRAPH_API_VERSION") or "v22.0",
                "waba_id": cfg.get("waba_id") or "",
            }
        # CRITICAL SaaS ISOLATION: a tenant with no LIVE WA config MUST NOT
        # silently fall through to the global provider vault or the platform's
        # env credentials — that would leak the platform's phone number to
        # tenant sends. Hard-fail with a targeted onboarding CTA instead.
        if cfg is None:
            raise HTTPException(
                400,
                "Please connect your WhatsApp Business account first. "
                "Go to WhatsApp Numbers and add your access_token, "
                "phone_number_id and waba_id.",
            )
        if cfg.get("mock", True):
            raise HTTPException(
                400,
                "Your WhatsApp number is in Mock mode. Turn Mock off in "
                "WhatsApp Numbers to send live messages from your own number.",
            )
        if not cfg.get("access_token") or not cfg.get("phone_number_id"):
            raise HTTPException(
                400,
                "Your WhatsApp configuration is incomplete. Please update "
                "access_token and phone_number_id in WhatsApp Numbers.",
            )
    # SA (no tenant): fall through to global vault → env creds
    # 2) Global vault
    p = await db.provider_accounts.find_one({"provider_key": "meta_whatsapp", "is_active": True}, {"_id": 0})
    creds = (p or {}).get("credentials") or {}
    if p and not p.get("mock", True) and creds.get("access_token") and creds.get("phone_number_id"):
        return {
            "access_token": creds["access_token"],
            "phone_number_id": creds["phone_number_id"],
            "graph_version": creds.get("graph_version") or os.environ.get("GRAPH_API_VERSION") or "v22.0",
            "waba_id": creds.get("waba_id") or os.environ.get("WHATSAPP_WABA_ID") or "",
        }
    # 3) Env fallback
    env = meta_wa.env_config()
    if env:
        env["waba_id"] = os.environ.get("WHATSAPP_WABA_ID") or ""
    return env

ADAPTERS["whatsapp"] = meta_wa.build_adapter(BaseAdapter, meta_wa_credentials)
log.info("Meta WhatsApp Cloud adapter wired (env_live=%s, multi-tenant capable)", bool(meta_wa.env_config()))

PRICING = {"sms": 0.25, "whatsapp": 0.40, "rcs": 0.50, "voice": 1.20, "email": 0.10, "slack": 0.00}  # INR per unit (msg or min)

# WhatsApp is charged by Meta's message category (marketing / utility / authentication /
# service), not by the flat PRICING["whatsapp"] above, which only remains as the fallback
# for sends made without a company. Prices and the category lookup live in wa_pricing.py.
from wa_pricing import WaPricing, build_wa_pricing_router
from company_admin import build_company_admin_router
wa_pricing = WaPricing(db, get_credentials=meta_wa_credentials,
                       list_templates=meta_wa.list_message_templates)


async def _send_price(channel: str, company_id: Optional[str], *,
                      template_name: Optional[str] = None,
                      template_language: Optional[str] = None,
                      phone_number_id: Optional[str] = None) -> Tuple[int, Dict[str, Any]]:
    """What one outbound message costs the wallet: (paise, details for the wallet entry).
    A send without a company (platform staff) is free, as it always was."""
    if not company_id:
        return 0, {}
    if channel != "whatsapp":
        return _price_paise(channel), {}
    quote = await wa_pricing.price_for_send(
        company_id, template_name=template_name, template_language=template_language,
        phone_number_id=phone_number_id)
    return quote["price_paise"], {"wa_category": quote["category"]}


def _usage_amount(channel: str, price_paise: int, company_id: Optional[str]) -> float:
    """Rupees written to usage_records for one message (what the wallet was charged)."""
    if channel == "whatsapp" and company_id:
        return price_paise / 100.0
    return PRICING[channel]

async def emit_event(message_id: str, event_type: str, **extra):
    evt = {
        "id": new_id(),
        "message_id": message_id,
        "type": event_type,
        "payload": extra,
        "created_at": iso(now_utc()),
    }
    await db.message_events.insert_one(evt)
    # update message status (or call status above already handles voice)
    msg = await db.messages.find_one({"id": message_id}, {"_id": 0})
    if msg:
        await db.messages.update_one({"id": message_id}, {"$set": {"status": event_type, "updated_at": iso(now_utc())}})
    # campaign stat increment
    if msg and msg.get("campaign_id"):
        field = f"stats.{event_type}"
        await db.campaigns.update_one({"id": msg["campaign_id"]}, {"$inc": {field: 1}})
    # Realtime broadcast to tenant subscribers
    if msg:
        await ws_hub.broadcast(msg.get("company_id"), {
            "type": "message_event", "message_id": message_id,
            "event_type": event_type, "channel": msg.get("channel"),
            "contact_id": msg.get("contact_id"), "campaign_id": msg.get("campaign_id"),
            "created_at": evt["created_at"],
        })

async def emit_inbound_reply(message_id: str):
    msg = await db.messages.find_one({"id": message_id}, {"_id": 0})
    if not msg:
        return
    sample_replies = ["Thanks!", "Tell me more.", "STOP", "Yes please", "Not interested", "Call me back"]
    body = random.choice(sample_replies)
    inbound = {
        "id": new_id(),
        "channel": msg["channel"],
        "contact_id": msg["contact_id"],
        "direction": "inbound",
        "body": body,
        "status": "received",
        "provider_message_id": f"mock_in_{secrets.token_hex(6)}",
        "campaign_id": None,
        "company_id": msg.get("company_id"),
        "created_at": iso(now_utc()),
        "updated_at": iso(now_utc()),
    }
    await db.messages.insert_one(inbound)
    await db.message_events.insert_one({
        "id": new_id(),
        "message_id": inbound["id"],
        "type": "received",
        "payload": {"body": body},
        "created_at": iso(now_utc()),
    })
    await db.campaigns.update_one({"id": msg.get("campaign_id") or "_"}, {"$inc": {"stats.replied": 1}})
    await db.conversations.update_one(
        {"contact_id": msg["contact_id"], "channel": msg["channel"]},
        {"$set": {"last_message_at": iso(now_utc()), "last_message": body, "unread": True, "company_id": msg.get("company_id")}},
        upsert=True,
    )
    if body.strip().upper() == "STOP":
        await db.contacts.update_one({"id": msg["contact_id"]}, {"$set": {"opted_out": True}})

async def deliver_message(message_id: str, channel: Channel):
    adapter = ADAPTERS[channel]
    await adapter.simulate_lifecycle(message_id)
    # usage accounting
    msg = await db.messages.find_one({"id": message_id}, {"_id": 0, "company_id": 1})
    await db.usage_records.insert_one({
        "id": new_id(),
        "channel": channel,
        "message_id": message_id,
        "units": 1,
        "amount": PRICING[channel],
        "currency": "INR",
        "company_id": (msg or {}).get("company_id"),
        "created_at": iso(now_utc()),
    })

# ───────────────────────── Startup: indexes + seed ─────────────────────────
@app.on_event("startup")
async def on_startup():
    await db.users.create_index("email", unique=True)
    await db.contacts.create_index("phone")
    await db.messages.create_index([("contact_id", 1), ("created_at", -1)])
    await db.message_events.create_index([("message_id", 1), ("created_at", -1)])
    await db.conversations.create_index([("contact_id", 1), ("channel", 1)], unique=True)
    await db.call_logs.create_index([("contact_id", 1), ("created_at", -1)])
    await db.webhook_events.create_index([("created_at", -1)])
    await db.audit_logs.create_index([("created_at", -1)])
    await db.password_reset_tokens.create_index("token", unique=True)
    await db.system_settings.create_index("key", unique=True)
    await db.login_attempts.create_index("identifier")
    # Multi-number per tenant: drop legacy unique-on-company_id if it exists, then
    # ensure compound unique index. New rows carry `phone_number_id` + `is_primary`.
    try:
        idx_info = await db.company_whatsapp_configs.index_information()
        for name, spec in idx_info.items():
            keys = spec.get("key", [])
            if spec.get("unique") and len(keys) == 1 and keys[0][0] == "company_id":
                await db.company_whatsapp_configs.drop_index(name)
                log.info("Dropped legacy single-column unique index %s on company_whatsapp_configs", name)
    except Exception as e:
        log.warning("index migration on company_whatsapp_configs skipped: %s", e)
    await db.company_whatsapp_configs.create_index([("company_id", 1), ("phone_number_id", 1)], unique=True, sparse=True)
    await db.company_whatsapp_configs.create_index([("company_id", 1), ("is_primary", 1)])
    # Backfill: existing single-number rows get is_primary=True
    await db.company_whatsapp_configs.update_many(
        {"is_primary": {"$exists": False}}, {"$set": {"is_primary": True}}
    )
    await db.wallets.create_index("company_id", unique=True)
    await db.plans.create_index("code", unique=True)
    await db.coupons.create_index("code", unique=True)
    await db.subscriptions.create_index("company_id")
    await db.subscriptions.create_index([("company_id", 1), ("status", 1)])
    await db.invoices_v2.create_index([("company_id", 1), ("issued_at", -1)])
    await db.invoices_v2.create_index("invoice_number", unique=True)
    await _seed_default_plans()
    await db.wallet_transactions.create_index([("company_id", 1), ("created_at", -1)])
    await db.wallet_recharge_orders.create_index("razorpay_order_id", unique=True)
    await db.razorpay_webhook_events.create_index("id", unique=True)
    await db.wallet_alerts.create_index([("company_id", 1), ("date", 1), ("type", 1)])
    # Performance indexes for tenant-scoped Inbox/campaign queries at scale
    await db.messages.create_index([("company_id", 1), ("channel", 1), ("created_at", -1)])
    await db.messages.create_index([("campaign_id", 1), ("status", 1)])
    await db.messages.create_index("provider_message_id", sparse=True)
    await db.campaign_recipients.create_index("campaign_id")
    await db.campaign_recipients.create_index([("campaign_id", 1), ("contact_id", 1)], unique=True, sparse=True)
    await db.conversations.create_index([("company_id", 1), ("last_message_at", -1)])
    # Template header media persisted in GridFS + metadata collection for preview/reuse.
    await db.wa_template_media.create_index("id", unique=True)
    await db.wa_template_media.create_index([("company_id", 1), ("waba_id", 1), ("template_name", 1), ("language", 1)])
    await db.wa_template_media.create_index([("company_id", 1), ("created_at", -1)])
    await seed()
    asyncio.create_task(campaign_scheduler_loop())
    log.info("CPaaS backend ready.")

@app.on_event("shutdown")
async def on_shutdown():
    client.close()


async def seed():
    # Platform admin comes only from environment variables.
    # No hard-coded/demo credentials are created in production or local development.
    admin_email = (os.environ.get("ADMIN_EMAIL") or "").strip().lower()
    admin_pw = os.environ.get("ADMIN_PASSWORD") or ""
    if not admin_email or not admin_pw:
        raise RuntimeError("ADMIN_EMAIL and ADMIN_PASSWORD must be set in backend/.env")
    if len(admin_pw) < 8:
        raise RuntimeError("ADMIN_PASSWORD must be at least 8 characters")

    existing = await db.users.find_one({"email": admin_email})
    if not existing:
        await db.users.insert_one({
            "id": new_id(), "email": admin_email, "password_hash": hash_pw(admin_pw),
            "name": "Super Admin", "role": "super_admin", "company_id": None,
            "token_version": 1, "created_at": iso(now_utc()),
        })
        log.info("Platform admin created from ADMIN_EMAIL: %s", admin_email)
    else:
        upd = {"role": "super_admin", "company_id": None}
        if not verify_pw(admin_pw, existing.get("password_hash", "")):
            upd["password_hash"] = hash_pw(admin_pw)
            # Invalidate old sessions whenever the ENV password changes.
            upd["token_version"] = existing.get("token_version", 1) + 1
        elif "token_version" not in existing:
            upd["token_version"] = 1
        await db.users.update_one({"email": admin_email}, {"$set": upd})

    # Optional one-time cleanup of the old demo accounts. Enable explicitly in .env.
    if (os.environ.get("REMOVE_LEGACY_DEMO_USERS") or "false").strip().lower() == "true":
        legacy_emails = [e for e in ("admin@cpaas.io", "agent@cpaas.io") if e != admin_email]
        if legacy_emails:
            result = await db.users.delete_many({"email": {"$in": legacy_emails}})
            if result.deleted_count:
                log.info("Removed %s legacy demo user(s)", result.deleted_count)

    # Optional one-time cleanup of legacy seeded demo DATA (contacts/inbox/campaigns).
    # This is deliberately opt-in and targets only the exact records created by the old seed().
    # It does NOT delete arbitrary contacts/messages. Set REMOVE_LEGACY_DEMO_DATA=true once,
    # start the backend, verify the cleanup log, then set it back to false.
    if (os.environ.get("REMOVE_LEGACY_DEMO_DATA") or "false").strip().lower() == "true":
        demo_names = [
            "Aarav Mehta", "Priya Iyer", "Rohan Kapoor", "Sneha Reddy", "Vikram Singh",
            "Ananya Joshi", "Karan Verma", "Isha Banerjee", "Manish Gupta", "Neha Pillai",
            "Arjun Nair", "Riya Malhotra", "Dev Patel", "Tara Bhatt", "Sahil Chawla",
        ]
        demo_phones = [
            "+919876543210", "+919812345678", "+919998877665", "+919812340099",
            "+918765432109", "+917654321098", "+916543210987", "+919900112233",
            "+919800123456", "+918800123456", "+917700123456", "+916600123456",
            "+919955667788", "+919844556677", "+919733445566",
        ]
        demo_contact_rows = await db.contacts.find({
            "$or": [
                {"name": {"$in": demo_names}, "phone": {"$in": demo_phones}},
                {"email": {"$regex": r"@example\.com$", "$options": "i"}, "name": {"$in": demo_names}},
            ]
        }, {"_id": 0, "id": 1}).to_list(100)
        demo_contact_ids = [r.get("id") for r in demo_contact_rows if r.get("id")]
        if demo_contact_ids:
            await db.message_events.delete_many({"message_id": {"$in": [
                r.get("id") for r in await db.messages.find(
                    {"contact_id": {"$in": demo_contact_ids}}, {"_id": 0, "id": 1}
                ).to_list(10000) if r.get("id")
            ]}})
            await db.messages.delete_many({"contact_id": {"$in": demo_contact_ids}})
            await db.conversations.delete_many({"contact_id": {"$in": demo_contact_ids}})
            await db.call_logs.delete_many({"contact_id": {"$in": demo_contact_ids}})
            await db.campaign_recipients.delete_many({"contact_id": {"$in": demo_contact_ids}})
            deleted_contacts = await db.contacts.delete_many({"id": {"$in": demo_contact_ids}})
            log.info("Removed %s legacy seeded demo contact(s) and linked inbox data", deleted_contacts.deleted_count)

        await db.contact_lists.delete_many({"name": {"$in": ["Diwali Promo", "VIP Customers", "New Signups"]}})
        await db.templates.delete_many({"name": {"$in": ["Welcome SMS", "WA Order Update", "RCS Diwali Offer", "Voice OTP Verify"]}})
        await db.campaigns.delete_many({"name": {"$in": ["Diwali Promo Blast", "OTP Voice Verify", "New Signup SMS"]}})
        await db.provider_accounts.delete_many({"name": {"$in": [
            "Airtel IQ SMS", "Airtel IQ WhatsApp", "Airtel IQ Voice",
            "Twilio SMS (Mock)", "Gupshup WhatsApp (Mock)", "Google RBM (Mock)",
            "Exotel Voice (Mock)", "Slack (Mock)"
        ]}, "mock": True})

    # Backfill token_version on legacy users
    await db.users.update_many({"token_version": {"$exists": False}}, {"$set": {"token_version": 1}})

    # Seed default markup config (super admin can change later)
    if not await db.system_settings.find_one({"key": "markup_pct"}):
        await db.system_settings.insert_one({
            "key": "markup_pct",
            "value": {"sms": 20, "whatsapp": 25, "rcs": 30, "voice": 15},
            "updated_at": iso(now_utc()),
        })

    # Meta WhatsApp Cloud provider entry (idempotent)
    if not await db.provider_accounts.find_one({"provider_key": "meta_whatsapp"}):
        await db.provider_accounts.insert_one({
            "id": new_id(), "name": "Meta WhatsApp Cloud", "channel": "whatsapp",
            "provider_key": "meta_whatsapp",
            "config": {"docs": "https://developers.facebook.com/docs/whatsapp/cloud-api",
                       "webhook_path": "/api/webhook/whatsapp"},
            "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc()),
        })

    # Slack provider entry (idempotent) — real integration ready when creds are added via UI
    if not await db.provider_accounts.find_one({"provider_key": "slack"}):
        await db.provider_accounts.insert_one({
            "id": new_id(), "name": "Slack", "channel": "slack",
            "provider_key": "slack",
            "config": {"docs": "https://api.slack.com/apps",
                       "webhook_path": "/api/webhook/slack",
                       "events_api_url": "Configure this URL in your Slack App → Event Subscriptions"},
            "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc()),
        })

    # Demo sample data — only in demo mode, and only once
    if (os.environ.get("DEMO_MODE") or "false").strip().lower() != "true":
        return
    if await db.contacts.count_documents({}) > 0:
        return

    # Lists
    list_promo_id, list_vip_id, list_new_id = new_id(), new_id(), new_id()
    await db.contact_lists.insert_many([
        {"id": list_promo_id, "name": "Diwali Promo", "description": "Festive campaign audience", "created_at": iso(now_utc())},
        {"id": list_vip_id, "name": "VIP Customers", "description": "Top tier", "created_at": iso(now_utc())},
        {"id": list_new_id, "name": "New Signups", "description": "Last 30 days", "created_at": iso(now_utc())},
    ])

    sample_names = [
        ("Aarav Mehta", "+919876543210"), ("Priya Iyer", "+919812345678"), ("Rohan Kapoor", "+919998877665"),
        ("Sneha Reddy", "+919812340099"), ("Vikram Singh", "+918765432109"), ("Ananya Joshi", "+917654321098"),
        ("Karan Verma", "+916543210987"), ("Isha Banerjee", "+919900112233"), ("Manish Gupta", "+919800123456"),
        ("Neha Pillai", "+918800123456"), ("Arjun Nair", "+917700123456"), ("Riya Malhotra", "+916600123456"),
        ("Dev Patel", "+919955667788"), ("Tara Bhatt", "+919844556677"), ("Sahil Chawla", "+919733445566"),
    ]
    contacts = []
    for i, (nm, ph) in enumerate(sample_names):
        cid = new_id()
        lists = []
        if i % 3 == 0: lists.append(list_promo_id)
        if i % 5 == 0: lists.append(list_vip_id)
        if i < 6: lists.append(list_new_id)
        contacts.append({
            "id": cid, "name": nm, "phone": ph,
            "email": nm.lower().replace(" ", ".") + "@example.com",
            "tags": ["customer"] + (["vip"] if list_vip_id in lists else []),
            "list_ids": lists, "dnd": False, "opted_out": False,
            "notes": "", "custom_fields": {"city": random.choice(["Mumbai","Delhi","Bangalore","Pune","Chennai"])},
            "created_at": iso(now_utc()),
        })
    await db.contacts.insert_many(contacts)

    # Templates
    templates = [
        {"id": new_id(), "name": "Welcome SMS", "channel": "sms", "body": "Hi {{name}}, welcome to tezsandesh.digital!", "variables": ["name"], "status": "approved", "category": "utility", "created_at": iso(now_utc())},
        {"id": new_id(), "name": "WA Order Update", "channel": "whatsapp", "body": "Hello {{name}}, your order #{{order_id}} has shipped.", "variables": ["name","order_id"], "status": "approved", "category": "utility", "created_at": iso(now_utc())},
        {"id": new_id(), "name": "RCS Diwali Offer", "channel": "rcs", "body": "🪔 {{name}}, enjoy 30% off this Diwali!", "variables": ["name"], "status": "approved", "category": "marketing", "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Voice OTP Verify", "channel": "voice", "body": "Your verification code is {{code}}", "variables": ["code"], "status": "approved", "category": "authentication", "created_at": iso(now_utc())},
    ]
    await db.templates.insert_many(templates)

    # Providers
    providers = [
        {"id": new_id(), "name": "Airtel IQ SMS", "channel": "sms", "provider_key": "airtel_iq",
         "config": {"docs": "https://www.airtel.in/business/b2b/airtel-iq/api-docs/sms/sms-utility"},
         "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Airtel IQ WhatsApp", "channel": "whatsapp", "provider_key": "airtel_iq",
         "config": {"docs": "https://www.airtel.in/b2b/whatsapp-api"},
         "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Airtel IQ Voice", "channel": "voice", "provider_key": "airtel_iq",
         "config": {"docs": "https://www.airtel.in/business/b2b/airtel-iq/api-docs/voice/callflow-api"},
         "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Twilio SMS (Mock)", "channel": "sms", "provider_key": "twilio", "config": {"sid": "ACxxx", "from": "+15005550006"}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Gupshup WhatsApp (Mock)", "channel": "whatsapp", "provider_key": "gupshup", "config": {"app_name": "demo"}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Google RBM (Mock)", "channel": "rcs", "provider_key": "rbm", "config": {"agent_id": "demo-agent"}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Exotel Voice (Mock)", "channel": "voice", "provider_key": "exotel", "config": {"sid": "exo-demo"}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
        {"id": new_id(), "name": "Slack (Mock)", "channel": "slack", "provider_key": "slack",
         "config": {"docs": "https://api.slack.com/apps", "webhook_path": "/api/webhook/slack"},
         "credentials": {}, "is_active": True, "mock": True, "created_at": iso(now_utc())},
    ]
    await db.provider_accounts.insert_many(providers)

    # Sample campaign + messages + events for charts
    sample_campaign = {
        "id": new_id(),
        "name": "Diwali Promo Blast",
        "channel": "whatsapp",
        "template_id": templates[1]["id"],
        "list_ids": [list_promo_id],
        "contact_ids": [],
        "schedule_at": None,
        "status": "completed",
        "stats": {"queued": 0, "sent": 12, "delivered": 11, "failed": 1, "replied": 3},
        "created_by": admin_email,
        "created_at": iso(now_utc() - timedelta(days=2)),
        "completed_at": iso(now_utc() - timedelta(days=2, hours=-1)),
    }
    camp2 = {
        "id": new_id(), "name": "OTP Voice Verify", "channel": "voice",
        "template_id": templates[3]["id"], "list_ids": [], "contact_ids": [c["id"] for c in contacts[:5]],
        "schedule_at": None, "status": "completed",
        "stats": {"queued": 0, "sent": 5, "answered": 4, "completed": 4, "no-answer": 1, "failed": 0, "replied": 0},
        "created_by": admin_email, "created_at": iso(now_utc() - timedelta(days=1)),
    }
    camp3 = {
        "id": new_id(), "name": "New Signup SMS", "channel": "sms",
        "template_id": templates[0]["id"], "list_ids": [list_new_id], "contact_ids": [],
        "schedule_at": iso(now_utc() + timedelta(hours=12)), "status": "scheduled",
        "stats": {"queued": 6, "sent": 0, "delivered": 0, "failed": 0, "replied": 0},
        "created_by": admin_email, "created_at": iso(now_utc()),
    }
    await db.campaigns.insert_many([sample_campaign, camp2, camp3])

    # historical messages for charts (mix of channels, last 7 days)
    hist_msgs = []
    hist_events = []
    statuses_msg = ["delivered"] * 8 + ["failed"] * 1 + ["sent"] * 1
    for day_offset in range(7):
        day = now_utc() - timedelta(days=day_offset)
        for _ in range(random.randint(8, 18)):
            ch: Channel = random.choices(["sms","whatsapp","rcs","voice","slack"], weights=[0.35,0.30,0.12,0.08,0.15])[0]
            c = random.choice(contacts)
            mid = new_id()
            st = random.choice(statuses_msg)
            hist_msgs.append({
                "id": mid, "channel": ch, "contact_id": c["id"], "direction": "outbound",
                "body": f"Sample {ch} message", "status": st,
                "provider_message_id": f"mock_{secrets.token_hex(6)}",
                "campaign_id": sample_campaign["id"] if ch == "whatsapp" else None,
                "created_at": iso(day - timedelta(minutes=random.randint(0, 1400))),
                "updated_at": iso(day),
            })
            hist_events.append({"id": new_id(), "message_id": mid, "type": st, "payload": {}, "created_at": iso(day)})
    if hist_msgs:
        await db.messages.insert_many(hist_msgs)
        await db.message_events.insert_many(hist_events)

    # sample voice calls
    calls = []
    for c in contacts[:10]:
        cid = new_id()
        status = random.choice(["completed", "no-answer", "busy", "completed"])
        calls.append({
            "id": cid, "contact_id": c["id"], "direction": "outbound",
            "status": status,
            "duration_sec": random.randint(15, 240) if status == "completed" else 0,
            "recording_url": f"https://mock-recordings.cpaas.io/{cid}.mp3" if status == "completed" else None,
            "provider_call_id": f"mock_{secrets.token_hex(6)}",
            "notes": "Welcome call",
            "started_at": iso(now_utc() - timedelta(hours=random.randint(1, 70))),
            "ended_at": iso(now_utc() - timedelta(hours=random.randint(0, 1))),
            "created_at": iso(now_utc() - timedelta(hours=random.randint(1, 70))),
        })
    if calls:
        await db.call_logs.insert_many(calls)

    # webhook events sample
    whs = []
    for _ in range(8):
        ch = random.choice(["sms","whatsapp","rcs","voice"])
        whs.append({
            "id": new_id(), "channel": ch,
            "event_type": random.choice(["delivered","failed","received","status_update"]),
            "payload": {"to": "+9198xxxx", "from": "BRAND", "status": "delivered"},
            "signature_valid": True,
            "processed": True,
            "created_at": iso(now_utc() - timedelta(minutes=random.randint(1, 1000))),
        })
    if whs:
        await db.webhook_events.insert_many(whs)

    # usage records snapshot
    usage = []
    for m in hist_msgs:
        usage.append({"id": new_id(), "channel": m["channel"], "message_id": m["id"], "units": 1, "amount": PRICING[m["channel"]], "currency": "INR", "created_at": m["created_at"]})
    if usage:
        await db.usage_records.insert_many(usage)

    # ─── Msg Hub demo: seed multi-channel conversations (WA + Slack + Email) ───
    # So the unified inbox has realistic threads across every channel on first login.
    demo_threads = [
        ("whatsapp", contacts[0], [
            ("inbound",  "Hey, is the order shipped yet?"),
            ("outbound", "Hi Aarav — yes, it went out this morning. Tracking: BLR9982"),
            ("inbound",  "Great, thanks!"),
        ]),
        ("whatsapp", contacts[1], [
            ("inbound",  "I'd like to upgrade my plan."),
            ("outbound", "Sure, I can help with that. Which plan?"),
        ]),
        ("slack",    contacts[2], [
            ("inbound",  "@support the dashboard chart is not loading"),
            ("outbound", "Looking into it now — thanks for the heads up!"),
            ("inbound",  "Refresh fixed it 🙌"),
        ]),
        ("slack",    contacts[3], [
            ("inbound",  "Can we get an invoice for last month?"),
        ]),
        ("email",    contacts[4], [
            ("inbound",  "Following up on my earlier query about API rate limits."),
            ("outbound", "Hi Vikram — 100 req/s per key, burst 200. Docs attached."),
        ]),
        ("email",    contacts[5], [
            ("inbound",  "Please schedule a demo call for next week."),
            ("outbound", "Sent a Calendly link to your inbox — let me know which slot works."),
            ("inbound",  "Tuesday 3pm works!"),
        ]),
    ]
    msgs_bulk = []
    convs_bulk = []
    base = now_utc()
    for idx, (ch, contact, turns) in enumerate(demo_threads):
        thread_start = base - timedelta(hours=idx * 4 + 1)
        last_body = ""
        last_dir = "inbound"
        last_status = "sent"
        for j, (direction, body) in enumerate(turns):
            when = thread_start + timedelta(minutes=j * 5)
            msgs_bulk.append({
                "id": new_id(),
                "channel": ch,
                "contact_id": contact["id"],
                "direction": direction,
                "body": body,
                "status": "delivered" if direction == "outbound" else "received",
                "provider_message_id": f"mock_{secrets.token_hex(6)}",
                "created_at": iso(when),
                "updated_at": iso(when),
            })
            last_body = body
            last_dir = direction
            last_status = "delivered" if direction == "outbound" else "received"
        convs_bulk.append({
            "id": new_id(),
            "contact_id": contact["id"],
            "channel": ch,
            "last_message": last_body,
            "last_message_at": iso(thread_start + timedelta(minutes=(len(turns) - 1) * 5)),
            "unread": last_dir == "inbound",
            "created_at": iso(thread_start),
        })
    if msgs_bulk:
        await db.messages.insert_many(msgs_bulk)
    if convs_bulk:
        await db.conversations.insert_many(convs_bulk)

    log.info("Seed complete.")


# ───────────────────────── Auth routes ─────────────────────────
@api.post("/auth/login")
@limiter.limit("20/minute")
async def login(body: LoginIn, response: Response, request: Request):
    email = body.email.lower()
    ip = request.client.host if request.client else "unknown"
    # Use email-only identifier (K8s ingress IP is unreliable behind proxy)
    ident = email

    # Brute-force lockout: 5 fails / 15 min
    attempt = await db.login_attempts.find_one({"identifier": ident})
    if attempt and attempt.get("fails", 0) >= 5:
        try:
            locked_until = datetime.fromisoformat(attempt["locked_until"].replace("Z","+00:00"))
            if locked_until > now_utc():
                raise HTTPException(429, f"Too many failed attempts. Try again in {int((locked_until - now_utc()).total_seconds())}s")
        except HTTPException:
            raise
        except Exception:
            pass

    user = await db.users.find_one({"email": email})
    if not user or not verify_pw(body.password, user["password_hash"]):
        await db.login_attempts.update_one(
            {"identifier": ident},
            {"$inc": {"fails": 1},
             "$set": {"locked_until": iso(now_utc() + timedelta(minutes=15)), "last_fail_at": iso(now_utc())}},
            upsert=True,
        )
        await audit("login_failed", "user", "", None, {"email": email, "ip": ip})
        raise HTTPException(401, "Invalid credentials")

    # Company gating: users of a deactivated company cannot log in
    if user.get("company_id"):
        comp = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0})
        if not comp or comp.get("is_active") is False:
            raise HTTPException(403, "Your company account is deactivated. Contact tezsandesh support.")

    # 2FA challenge: if user has 2FA enabled and no otp provided, ask for it
    if user.get("totp_enabled") and not body.otp:
        return {"otp_required": True, "message": "Enter the 6-digit code from your authenticator"}
    if user.get("totp_enabled"):
        totp = pyotp.TOTP(user["totp_secret"])
        if not totp.verify(body.otp or "", valid_window=1):
            await db.login_attempts.update_one(
                {"identifier": ident},
                {"$inc": {"fails": 1}, "$set": {"locked_until": iso(now_utc() + timedelta(minutes=15))}},
                upsert=True,
            )
            await audit("login_failed_otp", "user", user["id"], None, {"email": email})
            raise HTTPException(401, "Invalid OTP")

    # Success: clear attempts
    await db.login_attempts.delete_one({"identifier": ident})
    user_ctx = {"id": user["id"], "email": user["email"], "role": user["role"], "token_version": user.get("token_version", 1)}
    token = make_token(user_ctx)
    refresh = make_refresh_token(user_ctx)
    _sec = _cookie_secure(request)
    response.set_cookie("access_token", token, httponly=True, secure=_sec, samesite="lax", max_age=ACCESS_TTL_MIN*60, path="/")
    response.set_cookie("refresh_token", refresh, httponly=True, secure=_sec, samesite="lax", max_age=REFRESH_TTL_DAYS*24*3600, path="/")
    await audit("login", "user", user["id"], user, {"ip": ip})
    return {"token": token, "refresh_token": refresh, "user": await with_company(clean(user))}

@api.post("/auth/register")
async def register(body: RegisterIn, user: dict = Depends(require_roles("super_admin","admin"))):
    if await db.users.find_one({"email": body.email.lower()}):
        raise HTTPException(409, "Email already exists")
    if user.get("company_id"):
        # Company admin cannot create super_admin or another admin (only manager/agent)
        if body.role not in ("manager", "agent"):
            raise HTTPException(403, "Company admin can only create Manager or Agent users")
    doc = {
        "id": new_id(), "email": body.email.lower(), "password_hash": hash_pw(body.password),
        "name": body.name, "role": body.role, "company_id": user.get("company_id"),
        "token_version": 1, "created_at": iso(now_utc()),
    }
    await db.users.insert_one(doc)
    await audit("user_created", "user", doc["id"], user, {"email": doc["email"], "role": doc["role"]})
    return clean(doc)

@api.post("/auth/logout")
async def logout(response: Response, user: dict = Depends(current_user)):
    # Bump token_version so any leaked access_token is immediately invalid
    # (logout-everywhere semantics). Cookies are then cleared client-side too.
    await db.users.update_one({"id": user["id"]}, {"$inc": {"token_version": 1}})
    response.delete_cookie("access_token", path="/")
    response.delete_cookie("refresh_token", path="/")
    return {"ok": True}


class RefreshIn(BaseModel):
    refresh_token: Optional[str] = None  # optional; also read from cookie


@api.post("/auth/refresh")
@limiter.limit("30/minute")
async def refresh_access_token(body: RefreshIn, request: Request, response: Response):
    """Exchange a valid refresh token for a fresh access + refresh token pair.
    Revocation is automatic via `token_version` bump (password change / disable).
    Accepts token from JSON body OR from the httpOnly `refresh_token` cookie."""
    token = (body.refresh_token or "").strip() or request.cookies.get("refresh_token") or ""
    if not token:
        raise HTTPException(401, "Refresh token missing")
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALG])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Refresh token expired — please log in again")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid refresh token")
    if payload.get("type") != "refresh":
        raise HTTPException(401, "Not a refresh token")
    user = await db.users.find_one({"id": payload["sub"]}, {"_id": 0, "password_hash": 0})
    if not user:
        raise HTTPException(401, "User not found")
    if payload.get("tv", 1) != user.get("token_version", 1):
        raise HTTPException(401, "Refresh token revoked. Please log in again.")
    if user.get("company_id"):
        comp = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0})
        if not comp or comp.get("is_active") is False:
            raise HTTPException(403, "Company account is deactivated")
    user_ctx = {"id": user["id"], "email": user["email"], "role": user["role"], "token_version": user.get("token_version", 1)}
    new_access = make_token(user_ctx)
    new_refresh = make_refresh_token(user_ctx)
    _sec = _cookie_secure(request)
    response.set_cookie("access_token", new_access, httponly=True, secure=_sec, samesite="lax", max_age=ACCESS_TTL_MIN*60, path="/")
    response.set_cookie("refresh_token", new_refresh, httponly=True, secure=_sec, samesite="lax", max_age=REFRESH_TTL_DAYS*24*3600, path="/")
    return {"token": new_access, "refresh_token": new_refresh}

@api.get("/auth/me")
async def me(user: dict = Depends(current_user)):
    return await with_company(user)

class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str

@api.post("/auth/change-password")
async def change_password(body: ChangePasswordIn, response: Response, request: Request, user: dict = Depends(current_user)):
    full = await db.users.find_one({"id": user["id"]})
    if not full or not verify_pw(body.old_password, full["password_hash"]):
        raise HTTPException(400, "Current password is incorrect")
    if len(body.new_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    new_tv = full.get("token_version", 1) + 1
    await db.users.update_one({"id": user["id"]}, {"$set": {
        "password_hash": hash_pw(body.new_password),
        "token_version": new_tv,
    }})
    new_token = make_token({"id": user["id"], "email": user["email"], "role": user["role"], "token_version": new_tv})
    response.set_cookie("access_token", new_token, httponly=True, secure=_cookie_secure(request), samesite="lax", max_age=ACCESS_TTL_MIN*60, path="/")
    await audit("password_changed", "user", user["id"], user)
    return {"ok": True, "token": new_token}

# ───────── 2FA TOTP ─────────
class TOTPEnableIn(BaseModel):
    code: str

class TOTPDisableIn(BaseModel):
    password: str

@api.post("/auth/2fa/setup")
async def totp_setup(user: dict = Depends(current_user)):
    """Generate a TOTP secret + provisioning URI. Does NOT enable until verified."""
    full = await db.users.find_one({"id": user["id"]})
    if full and full.get("totp_enabled"):
        raise HTTPException(400, "2FA already enabled. Disable first to rotate.")
    secret = pyotp.random_base32()
    await db.users.update_one({"id": user["id"]}, {"$set": {"totp_secret_pending": secret}})
    uri = pyotp.TOTP(secret).provisioning_uri(name=user["email"], issuer_name="tezsandesh.digital")
    # Render QR as data-URI SVG for inline display
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgImage)
    buf = io.BytesIO(); img.save(buf)
    svg = buf.getvalue().decode("utf-8")
    qr_data_uri = "data:image/svg+xml;base64," + __import__("base64").b64encode(svg.encode()).decode()
    return {"secret": secret, "provisioning_uri": uri, "qr_data_uri": qr_data_uri}

@api.post("/auth/2fa/enable")
async def totp_enable(body: TOTPEnableIn, user: dict = Depends(current_user)):
    full = await db.users.find_one({"id": user["id"]})
    secret = (full or {}).get("totp_secret_pending")
    if not secret:
        raise HTTPException(400, "Run /auth/2fa/setup first")
    if not pyotp.TOTP(secret).verify(body.code, valid_window=1):
        raise HTTPException(400, "Invalid code")
    await db.users.update_one({"id": user["id"]}, {
        "$set": {"totp_secret": secret, "totp_enabled": True},
        "$unset": {"totp_secret_pending": ""},
    })
    await audit("2fa_enabled", "user", user["id"], user)
    return {"ok": True}

@api.post("/auth/2fa/disable")
async def totp_disable(body: TOTPDisableIn, user: dict = Depends(current_user)):
    full = await db.users.find_one({"id": user["id"]})
    if not full or not verify_pw(body.password, full["password_hash"]):
        raise HTTPException(400, "Password incorrect")
    await db.users.update_one({"id": user["id"]}, {
        "$set": {"totp_enabled": False},
        "$unset": {"totp_secret": "", "totp_secret_pending": ""},
    })
    await audit("2fa_disabled", "user", user["id"], user)
    return {"ok": True}

@api.get("/auth/2fa/status")
async def totp_status(user: dict = Depends(current_user)):
    full = await db.users.find_one({"id": user["id"]}, {"_id": 0})
    return {"enabled": bool((full or {}).get("totp_enabled"))}
class ForgotPasswordIn(BaseModel):
    email: EmailStr

class ResetPasswordIn(BaseModel):
    token: str
    new_password: str

@api.post("/auth/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(body: ForgotPasswordIn, request: Request):
    user = await db.users.find_one({"email": body.email.lower()})
    if user:
        recent = await db.password_reset_tokens.find_one(
            {"user_id": user["id"], "used": False},
            sort=[("created_at", -1)],
        )
        if recent:
            try:
                created = datetime.fromisoformat(recent["created_at"].replace("Z","+00:00"))
                if (now_utc() - created).total_seconds() < 60:
                    return {"ok": True, "message": "If the email exists, a reset link has been generated."}
            except Exception:
                pass
        token = secrets.token_urlsafe(32)
        await db.password_reset_tokens.insert_one({
            "id": new_id(),
            "user_id": user["id"],
            "token": token,
            "used": False,
            "expires_at": iso(now_utc() + timedelta(hours=1)),
            "created_at": iso(now_utc()),
        })
        reset_link = f"/reset-password?token={token}"
        log.info(f"PASSWORD RESET for {user['email']} → {reset_link}")
        await audit("password_reset_requested", "user", user["id"], None, {"email": user["email"]})
    return {"ok": True, "message": "If the email exists, a reset link has been generated. Check server logs (demo mode)."}

@api.post("/auth/reset-password")
@limiter.limit("10/minute")
async def reset_password(body: ResetPasswordIn, request: Request):
    if len(body.new_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    rec = await db.password_reset_tokens.find_one({"token": body.token, "used": False})
    if not rec:
        raise HTTPException(400, "Invalid or used token")
    try:
        exp = datetime.fromisoformat(rec["expires_at"].replace("Z","+00:00"))
        if exp < now_utc():
            raise HTTPException(400, "Token expired")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "Invalid token")
    user = await db.users.find_one({"id": rec["user_id"]})
    if not user:
        raise HTTPException(400, "User not found")
    new_tv = user.get("token_version", 1) + 1
    await db.users.update_one({"id": user["id"]}, {"$set": {
        "password_hash": hash_pw(body.new_password),
        "token_version": new_tv,
    }})
    await db.password_reset_tokens.update_one({"id": rec["id"]}, {"$set": {"used": True}})
    await audit("password_reset_completed", "user", user["id"])
    return {"ok": True}


# ───────────────────────── Facebook OAuth Callback ─────────────────────────
# GET /api/auth/facebook/callback
# Handles the OAuth 2.0 authorization-code flow for "Login with Facebook".
# Facebook redirects the browser here with ?code=<auth_code>&state=<csrf>.
# We exchange the code server-side (client_secret never touches the browser),
# fetch the user's public profile, and redirect back to the SPA with a
# short-lived signed marker in the URL so the frontend can decide next steps
# (link to existing account, create new session, etc).
#
# Env vars (required):
#   FACEBOOK_APP_ID       — public FB App ID (also aliases FB_APP_ID)
#   FACEBOOK_APP_SECRET   — server-only secret (also aliases FB_APP_SECRET)
#   FACEBOOK_REDIRECT_URI — must EXACTLY match the URL configured in the FB
#                           App dashboard → Facebook Login → Valid OAuth
#                           Redirect URIs. Example:
#                           https://api.tezsandesh.digital/api/auth/facebook/callback
# Env vars (optional):
#   FB_GRAPH_VERSION            — defaults to v22.0
#   FACEBOOK_LOGIN_SUCCESS_URL  — SPA landing page on success (default /dashboard)
#   FACEBOOK_LOGIN_ERROR_URL    — SPA landing page on failure (default /login)
def _fb_env(name: str, *aliases: str) -> str:
    """Read a Facebook env var, checking a primary name and any legacy aliases."""
    for key in (name, *aliases):
        val = (os.environ.get(key) or "").strip()
        if val:
            return val
    return ""


@api.get("/auth/facebook/callback")
async def facebook_oauth_callback(
    request: Request,
    code: Optional[str] = Query(None, description="OAuth authorization code from Facebook"),
    state: Optional[str] = Query(None, description="CSRF token echoed back by Facebook"),
    error: Optional[str] = Query(None, description="Set by Facebook when the user denies consent"),
    error_reason: Optional[str] = Query(None),
    error_description: Optional[str] = Query(None),
):
    """Public Facebook OAuth 2.0 callback endpoint.

    Facebook redirects the browser here after the user clicks Continue on the
    OAuth consent screen. We exchange the authorization code for a short-lived
    user access token, then fetch the user's profile (id, name, email if the
    user granted the email scope).
    """
    from fastapi.responses import RedirectResponse

    # Meta's hosted WhatsApp signup link can carry redirect_uri=<this URL>, so a client who
    # finishes or leaves Meta's page lands here. That is not a Facebook Login: the client's
    # account arrives through the account_update webhook (wa_onboarding.py). A login would
    # carry the `state` it was started with; without one, send the browser to WhatsApp
    # Setup, where the connection status shows, instead of answering with an API error.
    if not state:
        log.info("meta signup return: code=%s error=%s", bool(code), error or "-")
        base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
        return RedirectResponse(url=f"{base}/whatsapp-settings?meta_signup=returned", status_code=302)

    app_id = _fb_env("FACEBOOK_APP_ID", "FB_APP_ID")
    app_secret = _fb_env("FACEBOOK_APP_SECRET", "FB_APP_SECRET")
    redirect_uri = _fb_env("FACEBOOK_REDIRECT_URI")
    graph_v = _fb_env("FB_GRAPH_VERSION") or "v22.0"

    if not app_id or not app_secret or not redirect_uri:
        raise HTTPException(503, "Facebook OAuth is not configured on this server. "
                                 "Set FACEBOOK_APP_ID, FACEBOOK_APP_SECRET, and FACEBOOK_REDIRECT_URI.")

    # 1) User denied consent or Facebook returned an error at the auth step.
    if error:
        detail = error_description or error_reason or error
        await audit("facebook_oauth_error", "auth", "-", None,
                    {"error": error, "reason": error_reason, "description": error_description, "state": state})
        error_url = _fb_env("FACEBOOK_LOGIN_ERROR_URL") or "/login"
        sep = "&" if "?" in error_url else "?"
        return RedirectResponse(url=f"{error_url}{sep}fb_error={httpx.QueryParams({'m': detail})['m']}",
                                status_code=302)

    if not code:
        raise HTTPException(400, "Missing 'code' query parameter from Facebook callback")

    # 2) Exchange the authorization code for a user access token.
    #    Docs: https://developers.facebook.com/docs/facebook-login/guides/access-tokens#usertoken
    exchange_params = {
        "client_id": app_id,
        "client_secret": app_secret,
        "redirect_uri": redirect_uri,
        "code": code,
    }
    async with httpx.AsyncClient(timeout=20.0) as client:
        tok_r = await client.get(
            f"https://graph.facebook.com/{graph_v}/oauth/access_token",
            params=exchange_params,
        )
    if tok_r.status_code >= 400:
        detail = (tok_r.json() or {}).get("error", {}).get("message") or tok_r.text
        raise HTTPException(400, f"Facebook token exchange failed: {detail}")
    tok_data = tok_r.json() or {}
    fb_access_token = tok_data.get("access_token") or ""
    if not fb_access_token:
        raise HTTPException(400, "No access_token returned from Facebook")
    token_expires_in = int(tok_data.get("expires_in") or 0)  # seconds; 0 = long-lived

    # 3) Fetch the user's profile. Only fields we asked scope for are returned.
    #    `email` is present only if the user granted the `email` permission.
    async with httpx.AsyncClient(timeout=15.0) as client:
        me_r = await client.get(
            f"https://graph.facebook.com/{graph_v}/me",
            params={"fields": "id,name,email,picture"},
            headers={"Authorization": f"Bearer {fb_access_token}"},
        )
    if me_r.status_code >= 400:
        detail = (me_r.json() or {}).get("error", {}).get("message") or me_r.text
        raise HTTPException(400, f"Failed to fetch Facebook user profile: {detail}")
    me = me_r.json() or {}
    fb_user_id = str(me.get("id") or "").strip()
    fb_name = (me.get("name") or "").strip()
    fb_email = (me.get("email") or "").strip().lower()
    fb_picture = ((me.get("picture") or {}).get("data") or {}).get("url") or ""
    if not fb_user_id:
        raise HTTPException(400, "Facebook profile response missing user id")

    # 4) Persist a lightweight identity record for audit/analytics. We do NOT
    #    auto-create a platform user here — that decision is left to the SPA
    #    (which knows the intended flow: link vs. login vs. signup).
    identity_doc = {
        "provider": "facebook",
        "provider_user_id": fb_user_id,
        "name": fb_name,
        "email": fb_email,
        "picture": fb_picture,
        "access_token_expires_in": token_expires_in,
        "state": state,
        "created_at": now_utc().isoformat(),
    }
    try:
        await db.oauth_identities.update_one(
            {"provider": "facebook", "provider_user_id": fb_user_id},
            {"$set": identity_doc},
            upsert=True,
        )
    except Exception as e:
        # Non-fatal: identity persistence should never block the redirect.
        log.warning("facebook_oauth: failed to persist identity: %s", e)

    await audit("facebook_oauth_callback", "auth", fb_user_id, None,
                {"email": fb_email, "name": fb_name, "state": state})

    # 5) If the caller expects JSON (e.g. curl / mobile client), return the
    #    profile inline. Browsers get a redirect back to the SPA carrying the
    #    Facebook user id + email so the SPA can complete the flow.
    accept = (request.headers.get("accept") or "").lower()
    payload = {
        "ok": True,
        "provider": "facebook",
        "user": {
            "id": fb_user_id,
            "name": fb_name,
            "email": fb_email or None,
            "picture": fb_picture or None,
        },
        "state": state,
    }
    if "application/json" in accept and "text/html" not in accept:
        return payload

    success_url = _fb_env("FACEBOOK_LOGIN_SUCCESS_URL") or "/dashboard"
    qp = httpx.QueryParams({
        "fb_id": fb_user_id,
        "fb_name": fb_name,
        "fb_email": fb_email,
        "state": state or "",
    })
    sep = "&" if "?" in success_url else "?"
    return RedirectResponse(url=f"{success_url}{sep}{qp}", status_code=302)


# ───────────────────────── Users / Team ─────────────────────────
@api.get("/users")
async def list_users(user: dict = Depends(current_user)):
    return await db.users.find(cflt(user), {"_id": 0, "password_hash": 0}).to_list(500)

@api.delete("/users/{user_id}")
async def delete_user(user_id: str, actor: dict = Depends(require_roles("super_admin","admin"))):
    if user_id == actor["id"]:
        raise HTTPException(400, "Cannot delete yourself")
    target = await db.users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
    if not target:
        raise HTTPException(404, "User not found")
    if actor.get("company_id") and target.get("company_id") != actor["company_id"]:
        raise HTTPException(403, "Cannot delete users outside your company")
    await db.users.delete_one({"id": user_id})
    await audit("user_deleted", "user", user_id, actor, {"target_email": target.get("email")})
    return {"ok": True}

# ───────────────────────── Companies (multi-tenant SaaS) ─────────────────────────
class CompanyIn(BaseModel):
    name: str
    admin_email: EmailStr
    admin_password: str
    admin_name: Optional[str] = None

class CompanyUpdate(BaseModel):
    name: Optional[str] = None
    is_active: Optional[bool] = None

TENANT_COLLECTIONS = [
    "contacts", "contact_lists", "templates", "campaigns", "campaign_recipients",
    "messages", "conversations", "call_logs", "bills", "bill_batches",
    "notice_templates", "notice_pdfs", "voice_campaigns", "reminder_schedules",
    "usage_records", "audit_logs", "company_whatsapp_configs",
    "wallets", "wallet_transactions", "wallet_recharge_orders", "wallet_alerts",
    "wa_onboarding_intents",
]

@api.get("/companies")
async def list_companies(_: dict = Depends(require_roles("super_admin"))):
    comps = await db.companies.find({}, {"_id": 0}).sort("created_at", -1).to_list(200)
    for c in comps:
        cid = c["id"]
        c["stats"] = {
            "users": await db.users.count_documents({"company_id": cid}),
            "contacts": await db.contacts.count_documents({"company_id": cid}),
            "messages": await db.messages.count_documents({"company_id": cid}),
            "campaigns": await db.campaigns.count_documents({"company_id": cid}),
        }
        wa = await db.company_whatsapp_configs.find_one({"company_id": cid}, {"_id": 0, "phone_number_id": 1, "mock": 1, "is_active": 1})
        c["whatsapp"] = {
            "configured": bool(wa),
            "live": bool(wa and not wa.get("mock", True) and wa.get("is_active", True)),
            "phone_number_id": (wa or {}).get("phone_number_id", ""),
        }
        agg = await db.usage_records.aggregate([
            {"$match": {"company_id": cid}},
            {"$group": {"_id": None, "amount": {"$sum": "$amount"}, "units": {"$sum": "$units"}}},
        ]).to_list(1)
        c["usage"] = {"amount": round(agg[0]["amount"], 2) if agg else 0, "units": agg[0]["units"] if agg else 0}
    return comps

@api.post("/companies")
async def create_company(body: CompanyIn, actor: dict = Depends(require_roles("super_admin"))):
    if await db.users.find_one({"email": body.admin_email.lower()}):
        raise HTTPException(409, "Admin email already exists")
    if len(body.admin_password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")
    comp = {"id": new_id(), "name": body.name.strip(), "is_active": True,
            "admin_email": body.admin_email.lower(), "created_at": iso(now_utc())}
    await db.companies.insert_one(comp)
    admin_user = {
        "id": new_id(), "email": body.admin_email.lower(), "password_hash": hash_pw(body.admin_password),
        "name": body.admin_name or f"{body.name.strip()} Admin", "role": "admin",
        "company_id": comp["id"], "token_version": 1, "created_at": iso(now_utc()),
    }
    await db.users.insert_one(admin_user)
    await audit("company_created", "company", comp["id"], actor, {"name": comp["name"], "admin_email": admin_user["email"]})
    return clean(comp)

@api.patch("/companies/{company_id}")
async def update_company(company_id: str, body: CompanyUpdate, actor: dict = Depends(require_roles("super_admin"))):
    upd = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if not upd:
        raise HTTPException(400, "No fields")
    await db.companies.update_one({"id": company_id}, {"$set": upd})
    await audit("company_updated", "company", company_id, actor, upd)
    return await db.companies.find_one({"id": company_id}, {"_id": 0})

@api.delete("/companies/{company_id}")
async def delete_company(company_id: str, actor: dict = Depends(require_roles("super_admin"))):
    comp = await db.companies.find_one({"id": company_id}, {"_id": 0})
    if not comp:
        raise HTTPException(404, "Not found")
    msg_ids = [m["id"] for m in await db.messages.find({"company_id": company_id}, {"_id": 0, "id": 1}).to_list(100000)]
    if msg_ids:
        await db.message_events.delete_many({"message_id": {"$in": msg_ids}})
    for coll in TENANT_COLLECTIONS:
        await db[coll].delete_many({"company_id": company_id})
    # WhatsApp accounts onboarded through Meta's link go back to the unassigned pool
    await db.wa_onboarding_accounts.update_many(
        {"company_id": company_id}, {"$set": {"company_id": None, "status": "unassigned"}})
    await db.users.delete_many({"company_id": company_id})
    await db.companies.delete_one({"id": company_id})
    await audit("company_deleted", "company", company_id, actor, {"name": comp.get("name")})
    return {"ok": True}

# ───────────────────────── Contacts ─────────────────────────
@api.get("/contacts")
async def list_contacts(q: Optional[str] = None, list_id: Optional[str] = None, user: dict = Depends(current_user)):
    flt: Dict[str, Any] = cflt(user)
    if q:
        flt["$or"] = [{"name": {"$regex": q, "$options": "i"}}, {"phone": {"$regex": q}}, {"email": {"$regex": q, "$options": "i"}}]
    if list_id:
        flt["list_ids"] = list_id
    docs = await db.contacts.find(flt, {"_id": 0}).sort("created_at", -1).to_list(1000)
    return docs

@api.post("/contacts")
async def create_contact(body: ContactIn, user: dict = Depends(current_user)):
    doc = body.model_dump()
    doc["id"] = new_id()
    doc["opted_out"] = False
    doc["company_id"] = user.get("company_id")
    doc["created_at"] = iso(now_utc())
    await db.contacts.insert_one(doc)
    return clean(doc)

@api.get("/contacts/{contact_id}")
async def get_contact(contact_id: str, user: dict = Depends(current_user)):
    c = await db.contacts.find_one(cflt(user, {"id": contact_id}), {"_id": 0})
    if not c:
        raise HTTPException(404, "Contact not found")
    return c

@api.patch("/contacts/{contact_id}")
async def update_contact(contact_id: str, body: ContactUpdate, user: dict = Depends(current_user)):
    upd = {k: v for k, v in body.model_dump(exclude_none=True).items()}
    if not upd:
        raise HTTPException(400, "No fields")
    res = await db.contacts.update_one(cflt(user, {"id": contact_id}), {"$set": upd})
    if res.matched_count == 0:
        raise HTTPException(404, "Contact not found")
    return await db.contacts.find_one(cflt(user, {"id": contact_id}), {"_id": 0})

@api.delete("/contacts/{contact_id}")
async def delete_contact(contact_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    await db.contacts.delete_one(cflt(user, {"id": contact_id}))
    return {"ok": True}

@api.post("/contacts/bulk-delete")
async def bulk_delete_contacts(ids: List[str], user: dict = Depends(require_roles("super_admin","admin"))):
    res = await db.contacts.delete_many(cflt(user, {"id": {"$in": ids}}))
    return {"deleted": res.deleted_count}

@api.post("/contacts/import")
async def import_contacts_csv(file: UploadFile = File(...), user: dict = Depends(current_user)):
    """Import contacts from CSV or Excel (xlsx/xls). Detects format by filename
    extension. Handles duplicates (existing phone in tenant scope is skipped, not
    overwritten) and returns a detailed error report per-row for the client to
    surface."""
    raw = await file.read()
    filename = (file.filename or "").lower()
    is_excel = filename.endswith(".xlsx") or filename.endswith(".xls")

    rows: List[Dict[str, str]] = []
    format_err: Optional[str] = None
    if is_excel:
        try:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            ws = wb.active
            headers: List[str] = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i == 0:
                    headers = [(str(c).strip().lower() if c is not None else "") for c in row]
                    continue
                d = {}
                for h, v in zip(headers, row):
                    if not h:
                        continue
                    d[h] = "" if v is None else str(v).strip()
                if any(d.values()):
                    rows.append(d)
        except Exception as e:
            format_err = f"Could not read Excel file: {e}"
    else:
        try:
            text = raw.decode("utf-8", errors="ignore")
            for r in csv.DictReader(io.StringIO(text)):
                rows.append({(k or "").strip().lower(): (str(v).strip() if v is not None else "") for k, v in r.items()})
        except Exception as e:
            format_err = f"Could not read CSV file: {e}"

    if format_err:
        raise HTTPException(400, format_err)
    if not rows:
        raise HTTPException(400, "No data rows found. Expected a header row followed by data rows.")

    # Preload existing phones for tenant so we can skip duplicates in one pass
    existing_phones = set()
    async for c in db.contacts.find(cflt(user), {"_id": 0, "phone": 1}):
        if c.get("phone"):
            existing_phones.add(c["phone"])

    docs = []
    errors: List[Dict[str, Any]] = []
    duplicates = 0
    for idx, row in enumerate(rows, start=2):  # start=2 so error rows line up with spreadsheet row #s
        phone = (row.get("phone") or row.get("mobile") or row.get("phone_number") or "").strip()
        name = (row.get("name") or row.get("full_name") or "").strip()
        if not phone:
            errors.append({"row": idx, "reason": "missing phone"})
            continue
        if not name:
            errors.append({"row": idx, "reason": "missing name"})
            continue
        # Normalize +91 for Indian numbers if missing
        if not phone.startswith("+") and phone.isdigit() and len(phone) >= 10:
            phone = "+" + phone
        if phone in existing_phones:
            duplicates += 1
            continue
        existing_phones.add(phone)  # prevent same-batch dupes too
        docs.append({
            "id": new_id(), "name": name, "phone": phone,
            "email": (row.get("email") or "").strip() or None,
            "tags": [t.strip() for t in (row.get("tags") or "").split(",") if t.strip()],
            "list_ids": [], "dnd": False, "opted_out": False,
            "notes": (row.get("notes") or "").strip(),
            "custom_fields": {}, "company_id": user.get("company_id"),
            "created_at": iso(now_utc()),
        })
    if docs:
        await db.contacts.insert_many(docs)
    await audit("contacts_imported", "contacts", "", user,
                {"format": "xlsx" if is_excel else "csv",
                 "rows_read": len(rows), "inserted": len(docs),
                 "duplicates": duplicates, "errors": len(errors)})
    return {
        "format": "xlsx" if is_excel else "csv",
        "rows_read": len(rows),
        "inserted": len(docs),
        "duplicates": duplicates,
        "errors": errors[:100],   # cap error report size
        "error_count": len(errors),
    }

# ───────────────────────── Lists ─────────────────────────
@api.get("/lists")
async def list_lists(user: dict = Depends(current_user)):
    return await db.contact_lists.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(500)

@api.post("/lists")
async def create_list(body: ListIn, user: dict = Depends(current_user)):
    doc = body.model_dump()
    doc["id"] = new_id()
    doc["company_id"] = user.get("company_id")
    doc["created_at"] = iso(now_utc())
    await db.contact_lists.insert_one(doc)
    return clean(doc)

@api.delete("/lists/{list_id}")
async def delete_list(list_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    """Deletes the list itself and detaches every contact from its list_ids.
    Contacts are NEVER deleted from the master Contacts collection — only the
    list membership is removed."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")
    await db.contact_lists.delete_one(cflt(user, {"id": list_id}))
    # Strip this list_id from every contact that referenced it (tenant-scoped).
    detach_res = await db.contacts.update_many(
        cflt(user, {"list_ids": list_id}),
        {"$pull": {"list_ids": list_id}},
    )
    await audit("list_deleted", "contact_list", list_id, user,
                {"detached_contacts": detach_res.modified_count})
    return {"ok": True, "detached_contacts": detach_res.modified_count}


@api.get("/lists/{list_id}/members")
async def list_members(list_id: str, q: Optional[str] = None,
                       user: dict = Depends(current_user)):
    """Return every contact whose list_ids includes this list. Optional `q` filters
    by name/phone/email substring. Tenant-scoped."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")
    flt = cflt(user, {"list_ids": list_id})
    if q:
        flt["$or"] = [
            {"name": {"$regex": q, "$options": "i"}},
            {"phone": {"$regex": q}},
            {"email": {"$regex": q, "$options": "i"}},
        ]
    return await db.contacts.find(flt, {"_id": 0}).sort("created_at", -1).to_list(5000)


class ListMemberIds(BaseModel):
    contact_ids: List[str]


@api.post("/lists/{list_id}/members/attach")
async def attach_existing_members(list_id: str, body: ListMemberIds,
                                   user: dict = Depends(require_roles("super_admin","admin"))):
    """Add EXISTING tenant contacts to a list without creating new contact rows.
    Idempotent via $addToSet; returns the number of rows actually modified."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")
    if not body.contact_ids:
        raise HTTPException(400, "contact_ids is empty")
    res = await db.contacts.update_many(
        cflt(user, {"id": {"$in": body.contact_ids}, "list_ids": {"$ne": list_id}}),
        {"$addToSet": {"list_ids": list_id}},
    )
    await audit("list_members_attached", "contact_list", list_id, user,
                {"requested": len(body.contact_ids), "attached": res.modified_count})
    return {"attached": res.modified_count, "already_in_list": len(body.contact_ids) - res.modified_count}


@api.post("/lists/{list_id}/members/detach")
async def detach_members(list_id: str, body: ListMemberIds,
                          user: dict = Depends(require_roles("super_admin","admin"))):
    """Bulk remove contacts from a list. Contacts are NOT deleted from the master
    Contacts collection — only the list_ids entry is stripped."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")
    if not body.contact_ids:
        raise HTTPException(400, "contact_ids is empty")
    res = await db.contacts.update_many(
        cflt(user, {"id": {"$in": body.contact_ids}}),
        {"$pull": {"list_ids": list_id}},
    )
    await audit("list_members_detached", "contact_list", list_id, user,
                {"requested": len(body.contact_ids), "detached": res.modified_count})
    return {"detached": res.modified_count}


@api.delete("/lists/{list_id}/members/{contact_id}")
async def remove_one_member(list_id: str, contact_id: str,
                             user: dict = Depends(require_roles("super_admin","admin","manager"))):
    """Remove a single contact from a specific list. This ONLY strips the
    list membership — the contact itself remains in the master Contacts
    section. Use DELETE /api/contacts/{id} to permanently delete a contact."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")
    res = await db.contacts.update_one(
        cflt(user, {"id": contact_id}),
        {"$pull": {"list_ids": list_id}},
    )
    if res.matched_count == 0:
        raise HTTPException(404, "Contact not found")
    return {"ok": True, "removed_from_list": res.modified_count == 1}


@api.patch("/lists/{list_id}")
async def update_list(list_id: str, body: ListIn, user: dict = Depends(require_roles("super_admin","admin"))):
    await db.contact_lists.update_one(cflt(user, {"id": list_id}), {"$set": body.model_dump()})
    return await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})


class ListMemberContact(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    tags: Optional[List[str]] = None


class ListMembersIn(BaseModel):
    contacts: List[ListMemberContact] = []


async def _attach_contacts_to_list(user: dict, list_id: str, rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Given normalized rows [{name, phone, email, tags}], upserts contacts into the
    tenant scope and attaches `list_id` to each contact's `list_ids`. If a phone
    already exists we ADD the list_id to it (not duplicate the row); if no phone
    but email exists we treat email as the identity key. Rows lacking both are
    rejected with a clear error."""
    lst = await db.contact_lists.find_one(cflt(user, {"id": list_id}), {"_id": 0})
    if not lst:
        raise HTTPException(404, "List not found")

    # Preload existing contacts (by phone AND by email) for fast lookup
    phone_to_id: Dict[str, str] = {}
    email_to_id: Dict[str, str] = {}
    async for c in db.contacts.find(cflt(user), {"_id": 0, "id": 1, "phone": 1, "email": 1}):
        if c.get("phone"):
            phone_to_id[c["phone"]] = c["id"]
        if c.get("email"):
            email_to_id[c["email"].lower()] = c["id"]

    to_insert: List[Dict[str, Any]] = []
    attach_ids: List[str] = []
    errors: List[Dict[str, Any]] = []
    duplicates_in_list = 0
    for idx, row in enumerate(rows, start=1):
        phone = (row.get("phone") or "").strip()
        email = (row.get("email") or "").strip().lower()
        name = (row.get("name") or "").strip()
        if not phone and not email:
            errors.append({"row": idx, "reason": "missing phone and email"})
            continue
        # Normalize +91 for Indian numbers
        if phone and not phone.startswith("+") and phone.replace(" ", "").isdigit() and len(phone.replace(" ", "")) >= 10:
            phone = "+" + phone.replace(" ", "")
        existing_id = None
        if phone and phone in phone_to_id:
            existing_id = phone_to_id[phone]
        elif email and email in email_to_id:
            existing_id = email_to_id[email]
        if existing_id:
            attach_ids.append(existing_id)
            continue
        # Fallback name for paste-only email/phone
        display_name = name or phone or email
        new_doc = {
            "id": new_id(),
            "name": display_name,
            "phone": phone or "",
            "email": email or None,
            "tags": row.get("tags") or [],
            "list_ids": [list_id],
            "dnd": False, "opted_out": False,
            "notes": "", "custom_fields": {},
            "company_id": user.get("company_id"),
            "created_at": iso(now_utc()),
        }
        to_insert.append(new_doc)
        if phone:
            phone_to_id[phone] = new_doc["id"]
        if email:
            email_to_id[email] = new_doc["id"]

    if to_insert:
        await db.contacts.insert_many(to_insert)
    if attach_ids:
        # $addToSet ensures no duplicate list_id if contact was already in this list
        res = await db.contacts.update_many(
            cflt(user, {"id": {"$in": attach_ids}, "list_ids": {"$ne": list_id}}),
            {"$addToSet": {"list_ids": list_id}},
        )
        duplicates_in_list = len(attach_ids) - res.modified_count

    await audit("list_members_added", "contact_list", list_id, user,
                {"inserted": len(to_insert), "attached": len(attach_ids),
                 "errors": len(errors), "already_in_list": duplicates_in_list})
    return {
        "list_id": list_id,
        "inserted": len(to_insert),
        "attached_existing": len(attach_ids) - duplicates_in_list,
        "already_in_list": duplicates_in_list,
        "errors": errors[:100],
        "error_count": len(errors),
    }


@api.post("/lists/{list_id}/members")
async def add_list_members(list_id: str, body: ListMembersIn, user: dict = Depends(require_roles("super_admin","admin"))):
    """Add structured contacts to a list (JSON body). Each contact needs at least
    a phone OR an email. If the identity already exists in the tenant scope, we
    just attach the list_id; otherwise a new contact is created."""
    rows = [{"name": c.name or "", "phone": c.phone or "", "email": c.email or "", "tags": c.tags or []}
            for c in body.contacts]
    if not rows:
        raise HTTPException(400, "No contacts provided")
    return await _attach_contacts_to_list(user, list_id, rows)


@api.post("/lists/{list_id}/members/import")
async def import_list_members(list_id: str, file: UploadFile = File(...),
                              user: dict = Depends(require_roles("super_admin","admin"))):
    """Import contacts from CSV or Excel and attach them to the given list.
    Reuses the same header conventions as /contacts/import (phone/mobile, name,
    email, tags)."""
    raw = await file.read()
    filename = (file.filename or "").lower()
    is_excel = filename.endswith(".xlsx") or filename.endswith(".xls")
    rows: List[Dict[str, Any]] = []
    if is_excel:
        try:
            from openpyxl import load_workbook
            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            ws = wb.active
            headers: List[str] = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i == 0:
                    headers = [(str(c).strip().lower() if c is not None else "") for c in row]
                    continue
                d = {}
                for h, v in zip(headers, row):
                    if not h:
                        continue
                    d[h] = "" if v is None else str(v).strip()
                if any(d.values()):
                    rows.append(d)
        except Exception as e:
            raise HTTPException(400, f"Could not read Excel file: {e}")
    else:
        try:
            text = raw.decode("utf-8", errors="ignore")
            for r in csv.DictReader(io.StringIO(text)):
                rows.append({(k or "").strip().lower(): (str(v).strip() if v is not None else "") for k, v in r.items()})
        except Exception as e:
            raise HTTPException(400, f"Could not read CSV file: {e}")
    if not rows:
        raise HTTPException(400, "No data rows found. Expected a header row followed by data rows.")
    norm_rows = []
    for r in rows:
        norm_rows.append({
            "name": r.get("name") or r.get("full_name") or "",
            "phone": r.get("phone") or r.get("mobile") or r.get("phone_number") or "",
            "email": r.get("email") or "",
            "tags": [t.strip() for t in (r.get("tags") or "").split(",") if t.strip()],
        })
    return await _attach_contacts_to_list(user, list_id, norm_rows)


class ListPasteIn(BaseModel):
    text: str


@api.post("/lists/{list_id}/members/paste")
async def paste_list_members(list_id: str, body: ListPasteIn,
                             user: dict = Depends(require_roles("super_admin","admin"))):
    """Parse a free-form text blob (comma, semicolon, tab, or newline separated)
    for phone numbers and email addresses, then attach them to the list.
    Perfect for the common "I have a list of numbers in Excel/Notepad — paste
    and go" flow. Each token becomes one contact. Duplicates are merged."""
    import re
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "No text provided")
    # Split on any whitespace, comma, semicolon, or pipe
    tokens = re.split(r"[\s,;|]+", text)
    email_re = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    phone_re = re.compile(r"^\+?\d[\d\s\-]{7,}$")
    rows: List[Dict[str, Any]] = []
    seen: set = set()
    for tok in tokens:
        tok = tok.strip()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        if email_re.match(tok):
            rows.append({"name": "", "phone": "", "email": tok, "tags": []})
        elif phone_re.match(tok):
            rows.append({"name": "", "phone": tok, "email": "", "tags": []})
        # Silently ignore tokens that are neither phone nor email
    if not rows:
        raise HTTPException(400, "No valid phone numbers or email addresses found in the pasted text")
    return await _attach_contacts_to_list(user, list_id, rows)


@api.get("/export/contacts.csv")
async def export_contacts_csv(user: dict = Depends(current_user)):
    from fastapi.responses import Response as FastResponse
    docs = await db.contacts.find(cflt(user), {"_id": 0}).to_list(10000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["name", "phone", "email", "tags", "dnd", "opted_out", "city", "created_at"])
    for c in docs:
        w.writerow([
            c.get("name",""), c.get("phone",""), c.get("email",""),
            ",".join(c.get("tags") or []), c.get("dnd", False), c.get("opted_out", False),
            (c.get("custom_fields") or {}).get("city",""), c.get("created_at",""),
        ])
    return FastResponse(content=buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=contacts.csv"})

# ───────────────────────── Templates ─────────────────────────
@api.get("/templates")
async def list_templates(channel: Optional[Channel] = None, user: dict = Depends(current_user)):
    flt = cflt(user, {"channel": channel} if channel else {})
    return await db.templates.find(flt, {"_id": 0}).sort("created_at", -1).to_list(500)

@api.post("/templates")
async def create_template(body: TemplateIn, user: dict = Depends(current_user)):
    doc = body.model_dump()
    doc["id"] = new_id()
    doc["company_id"] = user.get("company_id")
    doc["created_at"] = iso(now_utc())
    await db.templates.insert_one(doc)
    return clean(doc)

@api.patch("/templates/{template_id}")
async def update_template(template_id: str, body: TemplateIn, user: dict = Depends(current_user)):
    await db.templates.update_one(cflt(user, {"id": template_id}), {"$set": body.model_dump()})
    t = await db.templates.find_one(cflt(user, {"id": template_id}), {"_id": 0})
    return t

@api.delete("/templates/{template_id}")
async def delete_template(template_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    await db.templates.delete_one(cflt(user, {"id": template_id}))
    return {"ok": True}

# ───────────────────────── Campaigns ─────────────────────────
def render_body(tpl_body: str, contact: dict, variables_map: Dict[str, Any]) -> str:
    body = tpl_body
    merged = {"name": contact.get("name",""), "phone": contact.get("phone","")}
    merged.update(variables_map or {})
    for k, v in merged.items():
        body = body.replace("{{" + k + "}}", str(v))
    return body

async def resolve_audience(user: dict, list_ids: List[str], contact_ids: List[str]) -> List[dict]:
    flt: Dict[str, Any] = cflt(user, {"opted_out": {"$ne": True}, "dnd": {"$ne": True}})
    or_clauses = []
    if list_ids:
        or_clauses.append({"list_ids": {"$in": list_ids}})
    if contact_ids:
        or_clauses.append({"id": {"$in": contact_ids}})
    if or_clauses:
        flt["$or"] = or_clauses
    return await db.contacts.find(flt, {"_id": 0}).to_list(10000)

@api.get("/campaigns")
async def list_campaigns(user: dict = Depends(current_user)):
    return await db.campaigns.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(500)

@api.get("/campaigns/{campaign_id}")
async def get_campaign(campaign_id: str, user: dict = Depends(current_user)):
    c = await db.campaigns.find_one(cflt(user, {"id": campaign_id}), {"_id": 0})
    if not c:
        raise HTTPException(404, "Not found")
    recipients = await db.campaign_recipients.find(cflt(user, {"campaign_id": campaign_id}), {"_id": 0}).limit(500).to_list(500)
    return {"campaign": c, "recipients": recipients}

@api.post("/campaigns")
async def create_campaign(body: CampaignIn, background: BackgroundTasks, user: dict = Depends(current_user)):
    # Two template modes:
    # (1) Local template — the historical path; body/media stored in `templates` collection.
    # (2) WhatsApp APPROVED template (Meta) — required for cold broadcasts outside the 24-hour
    #     session window. We build a synthetic tpl doc so the downstream sender uses
    #     adapter.send_template() with the exact Meta template name + components.
    is_wa_template = body.channel == "whatsapp" and bool((body.wa_template_name or "").strip())
    if is_wa_template:
        tpl = {
            "id": "wa_template::" + body.wa_template_name,
            "channel": "whatsapp",
            "name": body.wa_template_name,
            "body": body.wa_template_body_preview or f"[WA template: {body.wa_template_name}]",
            "media_url": None,
            "template_name": body.wa_template_name,
            "template_language": body.wa_template_language or "en_US",
            "template_components": body.wa_template_components or [],
        }
    else:
        if not body.template_id:
            raise HTTPException(400, "template_id is required (or provide wa_template_name for WhatsApp)")
        tpl = await db.templates.find_one(cflt(user, {"id": body.template_id}), {"_id": 0})
        if not tpl:
            raise HTTPException(404, "Template not found")
    audience = await resolve_audience(user, body.list_ids, body.contact_ids)
    schedule_dt = None
    if body.schedule_at:
        try:
            schedule_dt = datetime.fromisoformat(body.schedule_at.replace("Z","+00:00"))
        except Exception:
            schedule_dt = None
    status = "scheduled" if schedule_dt and schedule_dt > now_utc() else "running"
    camp = {
        "id": new_id(), "name": body.name, "channel": body.channel,
        "template_id": body.template_id or tpl["id"],
        "wa_template_name": tpl.get("template_name") if is_wa_template else None,
        "wa_template_language": tpl.get("template_language") if is_wa_template else None,
        "wa_template_components": tpl.get("template_components") if is_wa_template else None,
        "list_ids": body.list_ids, "contact_ids": body.contact_ids,
        "schedule_at": body.schedule_at, "status": status,
        "stats": {"queued": len(audience), "sent": 0, "delivered": 0, "failed": 0, "replied": 0},
        "company_id": user.get("company_id"),
        "created_by": user["email"], "created_at": iso(now_utc()),
    }
    await db.campaigns.insert_one(camp)
    recipients = [{"id": new_id(), "campaign_id": camp["id"], "contact_id": c["id"], "status": "queued", "company_id": user.get("company_id"), "created_at": iso(now_utc())} for c in audience]
    if recipients:
        await db.campaign_recipients.insert_many(recipients)
    await audit("campaign_created", "campaign", camp["id"], user, {"name": camp["name"], "channel": camp["channel"], "audience_size": len(audience), "status": status})
    if status == "running":
        background.add_task(run_campaign, camp["id"], body.channel, tpl, audience, body.variables_map, user.get("company_id"))
    return clean(camp)

# Per-channel concurrency semaphores (Meta WA limit: 80 msg/sec; keep conservative)
CHANNEL_CONCURRENCY = {"whatsapp": 20, "sms": 40, "rcs": 20, "voice": 5}
_channel_semaphores: Dict[str, asyncio.Semaphore] = {}


def _get_channel_sem(channel: str) -> asyncio.Semaphore:
    if channel not in _channel_semaphores:
        _channel_semaphores[channel] = asyncio.Semaphore(CHANNEL_CONCURRENCY.get(channel, 10))
    return _channel_semaphores[channel]


async def _send_one_campaign_recipient(campaign_id: str, channel: str, adapter, tpl: dict,
                                       c: dict, body: str, company_id: Optional[str]) -> str:
    """Send one recipient with wallet debit + refund on failure. Returns 'sent'|'skipped'|'failed'."""
    mid = new_id()
    msg = {
        "id": mid, "channel": channel, "contact_id": c["id"], "direction": "outbound",
        "body": body, "media_url": tpl.get("media_url"),
        "status": "queued", "provider_message_id": None,
        "campaign_id": campaign_id, "company_id": company_id,
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    }
    await db.messages.insert_one(msg)
    price_paise, price_info = await _send_price(
        channel, company_id, template_name=tpl.get("template_name"),
        template_language=tpl.get("template_language"), phone_number_id=tpl.get("phone_number_id"))
    if company_id and price_paise > 0:
        ok = await _debit_wallet(company_id, price_paise,
                                 {"message_id": mid, "channel": channel, "campaign_id": campaign_id, **price_info})
        if not ok:
            await db.messages.update_one({"id": mid}, {"$set": {"status": "failed"}})
            await emit_event(mid, "failed", reason="insufficient_wallet_balance")
            await db.campaign_recipients.update_one({"campaign_id": campaign_id, "contact_id": c["id"]},
                                                    {"$set": {"status": "skipped_low_balance"}})
            return "skipped"
    try:
        async with _get_channel_sem(channel):
            # WhatsApp APPROVED template broadcast (required for cold sends outside 24h window)
            if channel == "whatsapp" and tpl.get("template_name"):
                campaign_components = await _prepare_wa_template_send_components(
                    company_id=company_id,
                    template_name=tpl["template_name"],
                    language_code=tpl.get("template_language") or "en_US",
                    components=tpl.get("template_components") or [],
                )
                resp = await adapter.send_template(
                    c["phone"], tpl["template_name"],
                    language_code=tpl.get("template_language") or "en_US",
                    components=campaign_components or None,
                    company_id=company_id,
                )
            else:
                resp = await adapter.send(c["phone"], body, tpl.get("media_url"), company_id=company_id)
        await db.messages.update_one({"id": mid},
                                     {"$set": {"provider_message_id": resp.get("provider_message_id"),
                                               "status": "queued"}})
    except Exception as e:
        # Refund wallet
        if company_id and price_paise > 0:
            await db.wallets.update_one({"company_id": company_id},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": company_id, "type": "credit",
                "amount_paise": price_paise,
                "meta": {"reason": "campaign_send_failed_refund", "message_id": mid, "campaign_id": campaign_id},
                "created_at": iso(now_utc()),
            })
        await emit_event(mid, "failed", reason=str(e))
        return "failed"
    await db.campaign_recipients.update_one({"campaign_id": campaign_id, "contact_id": c["id"]},
                                            {"$set": {"status": "sent"}})
    await db.conversations.update_one(
        {"contact_id": c["id"], "channel": channel},
        {"$set": {"last_message_at": iso(now_utc()), "last_message": body, "company_id": company_id}},
        upsert=True,
    )
    if resp.get("mode") == "live":
        await emit_event(mid, "sent", source=getattr(adapter, "provider_key", "live"))
        await db.usage_records.insert_one({
            "id": new_id(), "channel": channel, "message_id": mid, "units": 1,
            "amount": _usage_amount(channel, price_paise, company_id), "currency": "INR", "company_id": company_id,
            "created_at": iso(now_utc()),
        })
    else:
        asyncio.create_task(deliver_message(mid, channel))
    return "sent"


# Broadcast v2 — Redis + Celery distributed queue
BROADCAST_ENGINE = (os.environ.get("BROADCAST_ENGINE") or "celery").lower()
_celery_task = None


def _get_celery_task():
    """Lazy import so backend still runs if celery/redis is down."""
    global _celery_task
    if _celery_task is None:
        try:
            from celery_app import send_broadcast_message
            _celery_task = send_broadcast_message
        except Exception as e:
            log.warning("Celery import failed — falling back to asyncio broadcast: %s", e)
            _celery_task = False
    return _celery_task if _celery_task is not False else None


async def _enqueue_recipient_celery(campaign_id: str, channel: str, tpl: dict, c: dict,
                                    body: str, company_id: Optional[str]) -> str:
    """v2 path: create message row + wallet debit + enqueue Celery task. Returns 'queued'|'skipped'|'failed'."""
    mid = new_id()
    await db.messages.insert_one({
        "id": mid, "channel": channel, "contact_id": c["id"], "direction": "outbound",
        "body": body, "media_url": tpl.get("media_url"),
        "status": "queued", "provider_message_id": None,
        "campaign_id": campaign_id, "company_id": company_id,
        "broadcast_engine": "celery",
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    })
    price_paise, price_info = await _send_price(
        channel, company_id, template_name=tpl.get("template_name"),
        template_language=tpl.get("template_language"), phone_number_id=tpl.get("phone_number_id"))
    if company_id and price_paise > 0:
        ok = await _debit_wallet(company_id, price_paise,
                                 {"message_id": mid, "channel": channel, "campaign_id": campaign_id, **price_info})
        if not ok:
            await db.messages.update_one({"id": mid}, {"$set": {"status": "failed", "error": "insufficient_wallet_balance"}})
            await emit_event(mid, "failed", reason="insufficient_wallet_balance")
            return "skipped"
    task = _get_celery_task()
    if not task:
        # Refund + fallback to in-process
        if company_id and price_paise > 0:
            await db.wallets.update_one({"company_id": company_id},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
        return "failed"
    queued_components = tpl.get("template_components")
    if channel == "whatsapp" and tpl.get("template_name"):
        queued_components = await _prepare_wa_template_send_components(
            company_id=company_id,
            template_name=tpl["template_name"],
            language_code=tpl.get("template_language") or "en_US",
            components=tpl.get("template_components") or [],
            phone_number_id=tpl.get("phone_number_id"),
        )
    task.delay(
        message_id=mid, campaign_id=campaign_id, company_id=company_id,
        channel=channel, to_phone=c["phone"], body=body,
        template_name=tpl.get("template_name"),
        template_language=tpl.get("template_language") or "en_US",
        template_components=queued_components,
        phone_number_id=tpl.get("phone_number_id"),
    )
    return "queued"


async def run_campaign(campaign_id: str, channel: Channel, tpl: dict, audience: List[dict], variables_map: Dict[str, Any], company_id: Optional[str] = None):
    """Run a campaign with pause/cancel support.
    Uses Celery broadcast v2 when BROADCAST_ENGINE=celery + broker reachable.
    Falls back to in-process asyncio semaphore otherwise (single-pod dev)."""
    use_celery = (BROADCAST_ENGINE == "celery" and _get_celery_task() is not None
                  and channel == "whatsapp")  # v2 currently WA-only
    if use_celery:
        await db.campaigns.update_one({"id": campaign_id},
            {"$set": {"broadcast_engine": "celery"}, "$inc": {"stats.queued": len(audience)}})
        stats = {"queued": 0, "skipped": 0, "failed": 0}
        for c in audience:
            camp = await db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "status": 1})
            if not camp or camp.get("status") in ("cancelled", "paused"):
                log.info(f"Campaign {campaign_id} halted during enqueue")
                break
            body = render_body(tpl["body"], c, variables_map)
            result = await _enqueue_recipient_celery(campaign_id, channel, tpl, c, body, company_id)
            stats[result] = stats.get(result, 0) + 1
        # Campaign remains "running" until worker updates last recipient; a periodic reaper marks completed
        await db.campaigns.update_one({"id": campaign_id},
            {"$set": {"enqueue_completed_at": iso(now_utc()),
                      "stats.enqueued": stats["queued"],
                      "stats.skipped": stats["skipped"]}})
        log.info(f"Campaign {campaign_id}: enqueued {stats['queued']} to Celery, skipped {stats['skipped']}")
        return

    # v1 (asyncio) path — kept for backward compat
    adapter = ADAPTERS[channel]
    stats = {"sent": 0, "skipped": 0, "failed": 0}
    for c in audience:
        camp = await db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "status": 1})
        if not camp or camp.get("status") in ("cancelled", "paused"):
            log.info(f"Campaign {campaign_id} {camp.get('status') if camp else 'gone'} — halting")
            break
        body = render_body(tpl["body"], c, variables_map)
        result = await _send_one_campaign_recipient(campaign_id, channel, adapter, tpl, c, body, company_id)
        stats[result] = stats.get(result, 0) + 1
    final_status = "completed"
    camp = await db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "status": 1})
    if camp and camp.get("status") in ("cancelled", "paused"):
        final_status = camp["status"]
    await db.campaigns.update_one({"id": campaign_id},
                                   {"$set": {"status": final_status, "completed_at": iso(now_utc())}})
    # Send campaign-complete email best-effort
    try:
        if email_service.configured and company_id and final_status == "completed":
            comp = await db.companies.find_one({"id": company_id}, {"_id": 0, "name": 1, "admin_email": 1})
            camp_doc = await db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "name": 1, "stats": 1})
            if comp and comp.get("admin_email") and camp_doc:
                from services.email_service import campaign_finished_email_html
                base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
                url = f"{base}/campaigns/{campaign_id}" if base else f"/campaigns/{campaign_id}"
                await email_service.send(
                    to=comp["admin_email"],
                    subject=f"Campaign complete — {camp_doc.get('name', '')}",
                    html=campaign_finished_email_html(camp_doc.get("name", ""), camp_doc.get("stats", {}), url),
                )
    except Exception as e:
        log.warning(f"campaign-complete email failed: {e}")


@api.get("/broadcast/status")
async def broadcast_status(user: dict = Depends(require_roles("super_admin","admin","manager"))):
    """Redis queue depth + Celery worker health (SA gets platform-wide stats)."""
    out: Dict[str, Any] = {"engine": BROADCAST_ENGINE, "redis_up": False, "celery_workers": 0,
                            "queue_depth": None, "active_tasks": None}
    try:
        import redis
        r = redis.from_url(os.environ.get("REDIS_URL") or "redis://127.0.0.1:6379/0", socket_timeout=2)
        r.ping()
        out["redis_up"] = True
        out["queue_depth"] = r.llen("celery")
    except Exception as e:
        out["redis_error"] = str(e)[:200]
    try:
        from celery_app import celery_app as capp
        insp = capp.control.inspect(timeout=2)
        stats = insp.stats() or {}
        active = insp.active() or {}
        out["celery_workers"] = len(stats)
        out["worker_names"] = list(stats.keys())
        out["active_tasks"] = sum(len(v or []) for v in active.values())
    except Exception as e:
        out["celery_error"] = str(e)[:200]
    return out





@api.post("/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: str, user: dict = Depends(require_roles("super_admin","admin","manager"))):
    res = await db.campaigns.update_one(cflt(user, {"id": campaign_id, "status": "running"}),
                                         {"$set": {"status": "paused", "paused_at": iso(now_utc())}})
    if res.matched_count == 0:
        raise HTTPException(400, "Campaign not found or not running")
    return {"ok": True}


@api.post("/campaigns/{campaign_id}/resume")
async def resume_campaign(campaign_id: str, background: BackgroundTasks,
                          user: dict = Depends(require_roles("super_admin","admin","manager"))):
    camp = await db.campaigns.find_one(cflt(user, {"id": campaign_id, "status": "paused"}), {"_id": 0})
    if not camp:
        raise HTTPException(400, "Campaign not found or not paused")
    tpl = await db.templates.find_one(cflt(user, {"id": camp["template_id"]}), {"_id": 0})
    if not tpl:
        raise HTTPException(400, "Template not found")
    # Only resend to recipients whose status is still 'queued'
    pending = await db.campaign_recipients.find(
        cflt(user, {"campaign_id": campaign_id, "status": {"$in": ["queued", "skipped_low_balance"]}}), {"_id": 0}
    ).to_list(100000)
    contacts = await db.contacts.find(cflt(user, {"id": {"$in": [r["contact_id"] for r in pending]}}), {"_id": 0}).to_list(100000)
    await db.campaigns.update_one({"id": campaign_id}, {"$set": {"status": "running"}})
    background.add_task(run_campaign, campaign_id, camp["channel"], tpl, contacts, camp.get("variables_map") or {}, user.get("company_id"))
    return {"ok": True, "resuming_with": len(contacts)}


@api.post("/campaigns/{campaign_id}/cancel")
async def cancel_campaign(campaign_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    res = await db.campaigns.update_one(cflt(user, {"id": campaign_id, "status": {"$in": ["running", "paused", "scheduled"]}}),
                                         {"$set": {"status": "cancelled", "cancelled_at": iso(now_utc())}})
    if res.matched_count == 0:
        raise HTTPException(400, "Campaign not found or already completed")
    return {"ok": True}


@api.delete("/campaigns/{campaign_id}")
async def delete_campaign(campaign_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    await db.campaigns.delete_one(cflt(user, {"id": campaign_id}))
    await db.campaign_recipients.delete_many(cflt(user, {"campaign_id": campaign_id}))
    return {"ok": True}

# ───────────────────────── WhatsApp template send media ─────────────────────────
async def _prepare_wa_template_send_components(
    *,
    company_id: Optional[str],
    template_name: str,
    language_code: str,
    components: Optional[List[Dict[str, Any]]] = None,
    phone_number_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Attach the saved IMAGE/VIDEO/DOCUMENT header media to a template send.

    Template creation uses Meta's resumable ``header_handle`` only for review.
    Sending a media-header template requires a WhatsApp media id in the HEADER
    component. For templates created through this console we keep the original
    file in GridFS, upload it to the selected WhatsApp phone number's /media
    endpoint, cache that media id, and inject the required component.
    """
    # Deep-copy the user supplied payload so callers can safely reuse their object.
    comps: List[Dict[str, Any]] = json.loads(json.dumps(components or []))

    # Respect an explicitly supplied media header. This also lets API clients
    # override the console's saved asset when they already have a Meta media id.
    for comp in comps:
        if (comp.get("type") or "").lower() != "header":
            continue
        for param in comp.get("parameters") or []:
            if (param.get("type") or "").lower() in ("image", "video", "document"):
                return comps

    # Resolve the actual sender credentials first because Meta media ids are tied
    # to the WhatsApp phone-number account used for the send.
    try:
        creds = await (
            meta_wa_credentials(company_id, phone_number_id)
            if phone_number_id
            else meta_wa_credentials(company_id)
        )
    except HTTPException:
        raise
    if not creds:
        return comps

    query: Dict[str, Any] = {
        "company_id": company_id,
        "template_name": (template_name or "").strip().lower(),
        "language": (language_code or "en_US").strip() or "en_US",
        "status": {"$ne": "template_deleted"},
    }
    if (creds.get("waba_id") or "").strip():
        query["waba_id"] = creds["waba_id"].strip()

    media_doc = await db.wa_template_media.find_one(
        query, {"_id": 0}, sort=[("created_at", -1)]
    )
    if not media_doc or not media_doc.get("gridfs_id"):
        return comps

    media_type = (media_doc.get("header_format") or "").strip().lower()
    if media_type not in ("image", "video", "document"):
        return comps

    selected_phone_id = str(creds.get("phone_number_id") or phone_number_id or "")
    meta_media_id: Optional[str] = None

    # Meta media ids are temporary. Reuse a recent cached id for the same sender
    # so campaigns do not re-upload the same video/image for every recipient.
    cache_rows = media_doc.get("send_media_cache") or []
    cache_cutoff = now_utc() - timedelta(days=25)
    for row in cache_rows:
        if str(row.get("phone_number_id") or "") != selected_phone_id:
            continue
        uploaded_at = row.get("uploaded_at")
        try:
            dt = datetime.fromisoformat(str(uploaded_at).replace("Z", "+00:00"))
        except Exception:
            dt = None
        if row.get("media_id") and dt and dt > cache_cutoff:
            meta_media_id = str(row["media_id"])
            break

    if not meta_media_id:
        from bson import ObjectId
        try:
            stream = await media_fs.open_download_stream(ObjectId(media_doc["gridfs_id"]))
        except Exception:
            raise HTTPException(400, "Saved template header media is missing from GridFS. Re-upload the template media.")

        chunks: List[bytes] = []
        total = 0
        max_bytes = 100 * 1024 * 1024
        while True:
            chunk = await stream.read(512 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise HTTPException(413, "Saved template media is larger than the 100 MB console limit")
            chunks.append(chunk)
        file_bytes = b"".join(chunks)
        if not file_bytes:
            raise HTTPException(400, "Saved template header media is empty")

        upload = await meta_wa.upload_media(
            creds,
            file_bytes,
            media_doc.get("filename") or f"template-header.{media_type}",
            media_doc.get("mime_type") or "application/octet-stream",
        )
        if not upload.get("ok") or not upload.get("media_id"):
            raise HTTPException(400, f"Could not prepare template {media_type} for sending: {upload.get('error') or 'Meta media upload failed'}")
        meta_media_id = str(upload["media_id"])

        # Keep caches for other sender numbers, replace the current sender cache.
        new_cache = [r for r in cache_rows if str(r.get("phone_number_id") or "") != selected_phone_id]
        new_cache.append({
            "phone_number_id": selected_phone_id,
            "media_id": meta_media_id,
            "uploaded_at": iso(now_utc()),
        })
        await db.wa_template_media.update_one(
            {"id": media_doc["id"]},
            {"$set": {"send_media_cache": new_cache, "updated_at": iso(now_utc())}},
        )

    media_payload: Dict[str, Any] = {"id": meta_media_id}
    if media_type == "document" and media_doc.get("filename"):
        media_payload["filename"] = media_doc["filename"]

    # Meta expects media-header parameters before body/button components.
    comps.insert(0, {
        "type": "header",
        "parameters": [{"type": media_type, media_type: media_payload}],
    })
    return comps


# ───────────────────────── Messages (single send + logs) ─────────────────────────
@api.post("/messages/send")
async def send_message(body: SendMessageIn, background: BackgroundTasks, user: dict = Depends(current_user)):
    contact = await db.contacts.find_one(cflt(user, {"id": body.contact_id}), {"_id": 0})
    if not contact:
        raise HTTPException(404, "Contact not found")
    if contact.get("opted_out"):
        raise HTTPException(400, "Contact has opted out")
    is_wa_template = (body.channel == "whatsapp" and (body.template_name or "").strip() != "")
    mid = new_id()
    msg = {
        "id": mid, "channel": body.channel, "contact_id": body.contact_id, "direction": "outbound",
        "body": body.body, "media_url": body.media_url, "status": "queued",
        "provider_message_id": None, "campaign_id": None, "company_id": user.get("company_id"),
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    }
    prepared_template_components: List[Dict[str, Any]] = body.template_components or []
    if is_wa_template:
        prepared_template_components = await _prepare_wa_template_send_components(
            company_id=user.get("company_id"),
            template_name=body.template_name.strip(),
            language_code=(body.template_language or "en_US").strip(),
            components=body.template_components or [],
            phone_number_id=body.phone_number_id,
        )
        msg["meta"] = {
            "template_name": body.template_name.strip(),
            "template_language": (body.template_language or "en_US").strip(),
            "template_components": prepared_template_components,
        }
    await db.messages.insert_one(msg)
    # Wallet check + debit (skipped for Super Admin / no-company sends)
    price_paise, price_info = await _send_price(
        body.channel, user.get("company_id"),
        template_name=body.template_name if is_wa_template else None,
        template_language=body.template_language, phone_number_id=body.phone_number_id)
    if user.get("company_id") and price_paise > 0:
        ok = await _debit_wallet(user["company_id"], price_paise,
                                 {"message_id": mid, "channel": body.channel, "contact_id": body.contact_id, **price_info})
        if not ok:
            await db.messages.update_one({"id": mid}, {"$set": {"status": "failed"}})
            await emit_event(mid, "failed", reason="Insufficient wallet balance")
            raise HTTPException(402, "Insufficient wallet balance. Please recharge your wallet to send messages.")
    adapter = ADAPTERS[body.channel]
    try:
        if is_wa_template:
            resp = await adapter.send_template(
                contact["phone"], body.template_name.strip(),
                language_code=(body.template_language or "en_US").strip(),
                components=prepared_template_components or None,
                company_id=user.get("company_id"),
                phone_number_id=body.phone_number_id,
            )
        else:
            resp = await adapter.send(contact["phone"], body.body, body.media_url,
                                       company_id=user.get("company_id"),
                                       phone_number_id=body.phone_number_id)
    except HTTPException as he:
        # Refund on validation failure (mock/inactive number, etc.) before re-raising as-is
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": price_paise, "meta": {"reason": "send_failed_refund", "message_id": mid},
                "created_at": iso(now_utc()),
            })
        await emit_event(mid, "failed", reason=str(he.detail))
        raise he
    except Exception as e:
        # Refund the wallet — send failed at provider level
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": price_paise, "meta": {"reason": "send_failed_refund", "message_id": mid},
                "created_at": iso(now_utc()),
            })
        await emit_event(mid, "failed", reason=str(e))
        # Return 400 (not 502) so Cloudflare doesn't swallow the JSON body with its own 5xx page.
        raise HTTPException(400, f"Send failed: {e}")
    await db.messages.update_one({"id": mid}, {"$set": {
        "provider_message_id": resp["provider_message_id"],
        "phone_number_id": resp.get("phone_number_id_used") or body.phone_number_id,
    }})
    await db.conversations.update_one(
        {"contact_id": body.contact_id, "channel": body.channel},
        {"$set": {"last_message_at": iso(now_utc()), "last_message": body.body, "company_id": user.get("company_id")}}, upsert=True,
    )
    if resp.get("mode") == "live":
        await emit_event(mid, "sent", source=getattr(adapter, "provider_key", "live"))
        await db.usage_records.insert_one({
            "id": new_id(), "channel": body.channel, "message_id": mid, "units": 1,
            "amount": _usage_amount(body.channel, price_paise, user.get("company_id")), "currency": "INR", "company_id": user.get("company_id"), "created_at": iso(now_utc()),
        })
    else:
        background.add_task(deliver_message, mid, body.channel)
    return {"message_id": mid, "status": "sent" if resp.get("mode") == "live" else "queued", "mode": resp.get("mode")}

@api.get("/messages")
async def list_messages(channel: Optional[Channel] = None, contact_id: Optional[str] = None, status: Optional[str] = None, limit: int = 200, user: dict = Depends(current_user)):
    flt: Dict[str, Any] = cflt(user)
    if channel: flt["channel"] = channel
    if contact_id: flt["contact_id"] = contact_id
    if status: flt["status"] = status
    msgs = await db.messages.find(flt, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
    return msgs

@api.get("/messages/{message_id}/events")
async def message_events(message_id: str, user: dict = Depends(current_user)):
    msg = await db.messages.find_one(cflt(user, {"id": message_id}), {"_id": 0, "id": 1})
    if not msg:
        raise HTTPException(404, "Message not found")
    return await db.message_events.find({"message_id": message_id}, {"_id": 0}).sort("created_at", 1).to_list(200)

# ───────────────────────── Conversations ─────────────────────────
@api.get("/conversations")
async def list_conversations(
    q: Optional[str] = None,
    channel: Optional[str] = None,
    unread_only: bool = False,
    limit: int = 200,
    user: dict = Depends(current_user),
):
    """WhatsApp-Web style conversation list — includes unread counts, last message preview,
    and last-message direction/status for a rich left-panel UI."""
    limit = max(1, min(500, int(limit)))
    query: Dict[str, Any] = {}
    if channel: query["channel"] = channel
    convs = await db.conversations.find(cflt(user, query), {"_id": 0}).sort("last_message_at", -1).to_list(limit * 2)

    if q:
        q_low = q.lower()
        contact_ids = set(c["contact_id"] for c in convs)
        matched = await db.contacts.find(
            cflt(user, {"id": {"$in": list(contact_ids)},
                        "$or": [{"name": {"$regex": q, "$options": "i"}},
                                {"phone": {"$regex": q, "$options": "i"}}]}),
            {"_id": 0, "id": 1}).to_list(1000)
        allowed = {c["id"] for c in matched}
        convs = [c for c in convs
                 if c["contact_id"] in allowed
                 or q_low in ((c.get("last_message") or "").lower())]

    out: List[Dict[str, Any]] = []
    for c in convs:
        contact = await db.contacts.find_one({"id": c["contact_id"]},
                                             {"_id": 0, "name": 1, "phone": 1, "tags": 1}) or {}
        c["contact_name"] = contact.get("name")
        c["contact_phone"] = contact.get("phone")
        c["tags"] = contact.get("tags") or []
        # Unread inbound count = inbound messages after last read timestamp
        last_read = c.get("last_read_at")
        unread_q = cflt(user, {"contact_id": c["contact_id"], "channel": c["channel"], "direction": "inbound"})
        if last_read:
            unread_q["created_at"] = {"$gt": last_read}
        c["unread_count"] = await db.messages.count_documents(unread_q)
        # Last message direction/status
        last_msg = await db.messages.find_one(
            cflt(user, {"contact_id": c["contact_id"], "channel": c["channel"]}),
            {"_id": 0, "direction": 1, "status": 1, "body": 1, "media": 1, "created_at": 1},
            sort=[("created_at", -1)])
        if last_msg:
            c["last_direction"] = last_msg.get("direction")
            c["last_status"] = last_msg.get("status")
            if last_msg.get("media"):
                c["last_media_type"] = (last_msg["media"] or {}).get("type")
        if unread_only and c["unread_count"] == 0:
            continue
        out.append(c)
        if len(out) >= limit:
            break
    return out


@api.post("/conversations/{contact_id}/read")
async def mark_conversation_read(contact_id: str, channel: str = "whatsapp",
                                 user: dict = Depends(current_user)):
    """Mark all inbound messages up to now as read (clears the unread badge)."""
    now = iso(now_utc())
    res = await db.conversations.update_one(
        cflt(user, {"contact_id": contact_id, "channel": channel}),
        {"$set": {"last_read_at": now, "last_read_by": user["email"]}}, upsert=False,
    )
    return {"ok": True, "matched": res.matched_count, "last_read_at": now}


class ConversationAssignIn(BaseModel):
    agent_email: Optional[str] = None  # None = unassign


@api.post("/conversations/{contact_id}/assign")
async def assign_conversation(contact_id: str, body: ConversationAssignIn,
                              channel: str = "whatsapp",
                              user: dict = Depends(require_roles("super_admin","admin","manager"))):
    """Assign a conversation to an agent (or unassign by passing null)."""
    if body.agent_email:
        agent = await db.users.find_one(cflt(user, {"email": body.agent_email}), {"_id": 0, "email": 1, "role": 1})
        if not agent:
            raise HTTPException(404, "Agent not found in this tenant")
    upd: Dict[str, Any] = {"assigned_to": body.agent_email or None,
                            "assigned_at": iso(now_utc()) if body.agent_email else None,
                            "assigned_by": user["email"] if body.agent_email else None}
    res = await db.conversations.update_one(
        cflt(user, {"contact_id": contact_id, "channel": channel}), {"$set": upd}, upsert=False)
    await audit("conversation_assigned", "conversation", contact_id, user,
                {"agent": body.agent_email, "channel": channel})
    return {"ok": True, "matched": res.matched_count, "assigned_to": body.agent_email}


class InternalNoteIn(BaseModel):
    contact_id: str
    body: str
    channel: str = "whatsapp"


@api.post("/conversations/notes")
async def add_internal_note(body: InternalNoteIn, user: dict = Depends(current_user)):
    """Add a private internal note (not sent to WhatsApp). Visible to team only."""
    if not body.body.strip():
        raise HTTPException(400, "Empty note")
    note = {
        "id": new_id(), "channel": body.channel, "contact_id": body.contact_id,
        "direction": "internal", "body": body.body.strip(), "status": "note",
        "provider_message_id": None, "campaign_id": None,
        "company_id": user.get("company_id"),
        "author": user["email"], "author_role": user.get("role"),
        "is_internal": True,
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    }
    await db.messages.insert_one(note)
    # Bump conversation with a preview marker
    await db.conversations.update_one(
        cflt(user, {"contact_id": body.contact_id, "channel": body.channel}),
        {"$set": {"last_message_at": iso(now_utc()),
                  "last_message": f"📝 {user['email'].split('@')[0]}: {body.body[:60]}",
                  "company_id": user.get("company_id")}}, upsert=True,
    )
    await audit("internal_note_added", "conversation", body.contact_id, user,
                {"length": len(body.body)})
    return {"id": note["id"], "created_at": note["created_at"]}


@api.get("/contacts/{contact_id}/timeline")
async def contact_timeline(contact_id: str, before: Optional[str] = None, limit: int = 100,
                            user: dict = Depends(current_user)):
    """Paginated conversation timeline. `before` = ISO timestamp cursor (fetch older messages).
    Soft-deleted messages are hidden from the UI."""
    limit = max(1, min(200, int(limit)))
    q = cflt(user, {"contact_id": contact_id, "deleted": {"$ne": True}})
    if before:
        q["created_at"] = {"$lt": before}
    msgs = await db.messages.find(q, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
    calls = [] if before else await db.call_logs.find(cflt(user, {"contact_id": contact_id}), {"_id": 0}).sort("created_at", -1).limit(200).to_list(200)
    has_more = len(msgs) == limit
    next_cursor = msgs[-1]["created_at"] if msgs and has_more else None
    return {"messages": list(reversed(msgs)), "calls": calls,
            "has_more": has_more, "next_cursor": next_cursor}

# ───────────────────────── Voice Calls ─────────────────────────
@api.post("/calls")
async def initiate_call(body: CallIn, background: BackgroundTasks, user: dict = Depends(current_user)):
    contact = await db.contacts.find_one(cflt(user, {"id": body.contact_id}), {"_id": 0})
    if not contact:
        raise HTTPException(404, "Contact not found")
    cid = new_id()
    call = {
        "id": cid, "contact_id": body.contact_id, "direction": "outbound", "status": "initiated",
        "duration_sec": 0, "recording_url": None,
        "provider_call_id": f"mock_{secrets.token_hex(6)}",
        "notes": body.notes or "",
        "company_id": user.get("company_id"),
        "started_at": iso(now_utc()), "ended_at": None,
        "created_at": iso(now_utc()),
    }
    await db.call_logs.insert_one(call)
    background.add_task(ADAPTERS["voice"].simulate_lifecycle, cid)
    # usage
    await db.usage_records.insert_one({
        "id": new_id(), "channel": "voice", "message_id": cid, "units": 1, "amount": PRICING["voice"],
        "currency": "INR", "company_id": user.get("company_id"), "created_at": iso(now_utc())
    })
    return {"call_id": cid, "status": "initiated"}

@api.get("/calls")
async def list_calls(user: dict = Depends(current_user)):
    return await db.call_logs.find(cflt(user), {"_id": 0}).sort("created_at", -1).limit(500).to_list(500)

# ───────────────────────── Providers ─────────────────────────
@api.get("/providers")
async def list_providers(_: dict = Depends(platform_only("super_admin","admin"))):
    return await db.provider_accounts.find({}, {"_id": 0}).sort("created_at", -1).to_list(200)

@api.post("/providers")
async def create_provider(body: ProviderIn, _: dict = Depends(platform_only("super_admin","admin"))):
    doc = body.model_dump()
    doc["id"] = new_id()
    doc["created_at"] = iso(now_utc())
    await db.provider_accounts.insert_one(doc)
    return clean(doc)

@api.patch("/providers/{provider_id}")
async def update_provider(provider_id: str, body: ProviderIn, _: dict = Depends(platform_only("super_admin","admin"))):
    await db.provider_accounts.update_one({"id": provider_id}, {"$set": body.model_dump()})
    p = await db.provider_accounts.find_one({"id": provider_id}, {"_id": 0})
    return p

@api.delete("/providers/{provider_id}")
async def delete_provider(provider_id: str, _: dict = Depends(platform_only("super_admin"))):
    await db.provider_accounts.delete_one({"id": provider_id})
    return {"ok": True}

class ProviderCredentialsIn(BaseModel):
    credentials: Dict[str, Any]
    mock: Optional[bool] = None

# Sensitive credential field names that get masked when read back
SENSITIVE_KEYS = ("key", "secret", "token", "password", "sid", "auth")

def mask_credentials(cred: Dict[str, Any]) -> Dict[str, Any]:
    masked = {}
    for k, v in (cred or {}).items():
        if isinstance(v, str) and any(s in k.lower() for s in SENSITIVE_KEYS) and len(v) > 4:
            masked[k] = "•" * max(0, len(v) - 4) + v[-4:]
        else:
            masked[k] = v
    return masked

@api.get("/providers/{provider_id}/credentials")
async def get_provider_credentials(provider_id: str, _: dict = Depends(platform_only("super_admin","admin"))):
    p = await db.provider_accounts.find_one({"id": provider_id}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Not found")
    return {
        "id": p["id"], "name": p["name"], "provider_key": p["provider_key"], "channel": p["channel"],
        "mock": p.get("mock", True),
        "credentials": mask_credentials(p.get("credentials") or {}),
        "credentials_set": bool(p.get("credentials")),
    }

@api.put("/providers/{provider_id}/credentials")
async def set_provider_credentials(provider_id: str, body: ProviderCredentialsIn, user: dict = Depends(platform_only("super_admin"))):
    p = await db.provider_accounts.find_one({"id": provider_id}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Not found")
    existing = p.get("credentials") or {}
    merged = dict(existing)
    masked_view = mask_credentials(existing)
    for k, v in (body.credentials or {}).items():
        if isinstance(v, str) and v == masked_view.get(k):
            continue
        merged[k] = v
    upd = {"credentials": merged}
    if body.mock is not None:
        upd["mock"] = body.mock
    await db.provider_accounts.update_one({"id": provider_id}, {"$set": upd})
    await audit("provider_credentials_updated", "provider", provider_id, user,
                {"keys_set": sorted(list(merged.keys())), "mock": upd.get("mock")})
    return {"ok": True}

@api.post("/providers/{provider_id}/test")
async def test_provider(provider_id: str, _: dict = Depends(platform_only("super_admin","admin"))):
    p = await db.provider_accounts.find_one({"id": provider_id}, {"_id": 0})
    if not p:
        raise HTTPException(404, "Not found")
    if p["provider_key"] == "meta_whatsapp":
        creds_resolved = await meta_wa_credentials()
        if not creds_resolved:
            return {"ok": False, "mode": "mock",
                    "message": "No Meta credentials found. Add access_token + phone_number_id in the vault (turn Mock OFF) or set WHATSAPP_ACCESS_TOKEN / WHATSAPP_PHONE_NUMBER_ID in backend .env."}
        result = await meta_wa.health_check(creds_resolved)
        return {"ok": result["ok"], "mode": "live", "latency_ms": random.randint(80, 320), "message": result["message"]}
    # In mock mode we always succeed; in live mode we would attempt a real handshake.
    if p.get("mock", True):
        return {"ok": True, "mode": "mock", "latency_ms": random.randint(40, 180),
                "message": "Mock adapter handshake successful."}
    creds = p.get("credentials") or {}
    if not creds:
        return {"ok": False, "mode": "live", "message": "No credentials configured. Add API keys first."}
    # Real handshake stub — in production each adapter would implement a real ping/verify.
    return {"ok": True, "mode": "live", "latency_ms": random.randint(80, 320),
            "message": f"{p['provider_key']} credentials present. Replace adapter stub to verify against the live API."}

# ───────────────────────── Webhooks ─────────────────────────
@api.post("/webhooks/incoming/{channel}")
async def webhook_incoming(channel: Channel, body: Dict[str, Any]):
    """Idempotent inbound webhook. Real providers post here; signature placeholder."""
    evt = {
        "id": new_id(), "channel": channel,
        "event_type": body.get("event_type") or body.get("status") or "received",
        "payload": body,
        "signature_valid": True,  # placeholder for signature verification
        "processed": True,
        "created_at": iso(now_utc()),
    }
    await db.webhook_events.insert_one(evt)
    # If payload contains message_id, append event
    if body.get("message_id"):
        await emit_event(body["message_id"], body.get("event_type", "delivered"), **body)
    return {"ok": True, "id": evt["id"]}

@api.get("/webhooks/events")
async def list_webhook_events(limit: int = 100, _: dict = Depends(platform_only("super_admin","admin"))):
    return await db.webhook_events.find({}, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)

# ─────────── Airtel IQ webhook endpoints (DLR / inbound / voice status) ─────
from fastapi import Request as _FRequest
try:
    from adapters.airtel_iq import (
        verify_signature as _aiq_verify,
        AIRTEL_SMS_STATUS_MAP as _AIQ_SMS_MAP,
        AIRTEL_VOICE_STATUS_MAP as _AIQ_VOICE_MAP,
    )
except Exception:
    _aiq_verify = None
    _AIQ_SMS_MAP = {}
    _AIQ_VOICE_MAP = {}

def _aiq_signature_ok(req: _FRequest, raw: bytes) -> bool:
    """Verify Airtel-provided HMAC signature; in demo (mock) mode accept all."""
    if not AIRTEL_IQ_CFG or not AIRTEL_IQ_CFG.live or not AIRTEL_IQ_CFG.webhook_secret:
        return True
    sig = req.headers.get("X-Airtel-Signature") or req.headers.get("x-airtel-signature") or ""
    return bool(_aiq_verify and _aiq_verify(AIRTEL_IQ_CFG.webhook_secret, raw, sig))

@api.post("/webhooks/airtel/sms/dlr")
async def airtel_sms_dlr(request: _FRequest):
    """Airtel IQ SMS Delivery Report — updates message status."""
    raw = await request.body()
    sig_ok = _aiq_signature_ok(request, raw)
    payload = await request.json() if raw else {}
    ev = {
        "id": new_id(), "channel": "sms",
        "event_type": (payload.get("status") or "delivered").lower(),
        "payload": payload, "signature_valid": sig_ok, "processed": sig_ok,
        "created_at": iso(now_utc()),
    }
    await db.webhook_events.insert_one(ev)
    if not sig_ok:
        raise HTTPException(401, "Invalid signature")
    airtel_id = payload.get("messageId") or payload.get("message_id")
    status_raw = (payload.get("status") or "").upper()
    internal = _AIQ_SMS_MAP.get(status_raw, "sent")  # unknown → 'sent' (safe intermediate), not 'delivered'
    if airtel_id:
        msg = await db.messages.find_one({"provider_message_id": str(airtel_id)}, {"_id": 0})
        if msg:
            await emit_event(msg["id"], internal, source="airtel_iq", raw_status=status_raw,
                             description=payload.get("statusDescription"))
    return {"ok": True}

@api.post("/webhooks/airtel/whatsapp/inbound")
async def airtel_whatsapp_inbound(request: _FRequest):
    """Airtel IQ WhatsApp inbound message OR status update."""
    raw = await request.body()
    sig_ok = _aiq_signature_ok(request, raw)
    payload = await request.json() if raw else {}
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "whatsapp",
        "event_type": payload.get("event") or payload.get("type") or "received",
        "payload": payload, "signature_valid": sig_ok, "processed": sig_ok,
        "created_at": iso(now_utc()),
    })
    if not sig_ok:
        raise HTTPException(401, "Invalid signature")
    # Case 1: outbound status update
    airtel_id = payload.get("messageId") or payload.get("wa_message_id")
    status_raw = (payload.get("status") or "").upper()
    if airtel_id and status_raw:
        msg = await db.messages.find_one({"provider_message_id": str(airtel_id)}, {"_id": 0})
        if msg:
            await emit_event(msg["id"], _AIQ_SMS_MAP.get(status_raw, "sent"),
                             source="airtel_iq_whatsapp", raw_status=status_raw)
            return {"ok": True}
    # Case 2: inbound customer message
    frm = payload.get("from") or payload.get("mobileNumber")
    body_txt = (payload.get("text") or {}).get("body") if isinstance(payload.get("text"), dict) else payload.get("body")
    if frm and body_txt:
        contact = await db.contacts.find_one({"phone": frm}, {"_id": 0})
        cid = contact["id"] if contact else None
        if not cid:
            cid = new_id()
            await db.contacts.insert_one({
                "id": cid, "name": frm, "phone": frm, "email": None, "tags": ["wa-inbound"],
                "opted_out": False, "created_at": iso(now_utc()),
            })
        inbound = {
            "id": new_id(), "channel": "whatsapp", "contact_id": cid, "direction": "inbound",
            "body": body_txt, "status": "received",
            "provider_message_id": f"aq_in_{secrets.token_hex(6)}",
            "campaign_id": None,
            "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
        }
        await db.messages.insert_one(inbound)
        await db.conversations.update_one(
            {"contact_id": cid, "channel": "whatsapp"},
            {"$set": {"last_message_at": iso(now_utc()), "last_message": body_txt, "unread": True}},
            upsert=True,
        )
    return {"ok": True}

@api.post("/webhooks/airtel/voice/status")
async def airtel_voice_status(request: _FRequest):
    """Airtel IQ Voice call status update."""
    raw = await request.body()
    sig_ok = _aiq_signature_ok(request, raw)
    payload = await request.json() if raw else {}
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "voice",
        "event_type": (payload.get("status") or "completed").lower(),
        "payload": payload, "signature_valid": sig_ok, "processed": sig_ok,
        "created_at": iso(now_utc()),
    })
    if not sig_ok:
        raise HTTPException(401, "Invalid signature")
    airtel_call_id = payload.get("callId") or payload.get("call_id")
    status_raw = (payload.get("status") or "").upper()
    internal = _AIQ_VOICE_MAP.get(status_raw, "completed")
    if airtel_call_id:
        call = await db.call_logs.find_one({"provider_call_id": str(airtel_call_id)}, {"_id": 0})
        if call:
            upd: Dict[str, Any] = {"status": internal, "ended_at": iso(now_utc())}
            if payload.get("duration"):
                try: upd["duration_sec"] = int(payload["duration"])
                except Exception: pass
            if payload.get("recordingUrl"):
                upd["recording_url"] = payload["recordingUrl"]
            await db.call_logs.update_one({"id": call["id"]}, {"$set": upd})
    return {"ok": True}


# ─────────── Slack — Events API webhook (real integration) ───────────
@api.post("/webhook/slack")
async def slack_events(request: Request):
    """Slack Events API receiver.
    Handles URL verification challenge and inbound `message` events.
    Configure this URL in your Slack App → Event Subscriptions.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(400, "Invalid JSON payload")
    # 1) Verification handshake (one-time when you save the Event Subscriptions URL)
    if body.get("type") == "url_verification":
        return {"challenge": body.get("challenge", "")}
    # 2) Inbound events
    if body.get("type") == "event_callback":
        evt = body.get("event") or {}
        if evt.get("type") == "message" and not evt.get("bot_id"):
            # Persist as inbound message; correlate to a contact by slack user id if present
            slack_user = evt.get("user") or ""
            channel_id = evt.get("channel") or ""
            text = evt.get("text") or ""
            ts = evt.get("ts") or ""
            # Look up (or lazily create) a contact keyed by the Slack user id
            contact = await db.contacts.find_one({"phone": f"slack:{slack_user}"}, {"_id": 0}) if slack_user else None
            if not contact and slack_user:
                contact = {
                    "id": new_id(),
                    "name": f"Slack {slack_user}",
                    "phone": f"slack:{slack_user}",
                    "email": None,
                    "tags": ["slack"],
                    "list_ids": [],
                    "dnd": False,
                    "opted_out": False,
                    "notes": "",
                    "custom_fields": {"slack_channel_id": channel_id},
                    "created_at": iso(now_utc()),
                }
                await db.contacts.insert_one(contact)
            if contact:
                inbound = {
                    "id": new_id(), "channel": "slack", "contact_id": contact["id"],
                    "direction": "inbound", "body": text, "status": "received",
                    "provider_message_id": ts, "campaign_id": None,
                    "company_id": contact.get("company_id"),
                    "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
                }
                await db.messages.insert_one(inbound)
                await db.conversations.update_one(
                    {"contact_id": contact["id"], "channel": "slack"},
                    {"$set": {"last_message_at": iso(now_utc()), "last_message": text, "unread": True,
                              "company_id": contact.get("company_id")}},
                    upsert=True,
                )
                await ws_hub.broadcast(contact.get("company_id"), {
                    "type": "message_event", "message_id": inbound["id"],
                    "event_type": "received", "channel": "slack",
                    "contact_id": contact["id"], "created_at": inbound["created_at"],
                })
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "slack", "event_type": body.get("type", "unknown"),
        "payload": body, "signature_valid": True, "processed": True,
        "created_at": iso(now_utc()),
    })
    return {"ok": True}



# ─────────── Meta WhatsApp Cloud API — webhooks + direct send ───────────
from fastapi.responses import PlainTextResponse

@api.get("/webhook/whatsapp")
async def meta_whatsapp_verify(request: _FRequest):
    """Meta webhook verification handshake (hub.challenge)."""
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    expected = (os.environ.get("WHATSAPP_VERIFY_TOKEN") or "").strip()
    if mode == "subscribe" and expected and token == expected and challenge:
        return PlainTextResponse(content=challenge, status_code=200)
    raise HTTPException(403, "Webhook verification failed")

async def _meta_handle_status(st: Dict[str, Any]):
    pid = st.get("id")
    if not pid:
        return
    raw_status = (st.get("status") or "").lower()
    internal = meta_wa.META_STATUS_MAP.get(raw_status, "sent")
    msg = await db.messages.find_one({"provider_message_id": str(pid)}, {"_id": 0})
    if msg:
        extra: Dict[str, Any] = {"source": "meta_whatsapp", "raw_status": raw_status}
        if st.get("errors"):
            extra["errors"] = st["errors"]
        await emit_event(msg["id"], internal, **extra)
    # Also propagate to otp_requests table (Phase 2)
    try:
        if otp_v1_handle_status:
            await otp_v1_handle_status(pid, raw_status, st.get("errors"))
    except NameError:
        pass
    except Exception as e:
        log.warning(f"otp_v1_handle_status failed: {e}")

async def _meta_handle_inbound(m: Dict[str, Any], contacts_info: List[dict], company_id: Optional[str] = None,
                                phone_number_id: Optional[str] = None):
    pid = m.get("id")
    if pid and await db.messages.find_one({"provider_message_id": str(pid)}):
        return  # already processed (Meta retries webhooks)
    frm = m.get("from") or ""
    phone = frm if frm.startswith("+") else f"+{frm}"
    msg_type = m.get("type")
    media_meta: Optional[Dict[str, Any]] = None
    if msg_type == "text":
        body_txt = (m.get("text") or {}).get("body") or ""
    elif msg_type == "button":
        body_txt = (m.get("button") or {}).get("text") or ""
    elif msg_type == "interactive":
        inter = m.get("interactive") or {}
        body_txt = ((inter.get("button_reply") or inter.get("list_reply") or {}).get("title")) or "[interactive reply]"
    elif msg_type in ("image", "video", "audio", "document", "sticker", "voice"):
        media_obj = m.get(msg_type) or {}
        caption = media_obj.get("caption") or ""
        filename = media_obj.get("filename") or ""
        body_txt = caption or filename or f"[{msg_type}]"
        media_meta = {
            "type": msg_type, "meta_media_id": media_obj.get("id"),
            "mime_type": media_obj.get("mime_type"),
            "sha256": media_obj.get("sha256"), "filename": filename,
            "caption": caption, "download_status": "pending",
        }
    elif msg_type == "location":
        loc = m.get("location") or {}
        body_txt = f"[location] {loc.get('latitude')}, {loc.get('longitude')}" + (
            f" — {loc.get('name')}" if loc.get('name') else "")
        media_meta = {"type": "location", "latitude": loc.get("latitude"),
                      "longitude": loc.get("longitude"),
                      "name": loc.get("name") or "", "address": loc.get("address") or ""}
    elif msg_type == "reaction":
        # Meta reactions arrive as their own inbound message referring to another message id
        r = m.get("reaction") or {}
        target_wamid = r.get("message_id")
        emoji = r.get("emoji") or ""  # empty string = reaction removed
        if target_wamid:
            target = await db.messages.find_one({"provider_message_id": target_wamid}, {"_id": 0, "id": 1})
            if target:
                if emoji:
                    await db.messages.update_one(
                        {"id": target["id"]},
                        {"$addToSet": {"reactions": {"emoji": emoji, "from": frm, "at": iso(now_utc())}}})
                else:
                    await db.messages.update_one(
                        {"id": target["id"]},
                        {"$pull": {"reactions": {"from": frm}}})
        return  # reactions don't create a new message row
    else:
        body_txt = f"[{msg_type} message]"
    profile_name = ""
    for c in contacts_info:
        if c.get("wa_id") == frm:
            profile_name = (c.get("profile") or {}).get("name") or ""
    # If tenant webhook supplied company_id, prefer contacts inside that company.
    contact_query: Dict[str, Any] = {"phone": {"$in": [phone, frm]}}
    if company_id:
        contact_query["company_id"] = company_id
    candidates = await db.contacts.find(contact_query, {"_id": 0}).to_list(20)
    contact = None
    if len(candidates) == 1:
        contact = candidates[0]
    elif candidates:
        conv = await db.conversations.find(
            {"contact_id": {"$in": [c["id"] for c in candidates]}, "channel": "whatsapp"},
            {"_id": 0, "contact_id": 1},
        ).sort("last_message_at", -1).to_list(1)
        match_id = conv[0]["contact_id"] if conv else candidates[0]["id"]
        contact = next((c for c in candidates if c["id"] == match_id), candidates[0])
    if contact:
        cid = contact["id"]
        resolved_company_id = contact.get("company_id") or company_id
    else:
        cid = new_id()
        resolved_company_id = company_id
        await db.contacts.insert_one({
            "id": cid, "name": profile_name or phone, "phone": phone, "email": None,
            "tags": ["wa-inbound"], "list_ids": [], "dnd": False, "opted_out": False,
            "notes": "", "custom_fields": {}, "company_id": resolved_company_id, "created_at": iso(now_utc()),
        })
    inbound = {
        "id": new_id(), "channel": "whatsapp", "contact_id": cid, "direction": "inbound",
        "body": body_txt, "status": "received",
        "provider_message_id": str(pid) if pid else f"meta_in_{secrets.token_hex(6)}",
        "campaign_id": None, "company_id": resolved_company_id,
        "phone_number_id": phone_number_id,  # which of the tenant's numbers received this
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    }
    if media_meta:
        inbound["media"] = media_meta
    await db.messages.insert_one(inbound)
    # Fire-and-forget: fetch actual media bytes into GridFS
    if media_meta and media_meta.get("type") != "location" and media_meta.get("meta_media_id"):
        asyncio.create_task(_download_inbound_media(inbound["id"], resolved_company_id,
                                                    media_meta["meta_media_id"]))
    await db.message_events.insert_one({
        "id": new_id(), "message_id": inbound["id"], "type": "received",
        "payload": {"body": body_txt, "source": "meta_whatsapp"}, "created_at": iso(now_utc()),
    })
    await db.conversations.update_one(
        {"contact_id": cid, "channel": "whatsapp"},
        {"$set": {"last_message_at": iso(now_utc()), "last_message": body_txt, "unread": True, "company_id": resolved_company_id}},
        upsert=True,
    )
    # Realtime push to tenant subscribers
    await ws_hub.broadcast(resolved_company_id, {
        "type": "inbound_message", "channel": "whatsapp", "contact_id": cid,
        "message_id": inbound["id"], "body": body_txt, "created_at": inbound["created_at"],
    })
    if body_txt.strip().upper() == "STOP":
        await db.contacts.update_one({"id": cid}, {"$set": {"opted_out": True}})

    # ─── Chatbot execution hook (runs AFTER inbound message is persisted) ───
    # We fetch the just-updated/created contact doc + pass the raw Meta message
    # so the chatbot module can extract button_reply/list_reply IDs.
    try:
        from chatbot import run_chatbot_for_inbound as _cb_run  # lazy import to avoid circular
        contact_doc = await db.contacts.find_one({"id": cid}, {"_id": 0})
        if contact_doc:
            asyncio.create_task(_cb_run(inbound, contact_doc, resolved_company_id,
                                         phone_number_id, m))
    except Exception as e:
        log.warning("chatbot dispatch failed: %s", e)

@api.post("/webhook/whatsapp")
async def meta_whatsapp_webhook(request: _FRequest):
    """Receives Meta Cloud API events: inbound messages + delivery statuses.
    Legacy platform-level webhook. Auto-resolves company_id from the receiving
    phone_number_id so inbound messages land in the correct tenant."""
    raw = await request.body()
    app_secret = (os.environ.get("WHATSAPP_APP_SECRET") or "").strip()
    sig_ok = meta_wa.verify_meta_signature(app_secret, raw, request.headers.get("X-Hub-Signature-256") or "")
    payload = await request.json() if raw else {}
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "whatsapp", "provider": "meta_whatsapp",
        "event_type": "meta_webhook", "payload": payload,
        "signature_valid": sig_ok, "processed": sig_ok, "created_at": iso(now_utc()),
    })
    if not sig_ok:
        log.warning("Meta WA webhook: invalid X-Hub-Signature-256, rejecting")
        raise HTTPException(401, "Invalid signature")
    if payload.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}
    n_status, n_inbound = 0, 0
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            if change.get("field") == "account_update":
                # Tech Provider onboarding: a client finished Meta's hosted signup link
                # (event PARTNER_APP_INSTALLED or PARTNER_ADDED). Handled in wa_onboarding.py, in the background.
                try:
                    await wa_onboarding_handle_account_update(
                        change.get("value") or {}, raw_body=raw,
                        signature=request.headers.get("X-Hub-Signature-256") or "")
                except Exception as e:
                    log.warning("account_update handling failed: %s", e)
                continue
            if change.get("field") != "messages":
                continue
            value = change.get("value", {}) or {}
            recv_phone_id = ((value.get("metadata") or {}).get("phone_number_id") or "").strip() or None
            # Resolve which tenant owns this receiving number (so inbound
            # messages/contacts get the right company_id and are visible in
            # the tenant's Inbox — not stuck in SA-only scope).
            resolved_company_id: Optional[str] = None
            if recv_phone_id:
                cfg = await db.company_whatsapp_configs.find_one(
                    {"phone_number_id": recv_phone_id, "is_active": {"$ne": False}},
                    {"_id": 0, "company_id": 1})
                if cfg:
                    resolved_company_id = cfg.get("company_id")
            for st in value.get("statuses", []) or []:
                await _meta_handle_status(st)
                n_status += 1
            for m in value.get("messages", []) or []:
                await _meta_handle_inbound(m, value.get("contacts", []) or [],
                                          company_id=resolved_company_id,
                                          phone_number_id=recv_phone_id)
                n_inbound += 1
    log.info("Meta WA webhook processed: %s status update(s), %s inbound message(s)", n_status, n_inbound)
    return {"status": "received"}

class WhatsAppSendIn(BaseModel):
    to: str
    message: str = ""
    media_url: Optional[str] = None
    template_name: Optional[str] = None
    template_language: Optional[str] = "en_US"
    template_components: Optional[List[Dict[str, Any]]] = None
    phone_number_id: Optional[str] = None  # Multi-number: pick which sender number to use

@api.post("/whatsapp/send-message")
async def whatsapp_send_message(body: WhatsAppSendIn, background: BackgroundTasks, user: dict = Depends(current_user)):
    return await _wa_send_text(body.to, body.message or "", user,
                               phone_number_id=body.phone_number_id,
                               template_name=body.template_name,
                               template_language=body.template_language,
                               template_components=body.template_components)


class WhatsAppForwardIn(BaseModel):
    message_id: str
    to_contact_ids: List[str]
    phone_number_id: Optional[str] = None


@api.post("/whatsapp/forward")
async def whatsapp_forward(body: WhatsAppForwardIn, user: dict = Depends(current_user)):
    """Forward an existing message (text or media) to N contacts. Each fan-out send
    is tenant-scoped and reuses the same WA send pipeline (including credit
    debit + provider dispatch + audit)."""
    if not body.to_contact_ids:
        raise HTTPException(400, "to_contact_ids is required")
    src = await db.messages.find_one(cflt(user, {"id": body.message_id}), {"_id": 0})
    if not src:
        raise HTTPException(404, "Source message not found")
    text = (src.get("body") or "").strip()
    src_media = src.get("media") or {}
    results = []
    for cid in body.to_contact_ids[:50]:  # cap for safety
        contact = await db.contacts.find_one(cflt(user, {"id": cid}), {"_id": 0, "phone": 1, "id": 1, "opted_out": 1})
        if not contact or not contact.get("phone"):
            results.append({"contact_id": cid, "ok": False, "error": "contact not found or has no phone"}); continue
        if contact.get("opted_out"):
            results.append({"contact_id": cid, "ok": False, "error": "opted_out"}); continue
        try:
            # Prefer forwarding media if source had it; else forward text
            if src_media.get("gridfs_id") and src_media.get("type") in ("image","video","document","audio","voice"):
                r = await _wa_forward_media(contact["phone"], src_media, text, user,
                                             phone_number_id=body.phone_number_id)
            else:
                if not text:
                    results.append({"contact_id": cid, "ok": False, "error": "empty message"}); continue
                r = await _wa_send_text(contact["phone"], text, user,
                                        phone_number_id=body.phone_number_id)
            results.append({"contact_id": cid, "ok": True, "message_id": r.get("id")})
        except HTTPException as e:
            results.append({"contact_id": cid, "ok": False, "error": e.detail})
        except Exception as e:
            log.exception("forward failed for contact %s: %s", cid, e)
            results.append({"contact_id": cid, "ok": False, "error": str(e)[:200]})
    await audit("messages_forwarded", "message", body.message_id, user,
                {"targets": len(body.to_contact_ids), "success": sum(1 for r in results if r["ok"])})
    return {"forwarded": sum(1 for r in results if r["ok"]),
            "total": len(results), "results": results}


class WhatsAppContactCardIn(BaseModel):
    to: str
    name: str
    phone: str
    email: Optional[str] = None
    phone_number_id: Optional[str] = None


@api.post("/whatsapp/send-contact-card")
async def whatsapp_send_contact_card(body: WhatsAppContactCardIn, user: dict = Depends(current_user)):
    """Send a WhatsApp contact card (vCard). Uses Meta's `contacts` message type."""
    phone = body.to.strip()
    if not phone.startswith("+"): phone = "+" + phone
    creds = await meta_wa_credentials(user.get("company_id"), body.phone_number_id)
    contact_phone = body.phone.strip()
    if not contact_phone.startswith("+"):
        contact_phone = "+" + contact_phone
    contact_obj = {
        "name": {"formatted_name": body.name, "first_name": body.name.split()[0] if body.name else "Contact"},
        "phones": [{"phone": contact_phone, "wa_id": contact_phone.lstrip("+")}],
    }
    if body.email:
        contact_obj["emails"] = [{"email": body.email, "type": "WORK"}]
    payload = {"messaging_product": "whatsapp", "to": phone.lstrip("+"),
               "type": "contacts", "contacts": [contact_obj]}
    # Wallet debit BEFORE the Meta call so parity with other send endpoints holds.
    price_paise, price_info = await _send_price(
        "whatsapp", user.get("company_id"), phone_number_id=body.phone_number_id)
    if user.get("company_id") and price_paise > 0:
        ok = await _debit_wallet(user["company_id"], price_paise,
                                 {"channel": "whatsapp", "kind": "contact_card", "to": phone, **price_info})
        if not ok:
            raise HTTPException(402, "Insufficient wallet balance. Please recharge your wallet to send messages.")
    try:
        resp = await meta_wa.graph_post_message(creds, payload)
    except HTTPException as he:
        # Refund on validation failure
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
        raise he
    except Exception as e:
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
        raise HTTPException(400, f"WhatsApp send failed: {e}")
    # Persist as outbound with a compact preview body
    cid = None
    contact = await db.contacts.find_one(cflt(user, {"phone": phone}), {"_id": 0, "id": 1})
    if contact: cid = contact["id"]
    else:
        cid = new_id()
        await db.contacts.insert_one({"id": cid, "name": phone, "phone": phone, "email": None,
            "tags": ["wa-direct"], "list_ids": [], "dnd": False, "opted_out": False,
            "notes": "", "custom_fields": {}, "company_id": user.get("company_id"),
            "created_at": iso(now_utc())})
    mid = new_id()
    await db.messages.insert_one({
        "id": mid, "channel": "whatsapp", "contact_id": cid, "direction": "outbound",
        "body": f"[Contact Card] {body.name} · {contact_phone}",
        "status": "sent", "provider_message_id": resp.get("provider_message_id"),
        "company_id": user.get("company_id"),
        "phone_number_id": creds.get("phone_number_id"),
        "meta": {"contact_card": contact_obj},
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    })
    await audit("wa_contact_card_sent", "message", mid, user, {"to": phone})
    return {"ok": True, "message_id": mid, "provider_message_id": resp.get("provider_message_id")}


async def _wa_send_text(to: str, message: str, user: dict, *,
                        phone_number_id: Optional[str] = None,
                        template_name: Optional[str] = None,
                        template_language: Optional[str] = "en_US",
                        template_components: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """Shared WA text/template send. Extracted from /whatsapp/send-message so
    /whatsapp/forward can reuse the exact same debit + dispatch + audit path."""
    phone = to.strip()
    if not phone.startswith("+"):
        phone = f"+{phone}"
    contact = await db.contacts.find_one(cflt(user, {"phone": {"$in": [phone, phone.lstrip('+')]}}), {"_id": 0})
    if contact and contact.get("opted_out"):
        raise HTTPException(400, "Contact has opted out")
    if contact:
        cid = contact["id"]
    else:
        cid = new_id()
        await db.contacts.insert_one({
            "id": cid, "name": phone, "phone": phone, "email": None, "tags": ["wa-direct"],
            "list_ids": [], "dnd": False, "opted_out": False, "notes": "", "custom_fields": {},
            "company_id": user.get("company_id"), "created_at": iso(now_utc()),
        })
    is_template = (template_name or "").strip() != ""
    mid = new_id()
    msg_doc: Dict[str, Any] = {
        "id": mid, "channel": "whatsapp", "contact_id": cid, "direction": "outbound",
        "body": message, "status": "queued",
        "provider_message_id": None, "campaign_id": None, "company_id": user.get("company_id"),
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    }
    if is_template:
        msg_doc["meta"] = {
            "template_name": template_name.strip(),
            "template_language": (template_language or "en_US").strip(),
            "template_components": template_components or [],
        }
    await db.messages.insert_one(msg_doc)
    # Wallet check + debit
    price_paise, price_info = await _send_price(
        "whatsapp", user.get("company_id"),
        template_name=template_name if is_template else None,
        template_language=template_language, phone_number_id=phone_number_id)
    if user.get("company_id") and price_paise > 0:
        ok = await _debit_wallet(user["company_id"], price_paise,
                                 {"message_id": mid, "channel": "whatsapp", "to": phone, **price_info})
        if not ok:
            await db.messages.update_one({"id": mid}, {"$set": {"status": "failed"}})
            await emit_event(mid, "failed", reason="Insufficient wallet balance", source="wallet")
            raise HTTPException(402, "Insufficient wallet balance. Please recharge your wallet to send messages.")
    try:
        if is_template:
            resp = await ADAPTERS["whatsapp"].send_template(
                phone, template_name.strip(),
                language_code=(template_language or "en_US").strip(),
                components=template_components or None,
                company_id=user.get("company_id"),
                phone_number_id=phone_number_id,
            )
        else:
            resp = await ADAPTERS["whatsapp"].send(phone, message, None,
                                                    company_id=user.get("company_id"),
                                                    phone_number_id=phone_number_id)
    except HTTPException as he:
        # Refund on validation failure (mock/inactive number, etc.) before re-raising as-is
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": price_paise, "meta": {"reason": "send_failed_refund", "message_id": mid},
                "created_at": iso(now_utc()),
            })
        await emit_event(mid, "failed", reason=str(he.detail), source="meta_whatsapp")
        raise he
    except Exception as e:
        # Refund the wallet on provider failure
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": price_paise, "meta": {"reason": "send_failed_refund", "message_id": mid},
                "created_at": iso(now_utc()),
            })
        await emit_event(mid, "failed", reason=str(e), source="meta_whatsapp")
        # Return 400 (not 502) so Cloudflare passes the JSON error body through to the UI.
        raise HTTPException(400, f"WhatsApp send failed: {e}")
    await db.messages.update_one({"id": mid}, {"$set": {
        "provider_message_id": resp["provider_message_id"],
        "phone_number_id": resp.get("phone_number_id_used") or phone_number_id,
    }})
    await db.conversations.update_one(
        {"contact_id": cid, "channel": "whatsapp"},
        {"$set": {"last_message_at": iso(now_utc()), "last_message": message, "company_id": user.get("company_id")}}, upsert=True,
    )
    if resp.get("mode") == "live":
        await emit_event(mid, "sent", source="meta_whatsapp")
        await db.usage_records.insert_one({
            "id": new_id(), "channel": "whatsapp", "message_id": mid, "units": 1,
            "amount": _usage_amount("whatsapp", price_paise, user.get("company_id")), "currency": "INR", "company_id": user.get("company_id"), "created_at": iso(now_utc()),
        })
    else:
        # background delivery lifecycle simulation for mock/queued path
        asyncio.create_task(deliver_message(mid, "whatsapp"))
    return {"id": mid, "message_id": mid, "provider_message_id": resp["provider_message_id"],
            "mode": resp.get("mode"), "status": "sent" if resp.get("mode") == "live" else "queued"}


async def _wa_forward_media(to: str, src_media: dict, caption: str, user: dict, *,
                            phone_number_id: Optional[str] = None) -> Dict[str, Any]:
    """Forward a previously-received/sent WA media message. Reads bytes from
    GridFS and re-uploads to Meta from the tenant's own number so the outbound
    is a fresh, valid Meta media send (media_ids can't be shared between
    numbers)."""
    from bson import ObjectId
    gid = src_media.get("gridfs_id")
    if not gid or media_fs is None:
        raise HTTPException(400, "Source media not available for forward")
    try:
        stream = await media_fs.open_download_stream(ObjectId(gid))
        media_bytes = await stream.read()
    except Exception:
        raise HTTPException(404, "Source media file not found in storage")
    mime = src_media.get("mime_type") or "application/octet-stream"
    filename = src_media.get("filename") or f"forwarded_{gid[-8:]}"
    mtype = src_media.get("type") or "document"
    phone = to.strip()
    if not phone.startswith("+"): phone = "+" + phone
    creds = await meta_wa_credentials(user.get("company_id"), phone_number_id)
    up = await meta_wa.upload_media(creds, media_bytes, filename, mime)
    if not up.get("ok"):
        raise HTTPException(400, up.get("error") or "media upload failed")
    resp = await meta_wa.send_media_message(
        creds, phone, mtype, media_id=up["media_id"],
        caption=(caption or None) if mtype in ("image", "video", "document") else None,
        filename=filename if mtype == "document" else None,
    )
    # Persist as new outbound msg
    contact = await db.contacts.find_one(cflt(user, {"phone": phone}), {"_id": 0, "id": 1})
    cid = contact["id"] if contact else new_id()
    if not contact:
        await db.contacts.insert_one({"id": cid, "name": phone, "phone": phone, "email": None,
            "tags": ["wa-direct"], "list_ids": [], "dnd": False, "opted_out": False,
            "notes": "", "custom_fields": {}, "company_id": user.get("company_id"),
            "created_at": iso(now_utc())})
    mid = new_id()
    await db.messages.insert_one({
        "id": mid, "channel": "whatsapp", "contact_id": cid, "direction": "outbound",
        "body": caption or "", "status": "sent",
        "provider_message_id": resp.get("provider_message_id"),
        "company_id": user.get("company_id"),
        "phone_number_id": creds.get("phone_number_id"),
        "media": {**src_media, "forwarded_from": src_media.get("gridfs_id")},
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    })
    return {"id": mid, "provider_message_id": resp.get("provider_message_id")}

@api.get("/whatsapp/setup")
async def whatsapp_setup(_: dict = Depends(platform_only("super_admin", "admin"))):
    """Setup info for configuring the Callback URL + Verify Token in the Meta dashboard."""
    creds = await meta_wa_credentials()
    return {
        "webhook_path": "/api/webhook/whatsapp",
        "verify_token": (os.environ.get("WHATSAPP_VERIFY_TOKEN") or "").strip(),
        "graph_version": os.environ.get("GRAPH_API_VERSION") or "v22.0",
        "env_configured": bool(meta_wa.env_config()),
        "live": bool(creds),
        "phone_number_id": (creds or {}).get("phone_number_id", ""),
        "signature_check_enabled": bool((os.environ.get("WHATSAPP_APP_SECRET") or "").strip()),
    }


# ─────────── Per-tenant WhatsApp configuration (Company Admin) ───────────
def _mask_wa(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Return a safe view of a company WA config (masks token / app_secret)."""
    out: Dict[str, Any] = {
        "id": cfg.get("id"),
        "company_id": cfg.get("company_id"),
        "phone_number_id": cfg.get("phone_number_id") or "",
        "waba_id": cfg.get("waba_id") or "",
        "graph_version": cfg.get("graph_version") or "v22.0",
        "verify_token": cfg.get("verify_token") or "",
        "is_active": cfg.get("is_active", True),
        "mock": cfg.get("mock", True),
        "is_primary": cfg.get("is_primary", False),
        "display_phone_number": cfg.get("display_phone_number") or "",
        "verified_name": cfg.get("verified_name") or "",
        "quality_rating": cfg.get("quality_rating") or "",
        "messaging_limit": cfg.get("messaging_limit") or "",
        "last_synced_at": cfg.get("last_synced_at"),
        "onboarded_via": cfg.get("onboarded_via") or "manual",
        "access_token_set": bool(cfg.get("access_token")),
        "app_secret_set": bool(cfg.get("app_secret")),
        "updated_at": cfg.get("updated_at"),
        "updated_by": cfg.get("updated_by"),
    }
    tok = crypto.decrypt(cfg.get("access_token") or "") or ""
    out["access_token_preview"] = ("•" * max(0, len(tok) - 4) + tok[-4:]) if tok else ""
    sec = crypto.decrypt(cfg.get("app_secret") or "") or ""
    out["app_secret_preview"] = ("•" * max(0, len(sec) - 4) + sec[-4:]) if sec else ""
    return out


class WhatsAppConfigIn(BaseModel):
    access_token: Optional[str] = None
    phone_number_id: Optional[str] = None
    waba_id: Optional[str] = None
    app_secret: Optional[str] = None
    graph_version: Optional[str] = None
    is_active: Optional[bool] = None
    mock: Optional[bool] = None


@api.get("/whatsapp/config")
async def get_wa_config(user: dict = Depends(current_user)):
    """Company Admin/Agent: view own tenant WhatsApp config (masked).
    Super Admin (no company_id): returns platform env/vault info + a summary of tenants."""
    if user.get("company_id"):
        # Legacy single-config endpoint returns the tenant's primary number
        cfg = await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"], "is_primary": True}, {"_id": 0}
        ) or await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"]}, {"_id": 0}
        )
        if not cfg:
            return {
                "configured": False, "company_id": user["company_id"],
                "webhook_path": None, "verify_token": None,
                "hint": "Call PUT /api/whatsapp/config to set your Meta Cloud API credentials.",
            }
        base_url = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
        webhook_path = f"/api/webhook/whatsapp/{user['company_id']}"
        return {
            "configured": True,
            **_mask_wa(cfg),
            "webhook_path": webhook_path,
            "webhook_url": (base_url + webhook_path) if base_url else webhook_path,
            "graph_api_version_env": os.environ.get("GRAPH_API_VERSION") or "v22.0",
        }
    # Super Admin
    tenants = await db.company_whatsapp_configs.find({}, {"_id": 0}).to_list(500)
    return {
        "configured": bool(meta_wa.env_config()),
        "platform_env_configured": bool(meta_wa.env_config()),
        "verify_token": (os.environ.get("WHATSAPP_VERIFY_TOKEN") or "").strip(),
        "webhook_path": "/api/webhook/whatsapp",
        "tenant_count": len(tenants),
        "tenants": [_mask_wa(t) for t in tenants],
    }


@api.put("/whatsapp/config")
async def put_wa_config(body: WhatsAppConfigIn, user: dict = Depends(require_roles("super_admin","admin"))):
    """Company Admin only: create/update the tenant's WhatsApp credentials.
    A per-tenant `verify_token` is auto-generated on first create."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin does not have a per-tenant WhatsApp config. Use the global Provider Vault instead.")
    # Target the tenant's primary number (or auto-create the first row)
    existing = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "is_primary": True}, {"_id": 0}
    ) or await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"]}, {"_id": 0}
    )
    now = iso(now_utc())
    upd: Dict[str, Any] = {"updated_at": now, "updated_by": user.get("email")}
    for k in ("access_token", "phone_number_id", "waba_id", "app_secret", "graph_version"):
        v = getattr(body, k, None)
        if v is None:
            continue
        if isinstance(v, str):
            v = v.strip()
            # Empty string = "leave unchanged" for secrets/identifiers
            if not v:
                continue
        upd[k] = v
    if body.is_active is not None: upd["is_active"] = bool(body.is_active)
    if body.mock is not None: upd["mock"] = bool(body.mock)
    # Encrypt sensitive fields at rest
    crypto.encrypt_dict(upd, WA_CFG_ENCRYPTED_FIELDS)
    if not existing:
        upd.update({
            "id": new_id(), "company_id": user["company_id"],
            "verify_token": f"tzs_{secrets.token_urlsafe(24)}",
            "is_active": upd.get("is_active", True),
            "mock": upd.get("mock", False),
            "is_primary": True,
            "onboarded_via": "manual",
            "created_at": now, "created_by": user.get("email"),
        })
        await db.company_whatsapp_configs.insert_one(upd)
        await audit("wa_config_created", "wa_config", user["company_id"], user,
                    {"phone_number_id": upd.get("phone_number_id", ""), "mock": upd.get("mock")})
    else:
        # Update using the existing row's phone_number_id (or id) to avoid ambiguity
        target_filter = {"company_id": user["company_id"]}
        if existing.get("phone_number_id"):
            target_filter["phone_number_id"] = existing["phone_number_id"]
        elif existing.get("id"):
            target_filter = {"id": existing["id"]}
        await db.company_whatsapp_configs.update_one(target_filter, {"$set": upd})
        await audit("wa_config_updated", "wa_config", user["company_id"], user,
                    {"fields": sorted([k for k in upd.keys() if k not in ("updated_at","updated_by")])})
    cfg = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "is_primary": True}, {"_id": 0}
    ) or await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"]}, {"_id": 0}
    )
    base_url = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
    webhook_path = f"/api/webhook/whatsapp/{user['company_id']}"
    return {
        "ok": True, "configured": True,
        **_mask_wa(cfg),
        "webhook_path": webhook_path,
        "webhook_url": (base_url + webhook_path) if base_url else webhook_path,
    }


@api.delete("/whatsapp/config")
async def delete_wa_config(user: dict = Depends(require_roles("super_admin","admin"))):
    """Legacy: delete the tenant's primary WhatsApp number. Use DELETE /whatsapp/phone-numbers/{id} for specific numbers."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin does not have a per-tenant WhatsApp config.")
    n_total = await db.company_whatsapp_configs.count_documents({"company_id": user["company_id"]})
    if n_total > 1:
        raise HTTPException(400, "Tenant has multiple WhatsApp numbers. Use DELETE /api/whatsapp/phone-numbers/{phone_number_id} to remove a specific one.")
    res = await db.company_whatsapp_configs.delete_one({"company_id": user["company_id"]})
    await audit("wa_config_deleted", "wa_config", user["company_id"], user)
    return {"ok": True, "deleted": res.deleted_count}


@api.post("/whatsapp/config/test")
async def test_wa_config(user: dict = Depends(require_roles("super_admin","admin"))):
    """Live Meta Graph handshake using the tenant's own credentials."""
    if not user.get("company_id"):
        raise HTTPException(400, "Use POST /api/providers/{id}/test for the platform-level provider.")
    creds = await meta_wa_credentials(user["company_id"])
    if not creds:
        return {"ok": False, "mode": "mock",
                "message": "No live credentials configured for this tenant. Add access_token + phone_number_id and set mock=false."}
    result = await meta_wa.health_check(creds)
    return {"ok": result["ok"], "mode": "live", "message": result["message"], "phone_number_id": creds.get("phone_number_id")}


# ─────────── Multi-number per tenant (list / add / update / delete / primary / sync) ───────────
class WhatsAppPhoneNumberIn(BaseModel):
    access_token: str
    phone_number_id: str
    waba_id: Optional[str] = None
    app_secret: Optional[str] = None
    graph_version: Optional[str] = None
    display_phone_number: Optional[str] = None
    verified_name: Optional[str] = None
    mock: Optional[bool] = False
    is_active: Optional[bool] = True
    is_primary: Optional[bool] = False


class WhatsAppPhoneNumberPatch(BaseModel):
    access_token: Optional[str] = None
    waba_id: Optional[str] = None
    app_secret: Optional[str] = None
    graph_version: Optional[str] = None
    display_phone_number: Optional[str] = None
    verified_name: Optional[str] = None
    mock: Optional[bool] = None
    is_active: Optional[bool] = None
    is_primary: Optional[bool] = None


@api.get("/whatsapp/phone-numbers")
async def list_phone_numbers(user: dict = Depends(require_roles("super_admin","admin","manager","agent"))):
    """List all WhatsApp phone numbers for the current tenant (masked)."""
    if not user.get("company_id"):
        # SA: show all tenants grouped
        rows = await db.company_whatsapp_configs.find({}, {"_id": 0}).sort([("company_id", 1), ("is_primary", -1)]).to_list(1000)
        return [_mask_wa(r) for r in rows]
    rows = await db.company_whatsapp_configs.find(
        {"company_id": user["company_id"]}, {"_id": 0}
    ).sort([("is_primary", -1), ("created_at", 1)]).to_list(50)
    return [_mask_wa(r) for r in rows]


@api.post("/whatsapp/phone-numbers")
async def add_phone_number(body: WhatsAppPhoneNumberIn,
                           user: dict = Depends(require_roles("super_admin","admin"))):
    """Add a NEW WhatsApp phone number for the tenant. First number becomes primary automatically."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin cannot add tenant-scoped numbers. Use a Company Admin account.")
    # Prevent duplicate per tenant
    existing = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "phone_number_id": body.phone_number_id}, {"_id": 0})
    if existing:
        raise HTTPException(409, f"Phone number {body.phone_number_id} already added")
    n_existing = await db.company_whatsapp_configs.count_documents({"company_id": user["company_id"]})
    is_primary = True if n_existing == 0 else bool(body.is_primary)
    if is_primary and n_existing > 0:
        await db.company_whatsapp_configs.update_many(
            {"company_id": user["company_id"], "is_primary": True}, {"$set": {"is_primary": False}})
    doc = {
        "id": new_id(), "company_id": user["company_id"],
        "phone_number_id": body.phone_number_id,
        "access_token": body.access_token,
        "waba_id": body.waba_id or "",
        "app_secret": body.app_secret or "",
        "graph_version": body.graph_version or os.environ.get("GRAPH_API_VERSION") or "v22.0",
        "display_phone_number": body.display_phone_number or "",
        "verified_name": body.verified_name or "",
        "mock": bool(body.mock) if body.mock is not None else False,
        "is_active": True if body.is_active is None else bool(body.is_active),
        "is_primary": is_primary,
        "verify_token": f"tzs_{secrets.token_urlsafe(24)}",
        "onboarded_via": "manual",
        "created_at": iso(now_utc()), "created_by": user["email"],
        "updated_at": iso(now_utc()), "updated_by": user["email"],
    }
    crypto.encrypt_dict(doc, WA_CFG_ENCRYPTED_FIELDS)
    await db.company_whatsapp_configs.insert_one(doc)
    await audit("wa_phone_number_added", "wa_phone", body.phone_number_id, user,
                {"is_primary": is_primary, "display": doc["display_phone_number"]})
    return _mask_wa(doc)


@api.patch("/whatsapp/phone-numbers/{phone_number_id}")
async def update_phone_number(phone_number_id: str, body: WhatsAppPhoneNumberPatch,
                              user: dict = Depends(require_roles("super_admin","admin"))):
    """Update a WhatsApp phone number. Set is_primary=True to make it the tenant's default sender."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin cannot edit tenant-scoped numbers.")
    row = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "phone_number_id": phone_number_id}, {"_id": 0})
    if not row:
        raise HTTPException(404, "Phone number not found for this tenant")
    upd: Dict[str, Any] = {}
    for f in ("access_token", "waba_id", "app_secret", "graph_version",
              "display_phone_number", "verified_name", "mock", "is_active"):
        v = getattr(body, f, None)
        if v is not None:
            upd[f] = v
    if body.is_primary is True and not row.get("is_primary"):
        # Demote existing primaries
        await db.company_whatsapp_configs.update_many(
            {"company_id": user["company_id"], "is_primary": True}, {"$set": {"is_primary": False}})
        upd["is_primary"] = True
    elif body.is_primary is False and row.get("is_primary"):
        raise HTTPException(400, "Cannot un-set primary directly. Promote a different number to primary instead.")
    upd["updated_at"] = iso(now_utc()); upd["updated_by"] = user["email"]
    crypto.encrypt_dict(upd, WA_CFG_ENCRYPTED_FIELDS)
    await db.company_whatsapp_configs.update_one(
        {"company_id": user["company_id"], "phone_number_id": phone_number_id}, {"$set": upd})
    row = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "phone_number_id": phone_number_id}, {"_id": 0})
    await audit("wa_phone_number_updated", "wa_phone", phone_number_id, user,
                {"fields": sorted([k for k in upd.keys() if k not in ("updated_at","updated_by")])})
    return _mask_wa(row)


@api.delete("/whatsapp/phone-numbers/{phone_number_id}")
async def delete_phone_number(phone_number_id: str,
                              user: dict = Depends(require_roles("super_admin","admin"))):
    """Remove a WhatsApp phone number from the tenant. Cannot remove the primary if others exist."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin cannot delete tenant-scoped numbers.")
    row = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "phone_number_id": phone_number_id}, {"_id": 0})
    if not row:
        raise HTTPException(404, "Phone number not found")
    n_total = await db.company_whatsapp_configs.count_documents({"company_id": user["company_id"]})
    if row.get("is_primary") and n_total > 1:
        raise HTTPException(400, "Cannot delete the primary number while others exist. Promote another number first.")
    await db.company_whatsapp_configs.delete_one({"company_id": user["company_id"], "phone_number_id": phone_number_id})
    await audit("wa_phone_number_deleted", "wa_phone", phone_number_id, user)
    return {"ok": True}


@api.post("/whatsapp/phone-numbers/{phone_number_id}/test")
async def test_phone_number(phone_number_id: str,
                            user: dict = Depends(require_roles("super_admin","admin","manager"))):
    """Health-check a specific number's credentials against Meta Graph API."""
    if not user.get("company_id"):
        raise HTTPException(400, "SA cannot test tenant-scoped numbers here.")
    try:
        creds = await meta_wa_credentials(user["company_id"], phone_number_id)
    except HTTPException as e:
        return {"ok": False, "message": e.detail, "phone_number_id": phone_number_id}
    if not creds or creds.get("phone_number_id") != phone_number_id:
        return {"ok": False, "message": "Number not configured"}
    result = await meta_wa.health_check(creds)
    return {"ok": result["ok"], "message": result["message"], "phone_number_id": phone_number_id}


@api.post("/whatsapp/phone-numbers/{phone_number_id}/sync")
async def sync_phone_number(phone_number_id: str,
                            user: dict = Depends(require_roles("super_admin","admin","manager"))):
    """Fetch display name, quality rating, and messaging limit from Meta and cache locally."""
    if not user.get("company_id"):
        raise HTTPException(400, "SA cannot sync tenant-scoped numbers here.")
    try:
        creds = await meta_wa_credentials(user["company_id"], phone_number_id)
    except HTTPException:
        raise HTTPException(400, "Cannot sync — number is in Mock mode or is disabled. Enable it first.")
    if not creds:
        raise HTTPException(400, "Number not configured")
    graph_v = creds.get("graph_version", "v22.0")
    url = f"https://graph.facebook.com/{graph_v}/{phone_number_id}"
    params = {"fields": "verified_name,display_phone_number,quality_rating,messaging_limit_tier,name_status,code_verification_status"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.get(url, params=params, headers={"Authorization": f"Bearer {creds['access_token']}"})
        data = r.json() if r.content else {}
        if r.status_code >= 400:
            raise HTTPException(400, (data.get("error") or {}).get("message") or r.text)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, f"Meta sync failed: {e}")
    upd = {
        "verified_name": data.get("verified_name") or "",
        "display_phone_number": data.get("display_phone_number") or "",
        "quality_rating": data.get("quality_rating") or "",
        "messaging_limit": data.get("messaging_limit_tier") or "",
        "last_synced_at": iso(now_utc()),
    }
    await db.company_whatsapp_configs.update_one(
        {"company_id": user["company_id"], "phone_number_id": phone_number_id}, {"$set": upd})
    return {"ok": True, **upd}


# ─────────── Meta Embedded Signup (one-click WhatsApp onboarding) ───────────
# Docs: https://developers.facebook.com/docs/whatsapp/embedded-signup
# Requires a Meta Tech Partner-verified FB App with WhatsApp Business Management
# and a Configuration ID from Meta Business Manager. Env vars:
#   FB_APP_ID           — public FB App ID (exposed to browser via /config)
#   FB_APP_SECRET       — server-only; used to exchange code → long-lived access token
#   FB_CONFIG_ID        — Meta-approved WhatsApp signup configuration id
#   FB_GRAPH_VERSION    — default v22.0

class EmbeddedSignupIn(BaseModel):
    code: str                                     # authorization code from FB.login callback
    waba_id: str                                  # WABA id returned by the Meta signup dialog
    phone_number_id: str                          # first phone number id chosen by user
    business_id: Optional[str] = None
    display_phone_number: Optional[str] = None
    verified_name: Optional[str] = None


@api.get("/whatsapp/embedded-signup/config")
async def embedded_signup_config():
    """Public config for the FB JS SDK. Returns 200 with `enabled:false` when the
    platform hasn't configured a Tech Partner-verified FB App yet."""
    app_id = (os.environ.get("FB_APP_ID") or "").strip()
    cfg_id = (os.environ.get("FB_CONFIG_ID") or "").strip()
    graph_v = (os.environ.get("FB_GRAPH_VERSION") or "v22.0").strip() or "v22.0"
    if not app_id or not cfg_id:
        return {"enabled": False,
                "reason": "Meta Embedded Signup is not configured on this platform. "
                          "Set FB_APP_ID, FB_APP_SECRET, and FB_CONFIG_ID in the platform env."}
    return {"enabled": True, "app_id": app_id, "config_id": cfg_id, "graph_version": graph_v}


@api.post("/whatsapp/embedded-signup/exchange")
async def embedded_signup_exchange(body: EmbeddedSignupIn,
                                   user: dict = Depends(require_roles("super_admin","admin"))):
    """Exchange the OAuth authorization code for a long-lived business access token,
    then persist the WABA credentials to the tenant's `company_whatsapp_configs`.
    User just clicked through the Meta signup dialog — we handle the token exchange server-side."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin cannot use embedded signup — connect through a company account.")
    app_id = (os.environ.get("FB_APP_ID") or "").strip()
    app_secret = (os.environ.get("FB_APP_SECRET") or "").strip()
    graph_v = (os.environ.get("FB_GRAPH_VERSION") or "v22.0").strip() or "v22.0"
    if not app_id or not app_secret:
        raise HTTPException(503, "Meta Embedded Signup is not configured on this platform.")
    if not body.waba_id or not body.phone_number_id:
        raise HTTPException(400, "Missing waba_id or phone_number_id from Meta signup dialog. "
                                 "Retry the connect flow — the signup dialog must complete phone selection.")
    # 1) Exchange code for a business-scoped access token.
    # For popup FB.login with response_type=code, Meta accepts the exchange with
    # ONLY client_id + client_secret + code. `redirect_uri` is required only when
    # the browser used a full redirect; passing an empty/wrong one breaks exchange.
    exchange_params = {"client_id": app_id, "client_secret": app_secret, "code": body.code}
    public_base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
    if public_base:
        # Some FB app configurations still require the redirect_uri to match a whitelisted URL.
        exchange_params["redirect_uri"] = public_base + "/whatsapp-settings"
    async with httpx.AsyncClient(timeout=20.0) as client:
        r = await client.get(f"https://graph.facebook.com/{graph_v}/oauth/access_token",
                             params=exchange_params)
    if r.status_code >= 400:
        detail = (r.json() or {}).get("error", {}).get("message") or r.text
        raise HTTPException(400, f"Token exchange failed: {detail}")
    tok_data = r.json() or {}
    access_token = tok_data.get("access_token") or ""
    if not access_token:
        raise HTTPException(400, "No access_token returned from Meta")
    token_expires_in = int(tok_data.get("expires_in") or 0)  # 0 = never expires (system user)

    # 2) Enrich: fetch phone_number metadata + business_id from waba if not provided
    display_phone_number = body.display_phone_number or ""
    verified_name = body.verified_name or ""
    quality_rating = ""
    messaging_limit = ""
    business_id = body.business_id or ""
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            pn_r = await client.get(
                f"https://graph.facebook.com/{graph_v}/{body.phone_number_id}",
                params={"fields": "display_phone_number,verified_name,quality_rating,messaging_limit_tier,code_verification_status"},
                headers={"Authorization": f"Bearer {access_token}"})
            if pn_r.status_code < 400:
                pn = pn_r.json() or {}
                display_phone_number = display_phone_number or pn.get("display_phone_number") or ""
                verified_name = verified_name or pn.get("verified_name") or ""
                quality_rating = pn.get("quality_rating") or ""
                messaging_limit = pn.get("messaging_limit_tier") or ""
            if not business_id:
                waba_r = await client.get(
                    f"https://graph.facebook.com/{graph_v}/{body.waba_id}",
                    params={"fields": "owner_business_info"},
                    headers={"Authorization": f"Bearer {access_token}"})
                if waba_r.status_code < 400:
                    business_id = ((waba_r.json() or {}).get("owner_business_info") or {}).get("id") or ""
        except Exception as e:
            log.warning("Embedded signup enrichment (best-effort) failed: %s", e)

    # 3) Persist per-tenant credentials
    verify_token = f"tzs_{secrets.token_urlsafe(24)}"
    cfg_doc = {
        "company_id": user["company_id"],
        "access_token": access_token,
        "phone_number_id": body.phone_number_id,
        "waba_id": body.waba_id,
        "business_id": business_id,
        "display_phone_number": display_phone_number,
        "verified_name": verified_name,
        "quality_rating": quality_rating,
        "messaging_limit": messaging_limit,
        "graph_version": graph_v,
        "is_active": True, "mock": False,
        "verify_token": verify_token,
        "onboarded_via": "embedded_signup",
        "token_expires_in": token_expires_in,
        "last_synced_at": iso(now_utc()),
        "updated_at": iso(now_utc()), "updated_by": user["email"],
    }
    existing = await db.company_whatsapp_configs.find_one(
        {"company_id": user["company_id"], "phone_number_id": body.phone_number_id}, {"_id": 0})
    if existing and existing.get("verify_token"):
        cfg_doc["verify_token"] = existing["verify_token"]
    else:
        cfg_doc["created_at"] = iso(now_utc()); cfg_doc["created_by"] = user["email"]
    # First number for this tenant becomes primary automatically
    n_existing = await db.company_whatsapp_configs.count_documents({"company_id": user["company_id"]})
    cfg_doc["is_primary"] = (n_existing == 0) or bool(existing and existing.get("is_primary"))
    # Encrypt sensitive fields at rest (access_token, app_secret)
    crypto.encrypt_dict(cfg_doc, WA_CFG_ENCRYPTED_FIELDS)
    await db.company_whatsapp_configs.update_one(
        {"company_id": user["company_id"], "phone_number_id": body.phone_number_id},
        {"$set": cfg_doc, "$setOnInsert": {"id": new_id()}}, upsert=True,
    )
    # 4) Subscribe the app to WABA webhooks so inbound messages start flowing.
    # Meta requires the access_token as a query parameter (Bearer header alone is
    # unreliable for this specific endpoint per the docs).
    subscribed = False
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            sub_r = await client.post(
                f"https://graph.facebook.com/{graph_v}/{body.waba_id}/subscribed_apps",
                params={"access_token": access_token})
            subscribed = sub_r.status_code < 400
            if not subscribed:
                log.warning("subscribed_apps returned %s: %s", sub_r.status_code, sub_r.text[:300])
    except Exception as e:
        log.warning("subscribed_apps registration failed (best-effort): %s", e)
    await audit("wa_embedded_signup", "wa_config", user["company_id"], user,
                {"waba_id": body.waba_id, "phone_number_id": body.phone_number_id,
                 "display_phone_number": display_phone_number, "subscribed": subscribed})
    return {"ok": True, "waba_id": body.waba_id, "phone_number_id": body.phone_number_id,
            "verify_token": cfg_doc["verify_token"],
            "display_phone_number": display_phone_number,
            "verified_name": verified_name,
            "quality_rating": quality_rating,
            "webhook_subscribed": subscribed,
            "token_expires_in": token_expires_in}


def _template_body_preview(components: List[Dict[str, Any]]) -> str:
    """Extract the BODY text from a Meta template's components array (for UI preview)."""
    for c in components or []:
        if (c.get("type") or "").upper() == "BODY":
            return (c.get("text") or "").strip()
    return ""


def _count_placeholders(text: str) -> int:
    """Count unique {{N}} placeholders in a text string."""
    import re
    return len(set(re.findall(r"\{\{(\d+)\}\}", text or "")))


def _template_variables_by_component(components: List[Dict[str, Any]]) -> Dict[str, int]:
    """Return placeholder counts per component type. Structure:
    {'header': N, 'body': N, 'button_urls': [N per url button, ...]}"""
    out: Dict[str, Any] = {"header": 0, "body": 0, "button_urls": []}
    for c in components or []:
        ctype = (c.get("type") or "").upper()
        if ctype == "HEADER":
            fmt = (c.get("format") or "").upper()
            # Only TEXT headers use {{N}}; MEDIA headers use one example URL param
            if fmt == "TEXT":
                out["header"] = _count_placeholders(c.get("text") or "")
            elif fmt in ("IMAGE", "VIDEO", "DOCUMENT"):
                out["header_media_format"] = fmt
        elif ctype == "BODY":
            out["body"] = _count_placeholders(c.get("text") or "")
        elif ctype == "BUTTONS":
            for b in c.get("buttons") or []:
                if (b.get("type") or "").upper() == "URL":
                    out["button_urls"].append(_count_placeholders(b.get("url") or ""))
    return out


def _template_variable_count(components: List[Dict[str, Any]]) -> int:
    """Total number of variables across HEADER + BODY + URL buttons."""
    v = _template_variables_by_component(components)
    return int(v.get("header", 0)) + int(v.get("body", 0)) + sum(v.get("button_urls") or [])


@api.get("/whatsapp/templates")
async def list_wa_templates(status: Optional[str] = None, limit: int = 100,
                            user: dict = Depends(current_user)):
    """Fetch approved WhatsApp message templates from Meta Graph API.
    Filter by status (APPROVED / PENDING / REJECTED) — default returns all.
    Requires WABA ID configured:
      - Company Admin: must be set on the tenant's own WhatsApp config (per-tenant isolation).
      - Super Admin: falls back to env WHATSAPP_WABA_ID.
    """
    is_tenant_user = bool(user.get("company_id"))
    if is_tenant_user:
        # Strict per-tenant scoping: primary number's WABA credentials
        cfg = await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"], "is_active": True, "is_primary": True}, {"_id": 0}
        ) or await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"], "is_active": True}, {"_id": 0})
        crypto.decrypt_dict(cfg, WA_CFG_ENCRYPTED_FIELDS)
        if not cfg or cfg.get("mock", True) or not cfg.get("access_token") or not cfg.get("phone_number_id"):
            return {"ok": False, "templates": [],
                    "error": "No live WhatsApp credentials configured for this tenant. Save your access_token + phone_number_id in Step 2 (and set Mock mode off)."}
        if not (cfg.get("waba_id") or "").strip():
            return {"ok": False, "templates": [],
                    "error": "WhatsApp Business Account (WABA) ID is not configured. Add it in Step 2 to fetch approved templates."}
        access_token = cfg["access_token"]
        waba_id = cfg["waba_id"].strip()
        graph_version = cfg.get("graph_version") or "v22.0"
    else:
        creds = await meta_wa_credentials(None)  # SA: env/vault only
        if not creds:
            return {"ok": False, "templates": [],
                    "error": "No live WhatsApp credentials configured at platform level."}
        waba_id = (creds.get("waba_id") or "").strip()
        if not waba_id:
            return {"ok": False, "templates": [],
                    "error": "Platform WABA ID (WHATSAPP_WABA_ID) is not configured."}
        access_token = creds["access_token"]
        graph_version = creds.get("graph_version") or "v22.0"
    result = await meta_wa.list_message_templates(
        access_token, waba_id, graph_version=graph_version, limit=limit)
    if not result["ok"]:
        return {"ok": False, "templates": [], "error": result["error"]}
    try:  # what each template costs to send depends on its category
        await wa_pricing.remember_templates(waba_id, result["templates"])
    except Exception as e:
        log.warning("Could not store template categories for %s: %s", waba_id, e)
    # Load locally persisted header assets. Meta returns a header_handle for template
    # creation, not a browser-viewable media URL, so GridFS is the authoritative
    # preview source for media uploaded through this console.
    media_query = {"company_id": user.get("company_id"), "waba_id": waba_id,
                   "template_name": {"$exists": True, "$ne": None}}
    local_media_docs = await db.wa_template_media.find(media_query, {"_id": 0}).sort("created_at", -1).to_list(length=1000)
    local_media_by_key = {}
    for m in local_media_docs:
        key = ((m.get("template_name") or "").lower(), m.get("language") or "en_US")
        if key not in local_media_by_key:
            local_media_by_key[key] = m

    # Enrich each template with body preview + variable count + local GridFS media.
    templates = []
    for t in result["templates"]:
        st = (t.get("status") or "").upper()
        if status and st != status.upper():
            continue
        components = t.get("components") or []
        local_media = local_media_by_key.get(((t.get("name") or "").lower(), t.get("language") or "en_US"))
        header_media = None
        if local_media and local_media.get("gridfs_id"):
            header_media = {
                "id": local_media.get("id"),
                "gridfs_id": local_media.get("gridfs_id"),
                "preview_url": f"/api/media/{local_media.get('gridfs_id')}",
                "filename": local_media.get("filename"),
                "mime_type": local_media.get("mime_type"),
                "header_format": local_media.get("header_format"),
                "size": local_media.get("size"),
            }
        templates.append({
            "name": t.get("name"),
            "language": t.get("language"),
            "status": st,
            "category": (t.get("category") or "").upper(),
            "quality_score": (t.get("quality_score") or {}).get("score"),
            "rejected_reason": t.get("rejected_reason") if st == "REJECTED" else None,
            "body_preview": _template_body_preview(components),
            "variable_count": _template_variable_count(components),
            "variables": _template_variables_by_component(components),
            "components": components,
            "header_media": header_media,
        })
    templates.sort(key=lambda t: (0 if t["status"] == "APPROVED" else 1, t["name"] or ""))
    return {"ok": True, "templates": templates, "count": len(templates), "waba_id": waba_id}


# ─────────── WhatsApp Template Builder (create + delete via Meta) ───────────
class WATemplateButton(BaseModel):
    type: str  # URL / PHONE_NUMBER / QUICK_REPLY
    text: str
    url: Optional[str] = None
    phone_number: Optional[str] = None

class WATemplateIn(BaseModel):
    name: str
    category: str  # MARKETING / UTILITY / AUTHENTICATION
    language: str = "en_US"
    header_format: Optional[str] = None  # NONE / TEXT / IMAGE / VIDEO / DOCUMENT
    header_text: Optional[str] = None
    header_example: Optional[str] = None
    # Local persisted template-header asset (MongoDB GridFS metadata id).
    # header_example remains the Meta resumable-upload header_handle.
    header_media_id: Optional[str] = None
    body_text: str = Field(min_length=1)
    body_examples: Optional[List[str]] = None
    footer_text: Optional[str] = None
    buttons: Optional[List[WATemplateButton]] = None


async def _resolve_wa_creds_for_template_write(user: dict) -> Dict[str, str]:
    """Get access_token + waba_id for template CREATE/DELETE (strict tenant isolation for CA)."""
    if user.get("company_id"):
        cfg = await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"], "is_active": True, "is_primary": True}, {"_id": 0}
        ) or await db.company_whatsapp_configs.find_one(
            {"company_id": user["company_id"], "is_active": True}, {"_id": 0})
        crypto.decrypt_dict(cfg, WA_CFG_ENCRYPTED_FIELDS)
        if not cfg or not cfg.get("access_token") or not cfg.get("phone_number_id"):
            raise HTTPException(400, "Tenant WhatsApp is not configured. Add access_token + phone_number_id in Step 2.")
        if not (cfg.get("waba_id") or "").strip():
            raise HTTPException(400, "WABA ID is not configured for this tenant.")
        return {"access_token": cfg["access_token"], "waba_id": cfg["waba_id"].strip(),
                "graph_version": cfg.get("graph_version") or "v22.0"}
    creds = await meta_wa_credentials(None)
    if not creds or not (creds.get("waba_id") or "").strip():
        raise HTTPException(400, "Platform WABA_ID not configured.")
    return {"access_token": creds["access_token"], "waba_id": creds["waba_id"].strip(),
            "graph_version": creds.get("graph_version") or "v22.0"}


def _build_template_components(body: WATemplateIn) -> List[Dict[str, Any]]:
    """Build the Meta components array from the flat form input."""
    import re
    comps: List[Dict[str, Any]] = []
    # HEADER
    hf = (body.header_format or "").upper()
    if hf == "TEXT" and (body.header_text or "").strip():
        hcomp: Dict[str, Any] = {"type": "HEADER", "format": "TEXT", "text": body.header_text.strip()}
        if body.header_example:
            hcomp["example"] = {"header_text": [body.header_example]}
        comps.append(hcomp)
    elif hf in ("IMAGE", "VIDEO", "DOCUMENT") and body.header_example:
        # header_example stores the Meta resumable-upload header_handle returned by
        # POST /whatsapp/templates/header-media. It is not a public media URL.
        comps.append({"type": "HEADER", "format": hf,
                      "example": {"header_handle": [body.header_example]}})
    # BODY (required)
    body_comp: Dict[str, Any] = {"type": "BODY", "text": body.body_text.strip()}
    vars_in_body = sorted(set(int(v) for v in re.findall(r"\{\{(\d+)\}\}", body.body_text)))
    if vars_in_body:
        examples = body.body_examples or []
        # Pad examples with placeholder samples
        while len(examples) < len(vars_in_body):
            examples.append(f"sample{len(examples)+1}")
        body_comp["example"] = {"body_text": [examples[: len(vars_in_body)]]}
    comps.append(body_comp)
    # FOOTER
    if (body.footer_text or "").strip():
        comps.append({"type": "FOOTER", "text": body.footer_text.strip()})
    # BUTTONS
    if body.buttons:
        buttons: List[Dict[str, Any]] = []
        for b in body.buttons[:3]:
            btype = b.type.upper()
            if btype == "URL" and b.url:
                buttons.append({"type": "URL", "text": b.text, "url": b.url})
            elif btype == "PHONE_NUMBER" and b.phone_number:
                buttons.append({"type": "PHONE_NUMBER", "text": b.text, "phone_number": b.phone_number})
            elif btype == "QUICK_REPLY":
                buttons.append({"type": "QUICK_REPLY", "text": b.text})
        if buttons:
            comps.append({"type": "BUTTONS", "buttons": buttons})
    return comps


@api.post("/whatsapp/templates/header-media")
async def upload_wa_template_header_media(
    file: UploadFile = File(...),
    header_format: str = Form(...),
    user: dict = Depends(require_roles("super_admin", "admin")),
):
    """Persist a template header file in GridFS, upload it to Meta, and return both refs.

    GridFS is the permanent local source used by the console preview. Meta's
    header_handle is only for template creation and is not a browser media URL.
    """
    hf = (header_format or "").strip().upper()
    if hf not in ("IMAGE", "VIDEO", "DOCUMENT"):
        raise HTTPException(400, "header_format must be IMAGE, VIDEO or DOCUMENT")

    filename = (file.filename or "template-header").strip() or "template-header"
    mime = (file.content_type or "application/octet-stream").split(";", 1)[0].strip().lower()

    if hf == "IMAGE" and not mime.startswith("image/"):
        raise HTTPException(400, "Please select an image file")
    if hf == "VIDEO" and not mime.startswith("video/"):
        raise HTTPException(400, "Please select a video file")
    if hf == "DOCUMENT" and (mime.startswith("image/") or mime.startswith("video/") or mime.startswith("audio/")):
        raise HTTPException(400, "Please select a document file")

    # Keep the existing console cap. GridFS stores the bytes in chunks, but we
    # intentionally validate size before writing/uploading to Meta.
    max_bytes = 100 * 1024 * 1024
    content = await file.read(max_bytes + 1)
    if not content:
        raise HTTPException(400, "Selected file is empty")
    if len(content) > max_bytes:
        raise HTTPException(413, "Template header sample is too large (max 100 MB in this console)")

    creds = await _resolve_wa_creds_for_template_write(user)
    app_id = (os.environ.get("FB_APP_ID") or os.environ.get("FACEBOOK_APP_ID") or "").strip()
    if not app_id:
        raise HTTPException(400, "FB_APP_ID (Meta App ID) is required for template media upload")

    # 1) Upload to Meta to get the template header_handle.
    result = await meta_wa.upload_template_header_sample(
        creds["access_token"], app_id, content, filename, mime, creds["graph_version"]
    )
    if not result.get("ok"):
        raise HTTPException(400, result.get("error") or "Meta template media upload failed")

    # 2) Persist the exact same bytes in MongoDB GridFS for permanent local preview.
    media_id = new_id()
    gridfs_id = await media_fs.upload_from_stream(
        filename,
        io.BytesIO(content),
        metadata={
            "company_id": user.get("company_id"),
            "uploaded_by": user.get("id"),
            "mime_type": mime,
            "source": "template_header",
            "header_format": hf,
            "template_media_id": media_id,
            "size": len(content),
            "created_at": iso(now_utc()),
        },
    )
    media_doc = {
        "id": media_id,
        "company_id": user.get("company_id"),
        "uploaded_by": user.get("id"),
        "waba_id": creds.get("waba_id"),
        "gridfs_id": str(gridfs_id),
        "header_handle": result["header_handle"],
        "header_format": hf,
        "filename": filename,
        "mime_type": mime,
        "size": len(content),
        "status": "uploaded",
        "template_name": None,
        "language": None,
        "created_at": iso(now_utc()),
        "updated_at": iso(now_utc()),
    }
    await db.wa_template_media.insert_one(media_doc)

    await audit("wa_template_header_uploaded", "wa_template_media", media_id, user,
                {"format": hf, "mime_type": mime, "size": len(content),
                 "gridfs_id": str(gridfs_id)})
    return {
        "ok": True,
        "media_id": media_id,
        "gridfs_id": str(gridfs_id),
        "preview_url": f"/api/media/{gridfs_id}",
        "header_handle": result["header_handle"],
        "filename": filename,
        "mime_type": mime,
        "size": len(content),
    }


@api.get("/whatsapp/templates/header-media")
async def list_wa_template_header_media(
    header_format: Optional[str] = None,
    limit: int = 100,
    user: dict = Depends(require_roles("super_admin", "admin")),
):
    """List template-header assets persisted in GridFS for preview/reuse."""
    q: Dict[str, Any] = {"company_id": user.get("company_id")}
    if header_format:
        q["header_format"] = header_format.strip().upper()
    rows = await db.wa_template_media.find(q, {"_id": 0, "header_handle": 0}).sort("created_at", -1).limit(min(max(limit, 1), 500)).to_list(length=min(max(limit, 1), 500))
    for row in rows:
        if row.get("gridfs_id"):
            row["preview_url"] = f"/api/media/{row['gridfs_id']}"
    return {"ok": True, "media": rows, "count": len(rows)}


@api.post("/whatsapp/templates")
async def create_wa_template(body: WATemplateIn,
                             user: dict = Depends(require_roles("super_admin", "admin"))):
    """Create a new WhatsApp template and submit it to Meta for approval."""
    creds = await _resolve_wa_creds_for_template_write(user)
    if body.category.upper() not in ("MARKETING", "UTILITY", "AUTHENTICATION"):
        raise HTTPException(400, "category must be MARKETING, UTILITY or AUTHENTICATION")
    components = _build_template_components(body)
    payload = {
        "name": body.name.strip().lower(),
        "category": body.category.upper(),
        "language": body.language.strip() or "en_US",
        "components": components,
    }

    # Validate the local GridFS media reference BEFORE creating anything on Meta.
    # This prevents a forged/mismatched media id from producing a Meta template
    # that the console cannot later preview correctly.
    linked_media = None
    media_filter = None
    if body.header_media_id:
        media_filter = {"id": body.header_media_id, "company_id": user.get("company_id")}
        linked_media = await db.wa_template_media.find_one(media_filter, {"_id": 0})
        if not linked_media:
            raise HTTPException(400, "Uploaded template header media was not found")
        if linked_media.get("waba_id") and linked_media.get("waba_id") != creds.get("waba_id"):
            raise HTTPException(403, "Template header media belongs to another WhatsApp Business Account")
        if body.header_example and linked_media.get("header_handle") != body.header_example:
            raise HTTPException(400, "Template header media reference does not match the uploaded Meta handle")

    result = await meta_wa.create_message_template(
        creds["access_token"], creds["waba_id"], payload, creds["graph_version"])
    if not result["ok"]:
        # Compose a rich, structured error message for the UI: main message + code +
        # subcode + user-friendly reason + fbtrace_id. The frontend renders each field
        # separately so users see the EXACT Meta rejection instead of a generic string.
        detail = {
            "message": result.get("error") or "Meta rejected template",
            "error_code": result.get("error_code"),
            "error_subcode": result.get("error_subcode"),
            "error_type": result.get("error_type"),
            "error_user_title": result.get("error_user_title"),
            "error_user_msg": result.get("error_user_msg"),
            "error_data": result.get("error_data"),
            "fbtrace_id": result.get("fbtrace_id"),
        }
        raise HTTPException(status_code=result.get("http_status") or 400, detail=detail)
    # Link the persisted GridFS asset to this Meta template after successful creation.
    if linked_media and media_filter:
        await db.wa_template_media.update_one(media_filter, {"$set": {
            "template_name": payload["name"],
            "language": payload["language"],
            "waba_id": creds.get("waba_id"),
            "meta_template_id": result.get("id"),
            "meta_template_status": result.get("status", "PENDING"),
            "status": "linked",
            "updated_at": iso(now_utc()),
        }})
        # Mirror the link into GridFS file metadata as well, so the binary itself
        # remains discoverable even without the companion metadata collection.
        try:
            from bson import ObjectId
            await db["wa_media.files"].update_one(
                {"_id": ObjectId(linked_media["gridfs_id"])},
                {"$set": {
                    "metadata.template_name": payload["name"],
                    "metadata.language": payload["language"],
                    "metadata.waba_id": creds.get("waba_id"),
                    "metadata.meta_template_id": result.get("id"),
                    "metadata.template_media_status": "linked",
                }},
            )
        except Exception as e:
            log.warning("Could not enrich GridFS template-media metadata: %s", e)

    await audit("wa_template_created", "wa_template", result.get("id") or payload["name"], user,
                {"name": payload["name"], "category": payload["category"], "language": payload["language"],
                 "header_media_id": body.header_media_id})
    return {"ok": True, "id": result.get("id"), "status": result.get("status", "PENDING"),
            "name": payload["name"], "language": payload["language"]}


@api.delete("/whatsapp/templates/{name}")
async def delete_wa_template(name: str,
                             user: dict = Depends(require_roles("super_admin", "admin"))):
    creds = await _resolve_wa_creds_for_template_write(user)
    result = await meta_wa.delete_message_template(
        creds["access_token"], creds["waba_id"], name.strip(), creds["graph_version"])
    if not result["ok"]:
        raise HTTPException(400, result["error"])
    await db.wa_template_media.update_many(
        {"company_id": user.get("company_id"), "waba_id": creds.get("waba_id"), "template_name": name.strip().lower()},
        {"$set": {"status": "template_deleted", "updated_at": iso(now_utc())}},
    )
    await audit("wa_template_deleted", "wa_template", name, user)
    return {"ok": True}


# ─────────── Wallet + Billing (per-tenant balance, send-blocking, admin adjust) ───────────
async def _get_or_create_wallet(company_id: str) -> Dict[str, Any]:
    w = await db.wallets.find_one({"company_id": company_id}, {"_id": 0})
    if not w:
        w = {"id": new_id(), "company_id": company_id, "balance_paise": 0, "currency": "INR",
             "low_balance_threshold_paise": 5000,  # ₹50 default
             "created_at": iso(now_utc()), "updated_at": iso(now_utc())}
        await db.wallets.insert_one(w)
        w.pop("_id", None)
    return w


async def _debit_wallet(company_id: Optional[str], amount_paise: int, meta_info: Dict[str, Any]) -> bool:
    """Atomically deduct from wallet. Returns True if debited or SA (no company), False if insufficient."""
    if not company_id:
        return True  # SA / platform sends bypass wallet
    if amount_paise <= 0:
        return True
    res = await db.wallets.find_one_and_update(
        {"company_id": company_id, "balance_paise": {"$gte": amount_paise}},
        {"$inc": {"balance_paise": -amount_paise}, "$set": {"updated_at": iso(now_utc())}},
        return_document=True,
    )
    if not res:
        return False
    await db.wallet_transactions.insert_one({
        "id": new_id(), "company_id": company_id, "type": "debit",
        "amount_paise": amount_paise, "balance_paise_after": res["balance_paise"],
        "meta": meta_info, "created_at": iso(now_utc()),
    })
    # Realtime wallet update + low-balance alert
    threshold = res.get("low_balance_threshold_paise", 5000)
    is_low = res["balance_paise"] < threshold
    await ws_hub.broadcast(company_id, {
        "type": "wallet_debit", "balance_paise": res["balance_paise"],
        "amount_paise": amount_paise, "low_balance": is_low,
    })
    if is_low:
        asyncio.create_task(_notify_low_balance(company_id, res["balance_paise"], threshold))
    return True


def _price_paise(channel: str) -> int:
    """Convert channel price (₹) to paise (int)."""
    p = PRICING.get(channel) or 0.0
    return int(round(p * 100))


class WalletAdjustIn(BaseModel):
    amount_paise: int  # positive = credit, negative = debit
    reason: str
    company_id: Optional[str] = None  # SA targeting a specific company


@api.get("/wallet")
async def get_wallet(user: dict = Depends(current_user)):
    """Company Admin: own tenant balance + last 50 transactions. Super Admin: 400."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin has no wallet. See /api/wallets for the platform view.")
    w = await _get_or_create_wallet(user["company_id"])
    txns = await db.wallet_transactions.find({"company_id": user["company_id"]}, {"_id": 0}
                                              ).sort("created_at", -1).limit(50).to_list(50)
    return {
        "company_id": user["company_id"], "currency": "INR",
        "balance_paise": w["balance_paise"], "balance_inr": w["balance_paise"] / 100.0,
        "low_balance_threshold_paise": w.get("low_balance_threshold_paise", 5000),
        "low_balance": w["balance_paise"] < w.get("low_balance_threshold_paise", 5000),
        "transactions": txns,
        "pricing_paise": {ch: _price_paise(ch) for ch in ("sms", "rcs", "voice", "email")},
        # WhatsApp has one price per Meta category (wa_pricing.py), so it is listed apart.
        "whatsapp_pricing_paise": await wa_pricing.rates_paise(),
    }


@api.get("/wallets")
async def list_all_wallets(_: dict = Depends(require_roles("super_admin"))):
    """Super Admin: overview of all tenant wallets. Includes companies whose wallet
    hasn't been auto-created yet (shown with balance 0) so SA can top them up."""
    companies = await db.companies.find({}, {"_id": 0, "id": 1, "name": 1, "admin_email": 1, "is_active": 1}
                                        ).sort("created_at", -1).to_list(1000)
    existing = {w["company_id"]: w for w in await db.wallets.find({}, {"_id": 0}).to_list(1000)}
    out = []
    for c in companies:
        w = existing.get(c["id"])
        if not w:
            # Auto-create wallet row so subsequent adjusts/sends have a target
            w = await _get_or_create_wallet(c["id"])
        out.append({
            **w,
            "company_name": c.get("name", "—"),
            "admin_email": c.get("admin_email", ""),
            "is_active": c.get("is_active", True),
        })
    out.sort(key=lambda w: w["balance_paise"], reverse=True)
    return out


@api.post("/wallet/adjust")
async def adjust_wallet(body: WalletAdjustIn, user: dict = Depends(require_roles("super_admin"))):
    """Super Admin: manually credit/debit any tenant's wallet.
    Uses a single-shot conditional update to avoid race between two concurrent SA adjusts."""
    target_company_id = body.company_id
    if not target_company_id:
        raise HTTPException(400, "company_id is required")
    await _get_or_create_wallet(target_company_id)
    # Guard: if debit, ensure balance stays >= 0
    filter_q: Dict[str, Any] = {"company_id": target_company_id}
    if body.amount_paise < 0:
        filter_q["balance_paise"] = {"$gte": -body.amount_paise}
    res = await db.wallets.find_one_and_update(
        filter_q,
        {"$inc": {"balance_paise": body.amount_paise},
         "$set": {"updated_at": iso(now_utc())}},
        return_document=True,
    )
    if not res:
        raise HTTPException(400, "This adjustment would make the balance negative")
    await db.wallet_transactions.insert_one({
        "id": new_id(), "company_id": target_company_id,
        "type": "credit" if body.amount_paise > 0 else "debit",
        "amount_paise": abs(body.amount_paise),
        "balance_paise_after": res["balance_paise"],
        "meta": {"reason": body.reason, "manual": True, "by": user.get("email")},
        "created_at": iso(now_utc()),
    })
    await audit("wallet_adjusted", "wallet", target_company_id, user,
                {"amount_paise": body.amount_paise, "reason": body.reason})
    return {"ok": True, "balance_paise": res["balance_paise"]}


# ─────────── Razorpay recharge (plumbing; activates when SA sets keys) ───────────
from services.email_service import email_service, low_balance_email_html, recharge_receipt_email_html


async def _notify_low_balance(company_id: str, balance_paise: int, threshold_paise: int):
    """Send a low-balance email to the company admin if not already sent today."""
    try:
        if not email_service.configured:
            return
        today = iso(now_utc())[:10]
        marker = await db.wallet_alerts.find_one({"company_id": company_id, "date": today, "type": "low_balance"})
        if marker:
            return  # already sent today
        c = await db.companies.find_one({"id": company_id}, {"_id": 0, "name": 1, "admin_email": 1})
        if not c or not c.get("admin_email"):
            return
        base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
        recharge_url = f"{base}/wallet" if base else "/wallet"
        result = await email_service.send(
            to=c["admin_email"],
            subject=f"⚠️ Low wallet balance — ₹{balance_paise/100:.2f} left",
            html=low_balance_email_html(c["name"], balance_paise / 100, threshold_paise / 100, recharge_url),
        )
        await db.wallet_alerts.insert_one({
            "id": new_id(), "company_id": company_id, "type": "low_balance",
            "date": today, "sent_at": iso(now_utc()),
            "email_result": {k: v for k, v in result.items() if k in ("ok", "provider", "id", "error")},
        })
    except Exception as e:
        log.warning(f"low-balance email failed: {e}")


@api.get("/email/config")
async def get_email_config(_: dict = Depends(require_roles("super_admin"))):
    return {"configured": email_service.configured, "provider": email_service.provider,
            "from": email_service.email_from}


class EmailTestIn(BaseModel):
    to: EmailStr


@api.post("/email/test")
async def send_test_email(body: EmailTestIn, _: dict = Depends(require_roles("super_admin"))):
    if not email_service.configured:
        raise HTTPException(503, "Email service not configured. Set RESEND_API_KEY or SENDGRID_API_KEY in backend .env.")
    result = await email_service.send(
        to=str(body.to),
        subject="Test email from tezsandesh.digital",
        html="<p>This is a test email — email notifications are working correctly. 🎉</p>",
    )
    if not result.get("ok"):
        raise HTTPException(400, f"Email send failed: {result.get('error')}")
    return {"ok": True, "provider": result.get("provider"), "id": result.get("id")}


def _razorpay_client():
    """Return a razorpay.Client if keys are configured, else None."""
    key_id = (os.environ.get("RAZORPAY_KEY_ID") or "").strip()
    key_secret = (os.environ.get("RAZORPAY_KEY_SECRET") or "").strip()
    if not (key_id and key_secret):
        return None
    try:
        import razorpay
        return razorpay.Client(auth=(key_id, key_secret))
    except Exception as e:
        log.error(f"Razorpay init failed: {e}")
        return None


class RechargeOrderIn(BaseModel):
    amount_paise: int  # minimum 10000 (₹100)


class RechargeVerifyIn(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@api.get("/wallet/recharge/config")
async def recharge_config(user: dict = Depends(current_user)):
    """Tenant checks if Razorpay is available before rendering the pay button."""
    key_id = (os.environ.get("RAZORPAY_KEY_ID") or "").strip()
    return {"configured": bool(key_id), "key_id": key_id if key_id else None,
            "currency": "INR", "min_amount_paise": 10000}


@api.post("/wallet/recharge/order")
async def create_recharge_order(body: RechargeOrderIn, user: dict = Depends(current_user)):
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin does not have a wallet.")
    if body.amount_paise < 10000:
        raise HTTPException(400, "Minimum recharge is ₹100 (10000 paise).")
    client = _razorpay_client()
    if not client:
        raise HTTPException(503, "Razorpay is not configured. Please contact your platform admin.")
    try:
        order = client.order.create({
            "amount": body.amount_paise, "currency": "INR",
            "notes": {"company_id": user["company_id"], "purpose": "wallet_recharge",
                      "created_by": user.get("email", "")},
        })
    except Exception as e:
        raise HTTPException(502, f"Razorpay order creation failed: {e}")
    await db.wallet_recharge_orders.insert_one({
        "id": new_id(), "company_id": user["company_id"],
        "razorpay_order_id": order["id"], "amount_paise": body.amount_paise,
        "status": "created", "created_at": iso(now_utc()),
        "created_by": user.get("email"),
    })
    return {"order_id": order["id"], "amount_paise": body.amount_paise, "currency": "INR",
            "key_id": (os.environ.get("RAZORPAY_KEY_ID") or "").strip()}


@api.post("/wallet/recharge/verify")
async def verify_recharge(body: RechargeVerifyIn, user: dict = Depends(current_user)):
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin does not have a wallet.")
    client = _razorpay_client()
    if not client:
        raise HTTPException(503, "Razorpay is not configured.")
    try:
        client.utility.verify_payment_signature({
            "razorpay_order_id": body.razorpay_order_id,
            "razorpay_payment_id": body.razorpay_payment_id,
            "razorpay_signature": body.razorpay_signature,
        })
    except Exception as e:
        raise HTTPException(400, f"Signature verification failed: {e}")
    # Atomic CAS: only credit if the order is still in 'created' state (prevents race with webhook).
    order = await db.wallet_recharge_orders.find_one_and_update(
        {"razorpay_order_id": body.razorpay_order_id, "company_id": user["company_id"], "status": "created"},
        {"$set": {"status": "paid", "paid_at": iso(now_utc()),
                  "razorpay_payment_id": body.razorpay_payment_id}},
        return_document=True,
    )
    if not order:
        # Already paid (race) — return current balance idempotently
        existing = await db.wallet_recharge_orders.find_one(
            {"razorpay_order_id": body.razorpay_order_id, "company_id": user["company_id"]}, {"_id": 0})
        if not existing:
            raise HTTPException(404, "Recharge order not found for this tenant.")
        w = await db.wallets.find_one({"company_id": user["company_id"]}, {"_id": 0})
        return {"ok": True, "already_paid": True, "balance_paise": (w or {}).get("balance_paise", 0)}
    await _get_or_create_wallet(user["company_id"])
    res = await db.wallets.find_one_and_update(
        {"company_id": user["company_id"]},
        {"$inc": {"balance_paise": order["amount_paise"]}, "$set": {"updated_at": iso(now_utc())}},
        return_document=True,
    )
    await db.wallet_transactions.insert_one({
        "id": new_id(), "company_id": user["company_id"], "type": "credit",
        "amount_paise": order["amount_paise"],
        "balance_paise_after": res["balance_paise"],
        "meta": {"source": "razorpay", "order_id": body.razorpay_order_id,
                 "payment_id": body.razorpay_payment_id},
        "created_at": iso(now_utc()),
    })
    await audit("wallet_recharged", "wallet", user["company_id"], user,
                {"amount_paise": order["amount_paise"], "razorpay_order_id": body.razorpay_order_id})
    # Fire-and-forget email receipt (best-effort)
    async def _send_receipt():
        try:
            c = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0, "name": 1, "admin_email": 1})
            if email_service.configured and c and c.get("admin_email"):
                await email_service.send(
                    to=c["admin_email"],
                    subject=f"Recharge successful — ₹{order['amount_paise']/100:.2f} credited",
                    html=recharge_receipt_email_html(c["name"], order["amount_paise"] / 100,
                                                    res["balance_paise"] / 100, body.razorpay_order_id),
                )
        except Exception as e:
            log.warning(f"receipt email failed: {e}")
    asyncio.create_task(_send_receipt())
    return {"ok": True, "balance_paise": res["balance_paise"]}


# ─────────────────────── Razorpay Webhook ───────────────────────
async def _credit_wallet_for_paid_order(order: Dict[str, Any], payment_id: str,
                                        source: str) -> int:
    """Idempotently credit the wallet + emit a wallet_transaction. Returns new balance."""
    await _get_or_create_wallet(order["company_id"])
    res = await db.wallets.find_one_and_update(
        {"company_id": order["company_id"]},
        {"$inc": {"balance_paise": order["amount_paise"]},
         "$set": {"updated_at": iso(now_utc())}},
        return_document=True,
    )
    await db.wallet_transactions.insert_one({
        "id": new_id(), "company_id": order["company_id"], "type": "credit",
        "amount_paise": order["amount_paise"],
        "balance_paise_after": res["balance_paise"],
        "meta": {"source": source, "order_id": order["razorpay_order_id"],
                 "payment_id": payment_id},
        "created_at": iso(now_utc()),
    })
    return res["balance_paise"]


@api.post("/webhooks/razorpay")
@limiter.limit("60/minute")
async def razorpay_webhook(request: Request):
    """Razorpay webhook receiver. Validates X-Razorpay-Signature with the shared secret,
    then handles payment.captured / payment.failed / refund events idempotently.

    Configure in Razorpay dashboard:
      URL:     https://<your-domain>/api/webhooks/razorpay
      Events:  payment.captured, payment.failed, refund.processed
      Secret:  set as RAZORPAY_WEBHOOK_SECRET in backend env
    """
    raw = await request.body()
    secret = (os.environ.get("RAZORPAY_WEBHOOK_SECRET") or "").strip()
    sig_header = request.headers.get("X-Razorpay-Signature") or ""
    # Signature check (Razorpay uses HMAC-SHA256 over the raw request body).
    sig_valid = False
    if secret and sig_header:
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        sig_valid = hmac.compare_digest(expected, sig_header)
        if not sig_valid:
            log.warning("Razorpay webhook sig mismatch: got=%s expected=%s raw_len=%s secret_len=%s",
                        sig_header[:16], expected[:16], len(raw), len(secret))
    # Always log the event for debugging, whether signature is valid or not.
    try:
        payload = await request.json() if raw else {}
    except Exception:
        payload = {}
    event_id = (payload.get("id") or "") or f"evt_{new_id()}"
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "razorpay", "provider": "razorpay",
        "event_type": payload.get("event") or "unknown",
        "signature_valid": sig_valid, "payload": payload,
        "processed": False, "created_at": iso(now_utc()),
    })
    if not sig_valid:
        log.warning("Razorpay webhook: invalid signature, rejecting")
        raise HTTPException(401, "Invalid signature")
    # Idempotency guard: Razorpay may retry the same event on transient 5xx.
    existing = await db.razorpay_webhook_events.find_one({"id": event_id}, {"_id": 0, "processed": 1})
    if existing and existing.get("processed"):
        return {"ok": True, "duplicate": True}
    await db.razorpay_webhook_events.update_one(
        {"id": event_id},
        {"$set": {"id": event_id, "event": payload.get("event"),
                  "received_at": iso(now_utc()), "processed": False}},
        upsert=True,
    )

    event = payload.get("event") or ""
    entity = ((payload.get("payload") or {}).get("payment") or {}).get("entity") or {}
    refund_entity = ((payload.get("payload") or {}).get("refund") or {}).get("entity") or {}

    if event == "payment.captured":
        payment_id = entity.get("id") or ""
        order_id = entity.get("order_id") or ""
        if not order_id:
            await db.razorpay_webhook_events.update_one({"id": event_id},
                {"$set": {"processed": True, "note": "no order_id"}})
            return {"ok": True, "note": "no order_id"}
        # Atomic CAS — only credit if still in 'created' state.
        order = await db.wallet_recharge_orders.find_one_and_update(
            {"razorpay_order_id": order_id, "status": "created"},
            {"$set": {"status": "paid", "paid_at": iso(now_utc()),
                      "razorpay_payment_id": payment_id,
                      "webhook_credited_at": iso(now_utc())}},
            return_document=True,
        )
        if order:
            balance = await _credit_wallet_for_paid_order(order, payment_id, source="razorpay_webhook")
            await audit("wallet_recharged_via_webhook", "wallet", order["company_id"], None,
                        {"order_id": order_id, "payment_id": payment_id,
                         "amount_paise": order["amount_paise"], "balance_paise": balance})
            log.info("Razorpay webhook credited wallet: order=%s amount=%s co=%s",
                     order_id, order["amount_paise"], order["company_id"])
        else:
            # Order already paid (verify endpoint got there first) — safe no-op.
            log.info("Razorpay webhook payment.captured for already-paid order %s", order_id)
        await db.razorpay_webhook_events.update_one({"id": event_id},
            {"$set": {"processed": True, "processed_at": iso(now_utc())}})
        return {"ok": True, "event": event}

    if event == "payment.failed":
        payment_id = entity.get("id") or ""
        order_id = entity.get("order_id") or ""
        reason = entity.get("error_description") or entity.get("error_reason") or "unknown"
        if order_id:
            r = await db.wallet_recharge_orders.find_one_and_update(
                {"razorpay_order_id": order_id, "status": "created"},
                {"$set": {"status": "failed", "failed_at": iso(now_utc()),
                          "failure_reason": reason,
                          "razorpay_payment_id": payment_id}},
                return_document=True,
            )
            if r:
                await audit("wallet_recharge_failed", "wallet", r["company_id"], None,
                            {"order_id": order_id, "payment_id": payment_id, "reason": reason})
        await db.razorpay_webhook_events.update_one({"id": event_id},
            {"$set": {"processed": True, "processed_at": iso(now_utc()), "reason": reason}})
        return {"ok": True, "event": event}

    if event in ("refund.created", "refund.processed"):
        payment_id = refund_entity.get("payment_id") or ""
        refund_id = refund_entity.get("id") or ""
        amount_paise = int(refund_entity.get("amount") or 0)
        # Dedup on refund_id: Razorpay sends BOTH refund.created and refund.processed
        # for the same refund_id. Only credit the wallet once.
        if refund_id:
            already = await db.wallet_transactions.find_one(
                {"meta.refund_id": refund_id}, {"_id": 1})
            if already:
                await db.razorpay_webhook_events.update_one({"id": event_id},
                    {"$set": {"processed": True, "processed_at": iso(now_utc()),
                              "note": "refund already applied"}})
                return {"ok": True, "event": event, "duplicate_refund": True}
        # Find the associated order via payment_id
        order = await db.wallet_recharge_orders.find_one(
            {"razorpay_payment_id": payment_id}, {"_id": 0})
        if order and amount_paise > 0:
            # Debit the wallet (may go negative — that's an accounting concern, not a hard error).
            res = await db.wallets.find_one_and_update(
                {"company_id": order["company_id"]},
                {"$inc": {"balance_paise": -amount_paise},
                 "$set": {"updated_at": iso(now_utc())}},
                return_document=True,
            )
            new_balance = (res or {}).get("balance_paise", 0)
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": order["company_id"], "type": "debit",
                "amount_paise": amount_paise,
                "balance_paise_after": new_balance,
                "meta": {"source": "razorpay_refund", "order_id": order["razorpay_order_id"],
                         "payment_id": payment_id, "refund_id": refund_id},
                "created_at": iso(now_utc()),
            })
            await db.wallet_recharge_orders.update_one(
                {"razorpay_order_id": order["razorpay_order_id"]},
                {"$set": {"status": "refunded", "refunded_at": iso(now_utc()),
                          "refund_id": refund_id, "refund_amount_paise": amount_paise}})
            await audit("wallet_refunded", "wallet", order["company_id"], None,
                        {"order_id": order["razorpay_order_id"], "refund_id": refund_id,
                         "amount_paise": amount_paise, "balance_paise": new_balance})
        await db.razorpay_webhook_events.update_one({"id": event_id},
            {"$set": {"processed": True, "processed_at": iso(now_utc())}})
        return {"ok": True, "event": event}

    # Unhandled event — mark processed so we don't reprocess.
    await db.razorpay_webhook_events.update_one({"id": event_id},
        {"$set": {"processed": True, "processed_at": iso(now_utc()), "note": "unhandled"}})
    return {"ok": True, "event": event, "note": "unhandled"}


# ─────────────────────── Meta App Deauthorize / User Data Deletion ─────────────
class MetaDataDeletionIn(BaseModel):
    signed_request: Optional[str] = None


@api.post("/webhooks/meta-data-deletion")
async def meta_user_data_deletion(request: Request):
    """Meta OAuth "User Data Deletion Callback URL". When a Facebook user removes our
    app or requests data deletion, Meta POSTs a `signed_request` to this endpoint.
    We record the request, kick off deletion for any WABA/company linked to the
    Meta user_id, and return the JSON acknowledgement Meta requires:
      { "url": "<progress-url>", "confirmation_code": "<opaque>" }
    Meta docs: https://developers.facebook.com/docs/development/create-an-app/app-dashboard/data-deletion-callback
    """
    # Meta sends application/x-www-form-urlencoded with signed_request
    form = await request.form() if request.headers.get("content-type", "").startswith("application/x-www-form-urlencoded") else {}
    signed_request = form.get("signed_request") if form else None
    user_id = None
    if signed_request and "." in signed_request:
        # signed_request = <base64_sig>.<base64_payload_json>
        import base64
        try:
            _sig, payload_b64 = signed_request.split(".", 1)
            # Re-pad for base64.urlsafe_b64decode
            padded = payload_b64 + "=" * (-len(payload_b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded))
            user_id = str(data.get("user_id") or "")
        except Exception as e:
            log.warning("meta-data-deletion: could not parse signed_request: %s", e)
    confirmation_code = f"del_{new_id()[:12]}"
    await db.meta_data_deletion_requests.insert_one({
        "id": new_id(),
        "confirmation_code": confirmation_code,
        "meta_user_id": user_id,
        "signed_request": signed_request,
        "received_at": iso(now_utc()),
        "processed": False,
        "note": "User invoked Meta data-deletion callback",
    })
    # Best-effort: mark any WABA configs owned by this Meta user for asynchronous purge
    if user_id:
        await db.company_whatsapp_configs.update_many(
            {"meta_user_id": user_id},
            {"$set": {"deletion_requested_at": iso(now_utc()), "is_active": False}})
    base = (os.environ.get("PUBLIC_BASE_URL") or "").rstrip("/")
    return {
        "url": f"{base}/data-deletion?code={confirmation_code}",
        "confirmation_code": confirmation_code,
    }


# ─────────── WhatsApp Media Inbox (upload → send / receive → GridFS) ───────────
MAX_MEDIA_BYTES = 25 * 1024 * 1024  # 25 MB — safely under Meta's 100 MB limit + our proxy
ALLOWED_MEDIA_TYPES = {
    "image": ("image/jpeg", "image/png", "image/webp"),
    "video": ("video/mp4", "video/3gpp"),
    "audio": ("audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg"),
    "document": ("application/pdf", "application/msword",
                 "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                 "application/vnd.ms-excel",
                 "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                 "application/vnd.ms-powerpoint",
                 "application/vnd.openxmlformats-officedocument.presentationml.presentation",
                 "text/plain", "text/csv"),
    "sticker": ("image/webp",),
}


def _detect_media_kind(mime: str) -> str:
    mime = (mime or "").lower()
    for kind, types in ALLOWED_MEDIA_TYPES.items():
        if mime in types:
            return kind
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "document"


async def _download_inbound_media(message_id: str, company_id: Optional[str], meta_media_id: str):
    """Background: pull Meta media bytes into GridFS. Idempotent per message_id."""
    try:
        creds = await meta_wa_credentials(company_id)
        if not creds:
            log.warning("inbound media %s: no credentials for company %s", meta_media_id, company_id)
            return
        url_info = await meta_wa.get_media_url(creds["access_token"], meta_media_id,
                                               creds.get("graph_version", "v22.0"))
        if not url_info["ok"]:
            log.warning("inbound media %s: get_media_url failed: %s", meta_media_id, url_info["error"])
            await db.messages.update_one({"id": message_id},
                                          {"$set": {"media.download_status": "failed",
                                                    "media.error": url_info["error"]}})
            return
        blob = await meta_wa.download_media_bytes(creds["access_token"], url_info["url"])
        if not blob["ok"]:
            log.warning("inbound media %s: download failed: %s", meta_media_id, blob["error"])
            await db.messages.update_one({"id": message_id},
                                          {"$set": {"media.download_status": "failed",
                                                    "media.error": blob["error"]}})
            return
        mime = url_info.get("mime_type") or blob.get("mime_type") or "application/octet-stream"
        filename = f"{meta_media_id}"
        file_id = await media_fs.upload_from_stream(
            filename, io.BytesIO(blob["bytes"]),
            metadata={"company_id": company_id, "message_id": message_id,
                      "mime_type": mime, "source": "meta_inbound",
                      "meta_media_id": meta_media_id, "size": len(blob["bytes"]),
                      "created_at": iso(now_utc())},
        )
        await db.messages.update_one({"id": message_id},
                                      {"$set": {"media.gridfs_id": str(file_id),
                                                "media.mime_type": mime,
                                                "media.size": len(blob["bytes"]),
                                                "media.download_status": "done"}})
        log.info("inbound media %s → gridfs %s (%d bytes)", meta_media_id, file_id, len(blob["bytes"]))
    except Exception as e:
        log.exception("inbound media download crash: %s", e)
        try:
            await db.messages.update_one({"id": message_id},
                                          {"$set": {"media.download_status": "failed",
                                                    "media.error": str(e)}})
        except Exception:
            pass


@api.post("/whatsapp/send-media")
async def whatsapp_send_media(
    to: str = Form(...),
    caption: str = Form(""),
    file: UploadFile = File(...),
    phone_number_id: Optional[str] = Form(None),  # Multi-number: which sender number
    user: dict = Depends(current_user),
):
    """Upload media to Meta → send as WhatsApp message → store in GridFS → wallet debit."""
    phone = to.strip()
    if not phone.startswith("+"):
        phone = f"+{phone}"
    content = await file.read()
    if not content:
        raise HTTPException(400, "Empty file")
    if len(content) > MAX_MEDIA_BYTES:
        raise HTTPException(413, f"File too large (max {MAX_MEDIA_BYTES // (1024*1024)} MB)")
    mime = file.content_type or "application/octet-stream"
    kind = _detect_media_kind(mime)
    filename = file.filename or f"upload.{mime.split('/')[-1] or 'bin'}"

    contact = await db.contacts.find_one(cflt(user, {"phone": {"$in": [phone, phone.lstrip('+')]}}), {"_id": 0})
    if contact and contact.get("opted_out"):
        raise HTTPException(400, "Contact has opted out")
    if contact:
        cid = contact["id"]
    else:
        cid = new_id()
        await db.contacts.insert_one({
            "id": cid, "name": phone, "phone": phone, "email": None, "tags": ["wa-direct"],
            "list_ids": [], "dnd": False, "opted_out": False, "notes": "", "custom_fields": {},
            "company_id": user.get("company_id"), "created_at": iso(now_utc()),
        })

    creds = await meta_wa_credentials(user.get("company_id"), phone_number_id)
    if not creds:
        raise HTTPException(400, "WhatsApp is not configured for this tenant. Ask your admin to set up Meta credentials.")

    # Wallet check + debit BEFORE writing to GridFS to avoid orphans on 402
    price_paise, price_info = await _send_price(
        "whatsapp", user.get("company_id"), phone_number_id=phone_number_id)
    mid = new_id()
    if user.get("company_id") and price_paise > 0:
        ok = await _debit_wallet(user["company_id"], price_paise,
                                 {"message_id": mid, "channel": "whatsapp", "to": phone, "media": kind, **price_info})
        if not ok:
            raise HTTPException(402, "Insufficient wallet balance. Please recharge your wallet to send messages.")

    # Persist to GridFS so UI can render even if Meta send fails
    gridfs_id = await media_fs.upload_from_stream(
        filename, io.BytesIO(content),
        metadata={"company_id": user.get("company_id"), "mime_type": mime,
                  "source": "outbound_upload", "size": len(content),
                  "created_at": iso(now_utc())},
    )

    await db.messages.insert_one({
        "id": mid, "channel": "whatsapp", "contact_id": cid, "direction": "outbound",
        "body": caption, "status": "queued", "provider_message_id": None, "campaign_id": None,
        "company_id": user.get("company_id"),
        "phone_number_id": creds.get("phone_number_id"),
        "media": {"type": kind, "mime_type": mime, "filename": filename,
                  "size": len(content), "gridfs_id": str(gridfs_id),
                  "caption": caption, "download_status": "done"},
        "created_at": iso(now_utc()), "updated_at": iso(now_utc()),
    })

    try:
        up = await meta_wa.upload_media(creds, content, filename, mime)
        if not up["ok"]:
            raise RuntimeError(up["error"])
        resp = await meta_wa.send_media_message(
            creds, phone, kind, media_id=up["media_id"],
            caption=caption if kind in ("image", "video", "document") else None,
            filename=filename if kind == "document" else None,
        )
    except Exception as e:
        # Refund on failure
        if user.get("company_id") and price_paise > 0:
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": price_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": price_paise, "meta": {"reason": "send_failed_refund", "message_id": mid},
                "created_at": iso(now_utc()),
            })
        await db.messages.update_one({"id": mid}, {"$set": {"status": "failed"}})
        await emit_event(mid, "failed", reason=str(e), source="meta_whatsapp")
        raise HTTPException(400, f"WhatsApp media send failed: {e}")

    await db.messages.update_one({"id": mid},
                                  {"$set": {"provider_message_id": resp["provider_message_id"],
                                            "status": "sent", "media.meta_media_id": up["media_id"]}})
    await db.conversations.update_one(
        {"contact_id": cid, "channel": "whatsapp"},
        {"$set": {"last_message_at": iso(now_utc()),
                  "last_message": caption or f"[{kind}]",
                  "company_id": user.get("company_id")}}, upsert=True,
    )
    await audit("whatsapp_media_sent", "message", mid, user,
                {"kind": kind, "size": len(content), "to": phone})
    return {"id": mid, "media_kind": kind, "provider_message_id": resp["provider_message_id"],
            "gridfs_id": str(gridfs_id), "size": len(content)}


@api.get("/media/{gridfs_id}")
async def get_media(gridfs_id: str, request: Request, user: dict = Depends(current_user)):
    """Stream GridFS media with tenant scoping and HTTP Range support.

    Range responses make saved videos seekable/playable and allow browser PDF
    viewers to request only the byte ranges they need.
    """
    from bson import ObjectId
    from fastapi.responses import StreamingResponse
    from urllib.parse import quote

    try:
        oid = ObjectId(gridfs_id)
    except Exception:
        raise HTTPException(400, "Invalid media id")
    try:
        stream = await media_fs.open_download_stream(oid)
    except Exception:
        raise HTTPException(404, "Media not found")

    meta = getattr(stream, "metadata", None) or {}
    if user.get("company_id") and meta.get("company_id") != user["company_id"]:
        raise HTTPException(403, "Media belongs to another tenant")

    mime = meta.get("mime_type") or "application/octet-stream"
    filename = getattr(stream, "filename", None) or meta.get("filename") or "media"
    total = int(getattr(stream, "length", 0) or meta.get("size") or 0)
    range_header = (request.headers.get("range") or "").strip()

    base_headers = {
        "Cache-Control": "private, max-age=3600",
        "Accept-Ranges": "bytes",
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(str(filename))}",
    }

    async def _iter_full():
        while True:
            chunk = await stream.read(256 * 1024)
            if not chunk:
                break
            yield chunk

    if not range_header or total <= 0:
        if total > 0:
            base_headers["Content-Length"] = str(total)
        return StreamingResponse(_iter_full(), media_type=mime, headers=base_headers)

    # Support a single RFC 7233 bytes range, which is what HTML5 video/PDF
    # viewers normally request. Invalid ranges return 416 with the total size.
    try:
        unit, value = range_header.split("=", 1)
        if unit.lower() != "bytes" or "," in value:
            raise ValueError("unsupported range")
        start_s, end_s = value.split("-", 1)
        if start_s == "":
            suffix_len = int(end_s)
            if suffix_len <= 0:
                raise ValueError("bad suffix")
            start_byte = max(total - suffix_len, 0)
            end_byte = total - 1
        else:
            start_byte = int(start_s)
            end_byte = int(end_s) if end_s else total - 1
        if start_byte < 0 or start_byte >= total or end_byte < start_byte:
            raise ValueError("out of range")
        end_byte = min(end_byte, total - 1)
    except Exception:
        raise HTTPException(416, "Requested Range Not Satisfiable", headers={"Content-Range": f"bytes */{total}"})

    seek_result = stream.seek(start_byte)
    if hasattr(seek_result, "__await__"):
        await seek_result
    remaining = end_byte - start_byte + 1

    async def _iter_range():
        nonlocal remaining
        while remaining > 0:
            chunk = await stream.read(min(256 * 1024, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk

    headers = dict(base_headers)
    headers["Content-Range"] = f"bytes {start_byte}-{end_byte}/{total}"
    headers["Content-Length"] = str(end_byte - start_byte + 1)
    return StreamingResponse(_iter_range(), status_code=206, media_type=mime, headers=headers)


# ─────────── Per-tenant Meta WhatsApp webhook ───────────
@api.get("/webhook/whatsapp/{company_id}")
async def meta_whatsapp_verify_tenant(company_id: str, request: _FRequest):
    """Meta webhook verification handshake using the tenant's own verify_token."""
    cfg = await db.company_whatsapp_configs.find_one({"company_id": company_id}, {"_id": 0})
    if not cfg:
        raise HTTPException(404, "Tenant WhatsApp config not found")
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    expected = (cfg.get("verify_token") or "").strip()
    if mode == "subscribe" and expected and token == expected and challenge:
        return PlainTextResponse(content=challenge, status_code=200)
    raise HTTPException(403, "Webhook verification failed")


@api.post("/webhook/whatsapp/{company_id}")
async def meta_whatsapp_webhook_tenant(company_id: str, request: _FRequest):
    """Receives Meta Cloud API events for a specific tenant."""
    cfg = await db.company_whatsapp_configs.find_one({"company_id": company_id}, {"_id": 0})
    if not cfg:
        raise HTTPException(404, "Tenant WhatsApp config not found")
    crypto.decrypt_dict(cfg, WA_CFG_ENCRYPTED_FIELDS)
    raw = await request.body()
    app_secret = (cfg.get("app_secret") or "").strip()
    sig_ok = meta_wa.verify_meta_signature(app_secret, raw, request.headers.get("X-Hub-Signature-256") or "")
    payload = await request.json() if raw else {}
    await db.webhook_events.insert_one({
        "id": new_id(), "channel": "whatsapp", "provider": "meta_whatsapp",
        "event_type": "meta_webhook", "payload": payload,
        "signature_valid": sig_ok, "processed": sig_ok,
        "company_id": company_id,
        "created_at": iso(now_utc()),
    })
    if not sig_ok:
        log.warning("Meta WA tenant webhook (%s): invalid X-Hub-Signature-256, rejecting", company_id)
        raise HTTPException(401, "Invalid signature")
    if payload.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}
    n_status, n_inbound = 0, 0
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            if change.get("field") != "messages":
                continue
            value = change.get("value", {}) or {}
            recv_phone_id = ((value.get("metadata") or {}).get("phone_number_id") or "").strip() or None
            for st in value.get("statuses", []) or []:
                await _meta_handle_status(st)
                n_status += 1
            for m in value.get("messages", []) or []:
                await _meta_handle_inbound(m, value.get("contacts", []) or [], company_id=company_id,
                                            phone_number_id=recv_phone_id)
                n_inbound += 1
    log.info("Meta WA tenant %s webhook: %s status update(s), %s inbound message(s)", company_id, n_status, n_inbound)
    return {"status": "received"}


# ───────────────────────── Usage / Billing ─────────────────────────
@api.get("/usage/summary")
async def usage_summary(user: dict = Depends(current_user)):
    pipeline = [{"$match": cflt(user)}, {"$group": {"_id": "$channel", "units": {"$sum": "$units"}, "amount": {"$sum": "$amount"}}}]
    rows = await db.usage_records.aggregate(pipeline).to_list(100)
    total_amount = sum(r["amount"] for r in rows)
    total_units = sum(r["units"] for r in rows)
    return {
        "by_channel": [{"channel": r["_id"], "units": r["units"], "amount": round(r["amount"], 2)} for r in rows],
        "total_amount": round(total_amount, 2),
        "total_units": total_units,
        "currency": "INR",
    }

@api.get("/usage/records")
async def usage_records(limit: int = 200, user: dict = Depends(current_user)):
    return await db.usage_records.find(cflt(user), {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)

# ───────────────────────── Dashboard / Analytics ─────────────────────────
@api.get("/dashboard/stats")
async def dashboard_stats(user: dict = Depends(current_user)):
    base = cflt(user)
    total_msgs = await db.messages.count_documents(base)
    delivered = await db.messages.count_documents(cflt(user, {"status": "delivered"}))
    failed = await db.messages.count_documents(cflt(user, {"status": "failed"}))
    replied = await db.messages.count_documents(cflt(user, {"direction": "inbound"}))
    active_campaigns = await db.campaigns.count_documents(cflt(user, {"status": {"$in": ["running","scheduled"]}}))
    contacts_count = await db.contacts.count_documents(base)

    # last 7 days bar series by channel
    since = now_utc() - timedelta(days=7)
    pipeline = [
        {"$match": cflt(user, {"created_at": {"$gte": iso(since)}})},
        {"$group": {"_id": {"day": {"$substr": ["$created_at", 0, 10]}, "channel": "$channel"}, "count": {"$sum": 1}}},
    ]
    rows = await db.messages.aggregate(pipeline).to_list(1000)
    series_map: Dict[str, Dict[str, int]] = {}
    for r in rows:
        d = r["_id"]["day"]; ch = r["_id"]["channel"]
        series_map.setdefault(d, {"sms":0,"whatsapp":0,"rcs":0,"voice":0})
        series_map[d][ch] = r["count"]
    series = [{"date": d, **vals} for d, vals in sorted(series_map.items())]

    # channel split (pie)
    pipeline2 = [{"$match": base}, {"$group": {"_id": "$channel", "count": {"$sum": 1}}}]
    by_channel = await db.messages.aggregate(pipeline2).to_list(20)
    channel_split = [{"channel": r["_id"], "count": r["count"]} for r in by_channel]

    # status split for delivery donut
    pipeline3 = [{"$match": base}, {"$group": {"_id": "$status", "count": {"$sum": 1}}}]
    by_status = await db.messages.aggregate(pipeline3).to_list(20)

    return {
        "kpis": {
            "messages_sent": total_msgs,
            "delivered": delivered,
            "failed": failed,
            "replied": replied,
            "active_campaigns": active_campaigns,
            "contacts": contacts_count,
        },
        "series_7d": series,
        "channel_split": channel_split,
        "status_split": [{"status": r["_id"], "count": r["count"]} for r in by_status],
    }

# ───────────────────────── Audit Logs ─────────────────────────
@api.get("/audit-logs")
async def list_audit_logs(limit: int = 200, action: Optional[str] = None,
                          user: dict = Depends(require_roles("super_admin","admin"))):
    flt: Dict[str, Any] = cflt(user)
    if action:
        flt["action"] = action
    return await db.audit_logs.find(flt, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)

# ───────────────────────── Settings (markup config) ─────────────────────────
class MarkupIn(BaseModel):
    sms: float = 0
    whatsapp: float = 0
    rcs: float = 0
    voice: float = 0

@api.get("/settings/markup")
async def get_markup(_: dict = Depends(current_user)):
    row = await db.system_settings.find_one({"key": "markup_pct"}, {"_id": 0})
    return (row or {}).get("value", {"sms": 0, "whatsapp": 0, "rcs": 0, "voice": 0})

@api.put("/settings/markup")
async def set_markup(body: MarkupIn, user: dict = Depends(require_roles("super_admin"))):
    v = body.model_dump()
    await db.system_settings.update_one(
        {"key": "markup_pct"},
        {"$set": {"value": v, "updated_at": iso(now_utc())}},
        upsert=True,
    )
    await audit("markup_updated", "setting", "markup_pct", user, {"value": v})
    return v

# ───────────────────────── Invoices ─────────────────────────
# ═══════════════════════════════════════════════════════════════════════════
# Billing Plans + Coupons + GST Invoicing (Feb 21, 2026)
# ═══════════════════════════════════════════════════════════════════════════

DEFAULT_PLANS = [
    {"code": "starter", "name": "Starter", "monthly_paise": 99900, "annual_paise": 999000,
     "message_credits_monthly": 1000, "features": ["single_number", "email_support"],
     "description": "For small teams — 1 WhatsApp number, 1,000 messages/mo", "sort_order": 1},
    {"code": "growth", "name": "Growth", "monthly_paise": 299900, "annual_paise": 2999000,
     "message_credits_monthly": 5000, "features": ["multi_number", "team_rbac", "priority_support", "webhooks"],
     "description": "For growing businesses — Multi-number, 5 team members, 5,000 messages/mo", "sort_order": 2, "recommended": True},
    {"code": "pro", "name": "Pro", "monthly_paise": 799900, "annual_paise": 7999000,
     "message_credits_monthly": 15000,
     "features": ["multi_number", "team_rbac", "ai_features", "priority_support", "webhooks", "campaigns", "analytics"],
     "description": "AI-powered growth — Everything in Growth + AI bots + campaigns + advanced analytics", "sort_order": 3},
    {"code": "enterprise", "name": "Enterprise", "monthly_paise": 0, "annual_paise": 0,
     "message_credits_monthly": 0, "custom_pricing": True,
     "features": ["multi_number", "team_rbac", "ai_features", "dedicated_support", "sla", "webhooks", "campaigns", "analytics", "sso", "custom_integrations"],
     "description": "Custom pricing — SSO, SLA, dedicated CSM, custom integrations", "sort_order": 4},
]


async def _seed_default_plans():
    """One-time idempotent seed of billing plans on startup."""
    for p in DEFAULT_PLANS:
        exists = await db.plans.find_one({"code": p["code"]}, {"_id": 0, "id": 1})
        if not exists:
            doc = {**p, "id": new_id(), "is_active": True,
                   "created_at": iso(now_utc()), "updated_at": iso(now_utc())}
            await db.plans.insert_one(doc)
            log.info("Seeded plan: %s", p["code"])


class PlanIn(BaseModel):
    code: str
    name: str
    monthly_paise: int = 0
    annual_paise: int = 0
    message_credits_monthly: int = 0
    features: List[str] = []
    description: str = ""
    sort_order: int = 0
    recommended: bool = False
    custom_pricing: bool = False
    is_active: bool = True


class PlanPatch(BaseModel):
    name: Optional[str] = None
    monthly_paise: Optional[int] = None
    annual_paise: Optional[int] = None
    message_credits_monthly: Optional[int] = None
    features: Optional[List[str]] = None
    description: Optional[str] = None
    sort_order: Optional[int] = None
    recommended: Optional[bool] = None
    custom_pricing: Optional[bool] = None
    is_active: Optional[bool] = None


class ReactionIn(BaseModel):
    message_id: str
    emoji: str = ""  # "" to remove
    phone_number_id: Optional[str] = None


@api.post("/messages/reactions")
async def send_reaction(body: ReactionIn, user: dict = Depends(current_user)):
    """React to (or remove reaction from) a WhatsApp message. Emoji='' removes the reaction."""
    m = await db.messages.find_one(cflt(user, {"id": body.message_id}), {"_id": 0})
    if not m:
        raise HTTPException(404, "Message not found")
    if m.get("channel") != "whatsapp":
        raise HTTPException(400, "Reactions only supported on WhatsApp messages")
    if not m.get("provider_message_id"):
        raise HTTPException(400, "Cannot react to a message that hasn't been delivered yet")
    contact = await db.contacts.find_one({"id": m["contact_id"]}, {"_id": 0, "phone": 1})
    if not contact:
        raise HTTPException(404, "Contact not found")
    creds = await meta_wa_credentials(user.get("company_id"), body.phone_number_id or m.get("phone_number_id"))
    if not creds:
        raise HTTPException(400, "WhatsApp not configured for this tenant")
    payload = {
        "messaging_product": "whatsapp", "to": contact["phone"].lstrip("+"),
        "type": "reaction",
        "reaction": {"message_id": m["provider_message_id"], "emoji": body.emoji},
    }
    try:
        await meta_wa.graph_post_message(creds, payload)
    except Exception as e:
        raise HTTPException(400, f"Reaction failed: {e}")
    # Persist locally on the message doc
    if body.emoji:
        await db.messages.update_one({"id": body.message_id},
            {"$addToSet": {"reactions": {"emoji": body.emoji, "from": "us", "author": user["email"], "at": iso(now_utc())}}})
    else:
        await db.messages.update_one({"id": body.message_id},
            {"$pull": {"reactions": {"from": "us"}}})
    return {"ok": True, "emoji": body.emoji or None}


@api.delete("/messages/{message_id}")
async def delete_message(message_id: str, user: dict = Depends(current_user)):
    """Soft-delete a message from the tenant's UI. Does NOT unsend on WhatsApp
    (Meta Cloud API doesn't support 'delete for everyone' server-side). Meta's own
    delete-for-everyone happens client-side on the recipient's phone."""
    m = await db.messages.find_one(cflt(user, {"id": message_id}), {"_id": 0})
    if not m:
        raise HTTPException(404, "Message not found")
    await db.messages.update_one({"id": message_id},
        {"$set": {"deleted": True, "deleted_at": iso(now_utc()), "deleted_by": user["email"]}})
    await audit("message_deleted", "message", message_id, user, {"channel": m.get("channel")})
    return {"ok": True, "message_id": message_id}


@api.get("/plans")
async def list_plans(user: Optional[dict] = Depends(current_user)):
    """Public list of plans (only active ones for tenants; SA sees all)."""
    q: Dict[str, Any] = {}
    if not user or user.get("role") != "super_admin":
        q["is_active"] = True
    return await db.plans.find(q, {"_id": 0}).sort([("sort_order", 1), ("monthly_paise", 1)]).to_list(50)


@api.post("/plans")
async def create_plan(body: PlanIn, user: dict = Depends(require_roles("super_admin"))):
    if await db.plans.find_one({"code": body.code}):
        raise HTTPException(409, f"Plan code '{body.code}' already exists")
    doc = {**body.dict(), "id": new_id(), "created_at": iso(now_utc()), "updated_at": iso(now_utc())}
    await db.plans.insert_one(doc)
    await audit("plan_created", "plan", doc["id"], user, {"code": body.code})
    doc.pop("_id", None)
    return doc


@api.patch("/plans/{plan_id}")
async def update_plan(plan_id: str, body: PlanPatch, user: dict = Depends(require_roles("super_admin"))):
    upd = {k: v for k, v in body.dict(exclude_unset=True).items() if v is not None}
    if not upd:
        raise HTTPException(400, "No fields to update")
    upd["updated_at"] = iso(now_utc())
    res = await db.plans.update_one({"id": plan_id}, {"$set": upd})
    if res.matched_count == 0:
        raise HTTPException(404, "Plan not found")
    await audit("plan_updated", "plan", plan_id, user, {"fields": list(upd.keys())})
    return await db.plans.find_one({"id": plan_id}, {"_id": 0})


@api.delete("/plans/{plan_id}")
async def delete_plan(plan_id: str, user: dict = Depends(require_roles("super_admin"))):
    n_subs = await db.subscriptions.count_documents({"plan_id": plan_id, "status": "active"})
    if n_subs > 0:
        raise HTTPException(400, f"Cannot delete: {n_subs} active subscription(s) on this plan. Deactivate it instead.")
    res = await db.plans.delete_one({"id": plan_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Plan not found")
    await audit("plan_deleted", "plan", plan_id, user)
    return {"ok": True}


# ─────────── Coupons ───────────
class CouponIn(BaseModel):
    code: str
    discount_percent: Optional[int] = None       # 0-100
    discount_paise: Optional[int] = None         # flat discount
    valid_until: Optional[str] = None            # ISO
    max_uses: Optional[int] = None               # global usage cap
    max_uses_per_company: Optional[int] = 1      # per-tenant cap
    min_amount_paise: Optional[int] = 0
    applies_to: List[str] = ["subscription", "wallet"]  # ["subscription"] or ["wallet"] or both
    applicable_plans: Optional[List[str]] = None  # plan codes; None = all
    description: str = ""
    is_active: bool = True


@api.get("/coupons")
async def list_coupons(user: dict = Depends(require_roles("super_admin","admin"))):
    """SA sees all; tenant admin sees active + applicable ones (usable in their billing UI)."""
    if user.get("role") == "super_admin" and not user.get("company_id"):
        return await db.coupons.find({}, {"_id": 0}).sort("created_at", -1).to_list(200)
    now = iso(now_utc())
    q = {"is_active": True, "$or": [{"valid_until": None}, {"valid_until": {"$gte": now}}]}
    return await db.coupons.find(q, {"_id": 0, "max_uses_per_company": 0}).sort("created_at", -1).to_list(50)


@api.post("/coupons")
async def create_coupon(body: CouponIn, user: dict = Depends(require_roles("super_admin"))):
    if not (body.discount_percent or body.discount_paise):
        raise HTTPException(400, "Coupon must have either discount_percent or discount_paise")
    if body.discount_percent and (body.discount_percent < 1 or body.discount_percent > 100):
        raise HTTPException(400, "discount_percent must be 1-100")
    code_up = body.code.strip().upper()
    if not code_up or " " in code_up:
        raise HTTPException(400, "Invalid coupon code")
    if await db.coupons.find_one({"code": code_up}):
        raise HTTPException(409, f"Coupon '{code_up}' already exists")
    doc = {**body.dict(), "code": code_up, "id": new_id(),
           "used_count": 0, "created_at": iso(now_utc()), "created_by": user["email"]}
    await db.coupons.insert_one(doc)
    await audit("coupon_created", "coupon", doc["id"], user, {"code": code_up})
    doc.pop("_id", None)
    return doc


@api.delete("/coupons/{coupon_id}")
async def delete_coupon(coupon_id: str, user: dict = Depends(require_roles("super_admin"))):
    res = await db.coupons.delete_one({"id": coupon_id})
    if res.deleted_count == 0:
        raise HTTPException(404, "Coupon not found")
    await audit("coupon_deleted", "coupon", coupon_id, user)
    return {"ok": True}


class CouponValidateIn(BaseModel):
    code: str
    amount_paise: int = 0
    context: str = "subscription"  # "subscription" or "wallet"
    plan_code: Optional[str] = None


@api.post("/coupons/validate")
async def validate_coupon(body: CouponValidateIn, user: dict = Depends(current_user)):
    """Check if a coupon code is valid for the caller + returns discount preview."""
    c = await db.coupons.find_one({"code": body.code.strip().upper(), "is_active": True}, {"_id": 0})
    if not c:
        raise HTTPException(404, "Invalid coupon code")
    now = iso(now_utc())
    if c.get("valid_until") and c["valid_until"] < now:
        raise HTTPException(400, "Coupon expired")
    if body.context not in (c.get("applies_to") or ["subscription", "wallet"]):
        raise HTTPException(400, f"Coupon not applicable for {body.context}")
    if c.get("max_uses") and c.get("used_count", 0) >= c["max_uses"]:
        raise HTTPException(400, "Coupon usage limit reached")
    if body.context == "subscription" and c.get("applicable_plans") and body.plan_code not in c["applicable_plans"]:
        raise HTTPException(400, f"Coupon not applicable for plan '{body.plan_code}'")
    if body.amount_paise < (c.get("min_amount_paise") or 0):
        raise HTTPException(400, f"Minimum amount ₹{(c['min_amount_paise'] or 0) / 100:.2f} required")
    if user.get("company_id") and c.get("max_uses_per_company"):
        used = await db.coupon_redemptions.count_documents({
            "coupon_id": c["id"], "company_id": user["company_id"]})
        if used >= c["max_uses_per_company"]:
            raise HTTPException(400, "You have already used this coupon")
    if c.get("discount_percent"):
        discount = int(round(body.amount_paise * c["discount_percent"] / 100))
    else:
        discount = int(c.get("discount_paise") or 0)
    discount = min(discount, body.amount_paise)  # cap to amount
    return {"code": c["code"], "discount_paise": discount,
            "final_paise": body.amount_paise - discount,
            "discount_percent": c.get("discount_percent"),
            "description": c.get("description", "")}


async def _redeem_coupon(coupon_code: str, company_id: str, subscription_id: Optional[str],
                        amount_paise: int, context: str) -> int:
    """Atomically increment coupon.used_count + create redemption row. Returns discount_paise."""
    c = await db.coupons.find_one_and_update(
        {"code": coupon_code.upper(), "is_active": True,
         "$or": [{"max_uses": None}, {"$expr": {"$lt": ["$used_count", "$max_uses"]}}]},
        {"$inc": {"used_count": 1}}, return_document=True)
    if not c:
        raise HTTPException(400, "Coupon is not valid or is exhausted")
    if c.get("discount_percent"):
        discount = int(round(amount_paise * c["discount_percent"] / 100))
    else:
        discount = int(c.get("discount_paise") or 0)
    discount = min(discount, amount_paise)
    await db.coupon_redemptions.insert_one({
        "id": new_id(), "coupon_id": c["id"], "coupon_code": c["code"],
        "company_id": company_id, "subscription_id": subscription_id,
        "context": context, "amount_paise": amount_paise, "discount_paise": discount,
        "created_at": iso(now_utc()),
    })
    return discount


# ─────────── Subscriptions ───────────
class SubscribeIn(BaseModel):
    plan_code: str
    billing_cycle: str = "monthly"  # "monthly" | "annual"
    coupon_code: Optional[str] = None


@api.get("/subscriptions/current")
async def current_subscription(user: dict = Depends(current_user)):
    """Get the tenant's active subscription (returns None-shaped placeholder if none)."""
    if not user.get("company_id"):
        return {"subscription": None, "message": "Super Admin does not have a per-tenant subscription."}
    sub = await db.subscriptions.find_one({"company_id": user["company_id"], "status": "active"}, {"_id": 0})
    if not sub:
        return {"subscription": None, "plan": None}
    plan = await db.plans.find_one({"id": sub["plan_id"]}, {"_id": 0})
    return {"subscription": sub, "plan": plan}


@api.post("/subscriptions/subscribe")
async def subscribe(body: SubscribeIn, user: dict = Depends(require_roles("super_admin","admin"))):
    """Subscribe the tenant to a plan. Debits wallet by (plan price - coupon discount). Auto-renew ON."""
    if not user.get("company_id"):
        raise HTTPException(400, "Super Admin cannot subscribe. Use a Company Admin account.")
    if body.billing_cycle not in ("monthly", "annual"):
        raise HTTPException(400, "billing_cycle must be 'monthly' or 'annual'")
    plan = await db.plans.find_one({"code": body.plan_code, "is_active": True}, {"_id": 0})
    if not plan:
        raise HTTPException(404, "Plan not found or inactive")
    if plan.get("custom_pricing"):
        raise HTTPException(400, "Contact sales for Enterprise plan pricing")
    price_paise = plan["annual_paise"] if body.billing_cycle == "annual" else plan["monthly_paise"]
    if price_paise <= 0:
        raise HTTPException(400, "Plan has no price configured")
    # Preview coupon discount (does NOT increment used_count yet — we redeem only after wallet debit succeeds
    # to avoid over-counting when wallet fails)
    discount_paise = 0
    if body.coupon_code:
        preview = await validate_coupon(  # reuses public validator, raises 400/404 with clear msg
            CouponValidateIn(code=body.coupon_code, amount_paise=price_paise,
                             context="subscription", plan_code=body.plan_code), user=user)
        discount_paise = int(preview.get("discount_paise") or 0)
    final_paise = price_paise - discount_paise

    # Debit wallet
    ok = await _debit_wallet(user["company_id"], final_paise,
                             {"reason": "subscription", "plan": body.plan_code, "cycle": body.billing_cycle,
                              "coupon": body.coupon_code, "discount_paise": discount_paise})
    if not ok:
        raise HTTPException(402, f"Insufficient wallet balance. Need ₹{final_paise / 100:.2f} — recharge first.")

    # Debit succeeded → now atomically consume the coupon
    if body.coupon_code:
        try:
            await _redeem_coupon(body.coupon_code, user["company_id"], None,
                                 price_paise, "subscription")
        except HTTPException:
            # Rare race: coupon exhausted between validate and redeem — refund the wallet
            await db.wallets.update_one({"company_id": user["company_id"]},
                                        {"$inc": {"balance_paise": final_paise},
                                         "$set": {"updated_at": iso(now_utc())}})
            await db.wallet_transactions.insert_one({
                "id": new_id(), "company_id": user["company_id"], "type": "credit",
                "amount_paise": final_paise, "meta": {"reason": "subscription_coupon_race_refund"},
                "created_at": iso(now_utc()),
            })
            raise

    # Cancel existing active sub (if any)
    await db.subscriptions.update_many(
        {"company_id": user["company_id"], "status": "active"},
        {"$set": {"status": "replaced", "replaced_at": iso(now_utc())}})

    period_days = 365 if body.billing_cycle == "annual" else 30
    sub_id = new_id()
    now = now_utc()
    expires = now + timedelta(days=period_days)
    sub_doc = {
        "id": sub_id, "company_id": user["company_id"], "plan_id": plan["id"],
        "plan_code": plan["code"], "plan_name": plan["name"],
        "billing_cycle": body.billing_cycle, "status": "active", "auto_renew": True,
        "price_paise": price_paise, "coupon_code": body.coupon_code, "discount_paise": discount_paise,
        "final_paise": final_paise, "message_credits_monthly": plan.get("message_credits_monthly", 0),
        "started_at": iso(now), "expires_at": iso(expires),
        "created_by": user["email"], "created_at": iso(now),
    }
    await db.subscriptions.insert_one(sub_doc)
    await audit("subscribed", "subscription", sub_id, user,
                {"plan": body.plan_code, "cycle": body.billing_cycle, "amount_paise": final_paise})

    # Generate invoice
    invoice = await _generate_invoice(user["company_id"], "subscription", sub_id,
                                       price_paise, discount_paise, body.coupon_code,
                                       description=f"{plan['name']} plan ({body.billing_cycle})",
                                       user=user)
    sub_doc.pop("_id", None)
    return {"subscription": sub_doc, "invoice": invoice}


@api.post("/subscriptions/cancel")
async def cancel_subscription(user: dict = Depends(require_roles("super_admin","admin"))):
    """Cancel the current active subscription (does NOT refund; stays active till expires_at)."""
    if not user.get("company_id"):
        raise HTTPException(400, "SA has no subscription to cancel.")
    res = await db.subscriptions.update_one(
        {"company_id": user["company_id"], "status": "active"},
        {"$set": {"auto_renew": False, "cancelled_at": iso(now_utc()), "cancelled_by": user["email"]}})
    if res.matched_count == 0:
        raise HTTPException(404, "No active subscription")
    await audit("subscription_cancelled", "subscription", user["company_id"], user)
    return {"ok": True, "message": "Auto-renew disabled. Subscription remains active until expiry."}


# ─────────── GST Invoicing ───────────
GST_RATE_PCT = int(os.environ.get("GST_RATE_PCT", "18"))
PLATFORM_GST_STATE = (os.environ.get("PLATFORM_GST_STATE") or "MH").upper()  # Maharashtra


class CompanyBillingIn(BaseModel):
    gstin: Optional[str] = None
    billing_address: Optional[str] = None
    billing_state: Optional[str] = None  # 2-letter state code
    billing_email: Optional[str] = None


@api.get("/company/billing")
async def get_company_billing(user: dict = Depends(current_user)):
    """Fetch the tenant's GST/billing profile."""
    if not user.get("company_id"):
        return {"gstin": None, "billing_address": None, "billing_state": None}
    c = await db.companies.find_one({"id": user["company_id"]},
                                     {"_id": 0, "gstin": 1, "billing_address": 1, "billing_state": 1, "billing_email": 1, "admin_email": 1, "name": 1})
    return c or {}


@api.patch("/company/billing")
async def update_company_billing(body: CompanyBillingIn,
                                  user: dict = Depends(require_roles("super_admin","admin"))):
    if not user.get("company_id"):
        raise HTTPException(400, "SA has no company billing profile.")
    upd = {k: v for k, v in body.dict(exclude_unset=True).items() if v is not None}
    if not upd:
        raise HTTPException(400, "No fields to update")
    if "gstin" in upd and upd["gstin"]:
        # Basic GSTIN format: 15 chars, alphanum
        g = upd["gstin"].strip().upper()
        if len(g) != 15 or not g.isalnum():
            raise HTTPException(400, "Invalid GSTIN — must be 15 alphanumeric characters")
        upd["gstin"] = g
    if "billing_state" in upd and upd["billing_state"]:
        upd["billing_state"] = upd["billing_state"].strip().upper()
    await db.companies.update_one({"id": user["company_id"]}, {"$set": upd})
    await audit("company_billing_updated", "company", user["company_id"], user, {"fields": list(upd.keys())})
    return await get_company_billing(user)


async def _generate_invoice(company_id: str, kind: str, ref_id: Optional[str],
                            amount_paise: int, discount_paise: int, coupon_code: Optional[str],
                            description: str, user: dict) -> Dict[str, Any]:
    """Create a GST-compliant invoice row. Splits CGST/SGST for same-state, IGST for interstate."""
    company = await db.companies.find_one({"id": company_id}, {"_id": 0}) or {}
    same_state = (company.get("billing_state") or "").upper() == PLATFORM_GST_STATE
    subtotal = amount_paise - discount_paise
    # amount_paise here is the pre-tax total user is paying (tax-inclusive OR tax-exclusive?)
    # Convention: We treat plan price as TAX-EXCLUSIVE, so GST is added on top.
    tax_paise = int(round(subtotal * GST_RATE_PCT / 100))
    total_paise = subtotal + tax_paise
    if same_state:
        cgst_paise = tax_paise // 2
        sgst_paise = tax_paise - cgst_paise
        igst_paise = 0
    else:
        cgst_paise = 0
        sgst_paise = 0
        igst_paise = tax_paise
    # Sequential invoice number
    seq_row = await db.system_settings.find_one_and_update(
        {"key": "invoice_seq"}, {"$inc": {"value.n": 1}}, upsert=True, return_document=True)
    seq_n = ((seq_row or {}).get("value") or {}).get("n", 1)
    inv_year = datetime.now(timezone.utc).strftime("%Y")
    invoice_number = f"TZS/{inv_year}/{seq_n:06d}"
    doc = {
        "id": new_id(), "invoice_number": invoice_number,
        "company_id": company_id, "company_name": company.get("name"),
        "company_gstin": company.get("gstin"),
        "company_billing_address": company.get("billing_address"),
        "company_billing_state": company.get("billing_state"),
        "kind": kind, "ref_id": ref_id,
        "description": description,
        "amount_paise": amount_paise, "discount_paise": discount_paise, "coupon_code": coupon_code,
        "subtotal_paise": subtotal,
        "gst_rate_pct": GST_RATE_PCT,
        "cgst_paise": cgst_paise, "sgst_paise": sgst_paise, "igst_paise": igst_paise,
        "tax_paise": tax_paise, "total_paise": total_paise,
        "currency": "INR", "status": "paid",
        "issued_at": iso(now_utc()), "created_by": user.get("email"),
    }
    await db.invoices_v2.insert_one(doc)
    doc.pop("_id", None)
    return doc


@api.get("/invoices-v2")
async def list_invoices_v2(user: dict = Depends(require_roles("super_admin","admin")),
                            limit: int = 100):
    """New GST invoices (subscription + one-time). Legacy /invoices endpoint remains for usage aggregates."""
    q = cflt(user)
    docs = await db.invoices_v2.find(q, {"_id": 0}).sort("issued_at", -1).limit(min(500, limit)).to_list(limit)
    return docs


@api.get("/invoices-v2/{invoice_id}")
async def invoice_v2_detail(invoice_id: str, user: dict = Depends(require_roles("super_admin","admin"))):
    inv = await db.invoices_v2.find_one(cflt(user, {"id": invoice_id}), {"_id": 0})
    if not inv:
        raise HTTPException(404, "Invoice not found")
    return inv


@api.get("/invoices")
async def list_invoices(user: dict = Depends(require_roles("super_admin","admin"))):
    """Return monthly invoice summaries (last 6 months that have usage)."""
    markup_row = await db.system_settings.find_one({"key": "markup_pct"}, {"_id": 0})
    markup = (markup_row or {}).get("value", {}) or {}
    pipeline = [
        {"$match": cflt(user)},
        {"$group": {
            "_id": {"month": {"$substr": ["$created_at", 0, 7]}, "channel": "$channel"},
            "units": {"$sum": "$units"},
            "base": {"$sum": "$amount"},
        }},
        {"$sort": {"_id.month": -1}},
    ]
    rows = await db.usage_records.aggregate(pipeline).to_list(2000)
    by_month: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        m = r["_id"]["month"]; ch = r["_id"]["channel"]
        bm = by_month.setdefault(m, {"month": m, "channels": [], "base_total": 0, "billable_total": 0, "units_total": 0})
        mk = float(markup.get(ch, 0))
        billable = round(r["base"] * (1 + mk / 100.0), 2)
        bm["channels"].append({"channel": ch, "units": r["units"], "base": round(r["base"], 2), "markup_pct": mk, "billable": billable})
        bm["base_total"] = round(bm["base_total"] + r["base"], 2)
        bm["billable_total"] = round(bm["billable_total"] + billable, 2)
        bm["units_total"] += r["units"]
    invoices = sorted(by_month.values(), key=lambda x: x["month"], reverse=True)
    return {"invoices": invoices, "markup_pct": markup, "currency": "INR"}

@api.get("/invoices/{month}")
async def invoice_detail(month: str, user: dict = Depends(require_roles("super_admin","admin"))):
    """month = YYYY-MM"""
    markup_row = await db.system_settings.find_one({"key": "markup_pct"}, {"_id": 0})
    markup = (markup_row or {}).get("value", {}) or {}
    records = await db.usage_records.find(
        cflt(user, {"created_at": {"$regex": f"^{month}"}}), {"_id": 0}
    ).sort("created_at", -1).limit(2000).to_list(2000)
    by_ch: Dict[str, Dict[str, Any]] = {}
    for r in records:
        ch = r["channel"]
        bm = by_ch.setdefault(ch, {"channel": ch, "units": 0, "base": 0, "markup_pct": float(markup.get(ch, 0))})
        bm["units"] += r["units"]
        bm["base"] = round(bm["base"] + r["amount"], 2)
        bm["billable"] = round(bm["base"] * (1 + bm["markup_pct"] / 100.0), 2)
    return {
        "month": month,
        "channels": list(by_ch.values()),
        "base_total": round(sum(c["base"] for c in by_ch.values()), 2),
        "billable_total": round(sum(c["billable"] for c in by_ch.values()), 2),
        "units_total": sum(c["units"] for c in by_ch.values()),
        "currency": "INR",
        "record_count": len(records),
    }

# ───────────────────────── Messages CSV export ─────────────────────────
@api.get("/export/messages.csv")
async def export_messages_csv(channel: Optional[Channel] = None, status: Optional[str] = None,
                              user: dict = Depends(current_user)):
    from fastapi.responses import StreamingResponse
    flt: Dict[str, Any] = cflt(user)
    if channel: flt["channel"] = channel
    if status: flt["status"] = status

    async def row_generator():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["created_at", "channel", "direction", "contact_id", "body", "status", "provider_message_id", "campaign_id"])
        yield buf.getvalue()
        cursor = db.messages.find(flt, {"_id": 0}).sort("created_at", -1)
        async for m in cursor:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow([
                m.get("created_at",""), m.get("channel",""), m.get("direction",""),
                m.get("contact_id",""), (m.get("body","") or "")[:500],
                m.get("status",""), m.get("provider_message_id",""), m.get("campaign_id","") or "",
            ])
            yield buf.getvalue()

    return StreamingResponse(row_generator(), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=messages.csv"})

@api.get("/export/invoice/{month}.csv")
async def export_invoice_csv(month: str, user: dict = Depends(require_roles("super_admin","admin"))):
    from fastapi.responses import Response as FastResponse
    markup_row = await db.system_settings.find_one({"key": "markup_pct"}, {"_id": 0})
    markup = (markup_row or {}).get("value", {}) or {}
    records = await db.usage_records.find(
        cflt(user, {"created_at": {"$regex": f"^{month}"}}), {"_id": 0}
    ).sort("created_at", -1).limit(20000).to_list(20000)
    by_ch: Dict[str, Dict[str, Any]] = {}
    for r in records:
        ch = r["channel"]
        bm = by_ch.setdefault(ch, {"channel": ch, "units": 0, "base": 0, "markup_pct": float(markup.get(ch, 0))})
        bm["units"] += r["units"]
        bm["base"] = round(bm["base"] + r["amount"], 2)
        bm["billable"] = round(bm["base"] * (1 + bm["markup_pct"] / 100.0), 2)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([f"tezsandesh.digital Invoice — {month}"])
    w.writerow([])
    w.writerow(["channel", "units", "base_INR", "markup_pct", "billable_INR"])
    total_base, total_bill = 0, 0
    for c in by_ch.values():
        w.writerow([c["channel"], c["units"], f"{c['base']:.2f}", c["markup_pct"], f"{c['billable']:.2f}"])
        total_base += c["base"]; total_bill += c["billable"]
    w.writerow([])
    w.writerow(["TOTAL", "", f"{total_base:.2f}", "", f"{total_bill:.2f}"])
    return FastResponse(content=buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=invoice-{month}.csv"})

# ───────────────────────── Campaign scheduler loop ─────────────────────────
async def campaign_scheduler_loop():
    """Background task: every 30s, run any 'scheduled' campaigns whose schedule_at has passed."""
    log.info("campaign scheduler started")
    while True:
        try:
            scheduled = await db.campaigns.find({"status": "scheduled"}, {"_id": 0}).to_list(50)
            for c in scheduled:
                sat = c.get("schedule_at")
                if not sat:
                    continue
                try:
                    dt = datetime.fromisoformat(sat.replace("Z","+00:00"))
                except Exception:
                    continue
                if dt <= now_utc():
                    tpl = await db.templates.find_one({"id": c.get("template_id")}, {"_id": 0})
                    if not tpl:
                        await db.campaigns.update_one({"id": c["id"]}, {"$set": {"status": "failed", "error": "template missing"}})
                        await audit("campaign_failed", "campaign", c["id"], None, {"reason": "template missing"})
                        continue
                    audience = await resolve_audience({"company_id": c.get("company_id"), "role": "admin"}, c.get("list_ids", []) or [], c.get("contact_ids", []) or [])
                    await db.campaigns.update_one({"id": c["id"]}, {"$set": {"status": "running"}})
                    await audit("campaign_auto_started", "campaign", c["id"], None, {"name": c.get("name"), "audience_size": len(audience)})

                    async def safe_run(cid=c["id"], ch=c["channel"], t=tpl, aud=audience, comp=c.get("company_id")):
                        try:
                            await run_campaign(cid, ch, t, aud, {}, comp)
                        except Exception as e:
                            log.error(f"run_campaign crashed for {cid}: {e}")
                            await db.campaigns.update_one({"id": cid}, {"$set": {"status": "failed", "error": str(e)[:300]}})
                            await audit("campaign_failed", "campaign", cid, None, {"reason": str(e)[:300]})
                    asyncio.create_task(safe_run())
        except Exception as e:
            log.error(f"scheduler loop error: {e}")
        await asyncio.sleep(30)

# ───────────────────────── Mount ─────────────────────────
@api.get("/")
async def root():
    return {"name": "tezsandesh.digital API", "version": "1.0.0", "status": "ok"}


@app.websocket("/api/ws")
async def realtime_ws(ws: WebSocket, token: Optional[str] = Query(None)):
    """Realtime tenant-scoped feed. Auth resolution order:
      1) `?token=<JWT>` query param (legacy; still supported for tools)
      2) `access_token` httpOnly cookie (preferred, matches API auth)
    Broadcasts:
      - {type:"message_event", ...} on every emit_event()
      - {type:"inbound_message", ...} on new inbound WhatsApp message
      - {type:"wallet_debit"/"wallet_credit", balance_paise, ...}
    """
    tok = token or ws.cookies.get("access_token") or ""
    if not tok:
        await ws.close(code=4401)
        return
    try:
        payload = jwt.decode(tok, os.environ["JWT_SECRET"], algorithms=["HS256"])
    except Exception:
        await ws.close(code=4401)
        return
    user = await db.users.find_one({"id": payload.get("sub")}, {"_id": 0})
    if not user or payload.get("tv", 1) != user.get("token_version", 1):
        await ws.close(code=4401)
        return
    company_id = user.get("company_id") or "__platform__"
    await ws.accept()
    await ws_hub.register(company_id, ws)
    try:
        await ws.send_json({"type": "connected", "company_id": user.get("company_id"),
                            "role": user.get("role"), "server_time": iso(now_utc())})
        # Keep the socket alive; also receive pings from client.
        while True:
            try:
                msg = await asyncio.wait_for(ws.receive_text(), timeout=45.0)
                if msg == "ping":
                    await ws.send_json({"type": "pong", "server_time": iso(now_utc())})
            except asyncio.TimeoutError:
                # Server-side keepalive
                await ws.send_json({"type": "keepalive", "server_time": iso(now_utc())})
    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.warning(f"WebSocket error: {e}")
    finally:
        await ws_hub.unregister(company_id, ws)


app.include_router(api)

# ───────────────────────── Extended features (PDF bills, Notices, AI Voice) ──────────
from features import build_features_router
app.include_router(build_features_router(
    db=db, current_user=current_user, require_roles=require_roles,
    audit=audit, emit_event=emit_event, ADAPTERS=ADAPTERS, cflt=cflt,
    media_fs=media_fs, meta_wa=meta_wa,
    meta_wa_credentials=meta_wa_credentials, email_service=email_service,
))

# ───────────────────────── Tier-1 CPaaS parity features ──────────────────────────
from tier1 import build_tier1_router
_tier1_router = build_tier1_router(
    db=db, current_user=current_user, require_roles=require_roles,
    audit=audit, ADAPTERS=ADAPTERS, cflt=cflt,
    ws_hub=ws_hub, meta_wa=meta_wa, meta_wa_credentials=meta_wa_credentials,
)
app.include_router(_tier1_router)
# expose the webhook emitter so other modules can fan out events
emit_event_to_webhooks = _tier1_router.emit_event_to_webhooks

# ───────────────────────── Tier-2 differentiators (AI, Email domains, Journeys) ─
from tier2 import build_tier2_router
app.include_router(build_tier2_router(
    db=db, current_user=current_user, audit=audit, ADAPTERS=ADAPTERS, cflt=cflt,
))

# ───────────────────────── OTP v1 (multi-tenant WhatsApp OTP) ──────────
from otp_v1 import build_otp_router
def _wa_decrypt(doc):
    try: crypto.decrypt_dict(doc, WA_CFG_ENCRYPTED_FIELDS)
    except Exception: pass
    return doc
_otp_router = build_otp_router(
    db=db, current_user=current_user, require_roles=require_roles,
    audit=audit, cflt=cflt,
    get_wallet_fn=_get_or_create_wallet,
    debit_wallet_fn=_debit_wallet,
    razorpay_client_fn=_razorpay_client,
    decrypt_dict_fn=_wa_decrypt,
    meta_wa=meta_wa,
)
app.include_router(_otp_router)
# Expose OTP status/webhook hook for the Meta webhook to update delivered/read/failed on otp_requests
otp_v1_handle_status = getattr(_otp_router, "handle_meta_status", None)

# ───────────────────────── OTP Admin (Super Admin billing & tenant mgmt) ──────────
from otp_admin import build_otp_admin_router
app.include_router(build_otp_admin_router(
    db=db, current_user=current_user, require_roles=require_roles,
    audit=audit, cflt=cflt,
))

# ───────────────────────── WhatsApp client onboarding (Tech Provider) ──────────
# A client finishes Meta's hosted signup link -> Meta sends `account_update`
# (PARTNER_APP_INSTALLED / PARTNER_ADDED) to /api/webhook/whatsapp -> wa_onboarding.py fetches the
# client's token and numbers, subscribes + registers them, and attaches the
# account to a company (company_whatsapp_configs).
from wa_onboarding import build_wa_onboarding_router

async def _wa_platform_system_token() -> str:
    """Our own system user token: META_SYSTEM_TOKEN, else the platform's live
    Meta WhatsApp credentials (Provider Vault, then env)."""
    tok = (os.environ.get("META_SYSTEM_TOKEN") or "").strip()
    if tok:
        return tok
    try:
        creds = await meta_wa_credentials()
    except HTTPException:
        creds = None
    return crypto.decrypt((creds or {}).get("access_token") or "") or ""

_wa_onboarding_router = build_wa_onboarding_router(
    db=db, require_roles=require_roles, platform_only=platform_only,
    audit=audit, crypto=crypto, get_platform_token=_wa_platform_system_token,
    ws_hub=ws_hub, encrypted_fields=WA_CFG_ENCRYPTED_FIELDS,
)
app.include_router(_wa_onboarding_router)
app.add_event_handler("startup", _wa_onboarding_router.ensure_indexes)

# WhatsApp price per message by category: GET/PUT /api/settings/wa-pricing
app.include_router(build_wa_pricing_router(
    pricing=wa_pricing, current_user=current_user, platform_only=platform_only, audit=audit))

# Super Admin, one company: GET /api/companies/{id}/overview, POST /api/companies/{id}/admin-credentials
app.include_router(build_company_admin_router(
    db=db, platform_only=platform_only, audit=audit, hash_pw=hash_pw))
app.add_event_handler("startup", wa_pricing.ensure_indexes)
# Called by the Meta webhook above for `account_update` events
wa_onboarding_handle_account_update = _wa_onboarding_router.handle_account_update

# ───────────────────────── Chatbot module (configurable WhatsApp auto-reply) ──
# Registers /api/chatbots/* endpoints as a dedicated router.
# Execution engine is called from _meta_handle_inbound (see the hook near line 3295).
from chatbot import build_router as build_chatbot_router
app.include_router(build_chatbot_router(
    db=db, current_user=current_user, require_roles=require_roles, cflt=cflt,
    adapters=ADAPTERS,
    meta_wa_credentials=meta_wa_credentials,
    graph_post_message=meta_wa.graph_post_message,
    ws_hub=ws_hub,
    audit=audit,
))
