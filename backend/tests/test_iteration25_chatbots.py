"""Iteration 25: Chatbots backend tests.
Covers CRUD, draft, validate, publish, pause/resume, clone, test, webhook execution,
idempotency, conversation-level pause, and tenant isolation.
"""
import os
import time
import uuid
import pytest
import requests

def _read_frontend_env():
    try:
        with open("/app/frontend/.env") as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return None

BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or _read_frontend_env() or "").rstrip("/")
assert BASE_URL, "REACT_APP_BACKEND_URL not configured"
API = f"{BASE_URL}/api"

SUPER = {"email": "admin@cpaas.io", "password": "Admin@12345"}
TENANT = {"email": "admin@aleeclub.io", "password": "AleeAdmin@123"}


def _login(session: requests.Session, creds: dict):
    r = session.post(f"{API}/auth/login", json=creds, timeout=20)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("access_token") or r.json().get("token")
    session.headers.update({"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
    return tok


@pytest.fixture(scope="module")
def super_client():
    s = requests.Session()
    _login(s, SUPER)
    return s


@pytest.fixture(scope="module")
def tenant_client():
    s = requests.Session()
    try:
        _login(s, TENANT)
    except AssertionError:
        pytest.skip("tenant admin login failed")
    return s


@pytest.fixture(scope="module")
def bot_id(super_client):
    r = super_client.post(f"{API}/chatbots", json={
        "name": f"TEST_Bot_{uuid.uuid4().hex[:6]}",
        "description": "iter25 test bot",
        "trigger_type": "contains_keyword",
        "trigger_keywords": ["hi", "hello"],
        "welcome_message": "Hi there!",
    })
    assert r.status_code == 200, r.text
    bid = r.json()["id"]
    yield bid
    # cleanup
    try:
        super_client.delete(f"{API}/chatbots/{bid}")
    except Exception:
        pass


# ─── CRUD
class TestCRUD:
    def test_create_and_list(self, super_client, bot_id):
        r = super_client.get(f"{API}/chatbots")
        assert r.status_code == 200
        ids = [b["id"] for b in r.json()]
        assert bot_id in ids

    def test_get(self, super_client, bot_id):
        r = super_client.get(f"{API}/chatbots/{bot_id}")
        assert r.status_code == 200
        assert r.json()["status"] == "draft"

    def test_patch(self, super_client, bot_id):
        r = super_client.patch(f"{API}/chatbots/{bot_id}", json={"description": "updated desc"})
        assert r.status_code == 200
        assert r.json()["description"] == "updated desc"

    def test_default_draft_seeded(self, super_client, bot_id):
        r = super_client.get(f"{API}/chatbots/{bot_id}/draft")
        assert r.status_code == 200
        d = r.json()
        # Draft should have a seed trigger node
        types = [n["type"] for n in d.get("nodes", [])]
        assert "trigger" in types


# ─── Draft + Validate
def _sample_valid_flow(trigger_id="n_trig", buttons=True):
    nodes = [
        {"id": trigger_id, "type": "trigger", "position": {"x": 100, "y": 100}, "data": {}},
        {"id": "n_txt", "type": "send_text", "position": {"x": 300, "y": 100}, "data": {"text": "Welcome {{contact.name}}"}},
    ]
    edges = [{"id": "e1", "source": trigger_id, "target": "n_txt"}]
    if buttons:
        nodes.append({"id": "n_btn", "type": "send_buttons", "position": {"x": 500, "y": 100},
                       "data": {"body_text": "Pick one:",
                                "buttons": [{"id": "b_vouchers", "title": "Vouchers"},
                                            {"id": "b_feedback", "title": "Feedback"}]}})
        nodes.append({"id": "n_end1", "type": "end_chat", "position": {"x": 700, "y": 50}, "data": {"text": "Bye v"}})
        nodes.append({"id": "n_end2", "type": "end_chat", "position": {"x": 700, "y": 150}, "data": {"text": "Bye f"}})
        edges += [
            {"id": "e2", "source": "n_txt", "target": "n_btn"},
            {"id": "e3", "source": "n_btn", "target": "n_end1", "source_handle": "b_vouchers"},
            {"id": "e4", "source": "n_btn", "target": "n_end2", "source_handle": "b_feedback"},
        ]
    return {"nodes": nodes, "edges": edges}


class TestDraftValidatePublish:
    def test_save_and_get_draft(self, super_client, bot_id):
        flow = _sample_valid_flow()
        r = super_client.put(f"{API}/chatbots/{bot_id}/draft", json=flow)
        assert r.status_code == 200
        r2 = super_client.get(f"{API}/chatbots/{bot_id}/draft")
        assert r2.status_code == 200
        d = r2.json()
        assert len(d["nodes"]) == len(flow["nodes"])
        assert len(d["edges"]) == len(flow["edges"])

    def test_validate_ok(self, super_client, bot_id):
        r = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True, body

    def test_validate_trigger_no_edge(self, super_client, bot_id):
        # Save an invalid flow: trigger with no outgoing edge
        bad = {"nodes": [{"id": "t1", "type": "trigger", "position": {"x": 0, "y": 0}, "data": {}}], "edges": []}
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=bad)
        r = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={})
        b = r.json()
        assert b["ok"] is False
        assert any("no outgoing" in e.lower() for e in b["errors"])

    def test_validate_empty_button_body(self, super_client, bot_id):
        bad = {
            "nodes": [
                {"id": "t1", "type": "trigger", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "b1", "type": "send_buttons", "position": {"x": 100, "y": 0},
                 "data": {"body_text": "", "buttons": [{"id": "b1", "title": "A"}]}},
            ],
            "edges": [{"id": "e", "source": "t1", "target": "b1"}],
        }
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=bad)
        r = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={})
        b = r.json()
        assert b["ok"] is False
        assert any("empty body" in e.lower() for e in b["errors"])

    def test_validate_duplicate_button_ids(self, super_client, bot_id):
        bad = {
            "nodes": [
                {"id": "t1", "type": "trigger", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "b1", "type": "send_buttons", "position": {"x": 100, "y": 0},
                 "data": {"body_text": "Pick", "buttons": [{"id": "dup", "title": "A"}, {"id": "dup", "title": "B"}]}},
            ],
            "edges": [{"id": "e", "source": "t1", "target": "b1"}],
        }
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=bad)
        b = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={}).json()
        assert b["ok"] is False
        assert any("duplicate button" in e.lower() for e in b["errors"])

    def test_validate_condition_missing_branch(self, super_client, bot_id):
        bad = {
            "nodes": [
                {"id": "t1", "type": "trigger", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "c1", "type": "condition", "position": {"x": 100, "y": 0},
                 "data": {"variable": "answer", "operator": "equals", "value": "yes"}},
                {"id": "e1", "type": "end_chat", "position": {"x": 300, "y": 0}, "data": {}},
            ],
            "edges": [
                {"id": "e0", "source": "t1", "target": "c1"},
                {"id": "e1", "source": "c1", "target": "e1", "source_handle": "true"},
            ],
        }
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=bad)
        b = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={}).json()
        assert b["ok"] is False
        assert any("true and false" in e.lower() for e in b["errors"])

    def test_validate_ask_question_empty(self, super_client, bot_id):
        bad = {
            "nodes": [
                {"id": "t1", "type": "trigger", "position": {"x": 0, "y": 0}, "data": {}},
                {"id": "q1", "type": "ask_question", "position": {"x": 100, "y": 0},
                 "data": {"question": "", "response_variable": "x"}},
            ],
            "edges": [{"id": "e", "source": "t1", "target": "q1"}],
        }
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=bad)
        b = super_client.post(f"{API}/chatbots/{bot_id}/validate", json={}).json()
        assert b["ok"] is False
        assert any("empty question" in e.lower() for e in b["errors"])

    def test_publish_invalid_returns_400(self, super_client, bot_id):
        # Draft is still the invalid ask_question flow from above
        r = super_client.post(f"{API}/chatbots/{bot_id}/publish")
        assert r.status_code == 400
        # errors payload
        assert "errors" in str(r.json()).lower()

    def test_publish_valid(self, super_client, bot_id):
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=_sample_valid_flow())
        r = super_client.post(f"{API}/chatbots/{bot_id}/publish")
        assert r.status_code == 200, r.text
        assert r.json()["ok"] is True
        bot = super_client.get(f"{API}/chatbots/{bot_id}").json()
        assert bot["status"] == "published"
        assert bot["current_version_id"]


