"""privacy-whole-1128 S1: the text of a private record never goes to Anthropic.

A private record = a record in a private direction (``RECALL_PRIVATE_CATEGORIES`` with
descendants) or a record whose text has a ``private.txt`` stop word. Each record-bound Claude
entry point is driven with one private and one public record against a fake client: the
private one never reaches the client and answers "private", the public one still does. An
unreadable ``private.txt`` refuses (fail closed). The last test walks every Anthropic call site
in the app and requires it in the guarded or record-free list below.
"""
from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from app.db.migrations import init_database
from app.services import privacy, text_polishing
from app.services.retrieval import attach_thread_context as _REAL_ATTACH_THREAD

ROOT = Path(__file__).resolve().parents[1]

PRIVATE_CAT = 2          # «Особисте» from the migrations
PUBLIC_CAT = 5           # «Фріланс»
PRIVATE_TEXT = "Секретна розмова про спадщину " * 20
PUBLIC_TEXT = "Обговорення кошторису проєкту на третій квартал " * 20
STOP_WORD = "Петренко"


class FakeSent(Exception):
    """Raised by the fake client after recording the request: the text reached Anthropic."""


class FakeClient:
    def __init__(self):
        self.calls: list[dict] = []

    def with_options(self, **_kw):
        return self

    @property
    def messages(self):
        return self

    def create(self, **kw):
        self.calls.append(kw)
        raise FakeSent("sent")

    def stream(self, **kw):
        self.calls.append(kw)
        raise FakeSent("sent")


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "r.db")
    init_database(path)
    monkeypatch.delenv("RECALL_PRIVATE_CATEGORIES", raising=False)
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    return path


@pytest.fixture
def claude(monkeypatch):
    client = FakeClient()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(text_polishing, "_get_client", lambda: client)
    from app.services import embeddings
    monkeypatch.setattr(embeddings, "is_available", lambda: False)
    return client


def _add(db, text, *, category_id=None, source_type="file", name="запис", **cols):
    conn = sqlite3.connect(db)
    fields = {"source_type": source_type, "source_name": name, "transcript_text": text,
              "category_id": category_id, **cols}
    cur = conn.execute(
        f"INSERT INTO transcriptions ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
        list(fields.values()))
    conn.commit()
    conn.close()
    return cur.lastrowid


def _words(tmp_path, *words):
    (tmp_path / "private.txt").write_text("\n".join(words), encoding="utf-8")


def _unreadable(tmp_path):
    (tmp_path / "private.txt").write_bytes(b"\xff\xfe\xfa bad")


def _sent_text(client) -> str:
    return json.dumps(client.calls, ensure_ascii=False, default=str)


# ============================================================ privacy core

def test_cloud_allowed_drops_direction_and_stop_word(db, tmp_path):
    _words(tmp_path, STOP_WORD)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    by_dir = _add(db, PUBLIC_TEXT, category_id=PRIVATE_CAT)
    by_word = _add(db, f"Дзвінок з {STOP_WORD.upper()} щодо оплати", category_id=PUBLIC_CAT)
    by_title = _add(db, PUBLIC_TEXT, category_id=None, title=f"Зустріч {STOP_WORD}")
    assert privacy.cloud_allowed(db, [pub, by_dir, by_word, by_title]) == {pub}
    assert privacy.record_allowed(db, pub) is True
    assert privacy.record_allowed(db, by_word) is False


def test_cloud_allowed_follows_a_move_at_once(db):
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    assert privacy.record_allowed(db, tid) is True
    conn = sqlite3.connect(db)
    conn.execute("UPDATE transcriptions SET category_id = ? WHERE id = ?", (PRIVATE_CAT, tid))
    conn.commit()
    conn.close()
    assert privacy.record_allowed(db, tid) is False


def test_cloud_allowed_fails_closed(db, tmp_path):
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    _unreadable(tmp_path)
    with pytest.raises(privacy.PrivacyError):
        privacy.cloud_allowed(db, [tid])


# ============================================================ enrichment

def test_enrichment_card_skips_private_record(db, claude):
    from app.services import enrichment
    tid = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    res = enrichment.enrich_transcription(db, tid, force=True)
    assert res["card"]["status"] == "skipped"
    assert res["card"]["reason"] == "private"
    assert claude.calls == []


def test_enrichment_card_skips_stop_word_record(db, claude, tmp_path):
    from app.services import enrichment
    _words(tmp_path, STOP_WORD)
    tid = _add(db, f"{PUBLIC_TEXT} {STOP_WORD}", category_id=PUBLIC_CAT)
    res = enrichment.enrich_transcription(db, tid)
    assert res["card"]["reason"] == "private"
    assert claude.calls == []


