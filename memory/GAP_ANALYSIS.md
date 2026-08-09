# CPaaS Gap Analysis — tezsandesh.digital vs Twilio / MSG91

Generated: 2026-07-30
Product: tezsandesh.digital (India-first CPaaS, currently branded as "Comms Console")
Target market: Indian SMBs + agencies; future global

---

## A. NORMALIZED CURRENT PRODUCT FEATURES

### 1. Channels & APIs
- **SMS**: outbound send, mock adapter, Airtel IQ live-capable, Twilio/Gupshup vault entries.
- **WhatsApp**: outbound send (free-form + Meta template), per-tenant multi-number config, media (image/video/doc/audio) via GridFS, contact-card sharing, reactions, media forward, template CRUD synced with Meta Graph API, embedded signup flow.
- **RCS**: outbound send (mock via Google RBM entry).
- **Voice**: outbound calls, call logs, TTS-driven AI voice campaigns (mock ElevenLabs), recording URL, Exotel/Airtel IQ vault entries.
- **Email**: transactional send (mock), Resend integration ready in `services/email_service.py`.
- **Slack**: outbound `chat.postMessage`, inbound Events API webhook, mock lifecycle.
- **Inbox**: WhatsApp-focused three-pane inbox with notes, read receipts, message reactions, media preview, assignment.
- **Message logs**: paginated table with channel, status, provider id, timestamp filters, CSV export.

### 2. OTP & Authentication (internal only)
- **User auth**: email/password with JWT access + refresh cookies, TOTP 2FA (QR provisioning), password reset via token, brute-force lockout (5 fails / 15 min), Facebook OAuth callback stub.
- **No customer-facing OTP-as-a-service API.**

### 3. Campaigns & Segmentation
- **Campaigns**: per-channel campaigns (SMS/WA/RCS/Voice), immediate or scheduled, list-targeted or contact-targeted, per-variable mappings, pause/resume/cancel, stats (queued/sent/delivered/failed/replied).
- **WhatsApp template campaigns**: with header/body/button variable slots.
- **Voice AI campaigns**: script-based bulk voice with mock TTS.
- **Segmentation**: static contact **Lists** (CRUD, bulk import CSV, paste members, attach/detach); tags on contacts; **no dynamic/attribute-based segments**.
- **Notice templates**: HTML template → PDF → bulk send.
- **PDF Bill Splitter**: upload multi-page PDF → LLM (Claude) extracts individual bills → send via SMS/WA/Email.
- **Smart Reminders**: recurring reminder scheduler.

### 4. Dashboards, Logs & Analytics
- Dashboard KPIs (sent/delivered/failed/replies/active camps/contacts) with vs-last-week deltas.
- Reports: total spend, delivery rate, failure rate, volume last-7-days bar chart, spend-by-channel donut, usage-by-channel table.
- Message logs, call logs, audit logs, webhook events log.
- CSV exports for contacts, messages, invoices.
- Prometheus /api/metrics scrape endpoint (HTTP counters, message counters, queue depth, Celery worker health).

### 5. AI / Chatbots / Automation
- **PDF Bill Splitter** using Claude via Emergent LLM key.
- **AI Voice Campaigns** (TTS script generation).
- **No visual chatbot builder**, no in-app AI reply suggestions, no auto-tagging or sentiment.

### 6. Integrations & Ecosystem
- Meta WhatsApp Cloud API (live-capable, per-tenant credentials).
- Airtel IQ (SMS/WA/Voice) with signed webhooks (SMS DLR, WA inbound, voice status).
- Razorpay (wallet recharge + subscription webhooks).
- Slack Web API (live-capable, Events API inbound).
- Emergent LLM key (Claude for LLM tasks).
- Resend email service (mock).
- ElevenLabs voice (mock).
- **No CRM sync** (HubSpot/Zoho/Salesforce), **no e-commerce** (Shopify/WooCommerce), **no ads platform** (Meta/Google), **no Zapier/Make**.

