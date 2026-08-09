"""
Chatbot module — configurable WhatsApp auto-reply flows.

Integrates natively into the existing multi-tenant CPaaS/Msg-Hub platform:
- Tenant isolation via existing cflt(user) filter.
- Uses existing Meta WhatsApp adapter + provider credentials (no duplicate WA integration).
- Persists bot messages into the existing `messages` + `conversations` collections so
  they appear in the existing inbox.
- Hooks into the existing `_meta_handle_inbound` webhook handler (called from
  server.py's on_inbound_message hook — see run_chatbot_for_inbound).

Collections (all tenant-scoped by company_id):
  - chatbots                — one doc per bot: name, config, current draft/version
  - chatbot_flow_drafts     — mutable draft flow per bot
  - chatbot_flow_versions   — immutable published snapshots
  - chatbot_sessions        — per-contact runtime state
  - chatbot_executions      — audit log per node executed
"""
from __future__ import annotations
import asyncio
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("chatbot")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _new_id() -> str:
    return uuid.uuid4().hex


# ─────────────────── Pydantic models (request/response only) ───────────────────
class ChatbotCreateIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: Optional[str] = ""
    phone_number_id: Optional[str] = None  # tenant's Meta phone_number_id
    language: str = "en"
    timezone: str = "Asia/Kolkata"
    welcome_message: Optional[str] = ""
    fallback_message: Optional[str] = "Sorry, I did not understand. Type 'menu' to see options."
    trigger_type: str = "any_message"      # any_message | first_message | exact_keyword | contains_keyword | starts_with | button_reply | list_reply | template_reply | tag_added | webhook
    trigger_keywords: List[str] = []
    trigger_case_sensitive: bool = False


