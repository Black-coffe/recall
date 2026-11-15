"""Watched folders: the scan pass and its poller (watched-folders-03, plan C6).

`sync_folder` walks one watched folder and keeps the archive in step with it: a new supported file
becomes a document record (`store=None`, the record points at the owner's file), a changed file
rewrites its own record in place (`document_ingest.update_in_place`), a renamed or moved file is
recognised by the SHA-256 of its bytes and its record follows the new path, an absent file's record
gets `missing_since` (cleared on return), a record the owner deleted is remembered. When the folder
root cannot be listed the pass touches nothing. The folder is only ever read.

`WatchPoller` runs it every `WATCH_POLL_MINUTES` and on `trigger()` (the `DrivePoller` shape).
Flask-free; every function takes `db_path` explicitly.
"""
from __future__ import annotations

import hashlib
import logging
import os
import sqlite3
import stat as _stat_mod
import threading
import time
from datetime import datetime, timezone
from typing import Optional

from app.core import settings
from app.services import document_ingest, import_roots, mail_parse, mail_sync
from app.utils.files import ALLOWED_DOCUMENT_EXTENSIONS

logger = logging.getLogger(__name__)

_HIDDEN = getattr(_stat_mod, "FILE_ATTRIBUTE_HIDDEN", 0x2)
_SYSTEM = getattr(_stat_mod, "FILE_ATTRIBUTE_SYSTEM", 0x4)
#: Online-only cloud placeholders (A12): offline, recall-on-open, recall-on-data-access.
_CLOUD_ONLY = (getattr(_stat_mod, "FILE_ATTRIBUTE_OFFLINE", 0x1000) | 0x00040000 | 0x00400000)
_HAS_RECORD = ("synced", "linked", "owner_deleted")
_RESULT_KEYS = ("new", "updated", "moved", "linked", "missing", "returned", "skipped", "errors",
                "waiting", "pending")


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


# Seams for the walk and the read: tests replace them to simulate a locked subfolder, a locked
# file or an online-only placeholder without touching the real file system.

def _scandir(path: str):
    return os.scandir(path)


def _stat(entry):
    return entry.stat(follow_symlinks=False)


def _hash_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def _skip_name(name: str) -> bool:
    if name.startswith(("~$", ".~lock.", ".")):
        return True
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    return ext not in ALLOWED_DOCUMENT_EXTENSIONS


def _walk(root: str):
    """(files, unreadable): `files` rel_key -> (rel_path, abs_path, stat), zero-byte files with
    stat None (present, never read); `unreadable` the rel_keys of subfolders that raised OSError.
    The root listing's OSError propagates (the folder is unavailable)."""
    files: dict = {}
    unreadable: list = []
    stack = [""]
    while stack:
        rel_dir = stack.pop()
        abs_dir = os.path.join(root, rel_dir) if rel_dir else root
        try:
            with _scandir(abs_dir) as it:
                entries = list(it)
        except OSError:
            if not rel_dir:
                raise
            unreadable.append(os.path.normcase(rel_dir))
            continue
        for entry in entries:
            rel = os.path.join(rel_dir, entry.name) if rel_dir else entry.name
            try:
                if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if not entry.name.startswith("."):
                        stack.append(rel)
                    continue
                if _skip_name(entry.name):
                    continue
                st = _stat(entry)
            except OSError:
                logger.debug("[watch] entry not stat-able, left as it was")
                continue
            if getattr(st, "st_file_attributes", 0) & (_HIDDEN | _SYSTEM):
                continue
            files[os.path.normcase(rel)] = (rel, entry.path, st if st.st_size > 0 else None)
    return files, unreadable


def _under(rel_key: str, prefixes) -> bool:
    return any(rel_key.startswith(p + os.sep) for p in prefixes)


def _folder(conn, folder_id):
    return conn.execute("SELECT * FROM watched_folders WHERE id = ?", (folder_id,)).fetchone()