### 7. Security, Compliance, Reliability
- Rate limiting per IP (SlowAPI) on auth + webhooks.
- CSP + security headers middleware.
- HttpOnly Secure cookies (SameSite=lax auto), token_version for logout-everywhere.
- Bcrypt password hashing.
- Encrypted-at-rest credentials for WA per-tenant config (`crypto_service`).
- Audit logs on all mutations.
- DND flag + STOP keyword opt-out.
- Meta data-deletion webhook.
- **Missing**: DLT registration flow, 10DLC A2P registration, per-project API keys with HMAC signing, GDPR/DPDP consent management, IP allowlists.

---

## B. STANDARD CPaaS FEATURE CHECKLIST (Twilio / MSG91 benchmark)

### Channels & APIs
- [CORE PARITY] SMS send (transactional + promotional)
- [CORE PARITY] SMS receive (inbound webhook)
- [CORE PARITY] WhatsApp send (free-form + templates)
- [CORE PARITY] WhatsApp receive with media
- [CORE PARITY] Voice outbound + inbound
- [CORE PARITY] Email transactional
- [CORE PARITY] RCS Business Messaging
- [ADVANCED] Slack, Teams, Instagram DM, FB Messenger
- [ADVANCED] Programmable Chat / in-app SDK
- [DIFFERENTIATOR] Unified omnichannel inbox with a single conversation view

### OTP & Auth
- [CORE PARITY] Send-OTP API (channel-agnostic)
- [CORE PARITY] Verify-OTP API with retry + resend + attempts limit
- [ADVANCED] Multi-channel failover (SMS → WA → Voice)
- [ADVANCED] Silent Network Auth (SNA) for mobile apps
- [DIFFERENTIATOR] Passkeys / WebAuthn-as-a-service

### Campaigns & Segmentation
- [CORE PARITY] Bulk campaigns per channel
- [CORE PARITY] Static lists + tags
- [CORE PARITY] Scheduled sends + throttling
- [ADVANCED] Attribute-based dynamic segments
- [ADVANCED] Journey / flow builder (visual, multi-step, cross-channel)
- [ADVANCED] A/B testing on subject/body/send-time
- [DIFFERENTIATOR] AI-suggested audiences + AI-generated content

### Analytics
- [CORE PARITY] Delivery rate, failure rate, spend, per-channel breakdown
- [CORE PARITY] Time-series charts + exports
- [ADVANCED] Cohort/funnel analysis, response-time by agent
- [ADVANCED] Real-time dashboards
- [DIFFERENTIATOR] Anomaly alerts (delivery rate drop, cost spike)

### AI & Automation
- [ADVANCED] No-code chatbot builder (WA/web)
- [ADVANCED] AI reply drafts / summarization for agents
- [ADVANCED] Auto-tagging + sentiment
- [DIFFERENTIATOR] Voice-AI agents (STT + LLM + TTS realtime)

### Developer Experience
- [CORE PARITY] Per-project API keys + HMAC-signed webhooks
- [CORE PARITY] REST API with OpenAPI + Postman collection
- [CORE PARITY] Node, Python, PHP, Java SDKs
- [ADVANCED] Studio-style visual flow builder
- [ADVANCED] Sandbox/test credentials
- [DIFFERENTIATOR] AI-assisted code generation from natural language

### Integrations
- [CORE PARITY] Zapier / Make
- [CORE PARITY] Webhook subscriptions (event bus)
- [ADVANCED] Native CRM/e-commerce/ads connectors
- [ADVANCED] Segment.com destination

### Compliance
- [CORE PARITY-IN] DLT registration (Indian SMS Entity + Header + Template IDs)
- [CORE PARITY-US] 10DLC A2P brand + campaign registration
- [CORE PARITY] DND / opt-out registry
- [CORE PARITY] GDPR + DPDP consent + data deletion
- [ADVANCED] SOC 2 / HIPAA / PCI mode
- [ADVANCED] Data residency (India/EU/US)

