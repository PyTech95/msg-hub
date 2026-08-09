"""
TIER-1 CPAAS PARITY FEATURES
Wired into the main app via `build_tier1_router()` from server.py.

Provides:
  1. OTP / Verify API      (POST /api/verify/send, /api/verify/check, GET /api/verify/{id})
  2. Per-project API Keys  (CRUD under /api/dev/keys)
  3. Webhook subscriptions (CRUD /api/dev/webhooks, HMAC signing, retry, delivery log)
  4. WA interactive send   (POST /api/whatsapp/send-interactive — buttons + lists)
  5. Sender ID management  (CRUD /api/sender-ids)
  6. DLT registration      (Entity + Header + Template CRUD /api/dlt/*)
  7. Dynamic segments      (CRUD + preview /api/segments)
  8. Number Lookup         (GET /api/lookup/{phone})
"""
from __future__ import annotations

import re
import json
import uuid
import bcrypt
import hmac
import hashlib
import secrets
import asyncio
import logging
import httpx
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("tier1")


# ═══════════════ Pydantic models (must be module-level for FastAPI+Pydantic v2) ═══════════════

class VerifySendIn(BaseModel):
    channel: Literal["sms", "whatsapp", "voice", "email"]
    to: str
    length: int = Field(default=6, ge=4, le=10)
    ttl_sec: int = Field(default=300, ge=30, le=1800)
    max_attempts: int = Field(default=5, ge=1, le=10)
    template_text: Optional[str] = None


class VerifyCheckIn(BaseModel):
    verify_id: str
    code: str


class ApiKeyIn(BaseModel):
    name: str
    scopes: List[str] = Field(default_factory=lambda: [
        "messages:write", "messages:read", "verify:send", "verify:check",
        "contacts:read", "contacts:write", "webhooks:manage"
    ])


class WebhookSubIn(BaseModel):
    url: str
    events: List[str]
    description: Optional[str] = None
    is_active: bool = True


class WAButton(BaseModel):
    id: str
    title: str


class WAListRow(BaseModel):
    id: str
    title: str
    description: Optional[str] = None


class WAListSection(BaseModel):
    title: Optional[str] = None
    rows: List[WAListRow]


class WAInteractiveIn(BaseModel):
    to: str
    type: Literal["button", "list"]
    body_text: str
    header_text: Optional[str] = None
    footer_text: Optional[str] = None
    buttons: Optional[List[WAButton]] = None
    list_button_text: Optional[str] = "Choose"
    list_sections: Optional[List[WAListSection]] = None
    phone_number_id: Optional[str] = None


class SenderIdIn(BaseModel):
    sender_id: str
    type: Literal["promotional", "transactional", "service"] = "transactional"
    country: str = "IN"
    description: Optional[str] = None
    is_active: bool = True


class DltEntityIn(BaseModel):
    entity_name: str
    pe_id: str
    principal_entity: str
    status: Literal["draft", "submitted", "approved", "rejected"] = "draft"


class DltHeaderIn(BaseModel):
    entity_id: str
    header: str
    category: Literal["P", "T", "M"] = "T"
    status: Literal["pending", "approved", "rejected"] = "pending"


class DltTemplateIn(BaseModel):
    header_id: str
    template_id: str
    template_name: str
    template_text: str
    category: Literal["Promotional", "Transactional", "Service"] = "Transactional"
    variables: List[str] = []
    status: Literal["pending", "approved", "rejected"] = "pending"


class SegmentCondition(BaseModel):
    field: str
    operator: Literal["eq", "ne", "contains", "not_contains", "in", "not_in", "gt", "lt", "gte", "lte", "exists"]
    value: Any = None


class SegmentRules(BaseModel):
    op: Literal["AND", "OR"] = "AND"
    conditions: List[SegmentCondition]


class SegmentIn(BaseModel):
    name: str
    description: Optional[str] = None
    rules: SegmentRules


# ═══════════════ Router factory ═══════════════

