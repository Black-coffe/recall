"""recording-save-cache-1202 S4: archive writes bump `/api/data-version`.

The counter is kept by SQLite triggers, so a write from any process (app.py, the Telegram
listener, the MCP server) counts. Here the writes come from a second raw `sqlite3` connection,
the way another process would make them. `jobs` is bookkeeping and must not bump it.

Run:
    .venv/Scripts/python.exe -m pytest -q tests/test_data_version.py
"""
import os
import sqlite3

import pytest
from flask import Flask

from app.blueprints.system import system_bp
from app.db.migrations import init_database


PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture()
def db_path(tmp_path):
    path = str(tmp_path / 'data_version.db')
    init_database(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO transcriptions (id, source_type, source_name) VALUES (1, 'file', 'seed')")
    conn.execute("INSERT INTO entities (id, type, canonical_name, normalized_name) "
                 "VALUES (1, 'person', 'Seed', 'seed')")
    conn.execute("INSERT INTO tags (id, name, name_norm) VALUES (1, 'seed', 'seed')")
    conn.execute("INSERT INTO calendar_sources (id, label, host) VALUES (1, 'Робочий', 'example.org')")
    conn.commit()
    conn.close()
    return path


@pytest.fixture()
def client(db_path):
    app = Flask(__name__, root_path=PROJECT_ROOT)
    app.config['DATABASE'] = db_path
    app.register_blueprint(system_bp)
    return app.test_client()


def _version(client):
    resp = client.get('/api/data-version')
    assert resp.status_code == 200
    body = resp.get_json()
    assert isinstance(body.get('version'), int)
    return body['version']


# table -> (insert, update, delete), each one statement on the seeded DB.
WRITES = {
    'transcriptions': (
        "INSERT INTO transcriptions (id, source_type, source_name) VALUES (2, 'file', 'x')",
        "UPDATE transcriptions SET source_name = 'y' WHERE id = 2",
        "DELETE FROM transcriptions WHERE id = 2"),
    'chunks': (
        "INSERT INTO chunks (id, transcription_id, chunk_index, text) VALUES (1, 1, 0, 'x')",
        "UPDATE chunks SET text = 'y' WHERE id = 1",
        "DELETE FROM chunks WHERE id = 1"),
    'audio_downloads': (
        "INSERT INTO audio_downloads (id, youtube_url, youtube_id, title, file_path) "
        "VALUES (1, 'u', 'yt1', 't', 'f.mp3')",
        "UPDATE audio_downloads SET category_id = 1 WHERE id = 1",
        "DELETE FROM audio_downloads WHERE id = 1"),
    'categories': (
        "INSERT INTO categories (id, name, name_norm) VALUES (100, 'Probe', 'probe')",
        "UPDATE categories SET color = '#fff' WHERE id = 100",
        "DELETE FROM categories WHERE id = 100"),
    'tags': (
        "INSERT INTO tags (id, name, name_norm) VALUES (2, 'x', 'x')",
        "UPDATE tags SET name = 'y' WHERE id = 2",
        "DELETE FROM tags WHERE id = 2"),
    'record_tags': (
        "INSERT INTO record_tags (transcription_id, tag_id) VALUES (1, 1)",
        "UPDATE record_tags SET source = 'claude' WHERE transcription_id = 1",
        "DELETE FROM record_tags WHERE transcription_id = 1"),
    'action_items': (
        "INSERT INTO action_items (id, transcription_id, task) VALUES (1, 1, 'do it')",
        "UPDATE action_items SET status = 'done' WHERE id = 1",
        "DELETE FROM action_items WHERE id = 1"),
    'comments': (
        "INSERT INTO comments (id, target_type, target_id, body) VALUES (1, 'transcription', 1, 'x')",
        "UPDATE comments SET body = 'y' WHERE id = 1",
        "DELETE FROM comments WHERE id = 1"),
    'entities': (
        "INSERT INTO entities (id, type, canonical_name, normalized_name) VALUES (2, 'org', 'X', 'x')",
        "UPDATE entities SET role = 'r' WHERE id = 2",
        "DELETE FROM entities WHERE id = 2"),
    'entity_aliases': (
        "INSERT INTO entity_aliases (id, entity_id, alias, normalized_alias) VALUES (1, 1, 'S', 's')",
        "UPDATE entity_aliases SET alias = 'T' WHERE id = 1",
        "DELETE FROM entity_aliases WHERE id = 1"),
    'meeting_entities': (
        "INSERT INTO meeting_entities (transcription_id, entity_id) VALUES (1, 1)",
        "UPDATE meeting_entities SET mention_count = 2 WHERE transcription_id = 1",
        "DELETE FROM meeting_entities WHERE transcription_id = 1"),
    # Review round 1: owner-visible tables outside the archive core (the Telegram screen's saved
    # chats, speakers, calendar, threads, bookmarks) move the counter too.
    'tg_monitored_chats': (
        "INSERT INTO tg_monitored_chats (chat_id, title, enabled) VALUES (-100, 'Планірка', 1)",
        "UPDATE tg_monitored_chats SET enabled = 0 WHERE chat_id = -100",
        "DELETE FROM tg_monitored_chats WHERE chat_id = -100"),
    'speakers': (
        "INSERT INTO speakers (id, name) VALUES (50, 'Андрій')",
        "UPDATE speakers SET color = '#123456' WHERE id = 50",
        "DELETE FROM speakers WHERE id = 50"),
    'transcription_speaker_map': (
        "INSERT INTO transcription_speaker_map (transcription_id, raw_label, speaker_id) "
        "VALUES (1, 'SPEAKER_00', NULL)",
        "UPDATE transcription_speaker_map SET speaker_id = 1 WHERE transcription_id = 1",
        "DELETE FROM transcription_speaker_map WHERE transcription_id = 1"),
    'calendar_events': (
        "INSERT INTO calendar_events (id, source_id, uid, occurrence_key, start_utc, end_utc, title) "
        "VALUES (1, 1, 'u1', 'k1', '2026-12-02T10:00:00Z', '2026-12-02T11:00:00Z', 'Зустріч')",
        "UPDATE calendar_events SET title = 'Планірка' WHERE id = 1",
        "DELETE FROM calendar_events WHERE id = 1"),
    'tg_threads': (
        "INSERT INTO tg_threads (id, chat_id, label) VALUES (1, -100, 'Бюджет')",
        "UPDATE tg_threads SET status = 'closed' WHERE id = 1",
        "DELETE FROM tg_threads WHERE id = 1"),
    'segment_bookmarks': (
        "INSERT INTO segment_bookmarks (id, transcription_id, segment_index, segment_start) "
        "VALUES (1, 1, 0, 0.0)",
        "UPDATE segment_bookmarks SET note = 'важливо' WHERE id = 1",
        "DELETE FROM segment_bookmarks WHERE id = 1"),
}


@pytest.mark.parametrize('table', sorted(WRITES))
def test_archive_write_from_another_connection_bumps_version(client, db_path, table):
    for statement in WRITES[table]:
        before = _version(client)
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.execute(statement)
            assert cur.rowcount == 1, statement
            conn.commit()
        finally:
            conn.close()
        assert _version(client) > before, statement


def test_jobs_write_does_not_bump_version(client, db_path):
    before = _version(client)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("INSERT INTO jobs (id, kind, created_at, updated_at) VALUES ('j1', 'transcribe', 1, 1)")
        conn.execute("UPDATE jobs SET state = 'running' WHERE id = 'j1'")
        conn.execute("DELETE FROM jobs WHERE id = 'j1'")
        conn.commit()
    finally:
        conn.close()
    assert _version(client) == before


def test_version_is_stable_without_writes(client):
    assert _version(client) == _version(client)


def test_migration_is_idempotent(db_path):
    init_database(db_path)
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute("SELECT COUNT(*) FROM data_generation").fetchone()[0]
        triggers = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name LIKE 'datagen_%'")}
    finally:
        conn.close()
    assert rows == 1
    assert {f'datagen_{t}_{op}' for t in WRITES for op in ('ai', 'au', 'ad')} <= triggers


# --- record fingerprint: the transcript page asks to refresh only for its own record ---

def _fingerprint(client, record_id):
    resp = client.get(f'/api/data-version?record={record_id}')
    assert resp.status_code == 200
    body = resp.get_json()
    assert 'record' in body
    return body['record']


def _write(db_path, statement):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(statement)
        conn.commit()
    finally:
        conn.close()


def test_plain_poll_carries_no_record_key(client):
    assert 'record' not in client.get('/api/data-version').get_json()


def test_unknown_record_fingerprint_is_null(client):
    assert _fingerprint(client, 999) is None


def test_write_to_another_record_keeps_fingerprint(client, db_path):
    before = _fingerprint(client, 1)
    version = _version(client)
    _write(db_path, "INSERT INTO transcriptions (id, source_type, source_name, tg_chat_id) "
                    "VALUES (7, 'telegram', 'msg', -100)")
    assert _version(client) > version
    assert _fingerprint(client, 1) == before


@pytest.mark.parametrize('statement', [
    "UPDATE transcriptions SET title = 'renamed' WHERE id = 1",
    "INSERT INTO action_items (transcription_id, task) VALUES (1, 'do it')",
    "INSERT INTO comments (target_type, target_id, body) VALUES ('transcription', 1, 'x')",
    "INSERT INTO segment_bookmarks (transcription_id, segment_index, segment_start) VALUES (1, 0, 0.0)",
    "INSERT INTO record_tags (transcription_id, tag_id) VALUES (1, 1)",
    "INSERT INTO meeting_entities (transcription_id, entity_id) VALUES (1, 1)",
    "INSERT INTO transcription_speaker_map (transcription_id, raw_label) VALUES (1, 'SPEAKER_00')",
], ids=['own-row', 'task', 'comment', 'bookmark', 'tag', 'entity', 'speaker-map'])
def test_write_to_the_record_moves_fingerprint(client, db_path, statement):
    before = _fingerprint(client, 1)
    _write(db_path, statement)
    assert _fingerprint(client, 1) != before


def test_comment_on_another_target_keeps_fingerprint(client, db_path):
    before = _fingerprint(client, 1)
    _write(db_path, "INSERT INTO comments (target_type, target_id, body) VALUES ('entity', 1, 'x')")
    assert _fingerprint(client, 1) == before
