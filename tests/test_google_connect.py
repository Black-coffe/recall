"""Google connect page, OAuth callback and /api/settings/google routes (google-workspace-connect-06).

Offline: Google is never called. ``google_auth.finish_auth``, ``google_gmail.list_labels`` and
the pollers are faked; the in-memory keyring from conftest applies. Invented addresses only.
"""
from __future__ import annotations

import logging
import sqlite3
import urllib.error
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import keyring
import pytest
from flask import Flask

from app.blueprints.connect import connect_bp
from app.blueprints.settings_api import settings_bp
from app.db.migrations import init_database
from app.services import calendar_ics, google_auth, google_gmail
from app.services import connect_links as cl
from app.services import mail_accounts as ma

BASE = "http://127.0.0.1:5050"
ADDR = "someone@example.org"
CID = "123-zzclient.apps.googleusercontent.com"
CSECRET = "zz-client-secret-8812"
CODE = "4/zz-auth-code-7731"
REFRESH = "1//zz-refresh-token-5519"
LABELS = [{"folder": "INBOX", "display_name": "INBOX", "system": False},
          {"folder": "Label_7", "display_name": "Clients", "system": False},
          {"folder": "SPAM", "display_name": "SPAM", "system": True}]


class FakePoller:
    def __init__(self):
        self.calls = []

    def trigger(self, *args, **kwargs):
        self.calls.append(args)


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "g.db")
    init_database(path)
    return path


@pytest.fixture
def app(db, tmp_path):
    a = Flask(__name__, root_path=str(tmp_path),
              template_folder=str(Path(__file__).resolve().parent.parent / "templates"))
    a.register_blueprint(settings_bp)
    a.register_blueprint(connect_bp)
    a.config.update(TESTING=True, DATABASE=db)
    return a


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def cal_poller(app):
    p = FakePoller()
    app.extensions["calendar_poller"] = p
    return p


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    cl._links.clear()
    google_auth._pending.clear()
    monkeypatch.setenv("RECALL_UI_LANG", "en")

    def no_network(req, timeout=None):
        raise urllib.error.URLError("offline test")
    monkeypatch.setattr(google_auth, "_urlopen", no_network)


@pytest.fixture
def finish(monkeypatch):
    calls = []

    def fake(state, code, port):
        calls.append((state, code, port))
        keyring.set_password(google_auth.KEYRING_SERVICE, ADDR, REFRESH)
        return {"address": ADDR, "scopes": list(google_auth.SCOPES)}
    monkeypatch.setattr(google_auth, "finish_auth", fake)
    return calls


@pytest.fixture
def labels_ok(monkeypatch):
    monkeypatch.setattr(google_gmail, "list_labels", lambda address: [dict(x) for x in LABELS])


def _rows(db, sql, params=()):
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _issue(client, base=BASE):
    r = client.post("/api/settings/google/connect-link", json={}, base_url=base)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _page_path(client, base=BASE):
    return _issue(client, base)["connect_url"].replace(base, "")


def _authorize(client, base=BASE):
    """Through the page: client saved, 303 to Google; returns the issued ``state``."""
    path = _page_path(client, base)
    r = client.post(path, data={"client_id": CID, "secret": CSECRET}, base_url=base)
    assert r.status_code == 303, r.get_data(as_text=True)
    return parse_qs(urlparse(r.headers["Location"]).query)["state"][0]


def _google_keyring_users():
    store = keyring.get_keyring()._data  # the conftest in-memory backend
    return {k for k in store if k[0] == google_auth.KEYRING_SERVICE}


# ------------------------------------------------------------------ link and page

def test_connect_link_shape(client):
    body = _issue(client)
    assert body["success"] is True and body["expires_in"] == 600
    assert body["client_configured"] is False
    assert body["connect_url"].startswith(BASE + "/connect/google/")
    google_auth.save_client(CID, CSECRET)
    assert _issue(client)["client_configured"] is True


def test_page_renders_client_fields_and_banner(client):
    path = _page_path(client)
    r = client.get(path, base_url=BASE)
    html = r.get_data(as_text=True)
    assert r.status_code == 200
    assert 'name="client_id"' in html and 'name="secret"' in html
    assert "connect this Google account" in html
    assert "mailbox" not in html and "this key" not in html
    assert r.headers["Cache-Control"] == "no-store"
    assert client.get("/connect/google/nope", base_url=BASE).status_code == 410


