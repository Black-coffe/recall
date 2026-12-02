"""Intake-narrowing actions behind the approval dialog (agent-intake-dialog-1128 S1).

A non-``ui`` caller that narrows what Recall collects (stop listening to a Telegram chat, pause a
recording, retarget it to fewer applications, turn the copilot off, turn a mail folder or Google
Drive off) waits on the owner's Windows dialog; No or a timeout changes nothing. The owner's UI
token passes without a dialog; widening and resuming stay plain writes. The app is wired like
``app.py`` (auth gate -> approval gate -> audit hooks) over a temp DB; no window opens
(``tests/conftest.py`` answers No unless ``approve_dialogs`` is requested).
"""
from __future__ import annotations

import pytest
from flask import Flask

from app import state as app_state
from app.blueprints import settings_api as settings_mod
from app.blueprints import telegram as telegram_mod
from app.blueprints.mail import mail_bp
from app.blueprints.recording import recording_bp
from app.blueprints.settings_api import settings_bp
from app.blueprints.telegram import telegram_bp
from app.core import approval_gate, audit_hooks, auth
from app.core.i18n import server_lang, tr
from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import approval_summaries
from app.services import mail_accounts as ma
from app.services.recording.session_store import SessionStoreError

UI = {auth.UI_TOKEN_HEADER: auth.ui_token()}
SID = "rec_intake1"
ADDR = "someone@example.org"
NEW_ACTIONS = ("telegram_disable_chat", "recording_pause", "recording_narrow", "copilot_disable",
               "mail_label_disable", "drive_disable")


# ------------------------------------------------------------------ fakes

class _Store:
    def __init__(self, manifests):
        self.manifests = manifests

    def read(self, sid):
        if sid not in self.manifests:
            raise SessionStoreError(sid)
        return dict(self.manifests[sid])

    def modify(self, sid, fn):
        fn(self.manifests[sid])


class _Service:
    def __init__(self, manifest):
        self._store = _Store({SID: manifest})
        self.live = {SID}
        self.paused, self.resumed, self.retargets = [], [], []

    @property
    def store(self):
        return self._store

    def active_session_ids(self):
        return sorted(self.live)

    def is_active(self, sid):
        return sid in self.live

    def get_state(self, sid):
        return {"session_id": sid, "status": "recording", "is_active": True, "elapsed_seconds": 125.0}

    def pause(self, sid):
        self.paused.append(sid)

    def resume(self, sid):
        self.resumed.append(sid)

    def retarget_system(self, sid, spec, reason="user"):
        self.retargets.append(spec.to_dict())
        return {"source": spec.to_dict(), "event": {}, "applied_on_resume": False}


def _manifest(mode="include", apps=("zoom.exe", "teams.exe"), started_by="mcp", status="recording"):
    return {"session_id": SID, "status": status, "started_by": started_by, "name": None,
            "auto_name": "Дзвінок з фондом", "streams": {
                "mic": {"source": {"device_index": 1}},
                "system": {"source": {"mode": mode, "apps": list(apps), "device_index": None}}}}


# ------------------------------------------------------------------ fixtures

@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "intake_gate.db")
    init_database(path)
    with get_db_connection(path) as conn:
        conn.execute("INSERT INTO tg_monitored_chats (chat_id, title, enabled) VALUES "
                     "(-1001, 'Робочий чат', 1), (-1004, 'Вимкнений чат', 0)")
        conn.commit()
    return path


@pytest.fixture
def google(db):
    acc = ma.add_google_account(db, ADDR)
    ma.set_drive_enabled(db, acc["id"], True)
    labels = ma.upsert_folders(db, acc["id"], [{"folder": "Label_7", "display_name": "Клієнти",
                                                 "system": False}])
    ma.update_label(db, labels[0]["id"], enabled=True)
    return {"account_id": acc["id"], "label_id": labels[0]["id"]}


@pytest.fixture
def service(monkeypatch):
    svc = _Service(_manifest())
    monkeypatch.setattr(app_state, "recording_service", svc, raising=False)
    return svc


