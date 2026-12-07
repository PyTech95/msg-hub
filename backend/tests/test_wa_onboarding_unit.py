"""Unit tests for wa_onboarding.py (client onboarding through Meta's hosted link).

Self-contained: an in-memory MongoDB (mongomock-motor) and a fake Graph API.
No running backend, no real Meta calls.

    pip install mongomock-motor
    cd backend && pytest tests/test_wa_onboarding_unit.py -n 0
"""
import asyncio
import hashlib
import hmac
import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("mongomock_motor")
from fastapi import Depends, FastAPI, Header, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mongomock_motor import AsyncMongoMockClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wa_onboarding as wo  # noqa: E402
from services import crypto_service as crypto  # noqa: E402

APP_SECRET = "test-app-secret"
SYSTEM_TOKEN = "SYSTEM-TOKEN"
BUSINESS_TOKEN = "BUSINESS-TOKEN-OF-CLIENT"
WABA, OWNER = "9001", "7001"

USERS = {
    "sa": {"id": "u-sa", "email": "sa@platform.test", "role": "super_admin", "company_id": None},
    "acme": {"id": "u-acme", "email": "admin@acme.test", "role": "admin", "company_id": "acme"},
    "beta": {"id": "u-beta", "email": "admin@beta.test", "role": "admin", "company_id": "beta"},
    "agent": {"id": "u-agent", "email": "agent@acme.test", "role": "agent", "company_id": "acme"},
}


class FakeGraph:
    """Stands in for Meta. Records every call; behaviour is set per test."""

    def __init__(self):
        self.calls = []
        self.numbers = [{"id": "5551", "display_phone_number": "+91 98765 43210",
                         "verified_name": "Acme Store", "quality_rating": "GREEN",
                         "platform_type": "NOT_APPLICABLE"}]
        self.fail = {}  # path suffix -> error message

    async def call(self, method, path, token, *, form=None, json=None, params=None):
        self.calls.append({"method": method, "path": path, "token": token, "form": form, "json": json})
        for suffix, message in self.fail.items():
            if path.endswith(suffix):
                raise wo.GraphError(message)
        if path.endswith("/system_user_access_tokens"):
            return {"access_token": BUSINESS_TOKEN}
        if path.endswith("/phone_numbers"):
            return {"data": self.numbers}
        return {"success": True}

    def paths(self):
        return [f"{c['method']} {c['path']}" for c in self.calls]


class FakeHub:
    def __init__(self):
        self.events = []

    async def broadcast(self, company_id, event):
        self.events.append((company_id, event))


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.setenv("FB_APP_SECRET", APP_SECRET)
    monkeypatch.setenv("META_EMBEDDED_SIGNUP_URL", wo.SIGNUP_URL_PREFIX + "?app_id=1")
    monkeypatch.delenv("WA_ONBOARDING_AUTO_ASSIGN", raising=False)
    monkeypatch.delenv("SECRETS_KEK", raising=False)


@pytest.fixture()
def ctx(env):
    db = AsyncMongoMockClient()["testdb"]
    graph, hub, audits = FakeGraph(), FakeHub(), []
    state = {"platform_token": SYSTEM_TOKEN}

    def require_roles(*roles):
        async def dep(x_user: str = Header(default="")):
            user = USERS.get(x_user)
            if not user:
                raise HTTPException(401, "Not authenticated")
            if user["role"] == "super_admin" or user["role"] in roles:
                return dict(user)
            raise HTTPException(403, "Forbidden")
        return dep

    def platform_only(*roles):
        async def dep(user: dict = Depends(require_roles(*roles))):
            if user.get("company_id"):
                raise HTTPException(403, "Platform-level access required")
            return user
        return dep

    async def audit(action, target_type="", target_id="", actor=None, meta=None):
        audits.append((action, target_id, meta))

    async def get_platform_token():
        return state["platform_token"]

    router = wo.build_wa_onboarding_router(
        db=db, require_roles=require_roles, platform_only=platform_only, audit=audit,
        crypto=crypto, get_platform_token=get_platform_token, ws_hub=hub, graph=graph)
    app = FastAPI()
    app.include_router(router)

    async def seed():
        await db.companies.insert_many([{"id": "acme", "name": "Acme"}, {"id": "beta", "name": "Beta"}])
        await router.ensure_indexes()
    asyncio.run(seed())

    class Ctx:
        pass
    c = Ctx()
    c.db, c.graph, c.hub, c.audits, c.router, c.state = db, graph, hub, audits, router, state
    c.client = TestClient(app)
    c.run = asyncio.run
    return c


