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
