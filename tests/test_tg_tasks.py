"""Tests for commitments from conversations (Wave 5.1).

Both models are mocked — offline, without Ollama and without Claude. We check what
is expensive on live data: a task attaches to a SPECIFIC message
(otherwise 5.2 «where to write» does not exist), a repeated run does not breed duplicates and does not
touch foreign rows, the watermark restrains local calls, and a failure of either
model does not fail the pass and does not corrupt data.
"""
import sqlite3

import pytest

from app.db.migrations import init_database
from app.services import tg_tasks


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "t.db")
    init_database(path)
    return path


def _seed(path, *, chat_id=-100, title="Робочий чат", thread_id=1,
          label="Договір", messages=()):
    """messages = [(sender, text)] — chronologically, one per day."""
    conn = sqlite3.connect(path)
    conn.execute("INSERT OR IGNORE INTO tg_threads (id, chat_id, label, status, "
                 "msg_count, last_date) VALUES (?, ?, ?, 'open', 0, "
                 "'2026-06-10T10:00:00+00:00')", (thread_id, chat_id, label))
    start = conn.execute("SELECT COALESCE(MAX(tg_message_id), 0) FROM transcriptions "
                         "WHERE tg_chat_id = ?", (chat_id,)).fetchone()[0] + 1
    ids = []
    for offset, (sender, text) in enumerate(messages):
        i = start + offset
        cur = conn.execute(
            "INSERT INTO transcriptions (source_type, source_name, transcript_text, "
            "tg_chat_id, tg_chat_title, tg_message_id, tg_date, tg_sender, tg_link, "
            "tg_thread_id) VALUES ('telegram', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"[TG] {text[:20]}", text, chat_id, title, i,
             f"2026-06-{min(i, 28):02d}T10:00:00+00:00", sender,
             f"https://t.me/c/1/{i}", thread_id))
        ids.append(cur.lastrowid)
    conn.execute("UPDATE tg_threads SET msg_count = (SELECT COUNT(*) FROM transcriptions "
                 "WHERE tg_thread_id = ?) WHERE id = ?", (thread_id, thread_id))
    conn.commit()
    conn.close()
    return ids


def _fake_triage(monkeypatch, has_commitment, evidence="бо так"):
    from app.services import local_llm
    monkeypatch.setattr(local_llm, "generate_json", lambda *a, **k: {
        "data": {"has_commitment": has_commitment, "evidence": evidence}})
    monkeypatch.setattr(local_llm, "availability", lambda *a, **k: (True, "OK"))


def _fake_claude(monkeypatch, tasks):
    from app.services import text_polishing
    monkeypatch.setattr(text_polishing, "is_available", lambda: True)
    monkeypatch.setattr(text_polishing, "extract_chat_tasks", lambda *a, **k: {
        "tasks": tasks, "model": "claude-test", "input_tokens": 10,
        "output_tokens": 5, "cache_read_tokens": 0, "cache_creation_tokens": 0})


