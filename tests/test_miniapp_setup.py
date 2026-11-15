"""Telegram cards onboarding (tg-task-miniapp-05): status, address save, bot link, chat discovery."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from flask import Flask

from app.blueprints.connect import connect_bp
from app.blueprints.settings_api import settings_bp
from app.core import auth
from app.core.i18n import tr
from app.services import connect_links as cl
from app.services import miniapp, miniapp_setup, tg_bot

UI = {auth.UI_TOKEN_HEADER: auth.ui_token()}
BASE = "http://127.0.0.1:5050"
TOKEN = "123456789:AAH-fake_token_for_tests_0123456789abc"
BAD_TOKEN = "987654321:AAH-rejected_token_for_tests_0123456789"
URL = "https://pc-home.tail1234.ts.net"
TS_JSON = json.dumps({"Self": {"DNSName": "pc-home.tail1234.ts.net."}})
T = "/api/settings/telegram-cards"


@pytest.fixture
def app(tmp_path):
    a = Flask(__name__, root_path=str(tmp_path),
              template_folder=str(Path(__file__).resolve().parent.parent / "templates"))
    a.register_blueprint(settings_bp)
    a.register_blueprint(connect_bp)
    a.config.update(TESTING=True, DATABASE=str(tmp_path / "x.db"))
    return a


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cl._links.clear()
    miniapp_setup._reset()
    for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_BOT_CHAT_ID", "RECALL_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("RECALL_UI_LANG", "en")
    monkeypatch.setenv("FLASK_PORT", "5055")
    monkeypatch.setattr(miniapp_setup, "_run_tailscale", lambda: TS_JSON)


def _probe(monkeypatch, ok=True):
    def opener(url, timeout):
        if not ok:
            raise OSError("down")
        return 200, b'{"recall": "miniapp"}'
    monkeypatch.setattr(miniapp, "_urllib_opener", opener)


def _bot(monkeypatch, chat=True):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    if chat:
        monkeypatch.setenv("TELEGRAM_BOT_CHAT_ID", "777")


def _env_text(tmp_path):
    p = tmp_path / ".env"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def test_status_clean_env(client):
    j = client.get(T).get_json()
    assert j["steps"][0] == {"id": "bot", "ok": False, "reason": "no_bot"}
    assert [s["ok"] for s in j["steps"]] == [False, False, False]
    assert j["tailscale"] == {"installed": True, "dns_name": "pc-home.tail1234.ts.net",
                              "suggested_url": URL}
    assert "5055" in j["serve_command"] and j["serve_command"].startswith("tailscale serve")
    assert j["restart_needed"] is False


def test_status_without_tailscale(client, monkeypatch):
    def gone():
        raise FileNotFoundError()
    monkeypatch.setattr(miniapp_setup, "_run_tailscale", gone)
    ts = client.get(T).get_json()["tailscale"]
    assert ts == {"installed": False, "dns_name": None, "suggested_url": None}


def test_status_all_ok(client, app, monkeypatch):
    _bot(monkeypatch)
    monkeypatch.setenv("RECALL_PUBLIC_URL", URL)
    _probe(monkeypatch)
    _runs(app, ("schedule", "ok"))
    j = client.get(T).get_json()
    assert [(s["id"], s["ok"]) for s in j["steps"]] == [("bot", True), ("address", True), ("check", True)]


@pytest.mark.parametrize("url", ["http://pc.ts.net", "https://localhost", "https://100.64.0.1", "", 5])
def test_public_url_refused(client, monkeypatch, tmp_path, url):
    _bot(monkeypatch)
    _probe(monkeypatch)
    r = client.post(T + "/public-url", json={"url": url}, headers=UI)
    assert r.status_code == 400 and r.get_json()["error_code"] == "INVALID_ARGUMENT"
    assert "RECALL_PUBLIC_URL" not in _env_text(tmp_path)


def test_public_url_unreachable_and_saved(client, monkeypatch, tmp_path):
    _bot(monkeypatch)
    _probe(monkeypatch, ok=False)
    r = client.post(T + "/public-url", json={"url": URL}, headers=UI)
    assert r.status_code == 400 and r.get_json()["reason"] == "unreachable"
    assert "RECALL_PUBLIC_URL" not in _env_text(tmp_path)
    _probe(monkeypatch)
    r = client.post(T + "/public-url", json={"url": URL + "/"}, headers=UI)
    assert r.status_code == 200
    assert URL in _env_text(tmp_path)


@pytest.mark.parametrize("path,body", [("/public-url", {"url": URL}), ("/bot-link", {}),
                                       ("/find-chat", {}), ("/chat", {"chat_id": "1"})])
def test_writes_are_ui_only(client, monkeypatch, tmp_path, path, body):
    _bot(monkeypatch, chat=False)
    r = client.post(T + path, json=body)
    assert r.status_code == 403 and r.get_json()["error_code"] == "USE_UI"
    assert _env_text(tmp_path) == ""


def _issue(client):
    r = client.post(T + "/bot-link", json={}, headers=UI)
    assert r.status_code == 200
    return r.get_json()["connect_url"].replace(BASE, "")


def _fake_api(monkeypatch, replies):
    def transport(url, data):
        for key, reply in replies.items():
            if key in url:
                return json.dumps(reply).encode()
        raise AssertionError(url)
    monkeypatch.setattr(tg_bot, "_urllib_transport", transport)


def test_bot_link_saves_valid_token(client, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    _fake_api(monkeypatch, {"getMe": {"ok": True, "result": {"username": "recall_bot"}}})
    path = _issue(client)
    r = client.post(path, data={"secret": TOKEN}, base_url=BASE)
    assert r.status_code == 200 and TOKEN not in r.get_data(as_text=True)
    assert TOKEN in _env_text(tmp_path)
    assert client.get(path, base_url=BASE).status_code == 410
    assert TOKEN not in caplog.text
    assert client.get(T).get_json()["restart_needed"] is True


def test_bot_link_rejected_token_counts(client, monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    _fake_api(monkeypatch, {"getMe": {"ok": False, "description": "Unauthorized"}})
    path = _issue(client)
    r = client.post(path, data={"secret": BAD_TOKEN}, base_url=BASE)
    assert r.status_code == 400 and BAD_TOKEN not in r.get_data(as_text=True)
    assert cl.peek("telegram_bot", path.rsplit("/", 1)[1])["failures"] == 1
    assert "TELEGRAM_BOT_TOKEN" not in _env_text(tmp_path)
    assert BAD_TOKEN not in caplog.text
    r = client.post(path, data={"secret": "not a token"}, base_url=BASE)
    assert r.status_code == 400
    assert "TELEGRAM_BOT_TOKEN" not in _env_text(tmp_path)


UPDATES = {"getUpdates": {"ok": True, "result": [
    {"message": {"text": "/start", "chat": {"id": 777, "type": "private", "first_name": "Andrii",
                                             "username": "andrii"}}},
    {"message": {"text": "/start", "chat": {"id": -100, "type": "group", "title": "Team"}}},
    {"message": {"text": "hello", "chat": {"id": 888, "type": "private", "first_name": "Other"}}},
]}}


def test_find_chat_and_save(client, monkeypatch, tmp_path):
    _bot(monkeypatch, chat=False)
    _fake_api(monkeypatch, UPDATES)
    r = client.post(T + "/find-chat", json={}, headers=UI)
    assert r.get_json()["candidates"] == [{"chat_id": "777", "name": "Andrii", "username": "andrii"}]
    r = client.post(T + "/chat", json={"chat_id": "888"}, headers=UI)
    assert r.status_code == 400 and "TELEGRAM_BOT_CHAT_ID" not in _env_text(tmp_path)
    r = client.post(T + "/chat", json={"chat_id": "777"}, headers=UI)
    assert r.status_code == 200 and "777" in _env_text(tmp_path)


def test_chat_without_find_is_refused(client, monkeypatch, tmp_path):
    _bot(monkeypatch, chat=False)
    r = client.post(T + "/chat", json={"chat_id": "777"}, headers=UI)
    assert r.status_code == 400 and "TELEGRAM_BOT_CHAT_ID" not in _env_text(tmp_path)


def test_both_refuse_while_chat_set(client, monkeypatch, tmp_path):
    _bot(monkeypatch)
    _fake_api(monkeypatch, UPDATES)  # would answer; the route must not ask
    r = client.post(T + "/find-chat", json={}, headers=UI)
    assert r.get_json()["already_configured"] is True and "candidates" not in r.get_json()
    r = client.post(T + "/chat", json={"chat_id": "777"}, headers=UI)
    assert r.get_json().get("already_configured") is True and _env_text(tmp_path) == ""


def test_strings_exist():
    keys = ["connect.warning.telegram_bot", "connect.title.telegram_bot",
            "settings.tgcards.err.url", "settings.tgcards.err.noBot", "settings.tgcards.err.chat",
            "settings.tgcards.err.telegram"]
    keys += [f"settings.tgcards.reason.{r}" for r in (
        "no_bot", "group_chat", "no_public_url", "not_https", "local_address", "unreachable")]
    for k in keys:
        for lang in ("uk", "en"):
            assert tr(k, lang) != k, k


def _runs(app, *rows):
    """``pipe_runs`` rows of the daily deck: (trigger, status) each."""
    import sqlite3
    conn = sqlite3.connect(app.config["DATABASE"])
    conn.execute("CREATE TABLE IF NOT EXISTS pipe_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "pipe TEXT NOT NULL, trigger TEXT NOT NULL, scheduled_for TEXT, "
                 "started_at TEXT NOT NULL, finished_at TEXT, status TEXT NOT NULL, "
                 "rendered_by TEXT, cost_usd REAL DEFAULT 0, error TEXT, chars INTEGER DEFAULT 0)")
    for trigger, status in rows:
        conn.execute("INSERT INTO pipe_runs (pipe, trigger, started_at, status) "
                     "VALUES ('task-proposals', ?, '2026-11-02 09:00:00', ?)", (trigger, status))
    conn.commit()
    conn.close()


def test_check_step_waits_for_a_delivered_deck(client, app, monkeypatch):
    _bot(monkeypatch)
    monkeypatch.setenv("RECALL_PUBLIC_URL", URL)
    _probe(monkeypatch)
    steps = client.get(T).get_json()["steps"]
    assert steps[:2] == [{"id": "bot", "ok": True, "reason": None},
                         {"id": "address", "ok": True, "reason": None}]
    assert steps[2] == {"id": "check", "ok": False, "reason": "no_test"}, \
        "step 3 green before a test deck was delivered"
    # A CLI print run, an empty (skipped) deck and a failure deliver nothing.
    _runs(app, ("manual", "ok"), ("mcp", "skipped"), ("schedule", "error"))
    steps = client.get(T).get_json()["steps"]
    assert steps[2] == {"id": "check", "ok": False, "reason": "no_test"}, \
        "step 3 green before a test deck was delivered"
    _runs(app, ("mcp", "ok"))
    steps = client.get(T).get_json()["steps"]
    assert [s["ok"] for s in steps] == [True, True, True]


def test_check_step_needs_the_address_too(client, app, monkeypatch):
    _bot(monkeypatch)
    _runs(app, ("mcp", "ok"))
    steps = client.get(T).get_json()["steps"]
    assert [s["ok"] for s in steps] == [True, False, False]
    assert steps[2]["reason"] is None
