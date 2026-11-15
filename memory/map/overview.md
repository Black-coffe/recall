# overview — architecture and processes

last-verified: 2026-11-02 (4.40.0 tg-deck-more: deck `more` route; no schema change, still v61); 2026-11-02 (4.39.0: schema v61, 19 blueprints, MCP 98 tools, 3 processes, auth classify_request, `_D_ROUTES`, sw `recall-v98`, `app.py` startup threads); older DB history from 2026-10-26 kept as is

## Three processes

Recall is a **monolithic Flask server** plus **2 separate child processes**:

1. **`app.py`** — main Flask app (port 5050). All HTTP APIs, background tasks, recording, copilot, RAG. Global state in `app/state.py` singletons.
2. **`telegram_listener.py`** — separate Telethon/MTProto process. Started by `app.py` via `subprocess.Popen` (if `TELEGRAM_ENABLED` and a `telegram.session` exists). Control API on localhost:5051; posts back to Flask `/api/telegram/ingest`.
3. **`mcp_server.py`** — MCP bridge for Claude Code/Desktop (ADR-042). **98 tools** (98 `@_tool` decorators; 4.37.0 went 96 -> 98). Per-class split (59 R + 39 write) was NOT re-verified; see `root-processes.md`. `RECALL_MCP_PROFILE` / `RECALL_MCP_READONLY` decide which are registered. The stdio connector (default) is spawned by the client itself (`claude mcp add`, user-scope); http+key is optional. Hybrid: reads SQLite directly, proxies live/AI actions and writes to the running `app.py`.

Daemon threads inside `app.py` (NOT extra processes), started under `__main__` only (never under pytest or the reloader parent):
- `_maybe_start_call_watcher`, `_maybe_start_pipes`
- `_maybe_start_mail` (`MailPoller`, IMAP read-only, keyring password; `services-mail.md`)
- `_maybe_start_calendar` (`CalendarPoller`, secret ICS links in keyring; 4.34.0; `services-calendar.md`)
- `_maybe_start_meeting_brief` (pre-meeting brief ticker, 4.37.0)

The Telegram Mini App (4.39.0) adds no process or thread. It is the `miniapp_bp` blueprint (`app/blueprints/miniapp.py`: `/tg/app`, `/tg/app/ping`, `/api/tg/deck`, `/api/tg/deck/more` (4.40.0), `/api/tg/deck/<id>/seen|act|undo`) plus `app/services/{task_deck,miniapp,miniapp_setup}.py`.

Secrets (mail password, Anthropic key) are typed only on the one-time loopback page `/connect/<kind>/<token>` (`blueprints.md` § connect.py), never in chat or MCP.

All processes read one SQLite DB (`whisper_history.db`) and the shared `app/services/*`.

## Startup sequence (`app.py`)

1. `.env` (repo root) -> logging (RotatingFileHandler + console) -> silence noisy libs.
2. Flask + CORS (localhost:5050 only) -> create folders (upload/transcripts/youtube/documents/telegram_media/recordings).
3. `whisper_manager` (backend auto-detect: faster > openai).
4. DB + migrations (`app/db/migrations.py`).
5. Daemons: `system_monitor`, `model_updates` (staleness-gated), opt. `file_cleanup`.
6. `recording_service` (up to `RECORDING_MAX_ACTIVE` sessions) + orphan recovery (if `RECORDING_ENABLED`).
7. `live_transcribe_worker` (large-v3-turbo, 8s interval) if there is a recording_service.
8. `copilot_service` + `copilot_worker` if `COPILOT_ENABLED` and an LLM is available.
9. `app.state.init(**singletons)`.
10. Register **19 blueprints** (no url_prefix; full paths in routes; `miniapp_bp` is the last).
11. Auth gate and `approval_gate.register(app)` (after the blueprints), then rate limiters on specific view functions.
12. Spawn telegram_listener (gated by `WERKZEUG_RUN_MAIN`); the `_maybe_start_*` threads above.
13. `app.run(threaded=True)` — each SSE connection in its own thread.

**Shutdown** (atexit): stop system_monitor, stop file_cleanup, `executor.shutdown(wait=True)`, kill telegram_listener, flush logs.

## Cross-cutting mechanisms

