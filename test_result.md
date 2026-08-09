# Testing Data — Msg Hub + Chatbot module

## Feature under test (iteration 2)
Configurable WhatsApp Auto-Reply Chatbot integrated natively into the existing multi-tenant platform.

## Backend
  - task: "Chatbot module — CRUD, draft/publish/versions, validation, test-run, execution engine, webhook hook"
    implemented: true
    working: NA
    file: "backend/chatbot.py, backend/server.py (webhook hook + router include)"
    priority: "high"
    needs_retesting: true
    status_history:
      - agent: "main"
        working: NA
        comment: "New backend module `backend/chatbot.py` (~900 LOC). New collections: chatbots, chatbot_flow_drafts, chatbot_flow_versions, chatbot_sessions, chatbot_executions — all tenant-scoped via cflt(user). Auto-created indexes on startup. Endpoints (all /api prefix): GET/POST/PATCH/DELETE /chatbots, POST /chatbots/{id}/clone, GET/PUT /chatbots/{id}/draft, POST /chatbots/{id}/validate|publish|unpublish|pause|resume, GET /chatbots/{id}/versions, POST /chatbots/{id}/versions/{vid}/rollback, GET /chatbots/{id}/executions, GET /chatbots/{id}/analytics, POST /chatbots/{id}/test, POST /conversations/{contact_id}/chatbot/pause|resume|takeover|end. Roles: create/update/publish/pause/resume/clone require manager+; delete requires admin+; view/executions/analytics require any logged-in user. Execution engine handles nodes: trigger, send_text (with {{variable}} resolution), send_buttons (WhatsApp interactive buttons via existing graph_post_message; falls back to mock in demo), ask_question (waits for text reply, stores in response_variable), condition (equals/not_equals/contains/starts_with/ends_with/greater_than/less_than/exists/empty with AND semantics via edges), assign_tag/remove_tag (uses existing contacts.tags), update_contact (name/email/custom_fields.*), delay (bounded to 5s), human_handover (pauses bot + assigns conversation + broadcasts), goto_main (loops to trigger's first edge, step budget protects), end_chat. Trigger matching supports: any_message, first_message, exact_keyword, contains_keyword, starts_with, button_reply, list_reply. Idempotency via session.last_processed_wa_message_id — Meta webhook retries do NOT re-execute. Existing session (waiting) is continued in preference to starting a new bot. All outbound bot messages persisted into shared `messages` collection with is_bot=true + chatbot_id + chatbot_session_id + chatbot_flow_version_id + chatbot_node_id so they show in the existing inbox. `conversations.chatbot_paused` flag lets an agent take over. Hook wired into `_meta_handle_inbound` in server.py — fires `asyncio.create_task(run_chatbot_for_inbound(...))` after every inbound WA message is persisted (no duplicate webhook). Verified via curl end-to-end: create bot, save draft (17 nodes / 16 edges), validate (correctly finds empty body_text on one node), test-run walks trigger → text → buttons and correctly pauses waiting_for=button_reply, persists 2 outbound bot messages into `messages` collection."

## Frontend
  - task: "Chatbot dashboard + React Flow visual builder"
    implemented: true
    working: NA
    file: "frontend/src/pages/Chatbots.jsx (list+create), frontend/src/pages/ChatbotBuilder.jsx (flow builder), frontend/src/App.js (routes), frontend/src/components/AppLayout.jsx (nav)"
    priority: "high"
    needs_retesting: true
    status_history:
      - agent: "main"
        working: NA
        comment: "Installed reactflow@^11.11.4. Two new pages: (1) /chatbots — dashboard with search, status filter tabs (all/draft/published/paused), grid of bot cards showing name, description, status pill, trigger meta, phone-number badge, session counts, keyword count, dropdown menu (Open Builder / Publish / Pause / Resume / Duplicate / Delete). CreateForm dialog with Name, Description, Connected WhatsApp Number (dropdown pulls existing /api/whatsapp/phone-numbers), Trigger Type, Keywords, Welcome + Fallback message templates with variable hints. (2) /chatbots/:id/builder — React Flow canvas with: left node palette (12 node types, color-coded), infinite canvas with pan/zoom/fit/minimap/snap-grid, custom node component per type with dynamic handles (one per button on send_buttons, true/false on condition, single 'next' on other nodes), right properties panel showing type-specific editors (welcome text with variable picker, button title editor with 20-char cap + add/remove, ask-question with response variable, condition with variable/operator/value, tag name, contact updates key-value, delay seconds, handover message+department+agent, end-chat final message). Top toolbar: Back, bot name+status+node count+unsaved indicator, Validate, Test (opens dialog + calls /test API + renders bot messages with button previews), Save, Publish (orange button — saves + validates + creates immutable version). Beforeunload warns on unsaved changes. Sidebar `Chatbots` link (Bot icon) added between Inbox and Contacts. Msg-Hub-Lite LITE_ALLOWED_PATHS now includes /chatbots."

