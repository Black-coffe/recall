# services — watched folders (`watched_folders.py`, `watch_sync.py`)

last-verified: 2026-11-11 (watched-folders-fixes 4.44.1)

Part of `app/services/*`; hub — [services.md](services.md). User doc `docs/watched-folders.md`; no wiki note yet.
HTTP — `blueprints.md` § watch-folders; gate — `services-infra.md`; MCP — `root-processes.md`; UI — `frontend.md`.

## Tables (migration v63, `app/db/migrations.py:2438`, additive)
- `watched_folders(id, path, path_key UNIQUE, category_id, enrich, enabled, status new|ok|unavailable|error, last_error_code, last_scan_at, last_ok_at, pending, created_at, created_by ui|mcp)`.
- `watched_files(id, folder_id, rel_path, rel_key, size_bytes, mtime_ns, file_hash, probe_size, probe_mtime_ns, transcription_id, status, reason, missing_since, first_seen_at, seen_at, synced_at, UNIQUE(folder_id, rel_key))` + indexes on `transcription_id` and `(folder_id, file_hash)`.
- File `status` (`FILE_STATUSES`): `waiting|synced|linked|skipped|error|owner_deleted`; `reason`: `no_text|parse_error|too_large|cloud_only`. Keys are `os.path.normcase` computed in Python, never SQL.

## watched_folders.py (stdlib + sqlite3 + `import_roots`; no Flask/torch/`document_ingest`, so MCP and `approval_summaries` import it)
- `WatchError(code, **extra)`; codes `INVALID_ARGUMENT` (+`reason` body|path|not_a_folder|category|enrich|enabled|status), `PATH_NOT_ALLOWED`, `WATCH_FOLDER_OVERLAP` (+`conflict`).
- `plan_add(db, data)` validates without writing (path through `import_roots.resolve_allowed`, must be a dir, no equal/inside/containing watched folder, category exists, `enrich` bool); `add_folder(db, data, created_by=)` (UNIQUE race -> overlap).
- `list_folders` / `get_folder` (dict with `counts`: tracked, synced, linked, missing = synced with `missing_since`, waiting, skipped, cloud_only, errors, owner_deleted), `update_folder(..., category_id|enrich|enabled=UNSET)`, `remove_folder` -> `{records_kept}` (deletes tracking rows only), `list_files(status=, limit<=200, offset)` (`missing` is a virtual status), `record_state(db, tid)` (only a `synced` row marks a record; no table -> None).

## watch_sync.py (Flask-free; every function takes `db_path`)
- `sync_folder(db, folder_id, now=, retry_errors=)` returns counters (`new updated moved linked missing returned skipped errors waiting pending`) + `status` ok|removed|disabled|unavailable|stopped. Order: root gate (`PATH_NOT_ALLOWED` / `FOLDER_UNAVAILABLE` -> folder `unavailable`, nothing else touched) -> `_walk` -> liveness of records (`owner_deleted` both ways) -> cloud_only / too_large / settle gate (`probe_*` stable or mtime older than `WATCH_SETTLE_SECONDS`) -> cap `WATCH_MAX_FILES_PER_PASS` (rest `pending`) -> per file: hash; synced row -> `document_ingest.update_in_place(..., reenrich=True)`; else move detection by hash (`_follow` updates `file_path`, on rename `source_name` + `reembed.schedule_record_reembed`); else `_ingest_new` (`ingest_file(store=None, text_filter=None)`) -> absent rows get `missing_since` (copy-then-delete: a `linked` heir takes over).
- `_safe_sync` records a raised error on the folder (`error`/`SCAN_FAILED`); `sync_all` = enabled folders, one failure stops none.
- `WatchPoller(db)` (`DrivePoller` shape): `start/stop/is_alive/trigger(folder_id=None, retry_errors=False)/run_once`; interval `WATCH_POLL_MINUTES` read each loop; `WATCH_ENABLED=0` stops only the periodic poll, queued triggers still run. Started by `app.py _maybe_start_watch`, `extensions['watch_poller']`.
- Seams for tests: `_scandir`, `_stat`, `_hash_file`. Skipped names: `~$`, `.~lock.`, dot names/dirs, non-`ALLOWED_DOCUMENT_EXTENSIONS`, hidden/system attrs, symlinks/junctions; zero-byte files are present but never read.

## Settings (`app/core/settings.py`, group "Watched folders")
`WATCH_ENABLED`=1, `WATCH_POLL_MINUTES`=10, `WATCH_MAX_MB`=50, `WATCH_MAX_FILES_PER_PASS`=200, `WATCH_SETTLE_SECONDS`=120 (registry now 195 `Setting(` entries).

## Gotchas
- The folder is only read; new records point at the owner's file (`store=None`, no copy into `documents/`). Claude-on folders mask text (`_text_filter` -> `mail_parse.mask`, `watch_sync.py:176`, passed to `ingest_file`/`update_in_place`); Claude-off folders store it unmasked.
- With `enrich` off a new record is embed-only (`mail_sync._submit_embed`); no Claude call, and the record gets `mail_enrich=0` (`_mark_no_claude`, `:202`) so the archive backfill skips it. Migration v64 (`migrations.py:2496`, data only) set that mark on existing Drive records and on synced/owner_deleted records of Claude-off folders.
- Switching `enrich` on (`watched_folders.update_folder`, `:189`) sets synced rows `reason='remask'`, clears hash/size/mtime; the next pass re-reads them embed-only (`:401`), then clears the mark (`_set_mark(..., None)`, `:412`) so the backfill takes masked text.
- Case-only rename (same `rel_key`) updates `rel_path` (`:290`); a synced record also follows it (`_follow`: `file_path`, `source_name`).
- `linked` rows get `synced_at` (`:462`); a linked row whose record's `parsed_at` is newer than `synced_at` (or `first_seen_at`) is released to `waiting` (`:270-279`). Copies linked to rewritten text also go back to `waiting`.
- `last_error_code` values `FOLDER_UNAVAILABLE` and `SCAN_FAILED` are folder state, not keys of `error_codes.py`.
