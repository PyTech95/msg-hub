"""Unit tests for company_admin.py (Super Admin: company overview and admin login).

Self-contained: an in-memory MongoDB (mongomock-motor). No running backend.

    pip install mongomock-motor
    cd backend && pytest tests/test_company_admin_unit.py -n 0
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("mongomock_motor")
from fastapi import Depends, FastAPI, Header, HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from mongomock_motor import AsyncMongoMockClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import company_admin as ca  # noqa: E402

NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
USERS = {
    "sa": {"id": "u-sa", "role": "super_admin", "company_id": None, "email": "sa@platform.co"},
    "acme": {"id": "u-acme", "role": "admin", "company_id": "acme"},
    "tenant-sa": {"id": "u-tsa", "role": "super_admin", "company_id": "acme"},
}


def at(days_ago: float = 0) -> str:
    return (NOW - timedelta(days=days_ago)).isoformat()


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class Ctx:
    pass


@pytest.fixture()
def c():
    ctx = Ctx()
    ctx.db = AsyncMongoMockClient()["t"]
    ctx.audits = []
    ctx.hashed = []

    async def current_user(x_user: str = Header(default="")):
        if x_user not in USERS:
            raise HTTPException(401, "Not authenticated")
        return USERS[x_user]

    def platform_only(*roles):
        async def dep(user: dict = Depends(current_user)):
            if user["role"] not in roles:
                raise HTTPException(403, "Requires role")
            if user.get("company_id"):
                raise HTTPException(403, "Platform-level access required")
            return user
        return dep

    async def audit(action, target_type="", target_id="", actor=None, meta=None):
        ctx.audits.append({"action": action, "target_id": target_id, "actor": (actor or {}).get("id"), "meta": meta})

    def hash_pw(p):
        ctx.hashed.append(p)
        return "hash:" + p

    app = FastAPI()
    app.include_router(ca.build_company_admin_router(
        db=ctx.db, platform_only=platform_only, audit=audit, hash_pw=hash_pw, clock=lambda: NOW))
    ctx.client = TestClient(app)
    run(seed(ctx.db))
    return ctx


async def seed(db):
    await db.companies.insert_many([
        {"id": "acme", "name": "Acme Traders", "admin_email": "boss@acme.co", "is_active": True, "created_at": at(90)},
        {"id": "empty", "name": "Empty Co", "admin_email": "owner@empty.co", "is_active": False, "created_at": at(2)},
        {"id": "orphan", "name": "No Admin Co", "admin_email": "gone@orphan.co", "is_active": True, "created_at": at(1)},
    ])
    await db.users.insert_many([
        {"id": "u-boss", "email": "boss@acme.co", "name": "Boss", "role": "admin", "company_id": "acme",
         "password_hash": "hash:old", "token_version": 4, "totp_enabled": True, "created_at": at(90)},
        {"id": "u-agent", "email": "agent@acme.co", "role": "agent", "company_id": "acme",
         "password_hash": "hash:a", "token_version": 1, "created_at": at(50)},
        {"id": "u-owner", "email": "owner@empty.co", "role": "admin", "company_id": "empty",
         "password_hash": "hash:o", "created_at": at(2)},                      # legacy: no token_version
        {"id": "u-sa", "email": "sa@platform.co", "role": "super_admin", "company_id": None,
         "password_hash": "hash:sa", "token_version": 1},
    ])
    await db.audit_logs.insert_many([
        {"action": "login", "actor_id": "u-boss", "company_id": "acme", "created_at": at(3)},
        {"action": "login", "actor_id": "u-agent", "company_id": "acme", "created_at": at(1)},
        {"action": "login_failed", "actor_id": None, "company_id": None, "created_at": at(0)},
    ])
    await db.wallets.insert_one({"company_id": "acme", "balance_paise": 123450, "low_balance_threshold_paise": 5000})
    await db.wallet_transactions.insert_many([
        {"company_id": "acme", "type": "credit", "amount_paise": 500000, "meta": {"source": "razorpay", "order_id": "o1"}, "created_at": at(10)},
        {"company_id": "acme", "type": "credit", "amount_paise": 100000, "created_at": at(5),
         "meta": {"reason": "cash received", "manual": True, "by": "sa@platform.co"}},
        {"company_id": "acme", "type": "debit", "amount_paise": 20000, "created_at": at(5),
         "meta": {"reason": "typed too much", "manual": True, "by": "sa@platform.co"}},
        {"company_id": "acme", "type": "debit", "amount_paise": 30000, "meta": {"source": "razorpay_refund"}, "created_at": at(3)},
        {"company_id": "acme", "type": "credit", "amount_paise": 900000, "meta": {"source": "razorpay_webhook"}, "created_at": at(45)},
        {"company_id": "acme", "type": "debit", "amount_paise": 1100, "meta": {"wa_category": "marketing"}, "created_at": at(4)},
        {"company_id": "acme", "type": "debit", "amount_paise": 400, "meta": {}, "created_at": at(4)},
        {"company_id": "acme", "type": "credit", "amount_paise": 400, "meta": {"reason": "send_failed_refund"}, "created_at": at(2)},
        {"company_id": "acme", "type": "debit", "amount_paise": 99999, "meta": {}, "created_at": at(40)},
        {"company_id": "empty", "type": "credit", "amount_paise": 777, "created_at": at(100),
         "meta": {"reason": "opening balance", "manual": True}},
    ])
    await db.company_whatsapp_configs.insert_many([
        {"company_id": "acme", "phone_number_id": "111", "display_phone_number": "+91 98765 00002", "verified_name": "Acme",
         "is_primary": False, "mock": True, "is_active": True, "onboarded_via": "manual", "access_token": "SECRET-TOKEN"},
        {"company_id": "acme", "phone_number_id": "222", "display_phone_number": "+91 98765 00001", "verified_name": "Acme Traders",
         "is_primary": True, "mock": False, "is_active": True, "onboarded_via": "meta_hosted_signup",
         "quality_rating": "GREEN", "access_token": "SECRET-TOKEN"},
        {"company_id": "acme", "phone_number_id": "333", "display_phone_number": "+91 98765 00003",
         "is_primary": False, "mock": False, "is_active": False},
    ])
    await db.wa_onboarding_accounts.insert_one({"company_id": "acme", "waba_id": "w1", "status": "assigned"})
    await db.wa_onboarding_intents.insert_many([
        {"company_id": "empty", "status": "pending", "expires_at": at(-1)},
        {"company_id": "acme", "status": "pending", "expires_at": at(1)},          # expired
    ])
    msgs = []
    for i, (ch, status, direction, days) in enumerate(
            [("whatsapp", "delivered", "outbound", 1), ("whatsapp", "read", "outbound", 2), ("whatsapp", "failed", "outbound", 2),
             ("whatsapp", "sent", "outbound", 3), ("whatsapp", "delivered", "outbound", 60), ("sms", "delivered", "outbound", 6),
             ("whatsapp", "received", "inbound", 1), ("whatsapp", "received", "inbound", 70)]):
        msgs.append({"id": f"m{i}", "company_id": "acme", "channel": ch, "status": status,
                     "direction": direction, "created_at": at(days)})
    msgs.append({"id": "other", "company_id": "empty-other", "channel": "whatsapp", "status": "delivered",
                 "direction": "outbound", "created_at": at(1)})
    await db.messages.insert_many(msgs)
    await db.contacts.insert_many([{"company_id": "acme", "id": f"c{i}"} for i in range(7)])
    await db.campaigns.insert_many([
        {"company_id": "acme", "status": "running", "created_at": at(2)},
        {"company_id": "acme", "status": "completed", "created_at": at(20)},
    ])
    await db.sender_ids.insert_one({"company_id": "acme", "sender_id": "ACMETR"})
    await db.otp_subscriptions.insert_one({"company_id": "acme", "plan_name": "Starter", "status": "active"})
    await db.otp_api_keys.insert_many([{"company_id": "acme", "revoked_at": None}, {"company_id": "acme", "revoked_at": at(3)}])
    await db.otp_requests.insert_many([{"company_id": "acme", "created_at": at(1)}, {"company_id": "acme", "created_at": at(80)}])
    await db.chatbots.insert_many([{"company_id": "acme", "status": "published"}, {"company_id": "acme", "status": "draft"}])
    await db.email_domains.insert_one({"company_id": "acme", "domain": "acme.co"})
    await db.subscriptions.insert_one({"company_id": "acme", "status": "active", "plan_name": "Growth",
                                       "billing_cycle": "monthly", "expires_at": at(-20)})
    await db.login_attempts.insert_many([
        {"identifier": "boss@acme.co", "fails": 5, "locked_until": at(-0.01)},
        {"identifier": "someone@else.co", "fails": 5},
    ])
    await db.password_reset_tokens.insert_many([
        {"id": "t1", "user_id": "u-boss", "token": "abc", "used": False},
        {"id": "t2", "user_id": "u-agent", "token": "def", "used": False},
    ])


def sa(c, method, path, **kw):
    return getattr(c.client, method)(path, headers={"x-user": "sa"}, **kw)


def services(body):
    return {s["key"]: s for s in body["services"]}


# ─────────── who may call ───────────

@pytest.mark.parametrize("who,code", [("", 401), ("acme", 403), ("tenant-sa", 403)])
@pytest.mark.parametrize("method,path", [("get", "/api/companies/acme/overview"),
                                         ("post", "/api/companies/acme/admin-credentials")])
def test_only_the_platform_super_admin_may_call(c, who, code, method, path):
    kw = {"json": {"password": "NewPassw0rd!"}} if method == "post" else {}
    r = getattr(c.client, method)(path, headers={"x-user": who}, **kw)
    assert r.status_code == code
    assert run(c.db.users.find_one({"id": "u-boss"}))["password_hash"] == "hash:old"


@pytest.mark.parametrize("method,path", [("get", "/api/companies/nope/overview"),
                                         ("post", "/api/companies/nope/admin-credentials")])
def test_unknown_company_is_404(c, method, path):
    kw = {"json": {"password": "NewPassw0rd!"}} if method == "post" else {}
    assert sa(c, method, path, **kw).status_code == 404


# ─────────── overview ───────────

def test_overview_of_a_busy_company(c):
    r = sa(c, "get", "/api/companies/acme/overview")
    assert r.status_code == 200
    b = r.json()
    assert b["company"] == {"id": "acme", "name": "Acme Traders", "admin_email": "boss@acme.co",
                            "is_active": True, "created_at": at(90)}
    assert b["window_days"] == 30
    assert b["users"]["total"] == 2 and b["users"]["by_role"] == {"admin": 1, "agent": 1}
    assert b["users"]["last_login_at"] == at(1)
    assert b["users"]["admin"] == {"id": "u-boss", "email": "boss@acme.co", "name": "Boss",
                                   "two_factor_enabled": True, "last_login_at": at(3)}
    assert b["contacts"] == 7
    assert b["campaigns"] == {"total": 2, "active": 1, "last_campaign_at": at(2)}
    assert b["plan"] == {"name": "Growth", "billing_cycle": "monthly", "expires_at": at(-20)}


def test_overview_wallet_counts_only_the_window_and_nets_refunds(c):
    w = sa(c, "get", "/api/companies/acme/overview").json()["wallet"]
    assert w["balance_paise"] == 123450
    # online 500000 + manual 100000, less 20000 deducted by hand and 30000 refunded to the client;
    # the 45-day-old payment is outside the window
    assert w["recharged_paise"] == 550000
    assert w["spent_paise"] == 1100                  # 1100 + 400 debited, 400 given back for a failed send
    assert w["last_recharge_at"] == at(5)            # a failed-send refund (2 days ago) is not a recharge


def test_overview_wallet_last_recharge_may_be_older_than_the_window(c):
    w = sa(c, "get", "/api/companies/empty/overview").json()["wallet"]
    assert w == {"balance_paise": 0, "low_balance_threshold_paise": 0, "recharged_paise": 0,
                 "spent_paise": 0, "last_recharge_at": at(100)}
    assert sa(c, "get", "/api/companies/orphan/overview").json()["wallet"]["last_recharge_at"] is None


def test_overview_messages_by_channel(c):
    m = sa(c, "get", "/api/companies/acme/overview").json()["messages"]
    assert m["total"] == 8                           # all time, both directions, this company only
    assert m["channels"] == {"whatsapp": {"sent": 4, "delivered": 2, "failed": 1},
                             "sms": {"sent": 1, "delivered": 1, "failed": 0}}
    assert m["received"] == 1
    assert m["last_message_at"] == at(1)


def test_overview_whatsapp_numbers_without_secrets(c):
    r = sa(c, "get", "/api/companies/acme/overview")
    wa = r.json()["whatsapp"]
    assert [n["phone_number_id"] for n in wa["numbers"]] == ["222", "111", "333"]      # primary first
    assert [n["live"] for n in wa["numbers"]] == [True, False, False]                 # mock and disabled are not live
    assert wa["numbers"][0]["onboarded_via"] == "meta_hosted_signup" and wa["numbers"][0]["quality_rating"] == "GREEN"
    assert wa["live_numbers"] == 1 and wa["meta_accounts"] == 1
    assert wa["signup_pending"] is False             # its pending intent has expired
    assert "SECRET-TOKEN" not in r.text and "access_token" not in r.text and "password_hash" not in r.text


def test_overview_services_of_a_busy_company(c):
    s = services(sa(c, "get", "/api/companies/acme/overview").json())
    assert list(s) == ["whatsapp", "sms", "otp", "voice", "email", "chatbots", "api"]
    assert s["whatsapp"]["state"] == "running" and s["whatsapp"]["summary"] == "1 live number, 4 sent in 30 days"
    assert s["sms"]["state"] == "running" and "1 sent in 30 days, 1 sender ID" == s["sms"]["summary"]
    assert s["otp"]["state"] == "running" and s["otp"]["summary"] == "Plan: Starter (active), 1 OTPs in 30 days, 1 API key"
    assert s["voice"] == {"key": "voice", "name": "Voice", "state": "off", "summary": "Not used"}
    assert s["email"]["state"] == "setup" and s["email"]["summary"] == "0 sent in 30 days, 1 domain"
    assert s["chatbots"]["state"] == "running" and s["chatbots"]["summary"] == "1 published of 2"
    assert s["api"]["state"] == "off"


def test_overview_of_a_company_that_uses_nothing(c):
    b = sa(c, "get", "/api/companies/empty/overview").json()
    assert b["company"]["is_active"] is False
    assert b["users"]["total"] == 1 and b["users"]["last_login_at"] is None
    assert b["users"]["admin"]["two_factor_enabled"] is False and b["users"]["admin"]["last_login_at"] is None
    assert b["wallet"]["balance_paise"] == 0 and b["wallet"]["spent_paise"] == 0
    assert run(c.db.wallets.find_one({"company_id": "empty"})) is None      # looking does not create a wallet
    assert b["messages"] == {"total": 0, "channels": {}, "received": 0, "last_message_at": None}
    assert b["whatsapp"]["numbers"] == [] and b["whatsapp"]["signup_pending"] is True
    assert b["plan"] is None and b["contacts"] == 0
    s = services(b)
    assert s["whatsapp"]["state"] == "setup" and s["whatsapp"]["summary"] == "Signup with Meta started, not finished"
    assert {k: v["state"] for k, v in s.items() if k != "whatsapp"} == {
        "sms": "off", "otp": "off", "voice": "off", "email": "off", "chatbots": "off", "api": "off"}


def test_overview_when_the_admin_login_is_gone(c):
    b = sa(c, "get", "/api/companies/orphan/overview").json()
    assert b["users"]["total"] == 0 and b["users"]["admin"] is None
    assert services(b)["whatsapp"] == {"key": "whatsapp", "name": "WhatsApp", "state": "off", "summary": "No number connected"}


# ─────────── admin login ───────────

def test_new_password_signs_the_user_out_and_unlocks_the_login(c):
    r = sa(c, "post", "/api/companies/acme/admin-credentials", json={"password": "NewPassw0rd!"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "email": "boss@acme.co", "email_changed": False, "password_changed": True,
                        "signed_out": True, "two_factor_enabled": True}
    assert "NewPassw0rd!" not in r.text and r.headers["cache-control"] == "no-store"
    u = run(c.db.users.find_one({"id": "u-boss"}))
    assert u["password_hash"] == "hash:NewPassw0rd!" and u["token_version"] == 5 and u["email"] == "boss@acme.co"
    assert run(c.db.login_attempts.find_one({"identifier": "boss@acme.co"})) is None
    assert run(c.db.login_attempts.find_one({"identifier": "someone@else.co"})) is not None
    assert run(c.db.password_reset_tokens.find_one({"id": "t1"}))["used"] is True
    assert run(c.db.password_reset_tokens.find_one({"id": "t2"}))["used"] is False
    assert run(c.db.users.find_one({"id": "u-agent"}))["token_version"] == 1          # others stay signed in
    assert c.audits == [{"action": "company_admin_credentials_changed", "target_id": "acme", "actor": "u-sa",
                         "meta": {"user_id": "u-boss", "company_name": "Acme Traders",
                                  "email_changed": False, "password_changed": True}}]
    assert "NewPassw0rd!" not in str(c.audits)


def test_new_email_moves_the_login_and_the_company_record(c):
    r = sa(c, "post", "/api/companies/acme/admin-credentials", json={"email": "  New.Boss@Acme.Co "})
    assert r.status_code == 200 and r.json()["email"] == "new.boss@acme.co"
    assert r.json()["email_changed"] is True and r.json()["password_changed"] is False
    u = run(c.db.users.find_one({"id": "u-boss"}))
    assert u["email"] == "new.boss@acme.co" and u["password_hash"] == "hash:old" and u["token_version"] == 5
    assert run(c.db.companies.find_one({"id": "acme"}))["admin_email"] == "new.boss@acme.co"
    assert c.hashed == []
    # the overview and a second change still find the same login
    assert sa(c, "get", "/api/companies/acme/overview").json()["users"]["admin"]["email"] == "new.boss@acme.co"
    r = sa(c, "post", "/api/companies/acme/admin-credentials", json={"email": "third@acme.co", "password": "Another#Pass9"})
    assert r.status_code == 200 and r.json()["email_changed"] and r.json()["password_changed"]
    u = run(c.db.users.find_one({"id": "u-boss"}))
    assert u["email"] == "third@acme.co" and u["password_hash"] == "hash:Another#Pass9" and u["token_version"] == 6


def test_legacy_user_without_token_version_is_still_signed_out(c):
    assert sa(c, "post", "/api/companies/empty/admin-credentials", json={"password": "NewPassw0rd!"}).status_code == 200
    assert run(c.db.users.find_one({"id": "u-owner"}))["token_version"] == 2      # tokens issued before carry 1


@pytest.mark.parametrize("body,code,part", [
    ({}, 400, "Nothing to change"),
    ({"email": "boss@acme.co"}, 400, "Nothing to change"),                    # same email, no password
    ({"email": "BOSS@acme.co", "password": ""}, 400, "Nothing to change"),
    ({"password": "short7!"}, 400, "at least 8"),
    ({"password": " NewPassw0rd!"}, 400, "space"),
    ({"password": "p" * 73}, 400, "too long"),
    ({"password": "ज" * 25}, 400, "too long"),                                  # 75 bytes in UTF-8
    ({"password": "boss@acme.co"}, 400, "same as the email"),
    ({"email": "new@acme.co", "password": "NEW@acme.co"}, 400, "same as the email"),
    ({"email": "agent@acme.co"}, 409, "already used"),                        # another login of this company
    ({"email": "sa@platform.co"}, 409, "already used"),                       # the platform's own login
    ({"email": "not-an-email"}, 422, ""),
])
def test_refused_changes_leave_everything_alone(c, body, code, part):
    r = sa(c, "post", "/api/companies/acme/admin-credentials", json=body)
    assert r.status_code == code
    if part:
        assert part in r.json()["detail"]
    u = run(c.db.users.find_one({"id": "u-boss"}))
    assert (u["email"], u["password_hash"], u["token_version"]) == ("boss@acme.co", "hash:old", 4)
    assert run(c.db.companies.find_one({"id": "acme"}))["admin_email"] == "boss@acme.co"
    assert run(c.db.login_attempts.find_one({"identifier": "boss@acme.co"})) is not None
    assert c.audits == [] and c.hashed == []


def test_longest_allowed_password_is_accepted(c):
    assert sa(c, "post", "/api/companies/acme/admin-credentials", json={"password": "p" * 72}).status_code == 200
    assert sa(c, "post", "/api/companies/acme/admin-credentials", json={"password": "Abcd#123"}).status_code == 200


def test_company_without_an_admin_login_says_so(c):
    r = sa(c, "post", "/api/companies/orphan/admin-credentials", json={"password": "NewPassw0rd!"})
    assert r.status_code == 409 and "no admin login" in r.json()["detail"]


def test_falls_back_to_the_oldest_admin_when_the_first_login_was_removed(c):
    run(c.db.users.insert_many([
        {"id": "u-new", "email": "later@orphan.co", "role": "admin", "company_id": "orphan", "password_hash": "x",
         "token_version": 1, "created_at": at(0.5)},
        {"id": "u-old", "email": "first@orphan.co", "role": "admin", "company_id": "orphan", "password_hash": "x",
         "token_version": 1, "created_at": at(0.9)},
        {"id": "u-mgr", "email": "mgr@orphan.co", "role": "manager", "company_id": "orphan", "password_hash": "x",
         "token_version": 1, "created_at": at(1)},
    ]))
    r = sa(c, "post", "/api/companies/orphan/admin-credentials", json={"email": "owner@orphan.co"})
    assert r.status_code == 200
    assert run(c.db.users.find_one({"id": "u-old"}))["email"] == "owner@orphan.co"
    assert run(c.db.users.find_one({"id": "u-new"}))["email"] == "later@orphan.co"
    # the company record named a login that no longer exists; it is left as it was
    assert run(c.db.companies.find_one({"id": "orphan"}))["admin_email"] == "gone@orphan.co"


@pytest.mark.parametrize("pw,email,ok", [
    ("Abcd#123", "", True), ("abcdefgh", "a@b.c", True), ("1234567", "", False), ("", "", False),
    ("trailing ", "", False), ("a@b.co.in", "A@B.CO.IN", False),
])
def test_check_password(pw, email, ok):
    assert (ca.check_password(pw, email) == "") is ok
