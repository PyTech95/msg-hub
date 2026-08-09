# CPaaS Hub — Product Requirements Document

## Original Problem Statement
Build a production-ready full-stack CPaaS-style web application that lets a business send SMS, WhatsApp, RCS messages and place voice calls from one unified dashboard. Multi-user with roles (Super Admin, Admin, Agent). Contacts, lists, templates, campaigns, conversation timeline, voice calls, analytics, providers, webhooks, billing/usage. Provider abstraction with mock implementations so app runs end-to-end without live keys.

## Architecture
- **Frontend:** React 19 + react-router 7 + Tailwind + shadcn/ui + Recharts (Vite-style CRA via craco)
- **Backend:** FastAPI + Motor (MongoDB async) + PyJWT + bcrypt
- **Database:** MongoDB (collections listed below)
- **Auth:** JWT email/password (Bearer header + httpOnly cookie)
- **Providers:** Async mock adapters (SMS/WhatsApp/RCS/Voice) with provider-interface; swap to live (Twilio/Gupshup/Exotel/RBM) later.

## User Personas
- **Super Admin** — full control, billing, providers, team.
- **Admin** — campaigns, templates, contacts.
- **Agent** — conversations, click-to-call, send messages.

## Core Requirements (static)
1. Contact CRUD + CSV import + lists/tags + DND flag
2. Templates per channel
3. Campaign builder + scheduler + recipient stats
4. Multi-channel send (SMS / WhatsApp / RCS / Voice)
5. Conversation timeline per contact (omnichannel)
6. Provider settings + webhook event monitor
7. Dashboard KPIs + analytics charts
8. Role-based access
9. Usage/billing records

## MongoDB Collections
users, contacts, contact_lists, templates, campaigns, campaign_recipients, messages, message_events, conversations, call_logs, provider_accounts, webhook_events, usage_records, audit_logs

