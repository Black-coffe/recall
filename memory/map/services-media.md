# services — media, transcription, dedup

last-verified: 2026-11-13 (4.47.2 pictures_allow_claude); 2026-11-12 (4.47.0 doc-visuals: document pictures section; vocabulary/live_transcribe/record_meta/model_download trimmed); 2026-10-28 (wave2-recording-calls 4.36.0: transcription_run participants only); 2026-10-21 (mcp-pipeline 4.27.0 section re-read); 2026-10-20 (retranscribe/transcript_versions section and the `retention.py:85-88` cascade); rest 2026-10-16
Part of `app/services/*`; hub — [services.md](services.md).

## Transcription / media
- **transcription_service.py** — `ModernTranscriptionService`: `transcribe_file()`, `get_available_models()`,
  `get_system_stats()`; a wrapper over whisper_manager. *GPU lock during transcription.*
- **youtube_pytubefix.py** — `download_youtube_audio()` (DI: progress/log/db), quality→bitrate, error classifier, ffmpeg-post.
- **diarization_service.py** — pyannote: `diarize_audio()`, `diarize_recording()` (mic→"self", system→full),
  `assign_speakers_to_whisper_segments()`. *Model ~1.5GB lazy; HF_TOKEN required; AAC/M4A/MP4 are auto-converted
  to WAV. `SELF_LABEL='self'`, `UNKNOWN='SPEAKER_UNKNOWN'`.*
- **live_transcribe.py** — `LiveTranscribeWorker(..., db_path=None)`: PCM tail of the active session, small model, SSE segments (~8 s, mic-only, in memory);
  `_decode_options()` uses `vocabulary.decode_options_for('live', db_path)`, no `multilingual`.

## Pipeline services (4.27.0, mcp-pipeline; no migration; plan `docs/specs/mcp-pipeline/plan.md`)
- **transcription_run.py** — the pipeline both transcribe routes call. `TranscribeParams` (:75; `source` file|library|recording|youtube|path, `non_ui`, `actor`),
  `resolve(params) -> (filepath, source_name, meta)` :251 (`_resolve_path` :225 = `import_roots.resolve_allowed` + extension + `max_bytes`; recording not finalized -> `NOT_FINALIZED`; 4.36.0: recording/library-recording meta carries manifest `participants` (+ recording `description`), `run` links them via `recording/participants.link_to_transcription`, source `owner`),
  `run(params, resolved, *, job=None)` :287 (the old sync body; with a job sets `meta.stage/progress`, checks `is_cancelled()` between stages),
  `submit(params)` :683 -> `{job_id, created}` (`ASYNC_SOURCES` = library|recording|youtube|path; order: non-ui + `recording_active()` -> `RECORDING_ACTIVE`; queue -> 503;
  model not downloaded -> `MODEL_NOT_INSTALLED`; `_inflight[(source, ref)]` dedupe -> `created:false`; busy library row -> `ALREADY_RUNNING`), job kind `transcription` (batch executor),
  `_job` :738 re-checks the recording, result = `{transcription_id, source_type, source_name, language, model_used, processing_time, duplicate_of}`.
  `TranscribeError(code, status, message, sync_status=, payload=, sync_code=)` keeps the sync route's old statuses (`sync_body()`/`async_body()`).
- **transcript_ai.py** — `KINDS` polish|summarize|sentiment|translate|topics|enrich, `TARGET_LANGS` en|uk|ru; `cached(kind, tid, target_lang=, db_path)` (stored result, spends nothing),
  `run(kind, tid, ...)` :197 (bodies of the five Claude routes + enrichment), `submit()` :513 (cache hit -> `{cached:True}` no job; `enrich` while recording -> `RECORDING_ACTIVE`;
  missing key refused; live job for `(tid, kind, target_lang)` joined), job kind `transcript_ai` (batch executor). `TranscriptAIError(code, status, msg)`.
- **model_download.py** — `submit(name, actor=)` -> `{job_id, created}` (dedupe `find_active("model_download", model=name)`; unknown -> `UNKNOWN_MODEL`); faster backend
  downloads WITHOUT `_load_lock` (`whisper_manager_new.py:91/:85`), openai backend via `whisper_manager.download_model` (:589, under the lock). Slow executor.
