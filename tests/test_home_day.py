"""home-today-dark story 01: `GET /api/home/day`, `day_digest.build_day` and the shared privacy filter.

Offline: a temporary SQLite via `init_database`, a bare Flask app with the home blueprint only.
Times are built in the machine's local zone, so the fixture lands on the same local day anywhere.
"""
from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from flask import Flask

import mcp_server as m
from app.db.migrations import init_database

DAY = "2026-11-02"
RED = "private or stop-word event visible on /api/home/day but hidden by MCP list_calendar_events"


def _utc(hour: int, minute: int = 0, day: int = 2) -> datetime:
    return datetime(2026, 11, day, hour, minute).astimezone().astimezone(timezone.utc)


def _z(hour: int, minute: int = 0, day: int = 2) -> str:
    return _utc(hour, minute, day).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(hour: int, minute: int = 0, day: int = 2) -> str:
    return _utc(hour, minute, day).isoformat()


def _event(conn, eid, start, end, title, attendees=(), status="confirmed", all_day=0):
    conn.execute("INSERT INTO calendar_events (id, source_id, uid, occurrence_key, start_utc, end_utc, all_day, "
                 "title, attendees, status) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (eid, f"u{eid}", start, start, end, all_day, title,
                  json.dumps(list(attendees), ensure_ascii=False), status))


def _recording(conn, tid, title, start_hour, dur_sec, event_id=None, category_id=None):
    path = f"recordings/r{tid}.mp3"
    saved = (_utc(start_hour) + timedelta(seconds=dur_sec)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO audio_downloads (youtube_url, youtube_id, title, source_type, file_path, "
                 "created_at, recording_duration_sec, calendar_event_id) VALUES (?, ?, ?, 'recording', ?, ?, ?, ?)",
                 (f"recording://{tid}", f"rec{tid}", title, path, saved, dur_sec, event_id))
    conn.execute("INSERT INTO transcriptions (id, source_type, source_name, title, file_path, created_at, "
                 "calendar_event_id, category_id) VALUES (?, 'recording', 'r', ?, ?, ?, ?, ?)",
                 (tid, title, path, saved, event_id, category_id))


def _tg(conn, chat_id, chat_title, hour, minute=0, day=2):
    conn.execute("INSERT INTO transcriptions (source_type, source_name, tg_chat_id, tg_chat_title, tg_date) "
                 "VALUES ('telegram', 'tg', ?, ?, ?)", (chat_id, chat_title, _iso(hour, minute, day)))


def _letter(conn, subject, sender, day=DAY, category_id=None):
    conn.execute("INSERT INTO transcriptions (source_type, source_name, title, meeting_date, mail_subject, "
                 "mail_from, category_id) VALUES ('email', 'mail', ?, ?, ?, ?, ?)",
                 (subject, day, subject, sender, category_id))


@pytest.fixture
def db(tmp_path: Path, monkeypatch) -> str:
    path = str(tmp_path / "home_day.db")
    init_database(path)
    words = tmp_path / "private.txt"
    words.write_text("таємниця\n", encoding="utf-8")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(words))
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "Особисте")
    monkeypatch.setattr(m, "DB_PATH", path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO calendar_sources (id, label, host) VALUES (1, 'Google', 'calendar.google.com')")
    _event(conn, 1, _z(10), _z(11), "Дзвінок з фондом",
           [{"name": "Олена Коваль", "email": "olena@example.com"}, {"name": "", "email": "n@example.com"}])
    _event(conn, 2, _z(14), _z(15), "Teams sync")
    _event(conn, 3, "2026-11-02T00:00:00Z", "2026-11-03T00:00:00Z", "День народження", all_day=1)
    _event(conn, 4, _z(12), _z(13), "Скасовано", status="cancelled")
    _event(conn, 9, _z(10, day=3), _z(11, day=3), "Завтра")
    _recording(conn, 101, "Дзвінок з фондом", 10, 3600, event_id=1)
    _recording(conn, 102, "Запис 2026-11-02 16:00", 16, 600)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def client(db):
    app = Flask(__name__)
    app.config["DATABASE"] = db
    if importlib.util.find_spec("app.blueprints.home") is not None:
        from app.blueprints.home import home_bp
        app.register_blueprint(home_bp)
    return app.test_client()


def _day(client, date=DAY):
    r = client.get(f"/api/home/day?date={date}" if date else "/api/home/day")
    assert r.status_code == 200, r.get_data(as_text=True)
    return r.get_json()


def test_date_argument_today_and_bad_date(client):
    from app.core.i18n_catalog.core import MESSAGES
    from app.core.i18n import tr
    body = _day(client)
    assert body["success"] is True and body["date"] == DAY and body["now"] is None
    assert body["window"]["start"] == datetime(2026, 11, 2).astimezone().isoformat()
    today = _day(client, None)
    assert today["date"] == datetime.now().date().isoformat() and today["now"]
    r = client.get("/api/home/day?date=yesterday")
    assert r.status_code == 400
    err = r.get_json()
    assert err["success"] is False and err["error_code"] == "INVALID_ARGUMENT"
    with client.application.test_request_context():
        assert err["error"] == tr("core.home.bad_date")
    assert MESSAGES["core.home.bad_date"]["uk"] and MESSAGES["core.home.bad_date"]["en"]


def test_timeline_folds_the_bound_recording_and_sorts_all_day_first(client):
    body = _day(client)
    rows = body["timeline"]
    assert [(r["kind"], r.get("id", r.get("transcription_id"))) for r in rows] == \
        [("event", 3), ("event", 1), ("event", 2), ("recording", 102)]
    allday, call, sync, rec = rows
    assert allday["all_day"] is True
    assert call["transcription_id"] == 101 and call["attendees"] == 2 and call["status"] == "confirmed"
    assert call["start"] == _utc(10).astimezone().isoformat()
    assert sync["transcription_id"] is None
    assert rec["transcription_id"] == 102 and rec["duration_sec"] == 600 and rec["calendar_event_id"] is None
    assert rec["start"] == _utc(16).astimezone().isoformat()
    assert body["calendar"] == {"configured": True, "hidden": 0}


def test_telegram_and_mail_sections(client, db, monkeypatch):
    from app.services import day_digest
    monkeypatch.setattr(day_digest, "TG_TOP", 2)
    monkeypatch.setattr(day_digest, "MAIL_TOP", 2)
    conn = sqlite3.connect(db)
    for cid, title, enabled in ((11, "Фонд", 1), (12, "Команда", 0), (13, "Сусіди", 1)):
        conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled) VALUES (?, ?, ?)",
                     (cid, title, enabled))
    for minute in (0, 10, 20):
        _tg(conn, 11, "Фонд", 9, minute)
    _tg(conn, 11, "Фонд", 9, day=1)
    _tg(conn, 12, "Команда", 12)
    _tg(conn, 12, "Команда", 13, 30)
    _tg(conn, 13, "Сусіди", 8)
    conn.execute("INSERT INTO mail_accounts (address) VALUES ('me@example.com')")
    _letter(conn, "Рахунок", "Бухгалтерія <b@example.com>")
    _letter(conn, "Звіт", "Олена <o@example.com>")
    _letter(conn, "Запрошення", "HR <hr@example.com>")
    _letter(conn, "Вчорашній", "x@example.com", day="2026-11-01")
    conn.commit()
    conn.close()
    body = _day(client)
    tg = body["telegram"]
    assert (tg["configured"], tg["messages"], tg["chats"], tg["hidden"]) == (True, 6, 3, 0)
    assert [(c["chat_id"], c["count"], c["enabled"]) for c in tg["top"]] == [(11, 3, True), (12, 2, False)]
    assert tg["top"][1]["last_at"] == _utc(13, 30).astimezone().isoformat()
    assert tg["more"] == 1
    assert "category_id" not in tg["top"][0]
    mail = body["mail"]
    assert (mail["configured"], mail["count"], mail["hidden"], mail["more"]) == (True, 3, 0, 1)
    assert [(i["title"], i["sender"]) for i in mail["items"]] == \
        [("Рахунок", "Бухгалтерія <b@example.com>"), ("Звіт", "Олена <o@example.com>")]


