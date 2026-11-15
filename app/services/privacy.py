"""What of the archive is not given out (spec mcp-visual-privacy; K4 takes the same stop list).

Three questions, no model:
  * whether a recording is in a private direction — ``RECALL_PRIVATE_CATEGORIES`` (names comma-separated, default
    «Юридичне,Особисте»); a name is caught at any level of the tree together with all descendants,
    and namesakes are all hidden (ambiguity = hide);
  * whether the text has a word from ``private.txt`` (one word/name per line, ``#`` is a comment;
    case-insensitive substring check with ``casefold()`` in Python, not SQLite LOWER);
  * the ``RECALL_MCP_VISUAL`` mode: images | text | off.

Fail closed: a direction check failure raises ``PrivacyError`` — the caller hides everything it was checking;
an unknown mode = off.
"""
from __future__ import annotations

import logging
import os
from typing import Iterable, Optional

from app.core import settings
from app.db.connection import get_db_connection

logger = logging.getLogger(__name__)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
MODES = ('images', 'text', 'off')
SCREEN_SPEAKER = 'екран'


class PrivacyError(Exception):
    """The check could not be performed — nothing of what is being checked is given out."""


def visual_mode() -> str:
    raw = settings.env('RECALL_MCP_VISUAL').strip().lower()
    if raw in MODES:
        return raw
    logger.warning("RECALL_MCP_VISUAL=%r is unknown — visual via MCP disabled (off)", raw)
    return 'off'


def private_category_names() -> list[str]:
    raw = settings.env('RECALL_PRIVATE_CATEGORIES')
    return [n.strip().casefold() for n in raw.split(',') if n.strip()]


def words_file() -> str:
    return settings.env('RECALL_PRIVATE_WORDS_FILE').strip() or os.path.join(ROOT, 'private.txt')


def stop_words() -> list[str]:
    """Words from private.txt; no file — no stop words. An unreadable file — PrivacyError."""
    path = words_file()
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding='utf-8-sig') as f:
            lines = f.read().splitlines()
    except (OSError, UnicodeDecodeError) as e:
        raise PrivacyError(f'private.txt is not readable: {e}') from e
    return [w.strip().casefold() for w in lines if w.strip() and not w.strip().startswith('#')]


def has_stop_word(text: Optional[str], words: Optional[list[str]] = None) -> bool:
    if not text:
        return False
    words = stop_words() if words is None else words
    low = text.casefold()
    return any(w in low for w in words)


def private_category_ids(conn) -> set[int]:
    """Ids of nodes whose name is in the stop list + all their descendants."""
    names = set(private_category_names())
    if not names:
        return set()
    rows = conn.execute('SELECT id, name, parent_id FROM categories').fetchall()
    children: dict = {}
    for r in rows:
        children.setdefault(r[2], []).append(r[0])
    stack = [r[0] for r in rows if (r[1] or '').casefold() in names]
    out: set[int] = set()
    while stack:
        cid = stack.pop()
        if cid in out:
            continue
        out.add(cid)
        stack.extend(children.get(cid, []))
    return out


def category_change_exposes(db_path: str, old_category_id: Optional[int],
                            new_category_id: Optional[int]) -> bool:
    """True when a move takes something out of a private direction into an open one (or none).
    DB failure -> PrivacyError."""
    try:
        with get_db_connection(db_path) as conn:
            cats = private_category_ids(conn)
    except Exception as e:  # noqa: BLE001 - any check failure = refuse
        logger.warning("privacy: direction change not verified (%s)", e)
        raise PrivacyError(str(e)) from e
    if old_category_id not in cats:
        return False
    return new_category_id is None or new_category_id not in cats


def private_tids(db_path: str, tids: Iterable[int]) -> set[int]:
    """Which of the records lie in a private direction. DB failure → PrivacyError."""
    tids = sorted({int(t) for t in tids if t is not None})
    if not tids:
        return set()
    try:
        with get_db_connection(db_path) as conn:
            cats = private_category_ids(conn)
            if not cats:
                return set()
            out: set[int] = set()
            for i in range(0, len(tids), 500):
                part = tids[i:i + 500]
                q = ','.join('?' * len(part))
                out.update(r[0] for r in conn.execute(
                    f'SELECT id FROM transcriptions WHERE id IN ({q}) AND category_id IN '
                    f'({",".join("?" * len(cats))})', [*part, *sorted(cats)]))
            return out
    except Exception as e:  # noqa: BLE001 — any check failure = hide
        logger.warning("privacy: direction not verified (%s) — hiding", e)
        raise PrivacyError(str(e)) from e


def filter_chats(rows: list, *, db_path: str, key_id: str = 'chat_id', key_title: str = 'title',
                 key_username: str = 'username', key_category: Optional[str] = 'category_id') -> list:
    """Telegram chats or dialogs a non-UI caller may see. A row is dropped when its title or
    username has a stop word, its own direction (``key_category``) is private, or its id is a
    monitored chat in a private direction (descendants included). Unreadable stop words or a
    failed direction check -> ``PrivacyError`` (the caller refuses the whole call)."""
    words = stop_words()
    try:
        with get_db_connection(db_path) as conn:
            cats = private_category_ids(conn)
            private_ids: set = set()
            if cats:
                marks = ','.join('?' * len(cats))
                private_ids = {r[0] for r in conn.execute(
                    f'SELECT chat_id FROM tg_monitored_chats WHERE category_id IN ({marks})',
                    sorted(cats))}
    except Exception as e:  # noqa: BLE001 - any check failure = refuse
        logger.warning("privacy: chats not verified (%s)", e)
        raise PrivacyError(str(e)) from e
    kept = []
    for row in rows:
        if has_stop_word(row.get(key_title), words) or has_stop_word(row.get(key_username), words):
            continue
        if key_category and row.get(key_category) in cats:
            continue
        if row.get(key_id) in private_ids:
            continue
        kept.append(row)
    return kept