- **diagnostics.py** — `build_package() -> bytes` (the zip moved out of `system.py`), `write_package(dest_dir="logs/diagnostics", keep=5)` (`<ts>.zip`, prunes the oldest), `DIAGNOSTIC_LOG_TAIL_LINES=500`.
- **import_roots.py** (stdlib) — `roots()` (`RECALL_IMPORT_ROOTS`, read per call), `resolve_allowed(path)` (raises `PathNotAllowed`; prefix siblings refused); `documents._import_roots()` delegates.

## Re-transcribe and versions (4.25.0, ADR-044, wiki `transcript-versions.md`)
- **transcript_versions.py** (sqlite3 + stdlib, no Flask; caller owns the commit) — snapshots behind the canonical `transcriptions` columns;
  `transcriptions.active_version_id` NULL = one implicit version (migration v54, `migrations.py:2206`). `write_back(conn, tid)` (refreshes the active row; creates the `is_original` row lazily),
  `insert_version`, `activate(conn, tid, vid)` (write_back, copy `_COPY_COLS` + replace `transcription_speaker_map`), `evict(conn, tid, keep=3, protect=())` (oldest, never the active or a `protect` id),
  `list_versions`, `get_version`, `delete_for`. Invariant: the active row is stale between switches, never read it as content.
- **retranscribe.py** — `submit(tid, *, model, language, diarize, db_path)` validates (order: queue -> NOT_FOUND -> NO_MEDIA -> MODEL_NOT_INSTALLED ->
  RECORDING_ACTIVE -> ALREADY_RUNNING) and queues a `retranscribe` job; `_inflight` = one job per record, `running_job_id(tid)`; `RetranscribeError(code, **extra)`.
  `_run` re-checks recording/media, diarizes when `source_type=='recording'` or `diarize is True` or the old segments had speakers, then ONE transaction
  `write_back -> insert_version -> activate -> evict(protect=(previous_main,))`, `reembed.schedule_record_reembed` after commit. A failure rolls back. Job `meta.stage`/`progress`.

## vocabulary.py (K1, only reads the graph `mode=ro`, no torch)
A dictionary of "hard" names for faster-whisper.
- `build_hard_names(db_path, limit=60)` → person/project/org names (meeting rank × error aliases × boost); `hard_names()` — cache TTL 3600 s per DB path (graph failure → `[]`, cached); `clear_cache()`.
  `phonetic_keys`/`same_name`/`is_error_alias`: a case form, translation, transliteration uk/ru/en is NOT an error.
- `decode_options_for(source_kind, db_path)` (`file|recording|telegram|live|youtube`, else `ValueError`): youtube → `{}`; otherwise `{<mode>: names}` + `multilingual: True` (not live).
- Env: `RECALL_VOCAB_MODE` (`off|hotwords|initial_prompt`, default `hotwords`), `WHISPER_MULTILINGUAL` (default `1`). CLI `python -m app.services.vocabulary show [--db]` / `check-error-pairs <json>`.
  Truncation is `whisper_manager_new._decode_kwargs`. Measurement: `tools/measure_vocabulary.py`.
- **retention.py** `purge_soft_deleted` (:66-90) also deletes the record's `transcript_versions` rows (:85) beside the speaker map.

4.26.0 provenance (migration v55, `migrations.py:2234`, TEXT columns, NULL = owner, `'mcp'` = agent): `comments.confirmed_at` (agent comment boost 0.0 until confirmed: `comments.kind_weight` :150; `retrieval` skips unconfirmed agent comments in attached comments :1050), `transcription_speaker_map.source`, `categories.created_source` (`categories.create_category(created_source=)` :583), `transcriptions.meta_source` (`record_meta.update_meta(meta_source=)` :87, written only on a real change). `commitments.apply_action(dedupe=)` :1425 / `undo_action(only_source=)` :1458. `retranscribe.submit(allow_evict=)`, `precheck`, `would_evict` :105; `transcript_versions.evict_candidate` :178.

## Dedup and repair
- **dedup_audio.py** — `hash_for(source_type, text)` (sha256 of the normalized text; only `file|youtube|recording`),
  `find_original(conn, hash, exclude_id=None)`, `mark_duplicates(db_path, dry_run=False)` (writes by default; CLI `python -m app.services.dedup_audio mark --dry-run`).
  *A duplicate is NOT deleted: `transcriptions.duplicate_of` (v40, `migrations.py:1591`) → the original; no chunks/embeddings; ingest sets it before the INSERT
  (enrichment `skipped_duplicate`). `retrieval.search` (vector and FTS) filters `duplicate_of IS NULL`; `enrichment` skips such records.*