def _h(user):
    return {"X-User": user}


def _sign(body: bytes, secret: str = APP_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


# ───────────────────────── pure helpers ─────────────────────────

def test_same_number_ignores_formatting_and_country_code():
    assert wo.same_number("+91 98765 43210", "919876543210")
    assert wo.same_number("9876543210", "+91 98765-43210")
    assert not wo.same_number("+91 98765 43210", "+91 98765 43211")
    assert not wo.same_number("", "+91 98765 43210")
    assert not wo.same_number("12345", "912345")  # too short to match on a suffix


def test_appsecret_proof_is_hmac_of_token_keyed_by_secret():
    expected = hmac.new(b"secret", b"token", hashlib.sha256).hexdigest()
    assert wo.appsecret_proof("secret", "token") == expected


def test_signature_valid_is_strict():
    body = b'{"a":1}'
    assert wo.signature_valid(APP_SECRET, body, _sign(body))
    assert not wo.signature_valid(APP_SECRET, body, "sha256=deadbeef")
    assert not wo.signature_valid(APP_SECRET, body, "")
    assert not wo.signature_valid("", body, _sign(body))  # no secret configured -> refuse


def test_signup_url_must_be_metas_onboarding_link(monkeypatch):
    monkeypatch.setenv("META_EMBEDDED_SIGNUP_URL", "https://evil.example/onboard")
    assert wo.signup_url() == ""
    monkeypatch.setenv("META_EMBEDDED_SIGNUP_URL", wo.SIGNUP_URL_PREFIX + "?app_id=1")
    assert wo.signup_url().startswith(wo.SIGNUP_URL_PREFIX)


# ───────────────────────── the onboarding job ─────────────────────────

def test_onboard_runs_the_four_graph_calls_and_stores_unassigned(ctx):
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert ctx.graph.paths() == [
        f"POST {OWNER}/system_user_access_tokens",
        f"GET {WABA}/phone_numbers",
        f"POST {WABA}/subscribed_apps",
        "POST 5551/register",
    ]
    first, _, _, register = ctx.graph.calls
    assert first["token"] == SYSTEM_TOKEN
    assert first["form"] == {"appsecret_proof": wo.appsecret_proof(APP_SECRET, SYSTEM_TOKEN), "fetch_only": "true"}
    assert register["token"] == BUSINESS_TOKEN
    assert register["json"]["messaging_product"] == "whatsapp"
    assert len(register["json"]["pin"]) == 6 and register["json"]["pin"].isdigit()

    assert acc["status"] == "unassigned" and acc["company_id"] is None
    assert acc["webhook_subscribed"] is True and acc["token_set"] is True
    assert acc["numbers"][0]["registered"] is True and acc["numbers"][0]["pin_set"] is True
    # the public view never carries secrets
    assert BUSINESS_TOKEN not in json.dumps(acc) and "two_step_pin" not in json.dumps(acc)


def test_onboard_twice_does_not_call_meta_again(ctx):
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    n = len(ctx.graph.calls)
    again = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert len(ctx.graph.calls) == n and again["status"] == "unassigned"
    assert ctx.run(ctx.db.wa_onboarding_accounts.count_documents({})) == 1


def test_number_already_on_cloud_api_is_not_registered_again(ctx):
    ctx.graph.numbers[0]["platform_type"] = "CLOUD_API"
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert not any(p.endswith("/register") for p in ctx.graph.paths())
    assert acc["numbers"][0]["registered"] is True and acc["numbers"][0]["pin_set"] is False


def test_register_failure_is_recorded_per_number_not_fatal(ctx):
    ctx.graph.fail["/register"] = "Meta error 133005: PIN mismatch"
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "unassigned"
    assert acc["numbers"][0]["registered"] is False
    assert "133005" in acc["numbers"][0]["register_error"]


def test_token_failure_marks_account_failed_and_retry_recovers(ctx):
    ctx.graph.fail["/system_user_access_tokens"] = "Meta error 190: bad token"
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "failed" and "190" in acc["last_error"]
    assert ("wa_onboarding_failed", WABA, {"error": "Meta error 190: bad token"}) in ctx.audits

    ctx.graph.fail.clear()
    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/retry", headers=_h("sa"))
    assert r.status_code == 200 and r.json()["status"] == "unassigned" and r.json()["last_error"] == ""


def test_missing_platform_token_or_secret_fails_with_clear_message(ctx, monkeypatch):
    ctx.state["platform_token"] = ""
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "failed" and "system token" in acc["last_error"]
    assert ctx.graph.calls == []

    ctx.state["platform_token"] = SYSTEM_TOKEN
    monkeypatch.delenv("FB_APP_SECRET")
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER, force=True))
    assert acc["status"] == "failed" and "FB_APP_SECRET" in acc["last_error"]


