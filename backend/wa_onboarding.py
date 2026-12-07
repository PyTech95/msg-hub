"""
WHATSAPP CLIENT ONBOARDING (Tech Provider, Meta-hosted Embedded Signup link)
Wired into the main app via `build_wa_onboarding_router()` from server.py.

What it does
  A client opens Meta's hosted onboarding link and shares their WhatsApp
  Business Account (WABA) with our Meta app. Meta then sends our webhook an
  `account_update` event with `event = PARTNER_APP_INSTALLED` (what this app has
  received for every real signup) or `PARTNER_ADDED` (what Meta's hosted-signup
  guide names, and what coexistence signups send). From there this module:

    1. gets the client's business token   POST /{owner_business_id}/system_user_access_tokens
    2. reads the client's phone numbers   GET  /{waba_id}/phone_numbers
    3. subscribes our app to the WABA     POST /{waba_id}/subscribed_apps
    4. registers each number for Cloud API POST /{phone_number_id}/register
       (skipped for a number that is already on Cloud API or that is also live
       in the WhatsApp Business app, i.e. coexistence)
    5. stores the account (token and PIN encrypted) in `wa_onboarding_accounts`
    6. attaches it to a company by writing `company_whatsapp_configs` rows,
       which is what the rest of the app already sends and receives with.

Attaching to a company
  The webhook only carries Meta IDs, never our company id. A Company Admin
  therefore starts onboarding from WhatsApp Settings and types the number they
  are about to connect (an "intent"). When the account arrives and one of its
  numbers matches exactly one company's pending intent, it is attached
  automatically. Anything else stays "unassigned" for the Super Admin to assign.

Endpoints
  GET  /api/whatsapp/onboarding/config                      any admin
  POST /api/whatsapp/onboarding/intent                      company admin
  GET  /api/whatsapp/onboarding/status                      company admin
  GET  /api/whatsapp/onboarding/accounts                    platform super admin
  POST /api/whatsapp/onboarding/accounts                    platform super admin (manual trigger)
  POST /api/whatsapp/onboarding/accounts/{waba_id}/assign   platform super admin
  POST /api/whatsapp/onboarding/accounts/{waba_id}/retry    platform super admin

Environment
  META_EMBEDDED_SIGNUP_URL    hosted onboarding link copied from the App Dashboard
                              (optional when the frontend build already has
                              REACT_APP_META_EMBEDDED_SIGNUP_URL)
  FB_APP_SECRET               app secret (falls back to WHATSAPP_APP_SECRET)
  FB_APP_ID                   optional; when set, PARTNER_APP_INSTALLED events for
                              another app id are ignored
  META_SYSTEM_TOKEN           optional; otherwise the platform Meta WhatsApp token is used
  FB_GRAPH_VERSION            optional; falls back to GRAPH_API_VERSION, then v22.0
  WA_ONBOARDING_AUTO_ASSIGN   optional; set to "false" to make every assignment manual
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from pymongo import ReturnDocument

log = logging.getLogger("wa_onboarding")

GRAPH_BASE = "https://graph.facebook.com"
SIGNUP_URL_PREFIX = "https://business.facebook.com/messaging/whatsapp/onboard/"
SOURCE = "hosted_embedded_signup"
INTENT_TTL_HOURS = 24
PROCESSING_STALE_MINUTES = 10
DONE_STATUSES = ("unassigned", "assigned")
# account_update events that mean "a client has just shared an account with us".
# MM_LITE_TERMS_SIGNED also carries waba_info, but Meta repeats it for every
# account of the client's portfolio, so it is not a signup signal.
ONBOARDING_EVENTS = ("PARTNER_APP_INSTALLED", "PARTNER_ADDED")


# ═══════════════ Pydantic models (module-level for FastAPI + Pydantic v2) ═══════════════

class OnboardingIntentIn(BaseModel):
    phone: str = Field(min_length=6, max_length=24)


class OnboardingAssignIn(BaseModel):
    company_id: str = Field(min_length=1)


class OnboardingManualIn(BaseModel):
    waba_id: str = Field(min_length=1)
    owner_business_id: str = Field(min_length=1)


# ═══════════════ Small pure helpers ═══════════════

class OnboardingError(Exception):
    """A step failed. The message is safe to store and show; it never holds a token."""


class GraphError(OnboardingError):
    """Meta's Graph API returned an error."""


