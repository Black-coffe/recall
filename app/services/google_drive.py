"""Google Drive: recently changed files into document ingest (google-workspace-connect-05).

For a google account with ``drive_enabled=1``: list files modified in the last
``GOOGLE_DRIVE_DAYS`` across My Drive and shared drives, export Google Docs/Slides as text and
Sheets as ``.xlsx``, download ordinary files the document parser accepts, skip the rest and
anything over ``GOOGLE_DRIVE_MAX_MB``. Each file goes through ``document_ingest.ingest_file``
with Claude off and the mail mask as ``text_filter``; embedding only. ``drive_files`` remembers
``(account_id, file_id, modified_time)`` so an unchanged file is never fetched twice. Every
Google call goes through ``google_auth`` looked up at call time. Flask-free.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote

from app.core import settings
from app.db.connection import get_db_connection
from app.services import document_ingest, google_auth, mail_accounts, mail_parse, mail_sync
from app.utils.files import ALLOWED_DOCUMENT_EXTENSIONS

logger = logging.getLogger(__name__)

FILES_URL = "https://www.googleapis.com/drive/v3/files"
_NATIVE = "application/vnd.google-apps."
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
# Google-native type -> (export mime, extension); other native types are skipped.
EXPORTS = {
    _NATIVE + "document": ("text/plain", ".txt"),
    _NATIVE + "presentation": ("text/plain", ".txt"),
    _NATIVE + "spreadsheet": (_XLSX, ".xlsx"),
}
_ACCOUNT_CODES = {"GOOGLE_REAUTH_REQUIRED", "GOOGLE_NOT_CONFIGURED", "GOOGLE_AUTH_FAILED",
                  "GOOGLE_RATE_LIMITED"}
_OVERLAP = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _rfc3339(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _docs_dir(account_id: int) -> str:
    from config import Config
    base = os.path.abspath(getattr(Config, "DOCUMENTS_FOLDER", "documents"))
    target = os.path.abspath(os.path.join(base, "drive", str(int(account_id))))
    if not target.startswith(base + os.sep):
        raise ValueError("drive dir escapes the documents folder")
    return target


def _plan(item: dict, max_bytes: int):
    """(url, params, original_name, is_text) to fetch, or None when the file is skipped."""
    fid, name, mime = str(item["id"]), str(item.get("name") or "file"), str(item.get("mimeType") or "")
    if mime in EXPORTS:
        export_mime, ext = EXPORTS[mime]
        return (f"{FILES_URL}/{quote(fid, safe='')}/export", {"mimeType": export_mime},
                name + ext, ext == ".txt")
    if mime.startswith(_NATIVE):
        return None
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    if ext not in ALLOWED_DOCUMENT_EXTENSIONS:
        return None
    try:
        size = int(item.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size > max_bytes:
        return None
    return (f"{FILES_URL}/{quote(fid, safe='')}", {"alt": "media", "supportsAllDrives": "true"},
            name, ext in ("txt", "md", "markdown", "csv"))


def _seen(conn, account_id: int, file_id: str) -> Optional[dict]:
    row = conn.execute("SELECT modified_time, status FROM drive_files WHERE account_id = ? AND file_id = ?",
                       (account_id, file_id)).fetchone()
    return dict(row) if row else None


def _remember(db_path: str, account_id: int, item: dict, status: str, tid: Optional[int]) -> None:
    try:
        size = int(item.get("size")) if item.get("size") is not None else None
    except (TypeError, ValueError):
        size = None
    # An error keeps modified_time empty so the next poll tries the file again.
    modified = None if status == "error" else item.get("modifiedTime")
    with get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO drive_files (account_id, file_id, name, mime, modified_time, size_bytes, "
            "transcription_id, status, seen_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(account_id, file_id) DO UPDATE SET name = excluded.name, mime = excluded.mime, "
            "modified_time = excluded.modified_time, size_bytes = excluded.size_bytes, "
            "transcription_id = excluded.transcription_id, status = excluded.status, "
            "seen_at = excluded.seen_at",
            (account_id, str(item["id"]), item.get("name"), item.get("mimeType"), modified, size, tid,
             status, _rfc3339(_now())))
        conn.commit()


def _masked(data: bytes) -> bytes:
    """Text bytes masked before the write, so the file on disk never carries a secret."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1251", "replace")
    return mail_parse.mask(text).encode("utf-8")


