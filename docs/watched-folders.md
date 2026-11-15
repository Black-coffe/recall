# Watched folders

A watched folder is a local directory on the Recall machine that Recall keeps in step with the
archive. You name the folder once and pick a direction for it; from then on Recall reads every
supported document in it, subfolders included, and keeps the archive current as files are added,
changed, renamed, moved or removed. Nothing has to be imported by hand again.

Built by the spec `watched-folders` (schema v63, `app/services/watched_folders.py`,
`app/services/watch_sync.py`, routes under `/api/settings/watch-folders`).

## Recall only reads the folder

Recall never writes, renames, moves or deletes anything inside a watched folder. The record of a
watched file points at your file where it is (`file_path`); no copy goes into Recall's own
`documents/` folder. Deleting a record in Recall, emptying the trash or removing the folder from
watch leaves every file on disk as it was.

With the Claude switch off, the text of a watched file is stored as parsed, **unmasked**, like a
manual upload: it never leaves the machine. With the switch on, passwords and tokens are masked with
the same mask as mail and Drive before the text is stored and sent to Claude, so a search for the
secret itself finds nothing in such a document. Records already in the archive are not re-masked; the
next change of the file stores it masked.

## What is tracked

- Documents only, by extension: `pdf`, `docx`, `md`, `markdown`, `txt`, `pptx`, `xlsx`, `csv` and the
  images `png`, `jpg`, `jpeg`, `tif`, `tiff`, `bmp`, `webp` (OCR). This is the document-import set.
- Every subfolder, recursively.
- No audio and no video: such files are ignored, as is every other extension (`.tmp`, `.partial`,
  `.crdownload` among them).
- Never read: names starting with `~$`, `.~lock.` or `.`, folders whose name starts with `.`, Windows
  hidden or system files, zero-byte files, symbolic links and junctions.

A new file becomes a document record in the folder's direction and is embedded for search and RAG.
A changed file rewrites its own record in place: the same id, so comments, bookmarks, tasks, the
title and the direction stay with it.

## Adding a folder

- **In Recall:** Settings → Watched folders → add a folder, with the path, a direction (optional) and
  the Claude switch.
- **From Claude:** the MCP tool `watched_folder(action="add", path=..., category_id=..., enrich=...)`.
  `list_watched_folders` shows the folders, their status and counts, the allowed roots and the
  limits (never file names or text).

A folder can be watched only inside `RECALL_IMPORT_ROOTS`, the folders you allowed for import. A path
outside them is refused with `PATH_NOT_ALLOWED`; a folder equal to, inside, or containing a watched
folder is refused with `WATCH_FOLDER_OVERLAP` (the answer names the other folder), so no file has two
owners.

Adding a folder is approval-gated for **every** caller, the Recall UI included: Recall raises a
native Windows dialog and adds nothing until you press "Yes". The dialog shows the folder path as
Recall resolved it, the direction (or "no direction"), that subfolders are included and the folder is
read continuously, and the Claude line: off (search only, no paid enrichment) or on (every new and
changed file goes to paid Claude enrichment). While a call is being recorded an agent's add or remove
is refused with `RECORDING_ACTIVE`; try again after the call.

The first pass of a new folder starts by itself right after it is added.

## Pausing, removing and "sync now"

- **Pause** (Recall UI only): the folder is skipped by the poller. Nothing is marked missing while it
  is paused; turning it back on starts a pass at once. No dialog.
- **Remove** (Recall UI or `watched_folder(action="remove", folder_id=...)`): approval-gated for every
  caller. The dialog shows the path and how many records the folder brought, with "records stay in
  the archive, files are not touched". Removal deletes only Recall's own tracking rows: every record
  stays in the archive as an ordinary document and loses the "original missing" mark with its row.
- **Sync now** (Recall UI only): queues a pass over the folder at once, outside the poll interval,
  and retries the files that failed to parse. With more files waiting than the per-pass cap, each
  "sync now" reads the next batch.
- **Direction** (Recall UI only): applies to files read afterwards; existing records keep the
  direction they have, since you may have re-filed them.

Pause, direction, the Claude switch and "sync now" are not MCP actions: Claude can only list, add
and remove.

## The Claude switch

Off by default. With it off, no file of the folder reaches Claude, on creation or on change: the text
is parsed, embedded and searchable, and that is all (no summary, no tasks, no table descriptions, no
Anthropic call of any kind). Its records, live or in the trash, carry the "no Claude" mark, so the archive-wide enrichment
backfill skips them too; a manual pass on one record ("Re-read document", or the enrich endpoint
with `force`) still works. Turning the switch on calls no Claude: the next pass re-reads each file
of the folder through the mask (embed only) and only then clears its mark, so the next change of a
file, or a backfill, enriches it with masked text. Turning the switch off sets the mark again.

With it on, each new or changed file also goes through the same paid Claude chain the folder import
uses (table descriptions and enrichment: summary, tasks, people). A change whose parsed text is
identical to the stored text calls nothing.

The switch can be turned on for an existing folder only in the Recall UI. Claude can ask for it only
when it adds the folder, and the approval dialog states it. In a folder with Claude off, a changed
file leaves any summary or tasks from an earlier manual Claude pass as they were; "Re-read document"
on the record refreshes them.

## Settings

All five live in `.env` (group "Watched folders"). Recall reads them on every pass, not once at
start-up.

