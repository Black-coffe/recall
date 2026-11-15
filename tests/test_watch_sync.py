"""Watched folders: the scan pass and WatchPoller (watched-folders-03, plan C6).

No network and no models: temp DB, temp watched folder inside a temp import root; the embed job,
the Claude enrichment job and the point re-embed are spies.
"""
from __future__ import annotations

import ast
import logging
import os
import sqlite3
import time
from pathlib import Path

import pytest

from app.db.migrations import init_database
from app.services import document_ingest, document_parser, mail_sync, reembed, retention
from app.services import watched_folders as wf

try:
    from app.services import watch_sync as ws
except ImportError:  # the red test must fail on its assertion, not on collection
    ws = None

ROOT = Path(__file__).resolve().parent.parent
MISSING = "app.services.watch_sync is missing"
MB = 1024 * 1024
RECALL_ON_DATA_ACCESS = 0x00400000


def _ws():
    assert ws is not None, MISSING
    return ws


def _later():
    """A pass time far enough ahead that every test file counts as settled."""
    return time.time() + 3600


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "watch.db")
    init_database(db)
    root = tmp_path / "root"
    folder = root / "notes"
    folder.mkdir(parents=True)
    monkeypatch.setenv("RECALL_IMPORT_ROOTS", str(root))
    monkeypatch.setenv("WATCH_ENABLED", "1")
    monkeypatch.setenv("WATCH_MAX_MB", "1")
    monkeypatch.setenv("WATCH_MAX_FILES_PER_PASS", "200")
    monkeypatch.setenv("WATCH_SETTLE_SECONDS", "120")
    embeds, enrich, reembeds, ingests = [], [], [], []
    monkeypatch.setattr(mail_sync, "_submit_embed", lambda d, tid: embeds.append(tid) or "stub")
    monkeypatch.setattr(document_ingest, "submit_enrichment",
                        lambda tid, d, force=False: enrich.append(tid) or "queued")
    monkeypatch.setattr(reembed, "schedule_record_reembed",
                        lambda tid, *, db_path: reembeds.append((tid, db_path)) or "queued")
    real_ingest = document_ingest.ingest_file

    def spy_ingest(*a, **k):
        ingests.append((a, k))
        return real_ingest(*a, **k)

    monkeypatch.setattr(document_ingest, "ingest_file", spy_ingest)
    fid = wf.add_folder(db, {"path": str(folder)}, created_by="ui")["id"]
    return {"db": db, "root": root, "folder": folder, "fid": fid, "embeds": embeds,
            "enrich": enrich, "reembeds": reembeds, "ingests": ingests, "tmp": tmp_path}


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _sync(env, **kw):
    kw.setdefault("now", _later())
    return _ws().sync_folder(env["db"], kw.pop("fid", env["fid"]), **kw)


def _q(db, sql, args=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, args)]
    finally:
        conn.close()


def _docs(db):
    return _q(db, "SELECT * FROM transcriptions WHERE source_type = 'document' ORDER BY id")


def _rows(db, fid=None):
    rows = _q(db, "SELECT * FROM watched_files ORDER BY id")
    return {r["rel_path"]: r for r in rows if fid is None or r["folder_id"] == fid}


def _exec(db, sql, args=()):
    conn = sqlite3.connect(db)
    conn.execute(sql, args)
    conn.commit()
    conn.close()


# ------------------------------------------------------------------ the red test

def test_second_pass_reads_nothing_and_a_change_updates_its_record_in_place(env, monkeypatch):
    mod = _ws()
    _write(env["folder"] / "a.md", "# Alpha\nFirst note about the venue budget.\n")
    _write(env["folder"] / "b.txt", "Second note about the speakers list.\n")
    first = _sync(env)
    assert first["new"] == 2
    before = {d["source_name"]: d["id"] for d in _docs(env["db"])}
    env["enrich"].clear()

    reads, parses = [], []
    real_hash, real_parse = mod._hash_file, document_parser.parse_document
    monkeypatch.setattr(mod, "_hash_file", lambda p: reads.append(p) or real_hash(p))
    monkeypatch.setattr(document_parser, "parse_document",
                        lambda *a, **k: parses.append(a) or real_parse(*a, **k))
    again = _sync(env)
    assert reads == [] and parses == []
    assert again["new"] == 0 and len(_docs(env["db"])) == 2

    _write(env["folder"] / "a.md", "# Alpha\nThe venue budget was cut in half on Monday, final.\n")
    changed = _sync(env)
    assert changed["updated"] == 1 and changed["new"] == 0
    docs = {d["source_name"]: d for d in _docs(env["db"])}
    assert {k: v["id"] for k, v in docs.items()} == before
    assert "cut in half" in docs["a.md"]["transcript_text"]
    assert env["enrich"] == []