def bound_tids(db_path: str, event_ids: Iterable[int]) -> dict:
    """Calendar event id -> the lowest live transcription bound to it. DB failure -> PrivacyError."""
    ids = sorted({int(i) for i in event_ids if i is not None})
    out: dict = {}
    if not ids:
        return out
    try:
        with get_db_connection(db_path) as conn:
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                for r in conn.execute(
                        "SELECT calendar_event_id, MIN(id) FROM transcriptions WHERE deleted_at IS NULL "
                        f"AND calendar_event_id IN ({','.join('?' * len(part))}) GROUP BY calendar_event_id",
                        part):
                    out[r[0]] = r[1]
    except Exception as e:  # noqa: BLE001 - any check failure = hide
        logger.warning("privacy: event bindings not verified (%s)", e)
        raise PrivacyError(str(e)) from e
    return out


def filter_events(events: list, *, db_path: str, key_id: str = 'id',
                  key_title: str = 'title') -> tuple[list, int]:
    """Calendar events a filtered caller may see -> (kept, hidden). An event is dropped when the
    record bound to it lies in a private direction or its title has a stop word. Each kept row is a
    copy carrying ``transcription_id`` = the bound record (or None). Failure -> ``PrivacyError``."""
    if not events:
        return [], 0
    words = stop_words()
    bound = bound_tids(db_path, [e.get(key_id) for e in events])
    private = private_tids(db_path, bound.values())
    kept = []
    for e in events:
        tid = bound.get(e.get(key_id))
        if (tid is not None and tid in private) or has_stop_word(e.get(key_title), words):
            continue
        kept.append({**e, 'transcription_id': tid})
    return kept, len(events) - len(kept)


def filter_records(rows: list, *, db_path: str, key_tid: str = 'transcription_id',
                   text_keys: tuple = ('title',)) -> tuple[list, int]:
    """Archive records a filtered caller may see -> (kept, hidden): not in a private direction and
    no stop word in any of ``text_keys``. Failure -> ``PrivacyError``."""
    if not rows:
        return [], 0
    words = stop_words()
    private = private_tids(db_path, [r.get(key_tid) for r in rows])
    kept = [r for r in rows if r.get(key_tid) not in private
            and not any(has_stop_word(r.get(k), words) for k in text_keys)]
    return kept, len(rows) - len(kept)


def filter_day(digest: dict, *, db_path: str) -> dict:
    """The Home day digest through the MCP rules: timeline events (``filter_events``), recordings
    and letters (``filter_records``), Telegram chats (``filter_chats``). Writes each section's
    ``hidden`` and recounts the totals from what is kept; ``category_id``/``username`` of the chat
    rows are dropped. Failure -> ``PrivacyError`` (the caller withholds the whole digest)."""
    stop_words()   # an unreadable list withholds even an empty day
    out = dict(digest)
    timeline = digest.get('timeline') or []
    kept_events, hidden_events = filter_events(
        [r for r in timeline if r.get('kind') == 'event'], db_path=db_path)
    kept_recs, hidden_recs = filter_records(
        [r for r in timeline if r.get('kind') == 'recording'], db_path=db_path)
    by_event = {e['id']: e for e in kept_events}
    rec_ids = {id(r) for r in kept_recs}
    out['timeline'] = [by_event[r['id']] if r.get('kind') == 'event' else r for r in timeline
                       if (r.get('kind') == 'event' and r.get('id') in by_event) or id(r) in rec_ids]
    out['calendar'] = {**digest.get('calendar', {}), 'hidden': hidden_events + hidden_recs}

    tg = dict(digest.get('telegram') or {})
    chats = tg.get('top') or []
    kept_chats = filter_chats(chats, db_path=db_path) if chats else []
    tg['top'] = [{k: v for k, v in c.items() if k not in ('category_id', 'username')} for c in kept_chats]
    tg['hidden'] = len(chats) - len(kept_chats)
    tg['messages'] = sum(c.get('count', 0) for c in kept_chats)
    tg['chats'] = len(kept_chats)
    out['telegram'] = tg

    mail = dict(digest.get('mail') or {})
    kept_mail, hidden_mail = filter_records(mail.get('items') or [], db_path=db_path,
                                            text_keys=('title', 'sender'))
    mail['items'], mail['hidden'], mail['count'] = kept_mail, hidden_mail, len(kept_mail)
    out['mail'] = mail
    return out


def screen_chunk_allowed(chunk: dict, private: set, words: list[str], mode: str) -> bool:
    """May a chunk from on-screen text (speaker='екран') be given out via MCP?
    Other chunks are not affected by the filter."""
    if (chunk.get('speaker') or '') != SCREEN_SPEAKER:
        return True
    if mode == 'off':
        return False
    if chunk.get('transcription_id') in private:
        return False
    return not has_stop_word(chunk.get('text') or chunk.get('excerpt') or '', words)


def filter_screen_chunks(db_path: str, chunks: list) -> tuple[list, int]:
    """→ (allowed chunks, how many removed). Check failure — remove all on-screen ones."""
    screen = [c for c in chunks if (c.get('speaker') or '') == SCREEN_SPEAKER]
    if not screen:
        return chunks, 0
    try:
        mode = visual_mode()
        words = stop_words()
        private = private_tids(db_path, [c.get('transcription_id') for c in screen])
        kept = [c for c in chunks if screen_chunk_allowed(c, private, words, mode)]
    except PrivacyError:
        kept = [c for c in chunks if (c.get('speaker') or '') != SCREEN_SPEAKER]
    return kept, len(chunks) - len(kept)