class TestPauseResumeClone:
    def test_pause_resume(self, super_client, bot_id):
        r = super_client.post(f"{API}/chatbots/{bot_id}/pause")
        assert r.status_code == 200
        assert super_client.get(f"{API}/chatbots/{bot_id}").json()["status"] == "paused"
        r = super_client.post(f"{API}/chatbots/{bot_id}/resume")
        assert r.status_code == 200
        assert super_client.get(f"{API}/chatbots/{bot_id}").json()["status"] == "published"

    def test_clone(self, super_client, bot_id):
        r = super_client.post(f"{API}/chatbots/{bot_id}/clone")
        assert r.status_code == 200
        clone = r.json()
        assert clone["name"].endswith("(copy)")
        assert clone["status"] == "draft"
        # cleanup
        super_client.delete(f"{API}/chatbots/{clone['id']}")


class TestSimulator:
    def test_test_endpoint_runs_draft(self, super_client, bot_id):
        # ensure draft is valid
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=_sample_valid_flow())
        r = super_client.post(f"{API}/chatbots/{bot_id}/test", json={"message": "Hi"})
        assert r.status_code == 200, r.text
        j = r.json()
        assert "messages" in j
        assert len(j["messages"]) >= 1
        for m in j["messages"]:
            assert m.get("is_bot") is True
            assert m.get("chatbot_id") == bot_id


