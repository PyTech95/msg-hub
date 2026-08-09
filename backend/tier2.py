"""
TIER-2 CPAAS DIFFERENTIATORS
  1. AI Reply Drafts        (POST /api/ai/draft-reply)
  2. Email Domain Verify    (CRUD /api/email-domains + verify)
  3. Journey / Flow Builder (CRUD /api/journeys + executor)
"""
from __future__ import annotations

import os
import re
import uuid
import asyncio
import logging
import secrets
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("tier2")


# ═══════════════ Pydantic models (module-level for Pydantic v2) ═══════════════
class AIReplyIn(BaseModel):
    contact_id: Optional[str] = None
    channel: Literal["whatsapp", "sms", "email", "slack"] = "whatsapp"
    thread_context: List[Dict[str, Any]] = Field(default_factory=list)
    tone: Literal["professional", "friendly", "empathetic", "concise"] = "friendly"
    variants: int = Field(default=3, ge=1, le=5)


class EmailDomainIn(BaseModel):
    domain: str  # e.g. mail.tezsandesh.digital
    from_name: Optional[str] = None
    from_email: Optional[str] = None


class JourneyNode(BaseModel):
    id: str
    type: Literal["send", "wait", "branch", "tag", "end"]
    # send-specific
    channel: Optional[Literal["sms", "whatsapp", "voice", "email", "slack"]] = None
    body: Optional[str] = None
    template_id: Optional[str] = None
    # wait-specific
    delay_seconds: Optional[int] = None
    # branch-specific: simple 'has tag' rule for v1
    branch_tag: Optional[str] = None
    on_true: Optional[str] = None
    on_false: Optional[str] = None
    # tag-specific
    tag_add: Optional[str] = None
    tag_remove: Optional[str] = None
    # linear next
    next_id: Optional[str] = None


class JourneyTrigger(BaseModel):
    type: Literal["manual", "tag_added", "contact_created", "schedule"] = "manual"
    tag: Optional[str] = None
    cron: Optional[str] = None


class JourneyIn(BaseModel):
    name: str
    description: Optional[str] = None
    trigger: JourneyTrigger
    nodes: List[JourneyNode]
    entry_node_id: str
    is_active: bool = False


class JourneyEnrolIn(BaseModel):
    contact_ids: List[str]


class ToneSuggestIn(BaseModel):
    contact_id: Optional[str] = None
    channel: Literal["whatsapp", "sms", "email", "slack"] = "whatsapp"
    text: Optional[str] = None