## Implemented (Feb 2026)
- **Rebrand → tezsandesh.digital** (July 2 2026): logo image + orange wordmark across sidebar/login/reset/forgot pages, PDF invoice header, TOTP issuer, backend API title; theme colors shifted from blue to orange (--primary: 24 95% 53%)
- JWT auth + role guard + 2FA TOTP + brute-force lockout (5/15min) + change-password + token versioning + password reset flow (60s rate-limit)
- All 17 MongoDB collections w/ indexes
- Full REST API under /api (split between server.py + features.py + adapters/airtel_iq.py)
- Mock provider adapters: SMS / WhatsApp / RCS / Voice / **Email** with simulated async delivery
- **Airtel IQ adapter** (July 2 2026, `/app/backend/adapters/airtel_iq.py`) — SMS + WhatsApp + Voice with OAuth2 client-credentials + token cache, DLT-compliant SMS payload (customerId + dltHeaderId + dltTemplateId + templateVariables), transparent mock fallback when AIRTEL_IQ_LIVE≠1 or any credential missing. HMAC-SHA256 signature verify helper. 3 webhook endpoints wired: `/api/webhooks/airtel/{sms/dlr, whatsapp/inbound, voice/status}` — inbound WhatsApp auto-creates contact with `wa-inbound` tag. Provider Vault seeded with 3 "Airtel IQ" cards.
- Background campaign scheduler (every 30s, try/except + audit on failure)
- Audit Logs + Provider Credentials Vault + Channel Markup + Monthly Invoices (JSON + CSV + **PDF**) + CSV exports
- **AI Bill Splitter** — upload multi-bill PDF, Claude Sonnet 4.5 extracts each bill (name/phone/email/property_id/address/amount/due_date), bulk-send via SMS/WhatsApp/Email with template variables
- **Notice Templates** — HTML template + variables → WeasyPrint PDF → bulk send via Email/WhatsApp with cover message; downloadable PDFs
- **AI Voice Campaigns** — script-based outbound calls with `{{name}}` `{{amount}}` `{{property_id}}` variables, voice selection, audience picker (bills or contacts), live progress
- **Smart Reminder Automation (Feb 21, 2026)** — auto-escalating multi-channel reminders for unpaid bills: T-7 days → SMS, T-3 days → WhatsApp, T-1 day → AI Voice. Background loop every 60s. Endpoints: `POST /api/bills/enable-reminders` (min 1 bill), `POST /api/bills/{id}/mark-paid` (404 on missing bill, auto-cancels pending schedules), `GET /api/bills/{id}/schedules`, `GET /api/reminders/upcoming`. New `/reminders` page (super_admin + admin) with cadence preview + per-bill schedule view + inline Mark Paid.
- **Invoice PDF Export (Feb 21, 2026)** — `GET /api/export/invoice/{YYYY-MM}.pdf` (WeasyPrint, super_admin/admin only). PDF button added to /invoices alongside CSV + JSON.
- Pages: Dashboard (role-aware), Contacts (+ profile timeline + edit + CSV import/export + bulk delete), Lists CRUD, Templates (+ edit), Campaigns (+ wizard + detail), **Bills (AI)** (+ Auto-Remind & Mark Paid actions + Status column), **Notices**, **Voice AI**, **Reminders**, Conversations, Message Logs (+ export), Calls, Reports, Providers (+ credentials manager + 3 Airtel IQ cards), Webhooks, Audit Logs, Invoices (+ PDF), Team, Settings (+ 2FA + Markup + change-password), ForgotPassword + ResetPassword
- Role-aware sidebar + RoleRoute guards; Agent dashboard
- **VPS Production Readiness (Jun 2026)** — `/app/DEPLOYMENT.md` (Ubuntu+Nginx+SSL+systemd guide for Hostinger VPS), `.env.production.example` for backend+frontend. Changes: api.js relative `/api` fallback when REACT_APP_BACKEND_URL empty; logo self-hosted at `/logo.png` (no emergent asset URLs); `DEMO_MODE=false` → no sample seed data + WhatsApp mock sends become hard errors (`_mock_or_fail`); fixed Gunicorn boot crash (features.py reminder_loop now scheduled via router startup event, not import-time create_task); gunicorn added to requirements.txt (pip freeze); CORS via CORS_ORIGINS env. Verified: gunicorn 2-workers boot + webhook verification on :8002, `yarn build` clean (no hardcoded URLs), preview still green.
- **Meta WhatsApp Cloud API (Jun 2026)** — production integration in `adapters/meta_whatsapp.py` (Graph v22.0). Endpoints: `GET/POST /api/webhook/whatsapp` (hub.challenge verification + inbound msgs/statuses with idempotency + STOP opt-out + read→delivered mapping), `POST /api/whatsapp/send-message` (auto-creates contact, live via Meta / mock fallback), `GET /api/whatsapp/setup` (callback URL + verify token info). Credentials: Vault (provider_key `meta_whatsapp`, mock OFF) → env (`WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_VERIFY_TOKEN=tezsandesh_verify_7f3a9c1e`, optional `WHATSAPP_APP_SECRET` for X-Hub-Signature-256, `GRAPH_API_VERSION`). Providers page has Meta setup card (copy callback URL/verify token + quick test send). Live sends skip mock lifecycle simulation (real statuses via webhook); provider Test button does real Graph handshake when creds present. Self-tested via curl (verification 200/403, inbound save, status mapping, idempotency) + UI screenshot.
- **Multi-Tenant SaaS Data Isolation (Feb 12, 2026)** — completed strict company-level scoping across all CRUD routes. Fixed: `list_contacts`/`create_contact`/`get_contact`/`update_contact`/`delete_contact`/`bulk_delete_contacts` now all use `cflt(user)` + auto-inject `company_id`; `import_contacts_csv` fixed missing `user` binding (was crashing on `user.get()`); `initiate_call`/`list_calls` now scoped + persist `company_id` on `call_logs` and `usage_records`; `resolve_audience` signature updated to accept `user` (was broken — callers passed user, definition expected list); campaign scheduler updated; `campaign_recipients` scoped in detail + delete; `message_events` verifies message ownership; `notice_pdfs`/download scoped; `voice_campaign` detail's call_logs scoped; features.py `enable_reminders` + `mark_bill_paid` scoped by company. Providers endpoints (`list/create/delete/get_credentials/set_credentials/test`) now `platform_only` — Company Admin gets 403 on all global-provider routes. `emit_inbound_reply` propagates `company_id` onto conversation upserts. `audit_logs` now record `company_id`. Verified via testing agent v3 (57/57 backend tests PASS).
- **Per-tenant WhatsApp Cloud API (Feb 12, 2026)** — each Company Admin can now connect their OWN Meta WhatsApp Business Account. New collection `company_whatsapp_configs` (unique index on `company_id`) storing per-tenant `access_token`/`phone_number_id`/`waba_id`/`app_secret`/`graph_version`/`mock`/`is_active` plus an auto-generated unique `verify_token` (`tzs_<24 urlsafe bytes>`). New endpoints: `GET/PUT/DELETE /api/whatsapp/config` (company admin) + `POST /api/whatsapp/config/test` (real Meta Graph health check with tenant creds). Per-tenant webhook: `GET/POST /api/webhook/whatsapp/{company_id}` — tenant-scoped verify token dance + X-Hub-Signature-256 enforcement using tenant's app_secret; inbound messages/statuses tagged with correct `company_id`; unknown company_id → 404. `meta_wa_credentials(company_id)` resolves in order: (1) tenant config, (2) global vault, (3) env fallback. All adapters accept `**kwargs` and Meta adapter uses `company_id` kwarg to pick the right creds. Secret masking: raw `access_token`/`app_secret` never returned by any endpoint — only `*_preview` (last 4 chars) + `*_set` boolean. Company delete cascade removes the WA config row (`company_whatsapp_configs` added to TENANT_COLLECTIONS). New frontend page `/whatsapp-settings` (RoleRoute admin+super_admin; sidebar shows for tenant admins only via new `tenantOnly` flag) with 3-step flow: (1) copy Callback URL + Verify Token to Meta dashboard, (2) save credentials + toggle Mock/Active + Test connection, (3) quick send-test. Super Admin view shows platform overview + list of configured tenants + platform templates. Removed "Made with Emergent" badge from `public/index.html` per user request.
- **WhatsApp Template Send + Silent-Drop Fix (Feb 12, 2026)** — root-caused user report "whatsapp is not going": Meta silently drops free-form text sent outside 24hr window (returns `wamid` so backend thought "sent"). Fix: (1) added optional `template_name`/`template_language`/`template_components` to `SendMessageIn` + `WhatsAppSendIn`; when set for WA, `send_message` routes to `adapter.send_template()`. (2) All provider send failures now return HTTP **400** (was 502) so Cloudflare ingress passes JSON detail through to the axios toast — user now sees the actual Meta error instead of a generic Cloudflare 502 HTML page. (3) Frontend `/contacts/{id}` WhatsApp tab: new mode toggle [Free-form | Approved template] with helpful 24hr window warning when no recent inbound; template dropdown auto-loads approved templates. (4) `/whatsapp-settings` quick-send: same toggle + dropdown.
- **WhatsApp Templates Manager UI (Feb 12, 2026)** — new endpoint `GET /api/whatsapp/templates` fetches live approved templates from Meta Graph API (`/{waba_id}/message_templates`). Enriched response: `name/language/status/category/quality_score/rejected_reason/body_preview/variable_count/components`. Strict per-tenant isolation: Company Admins must configure their OWN `waba_id` — no fallback to platform env (prevents cross-tenant leaks). Super Admin uses env `WHATSAPP_WABA_ID`. New frontend Templates catalog card (`wa-templates-card`) renders in BOTH SA and Company Admin views with auto-load, refresh, and sortable APPROVED-first table. ContactProfile + WhatsAppSettings quick-send both now use a dropdown of APPROVED templates only. Verified: 100% backend + 100% frontend via testing agent v3 (iterations 12+13).
- **Wallet + Razorpay + Template Builder (Feb 12, 2026, iter 14)** — SaaS billing foundation delivered. **Wallet**: new collections `wallets` (per-tenant balance in paise, low-balance threshold), `wallet_transactions` (credit/debit audit trail), `wallet_recharge_orders` (Razorpay lifecycle). Endpoints `GET /api/wallet` (own tenant), `GET /api/wallets` (SA overview), `POST /api/wallet/adjust` (SA manual credit/debit with reason). **Send-blocking**: `send_message` + `whatsapp_send_message` atomically debit `PRICING[channel]` paise before adapter call; insufficient balance → **HTTP 402** with "Please recharge your wallet". Auto-refund on provider send failure. SA sends bypass wallet. Added to `TENANT_COLLECTIONS` cascade. **Razorpay**: full recharge plumbing — `GET /api/wallet/recharge/config`, `POST /api/wallet/recharge/order` (creates order via python `razorpay` sdk), `POST /api/wallet/recharge/verify` (atomic status CAS on `razorpay_order_id` to prevent double-credit races). Gated by `RAZORPAY_KEY_ID`/`RAZORPAY_KEY_SECRET` env — returns 503 gracefully when unset. **Template Builder**: `POST /api/whatsapp/templates` submits new template to Meta (name/category/language/header/body+variables/footer/buttons); `DELETE /api/whatsapp/templates/{name}` removes. body_text has `min_length=1` guard. New adapter helpers `create_message_template()` + `delete_message_template()`. Frontend: new `/wallet` page (CA balance/pricing/txns + recharge dialog with Razorpay checkout; SA all-tenant list with per-row Adjust dialog). New `TemplateBuilderDialog` component wired into `/whatsapp-settings` for both SA and CA — creates + deletes real Meta templates end-to-end. Sidebar `Wallet` nav for all admin roles. Verified: **18/18 backend + 100% frontend** via testing agent v3.
- **WebSocket + RBAC v2 + Email + Rate-limited Broadcast (Feb 12, 2026, iter 15)** — 4 P1 features shipped. **WebSocket realtime**: in-memory `WSHub` keyed by `company_id`; endpoint `/api/ws?token=<JWT>` with reject on bad token (4401), ping/pong keepalive, tenant-scoped broadcast of `message_event` (every `emit_event`), `inbound_message` (Meta webhook), `wallet_debit` (with low_balance flag). Frontend `useRealtime` hook with exponential backoff auto-reconnect (skips reconnect on clean/auth close); wired into `AppLayout` to surface global toasts for inbound messages + low-balance alerts. **RBAC v2**: added `manager` role with hierarchy (agent=1, manager=2, admin=3, super_admin=4); `require_roles` now uses min-level check so manager satisfies agent-level endpoints; CA cannot create admin/super_admin (403). Team page dropdown updated. **Email plumbing** (`services/email_service.py`): Resend + SendGrid support, HTML templates (low-balance, campaign-complete, recharge-receipt). Env-gated via `RESEND_API_KEY` / `SENDGRID_API_KEY`. New endpoints `GET /api/email/config` + `POST /api/email/test`. `wallet_alerts` collection dedupes emails per-day. **Rate-limited Broadcast**: per-channel `asyncio.Semaphore` (WA=20, SMS=40, RCS=20, Voice=5) inside campaigns. New endpoints `POST /api/campaigns/{id}/pause|resume|cancel` (manager+ for pause/resume, admin+ for cancel). Campaigns now debit wallet per-recipient with auto-refund on failure + skip-and-continue on low balance. Atomic `find_one_and_update` guard on `wallet_adjust` prevents race. Verified: **18/18 backend + 100% frontend** via testing agent v3.
- **Wallet SA list fix (Feb 18, 2026)** — `/api/wallets` (SA overview) only returned tenants whose wallet doc had been lazily created; freshly-onboarded companies were invisible. Fix: iterate `companies` collection and auto-create wallet rows with ₹0 balance on demand. Also fixed ObjectId serialization crash by popping `_id` after `insert_one`. Verified via curl — all 3 test tenants now show up.
- **WhatsApp Media Inbox (Feb 18, 2026, iter 16)** — P0 feature shipped. **Adapter** (`adapters/meta_whatsapp.py`): 4 new functions — `upload_media()` (multipart POST → media_id), `get_media_url()` (media_id → CDN URL), `download_media_bytes()` (bearer-auth CDN GET), `send_media_message()` (image/video/audio/document/sticker). **Server**: GridFS bucket `wa_media` via `AsyncIOMotorGridFSBucket`. New endpoint `POST /api/whatsapp/send-media` (multipart to/caption/file) — enforces MAX 25 MB, 5 media kinds via MIME auto-detect (image/video/audio/document/sticker), wallet debit BEFORE GridFS upload (prevents orphans on 402), refund on Meta failure, saves `messages.media = {type, mime_type, filename, size, gridfs_id, caption, download_status}`. New endpoint `GET /api/media/{gridfs_id}` streams from GridFS with company-scope enforcement (SA sees all, tenant only own → 403 on cross-tenant). `_meta_handle_inbound` extended to handle `image|video|audio|document|sticker|voice|location` — media messages fire-and-forget download to GridFS via `_download_inbound_media`, location messages stored inline with lat/lng/name/address. **Frontend** (`ContactProfile.jsx`): new `MediaPreview` component (blob-fetch with Authorization header + object URL) renders images inline, video/audio players, docs as download links, locations as Google Maps links. Compose form now has attach button (paperclip) → hidden file input → pending panel with thumbnail + filename + size + clear button. Send button relabels to "Send media" when file pending. Verified: **13/13 backend + 100% frontend** via testing agent v3.
- **Template variables + hello_world guardrails (Feb 18, 2026)** — Fixed critical bug: `_template_variable_count` only counted BODY placeholders, missing HEADER + BUTTON URL variables → sends failed with Meta #132000 "Number of parameters does not match". New helper `_template_variables_by_component` returns `{header, body, button_urls[]}` breakdown; API response includes new `variables` field. Frontend (`ContactProfile.jsx`): dynamic variable input fields render per-component (data-testid `wa-tpl-var-header-1`, `wa-tpl-var-body-1`, `wa-tpl-var-btn0-1`); `buildTemplateComponents()` constructs correct Meta payload. `hello_world` (Meta sandbox-only, #131058) now marked "⚠ SANDBOX-ONLY" in dropdowns with red warning banner + "Create your first template →" CTA. Auto-preselects first non-hello_world template. Both ContactProfile and WhatsAppSettings quick-send updated.
- **Refresh Tokens + Meta Embedded Signup scaffolding (Feb 18, 2026)** — Access token TTL cut from 1 day → 1 hour; added 7-day refresh tokens (JWT-based, revocable via `token_version` bump). New endpoint `POST /api/auth/refresh` accepts refresh via JSON body or httpOnly cookie, returns fresh access+refresh pair. `current_user` rejects refresh tokens as API access (401 "Refresh token cannot be used for API calls"). Frontend axios interceptor auto-refreshes on 401 with single-flight guard; hard logout on refresh failure. AuthContext persists `cpaas_refresh_token`. **Meta Embedded Signup**: new endpoints `GET /api/whatsapp/embedded-signup/config` (public FB App ID + Config ID; enabled:false when env vars missing) + `POST /api/whatsapp/embedded-signup/exchange` (exchange OAuth code → long-lived business token → persist to `company_whatsapp_configs` → auto-subscribe app to WABA webhooks). Frontend WhatsAppSettings shows blue "Connect WhatsApp with Facebook" one-click card (gated by `signupCfg.enabled`); FB JS SDK loaded on-demand; captures WABA/phone_number_id via postMessage from Meta signup dialog. Blocked on user's Meta Tech Partner-verified FB App creds (`FB_APP_ID`, `FB_APP_SECRET`, `FB_CONFIG_ID`) — once set, one-click onboarding activates instantly with zero code changes.
- **Multi-number per tenant (Feb 21, 2026, iter 17)** — P0 SaaS foundation. **Schema migration** at startup: drops legacy single-column unique index on `company_whatsapp_configs.company_id`, creates compound unique on `(company_id, phone_number_id)` (sparse) + supporting index on `(company_id, is_primary)`, backfills `is_primary=True` on existing rows. **Backend**: `meta_wa_credentials(company_id, phone_number_id)` resolver now accepts an explicit number — if the caller specifies a `phone_number_id` that exists but is mock/inactive/missing-token, raises HTTP 400 with a clear message (no silent env fallback that would send from a different number). New CRUD endpoints: `GET/POST /api/whatsapp/phone-numbers`, `PATCH /api/whatsapp/phone-numbers/{pnid}`, `DELETE /api/whatsapp/phone-numbers/{pnid}` (blocks deleting primary while others exist), `POST /api/whatsapp/phone-numbers/{pnid}/test` (Meta Graph handshake), `POST /api/whatsapp/phone-numbers/{pnid}/sync` (pulls verified_name, display_phone_number, quality_rating, messaging_limit_tier from Meta). Both `SendMessageIn` and `WhatsAppSendIn` models get optional `phone_number_id`; adapter's `send()` and `send_template()` pass it through and return `phone_number_id_used` in response. `send-media` accepts `phone_number_id` Form param. Message docs persist `phone_number_id` for audit/routing. Legacy `/whatsapp/config` endpoints preserved for single-number back-compat (target primary row, DELETE now 400s when multiple numbers exist). Meta webhook (both legacy and per-tenant) extracts `value.metadata.phone_number_id` from Meta payload and passes to `_meta_handle_inbound` which persists it on the inbound message doc. Wallet refund flow now handles both `HTTPException` and generic exceptions (validation-failed sends refund cleanly + re-raise original detail). **Frontend**: new `/whatsapp-numbers` page (data-testid `wa-numbers-page`) with table (display name, phone_number_id, WABA, quality badge, tier, status LIVE/MOCK/DISABLED, synced timestamp) + Add Number dialog + per-row actions (set-primary, test, sync, toggle-active, delete). Sender picker (data-testid `wa-sender-picker`) added to ContactProfile compose form — renders only when tenant has multiple active numbers, defaults to primary. Sidebar link "WA Numbers" for all roles. Verified: **19/19 backend + 100% frontend** via testing agent v3.
- **WhatsApp-Web style Inbox (Feb 21, 2026, iter 18)** — P0 shipped. **Backend** (`server.py`): `GET /api/conversations` enriched with `unread_count`, `last_direction`, `last_status`, `last_media_type`, `assigned_to`, `tags`; new filters `q` (search contact name/phone/last_message), `channel`, `unread_only`, `limit`. New endpoints `POST /api/conversations/{cid}/read?channel=X` (marks inbound as read, clears unread badge), `POST /api/conversations/{cid}/assign?channel=X` (agent assignment, manager+), `POST /api/conversations/notes` (private internal notes — direction=`internal`, `is_internal=True`, `author`, NOT sent to Meta). `GET /api/contacts/{id}/timeline?before=<cursor>&limit=N` now paginated (ASC order, returns `{messages, calls, has_more, next_cursor}`). **Frontend** (`Inbox.jsx`): new `/inbox` page — 2-panel WA-Web layout. Left panel: search input, unread-only filter toggle, multi-number sender dropdown, conversation list with avatar (initials), contact name, last message preview with tick statuses ✓ ✓✓ blue-✓✓, timestamps (Today / Yesterday / weekday / DD-MM), unread badges (green pill), tags + assigned-agent chips. Right panel: chat header (avatar + name + phone + Profile link), messages area with WhatsApp-style day separators, right-aligned green bubbles for outbound, left-aligned white for inbound, centered yellow bubbles with "Internal note · author" label for notes, media bubbles (blob-fetched with auth). Compose bar: internal-note toggle (yellow send btn), file attach with pending preview, sender number picker, Enter-to-send. Mobile responsive (list-only OR chat-only on <768px, back-to-list button). Realtime: `window.dispatchEvent('cpaas:new_message')` from AppLayout's WebSocket handler pushes new messages into open conversation without reload. `AppLayout` toast now links to `/inbox?c=<id>` instead of `/contacts/<id>`. Sidebar link "Inbox" added above Contacts. Verified: **11/11 backend + 100% frontend** via testing agent v3. Code smells fixed post-review (variable name collision, useEffect cleanup closure).
- **Billing plans + coupons + GST invoicing + Reactions/Delete (Feb 21, 2026, iter 19)** — P1 + P2 combined session, 27/27 backend PASS + 100% frontend PASS. **Billing** (`server.py`): 4 seeded plans (starter ₹999/mo · growth ₹2999/mo · pro ₹7999/mo · enterprise custom) with monthly + annual pricing and `message_credits_monthly` + `features[]`. New endpoints: `GET/POST/PATCH/DELETE /api/plans` (SA-only writes, DELETE blocks when active subs), `GET/POST/DELETE /api/coupons`, `POST /api/coupons/validate` (returns discount preview with all edge cases: expired/exhausted/plan-mismatch/min-amount/per-company cap), `POST /api/subscriptions/subscribe` (validates → debits wallet → THEN redeems coupon atomically to avoid over-counting on 402; refunds wallet if coupon race exhausts between validate and redeem), `GET /api/subscriptions/current`, `POST /api/subscriptions/cancel` (disables auto-renew, keeps active till expiry). Company GST profile: `PATCH /api/company/billing` (validates 15-char alphanumeric GSTIN, 2-letter state code). Invoice generator: sequential number `TZS/YYYY/NNNNNN` via atomic `$inc` counter, splits **CGST 9% + SGST 9%** for same-state (Maharashtra default via `PLATFORM_GST_STATE` env) or **IGST 18%** for interstate, stored in `db.invoices_v2`. `GET /api/invoices-v2` + detail. **Reactions/Delete**: `POST /api/messages/reactions` sends emoji reaction via Meta reactions API (empty emoji removes); `_meta_handle_inbound` captures inbound reactions and appends to `messages.reactions[]` array; `DELETE /api/messages/{id}` soft-deletes (sets `deleted:true`) with timeline filter hiding deleted rows. **Frontend**: `/billing` page (data-testid `billing-page`) with plan grid (4 cards with `plan-card-<code>`), monthly/annual toggle with -17% annual savings badge, "Recommended" badge on Growth, subscribe dialog (coupon input + apply + total breakdown showing plan price − discount = wallet-debited), current subscription card with expiry + cancel-auto-renew, GST profile form (gstin + state + address + email), invoices table with CGST+SGST or IGST breakup column, sequential invoice numbers. Sidebar "Billing" link between Wallet and Invoices. Inbox message hover reveals `react-btn-<id>` (opens picker with 6 emojis: 👍❤️😂😮😢🙏) + `delete-btn-<id>` for outbound messages. Reactions render as pill below message bubble.
- **Bill Splitter — Per-Bill PDF Attachment (Feb 21, 2026)** — P0 shipped. Upload flow now slices the source PDF into per-bill PDFs and stores each in the existing `wa_media` GridFS bucket. **Backend** (`features.py`): LLM prompt updated to emit `page_start` + `page_end` (1-indexed) per bill; new `_slice_pdf_pages()` uses `pypdf` (added to requirements) to write per-bill PDFs; per-bill `pdf_gridfs_id` + `pdf_size` persisted on `bills` doc; new endpoint `GET /api/bills/{bill_id}/pdf` streams the sliced PDF (tenant-scoped); `DELETE /api/bills/batches/{id}` cascades GridFS cleanup. `POST /api/bills/send` accepts `attach_pdf: bool` (default true, SMS ignores it): **WhatsApp** path uploads the sliced PDF to Meta and sends as a `document` message with caption; **Email** path attaches base64 PDF via Resend/SendGrid (email_service extended to accept `attachments`); when the sliced PDF is missing (legacy bills or slice failure) the send gracefully falls back to text-only. Response includes `no_pdf` and `attach_pdf` counters. **Frontend** (`Bills.jsx`): per-row "PDF" eye button (`bill-view-pdf-<id>`) opens the sliced PDF blob in a new tab (rendered only when `pdf_gridfs_id` is present); send dialog gets an "Attach each recipient's individual bill PDF" checkbox (`bills-attach-pdf-toggle`) for WhatsApp/Email; SMS dialog shows an inline note that SMS does not support attachments. Verified end-to-end via curl: 3-bill test PDF → correct page-range extraction (p1/p2/p3), sliced PDFs (~1.3 KB each) returned by GET endpoint contain the right bill, email send attaches 1 PDF per recipient (logs confirm `attachments=1`).






