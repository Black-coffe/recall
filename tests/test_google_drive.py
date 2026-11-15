"""Google Drive: recently changed files into document ingest (google-workspace-connect-05).

No network: `google_auth.paged` and `google_auth.api_bytes` are faked; temp DB, temp documents folder.
"""
from __future__ import annotations

import io
import os
import re
import sqlite3
from datetime import datetime, timezone

import pytest

from app.db.migrations import init_database
from app.services import document_ingest, google_auth as ga, mail_accounts, mail_sync

try:
    from app.services import google_drive as gd
except ImportError:  # the red test must fail on its assertion, not on collection
    gd = None

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)
ADDRESS = "owner@example.org"
SECRET = "Hunter2Secret!"
DOC_TEXT = f"Fund meeting notes for the quarter.\npassword: {SECRET}\n"
MB = 1024 * 1024


def _pdf_bytes() -> bytes:
    import fitz
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "Quarterly report from the shared drive")
    out = doc.tobytes()
    doc.close()
    return out


def _xlsx_bytes() -> bytes:
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(["Item", "Budget"])
    ws.append(["Venue", 1200])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _listing():
    return [
        {"id": "doc1", "name": "Notes", "mimeType": "application/vnd.google-apps.document",
         "modifiedTime": "2026-11-08T10:00:00.000Z"},
        {"id": "sheet1", "name": "Budget", "mimeType": "application/vnd.google-apps.spreadsheet",
         "modifiedTime": "2026-11-08T11:00:00.000Z"},
        {"id": "pdf1", "name": "Report.pdf", "mimeType": "application/pdf",
         "modifiedTime": "2026-11-07T09:00:00.000Z", "size": "2048"},
        {"id": "big1", "name": "Scan.pdf", "mimeType": "application/pdf",
         "modifiedTime": "2026-11-07T09:30:00.000Z", "size": str(30 * MB)},
        {"id": "form1", "name": "Survey", "mimeType": "application/vnd.google-apps.form",
         "modifiedTime": "2026-11-06T09:00:00.000Z"},
        {"id": "trash1", "name": "Old.pdf", "mimeType": "application/pdf", "trashed": True,
         "modifiedTime": "2026-11-06T10:00:00.000Z", "size": "100"},
    ]


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "drive.db")
    init_database(db)
    from config import Config
    docs = tmp_path / "documents"
    monkeypatch.setattr(Config, "DOCUMENTS_FOLDER", str(docs), raising=False)
    monkeypatch.setenv("GOOGLE_DRIVE_MAX_MB", "25")
    monkeypatch.setenv("GOOGLE_DRIVE_DAYS", "30")
    monkeypatch.setattr(mail_sync, "_submit_embed", lambda *a, **k: "stub")
    enrich_calls = []
    monkeypatch.setattr(document_ingest, "submit_enrichment", lambda *a, **k: enrich_calls.append(a))
    real_ingest = document_ingest.ingest_file
    ingest_kwargs = []

    def spy_ingest(*a, **k):
        ingest_kwargs.append(k)
        return real_ingest(*a, **k)

    monkeypatch.setattr(document_ingest, "ingest_file", spy_ingest)
    acc = mail_accounts.add_google_account(db, ADDRESS)
    mail_accounts.set_drive_enabled(db, acc["id"], True)
    files = _listing()
    content = {"doc1": DOC_TEXT.encode("utf-8"), "sheet1": _xlsx_bytes(), "pdf1": _pdf_bytes()}
    lists, fetches = [], []

    def fake_paged(address, url, params, key):
        lists.append((address, url, dict(params or {}), key))
        yield from [dict(f) for f in files]

    def fake_api_bytes(address, url, *, params=None, max_bytes, timeout=60):
        fid = re.search(r"/files/([^/?]+)", url).group(1)
        fetches.append((fid, url, dict(params or {}), max_bytes))
        return content[fid]

    monkeypatch.setattr(ga, "paged", fake_paged)
    monkeypatch.setattr(ga, "api_bytes", fake_api_bytes)
    return {"db": db, "acc": acc["id"], "docs": docs, "files": files, "lists": lists,
            "fetches": fetches, "enrich": enrich_calls, "ingest": ingest_kwargs}


