"""
OTP v1 — Multi-Tenant WhatsApp OTP API (Phase 1)
=================================================
Isolated router covering:
  • OTP Plans (super_admin CRUD)
  • Company Subscriptions (Razorpay checkout + verified activation)
  • Tenant WhatsApp validation (uses existing wa_configs; NEVER falls back to admin creds)
  • OTP API keys (ts_test_ / ts_live_ format, bcrypt-hashed, env-scoped)
  • Send/Verify OTP endpoints (real Meta send when creds present; explicit mock adapter otherwise)
  • Secure OTP storage (HMAC-SHA256 with per-request salt, constant-time compare)
  • Rate limits (Mongo sliding window per api-key/phone/company)
  • Idempotency (Idempotency-Key header)
  • Wallet + quota billing (deduct only after Meta accepts)
  • Overview + Logs
Live Meta verification is PENDING until tenant supplies AUTHENTICATION template + creds.
"""
from __future__ import annotations

import os, re, hmac, hashlib, secrets, uuid, logging, asyncio, json
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Literal

import bcrypt
import httpx
from fastapi import APIRouter, Depends, HTTPException, Header, Request
from pydantic import BaseModel, Field

log = logging.getLogger("otp_v1")

# ═══════════════ Module-level Pydantic models ═══════════════
class OtpPlanIn(BaseModel):
    name: str
    description: Optional[str] = None
    monthly_price_paise: int = Field(ge=0)
    included_otp_count: int = Field(ge=0)
    overage_price_paise: int = Field(ge=0)
    rate_limit_per_minute: int = 30
    rate_limit_per_hour: int = 500
    rate_limit_per_day: int = 5000
    maximum_api_keys: int = 1
    maximum_connected_numbers: int = 1
    log_retention_days: int = 7
    webhook_enabled: bool = False
    custom_callback_enabled: bool = False
    priority_support: bool = False
    status: Literal["active", "inactive", "archived"] = "active"


class OtpApiKeyIn(BaseModel):
    name: str
    environment: Literal["test", "live"] = "test"
    allowed_ips: List[str] = Field(default_factory=list)
    allowed_origins: List[str] = Field(default_factory=list)
    scopes: List[Literal["otp:send", "otp:verify", "otp:status", "otp:logs"]] = \
        Field(default_factory=lambda: ["otp:send", "otp:verify", "otp:status"])
    expires_at: Optional[str] = None


class OtpSendIn(BaseModel):
    to: str
    purpose: Optional[str] = "login"
    reference_id: Optional[str] = None
    expiry_seconds: int = Field(default=300, ge=60, le=600)
    callback_url: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None


class OtpVerifyIn(BaseModel):
    request_id: str
    to: str
    otp: str


class SubscriptionCheckoutIn(BaseModel):
    plan_id: str


class SubscriptionVerifyIn(BaseModel):
    plan_id: str
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


class TemplateSelectIn(BaseModel):
    template_id: Optional[str] = None
    name: Optional[str] = None
    language: Optional[str] = None


class OtpResendIn(BaseModel):
    request_id: str


class TemplateCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=512)
    language: str = "en_US"
    add_security_recommendation: bool = True
    code_expiration_minutes: int = Field(default=5, ge=1, le=90)


