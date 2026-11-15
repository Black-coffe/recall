"""Gmail over the API into the mail pipeline (google-workspace-connect-03).

Every Google call is faked at ``google_auth.api_json`` / ``paged`` / ``api_bytes``; the
in-memory keyring from conftest applies; addresses are invented.
"""
from __future__ import annotations

import base64
import importlib
import re
import sqlite3
from datetime import date, datetime, timezone
from email.message import EmailMessage

import pytest
from flask import Flask

from app.db.migrations import init_database
from app.services import google_auth, mail_accounts, mail_imap, mail_parse, mail_sync

TODAY = date(2026, 10, 16)
ADDR = "someone@example.org"
SECRET = "hunter22secret"


def _gmail():
    return importlib.import_module("app.services.google_gmail")


def _ms(y, m, d, h=10):
    return int(datetime(y, m, d, h, tzinfo=timezone.utc).timestamp() * 1000)


def _epoch(d: date) -> int:
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def make_raw(mid, subject, body, sender="Olena <olena@example.net>"):
    m = EmailMessage()
    m["Message-ID"] = mid
    m["Subject"] = subject
    m["From"] = sender
    m["To"] = ADDR
    m["Date"] = "Tue, 13 Oct 2026 10:00:00 +0300"
    m.set_content(body)
    return m.as_bytes()


LABELS = [
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": "SENT", "name": "SENT", "type": "system"},
    {"id": "SPAM", "name": "SPAM", "type": "system"},
    {"id": "TRASH", "name": "TRASH", "type": "system"},
    {"id": "UNREAD", "name": "UNREAD", "type": "system"},
    {"id": "CATEGORY_PROMOTIONS", "name": "CATEGORY_PROMOTIONS", "type": "system"},
    {"id": "Label_12", "name": "Projects", "type": "user"},
]