def _sync(env, **kw):
    if gd is None:
        return {}
    return gd.sync_account(env["db"], env["acc"], now=NOW, **kw)


def _docs(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = [dict(r) for r in conn.execute(
        "SELECT * FROM transcriptions WHERE source_type = 'document' ORDER BY id")]
    conn.close()
    return out


def _registry(db):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    out = {r["file_id"]: dict(r) for r in conn.execute("SELECT * FROM drive_files")}
    conn.close()
    return out


def _account(db, aid):
    return next(a for a in mail_accounts.list_accounts(db) if a["id"] == aid)


# ------------------------------------------------------------------ the red test

def test_unchanged_file_is_never_fetched_twice_and_a_changed_one_is(env):
    _sync(env)
    first = len(env["fetches"])
    records = len(_docs(env["db"]))
    _sync(env)
    second = len(env["fetches"]) - first
    records_after = len(_docs(env["db"]))
    env["files"][0]["modifiedTime"] = "2026-11-09T08:00:00.000Z"
    before_third = len(env["fetches"])
    _sync(env)
    third = [f[0] for f in env["fetches"][before_third:]]
    assert (first, second, records_after - records, third) == (3, 0, 0, ["doc1"]), \
        "unchanged drive file ingested twice"


# ------------------------------------------------------------------ first sync

def test_first_sync_ingests_exports_and_downloads_and_skips_the_rest(env):
    out = _sync(env)
    assert out == {"account_id": env["acc"], "new": 3, "duplicates": 0, "skipped": 2, "errors": 0}
    docs = {d["original_filename"]: d for d in _docs(env["db"])}
    assert set(docs) == {"Notes.txt", "Budget.xlsx", "Report.pdf"}
    assert docs["Budget.xlsx"]["doc_type"] == "xlsx" and docs["Report.pdf"]["doc_type"] == "pdf"
    base = os.path.abspath(str(env["docs"] / "drive" / str(env["acc"])))
    for d in docs.values():
        assert os.path.dirname(os.path.abspath(d["file_path"])) == base
        assert os.path.exists(d["file_path"])
    reg = _registry(env["db"])
    assert set(reg) == {"doc1", "sheet1", "pdf1", "big1", "form1"}          # trashed one ignored
    assert reg["big1"]["status"] == "skipped" and reg["form1"]["status"] == "skipped"
    assert reg["big1"]["transcription_id"] is None
    for fid, name in (("doc1", "Notes.txt"), ("sheet1", "Budget.xlsx"), ("pdf1", "Report.pdf")):
        assert reg[fid]["status"] == "created" and reg[fid]["transcription_id"] == docs[name]["id"]
    assert reg["doc1"]["modified_time"] == "2026-11-08T10:00:00.000Z"
    assert env["enrich"] == []                                                 # no enrichment job
    assert env["ingest"] and all(k["enrich"] is False and k["describe_tables"] is False
                                 and k["text_filter"] is mail_sync.mail_parse.mask
                                 for k in env["ingest"])


def test_exports_and_downloads_ask_the_right_endpoints(env):
    _sync(env)
    by_id = {fid: (url, params, mx) for fid, url, params, mx in env["fetches"]}
    assert set(by_id) == {"doc1", "sheet1", "pdf1"}
    assert by_id["doc1"][0].endswith("/files/doc1/export") and by_id["doc1"][1]["mimeType"] == "text/plain"
    assert by_id["sheet1"][0].endswith("/files/sheet1/export")
    assert by_id["sheet1"][1]["mimeType"] == \
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert by_id["pdf1"][0].endswith("/files/pdf1") and by_id["pdf1"][1]["alt"] == "media"
    assert all(mx == 25 * MB for _u, _p, mx in by_id.values())
    _address, url, params, key = env["lists"][0]
    assert url.endswith("/drive/v3/files") and key == "files"
    assert params["includeItemsFromAllDrives"] in ("true", True)
    assert params["supportsAllDrives"] in ("true", True)
    assert "modifiedTime > '2026-10-10T12:00:00Z'" in params["q"]            # NOW - 30 days


def test_doc_text_is_masked_before_hashing_and_writing(env):
    _sync(env)
    doc = next(d for d in _docs(env["db"]) if d["original_filename"] == "Notes.txt")
    assert SECRET not in doc["transcript_text"] and "Fund meeting notes" in doc["transcript_text"]
    with open(doc["file_path"], "rb") as f:
        assert SECRET.encode() not in f.read()



def test_drive_records_carry_the_no_claude_mark(env):
    _sync(env)
    docs = _docs(env["db"])
    assert docs and all(d["mail_enrich"] == 0 for d in docs), "fixes-01: Drive record without the mark"

# ------------------------------------------------------------------ sync_all and errors

def test_sync_all_skips_disabled_and_reauth_and_isolates_errors(env, monkeypatch):
    db = env["db"]
    off = mail_accounts.add_google_account(db, "off@example.org")["id"]
    reauth = mail_accounts.add_google_account(db, "reauth@example.org")["id"]
    mail_accounts.set_drive_enabled(db, reauth, True)
    mail_accounts.record_drive_sync(db, reauth, synced_at="", error_code="GOOGLE_REAUTH_REQUIRED")
    broken = mail_accounts.add_google_account(db, "broken@example.org")["id"]
    mail_accounts.set_drive_enabled(db, broken, True)
    good_paged = ga.paged

    def paged(address, url, params, key):
        if address == "broken@example.org":
            raise ga.GoogleError("GOOGLE_RATE_LIMITED", "HTTP 429")
        return good_paged(address, url, params, key)

    monkeypatch.setattr(ga, "paged", paged)
    monkeypatch.setattr(gd, "_now", lambda: NOW)
    gd.sync_all(db)
    listed = {a for a, *_ in env["lists"]}
    assert listed == {ADDRESS}                                                 # off and reauth skipped
    assert _account(db, broken)["last_error_code"] == "GOOGLE_RATE_LIMITED"
    assert _account(db, broken)["drive_synced_at"] is None
    assert _account(db, env["acc"])["drive_synced_at"] == "2026-11-09T12:00:00Z"
    assert len(_docs(db)) == 3
    assert _account(db, off)["drive_synced_at"] is None


def test_next_poll_lists_from_synced_at_minus_one_hour(env):
    mail_accounts.record_drive_sync(env["db"], env["acc"], synced_at="2026-11-09T06:00:00Z")
    _sync(env)
    assert "modifiedTime > '2026-11-09T05:00:00Z'" in env["lists"][0][2]["q"]


# ------------------------------------------------------------------ poller

def test_poller_disabled_serves_triggers_only_and_coalesces(env, monkeypatch):
    calls = []
    monkeypatch.setattr(gd, "sync_all", lambda db: calls.append(("all",)))
    monkeypatch.setattr(gd, "sync_account", lambda db, aid: calls.append(("one", aid)))
    monkeypatch.setenv("GOOGLE_DRIVE_ENABLED", "0")
    p = gd.DrivePoller(env["db"])
    p.run_once()
    assert calls == []
    p.trigger(5)
    p.trigger(5)
    p.run_once()
    assert calls == [("one", 5)]
    calls.clear()
    p.trigger(5)
    p.trigger()
    p.run_once()
    assert calls == [("all",)]
    calls.clear()
    monkeypatch.setenv("GOOGLE_DRIVE_ENABLED", "1")
    p.run_once()
    assert calls == [("all",)]
    assert not p.is_alive()