| Setting | Default | What it changes |
|---|---|---|
| `WATCH_ENABLED` | `1` | `0` stops only the periodic poll. The poller still runs, "sync now" and the first pass of a new folder still work, folders and records stay. |
| `WATCH_POLL_MINUTES` | `10` | Minutes between passes over every enabled folder: how soon a new, changed, moved or vanished file is noticed. |
| `WATCH_MAX_MB` | `50` | Largest file that is read. A heavier file is not opened; it is listed as skipped with the reason `too_large`. |
| `WATCH_MAX_FILES_PER_PASS` | `200` | At most this many new or changed files are read per folder per pass. The rest are counted as pending in the folder row and read on the next pass or "sync now". At the defaults a big first pass reads up to 1,200 files an hour. |
| `WATCH_SETTLE_SECONDS` | `120` | A new or changed file is read once its modification time is at least this old, or once its size and modification time did not change for one pass. A file saved a moment ago is read on the second pass. |

## Where "original missing" shows

A file that disappears from a folder keeps its record in the archive and in search; the record gets
an "original missing" mark with the date. It shows on the record page as a notice, in the folder row
of Settings as a count with the list of affected files, and in MCP `get_transcript` as the
`watched_file` block (`folder_path`, `rel_path`, `original_missing`, `missing_since`). The mark clears
when the file is seen again.

## Edge cases

| Case | What Recall does |
|---|---|
| File changed | Noticed by size or modification time, confirmed by a SHA-256 hash of the bytes. The same record is rewritten in place (same id; title, description, direction, comments, bookmarks and tasks stay) and re-embedded. Same bytes with a new timestamp: only the stored size and time are refreshed. |
| File renamed or moved inside the folder | Recognised by the hash: the new path takes over the record of the vanished one. `file_path` follows; on a rename the record's file name follows too and its chunks are re-embedded. A title you set is not changed. A file renamed **and** edited between two passes is a new record; the old one is marked "original missing" (a duplicate you can delete). |
| File moved to another watched folder | Not followed. The old folder marks the record "original missing"; the new folder links the file to that same record (no second record). |
| File deleted | The record stays in the archive and in search, marked "original missing" with the date. Nothing is deleted. |
| File returned | The mark clears on the next pass; a changed file is updated in place as usual. |
| Folder or drive offline | The folder gets status `unavailable` (`FOLDER_UNAVAILABLE`) and the pass touches nothing: no file is marked missing. An unreadable subfolder is skipped the same way: its files stay as they were. |
| Folder no longer inside `RECALL_IMPORT_ROOTS` | Status `unavailable` (`PATH_NOT_ALLOWED`); the pass touches nothing until the folder is allowed again. |
| File still being written or locked | Not read until it settles (see `WATCH_SETTLE_SECONDS`). A file that cannot be opened (locked by an editor, mid-copy) waits for the next pass with status `waiting`. |
| Temp and lock files | Never read: `~$*`, `.~lock.*`, names starting with `.`, hidden or system files, zero-byte files and unsupported extensions. |
| File over the size cap | Not opened; listed as skipped with the reason `too_large`. A file that already has a record keeps it and is not re-read while it is over the cap. |
| More files than the per-pass cap | The first `WATCH_MAX_FILES_PER_PASS` are read; the rest are counted as pending in the folder row and read on later passes or with "sync now". Missing and returned marks are never limited by the cap. |
| File with no extractable text | Listed as skipped with the reason `no_text`; no record. If a file that had a record loses its text, the old text and chunks stay. |
| File that fails to parse | Listed as an error (`parse_error`); retried when the file changes or on "sync now", not on every poll. |
| File already in the archive | The archive deduplicates by content: the file is linked to the existing record and creates no second one. A later change of such a linked file creates the file's own new record; the other record is not rewritten. A record whose `file_path` is this very file is adopted and updated in place. |
| Copy of a tracked file | Both paths present is not a move: the copy is linked to the existing record and creates nothing. If the original is then deleted, the copy takes over the record. If the original changes (or its record is re-read by hand), the copy gets its own record with its own text on the next pass. |
| Rename that only changes case | `t-renamed.csv` to `T-Renamed.CSV` keeps the record and updates its name. |
| Record deleted by you in Recall | Remembered (`owner_deleted`): the file is not read again while its content is unchanged. Restoring the record from the trash resumes tracking; changing the file creates a new record. |
| Folder removed from watch | Only the tracking rows go. Every record stays as an ordinary document; files on disk are not touched. |
| Overlapping folders | Refused at add time with `WATCH_FOLDER_OVERLAP`, naming the folder it overlaps. |
| Online-only cloud files | A file a cloud client keeps online-only (OneDrive Files On-Demand, Drive for Desktop streaming) is never opened, so nothing is downloaded: it is listed as skipped (`cloud_only`) and counted in the folder row. Once you make it available offline, the next pass reads it. A file that already has a record and turns online-only keeps its record and is not re-read. |
| Recall restart | The folders and every file's state live in the database, so nothing is lost. The poller starts with Recall and, with `WATCH_ENABLED` on, runs a pass at once; pending files and the missing marks carry over. |

## Example

You allow `D:\Docs` in `RECALL_IMPORT_ROOTS`, then add `D:\Docs\Contracts` with the direction
"Contracts" and Claude off. Recall reads `D:\Docs\Contracts\2026\lease.pdf` on its first pass. You
rename it to `lease-signed.pdf`: the same record follows the new name. You move it to an external drive
that is later unplugged: the record stays searchable and shows "original missing" until the file is
back.