class FakeGmail:
    """Two labels, three messages; ``fail`` holds ids whose messages.get raises."""

    def __init__(self):
        self.msgs = {
            "m1": (make_raw("<m1@example.net>", "Weekly report", "Hello team, the report is ready."),
                   _ms(2026, 10, 13)),
            "m2": (make_raw("<m2@example.net>", "Access for the stand: пароль: " + SECRET,
                            "The server login.\nпароль: " + SECRET + "\nThanks."),
                   _ms(2026, 10, 14)),
            "m3": (make_raw("<m3@example.net>", "Project plan", "Plan attached below."),
                   _ms(2026, 10, 15)),
        }
        self.in_label = {"INBOX": ["m1", "m2"], "Label_12": ["m3"]}
        self.fail: set = set()
        self.list_calls: list = []
        self.gets: list = []

    def api_json(self, address, url, *, params=None, timeout=30):
        assert address == ADDR
        if url.endswith("/labels"):
            return {"labels": list(LABELS)}
        mid = url.rsplit("/", 1)[1]
        assert "/messages/" in url and (params or {}).get("format") == "raw", (url, params)
        self.gets.append(mid)
        if mid in self.fail:
            raise google_auth.GoogleError("GOOGLE_API_FAILED", "HTTP 500")
        raw, ms = self.msgs[mid]
        return {"id": mid, "internalDate": str(ms),
                "raw": base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")}

    def paged(self, address, url, params, key):
        assert address == ADDR and url.endswith("/messages") and key == "messages"
        label = params["labelIds"]
        label = label[0] if isinstance(label, (list, tuple)) else label
        q = params.get("q") or ""
        self.list_calls.append((label, q))
        after = re.search(r"after:(\d+)", q)
        before = re.search(r"before:(\d+)", q)
        ids = [m for m in self.in_label.get(label, [])
               if (after is None or self.msgs[m][1] // 1000 >= int(after.group(1)))
               and (before is None or self.msgs[m][1] // 1000 < int(before.group(1)))]
        for m in sorted(ids, key=lambda i: -self.msgs[i][1]):
            yield {"id": m, "threadId": "t-" + m}


class FakeQueue:
    def __init__(self):
        self.jobs = []

    def submit(self, name, fn, meta=None):
        self.jobs.append((name, dict(meta or {})))
        return "job"


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "g.db")
    init_database(db)
    from config import Config
    monkeypatch.setattr(Config, "DOCUMENTS_FOLDER", str(tmp_path / "documents"), raising=False)
    fake = FakeGmail()
    monkeypatch.setattr(google_auth, "api_json", fake.api_json)
    monkeypatch.setattr(google_auth, "paged", fake.paged)

    def no_bytes(*a, **k):
        raise AssertionError("api_bytes is not part of the Gmail path")

    monkeypatch.setattr(google_auth, "api_bytes", no_bytes)
    queue = FakeQueue()
    from app import state
    from app.services import embeddings
    monkeypatch.setattr(state, "job_queue", queue)
    monkeypatch.setattr(embeddings, "is_available", lambda: True)
    enriched = []
    monkeypatch.setattr(mail_sync.document_ingest, "submit_enrichment",
                        lambda tid, db_path: enriched.append(tid))
    acc = mail_accounts.add_google_account(db, ADDR)
    mail_accounts.upsert_folders(db, acc["id"], [{"folder": lb["id"], "display_name": lb["name"]}
                                                 for lb in LABELS])
    labels = {lb["folder"]: lb for lb in mail_accounts.list_labels(db, acc["id"])}
    return {"db": db, "acc": acc["id"], "labels": labels, "fake": fake, "queue": queue,
            "enriched": enriched}


def rows(db):
    c = sqlite3.connect(db)
    c.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in c.execute(
            "SELECT * FROM transcriptions WHERE source_type='email' ORDER BY mail_message_id")]
    finally:
        c.close()


def label(env, folder):
    return next(lb for lb in mail_accounts.list_labels(env["db"], env["acc"]) if lb["folder"] == folder)


def account(env):
    return next(a for a in mail_accounts.list_accounts(env["db"]) if a["id"] == env["acc"])


# ---------------------------------------------------------------- red test

def test_failed_message_keeps_cursor_and_is_refetched(env):
    fake = env["fake"]
    fake.in_label["INBOX"] = ["m1", "m2", "m3"]
    fake.fail.add("m2")
    lid = env["labels"]["INBOX"]["id"]
    mail_accounts.update_label(env["db"], lid, enabled=True)
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    lb = label(env, "INBOX")
    failed_ms = fake.msgs["m2"][1]
    assert lb["cursor_ms"] is not None and lb["cursor_ms"] < failed_ms, \
        "cursor_ms advanced past a failed message"
    assert [r["mail_message_id"] for r in rows(env["db"])] == ["<m1@example.net>", "<m3@example.net>"]
    assert lb["last_error_code"] == "GOOGLE_API_FAILED"
    fake.fail.clear()
    fake.gets.clear()
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    assert "m2" in fake.gets
    assert len(rows(env["db"])) == 3
    lb = label(env, "INBOX")
    assert lb["cursor_ms"] == fake.msgs["m3"][1] and lb["last_error_code"] is None
    # An unchanged label: the overlap query refetches, idx_tx_mail_msg absorbs it.
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    assert len(rows(env["db"])) == 3
    assert len(env["queue"].jobs) == 3


# ---------------------------------------------------------------- labels

def test_list_labels_shape_and_system_flags(env):
    got = {f["folder"]: f for f in _gmail().list_labels(ADDR)}
    assert got["Label_12"] == {"folder": "Label_12", "display_name": "Projects", "system": False}
    assert {k for k, f in got.items() if f["system"]} == {"SPAM", "TRASH", "UNREAD", "CATEGORY_PROMOTIONS"}
    assert not got["INBOX"]["system"] and not got["SENT"]["system"]
    lb = env["labels"]["Label_12"]
    assert lb["enabled"] == 0 and lb["enrich"] == 0 and lb["uidvalidity"] is None and lb["last_uid"] is None


def test_fetch_raw_decodes_base64url(env):
    raw, ms = _gmail().fetch_raw(ADDR, "m1")
    assert raw == env["fake"].msgs["m1"][0] and ms == env["fake"].msgs["m1"][1]


# ---------------------------------------------------------------- sync

def test_sync_stores_like_the_imap_path(env):
    db, fake = env["db"], env["fake"]
    mail_accounts.update_label(db, env["labels"]["INBOX"]["id"], enabled=True)
    mail_accounts.update_label(db, env["labels"]["Label_12"]["id"], enabled=True)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE mail_labels SET enrich = 1 WHERE id = ?", (env["labels"]["Label_12"]["id"],))
    res = mail_sync.sync_account(db, env["acc"], today=TODAY)
    assert res["new"] == 3 and res["errors"] == 0
    got = {r["mail_message_id"]: r for r in rows(db)}
    assert len(got) == 3
    for mid, folder in (("m1", "INBOX"), ("m2", "INBOX"), ("m3", "Label_12")):
        p = mail_parse.parse_message(fake.msgs[mid][0])
        r = got[p.message_id]
        assert r["mail_folder"] == folder and r["mail_account_id"] == env["acc"]
        assert r["transcript_text"] == p.body and r["mail_subject"] == p.subject
        assert r["mail_enrich"] == (1 if folder == "Label_12" else 0)
    m2 = got["<m2@example.net>"]
    assert SECRET not in m2["transcript_text"] and SECRET not in (m2["mail_subject"] or "")
    assert m2["transcript_text"] == mail_parse.mask(m2["transcript_text"])
    assert sorted(j[1]["transcription_id"] for j in env["queue"].jobs) == sorted(r["id"] for r in got.values())
    assert all(j[0] == "mail_embed" for j in env["queue"].jobs)
    assert env["enriched"] == [got["<m3@example.net>"]["id"]]
    assert label(env, "INBOX")["cursor_ms"] == fake.msgs["m2"][1]
    assert label(env, "Label_12")["cursor_ms"] == fake.msgs["m3"][1]
    assert account(env)["last_error_code"] is None


def test_first_sync_window_and_cap(env, monkeypatch):
    monkeypatch.setenv("MAIL_BACKFILL_MONTHS", "24")
    lid = env["labels"]["INBOX"]["id"]
    mail_accounts.update_label(env["db"], lid, enabled=True)
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY, first_months_cap=12)
    since = mail_sync._months_ago(TODAY, 12)
    assert env["fake"].list_calls == [("INBOX", f"after:{_epoch(since)}")]
    lb = label(env, "INBOX")
    assert lb["synced_since"] == since.isoformat()
    # Incremental: from cursor_ms minus one day.
    env["fake"].list_calls.clear()
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    assert env["fake"].list_calls == [("INBOX", f"after:{lb['cursor_ms'] // 1000 - 86400}")]


def test_first_sync_default_months(env, monkeypatch):
    monkeypatch.setenv("MAIL_BACKFILL_MONTHS", "3")
    mail_accounts.update_label(env["db"], env["labels"]["INBOX"]["id"], enabled=True)
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    since = mail_sync._months_ago(TODAY, 3)
    assert env["fake"].list_calls == [("INBOX", f"after:{_epoch(since)}")]


def test_load_deeper_asks_the_gap_and_lowers_synced_since(env, monkeypatch):
    monkeypatch.setenv("MAIL_BACKFILL_MONTHS", "1")
    lid = env["labels"]["INBOX"]["id"]
    mail_accounts.update_label(env["db"], lid, enabled=True)
    mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    old = label(env, "INBOX")
    env["fake"].msgs["m0"] = (make_raw("<m0@example.net>", "Old one", "From last spring."), _ms(2026, 4, 2))
    env["fake"].in_label["INBOX"].append("m0")
    env["fake"].list_calls.clear()
    mail_sync.sync_account(env["db"], env["acc"], months=8, today=TODAY)
    since, current = mail_sync._months_ago(TODAY, 8), date.fromisoformat(old["synced_since"])
    assert env["fake"].list_calls == [("INBOX", f"after:{_epoch(since)} before:{_epoch(current)}")]
    lb = label(env, "INBOX")
    assert lb["synced_since"] == since.isoformat() and lb["cursor_ms"] == old["cursor_ms"]
    assert "<m0@example.net>" in {r["mail_message_id"] for r in rows(env["db"])}


def test_reauth_required_skips_account_imap_still_syncs(env, monkeypatch):
    db = env["db"]
    mail_accounts.update_label(db, env["labels"]["INBOX"]["id"], enabled=True)
    imap_acc = mail_accounts.add_account(db, "me@example.com", "app-pass-4417")
    mail_accounts.upsert_folders(db, imap_acc["id"], [{"folder": "INBOX"}])
    imap_lb = mail_accounts.list_labels(db, imap_acc["id"])[0]
    mail_accounts.update_label(db, imap_lb["id"], enabled=True)
    connects = []

    class Imap:
        def examine(self, folder):
            return {"uidvalidity": 1, "exists": 0}

        def search_since(self, since, before=None):
            return []

        def search_after_uid(self, uid):
            return []

        def fetch_raw(self, uids, batch=50):
            return iter(())

        def close(self):
            pass

    def connect(address, password, **kw):
        connects.append(address)
        return Imap()

    monkeypatch.setattr(mail_imap, "connect", connect)
    calls = []

    def reauth(address, url, params, key):
        calls.append(url)
        raise google_auth.GoogleError("GOOGLE_REAUTH_REQUIRED", "refresh token revoked or expired")
        yield  # pragma: no cover

    monkeypatch.setattr(google_auth, "paged", reauth)
    mail_sync.sync_all(db, today=TODAY)
    assert account(env)["last_error_code"] == "GOOGLE_REAUTH_REQUIRED"
    assert connects == ["me@example.com"] and len(calls) == 1
    mail_sync.sync_all(db, today=TODAY)
    assert len(calls) == 1 and connects == ["me@example.com"] * 2
    mail_accounts.add_google_account(db, ADDR)          # reconnect clears the code
    monkeypatch.setattr(google_auth, "paged", env["fake"].paged)
    mail_sync.sync_all(db, today=TODAY)
    assert len(rows(db)) == 2 and account(env)["last_error_code"] is None


def test_label_list_failure_is_the_google_code(env, monkeypatch):
    mail_accounts.update_label(env["db"], env["labels"]["INBOX"]["id"], enabled=True)

    def limited(address, url, params, key):
        raise google_auth.GoogleError("GOOGLE_RATE_LIMITED", "HTTP 429")
        yield  # pragma: no cover

    monkeypatch.setattr(google_auth, "paged", limited)
    res = mail_sync.sync_account(env["db"], env["acc"], today=TODAY)
    assert res["errors"] == 1
    assert label(env, "INBOX")["last_error_code"] == "GOOGLE_RATE_LIMITED"


# ---------------------------------------------------------------- HTTP

@pytest.fixture
def client(env):
    from app.blueprints.mail import mail_bp
    a = Flask(__name__)
    a.register_blueprint(mail_bp)
    a.config["TESTING"] = True
    a.config["DATABASE"] = env["db"]
    return a.test_client()


def test_label_refresh_routes_use_gmail(env, client, monkeypatch):
    def no_imap(*a, **k):
        raise AssertionError("IMAP must not be used for a google account")

    monkeypatch.setattr(mail_imap, "connect", no_imap)
    LABELS.append({"id": "Label_99", "name": "Fresh", "type": "user"})
    try:
        r = client.get(f"/api/mail/accounts/{env['acc']}/labels?refresh=1")
        assert r.status_code == 200, r.get_json()
        assert "Label_99" in {lb["folder"] for lb in r.get_json()["labels"]}
        r = client.post(f"/api/mail/accounts/{env['acc']}/labels/refresh")
        assert r.status_code == 200 and r.get_json()["success"] is True
    finally:
        LABELS.pop()


@pytest.mark.parametrize("code,status", [
    ("GOOGLE_REAUTH_REQUIRED", 409), ("GOOGLE_NOT_CONFIGURED", 409),
    ("GOOGLE_API_FAILED", 502), ("GOOGLE_RATE_LIMITED", 429),
])
def test_label_refresh_google_errors(env, client, monkeypatch, code, status):
    def boom(*a, **k):
        raise google_auth.GoogleError(code, "x")

    monkeypatch.setattr(google_auth, "api_json", boom)
    for r in (client.get(f"/api/mail/accounts/{env['acc']}/labels?refresh=1"),
              client.post(f"/api/mail/accounts/{env['acc']}/labels/refresh")):
        body = r.get_json()
        assert r.status_code == status and body["error_code"] == code and body["success"] is False


def test_delete_google_account_refused(env, client):
    r = client.delete(f"/api/mail/accounts/{env['acc']}")
    body = r.get_json()
    assert r.status_code == 400 and body["error_code"] == "USE_GATED_ROUTE"
    assert body["route"] == f"/api/settings/google/{env['acc']}"
    assert account(env) is not None
    imap_acc = mail_accounts.add_account(env["db"], "me@example.com", "app-pass-4417")
    assert client.delete(f"/api/mail/accounts/{imap_acc['id']}").status_code == 200
