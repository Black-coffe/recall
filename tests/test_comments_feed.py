"""Comments layer, Wave 6: the feed for the "Comments" page.

The main thing checked here is not the list but the DENOMINATOR and the FACETS. Without them
"5 corrections" reads as the full picture although it is 5 out of 200 — the same trap
that once made `coverage` appear in the digest.
"""
import sqlite3

import pytest
from flask import Flask

from app.blueprints.comments import comments_bp
from app.db.migrations import init_database
from app.services import comments


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "t.db")
    init_database(path)
    return path


@pytest.fixture
def client(db):
    app = Flask(__name__)
    app.config['DATABASE'] = db
    app.register_blueprint(comments_bp)
    return app.test_client(), db


def _add_tx(path, name="Дзвінок"):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO transcriptions (source_type, source_name, transcript_text) "
        "VALUES ('file', ?, 'текст')", (name,))
    tid = cur.lastrowid
    conn.commit(); conn.close()
    return tid


def _seed(db, tid):
    comments.create(db, "transcription", tid, "насправді сума 12k", kind="correction")
    comments.create(db, "transcription", tid, "домовились на понеділок", kind="decision")
    comments.create(db, "transcription", tid, "передзвонити", kind="note")
    comments.create(db, "recording_session", "rec_x", "клієнт передумав",
                    kind="correction", source="live", anchor_time=65.0)


def test_feed_returns_rows_total_and_facets(db):
    tid = _add_tx(db)
    _seed(db, tid)
    d = comments.list_recent(db)
    assert d["total"] == 4
    assert len(d["comments"]) == 4
    assert d["by_kind"] == {"correction": 2, "decision": 1, "note": 1}


def test_facets_ignore_the_kind_filter(db):
    """After picking "corrections" the user must still see how many of the rest there are —
    otherwise there is nowhere to switch."""
    tid = _add_tx(db)
    _seed(db, tid)
    d = comments.list_recent(db, kind="correction")
    assert d["total"] == 2                      # the denominator UNDER the filter
    assert d["by_kind"]["note"] == 1            # facets — without it


def test_facets_do_respect_other_filters(db):
    tid = _add_tx(db)
    _seed(db, tid)
    d = comments.list_recent(db, target_type="recording_session")
    assert d["by_kind"] == {"correction": 1}


def test_feed_carries_target_name(db):
    tid = _add_tx(db, "Розмова з підрядником")
    comments.create(db, "transcription", tid, "уточнення")
    assert comments.list_recent(db)["comments"][0]["target_name"] == "Розмова з підрядником"


def test_feed_names_media_card_and_falls_back(db):
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO audio_downloads (youtube_url, youtube_id, title, "
                 "file_path) VALUES ('u', 'y', 'Аудіозапис', 'f.mp3')")
    aid = conn.execute("SELECT id FROM audio_downloads").fetchone()[0]
    conn.commit(); conn.close()
    comments.create(db, "audio_download", aid, "тут підрядник")
    comments.create(db, "recording_session", "rec_z", "жива", source="live")
    names = {c["body"]: c["target_name"] for c in comments.list_recent(db)["comments"]}
    assert names["тут підрядник"] == "Аудіозапис"
    # A type without its own JOIN is shown as "type #key", not as an empty string.
    assert names["жива"] == "recording_session #rec_z"


def test_feed_search_matches_body(db):
    tid = _add_tx(db)
    _seed(db, tid)
    d = comments.list_recent(db, search="понеділок")
    assert [c["body"] for c in d["comments"]] == ["домовились на понеділок"]
    assert d["total"] == 1


def test_feed_paginates(db):
    tid = _add_tx(db)
    for i in range(7):
        comments.create(db, "transcription", tid, f"коментар {i}")
    first = comments.list_recent(db, limit=3, offset=0)
    second = comments.list_recent(db, limit=3, offset=3)
    assert first["total"] == second["total"] == 7
    assert len(first["comments"]) == len(second["comments"]) == 3
    assert not ({c["id"] for c in first["comments"]}
                & {c["id"] for c in second["comments"]})


def test_feed_orders_newest_first(db):
    tid = _add_tx(db)
    a = comments.create(db, "transcription", tid, "перший")
    b = comments.create(db, "transcription", tid, "другий")
    ids = [c["id"] for c in comments.list_recent(db)["comments"]]
    assert ids[0] == b["id"] and ids[-1] == a["id"]


def test_feed_hides_deleted(db):
    tid = _add_tx(db)
    c = comments.create(db, "transcription", tid, "тимчасове")
    comments.delete(db, c["id"])
    d = comments.list_recent(db)
    assert d["total"] == 0 and d["by_kind"] == {}


# ------------------------------------------------------------------- HTTP

def test_recent_endpoint_shape(client):
    c, db = client
    tid = _add_tx(db)
    _seed(db, tid)
    d = c.get('/api/comments/recent').get_json()
    assert set(d) >= {"comments", "total", "by_kind", "limit", "offset"}
    assert d["total"] == 4


def test_recent_endpoint_filters(client):
    c, db = client
    tid = _add_tx(db)
    _seed(db, tid)
    assert c.get('/api/comments/recent?kind=correction').get_json()["total"] == 2
    assert c.get('/api/comments/recent?search=понеділок').get_json()["total"] == 1
    assert c.get('/api/comments/recent?target_type=recording_session'
                 ).get_json()["total"] == 1
    assert c.get('/api/comments/recent?limit=2&offset=2').get_json()["offset"] == 2


def test_recent_endpoint_limit_is_bounded(client):
    """A ceiling is needed: the page scrolls, it does not dump the archive in one request."""
    c, _ = client
    assert c.get('/api/comments/recent?limit=99999').get_json()["limit"] == 500


# ------------------------------------------- soft-deleted target (P13)