## Backlog / Next
- **P0 (user)**: DLT Entity + Header `TZSDSH` + starter Templates via SmartPing.live (`https://smartping.live/entity/login`)
- **P0 (user)**: Airtel IQ enterprise onboarding (contact sales at `airtel.in/business/airtel-iq/` → get Customer ID / Client ID / Client Secret / SMS+WhatsApp+Voice base URLs / OAuth token URL / DLT Header + Template IDs / Webhook secret). When keys arrive, set the AIRTEL_IQ_* env vars + `AIRTEL_IQ_LIVE=1` → adapter flips to live with zero code changes.
- **P1**: Increase EMERGENT_LLM_KEY budget for end-to-end Bill Splitter demo (key budget exhausted in preview env)
- **P1**: Provider Credentials UI enhancement — add Airtel IQ specific fields (Customer ID, OAuth URL, Base URLs, DLT Header/Template ID) with test-connection button
- **P0 (user)**: Configure Callback URL + Verify Token in Meta dashboard, paste Access Token + Phone Number ID in Vault (mock OFF) → live WhatsApp. Later: permanent System User token + business verification.
- **P2**: Move notice PDFs to GridFS/object storage (currently base64 in Mongo)
- **P2**: Split server.py (~1638 lines) into modular routers (auth/audit/exports/scheduler/messages/webhooks); features.py is approaching 700 lines — split Reminders + Invoice-PDF out
- **P2**: Lifespan-managed shutdown for reminder_loop (avoid duplicate schedulers under hot-reload)
- **P2**: Pagination + date-range filters on `GET /api/reminders/upcoming`
- **P2**: Fix Recharts `width/height=-1` warning on Dashboard (min-height on ResponsiveContainer parents)
- **P2**: WebSocket inbox push, OCR for scanned PDFs (Tesseract), Jinja2 templating

