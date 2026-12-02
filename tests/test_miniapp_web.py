"""tg-task-miniapp-03: the Mini App page, its ping, the /api/tg/deck routes and page-only headers."""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from flask import Flask

from app.core import auth
from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import task_deck
from app.services.pipes_privacy import PrivacyError

ROOT = Path(__file__).resolve().parent.parent
TOKEN = "123456:TESTTOKEN"
OWNER = 4242
PAGE_CSP = ("default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors https://web.telegram.org")
MISSING = "MINIAPP_BLUEPRINT_MISSING"


def _blueprint():
    assert importlib.util.find_spec("app.blueprints.miniapp") is not None, MISSING
    from app.blueprints import miniapp as mbp
    return mbp


def _init_data(user_id=OWNER, token=TOKEN):
    fields = {"query_id": "AAA", "user": json.dumps({"id": user_id, "first_name": "O"}),
              "auth_date": str(int(time.time())), "signature": "zzz"}
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    return "&".join(f"{quote(k)}={quote(v)}" for k, v in fields.items())


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_CHAT_ID", str(OWNER))
    monkeypatch.delenv("RECALL_API_KEY", raising=False)
    monkeypatch.setenv("RECALL_PROXY_ALLOWED_IPS", "100.64.0.7")
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    (tmp_path / "private.txt").write_text("secretword\n", encoding="utf-8")


@pytest.fixture
def db(tmp_path, env):
    path = str(tmp_path / "d.db")
    init_database(path)
    with get_db_connection(path) as conn:
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, transcript_text, "
                     "meeting_date) VALUES (1, 'recording', 'Weekly call', "
                     "'We must prepare the budget report', '2026-10-20')")
        for iid in (101, 102):
            conn.execute("INSERT INTO action_items (id, transcription_id, task, status, importance, "
                         "for_whom, confidence) VALUES (?, 1, ?, 'proposed', 2, 'owner', 0.9)",
                         (iid, f"Prepare the budget report {iid}"))
        conn.commit()
    return path


@pytest.fixture
def client(db):
    mbp = _blueprint()
    app = Flask(__name__, template_folder=str(ROOT / "templates"),
                static_folder=str(ROOT / "static"))
    app.config["DATABASE"] = db
    auth.register(app)
    app.register_blueprint(mbp.miniapp_bp)
    return app.test_client()


def _call(client, method, path, init=True, **kw):
    headers = {"X-Forwarded-For": "198.51.100.9"}
    if init:
        headers["X-Telegram-Init-Data"] = _init_data()
    return getattr(client, method)(path, headers=headers,
                                   environ_overrides={"REMOTE_ADDR": "127.0.0.1"}, **kw)


# ------------------------------------------------------------------ API

def test_deck_needs_init_data_through_the_proxy(client):
    assert _call(client, "get", "/api/tg/deck", init=False).status_code == 401
    r = _call(client, "get", "/api/tg/deck")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["success"] is True
    assert {c["item_id"] for c in body["deck"]["cards"]} == {101, 102}
    assert "queued" in body["deck"]


def test_act_is_journaled_as_telegram_owner(client, db):
    _call(client, "get", "/api/tg/deck")
    r = _call(client, "post", "/api/tg/deck/101/act", json={"action": "approve"})
    assert r.status_code == 200, r.get_json()
    body = r.get_json()
    assert body["success"] and body["card"]["state"] == "decided"
    assert set(body["deck"]) >= {"position", "total", "queued", "summary"}
    with get_db_connection(db) as conn:
        ev = conn.execute("SELECT source, actor FROM action_item_events WHERE item_id = 101 "
                          "AND action = 'approve'").fetchone()
    assert (ev["source"], ev["actor"]) == ("telegram", f"tg:{OWNER}")
    r = _call(client, "post", "/api/tg/deck/101/undo")
    assert r.status_code == 200 and r.get_json()["card"]["state"] == "pending"


def test_act_error_mapping(client):
    _call(client, "get", "/api/tg/deck")
    r = _call(client, "post", "/api/tg/deck/999/act", json={"action": "approve"})
    assert (r.status_code, r.get_json()["error_code"]) == (404, "NOT_FOUND")
    r = _call(client, "post", "/api/tg/deck/101/act", json={"action": "fly"})
    assert (r.status_code, r.get_json()["error_code"]) == (400, "INVALID_ARGUMENT")
    r = _call(client, "post", "/api/tg/deck/101/act", json={"action": "cancelled"})
    assert (r.status_code, r.get_json()["error_code"]) == (409, "INVALID_TRANSITION")
    _call(client, "post", "/api/tg/deck/101/act", json={"action": "reject"})
    r = _call(client, "post", "/api/tg/deck/101/act", json={"action": "reject"})
    assert (r.status_code, r.get_json()["error_code"]) == (409, "INVALID_TRANSITION")


def test_undo_refusal_is_undo_not_last(client, monkeypatch):
    _call(client, "get", "/api/tg/deck")

    def refuse(*a, **kw):
        raise ValueError("not_last")
    monkeypatch.setattr(task_deck, "undo", refuse)
    r = _call(client, "post", "/api/tg/deck/101/undo")
    assert (r.status_code, r.get_json()["error_code"]) == (409, "UNDO_NOT_LAST")


def test_privacy_failure_is_503(client, monkeypatch):
    def broken(*a, **kw):
        raise PrivacyError("stop words unreadable")
    monkeypatch.setattr(task_deck, "build_deck", broken)
    r = _call(client, "get", "/api/tg/deck")
    assert (r.status_code, r.get_json()["error_code"]) == (503, "PRIVACY_CHECK_FAILED")


