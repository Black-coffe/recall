# root-processes — telegram_*, mcp_server.py

last-verified: 2026-11-18 (4.51.0: list_comments only); 2026-11-12 (4.46.0: search_archive queries/exclude_chunk_ids); 2026-11-09 (4.41.0: list_calendar_events on shared filter_events only); 2026-11-02 (telegram_listener/login/common and mcp_server.py re-checked against code: symbol line numbers, tool count 98 = 19 direct-DB + 79 proxy; mcp_server.py is 5190+ lines, trust names if lines drift)

## telegram_listener.py
**Purpose:** a standalone process. Telethon MTProto, listens to monitored chats, pulls media, POSTs to Flask `/api/telegram/ingest`;
a control API (localhost, port `TELEGRAM_CONTROL_PORT`, default 5051 :129) for Flask. `.env` is loaded by explicit path next to the script (:102).
**Entry points:** `run_listener(cfg)` :872; `_start_control_api` :787 — `GET /status` :815, `GET /dialogs` :817,
`POST /repair` :826, `POST /backfill` :845 (token `X-Telegram-Token` checked :798). `_ingest_message` :362, `_catchup` :672
(state in a file, `_catchup_state_load/save` :656/:664), `_backfill_task` :498, `_ctl_repair` :551.
`/dialogs` (`_ctl_dialogs` :470) rows carry `_identity_fields(ent)` :454: `first_name/last_name/phone/bot/deleted` (None for groups/channels).
Reliable delivery: `_post_ingest_reliable` :282 + dead-letter (`_deadletter_append` :271, `_replay_deadletter` :312).
CLI (`main` :1070): `list | enable <id> | disable <id> | status` (`cmd_list` :975, `cmd_toggle` :1002, `cmd_status` :1053).
**Gotchas:** a separate process with inherited stdout/stderr. Asyncio in one thread — control handlers go through
`run_coroutine_threadsafe`. Dedup by (chat_id,message_id) on the Flask side (real-time/backfill overlap is safe). A Telethon
session cannot be opened by two clients — Flask goes through HTTP only. The startup log line (:863) lists only status/dialogs/backfill,
not /repair; the comment block at :418 also omits /repair and calls backfill "Phase 17D".

## telegram_login.py / telegram_common.py
`telegram_login.py`: one-time interactive QR login -> `telegram.session` (name from `TELEGRAM_SESSION`, default `telegram`, :132).
2FA is completed low-level via `compute_check` (:43; `client.sign_in(password=)` raises after QR login); needs a REAL console (`input` :89).
The QR PNG holds a token and is removed (:95); Windows-only `os.startfile()` :73. `_load_env` :34, `run` :52, `main` :111.
`telegram_common.py`: `CONTROL_TOKEN_HEADER = "X-Telegram-Token"` :19 (also read by `audit_hooks`), `control_token()` :23
(file created `O_CREAT|O_EXCL|O_WRONLY`, 0o600, :32 — first process creates, the rest read). Used by the listener (:261, :352, :790) and Flask.

