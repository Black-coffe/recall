"""Tests for scripts/recover_recordings.py (recording-save-cache-1202 S2).

Recordings stranded by the old save path: a session folder with audio but no manifest and no
Media library row, and a library row whose call has no live transcript. The script lists them
(dry run), and on --apply gives each a Media library row and a queued transcription. Everything
else is left alone, and a second --apply does nothing.
"""
from __future__ import annotations

import importlib.util
import json
import math
import struct
import sys
import time
import wave
from pathlib import Path

import pytest

from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services.recording.finalize import mix_streams
from app.services.recording.library import register_recording

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'recover_recordings.py'

SID_MP3 = 'rec_aaaa000000000001'        # no manifest, final.mp3 only
SID_WAV = 'rec_aaaa000000000002'        # no manifest, mic.wav + system.wav only
SID_IN_DB = 'rec_aaaa000000000003'      # no manifest, but already in the library
SID_DISCARDED = 'rec_aaaa000000000004'  # discarded, 0 seconds
SID_ROW = 'rec_aaaa000000000005'        # library row, transcript never made
SID_DONE = 'rec_aaaa000000000006'       # library row with a live transcript


def _load():
    spec = importlib.util.spec_from_file_location('recover_recordings', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules['recover_recordings'] = mod   # dataclasses look the module up by name
    spec.loader.exec_module(mod)
    return mod


def _wav(path: Path, seconds: float, rate: int = 16000, channels: int = 1, freq: float = 440.0):
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        data = b''.join(
            struct.pack('<h', int(8000 * math.sin(2 * math.pi * freq * i / rate))) * channels
            for i in range(frames)
        )
        w.writeframes(data)
    return path


def _mp3(folder: Path, seconds: float) -> Path:
    src = _wav(folder.parent / f'_src_{folder.name}.wav', seconds)
    out = mix_streams(src, None, folder / 'final.mp3', bitrate='64k')
    src.unlink()
    return out


def _manifest(sid: str, mp3: Path, **over) -> dict:
    m = {'session_id': sid, 'status': 'finalized', 'final_mp3_path': str(mp3),
         'total_duration_sec': 2.0, 'segments': [], 'name': None,
         'auto_name': 'Запис 2026-10-28 16:23', 'streams': {'video': []}}
    m.update(over)
    return m


@pytest.fixture
def world(tmp_path):
    db = str(tmp_path / 'test.db')
    init_database(db)
    sessions = tmp_path / 'sessions'
    sessions.mkdir()

    _mp3(sessions / SID_MP3, 2.0)
    _wav(sessions / SID_WAV / 'mic.wav', 1.5)
    _wav(sessions / SID_WAV / 'system.wav', 2.5, rate=48000, channels=2, freq=220.0)

    in_db = _mp3(sessions / SID_IN_DB, 1.0)
    register_recording(db, SID_IN_DB, _manifest(SID_IN_DB, in_db))
    with get_db_connection(db) as conn:
        conn.execute("INSERT INTO transcriptions (source_type, source_name, file_path, transcript_text) "
                     "VALUES ('recording', 'in db', ?, 'текст')", (str(in_db),))
        conn.commit()

    disc = sessions / SID_DISCARDED
    _wav(disc / 'mic.wav', 0.0)
    (disc / 'manifest.json').write_text(json.dumps(
        {'session_id': SID_DISCARDED, 'status': 'discarded', 'total_duration_sec': 0.0}),
        encoding='utf-8')

    row_mp3 = _mp3(sessions / SID_ROW, 2.0)
    (sessions / SID_ROW / 'manifest.json').write_text(
        json.dumps(_manifest(SID_ROW, row_mp3)), encoding='utf-8')
    row_id = register_recording(db, SID_ROW, _manifest(SID_ROW, row_mp3))['download_id']

    done_mp3 = _mp3(sessions / SID_DONE, 2.0)
    (sessions / SID_DONE / 'manifest.json').write_text(
        json.dumps(_manifest(SID_DONE, done_mp3)), encoding='utf-8')
    register_recording(db, SID_DONE, _manifest(SID_DONE, done_mp3))
    with get_db_connection(db) as conn:
        conn.execute("INSERT INTO transcriptions (source_type, source_name, file_path, transcript_text) "
                     "VALUES ('recording', 'done', ?, 'текст')", (str(done_mp3),))
        conn.commit()
    return {'db': db, 'sessions': sessions, 'row_id': row_id}


class FakeQueue:
    """Stands in for POST /api/transcribe/async: records the call and, like the real job queue,
    persists a queued `transcription` job carrying the audio_download_id."""

    def __init__(self, db):
        self.db = db
        self.calls: list[int] = []

    def __call__(self, audio_download_id: int) -> dict:
        self.calls.append(int(audio_download_id))
        jid = f'job{len(self.calls)}'
        now = time.time()
        with get_db_connection(self.db) as conn:
            conn.execute(
                "INSERT INTO jobs (id, kind, state, created_at, meta_json, updated_at) "
                "VALUES (?, 'transcription', 'queued', ?, ?, ?)",
                (jid, now, json.dumps({'source': 'library', 'audio_download_id': int(audio_download_id)}), now))
            conn.commit()
        return {'job_id': jid, 'created': True}


def _library_row(db, sid):
    with get_db_connection(db) as conn:
        return conn.execute('SELECT * FROM audio_downloads WHERE recording_session_id = ?',
                            (sid,)).fetchone()


def _count_rows(db):
    with get_db_connection(db) as conn:
        return conn.execute('SELECT COUNT(*) FROM audio_downloads').fetchone()[0]


def test_dry_run_lists_stranded_and_changes_nothing(world, capsys):
    rr = _load()
    found = {(c.kind, c.session_id) for c in rr.find_candidates(world['db'], world['sessions'])}
    assert found == {('folder', SID_MP3), ('folder', SID_WAV), ('row', SID_ROW)}

    before = _count_rows(world['db'])
    queue = FakeQueue(world['db'])
    assert rr.main(['--db', world['db'], '--sessions-dir', str(world['sessions']), '--dry-run'],
                   queue=queue) == 0
    out = capsys.readouterr().out
    for sid in (SID_MP3, SID_WAV, SID_ROW):
        assert sid in out
    for sid in (SID_IN_DB, SID_DISCARDED, SID_DONE):
        assert sid not in out
    assert queue.calls == []
    assert _count_rows(world['db']) == before
    assert not (world['sessions'] / SID_MP3 / 'manifest.json').exists()
    assert not (world['sessions'] / SID_WAV / 'final.mp3').exists()


def test_apply_registers_queues_and_is_idempotent(world):
    rr = _load()
    queue = FakeQueue(world['db'])
    args = ['--db', world['db'], '--sessions-dir', str(world['sessions']), '--apply']
    assert rr.main(args, queue=queue) == 0

    rows = {sid: _library_row(world['db'], sid) for sid in (SID_MP3, SID_WAV)}
    for sid, row in rows.items():
        assert row is not None, sid
        assert row['source_type'] == 'recording'
        assert Path(row['file_path']) == world['sessions'] / sid / 'final.mp3'
        assert Path(row['file_path']).stat().st_size > 0
        assert row['recording_duration_sec'] > 1.0
        mf = json.loads((world['sessions'] / sid / 'manifest.json').read_text(encoding='utf-8'))
        assert mf['status'] == 'finalized'
        assert Path(mf['final_mp3_path']) == world['sessions'] / sid / 'final.mp3'
    assert rows[SID_WAV]['recording_duration_sec'] == pytest.approx(2.5, abs=0.2)
    assert sorted(queue.calls) == sorted([rows[SID_MP3]['id'], rows[SID_WAV]['id'], world['row_id']])

    # Left alone: no new row for the folder already in the DB or the discarded one.
    with get_db_connection(world['db']) as conn:
        assert conn.execute('SELECT COUNT(*) FROM audio_downloads WHERE recording_session_id = ?',
                            (SID_IN_DB,)).fetchone()[0] == 1
    assert _library_row(world['db'], SID_DISCARDED) is None
    disc_mf = json.loads((world['sessions'] / SID_DISCARDED / 'manifest.json').read_text(encoding='utf-8'))
    assert disc_mf['status'] == 'discarded'

    before = _count_rows(world['db'])
    assert rr.main(args, queue=queue) == 0
    assert len(queue.calls) == 3
    assert _count_rows(world['db']) == before
    assert rr.find_candidates(world['db'], world['sessions']) == []


def test_apply_keeps_the_original_recording_date(world):
    """Review round 1: a recovered call is dated by its audio, not by the day of recovery."""
    import os
    from datetime import datetime

    rr = _load()
    then = datetime(2026, 8, 4, 12, 0).timestamp()
    old_audio = [world['sessions'] / SID_MP3 / 'final.mp3',
                 world['sessions'] / SID_WAV / 'mic.wav',
                 world['sessions'] / SID_WAV / 'system.wav']
    for path in old_audio:
        os.utime(path, (then, then))

    args = ['--db', world['db'], '--sessions-dir', str(world['sessions']), '--apply']
    assert rr.main(args, queue=FakeQueue(world['db'])) == 0

    for sid in (SID_MP3, SID_WAV):
        mf = json.loads((world['sessions'] / sid / 'manifest.json').read_text(encoding='utf-8'))
        assert mf['started_at'][:10] == '2026-08-04', sid
        row = _library_row(world['db'], sid)
        assert str(row['created_at'])[:10] == mf['started_at'][:10], sid