# ------------------------------------------------------------------ first pass

def test_first_pass_ingests_supported_files_and_skips_the_rest(env):
    f = env["folder"]
    _write(f / "plan.md", "# Plan\nLaunch the autumn campaign.\n")
    _write(f / "sub" / "todo.txt", "Call the printer about the posters.\n")
    _write(f / "sub" / "budget.csv", "item,amount\nvenue,1200\ncatering,800\n")
    (f / "song.mp3").write_bytes(b"ID3" + b"\x00" * 64)
    _write(f / "~$draft.docx", "lock file")
    _write(f / ".hidden.md", "dot file")
    (f / "empty.md").write_bytes(b"")
    (f / "huge.txt").write_bytes(b"x" * (MB + 10))
    res = _sync(env)
    assert res["status"] == "ok" and res["new"] == 3
    docs = _docs(env["db"])
    assert sorted(d["source_name"] for d in docs) == ["budget.csv", "plan.md", "todo.txt"]
    for d in docs:
        assert os.path.isfile(d["file_path"])
        assert Path(d["file_path"]).parent in (f, f / "sub")
        assert d["category_id"] is None
    assert sorted(env["embeds"]) == sorted(d["id"] for d in docs)
    assert env["enrich"] == []
    for _a, k in env["ingests"]:
        assert k["store"] is None and k["text_filter"] is None
        assert k["enrich"] is False and k["describe_tables"] is False
    rows = _rows(env["db"])
    assert rows["huge.txt"]["status"] == "skipped" and rows["huge.txt"]["reason"] == "too_large"
    assert sorted(rows) == sorted(["plan.md", os.path.join("sub", "todo.txt"),
                                   os.path.join("sub", "budget.csv"), "huge.txt"])
    folder = wf.get_folder(env["db"], env["fid"])
    assert folder["status"] == "ok" and folder["last_ok_at"] and folder["pending"] == 0


def test_folder_direction_is_given_to_new_records(env):
    _exec(env["db"], "INSERT INTO categories (name) VALUES ('Fund')")
    cid = _q(env["db"], "SELECT id FROM categories WHERE name = 'Fund'")[0]["id"]
    wf.update_folder(env["db"], env["fid"], category_id=cid)
    _write(env["folder"] / "fund.md", "Fund board notes for November.\n")
    _sync(env)
    assert _docs(env["db"])[0]["category_id"] == cid


# ------------------------------------------------------------------ rename, move, copy