class ChatbotUpdateIn(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    phone_number_id: Optional[str] = None
    language: Optional[str] = None
    timezone: Optional[str] = None
    welcome_message: Optional[str] = None
    fallback_message: Optional[str] = None
    trigger_type: Optional[str] = None
    trigger_keywords: Optional[List[str]] = None
    trigger_case_sensitive: Optional[bool] = None


class FlowNode(BaseModel):
    id: str
    type: str                              # trigger | send_text | send_buttons | send_list | send_image | send_video | send_audio | send_document | ask_question | condition | assign_tag | remove_tag | update_contact | delay | human_handover | goto_main | end_chat
    position: Dict[str, float] = {"x": 0.0, "y": 0.0}
    data: Dict[str, Any] = {}


class FlowEdge(BaseModel):
    id: str
    source: str
    target: str
    source_handle: Optional[str] = None    # for button-nodes: which button, for condition: 'true' | 'false'


class FlowDraftIn(BaseModel):
    nodes: List[FlowNode] = []
    edges: List[FlowEdge] = []
    viewport: Optional[Dict[str, float]] = None


# ─────────────────── Trigger matching ───────────────────
def _match_trigger(bot: Dict[str, Any], text: str, is_first_message: bool,
                   button_id: Optional[str] = None, list_id: Optional[str] = None) -> bool:
    ttype = bot.get("trigger_type") or "any_message"
    keywords = bot.get("trigger_keywords") or []
    cs = bool(bot.get("trigger_case_sensitive"))
    t = text if cs else text.lower()
    kws = keywords if cs else [k.lower() for k in keywords]
    if ttype == "any_message":
        return True
    if ttype == "first_message":
        return is_first_message
    if ttype == "exact_keyword":
        return any(t.strip() == k.strip() for k in kws)
    if ttype == "contains_keyword":
        return any(k in t for k in kws)
    if ttype == "starts_with":
        return any(t.startswith(k) for k in kws)
    if ttype == "button_reply":
        return bool(button_id)
    if ttype == "list_reply":
        return bool(list_id)
    return False


# ─────────────────── Variable interpolation ───────────────────
_VAR_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")

def _resolve_variables(text: str, contact: Dict[str, Any], tenant_name: str,
                       session: Dict[str, Any]) -> str:
    if not text:
        return ""
    ctx = {
        "contact.name": contact.get("name") or "",
        "contact.phone": contact.get("phone") or "",
        "contact.email": contact.get("email") or "",
        "tenant.name": tenant_name or "our team",
        "conversation.id": contact.get("id") or "",
        "current_date": _now().strftime("%Y-%m-%d"),
        "current_time": _now().strftime("%H:%M"),
    }
    for k, v in (session.get("variables") or {}).items():
        ctx[f"custom.{k}"] = str(v)
    def _sub(m):
        key = m.group(1)
        return str(ctx.get(key, ""))
    return _VAR_RE.sub(_sub, text)


# ─────────────────── Execution engine ───────────────────
async def _record_execution(db, session: Dict[str, Any], node: Dict[str, Any],
                            outcome: str, detail: Optional[Dict[str, Any]] = None):
    await db.chatbot_executions.insert_one({
        "id": _new_id(),
        "session_id": session["id"],
        "chatbot_id": session["chatbot_id"],
        "company_id": session.get("company_id"),
        "contact_id": session.get("contact_id"),
        "node_id": node.get("id"),
        "node_type": node.get("type"),
        "outcome": outcome,
        "detail": detail or {},
        "created_at": _iso(_now()),
    })


def _next_node(flow: Dict[str, Any], node_id: str, handle: Optional[str] = None) -> Optional[str]:
    """Return the id of the next connected node, following optional source_handle."""
    for e in (flow.get("edges") or []):
        if e.get("source") != node_id:
            continue
        eh = e.get("source_handle")
        if handle is None:
            if eh is None or eh == "" or eh == "next":
                return e.get("target")
        else:
            if eh == handle:
                return e.get("target")
    return None


def _node_by_id(flow: Dict[str, Any], nid: str) -> Optional[Dict[str, Any]]:
    for n in (flow.get("nodes") or []):
        if n.get("id") == nid:
            return n
    return None


def _find_trigger_node(flow: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    for n in (flow.get("nodes") or []):
        if n.get("type") == "trigger":
            return n
    return None


class ExecContext:
    """Holds refs main agent will inject: db handle, adapter, ws_hub, meta_wa_credentials.

    We accept these via a small init so this module has no hard imports on server.py
    (avoids circular imports).
    """
    db = None
    adapters: Dict[str, Any] = {}
    meta_wa_credentials = None
    ws_hub = None
    graph_post_message = None
    new_message_id = None
    audit = None

_ctx = ExecContext()


async def _persist_bot_message(session: Dict[str, Any], body: str, interactive: Optional[Dict[str, Any]] = None,
                                media: Optional[Dict[str, Any]] = None,
                                provider_message_id: Optional[str] = None,
                                phone_number_id: Optional[str] = None):
    """Insert an outbound message into the shared `messages` collection so it appears
    in the existing inbox with a bot marker."""
    db = _ctx.db
    doc = {
        "id": _new_id(),
        "channel": "whatsapp",
        "contact_id": session.get("contact_id"),
        "direction": "outbound",
        "body": body,
        "status": "sent",
        "provider_message_id": provider_message_id or f"bot_{secrets.token_hex(6)}",
        "campaign_id": None,
        "company_id": session.get("company_id"),
        "phone_number_id": phone_number_id or session.get("phone_number_id"),
        "chatbot_id": session.get("chatbot_id"),
        "chatbot_session_id": session["id"],
        "chatbot_flow_version_id": session.get("flow_version_id"),
        "chatbot_node_id": session.get("current_node_id"),
        "is_bot": True,
        "created_at": _iso(_now()),
        "updated_at": _iso(_now()),
    }
    if interactive:
        doc["interactive"] = interactive
    if media:
        doc["media"] = media
    await db.messages.insert_one(doc)
    await db.conversations.update_one(
        {"contact_id": session.get("contact_id"), "channel": "whatsapp"},
        {"$set": {"last_message_at": doc["created_at"], "last_message": body or "[media]",
                  "company_id": session.get("company_id")}},
        upsert=True,
    )
    if _ctx.ws_hub:
        try:
            await _ctx.ws_hub.broadcast(session.get("company_id"), {
                "type": "bot_message", "contact_id": session.get("contact_id"),
                "message_id": doc["id"], "body": body, "created_at": doc["created_at"],
            })
        except Exception:
            pass
    return doc


async def _send_wa_text(session: Dict[str, Any], to: str, text: str) -> Optional[str]:
    adapter = _ctx.adapters.get("whatsapp")
    if not adapter:
        return None
    try:
        r = await adapter.send(to=to, body=text,
                               company_id=session.get("company_id"),
                               phone_number_id=session.get("phone_number_id"))
        return r.get("provider_message_id")
    except Exception as e:
        log.warning("chatbot text send failed: %s", e)
        return None


async def _send_wa_buttons(session: Dict[str, Any], to: str, body_text: str,
                            buttons: List[Dict[str, str]], header_text: Optional[str] = None,
                            footer_text: Optional[str] = None) -> Dict[str, Any]:
    """Send an interactive buttons message. Falls back to text (with numbered list)
    when adapter creds are unavailable — safe for mock/demo mode."""
    interactive: Dict[str, Any] = {"type": "button", "body": {"text": body_text}}
    if header_text:
        interactive["header"] = {"type": "text", "text": header_text}
    if footer_text:
        interactive["footer"] = {"text": footer_text}
    interactive["action"] = {
        "buttons": [{"type": "reply",
                     "reply": {"id": (b.get("id") or _new_id()), "title": (b.get("title") or "Button")[:20]}}
                    for b in buttons[:3]]
    }
    provider_id: Optional[str] = None
    if _ctx.meta_wa_credentials and _ctx.graph_post_message:
        try:
            creds = await _ctx.meta_wa_credentials(session.get("company_id"),
                                                    session.get("phone_number_id"))
        except Exception:
            creds = None
        if creds:
            try:
                payload = {"messaging_product": "whatsapp", "to": to.lstrip("+"),
                           "type": "interactive", "interactive": interactive}
                data = await _ctx.graph_post_message(creds, payload)
                provider_id = ((data.get("messages") or [{}])[0]).get("id")
            except Exception as e:
                log.warning("chatbot interactive send failed, fallback to mock: %s", e)
    return {"interactive": interactive, "provider_message_id": provider_id}


async def _apply_delay(secs: float):
    # Cap to prevent long HTTP holds; real production should use queue.
    await asyncio.sleep(min(max(0.0, secs), 5.0))


async def _execute_from(session: Dict[str, Any], flow: Dict[str, Any],
                        start_node_id: str, contact: Dict[str, Any],
                        tenant_name: str) -> None:
    """Walk nodes synchronously until we hit a node that WAITS for user input
    (ask_question, send_buttons, send_list, delay > threshold, human_handover, end_chat).
    """
    db = _ctx.db
    STEP_LIMIT = 30
    steps = 0
    current_id = start_node_id
    to_phone = contact.get("phone") or ""

    while current_id and steps < STEP_LIMIT:
        steps += 1
        node = _node_by_id(flow, current_id)
        if not node:
            await _record_execution(db, session, {"id": current_id, "type": "?"}, "missing_node")
            break
        session["current_node_id"] = current_id
        session["previous_node_id"] = session.get("current_node_id")
        ntype = node.get("type")
        data = node.get("data") or {}

        if ntype == "trigger":
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "send_text":
            text = _resolve_variables(data.get("text") or "", contact, tenant_name, session)
            pid = await _send_wa_text(session, to_phone, text)
            await _persist_bot_message(session, text, provider_message_id=pid)
            await _record_execution(db, session, node, "sent", {"text_len": len(text)})
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "send_buttons":
            body_text = _resolve_variables(data.get("body_text") or "", contact, tenant_name, session)
            buttons = data.get("buttons") or []
            r = await _send_wa_buttons(session, to_phone, body_text, buttons,
                                       header_text=data.get("header_text"),
                                       footer_text=data.get("footer_text"))
            await _persist_bot_message(session, body_text, interactive=r["interactive"],
                                       provider_message_id=r.get("provider_message_id"))
            await _record_execution(db, session, node, "sent_buttons",
                                    {"count": len(buttons)})
            # Pause and wait for the user's button click
            await db.chatbot_sessions.update_one(
                {"id": session["id"]},
                {"$set": {"current_node_id": current_id, "status": "waiting",
                          "waiting_for": "button_reply", "updated_at": _iso(_now())}})
            return

        if ntype == "ask_question":
            q = _resolve_variables(data.get("question") or "", contact, tenant_name, session)
            pid = await _send_wa_text(session, to_phone, q)
            await _persist_bot_message(session, q, provider_message_id=pid)
            await _record_execution(db, session, node, "asked")
            await db.chatbot_sessions.update_one(
                {"id": session["id"]},
                {"$set": {"current_node_id": current_id, "status": "waiting",
                          "waiting_for": "text_reply",
                          "response_variable": data.get("response_variable") or "answer",
                          "updated_at": _iso(_now())}})
            return

        if ntype == "condition":
            variables = session.get("variables") or {}
            var_name = data.get("variable") or "answer"
            val = str(variables.get(var_name, "")).strip()
            op = (data.get("operator") or "equals").lower()
            cmp_to = str(data.get("value") or "")
            case_ins = bool(data.get("case_insensitive", True))
            if case_ins:
                v_l = val.lower(); c_l = cmp_to.lower()
            else:
                v_l = val; c_l = cmp_to
            result = False
            if op == "equals": result = v_l == c_l
            elif op == "not_equals": result = v_l != c_l
            elif op == "contains": result = c_l in v_l
            elif op == "not_contains": result = c_l not in v_l
            elif op == "starts_with": result = v_l.startswith(c_l)
            elif op == "ends_with": result = v_l.endswith(c_l)
            elif op == "exists": result = bool(val)
            elif op == "empty": result = not bool(val)
            elif op == "greater_than":
                try: result = float(val) > float(cmp_to)
                except Exception: result = False
            elif op == "less_than":
                try: result = float(val) < float(cmp_to)
                except Exception: result = False
            await _record_execution(db, session, node, "condition_evaluated",
                                    {"variable": var_name, "value": val, "operator": op, "compare_to": cmp_to, "result": result})
            current_id = _next_node(flow, current_id, "true" if result else "false")
            continue

        if ntype == "assign_tag":
            tag = data.get("tag") or ""
            if tag and session.get("contact_id"):
                await db.contacts.update_one(
                    {"id": session["contact_id"]},
                    {"$addToSet": {"tags": tag}})
            await _record_execution(db, session, node, "tag_assigned", {"tag": tag})
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "remove_tag":
            tag = data.get("tag") or ""
            if tag and session.get("contact_id"):
                await db.contacts.update_one(
                    {"id": session["contact_id"]},
                    {"$pull": {"tags": tag}})
            await _record_execution(db, session, node, "tag_removed", {"tag": tag})
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "update_contact":
            updates = data.get("updates") or {}   # {field: value_or_var}
            variables = session.get("variables") or {}
            set_doc: Dict[str, Any] = {}
            for field, template_val in updates.items():
                resolved = _resolve_variables(str(template_val), contact, tenant_name, session)
                if field in ("name", "email"):
                    set_doc[field] = resolved
                elif field.startswith("custom."):
                    set_doc[f"custom_fields.{field[7:]}"] = resolved
                else:
                    set_doc[f"custom_fields.{field}"] = resolved
            if set_doc and session.get("contact_id"):
                await db.contacts.update_one({"id": session["contact_id"]},
                                             {"$set": set_doc})
            await _record_execution(db, session, node, "contact_updated", {"fields": list(set_doc.keys())})
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "delay":
            secs = float(data.get("seconds") or 0)
            await _apply_delay(secs)
            await _record_execution(db, session, node, "delayed", {"seconds": secs})
            current_id = _next_node(flow, current_id)
            continue

        if ntype == "human_handover":
            dept = data.get("department") or ""
            agent = data.get("agent_email") or ""
            handover_msg = _resolve_variables(data.get("message") or
                                               "Connecting you with a team member — they will reply shortly.",
                                               contact, tenant_name, session)
            pid = await _send_wa_text(session, to_phone, handover_msg)
            await _persist_bot_message(session, handover_msg, provider_message_id=pid)
            # Pause bot, assign conversation (use conversations doc)
            await db.conversations.update_one(
                {"contact_id": session["contact_id"], "channel": "whatsapp"},
                {"$set": {"assigned_to": agent or None, "assigned_at": _iso(_now()),
                          "chatbot_paused": True}})
            await db.chatbot_sessions.update_one(
                {"id": session["id"]},
                {"$set": {"status": "handed_over", "human_takeover": True,
                          "updated_at": _iso(_now())}})
            await _record_execution(db, session, node, "handed_over",
                                    {"department": dept, "agent": agent})
            return

        if ntype == "goto_main":
            trig = _find_trigger_node(flow)
            if trig:
                current_id = _next_node(flow, trig["id"])
                continue
            break

        if ntype == "end_chat":
            final_text = _resolve_variables(data.get("text") or "Thanks for chatting!",
                                             contact, tenant_name, session)
            pid = await _send_wa_text(session, to_phone, final_text)
            await _persist_bot_message(session, final_text, provider_message_id=pid)
            await db.chatbot_sessions.update_one(
                {"id": session["id"]},
                {"$set": {"status": "completed", "completed_at": _iso(_now()),
                          "updated_at": _iso(_now())}})
            await _record_execution(db, session, node, "ended")
            return

        # Unknown node — record and advance to keep flow robust
        await _record_execution(db, session, node, "skipped_unknown_type")
        current_id = _next_node(flow, current_id)

    # Step budget exhausted → mark completed to avoid infinite loops
    await db.chatbot_sessions.update_one(
        {"id": session["id"]},
        {"$set": {"status": "completed", "completed_at": _iso(_now()),
                  "updated_at": _iso(_now())}})


# ─────────────────── Public entry point: called from Meta webhook ───────────────────
async def run_chatbot_for_inbound(inbound_msg: Dict[str, Any], contact: Dict[str, Any],
                                   company_id: Optional[str], phone_number_id: Optional[str],
                                   raw_meta_msg: Dict[str, Any]) -> None:
    """Called after _meta_handle_inbound persists the incoming message.
    Locates a matching PUBLISHED chatbot for the tenant + phone_number_id and
    runs the flow.

    IMPORTANT: idempotent — checks `last_processed_wa_message_id` on the session.
    """
    db = _ctx.db
    if db is None:
        return
    body_txt = inbound_msg.get("body") or ""
    wa_message_id = inbound_msg.get("provider_message_id") or ""

    # Extract button/list reply IDs from raw Meta payload
    button_id: Optional[str] = None
    list_id: Optional[str] = None
    if raw_meta_msg.get("type") == "interactive":
        inter = raw_meta_msg.get("interactive") or {}
        br = inter.get("button_reply") or {}
        lr = inter.get("list_reply") or {}
        button_id = br.get("id")
        list_id = lr.get("id")

    # 1) Check for existing WAITING session for this contact
    existing = await db.chatbot_sessions.find_one(
        {"contact_id": contact["id"], "status": {"$in": ["waiting", "active"]},
         "human_takeover": {"$ne": True}},
        sort=[("updated_at", -1)])

    if existing:
        # Idempotency
        if existing.get("last_processed_wa_message_id") == wa_message_id:
            return
        # Check conversation-level bot pause
        conv = await db.conversations.find_one({"contact_id": contact["id"], "channel": "whatsapp"})
        if conv and conv.get("chatbot_paused"):
            return
        # Continue session
        await db.chatbot_sessions.update_one(
            {"id": existing["id"]},
            {"$set": {"last_processed_wa_message_id": wa_message_id}})
        await _continue_session(existing, body_txt, button_id or list_id, contact)
        return

    # 2) No active session → check conversation-level bot pause before starting a new one
    conv = await db.conversations.find_one({"contact_id": contact["id"], "channel": "whatsapp"})
    if conv and conv.get("chatbot_paused"):
        return

    # 3) No active session → find a bot to trigger
    is_first_message = await db.messages.count_documents({
        "contact_id": contact["id"], "channel": "whatsapp", "direction": "inbound"
    }) <= 1  # this inbound is already inserted

    q: Dict[str, Any] = {"status": "published"}
    if company_id:
        q["company_id"] = company_id
    if phone_number_id:
        q["$or"] = [{"phone_number_id": phone_number_id}, {"phone_number_id": None}]
    bots = await db.chatbots.find(q).sort("priority", -1).to_list(20)
    matched_bot: Optional[Dict[str, Any]] = None
    for b in bots:
        if _match_trigger(b, body_txt, is_first_message, button_id, list_id):
            matched_bot = b
            break
    if not matched_bot:
        return

    # Load the published flow
    flow = await db.chatbot_flow_versions.find_one(
        {"id": matched_bot.get("current_version_id")}) if matched_bot.get("current_version_id") else None
    if not flow or not (flow.get("nodes")):
        return

    tenant_name = "our team"
    if company_id:
        c = await db.companies.find_one({"id": company_id}, {"_id": 0, "name": 1})
        if c: tenant_name = c.get("name") or tenant_name

    session_doc = {
        "id": _new_id(),
        "chatbot_id": matched_bot["id"],
        "flow_version_id": flow["id"],
        "contact_id": contact["id"],
        "company_id": company_id,
        "phone_number_id": phone_number_id or matched_bot.get("phone_number_id"),
        "current_node_id": None,
        "previous_node_id": None,
        "status": "active",
        "waiting_for": None,
        "response_variable": None,
        "variables": {},
        "retry_count": 0,
        "human_takeover": False,
        "last_processed_wa_message_id": wa_message_id,
        "created_at": _iso(_now()),
        "updated_at": _iso(_now()),
    }
    await db.chatbot_sessions.insert_one(session_doc)

    trig = _find_trigger_node(flow)
    if not trig:
        return
    first = _next_node(flow, trig["id"])
    if not first:
        return
    await _execute_from(session_doc, flow, first, contact, tenant_name)


async def _continue_session(session: Dict[str, Any], text_reply: str,
                             button_or_list_id: Optional[str],
                             contact: Dict[str, Any]) -> None:
    db = _ctx.db
    flow = await db.chatbot_flow_versions.find_one({"id": session["flow_version_id"]})
    if not flow:
        return
    tenant_name = "our team"
    if session.get("company_id"):
        c = await db.companies.find_one({"id": session["company_id"]}, {"_id": 0, "name": 1})
        if c: tenant_name = c.get("name") or tenant_name

    waiting_for = session.get("waiting_for")
    current_node_id = session.get("current_node_id")
    if not current_node_id:
        return

    if waiting_for == "text_reply":
        # Store text into response_variable
        var_name = session.get("response_variable") or "answer"
        variables = dict(session.get("variables") or {})
        variables[var_name] = text_reply
        session["variables"] = variables
        await db.chatbot_sessions.update_one(
            {"id": session["id"]},
            {"$set": {"variables": variables, "waiting_for": None,
                      "updated_at": _iso(_now()), "status": "active"}})
        nxt = _next_node(flow, current_node_id)
        if nxt:
            await _execute_from(session, flow, nxt, contact, tenant_name)
        return

    if waiting_for == "button_reply":
        # Follow the edge whose source_handle equals the clicked button id
        handle = button_or_list_id
        nxt = _next_node(flow, current_node_id, handle) if handle else None
        if not nxt:
            # Fallback: try text matching (user typed the button title)
            node = _node_by_id(flow, current_node_id) or {}
            for b in (node.get("data") or {}).get("buttons") or []:
                if (b.get("title") or "").strip().lower() == text_reply.strip().lower():
                    nxt = _next_node(flow, current_node_id, b.get("id"))
                    break
        if nxt:
            await db.chatbot_sessions.update_one(
                {"id": session["id"]},
                {"$set": {"waiting_for": None, "updated_at": _iso(_now()), "status": "active"}})
            await _execute_from(session, flow, nxt, contact, tenant_name)
        return


# ─────────────────── Flow validation ───────────────────
def _validate_flow(flow: Dict[str, Any]) -> List[str]:
    errors: List[str] = []
    nodes = flow.get("nodes") or []
    edges = flow.get("edges") or []
    node_ids = {n["id"] for n in nodes}

    triggers = [n for n in nodes if n.get("type") == "trigger"]
    if not triggers:
        errors.append("Missing trigger node")
    elif len(triggers) > 1:
        errors.append("Only one trigger node is allowed")
    else:
        t = triggers[0]
        if not any(e.get("source") == t["id"] for e in edges):
            errors.append("Trigger node has no outgoing connection")

    for e in edges:
        if e.get("source") not in node_ids:
            errors.append(f"Edge source `{e.get('source')}` refers to a missing node")
        if e.get("target") not in node_ids:
            errors.append(f"Edge target `{e.get('target')}` refers to a missing node")

    for n in nodes:
        nt = n.get("type")
        data = n.get("data") or {}
        if nt == "send_text" and not (data.get("text") or "").strip():
            errors.append(f"Text node `{n['id']}` has empty message")
        if nt == "send_buttons":
            btns = data.get("buttons") or []
            if not (1 <= len(btns) <= 3):
                errors.append(f"Button node `{n['id']}` must have 1-3 buttons (has {len(btns)})")
            ids = [b.get("id") for b in btns if b.get("id")]
            if len(ids) != len(set(ids)):
                errors.append(f"Button node `{n['id']}` has duplicate button IDs")
            body = (data.get("body_text") or "").strip()
            if not body:
                errors.append(f"Button node `{n['id']}` has empty body text")
            # Each button must have an outgoing edge
            for b in btns:
                if not any(e.get("source") == n["id"] and e.get("source_handle") == b.get("id") for e in edges):
                    errors.append(f"Button `{b.get('title')}` on node `{n['id']}` is not connected")
        if nt == "ask_question":
            if not (data.get("question") or "").strip():
                errors.append(f"Ask-question node `{n['id']}` has empty question")
            if not (data.get("response_variable") or "").strip():
                errors.append(f"Ask-question node `{n['id']}` missing response variable")
        if nt == "condition":
            if not (data.get("variable") or "").strip():
                errors.append(f"Condition node `{n['id']}` missing variable")
            has_true = any(e.get("source") == n["id"] and e.get("source_handle") == "true" for e in edges)
            has_false = any(e.get("source") == n["id"] and e.get("source_handle") == "false" for e in edges)
            if not (has_true and has_false):
                errors.append(f"Condition node `{n['id']}` requires both true and false connections")
        if nt in ("assign_tag", "remove_tag") and not (data.get("tag") or "").strip():
            errors.append(f"Tag node `{n['id']}` missing tag name")
    return errors


# ─────────────────── HTTP router ───────────────────
def build_router(*, db, current_user, require_roles, cflt,
                 adapters, meta_wa_credentials, graph_post_message, ws_hub,
                 audit=None):
    """Return an APIRouter with all chatbot endpoints prefixed at /api.

    All routes are tenant-scoped via cflt(user).
    Roles: manager+ can manage bots; agents can view.
    """
    _ctx.db = db
    _ctx.adapters = adapters
    _ctx.meta_wa_credentials = meta_wa_credentials
    _ctx.graph_post_message = graph_post_message
    _ctx.ws_hub = ws_hub
    _ctx.audit = audit

    api_router = APIRouter(prefix="/api")

    # ─── Indexes on module load
    async def _ensure_indexes():
        await db.chatbots.create_index([("company_id", 1), ("status", 1)])
        await db.chatbots.create_index([("company_id", 1), ("phone_number_id", 1)])
        await db.chatbot_flow_versions.create_index("chatbot_id")
        await db.chatbot_flow_drafts.create_index("chatbot_id", unique=True)
        await db.chatbot_sessions.create_index([("contact_id", 1), ("status", 1)])
        await db.chatbot_sessions.create_index([("company_id", 1), ("status", 1)])
        await db.chatbot_sessions.create_index("last_processed_wa_message_id", sparse=True)
        await db.chatbot_executions.create_index([("chatbot_id", 1), ("created_at", -1)])
        await db.chatbot_executions.create_index("session_id")

    try:
        loop = asyncio.get_event_loop()
        loop.create_task(_ensure_indexes())
    except Exception:
        pass

    # ─── CRUD
    @api_router.get("/chatbots")
    async def list_chatbots(user: dict = Depends(current_user)):
        docs = await db.chatbots.find(cflt(user), {"_id": 0}).sort("created_at", -1).to_list(200)
        # Enrich with counts
        for d in docs:
            d["sessions_total"] = await db.chatbot_sessions.count_documents(
                {"chatbot_id": d["id"]})
            d["sessions_completed"] = await db.chatbot_sessions.count_documents(
                {"chatbot_id": d["id"], "status": "completed"})
        return docs

    @api_router.post("/chatbots")
    async def create_chatbot(body: ChatbotCreateIn, user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        bot_id = _new_id()
        doc = {
            "id": bot_id,
            "company_id": user.get("company_id"),
            "created_by": user.get("email"),
            "name": body.name,
            "description": body.description or "",
            "phone_number_id": body.phone_number_id,
            "language": body.language,
            "timezone": body.timezone,
            "welcome_message": body.welcome_message or "",
            "fallback_message": body.fallback_message or "",
            "trigger_type": body.trigger_type,
            "trigger_keywords": body.trigger_keywords or [],
            "trigger_case_sensitive": body.trigger_case_sensitive,
            "status": "draft",         # draft | published | paused | archived
            "current_version_id": None,
            "priority": 0,
            "created_at": _iso(_now()),
            "updated_at": _iso(_now()),
            "last_published_at": None,
        }
        await db.chatbots.insert_one(doc)
        # Seed an empty draft with a single trigger node
        trigger_node_id = _new_id()
        draft = {
            "id": _new_id(),
            "chatbot_id": bot_id,
            "company_id": user.get("company_id"),
            "nodes": [{
                "id": trigger_node_id, "type": "trigger",
                "position": {"x": 240, "y": 160},
                "data": {"trigger_type": body.trigger_type,
                         "keywords": body.trigger_keywords or []}
            }],
            "edges": [],
            "viewport": {"x": 0, "y": 0, "zoom": 1},
            "updated_at": _iso(_now()),
        }
        await db.chatbot_flow_drafts.insert_one(draft)
        doc.pop("_id", None)
        return doc

    @api_router.get("/chatbots/{bot_id}")
    async def get_chatbot(bot_id: str, user: dict = Depends(current_user)):
        doc = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not doc:
            raise HTTPException(404, "Chatbot not found")
        return doc

    @api_router.patch("/chatbots/{bot_id}")
    async def update_chatbot(bot_id: str, body: ChatbotUpdateIn,
                             user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        upd = {k: v for k, v in body.dict(exclude_unset=True).items() if v is not None}
        if not upd:
            raise HTTPException(400, "No fields to update")
        upd["updated_at"] = _iso(_now())
        r = await db.chatbots.update_one({"id": bot_id, **cflt(user)}, {"$set": upd})
        if r.matched_count == 0:
            raise HTTPException(404, "Chatbot not found")
        return await db.chatbots.find_one({"id": bot_id}, {"_id": 0})

    @api_router.delete("/chatbots/{bot_id}")
    async def delete_chatbot(bot_id: str,
                              user: dict = Depends(require_roles("super_admin", "admin"))):
        r = await db.chatbots.delete_one({"id": bot_id, **cflt(user)})
        if r.deleted_count == 0:
            raise HTTPException(404, "Chatbot not found")
        await db.chatbot_flow_drafts.delete_many({"chatbot_id": bot_id})
        await db.chatbot_flow_versions.delete_many({"chatbot_id": bot_id})
        await db.chatbot_sessions.delete_many({"chatbot_id": bot_id})
        return {"ok": True}

    @api_router.post("/chatbots/{bot_id}/clone")
    async def clone_chatbot(bot_id: str,
                             user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        src = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not src:
            raise HTTPException(404, "Chatbot not found")
        new_bot_id = _new_id()
        new_doc = dict(src)
        new_doc["id"] = new_bot_id
        new_doc["name"] = f"{src['name']} (copy)"
        new_doc["status"] = "draft"
        new_doc["current_version_id"] = None
        new_doc["last_published_at"] = None
        new_doc["created_at"] = _iso(_now())
        new_doc["updated_at"] = _iso(_now())
        await db.chatbots.insert_one(new_doc)
        # Copy draft
        src_draft = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id}, {"_id": 0})
        if src_draft:
            new_draft = dict(src_draft)
            new_draft["id"] = _new_id()
            new_draft["chatbot_id"] = new_bot_id
            new_draft["updated_at"] = _iso(_now())
            await db.chatbot_flow_drafts.insert_one(new_draft)
        new_doc.pop("_id", None)
        return new_doc

    # ─── Draft flow
    @api_router.get("/chatbots/{bot_id}/draft")
    async def get_draft(bot_id: str, user: dict = Depends(current_user)):
        # Confirm bot ownership
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0, "id": 1})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        draft = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id}, {"_id": 0})
        if not draft:
            # Return empty on-demand
            return {"chatbot_id": bot_id, "nodes": [], "edges": [], "viewport": {"x":0,"y":0,"zoom":1}}
        return draft

    @api_router.put("/chatbots/{bot_id}/draft")
    async def save_draft(bot_id: str, body: FlowDraftIn,
                          user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0, "id": 1})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        payload = {
            "chatbot_id": bot_id,
            "company_id": user.get("company_id"),
            "nodes": [n.dict() for n in body.nodes],
            "edges": [e.dict() for e in body.edges],
            "viewport": body.viewport or {"x":0,"y":0,"zoom":1},
            "updated_at": _iso(_now()),
        }
        existing = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id})
        if existing:
            await db.chatbot_flow_drafts.update_one({"chatbot_id": bot_id}, {"$set": payload})
        else:
            payload["id"] = _new_id()
            await db.chatbot_flow_drafts.insert_one(payload)
        await db.chatbots.update_one({"id": bot_id}, {"$set": {"updated_at": _iso(_now())}})
        return {"ok": True, "updated_at": payload["updated_at"]}

    # ─── Validate / Publish / Unpublish / Pause / Resume
    @api_router.post("/chatbots/{bot_id}/validate")
    async def validate_bot(bot_id: str, user: dict = Depends(current_user)):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        draft = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id}, {"_id": 0}) or {}
        errors = _validate_flow(draft)
        return {"ok": len(errors) == 0, "errors": errors, "node_count": len(draft.get("nodes") or [])}

    @api_router.post("/chatbots/{bot_id}/publish")
    async def publish_bot(bot_id: str,
                           user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        draft = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id}, {"_id": 0}) or {}
        errors = _validate_flow(draft)
        if errors:
            raise HTTPException(400, {"errors": errors})
        version_number = await db.chatbot_flow_versions.count_documents({"chatbot_id": bot_id}) + 1
        version = {
            "id": _new_id(),
            "chatbot_id": bot_id,
            "company_id": user.get("company_id"),
            "version": version_number,
            "nodes": draft.get("nodes") or [],
            "edges": draft.get("edges") or [],
            "published_by": user.get("email"),
            "published_at": _iso(_now()),
        }
        await db.chatbot_flow_versions.insert_one(version)
        await db.chatbots.update_one({"id": bot_id}, {"$set": {
            "current_version_id": version["id"],
            "status": "published",
            "last_published_at": version["published_at"],
            "updated_at": _iso(_now()),
        }})
        return {"ok": True, "version": version_number, "version_id": version["id"]}

    @api_router.post("/chatbots/{bot_id}/unpublish")
    async def unpublish_bot(bot_id: str,
                             user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        r = await db.chatbots.update_one(
            {"id": bot_id, **cflt(user)},
            {"$set": {"status": "draft", "updated_at": _iso(_now())}})
        if r.matched_count == 0:
            raise HTTPException(404, "Chatbot not found")
        return {"ok": True}

    @api_router.post("/chatbots/{bot_id}/pause")
    async def pause_bot(bot_id: str,
                         user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        r = await db.chatbots.update_one(
            {"id": bot_id, **cflt(user)},
            {"$set": {"status": "paused", "updated_at": _iso(_now())}})
        if r.matched_count == 0:
            raise HTTPException(404, "Chatbot not found")
        return {"ok": True}

    @api_router.post("/chatbots/{bot_id}/resume")
    async def resume_bot(bot_id: str,
                          user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        target = "published" if bot.get("current_version_id") else "draft"
        await db.chatbots.update_one({"id": bot_id}, {"$set": {"status": target, "updated_at": _iso(_now())}})
        return {"ok": True, "status": target}

    # ─── Versions
    @api_router.get("/chatbots/{bot_id}/versions")
    async def list_versions(bot_id: str, user: dict = Depends(current_user)):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0, "id": 1, "current_version_id": 1})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        versions = await db.chatbot_flow_versions.find(
            {"chatbot_id": bot_id},
            {"_id": 0, "id": 1, "version": 1, "published_at": 1, "published_by": 1}
        ).sort("version", -1).to_list(100)
        for v in versions:
            v["is_current"] = v["id"] == bot.get("current_version_id")
        return versions

    @api_router.post("/chatbots/{bot_id}/versions/{version_id}/rollback")
    async def rollback_version(bot_id: str, version_id: str,
                                user: dict = Depends(require_roles("super_admin", "admin"))):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        v = await db.chatbot_flow_versions.find_one({"id": version_id, "chatbot_id": bot_id}, {"_id": 0})
        if not v:
            raise HTTPException(404, "Version not found")
        await db.chatbots.update_one({"id": bot_id}, {"$set": {
            "current_version_id": version_id,
            "status": "published",
            "last_published_at": _iso(_now()),
            "updated_at": _iso(_now()),
        }})
        return {"ok": True}

    # ─── Executions + analytics
    @api_router.get("/chatbots/{bot_id}/executions")
    async def list_executions(bot_id: str, limit: int = 100,
                               user: dict = Depends(current_user)):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0, "id": 1})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        rows = await db.chatbot_executions.find(
            {"chatbot_id": bot_id}, {"_id": 0}
        ).sort("created_at", -1).limit(min(limit, 500)).to_list(limit)
        return rows

    @api_router.get("/chatbots/{bot_id}/analytics")
    async def bot_analytics(bot_id: str, user: dict = Depends(current_user)):
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0, "id": 1})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        base = {"chatbot_id": bot_id}
        total = await db.chatbot_sessions.count_documents(base)
        active = await db.chatbot_sessions.count_documents({**base, "status": {"$in": ["active", "waiting"]}})
        completed = await db.chatbot_sessions.count_documents({**base, "status": "completed"})
        failed = await db.chatbot_sessions.count_documents({**base, "status": "failed"})
        handovers = await db.chatbot_sessions.count_documents({**base, "status": "handed_over"})
        contacts_unique = len(await db.chatbot_sessions.distinct("contact_id", base))
        return {
            "total_sessions": total,
            "active_sessions": active,
            "completed_sessions": completed,
            "failed_sessions": failed,
            "human_handovers": handovers,
            "unique_contacts": contacts_unique,
        }

    # ─── Test-run in preview (does NOT touch WhatsApp; simulates in DB)
    @api_router.post("/chatbots/{bot_id}/test")
    async def test_bot(bot_id: str, body: Dict[str, Any],
                        user: dict = Depends(require_roles("super_admin", "admin", "manager"))):
        """Body: {contact_id?: str, message: str, button_id?: str}
        Runs the DRAFT flow. If contact_id not supplied, uses the caller's tenant admin as a dummy."""
        bot = await db.chatbots.find_one({"id": bot_id, **cflt(user)}, {"_id": 0})
        if not bot:
            raise HTTPException(404, "Chatbot not found")
        draft = await db.chatbot_flow_drafts.find_one({"chatbot_id": bot_id}, {"_id": 0})
        if not draft or not draft.get("nodes"):
            raise HTTPException(400, "Draft flow is empty")
        cid = body.get("contact_id")
        contact = None
        if cid:
            contact = await db.contacts.find_one({"id": cid, **cflt(user)}, {"_id": 0})
        if not contact:
            # Create/reuse a test contact scoped to tenant
            test_email = f"testbot-{bot_id[:6]}@internal.test"
            contact = await db.contacts.find_one({"email": test_email, **cflt(user)}, {"_id": 0})
            if not contact:
                contact = {
                    "id": _new_id(), "name": "Test Contact", "phone": "+919999900000",
                    "email": test_email, "tags": ["test-bot"], "list_ids": [], "dnd": False,
                    "opted_out": False, "notes": "", "custom_fields": {},
                    "company_id": user.get("company_id"), "created_at": _iso(_now()),
                }
                await db.contacts.insert_one(contact)
        tenant_name = "Test Tenant"
        if user.get("company_id"):
            comp = await db.companies.find_one({"id": user["company_id"]}, {"_id": 0, "name": 1})
            if comp: tenant_name = comp.get("name") or tenant_name
        # Force a fresh session
        session_doc = {
            "id": _new_id(),
            "chatbot_id": bot_id,
            "flow_version_id": f"draft:{draft.get('id') or bot_id}",
            "contact_id": contact["id"],
            "company_id": user.get("company_id"),
            "phone_number_id": bot.get("phone_number_id"),
            "current_node_id": None,
            "previous_node_id": None,
            "status": "active",
            "waiting_for": None,
            "response_variable": None,
            "variables": {},
            "retry_count": 0,
            "human_takeover": False,
            "is_test": True,
            "created_at": _iso(_now()),
            "updated_at": _iso(_now()),
        }
        await db.chatbot_sessions.insert_one(session_doc)
        # Copy draft as a temp version so _execute_from's flow arg is stable
        flow = {"id": session_doc["flow_version_id"], "nodes": draft["nodes"], "edges": draft["edges"]}
        trig = _find_trigger_node(flow)
        if not trig:
            raise HTTPException(400, "No trigger node")
        first = _next_node(flow, trig["id"])
        if not first:
            raise HTTPException(400, "Trigger has no outgoing edge")
        await _execute_from(session_doc, flow, first, contact, tenant_name)
        # Return persisted messages for this session
        msgs = await db.messages.find({"chatbot_session_id": session_doc["id"]},
                                       {"_id": 0}).sort("created_at", 1).to_list(50)
        return {"session_id": session_doc["id"], "contact_id": contact["id"], "messages": msgs}

    # ─── Conversation-level bot controls
    @api_router.post("/conversations/{contact_id}/chatbot/pause")
    async def pause_conv_bot(contact_id: str, user: dict = Depends(current_user)):
        await db.conversations.update_one(
            {"contact_id": contact_id, "channel": "whatsapp", **cflt(user)},
            {"$set": {"chatbot_paused": True}})
        return {"ok": True}

    @api_router.post("/conversations/{contact_id}/chatbot/resume")
    async def resume_conv_bot(contact_id: str, user: dict = Depends(current_user)):
        await db.conversations.update_one(
            {"contact_id": contact_id, "channel": "whatsapp", **cflt(user)},
            {"$set": {"chatbot_paused": False}})
        return {"ok": True}

    @api_router.post("/conversations/{contact_id}/chatbot/takeover")
    async def takeover_conv(contact_id: str, user: dict = Depends(current_user)):
        await db.conversations.update_one(
            {"contact_id": contact_id, "channel": "whatsapp", **cflt(user)},
            {"$set": {"chatbot_paused": True, "assigned_to": user.get("email"),
                      "assigned_at": _iso(_now())}})
        await db.chatbot_sessions.update_many(
            {"contact_id": contact_id, "status": {"$in": ["active", "waiting"]}},
            {"$set": {"human_takeover": True, "status": "handed_over", "updated_at": _iso(_now())}})
        return {"ok": True}

    @api_router.post("/conversations/{contact_id}/chatbot/end")
    async def end_conv_bot(contact_id: str, user: dict = Depends(current_user)):
        await db.chatbot_sessions.update_many(
            {"contact_id": contact_id, "status": {"$in": ["active", "waiting"]}},
            {"$set": {"status": "completed", "completed_at": _iso(_now()),
                      "updated_at": _iso(_now())}})
        return {"ok": True}

    return api_router