def test_enrichment_card_public_record_reaches_claude(db, claude):
    from app.services import enrichment
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    res = enrichment.enrich_transcription(db, tid)
    assert res["card"]["status"] == "retry_needed"
    assert len(claude.calls) == 1


def test_enrichment_fails_closed(db, claude, tmp_path):
    from app.services import enrichment
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    _unreadable(tmp_path)
    res = enrichment.enrich_transcription(db, tid)
    assert res["card"]["status"] == "skipped"
    assert res["card"]["reason"] == "privacy_unverified"
    assert claude.calls == []


def test_enrichment_backfill_skips_private_without_error(db, claude):
    from app.services import enrichment
    _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    res = enrichment.backfill(db)
    assert res["failed"] == 0
    assert claude.calls == []


# ============================================================ transcript_ai

_KINDS = [("polish", None), ("summarize", None), ("translate", "en"), ("topics", None)]


@pytest.mark.parametrize("kind,lang", _KINDS, ids=[k for k, _ in _KINDS])
def test_transcript_ai_refuses_private_record(db, claude, kind, lang):
    from app.services import transcript_ai
    tid = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    with pytest.raises(transcript_ai.TranscriptAIError) as e:
        transcript_ai.run(kind, tid, target_lang=lang, force=True, db_path=db)
    assert e.value.code == "PRIVATE_RECORD"
    assert e.value.status == 403
    assert claude.calls == []


@pytest.mark.parametrize("kind,lang", _KINDS, ids=[k for k, _ in _KINDS])
def test_transcript_ai_public_record_reaches_claude(db, claude, kind, lang):
    from app.services import transcript_ai
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    with pytest.raises(transcript_ai.TranscriptAIError) as e:
        transcript_ai.run(kind, tid, target_lang=lang, force=True, db_path=db)
    assert e.value.code == "INTERNAL_ERROR"
    assert len(claude.calls) == 1


def test_transcript_ai_fails_closed(db, claude, tmp_path):
    from app.services import transcript_ai
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    _unreadable(tmp_path)
    with pytest.raises(transcript_ai.TranscriptAIError) as e:
        transcript_ai.run("summarize", tid, force=True, db_path=db)
    assert e.value.code == "PRIVATE_RECORD"
    assert claude.calls == []


def test_transcript_ai_cached_answer_still_served_for_private(db, claude):
    from app.services import transcript_ai
    tid = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT, polished_text="Готовий текст.")
    out = transcript_ai.run("polish", tid, db_path=db)
    assert out["cached"] is True
    assert claude.calls == []


# ============================================================ comments

def test_comment_analysis_skips_comment_on_private_record(db, claude):
    from app.services import comments
    tid = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    cm = comments.create(db, "transcription", tid, "Треба передзвонити юристу до пʼятниці")
    res = comments.analyze(db, cm["id"])
    assert res["status"] == "skipped"
    assert res["reason"] == "private"
    assert claude.calls == []


def test_comment_analysis_skips_stop_word_body(db, claude, tmp_path):
    from app.services import comments
    _words(tmp_path, STOP_WORD)
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    cm = comments.create(db, "transcription", tid, f"Передзвонити {STOP_WORD}")
    res = comments.analyze(db, cm["id"])
    assert res["reason"] == "private"
    assert claude.calls == []


def test_comment_analysis_public_reaches_claude(db, claude):
    from app.services import comments
    tid = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    cm = comments.create(db, "transcription", tid, "Надіслати кошторис до пʼятниці")
    res = comments.analyze(db, cm["id"])
    assert res["status"] == "retry_needed"
    assert len(claude.calls) == 1


# ============================================================ document tables

def _sheet(text="| Стаття | Сума |\n|---|---|\n| Оренда | 100 |"):
    return {"doc_type": "xlsx", "text": text,
            "blocks": [{"section": "Бюджет", "page": 1, "rows": 2, "cols": 2, "text": text}]}


def test_sheet_description_skips_private_direction(db, claude):
    from app.services import document_ingest
    assert document_ingest.describe_tabular(_sheet(), db_path=db, category_id=PRIVATE_CAT) == 0
    assert claude.calls == []


def test_sheet_description_skips_private_chat(db, claude):
    from app.services import document_ingest
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled, category_id) "
                 "VALUES (-100, 'Сімейний чат', 1, ?)", (PRIVATE_CAT,))
    conn.commit()
    conn.close()
    assert document_ingest.describe_tabular(_sheet(), db_path=db, chat_id=-100) == 0
    assert claude.calls == []


