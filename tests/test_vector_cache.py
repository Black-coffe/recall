"""Resident vector matrix in retrieval._vector_search (vector-matrix-cache).

The first call loads the current-epoch vectors once; later calls on unchanged data
read no embedding BLOBs and return the same ranking. Writes from another connection
(new chunks, a soft delete, a re-embed) are seen by the next call; an epoch change
drops the cache. Embeddings are mocked (EMBED_DIM=4).
"""
import sqlite3

import numpy as np
import pytest

from app.db.migrations import init_database
from app.services import embeddings, retrieval


def _unit(v):
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "t.db")
    init_database(path)
    return path


@pytest.fixture
def blob_reads(monkeypatch):
    """EMBED_DIM=4, a fixed query vector, and a counter of decoded BLOBs."""
    monkeypatch.setattr(embeddings, "EMBED_DIM", 4)
    monkeypatch.setattr(embeddings, "is_available", lambda: True)
    monkeypatch.setattr(embeddings, "embed_query", lambda q: _unit([1.0, 0.0, 0.0, 0.0]))
    reset = getattr(retrieval, "_reset_vector_cache", lambda: None)
    reset()
    calls = {"n": 0}
    real = embeddings.blob_to_vec

    def counting(blob):
        calls["n"] += 1
        return real(blob)

    monkeypatch.setattr(embeddings, "blob_to_vec", counting)
    yield calls
    reset()


def _exec(path, sql, params=()):
    conn = sqlite3.connect(path)
    cur = conn.execute(sql, params)
    conn.commit()
    rid = cur.lastrowid
    conn.close()
    return rid


def _add_tx(path, name, category_id=None, version=None):
    return _exec(
        path,
        "INSERT INTO transcriptions (source_type, source_name, transcript_text, "
        "category_id, embedding_model, embedding_version) VALUES ('file', ?, 'x', ?, ?, ?)",
        (name, category_id, embeddings.EMBED_MODEL,
         embeddings.EMBED_VERSION if version is None else version))


def _add_chunk(path, tid, idx, vec):
    return _exec(
        path,
        "INSERT INTO chunks (transcription_id, chunk_index, start_time, end_time, text, embedding) "
        "VALUES (?, ?, 0, 1, 't', ?)", (tid, idx, _unit(vec).tobytes()))


def test_second_call_reads_no_blobs_and_returns_same(db, blob_reads):
    t = _add_tx(db, "a")
    for i, v in enumerate([[1, 0, 0, 0], [1, 1, 0, 0], [0, 1, 0, 0]]):
        _add_chunk(db, t, i, v)
    first = retrieval._vector_search(db, "q", 10)
    assert blob_reads["n"] == 3
    second = retrieval._vector_search(db, "q", 10)
    assert second == first
    assert blob_reads["n"] == 3, "the second call decoded embedding BLOBs again"


def test_new_chunk_from_another_connection_is_found(db, blob_reads):
    t = _add_tx(db, "a")
    _add_chunk(db, t, 0, [0, 1, 0, 0])
    retrieval._vector_search(db, "q", 10)
    new_id = _add_chunk(db, t, 1, [1, 0, 0, 0])
    hits = retrieval._vector_search(db, "q", 10)
    assert hits[0][0] == new_id
    assert blob_reads["n"] == 2, "only the new chunk is decoded"


def test_soft_deleted_record_disappears(db, blob_reads):
    keep = _add_tx(db, "keep")
    gone = _add_tx(db, "gone")
    k = _add_chunk(db, keep, 0, [0, 1, 0, 0])
    _add_chunk(db, gone, 0, [1, 0, 0, 0])
    assert len(retrieval._vector_search(db, "q", 10)) == 2
    _exec(db, "UPDATE transcriptions SET deleted_at = CURRENT_TIMESTAMP WHERE id = ?", (gone,))
    assert [cid for cid, _ in retrieval._vector_search(db, "q", 10)] == [k]


def test_reembed_replaces_vectors(db, blob_reads):
    t = _add_tx(db, "a")
    old = _add_chunk(db, t, 0, [1, 0, 0, 0])
    retrieval._vector_search(db, "q", 10)
    _exec(db, "DELETE FROM chunks WHERE transcription_id = ?", (t,))
    new = _add_chunk(db, t, 0, [0, 1, 0, 0])
    hits = retrieval._vector_search(db, "q", 10)
    assert [cid for cid, _ in hits] == [new]
    assert hits[0][1] == pytest.approx(0.0, abs=1e-6)
    assert old != new


def test_epoch_change_resets_cache(db, blob_reads, monkeypatch):
    cur = _add_tx(db, "cur")
    _add_chunk(db, cur, 0, [1, 0, 0, 0])
    nxt = _add_tx(db, "next", version=embeddings.EMBED_VERSION + 1)
    nxt_chunk = _add_chunk(db, nxt, 0, [0, 1, 0, 0])
    assert len(retrieval._vector_search(db, "q", 10)) == 1
    monkeypatch.setattr(embeddings, "EMBED_VERSION", embeddings.EMBED_VERSION + 1)
    assert [cid for cid, _ in retrieval._vector_search(db, "q", 10)] == [nxt_chunk]


def test_filters_match_a_fresh_computation(db, blob_reads):
    conn = sqlite3.connect(db)
    cat = conn.execute("INSERT INTO categories (name) VALUES ('c')").lastrowid
    conn.commit()
    conn.close()
    a = _add_tx(db, "a", category_id=cat)
    b = _add_tx(db, "b")
    ca = _add_chunk(db, a, 0, [1, 1, 0, 0])
    _add_chunk(db, b, 0, [1, 0, 0, 0])
    retrieval._vector_search(db, "q", 10)  # warm the cache unfiltered
    assert [c for c, _ in retrieval._vector_search(db, "q", 10, category_id=cat)] == [ca]
    assert [c for c, _ in retrieval._vector_search(db, "q", 10, scope_tids=[a])] == [ca]
