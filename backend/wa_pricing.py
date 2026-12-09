"""WhatsApp price per message, by Meta's message category.

Meta bills every delivered WhatsApp message by category, and the categories cost very
different amounts (in India a marketing template costs about 7.5 times a utility one).
One flat wallet price therefore sells marketing below cost or overcharges everything
else. This module decides what the wallet is charged for one WhatsApp send:

    marketing | utility | authentication  -> the category of the approved template
    service                               -> anything that is not a template: a reply
                                             inside the 24-hour window (text, media,
                                             contact card)

Prices are rupees per message, kept in `system_settings` under the key `wa_pricing`.
The Super Admin edits them in Settings; a missing value falls back to
DEFAULT_PRICING_INR.

A template's category is not stored locally (templates live in the client's Meta
account), so it is read from Meta and remembered in `wa_template_categories`. When the
category cannot be found, the send is priced at the most expensive template category,
so an unknown template is never sold below cost.

    pricing = WaPricing(db, get_credentials=meta_wa_credentials,
                        list_templates=meta_wa.list_message_templates)
    quote = await pricing.price_for_send(company_id, template_name="diwali_offer",
                                         template_language="hi")
    # {"category": "marketing", "price_paise": 110, "source": "meta"}
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Iterable, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

log = logging.getLogger("wa_pricing")

TEMPLATE_CATEGORIES = ("marketing", "utility", "authentication")
CATEGORIES = TEMPLATE_CATEGORIES + ("service",)
DEFAULT_PRICING_INR: Dict[str, float] = {
    "marketing": 1.10, "utility": 0.40, "authentication": 0.40, "service": 0.40,
}
SETTING_KEY = "wa_pricing"
MAX_PRICE_INR = 100.0

SETTINGS_TTL_SECONDS = 30          # how long one process trusts the prices it read
CATEGORY_TTL_SECONDS = 6 * 3600    # Meta can re-categorise a template; re-check after this
META_REFETCH_SECONDS = 300         # never ask Meta for one account's templates more often
COMPANY_CACHE_SECONDS = 120        # a campaign prices thousands of sends of one template


def normalize_category(value: Any) -> Optional[str]:
    """Meta's `MARKETING` / `UTILITY` / `AUTHENTICATION` -> our lower-case key, else None."""
    c = str(value or "").strip().lower()
    return c if c in TEMPLATE_CATEGORIES else None


def to_paise(inr: float) -> int:
    return int(round(float(inr) * 100))


def _valid_price(value: Any) -> bool:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return False
    return v == v and 0 <= v <= MAX_PRICE_INR  # v == v rejects NaN