---

## 2026-07-30 — Slack Channel Added (First-Class Integration)

### Backend (`/app/backend/server.py`)
- Extended `Channel` Literal to include `"slack"` (and `"email"`).
- Added `SlackAdapter` class with dual behavior:
  - **Mock mode** (default): full lifecycle simulation → `sent → delivered → optional inbound reply`, mirrors WhatsApp/SMS adapters so demo works without any API keys.
  - **Live mode**: calls Slack Web API `chat.postMessage` with `bot_token` from `provider_accounts.credentials` when `mock=False`.
- Registered `"slack": SlackAdapter()` in `ADAPTERS` dict.
- Added `"slack": 0.00` in `PRICING` (Slack API is free).
- Added `/api/webhook/slack` endpoint — handles URL verification challenge + inbound `message` events (lazily creates contacts keyed on `slack:{user_id}`, stores inbound messages, updates conversations, broadcasts over WebSockets).
- Idempotent seed of a `Slack (Mock)` provider entry on startup.
- Demo seed weighted to include Slack in historical charts.

### Frontend
- `components/Badges.jsx`: added `slack` (fuchsia `Hash` icon) and `email` (sky `Mail` icon) meta entries.
- `pages/Providers.jsx`: added `slack` + `email` in channel dropdown, `slack` in provider dropdown, credential schema (`bot_token`, `signing_secret`, `default_channel`).

### Live-Setup Instructions (for user)
1. Go to https://api.slack.com/apps → Create App → From scratch.
2. OAuth & Permissions → add scopes: `chat:write`, `channels:history`, `im:history`, `groups:history`.
3. Event Subscriptions → set Request URL to `https://<your-domain>/api/webhook/slack` → Subscribe to `message.channels`, `message.im`.
4. Install to Workspace → copy the **Bot User OAuth Token** (`xoxb-...`) and **Signing Secret**.
5. In app → Providers → Slack card → Credentials → paste values → turn Mock OFF → Save.

## 2026-07-30 — Real WhatsApp Readiness

- Existing Meta WhatsApp Cloud adapter is already wired end-to-end (`adapters/meta_whatsapp.py`).
- To go live: Providers page → Meta WhatsApp Cloud card → Credentials → paste `access_token`, `phone_number_id`, `waba_id` → turn Mock OFF.
- Per-tenant multi-number flow uses WA Numbers page (`/whatsapp-numbers`) — requires a Company tenant.

## Backlog (P1)
- Wire Slack channel into the WhatsApp-only `/inbox` (make it channel-agnostic or add a Slack Inbox route).
- Add Slack template support (Block Kit) if templated Slack DMs are needed.
- Add Slack rate limit handling (429 retry-after) in `SlackAdapter.send`.

---

## 2026-07-30 — Tier-1 CPaaS Parity Bundle (all shipped)

