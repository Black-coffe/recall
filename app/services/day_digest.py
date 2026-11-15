"""One local day for the Home «Сьогодні» card (spec home-today-dark, C2).

``build_day`` gathers the day's calendar events and recordings into one timeline (all-day first,
then by start), the day's Telegram messages grouped by chat and the day's letters, then passes the
whole digest through ``privacy.filter_day`` (the MCP rules) and only then cuts the lists to
``TG_TOP`` / ``MAIL_TOP``. A recording whose ``calendar_event_id`` points at an event of the day is
folded into that event row instead of being listed twice. A missing table (a fresh DB) leaves its
section empty with ``configured: false``. ``PrivacyError`` propagates: the caller withholds all.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Optional

from app.db.connection import get_db_connection
from app.services import calendar_ics, privacy

logger = logging.getLogger(__name__)

TG_TOP = 6
MAIL_TOP = 8


def day_window(day: date) -> tuple[datetime, datetime]:
    """[00:00, next 00:00) of ``day`` in the server's local zone, both aware."""
    return (datetime.combine(day, dtime(0)).astimezone(),
            datetime.combine(day + timedelta(days=1), dtime(0)).astimezone())


def _parse_utc(ts) -> Optional[datetime]:
    """An ISO or SQLite timestamp (UTC when it has no offset) as an aware datetime, or None."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _local_iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.astimezone().isoformat() if dt else None


def _sql_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _has_row(conn, table: str) -> bool:
    try:
        return conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except sqlite3.OperationalError:
        logger.debug("day digest: table %s is missing - section not configured", table)
        return False


def _events(db_path: str, day: date, lo: datetime, hi: datetime) -> list[dict]:
    """The day's non-cancelled events: all-day ones whose dates cover ``day``, timed ones that
    overlap the local window."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    try:
        rows = calendar_ics.events_between(db_path, (lo - timedelta(days=1)).astimezone(timezone.utc).strftime(fmt),
                                           (hi + timedelta(days=1)).astimezone(timezone.utc).strftime(fmt))
    except sqlite3.OperationalError:
        logger.debug("day digest: calendar tables are missing")
        return []
    out = []
    for e in rows:
        start, end = _parse_utc(e["start"]), _parse_utc(e["end"])
        if start is None or end is None:
            continue
        if e["all_day"]:
            first, last = start.date(), max(end.date(), start.date() + timedelta(days=1))
            if not first <= day < last:
                continue
            row_start, row_end, sort_at = first.isoformat(), last.isoformat(), lo
        else:
            if not (start < hi and end > lo):
                continue
            row_start, row_end, sort_at = _local_iso(start), _local_iso(end), start
        out.append({"kind": "event", "id": e["id"], "title": e["title"], "start": row_start, "end": row_end,
                    "all_day": bool(e["all_day"]), "status": e["status"],
                    "attendees": len(e["attendees"] or []), "transcription_id": None,
                    "_sort": (0 if e["all_day"] else 1, sort_at)})
    return out


def _recordings(conn, lo: datetime, hi: datetime) -> list[dict]:
    """Recordings that start inside the window. The start is the library row's save time minus its
    duration (``calendar_bind.backfill``'s fallback; manifests are not read here), else the
    transcription's own ``created_at``."""
    rows = conn.execute(
        "SELECT t.id, t.title, t.source_name, t.created_at, t.calendar_event_id, "
        "a.created_at AS saved_at, COALESCE(a.recording_duration_sec, a.duration) AS dur "
        "FROM transcriptions t LEFT JOIN audio_downloads a "
        "ON a.file_path = t.file_path AND a.source_type = 'recording' AND a.deleted_at IS NULL "
        "WHERE t.source_type = 'recording' AND t.deleted_at IS NULL "
        "AND COALESCE(a.created_at, t.created_at) >= ? AND COALESCE(a.created_at, t.created_at) < ? "
        "ORDER BY t.id",
        (_sql_utc(lo - timedelta(days=1)), _sql_utc(hi + timedelta(days=1)))).fetchall()
    out, seen = [], set()
    for r in rows:
        if r["id"] in seen:
            continue
        seen.add(r["id"])
        dur = float(r["dur"] or 0) if r["saved_at"] else 0.0
        saved = _parse_utc(r["saved_at"] or r["created_at"])
        if saved is None:
            continue
        start = saved - timedelta(seconds=dur)
        if not lo <= start < hi:
            continue
        out.append({"kind": "recording", "transcription_id": r["id"],
                    "title": r["title"] or r["source_name"], "start": _local_iso(start),
                    "end": _local_iso(saved) if dur else None, "duration_sec": int(dur) if dur else None,
                    "calendar_event_id": r["calendar_event_id"], "_sort": (1, start)})
    return out