def test_rename_and_move_keep_one_record_and_a_copy_is_linked(env):
    f = env["folder"]
    _write(f / "old.md", "# Minutes\nThe board approved the new office lease.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]

    os.rename(f / "old.md", f / "new.md")
    res = _sync(env)
    assert res["moved"] == 1 and res["new"] == 0 and res["missing"] == 0
    doc = _docs(env["db"])[0]
    assert len(_docs(env["db"])) == 1 and doc["id"] == tid
    assert doc["file_path"] == str(f / "new.md") and doc["source_name"] == "new.md"
    assert env["reembeds"] == [(tid, env["db"])]
    rows = _rows(env["db"])
    assert list(rows) == ["new.md"] and rows["new.md"]["missing_since"] is None
    assert rows["new.md"]["status"] == "synced"

    (f / "archive").mkdir()
    os.rename(f / "new.md", f / "archive" / "new.md")
    res = _sync(env)
    assert res["moved"] == 1 and len(_docs(env["db"])) == 1
    assert _docs(env["db"])[0]["file_path"] == str(f / "archive" / "new.md")
    assert len(env["reembeds"]) == 1  # the name did not change: no point re-embed

    (f / "copy.md").write_bytes((f / "archive" / "new.md").read_bytes())
    res = _sync(env)
    assert res["new"] == 0 and res["linked"] == 1 and len(_docs(env["db"])) == 1
    rows = _rows(env["db"])
    assert rows["copy.md"]["status"] == "linked" and rows["copy.md"]["transcription_id"] == tid
    assert wf.record_state(env["db"], tid)["rel_path"] == os.path.join("archive", "new.md")


# ------------------------------------------------------------------ missing, returned, unavailable

def test_missing_mark_is_set_once_and_cleared_on_return(env):
    f = env["folder"]
    p = _write(f / "keep.md", "# Keep\nUnique searchable word zeppelinfund.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    data = p.read_bytes()
    p.unlink()
    res = _sync(env)
    assert res["missing"] == 1
    since = _rows(env["db"])["keep.md"]["missing_since"]
    assert since
    assert wf.record_state(env["db"], tid)["original_missing"] is True
    hits = _q(env["db"], "SELECT rowid FROM transcriptions_fts WHERE transcriptions_fts MATCH 'zeppelinfund'")
    assert [h["rowid"] for h in hits] == [tid]
    _sync(env, now=_later() + 100)
    assert _rows(env["db"])["keep.md"]["missing_since"] == since

    p.write_bytes(data)
    res = _sync(env)
    assert res["returned"] == 1
    assert _rows(env["db"])["keep.md"]["missing_since"] is None
    assert wf.record_state(env["db"], tid)["original_missing"] is False
    assert len(_docs(env["db"])) == 1


def test_root_gone_makes_the_folder_unavailable_and_changes_no_row(env):
    _write(env["folder"] / "a.md", "Alpha note on the gala dinner.\n")
    _sync(env)
    before = _rows(env["db"])
    os.rename(env["folder"], env["root"] / "renamed")
    res = _sync(env)
    assert res["status"] == "unavailable"
    assert _rows(env["db"]) == before
    folder = wf.get_folder(env["db"], env["fid"])
    assert folder["status"] == "unavailable" and folder["last_error_code"] == "FOLDER_UNAVAILABLE"


def test_root_outside_import_roots_is_unavailable(env, monkeypatch):
    _write(env["folder"] / "a.md", "Alpha note on the gala dinner.\n")
    _sync(env)
    before = _rows(env["db"])
    monkeypatch.setenv("RECALL_IMPORT_ROOTS", str(env["tmp"] / "elsewhere"))
    res = _sync(env)
    assert res["status"] == "unavailable" and _rows(env["db"]) == before
    assert wf.get_folder(env["db"], env["fid"])["last_error_code"] == "PATH_NOT_ALLOWED"


def test_unreadable_subfolder_marks_nothing_under_it_missing(env, monkeypatch):
    mod = _ws()
    f = env["folder"]
    _write(f / "top.md", "Top level note about volunteers.\n")
    _write(f / "locked" / "inner.md", "Inner note about the sponsor contract.\n")
    _sync(env)
    real = mod._scandir

    def scandir(path):
        if os.path.normcase(str(path)) == os.path.normcase(str(f / "locked")):
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(mod, "_scandir", scandir)
    res = _sync(env)
    assert res["status"] == "ok" and res["missing"] == 0
    assert _rows(env["db"])[os.path.join("locked", "inner.md")]["missing_since"] is None


# ------------------------------------------------------------------ settle, lock

def test_recent_file_waits_one_pass_and_an_unopenable_file_keeps_waiting(env, monkeypatch):
    mod = _ws()
    f = env["folder"]
    fresh = _write(f / "fresh.md", "Fresh note being saved right now.\n")
    _write(f / "locked.md", "Locked note held open by the editor.\n")
    now = time.time()
    os.utime(fresh, (now - 5, now - 5))
    real = mod._hash_file

    def hash_file(path):
        if os.path.basename(path) == "locked.md":
            raise PermissionError(path)
        return real(path)

    monkeypatch.setattr(mod, "_hash_file", hash_file)
    res = _sync(env, now=now)
    assert res["new"] == 0 and res["waiting"] == 2
    rows = _rows(env["db"])
    assert rows["fresh.md"]["status"] == "waiting" and rows["locked.md"]["status"] == "waiting"
    res = _sync(env, now=now + 1)
    assert res["new"] == 1
    rows = _rows(env["db"])
    assert rows["fresh.md"]["status"] == "synced" and rows["locked.md"]["status"] == "waiting"
    assert [d["source_name"] for d in _docs(env["db"])] == ["fresh.md"]


# ------------------------------------------------------------------ owner deleted

def test_owner_deleted_record_is_not_reingested_until_the_file_changes(env):
    p = _write(env["folder"] / "gone.md", "# Gone\nNote the owner will delete.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _exec(env["db"], "UPDATE transcriptions SET deleted_at = ? WHERE id = ?", (time.time() - 60, tid))
    res = _sync(env)
    assert res["new"] == 0
    assert _rows(env["db"])["gone.md"]["status"] == "owner_deleted"
    retention.purge_soft_deleted(env["db"], grace_days=0)
    assert p.is_file()
    assert _q(env["db"], "SELECT id FROM transcriptions WHERE id = ?", (tid,)) == []
    _sync(env)
    assert _docs(env["db"]) == [] and _rows(env["db"])["gone.md"]["status"] == "owner_deleted"

    _write(p, "# Gone\nThe owner rewrote this note with new facts.\n")
    res = _sync(env)
    assert res["new"] == 1
    docs = _docs(env["db"])
    assert len(docs) == 1 and docs[0]["id"] != tid
    row = _rows(env["db"])["gone.md"]
    assert row["status"] == "synced" and row["transcription_id"] == docs[0]["id"]


def test_restored_record_resumes_tracking(env):
    _write(env["folder"] / "back.md", "Note restored from the trash.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _exec(env["db"], "UPDATE transcriptions SET deleted_at = ? WHERE id = ?", (time.time(), tid))
    _sync(env)
    assert _rows(env["db"])["back.md"]["status"] == "owner_deleted"
    _exec(env["db"], "UPDATE transcriptions SET deleted_at = NULL WHERE id = ?", (tid,))
    _sync(env)
    assert _rows(env["db"])["back.md"]["status"] == "synced"


# ------------------------------------------------------------------ already in the archive

def test_content_of_another_record_is_linked_and_its_change_makes_its_own_record(env):
    outside = _write(env["tmp"] / "upload" / "shared.md", "# Shared\nThe sponsor signed the deal.\n")
    other = document_ingest.ingest_file(env["db"], str(outside), original_name="shared.md",
                                        enrich=False, describe_tables=False)["transcription_id"]
    p = env["folder"] / "shared.md"
    p.write_bytes(outside.read_bytes())
    res = _sync(env)
    assert res["linked"] == 1 and res["new"] == 0 and len(_docs(env["db"])) == 1
    assert _rows(env["db"])["shared.md"]["status"] == "linked"
    old_text = _docs(env["db"])[0]["transcript_text"]

    _write(p, "# Shared\nThe sponsor signed the deal and doubled the amount later.\n")
    res = _sync(env)
    assert res["new"] == 1 and res["updated"] == 0
    docs = {d["id"]: d for d in _docs(env["db"])}
    assert docs[other]["transcript_text"] == old_text
    row = _rows(env["db"])["shared.md"]
    assert row["status"] == "synced" and row["transcription_id"] != other


def test_record_whose_file_path_is_this_file_is_adopted(env):
    p = _write(env["folder"] / "own.md", "# Own\nIngested by path before the folder was watched.\n")
    tid = document_ingest.ingest_file(env["db"], str(p), original_name="own.md", enrich=False,
                                      describe_tables=False, store=None)["transcription_id"]
    _sync(env)
    row = _rows(env["db"])["own.md"]
    assert row["status"] == "synced" and row["transcription_id"] == tid
    assert len(_docs(env["db"])) == 1


# ------------------------------------------------------------------ cap

def test_cap_spreads_new_files_over_passes_but_not_the_bookkeeping(env, monkeypatch):
    monkeypatch.setenv("WATCH_MAX_FILES_PER_PASS", "2")
    paths = [_write(env["folder"] / f"n{i}.md", f"Note number {i} about topic {i * 7}.\n") for i in range(5)]
    res = _sync(env)
    assert res["new"] == 2 and res["pending"] == 3
    assert wf.get_folder(env["db"], env["fid"])["pending"] == 3
    res = _sync(env)
    assert res["new"] == 2 and res["pending"] == 1
    res = _sync(env)
    assert res["new"] == 1 and res["pending"] == 0
    assert len(_docs(env["db"])) == 5

    saved = {p: p.read_bytes() for p in paths[:3]}
    for p in saved:
        p.unlink()
    res = _sync(env)
    assert res["missing"] == 3
    for p, data in saved.items():
        p.write_bytes(data)
    res = _sync(env)
    assert res["returned"] == 3


# ------------------------------------------------------------------ Claude switch

def test_enrich_on_sends_create_and_change_through_the_claude_chain(env):
    wf.update_folder(env["db"], env["fid"], enrich=True)
    p = _write(env["folder"] / "deck.md", "# Deck\nPitch for the winter fundraiser.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _a, k = env["ingests"][-1]
    assert k["enrich"] is True and k["describe_tables"] is True
    assert env["enrich"] == [tid] and env["embeds"] == []
    _write(p, "# Deck\nPitch for the winter fundraiser, second draft with prices.\n")
    res = _sync(env)
    assert res["updated"] == 1 and env["enrich"] == [tid, tid] and env["embeds"] == []


def test_changed_file_in_an_enrich_folder_rebuilds_its_claude_card(env, monkeypatch):
    calls = []
    monkeypatch.setattr(document_ingest, "submit_enrichment",
                        lambda tid, d, force=False: calls.append((tid, force)) or "queued")
    wf.update_folder(env["db"], env["fid"], enrich=True)
    p = _write(env["folder"] / "brief.md", "# Brief\nVenue options for the autumn retreat.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _write(p, "# Brief\nVenue options for the autumn retreat, with the final price list.\n")
    res = _sync(env)
    assert res["updated"] == 1
    assert calls[-1] == (tid, True), "watch repair: changed file not re-enriched with force"


def test_linked_copy_gets_its_own_record_when_the_owner_file_is_rewritten(env):
    old = "# Plan\nSpring gala plan, version one, hall booked for May.\n"
    plan = _write(env["folder"] / "plan.md", old)
    _sync(env)
    (env["folder"] / "plan-v1.md").write_bytes(plan.read_bytes())
    assert _sync(env)["linked"] == 1
    _write(plan, "# Plan\nSpring gala plan, version two, hall moved to June.\n")
    assert _sync(env)["updated"] == 1
    _sync(env)
    row = _rows(env["db"])["plan-v1.md"]
    holders = [d for d in _docs(env["db"]) if d["deleted_at"] is None and "version one" in d["transcript_text"]]
    assert row["status"] == "synced" and [d["id"] for d in holders] == [row["transcription_id"]], \
        "watch repair: linked copy still points at a rewritten record"
    counts = wf.get_folder(env["db"], env["fid"])["counts"]
    assert counts["synced"] == 2 and counts["linked"] == 0


# ------------------------------------------------------------------ online-only

class _St:
    def __init__(self, st, extra):
        self._st, self.st_file_attributes = st, getattr(st, "st_file_attributes", 0) | extra

    def __getattr__(self, name):
        return getattr(self._st, name)


def test_online_only_file_is_never_opened_and_is_taken_once_local(env, monkeypatch):
    mod = _ws()
    _write(env["folder"] / "cloud.md", "Cloud note kept online only.\n")
    real_stat, real_hash = mod._stat, mod._hash_file
    opened = []
    monkeypatch.setattr(mod, "_stat", lambda e: _St(real_stat(e), RECALL_ON_DATA_ACCESS)
                        if e.name == "cloud.md" else real_stat(e))
    monkeypatch.setattr(mod, "_hash_file", lambda p: opened.append(p) or real_hash(p))
    res = _sync(env)
    assert opened == [] and env["ingests"] == [] and res["new"] == 0
    row = _rows(env["db"])["cloud.md"]
    assert row["status"] == "skipped" and row["reason"] == "cloud_only"
    assert wf.get_folder(env["db"], env["fid"])["counts"]["cloud_only"] == 1

    monkeypatch.setattr(mod, "_stat", real_stat)
    res = _sync(env)
    assert res["new"] == 1 and _rows(env["db"])["cloud.md"]["status"] == "synced"


# ------------------------------------------------------------------ sync_all and the poller

def test_sync_all_isolates_a_failing_folder(env, monkeypatch):
    mod = _ws()
    other = env["root"] / "other"
    other.mkdir()
    fid2 = wf.add_folder(env["db"], {"path": str(other)}, created_by="ui")["id"]
    _write(other / "x.md", "Other folder note on the raffle.\n")
    real = mod.sync_folder

    def sync_folder(db, fid, **kw):
        if fid == env["fid"]:
            raise RuntimeError("boom")
        return real(db, fid, **kw)

    monkeypatch.setattr(mod, "sync_folder", sync_folder)
    out = mod.sync_all(env["db"], now=_later())
    assert len(out) == 2
    f1, f2 = wf.get_folder(env["db"], env["fid"]), wf.get_folder(env["db"], fid2)
    assert f1["status"] == "error" and f1["last_error_code"] == "SCAN_FAILED"
    assert f2["status"] == "ok" and len(_docs(env["db"])) == 1


def test_disabled_folder_is_not_scanned(env):
    _write(env["folder"] / "a.md", "Paused folder note.\n")
    wf.update_folder(env["db"], env["fid"], enabled=False)
    assert _ws().sync_all(env["db"], now=_later()) == []
    _sync(env)
    assert _docs(env["db"]) == []


def test_poller_disabled_serves_triggers_only_and_coalesces(env, monkeypatch):
    mod = _ws()
    calls = []
    monkeypatch.setattr(mod, "sync_all", lambda db, **k: calls.append(("all",)))
    monkeypatch.setattr(mod, "sync_folder",
                        lambda db, fid, **k: calls.append(("one", fid, k.get("retry_errors", False))))
    monkeypatch.setenv("WATCH_ENABLED", "0")
    p = mod.WatchPoller(env["db"])
    p.run_once()
    assert calls == []
    p.trigger(5)
    p.trigger(5, retry_errors=True)
    p.run_once()
    assert calls == [("one", 5, True)]
    calls.clear()
    p.trigger(5)
    p.trigger()
    p.run_once()
    assert calls == [("all",)]
    calls.clear()
    monkeypatch.setenv("WATCH_ENABLED", "1")
    p.run_once()
    assert calls == [("all",)]
    assert not p.is_alive()


def test_poller_one_folder_exception_does_not_stop_the_next(env, monkeypatch):
    mod = _ws()
    calls = []

    def sync_folder(db, fid, **k):
        calls.append(fid)
        if fid == 1:
            raise RuntimeError("boom")

    monkeypatch.setattr(mod, "sync_folder", sync_folder)
    p = mod.WatchPoller(env["db"])
    p.trigger(1)
    p.trigger(2)
    p.run_once()
    assert calls == [1, 2]


def _start_fn():
    src = (ROOT / "app.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_maybe_start_watch"), None)
    assert fn is not None, "app.py has no _maybe_start_watch"
    return src, ast.Module(body=[fn], type_ignores=[])


def test_maybe_start_watch_registers_the_poller_and_logs_the_start(env, caplog):
    mod = _ws()
    src, module = _start_fn()
    assert "_maybe_start_drive()\n        _maybe_start_watch()" in src

    class _App:
        config = {"DATABASE": env["db"]}
        extensions: dict = {}

    ns = {"app": _App, "logger": logging.getLogger("test.app")}
    exec(compile(module, "app.py", "exec"), ns)
    with caplog.at_level(logging.INFO):
        ns["_maybe_start_watch"]()
    poller = _App.extensions.get("watch_poller")
    try:
        assert isinstance(poller, mod.WatchPoller) and poller.is_alive()
        assert any("Watch poller started" in r.getMessage() for r in caplog.records)
    finally:
        if poller is not None:
            poller.stop()


# ------------------------------------------------------------------ "no Claude" mark (fixes-01)

def _mark_embedded(db):
    from app.services import embeddings
    _exec(db, "UPDATE transcriptions SET embedded_at = '2026-11-11', embedding_model = ?, "
              "embedding_version = ?", (embeddings.EMBED_MODEL, embeddings.EMBED_VERSION))


def test_backfill_skips_claude_off_folder_records_and_takes_claude_on_ones(env, tmp_path):
    from app.services import enrichment
    _write(env["folder"] / "off.md", "# Off\nNotes that must never reach Claude.\n")
    _sync(env)
    on_dir = env["root"] / "on"
    on_dir.mkdir()
    on_fid = wf.add_folder(env["db"], {"path": str(on_dir), "enrich": True}, created_by="ui")["id"]
    _write(on_dir / "on.md", "# On\nNotes the owner wants summarised by Claude.\n")
    _sync(env, fid=on_fid)
    docs = {d["source_name"]: d for d in _docs(env["db"])}
    _mark_embedded(env["db"])
    work = enrichment.list_unenriched_ids(env["db"])
    assert docs["off.md"]["id"] not in work, "fixes-01: Claude-off folder record listed for backfill"
    assert docs["on.md"]["id"] in work


def test_in_place_update_in_a_claude_off_folder_keeps_the_mark(env):
    p = _write(env["folder"] / "keep.md", "# Keep\nFirst version of the note.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _write(p, "# Keep\nSecond version of the note, with more detail on prices.\n")
    assert _sync(env)["updated"] == 1
    assert _q(env["db"], "SELECT mail_enrich FROM transcriptions WHERE id = ?", (tid,))[0]["mail_enrich"] == 0


def test_manual_enrich_of_a_marked_record_still_runs(env, monkeypatch):
    from app.services import enrichment
    _write(env["folder"] / "manual.md", "# Manual\nA note enriched by hand.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    assert enrichment._enrich_card(env["db"], tid)["status"] == "skipped"
    from app.services import text_polishing
    called = []

    def card(*a, **k):
        called.append(1)
        raise RuntimeError("stub: no network in tests")

    monkeypatch.setattr(text_polishing, "extract_meeting_card", card)
    res = enrichment._enrich_card(env["db"], tid, force=True)
    assert called == [1] and res.get("reason") != "mail_enrich_off"


# ------------------------------------------------------------------ fixes-02

SECRET = "Hunter2Secret!"


def test_claude_on_folder_masks_secrets_on_create_and_change_and_claude_off_keeps_them(env):
    off = _write(env["folder"] / "off.md", f"# Off\nVenue login.\npassword: {SECRET}\n")
    _sync(env)
    on_dir = env["root"] / "on"
    on_dir.mkdir()
    on_fid = wf.add_folder(env["db"], {"path": str(on_dir), "enrich": True}, created_by="ui")["id"]
    on = _write(on_dir / "on.md", f"# On\nSponsor portal.\npassword: {SECRET}\n")
    _sync(env, fid=on_fid)
    docs = {d["source_name"]: d for d in _docs(env["db"])}
    assert SECRET not in docs["on.md"]["transcript_text"], "fixes-02: Claude-on folder text stored unmasked"
    assert "Sponsor portal" in docs["on.md"]["transcript_text"]
    assert SECRET in docs["off.md"]["transcript_text"]
    _write(on, f"# On\nSponsor portal, second login.\npassword: {SECRET}\n")
    assert _sync(env, fid=on_fid)["updated"] == 1
    text = _q(env["db"], "SELECT transcript_text FROM transcriptions WHERE id = ?",
              (docs["on.md"]["id"],))[0]["transcript_text"]
    assert "second login" in text and SECRET not in text, "fixes-02: changed file stored unmasked"
    assert off.read_text(encoding="utf-8").count(SECRET) == 1 and SECRET in on.read_text(encoding="utf-8")


def test_case_only_rename_updates_the_record_name(env):
    p = _write(env["folder"] / "t-renamed.csv", "a,b\n1,2\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    tmp = env["folder"] / "tmp-name.csv"
    p.rename(tmp)
    tmp.rename(env["folder"] / "T-Renamed.CSV")
    res = _sync(env)
    docs = _docs(env["db"])
    assert [d["id"] for d in docs] == [tid] and res["new"] == 0 and res["missing"] == 0
    assert docs[0]["source_name"] == "T-Renamed.CSV"
    row = _rows(env["db"])["T-Renamed.CSV"]
    assert row["status"] == "synced" and row["missing_since"] is None


def test_hand_reparse_releases_a_linked_copy(env, monkeypatch):
    plan = _write(env["folder"] / "plan.md", "# Plan\nAutumn fair plan, version one.\n")
    _sync(env)
    (env["folder"] / "plan-copy.md").write_bytes(plan.read_bytes())
    assert _sync(env)["linked"] == 1
    tid = _rows(env["db"])["plan-copy.md"]["transcription_id"]
    # the owner edits the original and re-reads it by hand before the next poll
    _write(plan, "# Plan\nAutumn fair plan, version two, new venue.\n")
    monkeypatch.setattr(document_ingest, "_embed_only", lambda d, t: "stub")
    assert document_ingest.update_in_place(env["db"], tid, str(plan), enrich=False)["status"] == "updated"
    # the pass clock of these tests runs an hour ahead: put the re-read after it
    _exec(env["db"], "UPDATE transcriptions SET parsed_at = '2099-01-01T00:00:00' WHERE id = ?", (tid,))
    _sync(env)
    row = _rows(env["db"])["plan-copy.md"]
    holders = [d["id"] for d in _docs(env["db"]) if "version one" in (d["transcript_text"] or "")]
    assert row["status"] == "synced" and holders == [row["transcription_id"]], \
        "fixes-02: linked copy kept on a record re-read by hand"


def test_linked_copy_whose_text_still_matches_is_linked_again(env):
    plan = _write(env["folder"] / "same.md", "# Same\nWinter list, unchanged.\n")
    _sync(env)
    (env["folder"] / "same-copy.md").write_bytes(plan.read_bytes())
    _sync(env)
    tid = _rows(env["db"])["same-copy.md"]["transcription_id"]
    _exec(env["db"], "UPDATE transcriptions SET parsed_at = '2099-01-01T00:00:00' WHERE id = ?", (tid,))
    _sync(env)
    _sync(env)
    row = _rows(env["db"])["same-copy.md"]
    assert row["status"] == "linked" and row["transcription_id"] == tid and len(_docs(env["db"])) == 1


# ------------------------------------------------------------------ repair round 1

def test_switch_on_keeps_unmasked_text_from_claude_until_a_masked_re_read(env):
    from app.services import enrichment
    _write(env["folder"] / "keys.md", f"# Keys\nVenue portal.\npassword: {SECRET}\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _mark_embedded(env["db"])
    wf.update_folder(env["db"], env["fid"], enrich=True)
    assert tid not in enrichment.list_unenriched_ids(env["db"]), \
        "repair-1: switch on put unmasked text in the backfill list"
    env["enrich"].clear()
    _sync(env)
    doc = _docs(env["db"])[0]
    assert SECRET not in doc["transcript_text"] and "Venue portal" in doc["transcript_text"]
    assert doc["mail_enrich"] is None and env["enrich"] == [], "switch on must not queue Claude by itself"
    _mark_embedded(env["db"])
    assert tid in enrichment.list_unenriched_ids(env["db"])
    assert _sync(env)["updated"] == 0


def test_record_restored_from_the_trash_in_a_claude_off_folder_gets_the_mark(env):
    from app.services import enrichment
    wf.update_folder(env["db"], env["fid"], enrich=True)
    _write(env["folder"] / "a.md", "# A\nA note about the sponsor dinner.\n")
    _sync(env)
    tid = _docs(env["db"])[0]["id"]
    _exec(env["db"], "UPDATE transcriptions SET deleted_at = '2026-11-11' WHERE id = ?", (tid,))
    _sync(env)
    wf.update_folder(env["db"], env["fid"], enrich=False)
    _exec(env["db"], "UPDATE transcriptions SET deleted_at = NULL WHERE id = ?", (tid,))
    _sync(env)
    _mark_embedded(env["db"])
    assert _rows(env["db"])["a.md"]["status"] == "synced"
    assert tid not in enrichment.list_unenriched_ids(env["db"]), \
        "repair-1: restored record of a Claude-off folder listed for backfill"