def test_seen_marks_once(client):
    _call(client, "get", "/api/tg/deck")
    r = _call(client, "post", "/api/tg/deck/101/seen")
    assert r.status_code == 200 and r.get_json() == {"success": True, "marked": True}
    assert _call(client, "post", "/api/tg/deck/101/seen").get_json()["marked"] is False


def test_more_needs_init_data_and_appends_after_a_decided_deck(client, db):
    with get_db_connection(db) as conn:
        for iid in range(110, 125):
            conn.execute("INSERT INTO action_items (id, transcription_id, task, status, "
                         "importance, for_whom, confidence) VALUES (?, 1, ?, 'proposed', 2, "
                         "'owner', 0.9)", (iid, f"Prepare the budget report {iid}"))
        conn.commit()
    assert _call(client, "post", "/api/tg/deck/more", init=False).status_code == 401
    deck = _call(client, "get", "/api/tg/deck").get_json()["deck"]
    assert deck["total"] == 10 and deck["more"] == 7
    pending = _call(client, "post", "/api/tg/deck/more").get_json()["deck"]
    assert pending["total"] == 10
    for c in deck["cards"]:
        r = _call(client, "post", f"/api/tg/deck/{c['item_id']}/act", json={"action": "skip"})
        assert r.status_code == 200
    assert r.get_json()["deck"]["more"] == 7
    r = _call(client, "post", "/api/tg/deck/more")
    assert r.status_code == 200, r.get_json()
    body = r.get_json()["deck"]
    assert body["total"] == 17 and body["position"] == 10 and body["more"] == 0


def test_more_privacy_failure_is_503(client, monkeypatch):
    def broken(*a, **kw):
        raise PrivacyError("stop words unreadable")
    monkeypatch.setattr(task_deck, "extend", broken)
    r = _call(client, "post", "/api/tg/deck/more")
    assert (r.status_code, r.get_json()["error_code"]) == (503, "PRIVACY_CHECK_FAILED")


# ------------------------------------------------------------------ page and headers

def test_page_has_no_data_and_strings_block(client):
    r = client.get("/tg/app")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "budget report" not in html
    assert 'src="https://telegram.org/js/telegram-web-app.js"' in html
    assert "miniapp.js" in html and "miniapp.css" in html
    for tag in re.findall(r"<script\b[^>]*>", html):
        assert "src=" in tag or 'type="application/json"' in tag, tag
    assert "style=" not in html
    strings = re.search(r'<script type="application/json" id="miniapp-strings">(.*?)</script>',
                        html, re.S)
    assert strings and json.loads(strings.group(1))


@pytest.fixture(scope="module")
def live_app():
    mod = sys.modules.get("whisper_app_module")
    if mod is None:
        sys.path.insert(0, str(ROOT))
        spec = importlib.util.spec_from_file_location("whisper_app_module_miniapp",
                                                      str(ROOT / "app.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["whisper_app_module_miniapp"] = mod
        spec.loader.exec_module(mod)
    return mod.app.test_client()


def test_page_only_headers(live_app):
    r = live_app.get("/tg/app")
    assert r.status_code == 200
    assert "X-Frame-Options" not in r.headers
    assert r.headers["Content-Security-Policy"] == PAGE_CSP
    assert r.headers["Cache-Control"] == "no-store"
    assert r.headers["Referrer-Policy"] == "same-origin"
    p = live_app.get("/tg/app/ping")
    assert p.status_code == 200 and p.get_json() == {"recall": "miniapp"}
    assert "X-Frame-Options" not in p.headers
    assert live_app.get("/").headers.get("X-Frame-Options") == "DENY"
    assert "telegram.org" not in live_app.get("/").headers.get("Content-Security-Policy", "")
    assert live_app.get("/api/health").headers.get("X-Frame-Options") == "DENY"


# ------------------------------------------------------------------ static files

def test_service_worker_bypasses_tg_and_bumps_version():
    sw = (ROOT / "static/sw.js").read_text(encoding="utf-8")
    assert "const VERSION = 'recall-v105';" in sw
    assert "url.pathname.startsWith('/tg/')" in sw
    assert sw.index("startsWith('/tg/')") < sw.index("networkFirstFallback(req, STATIC_CACHE, '/')")


def test_proposal_row_has_done_and_fits_three_buttons():
    """A proposal card offers Done beside Reject / Postpone, in a row tightened for 360 px phones."""
    js = (ROOT / "static/js/recall/miniapp.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/miniapp.css").read_text(encoding="utf-8")
    rule = re.search(r"\.ma-row-3 > \.ma-btn \{([^}]*)\}", css)
    assert rule, "no .ma-row-3 > .ma-btn rule"
    assert "white-space: normal" in rule.group(1) and "font-size: 15px" in rule.group(1)
    assert "'ma-row' + (card.kind === 'proposal' ? ' ma-row-3' : '')" in js
    assert "decide(card, 'done', 'right')" in js


def test_script_sends_init_data_and_holds_no_text():
    js = (ROOT / "static/js/recall/miniapp.js").read_text(encoding="utf-8")
    assert "X-Telegram-Init-Data" in js and "initData" in js
    assert not re.search("[А-Яа-яІіЇїЄєҐґ]", js)
    assert "window.Recall" not in js
    assert "'/api/tg/deck/more'" in js and "deck.more > 0" in js
    assert "t('summary.more', { n: deck.more })" in js


def test_catalog_has_uk_and_en_for_every_key():
    from app.core.i18n_catalog import miniapp as cat
    assert cat.MESSAGES
    for key, entry in cat.MESSAGES.items():
        assert key.startswith("miniapp.") and set(entry) == {"uk", "en"}, key