def _telegram(conn, day: date) -> list[dict]:
    rows = conn.execute(
        "SELECT t.tg_chat_id AS chat_id, COUNT(*) AS n, MAX(t.tg_date) AS last, "
        "MAX(t.tg_chat_title) AS tg_title, m.title AS m_title, m.username, m.enabled, m.category_id, "
        "m.chat_id AS monitored "
        "FROM transcriptions t LEFT JOIN tg_monitored_chats m ON m.chat_id = t.tg_chat_id "
        "WHERE t.source_type = 'telegram' AND t.deleted_at IS NULL AND t.tg_date IS NOT NULL "
        "AND date(t.tg_date, 'localtime') = ? GROUP BY t.tg_chat_id", (day.isoformat(),)).fetchall()
    chats = [{"chat_id": r["chat_id"], "title": r["m_title"] or r["tg_title"] or str(r["chat_id"]),
              "count": r["n"], "last_at": _local_iso(_parse_utc(r["last"])),
              "enabled": bool(r["monitored"] is not None and r["enabled"]),
              "username": r["username"], "category_id": r["category_id"]} for r in rows]
    chats.sort(key=lambda c: c["last_at"] or "", reverse=True)
    chats.sort(key=lambda c: c["count"], reverse=True)       # stable: ties keep the latest first
    return chats


def _mail(conn, day: date) -> list[dict]:
    """The day's letters, oldest first. ``at`` is the ingest time: the header date is not stored."""
    rows = conn.execute(
        "SELECT id, mail_subject, title, mail_from, created_at FROM transcriptions "
        "WHERE source_type = 'email' AND deleted_at IS NULL AND substr(meeting_date, 1, 10) = ? "
        "ORDER BY created_at, id", (day.isoformat(),)).fetchall()
    return [{"transcription_id": r["id"], "title": r["mail_subject"] or r["title"] or "",
             "sender": r["mail_from"] or "", "at": _local_iso(_parse_utc(r["created_at"]))} for r in rows]


def _section(fn, *args) -> list:
    try:
        return fn(*args)
    except sqlite3.OperationalError:
        logger.debug("day digest: %s skipped, its table is missing", fn.__name__)
        return []


def build_day(db_path: str, day: date, *, now: Optional[datetime] = None) -> dict:
    """The C1 body for ``day`` without ``success``, already privacy-filtered. Raises PrivacyError."""
    lo, hi = day_window(day)
    events = _events(db_path, day, lo, hi)
    with get_db_connection(db_path) as conn:
        configured = {t: _has_row(conn, t) for t in ("calendar_sources", "tg_monitored_chats", "mail_accounts")}
        recordings = _section(_recordings, conn, lo, hi)
        chats = _section(_telegram, conn, day)
        letters = _section(_mail, conn, day)

    by_id = {e["id"]: e for e in events}
    timeline = list(events)
    for rec in recordings:
        ev = by_id.get(rec["calendar_event_id"])
        if ev is None:
            timeline.append(rec)
        elif ev["transcription_id"] is None or rec["transcription_id"] < ev["transcription_id"]:
            ev["transcription_id"] = rec["transcription_id"]
    timeline.sort(key=lambda r: r["_sort"])
    for r in timeline:
        r.pop("_sort", None)

    digest = {
        "date": day.isoformat(),
        "now": now.replace(microsecond=0).isoformat() if now else None,
        "window": {"start": lo.isoformat(), "end": hi.isoformat()},
        "calendar": {"configured": configured["calendar_sources"], "hidden": 0},
        "timeline": timeline,
        "telegram": {"configured": configured["tg_monitored_chats"], "messages": 0, "chats": 0,
                     "hidden": 0, "top": chats, "more": 0},
        "mail": {"configured": configured["mail_accounts"], "count": 0, "hidden": 0,
                 "items": letters, "more": 0},
    }
    out = privacy.filter_day(digest, db_path=db_path)
    tg, mail = out["telegram"], out["mail"]
    tg["top"] = tg["top"][:TG_TOP]
    tg["more"] = tg["chats"] - len(tg["top"])
    mail["items"] = mail["items"][:MAIL_TOP]
    mail["more"] = mail["count"] - len(mail["items"])
    return out
