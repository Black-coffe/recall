"""T4.6 (REMEDIATION_PLAN Wave 2, Option A): soft-delete of single deletions
+ undo (restore) for transcriptions and audio_downloads + grace purge.

We cover:
- DELETE /api/history/<id> sets deleted_at (does not erase the row/file).
- A soft-deleted one disappears from /api/history (list) and /api/history/<id> (get).
- POST /api/history/<id>/restore brings back visibility.
- DELETE /api/audio/downloads/<id> sets deleted_at, the file is NOT erased.
- Soft-deleted audio disappears from /api/audio/downloads (list + counts).
- POST /api/audio/downloads/<id>/restore brings back visibility.
- retrieval.search (vector+FTS RRF) does not see the chunks of a soft-deleted transcript.
- app.services.retention.purge_soft_deleted physically removes the expired
  (file + row), and leaves the live (deleted_at IS NULL) or still-in-grace ones alone.
"""
from __future__ import annotations

import os
import time

import pytest
from flask import Flask

from app.blueprints.audio_library import audio_bp
from app.blueprints.transcription import transcription_bp
from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import retention


@pytest.fixture
def app_and_db(tmp_path):
    db_path = str(tmp_path / 'soft_delete.db')
    init_database(db_path)
    app = Flask(__name__)
    app.register_blueprint(transcription_bp)
    app.register_blueprint(audio_bp)
    app.config['TESTING'] = True
    app.config['DATABASE'] = db_path
    return app, db_path


@pytest.fixture
def client(app_and_db):
    app, db_path = app_and_db
    return app.test_client(), db_path


def _add_transcript(db_path, *, source_type='file', file_path=None, text='hello world'):
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO transcriptions (source_type, source_name, file_path, "
            "transcript_text, language) VALUES (?, 'T', ?, ?, 'uk')",
            (source_type, file_path, text),
        )
        conn.commit()
        return cur.lastrowid


def _add_audio(db_path, *, file_path, youtube_id='yt1'):
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO audio_downloads (youtube_url, youtube_id, title, file_path) "
            "VALUES ('u', ?, 'A', ?)",
            (youtube_id, file_path),
        )
        conn.commit()
        return cur.lastrowid


# ---------------------------------------------------------------- transcriptions