class WaPricing:
    def __init__(self, db, *,
                 get_credentials: Callable[..., Awaitable[Optional[Dict[str, Any]]]],
                 list_templates: Callable[..., Awaitable[Dict[str, Any]]],
                 clock: Callable[[], float] = time.monotonic):
        self.db = db
        self._get_credentials = get_credentials
        self._list_templates = list_templates
        self._clock = clock
        self._rates: Optional[Tuple[float, Dict[str, float]]] = None
        self._categories: Dict[Tuple[str, str, str], Tuple[float, str]] = {}
        self._by_company: Dict[Tuple[str, str, str, str], Tuple[float, str]] = {}
        self._asked_meta_at: Dict[str, float] = {}

    async def ensure_indexes(self) -> None:
        await self.db.wa_template_categories.create_index(
            [("waba_id", 1), ("name", 1), ("language", 1)], unique=True)

    # ─────────── prices ───────────

    async def rates_inr(self) -> Dict[str, float]:
        """Rupees per message for every category."""
        cached = self._rates
        if cached and self._clock() - cached[0] < SETTINGS_TTL_SECONDS:
            return dict(cached[1])
        row = await self.db.system_settings.find_one({"key": SETTING_KEY}, {"_id": 0})
        stored = (row or {}).get("value") or {}
        rates = {c: (round(float(stored[c]), 2) if _valid_price(stored.get(c)) else DEFAULT_PRICING_INR[c])
                 for c in CATEGORIES}
        self._rates = (self._clock(), rates)
        return dict(rates)

    async def rates_paise(self) -> Dict[str, int]:
        return {c: to_paise(v) for c, v in (await self.rates_inr()).items()}

    async def set_rates(self, values: Dict[str, Any]) -> Dict[str, float]:
        """Replace all four prices. Rounded to whole paise, because the wallet counts paise."""
        rates: Dict[str, float] = {}
        for c in CATEGORIES:
            if not _valid_price(values.get(c)):
                raise ValueError(f"{c}: price must be a number from 0 to {MAX_PRICE_INR:g}")
            rates[c] = round(float(values[c]), 2)
        await self.db.system_settings.update_one(
            {"key": SETTING_KEY},
            {"$set": {"value": rates, "updated_at": datetime.now(timezone.utc).isoformat()}},
            upsert=True)
        self._rates = (self._clock(), rates)
        return dict(rates)

    # ─────────── template categories ───────────

    async def remember_templates(self, waba_id: str, templates: Iterable[Dict[str, Any]]) -> int:
        """Store the category of every template in a list Meta returned. Returns how many."""
        waba_id = str(waba_id or "").strip()
        if not waba_id:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        stored = 0
        for t in templates or []:
            name = str((t or {}).get("name") or "").strip().lower()
            category = normalize_category((t or {}).get("category"))
            if not name or not category:
                continue
            language = str(t.get("language") or "en_US").strip()
            await self.db.wa_template_categories.update_one(
                {"waba_id": waba_id, "name": name, "language": language},
                {"$set": {"category": category, "updated_at": now_iso}}, upsert=True)
            self._categories[(waba_id, name, language)] = (self._clock(), category)
            stored += 1
        return stored

    async def _stored(self, waba_id: str, name: str, language: str) -> Optional[Dict[str, Any]]:
        doc = await self.db.wa_template_categories.find_one(
            {"waba_id": waba_id, "name": name, "language": language}, {"_id": 0})
        if doc:
            return doc
        # Same template in another language: Meta keeps one category per template name.
        docs = await self.db.wa_template_categories.find(
            {"waba_id": waba_id, "name": name}, {"_id": 0}).to_list(length=50)
        return max(docs, key=lambda d: d.get("updated_at") or "") if docs else None

    @staticmethod
    def _is_fresh(doc: Dict[str, Any]) -> bool:
        try:
            updated = datetime.fromisoformat(str(doc.get("updated_at")))
        except ValueError:
            return False
        if updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) - updated < timedelta(seconds=CATEGORY_TTL_SECONDS)

    async def _unknown(self) -> Tuple[str, str]:
        rates = await self.rates_inr()
        return max(TEMPLATE_CATEGORIES, key=lambda c: rates[c]), "unknown"

    async def template_category(self, company_id: Optional[str], template_name: str,
                                language: Optional[str] = None,
                                phone_number_id: Optional[str] = None) -> Tuple[str, str]:
        """(category, source). source: cache | meta | stale | unknown."""
        name = (template_name or "").strip().lower()
        lang = (language or "en_US").strip()
        quick = (str(company_id or ""), str(phone_number_id or ""), name, lang)
        hit = self._by_company.get(quick)
        if hit and self._clock() - hit[0] < COMPANY_CACHE_SECONDS:
            return hit[1], "cache"
        category, source = await self._lookup(company_id, name, lang, phone_number_id)
        if source != "unknown":
            self._by_company[quick] = (self._clock(), category)
        return category, source

    async def _lookup(self, company_id: Optional[str], name: str, lang: str,
                      phone_number_id: Optional[str]) -> Tuple[str, str]:
        try:
            creds = await self._get_credentials(company_id, phone_number_id)
        except Exception:  # a disabled or mock number: the send itself will report it
            creds = None
        waba_id = str((creds or {}).get("waba_id") or "").strip()
        if not name or not waba_id:
            return await self._unknown()

        key = (waba_id, name, lang)
        hit = self._categories.get(key)
        if hit and self._clock() - hit[0] < CATEGORY_TTL_SECONDS:
            return hit[1], "cache"

        doc = await self._stored(waba_id, name, lang)
        if doc and self._is_fresh(doc):
            self._categories[key] = (self._clock(), doc["category"])
            return doc["category"], "cache"

        asked_at = self._asked_meta_at.get(waba_id)
        if asked_at is None or self._clock() - asked_at >= META_REFETCH_SECONDS:
            self._asked_meta_at[waba_id] = self._clock()
            try:
                result = await self._list_templates(
                    creds.get("access_token") or "", waba_id,
                    graph_version=creds.get("graph_version") or "v22.0", limit=200)
            except Exception as e:
                result = {"ok": False, "error": str(e)}
            if result.get("ok"):
                await self.remember_templates(waba_id, result.get("templates") or [])
                fresh = await self._stored(waba_id, name, lang)
                if fresh:
                    self._categories[key] = (self._clock(), fresh["category"])
                    return fresh["category"], "meta"
            else:
                log.warning("wa_pricing: could not list templates of account %s: %s",
                            waba_id, result.get("error"))

        if doc:  # older than CATEGORY_TTL_SECONDS, but better than a guess
            return doc["category"], "stale"
        log.warning("wa_pricing: category of template %r unknown for account %s; "
                    "charging the highest template price", name, waba_id)
        return await self._unknown()

    # ─────────── the price of one send ───────────

    async def price_for_send(self, company_id: Optional[str], *,
                             template_name: Optional[str] = None,
                             template_language: Optional[str] = None,
                             phone_number_id: Optional[str] = None) -> Dict[str, Any]:
        if (template_name or "").strip():
            category, source = await self.template_category(
                company_id, template_name, template_language, phone_number_id)
        else:
            category, source = "service", "not_a_template"
        rates = await self.rates_inr()
        return {"category": category, "price_paise": to_paise(rates[category]), "source": source}


class WaPricingIn(BaseModel):
    marketing: float = Field(ge=0, le=MAX_PRICE_INR)
    utility: float = Field(ge=0, le=MAX_PRICE_INR)
    authentication: float = Field(ge=0, le=MAX_PRICE_INR)
    service: float = Field(ge=0, le=MAX_PRICE_INR)


def build_wa_pricing_router(*, pricing: WaPricing, current_user, platform_only, audit) -> APIRouter:
    router = APIRouter(prefix="/api")

    async def _payload() -> Dict[str, Any]:
        return {"currency": "INR", "rates": await pricing.rates_inr(),
                "defaults": dict(DEFAULT_PRICING_INR)}

    @router.get("/settings/wa-pricing")
    async def get_wa_pricing(_: dict = Depends(current_user)):
        """What one WhatsApp message costs the wallet, by category. Every signed-in user may
        read it, so a client sees the price before sending."""
        return await _payload()

    @router.put("/settings/wa-pricing")
    async def set_wa_pricing(body: WaPricingIn, user: dict = Depends(platform_only("super_admin"))):
        try:
            rates = await pricing.set_rates(body.model_dump())
        except ValueError as e:
            raise HTTPException(400, str(e))
        await audit("wa_pricing_updated", "setting", SETTING_KEY, user, {"value": rates})
        return await _payload()

    return router