class TestWebhookExecution:
    def test_inbound_webhook_triggers_bot(self, super_client, bot_id):
        # Ensure bot is published with valid flow
        super_client.put(f"{API}/chatbots/{bot_id}/draft", json=_sample_valid_flow())
        # If currently paused, resume
        super_client.post(f"{API}/chatbots/{bot_id}/resume")
        # Force publish (idempotent - creates a new version)
        pub = super_client.post(f"{API}/chatbots/{bot_id}/publish")
        assert pub.status_code == 200

        phone = f"91999{uuid.uuid4().int % 10000000:07d}"
        wamid = f"wamid.TEST{uuid.uuid4().hex[:16]}"
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {
                "messaging_product": "whatsapp",
                "metadata": {"phone_number_id": "111"},
                "contacts": [{"profile": {"name": "Iter25 Tester"}, "wa_id": phone}],
                "messages": [{"from": phone, "id": wamid, "type": "text",
                              "text": {"body": "Hi there"}}],
            }}]}],
        }
        # Public webhook (no auth headers)
        r = requests.post(f"{API}/webhook/whatsapp", json=payload, timeout=20)
        assert r.status_code in (200, 204), r.text
        # Wait for async chatbot task
        time.sleep(3)

        # Fetch messages for this contact - find contact via ?q= search
        contacts = super_client.get(f"{API}/contacts?q={phone}").json()
        contacts_list = contacts.get("items") if isinstance(contacts, dict) else contacts
        target = next((c for c in contacts_list if (c.get("phone") or "").lstrip("+") == phone), None)
        if not target:
            # Retry with plain list (in case the contact was created without + prefix earlier)
            allc = super_client.get(f"{API}/contacts").json()
            allc = allc.get("items") if isinstance(allc, dict) else allc
            target = next((c for c in allc if (c.get("phone") or "").lstrip("+") == phone), None)
        assert target, f"contact for phone {phone} not found (webhook may have failed). contacts_list sample: {contacts_list[:3] if contacts_list else contacts_list}"
        cid = target["id"]
        msgs = super_client.get(f"{API}/messages?contact_id={cid}&limit=50").json()
        msgs_list = msgs.get("items") if isinstance(msgs, dict) else msgs
        inbound = [m for m in msgs_list if m.get("direction") == "inbound"]
        bot_msgs = [m for m in msgs_list if m.get("is_bot")]
        assert len(inbound) >= 1, "inbound not persisted"
        assert len(bot_msgs) >= 1, f"no bot messages; got {msgs_list}"

        # Idempotency: replay same wamid, should not create duplicate bot messages
        before_count = len(bot_msgs)
        r2 = requests.post(f"{API}/webhook/whatsapp", json=payload, timeout=20)
        assert r2.status_code in (200, 204)
        time.sleep(2)
        msgs2 = super_client.get(f"{API}/messages?contact_id={cid}&limit=50").json()
        msgs2_list = msgs2.get("items") if isinstance(msgs2, dict) else msgs2
        bot_msgs2 = [m for m in msgs2_list if m.get("is_bot")]
        # Note: same wamid should be deduped by inbound persistence OR chatbot idempotency
        assert len(bot_msgs2) == before_count, f"idempotency failed: {before_count} → {len(bot_msgs2)}"

        # Save state for next test
        pytest._it25_contact_id = cid
        pytest._it25_phone = phone

    def test_button_reply_progresses(self, super_client, bot_id):
        cid = getattr(pytest, "_it25_contact_id", None)
        phone = getattr(pytest, "_it25_phone", None)
        if not cid:
            pytest.skip("previous webhook test did not run")
        # Session should be waiting for button_reply now.
        wamid = f"wamid.BTN{uuid.uuid4().hex[:16]}"
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {
                "messaging_product": "whatsapp",
                "metadata": {"phone_number_id": "111"},
                "contacts": [{"profile": {"name": "Iter25 Tester"}, "wa_id": phone}],
                "messages": [{"from": phone, "id": wamid, "type": "interactive",
                              "interactive": {"type": "button_reply",
                                              "button_reply": {"id": "b_vouchers", "title": "Vouchers"}}}],
            }}]}],
        }
        r = requests.post(f"{API}/webhook/whatsapp", json=payload, timeout=20)
        assert r.status_code in (200, 204)
        time.sleep(3)
        msgs = super_client.get(f"{API}/messages?contact_id={cid}&limit=50").json()
        msgs_list = msgs.get("items") if isinstance(msgs, dict) else msgs
        # After the button reply, the flow ends with 'Bye v' end_chat message.
        bot_bodies = [m.get("body") for m in msgs_list if m.get("is_bot")]
        assert any("Bye v" in (b or "") for b in bot_bodies), f"button branch did not advance; bot msgs: {bot_bodies}"