class TestTranscriptionSoftDelete:
    def test_delete_sets_deleted_at_not_physical(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        r = c.delete(f'/api/history/{tid}')
        assert r.status_code == 200
        assert r.get_json()['success'] is True

        with get_db_connection(db_path) as conn:
            row = conn.execute(
                'SELECT deleted_at FROM transcriptions WHERE id = ?', (tid,)
            ).fetchone()
        assert row is not None, "the row must stay in the DB (soft-delete)"
        assert row['deleted_at'] is not None

    def test_deleted_file_preserved_on_disk(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'audio.mp3'
        f.write_bytes(b'fake-audio')
        tid = _add_transcript(db_path, source_type='file', file_path=str(f))
        c.delete(f'/api/history/{tid}')
        assert f.exists(), "the file must NOT be erased immediately - only on purge"

    def test_deleted_disappears_from_list(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        c.delete(f'/api/history/{tid}')
        r = c.get('/api/history')
        ids = [t['id'] for t in r.get_json()['transcriptions']]
        assert tid not in ids
        assert r.get_json()['total'] == 0

    def test_deleted_disappears_from_get_one(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        c.delete(f'/api/history/{tid}')
        r = c.get(f'/api/history/{tid}')
        assert r.status_code == 404

    def test_deleted_disappears_from_search(self, client):
        c, db_path = client
        tid = _add_transcript(db_path, text='унікальнийтермін123')
        r = c.get('/api/history?search=унікальнийтермін123')
        assert r.get_json()['total'] == 1
        c.delete(f'/api/history/{tid}')
        r = c.get('/api/history?search=унікальнийтермін123')
        assert r.get_json()['total'] == 0

    def test_double_delete_returns_404(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        assert c.delete(f'/api/history/{tid}').status_code == 200
        assert c.delete(f'/api/history/{tid}').status_code == 404

    def test_restore_brings_back_to_list(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        c.delete(f'/api/history/{tid}')
        r = c.post(f'/api/history/{tid}/restore')
        assert r.status_code == 200
        assert r.get_json()['success'] is True

        with get_db_connection(db_path) as conn:
            row = conn.execute(
                'SELECT deleted_at FROM transcriptions WHERE id = ?', (tid,)
            ).fetchone()
        assert row['deleted_at'] is None

        r = c.get('/api/history')
        ids = [t['id'] for t in r.get_json()['transcriptions']]
        assert tid in ids
        assert c.get(f'/api/history/{tid}').status_code == 200

    def test_restore_without_delete_404(self, client):
        c, db_path = client
        tid = _add_transcript(db_path)
        r = c.post(f'/api/history/{tid}/restore')
        assert r.status_code == 404

    def test_restore_unknown_id_404(self, client):
        c, _ = client
        assert c.post('/api/history/999999/restore').status_code == 404


# ---------------------------------------------------------------- audio_downloads

class TestAudioSoftDelete:
    def test_delete_sets_deleted_at_not_physical(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        aid = _add_audio(db_path, file_path=str(f))
        r = c.delete(f'/api/audio/downloads/{aid}')
        assert r.status_code == 200
        assert r.get_json()['success'] is True
        assert f.exists(), "the audio file must not be erased immediately"

        with get_db_connection(db_path) as conn:
            row = conn.execute(
                'SELECT deleted_at FROM audio_downloads WHERE id = ?', (aid,)
            ).fetchone()
        assert row is not None
        assert row['deleted_at'] is not None

    def test_deleted_disappears_from_list_and_counts(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        aid = _add_audio(db_path, file_path=str(f))
        r = c.get('/api/audio/downloads')
        assert r.get_json()['total'] == 1
        assert r.get_json()['counts']['all'] == 1

        c.delete(f'/api/audio/downloads/{aid}')
        r = c.get('/api/audio/downloads')
        assert r.get_json()['total'] == 0
        assert r.get_json()['counts']['all'] == 0
        assert all(d['id'] != aid for d in r.get_json()['downloads'])

    def test_double_delete_404(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        aid = _add_audio(db_path, file_path=str(f))
        assert c.delete(f'/api/audio/downloads/{aid}').status_code == 200
        assert c.delete(f'/api/audio/downloads/{aid}').status_code == 404

    def test_restore_brings_back(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        aid = _add_audio(db_path, file_path=str(f))
        c.delete(f'/api/audio/downloads/{aid}')
        r = c.post(f'/api/audio/downloads/{aid}/restore')
        assert r.status_code == 200
        assert r.get_json()['success'] is True

        r = c.get('/api/audio/downloads')
        assert r.get_json()['total'] == 1

    def test_check_duplicate_ignores_soft_deleted(self, client, tmp_path):
        c, db_path = client
        f = tmp_path / 'a.mp3'
        f.write_bytes(b'x')
        yid = 'dQw4w9WgXcQ'  # 11-char valid-shaped id (extract_youtube_id requires this)
        aid = _add_audio(db_path, file_path=str(f), youtube_id=yid)
        url = f'https://youtube.com/watch?v={yid}'
        r = c.post('/api/audio/check-duplicate', json={'url': url})
        assert r.get_json()['is_duplicate'] is True

        c.delete(f'/api/audio/downloads/{aid}')
        r = c.post('/api/audio/check-duplicate', json={'url': url})
        assert r.get_json()['is_duplicate'] is False


# ---------------------------------------------------------------- retrieval (RAG)

def test_retrieval_excludes_soft_deleted_chunks(tmp_path):
    """Vector+FTS RRF search must not return the chunks of a soft-deleted transcript."""
    from app.services import retrieval

    db_path = str(tmp_path / 'retrieval.db')
    init_database(db_path)
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO transcriptions (source_type, source_name, transcript_text, language) "
            "VALUES ('file', 'T', 'дуже унікальний текст про жирафів', 'uk')"
        )
        tid = cur.lastrowid
        conn.execute(
            "INSERT INTO chunks (transcription_id, chunk_index, text) VALUES (?, 0, ?)",
            (tid, 'дуже унікальний текст про жирафів'),
        )
        conn.commit()

    res = retrieval.search(db_path, 'жирафів', top_k=5)
    assert any(ch['transcription_id'] == tid for ch in res['chunks'])

    with get_db_connection(db_path) as conn:
        conn.execute(
            'UPDATE transcriptions SET deleted_at = ? WHERE id = ?', (time.time(), tid)
        )
        conn.commit()

    res = retrieval.search(db_path, 'жирафів', top_k=5)
    assert all(ch['transcription_id'] != tid for ch in res['chunks'])


# ---------------------------------------------------------------- purge (grace)

class TestPurgeSoftDeleted:
    def test_purge_removes_expired_transcription_and_file(self, tmp_path):
        db_path = str(tmp_path / 'purge.db')
        init_database(db_path)
        f = tmp_path / 'old.mp3'
        f.write_bytes(b'x')
        with get_db_connection(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO transcriptions (source_type, source_name, file_path, "
                "transcript_text, language, deleted_at) VALUES ('file', 'T', ?, 't', 'uk', ?)",
                (str(f), time.time() - 999999),  # long expired
            )
            tid = cur.lastrowid
            conn.commit()

        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['transcriptions_purged'] == 1
        assert not f.exists(), "an expired soft-deleted file must be removed by purge"

        with get_db_connection(db_path) as conn:
            row = conn.execute('SELECT id FROM transcriptions WHERE id = ?', (tid,)).fetchone()
        assert row is None

    def test_purge_removes_version_rows_and_soft_delete_keeps_them(self, client, tmp_path):
        c, db_path = client
        tid = _add_transcript(db_path, text='Привіт, це версія')
        with get_db_connection(db_path) as conn:
            conn.execute("INSERT INTO transcript_versions (transcription_id, created_at, "
                         "transcript_text) VALUES (?, '2026-01-01 10:00:00', 'Привіт')", (tid,))
            conn.commit()
        assert c.delete(f'/api/history/{tid}').status_code == 200
        with get_db_connection(db_path) as conn:   # restorable: versions stay through soft delete
            assert conn.execute('SELECT COUNT(*) FROM transcript_versions').fetchone()[0] == 1
            conn.execute('UPDATE transcriptions SET deleted_at = ? WHERE id = ?',
                         (time.time() - 999999, tid))
            conn.commit()
        retention.purge_soft_deleted(db_path, grace_days=7)
        with get_db_connection(db_path) as conn:
            assert conn.execute('SELECT COUNT(*) FROM transcript_versions').fetchone()[0] == 0

    def test_purge_keeps_fresh_soft_deleted(self, tmp_path):
        """Soft-deleted but still within grace - purge does NOT touch it."""
        db_path = str(tmp_path / 'purge2.db')
        init_database(db_path)
        f = tmp_path / 'fresh.mp3'
        f.write_bytes(b'x')
        with get_db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO transcriptions (source_type, source_name, file_path, "
                "transcript_text, language, deleted_at) VALUES ('file', 'T', ?, 't', 'uk', ?)",
                (str(f), time.time()),  # just deleted
            )
            conn.commit()

        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['transcriptions_purged'] == 0
        assert f.exists()

    def test_purge_keeps_live_rows(self, tmp_path):
        db_path = str(tmp_path / 'purge3.db')
        init_database(db_path)
        with get_db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO transcriptions (source_type, source_name, transcript_text, language) "
                "VALUES ('file', 'T', 't', 'uk')"
            )
            conn.commit()

        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['transcriptions_purged'] == 0
        with get_db_connection(db_path) as conn:
            n = conn.execute('SELECT COUNT(*) AS n FROM transcriptions').fetchone()['n']
        assert n == 1

    def test_purge_removes_expired_audio_and_file(self, tmp_path):
        db_path = str(tmp_path / 'purge4.db')
        init_database(db_path)
        f = tmp_path / 'old_audio.mp3'
        f.write_bytes(b'x')
        with get_db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO audio_downloads (youtube_url, youtube_id, title, file_path, deleted_at) "
                "VALUES ('u', 'yt1', 'A', ?, ?)",
                (str(f), time.time() - 999999),
            )
            conn.commit()

        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['audio_purged'] == 1
        assert not f.exists()

    def test_purge_removes_expired_speaker_merge_snapshot(self, tmp_path):
        db_path = str(tmp_path / 'purge5.db')
        init_database(db_path)
        with get_db_connection(db_path) as conn:
            conn.execute(
                "INSERT INTO speaker_merges (keep_id, merged_speaker_ids, before_json, merged_at) "
                "VALUES (1, '[2]', '{}', ?)",
                (time.time() - 999999,),
            )
            conn.commit()

        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['merges_purged'] == 1


# ---------------------------------------------------------------- entity rollups (N24)

ROLLUP_MSG = "entity rollup counts a soft-deleted transcription"


def _entity_linked_to(db_path, tids, *, mentions=(3, 2), name='Петро'):
    """An entity linked to each of ``tids`` with the given per-record mention counts;
    its rollups start at the full (all-live) numbers."""
    from app.services import enrichment
    with get_db_connection(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO entities (type, canonical_name, normalized_name) VALUES ('person', ?, ?)",
            (name, name.lower()),
        )
        eid = cur.lastrowid
        for tid, m in zip(tids, mentions):
            conn.execute(
                "INSERT INTO meeting_entities (transcription_id, entity_id, mention_count) "
                "VALUES (?, ?, ?)", (tid, eid, m),
            )
        enrichment._recompute_entity_aggregates(conn.cursor(), {eid})
        conn.commit()
    return eid


def _counts(db_path, eid):
    with get_db_connection(db_path) as conn:
        row = conn.execute(
            'SELECT mention_count, meeting_count FROM entities WHERE id = ?', (eid,)
        ).fetchone()
    return row['mention_count'], row['meeting_count']


class TestEntityRollupsLiveOnly:
    def test_soft_delete_restore_route(self, client):
        c, db_path = client
        t1, t2 = _add_transcript(db_path), _add_transcript(db_path)
        eid = _entity_linked_to(db_path, [t1, t2])
        assert _counts(db_path, eid) == (5, 2)

        assert c.delete(f'/api/history/{t2}').status_code == 200
        assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG

        assert c.post(f'/api/history/{t2}/restore').status_code == 200
        assert _counts(db_path, eid) == (5, 2), ROLLUP_MSG

    def test_purge_recomputes_after_cascade(self, client):
        c, db_path = client
        t1, t2 = _add_transcript(db_path), _add_transcript(db_path)
        eid = _entity_linked_to(db_path, [t1, t2])
        # Trash written behind the route's back: counts are stale until the purge.
        with get_db_connection(db_path) as conn:
            conn.execute('UPDATE transcriptions SET deleted_at = ? WHERE id = ?',
                         (time.time() - 999999, t2))
            conn.commit()
        stats = retention.purge_soft_deleted(db_path, grace_days=7)
        assert stats['transcriptions_purged'] == 1
        assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG
        with get_db_connection(db_path) as conn:
            n = conn.execute('SELECT COUNT(*) FROM meeting_entities WHERE entity_id = ?',
                             (eid,)).fetchone()[0]
        assert n == 1

    def test_soft_delete_then_purge(self, client):
        c, db_path = client
        t1, t2 = _add_transcript(db_path), _add_transcript(db_path)
        eid = _entity_linked_to(db_path, [t1, t2])
        assert c.delete(f'/api/history/{t2}').status_code == 200
        with get_db_connection(db_path) as conn:
            conn.execute('UPDATE transcriptions SET deleted_at = ? WHERE id = ?',
                         (time.time() - 999999, t2))
            conn.commit()
        retention.purge_soft_deleted(db_path, grace_days=7)
        assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG

    def test_bulk_delete(self, client):
        c, db_path = client
        t1, t2 = _add_transcript(db_path), _add_transcript(db_path)
        eid = _entity_linked_to(db_path, [t1, t2])
        r = c.post('/api/history/bulk_delete', json={'ids': [t2]})
        assert r.status_code == 200
        assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG

    def test_telegram_author_delete(self, tmp_path, monkeypatch):
        from app.blueprints import telegram as tg
        monkeypatch.setenv("TELEGRAM_CONTROL_TOKEN", "testtoken")
        db_path = str(tmp_path / 'tg.db')
        init_database(db_path)
        app = Flask(__name__)
        app.config.update(DATABASE=db_path, TELEGRAM_CONTROL_HOST="127.0.0.1",
                          TELEGRAM_CONTROL_PORT=5599)
        app.register_blueprint(tg.telegram_bp)
        with get_db_connection(db_path) as conn:
            ids = []
            for mid in (21, 22):
                cur = conn.execute(
                    "INSERT INTO transcriptions (source_type, source_name, transcript_text, "
                    "language, tg_chat_id, tg_message_id) VALUES ('telegram', 'T', 't', 'uk', -100, ?)",
                    (mid,),
                )
                ids.append(cur.lastrowid)
            conn.commit()
        eid = _entity_linked_to(db_path, ids)
        r = app.test_client().post(
            "/api/telegram/deleted", json={"chat_id": -100, "message_ids": [22]},
            headers={"X-Telegram-Token": "testtoken"}).get_json()
        assert r["marked"] == 1
        assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG

    def test_link_without_transcription_row_counts_as_before(self, tmp_path):
        from app.services import enrichment
        db_path = str(tmp_path / 'orphan.db')
        init_database(db_path)
        with get_db_connection(db_path) as conn:
            conn.execute('PRAGMA foreign_keys = OFF')
            cur = conn.execute(
                "INSERT INTO entities (type, canonical_name, normalized_name) "
                "VALUES ('person', 'Ольга', 'ольга')")
            eid = cur.lastrowid
            conn.execute("INSERT INTO meeting_entities (transcription_id, entity_id, mention_count) "
                         "VALUES (987654, ?, 4)", (eid,))
            enrichment._recompute_entity_aggregates(conn.cursor(), {eid})
            conn.commit()
        assert _counts(db_path, eid) == (4, 1)


def test_recount_entities_cli(tmp_path, capsys):
    from app.services import enrichment
    db_path = str(tmp_path / 'recount.db')
    init_database(db_path)
    t1, t2 = _add_transcript(db_path), _add_transcript(db_path)
    eid = _entity_linked_to(db_path, [t1, t2])
    _entity_linked_to(db_path, [t1], mentions=(1,), name='Ганна')   # already right
    with get_db_connection(db_path) as conn:   # trashed earlier, counts stale
        conn.execute('UPDATE transcriptions SET deleted_at = ? WHERE id = ?', (time.time(), t2))
        conn.commit()

    assert enrichment.main(['--db', db_path, 'recount-entities', '--dry-run']) == 0
    out = capsys.readouterr().out
    assert 'would change: 1' in out
    assert '5 -> 3' in out
    assert _counts(db_path, eid) == (5, 2), "--dry-run must write nothing"

    assert enrichment.main(['--db', db_path, 'recount-entities']) == 0
    assert 'changed: 1' in capsys.readouterr().out
    assert _counts(db_path, eid) == (3, 1), ROLLUP_MSG

    assert enrichment.main(['--db', db_path, 'recount-entities']) == 0
    assert 'changed: 0' in capsys.readouterr().out