def _env(*names: str) -> str:
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


def app_secret() -> str:
    return _env("FB_APP_SECRET", "FACEBOOK_APP_SECRET", "WHATSAPP_APP_SECRET")


def app_id() -> str:
    return _env("FB_APP_ID", "FACEBOOK_APP_ID")


def graph_version() -> str:
    return _env("FB_GRAPH_VERSION", "GRAPH_API_VERSION") or "v22.0"


def signup_url() -> str:
    url = _env("META_EMBEDDED_SIGNUP_URL")
    return url if url.startswith(SIGNUP_URL_PREFIX) else ""


def auto_assign_enabled() -> bool:
    return _env("WA_ONBOARDING_AUTO_ASSIGN").lower() not in ("0", "false", "no", "off")


def digits_only(value: Optional[str]) -> str:
    return re.sub(r"\D", "", value or "")


def same_number(a: Optional[str], b: Optional[str]) -> bool:
    """True when two phone numbers are the same, with or without country code."""
    da, db_ = digits_only(a), digits_only(b)
    if not da or not db_:
        return False
    if da == db_:
        return True
    return len(da) >= 10 and len(db_) >= 10 and da[-10:] == db_[-10:]


def appsecret_proof(secret: str, token: str) -> str:
    """HMAC-SHA256 of the token, keyed with the app secret (hex)."""
    return hmac.new(secret.encode("utf-8"), token.encode("utf-8"), hashlib.sha256).hexdigest()


def signature_valid(secret: str, raw_body: bytes, signature_header: str) -> bool:
    """Strict X-Hub-Signature-256 check. Unlike the message webhook, a missing
    secret is a failure here: onboarding acts on the event, so it must be Meta's."""
    if not secret or not signature_header:
        return False
    sent = signature_header.split("=", 1)[1] if "=" in signature_header else signature_header
    expected = hmac.new(secret.encode("utf-8"), raw_body or b"", hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, sent)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class GraphClient:
    """Thin async wrapper over the Graph API. Tests pass their own object with
    the same `call` signature."""

    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout

    async def call(self, method: str, path: str, token: str, *,
                   form: Optional[Dict[str, str]] = None,
                   json: Optional[Dict[str, Any]] = None,
                   params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        url = f"{GRAPH_BASE}/{graph_version()}/{path}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.request(
                    method, url, headers={"Authorization": f"Bearer {token}"},
                    data=form, json=json, params=params)
        except httpx.HTTPError as e:
            raise GraphError(f"Could not reach Meta ({type(e).__name__})") from None
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("error")):
            err = (data or {}).get("error") or {}
            message = err.get("message") or f"HTTP {resp.status_code}"
            code = err.get("code")
            # error_user_msg is Meta's plain-language reason; "Invalid parameter" alone says nothing.
            detail = str(err.get("error_user_msg") or "").strip()
            if detail and detail != message:
                message = f"{message} ({detail})"
            raise GraphError(f"Meta error{f' {code}' if code else ''}: {message}")
        return data if isinstance(data, dict) else {}


# ═══════════════ Router factory ═══════════════