def build_tier2_router(*, db, current_user, audit, ADAPTERS, cflt):
    router = APIRouter(prefix="/api")

    def _now() -> datetime:
        return datetime.now(timezone.utc)

    def _iso(dt: datetime) -> str:
        return dt.astimezone(timezone.utc).isoformat()

    def _new_id() -> str:
        return str(uuid.uuid4())

    async def _ensure_indexes():
        await db.email_domains.create_index([("company_id", 1), ("domain", 1)], unique=True)
        await db.journeys.create_index([("company_id", 1), ("is_active", 1)])
        await db.journey_runs.create_index([("journey_id", 1), ("contact_id", 1)])
        await db.journey_runs.create_index([("status", 1), ("next_run_at", 1)])

    asyncio.create_task(_ensure_indexes())

    # ═══════════════ 1) AI REPLY DRAFTS ═══════════════
    @router.post("/ai/draft-reply")
    async def ai_draft_reply(body: AIReplyIn, user: dict = Depends(current_user)):
        # Pull last 10 messages of thread if contact_id given & context not supplied
        context = list(body.thread_context or [])
        if body.contact_id and not context:
            msgs = await db.messages.find(
                {"contact_id": body.contact_id, "channel": body.channel, **cflt(user)},
                {"_id": 0, "direction": 1, "body": 1, "created_at": 1},
            ).sort("created_at", -1).limit(10).to_list(10)
            context = list(reversed(msgs))
        # Compose prompt
        contact = None
        if body.contact_id:
            contact = await db.contacts.find_one({"id": body.contact_id, **cflt(user)},
                                                 {"_id": 0, "name": 1, "tags": 1})
        history_text = "\n".join(
            f"{'CUSTOMER' if m.get('direction') == 'inbound' else 'AGENT'}: {m.get('body', '')}"
            for m in context if m.get("body")
        ) or "(no prior messages)"

        instructions = (
            f"You are a customer-support agent replying on {body.channel}. "
            f"Tone: {body.tone}. "
            f"Reply to the CUSTOMER in ONE short paragraph (max 320 chars). "
            f"Do NOT include salutations like 'Dear customer'. "
            f"Do NOT explain your reasoning. Return only the reply text."
        )
        contact_hint = ""
        if contact:
            contact_hint = f"Customer name: {contact.get('name')}. Tags: {', '.join(contact.get('tags', []))}."

        api_key = os.environ.get("EMERGENT_LLM_KEY", "")
        if not api_key:
            return {"drafts": [], "error": "EMERGENT_LLM_KEY not configured"}

        try:
            from emergentintegrations.llm.chat import LlmChat, UserMessage
        except Exception as e:
            return {"drafts": [], "error": f"emergentintegrations import failed: {e}"}

        drafts: List[str] = []
        for i in range(body.variants):
            try:
                chat = LlmChat(
                    api_key=api_key,
                    session_id=f"reply_{_new_id()}",
                    system_message=f"{instructions}\n{contact_hint}",
                ).with_model("anthropic", "claude-sonnet-4-5")
                out = await chat.send_message(UserMessage(
                    text=f"Thread so far:\n{history_text}\n\nWrite variant #{i+1}."
                ))
                txt = (out or "").strip().strip('"').strip("'")
                if txt:
                    drafts.append(txt[:320])
            except Exception as e:
                log.warning("draft-reply variant %d failed: %s", i, e)
        await audit("ai_reply_drafted", "ai", body.contact_id or "-", user,
                    {"channel": body.channel, "variants": len(drafts)})
        return {"drafts": drafts, "channel": body.channel, "tone": body.tone}

    # ═══════════════ 2) EMAIL DOMAINS (SPF + DKIM) ═══════════════
    def _dkim_selector() -> str:
        return "tzs" + secrets.token_hex(3)

    def _mock_dkim_public_key() -> str:
        # 1024-bit RSA public key look-alike (mock for demo).
        return "v=DKIM1; k=rsa; p=" + "".join(secrets.choice("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/") for _ in range(216))

    @router.post("/email-domains")
    async def email_domain_create(body: EmailDomainIn, user: dict = Depends(current_user)):
        domain = body.domain.strip().lower()
        if not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", domain):
            raise HTTPException(400, "Invalid domain")
        selector = _dkim_selector()
        did = _new_id()
        rec = {
            "id": did,
            "company_id": user.get("company_id"),
            "domain": domain,
            "from_name": body.from_name or "",
            "from_email": (body.from_email or f"no-reply@{domain}").lower(),
            "dkim_selector": selector,
            "dkim_public_key": _mock_dkim_public_key(),
            "spf_record": "v=spf1 include:tezsandesh.digital ~all",
            "spf_verified": False,
            "dkim_verified": False,
            "dmarc_verified": False,
            "status": "pending",
            "created_at": _iso(_now()),
        }
        try:
            await db.email_domains.insert_one(rec)
        except Exception:
            raise HTTPException(409, "Domain already added for this tenant")
        await audit("email_domain_added", "email_domain", did, user, {"domain": domain})
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/email-domains")
    async def email_domain_list(user: dict = Depends(current_user)):
        return await db.email_domains.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(100)

    @router.delete("/email-domains/{did}")
    async def email_domain_delete(did: str, user: dict = Depends(current_user)):
        await db.email_domains.delete_one({"id": did, **cflt(user)})
        return {"ok": True}

    @router.post("/email-domains/{did}/verify")
    async def email_domain_verify(did: str, user: dict = Depends(current_user)):
        """Live DNS verification via dnspython. Marks each of SPF/DKIM/DMARC as verified
        only when the corresponding TXT record is actually published at the customer's
        DNS zone. Any partial pass still returns a report so admins can see what's missing."""
        rec = await db.email_domains.find_one({"id": did, **cflt(user)}, {"_id": 0})
        if not rec:
            raise HTTPException(404, "Not found")

        import dns.resolver
        import dns.exception

        def _txt(name: str) -> List[str]:
            try:
                answers = dns.resolver.resolve(name, "TXT", lifetime=5.0)
                out: List[str] = []
                for r in answers:
                    # dnspython returns bytes chunks; join them
                    if hasattr(r, "strings"):
                        out.append(b"".join(r.strings).decode("utf-8", errors="ignore"))
                    else:
                        out.append(str(r).strip('"'))
                return out
            except dns.exception.DNSException:
                return []
            except Exception:
                return []

        domain = rec["domain"]
        selector = rec.get("dkim_selector") or ""
        expected_dkim = rec.get("dkim_public_key") or ""

        # SPF at apex — accept any TXT that starts with "v=spf1"
        spf_records = _txt(domain)
        spf_ok = any(t.lower().startswith("v=spf1") for t in spf_records)

        # DKIM at selector._domainkey.domain — require it to contain our published public-key body
        dkim_records = _txt(f"{selector}._domainkey.{domain}") if selector else []
        # dnspython TXT strips quotes and joins chunks; we compare the key portion loosely
        pub_body = expected_dkim.split("p=", 1)[1] if "p=" in expected_dkim else expected_dkim
        dkim_ok = any(("p=" in t) and (pub_body[:32] in t) for t in dkim_records) if pub_body else \
                  any("v=DKIM1" in t for t in dkim_records)

        # DMARC at _dmarc.domain — any policy is fine
        dmarc_records = _txt(f"_dmarc.{domain}")
        dmarc_ok = any(t.lower().startswith("v=dmarc1") for t in dmarc_records)

        all_ok = spf_ok and dkim_ok and dmarc_ok
        await db.email_domains.update_one(
            {"id": did},
            {"$set": {"spf_verified": spf_ok, "dkim_verified": dkim_ok, "dmarc_verified": dmarc_ok,
                      "status": "verified" if all_ok else "partial" if (spf_ok or dkim_ok or dmarc_ok) else "pending",
                      "last_checked_at": _iso(_now()),
                      **({"verified_at": _iso(_now())} if all_ok else {})}},
        )
        await audit("email_domain_verified", "email_domain", did, user,
                    {"spf": spf_ok, "dkim": dkim_ok, "dmarc": dmarc_ok})
        return {
            "ok": all_ok,
            "spf_verified": spf_ok, "dkim_verified": dkim_ok, "dmarc_verified": dmarc_ok,
            "status": "verified" if all_ok else "partial" if (spf_ok or dkim_ok or dmarc_ok) else "pending",
            "found": {"spf": spf_records, "dkim": dkim_records, "dmarc": dmarc_records},
            "hint": None if all_ok else "Add the DNS records shown in the 'DNS records' dialog to your registrar and try again in a few minutes.",
        }

    # ═══════════════ 3) JOURNEY BUILDER ═══════════════
    def _validate_journey(nodes: List[JourneyNode], entry: str):
        ids = {n.id for n in nodes}
        if entry not in ids:
            raise HTTPException(400, f"entry_node_id '{entry}' not in nodes")
        for n in nodes:
            for ref_field, ref in (("next_id", n.next_id), ("on_true", n.on_true),
                                   ("on_false", n.on_false)):
                if ref and ref not in ids:
                    raise HTTPException(400, f"Node {n.id}.{ref_field} references missing node '{ref}'")

    @router.post("/journeys")
    async def journey_create(body: JourneyIn, user: dict = Depends(current_user)):
        _validate_journey(body.nodes, body.entry_node_id)
        jid = _new_id()
        rec = {
            "id": jid,
            "company_id": user.get("company_id"),
            "name": body.name,
            "description": body.description or "",
            "trigger": body.trigger.model_dump(),
            "nodes": [n.model_dump() for n in body.nodes],
            "entry_node_id": body.entry_node_id,
            "is_active": body.is_active,
            "stats": {"enrolled": 0, "completed": 0, "exited": 0},
            "created_at": _iso(_now()),
        }
        await db.journeys.insert_one(rec)
        await audit("journey_created", "journey", jid, user, {"name": body.name})
        return {k: v for k, v in rec.items() if k != "_id"}

    @router.get("/journeys")
    async def journey_list(user: dict = Depends(current_user)):
        return await db.journeys.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(200)

    @router.get("/journeys/{jid}")
    async def journey_get(jid: str, user: dict = Depends(current_user)):
        rec = await db.journeys.find_one({"id": jid, **cflt(user)}, {"_id": 0})
        if not rec:
            raise HTTPException(404, "Journey not found")
        # Runtime stats
        runs = await db.journey_runs.aggregate([
            {"$match": {"journey_id": jid}},
            {"$group": {"_id": "$status", "n": {"$sum": 1}}},
        ]).to_list(20)
        rec["runtime_stats"] = {r["_id"]: r["n"] for r in runs}
        return rec

    @router.patch("/journeys/{jid}")
    async def journey_update(jid: str, body: JourneyIn, user: dict = Depends(current_user)):
        _validate_journey(body.nodes, body.entry_node_id)
        r = await db.journeys.update_one(
            {"id": jid, **cflt(user)},
            {"$set": {
                "name": body.name, "description": body.description or "",
                "trigger": body.trigger.model_dump(),
                "nodes": [n.model_dump() for n in body.nodes],
                "entry_node_id": body.entry_node_id,
                "is_active": body.is_active,
                "updated_at": _iso(_now()),
            }},
        )
        if r.matched_count == 0:
            raise HTTPException(404, "Not found")
        return {"ok": True}

    @router.delete("/journeys/{jid}")
    async def journey_delete(jid: str, user: dict = Depends(current_user)):
        await db.journeys.delete_one({"id": jid, **cflt(user)})
        await db.journey_runs.delete_many({"journey_id": jid})
        return {"ok": True}

    @router.post("/journeys/{jid}/enrol")
    async def journey_enrol(jid: str, body: JourneyEnrolIn, user: dict = Depends(current_user)):
        j = await db.journeys.find_one({"id": jid, **cflt(user)}, {"_id": 0})
        if not j:
            raise HTTPException(404, "Journey not found")
        if not j.get("is_active"):
            raise HTTPException(400, "Journey is not active — enable it before enrolling contacts")
        docs = []
        for cid in body.contact_ids:
            docs.append({
                "id": _new_id(),
                "journey_id": jid,
                "contact_id": cid,
                "company_id": user.get("company_id"),
                "current_node_id": j["entry_node_id"],
                "status": "queued",  # queued | running | completed | exited | failed
                "next_run_at": _iso(_now()),
                "created_at": _iso(_now()),
                "trail": [],
            })
        if docs:
            await db.journey_runs.insert_many(docs)
            await db.journeys.update_one({"id": jid}, {"$inc": {"stats.enrolled": len(docs)}})
        return {"enrolled": len(docs)}

    @router.get("/journeys/{jid}/runs")
    async def journey_runs(jid: str, user: dict = Depends(current_user), limit: int = 100):
        j = await db.journeys.find_one({"id": jid, **cflt(user)}, {"_id": 0})
        if not j:
            raise HTTPException(404, "Journey not found")
        return await db.journey_runs.find({"journey_id": jid}, {"_id": 0}) \
            .sort("created_at", -1).limit(limit).to_list(limit)

    @router.get("/journeys/{jid}/analytics")
    async def journey_analytics(jid: str, user: dict = Depends(current_user)):
        """Per-node drop-off, completion, reach and DWELL analytics.
        Dwell time (`avg_dwell_sec`) = average seconds spent AT each node before advancing,
        computed from consecutive trail timestamps. Wait nodes will naturally show longer dwells.
        """
        j = await db.journeys.find_one({"id": jid, **cflt(user)}, {"_id": 0})
        if not j:
            raise HTTPException(404, "Journey not found")

        all_runs = await db.journey_runs.find({"journey_id": jid}, {"_id": 0}).to_list(10000)
        total_enrolled = len(all_runs)
        completed = sum(1 for r in all_runs if r.get("status") == "completed")
        exited = sum(1 for r in all_runs if r.get("status") in ("exited", "failed"))
        in_flight = sum(1 for r in all_runs if r.get("status") == "queued")

        # Pre-compute dwell samples: for each run's trail, seconds from trail[i].at → trail[i+1].at
        # attributed to trail[i].node_id
        dwell_samples: Dict[str, List[float]] = {}
        for r in all_runs:
            trail = r.get("trail") or []
            for i in range(len(trail) - 1):
                nid = trail[i].get("node_id")
                try:
                    t0 = datetime.fromisoformat(trail[i]["at"].replace("Z", "+00:00"))
                    t1 = datetime.fromisoformat(trail[i + 1]["at"].replace("Z", "+00:00"))
                    dwell_samples.setdefault(nid, []).append((t1 - t0).total_seconds())
                except Exception:
                    pass

        node_stats: List[Dict[str, Any]] = []
        for n in j.get("nodes", []):
            nid = n["id"]
            reached = advanced_from = dropped_here = 0
            for r in all_runs:
                trail_ids = [t.get("node_id") for t in (r.get("trail") or [])]
                on_trail = nid in trail_ids
                is_current = r.get("current_node_id") == nid
                if on_trail or is_current:
                    reached += 1
                if on_trail:
                    idx = trail_ids.index(nid)
                    if idx < len(trail_ids) - 1 or r.get("status") == "completed":
                        advanced_from += 1
                if is_current and r.get("status") in ("exited", "failed"):
                    dropped_here += 1

            deliveries = 0
            if n.get("type") == "send":
                deliveries = await db.messages.count_documents({
                    "journey_id": jid, "channel": n.get("channel"), "body": n.get("body"),
                    "company_id": user.get("company_id"),
                })

            drop_rate = round(100.0 * (reached - advanced_from) / reached, 1) if reached > 0 else 0.0
            samples = dwell_samples.get(nid, [])
            avg_dwell = round(sum(samples) / len(samples), 2) if samples else None
            max_dwell = round(max(samples), 2) if samples else None

            node_stats.append({
                "node_id": nid,
                "type": n.get("type"),
                "channel": n.get("channel"),
                "reached": reached,
                "advanced": advanced_from,
                "dropped_here": dropped_here,
                "deliveries": deliveries,
                "drop_rate_pct": drop_rate,
                "avg_dwell_sec": avg_dwell,
                "max_dwell_sec": max_dwell,
                "dwell_samples": len(samples),
            })

        return {
            "journey_id": jid,
            "totals": {
                "enrolled": total_enrolled,
                "completed": completed,
                "exited": exited,
                "in_flight": in_flight,
                "completion_rate_pct": round(100.0 * completed / total_enrolled, 1) if total_enrolled else 0.0,
            },
            "nodes": node_stats,
        }

    # ─────────── Auto-Tone Suggest ───────────
    @router.post("/ai/suggest-tone")
    async def ai_suggest_tone(body: ToneSuggestIn, user: dict = Depends(current_user)):
        """Return one of: friendly | professional | empathetic | concise
        based on the sentiment / register of the customer's most recent inbound message."""
        text = body.text
        if not text and body.contact_id:
            last = await db.messages.find_one(
                {"contact_id": body.contact_id, "channel": body.channel,
                 "direction": "inbound", **cflt(user)},
                {"_id": 0, "body": 1}, sort=[("created_at", -1)],
            )
            text = (last or {}).get("body")
        if not text:
            return {"tone": "friendly", "reason": "no_inbound_message"}

        # Cheap heuristic first — instant response for obvious cases
        low = text.lower().strip()
        signals = {
            "empathetic": ["frustrat", "angry", "upset", "sorry", "problem", "issue", "broken", "not work", "worst", "worried", "cancel", "refund", "complain", "delay"],
            "professional": ["invoice", "quote", "contract", "sla", "gst", "compliance", "kyc", "escalat", "regards", "official"],
            "concise": ["update", "eta", "status", "when", "ready", "done", "quick"],
        }
        for tone, kws in signals.items():
            if any(k in low for k in kws):
                return {"tone": tone, "reason": "heuristic", "text_used": text[:120]}

        # Fallback to Claude for ambiguous messages
        api_key = os.environ.get("EMERGENT_LLM_KEY", "")
        if not api_key:
            return {"tone": "friendly", "reason": "no_llm_key"}
        try:
            from emergentintegrations.llm.chat import LlmChat, UserMessage
            chat = LlmChat(
                api_key=api_key,
                session_id=f"tone_{_new_id()}",
                system_message=(
                    "Classify the customer message and return ONLY one word: "
                    "friendly, professional, empathetic, or concise. "
                    "Choose empathetic if the customer sounds upset/worried; "
                    "professional for formal/business context; "
                    "concise if they just want a quick status; "
                    "friendly otherwise."
                ),
            ).with_model("anthropic", "claude-sonnet-4-5")
            out = await chat.send_message(UserMessage(text=text[:500]))
            tone = (out or "").strip().lower().split()[0].strip(".,!?\"'")
            if tone not in ("friendly", "professional", "empathetic", "concise"):
                tone = "friendly"
            return {"tone": tone, "reason": "llm", "text_used": text[:120]}
        except Exception as e:
            log.warning("tone suggest fallback: %s", e)
            return {"tone": "friendly", "reason": f"llm_error: {e}"}

    # ─────────── Journey Templates ───────────
    JOURNEY_TEMPLATES: Dict[str, Dict[str, Any]] = {
        "welcome": {
            "name": "Welcome Series",
            "description": "Greet new contacts on WhatsApp, wait 24h, then send a follow-up on SMS if they haven't been tagged 'engaged'.",
            "trigger": {"type": "contact_created"},
            "entry": "greet",
            "nodes": [
                {"id": "greet", "type": "send", "channel": "whatsapp",
                 "body": "Hi {{name}}! Welcome to Tez Sandesh — reply anytime and our team will help.",
                 "next_id": "wait1"},
                {"id": "wait1", "type": "wait", "delay_seconds": 86400, "next_id": "check"},
                {"id": "check", "type": "branch", "branch_tag": "engaged",
                 "on_true": "tag_done", "on_false": "nudge"},
                {"id": "nudge", "type": "send", "channel": "sms",
                 "body": "{{name}}, just checking in — is there anything we can help you with?",
                 "next_id": "tag_done"},
                {"id": "tag_done", "type": "tag", "tag_add": "welcomed"},
            ],
        },
        "cart_abandonment": {
            "name": "Cart Abandonment",
            "description": "Nudge contacts tagged 'cart' after 1h, escalate to WhatsApp after 24h, close after 48h.",
            "trigger": {"type": "tag_added", "tag": "cart"},
            "entry": "wait_hour",
            "nodes": [
                {"id": "wait_hour", "type": "wait", "delay_seconds": 3600, "next_id": "email_nudge"},
                {"id": "email_nudge", "type": "send", "channel": "email",
                 "body": "Hi {{name}}, you left something behind in your cart. Complete your purchase in one click.",
                 "next_id": "wait_day"},
                {"id": "wait_day", "type": "wait", "delay_seconds": 82800, "next_id": "wa_nudge"},
                {"id": "wa_nudge", "type": "send", "channel": "whatsapp",
                 "body": "{{name}}, last chance — your cart expires today. Reply YES to reserve.",
                 "next_id": "wait_final"},
                {"id": "wait_final", "type": "wait", "delay_seconds": 86400, "next_id": "close"},
                {"id": "close", "type": "tag", "tag_add": "cart_lost", "tag_remove": "cart"},
            ],
        },
        "overdue_reminder": {
            "name": "Overdue Payment Reminder",
            "description": "Firm-but-friendly overdue payment chase across SMS → WhatsApp → Voice.",
            "trigger": {"type": "tag_added", "tag": "overdue"},
            "entry": "sms_reminder",
            "nodes": [
                {"id": "sms_reminder", "type": "send", "channel": "sms",
                 "body": "Reminder: your invoice is overdue. Please clear it to avoid service disruption.",
                 "next_id": "wait_2d"},
                {"id": "wait_2d", "type": "wait", "delay_seconds": 172800, "next_id": "wa_reminder"},
                {"id": "wa_reminder", "type": "send", "channel": "whatsapp",
                 "body": "{{name}}, your invoice is now 2 days overdue. Tap to pay: https://pay.example.com",
                 "next_id": "wait_3d"},
                {"id": "wait_3d", "type": "wait", "delay_seconds": 259200, "next_id": "voice_call"},
                {"id": "voice_call", "type": "send", "channel": "voice",
                 "body": "Automated call: Your invoice is 5 days overdue. Please contact accounts.",
                 "next_id": "flag"},
                {"id": "flag", "type": "tag", "tag_add": "collections"},
            ],
        },
    }

    @router.get("/journeys/templates/list")
    async def journey_templates_list(user: dict = Depends(current_user)):
        return [{"key": k, "name": v["name"], "description": v["description"],
                 "node_count": len(v["nodes"])} for k, v in JOURNEY_TEMPLATES.items()]

    @router.post("/journeys/templates/{key}")
    async def journey_template_create(key: str, user: dict = Depends(current_user)):
        tpl = JOURNEY_TEMPLATES.get(key)
        if not tpl:
            raise HTTPException(404, "Unknown template")
        jid = _new_id()
        rec = {
            "id": jid, "company_id": user.get("company_id"),
            "name": tpl["name"], "description": tpl["description"],
            "trigger": tpl["trigger"],
            "nodes": tpl["nodes"],
            "entry_node_id": tpl["entry"],
            "is_active": False,
            "stats": {"enrolled": 0, "completed": 0, "exited": 0},
            "created_at": _iso(_now()),
        }
        await db.journeys.insert_one(rec)
        await audit("journey_from_template", "journey", jid, user, {"template": key})
        return {k: v for k, v in rec.items() if k != "_id"}

    # ─────────── Executor loop ───────────
    async def _execute_node(run: dict, node: dict) -> Optional[str]:
        """Executes a single node, returns the next node id or None if end."""
        ntype = node.get("type")
        if ntype == "send":
            adapter = ADAPTERS.get(node.get("channel") or "sms")
            contact = await db.contacts.find_one({"id": run["contact_id"]}, {"_id": 0})
            if contact and adapter:
                try:
                    await adapter.send(contact.get("phone") or contact.get("email") or "",
                                       node.get("body") or "")
                    # Log outbound
                    await db.messages.insert_one({
                        "id": _new_id(), "channel": node.get("channel"),
                        "contact_id": contact["id"], "direction": "outbound",
                        "body": node.get("body") or "", "status": "sent",
                        "provider_message_id": f"jrn_{secrets.token_hex(6)}",
                        "campaign_id": None, "journey_id": run["journey_id"],
                        "company_id": run.get("company_id"),
                        "created_at": _iso(_now()), "updated_at": _iso(_now()),
                    })
                except Exception as e:
                    log.warning("journey send failed: %s", e)
            return node.get("next_id")
        if ntype == "wait":
            # Waiting is handled by scheduler (next_run_at); node returns next_id but we
            # short-circuit in the loop before calling this for wait.
            return node.get("next_id")
        if ntype == "branch":
            tag = node.get("branch_tag") or ""
            contact = await db.contacts.find_one({"id": run["contact_id"]}, {"_id": 0, "tags": 1}) or {}
            has = tag in (contact.get("tags") or [])
            return node.get("on_true") if has else node.get("on_false")
        if ntype == "tag":
            add_t = node.get("tag_add")
            rem_t = node.get("tag_remove")
            upd: Dict[str, Any] = {}
            if add_t:
                upd["$addToSet"] = {"tags": add_t}
            if rem_t:
                upd["$pull"] = {"tags": rem_t}
            if upd:
                await db.contacts.update_one({"id": run["contact_id"]}, upd)
            return node.get("next_id")
        # end / unknown
        return None

    async def _run_journeys_tick():
        """Every 5 sec: pick up runs whose next_run_at is due, advance one step.
        Wait nodes are handled by setting next_run_at in the future and status stays 'queued'."""
        while True:
            try:
                due = await db.journey_runs.find(
                    {"status": "queued", "next_run_at": {"$lte": _iso(_now())}},
                    {"_id": 0},
                ).limit(50).to_list(50)
                for run in due:
                    j = await db.journeys.find_one({"id": run["journey_id"], "is_active": True}, {"_id": 0})
                    if not j:
                        await db.journey_runs.update_one({"id": run["id"]},
                                                         {"$set": {"status": "exited"}})
                        continue
                    node = next((n for n in j["nodes"] if n["id"] == run["current_node_id"]), None)
                    if not node:
                        await db.journey_runs.update_one({"id": run["id"]},
                                                         {"$set": {"status": "completed"}})
                        continue
                    # Wait node: schedule for the future and stay queued
                    if node["type"] == "wait" and node.get("delay_seconds"):
                        next_run = _iso(_now() + timedelta(seconds=node["delay_seconds"]))
                        await db.journey_runs.update_one(
                            {"id": run["id"]},
                            {"$set": {"current_node_id": node.get("next_id") or "",
                                      "next_run_at": next_run},
                             "$push": {"trail": {"node_id": node["id"], "type": "wait",
                                                 "at": _iso(_now())}}},
                        )
                        continue
                    next_id = await _execute_node(run, node)
                    trail_entry = {"node_id": node["id"], "type": node["type"], "at": _iso(_now())}
                    if next_id:
                        await db.journey_runs.update_one(
                            {"id": run["id"]},
                            {"$set": {"current_node_id": next_id, "next_run_at": _iso(_now())},
                             "$push": {"trail": trail_entry}},
                        )
                    else:
                        await db.journey_runs.update_one(
                            {"id": run["id"]},
                            {"$set": {"status": "completed",
                                      "completed_at": _iso(_now())},
                             "$push": {"trail": trail_entry}},
                        )
                        await db.journeys.update_one({"id": run["journey_id"]},
                                                     {"$inc": {"stats.completed": 1}})
            except Exception as e:
                log.warning("journey tick failed: %s", e)
            await asyncio.sleep(5)

    asyncio.create_task(_run_journeys_tick())

    return router