def test_sheet_description_skips_stop_word(db, claude, tmp_path):
    from app.services import document_ingest
    _words(tmp_path, STOP_WORD)
    parsed = _sheet(f"| Хто | Сума |\n|---|---|\n| {STOP_WORD} | 100 |")
    assert document_ingest.describe_tabular(parsed, db_path=db, category_id=PUBLIC_CAT) == 0
    assert claude.calls == []


def test_sheet_description_public_reaches_claude(db, claude):
    from app.services import document_ingest
    document_ingest.describe_tabular(_sheet(), db_path=db, category_id=PUBLIC_CAT)
    assert len(claude.calls) == 1


def test_sheet_description_fails_closed(db, claude, tmp_path):
    from app.services import document_ingest
    _unreadable(tmp_path)
    assert document_ingest.describe_tabular(_sheet(), db_path=db, category_id=PUBLIC_CAT) == 0
    assert claude.calls == []


# ============================================================ Telegram tasks + thread summaries

def _thread(db, category_id, text=PUBLIC_TEXT):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled, category_id) "
                 "VALUES (-200, 'Робочий чат', 1, ?)", (category_id,))
    cur = conn.execute("INSERT INTO tg_threads (chat_id, label, msg_count, triage) "
                       "VALUES (-200, 'Нитка', 2, 'yes')")
    th = cur.lastrowid
    conn.commit()
    conn.close()
    for i in range(2):
        _add(db, text, category_id=category_id, source_type="telegram", name="[TG] чат",
             tg_chat_id=-200, tg_chat_title="Робочий чат", tg_sender="Іван",
             tg_date=f"2026-11-0{i + 1}T10:00:00", tg_thread_id=th, tg_message_id=i + 1)
    return th


def test_tg_tasks_skip_private_thread(db, claude):
    from app.services import tg_tasks
    th = _thread(db, PRIVATE_CAT)
    res = tg_tasks.extract_thread(db, th)
    assert res["status"] == "private"
    assert claude.calls == []


def test_tg_tasks_public_thread_reaches_claude(db, claude):
    from app.services import tg_tasks
    th = _thread(db, PUBLIC_CAT)
    res = tg_tasks.extract_thread(db, th)
    assert res["status"] == "retry_needed"
    assert len(claude.calls) == 1


def test_tg_tasks_drop_stop_word_message(db, claude, tmp_path):
    from app.services import tg_tasks
    _words(tmp_path, STOP_WORD)
    th = _thread(db, PUBLIC_CAT)
    _add(db, f"Зателефонуй {STOP_WORD}", category_id=PUBLIC_CAT, source_type="telegram",
         tg_chat_id=-200, tg_sender="Іван", tg_date="2026-11-03T10:00:00", tg_thread_id=th,
         tg_message_id=3)
    tg_tasks.extract_thread(db, th)
    assert len(claude.calls) == 1
    assert STOP_WORD not in _sent_text(claude)


def test_tg_tasks_fail_closed(db, claude, tmp_path):
    from app.services import tg_tasks
    th = _thread(db, PUBLIC_CAT)
    _unreadable(tmp_path)
    res = tg_tasks.extract_thread(db, th)
    assert res["status"] == "privacy_unverified"
    assert claude.calls == []


def test_thread_summary_skips_private_thread(db, claude):
    from app.db.connection import get_db_connection
    from app.services import summaries
    th = _thread(db, PRIVATE_CAT)
    with get_db_connection(db) as conn:
        res = summaries.summarize_thread(conn, th)
    assert res["status"] == "private"
    assert claude.calls == []


def test_thread_summary_public_reaches_claude(db, claude):
    from app.db.connection import get_db_connection
    from app.services import summaries
    th = _thread(db, PUBLIC_CAT)
    with get_db_connection(db) as conn:
        res = summaries.summarize_thread(conn, th)
    assert res["status"] == "failed"
    assert len(claude.calls) == 1


def test_thread_summary_fails_closed(db, claude, tmp_path):
    from app.db.connection import get_db_connection
    from app.services import summaries
    th = _thread(db, PUBLIC_CAT)
    _unreadable(tmp_path)
    with get_db_connection(db) as conn:
        res = summaries.summarize_thread(conn, th)
    assert res["status"] == "privacy_unverified"
    assert claude.calls == []


# ============================================================ RAG answers

