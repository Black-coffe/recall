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

import json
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


# ============================================================ Anthropic egress (privacy-whole-1128)

#: Record columns a stop word is looked for in: what an entry point could send of the record or
#: an MCP read tool could return (the summary and the segments with their speaker labels included).
_RECORD_TEXT_COLS = ('transcript_text', 'polished_text', 'title', 'description', 'source_name',
                     'tg_chat_title', 'tg_sender', 'mail_subject', 'mail_from', 'summary_json',
                     'segments')


_JSON_COLS = ('summary_json', 'segments')


def _plain(col: str, value):
    """A JSON column as readable text: segments may be stored with ASCII escapes, so a stop word
    is looked for in the decoded value. Unparseable JSON is scanned as it is."""
    if col in _JSON_COLS and isinstance(value, str) and value:
        try:
            return json.dumps(json.loads(value), ensure_ascii=False)
        except (ValueError, TypeError):
            return value
    return value


def _record_text_cols(conn) -> list[str]:
    """The ``_RECORD_TEXT_COLS`` this database has (an old one may lack some). No table -> error."""
    have = {r[1] for r in conn.execute('PRAGMA table_info(transcriptions)')}
    if not have:
        raise PrivacyError('table transcriptions is missing')
    return [c for c in _RECORD_TEXT_COLS if c in have]


def private_records_conn(conn, tids: Iterable[int]) -> set[int]:
    """Which of the records are private on an open connection: in a private direction
    (descendants included) or with a stop word in any of their text columns. Computed per call
    from the current category, nothing is stored. Any failure -> ``PrivacyError``."""
    tids = sorted({int(t) for t in tids if t is not None})
    if not tids:
        return set()
    words = stop_words()
    try:
        cats = private_category_ids(conn)
        out: set[int] = set()
        for i in range(0, len(tids), 500):
            part = tids[i:i + 500]
            marks = ','.join('?' * len(part))
            if cats:
                out.update(r[0] for r in conn.execute(
                    f'SELECT id FROM transcriptions WHERE id IN ({marks}) AND category_id IN '
                    f'({",".join("?" * len(cats))})', [*part, *sorted(cats)]))
            if words:
                cols = _record_text_cols(conn)
                for r in conn.execute(f'SELECT id, {", ".join(cols)} FROM transcriptions '
                                      f'WHERE id IN ({marks})', part):
                    if any(has_stop_word(_plain(c, v), words) for c, v in zip(cols, tuple(r)[1:])):
                        out.add(r[0])
        return out
    except Exception as e:  # noqa: BLE001 - any check failure = nothing goes out
        logger.warning("privacy: records not verified (%s) - not sending", e)
        raise PrivacyError(str(e)) from e


def private_records(db_path: str, tids: Iterable[int]) -> set[int]:
    """``private_records_conn`` on its own connection. Failure -> ``PrivacyError``."""
    tids = list(tids)
    if not [t for t in tids if t is not None]:
        return set()
    try:
        with get_db_connection(db_path) as conn:
            return private_records_conn(conn, tids)
    except PrivacyError:
        raise
    except Exception as e:  # noqa: BLE001 - the connection itself failed
        logger.warning("privacy: records not verified (%s) - not sending", e)
        raise PrivacyError(str(e)) from e


def cloud_allowed(db_path: str, tids: Iterable[int]) -> set[int]:
    """The records whose text may go to Anthropic (the given ones minus the private ones).
    Failure -> ``PrivacyError``: the caller sends nothing."""
    ids = {int(t) for t in tids if t is not None}
    return ids - private_records(db_path, ids)


def record_allowed(db_path: str, tid: int) -> bool:
    """May this record's text go to Anthropic? Failure -> ``PrivacyError``."""
    return int(tid) in cloud_allowed(db_path, [tid])