## mcp_server.py
**Purpose:** a separate MCP process (stdio by default), Claude Code/Desktop's bridge to Recall. Full control of the UI function under
the R/W/D model (ADR-042; ADR-051 recording exceptions; ADR-052 cap 100). `mailbox`/`settings` never carry a secret (one-time connect link).
**Count: 100 tools = 60 R + 40 write (23 W + 17 D)** (4.44.0 adds `list_watched_folders` R and `watched_folder` D, proxies to `/api/settings/watch-folders` (`mcp_server.py:3783`); `get_transcript` carries a `watched_file` block from `_watched_file_of` :2077; logic `services-watch.md`; counts below this line predate it). 19 read SQLite directly (`_ABOUT_DIRECT_DB` :4992, includes `list_calendar_events`), 79 proxy
(`_ABOUT_PROXY` :4999; incl. `get_meeting_brief` :2038 -> `GET /api/meeting-brief`, `live_missed` :3398 -> `POST /api/copilot/live-missed`;
both class R, `_fit_brief` :2019 trims people over `max_tokens`) app.py through `_api()` :232
(`RECALL_API_URL`, default `http://127.0.0.1:5050`); a proxy without app.py answers `APP_UNREACHABLE`. `about()` :5029 and
`recall://about` take the count and write list from the FastMCP registry (`_registered_tool_names()` :5021). The number is pinned once,
against PRODUCT/CLAUDE/CLAUDE.vulyk/MCP_SETUP, in `tests/test_tool_count_docs.py`; feature tests no longer hardcode it.
**Write families** (`_TOOL_CLASS` limits family; D in brackets): recording `recording`, `copilot` [`recording_stop`, `recording_cancel_own`];
transcripts `transcribe`, `retranscribe`, `transcript`, `activate_transcript_version`, `audio_item`, `bookmark`, `video_analyze`
[`transcript_delete`, `enrich_backfill`]; intake `audio_download`, `mailbox`, `telegram` [`document_import_folder`, `document_reparse`,
`mailbox_backfill`, `mailbox_label_enrich`, `mailbox_disconnect`, `telegram_enable_chat`, `telegram_backfill`]; paid `document_ingest`,
`pipes`, `transcript_ai`; taxonomy `taxonomy` [`taxonomy_merge`, `taxonomy_delete`]; speakers `speaker` [`speaker_merge`, `speaker_delete`];
tasks `task` :3826 (actions `done|cancelled|open|postpone|undo|approve|reject|edit`, `_TASK_ACTIONS` :3777; approve/reject up to 5 `item_ids`);
`list_action_items` :1734 status in `_LIST_TASK_STATUSES` :1729, default `open`, `proposed` = the queue in batch order and never marks shown,
`legacy` only when named; comments `comment`; system `settings`, `job_cancel` [`settings_remove_anthropic_key`]; models `models`;
diagnostics `system_diagnostics`. W action tools dispatch on `action` (`INVALID_ACTION` otherwise, `_bad_action` :3792) via `_w_call` :3787; bulk ids <= 5 (`BULK_LIMIT`).
**Registry:** `_TOOL_CLASS` :522, one entry per tool `{class R|W|D, provenance_kind, open_world, limits (None iff R), args_allow}`;
`PROVENANCE_KINDS` :513; `_derive` :699 -> `ToolAnnotations` + `_meta` (`recall/class`, `recall/provenance_kind`; D adds
`anthropic/requiresUserInteraction`). `@_tool` :720 raises `KeyError` for a function with no entry and registers only when `_registers(name)`
:711. **Profiles** (at import): `RECALL_MCP_PROFILE` `full` (default) | `read` (R + `_READ_PROFILE_EXTRA={"video_analyze"}` :696; unknown
value -> `read`, `_read_profile` :167); `RECALL_MCP_READONLY=1` (`_WRITE_DISABLED` :160) registers no W/D tool.
**Write path:** `_api(..., write=True)` sends `X-Recall-Actor: mcp` + `X-Recall-Tool`, stored by app.py as claimed labels in `mcp_actions`
(`services-infra.md`). W ceiling `_w_ceiling` :216 over `_W_WINDOWS` :213 (per family, in-process) -> 429 `RATE_CEILING` with
`retry_after_sec`: a loop guard, not shared between MCP processes. D tools go through `_gated` :3706 (sets `_CURRENT_TOOL`, longer
timeout, adds the dialog hint to `APPROVAL_DENIED|APPROVAL_UNAVAILABLE|APPROVAL_PENDING|RECORDING_ACTIVE|RATE_CEILING`); the dialog itself
is app.py's (`approval_gate`, 45 s timeout = denial). Jobs: `_with_job` :2576 adds `job` for `wait_seconds` 0..25.
**Middleware** (FastMCP instance :503, outermost first): `_SecretGuardMiddleware` :450 (`secret_shape.find_secret_args(strict=class != "R")`
-> `SECRET_IN_ARGUMENT`, names only), `_ErrorEnvelopeMiddleware` :471 (exception -> `INTERNAL_ERROR`, pydantic -> `INVALID_ARGUMENT`),
optional `_CallLogMiddleware` :393 (`RECALL_MCP_DEBUG_LOG=1` -> `logs/mcp_calls.log`, START/OK/EXC with response size).
**Error envelope:** `_err()` :183 -> `{ok:False, error_code, error, hint?, status_code?}`; `_handle_resp` :276 maps >=400 via
`error_codes.code_for_status` (a non-JSON body is not passed through); `_as_envelope` :195 keeps server keys. Table: `app/core/error_codes.py`.
**Prompt (4.33.0):** `post_digest(pipe="weekly-digest")` :4679, `mcp.prompt` only `if _registers("pipes")` :4696 (full profile). Not a tool, runs
nothing: returns text telling the model to call `pipes(run)` then poll `get_job_status`. Guard `tests/test_mcp_prompts.py`.
**Calendar (4.34.0):** `list_calendar_events(start, end, limit)` :1945 (R, direct DB via `calendar_ics.events_between`, never reads the secret;
default window -24 h..+7 d, limit <=200; private/stop-word events -> `hidden` via the shared `privacy.filter_events` (:1985; the Home day digest uses the same rules, `services-calendar.md`); privacy failure hides all (`privacy_check_failed:true`); missing tables -> `UNAVAILABLE`).
`_calendar_event_of(conn, tid)` :2063 adds `calendar_event` to `get_transcript` (:1180). Connecting is not a tool (Settings page / connect-link).
**Resources:** `recall://about` :5028, `recall://transcript/{id}` :5163 (full raw text, no budget), `recall://entity/{id}` :5174.
**Token budget:** chars/3 estimate (no tokenizer: a model load hangs stdio), `DEFAULT_MAX_TOKENS=40000` :742, `max_tokens<=0` = no limit.
`get_transcript` :1180 -> `_fit_transcript` :1283 (metadata always, one text `polished|raw`, then thread, then segments; page with
`budget.next_offset`/`segments_next`); `search_archive` :1013 -> `_fit_chunks` (overflow -> text-free `locators`); `queries=` (extra phrasings) -> repeated `alt`, `exclude_chunk_ids=` -> `exclude=a,b,c` on `/api/memory/search` (:1073-1076); recipe "Search until sufficient" in `skills/recall/SKILL.md:75`.
**Notable tools:** `grep_archive` :1460 (literal/regex over `chunks`, screen chunks hidden); `ask_archive` :2226 (PAID, `channel="mcp"` ->
`ask_log`, `project=`); `wait_for` :2614 (long poll `GET /api/automation/events`; pass `next` back verbatim). Live tools resolve the session
with `_resolve_live_session` :3038 (`AMBIGUOUS_SESSION` when >1); recording tools use `_live_or_given` :4723; `recording(start)` :4757 always
raises the owner's toast first (`NOTIFY_UNAVAILABLE` -> nothing starts), clamped (default 180 min, max 240); an owner session answers `OWNER_SESSION`.
Visual tools go through `_visual_refusal` :2651 (`RECALL_MCP_VISUAL` images|text|off, private directions, stop words).
**Client side (4.33.0):** skills `skills/recall`, `recall-record`, `recall-record-stop`, `recall-transcribe`, `recall-digest`, `recall-video`
(copied into `~/.claude/skills/`); registrations and hook recipes in `docs/MCP_SETUP.md`, `docs/recipes/hooks.md`.
**Env:** `RECALL_API_URL`, `RECALL_MCP_PROFILE`, `RECALL_MCP_READONLY`, `RECALL_MCP_KEY` (http only), `RECALL_MCP_DEBUG_LOG`,
`RECALL_MCP_VISUAL`, `RECALL_PRIVATE_CATEGORIES`, `RECALL_PRIVATE_WORDS_FILE`; `.env` from the script's directory. MCP surface is English (`_set_process_lang()` :109).
**Gotchas:** ML imports are lazy (a torch/e5 load times out the stdio health check); `error_codes`, `secret_shape` and `comment_filters` are stdlib-only for the
same reason. `list_comments` (`:942`) imports `comment_filters.live_target_clause` lazily (`:973`) so comments of a trashed/purged record stay hidden. `--transport http` = 127.0.0.1:5060 (`--port` / `MCP_PORT`; `main` :5181) with Bearer `RECALL_MCP_KEY` (refused without a key).
`_safe_original_path()` :880 is the anti-traversal check for `get_original_file` :1357.