- **telegram_link_repair.py** — `clear_bogus_private_links(db_path, dry_run=False)`: clears the `tg_link` invented for private chats (`tg_chat_id > 0`). CLI `... clear-bogus-links --dry-run`.

## Record title and description
- **record_meta.py** (stdlib + `app.db.connection` — safe from the stdio-MCP) — `TITLE_MAX=200`, `DESCRIPTION_MAX=4000`;
  `normalize_title/description` (empty→`None`; non-string/too long→`ValueError`), `display_name(row)` (`title` → `source_name` → "Record #id"),
  `update_meta(conn, tid, *, title=UNSET, description=UNSET)` (`changed=False` → no UPDATE), `after_meta_update(...)` → lazy `reembed.schedule_record_reembed`.
  `source_name` is provenance, NOT overwritten. Consumers: `PATCH /api/history/<id>`, `PATCH /api/audio/downloads/<id>`, `/api/transcribe`, `/api/documents/upload`, `embeddings._load_prefix_meta`, `mcp_server.py`, comments.

## Document pictures (4.47.0, doc-visuals; migration v65 `migrations.py:2520`; wiki `video-timeline-and-screen-secrets.md`)
Descriptions of PDF/PPTX pictures appended to the page's block; tables/charts in `document_parser` (`PARSER_VERSION=2`, `services-enrichment.md`).
- **doc_pictures.py** (no DB/network/settings) — `extract(path, *, min_px=150, max_per_doc=40, repeat_pages=3) -> {pictures, stats}`, never raises (`error:True` in stats);
  `Picture(page 1-based, kind pptx_image|pdf_page, image_hash, png, width, height, title, context)`. PPTX: each picture shape (groups walked), hash = sha256 of the embedded bytes.
  PDF: the WHOLE rendered page (`MAX_SIDE_PX=2000`, hash of pixels) when it has an unrepeated image >= `min_px` or vector drawings outside `find_tables` boxes cover >= `MIN_DRAWING_SHARE=0.05`.
  A picture on >= `repeat_pages` pages is `repeated`; `max_per_doc` counts different hashes (`over_budget`).
- **doc_vision.py** — `describe(pictures, *, db_path, allow_claude, text_filter=None, recording_probe=None) -> {descriptions{hash: md}, stats}`, never raises; `cached(db_path, hashes)`, `estimate_cost(n)` (upper bound, `pricing`).
  Order: cache (`doc_picture_cache`, masked text only, pending/failed not stored) -> OCR + `screen_secrets.scan_all` + `redact` BEFORE any backend -> Claude (`allow_claude` and `DOC_VISION_BACKEND=auto` and key; 4 threads) -> local VL.
  A picture with no OCR, or a secret with no box, never goes to Claude. Local is skipped while recording (probe raising = recording) and stays `pending`. Calls go through `video_vision.describe_frame(model=, prompt=, max_tokens=1024, keep_lines=True)`.
- **document_ingest.describe_visuals(parsed, path, *, db_path, allow_claude, text_filter, recording_probe)** (`document_ingest.py:90`) — callers: `ingest_file` (`allow_claude=visual_claude` else `enrich`), `update_in_place` (before the compare), `documents.py:150`, `telegram.parse_doc_media` (live ingest: `allow_claude=telegram.pictures_allow_claude(db_path, chat_id)`, 4.47.2).
- **doc_visuals_pass.py** — `_allow_claude(db_path, row)` (:122) = `mail_enrich != 0` and, for `source_type='telegram'`, `telegram.pictures_allow_claude(db_path, row['tg_chat_id'])` (private chat/direction stays local); one-off over the archive: `python -m app.services.doc_visuals_pass run [--dry-run|--yes] [--limit N] [--kind document|telegram|all] [--db]`; exit 2 = refused/stopped for a recording (probe `GET /api/recordings/active`).
- Settings `DOC_VISION_BACKEND|MODEL_CLAUDE (claude-haiku-5-5)|MIN_PX|MAX_PER_DOC|REPEAT_PAGES` (`settings.py:416-430`, `.env.example:319-331`).
