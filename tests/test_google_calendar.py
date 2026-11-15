"""Google Calendar events into the existing calendar_events table (google-workspace-connect-04).

No network: `google_auth.api_json` is faked, the in-memory keyring from conftest applies.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import keyring
import pytest

from app.db.migrations import init_database
from app.services import calendar_ics as ci
from app.services import google_auth as ga

try:
    from app.services import google_calendar as gc
except ImportError:  # the red test must fail on its assertion, not on collection
    gc = None

NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
START, END = NOW - timedelta(days=30), NOW + timedelta(days=30)
ADDRESS = "owner@example.org"
SHAPE_MSG = "google occurrence shape differs from parse_occurrences"

# Two pages of events.list (singleEvents=true): a timed call with two attendees and an all-day
# event, then a cancelled instance and a moved recurring instance carrying originalStartTime.
PAGES = {
    None: {"items": [
        {"id": "call1", "iCalUID": "call-1@google.com", "status": "confirmed",
         "summary": "Дзвінок з фондом",
         "start": {"dateTime": "2026-10-27T15:00:00+02:00"}, "end": {"dateTime": "2026-10-27T16:00:00+02:00"},
         "organizer": {"email": "owner@example.com", "displayName": "Owner"},
         "attendees": [{"email": "olena@example.com", "displayName": "Олена Коваль", "responseStatus": "accepted"},
                       {"email": "noname@example.com"}]},
        {"id": "holiday1", "iCalUID": "holiday-1@google.com", "status": "confirmed", "summary": "Вихідний",
         "start": {"date": "2026-10-28"}, "end": {"date": "2026-10-29"}},
    ], "nextPageToken": "p2"},
    "p2": {"items": [
        {"id": "cancel1", "iCalUID": "cancelled-1@google.com", "status": "cancelled",
         "summary": "Скасована зустріч",
         "start": {"dateTime": "2026-10-27T09:00:00Z"}, "end": {"dateTime": "2026-10-27T10:00:00Z"}},
        {"id": "standup_20261026T080000Z", "iCalUID": "standup-1@google.com", "status": "confirmed",
         "recurringEventId": "standup", "summary": "Стендап (перенесено)",
         "originalStartTime": {"dateTime": "2026-10-26T10:00:00+02:00"},
         "start": {"dateTime": "2026-10-26T11:00:00+02:00"}, "end": {"dateTime": "2026-10-26T11:30:00+02:00"}},
    ]},
}

# The same four occurrences as an ICS feed.
EQUIVALENT_ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//Test//EN
BEGIN:VEVENT
UID:call-1@google.com
DTSTART:20261027T130000Z
DTEND:20261027T140000Z
SUMMARY:Дзвінок з фондом
ORGANIZER;CN=Owner:mailto:owner@example.com
ATTENDEE;CN=Олена Коваль;PARTSTAT=ACCEPTED:mailto:olena@example.com
ATTENDEE:mailto:noname@example.com
END:VEVENT
BEGIN:VEVENT
UID:holiday-1@google.com
DTSTART;VALUE=DATE:20261028
DTEND;VALUE=DATE:20261029
SUMMARY:Вихідний
END:VEVENT
BEGIN:VEVENT
UID:cancelled-1@google.com
DTSTART:20261027T090000Z
DTEND:20261027T100000Z
STATUS:CANCELLED
SUMMARY:Скасована зустріч
END:VEVENT
BEGIN:VEVENT
UID:standup-1@google.com
DTSTART:20261026T080000Z
DTEND:20261026T083000Z
RRULE:FREQ=WEEKLY;COUNT=1
SUMMARY:Стендап
END:VEVENT
BEGIN:VEVENT
UID:standup-1@google.com
RECURRENCE-ID:20261026T080000Z
DTSTART:20261026T090000Z
DTEND:20261026T093000Z
SUMMARY:Стендап (перенесено)
END:VEVENT
END:VCALENDAR
""".encode("utf-8")


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def fake_api_json(address, url, *, params=None, timeout=30):
        seen.append((address, url, dict(params or {})))
        return PAGES[(params or {}).get("pageToken")]

    monkeypatch.setattr(ga, "api_json", fake_api_json)
    return seen


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(_url):
        raise AssertionError("network fetch in a test")
    monkeypatch.setattr(ci, "fetch_feed", refuse)


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "gcal.db")
    init_database(path)
    return path