def test_google_page_csp_lets_the_form_reach_google(client):
    # The app-wide CSP has form-action 'self'; a browser then drops the 303 to Google's consent.
    r = client.get(_page_path(client), base_url=BASE)
    csp = r.headers["Content-Security-Policy"]
    form_action = [d for d in csp.split(";") if d.strip().startswith("form-action")][0]
    assert "https://accounts.google.com" in form_action
    assert "'self'" in form_action


def test_banner_has_both_languages():
    from app.core.i18n import tr
    uk, en = tr("connect.warning.google", lang="uk"), tr("connect.warning.google", lang="en")
    assert uk and en and uk != en


def test_bad_client_id_counts_attempts(client):
    path = _page_path(client)
    r = client.post(path, data={"client_id": "not-a-client", "secret": CSECRET}, base_url=BASE)
    html = r.get_data(as_text=True)
    assert r.status_code == 400 and "Attempts left: 2" in html and CSECRET not in html
    assert client.post(path, data={"client_id": "x", "secret": CSECRET}, base_url=BASE).status_code == 400
    assert client.post(path, data={"client_id": "x", "secret": CSECRET}, base_url=BASE).status_code == 410
    assert google_auth.has_client() is False


def test_good_pair_saves_client_and_redirects_to_google(client):
    base = "http://127.0.0.1:5123"
    path = _page_path(client, base)
    r = client.post(path, data={"client_id": CID, "secret": CSECRET}, base_url=base)
    assert r.status_code == 303
    loc = r.headers["Location"]
    assert loc.startswith(google_auth.AUTH_URL + "?")
    q = parse_qs(urlparse(loc).query)
    assert q["redirect_uri"] == ["http://127.0.0.1:5123/connect/google/callback"]
    assert q["client_id"] == [CID] and q["code_challenge_method"] == ["S256"]
    assert CSECRET not in loc
    assert google_auth.has_client() is True
    assert cl.peek("google", path.rsplit("/", 1)[1]) is None


# ------------------------------------------------------------------ callback: the red test

def test_callback_refuses_a_state_it_never_issued(client, db, monkeypatch):
    reached = []
    monkeypatch.setattr(google_auth, "finish_auth", lambda *a, **k: reached.append(a) or {"address": ADDR})
    before = _google_keyring_users()
    r = client.get("/connect/google/callback?state=zz-never-issued&code=x", base_url=BASE)
    assert r.status_code == 400, "callback accepted a state it never issued"
    assert not reached, "finish_auth was reached for an unknown state"
    assert _rows(db, "SELECT id FROM mail_accounts") == []
    assert _google_keyring_users() == before
    assert "zz-never-issued" not in r.get_data(as_text=True)


def test_reused_state_is_refused(client, db, finish, labels_ok, cal_poller):
    state = _authorize(client)
    first = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url=BASE)
    assert first.status_code == 200, first.get_data(as_text=True)
    again = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url=BASE)
    assert again.status_code == 400
    assert len(finish) == 1


def test_google_error_shows_only_the_code(client, db, finish):
    r = client.get("/connect/google/callback?error=admin_policy_enforced&state=zz-st-991"
                   "&error_description=zz-desc-secret&error_uri=zz-uri-x", base_url=BASE)
    html = r.get_data(as_text=True)
    assert r.status_code == 400 and "admin_policy_enforced" in html
    for leaked in ("zz-st-991", "zz-desc-secret", "zz-uri-x"):
        assert leaked not in html
    assert finish == [] and _rows(db, "SELECT id FROM mail_accounts") == []


def test_callback_guard_refuses_foreign_host_with_valid_state(client, db, finish):
    state = _authorize(client)
    r = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url="http://evil.test:5050")
    assert r.status_code == 403
    r = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url=BASE,
                   headers={"X-Forwarded-For": "100.64.0.1"})
    assert r.status_code == 403
    assert finish == [] and _rows(db, "SELECT id FROM mail_accounts") == []


# ------------------------------------------------------------------ callback: happy path

