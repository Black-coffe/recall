"""document_ingest.ingest_file: filter-before-hash, dedup, flags (no network, fakes only)."""
import inspect
import sqlite3

import pytest

from app.db.migrations import init_database
from app.services import document_ingest as di


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    init_database(path)
    calls = {"enrich": 0, "describe": 0}
    monkeypatch.setattr(di, "submit_enrichment", lambda *a, **k: calls.__setitem__("enrich", calls["enrich"] + 1))
    monkeypatch.setattr(di, "describe_tabular", lambda *a, **k: calls.__setitem__("describe", calls["describe"] + 1) or 0)
    return path, calls


def _file(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_no_flask_import():
    assert "flask" not in inspect.getsource(di)


def test_created_and_duplicate(db, tmp_path):
    path, _ = db
    f = _file(tmp_path, "a.txt", "hello world")
    r1 = di.ingest_file(path, f, original_name="a.txt")
    assert r1["status"] == "created" and r1["transcription_id"]
    r2 = di.ingest_file(path, _file(tmp_path, "b.txt", "hello world"), original_name="b.txt")
    assert r2 == {"status": "duplicate", "transcription_id": r1["transcription_id"]}


def test_text_filter_applies_to_stored_text_and_hash(db, tmp_path):
    path, _ = db
    f = _file(tmp_path, "a.txt", "зустріч з Андрієм завтра")
    flt = lambda t: t.replace("Андрієм", "[NAME]")
    r = di.ingest_file(path, f, original_name="a.txt", text_filter=flt)
    assert r["status"] == "created"
    with sqlite3.connect(path) as c:
        text, h = c.execute("SELECT transcript_text, content_hash FROM transcriptions WHERE id=?",
                            (r["transcription_id"],)).fetchone()
    assert "Андрієм" not in text and "[NAME]" in text
    assert h == di.document_parser.content_hash(text)
    # the same file with the masked token typed literally is a duplicate
    f2 = _file(tmp_path, "b.txt", "зустріч з [NAME] завтра")
    assert di.ingest_file(path, f2, original_name="b.txt")["status"] == "duplicate"


def test_flags_off_skip_enrichment_and_description(db, tmp_path):
    path, calls = db
    di.ingest_file(path, _file(tmp_path, "a.txt", "one"), original_name="a.txt",
                   enrich=False, describe_tables=False)
    assert calls == {"enrich": 0, "describe": 0}
    di.ingest_file(path, _file(tmp_path, "b.txt", "two"), original_name="b.txt")
    assert calls == {"enrich": 1, "describe": 1}


def test_unreadable_and_empty_do_not_raise(db, tmp_path):
    path, _ = db
    assert di.ingest_file(path, str(tmp_path / "missing.txt"), original_name="missing.txt")["status"] == "error"
    assert di.ingest_file(path, _file(tmp_path, "e.txt", "  "), original_name="e.txt")["status"] in ("error", "no_text")
    assert di.ingest_file(path, _file(tmp_path, "x.zzz", "a"), original_name="x.zzz")["status"] == "error"


# ------------------------------------------------------------------ update_in_place (watched-folders-02)

import os

import numpy as np

from app import state
from app.services import embeddings, text_polishing


def _forbid(name):
    def _fail(*a, **k):
        raise AssertionError(f"{name} called with enrich=False")
    return _fail


@pytest.fixture
def embed(monkeypatch):
    monkeypatch.setattr(embeddings, "EMBED_DIM", 4)
    monkeypatch.setattr(embeddings, "is_available", lambda: True)
    monkeypatch.setattr(embeddings, "embed_texts",
                        lambda texts, batch_size=32: np.stack(
                            [np.array([1.0, 0.0, 0.0, 0.0], dtype=np.float32) for _ in texts]))
    monkeypatch.setattr(state, "job_queue", None, raising=False)


@pytest.fixture
def no_claude(monkeypatch):
    """Every Claude entry point fails the test when touched."""
    monkeypatch.setattr(di, "submit_enrichment", _forbid("submit_enrichment"))
    monkeypatch.setattr(di, "describe_tabular", _forbid("describe_tabular"))
    monkeypatch.setattr(text_polishing, "describe_sheets", _forbid("describe_sheets"))
    try:
        import anthropic
        monkeypatch.setattr(anthropic, "Anthropic", _forbid("anthropic.Anthropic"))
    except ImportError:
        pass


def _stat(p):
    with open(p, "rb") as fh:
        return fh.read(), os.stat(p).st_mtime_ns


def _write(p, text):
    with open(p, "w", encoding="utf-8") as fh:
        fh.write(text)


def _seed(path, tmp_path, name, v1):
    """A record from version 1 plus a comment, a bookmark, a tag, a title and a direction."""
    f = _file(tmp_path, name, v1)
    with sqlite3.connect(path) as c:
        cat = c.execute("SELECT id FROM categories ORDER BY id LIMIT 1").fetchone()
    tid = di.ingest_file(path, f, original_name=name, enrich=False, describe_tables=False,
                         category_id=cat[0] if cat else None)["transcription_id"]
    with sqlite3.connect(path) as c:
        c.execute("UPDATE transcriptions SET title='Мій заголовок', description='опис' WHERE id=?", (tid,))
        c.execute("INSERT INTO comments (target_type, target_id, body) VALUES ('transcription', ?, 'нотатка')",
                  (tid,))
        c.execute("INSERT INTO segment_bookmarks (transcription_id, segment_index, segment_start) "
                  "VALUES (?, 0, 0)", (tid,))
        tag = c.execute("INSERT INTO tags (name, name_norm) VALUES ('бюджет', 'бюджет')").lastrowid
        c.execute("INSERT INTO record_tags (transcription_id, tag_id) VALUES (?, ?)", (tid, tag))
        c.commit()
    return f, tid


def _keep(path, tid):
    with sqlite3.connect(path) as c:
        row = c.execute("SELECT title, description, category_id, file_path, source_name FROM transcriptions "
                        "WHERE id=?", (tid,)).fetchone()
        return (row,
                c.execute("SELECT body FROM comments WHERE target_id=?", (tid,)).fetchall(),
                c.execute("SELECT segment_index FROM segment_bookmarks WHERE transcription_id=?", (tid,)).fetchall(),
                c.execute("SELECT tag_id FROM record_tags WHERE transcription_id=?", (tid,)).fetchall())


def _chunks(path, tid):
    with sqlite3.connect(path) as c:
        return [r[0] for r in c.execute("SELECT text FROM chunks WHERE transcription_id=? ORDER BY chunk_index",
                                        (tid,))]


def _stored(path, tid):
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        return dict(c.execute("SELECT * FROM transcriptions WHERE id=?", (tid,)).fetchone())


def _fresh_db(tmp_path):
    path = str(tmp_path / "u.db")
    init_database(path)
    return path


def test_update_in_place_rewrites_the_same_record_without_claude(tmp_path, embed, no_claude):
    path = _fresh_db(tmp_path)
    f, tid = _seed(path, tmp_path, "notes.txt", "перша версія нотаток")
    embeddings.chunk_and_embed_transcription(path, tid)
    assert any("перша" in t for t in _chunks(path, tid))
    kept = _keep(path, tid)
    _write(f, "друга версія нотаток про бюджет")
    before = _stat(f)

    r = di.update_in_place(path, tid, f, enrich=False)

    assert r["status"] == "updated" and r["transcription_id"] == tid
    row = _stored(path, tid)
    assert "друга версія" in row["transcript_text"] and row["segments"] is None
    assert row["content_hash"] == di.document_parser.content_hash(row["transcript_text"])
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT COUNT(*) FROM transcriptions").fetchone()[0] == 1
    chunks = _chunks(path, tid)
    assert chunks and all("перша" not in t for t in chunks) and any("друга" in t for t in chunks)
    assert _keep(path, tid) == kept
    assert _stat(f) == before


def test_update_in_place_tabular_without_claude(tmp_path, embed, no_claude):
    path = _fresh_db(tmp_path)
    f, tid = _seed(path, tmp_path, "t.csv", "a,b\n1,2\n")
    _write(f, "a,b\n3,4\n5,6\n")
    before = _stat(f)
    assert di.update_in_place(path, tid, f, enrich=False)["status"] == "updated"
    assert _stat(f) == before


def test_update_in_place_enrich_submits_what_reparse_submits(tmp_path, monkeypatch, embed):
    path = _fresh_db(tmp_path)
    f, tid = _seed(path, tmp_path, "t.csv", "a,b\n1,2\n")
    calls = []
    monkeypatch.setattr(di, "submit_enrichment",
                        lambda t, db, force=False: calls.append(("enrich", t, db, force)) or "queued")
    monkeypatch.setattr(di, "describe_tabular", lambda parsed, **k: calls.append(("describe",)) or 0)
    # unchanged text + force: still the forced Claude pass
    r = di.update_in_place(path, tid, f, enrich=True, force=True)
    assert r["status"] == "updated" and r["enrichment"] == "queued"
    assert calls == [("describe",), ("enrich", tid, path, True)]
    calls.clear()
    _write(f, "a,b\n9,9\n")
    di.update_in_place(path, tid, f, enrich=True, describe_tables=False)
    assert calls == [("enrich", tid, path, False)]
    calls.clear()
    _write(f, "a,b\n8,8\n")
    di.update_in_place(path, tid, f, enrich=False, describe_tables=True)
    assert calls == []


def test_update_in_place_outcomes_never_touch_the_file(tmp_path, embed, no_claude, monkeypatch):
    path = _fresh_db(tmp_path)
    f, tid = _seed(path, tmp_path, "n.txt", "стабільний текст")
    embeddings.chunk_and_embed_transcription(path, tid)
    before = _stat(f)
    chunks = _chunks(path, tid)
    row = _stored(path, tid)

    assert di.update_in_place(path, tid, f)["status"] == "unchanged"
    assert _stored(path, tid) == row and _chunks(path, tid) == chunks and _stat(f) == before

    _write(f, "   ")
    before = _stat(f)
    assert di.update_in_place(path, tid, f)["status"] == "no_text"
    assert _stored(path, tid) == row and _chunks(path, tid) == chunks and _stat(f) == before

    def _boom(*a, **k):
        raise RuntimeError("parser exploded")

    monkeypatch.setattr(di.document_parser, "parse_document", _boom)
    assert di.update_in_place(path, tid, f)["status"] == "error"
    assert _stat(f) == before

    assert di.update_in_place(path, 999999, f)["status"] == "missing"
    with sqlite3.connect(path) as c:
        c.execute("UPDATE transcriptions SET deleted_at = 1 WHERE id=?", (tid,))
        c.commit()
    assert di.update_in_place(path, tid, f)["status"] == "missing"
    assert _stat(f) == before


def test_update_in_place_text_filter_masks_before_compare_and_store(tmp_path, embed, no_claude):
    path = _fresh_db(tmp_path)
    f, tid = _seed(path, tmp_path, "keys.txt", "first notes")
    _write(f, "second notes\npassword: Hunter2Secret!\n")
    r = di.update_in_place(path, tid, f, enrich=False, text_filter=lambda t: t.replace("Hunter2Secret!", "***"))
    assert r["status"] == "updated"
    row = _stored(path, tid)
    assert "Hunter2Secret!" not in row["transcript_text"] and "***" in row["transcript_text"]
    assert row["content_hash"] == di.document_parser.content_hash(row["transcript_text"])
