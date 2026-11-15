"""Several phrasings and exclusion of seen chunks in one search (spec search-multi-query).

`retrieval.search(variants=..., exclude_chunk_ids=...)` fuses extra phrasings through the same
RRF as the C7 rewrite and drops already-seen chunks before the caps, so a follow-up round still
fills `top_k`. The endpoint parses `alt`/`exclude`; the MCP tool forwards `queries`/
`exclude_chunk_ids`. FTS is real; embeddings are off (FTS-only), as in test_retrieval.
"""
import sqlite3

import pytest
from flask import Flask

import mcp_server as m
from app.blueprints.memory import memory_bp
from app.db.migrations import init_database
from app.services import embeddings, retrieval


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(embeddings, "is_available", lambda: False)
    retrieval._reset_vector_cache()
    path = str(tmp_path / "mq.db")
    init_database(path)
    return path


def _add_tx(path, name):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO transcriptions (source_type, source_name, transcript_text) VALUES ('file', ?, 'x')",
        (name,))
    conn.commit()
    tid = cur.lastrowid
    conn.close()
    return tid


def _add_chunk(path, tid, idx, text):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO chunks (transcription_id, chunk_index, start_time, end_time, text) "
        "VALUES (?, ?, ?, ?, ?)", (tid, idx, float(idx), idx + 1.0, text))
    conn.commit()
    cid = cur.lastrowid
    conn.close()
    return cid


def _ids(res):
    return {c["chunk_id"] if "chunk_id" in c else c["id"] for c in res["chunks"]}


def test_variant_phrasing_adds_hits_of_its_own(db):
    a = _add_chunk(db, _add_tx(db, "A"), 0, "рішення про бюджет фонду")
    b = _add_chunk(db, _add_tx(db, "B"), 0, "решение по смете фонда")

    plain = retrieval.search(db, "бюджет")
    assert _ids(plain) == {a}

    fused = retrieval.search(db, "бюджет", variants=["смете"])
    assert _ids(fused) == {a, b}
    assert "fts" in fused["chunks"][0]["matched_by"]


def test_default_call_is_unchanged(db):
    tid = _add_tx(db, "A")
    for i in range(4):
        _add_chunk(db, tid, i, f"бюджет фонду {i}")
    base = retrieval.search(db, "бюджет", top_k=3)
    same = retrieval.search(db, "бюджет", top_k=3, variants=None, exclude_chunk_ids=None)
    assert [c["text"] for c in base["chunks"]] == [c["text"] for c in same["chunks"]]


def test_excluded_chunks_never_come_back_and_top_k_is_refilled(db):
    tid = _add_tx(db, "One meeting")
    ids = [_add_chunk(db, tid, i, f"бюджет фонду пункт {i}") for i in range(5)]

    res = retrieval.search(db, "бюджет", top_k=3, exclude_chunk_ids=ids[:2])
    got = _ids(res)
    assert not got & set(ids[:2])
    # Exclusion runs before the per-meeting cap: the round still fills top_k.
    assert got == set(ids[2:])


def test_exclusion_alone_finds_the_next_ones(db):
    a = _add_chunk(db, _add_tx(db, "A"), 0, "бюджет фонду")
    res = retrieval.search(db, "бюджет", exclude_chunk_ids=[a])
    assert res["chunks"] == []


# ------------------------------------------------------------------ HTTP


@pytest.fixture
def client(db, monkeypatch):
    seen = {}

    def fake_search(db_path, q, **kw):
        seen.update(kw, q=q)
        return {"query": q, "chunks": [], "vector_available": False}

    monkeypatch.setattr(retrieval, "search", fake_search)
    app = Flask(__name__)
    app.config["DATABASE"] = db
    app.register_blueprint(memory_bp)
    return app.test_client(), seen


def test_endpoint_parses_alt_and_exclude(client):
    c, seen = client
    long = "я" * 700
    r = c.get("/api/memory/search", query_string=[
        ("q", "бюджет"), ("alt", "смета"), ("alt", "  "), ("alt", long),
        ("alt", "budget"), ("alt", "fourth"), ("exclude", "5, 7,9")])
    assert r.status_code == 200
    assert seen["variants"] == ["смета", "я" * 500, "budget"]
    assert seen["exclude_chunk_ids"] == [5, 7, 9]


def test_endpoint_without_new_params_passes_none(client):
    c, seen = client
    assert c.get("/api/memory/search?q=x").status_code == 200
    assert seen["variants"] is None and seen["exclude_chunk_ids"] is None


def test_endpoint_rejects_non_integer_exclude(client):
    c, _ = client
    r = c.get("/api/memory/search?q=x&exclude=1,abc")
    assert r.status_code == 400
    assert r.get_json()["success"] is False


def test_endpoint_rejects_too_many_excluded(client):
    c, _ = client
    many = ",".join(str(i) for i in range(501))
    assert c.get(f"/api/memory/search?q=x&exclude={many}").status_code == 400


# ------------------------------------------------------------------ MCP


def test_mcp_search_archive_forwards_queries_and_exclusion(monkeypatch):
    calls = []

    def fake_api(method, path, params=None, **kw):
        calls.append(params)
        return {"query": "q", "chunks": []}

    monkeypatch.setattr(m, "_api", fake_api)
    m.search_archive("бюджет", queries=["смета", "budget"], exclude_chunk_ids=[3, 4])
    assert calls[-1]["alt"] == ["смета", "budget"]
    assert calls[-1]["exclude"] == "3,4"

    m.search_archive("бюджет")
    assert "alt" not in calls[-1] and "exclude" not in calls[-1]
