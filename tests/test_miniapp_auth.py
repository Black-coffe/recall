"""Mini App trust boundary: initData verification, the /api/tg/ gate branch, address self-check."""
import hashlib
import hmac
import json
import time
from urllib.parse import quote

import pytest
from flask import Flask, jsonify

from app.core import auth
from app.services import miniapp

TOKEN = "123456:TESTTOKEN"
OWNER = 4242
NOW = 1_800_000_000


def _build(token=TOKEN, user_id=OWNER, auth_date=NOW, drop=None, sig="in"):
    """sig: "in" = real Telegram form (signature inside the data-check-string), "out" = outside, None = absent."""
    fields = {"query_id": "AAA", "user": json.dumps({"id": user_id, "first_name": "O"}),
              "auth_date": str(auth_date)}
    for k in drop or ():
        fields.pop(k, None)
    if sig == "in":
        fields["signature"] = "zzz"
    dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
    if sig == "out":
        fields["signature"] = "zzz"
    return "&".join(f"{quote(k)}={quote(v)}" for k, v in reversed(list(fields.items())))


def _verify(s, **kw):
    kw.setdefault("bot_token", TOKEN)
    kw.setdefault("owner_id", str(OWNER))
    kw.setdefault("now", NOW + 10)
    return miniapp.verify_init_data(s, **kw)


def _code(s, **kw):
    with pytest.raises(miniapp.InitDataError) as e:
        _verify(s, **kw)
    return e.value.code


def test_verify_accepts_and_returns_user():
    assert _verify(_build())["id"] == OWNER
    assert _verify(_build(sig="out"))["id"] == OWNER
    assert _verify(_build(sig=None))["id"] == OWNER


def test_verify_rejections():
    good = _build()
    assert _code(good.replace("AAA", "AAB")) == "bad_hash"
    assert _code(_build(token="9:OTHER")) == "bad_hash"
    assert _code(_build(auth_date=NOW - 90000)) == "expired"
    assert _code(_build(user_id=7)) == "not_owner"
    assert _code(_build(drop=["user"])) == "malformed"
    assert _code(_build(drop=["auth_date"])) == "malformed"
    assert _code("a=b") == "malformed"
    assert _code(good, bot_token="") == "not_configured"
    assert _code(good, owner_id="") == "not_configured"


def _app():
    app = Flask(__name__)
    auth.register(app)

    @app.route("/api/tg/deck")
    def deck():
        return jsonify(ok=True)

    @app.route("/api/memory/action-items")
    def items():
        return jsonify(ok=True)

    @app.route("/api/classify")
    def classify():
        return jsonify(c=list(auth.classify_request()))
    return app


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("TELEGRAM_BOT_CHAT_ID", str(OWNER))
    monkeypatch.delenv("RECALL_API_KEY", raising=False)
    monkeypatch.setenv("RECALL_PROXY_ALLOWED_IPS", "100.64.0.7")


def _get(path, init=None):
    h = {"X-Forwarded-For": "198.51.100.9"}
    if init is not None:
        h["X-Telegram-Init-Data"] = init
    return _app().test_client().get(path, headers=h, environ_overrides={"REMOTE_ADDR": "127.0.0.1"})


def test_gate_valid_header_passes_on_tg_prefix(env, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW + 10)
    assert _get("/api/tg/deck", _build()).status_code == 200
    assert _get("/api/tg/deck").status_code == 401


def test_gate_tampered_header_401_code(env, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW + 10)
    r = _get("/api/tg/deck", _build().replace("AAA", "AAB"))
    assert r.status_code == 401
    assert r.get_json()["code"] == "TG_INIT_DATA_INVALID"


def test_gate_header_grants_nothing_elsewhere(env, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW + 10)
    assert _get("/api/memory/action-items", _build()).status_code == 401


def test_classify_telegram(env, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW + 10)
    app = Flask(__name__)
    with app.test_request_context("/api/tg/deck", headers={"X-Telegram-Init-Data": _build()}):
        assert auth.classify_request() == ("telegram", "init_data")
    with app.test_request_context("/api/memory/x", headers={"X-Telegram-Init-Data": _build()}):
        assert auth.classify_request() == ("unknown", None)


def _ok_opener(url, timeout):
    return 200, b'{"recall": "miniapp"}'


def _chk(**kw):
    kw.setdefault("bot_configured", True)
    kw.setdefault("chat_id", "4242")
    kw.setdefault("public_url", "https://pc.tail1234.ts.net")
    kw.setdefault("opener", _ok_opener)
    return miniapp.check_address(**kw)


def test_check_address_steps():
    assert _chk(bot_configured=False)["reason"] == "no_bot"
    r = _chk(chat_id="-100500")
    assert (r["reason"], r["step"]) == ("group_chat", 1)
    assert _chk(public_url="")["reason"] == "no_public_url"
    assert _chk(public_url="http://pc.ts.net")["reason"] == "not_https"
    for u in ("https://localhost", "https://127.0.0.1", "https://[::1]",
              "https://foo.localhost", "https://100.64.0.7"):
        r = _chk(public_url=u)
        assert (r["reason"], r["step"]) == ("local_address", 2), u
    ok = _chk()
    assert ok["ok"] and ok["url"] == "https://pc.tail1234.ts.net/tg/app"


def test_check_address_probe():
    def boom(url, timeout):
        raise TimeoutError
    assert _chk(opener=boom)["reason"] == "unreachable"
    assert _chk(opener=lambda u, t: (500, b"{}"))["reason"] == "unreachable"
    assert _chk(opener=lambda u, t: (200, b'{"x": 1}'))["reason"] == "unreachable"
    r = _chk(opener=boom, probe=False)
    assert r["ok"] and r["step"] is None


def test_miniapp_url(monkeypatch):
    assert miniapp.miniapp_url("https://a.b/") == "https://a.b/tg/app"
    monkeypatch.setenv("RECALL_PUBLIC_URL", "")
    monkeypatch.setenv("RECALL_API_URL", "http://127.0.0.1:5050")
    assert miniapp.miniapp_url() is None