def _shape(occ: list[dict]) -> list:
    return sorted((tuple(sorted((k, type(v).__name__) for k, v in o.items())),
                   tuple(sorted((k, type(v).__name__) for a in o["attendees"] for k, v in a.items())))
                  for o in occ)


def _key(o):
    return (o["uid"], o["occurrence_key"])


def _fetch(address=ADDRESS):
    return gc.fetch_occurrences(address, START, END) if gc is not None else []


def _events(db, source_id=None):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    sql = "SELECT * FROM calendar_events" + (" WHERE source_id = ?" if source_id else "")
    rows = conn.execute(sql + " ORDER BY start_utc", (source_id,) if source_id else ()).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ------------------------------------------------------------------ mapping

def test_google_pages_map_to_the_parse_occurrences_shape(calls):
    expected = sorted(ci.parse_occurrences(EQUIVALENT_ICS, START, END), key=_key)
    got = sorted(_fetch(), key=_key)
    assert _shape(got) == _shape(expected), SHAPE_MSG
    assert got == expected, SHAPE_MSG


def test_events_list_asks_the_primary_calendar_over_the_window(calls):
    _fetch()
    assert len(calls) == 2                                    # second page via nextPageToken
    address, url, params = calls[0]
    assert address == ADDRESS
    assert url.endswith("/calendars/primary/events")
    assert params["singleEvents"] in ("true", True)
    assert params["timeMin"] == "2026-09-26T12:00:00Z" and params["timeMax"] == "2026-11-25T12:00:00Z"
    assert calls[1][2]["pageToken"] == "p2"


def test_item_without_times_or_uid_is_skipped(monkeypatch):
    monkeypatch.setattr(ga, "api_json", lambda *a, **k: {"items": [
        {"id": "x", "status": "cancelled", "recurringEventId": "s"},
        {"id": "y", "start": {"dateTime": "2026-10-27T09:00:00Z"}, "end": {"dateTime": "2026-10-27T10:00:00Z"}},
    ]})
    assert gc.fetch_occurrences(ADDRESS, START, END) == []


# ------------------------------------------------------------------ sync

def _occ(uid, start, *, attendees=None, status="confirmed"):
    return {"uid": uid, "occurrence_key": start, "start": start, "end": start.replace("T09", "T10"),
            "all_day": False, "title": uid, "organizer": "", "attendees": attendees or [],
            "status": status}


OCC = [_occ("a@google.com", "2026-10-27T09:00:00Z",
            attendees=[{"name": "Олена", "email": "olena@example.com"}]),
       _occ("b@google.com", "2026-10-28T09:00:00Z")]


def _google_source(db, account_id=7):
    return ci.connect_google_source(db, account_id, ADDRESS)["source_id"]


def test_sync_google_source_upserts_is_idempotent_and_cancels_vanished(db, monkeypatch):
    replies = [list(OCC), list(OCC), OCC[1:]]
    monkeypatch.setattr(gc, "fetch_occurrences", lambda address, s, e: replies.pop(0))
    sid = _google_source(db)
    first = ci.sync_source(db, sid, now=NOW)
    assert first == {"events": 2, "with_attendees": 1, "cancelled": 0}
    before = _events(db, sid)
    ci.sync_source(db, sid, now=NOW)
    assert _events(db, sid) == before
    out = ci.sync_source(db, sid, now=NOW)
    rows = {r["uid"]: r for r in _events(db, sid)}
    assert len(rows) == 2                                     # nothing is deleted
    assert rows["a@google.com"]["status"] == "cancelled"
    assert json.loads(before[0]["attendees"]) == [{"name": "Олена", "email": "olena@example.com"}]
    assert out["with_attendees"] == 0
    src = ci.get_source(db, sid)
    assert src["events_seen"] == 1 and src["events_with_attendees"] == 0 and src["last_error"] is None


def test_google_error_is_recorded_and_isolated_from_the_ics_source(db, monkeypatch):
    def boom(address, s, e):
        raise ga.GoogleError("GOOGLE_REAUTH_REQUIRED", "no refresh token stored")

    monkeypatch.setattr(gc, "fetch_occurrences", boom)
    sid = _google_source(db)
    with pytest.raises(ga.GoogleError):
        ci.sync_source(db, sid, now=NOW)
    assert ci.get_source(db, sid)["last_error"] == "GOOGLE_REAUTH_REQUIRED"

    feed = EQUIVALENT_ICS
    monkeypatch.setattr(ci, "_now", lambda: NOW)
    ics = ci.connect_source(db, "Outlook", "https://outlook.office365.com/x/calendar.ics",
                            fetch=lambda _u: feed)["source_id"]
    out = ci.sync_all(db, fetch=lambda _u: feed, now=NOW)
    assert out[sid] == {"error": "GOOGLE_REAUTH_REQUIRED"}
    assert out[ics]["events"] == 3