## Test plan
  - Backend
    - POST /api/chatbots creates a bot with default draft (single trigger node)
    - GET /api/chatbots returns tenant-scoped list; a different tenant admin never sees another's bots
    - PUT /api/chatbots/{id}/draft saves nodes+edges; GET /draft returns them
    - POST /api/chatbots/{id}/validate flags missing edges / empty button body / duplicate button IDs / condition missing true+false connections
    - POST /api/chatbots/{id}/publish creates immutable chatbot_flow_versions row, sets chatbots.status=published + current_version_id
    - POST /api/chatbots/{id}/test walks the draft — inserts outbound bot messages into `messages` and returns them
    - POST /api/chatbots/{id}/pause & /resume toggle status
    - POST /api/chatbots/{id}/clone duplicates bot + draft with (copy) suffix
    - DELETE /api/chatbots/{id} cascades draft/versions/sessions removal
    - Simulate a Meta webhook inbound POST to /api/webhook/whatsapp with text=Hi from a new number — verify: (a) message persisted, (b) a chatbot_sessions row created, (c) two outbound bot messages inserted into `messages` collection, (d) session status is `waiting`, waiting_for=button_reply
    - Idempotency: replay the same webhook — verify no duplicate session created and no duplicate bot messages
    - POST /api/conversations/{cid}/chatbot/pause → conversations.chatbot_paused=true; subsequent inbound is NOT processed by the bot
  - Frontend
    - Login as admin@cpaas.io / Admin@12345 → sidebar shows "Chatbots" between Inbox and Contacts (orange Bot icon)
    - /chatbots page renders bot cards with the seeded V-Mart Welcome Bot (17 nodes)
    - Click "Create Chatbot" → dialog opens, submit creates a new bot and auto-navigates to /chatbots/{id}/builder
    - Builder renders React Flow canvas with the trigger node + node palette on left + empty properties panel on right
    - Click a palette item (e.g. Send Text) → new node appears on canvas
    - Click any node → properties panel shows editor for that type; edit the text → node preview updates
    - Add a Send Buttons node, add 3 buttons (via Add button), fill body text
    - Connect Trigger → Text → Buttons via drag on the handles
    - Click Save → toast success, dirty flag clears
    - Click Validate → shows any remaining issues inline
    - Click Test → dialog opens, type "Hi", Send → bot messages render as green bubbles with button previews
    - Click Publish → status pill changes to Published, bot card in /chatbots shows Published badge

## Agent comm
  - agent: "main"
    message: "Iteration 25 adds the Chatbot module: a configurable WhatsApp auto-reply system integrated natively into the existing multi-tenant Msg Hub platform. Backend module (/app/backend/chatbot.py) reuses existing tenant isolation (cflt), Meta WhatsApp adapter, provider credentials, contacts, tags, conversations, and messages — no duplicate systems. The Meta webhook is EXTENDED (not duplicated) with a single asyncio.create_task hook after inbound persistence. Frontend adds two pages (/chatbots dashboard + /chatbots/:id/builder React Flow visual builder) and one sidebar item, following the existing design language. A demo bot with 17 nodes covering the full V-Mart Welcome → Search Vouchers Yes/No → Feedback → Connect With Us flow from the spec has been seeded via curl for smoke tests. Please cover both backend (all endpoints incl. tenant isolation, idempotency, execution engine) and frontend (dashboard, builder canvas, node palette, properties panel, save/validate/publish/test flows). Existing functionality must remain green (login, dashboard, inbox, contacts, templates, WA settings, providers)."