def _chunk(tid, text, source_type="file"):
    return {"chunk_id": tid * 10, "transcription_id": tid, "text": text,
            "source_type": source_type, "source_name": "запис", "score": 0.9}


@pytest.fixture
def search(monkeypatch):
    from app.services import rag, retrieval
    box = {"chunks": []}
    monkeypatch.setattr(retrieval, "search", lambda *a, **k: {"chunks": list(box["chunks"]),
                                                              "vector_available": True})
    monkeypatch.setattr(retrieval, "attach_thread_context", lambda db, chunks: chunks)
    monkeypatch.setattr(retrieval, "attach_comments", lambda db, chunks: [])
    monkeypatch.setattr(rag.time, "sleep", lambda s: None)
    return box


@pytest.mark.parametrize("channel", ["ui", "mcp"])
def test_rag_answer_drops_private_chunks(db, claude, search, channel):
    from app.services import rag
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    search["chunks"] = [_chunk(priv, "спадщина і заповіт"), _chunk(pub, "кошторис на квартал")]
    with pytest.raises(FakeSent):
        rag.answer_question(db, "що вирішили?", channel=channel)
    assert len(claude.calls) == 1
    sent = _sent_text(claude)
    assert "кошторис на квартал" in sent
    assert "спадщина" not in sent


@pytest.mark.parametrize("channel", ["ui", "mcp"])
def test_rag_answer_only_private_never_calls(db, claude, search, channel):
    from app.services import rag
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    search["chunks"] = [_chunk(priv, "спадщина і заповіт")]
    res = rag.answer_question(db, "що вирішили?", channel=channel)
    assert res["found"] == 0
    assert claude.calls == []


@pytest.mark.parametrize("channel", ["ui", "mcp"])
def test_rag_stream_drops_private_chunks(db, claude, search, channel):
    from app.services import rag
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    search["chunks"] = [_chunk(priv, "спадщина і заповіт"), _chunk(pub, "кошторис на квартал")]
    frames = "".join(rag.answer_question_stream(db, "що вирішили?", channel=channel))
    assert len(claude.calls) == 1
    assert "спадщина" not in _sent_text(claude)
    assert "спадщина" not in frames


def test_rag_drops_stop_word_in_thread_message(db, claude, search, tmp_path):
    from app.services import rag
    _words(tmp_path, STOP_WORD)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT, source_type="telegram")
    ch = _chunk(pub, "кошторис на квартал", source_type="telegram")
    ch["thread"] = {"messages": [{"text": "кошторис на квартал", "is_hit": True},
                                 {"text": f"а {STOP_WORD} не заплатив"}]}
    search["chunks"] = [ch]
    with pytest.raises(FakeSent):
        rag.answer_question(db, "що вирішили?")
    assert STOP_WORD not in _sent_text(claude)


def test_rag_fails_closed(db, claude, search, tmp_path):
    from app.services import rag
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    search["chunks"] = [_chunk(pub, "кошторис на квартал")]
    _unreadable(tmp_path)
    with pytest.raises(privacy.PrivacyError):
        rag.answer_question(db, "що вирішили?")
    frames = "".join(rag.answer_question_stream(db, "що вирішили?"))
    assert "event: error" in frames
    assert claude.calls == []


# ============================================================ thread neighbours (N64b)

NEIGHBOUR_PRIVATE = "Нотаріус чекає документи на спадщину"
NEIGHBOUR_PUBLIC = "Кошторис погоджено, підписуємо в понеділок"


def _mixed_thread(db):
    """A thread of three messages: the public hit, a neighbour filed under a private direction
    (no stop word anywhere) and a public neighbour. -> (hit chunk, private neighbour id)."""
    conn = sqlite3.connect(db)
    cur = conn.execute("INSERT INTO tg_threads (chat_id, label, msg_count, triage) "
                       "VALUES (-300, 'Нитка', 3, 'yes')")
    th = cur.lastrowid
    conn.commit()
    conn.close()
    rows = [(PUBLIC_CAT, "Коли підписуємо кошторис?"), (PRIVATE_CAT, NEIGHBOUR_PRIVATE),
            (PUBLIC_CAT, NEIGHBOUR_PUBLIC)]
    tids = [_add(db, text, category_id=cat, source_type="telegram", name="[TG] чат",
                 tg_chat_id=-300, tg_chat_title="Робочий чат", tg_sender="Іван",
                 tg_date=f"2026-11-0{i + 1}T10:00:00", tg_thread_id=th, tg_message_id=i + 1)
            for i, (cat, text) in enumerate(rows)]
    hit = {**_chunk(tids[0], "Коли підписуємо кошторис?", source_type="telegram"),
           "tg_thread_id": th, "tg_message_id": 1}
    return hit, tids[1]


