"""Iteration 26: Focused regression for the chatbot_paused bug fixed in chatbot.py.

Bug (from iter25): conversations.chatbot_paused was only honored when CONTINUING an
existing waiting/active session. When no session existed (fresh, or previous ended),
run_chatbot_for_inbound proceeded to create a NEW session and reply, ignoring the
conversation-level pause.

Fix: /app/backend/chatbot.py lines 545-548 — now checks chatbot_paused BEFORE
looking up bots to trigger for a fresh inbound.

This module verifies:
  (1) Regression path: With NO active session and chatbot_paused=true, a fresh
      inbound webhook must NOT create a new chatbot_sessions row AND must NOT
      insert outbound bot messages.
  (2) Negative control: Same flow with chatbot_paused=false must create a session
      AND emit outbound bot messages.
  (3) Idempotency: replaying the same wamid after resume does not duplicate bot
      messages.
"""
import os
import time
import uuid
import pytest
import requests


def _read_env():
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return None

BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or _read_env() or "").rstrip("/")
assert BASE_URL, "REACT_APP_BACKEND_URL not configured"
API = f"{BASE_URL}/api"
SUPER = {"email": "admin@cpaas.io", "password": "Admin@12345"}


def _login(session, creds):
    r = session.post(f"{API}/auth/login", json=creds, timeout=20)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("access_token") or r.json().get("token")
    session.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})


def _valid_flow(trigger_id="n_trig"):
    return {
        "nodes": [
            {"id": trigger_id, "type": "trigger", "position": {"x": 100, "y": 100}, "data": {}},
            {"id": "n_txt", "type": "send_text", "position": {"x": 300, "y": 100},
             "data": {"text": "Hello {{contact.name}}"}},
            {"id": "n_end", "type": "end_chat", "position": {"x": 500, "y": 100},
             "data": {"text": "Bye"}},
        ],
        "edges": [
            {"id": "e1", "source": trigger_id, "target": "n_txt"},
            {"id": "e2", "source": "n_txt", "target": "n_end"},
        ],
    }


def _webhook_payload(phone, wamid, body="Hi"):
    return {
        "object": "whatsapp_business_account",
        "entry": [{"changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"phone_number_id": "111"},
            "contacts": [{"profile": {"name": "Iter26"}, "wa_id": phone}],
            "messages": [{"from": phone, "id": wamid, "type": "text", "text": {"body": body}}],
        }}]}],
    }


@pytest.fixture(scope="module")
def sc():
    s = requests.Session()
    _login(s, SUPER)
    return s


@pytest.fixture(scope="module")
def bot(sc):
    r = sc.post(f"{API}/chatbots", json={
        "name": f"TEST_Iter26_{uuid.uuid4().hex[:6]}",
        "trigger_type": "any_message",
    })
    assert r.status_code == 200, r.text
    bid = r.json()["id"]
    # save + publish valid flow
    assert sc.put(f"{API}/chatbots/{bid}/draft", json=_valid_flow()).status_code == 200
    p = sc.post(f"{API}/chatbots/{bid}/publish")
    assert p.status_code == 200, p.text
    yield bid
    try:
        sc.delete(f"{API}/chatbots/{bid}")
    except Exception:
        pass


def _fetch_contact(sc, phone):
    contacts = sc.get(f"{API}/contacts?q={phone}").json()
    lst = contacts.get("items") if isinstance(contacts, dict) else contacts
    return next((c for c in (lst or []) if (c.get("phone") or "").lstrip("+") == phone), None)


def _bot_msgs(sc, cid):
    r = sc.get(f"{API}/messages?contact_id={cid}&limit=100").json()
    lst = r.get("items") if isinstance(r, dict) else r
    return [m for m in (lst or []) if m.get("is_bot")]


# ─── Helper: seed a contact + conversation via one inbound webhook, then end the bot
def _seed_contact_with_ended_session(sc, bot_id):
    phone = f"91888{uuid.uuid4().int % 10000000:07d}"
    wamid = f"wamid.SEED{uuid.uuid4().hex[:14]}"
    r = requests.post(f"{API}/webhook/whatsapp", json=_webhook_payload(phone, wamid), timeout=20)
    assert r.status_code in (200, 204), r.text
    time.sleep(3)
    contact = _fetch_contact(sc, phone)
    assert contact, f"webhook did not create contact for {phone}"
    cid = contact["id"]
    # The flow ends at end_chat, so session should be status=completed now.
    # Give the async task a moment more.
    time.sleep(1)
    return phone, cid


