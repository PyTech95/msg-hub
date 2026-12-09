"""Unit tests for wa_pricing.py (WhatsApp price per message by Meta category).

Self-contained: an in-memory MongoDB (mongomock-motor) and a fake Meta template list.
No running backend, no real Meta calls.

    pip install mongomock-motor
    cd backend && pytest tests/test_wa_pricing_unit.py -n 0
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
import wa_pricing as wp  # noqa: E402

WABA = "9001"
USERS = {
    "sa": {"id": "u-sa", "role": "super_admin", "company_id": None},
    "acme": {"id": "u-acme", "role": "admin", "company_id": "acme"},
    "tenant-sa": {"id": "u-tsa", "role": "super_admin", "company_id": "acme"},
}


class FakeMeta:
    """Stands in for Meta's template list and for the tenant's saved credentials."""

    def __init__(self):
        self.templates = [
            {"name": "diwali_offer", "language": "hi", "category": "MARKETING"},
            {"name": "order_shipped", "language": "en_US", "category": "UTILITY"},
            {"name": "login_code", "language": "en_US", "category": "AUTHENTICATION"},
        ]
        self.list_calls = 0
        self.list_ok = True
        self.creds = {"access_token": "CLIENT-TOKEN", "phone_number_id": "5551",
                      "graph_version": "v22.0", "waba_id": WABA}
        self.creds_error = None

    async def get_credentials(self, company_id=None, phone_number_id=None):
        if self.creds_error:
            raise self.creds_error
        return self.creds

    async def list_templates(self, access_token, waba_id, graph_version="v22.0", limit=100):
        self.list_calls += 1
        assert access_token == "CLIENT-TOKEN" and waba_id == WABA
        if not self.list_ok:
            return {"ok": False, "templates": [], "error": "Meta is down"}
        return {"ok": True, "templates": list(self.templates), "error": None}


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture()
def ctx():
    db = AsyncMongoMockClient()["testdb"]
    meta, clock, audits = FakeMeta(), Clock(), []
    pricing = wp.WaPricing(db, get_credentials=meta.get_credentials,
                           list_templates=meta.list_templates, clock=clock)

    async def current_user(x_user: str = Header(default="")):
        user = USERS.get(x_user)
        if not user:
            raise HTTPException(401, "Not authenticated")
        return dict(user)

    def platform_only(*roles):
        async def dep(user: dict = Depends(current_user)):
            if user["role"] != "super_admin" and user["role"] not in roles:
                raise HTTPException(403, "Forbidden")
            if user.get("company_id"):
                raise HTTPException(403, "Platform-level access required")
            return user
        return dep

    async def audit(action, target_type="", target_id="", actor=None, meta=None):
        audits.append((action, target_id, meta))

    app = FastAPI()
    app.include_router(wp.build_wa_pricing_router(
        pricing=pricing, current_user=current_user, platform_only=platform_only, audit=audit))
    asyncio.run(pricing.ensure_indexes())

    class Ctx:
        pass
    c = Ctx()
    c.db, c.meta, c.clock, c.audits, c.pricing = db, meta, clock, audits, pricing
    c.client = TestClient(app)
    c.run = asyncio.run
    return c


def _quote(c, **kw):
    return c.run(c.pricing.price_for_send("acme", **kw))


# ───────────────────────── prices ─────────────────────────

def test_default_prices_marketing_is_dearer_than_the_rest(ctx):
    assert ctx.run(ctx.pricing.rates_paise()) == {
        "marketing": 110, "utility": 40, "authentication": 40, "service": 40}


def test_set_rates_is_stored_and_used_at_once(ctx):
    saved = ctx.run(ctx.pricing.set_rates(
        {"marketing": 1.25, "utility": 0.2, "authentication": 0.15, "service": 0}))
    assert saved == {"marketing": 1.25, "utility": 0.2, "authentication": 0.15, "service": 0.0}
    row = ctx.run(ctx.db.system_settings.find_one({"key": wp.SETTING_KEY}))
    assert row["value"]["marketing"] == 1.25
    assert _quote(ctx, template_name="diwali_offer", template_language="hi")["price_paise"] == 125
    assert _quote(ctx)["price_paise"] == 0


def test_set_rates_rounds_to_whole_paise(ctx):
    saved = ctx.run(ctx.pricing.set_rates(
        {"marketing": 1.105, "utility": 0.115, "authentication": 0.4, "service": 0.4}))
    assert saved["utility"] == 0.12
    assert ctx.run(ctx.pricing.rates_paise())["utility"] == 12


@pytest.mark.parametrize("bad", [
    {"marketing": -1, "utility": 0.4, "authentication": 0.4, "service": 0.4},
    {"marketing": 1.1, "utility": 0.4, "authentication": 0.4},                  # one missing
    {"marketing": "abc", "utility": 0.4, "authentication": 0.4, "service": 0.4},
    {"marketing": 500, "utility": 0.4, "authentication": 0.4, "service": 0.4},
    {"marketing": float("nan"), "utility": 0.4, "authentication": 0.4, "service": 0.4},
])
def test_set_rates_refuses_bad_prices_and_keeps_the_old_ones(ctx, bad):
    with pytest.raises(ValueError):
        ctx.run(ctx.pricing.set_rates(bad))
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 110


def test_a_bad_stored_value_falls_back_to_the_default(ctx):
    ctx.run(ctx.db.system_settings.insert_one(
        {"key": wp.SETTING_KEY, "value": {"marketing": "oops", "utility": 0.2}}))
    assert ctx.run(ctx.pricing.rates_paise()) == {
        "marketing": 110, "utility": 20, "authentication": 40, "service": 40}


def test_another_process_changing_prices_is_seen_after_the_ttl(ctx):
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 110
    ctx.run(ctx.db.system_settings.update_one(
        {"key": wp.SETTING_KEY}, {"$set": {"value": {"marketing": 2}}}, upsert=True))
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 110   # still cached
    ctx.clock.t += wp.SETTINGS_TTL_SECONDS + 1
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 200


# ───────────────────────── which category a send is ─────────────────────────

def test_a_reply_that_is_not_a_template_is_service(ctx):
    assert _quote(ctx) == {"category": "service", "price_paise": 40, "source": "not_a_template"}
    assert _quote(ctx, template_name="   ")["category"] == "service"
    assert ctx.meta.list_calls == 0


@pytest.mark.parametrize("name,lang,category,paise", [
    ("diwali_offer", "hi", "marketing", 110),
    ("order_shipped", "en_US", "utility", 40),
    ("login_code", "en_US", "authentication", 40),
])
def test_a_template_is_priced_by_its_meta_category(ctx, name, lang, category, paise):
    q = _quote(ctx, template_name=name, template_language=lang)
    assert q == {"category": category, "price_paise": paise, "source": "meta"}


def test_meta_is_asked_once_for_a_whole_campaign(ctx):
    for _ in range(500):
        assert _quote(ctx, template_name="diwali_offer", template_language="hi")["price_paise"] == 110
    assert ctx.meta.list_calls == 1
    # and the other templates of that account came along with the same answer
    assert _quote(ctx, template_name="order_shipped")["source"] == "cache"
    assert ctx.meta.list_calls == 1


def test_template_name_case_and_spaces_do_not_matter(ctx):
    assert _quote(ctx, template_name="  Diwali_Offer ", template_language="hi")["category"] == "marketing"


def test_same_template_in_another_language_uses_the_known_category(ctx):
    assert _quote(ctx, template_name="diwali_offer", template_language="en_US")["category"] == "marketing"


def test_unknown_template_is_charged_the_highest_template_price(ctx):
    q = _quote(ctx, template_name="never_heard_of_it")
    assert q == {"category": "marketing", "price_paise": 110, "source": "unknown"}
    ctx.run(ctx.pricing.set_rates(
        {"marketing": 0.5, "utility": 2, "authentication": 0.4, "service": 0.4}))
    assert _quote(ctx, template_name="never_heard_of_it")["category"] == "utility"


def test_an_unknown_template_does_not_make_us_hammer_meta(ctx):
    for _ in range(50):
        _quote(ctx, template_name="never_heard_of_it")
    assert ctx.meta.list_calls == 1
    ctx.clock.t += wp.META_REFETCH_SECONDS + 1
    ctx.meta.templates.append({"name": "never_heard_of_it", "language": "en_US", "category": "UTILITY"})
    assert _quote(ctx, template_name="never_heard_of_it") == {
        "category": "utility", "price_paise": 40, "source": "meta"}
    assert ctx.meta.list_calls == 2


def test_no_live_account_means_unknown_not_a_crash(ctx):
    ctx.meta.creds = None
    assert _quote(ctx, template_name="diwali_offer")["source"] == "unknown"
    ctx.meta.creds = {"access_token": "CLIENT-TOKEN", "phone_number_id": "5551", "waba_id": ""}
    assert _quote(ctx, template_name="diwali_offer")["source"] == "unknown"
    ctx.meta.creds_error = HTTPException(400, "Selected number is in Mock mode")
    assert _quote(ctx, template_name="diwali_offer")["price_paise"] == 110
    assert ctx.meta.list_calls == 0


def test_meta_down_and_nothing_stored_is_unknown(ctx):
    ctx.meta.list_ok = False
    assert _quote(ctx, template_name="order_shipped") == {
        "category": "marketing", "price_paise": 110, "source": "unknown"}


def test_meta_down_uses_the_last_known_category(ctx):
    old = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    ctx.run(ctx.db.wa_template_categories.insert_one(
        {"waba_id": WABA, "name": "order_shipped", "language": "en_US",
         "category": "utility", "updated_at": old}))
    ctx.meta.list_ok = False
    assert _quote(ctx, template_name="order_shipped") == {
        "category": "utility", "price_paise": 40, "source": "stale"}


def test_a_template_meta_moved_to_marketing_is_repriced_after_the_ttl(ctx):
    assert _quote(ctx, template_name="order_shipped")["category"] == "utility"
    ctx.meta.templates[1]["category"] = "MARKETING"      # Meta re-categorised it
    assert _quote(ctx, template_name="order_shipped")["category"] == "utility"   # cached
    ctx.clock.t += wp.CATEGORY_TTL_SECONDS + 1
    old = (datetime.now(timezone.utc) - timedelta(seconds=wp.CATEGORY_TTL_SECONDS + 60)).isoformat()
    ctx.run(ctx.db.wa_template_categories.update_many({}, {"$set": {"updated_at": old}}))
    assert _quote(ctx, template_name="order_shipped") == {
        "category": "marketing", "price_paise": 110, "source": "meta"}


def test_remember_templates_from_the_template_list_page(ctx):
    n = ctx.run(ctx.pricing.remember_templates(WABA, [
        {"name": "Festive_Sale", "language": "en_US", "category": "MARKETING"},
        {"name": "no_category", "language": "en_US"},
        {"name": "", "category": "UTILITY"},
        {"name": "weird", "language": "en_US", "category": "SOMETHING_NEW"},
    ]))
    assert n == 1
    assert _quote(ctx, template_name="festive_sale") == {
        "category": "marketing", "price_paise": 110, "source": "cache"}
    assert ctx.meta.list_calls == 0
    assert ctx.run(ctx.pricing.remember_templates("", [{"name": "x", "category": "UTILITY"}])) == 0


def test_normalize_category():
    assert wp.normalize_category("MARKETING") == "marketing"
    assert wp.normalize_category(" Utility ") == "utility"
    assert wp.normalize_category("service") is None      # a template is never "service"
    assert wp.normalize_category(None) is None


# ───────────────────────── endpoints ─────────────────────────

def test_any_signed_in_user_can_read_the_prices(ctx):
    r = ctx.client.get("/api/settings/wa-pricing", headers={"X-User": "acme"})
    assert r.status_code == 200
    assert r.json() == {"currency": "INR",
                        "rates": {"marketing": 1.1, "utility": 0.4, "authentication": 0.4, "service": 0.4},
                        "defaults": {"marketing": 1.1, "utility": 0.4, "authentication": 0.4, "service": 0.4}}
    assert ctx.client.get("/api/settings/wa-pricing").status_code == 401


def test_only_the_platform_super_admin_can_change_the_prices(ctx):
    body = {"marketing": 1.2, "utility": 0.3, "authentication": 0.3, "service": 0.25}
    assert ctx.client.put("/api/settings/wa-pricing", json=body, headers={"X-User": "acme"}).status_code == 403
    assert ctx.client.put("/api/settings/wa-pricing", json=body, headers={"X-User": "tenant-sa"}).status_code == 403
    assert ctx.client.put("/api/settings/wa-pricing", json=body).status_code == 401
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 110

    r = ctx.client.put("/api/settings/wa-pricing", json=body, headers={"X-User": "sa"})
    assert r.status_code == 200 and r.json()["rates"] == body
    assert ctx.audits == [("wa_pricing_updated", wp.SETTING_KEY, {"value": body})]
    assert _quote(ctx, template_name="diwali_offer", template_language="hi")["price_paise"] == 120


@pytest.mark.parametrize("body", [
    {"marketing": -0.5, "utility": 0.4, "authentication": 0.4, "service": 0.4},
    {"marketing": 1.1, "utility": 0.4, "authentication": 0.4},
    {"marketing": 1000, "utility": 0.4, "authentication": 0.4, "service": 0.4},
    {"marketing": "free", "utility": 0.4, "authentication": 0.4, "service": 0.4},
])
def test_the_endpoint_refuses_bad_prices(ctx, body):
    r = ctx.client.put("/api/settings/wa-pricing", json=body, headers={"X-User": "sa"})
    assert r.status_code == 422
    assert ctx.audits == []
    assert ctx.run(ctx.pricing.rates_paise())["marketing"] == 110