def test_callback_happy_path(client, db, finish, labels_ok, cal_poller, caplog):
    caplog.set_level(logging.DEBUG)
    path = _page_path(client)
    r = client.post(path, data={"client_id": CID, "secret": CSECRET}, base_url=BASE)
    state = parse_qs(urlparse(r.headers["Location"]).query)["state"][0]
    r = client.get(f"/connect/google/callback?state={state}&code={CODE}&scope=x", base_url=BASE)
    html = r.get_data(as_text=True)
    assert r.status_code == 200, html
    assert finish == [(state, CODE, 5050)]
    accounts = _rows(db, "SELECT id, address, auth_kind, drive_enabled FROM mail_accounts")
    assert len(accounts) == 1 and accounts[0]["auth_kind"] == "google" and accounts[0]["address"] == ADDR
    assert accounts[0]["drive_enabled"] == 0
    labels = _rows(db, "SELECT folder, enabled, enrich FROM mail_labels WHERE account_id = ?", (accounts[0]["id"],))
    assert {lb["folder"] for lb in labels} == {"INBOX", "Label_7", "SPAM"}
    enabled = {lb["folder"]: lb["enabled"] for lb in labels}
    assert enabled["INBOX"] == 1, "INBOX not enabled after first connect"
    assert enabled["Label_7"] == 0 and enabled["SPAM"] == 0
    assert all(lb["enrich"] == 0 for lb in labels)
    sources = _rows(db, "SELECT id, kind, enabled, account_id FROM calendar_sources")
    assert len(sources) == 1 and sources[0]["kind"] == "google" and sources[0]["enabled"] == 1
    assert sources[0]["account_id"] == accounts[0]["id"]
    assert cal_poller.calls == [(sources[0]["id"],)]
    assert ADDR in html and "Clients" in html and "INBOX" in html
    for leaked in (CODE, state, REFRESH, CSECRET):
        assert leaked not in html
    text = caplog.text
    assert "code=" not in text
    for leaked in (CODE, state, REFRESH, CSECRET, path.rsplit("/", 1)[1]):
        assert leaked not in text


def test_reconnect_keeps_a_disabled_inbox_off(client, db, finish, labels_ok, cal_poller):
    for attempt in range(2):
        path = _page_path(client)
        r = client.post(path, data={"client_id": CID, "secret": CSECRET}, base_url=BASE)
        state = parse_qs(urlparse(r.headers["Location"]).query)["state"][0]
        r = client.get(f"/connect/google/callback?state={state}&code={CODE}&scope=x", base_url=BASE)
        assert r.status_code == 200
        if attempt == 0:
            with sqlite3.connect(db) as conn:
                conn.execute("UPDATE mail_labels SET enabled = 0 WHERE folder = 'INBOX'")
    labels = _rows(db, "SELECT folder, enabled FROM mail_labels")
    assert {lb["folder"]: lb["enabled"] for lb in labels}["INBOX"] == 0


def test_label_failure_keeps_the_account(client, db, finish, cal_poller, monkeypatch):
    def boom(address):
        raise google_auth.GoogleError("GOOGLE_API_FAILED", "HTTP 500")
    monkeypatch.setattr(google_gmail, "list_labels", boom)
    state = _authorize(client)
    r = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url=BASE)
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "GOOGLE_API_FAILED" in html
    assert len(_rows(db, "SELECT id FROM mail_accounts WHERE auth_kind = 'google'")) == 1
    assert _rows(db, "SELECT id FROM mail_labels") == []


def test_failed_exchange_creates_nothing(client, db, monkeypatch, cal_poller):
    def boom(state, code, port):
        raise google_auth.GoogleError("GOOGLE_ACCESS_DENIED", "scopes not granted")
    monkeypatch.setattr(google_auth, "finish_auth", boom)
    state = _authorize(client)
    r = client.get(f"/connect/google/callback?state={state}&code={CODE}", base_url=BASE)
    assert r.status_code == 400 and "GOOGLE_ACCESS_DENIED" in r.get_data(as_text=True)
    assert _rows(db, "SELECT id FROM mail_accounts") == []
    assert _rows(db, "SELECT id FROM calendar_sources") == [] and cal_poller.calls == []


