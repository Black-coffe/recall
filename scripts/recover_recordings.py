#!/usr/bin/env python
"""Recover call recordings stranded by the old save path (recording-save-cache-1202 S2).

Two kinds of strays, both found by one pass (``find_candidates``) that the dry run prints and
``--apply`` acts on:

``folder``
    A session folder with audio (``final.mp3``, or ``mic.wav``/``system.wav``) but no
    ``manifest.json`` and nothing in the DB. A discard whose ``rmtree`` removed the manifest
    and left locked audio, or a save that died half way, leaves such a folder; boot reconcile
    cannot see it (it needs a manifest). On apply: mix the WAVs into ``final.mp3`` when there is
    no mp3, write a ``finalized`` manifest, register the Media library row
    (``register_recording``) dated by the call's start (the audio's mtime minus its length),
    then queue the transcription; the transcript takes its ``meeting_date`` from that row.
``row``
    A Media library recording row whose call has no live transcript and no transcription job
    queued or running. On apply: queue the transcription.

Left alone: a folder that has a manifest (boot reconcile owns it), a folder the DB already
knows (a library row, even a deleted one, or a transcript of its audio), a folder or row of
0 seconds, a deleted row, a row whose file is gone.

The transcription is queued through the running Recall (``POST /api/transcribe/async``,
source=library): the same job queue and write path as the UI, with its duplicate guard and
enrichment. The model and language are the server autosave's (``RECORDING_AUTOSAVE_MODEL``,
``RECORDING_AUTOSAVE_LANGUAGE``). A refused queue (Recall not running, a recording in progress)
is reported; running ``--apply`` again retries it, and a second ``--apply`` after a successful
one does nothing.

Examples:
    .venv/Scripts/python.exe scripts/recover_recordings.py              # dry run
    .venv/Scripts/python.exe scripts/recover_recordings.py --apply
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core import settings  # noqa: E402
from app.services.recording import session_store as ss  # noqa: E402

FINAL_MP3 = 'final.mp3'
WAV_STREAMS = (ss.STREAM_MIC, ss.STREAM_SYSTEM)
RECOVERED_BY = 'scripts/recover_recordings.py'

QueueFn = Callable[[int], dict]


@dataclass
class Candidate:
    kind: str                      # 'folder' | 'row'
    session_id: str
    folder: Optional[Path] = None
    audio_download_id: Optional[int] = None
    duration_sec: Optional[float] = None   # None: the length could not be measured
    size_bytes: int = 0
    note: str = ''


# ------------------------------------------------------------------ measuring

def wav_duration(path: Path) -> float:
    """Seconds of a WAV from its header; 0.0 for an empty or unreadable one."""
    try:
        with wave.open(str(path), 'rb') as w:
            rate = w.getframerate()
            return w.getnframes() / rate if rate else 0.0
    except (wave.Error, EOFError, OSError):
        return 0.0


def mp3_duration(path: Path) -> Optional[float]:
    """Seconds of an mp3 by ffprobe; None when ffprobe cannot tell."""
    from app.services import bookmark_clip
    try:
        return bookmark_clip.duration(str(path))
    except bookmark_clip.ClipUnavailable:
        return None


def _folder_audio(folder: Path) -> tuple[Optional[float], int, str]:
    """(duration, bytes, source) of a folder's audio; source is 'mp3', 'wav' or ''."""
    mp3 = folder / FINAL_MP3
    if mp3.is_file() and mp3.stat().st_size > 0:
        return mp3_duration(mp3), mp3.stat().st_size, 'mp3'
    wavs = [folder / f'{s}.wav' for s in WAV_STREAMS if (folder / f'{s}.wav').is_file()]
    if wavs:
        return (max(wav_duration(w) for w in wavs),
                sum(w.stat().st_size for w in wavs), 'wav')
    return 0.0, 0, ''


# ------------------------------------------------------------------ finding