def test_thread_neighbour_in_private_direction_dropped_by_cloud_chunks(db):
    from app.services import retrieval
    hit, priv = _mixed_thread(db)
    chunks = retrieval.attach_thread_context(db, [hit])
    assert {m.get("transcription_id") for m in chunks[0]["thread"]["messages"]} >= {priv}
    kept, hidden = privacy.cloud_chunks(db, chunks)
    assert hidden == 0
    texts = [m["text"] for m in kept[0]["thread"]["messages"]]
    assert NEIGHBOUR_PRIVATE not in texts
    assert NEIGHBOUR_PUBLIC in texts


def test_thread_neighbour_without_id_dropped(db):
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT, source_type="telegram")
    ch = _chunk(pub, "кошторис на квартал", source_type="telegram")
    ch["thread"] = {"messages": [{"text": "кошторис на квартал", "is_hit": True,
                                  "transcription_id": pub},
                                 {"text": "сусід без запису"}]}
    kept, _hidden = privacy.cloud_chunks(db, [ch])
    assert [m["text"] for m in kept[0]["thread"]["messages"]] == ["кошторис на квартал"]


def test_rag_thread_neighbour_in_private_direction_never_reaches_claude(db, claude, search,
                                                                         monkeypatch):
    from app.services import rag, retrieval
    monkeypatch.setattr(retrieval, "attach_thread_context", _REAL_ATTACH_THREAD)
    hit, _priv = _mixed_thread(db)
    search["chunks"] = [hit]
    with pytest.raises(FakeSent):
        rag.answer_question(db, "коли підписуємо?")
    sent = _sent_text(claude)
    assert NEIGHBOUR_PUBLIC in sent
    assert NEIGHBOUR_PRIVATE not in sent


def test_thread_neighbour_check_fails_closed(db, monkeypatch):
    from app.services import retrieval
    hit, _priv = _mixed_thread(db)
    chunks = retrieval.attach_thread_context(db, [hit])
    real = privacy.private_records

    def failing(db_path, tids):
        tids = list(tids)
        if any(t != hit["transcription_id"] for t in tids if t is not None):
            raise privacy.PrivacyError("neighbours not verified")
        return real(db_path, tids)

    monkeypatch.setattr(privacy, "private_records", failing)
    with pytest.raises(privacy.PrivacyError):
        privacy.cloud_chunks(db, chunks)


# ============================================================ research summary

def _record(tid, text):
    return {"id": tid, "source_type": "file", "title": "запис", "date_sort": "2026-11-01",
            "date_display": "2026-11-01", "who": None, "category_name": None,
            "file_path": None, "mentions": 1, "fragments": [text], "title_only": False}


@pytest.fixture
def collected(monkeypatch):
    from app.services import research
    box = {"records": []}
    monkeypatch.setattr(research, "collect", lambda *a, **k: {
        "records": list(box["records"]),
        "stats": {"records": len(box["records"]), "mentions": 1, "by_source": {"file": 1}}})
    return box


def test_research_summary_drops_private_records(db, claude, collected):
    from app.services import research
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    collected["records"] = [_record(priv, "кошторис і спадщина"), _record(pub, "кошторис на квартал")]
    "".join(research.summarize_stream(db, "кошторис"))
    assert len(claude.calls) == 1
    assert "спадщина" not in _sent_text(claude)


def test_research_summary_only_private_never_calls(db, claude, collected):
    from app.services import research
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    collected["records"] = [_record(priv, "кошторис і спадщина")]
    frames = "".join(research.summarize_stream(db, "кошторис"))
    assert "event: error" in frames
    assert claude.calls == []


def test_research_summary_fails_closed(db, claude, collected, tmp_path):
    from app.services import research
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    collected["records"] = [_record(pub, "кошторис на квартал")]
    _unreadable(tmp_path)
    frames = "".join(research.summarize_stream(db, "кошторис"))
    assert "event: error" in frames
    assert claude.calls == []


# ============================================================ scope --claude

@pytest.fixture
def knn(monkeypatch):
    from app.services import categorize
    monkeypatch.setattr(categorize, "suggest_category", lambda db, tid: {
        "suggestion": {"category_id": 1},
        "candidates": [{"category_id": 1, "name": "Фонд Робота", "score": 0.5},
                       {"category_id": 3, "name": "AI / професія", "score": 0.5}]})


