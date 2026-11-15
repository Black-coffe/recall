"""HTTP routes of the watched folders (watched-folders-04, plan C7 + C8).

The app carries the settings blueprint wired as `app.py` wires it (auth gate -> approval gate)
over a temp DB from `init_database` and a temp import root. No window opens (`tests/conftest.py`
replaces `approvals._show_dialog`); the poller is a fake with `trigger`; nothing is scanned.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from flask import Flask

from app import state as app_state
from app.blueprints.settings_api import settings_bp
from app.core import approval_gate, auth
from app.core.i18n import tr
from app.db.migrations import init_database
from app.services import approval_summaries
from app.services import watched_folders as wf

BASE = "/api/settings/watch-folders"


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "watch_api.db")
    init_database(path)
    return path


@pytest.fixture
def root(tmp_path, monkeypatch):
    r = tmp_path / "дозволені"
    r.mkdir()
    monkeypatch.setenv("RECALL_IMPORT_ROOTS", str(r))
    return r


@pytest.fixture
def app(db, tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_LOCAL_TRUSTED", "1")
    monkeypatch.setenv("RECALL_UI_LANG", "uk")
    a = Flask(__name__, root_path=str(tmp_path))
    a.config.update(TESTING=True, DATABASE=db)
    a.register_blueprint(settings_bp)
    auth.register(a)
    approval_gate.register(a)
    return a


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def _isolation(monkeypatch):
    approval_gate.reset_counters()
    monkeypatch.setattr(app_state, "recording_service", None, raising=False)
    yield
    approval_gate.reset_counters()


class FakePoller:
    def __init__(self):
        self.calls = []

    def trigger(self, folder_id=None, retry_errors=False):
        self.calls.append((folder_id, retry_errors))
        return True

    def is_alive(self):
        return True


@pytest.fixture
def poller(app):
    p = FakePoller()
    app.extensions["watch_poller"] = p
    return p


def _ui():
    return {auth.UI_TOKEN_HEADER: auth.ui_token()}


def _uk(key, **kw):
    return tr(key, lang="uk", **kw)


def _rows(db, sql, args=()):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _category(db, name="Фінанси фонду"):
    conn = sqlite3.connect(db)
    try:
        cid = conn.execute("INSERT INTO categories (name, name_norm) VALUES (?, ?)",
                           (name, name.lower())).lastrowid
        conn.commit()
        return cid
    finally:
        conn.close()


def _folder(root, name="звіти"):
    path = root / name
    path.mkdir()
    return path


def _add_direct(db, path, **kw):
    return wf.add_folder(db, {"path": str(path), **kw}, created_by="ui")


def _record_with_file(db, folder_id, rel="звіт.md", status="synced", missing_since=None):
    conn = sqlite3.connect(db)
    try:
        tid = conn.execute("INSERT INTO transcriptions (source_type, source_name, title, transcript_text) "
                           "VALUES ('document', ?, 'Звіт фонду', 'текст звіту')", (rel,)).lastrowid
        conn.execute("INSERT INTO watched_files (folder_id, rel_path, rel_key, status, transcription_id, "
                     "missing_since, first_seen_at, size_bytes) VALUES (?, ?, ?, ?, ?, ?, '2026-11-01', 12)",
                     (folder_id, rel, os.path.normcase(rel), status, tid, missing_since))
        conn.commit()
        return tid
    finally:
        conn.close()


# ------------------------------------------------------------------ list

def test_list_returns_folders_roots_poller_and_settings(client, db, root, poller):
    folder = _add_direct(db, _folder(root))
    r = client.get(BASE)
    assert r.status_code == 200
    body = r.get_json()
    assert body["success"] is True
    assert [f["id"] for f in body["folders"]] == [folder["id"]]
    assert body["folders"][0]["counts"]["tracked"] == 0
    assert body["roots"] == [os.path.normpath(str(root))]
    assert body["poller_running"] is True
    assert body["settings"] == {"enabled": True, "poll_minutes": 10, "max_mb": 50,
                                "max_files_per_pass": 200, "settle_seconds": 120}


def test_list_without_poller_says_not_running(client, root):
    body = client.get(BASE).get_json()
    assert body["folders"] == [] and body["poller_running"] is False


# ------------------------------------------------------------------ add (the red test)

def test_add_outside_roots_refused_without_dialog_and_denied_writes_nothing(client, db, root, tmp_path,
                                                                            dialog_stub):
    outside = tmp_path / "чужа папка"
    outside.mkdir()
    r = client.post(BASE, json={"path": str(outside)})
    assert r.status_code == 403, "watch add outside the roots is not refused with PATH_NOT_ALLOWED"
    body = r.get_json()
    assert body["error_code"] == "PATH_NOT_ALLOWED"
    assert body["error"] == _uk("settings.watch.err.pathNotAllowed")
    assert dialog_stub.calls == []
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(0,)]

    r = client.post(BASE, json={"path": str(_folder(root))})
    assert r.status_code == 403
    assert r.get_json()["error_code"] == "APPROVAL_DENIED"
    assert len(dialog_stub.calls) == 1
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(0,)]


@pytest.mark.parametrize("headers,created_by", [(None, "mcp"), ("ui", "ui")], ids=["mcp", "ui"])
def test_add_approved_creates_and_queues(client, db, root, poller, approve_dialogs, headers, created_by):
    path = _folder(root)
    r = client.post(BASE, json={"path": str(path)}, headers=_ui() if headers else {})
    assert r.status_code == 201, r.get_json()
    body = r.get_json()
    assert body["success"] is True and body["queued"] is True
    assert body["folder"]["path"] == os.path.realpath(path)
    assert body["folder"]["enrich"] is False
    assert poller.calls == [(body["folder"]["id"], False)]
    assert _rows(db, "SELECT created_by FROM watched_folders") == [(created_by,)]
    assert len(approve_dialogs.calls) == 1


def test_add_without_poller_is_not_queued(client, root, approve_dialogs):
    r = client.post(BASE, json={"path": str(_folder(root))})
    assert r.status_code == 201
    assert r.get_json()["queued"] is False


def test_add_refusals_skip_the_dialog(client, db, root, approve_dialogs):
    existing = _add_direct(db, _folder(root, "архів"))
    nested = Path(existing["path"]) / "вкладена"
    nested.mkdir()
    a_file = root / "файл.md"
    a_file.write_text("текст", encoding="utf-8")
    other = _folder(root, "інша")
    cases = [
        ({"path": str(a_file)}, 400, "INVALID_ARGUMENT", {"reason": "not_a_folder"}),
        ({"path": ""}, 400, "INVALID_ARGUMENT", {"reason": "path"}),
        ({"path": str(nested)}, 409, "WATCH_FOLDER_OVERLAP", {"conflict": existing["path"]}),
        ({"path": str(other), "category_id": 999999}, 400, "INVALID_ARGUMENT", {"reason": "category"}),
        ({"path": str(other), "enrich": "так"}, 400, "INVALID_ARGUMENT", {"reason": "enrich"}),
    ]
    for payload, status, code, extra in cases:
        approval_gate.reset_counters()
        r = client.post(BASE, json=payload)
        assert r.status_code == status, (payload, r.get_json())
        body = r.get_json()
        assert body["error_code"] == code
        assert body["error"] and not body["error"].startswith("settings.watch.err.")
        for key, value in extra.items():
            assert body[key] == value
    assert approve_dialogs.calls == []
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(1,)]


def test_add_non_object_body_is_refused_before_the_dialog(client, db, root, approve_dialogs):
    r = client.post(BASE, json=["шлях"])
    assert r.status_code == 400
    assert approve_dialogs.calls == []
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(0,)]


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_add_dialog_text(client, db, root, dialog_stub, monkeypatch, lang):
    monkeypatch.setenv("RECALL_UI_LANG", lang)
    cid = _category(db)
    path = _folder(root)
    client.post(BASE, json={"path": str(path), "category_id": cid, "enrich": True})
    text = dialog_stub.calls[-1][1]
    assert approval_summaries._cut(os.path.realpath(path), 60) in text
    assert tr("approvals.action.watched_folder_add", lang=lang) in text
    assert tr("approvals.kind.watched_folder", lang=lang) in text
    assert tr("approvals.extra.direction", lang=lang, name="Фінанси фонду") in text
    assert tr("approvals.impact.watched_folder_add", lang=lang, count=0) in text
    assert tr("approvals.extra.watch_claude_on", lang=lang) in text

    approval_gate.reset_counters()
    client.post(BASE, json={"path": str(path)})
    text = dialog_stub.calls[-1][1]
    assert tr("approvals.extra.direction_none", lang=lang) in text
    assert tr("approvals.extra.watch_claude_off", lang=lang) in text
    assert tr("approvals.extra.watch_claude_on", lang=lang) not in text


@pytest.mark.parametrize("lang", ["uk", "en"])
def test_add_dialog_says_neither_cannot_be_undone_nor_deleting(client, db, root, dialog_stub, monkeypatch,
                                                              lang):
    monkeypatch.setenv("RECALL_UI_LANG", lang)
    client.post(BASE, json={"path": str(_folder(root))})
    text = dialog_stub.calls[-1][1].lower()
    for phrase in ("cannot be undone", "not deleting", "не можна", "нічого не видаляли"):
        assert phrase not in text, f"fixes-03: add dialog says {phrase!r}"
    assert tr("approvals.undo.yes", lang=lang).lower() in text


# ------------------------------------------------------------------ patch

def test_patch_from_non_ui_is_use_ui(client, db, root):
    folder = _add_direct(db, _folder(root))
    r = client.patch(f"{BASE}/{folder['id']}", json={"enabled": False})
    assert r.status_code == 403
    assert r.get_json()["error_code"] == "USE_UI"
    assert _rows(db, "SELECT enabled FROM watched_folders") == [(1,)]


def test_patch_from_ui_updates_and_triggers_on_enable(client, db, root, poller):
    folder = _add_direct(db, _folder(root))
    cid = _category(db)
    r = client.patch(f"{BASE}/{folder['id']}", json={"enabled": False, "enrich": True, "category_id": cid},
                     headers=_ui())
    assert r.status_code == 200, r.get_json()
    got = r.get_json()["folder"]
    assert got["enabled"] is False and got["enrich"] is True and got["category_id"] == cid
    assert poller.calls == []
    r = client.patch(f"{BASE}/{folder['id']}", json={"enabled": True, "category_id": None}, headers=_ui())
    assert r.status_code == 200
    assert r.get_json()["folder"]["category_id"] is None
    assert poller.calls == [(folder["id"], False)]


def test_patch_unknown_and_bad_value(client, db, root):
    folder = _add_direct(db, _folder(root))
    r = client.patch(f"{BASE}/999999", json={"enabled": True}, headers=_ui())
    assert r.status_code == 404 and r.get_json()["error_code"] == "NOT_FOUND"
    r = client.patch(f"{BASE}/{folder['id']}", json={"enabled": "так"}, headers=_ui())
    assert r.status_code == 400
    assert r.get_json()["error_code"] == "INVALID_ARGUMENT" and r.get_json()["reason"] == "enabled"
    r = client.patch(f"{BASE}/{folder['id']}", json=[1], headers=_ui())
    assert r.status_code == 400 and r.get_json()["reason"] == "body"


# ------------------------------------------------------------------ delete

def test_delete_dialog_text_and_denial(client, db, root, dialog_stub):
    folder = _add_direct(db, _folder(root))
    _record_with_file(db, folder["id"])
    r = client.delete(f"{BASE}/{folder['id']}")
    assert r.status_code == 403 and r.get_json()["error_code"] == "APPROVAL_DENIED"
    text = dialog_stub.calls[-1][1]
    assert approval_summaries._cut(folder["path"], 60) in text
    assert _uk("approvals.action.watched_folder_remove") in text
    assert _uk("approvals.impact.watched_folder_remove", count=1) in text
    assert tr("approvals.impact.watched_folder_remove", lang="en", count=1) != \
        _uk("approvals.impact.watched_folder_remove", count=1)
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(1,)]


def test_delete_approved_keeps_records(client, db, root, approve_dialogs):
    folder = _add_direct(db, _folder(root))
    tid = _record_with_file(db, folder["id"])
    before = _rows(db, "SELECT * FROM transcriptions WHERE id = ?", (tid,))
    r = client.delete(f"{BASE}/{folder['id']}")
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["records_kept"] == 1
    assert _rows(db, "SELECT * FROM transcriptions WHERE id = ?", (tid,)) == before
    assert _rows(db, "SELECT COUNT(*) FROM watched_folders") == [(0,)]
    assert _rows(db, "SELECT COUNT(*) FROM watched_files") == [(0,)]


def test_delete_unknown_is_404_without_dialog(client, root, dialog_stub):
    r = client.delete(f"{BASE}/999999")
    assert r.status_code == 404 and r.get_json()["error_code"] == "NOT_FOUND"
    assert dialog_stub.calls == []


# ------------------------------------------------------------------ sync, files, record

def test_sync_queues_with_retry(client, db, root, poller):
    folder = _add_direct(db, _folder(root))
    r = client.post(f"{BASE}/{folder['id']}/sync")
    assert r.status_code == 202 and r.get_json()["queued"] is True
    assert poller.calls == [(folder["id"], True)]
    assert client.post(f"{BASE}/999999/sync").status_code == 404


def test_sync_without_poller_is_503(client, db, root):
    folder = _add_direct(db, _folder(root))
    r = client.post(f"{BASE}/{folder['id']}/sync")
    assert r.status_code == 503 and r.get_json()["error_code"] == "WATCH_POLLER_OFF"


def test_files_and_record_state(client, db, root):
    folder = _add_direct(db, _folder(root))
    tid = _record_with_file(db, folder["id"], missing_since="2026-11-05T10:00:00+00:00")
    body = client.get(f"{BASE}/{folder['id']}/files?status=missing").get_json()
    assert body["success"] is True and body["total"] == 1
    assert body["files"][0]["rel_path"] == "звіт.md" and body["files"][0]["transcription_id"] == tid
    r = client.get(f"{BASE}/{folder['id']}/files?status=зламаний")
    assert r.status_code == 400 and r.get_json()["error_code"] == "INVALID_ARGUMENT"
    assert client.get(f"{BASE}/999999/files").status_code == 404

    state = client.get(f"{BASE}/record/{tid}").get_json()
    assert state["watched"] is True and state["folder_id"] == folder["id"]
    assert state["rel_path"] == "звіт.md" and state["original_missing"] is True
    assert client.get(f"{BASE}/record/999999").get_json()["watched"] is False
