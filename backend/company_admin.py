"""Super Admin tools for one company (tenant).

Two things the Companies page needs beyond create / deactivate / delete:

* `GET  /api/companies/{id}/overview` — what the company uses and what is running:
  login users, wallet, WhatsApp numbers, the other services, and the last 30 days
  of sending.
* `POST /api/companies/{id}/admin-credentials` — change the company admin's login
  email and/or password. Every session of that user is signed out, the brute-force
  lockout for the email is cleared and open password-reset links are cancelled.

Built as a router factory (like wa_pricing.py) so it can be unit tested with an
in-memory database. Both endpoints are for the platform Super Admin only.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, EmailStr

MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_BYTES = 72          # bcrypt reads no further than 72 bytes
WINDOW_DAYS = 30
PAYMENT_REFUND_SOURCE = "razorpay_refund"   # money sent back to the client's card or bank


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


class AdminCredentialsIn(BaseModel):
    email: Optional[EmailStr] = None
    password: Optional[str] = None


def check_password(password: str, email: str = "") -> str:
    """Return the reason a new password is refused, or "" when it is fine."""
    if password != password.strip():
        return "Password must not start or end with a space"
    if len(password) < MIN_PASSWORD_CHARS:
        return f"Password must be at least {MIN_PASSWORD_CHARS} characters"
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        return f"Password is too long (at most {MAX_PASSWORD_BYTES} characters)"
    if email and password.lower() == email.lower():
        return "Password must not be the same as the email"
    return ""


def _service(key: str, name: str, state: str, summary: str) -> Dict[str, str]:
    """state: running (in use now) | setup (configured, nothing live) | off (not used)."""
    return {"key": key, "name": name, "state": state, "summary": summary}


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def build_company_admin_router(*, db, platform_only: Callable, audit: Callable,
                               hash_pw: Callable[[str], str],
                               clock: Callable[[], datetime] = _now) -> APIRouter:
    router = APIRouter(prefix="/api")

    async def _company(company_id: str) -> Dict[str, Any]:
        comp = await db.companies.find_one({"id": company_id}, {"_id": 0})
        if not comp:
            raise HTTPException(404, "Company not found")
        return comp

    async def _admin_user(comp: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The login created with the company; if that is gone, its oldest admin."""
        email = (comp.get("admin_email") or "").lower()
        user = None
        if email:
            user = await db.users.find_one({"company_id": comp["id"], "email": email}, {"_id": 0})
        if not user:
            admins = await db.users.find({"company_id": comp["id"], "role": "admin"}, {"_id": 0}) \
                .sort("created_at", 1).to_list(1)
            user = admins[0] if admins else None
        return user

    async def _count(coll: str, flt: Dict[str, Any]) -> int:
        return await db[coll].count_documents(flt)

    async def _last_at(coll: str, flt: Dict[str, Any]) -> Optional[str]:
        rows = await db[coll].find(flt, {"_id": 0, "created_at": 1}).sort("created_at", -1).to_list(1)
        return (rows[0].get("created_at") if rows else None) or None

    # ─────────── overview ───────────

    async def _users(cid: str, admin: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        by_role: Dict[str, int] = {}
        async for u in db.users.find({"company_id": cid}, {"_id": 0, "role": 1}):
            role = u.get("role") or "unknown"
            by_role[role] = by_role.get(role, 0) + 1
        return {
            "total": sum(by_role.values()),
            "by_role": by_role,
            "last_login_at": await _last_at("audit_logs", {"company_id": cid, "action": "login"}),
            "admin": None if not admin else {
                "id": admin.get("id"), "email": admin.get("email"), "name": admin.get("name") or "",
                "two_factor_enabled": bool(admin.get("totp_enabled")),
                "last_login_at": await _last_at("audit_logs", {"actor_id": admin.get("id"), "action": "login"}),
            },
        }

    def _is_top_up(kind: Any, meta: Dict[str, Any]) -> bool:
        """A credit that put money in: an online payment or the Super Admin's manual credit.
        Credits that only return the price of a failed send are not top-ups."""
        if kind != "credit":
            return False
        return bool(meta.get("manual")) or (bool(meta.get("source")) and meta.get("source") != PAYMENT_REFUND_SOURCE)

    async def _wallet(cid: str, since: str) -> Dict[str, Any]:
        w = await db.wallets.find_one({"company_id": cid}, {"_id": 0}) or {}
        added = taken_back = spent = send_refunds = 0
        # Every send is one debit, so the window is summed inside the database.
        rows = await db.wallet_transactions.aggregate([
            {"$match": {"company_id": cid, "created_at": {"$gte": since}}},
            {"$group": {"_id": {"type": "$type", "manual": "$meta.manual", "source": "$meta.source"},
                        "paise": {"$sum": "$amount_paise"}}},
        ]).to_list(500)
        for r in rows:
            key = r.get("_id") or {}
            amount = int(r.get("paise") or 0)
            if _is_top_up(key.get("type"), key):
                added += amount
            elif key.get("type") == "credit":
                send_refunds += amount          # the price of a failed send, given back
            elif key.get("manual") or key.get("source") == PAYMENT_REFUND_SOURCE:
                taken_back += amount            # manual deduction, or a payment refunded to the client
            else:
                spent += amount
        return {
            "balance_paise": int(w.get("balance_paise") or 0),
            "low_balance_threshold_paise": int(w.get("low_balance_threshold_paise") or 0),
            "recharged_paise": added - taken_back,
            "spent_paise": max(0, spent - send_refunds),
            "last_recharge_at": await _last_at("wallet_transactions", {
                "company_id": cid, "type": "credit",
                "$or": [{"meta.manual": True},
                        {"meta.source": {"$exists": True, "$nin": [None, "", PAYMENT_REFUND_SOURCE]}}]}),
        }

    async def _messages(cid: str, since: str) -> Dict[str, Any]:
        channels: Dict[str, Dict[str, int]] = {}
        rows = await db.messages.aggregate([
            {"$match": {"company_id": cid, "direction": "outbound", "created_at": {"$gte": since}}},
            {"$group": {"_id": {"channel": "$channel", "status": "$status"}, "n": {"$sum": 1}}},
        ]).to_list(500)
        for r in rows:
            key = r.get("_id") or {}
            ch = channels.setdefault(key.get("channel") or "other", {"sent": 0, "delivered": 0, "failed": 0})
            ch["sent"] += r["n"]
            if key.get("status") in ("delivered", "read"):
                ch["delivered"] += r["n"]
            elif key.get("status") == "failed":
                ch["failed"] += r["n"]
        return {
            "total": await _count("messages", {"company_id": cid}),
            "channels": channels,
            "received": await _count("messages", {"company_id": cid, "direction": "inbound",
                                                  "created_at": {"$gte": since}}),
            "last_message_at": await _last_at("messages", {"company_id": cid}),
        }

    async def _whatsapp(cid: str) -> Dict[str, Any]:
        numbers: List[Dict[str, Any]] = []
        async for n in db.company_whatsapp_configs.find({"company_id": cid}, {"_id": 0}):
            numbers.append({
                "phone_number_id": n.get("phone_number_id") or "",
                "display_phone_number": n.get("display_phone_number") or "",
                "verified_name": n.get("verified_name") or "",
                "quality_rating": n.get("quality_rating") or "",
                "is_primary": bool(n.get("is_primary")),
                "is_active": n.get("is_active", True) is not False,
                "live": bool(not n.get("mock", True) and n.get("is_active", True) is not False),
                "onboarded_via": n.get("onboarded_via") or "manual",
            })
        numbers.sort(key=lambda n: (not n["is_primary"], n["display_phone_number"]))
        return {
            "numbers": numbers,
            "live_numbers": sum(1 for n in numbers if n["live"]),
            "meta_accounts": await _count("wa_onboarding_accounts", {"company_id": cid}),
            "signup_pending": bool(await _count("wa_onboarding_intents", {
                "company_id": cid, "status": "pending", "expires_at": {"$gt": _iso(clock())}})),
        }

    async def _services(cid: str, wa: Dict[str, Any], msgs: Dict[str, Any], since: str) -> List[Dict[str, str]]:
        sent = {ch: v["sent"] for ch, v in msgs["channels"].items()}
        out: List[Dict[str, str]] = []

        n_num, n_live = len(wa["numbers"]), wa["live_numbers"]
        if n_live:
            out.append(_service("whatsapp", "WhatsApp", "running",
                                f"{_plural(n_live, 'live number')}, {sent.get('whatsapp', 0)} sent in {WINDOW_DAYS} days"))
        elif n_num or wa["signup_pending"]:
            out.append(_service("whatsapp", "WhatsApp", "setup",
                                "Signup with Meta started, not finished" if not n_num
                                else f"{_plural(n_num, 'number')} added, none live"))
        else:
            out.append(_service("whatsapp", "WhatsApp", "off", "No number connected"))

        senders = await _count("sender_ids", {"company_id": cid})
        sms_sent = sent.get("sms", 0)
        out.append(_service("sms", "SMS", "running" if sms_sent else ("setup" if senders else "off"),
                            f"{sms_sent} sent in {WINDOW_DAYS} days, {_plural(senders, 'sender ID')}"
                            if (sms_sent or senders) else "Not used"))

        sub = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0}) or {}
        otp_keys = await _count("otp_api_keys", {"company_id": cid, "revoked_at": None})
        otp_30d = await _count("otp_requests", {"company_id": cid, "created_at": {"$gte": since}})
        if sub or otp_keys or otp_30d:
            plan = sub.get("plan_name") or "no plan"
            status = sub.get("status") or "no subscription"
            out.append(_service("otp", "OTP API", "running" if (status == "active" or otp_30d) else "setup",
                                f"Plan: {plan} ({status}), {otp_30d} OTPs in {WINDOW_DAYS} days, "
                                f"{_plural(otp_keys, 'API key')}"))
        else:
            out.append(_service("otp", "OTP API", "off", "Not used"))

        calls = await _count("call_logs", {"company_id": cid, "created_at": {"$gte": since}})
        voice_camps = await _count("voice_campaigns", {"company_id": cid})
        out.append(_service("voice", "Voice", "running" if calls else ("setup" if voice_camps else "off"),
                            f"{_plural(calls, 'call')} in {WINDOW_DAYS} days, {_plural(voice_camps, 'voice campaign')}"
                            if (calls or voice_camps) else "Not used"))

        domains = await _count("email_domains", {"company_id": cid})
        email_sent = sent.get("email", 0)
        out.append(_service("email", "Email", "running" if email_sent else ("setup" if domains else "off"),
                            f"{email_sent} sent in {WINDOW_DAYS} days, {_plural(domains, 'domain')}"
                            if (email_sent or domains) else "Not used"))

        bots = await _count("chatbots", {"company_id": cid})
        bots_live = await _count("chatbots", {"company_id": cid, "status": "published"})
        out.append(_service("chatbots", "Chatbots", "running" if bots_live else ("setup" if bots else "off"),
                            f"{bots_live} published of {bots}" if bots else "Not used"))

        api_keys = await _count("api_keys", {"company_id": cid})
        hooks = await _count("webhook_subscriptions", {"company_id": cid, "is_active": True})
        out.append(_service("api", "API and webhooks", "running" if (api_keys or hooks) else "off",
                            f"{_plural(api_keys, 'API key')}, {_plural(hooks, 'active webhook')}"
                            if (api_keys or hooks) else "Not used"))
        return out

    @router.get("/companies/{company_id}/overview")
    async def company_overview(company_id: str, _: dict = Depends(platform_only("super_admin"))):
        comp = await _company(company_id)
        cid = comp["id"]
        since = _iso(clock() - timedelta(days=WINDOW_DAYS))
        admin = await _admin_user(comp)
        wa = await _whatsapp(cid)
        msgs = await _messages(cid, since)
        plan = await db.subscriptions.find_one({"company_id": cid, "status": "active"}, {"_id": 0}) or {}
        return {
            "company": {"id": cid, "name": comp.get("name"), "admin_email": comp.get("admin_email"),
                        "is_active": comp.get("is_active") is not False, "created_at": comp.get("created_at")},
            "window_days": WINDOW_DAYS,
            "users": await _users(cid, admin),
            "wallet": await _wallet(cid, since),
            "plan": None if not plan else {"name": plan.get("plan_name"), "billing_cycle": plan.get("billing_cycle"),
                                           "expires_at": plan.get("expires_at")},
            "services": await _services(cid, wa, msgs, since),
            "whatsapp": wa,
            "messages": msgs,
            "contacts": await _count("contacts", {"company_id": cid}),
            "campaigns": {
                "total": await _count("campaigns", {"company_id": cid}),
                "active": await _count("campaigns", {"company_id": cid, "status": {"$in": ["running", "scheduled"]}}),
                "last_campaign_at": await _last_at("campaigns", {"company_id": cid}),
            },
        }

    # ─────────── admin login ───────────

    @router.post("/companies/{company_id}/admin-credentials")
    async def change_admin_credentials(company_id: str, body: AdminCredentialsIn, response: Response,
                                       actor: dict = Depends(platform_only("super_admin"))):
        comp = await _company(company_id)
        user = await _admin_user(comp)
        if not user:
            raise HTTPException(409, "This company has no admin login. Add an admin user first.")

        old_email = (user.get("email") or "").lower()
        new_email = str(body.email).strip().lower() if body.email else old_email
        email_changed = new_email != old_email
        password = body.password if body.password else None
        if not email_changed and password is None:
            raise HTTPException(400, "Nothing to change: give a new email, a new password, or both")
        if password is not None:
            reason = check_password(password, new_email)
            if reason:
                raise HTTPException(400, reason)
        if email_changed and await db.users.find_one({"email": new_email, "id": {"$ne": user["id"]}}):
            raise HTTPException(409, "This email is already used by another login")

        # A new token_version signs the user out everywhere (access and refresh tokens carry it).
        changes: Dict[str, Any] = {"updated_at": _iso(clock()),
                                   "token_version": int(user.get("token_version") or 1) + 1}
        if email_changed:
            changes["email"] = new_email
        if password is not None:
            changes["password_hash"] = hash_pw(password)
        await db.users.update_one({"id": user["id"]}, {"$set": changes})
        if email_changed and (comp.get("admin_email") or "").lower() == old_email:
            await db.companies.update_one({"id": comp["id"]}, {"$set": {"admin_email": new_email}})
        await db.login_attempts.delete_many({"identifier": {"$in": [old_email, new_email]}})
        await db.password_reset_tokens.update_many({"user_id": user["id"], "used": False},
                                                   {"$set": {"used": True}})
        await audit("company_admin_credentials_changed", "company", comp["id"], actor,
                    {"user_id": user["id"], "company_name": comp.get("name"),
                     "email_changed": email_changed, "password_changed": password is not None})
        response.headers["Cache-Control"] = "no-store"
        return {"ok": True, "email": new_email, "email_changed": email_changed,
                "password_changed": password is not None, "signed_out": True,
                "two_factor_enabled": bool(user.get("totp_enabled"))}

    return router