def test_unconfigured_sections_are_empty(client, db):
    body = _day(client)
    assert body["telegram"] == {"configured": False, "messages": 0, "chats": 0, "hidden": 0, "top": [], "more": 0}
    assert body["mail"] == {"configured": False, "count": 0, "hidden": 0, "items": [], "more": 0}


def test_fresh_db_without_calendar_tables_is_200(client, db):
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE calendar_events")
    conn.execute("DROP TABLE calendar_sources")
    conn.commit()
    conn.close()
    body = _day(client)
    assert body["calendar"]["configured"] is False
    assert [r["kind"] for r in body["timeline"]] == ["recording", "recording"]


def test_parity_with_mcp_list_calendar_events(client, db):
    conn = sqlite3.connect(db)
    private_cat = conn.execute("INSERT INTO categories (name) VALUES ('Особисте')").lastrowid
    _event(conn, 5, _z(17), _z(18), "Моя таємниця")
    _event(conn, 6, _z(19), _z(20), "Лікар")
    _recording(conn, 103, "Лікар", 19, 1800, event_id=6, category_id=private_cat)
    conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled) VALUES (21, 'Таємниця клубу', 1)")
    conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled) VALUES (22, 'Фонд', 1)")
    _tg(conn, 21, "Таємниця клубу", 9)
    _tg(conn, 22, "Фонд", 10)
    conn.execute("INSERT INTO mail_accounts (address) VALUES ('me@example.com')")
    _letter(conn, "Довідка", "clinic@example.com", category_id=private_cat)
    _letter(conn, "Звіт", "o@example.com")
    conn.commit()
    conn.close()
    window_start = datetime(2026, 11, 2).astimezone()
    window_end = datetime(2026, 11, 3).astimezone()
    mcp = m.list_calendar_events(window_start.isoformat(), window_end.isoformat())
    mcp_ids = {e["event_id"] for e in mcp["events"]}
    assert not mcp_ids & {5, 6} and mcp["hidden"] == 2
    r = client.get(f"/api/home/day?date={DAY}")
    body = r.get_json(silent=True) or {}
    web_ids = {e["id"] for e in body.get("timeline", []) if e.get("kind") == "event"}
    assert r.status_code == 200 and web_ids == mcp_ids and not web_ids & {5, 6}, RED
    assert 103 not in {e.get("transcription_id") for e in body["timeline"]}
    assert body["calendar"]["hidden"] == 2
    assert body["telegram"]["hidden"] == 1 and [c["chat_id"] for c in body["telegram"]["top"]] == [22]
    assert body["telegram"]["messages"] == 1 and body["telegram"]["chats"] == 1
    assert body["mail"]["hidden"] == 1 and [i["title"] for i in body["mail"]["items"]] == ["Звіт"]


def test_unreadable_private_txt_withholds_everything(client, tmp_path, monkeypatch):
    folder = tmp_path / "words_dir"
    folder.mkdir()
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(folder))
    r = client.get(f"/api/home/day?date={DAY}")
    assert r.status_code == 503
    body = r.get_json()
    assert body["error_code"] == "PRIVACY_CHECK_FAILED" and "timeline" not in body
