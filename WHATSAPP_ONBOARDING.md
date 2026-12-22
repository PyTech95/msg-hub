# WhatsApp client onboarding (Tech Provider)

A client connects their own WhatsApp Business Account through Meta's hosted
onboarding link. The backend then finishes the setup by itself and the client's
number becomes usable inside their company in TezSandesh.

## How it works

1. A Company Admin opens **WhatsApp Settings**, types the number they are about
   to connect, and clicks **Connect WhatsApp with Meta**. The backend records
   this as a pending intent and Meta's page opens in a new tab.
2. The client finishes Meta's page with their own Facebook account.
3. Meta sends `account_update` with `event: PARTNER_APP_INSTALLED` to
   `/api/webhook/whatsapp`. It carries the client's WABA ID (Meta now calls it
   the Messaging account ID) and business portfolio ID. `PARTNER_ADDED`, which
   Meta's hosted-signup guide names and coexistence signups send, is handled
   the same way. `MM_LITE_TERMS_SIGNED` is ignored: Meta repeats it for every
   account of the client's portfolio.
4. `backend/wa_onboarding.py` then calls Meta, in this order:
   - `POST /{owner_business_id}/system_user_access_tokens` to get the client's business token
   - `GET /{waba_id}/phone_numbers`
   - `POST /{waba_id}/subscribed_apps`
   - `POST /{phone_number_id}/register` with a random 6-digit PIN. Skipped
     when the number is already on Cloud API, or is also live in the WhatsApp
     Business app (coexistence, `is_on_biz_app`): Meta has registered such a
     number already and registering it again would log the app out.
5. The account is saved in `wa_onboarding_accounts`. The token and PIN are
   encrypted when `SECRETS_KEK` is set.
6. If one of the account's numbers matches exactly one company's pending
   intent, the account is attached to that company. Otherwise it stays
   **unassigned** and the Super Admin assigns it from **WhatsApp Settings**.
7. Attaching writes `company_whatsapp_configs` rows, so sending, inbound
   routing, templates and wallet debits work exactly as for manually added
   numbers.
8. If the company's primary number was typed in by hand, the number that
   arrived through Meta becomes the primary one. The hand-typed row is kept
   and only loses its primary flag. A primary that itself came through Meta
   is left alone.

The webhook event is only acted on when its `X-Hub-Signature-256` matches the
app secret. A replayed event does not call Meta again.

## Server setup

Add to `backend/.env`, then restart the backend:

| Variable | Value |
| --- | --- |
| `FB_APP_SECRET` | The Meta app's secret, from App settings → Basic |
| `WHATSAPP_APP_SECRET` | Same value. Turns on signature checks for all WhatsApp webhooks |
| `META_EMBEDDED_SIGNUP_URL` | The link from App Dashboard → Use cases → WhatsApp → Customize → Partner Tools → Copy |
| `SECRETS_KEK` | A Fernet key, so tokens are encrypted at rest |
| `META_SYSTEM_TOKEN` | Optional. Defaults to the platform's live Meta WhatsApp token |
| `WA_ONBOARDING_AUTO_ASSIGN` | Optional. `false` makes every assignment manual |

In the Meta App Dashboard, check that the webhook field `account_update` is
subscribed for the app. `messages` must stay subscribed too.

If the frontend was built with `REACT_APP_META_EMBEDDED_SIGNUP_URL`, that link
is used when `META_EMBEDDED_SIGNUP_URL` is not set on the backend.

The link Meta generates can end with `redirect_uri=.../api/auth/facebook/callback`
(set under "customize" next to the link in the App Dashboard). A client who
finishes or leaves Meta's page is then sent to that address. The backend
forwards such a visit to `/whatsapp-settings`, where the connection status
shows. Nothing is read from that visit: the account still arrives through the
`account_update` webhook.

## Super Admin tools

**WhatsApp Settings** (as Super Admin) lists every account that arrived through
Meta's link, with its numbers, status and company.

- **Assign / Move** attaches an account to a company or moves it to another.
- **Re-run** repeats the Meta calls, for example after fixing the app secret.
- **Fetch from Meta** onboards an account from its WABA ID and business
  portfolio ID when the webhook event was missed.

## What the client still has to do

Meta bills WhatsApp conversation charges to the client's own WhatsApp account
when the platform is a Tech Provider. The client must add a payment method in
their WhatsApp Manager (Overview → Add payment method) before template messages
can be sent. The TezSandesh wallet is separate and covers the platform's own
per-message price.

## Tests

```bash
pip install mongomock-motor
cd backend
pytest tests/test_wa_onboarding_unit.py -n 0
```

The tests use an in-memory database and a fake Graph API.

## What was checked against Meta itself (7 Dec 2026)

- The client-token call works with the platform's current system-user token.
- With that client token, `GET /{waba_id}/phone_numbers` returns the number of
  a real client account.
- Every real signup this app has received arrived as `PARTNER_APP_INSTALLED`,
  never as `PARTNER_ADDED`.

A sandbox account (Partner Tools → Claim a sandbox account) cannot test this
flow end to end. A sandbox signup only sends `MM_LITE_TERMS_SIGNED`, its client
token carries no WhatsApp permission, and Meta answers "This API is not
supported for this WhatsApp Business Account" for the account calls. The
subscribe and register calls have therefore not run against Meta yet; the
first real client signup is their first live run. If it stops part-way, the
account shows as **Failed** with Meta's reason and **Re-run** repeats it.

Meta gives a client 14 days after the signup to have the number registered.
After that the client has to go through the signup link again.