def build_wa_onboarding_router(
    *,
    db,
    require_roles: Callable[..., Any],
    platform_only: Callable[..., Any],
    audit: Callable[..., Awaitable[None]],
    crypto,
    get_platform_token: Callable[[], Awaitable[str]],
    ws_hub=None,
    graph: Optional[GraphClient] = None,
    encrypted_fields: Optional[List[str]] = None,
) -> APIRouter:
    router = APIRouter(prefix="/api")
    graph = graph or GraphClient()
    cfg_encrypted_fields = list(encrypted_fields or ["access_token", "app_secret"])

    # ─────────── views (never return tokens or PINs) ───────────

    def _public_account(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not doc:
            return None
        return {
            "id": doc.get("id"),
            "waba_id": doc.get("waba_id"),
            "owner_business_id": doc.get("owner_business_id"),
            "status": doc.get("status"),
            "company_id": doc.get("company_id"),
            "numbers": [
                {
                    "phone_number_id": n.get("phone_number_id"),
                    "display_phone_number": n.get("display_phone_number") or "",
                    "verified_name": n.get("verified_name") or "",
                    "quality_rating": n.get("quality_rating") or "",
                    "registered": bool(n.get("registered")),
                    "register_error": n.get("register_error") or "",
                    "pin_set": bool(n.get("two_step_pin")),
                    "on_business_app": bool(n.get("on_business_app")),
                }
                for n in (doc.get("numbers") or [])
            ],
            "webhook_subscribed": bool(doc.get("webhook_subscribed")),
            "subscribe_error": doc.get("subscribe_error") or "",
            "last_error": doc.get("last_error") or "",
            "token_set": bool(doc.get("access_token")),
            "source": doc.get("source") or SOURCE,
            "created_at": doc.get("created_at"),
            "updated_at": doc.get("updated_at"),
            "assigned_at": doc.get("assigned_at"),
            "assigned_by": doc.get("assigned_by"),
        }

    def _public_intent(doc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if not doc:
            return None
        return {
            "id": doc.get("id"),
            "phone": doc.get("phone"),
            "status": doc.get("status"),
            "created_at": doc.get("created_at"),
            "expires_at": doc.get("expires_at"),
            "matched_waba_id": doc.get("matched_waba_id"),
        }

    async def _get_account(waba_id: str) -> Optional[Dict[str, Any]]:
        return await db.wa_onboarding_accounts.find_one({"waba_id": waba_id}, {"_id": 0})

    # ─────────── the Graph steps ───────────

    async def _on_business_app(phone_number_id: str, business_token: str) -> bool:
        """True when Meta says the number is also live in the WhatsApp Business app."""
        try:
            info = await graph.call("GET", phone_number_id, business_token,
                                    params={"fields": "is_on_biz_app,platform_type"})
        except GraphError:
            return False  # field not available for this number: treat as a standard signup
        return bool(info.get("is_on_biz_app")) or str(info.get("platform_type") or "").upper() == "CLOUD_API"

    async def _run_graph_steps(waba_id: str, owner_business_id: str) -> Dict[str, Any]:
        system_token = (await get_platform_token() or "").strip()
        secret = app_secret()
        if not system_token:
            raise OnboardingError(
                "Platform system token is not configured. Set META_SYSTEM_TOKEN, or save "
                "live Meta WhatsApp credentials under Providers.")
        if not secret:
            raise OnboardingError("App secret is not configured. Set FB_APP_SECRET.")

        tok = await graph.call(
            "POST", f"{owner_business_id}/system_user_access_tokens", system_token,
            form={"appsecret_proof": appsecret_proof(secret, system_token), "fetch_only": "true"})
        business_token = (tok.get("access_token") or "").strip()
        if not business_token:
            raise OnboardingError("Meta did not return a business token for this client.")

        listed = (await graph.call("GET", f"{waba_id}/phone_numbers", business_token)).get("data") or []
        if not listed:
            raise OnboardingError("Meta returned no phone numbers for this WhatsApp account yet.")

        subscribed, subscribe_error = False, ""
        try:
            sub = await graph.call("POST", f"{waba_id}/subscribed_apps", business_token)
            subscribed = bool(sub.get("success"))
        except GraphError as e:
            subscribe_error = str(e)

        numbers: List[Dict[str, Any]] = []
        for n in listed:
            pnid = str(n.get("id") or "").strip()
            if not pnid:
                continue
            entry: Dict[str, Any] = {
                "phone_number_id": pnid,
                "display_phone_number": n.get("display_phone_number") or "",
                "verified_name": n.get("verified_name") or "",
                "quality_rating": n.get("quality_rating") or "",
                "platform_type": n.get("platform_type") or "",
                "registered": False,
            }
            if str(n.get("platform_type") or "").upper() == "CLOUD_API":
                entry["registered"] = True  # already on Cloud API; keep its existing PIN
            elif n.get("is_on_biz_app") or await _on_business_app(pnid, business_token):
                # Coexistence: the number stays live in the WhatsApp Business app and Meta
                # has already registered it. Registering it again would log the app out.
                entry["registered"] = True
                entry["on_business_app"] = True
            else:
                pin = f"{secrets.randbelow(10 ** 6):06d}"
                try:
                    await graph.call("POST", f"{pnid}/register", business_token,
                                     json={"messaging_product": "whatsapp", "pin": pin})
                    entry["registered"] = True
                    entry["two_step_pin"] = crypto.encrypt(pin)
                except GraphError as e:
                    entry["register_error"] = str(e)
            numbers.append(entry)
        if not numbers:
            raise OnboardingError("Meta returned phone numbers without ids.")
        return {
            "access_token": crypto.encrypt(business_token),
            "numbers": numbers,
            "webhook_subscribed": subscribed,
            "subscribe_error": subscribe_error,
        }

    # ─────────── attaching an account to a company ───────────

    async def _write_company_configs(account: Dict[str, Any], company_id: str, actor_email: str) -> List[str]:
        """Create or refresh the `company_whatsapp_configs` rows the app sends with."""
        now = _iso(_now())
        pnids = [n["phone_number_id"] for n in account.get("numbers") or []]
        primary = await db.company_whatsapp_configs.find_one(
            {"company_id": company_id, "is_primary": True},
            {"_id": 0, "phone_number_id": 1, "onboarded_via": 1})
        # A number the client has just connected through Meta becomes the company's
        # sender even when a hand-typed primary exists: those rows are usually stale
        # (wrong ids, deleted account). The old row is kept, only demoted.
        take_over = (bool(primary) and primary.get("onboarded_via") != SOURCE
                     and primary.get("phone_number_id") not in pnids)
        has_primary = bool(primary) and not take_over
        written: List[str] = []
        for n in account.get("numbers") or []:
            pnid = n["phone_number_id"]
            existing = await db.company_whatsapp_configs.find_one(
                {"company_id": company_id, "phone_number_id": pnid}, {"_id": 0})
            is_primary = bool(existing and existing.get("is_primary"))
            if not has_primary and not written:
                is_primary = True
            doc = {
                "company_id": company_id,
                "phone_number_id": pnid,
                "access_token": account.get("access_token") or "",
                "waba_id": account.get("waba_id") or "",
                "business_id": account.get("owner_business_id") or "",
                "display_phone_number": n.get("display_phone_number") or "",
                "verified_name": n.get("verified_name") or "",
                "quality_rating": n.get("quality_rating") or "",
                "graph_version": graph_version(),
                "is_active": True,
                "mock": False,
                "is_primary": is_primary,
                "verify_token": (existing or {}).get("verify_token") or f"tzs_{secrets.token_urlsafe(24)}",
                "onboarded_via": SOURCE,
                "last_synced_at": now,
                "updated_at": now,
                "updated_by": actor_email,
            }
            crypto.encrypt_dict(doc, cfg_encrypted_fields)  # no-op when already encrypted
            await db.company_whatsapp_configs.update_one(
                {"company_id": company_id, "phone_number_id": pnid},
                {"$set": doc,
                 "$setOnInsert": {"id": str(uuid.uuid4()), "created_at": now, "created_by": actor_email}},
                upsert=True)
            written.append(pnid)
        if take_over and written:
            await db.company_whatsapp_configs.update_many(
                {"company_id": company_id, "is_primary": True, "phone_number_id": {"$ne": written[0]}},
                {"$set": {"is_primary": False, "updated_at": now}})
        return written

    async def assign_account(waba_id: str, company_id: str, actor: Optional[dict] = None,
                             intent: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        account = await _get_account(waba_id)
        if not account:
            raise HTTPException(404, "WhatsApp account not found")
        if not account.get("access_token") or not account.get("numbers"):
            raise HTTPException(400, "This account has not finished onboarding. Retry it first.")
        company = await db.companies.find_one({"id": company_id}, {"_id": 0, "id": 1, "name": 1})
        if not company:
            raise HTTPException(404, "Company not found")

        pnids = [n["phone_number_id"] for n in account["numbers"]]
        previous = account.get("company_id")
        for pnid in pnids:
            clash = await db.company_whatsapp_configs.find_one(
                {"phone_number_id": pnid, "company_id": {"$nin": [company_id, previous]}},
                {"_id": 0, "company_id": 1})
            if clash:
                raise HTTPException(
                    409, f"Number {pnid} is already configured for another company. Remove it there first.")
        if previous and previous != company_id:
            # Moving the account: take the numbers away from the company that had them.
            await db.company_whatsapp_configs.delete_many(
                {"company_id": previous, "phone_number_id": {"$in": pnids}, "onboarded_via": SOURCE})

        actor_email = (actor or {}).get("email") or "system"
        written = await _write_company_configs(account, company_id, actor_email)
        now = _iso(_now())
        await db.wa_onboarding_accounts.update_one(
            {"waba_id": waba_id},
            {"$set": {"status": "assigned", "company_id": company_id, "assigned_at": now,
                      "assigned_by": actor_email, "updated_at": now, "last_error": ""}})
        if intent:
            await db.wa_onboarding_intents.update_one(
                {"id": intent["id"]},
                {"$set": {"status": "matched", "matched_waba_id": waba_id, "matched_at": now}})
        await audit("wa_onboarding_assigned", "wa_onboarding", waba_id, actor,
                    {"company_id": company_id, "phone_number_ids": written,
                     "auto": bool(intent), "moved_from": previous if previous != company_id else None})
        if ws_hub is not None:
            try:
                await ws_hub.broadcast(company_id, {
                    "type": "wa_onboarded", "waba_id": waba_id, "phone_number_ids": written})
            except Exception as e:  # realtime is best-effort
                log.warning("wa_onboarded broadcast failed: %s", e)
        return _public_account(await _get_account(waba_id))

    async def _find_matching_intent(numbers: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The one pending intent whose phone matches a number of this account.
        Two different companies matching is treated as no match."""
        if not auto_assign_enabled():
            return None
        pending = await db.wa_onboarding_intents.find(
            {"status": "pending", "expires_at": {"$gt": _iso(_now())}}, {"_id": 0}
        ).sort("created_at", -1).to_list(500)
        matches = [i for i in pending
                   if any(same_number(i.get("phone_digits"), n.get("display_phone_number")) for n in numbers)]
        companies = {i.get("company_id") for i in matches}
        if len(companies) == 1:
            return matches[0]
        if len(companies) > 1:
            log.warning("wa onboarding: %s companies claim the same number; leaving unassigned", len(companies))
        return None

    # ─────────── the onboarding job ───────────

    async def onboard_waba(waba_id: str, owner_business_id: str, *, force: bool = False,
                           actor: Optional[dict] = None) -> Optional[Dict[str, Any]]:
        """Run the whole onboarding for one WABA. Safe to call twice: a second call
        for an account that is done or in progress returns without calling Meta."""
        waba_id, owner_business_id = str(waba_id).strip(), str(owner_business_id).strip()
        if not waba_id or not owner_business_id:
            raise OnboardingError("waba_id and owner_business_id are required")
        now = _iso(_now())
        before = await db.wa_onboarding_accounts.find_one_and_update(
            {"waba_id": waba_id},
            {"$setOnInsert": {
                "id": str(uuid.uuid4()), "waba_id": waba_id, "owner_business_id": owner_business_id,
                "status": "processing", "source": SOURCE, "company_id": None,
                "created_at": now, "updated_at": now, "processing_started_at": now}},
            upsert=True, return_document=ReturnDocument.BEFORE)
        if before is not None:
            status = before.get("status")
            if not force:
                if status in DONE_STATUSES:
                    return _public_account(before)
                started = before.get("processing_started_at") or ""
                stale_before = _iso(_now() - timedelta(minutes=PROCESSING_STALE_MINUTES))
                if status == "processing" and started > stale_before:
                    return _public_account(before)
            await db.wa_onboarding_accounts.update_one(
                {"waba_id": waba_id},
                {"$set": {"status": "processing", "processing_started_at": now, "updated_at": now,
                          "owner_business_id": owner_business_id or before.get("owner_business_id")}})

        try:
            result = await _run_graph_steps(waba_id, owner_business_id)
        except OnboardingError as e:
            message = str(e)
        except Exception as e:  # never let a background job die silently
            log.exception("wa onboarding crashed for waba %s", waba_id)
            message = f"Unexpected error ({type(e).__name__})"
        else:
            message = ""
        if message:
            # A failed re-run must not disturb an account that is already attached.
            keep = before if (before and before.get("company_id") and before.get("access_token")) else None
            await db.wa_onboarding_accounts.update_one(
                {"waba_id": waba_id},
                {"$set": {"status": "assigned" if keep else "failed",
                          "last_error": message, "updated_at": _iso(_now())}})
            log.warning("wa onboarding failed for waba %s: %s", waba_id, message)
            await audit("wa_onboarding_failed", "wa_onboarding", waba_id, actor, {"error": message})
            return _public_account(await _get_account(waba_id))

        company_id = (before or {}).get("company_id")
        await db.wa_onboarding_accounts.update_one(
            {"waba_id": waba_id},
            {"$set": {**result, "status": "assigned" if company_id else "unassigned",
                      "last_error": "", "updated_at": _iso(_now())}})
        account = await _get_account(waba_id)
        await audit("wa_onboarding_completed", "wa_onboarding", waba_id, actor,
                    {"numbers": len(account["numbers"]), "subscribed": account["webhook_subscribed"]})

        if company_id:
            # Re-run on an attached account: refresh that company's rows with the new token.
            await _write_company_configs(account, company_id, (actor or {}).get("email") or "system")
            return _public_account(account)
        intent = await _find_matching_intent(account["numbers"])
        if intent:
            try:
                return await assign_account(waba_id, intent["company_id"], actor=None, intent=intent)
            except HTTPException as e:
                log.warning("wa onboarding auto-assign skipped for waba %s: %s", waba_id, e.detail)
        return _public_account(account)

    # asyncio only keeps weak references to tasks; hold them until they finish.
    background_tasks: set = set()

    async def _safe_onboard(waba_id: str, owner_business_id: str) -> None:
        try:
            await onboard_waba(waba_id, owner_business_id)
        except Exception:
            log.exception("wa onboarding background task failed for waba %s", waba_id)

    async def handle_account_update(value: Dict[str, Any], *, raw_body: bytes = b"",
                                    signature: str = "") -> Optional[str]:
        """Called by the Meta webhook for `field == "account_update"`.
        Starts onboarding in the background when a client has shared an account
        (see ONBOARDING_EVENTS) and returns the WABA id."""
        event = str((value or {}).get("event") or "").upper()
        if event not in ONBOARDING_EVENTS:
            return None
        if not signature_valid(app_secret(), raw_body, signature):
            log.warning("wa onboarding: %s ignored, webhook signature missing or invalid "
                        "(is FB_APP_SECRET set to this app's secret?)", event)
            return None
        info = (value or {}).get("waba_info") or {}
        waba_id = str(info.get("waba_id") or "").strip()
        owner_business_id = str(info.get("owner_business_id") or "").strip()
        if not waba_id or not owner_business_id:
            log.warning("wa onboarding: %s without waba_id/owner_business_id", event)
            return None
        partner_app = str(info.get("partner_app_id") or "").strip()
        if partner_app and app_id() and partner_app != app_id():
            log.info("wa onboarding: %s is for app %s, not ours; ignored", event, partner_app)
            return None
        log.info("wa onboarding: %s received for account %s", event, waba_id)
        task = asyncio.create_task(_safe_onboard(waba_id, owner_business_id))
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)
        return waba_id

    async def ensure_indexes() -> None:
        await db.wa_onboarding_accounts.create_index("waba_id", unique=True)
        await db.wa_onboarding_accounts.create_index([("status", 1), ("updated_at", -1)])
        await db.wa_onboarding_intents.create_index([("company_id", 1), ("created_at", -1)])
        await db.wa_onboarding_intents.create_index([("status", 1), ("expires_at", 1)])

    # ─────────── endpoints: company admin ───────────

    @router.get("/whatsapp/onboarding/config")
    async def onboarding_config(user: dict = Depends(require_roles("super_admin", "admin"))):
        """`enabled` means the backend can finish an onboarding. `signup_url` may be
        empty when the link is only set in the frontend build (REACT_APP_META_EMBEDDED_SIGNUP_URL)."""
        missing = []
        if not app_secret():
            missing.append("FB_APP_SECRET")
        if not (await get_platform_token() or "").strip():
            missing.append("platform Meta WhatsApp token")
        return {
            "enabled": not missing,
            "signup_url": signup_url(),
            "auto_assign": auto_assign_enabled(),
            "missing": missing if not user.get("company_id") else [],  # detail for platform staff only
        }

    @router.post("/whatsapp/onboarding/intent")
    async def create_intent(body: OnboardingIntentIn,
                            user: dict = Depends(require_roles("super_admin", "admin"))):
        company_id = user.get("company_id")
        if not company_id:
            raise HTTPException(400, "Start onboarding from a company account, not the Super Admin account.")
        if not app_secret() or not (await get_platform_token() or "").strip():
            raise HTTPException(503, "WhatsApp onboarding is not configured on this platform yet.")
        phone_digits = digits_only(body.phone)
        if not 8 <= len(phone_digits) <= 15:
            raise HTTPException(400, "Enter the WhatsApp number with country code, for example +91 98765 43210.")
        now = _now()
        await db.wa_onboarding_intents.update_many(
            {"company_id": company_id, "status": "pending"},
            {"$set": {"status": "replaced", "updated_at": _iso(now)}})
        intent = {
            "id": str(uuid.uuid4()), "company_id": company_id,
            "phone": body.phone.strip(), "phone_digits": phone_digits,
            "status": "pending", "created_at": _iso(now), "created_by": user.get("email"),
            "expires_at": _iso(now + timedelta(hours=INTENT_TTL_HOURS)),
        }
        await db.wa_onboarding_intents.insert_one(dict(intent))
        await audit("wa_onboarding_started", "wa_onboarding", intent["id"], user,
                    {"phone_last4": phone_digits[-4:]})
        return {"intent": _public_intent(intent), "signup_url": signup_url()}

    @router.get("/whatsapp/onboarding/status")
    async def onboarding_status(user: dict = Depends(require_roles("super_admin", "admin"))):
        company_id = user.get("company_id")
        if not company_id:
            raise HTTPException(400, "This status is per company. Use the accounts list as Super Admin.")
        intent = await db.wa_onboarding_intents.find_one(
            {"company_id": company_id}, {"_id": 0}, sort=[("created_at", -1)])
        if intent and intent.get("status") == "pending" and (intent.get("expires_at") or "") <= _iso(_now()):
            await db.wa_onboarding_intents.update_one({"id": intent["id"]}, {"$set": {"status": "expired"}})
            intent["status"] = "expired"
        rows = await db.company_whatsapp_configs.find(
            {"company_id": company_id, "onboarded_via": SOURCE}, {"_id": 0}
        ).sort("created_at", 1).to_list(50)
        numbers = [{
            "phone_number_id": r.get("phone_number_id"),
            "display_phone_number": r.get("display_phone_number") or "",
            "verified_name": r.get("verified_name") or "",
            "is_primary": bool(r.get("is_primary")),
            "is_active": r.get("is_active", True),
        } for r in rows]
        return {
            "intent": _public_intent(intent),
            "pending": bool(intent and intent.get("status") == "pending"),
            "connected": bool(numbers),
            "numbers": numbers,
        }

    # ─────────── endpoints: platform super admin ───────────

    @router.get("/whatsapp/onboarding/accounts")
    async def list_accounts(_: dict = Depends(platform_only("super_admin"))):
        docs = await db.wa_onboarding_accounts.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
        names: Dict[str, str] = {}
        company_ids = [d["company_id"] for d in docs if d.get("company_id")]
        if company_ids:
            comps = await db.companies.find(
                {"id": {"$in": company_ids}}, {"_id": 0, "id": 1, "name": 1}).to_list(500)
            names = {c["id"]: c.get("name") or "" for c in comps}
        out = []
        for d in docs:
            item = _public_account(d)
            item["company_name"] = names.get(d.get("company_id") or "", "")
            out.append(item)
        return out

    @router.post("/whatsapp/onboarding/accounts")
    async def add_account_manually(body: OnboardingManualIn,
                                   actor: dict = Depends(platform_only("super_admin"))):
        """For an account whose webhook event was missed: run onboarding from its ids."""
        try:
            return await onboard_waba(body.waba_id, body.owner_business_id, actor=actor)
        except OnboardingError as e:
            raise HTTPException(400, str(e))

    @router.post("/whatsapp/onboarding/accounts/{waba_id}/assign")
    async def assign_endpoint(waba_id: str, body: OnboardingAssignIn,
                              actor: dict = Depends(platform_only("super_admin"))):
        return await assign_account(waba_id, body.company_id, actor=actor)

    @router.post("/whatsapp/onboarding/accounts/{waba_id}/retry")
    async def retry_endpoint(waba_id: str, actor: dict = Depends(platform_only("super_admin"))):
        account = await _get_account(waba_id)
        if not account:
            raise HTTPException(404, "WhatsApp account not found")
        return await onboard_waba(waba_id, account.get("owner_business_id") or "", force=True, actor=actor)

    # Hooks for server.py and tests
    router.handle_account_update = handle_account_update
    router.onboard_waba = onboard_waba
    router.assign_account = assign_account
    router.ensure_indexes = ensure_indexes
    return router