@pytest.fixture
def env_writes(monkeypatch):
    writes = []
    monkeypatch.setattr(settings_mod, "_set_env_var", lambda name, value: writes.append((name, value)))
    monkeypatch.setattr(app_state, "copilot_service", object(), raising=False)
    return writes


@pytest.fixture
def client(db, tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_LOCAL_TRUSTED", "1")
    monkeypatch.setattr(telegram_mod, "_listener_call", lambda *a, **k: (True, {"queued": True}))
    a = Flask(__name__, root_path=str(tmp_path))
    a.config.update(TESTING=True, DATABASE=db)
    for bp in (telegram_bp, recording_bp, settings_bp, mail_bp):
        a.register_blueprint(bp)
    auth.register(a)
    approval_gate.register(a)
    audit_hooks.register(a)
    return a.test_client()


@pytest.fixture(autouse=True)
def _isolation(monkeypatch):
    approval_gate.reset_counters()
    monkeypatch.setattr(app_state, "recording_service", None, raising=False)
    yield
    approval_gate.reset_counters()


def _chat_enabled(db, chat_id):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT enabled FROM tg_monitored_chats WHERE chat_id = ?",
                            (chat_id,)).fetchone()["enabled"]


def _label_enabled(db, label_id):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT enabled FROM mail_labels WHERE id = ?", (label_id,)).fetchone()["enabled"]


def _drive_enabled(db, account_id):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT drive_enabled FROM mail_accounts WHERE id = ?",
                            (account_id,)).fetchone()["drive_enabled"]


def _denied(r):
    assert r.status_code == 403, r.get_json()
    assert r.get_json()["error_code"] == "APPROVAL_DENIED"


# ------------------------------------------------------------------ tables

def test_tables_declare_the_new_actions():
    assert set(NEW_ACTIONS) <= set(approval_gate.D_ACTIONS)
    assert {"recording_pause", "recording_narrow"} <= approval_gate.RECORDING_ALLOWED_ACTIONS
    table = approval_gate._CONDITIONAL_D_ROUTES
    assert table["telegram.tg_disable_chat"][0] == "telegram_disable_chat"
    assert table["telegram.tg_chats_upsert"][0] == "telegram_disable_chat"
    assert table["recording.pause_recording"][0] == "recording_pause"
    assert table["recording.set_system_source"][0] == "recording_narrow"
    assert table["settings_api.toggle_copilot"][0] == "copilot_disable"
    assert table["mail.mail_label_patch"][0] == "mail_label_disable"
    assert table["settings_api.update_google"][0] == "drive_disable"
    for endpoint in ("telegram.tg_disable_chat", "telegram.tg_chats_upsert", "recording.pause_recording",
                     "recording.set_system_source", "settings_api.toggle_copilot", "mail.mail_label_patch",
                     "settings_api.update_google"):
        assert endpoint in approval_summaries.BUILDERS, endpoint
    for action in NEW_ACTIONS:
        for lang in ("uk", "en"):
            assert tr(f"approvals.action.{action}", lang=lang) != f"approvals.action.{action}"
            assert tr(f"approvals.impact.{action}", lang=lang, count=1) != f"approvals.impact.{action}"


# ------------------------------------------------------------------ Telegram

def test_agent_disable_chat_denied_leaves_it_enabled(client, db, dialog_stub):
    r = client.post("/api/telegram/chats/-1001/disable")
    _denied(r)
    assert _chat_enabled(db, -1001) == 1
    text = dialog_stub.calls[-1][1]
    assert "Робочий чат" in text
    assert tr("approvals.action.telegram_disable_chat", lang=server_lang()) in text


def test_agent_disable_chat_approved_applies(client, db, approve_dialogs):
    r = client.post("/api/telegram/chats/-1001/disable")
    assert r.status_code == 200, r.get_json()
    assert _chat_enabled(db, -1001) == 0
    assert len(approve_dialogs.calls) == 1


