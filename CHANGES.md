# Changes made

## Login / Admin
- `frontend/src/pages/Login.jsx`
  - Removed hard-coded `admin@cpaas.io` / password defaults.
  - Removed Demo credentials panel.
  - Removed `Demo Build` footer text.
- `backend/server.py`
  - Admin is now created/synced only from `ADMIN_EMAIL` and `ADMIN_PASSWORD`.
  - Removed automatic demo agent creation.
  - Optional `REMOVE_LEGACY_DEMO_USERS=true` removes the old `admin@cpaas.io` and `agent@cpaas.io` users.
  - ENV password changes invalidate old sessions by incrementing `token_version`.

## Local auth fix
- `frontend/env.example`
  - Uses `REACT_APP_BACKEND_URL=http://localhost:8000` so it matches the `localhost:3000` frontend site for SameSite cookies.

## WhatsApp template media header
- `frontend/src/components/TemplateBuilderDialog.jsx`
  - Image/Video/Document now use a local file picker instead of a Public sample media URL input.
- `backend/server.py`
  - Added `POST /api/whatsapp/templates/header-media`.
- `backend/adapters/meta_whatsapp.py`
  - Added Meta Resumable Upload flow to obtain the template `header_handle`.

See `LOCAL_RUN.md` for local setup and commands.

## Final template media persistence + preview update

- WhatsApp template IMAGE / VIDEO / DOCUMENT header uploads are now permanently saved in MongoDB GridFS (`wa_media.files` + `wa_media.chunks`).
- A companion `wa_template_media` collection stores the template-media mapping, Meta header handle, MIME type, filename, size, tenant/WABA scope, and template link.
- Template creation sends the same file to Meta's resumable upload flow and stores the returned `header_handle` separately from the local GridFS id.
- `/api/whatsapp/templates` enriches Meta templates with the locally stored GridFS preview reference.
- Template Preview now renders:
  - image headers inline;
  - video headers with browser playback controls;
  - PDF document headers in an embedded viewer with an Open action;
  - other documents as a file card with a View action.
- `/api/media/{gridfs_id}` now supports HTTP byte ranges (`206 Partial Content`) so saved videos can play/seek and browser PDF viewers can load ranges correctly.
- Added `/api/whatsapp/templates/header-media` GET endpoint for listing saved template header media for future media-library/reuse UI.
- Template deletion does not delete the GridFS asset; the local media mapping is marked `template_deleted` so the uploaded asset remains preserved.

### Storage model

- Binary bytes: `wa_media.files` + `wa_media.chunks` (GridFS)
- Template media metadata/mapping: `wa_template_media`
- Meta template sample reference: `header_handle` in `wa_template_media`
- Browser preview URL: `/api/media/<gridfs_id>`

Existing Meta templates created before this update do not automatically have a local GridFS copy. New template media uploaded after this update receives full local preview support.


## Final send/data fixes

- Fixed approved WhatsApp IMAGE/VIDEO/DOCUMENT template sending: saved GridFS header media is automatically uploaded to Meta `/media` and injected as the template HEADER parameter.
- Added per-phone-number Meta media-ID cache (25-day reuse window) to avoid re-uploading the same template video/image for every recipient.
- Changed `DEMO_MODE` fallback to `false`; fake sample contacts are no longer created unless demo mode is explicitly enabled.
- Added opt-in `REMOVE_LEGACY_DEMO_DATA=true` one-time cleanup for the exact old seeded demo contacts/inbox/campaign records.
- Existing real contacts, conversations, messages and non-demo modules are not deleted by this cleanup.

## WhatsApp client onboarding through Meta's hosted link (Tech Provider)

- `backend/wa_onboarding.py` (new)
  - Handles Meta's `account_update` webhook events `PARTNER_APP_INSTALLED` and `PARTNER_ADDED`, which Meta sends when a client finishes the hosted onboarding link.
  - Fetches the client's business token and phone numbers, subscribes the app to the client's WABA, registers each number, and stores the account in `wa_onboarding_accounts` (token and PIN encrypted).
  - Attaches the account to a company by writing `company_whatsapp_configs` rows, so sending, inbound routing, templates and the wallet work unchanged.
  - New endpoints under `/api/whatsapp/onboarding/*` for Company Admins (start, status) and the Super Admin (list, assign, re-run, fetch by ids).
- `backend/server.py`
  - `/api/webhook/whatsapp` passes `account_update` events to the new module.
  - Deleting a company returns its onboarded accounts to the unassigned pool.
- `frontend/src/pages/WhatsAppSettings.jsx`
  - Company Admin enters the number being connected, opens Meta's page, and sees the status update by itself.