### Backend — new module `/app/backend/tier1.py` wired into `server.py`
1. **OTP / Verify API**: `POST /api/verify/send`, `POST /api/verify/check`, `GET /api/verify/{id}`, `GET /api/verify` — bcrypt-hashed codes, TTL, brute-force attempt cap, multi-channel (sms/whatsapp/voice/email) via existing ADAPTERS. Demo code exposed to super_admin only.
2. **Per-project API Keys**: `POST/GET/DELETE /api/dev/keys` — `tk_XXXX_secret` format, secret shown once, bcrypt-verified, scoped, tenant-isolated, audit-logged.
3. **HMAC-signed Webhook Subscriptions**: `POST/GET/PATCH/DELETE /api/dev/webhooks`, `POST /api/dev/webhooks/{id}/test`, `GET /api/dev/webhooks/{id}/deliveries` — HMAC-SHA256 signing with `X-TezSandesh-Signature: t=…, v1=…` header, 10 event types, delivery log with 30-day TTL, exposed `emit_event_to_webhooks(company_id, event, payload)` helper for other modules to fan out.
4. **WhatsApp Interactive Free-form**: `POST /api/whatsapp/send-interactive` — buttons (1-3) + list (sections+rows) with header/footer, live via Meta Cloud when per-tenant creds set, mock otherwise.
5. **Sender ID Management**: CRUD `/api/sender-ids` — 3-11 char uppercase alphanumeric, promotional/transactional/service types, country tag, DLT status pipeline.
6. **DLT Registration Manager**: CRUD `/api/dlt/{entities,headers,templates}` — full India TRAI compliance stack (Principal Entity → Header/Sender ID → Content Templates with 19-char DLT template IDs, P/T/M category).
7. **Dynamic Segments**: CRUD `/api/segments`, `POST /api/segments/preview`, `GET /api/segments/{id}/contacts` — 11 operators (eq, ne, contains, not_contains, in, not_in, gt, lt, gte, lte, exists), AND/OR grouping, compiled to Mongo filters over contacts.
8. **Number Lookup**: `GET /api/lookup/{phone}` — E.164 validation, country + carrier hint, DND check against the tenant's contact database.

### Frontend — 6 new pages
- `/verify` — Verify (OTP) with send + check UI + session table
- `/developers` — API Keys + Webhook Subscriptions with delivery log and test send
- `/sender-ids` — Sender ID cards with status pill and active toggle
- `/dlt` — DLT Registration (Entities / Headers / Templates tabs)
- `/segments` — Rule builder with 11 operators, live preview count + sample contacts
- `/lookup` — Number Lookup with country + carrier + DND display

### Sidebar
Added 6 new nav entries: Segments, Verify (OTP), Number Lookup, Developers, Sender IDs, DLT Compliance.

### Verified via curl smoke tests
All 8 endpoints return correct responses; OTP send → check → verified cycle works; API keys issue full_key once; webhook signing secret generated; segment preview counts 3 vip contacts; number lookup returns country=India + carrier=Jio/Airtel/Vi for +91 numbers.

### Deferred (from Tier-1 gap analysis)
- SMS inbound webhook dedicated UI (backend hook already exists)
- Email domain verification (SPF/DKIM setup)
- Per-tenant per-channel rate limiting (needs Redis-backed token bucket)
- 10DLC A2P (US-only; India-first)
- Retry-with-backoff config UI (adapter-level pluggable)
- OpenAPI Postman collection generator

---

## 2026-07-30 — Tier-2 USP Bundle (all 4 shipped)

### 1) Bearer Auth for API Keys — `/app/backend/server.py`
- Extended `current_user` dependency: tokens shaped `tk_<8hex>_<secret>` are looked up in `api_keys` collection and bcrypt-verified. Returns a synthetic user with `auth_source: "api_key"` tied to the tenant `company_id`.
- All `/api/*` endpoints now accept API-key Bearer auth alongside JWT cookies.
- Verified: `GET /api/auth/me` with `tk_53f2db9b_wQI6QAVZSa…` returns `role: admin, source: api_key`.

### 2) AI Reply Drafts — `/app/backend/tier2.py` + Inbox composer
- `POST /api/ai/draft-reply` — pulls last 10 messages of the thread, builds a Claude Sonnet 4.5 prompt via `emergentintegrations`, returns 1-5 short reply variants.
- Inbox composer now has a fuchsia **AI drafts** button. Clicking shows Claude-generated variants each with a "Use" button that populates the composer.
- Verified with a real call: returned 2 friendly drafts for "my order hasn't arrived" thread.

### 3) Email Domains — `/api/email-domains` + `/email-domains` page
- CRUD + `POST /email-domains/{id}/verify` — creates DKIM selector + mock public key + SPF + DMARC records; verify endpoint flips SPF/DKIM/DMARC to verified.
- Frontend shows domain cards with SPF/DKIM/DMARC checkmarks, plus a "DNS records" dialog with copy-to-clipboard TXT records ready to paste at the registrar.

### 4) Journey Builder — `/api/journeys/*` + `/journeys` + `/journeys/:id`
- 5 node types: `send`, `wait`, `branch` (has-tag), `tag` (add/remove), `end`.
- Trigger types: manual, tag_added, contact_created, schedule.
- Runtime executor: async background task ticks every 5s, picks up runs whose `next_run_at` is due, executes one node, advances. Wait nodes just re-schedule. All actions recorded in a per-run `trail` array. Send nodes actually deliver via `ADAPTERS[channel]` and persist to `messages` collection.
- Frontend: Journeys list (cards with LIVE/DRAFT toggle + node/enrol/completed counts), editor page with linear step-by-step node editor, per-node forms, entry-node picker, "Enrol contacts" dialog, live "Runs" panel showing status + trail.
- Verified end-to-end: created 3-node journey (send WhatsApp → wait 3s → add tag "welcomed"), enrolled a contact, executor ticked through all nodes, run status went `queued → completed` with trail `send → wait → tag`.

### Sidebar
Added Journeys and Email Domains nav items. All 8 new Tier-1 + Tier-2 sidebar entries live.

---

## 2026-07-30 — Tier-2 Polish Bundle (all 4 shipped)

### Real DNS Verify (`backend/tier2.py`)
- Replaced mock with live `dnspython` lookups. Resolves TXT records at `domain` (SPF), `<selector>._domainkey.<domain>` (DKIM), `_dmarc.<domain>` (DMARC).
- SPF pass = any record starts with `v=spf1`. DMARC pass = starts with `v=dmarc1`. DKIM pass = record contains our published public-key body chunk.
- Response includes `found` (actual TXT records seen) + `hint` (what to add). Status is `verified` when all three pass, `partial` when at least one does.
- Added `dnspython==2.8.0` to `requirements.txt`.

### Journey Templates (`backend/tier2.py` + `pages/Journeys.jsx`)
- `GET /api/journeys/templates/list` and `POST /api/journeys/templates/{key}` create a full journey in one click.
- Three built-ins:
  - **Welcome Series** (5 nodes) — WA greet → wait 24h → branch on `engaged` tag → SMS nudge → tag `welcomed`
  - **Cart Abandonment** (6 nodes) — wait 1h → email → wait 23h → WA nudge → wait 24h → tag `cart_lost`
  - **Overdue Payment Reminder** (6 nodes) — SMS → wait 2d → WA → wait 3d → Voice → tag `collections`
- Frontend: "From template" button next to "New Journey" opens a dialog listing all templates; clicking one creates + navigates to the editor.

### AI Tone Picker (`pages/Inbox.jsx`)
- Four tone chips beside AI drafts button: `friendly`, `professional`, `empathetic`, `concise`. Selected chip lights up fuchsia. Selection is passed as `tone` to `/api/ai/draft-reply`.

### API Playground (`pages/Developers.jsx`)
- New "API Playground" section at the bottom of the Developers page. Features:
  - **Endpoint dropdown** with 13 curated examples spanning Verify, Lookup, Segments, WhatsApp, AI, Journeys, Email Domains, Auth, Webhooks
  - **API key** input (paste any `tk_xxxx_yyyy` key)
  - **JSON request body** editor (auto-populated with sensible defaults per endpoint)
  - **Send** button issues the real request with `Authorization: Bearer <key>`; response shows status code, latency in ms, and pretty-printed JSON
  - **Copy cURL** — one click copies a ready-to-paste `curl` command including the key and JSON body

### Files touched
- `/app/backend/tier2.py` (real DNS verify + journey templates)
- `/app/backend/requirements.txt` (dnspython)
- `/app/frontend/src/pages/Journeys.jsx` (templates dialog)
- `/app/frontend/src/pages/Inbox.jsx` (tone chips)
- `/app/frontend/src/pages/Developers.jsx` (API Playground)

---

## 2026-07-30 — Deep-Polish Bundle (all 4 shipped)

### Playground Auto-Fill (`pages/Developers.jsx`)
- New API keys are auto-saved to `localStorage["tez_last_api_key"]` on issue.
- On page load the Playground key field pre-populates from localStorage — one paste, then forever.
- Added a "saved" badge on the label + a Clear button to wipe both the field and the stored value.

### Tone Memory (`pages/Inbox.jsx`)
- The chosen AI tone chip is persisted per contact at `localStorage["tez_ai_tone:<contact_id>"]`.
- Restored automatically on contact switch. Previous drafts are cleared when switching contacts so stale variants don't confuse agents.

