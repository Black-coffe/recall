#!/usr/bin/env python
"""List recordings whose frame OCR text was damaged by the old secret masker (ocr-mask-s-1129).

Before the fix, a label matched any word that only started with it ("tokens" -> label "token" +
value "s"), and the value was replaced everywhere in the frame text with a plain ``str.replace``:
every "s" became the mask. The damaged text is stored in ``video_keyframes.ocr_text`` and in the
``екран`` chunks; raw OCR is kept nowhere, so the only repair is a forced re-analysis
(``video_analyze(tid, force=True)``), which rewrites keyframes, chunks and ``screen_secrets``.

A recording is listed when one of its keyframes has
  * a stored ``labeled`` value the new scanner rejects as junk (shorter than the minimum or
    punctuation only), or
  * a mask touching a word character in ``ocr_text``/``vision_text`` ("Me[mask]age"): the new
    masker replaces whole tokens only, so this is the visible trace of an in-word replacement.

Other sources (documents, mail, Telegram photos) use the same masker; their chunks with the same
trace and the damaged cached picture descriptions (``doc_picture_cache``) are only counted here.
They are repaired by ``python -m app.services.mask_repair run`` (mask-repair-other-1129).

The script only reads: the DB is opened read-only, and it never prints a secret value, only
recording ids and counts. ``--dry-run`` is accepted for the house convention; there is no
write mode.

    .venv/Scripts/python.exe scripts/list_damaged_frames.py --dry-run
"""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.screen_secrets import MASK, _is_junk  # noqa: E402

_IN_WORD_MASK = re.compile(r'\w' + re.escape(MASK) + '|' + re.escape(MASK) + r'\w')
_LIKE_MASK = f'%{MASK}%'


def _has_in_word_mask(text) -> bool:
    return bool(text) and bool(_IN_WORD_MASK.search(text))


def find_damaged(conn) -> list:
    """Damaged recordings, ascending id: [{transcription_id, keyframes, junk_values, in_word_masks}].
    ``keyframes`` counts damaged keyframes; the other two count keyframes per criterion."""
    junk: dict = {}
    for kf_id, tid, value in conn.execute(
            "SELECT k.id, k.transcription_id, s.value FROM screen_secrets s "
            "JOIN video_keyframes k ON k.id = s.keyframe_id WHERE s.kind = 'labeled'"):
        if _is_junk(value):
            junk.setdefault(tid, set()).add(kf_id)
    masked: dict = {}
    for kf_id, tid, ocr, vis in conn.execute(
            "SELECT id, transcription_id, ocr_text, vision_text FROM video_keyframes "
            "WHERE ocr_text LIKE ? OR vision_text LIKE ?", (_LIKE_MASK, _LIKE_MASK)):
        if _has_in_word_mask(ocr) or _has_in_word_mask(vis):
            masked.setdefault(tid, set()).add(kf_id)
    out = []
    for tid in sorted(set(junk) | set(masked)):
        j, m = junk.get(tid, set()), masked.get(tid, set())
        out.append({'transcription_id': tid, 'keyframes': len(j | m),
                    'junk_values': len(j), 'in_word_masks': len(m)})
    return out


def count_other_sources(conn) -> dict:
    """Chunks outside frames (speaker is not ``екран``) with the same in-word mask trace."""
    tids, n = set(), 0
    for tid, text in conn.execute(
            "SELECT transcription_id, text FROM chunks "
            "WHERE (speaker IS NULL OR speaker != 'екран') AND text LIKE ?", (_LIKE_MASK,)):
        if _has_in_word_mask(text):
            n += 1
            tids.add(tid)
    return {'chunks': n, 'transcriptions': len(tids)}


def count_damaged_picture_cache(conn) -> int:
    """Cached document picture descriptions with the in-word mask trace (0 without the table)."""
    try:
        rows = conn.execute("SELECT description FROM doc_picture_cache WHERE description LIKE ?",
                            (_LIKE_MASK,)).fetchall()
    except sqlite3.OperationalError:
        return 0
    return sum(1 for (text,) in rows if _has_in_word_mask(text))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description='List recordings with frame OCR text damaged by the '
                                            'old secret masker (read-only, never prints values).')
    p.add_argument('--db', default='whisper_history.db')
    p.add_argument('--dry-run', action='store_true', help='accepted; the script never writes')
    args = p.parse_args(argv)
    if not os.path.isfile(args.db):
        print(f'DB not found: {args.db}', file=sys.stderr)
        return 2
    uri = 'file:' + os.path.abspath(args.db).replace('\\', '/') + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True)
    try:
        found = find_damaged(conn)
        other = count_other_sources(conn)
        pictures = count_damaged_picture_cache(conn)
    finally:
        conn.close()
    print('recording  keyframes  junk_values  in_word_masks')
    for r in found:
        print(f"{r['transcription_id']}  {r['keyframes']}  {r['junk_values']}  {r['in_word_masks']}")
    print(f"total: {len(found)} recordings, {sum(r['keyframes'] for r in found)} keyframes")
    print(f"ids: {','.join(str(r['transcription_id']) for r in found) or '-'}")
    print(f"other sources (repaired by app.services.mask_repair): {other['chunks']} chunks "
          f"in {other['transcriptions']} items")
    print(f"damaged picture descriptions in doc_picture_cache: {pictures}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