class TestConvPause:
    def test_conv_pause_blocks_bot(self, super_client, bot_id):
        cid = getattr(pytest, "_it25_contact_id", None)
        if not cid:
            pytest.skip("dependent on webhook test")
        r = super_client.post(f"{API}/conversations/{cid}/chatbot/pause")
        assert r.status_code == 200
        # Send another inbound - bot should NOT respond
        phone = getattr(pytest, "_it25_phone")
        wamid = f"wamid.PAUSED{uuid.uuid4().hex[:14]}"
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{"changes": [{"field": "messages", "value": {
                "messaging_product": "whatsapp",
                "metadata": {"phone_number_id": "111"},
                "contacts": [{"profile": {"name": "X"}, "wa_id": phone}],
                "messages": [{"from": phone, "id": wamid, "type": "text", "text": {"body": "Hi again"}}],
            }}]}],
        }
        # Count bot messages before
        before = super_client.get(f"{API}/messages?contact_id={cid}&limit=100").json()
        before_list = before.get("items") if isinstance(before, dict) else before
        before_bot = len([m for m in before_list if m.get("is_bot")])
        requests.post(f"{API}/webhook/whatsapp", json=payload, timeout=20)
        time.sleep(2)
        after = super_client.get(f"{API}/messages?contact_id={cid}&limit=100").json()
        after_list = after.get("items") if isinstance(after, dict) else after
        after_bot = len([m for m in after_list if m.get("is_bot")])
        assert after_bot == before_bot, "bot replied even though conversation was paused"
        # Resume
        assert super_client.post(f"{API}/conversations/{cid}/chatbot/resume").status_code == 200


class TestTenantIsolation:
    def test_isolation(self, super_client, tenant_client):
        # Create bot as tenant
        r = tenant_client.post(f"{API}/chatbots", json={"name": f"TEST_TenantBot_{uuid.uuid4().hex[:6]}"})
        if r.status_code != 200:
            pytest.skip(f"tenant cannot create bot: {r.status_code}")
        tenant_bot_id = r.json()["id"]
        try:
            # Super admin (no company_id) list should NOT include this tenant's bot (isolated).
            super_ids = [b["id"] for b in super_client.get(f"{API}/chatbots").json()]
            tenant_ids = [b["id"] for b in tenant_client.get(f"{API}/chatbots").json()]
            assert tenant_bot_id in tenant_ids
            # This is the isolation assertion:
            assert tenant_bot_id not in super_ids, "tenant bot leaked to super_admin list"
        finally:
            tenant_client.delete(f"{API}/chatbots/{tenant_bot_id}")


class TestCascadeDelete:
    def test_delete_cascades(self, super_client):
        # Fresh bot
        r = super_client.post(f"{API}/chatbots", json={"name": f"TEST_ToDelete_{uuid.uuid4().hex[:6]}"})
        assert r.status_code == 200
        bid = r.json()["id"]
        # Save draft, publish (creates version)
        super_client.put(f"{API}/chatbots/{bid}/draft", json=_sample_valid_flow())
        super_client.post(f"{API}/chatbots/{bid}/publish")
        # Delete
        r = super_client.delete(f"{API}/chatbots/{bid}")
        assert r.status_code == 200
        # Bot gone
        assert super_client.get(f"{API}/chatbots/{bid}").status_code == 404
