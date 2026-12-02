"""Spec editable-title-description, story 04: `display_name`/`title`/`description`
in the MCP read tools.

Direct-DB tools (`get_transcript`, `list_recent`, the resource `recall://transcript/{id}`)
are checked on a temporary SQLite (`init_database`), without a running app.py.
Proxy tools (`search_archive`, `ask_archive`) are checked with a mocked `_api()` —
the tool only repackages the JSON of app.py and does not compute display_name itself, so the test catches
exactly the loss of the field on repackaging, not its computation.

Cyrillic fixtures — the same lesson as in `tests/test_record_meta.py`
(`plan-dictated-sql-ignored-own-memory`).
"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import mcp_server as m
from tests.test_mcp_registry import load_mcp_copy
from app.db.migrations import init_database
from app.utils.proc import NO_WINDOW

_REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def db(tmp_path: Path, monkeypatch) -> str:
    path = str(tmp_path / "record_meta.db")
    init_database(path)
    monkeypatch.setattr(m, "DB_PATH", path)
    return path


def _add(db_path, *, source_name="Дзвінок із Барʼєрами.mp3",
         text="Обговорили бюджет Барселони", title=None, description=None,
         source_type="file"):
    conn = sqlite3.connect(db_path)
    cur = conn.execute(
        "INSERT INTO transcriptions (source_type, source_name, transcript_text, "
        "title, description) VALUES (?, ?, ?, ?, ?)",
        (source_type, source_name, text, title, description),
    )
    tid = cur.lastrowid
    conn.commit()
    conn.close()
    return tid


# ============================================================
# Direct-DB: get_transcript
# ============================================================

def test_get_transcript_with_title(db):
    tid = _add(db, source_name="call_2026.mp3", title="Нарада щодо Гуцульщини",
               description="Про бюджет")
    d = m.get_transcript(tid)
    assert d["display_name"] == "Нарада щодо Гуцульщини"
    assert d["source_name"] == "call_2026.mp3"
    assert d["title"] == "Нарада щодо Гуцульщини"
    assert d["description"] == "Про бюджет"


def test_get_transcript_without_title_falls_back(db):
    tid = _add(db, source_name="Зустріч з Андрієм.mp3")
    d = m.get_transcript(tid)
    assert d["display_name"] == "Зустріч з Андрієм.mp3"
    assert d["source_name"] == "Зустріч з Андрієм.mp3"
    assert d["title"] is None


# ============================================================
# Direct-DB: list_recent
# ============================================================

def test_list_recent_exposes_meta(db):
    with_title = _add(db, source_name="call_a.mp3", title="Нарада з Іваном",
                      description="Про бюджет")
    without_title = _add(db, source_name="call_b.mp3")
    items = {i["id"]: i for i in m.list_recent(limit=20)["items"]}

    assert items[with_title]["display_name"] == "Нарада з Іваном"
    assert items[with_title]["title"] == "Нарада з Іваном"
    assert items[with_title]["description"] == "Про бюджет"
    assert items[without_title]["display_name"] == "call_b.mp3"
    assert items[without_title]["title"] is None


# ============================================================
# Resource recall://transcript/{id} — the heading
# ============================================================

def test_transcript_resource_header_uses_title(db):
    tid = _add(db, source_name="call_2026.mp3", title="Нарада щодо Гуцульщини",
               text="повний текст")
    md = m.transcript_resource(str(tid))
    assert md.startswith("# Нарада щодо Гуцульщини")


def test_transcript_resource_header_falls_back_to_source_name(db):
    tid = _add(db, source_name="Зустріч з Андрієм.mp3", text="повний текст")
    md = m.transcript_resource(str(tid))
    assert md.startswith("# Зустріч з Андрієм.mp3")


# ============================================================
# Proxy: search_archive/ask_archive do not lose display_name
# ============================================================

def test_search_archive_passes_through_display_name(monkeypatch):
    def fake_api(method, path, **kwargs):
        assert path == "/api/memory/search"
        return {
            "query": "бюджет",
            "vector_available": True,
            "chunks": [{"transcription_id": 1, "source_name": "call_2026.mp3",
                        "display_name": "Нарада щодо Гуцульщини", "text": "..."}],
        }

    monkeypatch.setattr(m, "_api", fake_api)
    res = m.search_archive("бюджет")
    assert res["chunks"][0]["display_name"] == "Нарада щодо Гуцульщини"
    assert res["chunks"][0]["source_name"] == "call_2026.mp3"


def test_ask_archive_passes_through_display_name_in_sources(monkeypatch):
    def fake_api(method, path, **kwargs):
        assert path == "/api/memory/ask"
        return {
            "answer": "...",
            "sources": [{"transcription_id": 1, "source_name": "call_2026.mp3",
                        "display_name": "Нарада щодо Гуцульщини"}],
        }

    monkeypatch.setattr(m, "_api", fake_api)
    res = m.ask_archive("що вирішили по бюджету?")
    assert res["sources"][0]["display_name"] == "Нарада щодо Гуцульщини"


# ============================================================
# about() — the tool count has not changed
# ============================================================

def test_about_bucket_sum_still_matches_registered_count():
    registered = load_mcp_copy()._registered_tool_names()  # full profile, not the developer's .env
    bucketed = list(m._ABOUT_DIRECT_DB) + list(m._ABOUT_PROXY)
    assert len(bucketed) == len(registered)


# ============================================================
# stdio safety: no torch at module level
# ============================================================

def test_import_mcp_server_does_not_import_torch():
    """Gate-9 (finding 1): if `sys.modules` is checked in THE SAME pytest
    process, the result depends on the file collection order — `test_endpoints_smoke.py`
    (earlier alphabetically) imports `app.py` -> `whisper_manager_new` -> torch,
    and torch stays in `sys.modules` for all subsequent tests. A fresh
    subprocess (`sys.executable`) does not inherit that — exactly the isolation promised by
    ACC of story 04 (`python -c "import mcp_server"`)."""
    proc = subprocess.run(
        [sys.executable, "-c",
         "import sys, mcp_server; sys.exit(1 if 'torch' in sys.modules else 0)"],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        creationflags=NO_WINDOW,
        timeout=60,
    )
    assert proc.returncode == 0, (
        f"mcp_server pulled torch into sys.modules of the subprocess "
        f"(stdout={proc.stdout!r} stderr={proc.stderr!r})"
    )


# ============================================================
# Spec roadmap-archive-hygiene, story 03: display names in list_comments,
# get_entity mentions and research_export; list_comments hides the comments
# of a record in the trash (shared `comment_filters.live_target_clause`).
# ============================================================

def _comment(db_path, target_type, target_id, body):
    conn = sqlite3.connect(db_path)
    cur = conn.execute(
        "INSERT INTO comments (target_type, target_id, body) VALUES (?, ?, ?)",
        (target_type, target_id, body))
    cid = cur.lastrowid
    conn.commit()
    conn.close()
    return cid


def _set_deleted(db_path, tid, value):
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE transcriptions SET deleted_at = ? WHERE id = ?", (value, tid))
    conn.commit()
    conn.close()


def _comment_rows(db_path):
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT * FROM comments ORDER BY id").fetchall()
    conn.close()
    return rows


def test_list_comments_target_name_is_display_name(db):
    from app.services import record_meta
    titled = _add(db, source_name="call_2026.mp3", title="Нарада щодо Гуцульщини")
    plain = _add(db, source_name="Зустріч з Андрієм.mp3")
    _comment(db, "transcription", titled, "уточнення до наради")
    _comment(db, "transcription", plain, "уточнення до зустрічі")
    by_target = {c["target_id"]: c for c in m.list_comments()}
    assert by_target[titled]["target_name"] == "Нарада щодо Гуцульщини", (
        "list_comments names the record by source_name")
    assert by_target[titled]["target_name"] == record_meta.display_name(
        {"id": titled, "title": "Нарада щодо Гуцульщини", "source_name": "call_2026.mp3"})
    assert by_target[plain]["target_name"] == "Зустріч з Андрієм.mp3"


def test_list_comments_hides_comments_of_a_record_in_the_trash(db):
    tid = _add(db, source_name="Дзвінок з Оксаною.mp3")
    on_record = _comment(db, "transcription", tid, "коментар до запису")
    on_entity = _comment(db, "entity", tid, "коментар до сутності")
    on_missing = _comment(db, "transcription", 99999, "запис зник")
    before = _comment_rows(db)

    # A comment whose transcription row is gone (purged) stays hidden too.
    assert {c["id"] for c in m.list_comments()} == {on_record, on_entity}
    assert on_missing not in {c["id"] for c in m.list_comments(target_type="transcription")}
    entity_row = next(c for c in m.list_comments() if c["id"] == on_entity)
    assert entity_row["target_name"] is None

    _set_deleted(db, tid, 1763337600.0)
    assert {c["id"] for c in m.list_comments()} == {on_entity}
    assert m.list_comments(target_type="transcription", target_id=tid) == []
    assert [c["id"] for c in m.list_comments(limit=1)] == [on_entity]

    _set_deleted(db, tid, None)
    assert {c["id"] for c in m.list_comments()} == {on_record, on_entity}
    assert _comment_rows(db) == before


def test_get_entity_mentions_use_display_name(db):
    titled = _add(db, source_name="call_2026.mp3", title="Нарада щодо Гуцульщини")
    plain = _add(db, source_name="Зустріч з Андрієм.mp3")
    conn = sqlite3.connect(db)
    eid = conn.execute(
        "INSERT INTO entities (type, canonical_name, normalized_name, mention_count, "
        "meeting_count) VALUES ('project', 'Гуцульщина', 'гуцульщина', 2, 2)").lastrowid
    for tid in (titled, plain):
        conn.execute("INSERT INTO meeting_entities (transcription_id, entity_id, "
                     "mention_count, salience) VALUES (?, ?, 1, 0.5)", (tid, eid))
    conn.commit()
    conn.close()
    names = {r["transcription_id"]: r["source_name"] for r in m.get_entity(eid)["meetings"]}
    assert names == {titled: "Нарада щодо Гуцульщини", plain: "Зустріч з Андрієм.mp3"}


def test_research_export_names_records_by_display_name(db):
    _add(db, source_name="call_2026.mp3", title="Нарада щодо Гуцульщини",
         text="Обговорили ВОДОСПАД і бюджет")
    _add(db, source_name="Зустріч з Андрієм.mp3", text="Ще раз про ВОДОСПАД")
    md = m.research_export("ВОДОСПАД")
    assert "Нарада щодо Гуцульщини" in md
    assert "call_2026.mp3" not in md
    assert "Зустріч з Андрієм.mp3" in md
