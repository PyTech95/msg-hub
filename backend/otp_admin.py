"""
OTP Admin — Super Admin Billing & Tenant Management (Phase 1)
================================================================
Router mounted at /api/admin/otp/* — super_admin only.
Manages tenant OTP subscriptions, credits, wallets, ledger, suspend/activate.

All actions are audited. Manual OTP credit changes never touch the general
wallet (rupees/paise); manual wallet changes never touch OTP credits.
"""
from __future__ import annotations

import io, csv, uuid, logging
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

log = logging.getLogger("otp_admin")


# ═══════════════ Pydantic models ═══════════════
class AssignOtpPlanIn(BaseModel):
    plan_id: str
    reason: Optional[str] = None
    reset_usage: bool = True  # reset used counter to 0
    override_credits: Optional[int] = None  # override included_quota_total from plan
    grant_free: bool = False  # skip wallet debit / payment


class AdjustOtpCreditsIn(BaseModel):
    delta: int  # positive = grant, negative = revoke
    reason: str = Field(min_length=3, max_length=500)


class SuspendOtpIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class WalletAdjustIn(BaseModel):
    delta_paise: int  # positive = credit, negative = debit
    reason: str = Field(min_length=3, max_length=500)


# ═══════════════ Router factory ═══════════════
def build_otp_admin_router(*, db, current_user, require_roles, audit, cflt):
    router = APIRouter(prefix="/api/admin/otp")

    def _now() -> datetime: return datetime.now(timezone.utc)
    def _iso(dt: datetime) -> str: return dt.astimezone(timezone.utc).isoformat()
    def _uuid() -> str: return str(uuid.uuid4())

    async def _record_txn(company_id: str, txn_type: str, *, included_delta: int = 0,
                          wallet_delta: int = 0, price_paise: int = 0, source: str = "admin",
                          request_id: Optional[str] = None, meta: Optional[Dict[str, Any]] = None):
        request_id = request_id or f"adm_{uuid.uuid4().hex[:16]}"
        try:
            await db.otp_transactions.insert_one({
                "id": _uuid(), "company_id": company_id, "request_id": request_id,
                "transaction_type": txn_type,
                "included_credit_delta": included_delta,
                "wallet_delta_paise": wallet_delta,
                "price_paise": price_paise,
                "source": source,
                "meta": meta or {},
                "created_at": _iso(_now()),
            })
        except Exception as e:
            log.warning(f"otp_admin txn insert failed: {e}")

    # ═══════════════ Analytics ═══════════════
    @router.get("/analytics")
    async def platform_analytics(user: dict = Depends(require_roles("super_admin"))):
        total_tenants = await db.companies.count_documents({})
        active_subs = await db.otp_subscriptions.count_documents({"status": "active"})
        suspended_subs = await db.otp_subscriptions.count_documents({"status": "suspended"})
        # Today
        start_of_day = _now().replace(hour=0, minute=0, second=0, microsecond=0)
        start_of_month = _now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        today = await db.otp_requests.count_documents({"created_at": {"$gte": _iso(start_of_day)}})
        month = await db.otp_requests.count_documents({"created_at": {"$gte": _iso(start_of_month)}})
        total_otps = await db.otp_requests.count_documents({})
        verified = await db.otp_requests.count_documents({"verified": True})
        # Revenue this month (wallet + subscription txns)
        revenue_pipeline = [
            {"$match": {"created_at": {"$gte": _iso(start_of_month)},
                        "transaction_type": {"$in": ["subscription_purchase", "otp_wallet_debit"]}}},
            {"$group": {"_id": None, "total": {"$sum": "$price_paise"}}},
        ]
        rev = await db.otp_transactions.aggregate(revenue_pipeline).to_list(1)
        revenue_paise = (rev[0]["total"] if rev else 0)
        # Top tenants
        top_pipe = [
            {"$match": {"created_at": {"$gte": _iso(start_of_month)}}},
            {"$group": {"_id": "$company_id", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10},
        ]
        top = await db.otp_requests.aggregate(top_pipe).to_list(10)
        top_out: List[Dict[str, Any]] = []
        for row in top:
            cid = row["_id"]
            if not cid:
                continue
            c = await db.companies.find_one({"id": cid}, {"_id": 0, "name": 1})
            top_out.append({"company_id": cid, "name": (c or {}).get("name") or "—", "count": row["count"]})
        return {
            "kpis": {
                "total_tenants": total_tenants,
                "active_subscriptions": active_subs,
                "suspended_subscriptions": suspended_subs,
                "otps_today": today,
                "otps_month": month,
                "otps_total": total_otps,
                "verified_total": verified,
                "verify_rate_pct": round(100.0 * verified / total_otps, 1) if total_otps else 0.0,
                "revenue_month_paise": revenue_paise,
            },
            "top_tenants_month": top_out,
        }

    # ═══════════════ Tenant list ═══════════════
    async def _build_tenant_row(company: Dict[str, Any]) -> Dict[str, Any]:
        cid = company["id"]
        sub = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0})
        plan = None
        if sub and sub.get("otp_plan_id"):
            plan = await db.otp_plans.find_one({"id": sub["otp_plan_id"]}, {"_id": 0})
        wallet = await db.wallets.find_one({"company_id": cid}, {"_id": 0})
        keys_active = await db.otp_api_keys.count_documents({"company_id": cid, "revoked_at": None})
        keys_total = await db.otp_api_keys.count_documents({"company_id": cid})
        # Last activity
        last_req = await db.otp_requests.find_one({"company_id": cid}, {"_id": 0, "created_at": 1},
                                                   sort=[("created_at", -1)])
        # Usage this month
        start_of_month = _now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        month_usage = await db.otp_requests.count_documents({
            "company_id": cid, "created_at": {"$gte": _iso(start_of_month)}
        })
        return {
            "company_id": cid,
            "name": company.get("name") or "—",
            "email": company.get("primary_email") or company.get("email") or "",
            "created_at": company.get("created_at"),
            "otp_subscription": sub,
            "otp_plan": plan,
            "otp_credits_total": (sub or {}).get("included_quota_total", 0),
            "otp_credits_used": (sub or {}).get("included_quota_used", 0),
            "otp_credits_remaining": (sub or {}).get("included_quota_remaining", 0),
            "otp_status": (sub or {}).get("status") or "none",
            "wallet_balance_paise": (wallet or {}).get("balance_paise", 0),
            "wallet_low_balance_threshold_paise": (wallet or {}).get("low_balance_threshold_paise", 0),
            "api_keys_active": keys_active,
            "api_keys_total": keys_total,
            "last_otp_at": (last_req or {}).get("created_at"),
            "month_usage": month_usage,
        }

    @router.get("/tenants")
    async def list_tenants(q: Optional[str] = None,
                            status: Optional[str] = None,
                            plan_id: Optional[str] = None,
                            sort: str = "name",
                            limit: int = 200,
                            skip: int = 0,
                            user: dict = Depends(require_roles("super_admin"))):
        flt: Dict[str, Any] = {}
        if q:
            flt["$or"] = [
                {"name": {"$regex": q, "$options": "i"}},
                {"primary_email": {"$regex": q, "$options": "i"}},
                {"email": {"$regex": q, "$options": "i"}},
            ]
        companies = await db.companies.find(flt, {"_id": 0}).sort(sort, 1).to_list(1000)
        rows = []
        for c in companies:
            row = await _build_tenant_row(c)
            if status and row["otp_status"] != status:
                continue
            if plan_id and (row.get("otp_plan") or {}).get("id") != plan_id:
                continue
            rows.append(row)
        return {"items": rows[skip:skip + limit], "total": len(rows)}

    @router.get("/tenants/{cid}")
    async def get_tenant_detail(cid: str, user: dict = Depends(require_roles("super_admin"))):
        company = await db.companies.find_one({"id": cid}, {"_id": 0})
        if not company:
            raise HTTPException(404, "Company not found")
        row = await _build_tenant_row(company)
        # WhatsApp configs count
        wa_count = await db.wa_configs.count_documents({"company_id": cid, "is_active": {"$ne": False}})
        # Templates
        tpls_approved = await db.wa_templates.count_documents({
            "company_id": cid, "status": {"$in": ["APPROVED", "approved"]},
            "category": {"$in": ["AUTHENTICATION", "authentication"]}})
        # Recent OTP requests
        recent = await db.otp_requests.find(
            {"company_id": cid},
            {"_id": 0, "otp_hash": 0, "otp_salt": 0}
        ).sort("created_at", -1).limit(10).to_list(10)
        # Keys
        keys = await db.otp_api_keys.find(
            {"company_id": cid}, {"_id": 0, "key_hash": 0}
        ).sort("created_at", -1).to_list(200)
        return {
            **row,
            "whatsapp_numbers_active": wa_count,
            "authentication_templates_approved": tpls_approved,
            "recent_otps": recent,
            "api_keys": keys,
        }

    # ═══════════════ Assign / Change OTP plan ═══════════════
    @router.post("/tenants/{cid}/assign-plan")
    async def assign_plan(cid: str, body: AssignOtpPlanIn,
                          user: dict = Depends(require_roles("super_admin"))):
        company = await db.companies.find_one({"id": cid}, {"_id": 0, "id": 1, "name": 1})
        if not company:
            raise HTTPException(404, "Company not found")
        plan = await db.otp_plans.find_one({"id": body.plan_id}, {"_id": 0})
        if not plan:
            raise HTTPException(404, "Plan not found")
        current = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0})
        started = _now()
        expires = started + timedelta(days=30)
        credits_total = int(body.override_credits) if body.override_credits is not None else int(plan.get("included_otp_count", 0))
        if body.reset_usage or not current:
            used = 0
            remaining = credits_total
        else:
            used = int(current.get("included_quota_used", 0))
            remaining = max(0, credits_total - used)
        sub_doc = {
            "company_id": cid,
            "otp_plan_id": plan["id"],
            "status": "active",
            "started_at": _iso(started),
            "renewal_at": _iso(expires),
            "expires_at": _iso(expires),
            "included_quota_total": credits_total,
            "included_quota_used": used,
            "included_quota_remaining": remaining,
            "auto_renew": True,
            "cancelled_at": None,
            "grace_period_until": None,
            "assigned_by": user.get("id"),
            "assigned_reason": body.reason,
            "granted_free": bool(body.grant_free),
            "created_at": current.get("created_at") if current else _iso(_now()),
            "updated_at": _iso(_now()),
        }
        await db.otp_subscriptions.update_one({"company_id": cid}, {"$set": sub_doc}, upsert=True)
        await _record_txn(
            cid, "admin_plan_assigned",
            included_delta=credits_total - int((current or {}).get("included_quota_remaining", 0)),
            price_paise=0 if body.grant_free else int(plan.get("monthly_price_paise", 0)),
            source="admin",
            meta={"plan_id": plan["id"], "plan_name": plan["name"], "reason": body.reason,
                  "reset_usage": body.reset_usage, "grant_free": body.grant_free,
                  "override_credits": body.override_credits},
        )
        await audit("otp_admin_plan_assigned", "otp_subscription", cid, user, {
            "plan_id": plan["id"], "plan_name": plan["name"], "reason": body.reason,
        })
        return {"ok": True, "subscription": sub_doc}

    # ═══════════════ Adjust OTP credits ═══════════════
    @router.post("/tenants/{cid}/adjust-credits")
    async def adjust_credits(cid: str, body: AdjustOtpCreditsIn,
                             user: dict = Depends(require_roles("super_admin"))):
        sub = await db.otp_subscriptions.find_one({"company_id": cid}, {"_id": 0})
        if not sub:
            # Auto-create a bare subscription so the credits can land
            sub = {
                "company_id": cid, "otp_plan_id": None, "status": "active",
                "started_at": _iso(_now()), "expires_at": None, "renewal_at": None,
                "included_quota_total": 0, "included_quota_used": 0,
                "included_quota_remaining": 0, "auto_renew": False,
                "created_at": _iso(_now()), "updated_at": _iso(_now()),
            }
            await db.otp_subscriptions.insert_one(sub)
        delta = int(body.delta)
        # Adjust remaining first, clamp to 0
        new_remaining = max(0, int(sub.get("included_quota_remaining", 0)) + delta)
        new_total = int(sub.get("included_quota_total", 0)) + max(0, delta)  # only grow total on positive
        await db.otp_subscriptions.update_one(
            {"company_id": cid},
            {"$set": {"included_quota_remaining": new_remaining,
                      "included_quota_total": new_total,
                      "updated_at": _iso(_now())}},
        )
        await _record_txn(
            cid, "admin_credit_adjust",
            included_delta=delta, source="admin",
            meta={"reason": body.reason, "operator": user.get("email")},
        )
        await audit("otp_admin_credits_adjusted", "otp_subscription", cid, user,
                    {"delta": delta, "reason": body.reason})
        return {"ok": True, "included_quota_remaining": new_remaining,
                "included_quota_total": new_total}

    # ═══════════════ Suspend / Activate ═══════════════
    @router.post("/tenants/{cid}/suspend")
    async def suspend(cid: str, body: SuspendOtpIn,
                       user: dict = Depends(require_roles("super_admin"))):
        r = await db.otp_subscriptions.update_one(
            {"company_id": cid},
            {"$set": {"status": "suspended", "suspended_at": _iso(_now()),
                      "suspended_reason": body.reason, "updated_at": _iso(_now())}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "No OTP subscription for this tenant")
        await _record_txn(cid, "admin_suspended", source="admin",
                           meta={"reason": body.reason, "operator": user.get("email")})
        await audit("otp_admin_suspended", "otp_subscription", cid, user, {"reason": body.reason})
        return {"ok": True}

    @router.post("/tenants/{cid}/activate")
    async def activate(cid: str, user: dict = Depends(require_roles("super_admin"))):
        r = await db.otp_subscriptions.update_one(
            {"company_id": cid},
            {"$set": {"status": "active", "suspended_at": None,
                      "suspended_reason": None, "updated_at": _iso(_now())}},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "No OTP subscription for this tenant")
        await _record_txn(cid, "admin_activated", source="admin",
                           meta={"operator": user.get("email")})
        await audit("otp_admin_activated", "otp_subscription", cid, user)
        return {"ok": True}

    # ═══════════════ Wallet adjust (general wallet, separate from OTP credits) ═══════════════
    @router.post("/tenants/{cid}/wallet-adjust")
    async def wallet_adjust(cid: str, body: WalletAdjustIn,
                            user: dict = Depends(require_roles("super_admin"))):
        wallet = await db.wallets.find_one_and_update(
            {"company_id": cid},
            {"$inc": {"balance_paise": int(body.delta_paise)},
             "$set": {"updated_at": _iso(_now())}},
            upsert=True, return_document=True,
        )
        # Also emit a wallet transaction for the audit trail
        try:
            await db.wallet_transactions.insert_one({
                "id": _uuid(), "company_id": cid,
                "type": "credit" if body.delta_paise > 0 else "debit",
                "amount_paise": abs(int(body.delta_paise)),
                "reason": body.reason, "source": "admin",
                "operator": user.get("email"),
                "created_at": _iso(_now()),
            })
        except Exception as e:
            log.warning(f"wallet_transactions insert failed: {e}")
        await audit("otp_admin_wallet_adjusted", "wallet", cid, user,
                    {"delta_paise": int(body.delta_paise), "reason": body.reason})
        return {"ok": True, "balance_paise": (wallet or {}).get("balance_paise", int(body.delta_paise))}

    # ═══════════════ OTP transaction ledger ═══════════════
    @router.get("/tenants/{cid}/ledger")
    async def ledger(cid: str,
                     txn_type: Optional[str] = None,
                     since: Optional[str] = None,
                     until: Optional[str] = None,
                     limit: int = 200,
                     user: dict = Depends(require_roles("super_admin"))):
        flt: Dict[str, Any] = {"company_id": cid}
        if txn_type: flt["transaction_type"] = txn_type
        if since: flt.setdefault("created_at", {})["$gte"] = since
        if until: flt.setdefault("created_at", {})["$lte"] = until
        rows = await db.otp_transactions.find(flt, {"_id": 0}) \
            .sort("created_at", -1).limit(limit).to_list(limit)
        return {"items": rows, "count": len(rows)}

    # ═══════════════ Tenant OTP requests (recent activity) ═══════════════
    @router.get("/tenants/{cid}/requests")
    async def tenant_requests(cid: str, status: Optional[str] = None, limit: int = 100,
                              user: dict = Depends(require_roles("super_admin"))):
        flt: Dict[str, Any] = {"company_id": cid}
        if status: flt["status"] = status
        rows = await db.otp_requests.find(flt, {"_id": 0, "otp_hash": 0, "otp_salt": 0}) \
            .sort("created_at", -1).limit(limit).to_list(limit)
        return {"items": rows, "count": len(rows)}

    # ═══════════════ CSV export ═══════════════
    @router.get("/tenants.csv")
    async def export_tenants_csv(user: dict = Depends(require_roles("super_admin"))):
        companies = await db.companies.find({}, {"_id": 0}).to_list(2000)
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["Company ID", "Name", "Email", "Plan", "Status",
                          "Credits Used", "Credits Remaining", "Credits Total",
                          "Wallet Balance ₹", "Active Keys", "Month Usage", "Last OTP"])
        for c in companies:
            row = await _build_tenant_row(c)
            plan_name = (row.get("otp_plan") or {}).get("name") or "—"
            writer.writerow([
                row["company_id"], row["name"], row["email"], plan_name,
                row["otp_status"], row["otp_credits_used"], row["otp_credits_remaining"],
                row["otp_credits_total"],
                round(row["wallet_balance_paise"] / 100, 2),
                row["api_keys_active"], row["month_usage"], row["last_otp_at"] or "—",
            ])
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=otp-tenants.csv"},
        )

    return router