# ------------------------------------------------------------------ sources

def test_connect_google_source_once_per_address_and_reenables(db):
    first = ci.connect_google_source(db, 7, ADDRESS)
    again = ci.connect_google_source(db, 7, "  Owner@Example.org ")
    assert again["source_id"] == first["source_id"]
    assert ci.disconnect_source(db, first["source_id"]) is True
    assert ci.get_source(db, first["source_id"])["enabled"] is False
    ci.connect_google_source(db, 7, ADDRESS)
    src = ci.get_source(db, first["source_id"])
    assert src["enabled"] is True and src["kind"] == "google" and src["account_id"] == 7
    assert keyring.get_password(ci.KEYRING_SERVICE, ADDRESS) is None   # no Recall Calendar entry


def test_list_sources_reports_kind_account_and_google_token(db, monkeypatch):
    monkeypatch.setattr(ci, "_now", lambda: NOW)
    ci.connect_source(db, "Outlook", "https://outlook.office365.com/x/calendar.ics",
                      fetch=lambda _u: EQUIVALENT_ICS)
    _google_source(db)
    by_kind = {s["kind"]: s for s in ci.list_sources(db)}
    assert by_kind["google"]["account_id"] == 7 and by_kind["ics"]["account_id"] is None
    assert by_kind["google"]["configured"] is False and by_kind["ics"]["configured"] is True
    keyring.set_password(ga.KEYRING_SERVICE, ADDRESS, "1//refresh")
    assert {s["kind"]: s for s in ci.list_sources(db)}["google"]["configured"] is True
    quiet = ci.list_sources(db, check_keyring=False)
    assert all("configured" not in s for s in quiet) and {s["kind"] for s in quiet} == {"ics", "google"}


def test_disable_google_source_keeps_events_and_bindings(db, monkeypatch):
    monkeypatch.setattr(gc, "fetch_occurrences", lambda address, s, e: list(OCC))
    sid = _google_source(db)
    ci.sync_source(db, sid, now=NOW)
    ev = _events(db, sid)[0]["id"]
    conn = sqlite3.connect(db)
    tid = conn.execute("INSERT INTO transcriptions (source_type, source_name, calendar_event_id) "
                       "VALUES ('file', 'a', ?)", (ev,)).lastrowid
    conn.commit()
    conn.close()
    assert ci.disable_google_source(db, 7) is True
    assert ci.get_source(db, sid)["enabled"] is False
    assert len(_events(db, sid)) == 2
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT calendar_event_id FROM transcriptions WHERE id = ?", (tid,)).fetchone()[0] == ev
    conn.close()
    assert ci.disable_google_source(db, 99) is False
    out = ci.sync_all(db, now=NOW)
    assert sid not in out                                     # a disabled source is not synced


def test_connect_google_source_takes_over_an_ical_source_with_the_same_address(db, monkeypatch):
    # Plan A18: the Google source is added, the iCal source for the same address is disabled
    # with its events kept, so events are not doubled. Its label is freed (UNIQUE) and the
    # keyring entry follows the new label.
    monkeypatch.setattr(ci, "_now", lambda: NOW)
    url = "https://calendar.google.com/calendar/ical/x/private-y/basic.ics"
    ics = ci.connect_source(db, ADDRESS, url, fetch=lambda _u: EQUIVALENT_ICS)["source_id"]
    kept = _events(db, ics)
    assert kept
    out = ci.connect_google_source(db, 7, ADDRESS)
    assert out["source_id"] != ics and out["label"] == ADDRESS and out["kind"] == "google"
    old = ci.get_source(db, ics)
    assert old["enabled"] is False and old["kind"] == "ics" and old["label"] != ADDRESS
    assert old["configured"] is True
    assert keyring.get_password(ci.KEYRING_SERVICE, ADDRESS) is None
    assert _events(db, ics) == kept
    assert ci.get_source(db, out["source_id"])["enabled"] is True
    again = ci.connect_google_source(db, 7, ADDRESS)
    assert again["source_id"] == out["source_id"]
    assert len(ci.list_sources(db, check_keyring=False)) == 2