# ═══════════════ Router factory ═══════════════
def build_otp_router(*, db, current_user, require_roles, audit, cflt,
                     wa_credentials_fn=None, get_wallet_fn=None, debit_wallet_fn=None,
                     credit_wallet_fn=None, razorpay_client_fn=None,
                     encrypt_dict_fn=None, decrypt_dict_fn=None, meta_wa=None):
    router = APIRouter(prefix="/api")

    OTP_PEPPER = (os.environ.get("JWT_SECRET", "") + "otp-v1").encode()

    def _now() -> datetime: return datetime.now(timezone.utc)
    def _iso(dt: datetime) -> str: return dt.astimezone(timezone.utc).isoformat()
    def _new_id(prefix: str = "otp") -> str: return f"{prefix}_{uuid.uuid4().hex[:24]}"
    def _uuid() -> str: return str(uuid.uuid4())

    def _mask_phone(p: str) -> str:
        p = p or ""
        if len(p) < 6: return p
        return p[:3] + "****" + p[-3:]

    def _hash_otp(otp: str, salt: str) -> str:
        return hmac.new(OTP_PEPPER + salt.encode(), otp.encode(), hashlib.sha256).hexdigest()

    def _normalise_phone(p: str) -> str:
        p = re.sub(r"[\s\-()]", "", (p or "").strip())
        if not p: return ""
        if not p.startswith("+"): p = "+" + p
        if not re.match(r"^\+[1-9]\d{7,14}$", p): return ""
        return p

    def _secure_otp(length: int = 6) -> str:
        return "".join(str(secrets.randbelow(10)) for _ in range(length))

    async def _ensure_indexes():
        await db.otp_plans.create_index([("status", 1)])
        await db.otp_subscriptions.create_index([("company_id", 1)], unique=True)
        await db.otp_subscriptions.create_index([("status", 1), ("expires_at", 1)])
        await db.otp_api_keys.create_index([("key_prefix", 1)], unique=True)
        await db.otp_api_keys.create_index([("company_id", 1), ("environment", 1)])
        await db.otp_requests.create_index([("company_id", 1), ("created_at", -1)])
        await db.otp_requests.create_index([("company_id", 1), ("reference_id", 1)])
        await db.otp_requests.create_index([("meta_message_id", 1)])
        await db.otp_requests.create_index([("expires_at", 1)])
        await db.otp_idempotency.create_index([("company_id", 1), ("idempotency_key", 1)], unique=True)
        await db.otp_idempotency.create_index([("created_at", 1)], expireAfterSeconds=60 * 60 * 24)
        await db.otp_transactions.create_index([("company_id", 1), ("created_at", -1)])
        await db.otp_transactions.create_index([("request_id", 1), ("transaction_type", 1)], unique=True)
        await db.otp_usage_daily.create_index([("company_id", 1), ("date", 1)], unique=True)
        await db.otp_rate_events.create_index([("scope", 1), ("key", 1), ("created_at", -1)])
        await db.otp_rate_events.create_index([("created_at", 1)], expireAfterSeconds=60 * 60 * 25)

    asyncio.create_task(_ensure_indexes())

    # ═══════════════ API-key authentication (OTP scope) ═══════════════
    async def otp_api_auth(request: Request,
                           authorization: Optional[str] = Header(None),
                           x_api_key: Optional[str] = Header(None)) -> Dict[str, Any]:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        elif x_api_key:
            token = x_api_key.strip()
        if not token or not (token.startswith("ts_test_") or token.startswith("ts_live_")):
            raise HTTPException(401, detail={"code": "INVALID_API_KEY", "message": "Missing or malformed OTP API key"})
        parts = token.split("_", 3)  # ts, test|live, prefix_hex, secret
        if len(parts) != 4:
            raise HTTPException(401, detail={"code": "INVALID_API_KEY", "message": "Malformed OTP API key"})
        env, prefix_hex, secret_plain = parts[1], parts[2], parts[3]
        prefix = f"ts_{env}_{prefix_hex}"
        rec = await db.otp_api_keys.find_one({"key_prefix": prefix}, {"_id": 0})
        if not rec:
            raise HTTPException(401, detail={"code": "INVALID_API_KEY", "message": "Unknown OTP API key"})
        if rec.get("revoked_at"):
            raise HTTPException(401, detail={"code": "API_KEY_REVOKED", "message": "OTP API key revoked"})
        if rec.get("expires_at"):
            try:
                exp = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))
                if exp < _now():
                    raise HTTPException(401, detail={"code": "API_KEY_EXPIRED", "message": "OTP API key expired"})
            except HTTPException: raise
            except Exception: pass
        if not bcrypt.checkpw(secret_plain.encode(), rec["key_hash"].encode()):
            raise HTTPException(401, detail={"code": "INVALID_API_KEY", "message": "Invalid OTP API key secret"})
        # IP allowlist
        client_ip = request.client.host if request.client else ""
        if rec.get("allowed_ips"):
            if client_ip not in rec["allowed_ips"]:
                raise HTTPException(403, detail={"code": "IP_NOT_ALLOWED",
                                                 "message": f"IP {client_ip} is not allowlisted for this key"})
        # Origin allowlist (best-effort)
        if rec.get("allowed_origins"):
            origin = request.headers.get("origin", "")
            if origin and origin not in rec["allowed_origins"]:
                raise HTTPException(403, detail={"code": "ORIGIN_NOT_ALLOWED",
                                                 "message": "Origin not allowlisted"})
        await db.otp_api_keys.update_one({"id": rec["id"]},
                                         {"$set": {"last_used_at": _iso(_now())}})
        return {"api_key": rec, "environment": env, "client_ip": client_ip}

    # ═══════════════ Rate limiter (Mongo sliding window) ═══════════════
    async def _check_rate(scope: str, key: str, window_sec: int, max_events: int) -> Optional[int]:
        """Returns None if allowed, or retry_after seconds if blocked."""
        cutoff = _now() - timedelta(seconds=window_sec)
        count = await db.otp_rate_events.count_documents({
            "scope": scope, "key": key, "created_at": {"$gte": cutoff}
        })
        if count >= max_events:
            oldest = await db.otp_rate_events.find_one(
                {"scope": scope, "key": key, "created_at": {"$gte": cutoff}},
                sort=[("created_at", 1)],
            )
            retry_after = window_sec
            if oldest:
                oldest_ts = oldest["created_at"]
                if oldest_ts.tzinfo is None:
                    oldest_ts = oldest_ts.replace(tzinfo=timezone.utc)
                delta = (oldest_ts + timedelta(seconds=window_sec) - _now()).total_seconds()
                retry_after = max(1, int(delta))
            return retry_after
        return None

    async def _record_rate(scope: str, key: str):
        await db.otp_rate_events.insert_one({"scope": scope, "key": key, "created_at": _now()})

    # ═══════════════ Subscription resolution ═══════════════
    async def _resolve_active_subscription(company_id: Optional[str]) -> Dict[str, Any]:
        if not company_id:
            raise HTTPException(403, detail={"code": "SUBSCRIPTION_INACTIVE",
                                             "message": "API key is not bound to a company"})
        sub = await db.otp_subscriptions.find_one({"company_id": company_id}, {"_id": 0})
        if not sub:
            raise HTTPException(403, detail={"code": "SUBSCRIPTION_INACTIVE",
                                             "message": "No OTP subscription for this tenant"})
        if sub.get("status") not in ("active", "trial", "grace_period"):
            raise HTTPException(403, detail={"code": "SUBSCRIPTION_INACTIVE",
                                             "message": f"Subscription status: {sub.get('status')}"})
        # Expiry check
        if sub.get("expires_at"):
            try:
                exp = datetime.fromisoformat(sub["expires_at"].replace("Z", "+00:00"))
                if exp < _now() and sub.get("status") != "grace_period":
                    raise HTTPException(403, detail={"code": "SUBSCRIPTION_EXPIRED",
                                                     "message": "Subscription expired"})
            except HTTPException: raise
            except Exception: pass
        return sub

    async def _resolve_tenant_wa(company_id: str) -> Dict[str, Any]:
        """Load THIS tenant's active WhatsApp number config. Never fall back to admin creds."""
        cfg = await db.wa_configs.find_one(
            {"company_id": company_id, "is_active": {"$ne": False}},
            {"_id": 0}, sort=[("is_default", -1), ("created_at", -1)],
        )
        if not cfg or not cfg.get("access_token") or not cfg.get("phone_number_id"):
            raise HTTPException(400, detail={
                "code": "WHATSAPP_NOT_CONNECTED",
                "message": "Please connect your WhatsApp Business account before using the OTP API.",
            })
        # Decrypt tenant fields (access_token/app_secret encrypted)
        if decrypt_dict_fn:
            cfg = decrypt_dict_fn(cfg)
        return cfg

    async def _resolve_auth_template(company_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
        """Find an APPROVED AUTHENTICATION template for this tenant."""
        tpl = await db.wa_templates.find_one({
            "company_id": company_id,
            "category": {"$in": ["AUTHENTICATION", "authentication"]},
            "status": {"$in": ["APPROVED", "approved"]},
        }, {"_id": 0}, sort=[("is_default_otp", -1), ("updated_at", -1)])
        if not tpl:
            raise HTTPException(400, detail={
                "code": "OTP_TEMPLATE_NOT_APPROVED",
                "message": "Please create and approve a WhatsApp authentication template before using the OTP API.",
            })
        return tpl

    async def _bill(company_id: str, request_id: str, sub: Dict[str, Any],
                    plan: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """Deduct one OTP from included quota first, then from wallet at overage rate.
        Returns the ledger record. Raises if insufficient."""
        overage_paise = int((plan or {}).get("overage_price_paise", 25))
        remaining = int(sub.get("included_quota_remaining", 0))
        if remaining > 0:
            r = await db.otp_subscriptions.update_one(
                {"company_id": company_id, "included_quota_remaining": {"$gte": 1}},
                {"$inc": {"included_quota_remaining": -1, "included_quota_used": 1}},
            )
            if r.matched_count > 0:
                entry = {
                    "id": _uuid(), "company_id": company_id, "request_id": request_id,
                    "transaction_type": "otp_quota_debit",
                    "included_credit_delta": -1, "wallet_delta_paise": 0,
                    "price_paise": 0, "source": "otp_send", "created_at": _iso(_now()),
                }
                try: await db.otp_transactions.insert_one(entry)
                except Exception: pass  # unique constraint = duplicate charge blocked
                return entry
        # Wallet path
        if debit_wallet_fn:
            ok = await debit_wallet_fn(company_id, overage_paise,
                                       {"type": "otp_wallet_debit", "request_id": request_id})
            if not ok:
                raise HTTPException(402, detail={"code": "INSUFFICIENT_WALLET_BALANCE",
                                                 "message": "Insufficient wallet balance for OTP overage"})
        else:
            raise HTTPException(402, detail={"code": "INSUFFICIENT_OTP_CREDITS",
                                             "message": "Insufficient OTP credits and wallet unavailable"})
        entry = {
            "id": _uuid(), "company_id": company_id, "request_id": request_id,
            "transaction_type": "otp_wallet_debit",
            "included_credit_delta": 0, "wallet_delta_paise": -overage_paise,
            "price_paise": overage_paise, "source": "otp_send", "created_at": _iso(_now()),
        }
        try: await db.otp_transactions.insert_one(entry)
        except Exception: pass
        return entry

    async def _bump_usage(company_id: str):
        today = _now().date().isoformat()
        await db.otp_usage_daily.update_one(
            {"company_id": company_id, "date": today},
            {"$inc": {"count": 1}, "$setOnInsert": {"created_at": _iso(_now())}},
            upsert=True,
        )

    # ═══════════════ PLAN CRUD (super_admin) ═══════════════
    @router.get("/otp/plans")
    async def list_plans(user: dict = Depends(current_user)):
        # All logged-in users can browse plans
        return await db.otp_plans.find({}, {"_id": 0}).sort("monthly_price_paise", 1).to_list(50)

    @router.post("/otp/plans")
    async def create_plan(body: OtpPlanIn, user: dict = Depends(require_roles("super_admin"))):
        rec = {"id": _uuid(), **body.model_dump(),
               "created_at": _iso(_now()), "updated_at": _iso(_now())}
        await db.otp_plans.insert_one(rec)
        await audit("otp_plan_created", "otp_plan", rec["id"], user, {"name": body.name})
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.patch("/otp/plans/{pid}")
    async def update_plan(pid: str, body: OtpPlanIn, user: dict = Depends(require_roles("super_admin"))):
        r = await db.otp_plans.update_one({"id": pid},
                                          {"$set": {**body.model_dump(), "updated_at": _iso(_now())}})
        if r.matched_count == 0: raise HTTPException(404, "Plan not found")
        await audit("otp_plan_updated", "otp_plan", pid, user)
        return {"ok": True}

    @router.delete("/otp/plans/{pid}")
    async def archive_plan(pid: str, user: dict = Depends(require_roles("super_admin"))):
        await db.otp_plans.update_one({"id": pid}, {"$set": {"status": "archived",
                                                             "updated_at": _iso(_now())}})
        return {"ok": True}

    async def _seed_plans_if_empty():
        if await db.otp_plans.count_documents({}) == 0:
            defaults = [
                {"name": "OTP Starter", "monthly_price_paise": 49900, "included_otp_count": 1000,
                 "overage_price_paise": 25, "rate_limit_per_minute": 30,
                 "rate_limit_per_hour": 500, "rate_limit_per_day": 5000,
                 "maximum_api_keys": 1, "maximum_connected_numbers": 1, "log_retention_days": 7,
                 "webhook_enabled": False, "custom_callback_enabled": False, "priority_support": False,
                 "description": "1,000 included OTPs · 30/min · 1 API key · 1 number"},
                {"name": "OTP Growth", "monthly_price_paise": 149900, "included_otp_count": 5000,
                 "overage_price_paise": 20, "rate_limit_per_minute": 100,
                 "rate_limit_per_hour": 2000, "rate_limit_per_day": 20000,
                 "maximum_api_keys": 3, "maximum_connected_numbers": 2, "log_retention_days": 30,
                 "webhook_enabled": True, "custom_callback_enabled": True, "priority_support": False,
                 "description": "5,000 included OTPs · 100/min · 3 API keys · 2 numbers"},
                {"name": "OTP Pro", "monthly_price_paise": 499900, "included_otp_count": 20000,
                 "overage_price_paise": 15, "rate_limit_per_minute": 300,
                 "rate_limit_per_hour": 6000, "rate_limit_per_day": 60000,
                 "maximum_api_keys": 10, "maximum_connected_numbers": 5, "log_retention_days": 90,
                 "webhook_enabled": True, "custom_callback_enabled": True, "priority_support": True,
                 "description": "20,000 included OTPs · 300/min · 10 API keys · 5 numbers"},
            ]
            for p in defaults:
                p.update({"id": _uuid(), "status": "active",
                          "created_at": _iso(_now()), "updated_at": _iso(_now())})
            await db.otp_plans.insert_many(defaults)

    asyncio.create_task(_seed_plans_if_empty())

    # ═══════════════ SUBSCRIPTION (my-tenant) ═══════════════
    @router.get("/otp/subscription")
    async def my_subscription(user: dict = Depends(current_user)):
        if not user.get("company_id"):
            return None
        sub = await db.otp_subscriptions.find_one({"company_id": user["company_id"]}, {"_id": 0})
        if sub and sub.get("otp_plan_id"):
            plan = await db.otp_plans.find_one({"id": sub["otp_plan_id"]}, {"_id": 0})
            if plan: sub["plan"] = plan
        return sub

    @router.post("/otp/subscription/checkout")
    async def subscription_checkout(body: SubscriptionCheckoutIn, user: dict = Depends(current_user)):
        if not user.get("company_id"):
            raise HTTPException(400, "User has no company")
        plan = await db.otp_plans.find_one({"id": body.plan_id, "status": "active"}, {"_id": 0})
        if not plan:
            raise HTTPException(404, "Plan not found or inactive")
        client = razorpay_client_fn() if razorpay_client_fn else None
        if not client:
            raise HTTPException(503, "Razorpay is not configured on the server")
        order = client.order.create({
            "amount": plan["monthly_price_paise"],
            "currency": "INR",
            "notes": {"purpose": "otp_subscription", "company_id": user["company_id"],
                      "plan_id": plan["id"], "plan_name": plan["name"]},
        })
        await db.otp_orders.insert_one({
            "id": _uuid(), "company_id": user["company_id"], "plan_id": plan["id"],
            "razorpay_order_id": order["id"], "amount_paise": plan["monthly_price_paise"],
            "status": "created", "created_at": _iso(_now()),
        })
        await audit("otp_subscription_checkout", "otp_subscription", order["id"], user,
                    {"plan_id": plan["id"], "amount_paise": plan["monthly_price_paise"]})
        return {"order_id": order["id"], "amount_paise": plan["monthly_price_paise"],
                "currency": "INR", "key_id": os.environ.get("RAZORPAY_KEY_ID", ""),
                "plan_name": plan["name"]}

    @router.post("/otp/subscription/verify")
    async def subscription_verify(body: SubscriptionVerifyIn, user: dict = Depends(current_user)):
        """Verify the payment signature server-side, THEN activate. Do NOT activate from frontend alone."""
        key_secret = os.environ.get("RAZORPAY_KEY_SECRET", "")
        if not key_secret:
            raise HTTPException(503, "Razorpay is not configured on the server")
        expected = hmac.new(key_secret.encode(),
                            f"{body.razorpay_order_id}|{body.razorpay_payment_id}".encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, body.razorpay_signature):
            raise HTTPException(400, "Invalid signature")
        order = await db.otp_orders.find_one({"razorpay_order_id": body.razorpay_order_id,
                                              "company_id": user["company_id"]}, {"_id": 0})
        if not order:
            raise HTTPException(404, "Order not found for this tenant")
        # Idempotent activation
        if order.get("status") == "paid":
            sub = await db.otp_subscriptions.find_one({"company_id": user["company_id"]}, {"_id": 0})
            return {"ok": True, "already_activated": True, "subscription": sub}
        await db.otp_orders.update_one({"razorpay_order_id": body.razorpay_order_id},
                                       {"$set": {"status": "paid",
                                                 "razorpay_payment_id": body.razorpay_payment_id,
                                                 "paid_at": _iso(_now())}})
        plan = await db.otp_plans.find_one({"id": body.plan_id}, {"_id": 0})
        if not plan:
            raise HTTPException(404, "Plan not found")
        started = _now()
        expires = started + timedelta(days=30)
        sub_doc = {
            "company_id": user["company_id"],
            "otp_plan_id": plan["id"],
            "status": "active",
            "started_at": _iso(started),
            "renewal_at": _iso(expires),
            "expires_at": _iso(expires),
            "included_quota_total": plan["included_otp_count"],
            "included_quota_used": 0,
            "included_quota_remaining": plan["included_otp_count"],
            "auto_renew": True,
            "cancelled_at": None,
            "grace_period_until": None,
            "created_at": _iso(_now()), "updated_at": _iso(_now()),
        }
        await db.otp_subscriptions.update_one(
            {"company_id": user["company_id"]},
            {"$set": sub_doc}, upsert=True,
        )
        await db.otp_transactions.insert_one({
            "id": _uuid(), "company_id": user["company_id"], "request_id": body.razorpay_order_id,
            "transaction_type": "subscription_purchase",
            "included_credit_delta": plan["included_otp_count"], "wallet_delta_paise": 0,
            "price_paise": plan["monthly_price_paise"], "source": "razorpay",
            "meta_message_id": body.razorpay_payment_id,
            "created_at": _iso(_now()),
        })
        await audit("otp_subscription_activated", "otp_subscription", body.razorpay_order_id, user,
                    {"plan_id": plan["id"], "amount_paise": plan["monthly_price_paise"]})
        return {"ok": True, "activated": True, "subscription": sub_doc}

    # ═══════════════ API KEYS (tenant) ═══════════════
    @router.get("/otp/keys")
    async def list_keys(user: dict = Depends(current_user)):
        return await db.otp_api_keys.find(cflt(user), {"_id": 0, "key_hash": 0}) \
            .sort("created_at", -1).to_list(200)

    @router.post("/otp/keys")
    async def create_key(body: OtpApiKeyIn, user: dict = Depends(current_user)):
        # Enforce max keys per plan
        sub = await db.otp_subscriptions.find_one({"company_id": user.get("company_id")}, {"_id": 0})
        max_keys = 1
        if sub:
            plan = await db.otp_plans.find_one({"id": sub.get("otp_plan_id")}, {"_id": 0})
            if plan: max_keys = plan.get("maximum_api_keys", 1)
        existing = await db.otp_api_keys.count_documents({**cflt(user), "revoked_at": None})
        if existing >= max_keys:
            raise HTTPException(400, f"Plan limit reached: max {max_keys} active OTP API keys")
        prefix_hex = secrets.token_hex(6)
        prefix = f"ts_{body.environment}_{prefix_hex}"
        secret_plain = secrets.token_urlsafe(32)
        hashed = bcrypt.hashpw(secret_plain.encode(), bcrypt.gensalt()).decode()
        rec = {
            "id": _uuid(),
            "company_id": user.get("company_id"),
            "name": body.name,
            "environment": body.environment,
            "key_prefix": prefix,
            "key_hash": hashed,
            "scopes": body.scopes,
            "allowed_ips": body.allowed_ips,
            "allowed_origins": body.allowed_origins,
            "expires_at": body.expires_at,
            "revoked_at": None,
            "last_used_at": None,
            "created_by": user["id"],
            "created_at": _iso(_now()),
        }
        await db.otp_api_keys.insert_one(rec)
        await audit("otp_api_key_created", "otp_api_key", rec["id"], user,
                    {"name": body.name, "env": body.environment})
        # Return full key ONCE
        return {"id": rec["id"], "name": body.name, "environment": body.environment,
                "key_prefix": prefix, "scopes": body.scopes,
                "full_key": f"{prefix}_{secret_plain}",
                "warning": "Copy this key now. For security, it will not be displayed again.",
                "created_at": rec["created_at"]}

    @router.delete("/otp/keys/{kid}")
    async def revoke_key(kid: str, user: dict = Depends(current_user)):
        r = await db.otp_api_keys.update_one(
            {"id": kid, **cflt(user), "revoked_at": None},
            {"$set": {"revoked_at": _iso(_now())}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "Key not found or already revoked")
        await audit("otp_api_key_revoked", "otp_api_key", kid, user)
        return {"ok": True}

    # ═══════════════ SEND OTP ═══════════════
    @router.post("/v1/otp/send")
    async def otp_send(body: OtpSendIn, request: Request,
                       idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key"),
                       ctx: Dict[str, Any] = Depends(otp_api_auth)):
        api_key = ctx["api_key"]
        env = ctx["environment"]
        company_id = api_key.get("company_id")
        if "otp:send" not in (api_key.get("scopes") or []):
            raise HTTPException(403, detail={"code": "INVALID_API_KEY",
                                             "message": "Key does not have otp:send scope"})

        # Idempotency check (short-circuit early, no billing)
        if idempotency_key:
            prior = await db.otp_idempotency.find_one(
                {"company_id": company_id, "idempotency_key": idempotency_key}, {"_id": 0})
            if prior:
                return prior["response"]

        # Normalise phone
        to = _normalise_phone(body.to)
        if not to:
            raise HTTPException(400, detail={"code": "INVALID_PHONE_NUMBER",
                                             "message": "to must be E.164 (e.g., +919876543210)"})

        # Subscription check — suspend/activate must block ALL envs (test + live)
        sub = None
        if env == "live":
            sub = await _resolve_active_subscription(company_id)
        else:
            sub = await db.otp_subscriptions.find_one({"company_id": company_id}, {"_id": 0}) or {
                "included_quota_remaining": 10000, "included_quota_used": 0, "status": "active"
            }
            # Explicitly block suspended tenants even in test mode
            if (sub.get("status") or "").lower() == "suspended":
                raise HTTPException(403, detail={
                    "code": "SUBSCRIPTION_INACTIVE",
                    "message": "OTP service is suspended for this tenant"})

        # Plan for rate limits
        plan = None
        if sub and sub.get("otp_plan_id"):
            plan = await db.otp_plans.find_one({"id": sub["otp_plan_id"]}, {"_id": 0})
        rl_min = (plan or {}).get("rate_limit_per_minute", 30)
        rl_hour = (plan or {}).get("rate_limit_per_hour", 500)
        rl_day = (plan or {}).get("rate_limit_per_day", 5000)

        # Rate limits — by API key
        for scope_name, key_str, window, cap in [
            ("otp_key_min",  api_key["id"], 60,      rl_min),
            ("otp_key_hour", api_key["id"], 3600,    rl_hour),
            ("otp_key_day",  api_key["id"], 86400,   rl_day),
            ("otp_phone_min",  to, 60,   1),
            ("otp_phone_hour", to, 3600, 5),
            ("otp_phone_day",  to, 86400, 10),
        ]:
            retry = await _check_rate(scope_name, key_str, window, cap)
            if retry:
                raise HTTPException(429, detail={"code": "RATE_LIMITED",
                                                 "message": "Too many OTP requests. Please try again later.",
                                                 "retry_after": retry})

        # Tenant WhatsApp validation (no fallback)
        try:
            wa = await _resolve_tenant_wa(company_id)
            tpl = await _resolve_auth_template(company_id, wa)
        except HTTPException:
            raise

        # Generate OTP
        otp = _secure_otp(6)
        salt = secrets.token_hex(16)
        otp_hash = _hash_otp(otp, salt)
        request_id = _new_id("otp")
        created = _now()
        expires = created + timedelta(seconds=body.expiry_seconds)

        # Build Meta interactive payload (AUTHENTICATION template)
        payload = {
            "messaging_product": "whatsapp",
            "to": to.lstrip("+"),
            "type": "template",
            "template": {
                "name": tpl.get("name"),
                "language": {"code": (tpl.get("language") or "en_US")},
                "components": [
                    {"type": "body", "parameters": [{"type": "text", "text": otp}]},
                    {"type": "button", "sub_type": "url", "index": "0",
                     "parameters": [{"type": "text", "text": otp}]},
                ],
            },
        }

        mode = "mock"
        meta_message_id = None
        failure = None
        # Live mode requires access_token + phone_number_id ON THE TENANT config
        if env == "live" and wa.get("access_token") and wa.get("phone_number_id"):
            graph = wa.get("graph_version") or "v22.0"
            url = f"https://graph.facebook.com/{graph}/{wa['phone_number_id']}/messages"
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    r = await client.post(url, json=payload,
                                          headers={"Authorization": f"Bearer {wa['access_token']}",
                                                   "Content-Type": "application/json"})
                    d = r.json()
                    if r.status_code == 200 and d.get("messages"):
                        meta_message_id = d["messages"][0].get("id")
                        mode = "live"
                    else:
                        err = (d or {}).get("error") or {}
                        failure = {"code": err.get("code"), "subcode": err.get("error_subcode"),
                                   "message": err.get("message"), "fbtrace": err.get("fbtrace_id")}
            except Exception as e:
                failure = {"message": str(e)[:200]}
            if failure:
                raise HTTPException(502, detail={"code": "META_SEND_FAILED",
                                                 "message": failure.get("message", "Meta send failed"),
                                                 "provider": failure})
        else:
            # Test-env or missing live creds → mock (never uses admin creds)
            meta_message_id = f"mock_{secrets.token_hex(8)}"

        # Persist OTP request (hash only)
        rec = {
            "id": request_id, "company_id": company_id, "api_key_id": api_key["id"],
            "environment": env,
            "phone_number_id": wa.get("phone_number_id"),
            "waba_id": wa.get("waba_id"),
            "template_name": tpl.get("name"),
            "template_language": tpl.get("language") or "en_US",
            "to": to, "masked_to": _mask_phone(to),
            "purpose": body.purpose or "login",
            "reference_id": body.reference_id,
            "otp_hash": otp_hash, "otp_salt": salt,
            "status": "sent" if meta_message_id else "created",
            "meta_message_id": meta_message_id,
            "expires_at": _iso(expires),
            "attempts": 0, "max_attempts": 5, "resend_count": 0,
            "verified": False, "verified_at": None, "invalidated_at": None,
            "callback_url": body.callback_url,
            "metadata": body.metadata or {},
            "mode": mode,
            "created_at": _iso(created), "updated_at": _iso(created),
            "sent_at": _iso(created) if meta_message_id else None,
            "delivered_at": None, "read_at": None, "failed_at": None,
            "failure_code": None, "failure_reason": None,
        }
        await db.otp_requests.insert_one(rec)

        # Record rate windows (only after Meta accepted / mock accepted)
        for scope_name, key_str in [
            ("otp_key_min", api_key["id"]), ("otp_key_hour", api_key["id"]), ("otp_key_day", api_key["id"]),
            ("otp_phone_min", to), ("otp_phone_hour", to), ("otp_phone_day", to),
        ]:
            await _record_rate(scope_name, key_str)

        # Bill only in live env after Meta accepted (mock does not deduct)
        remaining_credits = sub.get("included_quota_remaining", 0)
        wallet_balance = None
        if env == "live":
            await _bill(company_id, request_id, sub, plan)
            sub2 = await db.otp_subscriptions.find_one({"company_id": company_id}, {"_id": 0}) or {}
            remaining_credits = sub2.get("included_quota_remaining", 0)
            if get_wallet_fn:
                try:
                    w = await get_wallet_fn(company_id)
                    wallet_balance = w.get("balance_paise")
                except Exception: pass
            await _bump_usage(company_id)

        resp = {
            "success": True,
            "request_id": request_id,
            "status": "accepted",
            "expires_in": body.expiry_seconds,
            "mode": mode,
            "remaining_included_credits": remaining_credits,
            "wallet_balance_paise": wallet_balance,
        }
        if idempotency_key:
            try:
                await db.otp_idempotency.insert_one({
                    "company_id": company_id, "idempotency_key": idempotency_key,
                    "response": resp, "created_at": _now(),
                })
            except Exception:
                # Race: another concurrent call inserted. Return the stored response.
                prior = await db.otp_idempotency.find_one(
                    {"company_id": company_id, "idempotency_key": idempotency_key}, {"_id": 0})
                if prior: return prior["response"]
        return resp

    # ═══════════════ VERIFY OTP ═══════════════
    @router.post("/v1/otp/verify")
    async def otp_verify(body: OtpVerifyIn, ctx: Dict[str, Any] = Depends(otp_api_auth)):
        api_key = ctx["api_key"]
        company_id = api_key.get("company_id")
        if "otp:verify" not in (api_key.get("scopes") or []):
            raise HTTPException(403, detail={"code": "INVALID_API_KEY",
                                             "message": "Key does not have otp:verify scope"})
        to = _normalise_phone(body.to)
        rec = await db.otp_requests.find_one({"id": body.request_id, "company_id": company_id}, {"_id": 0})
        if not rec:
            raise HTTPException(404, detail={"code": "OTP_NOT_FOUND", "message": "OTP request not found"})
        if rec["to"] != to:
            raise HTTPException(400, detail={"code": "INVALID_OTP",
                                             "message": "Recipient does not match request"})
        if rec.get("invalidated_at"):
            raise HTTPException(400, detail={"code": "OTP_INVALIDATED",
                                             "message": "This OTP was invalidated"})
        if rec.get("verified"):
            raise HTTPException(400, detail={"code": "OTP_ALREADY_USED",
                                             "message": "This verification code has already been used."})
        try:
            exp = datetime.fromisoformat(rec["expires_at"].replace("Z", "+00:00"))
            if exp < _now():
                raise HTTPException(400, detail={"code": "OTP_EXPIRED",
                                                 "message": "The verification code has expired."})
        except HTTPException: raise
        except Exception: pass
        if rec.get("attempts", 0) >= rec.get("max_attempts", 5):
            raise HTTPException(400, detail={"code": "OTP_ATTEMPTS_EXCEEDED",
                                             "message": "Maximum verification attempts exceeded."})

        expected_hash = _hash_otp(body.otp.strip(), rec.get("otp_salt", ""))
        if not hmac.compare_digest(expected_hash, rec.get("otp_hash", "")):
            await db.otp_requests.update_one(
                {"id": rec["id"]},
                {"$inc": {"attempts": 1}, "$set": {"updated_at": _iso(_now())}},
            )
            attempts_remaining = max(0, rec.get("max_attempts", 5) - rec.get("attempts", 0) - 1)
            return {"success": False, "code": "INVALID_OTP",
                    "message": "The verification code is invalid.",
                    "attempts_remaining": attempts_remaining}

        await db.otp_requests.update_one(
            {"id": rec["id"]},
            {"$set": {"verified": True, "verified_at": _iso(_now()),
                      "status": "verified", "updated_at": _iso(_now())},
             "$inc": {"attempts": 1}},
        )
        return {"success": True, "verified": True,
                "request_id": rec["id"], "reference_id": rec.get("reference_id"),
                "verified_at": _iso(_now())}

    # ═══════════════ LOGS + OVERVIEW ═══════════════
    @router.get("/otp/logs")
    async def logs(user: dict = Depends(current_user), limit: int = 100, status: Optional[str] = None):
        flt = cflt(user)
        if status: flt["status"] = status
        recs = await db.otp_requests.find(flt, {"_id": 0, "otp_hash": 0, "otp_salt": 0}) \
            .sort("created_at", -1).limit(limit).to_list(limit)
        # Mask phone for anyone below admin
        for r in recs:
            if user.get("role") not in ("super_admin", "admin"):
                r["to"] = r.get("masked_to") or r.get("to")
        return recs

    @router.get("/otp/overview")
    async def overview(user: dict = Depends(current_user)):
        cid = user.get("company_id")
        if not cid: return {}
        sub = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0})
        plan = None
        if sub and sub.get("otp_plan_id"):
            plan = await db.otp_plans.find_one({"id": sub["otp_plan_id"]}, {"_id": 0})
        today = _now().date().isoformat()
        month_start = _now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        today_count = await db.otp_requests.count_documents({"company_id": cid, "created_at": {"$gte": _iso(_now().replace(hour=0, minute=0, second=0, microsecond=0))}})
        month_count = await db.otp_requests.count_documents({"company_id": cid, "created_at": {"$gte": _iso(month_start)}})
        total = await db.otp_requests.count_documents({"company_id": cid})
        verified = await db.otp_requests.count_documents({"company_id": cid, "verified": True})
        failed = await db.otp_requests.count_documents({"company_id": cid, "status": "failed"})
        # Last-14-days volume
        volume = []
        for d in range(13, -1, -1):
            day = (_now() - timedelta(days=d)).date().isoformat()
            row = await db.otp_usage_daily.find_one({"company_id": cid, "date": day}, {"_id": 0, "count": 1})
            volume.append({"date": day, "count": (row or {}).get("count", 0)})
        keys_active = await db.otp_api_keys.count_documents({"company_id": cid, "revoked_at": None})
        return {
            "subscription": sub, "plan": plan,
            "kpis": {
                "today": today_count, "month": month_count,
                "total": total, "verified": verified, "failed": failed,
                "verify_rate": round(100.0 * verified / total, 1) if total else 0.0,
                "active_keys": keys_active,
            },
            "volume_14d": volume,
            "live_verification_status": "PENDING — awaiting tenant Meta credentials + approved AUTHENTICATION template",
        }

    # ═══════════════ Phase 2: Overview + Setup Checklist ═══════════════
    @router.get("/otp/setup")
    async def setup_checklist(user: dict = Depends(current_user)):
        cid = user.get("company_id")
        if not cid:
            return {"steps": [], "ready": False}
        wa = await db.wa_configs.find_one({"company_id": cid, "is_active": {"$ne": False}}, {"_id": 0})
        wa_connected = bool(wa and wa.get("access_token") and wa.get("phone_number_id"))
        tpl = await db.wa_templates.find_one({
            "company_id": cid,
            "category": {"$in": ["AUTHENTICATION", "authentication"]},
            "status": {"$in": ["APPROVED", "approved"]},
        }, {"_id": 0, "name": 1, "language": 1})
        tpl_ready = bool(tpl)
        sub = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0})
        sub_active = bool(sub and sub.get("status") == "active")
        keys_active = await db.otp_api_keys.count_documents({"company_id": cid, "revoked_at": None})
        wallet = await db.wallets.find_one({"company_id": cid}, {"_id": 0})
        return {
            "steps": [
                {"key": "whatsapp", "label": "Connect WhatsApp Business", "done": wa_connected,
                 "hint": "Complete WhatsApp Embedded Signup or add credentials in WhatsApp Setup.",
                 "action_path": "/whatsapp-settings"},
                {"key": "template", "label": "Approve an Authentication template", "done": tpl_ready,
                 "hint": "Create a WhatsApp Authentication template and wait for Meta approval.",
                 "action_path": "/otp/templates",
                 "value": tpl.get("name") if tpl else None},
                {"key": "subscription", "label": "Activate an OTP plan", "done": sub_active,
                 "hint": "Purchase an OTP plan or contact your admin.",
                 "action_path": "/otp/plans"},
                {"key": "keys", "label": "Create an API key", "done": keys_active > 0,
                 "hint": "Generate a Test API key to send your first OTP.",
                 "action_path": "/otp/keys"},
            ],
            "ready": wa_connected and tpl_ready and sub_active and keys_active > 0,
            "wallet_balance_paise": (wallet or {}).get("balance_paise", 0),
        }

    # ═══════════════ Phase 2: Authentication Templates management ═══════════════
    @router.get("/otp/templates")
    async def list_auth_templates(user: dict = Depends(current_user), sync: bool = False):
        """List AUTHENTICATION templates for this tenant. Optionally sync from Meta first."""
        cid = user.get("company_id")
        if not cid:
            return {"templates": [], "active_template": None}
        if sync and meta_wa:
            await _sync_templates_from_meta(cid)
        rows = await db.wa_templates.find({
            "company_id": cid,
            "category": {"$in": ["AUTHENTICATION", "authentication"]},
        }, {"_id": 0}).sort("updated_at", -1).to_list(200)
        active = await db.wa_templates.find_one({
            "company_id": cid, "is_default_otp": True,
            "category": {"$in": ["AUTHENTICATION", "authentication"]},
        }, {"_id": 0})
        return {"templates": rows, "active_template": active}

    async def _sync_templates_from_meta(company_id: str) -> Dict[str, Any]:
        """Pull AUTHENTICATION templates from Meta for this tenant and persist to wa_templates."""
        cfg = await db.wa_configs.find_one(
            {"company_id": company_id, "is_active": {"$ne": False}}, {"_id": 0},
            sort=[("is_default", -1), ("created_at", -1)],
        )
        if not cfg:
            return {"synced": 0, "error": "No WhatsApp configuration for this tenant"}
        if decrypt_dict_fn: cfg = decrypt_dict_fn(cfg)
        if not (cfg.get("access_token") and cfg.get("waba_id")):
            return {"synced": 0, "error": "WhatsApp is not fully configured (need waba_id + access_token)"}
        if not meta_wa:
            return {"synced": 0, "error": "Meta adapter unavailable"}
        try:
            result = await meta_wa.list_message_templates(
                cfg["access_token"], cfg["waba_id"],
                graph_version=cfg.get("graph_version") or "v22.0", limit=200,
            )
        except Exception as e:
            return {"synced": 0, "error": f"Meta fetch failed: {str(e)[:200]}"}
        if not result.get("ok"):
            return {"synced": 0, "error": result.get("error") or "Meta returned error"}
        synced = 0
        for t in result.get("templates") or []:
            cat = (t.get("category") or "").upper()
            if cat != "AUTHENTICATION":
                continue
            doc = {
                "company_id": company_id,
                "name": t.get("name"), "language": t.get("language"),
                "category": cat, "status": (t.get("status") or "").upper(),
                "components": t.get("components") or [],
                "rejected_reason": t.get("rejected_reason"),
                "quality_score": (t.get("quality_score") or {}).get("score"),
                "synced_at": _iso(_now()), "updated_at": _iso(_now()),
            }
            await db.wa_templates.update_one(
                {"company_id": company_id, "name": t.get("name"), "language": t.get("language")},
                {"$set": doc, "$setOnInsert": {"id": _uuid(), "created_at": _iso(_now())}},
                upsert=True,
            )
            synced += 1
        # Auto-set first APPROVED as default if none set
        existing_default = await db.wa_templates.find_one({
            "company_id": company_id, "is_default_otp": True,
            "category": {"$in": ["AUTHENTICATION", "authentication"]},
        })
        if not existing_default:
            first_approved = await db.wa_templates.find_one({
                "company_id": company_id,
                "category": {"$in": ["AUTHENTICATION", "authentication"]},
                "status": {"$in": ["APPROVED", "approved"]},
            }, sort=[("updated_at", -1)])
            if first_approved:
                await db.wa_templates.update_one(
                    {"_id": first_approved["_id"]}, {"$set": {"is_default_otp": True}})
        return {"synced": synced}

    @router.post("/otp/templates/sync")
    async def sync_templates(user: dict = Depends(current_user)):
        cid = user.get("company_id")
        if not cid: raise HTTPException(400, "User has no company")
        return await _sync_templates_from_meta(cid)

    @router.post("/otp/templates")
    async def create_auth_template(body: TemplateCreateIn, user: dict = Depends(current_user)):
        cid = user.get("company_id")
        if not cid: raise HTTPException(400, "User has no company")
        cfg = await db.wa_configs.find_one({"company_id": cid, "is_active": {"$ne": False}}, {"_id": 0})
        if not cfg:
            raise HTTPException(400, detail={"code": "WHATSAPP_NOT_CONNECTED",
                                             "message": "Connect WhatsApp Business first"})
        if decrypt_dict_fn: cfg = decrypt_dict_fn(cfg)
        if not (cfg.get("access_token") and cfg.get("waba_id")):
            raise HTTPException(400, detail={"code": "WHATSAPP_INCOMPLETE",
                                             "message": "WhatsApp config missing access_token or waba_id"})
        # Build Meta AUTHENTICATION template payload
        name = re.sub(r"[^a-z0-9_]", "_", body.name.lower())[:512]
        payload_components = [
            {
                "type": "BODY",
                "add_security_recommendation": body.add_security_recommendation,
            },
            {
                "type": "FOOTER",
                "code_expiration_minutes": body.code_expiration_minutes,
            },
            {
                "type": "BUTTONS",
                "buttons": [{"type": "OTP", "otp_type": "COPY_CODE", "text": "Copy code"}],
            },
        ]
        graph = cfg.get("graph_version") or "v22.0"
        url = f"https://graph.facebook.com/{graph}/{cfg['waba_id']}/message_templates"
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                r = await client.post(url, json={
                    "name": name, "category": "AUTHENTICATION",
                    "language": body.language, "components": payload_components,
                }, headers={"Authorization": f"Bearer {cfg['access_token']}",
                            "Content-Type": "application/json"})
                d = r.json()
        except Exception as e:
            raise HTTPException(502, detail={"code": "META_TEMPLATE_CREATE_FAILED",
                                             "message": f"Meta API error: {str(e)[:200]}"})
        if r.status_code >= 300:
            err = (d or {}).get("error") or {}
            raise HTTPException(400, detail={"code": "META_TEMPLATE_CREATE_FAILED",
                                             "message": err.get("message") or "Meta rejected template",
                                             "provider": err})
        doc = {
            "id": _uuid(), "company_id": cid, "name": name, "language": body.language,
            "category": "AUTHENTICATION", "status": (d.get("status") or "PENDING").upper(),
            "meta_template_id": d.get("id"),
            "components": payload_components,
            "code_expiration_minutes": body.code_expiration_minutes,
            "add_security_recommendation": body.add_security_recommendation,
            "created_at": _iso(_now()), "updated_at": _iso(_now()),
        }
        await db.wa_templates.update_one(
            {"company_id": cid, "name": name, "language": body.language},
            {"$set": doc}, upsert=True,
        )
        await audit("otp_template_created", "wa_template", doc["id"], user,
                    {"name": name, "language": body.language})
        return doc

    @router.post("/otp/templates/select")
    async def select_active_template(body: TemplateSelectIn, user: dict = Depends(current_user)):
        cid = user.get("company_id")
        if not cid: raise HTTPException(400, "User has no company")
        flt = {"company_id": cid,
               "category": {"$in": ["AUTHENTICATION", "authentication"]}}
        if body.template_id: flt["id"] = body.template_id
        if body.name: flt["name"] = body.name
        if body.language: flt["language"] = body.language
        tpl = await db.wa_templates.find_one(flt, {"_id": 0})
        if not tpl:
            raise HTTPException(404, "Template not found")
        if (tpl.get("status") or "").upper() != "APPROVED":
            raise HTTPException(400, "Only APPROVED templates can be selected")
        await db.wa_templates.update_many(
            {"company_id": cid, "category": {"$in": ["AUTHENTICATION", "authentication"]}},
            {"$set": {"is_default_otp": False}},
        )
        await db.wa_templates.update_one(
            {"company_id": cid, "id": tpl["id"]}, {"$set": {"is_default_otp": True}})
        await audit("otp_template_selected", "wa_template", tpl["id"], user, {"name": tpl.get("name")})
        return {"ok": True, "active": tpl["name"]}

    @router.delete("/otp/templates/{tpl_id}")
    async def delete_auth_template(tpl_id: str, user: dict = Depends(current_user)):
        cid = user.get("company_id")
        tpl = await db.wa_templates.find_one({"id": tpl_id, "company_id": cid}, {"_id": 0})
        if not tpl: raise HTTPException(404, "Template not found")
        # Best-effort remove from Meta if we have creds
        cfg = await db.wa_configs.find_one({"company_id": cid, "is_active": {"$ne": False}}, {"_id": 0})
        if cfg and decrypt_dict_fn: cfg = decrypt_dict_fn(cfg)
        if cfg and cfg.get("access_token") and cfg.get("waba_id"):
            try:
                graph = cfg.get("graph_version") or "v22.0"
                url = f"https://graph.facebook.com/{graph}/{cfg['waba_id']}/message_templates"
                async with httpx.AsyncClient(timeout=15.0) as client:
                    await client.delete(url,
                                        params={"name": tpl["name"]},
                                        headers={"Authorization": f"Bearer {cfg['access_token']}"})
            except Exception:
                pass
        await db.wa_templates.delete_one({"id": tpl_id, "company_id": cid})
        await audit("otp_template_deleted", "wa_template", tpl_id, user, {"name": tpl.get("name")})
        return {"ok": True}

    # ═══════════════ Phase 2: OTP Status API ═══════════════
    @router.get("/v1/otp/status/{request_id}")
    async def otp_status(request_id: str, ctx: Dict[str, Any] = Depends(otp_api_auth)):
        api_key = ctx["api_key"]
        company_id = api_key.get("company_id")
        if "otp:status" not in (api_key.get("scopes") or []):
            raise HTTPException(403, detail={"code": "INVALID_API_KEY",
                                             "message": "Key does not have otp:status scope"})
        rec = await db.otp_requests.find_one({"id": request_id, "company_id": company_id},
                                              {"_id": 0, "otp_hash": 0, "otp_salt": 0})
        if not rec:
            raise HTTPException(404, detail={"code": "OTP_NOT_FOUND",
                                             "message": "Request not found for this tenant"})
        # Never leak the raw phone unless admin — for API key auth, we return masked_to
        return {
            "request_id": rec["id"],
            "reference_id": rec.get("reference_id"),
            "to": rec.get("masked_to") or _mask_phone(rec.get("to") or ""),
            "purpose": rec.get("purpose"),
            "template_name": rec.get("template_name"),
            "environment": rec.get("environment"),
            "status": rec.get("status"),
            "verified": rec.get("verified", False),
            "attempts": rec.get("attempts", 0),
            "max_attempts": rec.get("max_attempts", 5),
            "attempts_remaining": max(0, rec.get("max_attempts", 5) - rec.get("attempts", 0)),
            "resend_count": rec.get("resend_count", 0),
            "created_at": rec.get("created_at"),
            "sent_at": rec.get("sent_at"),
            "delivered_at": rec.get("delivered_at"),
            "read_at": rec.get("read_at"),
            "failed_at": rec.get("failed_at"),
            "verified_at": rec.get("verified_at"),
            "expires_at": rec.get("expires_at"),
            "failure_code": rec.get("failure_code"),
            "failure_reason": rec.get("failure_reason"),
            "meta_message_id": rec.get("meta_message_id"),
            "mode": rec.get("mode"),
        }

    # ═══════════════ Phase 2: OTP Resend API ═══════════════
    @router.post("/v1/otp/resend")
    async def otp_resend(body: OtpResendIn, ctx: Dict[str, Any] = Depends(otp_api_auth)):
        api_key = ctx["api_key"]
        env = ctx["environment"]
        company_id = api_key.get("company_id")
        if "otp:send" not in (api_key.get("scopes") or []):
            raise HTTPException(403, detail={"code": "INVALID_API_KEY",
                                             "message": "Key does not have otp:send scope"})
        rec = await db.otp_requests.find_one({"id": body.request_id, "company_id": company_id},
                                              {"_id": 0})
        if not rec:
            raise HTTPException(404, detail={"code": "OTP_NOT_FOUND",
                                             "message": "OTP request not found"})
        if rec.get("verified"):
            raise HTTPException(400, detail={"code": "OTP_ALREADY_USED",
                                             "message": "Cannot resend a verified OTP"})
        if rec.get("resend_count", 0) >= 3:
            raise HTTPException(429, detail={"code": "RESEND_LIMIT_EXCEEDED",
                                             "message": "Maximum resends reached"})
        to = rec.get("to")
        # Rate-limit resend by phone: 1/min
        retry = await _check_rate("otp_resend", to, 60, 1)
        if retry:
            raise HTTPException(429, detail={"code": "RATE_LIMITED",
                                             "message": "Please wait before resending",
                                             "retry_after": retry})
        # Reuse tenant creds + template
        wa = await _resolve_tenant_wa(company_id)
        tpl = await _resolve_auth_template(company_id, wa)
        # Generate NEW OTP (best security practice — invalidate old code)
        otp = _secure_otp(6)
        salt = secrets.token_hex(16)
        otp_hash = _hash_otp(otp, salt)
        expires = _now() + timedelta(seconds=300)
        payload = {
            "messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "template",
            "template": {"name": tpl.get("name"),
                         "language": {"code": tpl.get("language") or "en_US"},
                         "components": [
                             {"type": "body", "parameters": [{"type": "text", "text": otp}]},
                             {"type": "button", "sub_type": "url", "index": "0",
                              "parameters": [{"type": "text", "text": otp}]},
                         ]},
        }
        mode = "mock"
        meta_message_id = f"mock_{secrets.token_hex(8)}"
        if env == "live" and wa.get("access_token") and wa.get("phone_number_id"):
            graph = wa.get("graph_version") or "v22.0"
            url = f"https://graph.facebook.com/{graph}/{wa['phone_number_id']}/messages"
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    r = await client.post(url, json=payload,
                                          headers={"Authorization": f"Bearer {wa['access_token']}",
                                                   "Content-Type": "application/json"})
                    d = r.json()
                    if r.status_code == 200 and d.get("messages"):
                        meta_message_id = d["messages"][0].get("id")
                        mode = "live"
                    else:
                        err = (d or {}).get("error") or {}
                        raise HTTPException(502, detail={"code": "META_SEND_FAILED",
                                                         "message": err.get("message") or "Meta send failed",
                                                         "provider": err})
            except HTTPException: raise
            except Exception as e:
                raise HTTPException(502, detail={"code": "META_SEND_FAILED",
                                                 "message": str(e)[:200]})
        await db.otp_requests.update_one({"id": rec["id"]}, {"$set": {
            "otp_hash": otp_hash, "otp_salt": salt,
            "expires_at": _iso(expires), "attempts": 0,
            "meta_message_id": meta_message_id, "mode": mode,
            "status": "sent" if meta_message_id else "created",
            "updated_at": _iso(_now()),
        }, "$inc": {"resend_count": 1}})
        await _record_rate("otp_resend", to)
        return {"success": True, "request_id": rec["id"], "resend_count": rec.get("resend_count", 0) + 1,
                "mode": mode, "expires_in": 300}

    # ═══════════════ Phase 2: Meta webhook status → otp_requests ═══════════════
    async def handle_meta_status(meta_message_id: str, raw_status: str,
                                  errors: Optional[List[Dict[str, Any]]] = None):
        """Called by Meta webhook to update otp_requests with delivered/read/failed timestamps.
        Also fires signed HMAC callback if the tenant configured one."""
        rec = await db.otp_requests.find_one({"meta_message_id": str(meta_message_id)}, {"_id": 0})
        if not rec:
            return
        upd: Dict[str, Any] = {"updated_at": _iso(_now())}
        status = raw_status.lower()
        if status == "sent" and not rec.get("sent_at"):
            upd["sent_at"] = _iso(_now())
        elif status == "delivered":
            upd["delivered_at"] = _iso(_now())
            upd["status"] = "delivered"
        elif status == "read":
            upd["read_at"] = _iso(_now())
            if rec.get("status") not in ("verified",):
                upd["status"] = "delivered"
        elif status == "failed":
            upd["failed_at"] = _iso(_now())
            upd["status"] = "failed"
            if errors:
                first = errors[0] if isinstance(errors, list) else errors
                upd["failure_code"] = str((first or {}).get("code") or "")
                upd["failure_reason"] = str((first or {}).get("title") or (first or {}).get("message") or "")
        await db.otp_requests.update_one({"id": rec["id"]}, {"$set": upd})
        # Signed callback (best-effort, async)
        if rec.get("callback_url"):
            asyncio.create_task(_fire_signed_callback(rec, status, upd, errors))

    router.handle_meta_status = handle_meta_status  # type: ignore[attr-defined]

    async def _fire_signed_callback(rec: Dict[str, Any], status: str,
                                    upd: Dict[str, Any], errors: Optional[List]):
        url = rec.get("callback_url")
        if not url: return
        payload = {
            "event": f"otp.{status}",
            "request_id": rec["id"],
            "reference_id": rec.get("reference_id"),
            "status": status,
            "meta_message_id": rec.get("meta_message_id"),
            "template_name": rec.get("template_name"),
            "environment": rec.get("environment"),
            "timestamp": _iso(_now()),
            "errors": errors or [],
        }
        body = json.dumps(payload, separators=(",", ":")).encode()
        # HMAC secret = key_prefix + PEPPER slice (deterministic per tenant/key)
        secret_seed = (rec.get("api_key_id") or rec["company_id"]).encode() + OTP_PEPPER[:8]
        sig = hmac.new(secret_seed, body, hashlib.sha256).hexdigest()
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                await client.post(url, content=body, headers={
                    "Content-Type": "application/json",
                    "X-TezSandesh-Otp-Event": f"otp.{status}",
                    "X-TezSandesh-Otp-Signature": f"t={int(_now().timestamp())}, v1={sig}",
                })
        except Exception as e:
            log.info(f"OTP callback delivery failed for {rec['id']}: {e}")

    # ═══════════════ Phase 2: Logs export CSV ═══════════════
    @router.get("/otp/logs.csv")
    async def logs_csv(user: dict = Depends(current_user), status: Optional[str] = None):
        import io as _io, csv as _csv
        flt = cflt(user)
        if status: flt["status"] = status
        recs = await db.otp_requests.find(flt, {"_id": 0, "otp_hash": 0, "otp_salt": 0}) \
            .sort("created_at", -1).limit(5000).to_list(5000)
        buf = _io.StringIO()
        w = _csv.writer(buf)
        w.writerow(["Request ID", "Reference", "Phone", "Purpose", "Template", "Env",
                    "Status", "Verified", "Meta Message ID", "Mode", "Created",
                    "Sent", "Delivered", "Read", "Failed", "Verified At", "Failure Code", "Failure Reason"])
        for r in recs:
            w.writerow([
                r.get("id"), r.get("reference_id") or "",
                r.get("to") if user.get("role") in ("super_admin", "admin") else r.get("masked_to"),
                r.get("purpose"), r.get("template_name"), r.get("environment"),
                r.get("status"), r.get("verified"), r.get("meta_message_id"), r.get("mode"),
                r.get("created_at"), r.get("sent_at"), r.get("delivered_at"), r.get("read_at"),
                r.get("failed_at"), r.get("verified_at"), r.get("failure_code"), r.get("failure_reason"),
            ])
        buf.seek(0)
        from fastapi.responses import StreamingResponse as _SR
        return _SR(iter([buf.getvalue()]), media_type="text/csv",
                   headers={"Content-Disposition": "attachment; filename=otp-logs.csv"})

    return router
