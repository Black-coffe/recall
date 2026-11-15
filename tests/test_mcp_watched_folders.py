"""MCP watched folders (watched-folders-05): `list_watched_folders` (R), the gated `watched_folder`
(D, add|remove) and the `watched_file` block of `get_transcript`. `_api` is faked (the `fake_api`
seam of test_mcp_pipeline); headers and refusals go through the real `_api` over an httpx mock
transport. Offline: a temporary SQLite, no app.py."""
from __future__ import annotations

import json
import sqlite3

import httpx
import pytest

import mcp_server as m
from app.db.migrations import init_database
from tests.test_mcp_registry import load_mcp_copy

ROUTE = "/api/settings/watch-folders"


@pytest.fixture()
def api(monkeypatch):
    calls: list = []
    replies: dict = {}

    def fake(method, path, **kw):
        calls.append((method, path, kw))
        return replies.get((method, path), replies.get(path, {"success": True}))

    monkeypatch.setattr(m, "_api", fake)
    monkeypatch.setattr(m, "_WRITE_DISABLED", False)
    return calls, replies


@pytest.fixture()
def wire(monkeypatch):
    """The real `_api` over a mock transport: every request is recorded, replies by path."""
    seen: list[httpx.Request] = []
    replies: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = replies.get(request.url.path, (200, {"success": True}))
        return httpx.Response(status, json=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(m.httpx, "request", lambda method, url, **kw: client.request(method, url, **kw))
    monkeypatch.setattr(m, "_WRITE_DISABLED", False)
    m._W_WINDOWS.clear()
    yield seen, replies
    m._W_WINDOWS.clear()


@pytest.fixture()
def gated(monkeypatch, api):
    seen: list = []
    real = m._gated

    def spy(tool, method, path, body=None, timeout=90.0, extra_headers=None):
        seen.append((tool, method, path, body))
        return real(tool, method, path, body, timeout=timeout)

    monkeypatch.setattr(m, "_gated", spy)
    return seen


# --- list_watched_folders -----------------------------------------------------------------------

def test_list_returns_the_route_body_unchanged(api):
    calls, replies = api
    body = {"success": True, "folders": [{"id": 1, "path": "D:\\Docs\\Contracts", "status": "ok",
                                          "counts": {"tracked": 3, "missing": 1}}],
            "roots": ["D:\\Docs"], "poller_running": True,
            "settings": {"enabled": True, "poll_minutes": 10, "max_mb": 50, "max_files_per_pass": 200,
                         "settle_seconds": 120}}
    replies[("GET", ROUTE)] = body
    assert m.list_watched_folders() == body
    assert [(c[0], c[1]) for c in calls] == [("GET", ROUTE)]
    assert not calls[0][2].get("write")


def test_list_with_app_down_answers_app_unreachable(monkeypatch):
    def down(method, url, **kw):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(m.httpx, "request", down)
    res = m.list_watched_folders()
    assert res["ok"] is False and res["error_code"] == "APP_UNREACHABLE"


def test_list_entry_is_read_and_registered_everywhere():
    e = m._TOOL_CLASS["list_watched_folders"]
    assert e["class"] == "R" and e["limits"] is None
    assert "list_watched_folders" in load_mcp_copy(profile="read")._registered_tool_names()
    assert "list_watched_folders" in load_mcp_copy(readonly="1")._registered_tool_names()


# --- watched_folder -----------------------------------------------------------------------------

def test_add_sends_one_gated_post_with_the_body(gated, api):
    calls, replies = api
    replies[("POST", ROUTE)] = {"success": True, "folder": {"id": 7}, "queued": True}
    res = m.watched_folder("add", path="D:\\Docs\\Contracts", category_id=3, enrich=True)
    assert gated == [("watched_folder", "POST", ROUTE,
                      {"path": "D:\\Docs\\Contracts", "category_id": 3, "enrich": True})]
    assert len(calls) == 1 and calls[0][2]["write"] is True
    assert res["ok"] is True and res["folder"] == {"id": 7}


def test_add_defaults_category_none_and_enrich_off(gated, api):
    m.watched_folder("add", path="D:\\Docs\\Contracts")
    assert gated[0][3] == {"path": "D:\\Docs\\Contracts", "category_id": None, "enrich": False}


def test_remove_sends_one_gated_delete(gated, api):
    calls, replies = api
    replies[("DELETE", f"{ROUTE}/7")] = {"success": True, "records_kept": 4}
    res = m.watched_folder("remove", folder_id=7)
    assert gated == [("watched_folder", "DELETE", f"{ROUTE}/7", None)]
    assert len(calls) == 1
    assert res["ok"] is True and res["records_kept"] == 4


@pytest.mark.parametrize("kwargs,code", [
    ({"action": "sync", "folder_id": 7}, "INVALID_ACTION"),
    ({"action": "pause", "folder_id": 7}, "INVALID_ACTION"),
    ({"action": "add"}, "INVALID_ARGUMENT"),
    ({"action": "add", "path": "  "}, "INVALID_ARGUMENT"),
    ({"action": "remove"}, "INVALID_ARGUMENT"),
], ids=["unknown-sync", "unknown-pause", "add-no-path", "add-blank-path", "remove-no-id"])
def test_refusals_before_any_http_call(gated, api, kwargs, code):
    calls, _ = api
    res = m.watched_folder(**kwargs)
    assert res["ok"] is False and res["error_code"] == code
    assert calls == [] and gated == []


def test_write_headers_name_the_tool(wire):
    seen, _ = wire
    m.watched_folder("add", path="D:\\Docs\\Contracts")
    m.watched_folder("remove", folder_id=7)
    assert [(r.method, r.url.path) for r in seen] == [("POST", ROUTE), ("DELETE", f"{ROUTE}/7")]
    for r in seen:
        assert r.headers["X-Recall-Actor"] == "mcp"
        assert r.headers["X-Recall-Tool"] == "watched_folder"
    assert json.loads(seen[0].content) == {"path": "D:\\Docs\\Contracts", "category_id": None,
                                           "enrich": False}


def test_route_refusals_keep_the_server_keys(wire):
    _, replies = wire
    replies[ROUTE] = (403, {"success": False, "error_code": "PATH_NOT_ALLOWED", "error": "outside"})
    res = m.watched_folder("add", path="C:\\Windows")
    assert (res["ok"], res["error_code"], res["status_code"]) == (False, "PATH_NOT_ALLOWED", 403)
    replies[ROUTE] = (409, {"success": False, "error_code": "WATCH_FOLDER_OVERLAP", "error": "overlap",
                            "conflict": "D:\\Docs"})
    res = m.watched_folder("add", path="D:\\Docs\\Contracts")
    assert (res["error_code"], res["status_code"], res["conflict"]) == ("WATCH_FOLDER_OVERLAP", 409,
                                                                        "D:\\Docs")
    replies[ROUTE] = (403, {"success": False, "error_code": "APPROVAL_DENIED", "error": "no"})
    res = m.watched_folder("add", path="D:\\Docs\\Contracts")
    assert res["error_code"] == "APPROVAL_DENIED" and res["hint"] == m._GATE_NOTE
    replies[f"{ROUTE}/7"] = (409, {"success": False, "error_code": "RECORDING_ACTIVE", "error": "rec"})
    res = m.watched_folder("remove", folder_id=7)
    assert res["error_code"] == "RECORDING_ACTIVE" and res["hint"] == m._GATE_NOTE


def test_watched_folder_entry_is_d_like_import_folder():
    e, model = m._TOOL_CLASS["watched_folder"], m._TOOL_CLASS["document_import_folder"]
    assert e["class"] == "D"
    assert e["limits"]["family"] == model["limits"]["family"]
    assert set(e["args_allow"]) <= {"action", "path", "category_id", "enrich", "folder_id"}
    assert "action" in e["args_allow"]
    _, meta = m._derive(e)
    assert meta["anthropic/requiresUserInteraction"] is True


def test_watched_folder_not_registered_read_or_readonly():
    assert "watched_folder" in load_mcp_copy()._registered_tool_names()
    assert "watched_folder" not in load_mcp_copy(profile="read")._registered_tool_names()
    assert "watched_folder" not in load_mcp_copy(readonly="1")._registered_tool_names()


# --- get_transcript watched_file ----------------------------------------------------------------

@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "watch.db")
    init_database(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO watched_folders (id, path, path_key, created_at) "
                 "VALUES (1, 'D:\\Docs\\Contracts', 'd:\\docs\\contracts', '2026-11-10T09:00:00')")
    for tid in (201, 202, 203, 204):
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, transcript_text) "
                     "VALUES (?, 'document', ?, ?)", (tid, f"doc{tid}.pdf", "text " * 4000))
    rows = [(201, "a.pdf", "synced", None), (202, "sub\\b.pdf", "synced", "2026-11-10T10:00:00"),
            (203, "c.pdf", "linked", None)]
    for tid, rel, status, missing in rows:
        conn.execute("INSERT INTO watched_files (folder_id, rel_path, rel_key, status, transcription_id, "
                     "missing_since, first_seen_at) VALUES (1, ?, ?, ?, ?, ?, '2026-11-10T09:00:00')",
                     (rel, rel.lower(), status, tid, missing))
    conn.commit()
    conn.close()
    monkeypatch.setattr(m, "DB_PATH", path)
    return path


def test_synced_record_carries_the_block(db):
    assert m.get_transcript(201)["watched_file"] == {
        "folder_path": "D:\\Docs\\Contracts", "rel_path": "a.pdf", "original_missing": False,
        "missing_since": None}
    assert m.get_transcript(202)["watched_file"] == {
        "folder_path": "D:\\Docs\\Contracts", "rel_path": "sub\\b.pdf", "original_missing": True,
        "missing_since": "2026-11-10T10:00:00"}


def test_linked_and_untracked_records_add_no_key(db):
    assert "watched_file" not in m.get_transcript(203)
    assert "watched_file" not in m.get_transcript(204)


def test_database_without_the_tables_adds_no_key_and_changes_nothing(db):
    before = m.get_transcript(204)
    conn = sqlite3.connect(db)
    conn.execute("DROP TABLE watched_files")
    conn.execute("DROP TABLE watched_folders")
    conn.commit()
    conn.close()
    assert "watched_file" not in m.get_transcript(201)
    assert m.get_transcript(204) == before


def test_block_survives_the_token_budget(db):
    res = m.get_transcript(202, max_tokens=600)
    assert res["truncated"] is True
    assert res["watched_file"]["original_missing"] is True