def test_ui_disable_chat_has_no_dialog(client, db, dialog_stub):
    r = client.post("/api/telegram/chats/-1001/disable", headers=UI)
    assert r.status_code == 200
    assert _chat_enabled(db, -1001) == 0
    assert dialog_stub.calls == []


def test_disable_unknown_chat_answers_404_without_dialog(client, dialog_stub):
    r = client.post("/api/telegram/chats/-999/disable")
    assert (r.status_code, r.get_json()["error_code"]) == (404, "NOT_MONITORED")
    assert dialog_stub.calls == []


@pytest.mark.parametrize("off", [False, 0, "false", "0", None], ids=["false", "zero", "str-false", "str-zero", "null"])
def test_agent_upsert_turning_off_is_gated(client, db, dialog_stub, off):
    r = client.post("/api/telegram/chats", json={"chat_id": -1001, "enabled": off})
    assert r.status_code in (400, 403), r.get_json()
    assert _chat_enabled(db, -1001) == 1


def test_agent_upsert_off_approved_applies(client, db, approve_dialogs):
    r = client.post("/api/telegram/chats", json={"chat_id": -1001, "enabled": False})
    assert r.status_code == 200, r.get_json()
    assert _chat_enabled(db, -1001) == 0
    assert len(approve_dialogs.calls) == 1


def test_agent_upsert_without_enabled_has_no_dialog(client, db, dialog_stub):
    r = client.post("/api/telegram/chats", json={"chat_id": -1001})
    assert r.status_code == 200, r.get_json()
    assert dialog_stub.calls == []


def test_ui_upsert_off_has_no_dialog(client, db, dialog_stub):
    r = client.post("/api/telegram/chats", json={"chat_id": -1001, "enabled": False}, headers=UI)
    assert r.status_code == 200
    assert _chat_enabled(db, -1001) == 0
    assert dialog_stub.calls == []


def test_upsert_non_object_body_is_refused_without_running(client, db, dialog_stub):
    r = client.post("/api/telegram/chats", json=[-1001, False])
    assert r.status_code == 400
    assert _chat_enabled(db, -1001) == 1


def test_a_predicate_that_raises_gates(client, db, dialog_stub, monkeypatch):
    def _boom(view_args):
        raise RuntimeError("predicate broke")
    monkeypatch.setitem(approval_gate._CONDITIONAL_D_ROUTES, "telegram.tg_chats_upsert",
                        ("telegram_disable_chat", _boom))
    # the real predicate would let this through (the chat is already off); the broken one gates it
    _denied(client.post("/api/telegram/chats", json={"chat_id": -1004, "enabled": False}))
    assert len(dialog_stub.calls) == 1
    r = client.post("/api/telegram/chats", json={"chat_id": -1001, "enabled": True})
    assert r.status_code == 400
    assert _chat_enabled(db, -1001) == 1


def test_disable_chat_during_a_recording_is_refused(client, db, service, dialog_stub):
    r = client.post("/api/telegram/chats/-1001/disable")
    assert (r.status_code, r.get_json()["error_code"]) == (409, "RECORDING_ACTIVE")
    assert _chat_enabled(db, -1001) == 1
    assert dialog_stub.calls == []


# ------------------------------------------------------------------ recording

def test_agent_pause_mid_call_reaches_the_dialog_and_denial_keeps_recording(client, service, dialog_stub):
    r = client.post(f"/api/recording/{SID}/pause")
    _denied(r)
    assert service.paused == []
    text = dialog_stub.calls[-1][1]
    assert "Дзвінок з фондом" in text and SID in text
    assert tr("approvals.action.recording_pause", lang=server_lang()) in text


def test_agent_pause_approved_applies(client, service, approve_dialogs):
    r = client.post(f"/api/recording/{SID}/pause")
    assert r.status_code == 200, r.get_json()
    assert service.paused == [SID]


def test_ui_pause_has_no_dialog(client, service, dialog_stub):
    r = client.post(f"/api/recording/{SID}/pause", headers=UI)
    assert r.status_code == 200
    assert service.paused == [SID]
    assert dialog_stub.calls == []