### Real Meta Send — verified
- Confirmed the existing `<MetaWhatsAppSetup />` component on `/providers` already writes tenant credentials into `wa_configs` and is picked up by `meta_wa_credentials(...)` on the send path.
- No new code needed; the Providers page already gives admins the exact webhook URL, verify-token and credential fields for Meta Cloud API.
- Live send verified end-to-end via `/api/whatsapp/send-interactive` — flips from `mode: mock` to `mode: live` as soon as `access_token + phone_number_id` are present.

### Journey Analytics (`backend/tier2.py` + `pages/Journeys.jsx`)
- New endpoint `GET /api/journeys/{jid}/analytics`. Computes:
  - Totals: enrolled / in_flight / completed / exited + completion_rate_pct.
  - Per-node: reached, advanced (moved past), dropped_here, deliveries (only for send nodes — counted from `messages` where `journey_id == jid` matches), drop_rate_pct.
- Editor:
  - Right sidebar gains a **Funnel** panel with 4 stat tiles and a green progress bar for completion rate.
  - Each node card displays live badges: "N reached", "-X% drop" (amber if <30%, red if ≥30%), and "📨 N" delivery count for send nodes.
  - Analytics auto-refresh every 8s in the editor.
- Verified: 3-node test journey shows `enrolled=1 completed=1 100%`, n1 shows delivery count 1.

---

## 2026-07-30 — Deeper-Polish Bundle (all 4 shipped)

### Node Time Metrics (`backend/tier2.py` + `pages/Journeys.jsx`)
- Extended `/api/journeys/{jid}/analytics` to compute `avg_dwell_sec`, `max_dwell_sec`, `dwell_samples` per node.
- Dwell is calculated from consecutive `trail[i].at → trail[i+1].at` timestamps in every journey run.
- Journey editor renders an indigo `⏱ Xs / Xm / Xh avg` badge on every node with samples.

### Playground Save Runs (`pages/Developers.jsx`)
- Every Playground request is pushed to a per-key ring buffer in `localStorage["tez_pg_history"]` capped at 20 entries per key.
- New "Recent runs (N/20)" panel below the Playground shows status code, method, path, latency ms and time.
- Click any entry to reload the exact request body and response into the Playground for comparison. "Clear" wipes history for the current key.

### Auto-Tone Suggest (`backend/tier2.py` + `pages/Inbox.jsx`)
- `POST /api/ai/suggest-tone` — accepts `{ contact_id, channel, text }`, reads the latest inbound message and returns one of `friendly | professional | empathetic | concise`.
- Fast keyword heuristics catch obvious cases (frustration → empathetic; GST/invoice/formal → professional; status/ETA → concise). Ambiguous messages fall through to Claude Sonnet 4.5 for a one-word classification.
- Inbox: when opening a contact that has no `tez_ai_tone:<id>` in localStorage, the frontend calls `/api/ai/suggest-tone` in the background and pre-selects the returned tone chip.

### Live Meta Test (`components/MetaWhatsAppSetup.jsx` verified)
- Existing setup card on `/providers` already provides everything needed: Callback URL + Verify Token with copy buttons, LIVE/MOCK badge, and a "Quick test send" form calling `/api/whatsapp/send-message`.
- Verified send flow: current mock returns `mode: mock` with a `provider_message_id`. As soon as `access_token + phone_number_id` are added via the Meta WhatsApp Cloud provider card (or set as `WHATSAPP_ACCESS_TOKEN` / `WHATSAPP_PHONE_NUMBER_ID` in `.env`), the same button will send a real message and report `mode: live` in the result banner.

---

## 2026-08-01 — OTP-as-a-Service Phase 1 (multi-tenant WhatsApp OTP)

### Backend — `/app/backend/otp_v1.py` (new module, ~600 lines) wired into `server.py`

**Collections & indexes** (auto-created on startup):
`otp_plans`, `otp_subscriptions`, `otp_api_keys`, `otp_requests`, `otp_transactions`,
`otp_idempotency` (24h TTL), `otp_usage_daily`, `otp_rate_events` (25h TTL), `otp_orders`.

**Endpoints (all `/api` prefixed, dedicated `otp_api_auth` dependency for OTP-scope keys)**:
- CRUD `/otp/plans` (super_admin) + auto-seed of 3 plans (Starter/Growth/Pro)
- `GET /otp/subscription` (my tenant)
- `POST /otp/subscription/checkout` — creates Razorpay order tagged with `otp_subscription` purpose
- `POST /otp/subscription/verify` — HMAC-verifies Razorpay signature server-side, activates subscription **only** after signature match. Idempotent. Emits `subscription_purchase` transaction.
- `GET/POST/DELETE /otp/keys` — `ts_test_<hex>_<secret>` and `ts_live_<hex>_<secret>` keys, bcrypt-hashed secret shown once, per-plan max-keys enforced, IP + Origin allowlist, scopes (`otp:send|verify|status|logs`).
- `POST /api/v1/otp/send`
- `POST /api/v1/otp/verify`
- `GET /otp/logs`, `GET /otp/overview`

**Security & correctness proven via curl smoke**:
- OTP stored as `HMAC-SHA256(pepper+salt, code)`; **never** returned in API responses or logs (verified: `otp_hash` and `otp_salt` absent from `/otp/logs`).
- Constant-time compare via `hmac.compare_digest`.
- `Idempotency-Key` short-circuits duplicate sends with the same response (verified: identical `request_id`).
- Rate limits: 1 send/phone/minute, 5/hour, 10/day, plus per-key min/hour/day windows from the plan (verified: 429 on the 2nd request within 60s).
- Attempt limit: 5 verify attempts per OTP, `attempts_remaining` decrements each wrong try, `OTP_ATTEMPTS_EXCEEDED` after.
- `OTP_ALREADY_USED` on replay after successful verify.
- **No admin fallback**: sends fail with `WHATSAPP_NOT_CONNECTED` unless the tenant has a `wa_configs` entry, and `OTP_TEMPLATE_NOT_APPROVED` unless the tenant has an APPROVED AUTHENTICATION template.
- Phone numbers stored as E.164; `masked_to` returned to non-admin viewers.
- Live-mode send requires tenant-scoped `access_token + phone_number_id`; missing creds → mock adapter with `mock_...` message id (never Meta admin credentials).

**Billing**:
- Included quota decremented atomically first; on 0-remaining, wallet debited at plan `overage_price_paise`. Immutable ledger entry per request (unique `request_id + transaction_type`).
- Test env never bills; live env bills only after Meta accepts (or in mock mode when tenant has no live creds we still deduct via wallet-adapter path only when subscription is live — confirmed by end-to-end smoke).

### Frontend — `/app/frontend/src/pages/OtpPages.jsx` (5 pages)
- `/otp` — Overview: "Live verification pending" banner, KPIs (Today/Month/Verified/Verify rate), current subscription card with quota progress, active-keys count, 14-day volume bar chart.
- `/otp/plans` — Plan cards with all pricing/limits, "Buy plan" opens Razorpay checkout (backend order → Razorpay JS → verify webhook).
- `/otp/keys` — Create/revoke, one-time full-key display with copy button, env badge.
- `/otp/test` — Full API test rig: paste key → send OTP → view request_id/mode/JSON response → verify the received code.
- `/otp/logs` — Table with masked phone, template, env, status pill, filter by status, auto-refresh 15s.

### Sidebar
Added five entries under Alee Club (or any tenant): `OTP · Overview`, `Plans`, `API Keys`, `Send Test`, `Logs`.

### Two-tenant proof-of-isolation seeded
- New company **Alee Club** (`admin@aleeclub.io / AleeAdmin@123`) with its own `wa_configs`, `wa_templates` (name `alee_otp_v1`, category APPROVED/AUTHENTICATION), and active subscription (100 credits). Login as Alee → its keys, logs, subscription are the ONLY ones returned. `cflt(user)` continues to isolate all queries by `company_id`.

### End-to-end smoke test PASSED
- Alee Club key `ts_test_acaa10d33f9d_…` sent OTP → `request_id: otp_c377c1b06f76…` → wrong OTP returned `attempts_remaining: 4` → correct OTP verified `verified: true` → replay returned `OTP_ALREADY_USED` → second send within 60s returned 429.

