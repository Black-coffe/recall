"""Tests of the watched-folder registry `app/services/watched_folders.py` (watched-folders-01, plan C1-C4).

Every test works on a temporary SQLite DB and a temporary import root; the real
whisper_history.db is not touched and nothing is scanned or ingested.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from app.db.migrations import init_database
from app.services import watched_folders as wf


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    db = str(tmp_path / "test.db")
    init_database(db)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("RECALL_IMPORT_ROOTS", str(root))
    return db, root


def _category(db: str, name: str = "Docs") -> int:
    conn = sqlite3.connect(db)
    try:
        cid = conn.execute("INSERT INTO categories (name, name_norm) VALUES (?, ?)",
                           (name, name.lower())).lastrowid
        conn.commit()
        return cid
    finally:
        conn.close()


def _record(db: str, name: str = "doc.pdf") -> int:
    conn = sqlite3.connect(db)
    try:
        tid = conn.execute("INSERT INTO transcriptions (source_type, source_name, transcript_text) "
                           "VALUES ('document', ?, 'text')", (name,)).lastrowid
        conn.commit()
        return tid
    finally:
        conn.close()


def _file_row(db: str, folder_id: int, rel: str, status: str, *, tid=None, reason=None,
              missing_since=None, size=10) -> None:
    conn = sqlite3.connect(db)
    try:
        conn.execute("INSERT INTO watched_files (folder_id, rel_path, rel_key, status, reason, "
                     "transcription_id, missing_since, size_bytes, first_seen_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-11-10T00:00:00+00:00')",
                     (folder_id, rel, os.path.normcase(rel), status, reason, tid, missing_since, size))
        conn.commit()
    finally:
        conn.close()


def _code(exc_info) -> str:
    return exc_info.value.code


# ---------------------------------------------------------------- plan_add: root boundary

def test_plan_add_accepts_a_folder_inside_a_root_and_the_root_itself(env):
    db, root = env
    sub = root / "reports"
    sub.mkdir()
    plan = wf.plan_add(db, {"path": str(sub)})
    assert os.path.normcase(plan["path"]) == os.path.normcase(os.path.realpath(sub))
    assert plan["path_key"] == os.path.normcase(plan["path"])
    assert plan["category_id"] is None and plan["enrich"] is False
    assert wf.plan_add(db, {"path": str(root)})["path_key"] == os.path.normcase(os.path.realpath(root))


def test_plan_add_refuses_outside_and_prefix_sibling(env, tmp_path):
    db, root = env
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    sibling = tmp_path / "root2"
    sibling.mkdir()
    for path in (outside, sibling):
        with pytest.raises(wf.WatchError) as ei:
            wf.plan_add(db, {"path": str(path)})
        assert _code(ei) == "PATH_NOT_ALLOWED", path


def test_plan_add_refuses_a_file_and_a_missing_path(env):
    db, root = env
    f = root / "a.txt"
    f.write_text("x", encoding="utf-8")
    for path in (f, root / "nope"):
        with pytest.raises(wf.WatchError) as ei:
            wf.plan_add(db, {"path": str(path)})
        assert _code(ei) == "INVALID_ARGUMENT"
        assert ei.value.extra["reason"] == "not_a_folder"


@pytest.mark.parametrize("body,reason", [
    (["not", "a", "dict"], "body"),
    (None, "body"),
    ({}, "path"),
    ({"path": ""}, "path"),
    ({"path": 5}, "path"),
])
def test_plan_add_refuses_bad_body_and_path(env, body, reason):
    db, _ = env
    with pytest.raises(wf.WatchError) as ei:
        wf.plan_add(db, body)
    assert _code(ei) == "INVALID_ARGUMENT" and ei.value.extra["reason"] == reason


def test_plan_add_checks_category_and_enrich(env):
    db, root = env
    cid = _category(db)
    assert wf.plan_add(db, {"path": str(root), "category_id": cid, "enrich": True})["category_id"] == cid
    for bad in (999999, "x", True):
        with pytest.raises(wf.WatchError) as ei:
            wf.plan_add(db, {"path": str(root), "category_id": bad})
        assert _code(ei) == "INVALID_ARGUMENT" and ei.value.extra["reason"] == "category", bad
    for bad in ("yes", 1, None):
        with pytest.raises(wf.WatchError) as ei:
            wf.plan_add(db, {"path": str(root), "enrich": bad})
        assert _code(ei) == "INVALID_ARGUMENT" and ei.value.extra["reason"] == "enrich", bad


def test_plan_add_with_no_roots_refuses_everything(env, monkeypatch):
    db, root = env
    monkeypatch.setenv("RECALL_IMPORT_ROOTS", "")
    with pytest.raises(wf.WatchError) as ei:
        wf.plan_add(db, {"path": str(root)})
    assert _code(ei) == "PATH_NOT_ALLOWED"


# ---------------------------------------------------------------- the red test: overlap

def test_overlap_is_refused_and_a_prefix_neighbour_is_accepted(env):
    db, root = env
    watched = root / "Звіти"
    (watched / "2026").mkdir(parents=True)
    (root / "reports").mkdir()
    (root / "reports2").mkdir()
    first = wf.add_folder(db, {"path": str(watched)}, created_by="ui")
    second = wf.add_folder(db, {"path": str(root / "reports")}, created_by="ui")

    candidates = [
        str(watched),                              # equal
        str(root / "ЗВІТИ"),                       # equal, another letter case (Cyrillic)
        str(watched / "2026"),                     # inside
        str(root),                                 # containing
    ]
    for path in candidates:
        with pytest.raises(wf.WatchError) as ei:
            wf.plan_add(db, {"path": path})
        assert _code(ei) == "WATCH_FOLDER_OVERLAP", f"overlap not refused: {path}"
        assert ei.value.extra["conflict"] in (first["path"], second["path"]), path
    with pytest.raises(wf.WatchError) as ei:
        wf.plan_add(db, {"path": str(watched / "2026")})
    assert ei.value.extra["conflict"] == first["path"]

    neighbour = wf.add_folder(db, {"path": str(root / "reports2")}, created_by="mcp")
    assert neighbour["path"].endswith("reports2")


# ---------------------------------------------------------------- add / update / remove

def test_add_folder_stores_defaults(env):
    db, root = env
    folder = wf.add_folder(db, {"path": str(root)}, created_by="mcp")
    assert folder["enrich"] is False and folder["enabled"] is True and folder["status"] == "new"
    assert folder["pending"] == 0 and folder["created_at"]
    conn = sqlite3.connect(db)
    try:
        row = conn.execute("SELECT enrich, enabled, status, created_by, path_key FROM watched_folders "
                           "WHERE id = ?", (folder["id"],)).fetchone()
    finally:
        conn.close()
    assert row == (0, 1, "new", "mcp", os.path.normcase(folder["path"]))
    assert wf.get_folder(db, folder["id"]) == folder
    assert wf.get_folder(db, folder["id"] + 100) is None


def test_update_folder_round_trips_each_field(env):
    db, root = env
    cid = _category(db)
    fid = wf.add_folder(db, {"path": str(root)}, created_by="ui")["id"]
    assert wf.update_folder(db, fid, category_id=cid)["category_id"] == cid
    assert wf.update_folder(db, fid, enrich=True)["enrich"] is True
    assert wf.update_folder(db, fid, enabled=False)["enabled"] is False
    after = wf.update_folder(db, fid, category_id=None)
    assert after["category_id"] is None and after["enrich"] is True and after["enabled"] is False
    assert wf.update_folder(db, fid + 100, enrich=True) is None
    with pytest.raises(wf.WatchError):
        wf.update_folder(db, fid, category_id=999999)
    with pytest.raises(wf.WatchError):
        wf.update_folder(db, fid, enrich="on")
    with pytest.raises(wf.WatchError):
        wf.update_folder(db, fid, enabled=1)


def test_remove_folder_keeps_records_and_files(env):
    db, root = env
    on_disk = root / "a.pdf"
    on_disk.write_bytes(b"%PDF")
    fid = wf.add_folder(db, {"path": str(root)}, created_by="ui")["id"]
    t1, t2, t3 = _record(db, "a.pdf"), _record(db, "b.pdf"), _record(db, "c.pdf")
    _file_row(db, fid, "a.pdf", "synced", tid=t1)
    _file_row(db, fid, "b.pdf", "synced", tid=t2, missing_since="2026-11-10T01:00:00+00:00")
    _file_row(db, fid, "b-copy.pdf", "linked", tid=t2)
    _file_row(db, fid, "c.pdf", "linked", tid=t3)
    _file_row(db, fid, "w.pdf", "waiting")
    conn = sqlite3.connect(db)
    before = conn.execute("SELECT * FROM transcriptions ORDER BY id").fetchall()
    conn.close()

    assert wf.remove_folder(db, fid) == {"records_kept": 2}
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("SELECT * FROM transcriptions ORDER BY id").fetchall() == before
        assert conn.execute("SELECT COUNT(*) FROM watched_folders").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM watched_files").fetchone()[0] == 0
    finally:
        conn.close()
    assert on_disk.read_bytes() == b"%PDF"
    assert wf.remove_folder(db, fid) is None


# ---------------------------------------------------------------- list_folders / list_files

def test_list_folders_counts(env):
    db, root = env
    fid = wf.add_folder(db, {"path": str(root)}, created_by="ui")["id"]
    t1 = _record(db)
    _file_row(db, fid, "s1.pdf", "synced", tid=t1)
    _file_row(db, fid, "s2.pdf", "synced", tid=_record(db), missing_since="2026-11-10T01:00:00+00:00")
    _file_row(db, fid, "l.pdf", "linked", tid=t1, missing_since="2026-11-10T01:00:00+00:00")
    _file_row(db, fid, "w.pdf", "waiting")
    _file_row(db, fid, "big.pdf", "skipped", reason="too_large")
    _file_row(db, fid, "cloud.pdf", "skipped", reason="cloud_only")
    _file_row(db, fid, "e.pdf", "error", reason="parse_error")
    _file_row(db, fid, "d.pdf", "owner_deleted", tid=_record(db))

    folders = wf.list_folders(db)
    assert len(folders) == 1
    f = folders[0]
    assert set(f) == {"id", "path", "category_id", "enrich", "enabled", "status", "last_error_code",
                      "last_scan_at", "last_ok_at", "pending", "created_at", "counts"}
    assert f["counts"] == {"tracked": 8, "synced": 2, "linked": 1, "missing": 1, "waiting": 1,
                           "skipped": 2, "cloud_only": 1, "errors": 1, "owner_deleted": 1}


def test_list_files_filters_clamps_and_totals(env):
    db, root = env
    fid = wf.add_folder(db, {"path": str(root)}, created_by="ui")["id"]
    tid = _record(db)
    _file_row(db, fid, "a.pdf", "synced", tid=tid, missing_since="2026-11-10T01:00:00+00:00", size=7)
    for i in range(5):
        _file_row(db, fid, f"s{i}.pdf", "skipped", reason="too_large")

    out = wf.list_files(db, fid)
    assert out["total"] == 6 and len(out["files"]) == 6
    assert set(out["files"][0]) == {"rel_path", "status", "reason", "transcription_id",
                                    "missing_since", "size_bytes"}
    missing = wf.list_files(db, fid, status="missing")
    assert missing["total"] == 1
    assert missing["files"][0] == {"rel_path": "a.pdf", "status": "synced", "reason": None,
                                   "transcription_id": tid,
                                   "missing_since": "2026-11-10T01:00:00+00:00", "size_bytes": 7}
    skipped = wf.list_files(db, fid, status="skipped", limit=0)
    assert skipped["total"] == 5 and len(skipped["files"]) == 1
    assert len(wf.list_files(db, fid, limit=10_000)["files"]) == 6
    assert len(wf.list_files(db, fid, limit=2, offset=5)["files"]) == 1
    with pytest.raises(wf.WatchError):
        wf.list_files(db, fid, status="bogus")


# ---------------------------------------------------------------- record_state

def test_record_state(env, tmp_path):
    db, root = env
    folder = wf.add_folder(db, {"path": str(root)}, created_by="ui")
    fid = folder["id"]
    present, gone, linked_only, untracked = (_record(db) for _ in range(4))
    _file_row(db, fid, "sub/p.pdf", "synced", tid=present)
    _file_row(db, fid, "g.pdf", "synced", tid=gone, missing_since="2026-11-10T01:00:00+00:00")
    _file_row(db, fid, "l.pdf", "linked", tid=linked_only)

    assert wf.record_state(db, present) == {"folder_id": fid, "folder_path": folder["path"],
                                            "rel_path": "sub/p.pdf", "original_missing": False,
                                            "missing_since": None}
    state = wf.record_state(db, gone)
    assert state["original_missing"] is True and state["missing_since"] == "2026-11-10T01:00:00+00:00"
    assert wf.record_state(db, linked_only) is None
    assert wf.record_state(db, untracked) is None

    bare = str(tmp_path / "bare.db")
    sqlite3.connect(bare).close()
    assert wf.record_state(bare, present) is None


# ---------------------------------------------------------------- error codes (C4)

def test_error_codes_registered():
    from app.core.error_codes import ERROR_CODES
    assert ERROR_CODES["WATCH_FOLDER_OVERLAP"] == 409
    assert ERROR_CODES["WATCH_POLLER_OFF"] == 503
    assert "FOLDER_UNAVAILABLE" not in ERROR_CODES and "SCAN_FAILED" not in ERROR_CODES


def test_service_imports_no_flask_or_ingest():
    src = Path(wf.__file__).read_text(encoding="utf-8")
    for name in ("flask", "torch", "document_ingest"):
        assert f"import {name}" not in src and f"from {name}" not in src, name
    assert "lower(" not in src and "COLLATE NOCASE" not in src and " LIKE " not in src


def test_claude_switch_flips_the_no_claude_mark_of_the_folder_s_own_records(env):
    db, root = env
    folder = root / "notes"
    folder.mkdir()
    fid = wf.add_folder(db, {"path": str(folder)}, created_by="ui")["id"]
    own, copy, other = _record(db, "own.md"), _record(db, "copy.md"), _record(db, "other.md")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE transcriptions SET mail_enrich = 0 WHERE id IN (?, ?, ?)", (own, copy, other))
    conn.commit()
    conn.close()
    _file_row(db, fid, "own.md", "synced", tid=own)
    _file_row(db, fid, "copy.md", "linked", tid=copy)

    def mark(tid):
        c = sqlite3.connect(db)
        try:
            return c.execute("SELECT mail_enrich FROM transcriptions WHERE id = ?", (tid,)).fetchone()[0]
        finally:
            c.close()

    wf.update_folder(db, fid, enrich=True)
    # the mark goes only after the pass re-reads the file through the mask (repair round 1)
    assert mark(own) == 0 and mark(copy) == 0 and mark(other) == 0
    c = sqlite3.connect(db)
    row = c.execute("SELECT reason, file_hash, size_bytes FROM watched_files WHERE rel_path = 'own.md'").fetchone()
    c.close()
    assert row == ("remask", None, None)
    conn = sqlite3.connect(db)
    conn.execute("UPDATE transcriptions SET mail_enrich = NULL WHERE id = ?", (own,))
    conn.commit()
    conn.close()
    _file_row(db, fid, "gone.md", "owner_deleted", tid=other)
    wf.update_folder(db, fid, enrich=False)
    assert mark(own) == 0 and mark(other) == 0