class TestChatbotPauseRegression:
    """The critical regression: chatbot_paused honored on FRESH-session path."""

    def test_paused_conv_blocks_new_session_and_messages(self, sc, bot):
        phone, cid = _seed_contact_with_ended_session(sc, bot)

        # Pause the conversation
        r = sc.post(f"{API}/conversations/{cid}/chatbot/pause")
        assert r.status_code == 200

        # Count sessions and bot messages BEFORE the paused inbound
        # We use the executions/analytics endpoint as a proxy for session count.
        analytics_before = sc.get(f"{API}/chatbots/{bot}/analytics").json()
        sessions_before = analytics_before.get("total_sessions", 0)
        msgs_before = len(_bot_msgs(sc, cid))

        # Send a fresh inbound
        wamid = f"wamid.PAUSED{uuid.uuid4().hex[:14]}"
        r2 = requests.post(f"{API}/webhook/whatsapp",
                           json=_webhook_payload(phone, wamid, "Hi again"), timeout=20)
        assert r2.status_code in (200, 204)
        time.sleep(3)

        analytics_after = sc.get(f"{API}/chatbots/{bot}/analytics").json()
        sessions_after = analytics_after.get("total_sessions", 0)
        msgs_after = len(_bot_msgs(sc, cid))

        # (a) NO new chatbot_sessions row
        assert sessions_after == sessions_before, (
            f"pause bypassed: sessions {sessions_before} → {sessions_after}"
        )
        # (b) NO new outbound bot messages
        assert msgs_after == msgs_before, (
            f"pause bypassed: bot msgs {msgs_before} → {msgs_after}"
        )

        # Persist for next test
        pytest._iter26_phone = phone
        pytest._iter26_cid = cid

    def test_resume_restores_bot_and_idempotency(self, sc, bot):
        phone = getattr(pytest, "_iter26_phone", None)
        cid = getattr(pytest, "_iter26_cid", None)
        if not cid:
            pytest.skip("previous test did not seed contact")

        # Resume
        r = sc.post(f"{API}/conversations/{cid}/chatbot/resume")
        assert r.status_code == 200

        msgs_before = len(_bot_msgs(sc, cid))
        wamid = f"wamid.RESUMED{uuid.uuid4().hex[:12]}"
        r2 = requests.post(f"{API}/webhook/whatsapp",
                           json=_webhook_payload(phone, wamid, "Hi resumed"), timeout=20)
        assert r2.status_code in (200, 204)
        time.sleep(3)

        msgs_after = len(_bot_msgs(sc, cid))
        assert msgs_after > msgs_before, (
            f"resume did not restart bot: {msgs_before} → {msgs_after}"
        )

        # Idempotency: replay same wamid, no new bot msgs
        r3 = requests.post(f"{API}/webhook/whatsapp",
                           json=_webhook_payload(phone, wamid, "Hi resumed"), timeout=20)
        assert r3.status_code in (200, 204)
        time.sleep(2)
        msgs_final = len(_bot_msgs(sc, cid))
        assert msgs_final == msgs_after, (
            f"idempotency failed on wamid replay: {msgs_after} → {msgs_final}"
        )


class TestNegativeControl:
    """Fresh contact, no pause set → bot must trigger normally on new session."""

    def test_unpaused_fresh_inbound_creates_session_and_messages(self, sc, bot):
        phone = f"91777{uuid.uuid4().int % 10000000:07d}"
        wamid = f"wamid.NEG{uuid.uuid4().hex[:14]}"

        analytics_before = sc.get(f"{API}/chatbots/{bot}/analytics").json()
        sessions_before = analytics_before.get("total_sessions", 0)

        r = requests.post(f"{API}/webhook/whatsapp",
                          json=_webhook_payload(phone, wamid), timeout=20)
        assert r.status_code in (200, 204)
        time.sleep(3)

        analytics_after = sc.get(f"{API}/chatbots/{bot}/analytics").json()
        sessions_after = analytics_after.get("total_sessions", 0)
        assert sessions_after > sessions_before, (
            f"negative-control failed: session not created "
            f"({sessions_before} → {sessions_after})"
        )

        contact = _fetch_contact(sc, phone)
        assert contact, "contact not created"
        bot_msgs = _bot_msgs(sc, contact["id"])
        assert len(bot_msgs) >= 1, f"no bot msgs on unpaused fresh inbound: {bot_msgs}"