def test_agent_pause_of_owner_session_is_refused_without_dialog(client, service, dialog_stub):
    service.store.manifests[SID] = _manifest(started_by="ui")
    r = client.post(f"/api/recording/{SID}/pause")
    assert (r.status_code, r.get_json()["error_code"]) == (403, "OWNER_SESSION")
    assert dialog_stub.calls == [] and service.paused == []


def test_agent_resume_has_no_dialog(client, service, dialog_stub):
    r = client.post(f"/api/recording/{SID}/resume")
    assert r.status_code == 200
    assert service.resumed == [SID]
    assert dialog_stub.calls == []


@pytest.mark.parametrize("current, body", [
    (("include", ("zoom.exe", "teams.exe")), {"mode": "include", "apps": ["zoom.exe"]}),
    (("include", ("zoom.exe",)), {"mode": "exclude", "apps": ["zoom.exe"]}),
    (("all", ()), {"mode": "include", "apps": ["zoom.exe"]}),
    (("all", ()), {"mode": "exclude", "apps": ["chrome.exe"]}),
    (("exclude", ("chrome.exe",)), {"mode": "exclude", "apps": ["zoom.exe"]}),
    (("exclude", ("chrome.exe",)), {"mode": "include", "apps": ["zoom.exe"]}),
], ids=["include-fewer", "include-to-exclude-own", "all-to-include", "all-to-exclude",
        "exclude-other", "exclude-to-include"])
def test_agent_narrowing_retarget_mid_call_reaches_the_dialog(client, service, dialog_stub, current, body):
    service.store.manifests[SID] = _manifest(mode=current[0], apps=current[1])
    r = client.post(f"/api/recording/{SID}/system-source", json=body)
    _denied(r)
    assert service.retargets == []
    assert len(dialog_stub.calls) == 1
    assert tr("approvals.action.recording_narrow", lang=server_lang()) in dialog_stub.calls[-1][1]


@pytest.mark.parametrize("current, body", [
    (("include", ("zoom.exe",)), {"mode": "all"}),
    (("include", ("zoom.exe",)), {"mode": "include", "apps": ["zoom.exe", "teams.exe"]}),
    (("include", ("zoom.exe",)), {"mode": "exclude", "apps": ["chrome.exe"]}),
    (("exclude", ("chrome.exe",)), {"mode": "all"}),
    (("exclude", ("chrome.exe",)), {"mode": "exclude", "apps": ["chrome.exe"]}),
], ids=["include-to-all", "include-more", "include-to-exclude-other", "exclude-to-all", "exclude-same"])
def test_agent_widening_retarget_has_no_dialog(client, service, dialog_stub, current, body):
    service.store.manifests[SID] = _manifest(mode=current[0], apps=current[1])
    r = client.post(f"/api/recording/{SID}/system-source", json=body)
    assert r.status_code == 200, r.get_json()
    assert len(service.retargets) == 1
    assert dialog_stub.calls == []


def test_agent_narrowing_retarget_approved_applies(client, service, approve_dialogs):
    r = client.post(f"/api/recording/{SID}/system-source", json={"mode": "include", "apps": ["zoom.exe"]})
    assert r.status_code == 200, r.get_json()
    assert service.retargets == [{"mode": "include", "apps": ["zoom.exe"], "device_index": None}]


def test_ui_narrowing_retarget_has_no_dialog(client, service, dialog_stub):
    r = client.post(f"/api/recording/{SID}/system-source", json={"mode": "include", "apps": ["zoom.exe"]},
                    headers=UI)
    assert r.status_code == 200
    assert len(service.retargets) == 1
    assert dialog_stub.calls == []


# ------------------------------------------------------------------ copilot

@pytest.mark.parametrize("off", [False, "false", 0], ids=["false", "str-false", "zero"])
def test_agent_copilot_off_is_gated(client, env_writes, dialog_stub, off):
    r = client.post("/api/settings/copilot/toggle", json={"enabled": off})
    assert r.status_code in (400, 403), r.get_json()
    assert env_writes == []