def test_token_and_pin_are_encrypted_at_rest_when_kek_is_set(ctx, monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setenv("SECRETS_KEK", Fernet.generate_key().decode())
    monkeypatch.setattr(crypto, "_primary", None)
    monkeypatch.setattr(crypto, "_multi", None)
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    doc = ctx.run(ctx.db.wa_onboarding_accounts.find_one({"waba_id": WABA}))
    assert doc["access_token"].startswith("enc::v1::")
    assert doc["numbers"][0]["two_step_pin"].startswith("enc::v1::")
    assert crypto.decrypt(doc["access_token"]) == BUSINESS_TOKEN
    monkeypatch.setattr(crypto, "_primary", None)
    monkeypatch.setattr(crypto, "_multi", None)


# ───────────────────────── webhook entry point ─────────────────────────

def _partner_added(waba=WABA, owner=OWNER):
    return {"event": "PARTNER_ADDED", "waba_info": {"waba_id": waba, "owner_business_id": owner}}


def test_webhook_event_with_valid_signature_starts_onboarding(ctx):
    body = json.dumps({"x": 1}).encode()

    async def go():
        waba = await ctx.router.handle_account_update(_partner_added(), raw_body=body, signature=_sign(body))
        await asyncio.sleep(0.05)  # let the background task finish
        return waba
    assert ctx.run(go()) == WABA
    doc = ctx.run(ctx.db.wa_onboarding_accounts.find_one({"waba_id": WABA}))
    assert doc and doc["status"] == "unassigned"


def test_webhook_event_with_bad_or_missing_signature_is_ignored(ctx, monkeypatch):
    body = b"{}"
    assert ctx.run(ctx.router.handle_account_update(_partner_added(), raw_body=body, signature="sha256=bad")) is None
    assert ctx.run(ctx.router.handle_account_update(_partner_added(), raw_body=body, signature="")) is None
    monkeypatch.delenv("FB_APP_SECRET")
    assert ctx.run(ctx.router.handle_account_update(_partner_added(), raw_body=body, signature=_sign(body))) is None
    assert ctx.graph.calls == []
    assert ctx.run(ctx.db.wa_onboarding_accounts.count_documents({})) == 0


def test_other_account_update_events_are_ignored(ctx):
    body = b"{}"
    for event in ("PARTNER_REMOVED", "ACCOUNT_VIOLATION", ""):
        value = {"event": event, "waba_info": {"waba_id": WABA, "owner_business_id": OWNER}}
        assert ctx.run(ctx.router.handle_account_update(value, raw_body=body, signature=_sign(body))) is None
    incomplete = {"event": "PARTNER_ADDED", "waba_info": {"waba_id": WABA}}
    assert ctx.run(ctx.router.handle_account_update(incomplete, raw_body=body, signature=_sign(body))) is None
    assert ctx.graph.calls == []


# ───────────────────────── intent + automatic attach ─────────────────────────

def test_intent_then_onboarding_attaches_to_that_company(ctx):
    r = ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "98765 43210"}, headers=_h("acme"))
    assert r.status_code == 200
    assert r.json()["signup_url"].startswith(wo.SIGNUP_URL_PREFIX)
    assert r.json()["intent"]["status"] == "pending"

    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "assigned" and acc["company_id"] == "acme" and acc["assigned_by"] == "system"

    cfg = ctx.run(ctx.db.company_whatsapp_configs.find_one({"company_id": "acme", "phone_number_id": "5551"}))
    assert cfg["access_token"] == BUSINESS_TOKEN  # plaintext only because no KEK in this test
    assert cfg["waba_id"] == WABA and cfg["business_id"] == OWNER
    assert cfg["mock"] is False and cfg["is_active"] is True and cfg["is_primary"] is True
    assert cfg["onboarded_via"] == wo.SOURCE and cfg["verify_token"].startswith("tzs_") and cfg["id"]

    st = ctx.client.get("/api/whatsapp/onboarding/status", headers=_h("acme")).json()
    assert st["connected"] is True and st["pending"] is False
    assert st["intent"]["status"] == "matched" and st["numbers"][0]["phone_number_id"] == "5551"
    assert ("acme", {"type": "wa_onboarded", "waba_id": WABA, "phone_number_ids": ["5551"]}) in ctx.hub.events
    # the other company sees nothing
    other = ctx.client.get("/api/whatsapp/onboarding/status", headers=_h("beta")).json()
    assert other["connected"] is False and other["intent"] is None


