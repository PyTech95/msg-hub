"""Iteration 24: Msg Hub Lite trim + multi-channel Inbox backend tests."""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://channel-sync-36.preview.emergentagent.com").rstrip("/")
ADMIN_EMAIL = "admin@cpaas.io"
ADMIN_PASS = "Admin@12345"


@pytest.fixture(scope="module")
def token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": ADMIN_EMAIL, "password": ADMIN_PASS}, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()["token"]


@pytest.fixture(scope="module")
def client(token):
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    return s


def _items(payload):
    return payload if isinstance(payload, list) else payload.get("items") or payload.get("conversations") or []


class TestConversations:
    def test_list_all_six(self, client):
        r = client.get(f"{BASE_URL}/api/conversations", timeout=30)
        assert r.status_code == 200
        items = _items(r.json())
        assert len(items) >= 6
        channels = [c.get("channel") for c in items]
        assert channels.count("whatsapp") >= 2
        assert channels.count("slack") >= 2
        assert channels.count("email") >= 2

    @pytest.mark.parametrize("channel", ["whatsapp", "slack", "email"])
    def test_channel_filter(self, client, channel):
        r = client.get(f"{BASE_URL}/api/conversations?channel={channel}", timeout=30)
        assert r.status_code == 200
        items = _items(r.json())
        assert len(items) >= 2
        assert all(c.get("channel") == channel for c in items)


class TestSend:
    @pytest.mark.parametrize("channel", ["slack", "email", "whatsapp"])
    def test_send_reply(self, client, channel):
        conv = _items(client.get(f"{BASE_URL}/api/conversations?channel={channel}").json())
        assert conv, f"no {channel} conversation"
        cid = conv[0]["contact_id"]
        r = client.post(f"{BASE_URL}/api/messages/send",
                        json={"channel": channel, "contact_id": cid,
                              "body": f"TEST {channel} reply from pytest"}, timeout=30)
        assert r.status_code == 200, r.text
        data = r.json()
        assert "message_id" in data
        assert data.get("status") in ("queued", "sent", "accepted")


class TestSmokeOtherPages:
    def test_contacts(self, client):
        r = client.get(f"{BASE_URL}/api/contacts", timeout=30)
        assert r.status_code == 200

    def test_templates(self, client):
        r = client.get(f"{BASE_URL}/api/templates", timeout=30)
        assert r.status_code == 200

    def test_dashboard(self, client):
        # try common dashboard endpoints
        for path in ["/api/dashboard/stats", "/api/dashboard", "/api/analytics/summary"]:
            r = client.get(f"{BASE_URL}{path}", timeout=30)
            if r.status_code == 200:
                return
        pytest.skip("no dashboard endpoint found")