### Reliability
- [CORE PARITY] Multi-region failover for messaging
- [CORE PARITY] Automatic retries + DLR reconciliation
- [ADVANCED] Number pooling + intelligent routing
- [ADVANCED] Rate limits per-tenant per-channel

---

## C. GAP MATRIX

Legend: ✓ = present, ~ = partial, X = missing • Tier 1 = Must-Have core parity, Tier 2 = Mission/USP, Tier 3 = Future

| Category | Feature | Status | Tier | Effort | Impact |
|---|---|---|---|---|---|
| Channels | SMS send | ✓ | 1 | — | — |
| Channels | SMS inbound webhook UI | ~ (backend hook exists, no UI) | 1 | Low | Med |
| Channels | WhatsApp send | ✓ | 1 | — | — |
| Channels | WA interactive (buttons/lists) free-form | ~ (templates only) | 1 | Med | High |
| Channels | WA catalogs / product messages | X | 2 | High | High |
| Channels | Voice outbound | ✓ | 1 | — | — |
| Channels | Voice inbound / IVR builder | X | 2 | High | High |
| Channels | Email transactional | ~ (mock) | 1 | Med | High |
| Channels | Email domain verification (SPF/DKIM) | X | 1 | Med | Med |
| Channels | Instagram DM / FB Messenger | X | 3 | High | Med |
| OTP | **Send-OTP API** | X | 1 | Low | **High** |
| OTP | **Verify-OTP API** | X | 1 | Low | **High** |
| OTP | Multi-channel failover | X | 2 | Med | High |
| OTP | Silent Network Auth | X | 3 | High | Low |
| Campaigns | Scheduled bulk campaigns | ✓ | 1 | — | — |
| Campaigns | Static lists + tags | ✓ | 1 | — | — |
| Campaigns | **Dynamic segments (attribute rules)** | X | 1 | Med | High |
| Campaigns | **Journey / flow builder (visual)** | X | 2 | High | **High** |
| Campaigns | A/B testing | X | 2 | Med | Med |
| Campaigns | Throttling per-tenant per-channel | ~ (broadcast throttle only) | 1 | Low | Med |
| Analytics | Dashboard KPIs | ✓ | 1 | — | — |
| Analytics | Real-time updates | ~ (WS wired, not UI-driven yet) | 2 | Low | Med |
| Analytics | Response-time-by-agent | X | 2 | Low | Med |
| Analytics | Anomaly alerts | X | 3 | Med | Med |
| AI | LLM PDF bill splitter | ✓ | — | — | — |
| AI | **AI reply-draft for agents** | X | 2 | Low | **High** |
| AI | Auto-tag + sentiment | X | 2 | Med | Med |
| AI | Chatbot builder (visual) | X | 2 | High | High |
| AI | Voice-AI agent (STT+LLM+TTS realtime) | X | 3 | High | High |
| Dev | **Per-project API keys** | X | 1 | Low | **High** |
| Dev | **HMAC-signed outbound webhooks** | X | 1 | Low | High |
| Dev | Node/Python/PHP SDKs | X | 2 | Med | Med |
| Dev | OpenAPI docs auto-served | ~ (Swagger at /docs) | 1 | Low | Med |
| Dev | Postman collection | X | 1 | Low | Med |
| Dev | Sandbox/test creds | X | 2 | Low | Med |
| Integrations | Zapier | X | 2 | Med | Med |
| Integrations | HubSpot / Salesforce sync | X | 2 | High | Med |
| Integrations | Shopify / WooCommerce | X | 3 | High | Med |
| Integrations | Webhook subscription UI (event bus) | ~ (Webhooks page basic) | 1 | Low | Med |
| Compliance | **DLT registration (India SMS)** | X | 1 | Med | **High** |
| Compliance | 10DLC A2P (US) | X | 3 | High | Low (India-first) |
| Compliance | DND / STOP | ✓ | — | — | — |
| Compliance | GDPR / DPDP consent center | ~ (data-deletion webhook only) | 2 | Med | Med |
| Compliance | Data residency | X | 3 | High | Med |
| Reliability | Retry with backoff | ~ (adapters don't retry by default) | 1 | Low | Med |
| Reliability | Number pooling / rotation | X | 2 | Med | Med |
| Reliability | Rate-limit per-tenant per-channel | X | 1 | Low | Med |
| Numbers | Phone number inventory / rental | X | 3 | High | Med |
| Numbers | Number Lookup API (validate/carrier) | X | 2 | Low | Med |
| Numbers | Sender ID management | X | 1 | Low | High (India) |

---

## D. DESIGN NOTES FOR TOP-PRIORITY MISSING FEATURES

### D1. OTP-as-a-Service (Verify API)
Everything is already in place except the two dedicated endpoints. This is a 1-day build.

**API**
```
POST /api/verify/send          → { channel, to, template_id?, length? } → { verify_id, expires_at }
POST /api/verify/check         → { verify_id, code } → { verified: bool, attempts_left }
GET  /api/verify/{verify_id}   → status
```

**Data model** (`otp_sessions` collection):
```
{ id, company_id, channel, to, code_hash, attempts, max_attempts, expires_at, verified,
  status: pending|verified|expired|max_attempts, created_at }
```

**Failover** (optional): if primary channel fails, fall back to SMS→WA→Voice per policy on the company.

**UI**: A new "Verify" page under the sidebar with recent OTP sessions, success rate, latency chart, and a "Try it" widget.

---

### D2. Per-Project API Keys + HMAC Webhooks
Currently the app is dashboard-only (cookie/JWT). Developers can't call it programmatically. This is the highest-impact dev-experience gap.

**API keys model** (`api_keys` collection):
```
{ id, company_id, name, key_prefix (visible),
  hashed_secret, scopes: ["messages:write","otp:send", ...],
  created_by, created_at, last_used_at, revoked_at?, mock: bool }
```

**Auth flow**: `Authorization: Bearer <key_prefix>_<secret>` → look up prefix → bcrypt-verify secret → attach `company_id` to request state.

**HMAC-signed webhooks**: on each outbound webhook we compute `X-TezSandesh-Signature: t=<ts>, v1=<hex(hmac_sha256(secret, ts.body))>` and let customers verify.

**UI**: `Developers` page with:
- Create/Revoke API keys (secret shown once)
- Webhook endpoints CRUD with event checkboxes (`message.delivered`, `message.received`, `otp.verified`, ...)
- Live event log per webhook (last 100 deliveries, retry button)
- Signing secret + copy-to-clipboard

---

### D3. WhatsApp Interactive Free-form (Buttons + Lists)
Templates already support components. Add free-form interactive send.

**API**
```
POST /api/whatsapp/send-interactive
{ to, type: "button"|"list", body_text, footer_text?,
  buttons?: [{id, title}],                      # for type=button
  list?: { button_text, sections: [{ title, rows: [{id, title, description}] }] }
}
```

**Adapter**: extend `meta_wa.build_adapter` to POST `interactive` payload to Graph API.

**UI**: Inbox message composer gets a "+" menu → "Buttons" or "List" → visual builder.

---

### D4. Dynamic Segments
Rule-engine over the `contacts` collection.

**Model** (`segments`):
```
{ id, name, description, rules: {
    op: "AND"|"OR",
    conditions: [
       { field: "tags", operator: "contains", value: "vip" },
       { field: "custom_fields.city", operator: "in", value: ["Mumbai","Pune"] },
       { field: "last_message_at", operator: "gt", value: "2026-06-01" }
    ]
  }, count_cached, updated_at
}
```

**Runtime**: `POST /api/segments/preview` → server compiles rules to a Mongo filter → returns count + first 20 contacts. Campaigns accept `segment_id` in addition to `list_ids`.

**UI**: Segments page with the rule builder (drop-down `field → operator → value` rows, AND/OR toggle), preview count, save.

---

### D5. Journey / Flow Builder (Visual, Cross-channel)
The highest USP. Multi-step automation: e.g. `Trigger: user tagged 'signup' → wait 5m → send WA welcome → if no reply in 24h → send SMS reminder → tag 'nudged'`.

**Model** (`journeys`):
```
{ id, name, trigger: { type: "tag_added"|"webhook"|"schedule", ... },
  nodes: [
     { id, type: "send", channel, template_id?, body?, delay_sec?, next_node_id, on_reply?: <node_id> },
     { id, type: "wait", duration_sec, next_node_id },
     { id, type: "branch", condition: {...}, on_true, on_false },
     { id, type: "tag", tag, next_node_id }
  ],
  is_active, stats: { entered, completed, exited }, created_at
}
```

**Runtime**: a Celery-backed executor that reads a `journey_executions` collection with the current node + next-run timestamp, and ticks every N seconds.

**UI**: React-flow drag-drop editor at `/journeys/:id` with a palette of blocks; simple templates first (Welcome, Cart Abandonment, Overdue Reminder).

---

### D6. DLT Registration Manager (India-first Differentiator)
For a real Indian SMS-first CPaaS this is mandatory.

**Model** (`dlt_entities`, `dlt_headers`, `dlt_templates`):
```
dlt_entities:  { id, company_id, entity_name, pe_id, principal_entity, status: draft|submitted|approved }
dlt_headers:   { id, entity_id, header, category (P|T|M), status }
dlt_templates: { id, header_id, template_id, template_text, category (Promotional|Transactional|Service),
                 variables, status, dlr_notes? }
```

**UI**: A `Compliance → DLT` page with three tabs (Entity, Headers, Templates). Import wizard for CSV of pre-approved templates. Every SMS send validates the `dlt_template_id` on the payload; unregistered sends are rejected with an actionable error.

---

## E. FINAL RECOMMENDATIONS

### Build FIRST — Tier 1 (parity, high impact, low-med effort)
1. **OTP / Verify API** + Verify dashboard page — table-stake for developer signups, ~1 day.
2. **Per-project API keys + Bearer auth on `/api/*`** — unlocks programmatic access, ~1 day.
3. **HMAC-signed outbound webhooks + Webhook subscription UI** — pair naturally with (2), ~1-2 days.
4. **DLT registration manager** — India-first differentiator, critical for real SMS traffic, ~2-3 days.
5. **WhatsApp interactive free-form (buttons/lists)** — big UX win for support bots, ~1 day.
6. **Dynamic contact segments** — unblocks smarter campaigns, ~1-2 days.
7. **Sender ID management** — small, high-value for SMS branding, ~0.5 day.

### Build NEXT — Tier 2 (differentiators)
8. **Journey/Flow builder** — the biggest USP, 5-7 days for a v1 with 4-5 node types.
9. **AI reply drafts inside the Inbox** — Claude-generated suggested replies with 1-click send, ~1 day.
10. **Number Lookup API** — cheap, developer-loved, ~0.5 day.

### DO NOT BUILD NOW (defer)
- 10DLC A2P (US) — not India-first market.
- Instagram DM / Facebook Messenger — low ROI vs effort until inbox is multi-channel first.
- Number rental inventory (owning phone numbers) — huge carrier ops, needs live carrier deals.
- SIP trunking / BYOC — enterprise-only.
- Data residency multi-region — needs infra investment.
- Passkeys / WebAuthn — outside the CPaaS core.

---

## Next Step for User

Ask which subset of the "Build FIRST" list to implement in the next iteration. Recommended first batch (fits one session):

1. OTP / Verify API + Verify page
2. Per-project API keys + Developers page
3. HMAC-signed webhooks + Webhook subscription UI
4. WhatsApp interactive free-form buttons/lists
5. Sender ID management (SMS)

This bundle brings the product to true **CORE PARITY** with Twilio/MSG91 fundamentals in ~4-6 days of iteration.