def _ingest(db_path: str, address: str, account_id: int, item: dict, plan) -> dict:
    url, params, original, is_text = plan
    max_bytes = settings.env_int("GOOGLE_DRIVE_MAX_MB") * 1024 * 1024
    data = google_auth.api_bytes(address, url, params=params, max_bytes=max_bytes)
    d = _docs_dir(account_id)
    os.makedirs(d, exist_ok=True)
    path = os.path.abspath(os.path.join(d, mail_sync._safe_name(original)))
    if not path.startswith(d + os.sep):
        return {"status": "error", "transcription_id": None}
    with open(path, "wb") as f:
        f.write(_masked(data) if is_text else data)
    res = document_ingest.ingest_file(db_path, path, original_name=original, category_id=None,
                                      enrich=False, describe_tables=False, text_filter=mail_parse.mask)
    if res.get("status") == "created":
        # the "no Claude" mark keeps the archive-wide backfill from sending it to Claude (fixes-01)
        with get_db_connection(db_path) as conn:
            conn.execute("UPDATE transcriptions SET mail_enrich = 0 WHERE id = ?", (res["transcription_id"],))
            conn.commit()
        mail_sync._submit_embed(db_path, res["transcription_id"])
    elif os.path.exists(path):
        try:
            os.remove(path)
        except OSError:
            logger.debug("[drive] could not remove an unused file")
    return res


def _account(db_path: str, account_id: int) -> Optional[dict]:
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT id, address, auth_kind, drive_enabled, drive_synced_at, last_error_code "
                           "FROM mail_accounts WHERE id = ?", (account_id,)).fetchone()
    return dict(row) if row else None


def _since(acc: dict, now: datetime, days: int) -> datetime:
    floor = now - timedelta(days=days)
    try:
        synced = datetime.fromisoformat(acc.get("drive_synced_at") or "")
    except ValueError:
        return floor
    if synced.tzinfo is None:
        synced = synced.replace(tzinfo=timezone.utc)
    return max(floor, synced - _OVERLAP)