def test_agent_copilot_off_denied_opens_the_dialog(client, env_writes, dialog_stub):
    _denied(client.post("/api/settings/copilot/toggle", json={"enabled": False}))
    assert len(dialog_stub.calls) == 1
    assert tr("approvals.action.copilot_disable", lang=server_lang()) in dialog_stub.calls[-1][1]


def test_agent_copilot_off_approved_applies(client, env_writes, approve_dialogs):
    r = client.post("/api/settings/copilot/toggle", json={"enabled": False})
    assert r.status_code == 200, r.get_json()
    assert env_writes == [("COPILOT_ENABLED", "0")]


def test_agent_copilot_on_and_ui_off_have_no_dialog(client, env_writes, dialog_stub):
    assert client.post("/api/settings/copilot/toggle", json={"enabled": True}).status_code == 200
    assert client.post("/api/settings/copilot/toggle", json={"enabled": False}, headers=UI).status_code == 200
    assert env_writes == [("COPILOT_ENABLED", "1"), ("COPILOT_ENABLED", "0")]
    assert dialog_stub.calls == []


# ------------------------------------------------------------------ mail folder and Drive

@pytest.mark.parametrize("off", [False, "false", 0], ids=["false", "str-false", "zero"])
def test_agent_mail_folder_off_is_gated(client, db, google, dialog_stub, off):
    r = client.patch(f"/api/mail/labels/{google['label_id']}", json={"enabled": off})
    assert r.status_code in (400, 403), r.get_json()
    assert _label_enabled(db, google["label_id"]) == 1


def test_agent_mail_folder_off_denied_then_approved(client, db, google, dialog_stub, monkeypatch):
    _denied(client.patch(f"/api/mail/labels/{google['label_id']}", json={"enabled": False}))
    assert "Клієнти" in dialog_stub.calls[-1][1]
    from app.services import approvals
    monkeypatch.setattr(approvals, "_show_dialog", lambda *a, **k: approvals.IDYES)
    approval_gate.reset_counters()
    r = client.patch(f"/api/mail/labels/{google['label_id']}", json={"enabled": False})
    assert r.status_code == 200, r.get_json()
    assert _label_enabled(db, google["label_id"]) == 0


def test_ui_mail_folder_off_and_agent_category_have_no_dialog(client, db, google, dialog_stub):
    r = client.patch(f"/api/mail/labels/{google['label_id']}", json={"category_id": None})
    assert r.status_code == 200, r.get_json()
    r = client.patch(f"/api/mail/labels/{google['label_id']}", json={"enabled": False}, headers=UI)
    assert r.status_code == 200
    assert _label_enabled(db, google["label_id"]) == 0
    assert dialog_stub.calls == []


@pytest.mark.parametrize("off", [False, "false", 0], ids=["false", "str-false", "zero"])
def test_agent_drive_off_is_gated(client, db, google, dialog_stub, off):
    r = client.patch(f"/api/settings/google/{google['account_id']}", json={"drive_enabled": off})
    assert r.status_code in (400, 403), r.get_json()
    assert _drive_enabled(db, google["account_id"]) == 1


def test_agent_drive_off_approved_applies(client, db, google, approve_dialogs):
    r = client.patch(f"/api/settings/google/{google['account_id']}", json={"drive_enabled": False})
    assert r.status_code == 200, r.get_json()
    assert _drive_enabled(db, google["account_id"]) == 0
    assert ADDR in approve_dialogs.calls[-1][1]


def test_ui_drive_off_and_agent_drive_on_have_no_dialog(client, db, google, dialog_stub):
    r = client.patch(f"/api/settings/google/{google['account_id']}", json={"drive_enabled": False}, headers=UI)
    assert r.status_code == 200
    r = client.patch(f"/api/settings/google/{google['account_id']}", json={"drive_enabled": True})
    assert r.status_code == 200
    assert _drive_enabled(db, google["account_id"]) == 1
    assert dialog_stub.calls == []