def _items(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM action_items ORDER BY id").fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ============================================================
# Triage
# ============================================================

def test_triage_writes_verdict_and_watermark(db, monkeypatch):
    _seed(db, messages=[("Адам", "надішлю договір завтра")])
    _fake_triage(monkeypatch, True)
    res = tg_tasks.triage_thread(db, 1)
    assert res["verdict"] == tg_tasks.VERDICT_YES

    conn = sqlite3.connect(db)
    row = conn.execute("SELECT triage, triage_msgs, triage_model FROM tg_threads "
                       "WHERE id = 1").fetchone()
    conn.close()
    assert row[0] == tg_tasks.VERDICT_YES
    assert row[1] == 1, "the watermark = how many messages were seen"
    assert row[2]


def test_triaged_thread_is_not_a_candidate_again(db, monkeypatch):
    """A thread that has not changed does not spend the model again."""
    _seed(db, messages=[("Адам", "ок")])
    _fake_triage(monkeypatch, False)
    tg_tasks.triage_thread(db, 1)
    assert tg_tasks.triage_candidates(db) == []


def test_grown_thread_is_retriaged(db, monkeypatch):
    """An agreement could have been voiced AFTER the verdict."""
    _seed(db, messages=[("Адам", "привіт")])
    _fake_triage(monkeypatch, False)
    tg_tasks.triage_thread(db, 1)
    _seed(db, messages=[("Юля", "зроблю до пʼятниці")])
    assert tg_tasks.triage_candidates(db) == [1]


def test_triage_failure_leaves_thread_a_candidate(db, monkeypatch):
    """A model failure is not a «no commitments» verdict."""
    from app.services import local_llm

    _seed(db, messages=[("Адам", "надішлю")])

    def _boom(*a, **k):
        raise local_llm.LocalLLMError("нема Ollama")

    monkeypatch.setattr(local_llm, "generate_json", _boom)
    res = tg_tasks.triage_thread(db, 1)
    assert res["status"] == "failed"
    assert tg_tasks.triage_candidates(db) == [1]


def test_empty_thread_gets_a_none_verdict_and_leaves_the_queue(db, monkeypatch):
    """A thread with no text has nothing to triage: it is answered `none` without the
    model, so it never keeps a batch slot forever (review round 1)."""
    from app.services import local_llm

    def _never(*a, **k):
        raise AssertionError("the model is not asked about an empty thread")

    monkeypatch.setattr(local_llm, "generate_json", _never)
    _seed(db, messages=[("Адам", ""), ("Юля", "   ")])
    res = tg_tasks.triage_thread(db, 1)
    assert (res["status"], res["verdict"]) == ("ok", tg_tasks.VERDICT_NO)
    conn = sqlite3.connect(db)
    row = conn.execute("SELECT triage, triage_msgs, msg_count FROM tg_threads "
                       "WHERE id = 1").fetchone()
    conn.close()
    assert row == (tg_tasks.VERDICT_NO, 2, 2)
    assert tg_tasks.triage_candidates(db) == []


def test_triage_all_degrades_without_ollama(db, monkeypatch):
    from app.services import local_llm

    _seed(db, messages=[("Адам", "надішлю")])
    monkeypatch.setattr(local_llm, "availability", lambda *a, **k: (False, "нема Ollama"))
    res = tg_tasks.triage_all(db, dry_run=False)
    assert res["skipped"] is True and res["candidates"] == 1


def test_triage_text_previews_documents(db):
    """An 88-thousand-character document must not push the conversation out of the prompt."""
    _seed(db, messages=[("Адам", "д" * 5000), ("Юля", "ок")])
    from app.db.connection import get_db_connection
    with get_db_connection(db) as conn:
        text = tg_tasks._triage_text(tg_tasks.thread_messages(conn, 1))
    assert "Юля: ок" in text, "the last message is visible"
    assert len(text) < 5000


# ============================================================
# Extraction
# ============================================================

def test_task_is_attached_to_the_message_that_voiced_it(db, monkeypatch):
    """Without this 5.2 does not exist: the task must show where exactly to write."""
    ids = _seed(db, messages=[("Адам", "хто зробить кошторис?"),
                              ("Юля", "я зроблю до пʼятниці"),
                              ("Адам", "дякую")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)
    _fake_claude(monkeypatch, [{"task": "Зробити кошторис", "owner": "Юля",
                                "due": "до пʼятниці", "due_date": None, "msg": 2}])
    tg_tasks.extract_thread(db, 1)

    items = _items(db)
    assert len(items) == 1
    assert items[0]["transcription_id"] == ids[1], "Yulia's message, not the first in the thread"
    assert items[0]["owner_name"] == "Юля"
    assert items[0]["source"] == tg_tasks.SOURCE


def test_due_is_expanded_from_the_message_date(db, monkeypatch):
    """The deadline is counted from the date of the REPLY, not from today (Track 1)."""
    _seed(db, messages=[("Юля", "зроблю завтра")])
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "due": "завтра",
                                "due_date": None, "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    item = _items(db)[0]
    assert item["due"] == "завтра"
    assert item["due_date"] == "2026-06-02", "the day after the message date"


def test_model_iso_date_wins_over_parser(db, monkeypatch):
    _seed(db, messages=[("Юля", "зроблю на тому тижні")])
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": None,
                                "due": "на тому тижні", "due_date": "2026-06-08",
                                "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    assert _items(db)[0]["due_date"] == "2026-06-08"


def test_unknown_msg_number_falls_back_to_last_message(db, monkeypatch):
    ids = _seed(db, messages=[("Адам", "перше"), ("Юля", "друге")])
    _fake_claude(monkeypatch, [{"task": "Щось зробити", "owner": None, "due": None,
                                "msg": 99}])
    tg_tasks.extract_thread(db, 1)
    assert _items(db)[0]["transcription_id"] == ids[-1]


def test_placeholder_owner_becomes_null(db, monkeypatch):
    """The string «null» as an assignee name is not an assignee (lesson of Wave 4.5.2)."""
    _seed(db, messages=[("Юля", "зроблю")])
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "null", "due": None, "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    assert _items(db)[0]["owner_name"] is None


def test_empty_task_text_is_dropped(db, monkeypatch):
    _seed(db, messages=[("Юля", "ок")])
    _fake_claude(monkeypatch, [{"task": "   ", "owner": "Юля", "msg": 1},
                               {"task": "Реальна задача", "owner": None, "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    assert [i["task"] for i in _items(db)] == ["Реальна задача"]


def test_rerun_replaces_own_rows_and_spares_foreign(db, monkeypatch):
    """A repeated run does not breed duplicates and does not erase a task from a call card."""
    ids = _seed(db, messages=[("Юля", "зроблю")])
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO action_items (transcription_id, task, status) "
                 "VALUES (?, 'Чужа задача з картки', 'open')", (ids[0],))
    conn.commit()
    conn.close()

    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    tg_tasks.extract_thread(db, 1, model=None)

    tasks = sorted(i["task"] for i in _items(db))
    assert tasks == ["Зробити", "Чужа задача з картки"]


def test_extract_failure_leaves_thread_a_candidate(db, monkeypatch):
    from app.services import text_polishing

    _seed(db, messages=[("Юля", "зроблю")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)

    def _boom(*a, **k):
        raise RuntimeError("Claude лежить")

    monkeypatch.setattr(text_polishing, "is_available", lambda: True)
    monkeypatch.setattr(text_polishing, "extract_chat_tasks", _boom)
    res = tg_tasks.extract_thread(db, 1)
    assert res["status"] == "retry_needed"
    assert tg_tasks.extract_candidates(db) == [1], "the thread waits for the next pass"
    assert _items(db) == []


def test_only_triaged_threads_are_extracted(db, monkeypatch):
    """The Wave 0 guard is lifted selectively, not entirely."""
    _seed(db, messages=[("Адам", "новина дня")], thread_id=1, label="Новини")
    _seed(db, messages=[("Юля", "зроблю")], thread_id=2, label="Кошторис")
    _fake_triage(monkeypatch, False)
    tg_tasks.triage_thread(db, 1)
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 2)
    assert tg_tasks.extract_candidates(db) == [2]


def test_grown_thread_is_extracted_again(db, monkeypatch):
    """New messages are new agreements (or cancellations of old ones)."""
    _seed(db, messages=[("Юля", "зроблю")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    assert tg_tasks.extract_candidates(db) == []

    _seed(db, messages=[("Юля", "уже не треба, скасовуємо")])
    tg_tasks.triage_thread(db, 1)
    assert tg_tasks.extract_candidates(db) == [1]


def test_unchanged_thread_is_not_extracted_twice(db, monkeypatch):
    _seed(db, messages=[("Юля", "зроблю")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    tg_tasks.triage_thread(db, 1)          # repeated triage without new messages
    assert tg_tasks.extract_candidates(db) == []


def test_extract_all_degrades_without_api_key(db, monkeypatch):
    from app.services import text_polishing

    _seed(db, messages=[("Юля", "зроблю")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)
    monkeypatch.setattr(text_polishing, "is_available", lambda: False)
    res = tg_tasks.extract_all(db, dry_run=False)
    assert res["skipped"] is True and res["candidates"] == 1


def test_stats_counts_pipeline(db, monkeypatch):
    _seed(db, messages=[("Юля", "зроблю до пʼятниці")])
    _fake_triage(monkeypatch, True)
    tg_tasks.triage_thread(db, 1)
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля",
                                "due": "до пʼятниці", "msg": 1}])
    tg_tasks.extract_thread(db, 1)

    st = tg_tasks.stats(db)
    assert st["threads"] == 1 and st["triaged"] == 1 and st["commitment"] == 1
    assert st["extracted"] == 1 and st["stale_triage"] == 0
    assert st["tasks"]["total"] == 1 and st["tasks"]["with_owner"] == 1


# ============================================================
# Backlog (tg-passes-pulse-1128 S4)
# ============================================================

def _set_last_date(path, thread_id, when):
    conn = sqlite3.connect(path)
    conn.execute("UPDATE tg_threads SET last_date = ? WHERE id = ?",
                 (when.isoformat(timespec="seconds"), thread_id))
    conn.commit()
    conn.close()


def test_task_from_a_stale_thread_is_marked_backlog(db, monkeypatch):
    from datetime import datetime, timedelta
    now = datetime(2026, 11, 28, 12, 0)
    _seed(db, thread_id=1, messages=[("Юля", "зроблю кошторис")])
    _seed(db, thread_id=2, label="Свіже", messages=[("Адам", "надішлю рахунок")])
    _set_last_date(db, 1, now - timedelta(days=20))
    _set_last_date(db, 2, now - timedelta(days=2))
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "msg": 1}])
    tg_tasks.extract_thread(db, 1, now=now)
    tg_tasks.extract_thread(db, 2, now=now)
    by_tx = {i["transcription_id"]: i["backlog"] for i in _items(db)}
    conn = sqlite3.connect(db)
    tx = dict(conn.execute("SELECT tg_thread_id, id FROM transcriptions").fetchall())
    conn.close()
    assert by_tx[tx[1]] == 1, "the thread was silent for 20 days"
    assert by_tx[tx[2]] == 0, "the thread spoke 2 days ago"


def test_new_message_in_the_thread_clears_backlog(db, monkeypatch):
    from datetime import datetime, timedelta
    from app.services import tg_threads
    ids = _seed(db, messages=[("Юля", "зроблю кошторис")])
    _set_last_date(db, 1, datetime.now() - timedelta(days=20))
    _fake_claude(monkeypatch, [{"task": "Зробити", "owner": "Юля", "msg": 1}])
    tg_tasks.extract_thread(db, 1)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE action_items SET first_shown_at = '2026-10-01T09:00:00'")
    parent = conn.execute("SELECT tg_message_id FROM transcriptions WHERE id = ?",
                          (ids[0],)).fetchone()[0]
    new_id = conn.execute(
        "INSERT INTO transcriptions (source_type, source_name, transcript_text, tg_chat_id, "
        "tg_chat_title, tg_message_id, tg_reply_to, tg_date, tg_sender) "
        "VALUES ('telegram', '[TG] ну що?', 'ну що?', -100, 'Робочий чат', 900, ?, ?, 'Адам')",
        (parent, datetime.now().isoformat(timespec="seconds"))).lastrowid
    conn.commit()
    conn.close()
    assert [i["backlog"] for i in _items(db)] == [1]
    assert tg_threads.assign_incoming(db, new_id) == 1
    item = _items(db)[0]
    assert item["backlog"] == 0, "a new message moves the task into the normal queue"
    assert item["first_shown_at"] is None, "its 3-day window starts again from the next show"