- **SSE**: in-memory pub/sub `sse_broker`, endpoint `/api/events/<process_id>`. Terminal events (`complete`/`error`) close the connection. Channels `recording:`/`system:`/`pipes`/`doc_import`/`backfill` keep a 500-event ring (cursor `<boot_id>:<seq>`) read by `GET /api/automation/events` (MCP `wait_for`). **The frontend reads SSE via fetch+reader, NOT EventSource** (werkzeug keep-alive deadlock; see frontend.md).
- **Background tasks**: `job_queue` over batch / live / slow (`SLOW_KINDS`, 1 worker) executors. States queued->running->completed/failed/cancelled/crashed. Cancel is cooperative; too-late cancel reports `cancel_ignored`.
- **Local boundary + actor classes**: direct loopback requests need a loopback `Host` and same-origin `Origin` on writes. `auth.classify_request()` returns `("ui","ui_token")` for the per-boot `X-Recall-UI` token, `("telegram","init_data")` for a verified `X-Telegram-Init-Data` header on paths under `/api/tg/` only (`miniapp.verify_from_env`; rejection logs only the error code), else `("unknown", None)`. `X-Recall-Actor` is never trusted. Proxied (Tailscale) requests are untouched.
- **Approval gate + audit**: `app/core/approval_gate.py` (`_D_ROUTES`: 21 endpoints; `_CONDITIONAL_D_ROUTES`: 5, gated only for non-`ui` callers when a predicate holds; `_D_EXEMPT` lists deliberate exceptions). A gated call runs only after a native Windows Yes/No dialog (`app/services/approvals.py`, fail closed, one at a time). A new destructive route must be added by hand (`tests/test_endpoints_smoke.py` guards). Every non-GET `/api/*` and `/connect/*` request writes one `mcp_actions` row (v53, purged after 90 days, MCP `list_mcp_actions`). Wiki: `approval-gate.md`, `services-infra.md`.
- **Language**: code, comments, logs in English; user-facing server text via `tr()` (uk/en catalog `app/core/i18n_catalog/`); MCP runs with `RECALL_UI_LANG=en` + `X-Recall-Lang: en`; guard `tests/test_code_english.py`.
- **Logs**: `whisper_app.log` (10MB x5). anthropic/httpx/hf silenced; torchaudio -> CRITICAL.
- **Rate-limit**: flask_limiter memory-backed, per IP. 429 -> JSON.
- **Security**: headers on HTML only (no CSP on JSON/files); path-traversal guard; bind defaults to `127.0.0.1` (LAN only via `RECALL_BIND_ALL=1`/`FLASK_HOST=0.0.0.0`, with a warning); shared secret for telegram IPC.
- **Service worker**: `static/sw.js` `VERSION = 'recall-v98'`; bump on every static-asset change.

## DB (SQLite, `whisper_history.db`)

Access via the `get_db_connection()` context manager. Migrations in `app/db/migrations.py`, one `if current_version < N` block each. **Current schema: v61.**
- v61 `task_deck`: frozen daily deck of task cards (4.39.0, additive). v60 `meeting_brief_sent` (4.37.0).
- v58 `calendar_sources` + `calendar_events` + `calendar_event_id` on `audio_downloads`/`transcriptions` (4.34.0).
- v55-v57, v48-v51: see `migrations.py` (v50 `pipe_runs`, v51 `action_item_events`). v54 `transcript_versions` + `transcriptions.active_version_id` (ADR-044). v53 `mcp_actions` audit.
- v52 Gmail: `mail_accounts`/`mail_labels`/`mail_attachments` (no secret column), `transcriptions.mail_*`, unique partial index `idx_tx_mail_msg`.
- v47 **first non-additive migration**: rebuilds `categories` under `PRAGMA foreign_keys=OFF`; uniqueness among siblings, not global.
- v40-v46: `duplicate_of`, `ask_log`, `tg_threads` provenance, `chunks.context_prefix`, `transcriptions.title/description`, `categories.parent_id` + tags, `embedding_epochs`.

Key tables: `transcriptions` (central, all sources incl. `source_type='email'`), `segments`/speaker-map, `chunks` + embeddings (RAG), memory graph (`categories`/`entities`/`meeting_entities`/`action_items`/`entity_aliases`), `audio_downloads`, `segment_bookmarks`, `saved_searches`, `tg_monitored_chats`, `copilot_sessions`/`topics`/`events`.

## Windows specifics

- WASAPI recording via `pyaudiowpatch` (Linux/macOS: recording auto-disabled); per-app isolation via comtypes/pycaw (win32-only pins).
- FFmpeg in PATH (missing: YouTube disabled, rest works). `os.startfile()` for the QR PNG in telegram_login.