def test_scope_claude_skips_stop_word_record(db, claude, knn, tmp_path):
    from app.services import scope
    _words(tmp_path, STOP_WORD)
    _add(db, f"{PUBLIC_TEXT} {STOP_WORD}", name="нарада", embedded_at="2026-11-01")
    scope.label_uncategorized(db, use_claude=True, min_confidence=0.99, dry_run=True)
    assert claude.calls == []


def test_scope_claude_public_record_reaches_claude(db, claude, knn):
    from app.services import scope
    _add(db, PUBLIC_TEXT, name="нарада", embedded_at="2026-11-01")
    scope.label_uncategorized(db, use_claude=True, min_confidence=0.99, dry_run=True)
    assert len(claude.calls) == 1


def test_scope_claude_fails_closed(db, claude, knn, tmp_path):
    from app.services import scope
    _add(db, PUBLIC_TEXT, name="нарада", embedded_at="2026-11-01")
    _unreadable(tmp_path)
    scope.label_uncategorized(db, use_claude=True, min_confidence=0.99, dry_run=True)
    assert claude.calls == []


# ============================================================ video frames (Claude vision)

def test_video_claude_backend_falls_back_to_local_for_private(db):
    from app.services import video_analysis
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT, source_type="recording")
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT, source_type="recording")
    assert video_analysis.cloud_vision_backend(db, priv, "claude") == "local"
    assert video_analysis.cloud_vision_backend(db, pub, "claude") == "claude"
    assert video_analysis.cloud_vision_backend(db, priv, "local") == "local"


def test_video_claude_backend_fails_closed(db, tmp_path):
    from app.services import video_analysis
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT, source_type="recording")
    _unreadable(tmp_path)
    assert video_analysis.cloud_vision_backend(db, pub, "claude") == "local"


# ============================================================ UI mark

def test_history_list_marks_private_records(db):
    from flask import Flask
    from app.blueprints.transcription import transcription_bp
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    app = Flask(__name__)
    app.register_blueprint(transcription_bp)
    app.config.update(TESTING=True, DATABASE=db)
    from app.core import auth
    # the UI token: a non-UI caller does not see a private record at all (S2)
    items = app.test_client().get("/api/history?per_page=50",
                                  headers={auth.UI_TOKEN_HEADER: auth.ui_token()}).get_json()["transcriptions"]
    marks = {it["id"]: it.get("private") for it in items}
    assert marks == {priv: True, pub: False}


def test_library_shows_not_enriched_private_label():
    view = (ROOT / "static/js/recall/views/library.js").read_text(encoding="utf-8")
    i18n = (ROOT / "static/js/recall/i18n/library.js").read_text(encoding="utf-8")
    assert "t.private" in view and "library.lib.notEnrichedPrivate" in view
    assert i18n.count('"library.lib.notEnrichedPrivate"') == 2


# ============================================================ every call site is listed

#: Files that build an Anthropic client, call ``messages.create/stream`` or hand record text to a
#: ``text_polishing`` / ``video_vision`` call. "guarded": the file must use the marker (the privacy
#: check sits before the call). "record-free": what it sends instead of record text.
GUARDED = {
    "app/services/comments.py": "privacy.",
    "app/services/document_ingest.py": "privacy.",
    "app/services/enrichment.py": "privacy.",
    "app/services/rag.py": "privacy.",
    "app/services/research.py": "privacy.",
    "app/services/scope.py": "privacy.",
    "app/services/summaries.py": "privacy.",
    "app/services/tg_tasks.py": "privacy.",
    "app/services/transcript_ai.py": "privacy.",
    "app/services/video_analysis.py": "privacy.",
    "app/services/pipes.py": "pipes_privacy.",          # filters before the bot call (K4)
    "app/services/copilot/escalate.py": "privacy.cloud_chunks",   # archive evidence of a call
}
RECORD_FREE = {
    "app/services/text_polishing.py": "the shared client and prompt builders; callers are listed",
    "app/services/video_vision.py": "the vision backend; its callers are listed",
    "app/services/query_rewrite.py": "sends the owner's question only",
    "app/blueprints/settings_api.py": "key check with a fixed prompt",
    "app/services/doc_vision.py": "the picture backend; its only caller, "
                                  "document_ingest.describe_visuals, turns Claude off for a private "
                                  "document (test_doc_vision_has_one_guarded_caller)",
    "app/services/live_missed.py": "live call: no direction yet (out of scope)",
}