def chat_is_private(db_path: str, chat_id) -> bool:
    """A monitored Telegram chat filed under a private direction. Failure -> ``PrivacyError``."""
    if chat_id is None:
        return False
    try:
        with get_db_connection(db_path) as conn:
            cats = private_category_ids(conn)
            if not cats:
                return False
            row = conn.execute('SELECT category_id FROM tg_monitored_chats WHERE chat_id = ?',
                               (int(chat_id),)).fetchone()
    except Exception as e:  # noqa: BLE001 - any check failure = nothing goes out
        logger.warning("privacy: chat not verified (%s) - not sending", e)
        raise PrivacyError(str(e)) from e
    return bool(row) and row[0] in cats


def category_is_private(db_path: str, category_id) -> bool:
    """A direction (or project) in the private list or under it. Failure -> ``PrivacyError``."""
    if category_id is None:
        return False
    try:
        with get_db_connection(db_path) as conn:
            return int(category_id) in private_category_ids(conn)
    except Exception as e:  # noqa: BLE001 - any check failure = nothing goes out
        logger.warning("privacy: direction not verified (%s) - not sending", e)
        raise PrivacyError(str(e)) from e


def cloud_blocked(db_path: str, *, tid=None, category_id=None, chat_id=None,
                  texts: Iterable[Optional[str]] = ()) -> bool:
    """For text that is not (yet) a record: True when it must not go to Anthropic - the record
    ``tid`` is private, ``category_id`` is a private direction, ``chat_id`` a chat filed under one,
    or any of ``texts`` has a stop word. Failure -> ``PrivacyError``."""
    words = stop_words()
    if any(has_stop_word(t, words) for t in texts):
        return True
    if tid is not None and not record_allowed(db_path, tid):
        return True
    return category_is_private(db_path, category_id) or chat_is_private(db_path, chat_id)


def _chunk_texts(ch: dict) -> list:
    out = [ch.get('text'), ch.get('excerpt'), ch.get('source_name'), ch.get('display_name'),
           ch.get('tg_chat_title'), ch.get('target_label'), ch.get('speaker')]
    thread = ch.get('thread') or {}
    out.append(thread.get('label'))
    return out


def _thread_message_allowed(m: dict, private: set, words: list) -> bool:
    """A thread message may go with its chunk: its record is not private (a neighbour without a
    record id is not sent; the hit's record is the chunk's own, already checked) and neither its
    text nor its sender has a stop word."""
    tid = m.get('transcription_id')
    if tid is None and not m.get('is_hit'):
        return False
    if tid is not None and tid in private:
        return False
    return not has_stop_word(m.get('text'), words) and not has_stop_word(m.get('sender'), words)


def cloud_chunks(db_path: str, chunks: list) -> tuple[list, int]:
    """Retrieval chunks (and attached comments) whose text may go to Anthropic -> (kept, hidden).
    A chunk goes when its record is not private and its own text has no stop word; a comment
    chunk also needs a target that is not private (``private_comment_ids``); Telegram
    thread messages are dropped from a kept chunk (a copy) when their own record is private,
    their text or sender has a stop word, or a neighbour carries no record id (fail closed).
    One ``private_records`` call covers the chunks and their thread messages. Failure ->
    ``PrivacyError``: the caller sends nothing."""
    if not chunks:
        return [], 0
    words = stop_words()
    tids = [c.get('transcription_id') for c in chunks]
    for c in chunks:
        tids.extend(m.get('transcription_id') for m in (c.get('thread') or {}).get('messages') or ())
    private = private_records(db_path, tids)
    # a comment chunk speaks about its target card: a task, a thread, a file... (fail closed)
    notes = [c for c in chunks if c.get('source_type') == 'comment']
    hidden_notes = private_comment_ids(db_path, [c.get('comment_id') for c in notes])
    kept = []
    for ch in chunks:
        if ch.get('transcription_id') in private:
            continue
        if ch.get('source_type') == 'comment' and (ch.get('comment_id') is None
                                                   or ch.get('comment_id') in hidden_notes):
            continue
        if any(has_stop_word(t, words) for t in _chunk_texts(ch)):
            continue
        thread = ch.get('thread')
        if thread and thread.get('messages'):
            msgs = [m for m in thread['messages'] if _thread_message_allowed(m, private, words)]
            if len(msgs) != len(thread['messages']):
                ch = {**ch, 'thread': {**thread, 'messages': msgs}}
        kept.append(ch)
    return kept, len(chunks) - len(kept)