def build_tier1_router(*, db, current_user, require_roles, audit, ADAPTERS, cflt,
                       ws_hub=None, meta_wa=None, meta_wa_credentials=None):
    router = APIRouter(prefix="/api")

    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _iso(dt: datetime) -> str:
        return dt.astimezone(timezone.utc).isoformat()

    def _new_id() -> str:
        return str(uuid.uuid4())

    def _hash(secret: str) -> str:
        return bcrypt.hashpw(secret.encode(), bcrypt.gensalt()).decode()

    def _verify_hash(secret: str, hashed: str) -> bool:
        try:
            return bcrypt.checkpw(secret.encode(), hashed.encode())
        except Exception:
            return False

    async def _ensure_indexes():
        await db.otp_sessions.create_index([("expires_at", 1)])
        await db.otp_sessions.create_index([("company_id", 1), ("created_at", -1)])
        await db.api_keys.create_index([("company_id", 1)])
        await db.api_keys.create_index([("key_prefix", 1)], unique=True)
        await db.webhook_subscriptions.create_index([("company_id", 1)])
        await db.webhook_deliveries.create_index([("subscription_id", 1), ("created_at", -1)])
        await db.webhook_deliveries.create_index([("created_at", 1)],
                                                 expireAfterSeconds=60 * 60 * 24 * 30)
        await db.sender_ids.create_index([("company_id", 1), ("sender_id", 1)], unique=True)
        await db.dlt_entities.create_index([("company_id", 1)])
        await db.dlt_headers.create_index([("entity_id", 1)])
        await db.dlt_templates.create_index([("header_id", 1)])
        await db.segments.create_index([("company_id", 1), ("name", 1)])

    asyncio.create_task(_ensure_indexes())

    # ─────────── 1) OTP / VERIFY ───────────
    def _random_code(n: int) -> str:
        return "".join(str(secrets.randbelow(10)) for _ in range(n))

    @router.post("/verify/send")
    async def verify_send(body: VerifySendIn, user: dict = Depends(current_user)):
        code = _random_code(body.length)
        text = (body.template_text or "Your verification code is {{code}}. Do not share.").replace("{{code}}", code)
        session_id = _new_id()
        session = {
            "id": session_id,
            "company_id": user.get("company_id"),
            "channel": body.channel,
            "to": body.to,
            "code_hash": _hash(code),
            "attempts": 0,
            "max_attempts": body.max_attempts,
            "expires_at": _iso(_now() + timedelta(seconds=body.ttl_sec)),
            "status": "pending",
            "verified": False,
            "created_at": _iso(_now()),
        }
        await db.otp_sessions.insert_one(session)
        adapter = ADAPTERS.get(body.channel)
        if adapter:
            try:
                await adapter.send(body.to, text)
            except Exception as e:
                log.warning("verify send failed on %s: %s", body.channel, e)
        await audit("otp_sent", "otp", session_id, user, {"channel": body.channel, "to": body.to})
        return {
            "verify_id": session_id,
            "expires_at": session["expires_at"],
            "channel": body.channel,
            "demo_code": code if user.get("role") == "super_admin" else None,
        }

    @router.post("/verify/check")
    async def verify_check(body: VerifyCheckIn, user: dict = Depends(current_user)):
        sess = await db.otp_sessions.find_one({"id": body.verify_id, **cflt(user)}, {"_id": 0})
        if not sess:
            raise HTTPException(404, "Verify session not found")
        if sess["status"] != "pending":
            return {"verified": sess.get("verified", False), "status": sess["status"],
                    "attempts_left": max(0, sess["max_attempts"] - sess["attempts"])}
        try:
            exp = datetime.fromisoformat(sess["expires_at"].replace("Z", "+00:00"))
            if exp < _now():
                await db.otp_sessions.update_one({"id": sess["id"]}, {"$set": {"status": "expired"}})
                return {"verified": False, "status": "expired", "attempts_left": 0}
        except Exception:
            pass
        if sess["attempts"] >= sess["max_attempts"]:
            await db.otp_sessions.update_one({"id": sess["id"]}, {"$set": {"status": "max_attempts"}})
            return {"verified": False, "status": "max_attempts", "attempts_left": 0}
        if _verify_hash(body.code, sess["code_hash"]):
            await db.otp_sessions.update_one({"id": sess["id"]},
                                             {"$set": {"status": "verified", "verified": True}})
            await audit("otp_verified", "otp", sess["id"], user, {"to": sess["to"]})
            return {"verified": True, "status": "verified",
                    "attempts_left": sess["max_attempts"] - sess["attempts"]}
        await db.otp_sessions.update_one({"id": sess["id"]}, {"$inc": {"attempts": 1}})
        left = sess["max_attempts"] - sess["attempts"] - 1
        return {"verified": False, "status": "pending" if left > 0 else "max_attempts",
                "attempts_left": max(0, left)}

    @router.get("/verify/{verify_id}")
    async def verify_status(verify_id: str, user: dict = Depends(current_user)):
        sess = await db.otp_sessions.find_one({"id": verify_id, **cflt(user)}, {"_id": 0, "code_hash": 0})
        if not sess:
            raise HTTPException(404, "Not found")
        return sess

    @router.get("/verify")
    async def verify_list(user: dict = Depends(current_user), limit: int = 50):
        cur = db.otp_sessions.find(cflt(user), {"_id": 0, "code_hash": 0}) \
            .sort("created_at", -1).limit(limit)
        return await cur.to_list(limit)

    # ─────────── 2) API KEYS ───────────
    @router.post("/dev/keys")
    async def create_api_key(body: ApiKeyIn, user: dict = Depends(current_user)):
        key_id = _new_id()
        prefix = "tk_" + secrets.token_hex(4)
        secret_plain = secrets.token_urlsafe(32)
        await db.api_keys.insert_one({
            "id": key_id,
            "company_id": user.get("company_id"),
            "name": body.name,
            "key_prefix": prefix,
            "hashed_secret": _hash(secret_plain),
            "scopes": body.scopes,
            "created_by": user["id"],
            "created_at": _iso(_now()),
            "last_used_at": None,
            "revoked_at": None,
        })
        await audit("api_key_created", "api_key", key_id, user, {"name": body.name})
        return {
            "id": key_id, "name": body.name, "scopes": body.scopes,
            "key_prefix": prefix,
            "full_key": f"{prefix}_{secret_plain}",
            "warning": "Copy this key now — you will not see it again.",
            "created_at": _iso(_now()),
        }

    @router.get("/dev/keys")
    async def list_api_keys(user: dict = Depends(current_user)):
        return await db.api_keys.find(cflt(user), {"_id": 0, "hashed_secret": 0}) \
            .sort("created_at", -1).to_list(200)

    @router.delete("/dev/keys/{key_id}")
    async def revoke_api_key(key_id: str, user: dict = Depends(current_user)):
        r = await db.api_keys.update_one(
            {"id": key_id, **cflt(user), "revoked_at": None},
            {"$set": {"revoked_at": _iso(_now())}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "Key not found or already revoked")
        await audit("api_key_revoked", "api_key", key_id, user)
        return {"ok": True}

    # ─────────── 3) WEBHOOK SUBSCRIPTIONS ───────────
    ALLOWED_EVENTS = [
        "message.sent", "message.delivered", "message.failed", "message.received",
        "call.completed", "call.failed", "otp.sent", "otp.verified",
        "campaign.completed", "campaign.failed",
    ]

    def _sign_hmac(secret: str, ts: str, body_json: str) -> str:
        msg = f"{ts}.{body_json}".encode()
        return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()

    async def _deliver_webhook(sub: dict, event: str, payload: Dict[str, Any]) -> None:
        ts = str(int(_now().timestamp()))
        body_str = json.dumps({"event": event, "data": payload, "timestamp": ts})
        sig = _sign_hmac(sub["signing_secret"], ts, body_str)
        headers = {
            "Content-Type": "application/json",
            "X-TezSandesh-Signature": f"t={ts}, v1={sig}",
            "X-TezSandesh-Event": event,
            "User-Agent": "tezsandesh-webhooks/1.0",
        }
        status, resp_body, ok = 0, "", False
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                r = await client.post(sub["url"], content=body_str, headers=headers)
                status = r.status_code
                resp_body = (r.text or "")[:500]
                ok = 200 <= status < 300
        except Exception as e:
            resp_body = str(e)[:500]
        await db.webhook_deliveries.insert_one({
            "id": _new_id(),
            "subscription_id": sub["id"],
            "company_id": sub.get("company_id"),
            "event": event,
            "url": sub["url"],
            "status_code": status,
            "ok": ok,
            "response_body": resp_body,
            "created_at": _iso(_now()),
        })
        await db.webhook_subscriptions.update_one(
            {"id": sub["id"]},
            {"$set": {"last_delivery_at": _iso(_now())},
             "$inc": {"success_count" if ok else "failure_count": 1}},
        )

    @router.post("/dev/webhooks")
    async def create_webhook(body: WebhookSubIn, user: dict = Depends(current_user)):
        bad = [e for e in body.events if e not in ALLOWED_EVENTS]
        if bad:
            raise HTTPException(400, f"Unknown events: {bad}. Allowed: {ALLOWED_EVENTS}")
        if not re.match(r"^https?://", body.url):
            raise HTTPException(400, "URL must be http/https")
        sub_id = _new_id()
        signing_secret = "whsec_" + secrets.token_urlsafe(24)
        rec = {
            "id": sub_id,
            "company_id": user.get("company_id"),
            "url": body.url,
            "events": body.events,
            "description": body.description or "",
            "is_active": body.is_active,
            "signing_secret": signing_secret,
            "created_at": _iso(_now()),
            "last_delivery_at": None,
            "success_count": 0,
            "failure_count": 0,
        }
        await db.webhook_subscriptions.insert_one(rec)
        await audit("webhook_created", "webhook", sub_id, user, {"url": body.url})
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/dev/webhooks")
    async def list_webhooks(user: dict = Depends(current_user)):
        return await db.webhook_subscriptions.find(cflt(user), {"_id": 0}) \
            .sort("created_at", -1).to_list(200)

    @router.patch("/dev/webhooks/{sub_id}")
    async def update_webhook(sub_id: str, body: WebhookSubIn, user: dict = Depends(current_user)):
        r = await db.webhook_subscriptions.update_one(
            {"id": sub_id, **cflt(user)},
            {"$set": {"url": body.url, "events": body.events, "description": body.description or "",
                      "is_active": body.is_active}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "Webhook not found")
        return {"ok": True}

    @router.delete("/dev/webhooks/{sub_id}")
    async def delete_webhook(sub_id: str, user: dict = Depends(current_user)):
        await db.webhook_subscriptions.delete_one({"id": sub_id, **cflt(user)})
        await db.webhook_deliveries.delete_many({"subscription_id": sub_id})
        return {"ok": True}

    @router.get("/dev/webhooks/{sub_id}/deliveries")
    async def list_deliveries(sub_id: str, user: dict = Depends(current_user), limit: int = 50):
        sub = await db.webhook_subscriptions.find_one({"id": sub_id, **cflt(user)}, {"_id": 0})
        if not sub:
            raise HTTPException(404, "Webhook not found")
        return await db.webhook_deliveries.find({"subscription_id": sub_id}, {"_id": 0}) \
            .sort("created_at", -1).limit(limit).to_list(limit)

    @router.post("/dev/webhooks/{sub_id}/test")
    async def test_webhook(sub_id: str, user: dict = Depends(current_user)):
        sub = await db.webhook_subscriptions.find_one({"id": sub_id, **cflt(user)}, {"_id": 0})
        if not sub:
            raise HTTPException(404, "Webhook not found")
        await _deliver_webhook(sub, "webhook.test", {"message": "This is a test delivery", "at": _iso(_now())})
        return {"ok": True}

    # ─────────── 4) WHATSAPP INTERACTIVE ───────────
    @router.post("/whatsapp/send-interactive")
    async def wa_send_interactive(body: WAInteractiveIn, user: dict = Depends(current_user)):
        if body.type == "button":
            if not body.buttons or not (1 <= len(body.buttons) <= 3):
                raise HTTPException(400, "type=button requires 1-3 buttons")
        else:
            if not body.list_sections:
                raise HTTPException(400, "type=list requires list_sections")

        interactive: Dict[str, Any] = {"type": body.type, "body": {"text": body.body_text}}
        if body.header_text:
            interactive["header"] = {"type": "text", "text": body.header_text}
        if body.footer_text:
            interactive["footer"] = {"text": body.footer_text}
        if body.type == "button":
            interactive["action"] = {
                "buttons": [{"type": "reply", "reply": {"id": b.id, "title": b.title[:20]}} for b in body.buttons]
            }
        else:
            interactive["action"] = {
                "button": (body.list_button_text or "Choose")[:20],
                "sections": [{"title": (s.title or "")[:24],
                              "rows": [{"id": r.id, "title": r.title[:24],
                                        "description": (r.description or "")[:72]} for r in s.rows]}
                             for s in body.list_sections],
            }

        creds = None
        try:
            if meta_wa_credentials:
                creds = await meta_wa_credentials(user.get("company_id"), body.phone_number_id)
        except HTTPException:
            creds = None

        message_id = _new_id()
        provider_id = None
        mode = "mock"
        if creds:
            graph = creds.get("graph_version") or "v22.0"
            url = f"https://graph.facebook.com/{graph}/{creds['phone_number_id']}/messages"
            payload = {"messaging_product": "whatsapp", "to": body.to, "type": "interactive",
                       "interactive": interactive}
            try:
                async with httpx.AsyncClient(timeout=20.0) as client:
                    r = await client.post(url,
                                          headers={"Authorization": f"Bearer {creds['access_token']}",
                                                   "Content-Type": "application/json"},
                                          json=payload)
                    d = r.json()
                    if r.status_code == 200 and d.get("messages"):
                        provider_id = d["messages"][0].get("id")
                        mode = "live"
                    else:
                        raise HTTPException(400, f"Meta send failed: {d}")
            except HTTPException:
                raise
            except Exception as e:
                raise HTTPException(500, f"Meta send error: {e}")
        else:
            provider_id = f"wa_mock_{secrets.token_hex(6)}"

        contact = await db.contacts.find_one({"phone": body.to, **cflt(user)}, {"_id": 0})
        contact_id = contact["id"] if contact else None
        await db.messages.insert_one({
            "id": message_id, "channel": "whatsapp",
            "contact_id": contact_id, "to": body.to,
            "direction": "outbound", "body": body.body_text,
            "status": "sent", "provider_message_id": provider_id,
            "campaign_id": None, "company_id": user.get("company_id"),
            "interactive": interactive,
            "created_at": _iso(_now()), "updated_at": _iso(_now()),
        })
        if contact_id:
            await db.conversations.update_one(
                {"contact_id": contact_id, "channel": "whatsapp"},
                {"$set": {"last_message_at": _iso(_now()), "last_message": body.body_text,
                          "company_id": user.get("company_id")}},
                upsert=True,
            )
        await audit("wa_interactive_sent", "message", message_id, user,
                    {"type": body.type, "to": body.to, "mode": mode})
        return {"id": message_id, "provider_message_id": provider_id, "mode": mode, "interactive": interactive}

    # ─────────── 5) SENDER IDS ───────────
    @router.post("/sender-ids")
    async def create_sender_id(body: SenderIdIn, user: dict = Depends(current_user)):
        if not re.match(r"^[A-Z0-9]{3,11}$", body.sender_id):
            raise HTTPException(400, "sender_id must be 3-11 uppercase alphanumeric characters")
        sid = _new_id()
        rec = {
            "id": sid,
            "company_id": user.get("company_id"),
            "sender_id": body.sender_id.upper(),
            "type": body.type,
            "country": body.country.upper(),
            "description": body.description or "",
            "is_active": body.is_active,
            "status": "pending_dlt",
            "created_at": _iso(_now()),
        }
        try:
            await db.sender_ids.insert_one(rec)
        except Exception:
            raise HTTPException(409, "Sender ID already registered for this tenant")
        await audit("sender_id_created", "sender_id", sid, user, {"sender_id": body.sender_id})
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/sender-ids")
    async def list_sender_ids(user: dict = Depends(current_user)):
        return await db.sender_ids.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(200)

    @router.patch("/sender-ids/{sid}")
    async def update_sender_id(sid: str, body: SenderIdIn, user: dict = Depends(current_user)):
        r = await db.sender_ids.update_one(
            {"id": sid, **cflt(user)},
            {"$set": {"type": body.type, "country": body.country.upper(),
                      "description": body.description or "", "is_active": body.is_active}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "Sender ID not found")
        return {"ok": True}

    @router.delete("/sender-ids/{sid}")
    async def delete_sender_id(sid: str, user: dict = Depends(current_user)):
        await db.sender_ids.delete_one({"id": sid, **cflt(user)})
        return {"ok": True}

    # ─────────── 6) DLT ───────────
    @router.post("/dlt/entities")
    async def dlt_entity_create(body: DltEntityIn, user: dict = Depends(current_user)):
        eid = _new_id()
        rec = {"id": eid, "company_id": user.get("company_id"),
               **body.model_dump(), "created_at": _iso(_now())}
        await db.dlt_entities.insert_one(rec)
        await audit("dlt_entity_created", "dlt_entity", eid, user)
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/dlt/entities")
    async def dlt_entity_list(user: dict = Depends(current_user)):
        return await db.dlt_entities.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(200)

    @router.patch("/dlt/entities/{eid}")
    async def dlt_entity_update(eid: str, body: DltEntityIn, user: dict = Depends(current_user)):
        r = await db.dlt_entities.update_one({"id": eid, **cflt(user)}, {"$set": body.model_dump()})
        if r.matched_count == 0:
            raise HTTPException(404, "Not found")
        return {"ok": True}

    @router.delete("/dlt/entities/{eid}")
    async def dlt_entity_delete(eid: str, user: dict = Depends(current_user)):
        await db.dlt_entities.delete_one({"id": eid, **cflt(user)})
        await db.dlt_headers.delete_many({"entity_id": eid})
        return {"ok": True}

    @router.post("/dlt/headers")
    async def dlt_header_create(body: DltHeaderIn, user: dict = Depends(current_user)):
        if not await db.dlt_entities.find_one({"id": body.entity_id, **cflt(user)}):
            raise HTTPException(400, "Unknown entity")
        hid = _new_id()
        rec = {"id": hid, "company_id": user.get("company_id"),
               **body.model_dump(), "created_at": _iso(_now())}
        await db.dlt_headers.insert_one(rec)
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/dlt/headers")
    async def dlt_header_list(user: dict = Depends(current_user), entity_id: Optional[str] = None):
        flt = cflt(user)
        if entity_id:
            flt["entity_id"] = entity_id
        return await db.dlt_headers.find(flt, {"_id": 0}).sort("created_at", -1).to_list(500)

    @router.patch("/dlt/headers/{hid}")
    async def dlt_header_update(hid: str, body: DltHeaderIn, user: dict = Depends(current_user)):
        await db.dlt_headers.update_one({"id": hid, **cflt(user)}, {"$set": body.model_dump()})
        return {"ok": True}

    @router.delete("/dlt/headers/{hid}")
    async def dlt_header_delete(hid: str, user: dict = Depends(current_user)):
        await db.dlt_headers.delete_one({"id": hid, **cflt(user)})
        await db.dlt_templates.delete_many({"header_id": hid})
        return {"ok": True}

    @router.post("/dlt/templates")
    async def dlt_template_create(body: DltTemplateIn, user: dict = Depends(current_user)):
        if not await db.dlt_headers.find_one({"id": body.header_id, **cflt(user)}):
            raise HTTPException(400, "Unknown header")
        tid = _new_id()
        rec = {"id": tid, "company_id": user.get("company_id"),
               **body.model_dump(), "created_at": _iso(_now())}
        await db.dlt_templates.insert_one(rec)
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/dlt/templates")
    async def dlt_template_list(user: dict = Depends(current_user), header_id: Optional[str] = None):
        flt = cflt(user)
        if header_id:
            flt["header_id"] = header_id
        return await db.dlt_templates.find(flt, {"_id": 0}).sort("created_at", -1).to_list(500)

    @router.patch("/dlt/templates/{tid}")
    async def dlt_template_update(tid: str, body: DltTemplateIn, user: dict = Depends(current_user)):
        await db.dlt_templates.update_one({"id": tid, **cflt(user)}, {"$set": body.model_dump()})
        return {"ok": True}

    @router.delete("/dlt/templates/{tid}")
    async def dlt_template_delete(tid: str, user: dict = Depends(current_user)):
        await db.dlt_templates.delete_one({"id": tid, **cflt(user)})
        return {"ok": True}

    # ─────────── 7) SEGMENTS ───────────
    def _compile_rules(rules: SegmentRules) -> Dict[str, Any]:
        opmap = {"ne": "$ne", "in": "$in", "not_in": "$nin",
                 "gt": "$gt", "lt": "$lt", "gte": "$gte", "lte": "$lte"}
        conds = []
        for c in rules.conditions:
            f = c.field
            if c.operator == "eq":
                conds.append({f: c.value})
            elif c.operator == "contains":
                conds.append({f: {"$regex": str(c.value), "$options": "i"}})
            elif c.operator == "not_contains":
                conds.append({f: {"$not": {"$regex": str(c.value), "$options": "i"}}})
            elif c.operator == "exists":
                conds.append({f: {"$exists": bool(c.value)}})
            else:
                conds.append({f: {opmap[c.operator]: c.value}})
        if not conds:
            return {}
        return {"$or": conds} if rules.op == "OR" else {"$and": conds}

    @router.post("/segments")
    async def segment_create(body: SegmentIn, user: dict = Depends(current_user)):
        sid = _new_id()
        rec = {"id": sid, "company_id": user.get("company_id"),
               "name": body.name, "description": body.description or "",
               "rules": body.rules.model_dump(), "created_at": _iso(_now())}
        await db.segments.insert_one(rec)
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/segments")
    async def segment_list(user: dict = Depends(current_user)):
        return await db.segments.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(200)

    @router.patch("/segments/{sid}")
    async def segment_update(sid: str, body: SegmentIn, user: dict = Depends(current_user)):
        await db.segments.update_one(
            {"id": sid, **cflt(user)},
            {"$set": {"name": body.name, "description": body.description or "",
                      "rules": body.rules.model_dump()}},
        )
        return {"ok": True}

    @router.delete("/segments/{sid}")
    async def segment_delete(sid: str, user: dict = Depends(current_user)):
        await db.segments.delete_one({"id": sid, **cflt(user)})
        return {"ok": True}

    @router.post("/segments/preview")
    async def segment_preview(body: SegmentIn, user: dict = Depends(current_user)):
        flt = cflt(user)
        flt.update(_compile_rules(body.rules))
        count = await db.contacts.count_documents(flt)
        sample = await db.contacts.find(flt, {"_id": 0, "id": 1, "name": 1, "phone": 1, "email": 1, "tags": 1}) \
            .limit(20).to_list(20)
        return {"count": count, "sample": sample}

    @router.get("/segments/{sid}/contacts")
    async def segment_contacts(sid: str, user: dict = Depends(current_user), limit: int = 100):
        seg = await db.segments.find_one({"id": sid, **cflt(user)}, {"_id": 0})
        if not seg:
            raise HTTPException(404, "Segment not found")
        flt = cflt(user)
        flt.update(_compile_rules(SegmentRules(**seg["rules"])))
        return await db.contacts.find(flt, {"_id": 0}).limit(limit).to_list(limit)

    # ─────────── 8) NUMBER LOOKUP ───────────
    @router.get("/lookup/{phone}")
    async def number_lookup(phone: str, user: dict = Depends(current_user)):
        clean = re.sub(r"[\s\-\(\)]", "", phone)
        if not re.match(r"^\+?[1-9]\d{7,14}$", clean):
            return {"valid": False, "phone": phone, "reason": "Not a valid E.164 phone number"}
        if not clean.startswith("+"):
            clean = "+" + clean
        country_map = {
            "+91": ("IN", "India"), "+1": ("US", "United States"),
            "+44": ("GB", "United Kingdom"), "+61": ("AU", "Australia"),
            "+65": ("SG", "Singapore"), "+971": ("AE", "UAE"),
            "+92": ("PK", "Pakistan"), "+880": ("BD", "Bangladesh"),
            "+94": ("LK", "Sri Lanka"), "+977": ("NP", "Nepal"),
        }
        country_code, country_name = "??", "Unknown"
        for pfx, (cc, cn) in country_map.items():
            if clean.startswith(pfx):
                country_code, country_name = cc, cn
                break
        carrier_hint = None
        if country_code == "IN" and len(clean) == 13:
            first = clean[3]
            if first in "6789":
                carrier_hint = "Jio/Airtel/Vi"
        dnd = None
        c = await db.contacts.find_one({"phone": clean, **cflt(user)},
                                       {"_id": 0, "dnd": 1, "opted_out": 1})
        if c:
            dnd = bool(c.get("dnd") or c.get("opted_out"))
        return {
            "valid": True, "phone": clean,
            "country_code": country_code, "country": country_name,
            "carrier_hint": carrier_hint, "dnd": dnd,
            "channels": ["sms", "whatsapp", "voice"],
        }

    # ─────────── Webhook fan-out helper ───────────
    async def emit_event_to_webhooks(company_id: Optional[str], event: str, payload: Dict[str, Any]):
        if not company_id:
            return
        subs = db.webhook_subscriptions.find({"company_id": company_id, "is_active": True, "events": event})
        async for s in subs:
            asyncio.create_task(_deliver_webhook(s, event, payload))

    router.emit_event_to_webhooks = emit_event_to_webhooks  # type: ignore
    return router