_RECORD_FNS = {"polish_diarized_transcript", "polish_transcript", "summarize_transcript",
               "translate_transcript", "extract_topics", "analyze_sentiment",
               "extract_meeting_card", "extract_comment_items", "describe_sheets",
               "extract_chat_tasks", "describe_frame", "_stream_with_retry", "_get_client"}


def _is_site(node: ast.Call) -> bool:
    f = node.func
    name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
    if name == "Anthropic" or name in _RECORD_FNS:
        return True
    return (isinstance(f, ast.Attribute) and name in ("create", "stream")
            and isinstance(f.value, ast.Attribute) and f.value.attr == "messages")


def call_site_files(root: Path) -> set[str]:
    files = list((root / "app").rglob("*.py")) + list(root.glob("*.py"))
    out = set()
    for p in files:
        if p.name.startswith("test_"):
            continue
        try:
            tree = ast.parse(p.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        if any(isinstance(n, ast.Call) and _is_site(n) for n in ast.walk(tree)):
            out.add(p.relative_to(root).as_posix())
    return out


def unlisted(root: Path) -> set[str]:
    return call_site_files(root) - set(GUARDED) - set(RECORD_FREE)


def test_every_anthropic_call_site_is_listed():
    assert unlisted(ROOT) == set()


def test_guarded_files_use_their_check():
    missing = {f for f, marker in GUARDED.items()
               if marker not in (ROOT / f).read_text(encoding="utf-8")}
    assert missing == set()


def test_doc_vision_has_one_guarded_caller():
    """`doc_vision.describe` sends pictures with the document's title and nearby text: its only
    caller must be `describe_visuals`, which runs the privacy check before it."""
    callers = {p.relative_to(ROOT).as_posix() for p in [*(ROOT / "app").rglob("*.py"), *ROOT.glob("*.py")]
               if not p.name.startswith("test_") and "doc_vision.describe(" in p.read_text(encoding="utf-8")}
    assert callers == {"app/services/document_ingest.py"}
    src = (ROOT / "app/services/document_ingest.py").read_text(encoding="utf-8")
    body = src[src.index("def describe_visuals("):]
    assert body.index("_pictures_claude_ok(") < body.index("doc_vision.describe(")


def test_unlisted_call_site_is_caught(tmp_path):
    (tmp_path / "app" / "services").mkdir(parents=True)
    (tmp_path / "app" / "services" / "newbie.py").write_text(
        "def go(client, text):\n    return client.messages.create(messages=[text])\n",
        encoding="utf-8")
    assert unlisted(tmp_path) == {"app/services/newbie.py"}


# ============================================================ review round 1: document pictures

class _Pic:
    page, image_hash, title = 1, "h1", ""


@pytest.fixture
def pictures(monkeypatch, tmp_path):
    """A PDF with one picture; `doc_vision.describe` records the `allow_claude` it was given."""
    from app.services import doc_pictures, doc_vision, document_ingest, document_parser
    seen: list = []
    monkeypatch.setattr(doc_pictures, "extract", lambda *a, **k: {"pictures": [_Pic()], "stats": {}})
    monkeypatch.setattr(doc_vision, "describe", lambda pics, **kw: seen.append(kw["allow_claude"])
                        or {"descriptions": {}, "stats": {}})
    counter = iter(range(1000))
    monkeypatch.setattr(document_parser, "parse_document", lambda path, filename=None: {
        "text": f"{PUBLIC_TEXT} {next(counter)}", "doc_type": "pdf",
        "blocks": [{"text": PUBLIC_TEXT, "page": 1, "section": None}],
        "content_hash": f"hash-{next(counter)}", "char_count": 10})
    monkeypatch.setattr(document_ingest, "submit_enrichment", lambda *a, **k: None)
    monkeypatch.setattr(document_ingest, "_embed_only", lambda *a, **k: None)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4")
    return {"seen": seen, "pdf": str(pdf)}


def test_doc_pictures_of_private_direction_stay_local_on_ingest(db, pictures):
    from app.services import document_ingest
    document_ingest.ingest_file(db, pictures["pdf"], original_name="doc.pdf", category_id=PRIVATE_CAT)
    document_ingest.ingest_file(db, pictures["pdf"], original_name="doc.pdf", category_id=PUBLIC_CAT)
    assert pictures["seen"] == [False, True]


def test_doc_pictures_of_private_record_stay_local_on_update(db, pictures):
    from app.services import document_ingest
    priv = _add(db, "старий текст", category_id=PRIVATE_CAT, source_type="document")
    pub = _add(db, "старий текст", category_id=PUBLIC_CAT, source_type="document")
    document_ingest.update_in_place(db, priv, pictures["pdf"], filename="doc.pdf", enrich=True)
    document_ingest.update_in_place(db, pub, pictures["pdf"], filename="doc.pdf", enrich=True)
    assert pictures["seen"] == [False, True]


def test_doc_pictures_stay_local_when_privacy_check_fails(db, pictures, tmp_path):
    from app.services import document_ingest
    _unreadable(tmp_path)
    document_ingest.ingest_file(db, pictures["pdf"], original_name="doc.pdf", category_id=PUBLIC_CAT)
    assert pictures["seen"] == [False]


def test_doc_pictures_upload_route_follows_the_direction(db, pictures, monkeypatch):
    from flask import Flask
    from app.blueprints import documents
    monkeypatch.setattr(documents, "_describe_tabular", lambda *a, **k: 0)
    monkeypatch.setattr(documents, "_submit_enrichment", lambda *a, **k: "queued")
    monkeypatch.setattr(documents.state, "metrics", type("M", (), {"inc": lambda *a, **k: None})())
    app = Flask(__name__)
    app.register_blueprint(documents.documents_bp)
    app.config.update(TESTING=True, DATABASE=db, DOCUMENTS_FOLDER=str(Path(pictures["pdf"]).parent))
    client = app.test_client()
    for cat in (PRIVATE_CAT, PUBLIC_CAT):
        with open(pictures["pdf"], "rb") as fh:
            client.post("/api/documents/upload", data={"document": (fh, "doc.pdf"), "category_id": str(cat),
                                                          "force": "1"},
                        content_type="multipart/form-data")
    assert pictures["seen"] == [False, True]


# ============================================================ review round 1: copilot escalation

def _ev(tid, text):
    return {"chunk_id": tid * 10, "transcription_id": tid, "text": text,
            "source_name": "запис", "meeting_date": "2026-11-01"}


def test_copilot_verify_sends_only_public_evidence(db, claude):
    from app.services.copilot.escalate import Escalator
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    esc = Escalator(client_factory=lambda: claude, db_path=db)
    esc.verify(insight={"kind": "fact", "text": "чернетка"},
               evidence_chunks=[_ev(priv, "PRIVATE спадщина"), _ev(pub, "PUBLIC кошторис")])
    sent = _sent_text(claude)
    assert "PUBLIC кошторис" in sent and "PRIVATE" not in sent


def test_copilot_sweep_sends_only_public_chunks(db, claude):
    from app.services.copilot.escalate import Escalator
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    esc = Escalator(client_factory=lambda: claude, db_path=db)
    esc.sweep(window="розмова", chunks=[_ev(priv, "PRIVATE спадщина"), _ev(pub, "PUBLIC кошторис")])
    sent = _sent_text(claude)
    assert "PUBLIC кошторис" in sent and "PRIVATE" not in sent


def test_copilot_only_private_evidence_never_calls(db, claude):
    from app.services.copilot.escalate import Escalator
    priv = _add(db, PRIVATE_TEXT, category_id=PRIVATE_CAT)
    esc = Escalator(client_factory=lambda: claude, db_path=db)
    assert esc.verify(insight={"kind": "fact", "text": "чернетка"},
                      evidence_chunks=[_ev(priv, "PRIVATE спадщина")]) is None
    assert esc.sweep(window="розмова", chunks=[_ev(priv, "PRIVATE спадщина")]) is None
    assert claude.calls == []


def test_copilot_escalation_fails_closed(db, claude, tmp_path):
    from app.services.copilot.escalate import Escalator
    pub = _add(db, PUBLIC_TEXT, category_id=PUBLIC_CAT)
    _unreadable(tmp_path)
    esc = Escalator(client_factory=lambda: claude, db_path=db)
    assert esc.verify(insight={"kind": "fact", "text": "чернетка"},
                      evidence_chunks=[_ev(pub, "PUBLIC кошторис")]) is None
    assert esc.sweep(window="розмова", chunks=[_ev(pub, "PUBLIC кошторис")]) is None
    assert claude.calls == []


def test_copilot_worker_builds_its_escalator_with_the_db(tmp_path):
    from app.services.copilot.worker import CopilotWorker
    w = CopilotWorker(broker=None, live_transcribe_worker=None, recording_service=None,
                      copilot_service=None, dispatcher=None, db_path=str(tmp_path / "r.db"))
    assert w._get_escalator()._db_path == str(tmp_path / "r.db")