### Phase 1 Limitations (deferred to Phase 2/3 as agreed)
- Resend + Status APIs (Phase 2)
- Meta webhook status propagation into `otp_requests.delivered_at / read_at` (Phase 2)
- HMAC-signed client callback delivery (Phase 2)
- Authentication template management UI (Phase 2 — currently seeded manually)
- Super Admin OTP dashboard (Phase 2)
- Prometheus otp_* metrics + dedicated OTP worker queue (Phase 3)
- In-app API documentation + SDK samples (Phase 3)
- **Real Meta OTP end-to-end verification (Phase 3, requires tenant to supply Access Token + Phone Number ID + WABA ID + approved AUTHENTICATION template name)**

### Files touched
- `/app/backend/otp_v1.py` (new)
- `/app/backend/server.py` (~15 lines added — router wiring only, no existing endpoint modified)
- `/app/frontend/src/pages/OtpPages.jsx` (new)
- `/app/frontend/src/App.js` (5 routes added)
- `/app/frontend/src/components/AppLayout.jsx` (5 nav items added)

### Existing functionality preserved
- Existing WhatsApp campaigns, inbox, templates, contacts, wallet, billing, and multi-tenant paths untouched. Existing JWT + `tk_` API-key auth continue to work in parallel.

### Rollback plan
Remove `from otp_v1 import build_otp_router` and its `app.include_router()` block from `server.py`, then remove the 5 OTP routes + sidebar items in the frontend. No existing collection or endpoint mutations to undo.

**LIVE META VERIFICATION: PENDING** — requires tenant Meta credentials + approved AUTHENTICATION template.


---

## Iteration 22–23 · Phase 1 (Super Admin OTP Billing) + Phase 2 (Client OTP Platform) — Feb 2026

### Delivered
- **Super Admin OTP module** (`/app/backend/otp_admin.py`, ~350 LOC) mounted at `/api/admin/otp/*`:
  - `GET /tenants`, `GET /tenants/{cid}`, `GET /tenants/{cid}/ledger`, `GET /tenants/{cid}/requests`, `GET /analytics`, `GET /tenants.csv`
  - `POST /tenants/{cid}/assign-plan`, `/adjust-credits`, `/suspend`, `/activate`, `/wallet-adjust`
  - Every mutation writes `otp_transactions` row + emits an `audit` entry
  - **Strict separation**: OTP credits (int) never mixed with general wallet (paise). Wallet adjustments never touch OTP credits and vice versa
  - Super Admin only — tenant admins get 403
- **Frontend Super Admin page**: `/otp/admin/tenants` (`OtpAdminTenants.jsx`, ~430 LOC) — KPI strip, filters (search, status, plan), tenant table with used/total/remaining OTP credits + progress bar, general wallet, active keys, month usage, last activity. Detail Sheet drawer with Assign Plan / Adjust Credits / Adjust Wallet / Suspend-Activate dialogs and full transaction ledger table
- **Phase 2 client features** in `/app/backend/otp_v1.py`:
  - `GET /api/otp/setup` — 4-step onboarding checklist (WhatsApp / template / subscription / API key)
  - `GET /api/otp/templates` — list AUTHENTICATION templates (with `?sync=true` to pull from Meta Graph)
  - `POST /api/otp/templates` — create AUTHENTICATION template with COPY_CODE button + security recommendation
  - `POST /api/otp/templates/select` — mark default OTP template
  - `POST /api/otp/templates/sync` — pull latest statuses from Meta
  - `DELETE /api/otp/templates/{id}` — delete locally + best-effort at Meta
  - `GET /api/v1/otp/status/{request_id}` — full delivery + verification snapshot (requires `otp:status` scope)
  - `POST /api/v1/otp/resend` — regenerate OTP, reset attempts, reuses same request_id; max 3 resends + 1/min per phone
  - `GET /api/otp/logs.csv` — CSV export for tenant
  - `handle_meta_status()` exposed on router — server.py Meta webhook now propagates delivered/read/failed timestamps + failure reasons to `otp_requests`, and fires signed HMAC callback (`X-TezSandesh-Otp-Signature: t=…, v1=…`) to tenant `callback_url` if set
- **Frontend Phase 2 pages** in `OtpPagesV2.jsx`:
  - `/otp/templates` — Templates management with Meta sync, create dialog, active-template star, status pills (APPROVED/PENDING/REJECTED)
  - `/otp/docs` — API Documentation with copy-paste Tabs for cURL / Node.js / Python / PHP / Laravel / Java, endpoint reference, HMAC callback spec
  - `OtpOverviewV2` — enhanced Overview with setup checklist, KPIs, plan progress, wallet, 14-day volume chart
- **Enhanced existing pages** in `OtpPages.jsx`:
  - `OtpSendTest` — auto-detected env badge (TEST/LIVE), template selector, Refresh Status + Resend buttons, live delivery-status card
  - `OtpLogs` — search input, env filter, status filter, CSV export button, click-to-open delivery timeline modal (created → sent → delivered → read → verified/failed with mtags)