- `frontend/src/components/WaOnboardingAccounts.jsx` (new)
  - Super Admin list of accounts connected through Meta, with assign, move and re-run.
- `backend/tests/test_wa_onboarding_unit.py` (new)
  - 41 unit tests with an in-memory database and a fake Graph API.

### Fixes after the first run against Meta (7 Dec 2026)

- Onboarding now starts on `PARTNER_APP_INSTALLED`, the event Meta actually sends this app for a client signup. It only listened for `PARTNER_ADDED` before, so a finished signup was ignored.
- A number that is also live in the WhatsApp Business app (coexistence) is no longer sent to `/register`.
- A number connected through Meta becomes the company's primary number when the existing primary was typed in by hand. The hand-typed row is kept, not deleted.
- A failed step now shows Meta's plain-language reason, not only "Invalid parameter".
- Backend only. No frontend rebuild is needed.

See `WHATSAPP_ONBOARDING.md` for setup and testing.

## WhatsApp price per message by Meta category (9 Dec 2026)

The wallet used to be charged one flat price (Rs 0.40) for every WhatsApp message. Meta bills
by category, and a marketing template costs it Rs 0.8631 plus GST in India, so every marketing
message was sold below cost.

- New `backend/wa_pricing.py`
  - Four prices, rupees per message: `marketing` 1.10, `utility` 0.40, `authentication` 0.40,
    `service` 0.40 (a reply that is not a template: text, media, contact card).
  - Stored in `system_settings` under the key `wa_pricing`; defaults apply until someone saves.
  - A template's category is read from Meta and remembered in `wa_template_categories`
    (re-checked every 6 hours, because Meta can move a template to another category).
  - A template whose category cannot be read is charged the highest template price, so it is
    never sold below cost.
- `backend/server.py`
  - Every WhatsApp wallet debit (single send, `/messages/send`, campaigns on both engines,
    media, contact card) now uses the category price; refunds return the same amount.
  - Wallet entries carry `meta.wa_category`; `usage_records.amount` is what the wallet paid.
  - `GET /api/wallet` lists WhatsApp prices in `whatsapp_pricing_paise`.
  - `GET /api/settings/wa-pricing` (any signed-in user) and `PUT /api/settings/wa-pricing`
    (platform Super Admin only, audited as `wa_pricing_updated`).
- Frontend
  - Settings: Super Admin card "WhatsApp price per message".
  - Wallet: "Cost per message" shows the four WhatsApp prices.
  - Contacts bulk send: the estimate uses the picked template's own price.
- SMS, RCS, voice, email and the OTP plans are unchanged.
- Tests: `backend/tests/test_wa_pricing_unit.py` (31 tests).
- Deploy: backend restart AND a frontend rebuild are needed.

## Return from Meta's hosted WhatsApp signup (22 Dec 2026)
- `backend/server.py`
  - `GET /api/auth/facebook/callback` without `state` now redirects to `/whatsapp-settings?meta_signup=returned`
    (absolute when `PUBLIC_BASE_URL` is set). Before, a client sent there by the signup link's `redirect_uri`
    got a JSON error (503 or 400) even though the signup had gone through.
  - A request that carries `state` (a real Facebook Login) behaves as before.
- `WHATSAPP_ONBOARDING.md`
  - Notes the `redirect_uri` part of the signup link.

## Companies page: details, change login, two-step delete (22 Dec 2026)
- `backend/company_admin.py` (new), wired into `backend/server.py`. Platform Super Admin only.
  - `GET /api/companies/{id}/overview`: what a company uses and what is running. Logins and last login,
    wallet (balance, added and spent in 30 days, last recharge), WhatsApp numbers, the state of each service
    (WhatsApp, SMS, OTP API, Voice, Email, Chatbots, API and webhooks) and 30 days of sending per channel.
    No tokens or password hashes are returned.
  - `POST /api/companies/{id}/admin-credentials`: change the company admin's login email, password, or both.
    The user is signed out everywhere, the 5-wrong-tries lock for the email is cleared and open reset links
    are cancelled. New password: 8 to 72 characters. The change is written to the audit log without the password.
- `frontend/src/pages/Companies.jsx`
  - Click a company (or **Details**) to see the overview.
  - **Login** opens a box to change the email and set or generate a password. The new login is shown once.
  - The delete icon no longer deletes. It opens a box that lists what will be lost, wallet balance included,
    and the Delete button works only after the company name is typed.
- `backend/tests/test_company_admin_unit.py` (new): `pytest tests/test_company_admin_unit.py -n 0`.
- Not changed: `DELETE /api/companies/{id}` itself, the Login access switch, Add Company.