def sync_account(db_path: str, account_id: int, *, days: Optional[int] = None,
                 now: Optional[datetime] = None) -> dict:
    """Ingest the account's changed Drive files. A GoogleError on the account is recorded."""
    result = {"account_id": account_id, "new": 0, "duplicates": 0, "skipped": 0, "errors": 0}
    acc = _account(db_path, account_id)
    if (not acc or acc["auth_kind"] != "google" or not acc["drive_enabled"]
            or acc["last_error_code"] == "GOOGLE_REAUTH_REQUIRED"):
        return result
    now = now or _now()
    days = settings.env_int("GOOGLE_DRIVE_DAYS") if days is None else int(days)
    max_bytes = settings.env_int("GOOGLE_DRIVE_MAX_MB") * 1024 * 1024
    params = {
        "q": f"modifiedTime > '{_rfc3339(_since(acc, now, days))}' and trashed = false",
        "corpora": "allDrives",
        "includeItemsFromAllDrives": "true",
        "supportsAllDrives": "true",
        "pageSize": 1000,
        "fields": "nextPageToken, files(id, name, mimeType, modifiedTime, size, trashed)",
    }
    address = acc["address"]
    try:
        for item in google_auth.paged(address, FILES_URL, params, "files"):
            if not isinstance(item, dict) or not item.get("id") or item.get("trashed"):
                continue
            with get_db_connection(db_path) as conn:
                prev = _seen(conn, account_id, str(item["id"]))
            if prev and prev["status"] != "error" and prev["modified_time"] == item.get("modifiedTime"):
                continue
            plan = _plan(item, max_bytes)
            if plan is None:
                result["skipped"] += 1
                _remember(db_path, account_id, item, "skipped", None)
                continue
            try:
                res = _ingest(db_path, address, account_id, item, plan)
            except google_auth.GoogleError as exc:
                if exc.code in _ACCOUNT_CODES:
                    raise
                logger.warning("[drive] file fetch failed (continuing): %s", exc.code)
                res = {"status": "error", "transcription_id": None}
            except Exception as exc:  # noqa: BLE001
                logger.warning("[drive] file ingest failed (continuing): %s", type(exc).__name__)
                res = {"status": "error", "transcription_id": None}
            status = res.get("status") or "error"
            result["new" if status == "created" else "duplicates" if status == "duplicate"
                   else "skipped" if status == "no_text" else "errors"] += 1
            _remember(db_path, account_id, item, status, res.get("transcription_id"))
    except google_auth.GoogleError as exc:
        logger.warning("[drive] account %s sync failed: %s", account_id, exc.code)
        mail_accounts.record_drive_sync(db_path, account_id, synced_at=_rfc3339(now), error_code=exc.code)
        result["errors"] += 1
        return result
    mail_accounts.record_drive_sync(db_path, account_id, synced_at=_rfc3339(now))
    return result


def sync_all(db_path: str) -> list:
    """Every google account with Drive on and no pending re-authorisation; one failure stops none."""
    with get_db_connection(db_path) as conn:
        ids = [r[0] for r in conn.execute(
            "SELECT id FROM mail_accounts WHERE auth_kind = 'google' AND drive_enabled = 1 "
            "AND COALESCE(last_error_code, '') != 'GOOGLE_REAUTH_REQUIRED' ORDER BY id")]
    out = []
    for aid in ids:
        try:
            out.append(sync_account(db_path, aid))
        except Exception as exc:  # noqa: BLE001
            logger.warning("[drive] account %s sync crashed: %s", aid, type(exc).__name__)
    return out


# ============================================================
# Poller
# ============================================================

class DrivePoller:
    """Daemon thread: polls every GOOGLE_DRIVE_POLL_MINUTES, wakes on ``trigger()``.

    ``GOOGLE_DRIVE_ENABLED=0`` stops the periodic poll; queued triggers are still served."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()
        self._requests: set = set()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="DrivePoller", daemon=True)
        self._thread.start()
        # The start line is how a release proves the poller runs (docs/defects/shipped-but-not-restarted.md).
        logger.info("Drive poller started (every %s min, periodic poll %s)",
                    max(1, settings.env_int("GOOGLE_DRIVE_POLL_MINUTES")),
                    "on" if settings.env_bool("GOOGLE_DRIVE_ENABLED") else "off")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None:
            t.join(timeout)

    def is_alive(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def trigger(self, account_id: Optional[int] = None) -> None:
        """Queue a sync of one account (None = all); repeated triggers coalesce."""
        with self._lock:
            self._requests.add(account_id)
        self._wake.set()

    def run_once(self) -> None:
        """One loop iteration: queued requests, otherwise the periodic poll."""
        with self._lock:
            reqs, self._requests = self._requests, set()
        try:
            if None in reqs:
                sync_all(self.db_path)
            elif reqs:
                for account_id in sorted(reqs):
                    sync_account(self.db_path, account_id)
            elif settings.env_bool("GOOGLE_DRIVE_ENABLED"):
                sync_all(self.db_path)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[drive] poll iteration failed: %s", type(exc).__name__)

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            interval = max(1, settings.env_int("GOOGLE_DRIVE_POLL_MINUTES")) * 60
            self._wake.wait(interval)
            self._wake.clear()