# ------------------------------------------------------------------ settings routes

def _seed_account(db, *, label_on=True):
    acc = ma.add_google_account(db, ADDR)
    keyring.set_password(google_auth.KEYRING_SERVICE, ADDR, REFRESH)
    labels = ma.upsert_folders(db, acc["id"], [dict(x) for x in LABELS])
    if label_on:
        ma.update_label(db, labels[0]["id"], enabled=True)
    src = calendar_ics.connect_google_source(db, acc["id"], ADDR)
    return acc["id"], src["source_id"]


def test_list_shape_never_a_token(client, db):
    aid, sid = _seed_account(db)
    r = client.get("/api/settings/google")
    body = r.get_json()
    assert r.status_code == 200 and body["success"] is True
    assert body["client_configured"] is False
    (acc,) = body["accounts"]
    assert set(acc) == {"id", "address", "configured", "last_error_code", "labels_enabled", "calendar",
                        "drive_enabled", "drive_synced_at", "drive_files"}
    assert acc["id"] == aid and acc["address"] == ADDR and acc["configured"] is True
    assert acc["labels_enabled"] == 1 and acc["drive_enabled"] is False and acc["drive_files"] == 0
    assert acc["calendar"] == {"source_id": sid, "enabled": True, "events": 0}
    assert REFRESH not in r.get_data(as_text=True)


def test_list_skips_imap_accounts_and_reports_missing_calendar(client, db):
    ma.add_account(db, "imap.user@example.org", "zz-app-pass")
    aid = ma.add_google_account(db, ADDR)["id"]
    accounts = client.get("/api/settings/google").get_json()["accounts"]
    assert [a["id"] for a in accounts] == [aid] and accounts[0]["calendar"] is None


def test_patch_drive_triggers_poller(client, db, app):
    aid, _ = _seed_account(db)
    poller = FakePoller()
    app.extensions["drive_poller"] = poller
    r = client.patch(f"/api/settings/google/{aid}", json={"drive_enabled": True})
    body = r.get_json()
    assert r.status_code == 200 and body["queued"] is True and body["account"]["drive_enabled"] == 1
    assert poller.calls == [(aid,)]
    r = client.patch(f"/api/settings/google/{aid}", json={"drive_enabled": False})
    assert r.get_json()["queued"] is False and poller.calls == [(aid,)]


def test_patch_without_poller_still_saves(client, db):
    aid, _ = _seed_account(db)
    r = client.patch(f"/api/settings/google/{aid}", json={"drive_enabled": True})
    assert r.status_code == 200 and r.get_json()["queued"] is False
    assert _rows(db, "SELECT drive_enabled FROM mail_accounts WHERE id = ?", (aid,))[0]["drive_enabled"] == 1


def test_patch_rejects_bad_body_and_unknown(client, db):
    aid, _ = _seed_account(db)
    assert client.patch(f"/api/settings/google/{aid}", json={"drive_enabled": "yes"}).status_code == 400
    assert client.patch("/api/settings/google/9999", json={"drive_enabled": True}).status_code == 404


def test_delete_soft_disconnects_everything(client, db):
    aid, sid = _seed_account(db)
    ma.set_drive_enabled(db, aid, True)
    r = client.delete(f"/api/settings/google/{aid}")
    body = r.get_json()
    assert r.status_code == 200, body
    assert body["labels_disabled"] == 1 and body["calendar_disabled"] is True and body["records_kept"] is True
    assert _rows(db, "SELECT COUNT(*) n FROM mail_labels WHERE enabled = 1")[0]["n"] == 0
    assert _rows(db, "SELECT enabled FROM calendar_sources WHERE id = ?", (sid,))[0]["enabled"] == 0
    assert _rows(db, "SELECT drive_enabled FROM mail_accounts WHERE id = ?", (aid,))[0]["drive_enabled"] == 0
    assert google_auth.has_token(ADDR) is False
    assert client.delete("/api/settings/google/9999").status_code == 404


def test_delete_is_a_gated_route():
    from app.core import approval_gate
    assert approval_gate._D_ROUTES["settings_api.disconnect_google"] == "google_disconnect"
    assert "google_disconnect" in approval_gate.D_ACTIONS
