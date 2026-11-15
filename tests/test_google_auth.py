"""Google OAuth core: PKCE flow, keyring token store, bearer GET helpers (google-workspace-connect-01).

Every Google call is faked at `google_auth._urlopen`; the in-memory keyring from conftest applies.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import sqlite3
import urllib.error
from urllib.parse import parse_qs, urlparse

import keyring
import pytest

from app.db.migrations import init_database
from app.services import google_auth as ga
from app.services import mail_accounts as ma

CLIENT_ID = "1234-abc.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-client-secret-7781"
REFRESH = "1//refresh-token-distinct-5309"
ACCESS = "ya29.access-token-first-1188"
ACCESS2 = "ya29.access-token-second-2299"
ADDRESS = "someone@example.org"
PORT = 5050


def _id_token(email: str) -> str:
    def enc(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc({'email': email, 'email_verified': True})}.sig"


class _Resp:
    def __init__(self, status: int, body):
        self.status = status
        self._body = body if isinstance(body, bytes) else json.dumps(body).encode()

    def read(self, n: int = -1) -> bytes:
        return self._body if n is None or n < 0 else self._body[:n]

    def close(self) -> None:
        pass


class FakeGoogle:
    """Routes a request by URL to a queue of replies; records every request."""

    def __init__(self):
        self.requests: list = []
        self.replies: dict[str, list] = {}

    def add(self, url_prefix: str, status: int, body) -> None:
        self.replies.setdefault(url_prefix, []).append((status, body))

    def __call__(self, req, timeout=None):
        self.requests.append(req)
        for prefix, queue in self.replies.items():
            if req.full_url.startswith(prefix) and queue:
                status, body = queue.pop(0)
                if isinstance(body, Exception):
                    raise body
                return _Resp(status, body)
        raise AssertionError(f"unexpected request {req.full_url}")

    def bodies(self, url_prefix: str) -> list[dict]:
        out = []
        for r in self.requests:
            if r.full_url.startswith(url_prefix) and r.data:
                out.append({k: v[0] for k, v in parse_qs(r.data.decode()).items()})
        return out

    def gets(self, url_prefix: str) -> list:
        return [r for r in self.requests if r.full_url.startswith(url_prefix) and r.get_method() == "GET"]


def _token_reply(*, scope=None, refresh=REFRESH, access=ACCESS, email=ADDRESS, expires_in=3600) -> dict:
    body = {"access_token": access, "expires_in": expires_in, "token_type": "Bearer",
            "scope": scope if scope is not None else " ".join(ga.SCOPES),
            "id_token": _id_token(email)}
    if refresh:
        body["refresh_token"] = refresh
    return body


@pytest.fixture
def fake(monkeypatch):
    f = FakeGoogle()
    monkeypatch.setattr(ga, "_urlopen", f)
    monkeypatch.setattr(ga, "_pending", {})
    monkeypatch.setattr(ga, "_tokens", {})
    return f


@pytest.fixture
def client(fake):
    ga.save_client(CLIENT_ID, CLIENT_SECRET)
    return fake


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(ga.time, "monotonic", lambda: now[0])
    return now


def _connect(fake, **reply) -> dict:
    fake.add(ga.TOKEN_URL, 200, _token_reply(**reply))
    state = ga.begin_auth(PORT)["state"]
    return ga.finish_auth(state, "auth-code-4242", PORT)


def _walk(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _walk(v)
    elif isinstance(o, (list, tuple)):
        for v in o:
            yield from _walk(v)
    else:
        yield o


# ---------------------------------------------------------------- client and authorize URL

def test_redirect_uri_is_loopback_with_path():
    assert ga.redirect_uri(5050) == "http://127.0.0.1:5050/connect/google/callback"
    assert ga.REDIRECT_PATH == "/connect/google/callback"


def test_save_client_shape_and_keyring(fake):
    with pytest.raises(ValueError, match="INVALID_CLIENT"):
        ga.save_client("not-a-google-id", CLIENT_SECRET)
    with pytest.raises(ValueError, match="INVALID_CLIENT"):
        ga.save_client(CLIENT_ID, "  ")
    assert ga.has_client() is False
    ga.save_client(f"  {CLIENT_ID} ", CLIENT_SECRET)
    assert ga.has_client() is True
    assert keyring.get_password(ga.KEYRING_SERVICE, "client_id") == CLIENT_ID
    assert keyring.get_password(ga.KEYRING_SERVICE, "client_secret") == CLIENT_SECRET
    ga.clear_client()
    assert ga.has_client() is False
    ga.clear_client()  # idempotent


def test_begin_auth_builds_pkce_url(client):
    out = ga.begin_auth(PORT)
    url = urlparse(out["url"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == ga.AUTH_URL
    q = {k: v[0] for k, v in parse_qs(url.query).items()}
    assert q["client_id"] == CLIENT_ID
    assert q["redirect_uri"] == "http://127.0.0.1:5050/connect/google/callback"
    assert q["response_type"] == "code"
    assert set(q["scope"].split()) == set(ga.SCOPES) and len(ga.SCOPES) == 5
    assert q["access_type"] == "offline" and q["prompt"] == "consent"
    assert q["code_challenge_method"] == "S256"
    assert q["state"] == out["state"]
    assert CLIENT_SECRET not in out["url"]

    client.add(ga.TOKEN_URL, 200, _token_reply())
    ga.finish_auth(out["state"], "auth-code-4242", PORT)
    body = client.bodies(ga.TOKEN_URL)[0]
    verifier = body["code_verifier"]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    assert challenge == q["code_challenge"]
    assert body["grant_type"] == "authorization_code" and body["code"] == "auth-code-4242"
    assert body["redirect_uri"] == q["redirect_uri"]


def test_begin_auth_without_client(fake):
    with pytest.raises(ga.GoogleError) as e:
        ga.begin_auth(PORT)
    assert e.value.code == "GOOGLE_NOT_CONFIGURED"


# ---------------------------------------------------------------- finish_auth

def test_finish_auth_stores_refresh_token_under_address(client):
    out = _connect(client, email="Someone@Example.org")
    assert out["address"] == ADDRESS
    assert set(out["scopes"]) >= {"https://www.googleapis.com/auth/gmail.readonly",
                                  "https://www.googleapis.com/auth/calendar.readonly",
                                  "https://www.googleapis.com/auth/drive.readonly"}
    assert keyring.get_password(ga.KEYRING_SERVICE, ADDRESS) == REFRESH
    assert ga.has_token(ADDRESS) is True and ga.has_token("other@example.org") is False


def test_refresh_token_only_in_keyring(client, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    db = str(tmp_path / "t.db")
    init_database(db)
    out = _connect(client)
    acc = ma.add_google_account(db, out["address"])
    ma.upsert_folders(db, acc["id"], [{"folder": "INBOX", "display_name": "Inbox"}])
    lid = ma.list_labels(db, acc["id"])[0]["id"]
    ma.update_label(db, lid, enabled=True)
    ga.access_token(ADDRESS)
    places = {
        "db": "\n".join(sqlite3.connect(db).iterdump()),
        "log": caplog.text,
        "finish_auth": " ".join(map(str, _walk(out))),
        "add_google_account": " ".join(map(str, _walk(acc))),
        "list_accounts": " ".join(map(str, _walk(ma.list_accounts(db)))),
        "enabled_labels": " ".join(map(str, _walk(ma.enabled_labels(db)))),
        "status": " ".join(map(str, _walk(ma.status(db)))),
    }
    leaks = [name for name, text in places.items() if REFRESH in text or CLIENT_SECRET in text]
    assert not leaks, "refresh token found outside the keyring"
    assert keyring.get_password(ga.KEYRING_SERVICE, ADDRESS) == REFRESH


def test_finish_auth_refuses_missing_scope(client):
    scope = " ".join(s for s in ga.SCOPES if "drive" not in s)
    with pytest.raises(ga.GoogleError) as e:
        _connect(client, scope=scope)
    assert e.value.code == "GOOGLE_ACCESS_DENIED"
    assert ga.has_token(ADDRESS) is False


def test_finish_auth_accepts_userinfo_email_alias(client):
    scope = " ".join("https://www.googleapis.com/auth/userinfo.email" if s == "email" else s for s in ga.SCOPES)
    assert _connect(client, scope=scope)["address"] == ADDRESS


def test_finish_auth_refuses_unknown_reused_and_expired_state(client, clock):
    with pytest.raises(ga.GoogleError) as e:
        ga.finish_auth("no-such-state", "c", PORT)
    assert e.value.code == "GOOGLE_AUTH_FAILED"

    client.add(ga.TOKEN_URL, 200, _token_reply())
    state = ga.begin_auth(PORT)["state"]
    ga.finish_auth(state, "c", PORT)
    with pytest.raises(ga.GoogleError) as e:
        ga.finish_auth(state, "c", PORT)
    assert e.value.code == "GOOGLE_AUTH_FAILED"

    state = ga.begin_auth(PORT)["state"]
    clock[0] += 601
    with pytest.raises(ga.GoogleError) as e:
        ga.finish_auth(state, "c", PORT)
    assert e.value.code == "GOOGLE_AUTH_FAILED"
    assert len(client.bodies(ga.TOKEN_URL)) == 1


def test_finish_auth_without_refresh_token_fails(client):
    with pytest.raises(ga.GoogleError) as e:
        _connect(client, refresh=None)
    assert e.value.code == "GOOGLE_AUTH_FAILED"
    assert ga.has_token(ADDRESS) is False


# ---------------------------------------------------------------- access token and api helpers

def test_access_token_caches_and_refreshes_on_expiry(client, clock):
    keyring.set_password(ga.KEYRING_SERVICE, ADDRESS, REFRESH)
    client.add(ga.TOKEN_URL, 200, {"access_token": ACCESS, "expires_in": 3600})
    client.add(ga.TOKEN_URL, 200, {"access_token": ACCESS2, "expires_in": 3600})
    assert ga.access_token(ADDRESS) == ACCESS
    assert ga.access_token(ADDRESS) == ACCESS
    assert len(client.bodies(ga.TOKEN_URL)) == 1
    body = client.bodies(ga.TOKEN_URL)[0]
    assert body["grant_type"] == "refresh_token" and body["refresh_token"] == REFRESH
    clock[0] += 3600
    assert ga.access_token(ADDRESS) == ACCESS2
    assert len(client.bodies(ga.TOKEN_URL)) == 2


def test_api_json_refreshes_once_on_401(client):
    _connect(client)
    api = "https://gmail.googleapis.com/gmail/v1/users/me/labels"
    client.add(api, 401, {"error": {"code": 401}})
    client.add(ga.TOKEN_URL, 200, {"access_token": ACCESS2, "expires_in": 3600})
    client.add(api, 200, {"labels": [{"id": "INBOX"}]})
    assert ga.api_json(ADDRESS, api, params={"a": "1"}) == {"labels": [{"id": "INBOX"}]}
    gets = client.gets(api)
    assert [g.get_header("Authorization") for g in gets] == [f"Bearer {ACCESS}", f"Bearer {ACCESS2}"]
    assert gets[0].full_url == api + "?a=1"


def test_api_json_second_401_is_api_failed(client):
    _connect(client)
    api = "https://gmail.googleapis.com/gmail/v1/users/me/labels"
    client.add(api, 401, {})
    client.add(ga.TOKEN_URL, 200, {"access_token": ACCESS2, "expires_in": 3600})
    client.add(api, 401, {})
    with pytest.raises(ga.GoogleError) as e:
        ga.api_json(ADDRESS, api)
    assert e.value.code == "GOOGLE_API_FAILED" and "401" in str(e.value)


def test_invalid_grant_is_reauth_required(client):
    keyring.set_password(ga.KEYRING_SERVICE, ADDRESS, REFRESH)
    client.add(ga.TOKEN_URL, 400, {"error": "invalid_grant", "error_description": "Token has been expired"})
    with pytest.raises(ga.GoogleError) as e:
        ga.access_token(ADDRESS)
    assert e.value.code == "GOOGLE_REAUTH_REQUIRED"


def test_no_stored_token_is_reauth_required(client):
    with pytest.raises(ga.GoogleError) as e:
        ga.access_token(ADDRESS)
    assert e.value.code == "GOOGLE_REAUTH_REQUIRED"


def test_no_client_is_not_configured(fake):
    keyring.set_password(ga.KEYRING_SERVICE, ADDRESS, REFRESH)
    with pytest.raises(ga.GoogleError) as e:
        ga.access_token(ADDRESS)
    assert e.value.code == "GOOGLE_NOT_CONFIGURED"
    assert fake.requests == []


@pytest.mark.parametrize("status, body", [
    (429, {"error": {"code": 429}}),
    (403, {"error": {"code": 403, "errors": [{"reason": "rateLimitExceeded"}]}}),
    (403, {"error": {"code": 403, "errors": [{"reason": "userRateLimitExceeded"}]}}),
], ids=["429", "403-rate", "403-user-rate"])
def test_rate_limits(client, status, body):
    _connect(client)
    api = "https://www.googleapis.com/drive/v3/files"
    client.add(api, status, body)
    with pytest.raises(ga.GoogleError) as e:
        ga.api_json(ADDRESS, api)
    assert e.value.code == "GOOGLE_RATE_LIMITED"


def test_other_error_names_status_not_body(client):
    _connect(client)
    api = "https://www.googleapis.com/calendar/v3/calendars/primary/events"
    client.add(api, 403, {"error": {"message": f"echo {ACCESS} {CLIENT_SECRET} {REFRESH}"}})
    with pytest.raises(ga.GoogleError) as e:
        ga.api_json(ADDRESS, api)
    assert e.value.code == "GOOGLE_API_FAILED" and "403" in str(e.value)
    assert "echo" not in str(e.value)


def test_http_error_raised_by_urlopen_is_handled(client):
    _connect(client)
    api = "https://www.googleapis.com/drive/v3/files"
    client.add(api, 0, urllib.error.HTTPError(api, 500, "boom", {}, io.BytesIO(b"{}")))
    with pytest.raises(ga.GoogleError) as e:
        ga.api_json(ADDRESS, api)
    assert e.value.code == "GOOGLE_API_FAILED" and "500" in str(e.value)


def test_network_error_is_api_failed(client):
    _connect(client)
    api = "https://www.googleapis.com/drive/v3/files"
    client.add(api, 0, urllib.error.URLError("unreachable"))
    with pytest.raises(ga.GoogleError) as e:
        ga.api_json(ADDRESS, api)
    assert e.value.code == "GOOGLE_API_FAILED"


def test_error_text_never_carries_secrets(client):
    keyring.set_password(ga.KEYRING_SERVICE, ADDRESS, REFRESH)
    client.add(ga.TOKEN_URL, 401, {"error": "invalid_client",
                                   "error_description": f"{CLIENT_SECRET} {REFRESH}"})
    with pytest.raises(ga.GoogleError) as e:
        ga.access_token(ADDRESS)
    text = str(e.value) + repr(e.value)
    assert CLIENT_SECRET not in text and REFRESH not in text
    scrubbed = ga.scrub(f"Authorization: Bearer {ACCESS} secret={CLIENT_SECRET} rt={REFRESH}")
    assert ACCESS not in scrubbed and CLIENT_SECRET not in scrubbed and REFRESH not in scrubbed


def test_api_bytes_cap_and_paged(client):
    _connect(client)
    api = "https://www.googleapis.com/drive/v3/files/abc"
    client.add(api, 200, b"x" * 10)
    assert ga.api_bytes(ADDRESS, api, max_bytes=10) == b"x" * 10
    client.add(api, 200, b"x" * 11)
    with pytest.raises(ga.GoogleError) as e:
        ga.api_bytes(ADDRESS, api, max_bytes=10)
    assert e.value.code == "GOOGLE_API_FAILED"

    lst = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
    client.add(lst, 200, {"messages": [{"id": "1"}, {"id": "2"}], "nextPageToken": "p2"})
    client.add(lst, 200, {"messages": [{"id": "3"}]})
    ids = [m["id"] for m in ga.paged(ADDRESS, lst, {"q": "after:1"}, "messages")]
    assert ids == ["1", "2", "3"]
    urls = [g.full_url for g in client.gets(lst)]
    assert "pageToken" not in urls[0] and "pageToken=p2" in urls[1] and all("q=after%3A1" in u for u in urls)


def test_drop_token_removes_and_revokes(client):
    _connect(client)
    client.add(ga.REVOKE_URL, 200, {})
    assert ga.drop_token(ADDRESS) is True
    assert ga.has_token(ADDRESS) is False
    assert client.bodies(ga.REVOKE_URL) == [{"token": REFRESH}]
    assert ga.drop_token(ADDRESS) is False


def test_drop_token_survives_revoke_failure(client):
    _connect(client)
    client.add(ga.REVOKE_URL, 0, urllib.error.URLError("offline"))
    assert ga.drop_token(ADDRESS) is True
    assert ga.has_token(ADDRESS) is False