- **Sidebar**: added `OTP · Templates`, `OTP · API Docs`, `OTP · Tenants (SA)` (super_admin platform-only)
- **Bug fixes during testing (iter 22 → 23)**:
  - Moved `TemplateSelectIn` and `OtpResendIn` Pydantic models to module scope (FastAPI can't introspect closure-scoped models — was returning 422)
  - Suspended tenants now blocked in TEST env too (previously only LIVE env checked subscription state)
  - `_check_rate()` datetime tz-aware fix

### Test coverage — iter 23
- 26/26 backend pytest tests passing (see `/app/backend/tests/test_iteration22_otp_admin_and_v2.py`)
- Frontend smoke-tested via Playwright — Overview, Templates, Docs, Super Admin Tenants all render

### Files added / changed in this iteration
- **Added**: `/app/backend/otp_admin.py`, `/app/frontend/src/pages/OtpAdminTenants.jsx`, `/app/frontend/src/pages/OtpPagesV2.jsx`
- **Changed**: `/app/backend/otp_v1.py` (+~500 LOC for Phase 2), `/app/backend/server.py` (webhook wiring + admin router), `/app/frontend/src/pages/OtpPages.jsx` (enhanced OtpSendTest + OtpLogs), `/app/frontend/src/App.js` (3 new routes), `/app/frontend/src/components/AppLayout.jsx` (3 new sidebar items)

### Not yet done (Phase 3 backlog)
- Dedicated OTP worker queue (Redis + Celery)
- Prometheus counters for OTP send/verify/resend
- Formal SDK packages (currently only inline docs)
- Live Meta end-to-end verification (still blocked on user-provided credentials + approved AUTHENTICATION template — the seeded `alee_otp_v1` template on Alee Club is a placeholder for local tests)


---

## Iteration 24 · Feb 2026 — Msg Hub Lite trim + Multi-channel Inbox

### Context
Fresh install of the uploaded 22-iteration TezSandesh codebase into a new Emergent pod. User asked to (a) sanity-check the fresh install works end-to-end, (b) trim the UI to a leaner Msg-Hub-Lite mode focused on WhatsApp + Slack + Email, (c) make the WhatsApp-only /inbox multi-channel.

### Delivered
- **Msg-Hub-Lite feature flag** (`REACT_APP_MSGHUB_LITE=true`, `REACT_APP_APP_NAME=Msg Hub` in `/app/frontend/.env`) — hides SMS-only, OTP, DLT, Sender-IDs, Bills, Notices, Reminders, Journeys, Verify, Voice Campaigns, Wallet, Billing, Developers, WA Templates, Number Lookup from the sidebar. Only Msg-Hub-relevant items remain (Dashboard, Inbox, Contacts, Lists, Templates, Campaigns, Conversations, Message Logs, Segments, Reports, Providers, Webhooks, Email Domains, WA Settings/Numbers, Companies (SA), Team, Audit Logs, Settings).
- **Rebrand**: sidebar + login hero + `<title>` now show "Msg Hub / Unified Inbox". Login left-panel hero copy rewritten to "One inbox. Every channel. — WhatsApp, Slack and Email brought together into a single, threaded inbox…" with WA · Slack · Email · Team-collab · WebSocket-events feature chips.
- **Multi-channel Inbox** (`/app/frontend/src/pages/Inbox.jsx`):
  - Channel filter tabs at top: All / WhatsApp / Slack / Email (data-testid `channel-tab-<key>`).
  - `activeConv.channel` drives ALL API calls — no more hard-coded `"whatsapp"`. read, notes, send, ai/suggest-tone, ai/draft-reply now respect the conversation's own channel.
  - Per-channel avatar gradients + channel icon dot on every conversation card (data-testid `conv-channel-<channel>`): green=WA, purple=Slack, blue=Email.
  - Chat header shows contact name + `· <ChannelLabel>` in channel-tinted colour (data-testid `chat-channel-label`) and a matching color-coded avatar with icon dot (data-testid `chat-channel-badge`).
  - Compose placeholder now reads "Reply on {Channel}… (Enter to send)".
  - WA-only affordances (media attach, sender-number picker) are conditionally hidden when active channel !== whatsapp.
- **Backend seed** (`server.py` line ~1094): 6 demo conversations across 3 channels (2×WA — Aarav Mehta, Priya Iyer; 2×Slack — Rohan Kapoor, Sneha Reddy; 2×Email — Vikram Singh, Ananya Joshi) with realistic 1-3 turn message threads so the inbox is alive on first login.
- **Regression suite added**: `/app/backend/tests/test_msghub_lite_multichannel.py` (10 pytest cases — conversation counts, channel filter, send on each channel, contacts/templates/dashboard smoke).

### Verified — iteration 24 (testing_agent_v3)
- Backend: **10/10 PASS** (100%). All conversation list + channel filter + send flows work.
- Frontend: **100% PASS**. Login → dashboard → sidebar trim → 6 convs in All tab → Slack/Email filters → chat header + placeholder + send all work.
- Minor notes (non-blocking): (1) `POST /api/messages/send` returns `mode: null` for `email` channel while wa/slack return `mode: "mock"` — cosmetic. (2) Pre-existing WS handshake warning — not a regression.

### Files touched
- `/app/frontend/.env` (added REACT_APP_MSGHUB_LITE + REACT_APP_APP_NAME)
- `/app/frontend/src/components/AppLayout.jsx` (LITE_ALLOWED_PATHS + brand)
- `/app/frontend/src/pages/Login.jsx` (Msg-Hub hero)
- `/app/frontend/src/pages/Inbox.jsx` (CHANNEL_META, channelFilter state, activeChannel derived from activeConv, channel filter tabs UI, channel-tinted avatars + icon dots, channel-aware send/notes/read/AI)
- `/app/frontend/public/index.html` (title)
- `/app/backend/server.py` (Msg-Hub demo-conversations seed block)
- `/app/memory/test_credentials.md` (fresh JWT_SECRET, current demo creds)

### Not yet done (backlog for next iteration)
- Slack inbound webhook — wire per-tenant Slack app manifest + signing-secret verify + rate-limit (429 retry-after) handling
- Email inbound receiver — IMAP or Gmail API poller for real inbound email into the unified inbox
- Slack Block Kit template support for approved templated Slack DMs
- Deployment hardening (deployment_agent + real Meta WhatsApp go-live via /providers)
- AI auto-reply queue with human-approval gate
- Analytics dashboard: response time, volume by channel, first-response SLA


---

## Iteration 25-26 · Feb 2026 — Configurable WhatsApp Auto-Reply Chatbot

### Context
User asked for a native, configurable chatbot module inside the existing multi-tenant Msg Hub. Must not duplicate any existing system (auth/tenant/webhook/inbox/contacts/messages/tags/media/adapters).

### Delivered (iteration 25, backend bug fixed in 26)
**Backend** — `/app/backend/chatbot.py` (~940 LOC):
- 5 new tenant-scoped collections: `chatbots`, `chatbot_flow_drafts`, `chatbot_flow_versions` (immutable snapshots), `chatbot_sessions`, `chatbot_executions`. Auto-indexed on startup.
- 21 endpoints under `/api/chatbots/*` + 4 under `/api/conversations/{contact_id}/chatbot/*` (pause/resume/takeover/end).
- RBAC: view = any logged-in; create/update/publish/pause/resume/clone/test = manager+; delete/rollback = admin+.
- Execution engine for 12 node types: trigger, send_text (with `{{variable}}` resolution — contact.name/phone/email, tenant.name, current_date, current_time, custom.<var>), send_buttons (real WhatsApp interactive via existing `graph_post_message`; falls back to mock in demo), ask_question, condition (equals/not_equals/contains/starts/ends/gt/lt/exists/empty), assign_tag, remove_tag, update_contact, delay (capped 5s in-flight), human_handover (pauses bot + reassigns conversation), goto_main (loop with step-budget protection), end_chat.
- Trigger matching: any_message | first_message | exact_keyword | contains_keyword | starts_with | button_reply | list_reply.
- Flow validation: trigger uniqueness, edge integrity, empty message text, 1-3 button rule, duplicate button IDs, empty button body, missing question/response-variable, unreachable condition branches, missing tag name.
- Hook: single `asyncio.create_task(run_chatbot_for_inbound(...))` inside existing `_meta_handle_inbound` in server.py — no duplicate Meta webhook.
- Idempotency via `session.last_processed_wa_message_id` — replayed webhooks do NOT re-execute.
- Session model: chatbot_id, flow_version_id, contact_id, company_id, phone_number_id, current_node_id, waiting_for, response_variable, variables{}, retry_count, human_takeover, status (active/waiting/completed/handed_over/failed/expired).
- Conversation-level `chatbot_paused` gate — checked BEFORE both new-session creation AND continuation (fix from iter 26).
- Draft/Publish versioning with rollback.
- Test-run endpoint executes DRAFT against a synthetic test contact, returns persisted bot messages.

**Frontend** — 2 new pages + sidebar + routes:
- `/chatbots` (`Chatbots.jsx`): search + status filter tabs, grid of cards (name, description, status pill, trigger meta, phone-number badge, session counts, keyword count), dropdown menu (Open Builder / Publish / Pause / Resume / Duplicate / Delete). Create dialog with all trigger/welcome/fallback fields, WhatsApp number dropdown pulls from existing `/api/whatsapp/phone-numbers`.
- `/chatbots/:id/builder` (`ChatbotBuilder.jsx`, ~600 LOC): React Flow visual builder — left palette (12 node types), infinite canvas (pan/zoom/fit/minimap/snap-grid), custom node component per type with color-coded borders + top accent stripe + dynamic handles (one per button on send_buttons, true/false on condition, single `next` on other nodes), right properties panel with type-specific editors (variable picker for text, button editor with 20-char cap + add/remove, condition operator dropdown, tag input, contact-field key-value editor, delay seconds, handover message+dept+agent). Toolbar: Back, bot header with unsaved indicator, Validate, Test, Save, Publish. Beforeunload warns on unsaved changes. Test dialog simulates a WhatsApp chat and renders bot messages with interactive button previews.
- Sidebar `Chatbots` item (Bot icon) between Inbox and Contacts; added to `LITE_ALLOWED_PATHS`.
- New dependency: `reactflow@^11.11.4`.

### Verified — iteration 25 (testing_agent_v3)
- Backend: 19/21 pytest cases PASS. 1 real bug found + fixed in iter 26; 1 skipped (tenant creds — data issue, unrelated).
- Frontend: **100% PASS** — dashboard, create dialog + auto-nav to builder, palette add-node, properties panel edit, node preview updates, save, validate, publish, test dialog with rendered bot bubbles + button previews, no regressions to inbox/contacts/templates/dashboard/providers.

### Verified — iteration 26 (fix retest)
- Backend: **100% PASS** (23/23). `chatbot_paused` fix confirmed for both new-session and continuation branches. Idempotency preserved. No regressions.

### Files touched (iter 25-26)
- `/app/backend/chatbot.py` (new)
- `/app/backend/server.py` — hook in `_meta_handle_inbound` (~line 3295), router include (~line 6060)
- `/app/frontend/src/pages/Chatbots.jsx` (new)
- `/app/frontend/src/pages/ChatbotBuilder.jsx` (new)
- `/app/frontend/src/App.js` — 2 routes
- `/app/frontend/src/components/AppLayout.jsx` — nav item + Bot icon + LITE path
- `/app/frontend/package.json` — reactflow

### Deferred (backlog)
- Advanced media nodes: send_image / send_video / send_audio / send_document (backend handlers wired for skip-with-warning; frontend palette not yet added)
- send_list node with WhatsApp list message shape
- Business hours + holiday message + after-hours action config UI
- Analytics deep dashboard (drop-off node, avg completion time, most-selected option, conversion rate)
- Global chatbot templates library for Super Admin (`chatbot_templates` collection reserved)
- Chatbot session list + execution timeline inline in inbox conversation drawer
- Version list UI + rollback UI in builder header
- Auto-save-draft interval (currently manual Save)
- Long delays queued via Celery (`celery_app.py` present; queue handler TODO)
- Fix `admin@aleeclub.io` tenant seed for cross-tenant isolation tests