def test_no_intent_means_unassigned_and_never_guessed(ctx):
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+91 90000 00000"}, headers=_h("beta"))
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "unassigned" and acc["company_id"] is None
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({})) == 0


def test_two_companies_claiming_one_number_is_left_for_super_admin(ctx):
    for who in ("acme", "beta"):
        ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h(who))
    acc = ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert acc["status"] == "unassigned"
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({})) == 0


def test_auto_assign_can_be_switched_off(ctx, monkeypatch):
    monkeypatch.setenv("WA_ONBOARDING_AUTO_ASSIGN", "false")
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    assert ctx.run(ctx.router.onboard_waba(WABA, OWNER))["status"] == "unassigned"


def test_expired_intent_does_not_match(ctx):
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    ctx.run(ctx.db.wa_onboarding_intents.update_many({}, {"$set": {"expires_at": "2000-01-01T00:00:00+00:00"}}))
    assert ctx.run(ctx.router.onboard_waba(WABA, OWNER))["status"] == "unassigned"
    st = ctx.client.get("/api/whatsapp/onboarding/status", headers=_h("acme")).json()
    assert st["intent"]["status"] == "expired" and st["pending"] is False


def test_new_intent_replaces_the_previous_pending_one(ctx):
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+911111111111"}, headers=_h("acme"))
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    statuses = sorted(d["status"] for d in ctx.run(ctx.db.wa_onboarding_intents.find({}).to_list(10)))
    assert statuses == ["pending", "replaced"]


def test_intent_validation_and_roles(ctx):
    post = lambda who, phone: ctx.client.post(  # noqa: E731
        "/api/whatsapp/onboarding/intent", json={"phone": phone}, headers=_h(who))
    assert post("acme", "abc-def").status_code == 400        # no digits
    assert post("acme", "12345").status_code == 422          # too short for the model
    assert post("sa", "+919876543210").status_code == 400    # super admin has no company
    assert post("agent", "+919876543210").status_code == 403
    assert ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}).status_code == 401


def test_intent_refused_when_backend_cannot_finish_onboarding(ctx):
    ctx.state["platform_token"] = ""
    r = ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    assert r.status_code == 503


# ───────────────────────── super admin: list / assign / move ─────────────────────────

def test_super_admin_assigns_an_unassigned_account(ctx):
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    listed = ctx.client.get("/api/whatsapp/onboarding/accounts", headers=_h("sa")).json()
    assert [a["status"] for a in listed] == ["unassigned"]

    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/assign",
                        json={"company_id": "beta"}, headers=_h("sa"))
    assert r.status_code == 200 and r.json()["company_id"] == "beta"
    assert r.json()["assigned_by"] == "sa@platform.test"
    listed = ctx.client.get("/api/whatsapp/onboarding/accounts", headers=_h("sa")).json()
    assert listed[0]["company_name"] == "Beta"
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({"company_id": "beta"})) == 1


def test_moving_an_account_takes_the_number_from_the_old_company(ctx):
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assign = lambda cid: ctx.client.post(  # noqa: E731
        f"/api/whatsapp/onboarding/accounts/{WABA}/assign", json={"company_id": cid}, headers=_h("sa"))
    assert assign("acme").status_code == 200
    assert assign("beta").status_code == 200
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({"company_id": "acme"})) == 0
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({"company_id": "beta"})) == 1


def test_assign_refuses_a_number_another_company_added_by_hand(ctx):
    ctx.run(ctx.db.company_whatsapp_configs.insert_one(
        {"id": "x", "company_id": "beta", "phone_number_id": "5551", "onboarded_via": "manual"}))
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/assign",
                        json={"company_id": "acme"}, headers=_h("sa"))
    assert r.status_code == 409
    assert ctx.run(ctx.db.company_whatsapp_configs.count_documents({"company_id": "acme"})) == 0


