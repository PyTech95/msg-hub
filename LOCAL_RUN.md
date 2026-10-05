# Msg Hub — Local Run

## 1) Backend environment
From `backend`:

PowerShell:
```powershell
Copy-Item .\env.example .\.env
```

Edit `.env` if needed. The sample admin is:
- Email: `admin@tezsandesh.digital`
- Password: `admin@123`

For production, replace the password and `JWT_SECRET` with strong secrets.

MongoDB must be running on `mongodb://127.0.0.1:27017`, or update `MONGO_URL`.

## 2) Backend install and start
```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
python -m py_compile server.py
uvicorn server:app --host 0.0.0.0 --port 8000 --reload
```

Backend docs: `http://localhost:8000/docs`

## 3) Frontend environment
Open another PowerShell terminal:

```powershell
cd frontend
Copy-Item .\env.example .\.env
npm install
npm start
```

Open: `http://localhost:3000/login`

Do NOT set `REACT_APP_BACKEND_URL=http://127.0.0.1:8000` while the frontend is opened at `http://localhost:3000`; use `http://localhost:8000` so the httpOnly SameSite cookie is sent correctly.

## 4) First login after this update
Delete old localhost/127.0.0.1 cookies or use an Incognito window, then login with the ENV admin credentials.

## 5) WhatsApp template local header files
For Image/Video/Document headers, the UI now shows a local file picker instead of a public URL field. On Submit:
1. Browser uploads the file to this backend.
2. Backend starts a Meta Resumable Upload session.
3. Meta returns a `header_handle`.
4. The template is submitted using that handle.

To use this live, configure at least `FB_APP_ID`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, and `WHATSAPP_WABA_ID` (or configure the tenant/provider vault in the app).

## Test template image / video / PDF preview

1. Start MongoDB, backend, and frontend using the commands above.
2. Sign in with the `ADMIN_EMAIL` / `ADMIN_PASSWORD` from `backend/.env`.
3. Open Templates > WhatsApp > Create Template.
4. Choose `Image header`, `Video header`, or `Document header` and select a local file.
5. Submit the template. The backend will:
   - upload a template sample to Meta and receive `header_handle`;
   - permanently store the same file in MongoDB GridFS;
   - store the GridFS/Meta mapping in `wa_template_media`;
   - link the asset to the template when Meta creation succeeds.
6. Refresh the WhatsApp templates list and click Preview.
   - Image: shown inline.
   - Video: playable with controls; range requests support seeking.
   - PDF: embedded viewer + Open action.

MongoDB collections used:

```text
wa_media.files
wa_media.chunks
wa_template_media
```

The file is not written to a permanent `/uploads` folder on the VPS.


## Real Contacts / Inbox on local

`Contacts`, `Inbox`, messages and conversations are MongoDB data. Meta does not provide an API to re-download your historical inbox into a fresh local database. Therefore a clean local `msg_hub` database will not automatically contain the production server history.

- `DEMO_MODE=false` prevents new fake contacts from being seeded.
- If Aarav Mehta / Priya Iyer / Rohan Kapoor already exist from an older run, temporarily set `REMOVE_LEGACY_DEMO_DATA=true`, start the backend once, then change it back to `false`.
- To test with the same REAL historical data safely, restore a production MongoDB dump into a separate local database such as `msg_hub_local`. Do not point development directly at the live production database unless you intentionally want local actions to modify live data.

Example dump/restore (replace values with your real server URI/database):

```powershell
# On a machine that can reach production MongoDB
mongodump --uri="<PRODUCTION_MONGO_URL>" --db=<PRODUCTION_DB_NAME> --out=./mongo-backup

# Restore to local under a different database name
mongorestore --uri="mongodb://127.0.0.1:27017" --nsFrom="<PRODUCTION_DB_NAME>.*" --nsTo="msg_hub_local.*" ./mongo-backup/<PRODUCTION_DB_NAME>
```

Then local backend `.env`:

```env
MONGO_URL=mongodb://127.0.0.1:27017
DB_NAME=msg_hub_local
DEMO_MODE=false
REMOVE_LEGACY_DEMO_DATA=false
```

## Approved IMAGE / VIDEO / DOCUMENT template sends

Templates created through this console keep their original header file in MongoDB GridFS. When an approved media-header template is sent, the backend now automatically:

1. Finds the linked GridFS file by template name + language + WABA.
2. Uploads it to Meta's WhatsApp `/media` endpoint for the selected sender number.
3. Caches the returned Meta media ID for 25 days.
4. Injects the required `HEADER` media parameter into the template send request.

This fixes the previous `POST /api/messages/send -> 400` for approved VIDEO/IMAGE/DOCUMENT templates created through the console.
