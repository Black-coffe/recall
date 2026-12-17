"""Tests of the direction (category) in the Audio Library - COALESCE(transcript direction, own).

Phase 21 (recording UX): an untranscribed recording must be shown with its own
direction (audio_downloads.category_id) and be caught by the direction filter even before
transcription. When a transcript appears - its direction takes priority.
"""
from __future__ import annotations

import pytest
from flask import Flask

from app.blueprints.audio_library import audio_bp
from app.db.connection import get_db_connection
from app.db.migrations import init_database


@pytest.fixture
def client(tmp_path):
    db_path = str(tmp_path / 'lib.db')
    init_database(db_path)
    app = Flask(__name__)
    app.register_blueprint(audio_bp)
    app.config['TESTING'] = True
    app.config['DATABASE'] = db_path
    return app.test_client(), db_path


def _cat(db_path, name):
    with get_db_connection(db_path) as conn:
        cur = conn.execute('INSERT INTO categories (name, name_norm) VALUES (?, ?)',
                           (name, name.casefold()))
        conn.commit()
        return cur.lastrowid


def _add_recording(db_path, *, yid, title, file_path, category_id=None):
    with get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO audio_downloads (youtube_url, youtube_id, title, file_path, "
            "source_type, recording_session_id, category_id) "
            "VALUES (?, ?, ?, ?, 'recording', ?, ?)",
            (f'recording://{yid}', f'recording_{yid}', title, file_path, yid, category_id),
        )
        conn.commit()


def _add_transcript(db_path, *, file_path, category_id):
    with get_db_connection(db_path) as conn:
        conn.execute(
            "INSERT INTO transcriptions (source_type, source_name, file_path, "
            "transcript_text, language, category_id) "
            "VALUES ('recording', 'T', ?, 'txt', 'uk', ?)",
            (file_path, category_id),
        )
        conn.commit()


def _downloads(client, **params):
    qs = '&'.join(f'{k}={v}' for k, v in params.items())
    return client.get('/api/audio/downloads' + ('?' + qs if qs else '')).get_json()


def test_untranscribed_recording_shows_own_category(client):
    cl, db = client
    cid = _cat(db, 'AI')
    _add_recording(db, yid='rec_a', title='Запис A', file_path='/x/a.mp3', category_id=cid)

    data = _downloads(cl)
    row = next(d for d in data['downloads'] if d['title'] == 'Запис A')
    assert row['category_id'] == cid           # the own direction is visible
    assert row['transcription_id'] is None      # there is no transcript yet


def test_filter_by_direction_catches_untranscribed_recording(client):
    cl, db = client
    cid = _cat(db, 'Фонд')
    other = _cat(db, 'Інше')
    _add_recording(db, yid='rec_a', title='Запис A', file_path='/x/a.mp3', category_id=cid)
    _add_recording(db, yid='rec_b', title='Запис B', file_path='/x/b.mp3', category_id=other)

    data = _downloads(cl, category_id=cid)
    titles = [d['title'] for d in data['downloads']]
    assert titles == ['Запис A']               # the direction filter catches the untranscribed one


def test_transcript_category_wins_over_own(client):
    cl, db = client
    own = _cat(db, 'AI')
    trans = _cat(db, 'Фонд')
    _add_recording(db, yid='rec_a', title='Запис A', file_path='/x/a.mp3', category_id=own)
    _add_transcript(db, file_path='/x/a.mp3', category_id=trans)

    data = _downloads(cl)
    row = next(d for d in data['downloads'] if d['title'] == 'Запис A')
    assert row['category_id'] == trans          # the transcript direction takes priority
    assert row['transcription_id'] is not None

    # and the transcript-direction filter catches it too
    assert [d['title'] for d in _downloads(cl, category_id=trans)['downloads']] == ['Запис A']
    # and the own one (already overridden) does not
    assert _downloads(cl, category_id=own)['downloads'] == []


@pytest.mark.parametrize('params', [{}, {'transcribed': '0'}, {'category_id': '1'}, {'since': '2026-01-01'}])
def test_transcript_lookup_uses_the_file_path_index(client, monkeypatch, params):
    """The page looks a transcript up for every audio row; a lookup that reads the whole
    transcriptions table took 14-40 s on the real archive and the browser gave up at 15 s."""
    from contextlib import contextmanager

    from app.blueprints import audio_library

    c, db_path = client
    seen = []

    @contextmanager
    def traced():
        with get_db_connection(db_path) as conn:
            conn.set_trace_callback(seen.append)
            yield conn
            conn.set_trace_callback(None)

    monkeypatch.setattr(audio_library, '_get_db', traced)
    assert c.get('/api/audio/downloads', query_string=params).status_code == 200

    lookups = [q for q in seen if 't.file_path = a.file_path' in q]
    assert lookups
    with get_db_connection(db_path) as conn:
        for q in lookups:
            plan = [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + q)]
            steps = [s for s in plan if s.startswith(('SCAN t', 'SEARCH t '))]
            assert steps and all('idx_transcriptions_file_path' in s for s in steps), plan