def _set_folder(conn, folder_id, **cols) -> None:
    conn.execute(f"UPDATE watched_folders SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                 list(cols.values()) + [folder_id])
    conn.commit()


def _update_row(conn, row_id: int, **cols) -> None:
    conn.execute(f"UPDATE watched_files SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                 list(cols.values()) + [row_id])


def _upsert(conn, folder_id: int, row, rel: str, ts: str, **cols) -> int:
    """Update `row` (a dict or None) or insert a new row for `rel`; returns the row id."""
    if row is not None:
        _update_row(conn, row["id"], **cols)
        row.update(cols)
        return row["id"]
    cols = {"folder_id": folder_id, "rel_path": rel, "rel_key": os.path.normcase(rel),
            "first_seen_at": ts, "seen_at": ts, **cols}
    cur = conn.execute(f"INSERT INTO watched_files ({', '.join(cols)}) VALUES "
                       f"({', '.join('?' for _ in cols)})", list(cols.values()))
    return cur.lastrowid


def _record_live(conn, tid) -> bool:
    if tid is None:
        return False
    r = conn.execute("SELECT deleted_at FROM transcriptions WHERE id = ?", (tid,)).fetchone()
    return r is not None and r["deleted_at"] is None


def _follow(db_path: str, conn, tid: int, abs_path: str) -> None:
    """The record follows a moved file: `file_path`, and `source_name` + point re-embed on a rename."""
    r = conn.execute("SELECT source_name, deleted_at FROM transcriptions WHERE id = ?", (tid,)).fetchone()
    if r is None or r["deleted_at"] is not None:
        return
    name = os.path.basename(abs_path)
    renamed = r["source_name"] != name
    if renamed:
        conn.execute("UPDATE transcriptions SET file_path = ?, source_name = ? WHERE id = ?",
                     (abs_path, name, tid))
    else:
        conn.execute("UPDATE transcriptions SET file_path = ? WHERE id = ?", (abs_path, tid))
    conn.commit()
    if renamed:
        # the context prefix of the chunks carries the record's name (docs/wiki/rag-context-integrity.md)
        from app.services import reembed
        try:
            reembed.schedule_record_reembed(tid, db_path=db_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[watch] re-embed of tx=%s not scheduled: %s", tid, type(exc).__name__)


def _text_filter(folder):
    """Claude-on folders mask secrets before the text is stored and sent to Claude, the same mask
    as mail and Drive (fixes-02); Claude-off folders keep the text as it is."""
    return mail_parse.mask if folder["enrich"] else None


def _after(later, earlier) -> bool:
    """`later` > `earlier` for two ISO stamps; a naive one (`parsed_at`) is local time."""
    try:
        a, b = datetime.fromisoformat(later), datetime.fromisoformat(earlier)
    except (TypeError, ValueError):
        return False
    return a.astimezone(timezone.utc) > b.astimezone(timezone.utc)


def _set_mark(db_path: str, tid, value) -> None:
    if tid is None:
        return
    conn = _connect(db_path)
    try:
        conn.execute("UPDATE transcriptions SET mail_enrich = ? WHERE id = ?", (value, tid))
        conn.commit()
    finally:
        conn.close()


def _mark_no_claude(db_path: str, tid) -> None:
    """`mail_enrich = 0`: the archive-wide backfill skips the record's Claude card (fixes-01);
    a manual enrich (`force=True`) still runs. The embed phase is not affected."""
    _set_mark(db_path, tid, 0)


def _ingest_new(db_path: str, folder, abs_path: str) -> dict:
    enrich = bool(folder["enrich"])
    res = document_ingest.ingest_file(
        db_path, abs_path, original_name=os.path.basename(abs_path), category_id=folder["category_id"],
        enrich=enrich, describe_tables=enrich, text_filter=_text_filter(folder), store=None)
    status = res.get("status")
    tid = res.get("transcription_id")
    if status == "created":
        if not enrich:
            _mark_no_claude(db_path, tid)
            mail_sync._submit_embed(db_path, tid)
        return {"status": "synced", "transcription_id": tid, "reason": None, "count": "new"}
    if status == "duplicate":
        with _connect(db_path) as conn:
            r = conn.execute("SELECT file_path FROM transcriptions WHERE id = ?", (tid,)).fetchone()
        own = bool(r and r["file_path"]
                   and os.path.normcase(os.path.abspath(r["file_path"])) == os.path.normcase(abs_path))
        if own and not enrich:
            _mark_no_claude(db_path, tid)
        return {"status": "synced" if own else "linked", "transcription_id": tid, "reason": None,
                "count": "linked"}
    if status == "no_text":
        return {"status": "skipped", "transcription_id": None, "reason": "no_text", "count": "skipped"}
    return {"status": "error", "transcription_id": None, "reason": "parse_error", "count": "errors"}


def sync_folder(db_path: str, folder_id: int, *, now=None, retry_errors: bool = False) -> dict:
    """One pass over a watched folder by the rules of plan C6; returns the pass counters."""
    now_ts = now.timestamp() if isinstance(now, datetime) else float(now if now is not None else time.time())
    ts = _iso(now_ts)
    out = {"folder_id": folder_id, "status": "ok", **{k: 0 for k in _RESULT_KEYS}}
    conn = _connect(db_path)
    try:
        folder = _folder(conn, folder_id)
        if folder is None:
            return {**out, "status": "removed"}
        if not folder["enabled"]:
            return {**out, "status": "disabled"}

        # 1. root gate: nothing below runs for an unavailable folder
        code = None
        try:
            root = import_roots.resolve_allowed(folder["path"])
        except import_roots.PathNotAllowed:
            code = "PATH_NOT_ALLOWED"
        if code is None:
            try:
                if not os.path.isdir(root):
                    raise NotADirectoryError(root)
                seen, unreadable = _walk(root)
            except OSError:
                code = "FOLDER_UNAVAILABLE"
        if code is not None:
            _set_folder(conn, folder_id, status="unavailable", last_error_code=code, last_scan_at=ts)
            logger.info("[watch] folder %s unavailable (%s): nothing changed", folder_id, code)
            return {**out, "status": "unavailable"}

        rows = {r["rel_key"]: dict(r) for r in
                conn.execute("SELECT * FROM watched_files WHERE folder_id = ?", (folder_id,))}

        # a linked copy whose record was re-read after the link (a hand reparse, any path) may no
        # longer share its text: it waits for its own look (fixes-02)
        for row in rows.values():
            if row["status"] != "linked" or row["transcription_id"] is None:
                continue
            r = conn.execute("SELECT parsed_at FROM transcriptions WHERE id = ?",
                             (row["transcription_id"],)).fetchone()
            if r is not None and _after(r["parsed_at"], row["synced_at"] or row["first_seen_at"]):
                stale = {"status": "waiting", "transcription_id": None, "file_hash": None,
                         "size_bytes": None, "mtime_ns": None}
                _update_row(conn, row["id"], **stale)
                row.update(stale)

        # 3. seen files with a row; 4. liveness of the records
        candidates = []
        for key, (rel, abs_path, st) in sorted(seen.items()):
            row = rows.get(key)
            if row is not None:
                cols = {"seen_at": ts}
                if row["missing_since"]:
                    cols["missing_since"] = None
                    out["returned"] += 1
                renamed = row["rel_path"] != rel  # case-only rename: same rel_key (fixes-02)
                if renamed:
                    cols["rel_path"] = rel
                _update_row(conn, row["id"], **cols)
                row.update(cols)
                if renamed and row["status"] == "synced" and _record_live(conn, row["transcription_id"]):
                    _follow(db_path, conn, row["transcription_id"], abs_path)
            if st is None:
                continue  # zero-byte: present, never read
            if row is not None:
                same = row["size_bytes"] == st.st_size and row["mtime_ns"] == st.st_mtime_ns
                retry = retry_errors and (row["status"] == "error" or row["reason"] == "parse_error")
                if same and not retry:
                    continue
            candidates.append((key, rel, abs_path, st))
        for row in rows.values():
            if row["status"] == "synced" and not _record_live(conn, row["transcription_id"]):
                _update_row(conn, row["id"], status="owner_deleted")
                row["status"] = "owner_deleted"
            elif row["status"] == "owner_deleted" and _record_live(conn, row["transcription_id"]):
                _update_row(conn, row["id"], status="synced")
                row["status"] = "synced"
                if not folder["enrich"]:
                    # restored from the trash into a Claude-off folder: back out of the backfill
                    conn.execute("UPDATE transcriptions SET mail_enrich = 0 WHERE id = ?",
                                 (row["transcription_id"],))
        conn.commit()

        # 5. candidates: online-only, too large, not settled yet
        max_bytes = settings.env_int("WATCH_MAX_MB") * 1024 * 1024
        settle = settings.env_int("WATCH_SETTLE_SECONDS")
        cap = max(1, settings.env_int("WATCH_MAX_FILES_PER_PASS"))
        ready = []
        for key, rel, abs_path, st in candidates:
            row = rows.get(key)
            probe = {"probe_size": st.st_size, "probe_mtime_ns": st.st_mtime_ns}
            reason = None
            if getattr(st, "st_file_attributes", 0) & _CLOUD_ONLY:
                reason = "cloud_only"
            elif st.st_size > max_bytes:
                reason = "too_large"
            if reason is not None:
                # no size/mtime stored: the next pass looks at it again by its attributes alone
                if row is not None and row["status"] in _HAS_RECORD:
                    _upsert(conn, folder_id, row, rel, ts, reason=reason, **probe)
                else:
                    _upsert(conn, folder_id, row, rel, ts, status="skipped", reason=reason,
                            transcription_id=None, file_hash=None, size_bytes=None,
                            mtime_ns=None, **probe)
                out["skipped"] += 1
                continue
            stable = (row is not None and row["probe_size"] == st.st_size
                      and row["probe_mtime_ns"] == st.st_mtime_ns)
            if stable or now_ts - st.st_mtime_ns / 1e9 >= settle:
                ready.append((key, rel, abs_path, st))
                continue
            if row is None:
                rows[key] = {"id": _upsert(conn, folder_id, None, rel, ts, status="waiting", **probe)}
            else:
                _update_row(conn, row["id"], **probe)
            out["waiting"] += 1
        conn.commit()
        rows = {r["rel_key"]: dict(r) for r in
                conn.execute("SELECT * FROM watched_files WHERE folder_id = ?", (folder_id,))}

        out["pending"] = max(0, len(ready) - cap)
        for key, rel, abs_path, st in ready[cap:]:
            probe = {"probe_size": st.st_size, "probe_mtime_ns": st.st_mtime_ns}
            if key in rows:
                _update_row(conn, rows[key]["id"], **probe)
            else:
                rows[key] = {"id": _upsert(conn, folder_id, None, rel, ts, status="waiting", **probe)}
        conn.commit()
        rows = {r["rel_key"]: dict(r) for r in
                conn.execute("SELECT * FROM watched_files WHERE folder_id = ?", (folder_id,))}

        # 6. processed candidates
        consumed: set = set()
        tracked = sorted(rows.values(), key=lambda r: r["id"])  # move sources: rows before this loop

        def absent(r) -> bool:
            return (r["rel_key"] not in seen and not _under(r["rel_key"], unreadable)
                    and r["id"] not in consumed)

        for key, rel, abs_path, st in ready[:cap]:
            current = _folder(conn, folder_id)  # 8. removed or paused mid-pass: stop
            if current is None or not current["enabled"]:
                return {**out, "status": "stopped"}
            folder = current
            row = rows.get(key)
            probe = {"probe_size": st.st_size, "probe_mtime_ns": st.st_mtime_ns}
            try:
                digest = _hash_file(abs_path)
            except OSError:
                # locked by an editor or mid-copy: try again next pass
                if row is None:
                    rows[key] = {"id": _upsert(conn, folder_id, None, rel, ts, status="waiting", **probe)}
                else:
                    _update_row(conn, row["id"], **probe)
                conn.commit()
                out["waiting"] += 1
                continue
            stat_cols = {"size_bytes": st.st_size, "mtime_ns": st.st_mtime_ns, **probe}

            if row is not None and row["file_hash"] == digest and row["status"] != "waiting":
                _update_row(conn, row["id"], **stat_cols)
                conn.commit()
                continue

            if row is not None and row["status"] == "synced":
                # a `remask` re-read (the switch was just turned on) masks the text without Claude
                claude = bool(folder["enrich"]) and row["reason"] != "remask"
                res = document_ingest.update_in_place(
                    db_path, row["transcription_id"], abs_path, filename=os.path.basename(abs_path),
                    enrich=claude, describe_tables=claude, reenrich=True,
                    text_filter=_text_filter(folder))
                status = res.get("status")
                if status in ("updated", "unchanged"):
                    if not folder["enrich"]:
                        _mark_no_claude(db_path, row["transcription_id"])
                    elif row["reason"] == "remask":
                        # the stored text has now passed the mask: the backfill may take it
                        _set_mark(db_path, row["transcription_id"], None)
                if status in ("updated", "unchanged"):
                    _update_row(conn, row["id"], file_hash=digest, reason=None, synced_at=ts, **stat_cols)
                    if status == "updated":
                        out["updated"] += 1
                        # copies linked to the old text no longer have it in the archive: each
                        # waits for its own record on the next look
                        stale = {"status": "waiting", "transcription_id": None, "file_hash": None,
                                 "size_bytes": None, "mtime_ns": None}
                        conn.execute(
                            "UPDATE watched_files SET status = 'waiting', transcription_id = NULL, "
                            "file_hash = NULL, size_bytes = NULL, mtime_ns = NULL "
                            "WHERE status = 'linked' AND transcription_id = ? "
                            "AND (file_hash IS NULL OR file_hash != ?)",
                            (row["transcription_id"], digest))
                        for r in rows.values():
                            if (r.get("status") == "linked" and r.get("transcription_id") == row["transcription_id"]
                                    and r.get("file_hash") != digest):
                                r.update(stale)
                elif status == "no_text":
                    _update_row(conn, row["id"], file_hash=digest, reason="no_text", **stat_cols)
                    out["skipped"] += 1
                elif status == "missing":
                    _update_row(conn, row["id"], status="owner_deleted", **stat_cols)
                else:
                    _update_row(conn, row["id"], reason="parse_error", **stat_cols)
                    out["errors"] += 1
                conn.commit()
                continue

            if row is None or row["status"] not in ("linked", "owner_deleted"):
                twin = next((r for r in tracked
                             if r["status"] in ("synced", "owner_deleted") and r["file_hash"] == digest
                             and absent(r)), None)
                if twin is not None:
                    if row is not None:
                        conn.execute("DELETE FROM watched_files WHERE id = ?", (row["id"],))
                    _update_row(conn, twin["id"], rel_path=rel, rel_key=key, missing_since=None,
                                seen_at=ts, **stat_cols)
                    conn.commit()
                    consumed.add(twin["id"])
                    if twin["status"] == "synced":
                        _follow(db_path, conn, twin["transcription_id"], abs_path)
                    out["moved"] += 1
                    continue

            res = _ingest_new(db_path, folder, abs_path)
            count = res.pop("count")
            cols = {**res, **stat_cols, "file_hash": digest if res["status"] != "error" else None}
            if res["status"] in ("synced", "linked"):
                cols["synced_at"] = ts  # for a link: when its record's text was last matched
            rows[key] = {"id": _upsert(conn, folder_id, row, rel, ts, **cols)}
            conn.commit()
            out[count] += 1

        # 7. absent tracked files
        rows = [dict(r) for r in conn.execute("SELECT * FROM watched_files WHERE folder_id = ? ORDER BY id",
                                              (folder_id,))]
        for row in rows:
            if not absent(row):
                continue
            if row["status"] == "synced":
                heir = next((r for r in rows if r["status"] == "linked" and r["rel_key"] in seen
                             and r["transcription_id"] == row["transcription_id"]
                             and r["file_hash"] == row["file_hash"]), None)
                if heir is not None:
                    # copy then delete = a move: the linked copy takes over the record
                    conn.execute("DELETE FROM watched_files WHERE id = ?", (row["id"],))
                    _update_row(conn, heir["id"], status="synced", synced_at=ts)
                    heir["status"] = "synced"
                    conn.commit()
                    _follow(db_path, conn, row["transcription_id"], seen[heir["rel_key"]][1])
                    out["moved"] += 1
                    continue
            if row["status"] in ("synced", "owner_deleted"):
                if not row["missing_since"]:
                    _update_row(conn, row["id"], missing_since=ts)
                    out["missing"] += 1
            else:
                conn.execute("DELETE FROM watched_files WHERE id = ?", (row["id"],))
        conn.commit()

        # 9. done
        _set_folder(conn, folder_id, status="ok", last_scan_at=ts, last_ok_at=ts,
                    pending=out["pending"], last_error_code=None)
        return out
    finally:
        conn.close()


def _safe_sync(db_path: str, folder_id: int, *, now=None, retry_errors: bool = False) -> dict:
    """`sync_folder` whose exception is recorded on the folder (`error`/`SCAN_FAILED`), never raised."""
    try:
        return sync_folder(db_path, folder_id, now=now, retry_errors=retry_errors)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[watch] folder %s scan failed: %s", folder_id, type(exc).__name__, exc_info=True)
        try:
            conn = _connect(db_path)
            try:
                _set_folder(conn, folder_id, status="error", last_error_code="SCAN_FAILED",
                            last_scan_at=_iso(time.time()))
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            logger.debug("[watch] scan failure not recorded", exc_info=True)
        return {"folder_id": folder_id, "status": "error"}


def sync_all(db_path: str, *, now=None, retry_errors: bool = False) -> list:
    """Every enabled folder; one folder's failure stops none."""
    conn = _connect(db_path)
    try:
        ids = [r[0] for r in conn.execute("SELECT id FROM watched_folders WHERE enabled = 1 ORDER BY id")]
    finally:
        conn.close()
    return [_safe_sync(db_path, fid, now=now, retry_errors=retry_errors) for fid in ids]


# ============================================================
# Poller
# ============================================================

class WatchPoller:
    """Daemon thread: polls every WATCH_POLL_MINUTES, wakes on ``trigger()``.

    ``WATCH_ENABLED=0`` stops the periodic poll; queued triggers are still served."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._requests: dict = {}
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="WatchPoller", daemon=True)
        self._thread.start()
        # The start line is how a release proves the poller runs (docs/defects/shipped-but-not-restarted.md).
        logger.info("Watch poller started (every %s min, periodic poll %s)",
                    max(1, settings.env_int("WATCH_POLL_MINUTES")),
                    "on" if settings.env_bool("WATCH_ENABLED") else "off")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None:
            t.join(timeout)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def trigger(self, folder_id: Optional[int] = None, retry_errors: bool = False) -> None:
        """Queue a pass over one folder (None = all); repeated triggers coalesce."""
        with self._lock:
            self._requests[folder_id] = self._requests.get(folder_id, False) or bool(retry_errors)
        self._wake.set()

    def run_once(self) -> None:
        """One loop iteration: queued requests, otherwise the periodic poll."""
        with self._lock:
            reqs, self._requests = self._requests, {}
        try:
            if None in reqs:
                sync_all(self.db_path, retry_errors=any(reqs.values()))
            elif reqs:
                for folder_id in sorted(reqs):
                    _safe_sync(self.db_path, folder_id, retry_errors=reqs[folder_id])
            elif settings.env_bool("WATCH_ENABLED"):
                sync_all(self.db_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[watch] poll iteration failed: %s", type(exc).__name__)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            interval = max(1, settings.env_int("WATCH_POLL_MINUTES")) * 60
            self._wake.wait(interval)
            self._wake.clear()