_HIDDEN_MSG = "comment of a soft-deleted transcription is listed"


def _unit4(v):
    import numpy as np
    a = np.asarray(v, dtype=np.float32)
    return a / np.linalg.norm(a)


@pytest.fixture
def fake_embeddings(monkeypatch):
    import numpy as np
    from app.services import embeddings, retrieval
    monkeypatch.setattr(embeddings, "EMBED_DIM", 4)
    monkeypatch.setattr(embeddings, "is_available", lambda: True)
    monkeypatch.setattr(embeddings, "embed_query", lambda q: _unit4([1.0, 0, 0, 0]))
    monkeypatch.setattr(embeddings, "embed_texts",
                        lambda texts, batch_size=32: np.stack(
                            [_unit4([1.0, 0, 0, 0]) for _ in texts]))
    retrieval._reset_vector_cache()
    yield embeddings
    retrieval._reset_vector_cache()


def _set_deleted(path, tid, value):
    conn = sqlite3.connect(path)
    conn.execute("UPDATE transcriptions SET deleted_at = ? WHERE id = ?", (value, tid))
    conn.commit(); conn.close()


def _comments_snapshot(path):
    conn = sqlite3.connect(path)
    rows = conn.execute("SELECT * FROM comments ORDER BY id").fetchall()
    conn.close()
    return rows


def test_comment_of_soft_deleted_transcription_is_hidden_and_comes_back(db, fake_embeddings):
    from app.services import retrieval
    tid = _add_tx(db, "Розмова про бюджет")
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO chunks (transcription_id, chunk_index, start_time, end_time, "
        "speaker, text, embedding) VALUES (?, 0, 0, 10, 'Ви', 'обговорили бюджет', ?)",
        (tid, _unit4([1.0, 0, 0, 0]).tobytes()))
    conn.execute("INSERT INTO audio_downloads (youtube_url, youtube_id, title, "
                 "file_path) VALUES ('u', 'y', 'Аудіозапис', 'f.mp3')")
    aid = conn.execute("SELECT id FROM audio_downloads").fetchone()[0]
    conn.commit(); conn.close()

    on_tx = comments.create(db, "transcription", tid, "насправді бюджет 12 тисяч",
                            kind="correction")
    on_media = comments.create(db, "audio_download", aid, "бюджет у файлі", kind="note")
    comments.index_comment(db, on_tx["id"])
    comments.index_comment(db, on_media["id"])

    def feed_ids():
        return {c["id"] for c in comments.list_recent(db)["comments"]}

    def search_ids(scope=None):
        retrieval._reset_vector_cache()
        res = retrieval.search(db, "бюджет", top_k=10, scope_tids=scope)
        return {c.get("comment_id") for c in res["chunks"]
                if c.get("source_type") == "comment"}

    def attached_ids():
        chunks = [{"transcription_id": tid, "source_type": "transcript"}]
        return {c["comment_id"] for c in retrieval.attach_comments(db, chunks)}

    def visible_everywhere():
        d = comments.list_recent(db)
        assert on_tx["id"] in feed_ids()
        assert d["total"] == 2 and d["by_kind"] == {"correction": 1, "note": 1}
        assert [c["id"] for c in comments.list_for(db, "transcription", tid)] == [on_tx["id"]]
        assert on_tx["id"] in search_ids()
        assert on_tx["id"] in search_ids(scope=[tid])
        assert on_tx["id"] in attached_ids()

    visible_everywhere()
    before = _comments_snapshot(db)

    _set_deleted(db, tid, "2026-11-17 10:00:00")
    d = comments.list_recent(db)
    assert on_tx["id"] not in feed_ids(), _HIDDEN_MSG
    assert d["total"] == 1 and d["by_kind"] == {"note": 1}, _HIDDEN_MSG
    assert comments.list_recent(db, kind="correction")["total"] == 0, _HIDDEN_MSG
    assert comments.list_for(db, "transcription", tid) == [], _HIDDEN_MSG
    assert on_tx["id"] not in search_ids(), _HIDDEN_MSG
    assert on_tx["id"] not in search_ids(scope=[tid]), _HIDDEN_MSG
    assert on_tx["id"] not in attached_ids(), _HIDDEN_MSG
    # A comment on a non-transcription target stays visible.
    assert on_media["id"] in feed_ids()
    assert on_media["id"] in search_ids()
    assert _comments_snapshot(db) == before

    _set_deleted(db, tid, None)
    visible_everywhere()
    assert on_media["id"] in feed_ids()
    assert _comments_snapshot(db) == before


_PURGED_MSG = "comment of a purged transcription is listed"


def test_comment_of_purged_transcription_stays_hidden(db):
    """After the grace purge removes the transcription row, its comment must not come
    back into the feed as "transcription #N"; a comment on another target stays."""
    import time
    from app.services import retention
    tid = _add_tx(db, "Розмова про бюджет")
    on_tx = comments.create(db, "transcription", tid, "насправді бюджет 12 тисяч",
                            kind="correction")
    live = comments.create(db, "recording_session", "rec_p", "жива", source="live")
    _set_deleted(db, tid, time.time() - 999999)
    before = _comments_snapshot(db)

    stats = retention.purge_soft_deleted(db, grace_days=7)
    assert stats["transcriptions_purged"] == 1

    d = comments.list_recent(db)
    ids = {c["id"] for c in d["comments"]}
    assert on_tx["id"] not in ids, _PURGED_MSG
    assert d["total"] == 1 and d["by_kind"] == {"note": 1}, _PURGED_MSG
    assert comments.list_for(db, "transcription", tid) == [], _PURGED_MSG
    assert live["id"] in ids
    # The filter writes nothing: the comment row itself is untouched.
    assert _comments_snapshot(db) == before