# ============================================================ MCP read tools (privacy-whole-1128)
# A record that is private for Anthropic (``private_records``) does not exist for a non-UI reader
# either: MCP read tools and the app routes they proxy drop it. The web UI still shows it.

def private_category_sql(conn, col: str = 'category_id') -> tuple[str, list]:
    """`` AND (<col> IS NULL OR <col> NOT IN (...))`` over the private directions, or ``''`` when
    there are none: lets a list leave private-direction records out of its own count. Failure ->
    ``PrivacyError``."""
    try:
        cats = sorted(private_category_ids(conn))
    except Exception as e:  # noqa: BLE001 - any check failure = hide
        logger.warning("privacy: directions not verified (%s) - hiding", e)
        raise PrivacyError(str(e)) from e
    if not cats:
        return '', []
    return f' AND ({col} IS NULL OR {col} NOT IN ({",".join("?" * len(cats))}))', cats


def filter_rows(db_path: str, rows: list, *, key: str = 'transcription_id',
                text_keys: tuple = ()) -> tuple[list, int]:
    """Rows a non-UI reader may see -> (kept, hidden): a row bound to a private record (``key``)
    is dropped, so is a row with a stop word in any of ``text_keys``. A row without a record stays.
    Failure -> ``PrivacyError`` (the caller hides every row)."""
    if not rows:
        return [], 0
    words = stop_words()
    private = private_records(db_path, [r.get(key) for r in rows if isinstance(r, dict)])
    kept = [r for r in rows if isinstance(r, dict) and r.get(key) not in private
            and not any(has_stop_word(r.get(k) if isinstance(r.get(k), str) else None, words)
                        for k in text_keys)]
    return kept, len(rows) - len(kept)


def filter_collected(db_path: str, collected: dict) -> dict:
    """``research.collect`` output without private records; stats recounted from what is kept.
    Failure -> ``PrivacyError``."""
    records = collected.get('records') or []
    kept, _hidden = filter_rows(db_path, records, key='id')
    by_source: dict = {}
    for r in kept:
        by_source[r.get('source_type')] = by_source.get(r.get('source_type'), 0) + 1
    return {**collected, 'records': kept,
            'stats': {'records': len(kept), 'mentions': sum(r.get('mentions') or 0 for r in kept),
                      'by_source': by_source}}


def hidden_entities(db_path: str, entity_ids: Iterable[int]) -> set[int]:
    """Graph entities known only from private records: every live record they are linked to is
    private. An entity with no linked record stays. Failure -> ``PrivacyError``."""
    ids = sorted({int(e) for e in entity_ids if e is not None})
    if not ids:
        return set()
    try:
        links: dict = {}
        with get_db_connection(db_path) as conn:
            for i in range(0, len(ids), 500):
                part = ids[i:i + 500]
                for r in conn.execute(
                        'SELECT me.entity_id, me.transcription_id FROM meeting_entities me '
                        'JOIN transcriptions t ON t.id = me.transcription_id '
                        f'WHERE t.deleted_at IS NULL AND me.entity_id IN ({",".join("?" * len(part))})',
                        part):
                    links.setdefault(r[0], set()).add(r[1])
    except Exception as e:  # noqa: BLE001 - any check failure = hide
        logger.warning("privacy: entities not verified (%s) - hiding", e)
        raise PrivacyError(str(e)) from e
    if not links:
        return set()
    private = private_records(db_path, set().union(*links.values()))
    return {eid for eid, tids in links.items() if tids <= private}


