"""Google Calendar events.list -> the occurrence dicts ``calendar_ics.parse_occurrences`` yields
(google-workspace-connect-04).

Read-only, ``primary`` calendar only, ``singleEvents=true`` so Google expands recurrences: an
instance's ``originalStartTime`` plays the role of RECURRENCE-ID (the occurrence key), ``iCalUID``
the UID, so a moved instance updates its row exactly as in the ICS path. Every call goes through
``google_auth.api_json`` (bearer token, one refresh on 401); a failure raises ``GoogleError``.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone

from app.services import google_auth
from app.services.calendar_ics import _as_datetime, _utc_iso

logger = logging.getLogger(__name__)

EVENTS_URL = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
PAGE_SIZE = 2500
_STATUSES = ("confirmed", "tentative", "cancelled")


def _when(value) -> tuple[datetime, bool]:
    """A Google ``{dateTime}`` or ``{date}`` object as (aware datetime, all_day)."""
    if not isinstance(value, dict):
        raise TypeError("no time")
    if value.get("dateTime"):
        return _as_datetime(datetime.fromisoformat(value["dateTime"]))
    if value.get("date"):
        return _as_datetime(date.fromisoformat(value["date"]))
    raise TypeError("no time")


def _occurrence(item: dict):
    uid = str(item.get("iCalUID") or "").strip()
    if not uid:
        return None
    try:
        s, all_day = _when(item.get("start"))
        if item.get("end") is not None:
            e, _ = _when(item["end"])
        else:
            e = s + (timedelta(days=1) if all_day else timedelta(0))
        key = _when(item["originalStartTime"])[0] if item.get("originalStartTime") else s
    except (TypeError, ValueError) as exc:
        logger.debug("Skipping a Google event without usable times: %s", type(exc).__name__)
        return None
    status = str(item.get("status") or "").strip().lower()
    return {
        "uid": uid,
        "occurrence_key": _utc_iso(key),
        "start": _utc_iso(s),
        "end": _utc_iso(e),
        "all_day": all_day,
        "title": str(item.get("summary") or "").strip(),
        "organizer": str((item.get("organizer") or {}).get("email") or "").strip(),
        "attendees": [{"name": str(a.get("displayName") or "").strip(),
                       "email": str(a.get("email") or "").strip()}
                      for a in item.get("attendees") or [] if isinstance(a, dict) and not a.get("resource")],
        "status": status if status in _STATUSES else "confirmed",
    }


def fetch_occurrences(address: str, start_utc: datetime, end_utc: datetime) -> list[dict]:
    """Every primary-calendar instance overlapping [start_utc, end_utc), as occurrence dicts."""
    params = {
        "singleEvents": "true",
        "timeMin": _utc_iso(start_utc.astimezone(timezone.utc)),
        "timeMax": _utc_iso(end_utc.astimezone(timezone.utc)),
        "maxResults": PAGE_SIZE,
    }
    out = []
    for item in google_auth.paged(address, EVENTS_URL, params, "items"):
        occ = _occurrence(item) if isinstance(item, dict) else None
        if occ is not None:
            out.append(occ)
    return out