def _connect_ro(db_path: str) -> sqlite3.Connection:
    uri = Path(os.path.abspath(db_path)).as_uri() + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _norm(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _known_to_db(conn, sid: str, folder: Path) -> bool:
    """Any library row of the session (deleted ones too) or any transcript of its audio."""
    if conn.execute('SELECT 1 FROM audio_downloads WHERE recording_session_id = ? OR youtube_id = ? '
                    'LIMIT 1', (sid, f'recording_{sid}')).fetchone():
        return True
    paths = {_norm(str(folder / name)) for name in (FINAL_MP3, *(f'{s}.wav' for s in WAV_STREAMS))}
    for (fp,) in conn.execute("SELECT file_path FROM transcriptions WHERE file_path LIKE ?",
                              (f'%{sid}%',)):
        if fp and _norm(fp) in paths:
            return True
    return False


def _folder_candidates(conn, sessions_dir: Path) -> list[Candidate]:
    out: list[Candidate] = []
    if not sessions_dir.is_dir():
        return out
    for folder in sorted(p for p in sessions_dir.iterdir() if p.is_dir()):
        sid = folder.name
        if not ss._SESSION_ID_RE.match(sid):
            continue
        if (folder / ss.MANIFEST_FILENAME).exists():
            continue   # boot reconcile owns a session with a manifest (discarded ones included)
        duration, size, source = _folder_audio(folder)
        if not source or size == 0 or duration == 0.0:
            continue   # no audio, or a 0-second recording
        if _known_to_db(conn, sid, folder):
            continue
        note = 'final.mp3' if source == 'mp3' else 'mic/system WAV, will be mixed'
        out.append(Candidate('folder', sid, folder=folder, duration_sec=duration,
                             size_bytes=size, note=note))
    return out


def _active_job_ids(conn) -> set[int]:
    """audio_download_ids with a transcription job queued or running."""
    ids: set[int] = set()
    for (meta,) in conn.execute("SELECT meta_json FROM jobs WHERE kind = 'transcription' "
                                "AND state IN ('queued', 'running')"):
        try:
            aid = (json.loads(meta) or {}).get('audio_download_id') if meta else None
            if aid is not None:
                ids.add(int(aid))
        except (TypeError, ValueError):
            continue
    return ids


def _row_candidates(conn) -> list[Candidate]:
    active = _active_job_ids(conn)
    out: list[Candidate] = []
    rows = conn.execute(
        "SELECT a.id, a.recording_session_id, a.file_path, a.recording_duration_sec, a.duration "
        "FROM audio_downloads a "
        "WHERE a.source_type = 'recording' AND a.deleted_at IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM transcriptions t "
        "                WHERE t.file_path = a.file_path AND t.deleted_at IS NULL) "
        "ORDER BY a.id").fetchall()
    for r in rows:
        if r['id'] in active:
            continue
        path = Path(r['file_path'] or '')
        if not r['file_path'] or not path.is_file() or path.stat().st_size == 0:
            continue
        duration = r['recording_duration_sec'] if r['recording_duration_sec'] is not None else r['duration']
        if duration is not None and float(duration) <= 0:
            continue
        out.append(Candidate('row', r['recording_session_id'] or '', folder=path.parent,
                             audio_download_id=r['id'],
                             duration_sec=float(duration) if duration is not None else None,
                             size_bytes=path.stat().st_size, note='no live transcript'))
    return out


def find_candidates(db_path: str, sessions_dir) -> list[Candidate]:
    """Every stranded recording, read-only. Dry run prints this; --apply acts on it."""
    conn = _connect_ro(db_path)
    try:
        return _folder_candidates(conn, Path(sessions_dir)) + _row_candidates(conn)
    finally:
        conn.close()


# ------------------------------------------------------------------ applying

def _audio_end(folder: Path) -> float:
    """When the call's audio was last written (epoch seconds): the mp3's mtime, else the newest WAV's.

    Read before any mix, so a freshly mixed mp3 does not date the call to the day of recovery."""
    mp3 = folder / FINAL_MP3
    if mp3.is_file() and mp3.stat().st_size > 0:
        return mp3.stat().st_mtime
    wavs = [folder / f'{s}.wav' for s in WAV_STREAMS if (folder / f'{s}.wav').is_file()]
    return max(w.stat().st_mtime for w in wavs)


def _recovered_manifest(c: Candidate, mp3: Path, duration: float, end_ts: float) -> dict:
    """A finalized manifest for a folder that lost its own; the start is ``end_ts`` minus the length."""
    end = datetime.fromtimestamp(end_ts, tz=timezone.utc)
    start = end - timedelta(seconds=duration)
    has = {s: (c.folder / f'{s}.wav').is_file() for s in WAV_STREAMS}
    stream = lambda on: {'device': None, 'bytes': 0, 'error': None, 'enabled': on,  # noqa: E731
                         'sample_rate': None, 'channels': None}
    return {
        'session_id': c.session_id,
        'version': ss.MANIFEST_VERSION,
        'status': ss.STATUS_FINALIZED,
        'started_at': start.isoformat(timespec='seconds'),
        'sample_rate': 48000,
        'channels': 2,
        'bytes_per_sample': 2,
        'streams': {ss.STREAM_MIC: stream(has[ss.STREAM_MIC]),
                    ss.STREAM_SYSTEM: stream(has[ss.STREAM_SYSTEM]),
                    'video': []},
        'segments': [],
        'name': None,
        'auto_name': f"Запис {start.astimezone().strftime('%Y-%m-%d %H:%M')}",
        'final_mp3_path': str(mp3),
        'total_duration_sec': round(duration, 3),
        'recovered': {'at': datetime.now(tz=timezone.utc).isoformat(timespec='seconds'),
                      'by': RECOVERED_BY},
    }


def _restore_folder(c: Candidate, db_path: str, store) -> int:
    """Manifest + library row for a stranded folder; returns the audio_download_id."""
    from app.services.recording.finalize import mix_streams
    from app.services.recording.library import register_recording

    mp3 = c.folder / FINAL_MP3
    end_ts = _audio_end(c.folder)
    if not (mp3.is_file() and mp3.stat().st_size > 0):
        wavs = {s: c.folder / f'{s}.wav' for s in WAV_STREAMS}
        mix_streams(wavs[ss.STREAM_MIC] if wavs[ss.STREAM_MIC].is_file() else None,
                    wavs[ss.STREAM_SYSTEM] if wavs[ss.STREAM_SYSTEM].is_file() else None,
                    mp3)
    duration = c.duration_sec
    if duration is None or c.note != 'final.mp3':
        duration = mp3_duration(mp3) or c.duration_sec or 0.0
    manifest = _recovered_manifest(c, mp3, float(duration), end_ts)
    store._write_manifest(c.folder, manifest)
    reg = register_recording(db_path, c.session_id, manifest)
    if reg is None:
        raise RuntimeError(f'{c.session_id}: final.mp3 missing after the mix')
    download_id = int(reg['download_id'])
    _date_row(db_path, download_id, manifest['started_at'])
    return download_id


def _date_row(db_path: str, download_id: int, started_at: str) -> None:
    """Date the library row by the call's start, not the day of recovery.

    ``created_at`` keeps the column default's form (UTC, ``YYYY-MM-DD HH:MM:SS``); the transcript
    queued next takes its ``meeting_date`` from it (``transcription_run._resolve_library``)."""
    from app.db.connection import get_db_connection

    start = datetime.fromisoformat(started_at).astimezone(timezone.utc)
    with get_db_connection(db_path) as conn:
        conn.execute('UPDATE audio_downloads SET created_at = ? WHERE id = ?',
                     (start.strftime('%Y-%m-%d %H:%M:%S'), download_id))
        conn.commit()


def http_queue(base_url: str, model: str, language: str) -> QueueFn:
    """Queue a library transcription on the running Recall; returns its JSON answer.

    Raises ``RuntimeError`` with the status and error code when Recall refuses or is down."""
    def _queue(audio_download_id: int) -> dict:
        body = json.dumps({'source': 'library', 'audio_download_id': int(audio_download_id),
                           'model': model, 'language': language}).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        key = (settings.env('RECALL_API_KEY') or '').strip()
        if key:
            headers['X-Recall-Api-Key'] = key
        req = urllib.request.Request(f'{base_url.rstrip("/")}/api/transcribe/async', data=body,
                                     method='POST', headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode('utf-8') or '{}')
        except urllib.error.HTTPError as e:
            try:
                code = (json.loads(e.read().decode('utf-8') or '{}') or {}).get('error_code')
            except ValueError:
                code = None
            raise RuntimeError(f'HTTP {e.code} {code or ""}'.strip()) from e
        except (urllib.error.URLError, OSError) as e:
            raise RuntimeError(f'Recall not reachable at {base_url}: {e}') from e
    return _queue


def apply(candidates: list[Candidate], db_path: str, sessions_dir, *, queue: QueueFn) -> list[dict]:
    """Act on the candidates; one result dict per candidate (``ok``, ``audio_download_id``, ``error``)."""
    store = ss.SessionStore(sessions_dir)
    results = []
    for c in candidates:
        res = {'kind': c.kind, 'session_id': c.session_id, 'ok': False,
               'audio_download_id': c.audio_download_id, 'job_id': None, 'error': None}
        try:
            if c.kind == 'folder':
                res['audio_download_id'] = _restore_folder(c, db_path, store)
            answer = queue(int(res['audio_download_id'])) or {}
            res['job_id'] = answer.get('job_id')
            res['ok'] = True
        except Exception as e:  # noqa: BLE001 - one bad recording must not stop the others
            res['error'] = f'{type(e).__name__}: {e}'
        results.append(res)
    return results


# ------------------------------------------------------------------ cli

def _fmt_duration(sec: Optional[float]) -> str:
    if sec is None:
        return '?'
    sec = int(round(sec))
    return f'{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}'


def _print_candidates(cands: list[Candidate]) -> None:
    for c in cands:
        ref = f'row {c.audio_download_id}' if c.audio_download_id else 'no row'
        print(f'  [{c.kind:6}] {c.session_id}  {ref:>9}  {_fmt_duration(c.duration_sec):>8}  '
              f'{c.size_bytes / 1048576:8.1f} MB  {c.note}')


def main(argv=None, *, queue: Optional[QueueFn] = None) -> int:
    from config import Config

    ap = argparse.ArgumentParser(description='Recover stranded call recordings into the Media library.')
    ap.add_argument('--db', default=Config.DATABASE, help='SQLite path (default: the app DB).')
    ap.add_argument('--sessions-dir', default=str(Config.RECORDING_DIR),
                    help='Recording sessions folder (default: RECORDING_DIR).')
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='List only (the default).')
    mode.add_argument('--apply', action='store_true',
                      help='Register the folders and queue the transcriptions on the running Recall.')
    ap.add_argument('--base-url', default=settings.env('RECALL_API_URL'),
                    help='The running Recall (default: RECALL_API_URL).')
    args = ap.parse_args(argv)

    if not os.path.isfile(args.db):
        print(f'ERROR: DB not found: {args.db}', file=sys.stderr)
        return 2

    cands = find_candidates(args.db, args.sessions_dir)
    print(f'=== Stranded recordings - {"APPLY" if args.apply else "DRY RUN"} ===')
    print(f'DB: {args.db}\nSessions: {args.sessions_dir}')
    print(f'Found {len(cands)}: {sum(c.kind == "folder" for c in cands)} folder(s) without a manifest, '
          f'{sum(c.kind == "row" for c in cands)} library row(s) without a transcript')
    _print_candidates(cands)
    if not args.apply:
        if cands:
            print('Run with --apply to register them and queue their transcription.')
        return 0
    if not cands:
        return 0

    if queue is None:
        queue = http_queue(args.base_url, settings.env('RECORDING_AUTOSAVE_MODEL'),
                           settings.env('RECORDING_AUTOSAVE_LANGUAGE'))
    results = apply(cands, args.db, args.sessions_dir, queue=queue)
    failed = 0
    for r in results:
        if r['ok']:
            print(f'  OK   {r["session_id"]}: row {r["audio_download_id"]}, job {r["job_id"]}')
        else:
            failed += 1
            row = f'row {r["audio_download_id"]}, ' if r['audio_download_id'] else ''
            print(f'  FAIL {r["session_id"]}: {row}{r["error"]}')
    print(f'Done: {len(results) - failed} queued, {failed} failed'
          + (' (run --apply again once Recall is up and idle).' if failed else '.'))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