def private_comment_ids(db_path: str, comment_ids: Iterable[int]) -> set[int]:
    """Comments that speak about something a non-UI reader must not see: a private record (itself,
    a task's record, a Telegram thread's records, a Media Library file's or a recording session's
    transcript), a thread or session held under a private direction, an entity known only from
    private records, a private direction itself. A comment whose target cannot be resolved (no
    such comment or card, an unknown target type) counts as private. ``speaker`` targets a voice
    profile, not a record, and stays. The body's stop words are the caller's check.
    Failure -> ``PrivacyError``."""
    ids = sorted({int(i) for i in comment_ids if i is not None})
    if not ids:
        return set()
    hidden: set[int] = set()
    recs: dict = {}
    ents: dict = {}
    try:
        with get_db_connection(db_path) as conn:
            cats = private_category_ids(conn)
            rows = {r[0]: r for r in conn.execute(
                'SELECT id, target_type, target_id, target_key FROM comments '
                f'WHERE id IN ({",".join("?" * len(ids))})', ids)}
            for cid in ids:
                row = rows.get(cid)
                if row is None:
                    hidden.add(cid)
                    continue
                kind, tid, key = row[1], row[2], row[3]
                if kind == 'transcription':
                    recs[cid] = [tid]
                elif kind == 'action_item':
                    got = conn.execute('SELECT transcription_id FROM action_items WHERE id = ?',
                                       (tid,)).fetchone()
                    if got is None:
                        hidden.add(cid)
                    else:
                        recs[cid] = [got[0]]
                elif kind == 'tg_thread':
                    th = conn.execute('SELECT chat_id, category_id FROM tg_threads WHERE id = ?',
                                      (tid,)).fetchone()
                    chat = th and conn.execute('SELECT category_id FROM tg_monitored_chats '
                                               'WHERE chat_id = ?', (th[0],)).fetchone()
                    if th is None or th[1] in cats or (chat and chat[0] in cats):
                        hidden.add(cid)
                    else:
                        recs[cid] = [r[0] for r in conn.execute(
                            'SELECT id FROM transcriptions WHERE tg_thread_id = ?', (tid,))]
                elif kind == 'audio_download':
                    a = conn.execute('SELECT file_path, category_id FROM audio_downloads WHERE id = ?',
                                     (tid,)).fetchone()
                    if a is None or a[1] in cats:
                        hidden.add(cid)
                    else:
                        recs[cid] = [r[0] for r in conn.execute(
                            'SELECT id FROM transcriptions WHERE file_path = ?', (a[0],))] if a[0] else []
                elif kind == 'recording_session':
                    if not key:
                        hidden.add(cid)
                        continue
                    found: list = []
                    for a in conn.execute('SELECT file_path, category_id FROM audio_downloads '
                                          'WHERE recording_session_id = ?', (key,)):
                        if a[1] in cats:
                            hidden.add(cid)
                        if a[0]:
                            found += [r[0] for r in conn.execute(
                                'SELECT id FROM transcriptions WHERE file_path = ?', (a[0],))]
                    for s in conn.execute('SELECT transcription_id, reingest_transcription_id, '
                                          'category_id FROM copilot_sessions '
                                          'WHERE recording_session_id = ?', (key,)):
                        if s[2] in cats:
                            hidden.add(cid)
                        found += [s[0], s[1]]
                    recs[cid] = found
                elif kind == 'entity':
                    ents[cid] = tid
                elif kind == 'category':
                    if tid in cats:
                        hidden.add(cid)
                elif kind != 'speaker':
                    hidden.add(cid)          # a target type this check does not know: fail closed
            private = private_records_conn(conn, [t for ts in recs.values() for t in ts])
    except PrivacyError:
        raise
    except Exception as e:  # noqa: BLE001 - any check failure = hide
        logger.warning("privacy: comment targets not verified (%s) - hiding", e)
        raise PrivacyError(str(e)) from e
    hidden |= {cid for cid, ts in recs.items() if any(t in private for t in ts if t is not None)}
    if ents:
        gone = hidden_entities(db_path, ents.values())
        hidden |= {cid for cid, eid in ents.items() if eid in gone}
    return hidden
