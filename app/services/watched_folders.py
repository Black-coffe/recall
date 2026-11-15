"""Registry of watched local folders (watched-folders, plan C2).

Stdlib + sqlite3 + `import_roots` only: no Flask, torch or `document_ingest`, so the approval
summaries and the MCP process may import it. Nothing here walks, hashes or ingests a file; this
module only remembers which folders are watched and answers questions about the tracked files.

Paths are compared through `os.path.normcase` keys computed in Python (`path_key`, `rel_key`),
never in SQL, so a Cyrillic folder name in another letter case is the same folder.
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

from app.services import import_roots

#: Sentinel for "leave this field as it is" in `update_folder`.
UNSET = object()

FILE_STATUSES = ("waiting", "synced", "linked", "skipped", "error", "owner_deleted")

_FOLDER_COLS = ("id", "path", "category_id", "enrich", "enabled", "status", "last_error_code",
                "last_scan_at", "last_ok_at", "pending", "created_at")


class WatchError(Exception):
    """A refused folder operation: `.code` is an `error_codes` key, `.extra` its details."""

    def __init__(self, code: str, **extra):
        super().__init__(code)
        self.code = code
        self.extra = extra


def _connect(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(db_path, timeout=30)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _inside(child_key: str, parent_key: str) -> bool:
    return child_key.startswith(parent_key.rstrip(os.sep) + os.sep)


def _check_category(conn: sqlite3.Connection, category_id):
    if category_id is None:
        return None
    if not isinstance(category_id, int) or isinstance(category_id, bool):
        raise WatchError("INVALID_ARGUMENT", reason="category")
    row = conn.execute("SELECT id FROM categories WHERE id = ?", (category_id,)).fetchone()
    if row is None:
        raise WatchError("INVALID_ARGUMENT", reason="category")
    return category_id


def _plan(conn: sqlite3.Connection, data) -> dict:
    if not isinstance(data, dict):
        raise WatchError("INVALID_ARGUMENT", reason="body")
    raw = data.get("path")
    if not isinstance(raw, str) or not raw.strip():
        raise WatchError("INVALID_ARGUMENT", reason="path")
    try:
        path = import_roots.resolve_allowed(raw.strip())
    except import_roots.PathNotAllowed:
        raise WatchError("PATH_NOT_ALLOWED") from None
    if not os.path.isdir(path):
        raise WatchError("INVALID_ARGUMENT", reason="not_a_folder")
    key = os.path.normcase(path)
    for other_path, other_key in conn.execute("SELECT path, path_key FROM watched_folders ORDER BY id"):
        if key == other_key or _inside(key, other_key) or _inside(other_key, key):
            raise WatchError("WATCH_FOLDER_OVERLAP", conflict=other_path)
    category_id = _check_category(conn, data.get("category_id"))
    enrich = data.get("enrich", False)
    if not isinstance(enrich, bool):
        raise WatchError("INVALID_ARGUMENT", reason="enrich")
    return {"path": path, "path_key": key, "category_id": category_id, "enrich": enrich}


def plan_add(db_path: str, data) -> dict:
    """Validate an add request without writing: `{path, path_key, category_id, enrich}` or `WatchError`."""
    conn = _connect(db_path)
    try:
        return _plan(conn, data)
    finally:
        conn.close()


def _counts(conn: sqlite3.Connection, folder_id: int) -> dict:
    counts = {"tracked": 0, "synced": 0, "linked": 0, "missing": 0, "waiting": 0, "skipped": 0,
              "cloud_only": 0, "errors": 0, "owner_deleted": 0}
    rows = conn.execute(
        "SELECT status, reason, missing_since IS NOT NULL, COUNT(*) FROM watched_files "
        "WHERE folder_id = ? GROUP BY status, reason, missing_since IS NOT NULL", (folder_id,))
    for status, reason, missing, n in rows:
        counts["tracked"] += n
        if status == "error":
            counts["errors"] += n
        elif status in counts:
            counts[status] += n
        if status == "synced" and missing:
            counts["missing"] += n
        if status == "skipped" and reason == "cloud_only":
            counts["cloud_only"] += n
    return counts


def _folder_dict(conn: sqlite3.Connection, row) -> dict:
    folder = dict(zip(_FOLDER_COLS, row))
    folder["enrich"] = bool(folder["enrich"])
    folder["enabled"] = bool(folder["enabled"])
    folder["counts"] = _counts(conn, folder["id"])
    return folder


def _get(conn: sqlite3.Connection, folder_id) -> dict | None:
    row = conn.execute(f"SELECT {', '.join(_FOLDER_COLS)} FROM watched_folders WHERE id = ?",
                       (folder_id,)).fetchone()
    return _folder_dict(conn, row) if row else None


def add_folder(db_path: str, data, *, created_by: str) -> dict:
    """Validate (as `plan_add`) and store a watched folder; returns the folder dict."""
    conn = _connect(db_path)
    try:
        plan = _plan(conn, data)
        try:
            cur = conn.execute(
                "INSERT INTO watched_folders (path, path_key, category_id, enrich, enabled, status, "
                "created_at, created_by) VALUES (?, ?, ?, ?, 1, 'new', ?, ?)",
                (plan["path"], plan["path_key"], plan["category_id"], int(plan["enrich"]), _now(),
                 created_by))
        except sqlite3.IntegrityError:
            # a concurrent add of the same folder won the UNIQUE(path_key) race
            conn.rollback()
            raise WatchError("WATCH_FOLDER_OVERLAP", conflict=plan["path"]) from None
        conn.commit()
        return _get(conn, cur.lastrowid)
    finally:
        conn.close()


def list_folders(db_path: str) -> list[dict]:
    conn = _connect(db_path)
    try:
        rows = conn.execute(f"SELECT {', '.join(_FOLDER_COLS)} FROM watched_folders ORDER BY id").fetchall()
        return [_folder_dict(conn, r) for r in rows]
    finally:
        conn.close()


def get_folder(db_path: str, folder_id) -> dict | None:
    conn = _connect(db_path)
    try:
        return _get(conn, folder_id)
    finally:
        conn.close()


def update_folder(db_path: str, folder_id, *, category_id=UNSET, enrich=UNSET,
                  enabled=UNSET) -> dict | None:
    """Change direction / Claude switch / pause; None for an unknown id, `WatchError` on a bad value."""
    conn = _connect(db_path)
    try:
        if _get(conn, folder_id) is None:
            return None
        sets: list[tuple[str, object]] = []
        if category_id is not UNSET:
            sets.append(("category_id", _check_category(conn, category_id)))
        if enrich is not UNSET:
            if not isinstance(enrich, bool):
                raise WatchError("INVALID_ARGUMENT", reason="enrich")
            sets.append(("enrich", int(enrich)))
        if enabled is not UNSET:
            if not isinstance(enabled, bool):
                raise WatchError("INVALID_ARGUMENT", reason="enabled")
            sets.append(("enabled", int(enabled)))
        if sets:
            conn.execute(f"UPDATE watched_folders SET {', '.join(f'{c} = ?' for c, _ in sets)} "
                         "WHERE id = ?", [v for _, v in sets] + [folder_id])
            if enrich is False:
                # the folder's own records, live or in the trash, leave the archive-wide backfill (fixes-01)
                conn.execute(
                    "UPDATE transcriptions SET mail_enrich = 0 WHERE id IN (SELECT transcription_id "
                    "FROM watched_files WHERE folder_id = ? AND status IN ('synced', 'owner_deleted') "
                    "AND transcription_id IS NOT NULL)", (folder_id,))
            elif enrich is True:
                # their text was stored unmasked while the switch was off: the mark stays until the next
                # pass re-reads each file through the mask (`remask`, embed-only), so the backfill never
                # sees unmasked text and no Claude job is queued here (repair round 1)
                conn.execute(
                    "UPDATE watched_files SET reason = 'remask', file_hash = NULL, size_bytes = NULL, "
                    "mtime_ns = NULL WHERE folder_id = ? AND status = 'synced' "
                    "AND transcription_id IS NOT NULL", (folder_id,))
            conn.commit()
        return _get(conn, folder_id)
    finally:
        conn.close()


def remove_folder(db_path: str, folder_id) -> dict | None:
    """Forget a folder and its file rows; records and files are untouched. None for an unknown id."""
    conn = _connect(db_path)
    try:
        if conn.execute("SELECT 1 FROM watched_folders WHERE id = ?", (folder_id,)).fetchone() is None:
            return None
        kept = conn.execute(
            "SELECT COUNT(DISTINCT transcription_id) FROM watched_files "
            "WHERE folder_id = ? AND status = 'synced' AND transcription_id IS NOT NULL",
            (folder_id,)).fetchone()[0]
        with conn:
            conn.execute("DELETE FROM watched_files WHERE folder_id = ?", (folder_id,))
            conn.execute("DELETE FROM watched_folders WHERE id = ?", (folder_id,))
        return {"records_kept": kept}
    finally:
        conn.close()


def list_files(db_path: str, folder_id, *, status=None, limit=50, offset=0) -> dict:
    """Tracked files of a folder, optionally by status (`missing` = synced rows with `missing_since`)."""
    if status is None:
        where, args = "", []
    elif status == "missing":
        where, args = " AND status = 'synced' AND missing_since IS NOT NULL", []
    elif status in FILE_STATUSES:
        where, args = " AND status = ?", [status]
    else:
        raise WatchError("INVALID_ARGUMENT", reason="status")
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(200, limit))
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    conn = _connect(db_path)
    try:
        total = conn.execute(f"SELECT COUNT(*) FROM watched_files WHERE folder_id = ?{where}",
                             [folder_id] + args).fetchone()[0]
        rows = conn.execute(
            "SELECT rel_path, status, reason, transcription_id, missing_since, size_bytes "
            f"FROM watched_files WHERE folder_id = ?{where} ORDER BY rel_key LIMIT ? OFFSET ?",
            [folder_id] + args + [limit, offset]).fetchall()
    finally:
        conn.close()
    keys = ("rel_path", "status", "reason", "transcription_id", "missing_since", "size_bytes")
    return {"files": [dict(zip(keys, r)) for r in rows], "total": total}


def record_state(db_path: str, transcription_id) -> dict | None:
    """The watched-file block of a record (only a `synced` row marks a record), else None."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT f.folder_id, w.path, f.rel_path, f.missing_since FROM watched_files f "
            "JOIN watched_folders w ON w.id = f.folder_id "
            "WHERE f.transcription_id = ? AND f.status = 'synced' ORDER BY f.id LIMIT 1",
            (transcription_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        # a database migrated before v63 has no registry tables: nothing is watched there
        if "no such table" not in str(exc):
            raise
        return None
    finally:
        conn.close()
    if row is None:
        return None
    return {"folder_id": row[0], "folder_path": row[1], "rel_path": row[2],
            "original_missing": row[3] is not None, "missing_since": row[3]}
