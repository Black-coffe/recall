# services — `app/services/*` (hub)

last-verified: 2026-11-18 (4.51.0 pointers); 2026-11-12 (4.47.0 doc-visuals pointers; 4.45.1 rerank max_length, archive_grep seam note in services-retrieval); 2026-11-09 (4.42.0 google-* pointers; 4.41.0: `day_digest.py` + `privacy.filter_day` in services-calendar); 2026-11-02 (4.40.0 tg-deck-more: pipes-bot pointer); 2026-11-02 (4.39.0 pipes-bot pointers); 2026-10-28 (4.35.0: task_proposals in services-enrichment; `task_proposals` pipe in services-pipes-bot)

Business logic outside HTTP. The map is split into slices of ≤80 lines; this file is only an index.
Language (4.17.0): service code, comments, docstrings and logs are English (`.claude/rules/code-language.md`, guard
`tests/test_code_english.py`: Cyrillic in comments/docstrings/logger-call strings fails, quotes ≤60 chars exempt). User-facing
service texts go through `tr()` with uk/en entries in `app/core/i18n_catalog/svc_*.py`: `svc_boot`, `svc_embed`, `svc_llm`,
`svc_jobs` (4.20.0: generic job error texts), `svc_media`, `svc_pipes`, `svc_recording`, `svc_retrieval`, `svc_tasks`, `svc_taxonomy`, `svc_telegram` (keys `<area>.<topic>.<name>`;
modules auto-discovered by `i18n_catalog.load_modules()`, duplicate key → `ValueError`). Exempt: LLM prompts, parsing regexes, DB data.
Separate map files: [copilot.md](copilot.md), [recording.md](recording.md).

- [services-media.md](services-media.md) — transcription, YouTube, diarization, live, `vocabulary` (K1), audio dedup,
  TG link repair, `record_meta` (title/description); 4.27.0 pipeline: `transcription_run`, `transcript_ai`, `model_download`,
  `diagnostics`, `import_roots`; re-transcribe/versions; 4.47.0 document pictures: `doc_pictures`, `doc_vision`, `doc_visuals_pass` (v65 `doc_picture_cache`).
- [services-video-privacy.md](services-video-privacy.md) — video visual timeline (`video_frames/analysis/timeline`), `live_frames` (frames of a running recording, 4.30.0),
  `screen_secrets`, `privacy` (what does not go outside via MCP/pipes; `filter_chats` 4.31.0), `video_vision` (4.47.0 `model=`/`prompt=` kwargs, `tools/compare_video_vision.py`).
- [services-pipes-bot.md](services-pipes-bot.md) — scheduled pipes (`pipes*`), cards, `brief_actions` buttons,
  Bot API `tg_bot` (K4/K5); 4.31.0: `mcp_actions` daily summary pipe + chat/task undo buttons; 4.39.0: `task_deck` (frozen daily deck; 4.40.0 `extend` appends the next batch, `more` count), `miniapp` (initData trust + address check), `miniapp_setup`.
- [services-taxonomy.md](services-taxonomy.md) — `categories`: direction→project tree, tags, filters, `resolve_node`.
- [services-embeddings.md](services-embeddings.md) — `embeddings` (chunks, prefixes, epochs), `reembed`, `summaries`.
- [services-retrieval.md](services-retrieval.md) — `retrieval` (RRF, rewrite, explain, thread context), `archive_grep`,
  `reranker`, `rag` (Ask Archive), `query_rewrite`, `categorize`; 4.51.0 `comment_filters.live_target_clause` (stdlib-only, one rule hiding comments of a trashed/purged record; used by `comments`, `retrieval`, MCP `list_comments`).
- [services-enrichment.md](services-enrichment.md) — `enrichment`, `document_parser`, `text_polishing`, `research`,
  4.51.0 entity rollups skip trashed links (`recompute_entities_for_transcriptions`, CLI `recount-entities`),
  `commitments` (deadlines, digests, `apply_action`, 4.35.0 proposal status machine), `task_proposals` (4.35.0), `scope`; 4.47.0 `document_parser` tables/charts (`PARSER_VERSION=2`).
- [services-telegram.md](services-telegram.md) — `tg_threads`, `tg_chat_context`, `tg_tasks`, `tg_questions`, `telegram_chats` (journaled chat direction/enable changes, undo; 4.31.0).
- [services-mail.md](services-mail.md) — Gmail ingest (4.18.0): `mail_accounts` (keyring, `connect_account`), `mail_imap` (read-only),
  `mail_parse`, `mail_sync` (+`MailPoller`), `document_ingest` (shared `ingest_file`); 4.19.0: `connect_links`, `secret_shape`,
  `settings_secrets` (one-time local secret pages, MCP never sees a password/key); 4.42.0: `google_auth` (OAuth + keyring tokens),
  `google_gmail`, `google_calendar`, `google_drive` (+`DrivePoller`), `mail_accounts.auth_kind='google'`, migration v62.
- [services-calendar.md](services-calendar.md) — 4.34.0 (k6): `calendar_ics` (secret ICS sources in the keyring, allowlisted fetch, recurrence expansion,
  `CalendarPoller`), `calendar_bind` (recording<->event binding, attendee links `source='calendar'`, backfill CLI); 4.41.0 `day_digest` (Home "Today" card) + `privacy.filter_day`.
- [services-watch.md](services-watch.md) — 4.44.0 watched folders: `watched_folders` (CRUD, overlap rules), `watch_sync` (scan pass, `WatchPoller`), migration v63.
- [services-entities.md](services-entities.md) — `entity_dedup`, `tg_entities` (+morphology), `comments.link_entities`,
  `evals/graph_links`.
- [services-infra.md](services-infra.md) — `job_queue`, `sse_broker` (event ring), `env_file`, `error_codes`, approval gate, job `result`, monitoring, `local_llm`, `models`, `pricing`.