def test_assign_errors(ctx):
    url = f"/api/whatsapp/onboarding/accounts/{WABA}/assign"
    assert ctx.client.post(url, json={"company_id": "acme"}, headers=_h("sa")).status_code == 404
    ctx.graph.fail["/system_user_access_tokens"] = "Meta error 190: bad token"
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    assert ctx.client.post(url, json={"company_id": "acme"}, headers=_h("sa")).status_code == 400  # not finished
    ctx.graph.fail.clear()
    ctx.run(ctx.router.onboard_waba(WABA, OWNER, force=True))
    assert ctx.client.post(url, json={"company_id": "nope"}, headers=_h("sa")).status_code == 404


def test_existing_primary_number_stays_primary(ctx):
    ctx.run(ctx.db.company_whatsapp_configs.insert_one(
        {"id": "old", "company_id": "acme", "phone_number_id": "1111", "is_primary": True}))
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/assign", json={"company_id": "acme"}, headers=_h("sa"))
    new = ctx.run(ctx.db.company_whatsapp_configs.find_one({"company_id": "acme", "phone_number_id": "5551"}))
    old = ctx.run(ctx.db.company_whatsapp_configs.find_one({"company_id": "acme", "phone_number_id": "1111"}))
    assert new["is_primary"] is False and old["is_primary"] is True


def test_retry_on_attached_account_refreshes_the_company_token(ctx):
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    ctx.run(ctx.db.company_whatsapp_configs.update_one(
        {"company_id": "acme"}, {"$set": {"access_token": "STALE", "verify_token": "tzs_keepme"}}))
    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/retry", headers=_h("sa"))
    assert r.status_code == 200 and r.json()["status"] == "assigned" and r.json()["company_id"] == "acme"
    cfg = ctx.run(ctx.db.company_whatsapp_configs.find_one({"company_id": "acme"}))
    assert cfg["access_token"] == BUSINESS_TOKEN and cfg["verify_token"] == "tzs_keepme"


def test_failed_retry_keeps_an_attached_account_attached(ctx):
    ctx.client.post("/api/whatsapp/onboarding/intent", json={"phone": "+919876543210"}, headers=_h("acme"))
    ctx.run(ctx.router.onboard_waba(WABA, OWNER))
    ctx.graph.fail["/system_user_access_tokens"] = "Meta error 190: bad token"
    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/retry", headers=_h("sa"))
    assert r.json()["status"] == "assigned" and "190" in r.json()["last_error"]
    cfg = ctx.run(ctx.db.company_whatsapp_configs.find_one({"company_id": "acme"}))
    assert cfg["access_token"] == BUSINESS_TOKEN


def test_manual_trigger_and_platform_only_guards(ctx):
    r = ctx.client.post("/api/whatsapp/onboarding/accounts",
                        json={"waba_id": WABA, "owner_business_id": OWNER}, headers=_h("sa"))
    assert r.status_code == 200 and r.json()["status"] == "unassigned"
    for path, method in (("/api/whatsapp/onboarding/accounts", "get"),
                         (f"/api/whatsapp/onboarding/accounts/{WABA}/retry", "post")):
        assert getattr(ctx.client, method)(path, headers=_h("acme")).status_code == 403
    r = ctx.client.post(f"/api/whatsapp/onboarding/accounts/{WABA}/assign",
                        json={"company_id": "acme"}, headers=_h("acme"))
    assert r.status_code == 403


def test_config_reports_what_is_missing_only_to_platform_staff(ctx, monkeypatch):
    ok = ctx.client.get("/api/whatsapp/onboarding/config", headers=_h("acme")).json()
    assert ok["enabled"] is True and ok["signup_url"].startswith(wo.SIGNUP_URL_PREFIX) and ok["missing"] == []
    monkeypatch.delenv("FB_APP_SECRET")
    tenant = ctx.client.get("/api/whatsapp/onboarding/config", headers=_h("acme")).json()
    staff = ctx.client.get("/api/whatsapp/onboarding/config", headers=_h("sa")).json()
    assert tenant["enabled"] is False and tenant["missing"] == []
    assert staff["enabled"] is False and staff["missing"] == ["FB_APP_SECRET"]
