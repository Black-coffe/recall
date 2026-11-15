"""Google OAuth for the installed-app flow: PKCE, keyring token store, bearer GET helpers
(google-workspace-connect-01).

The client id, client secret and every refresh token live in the OS keyring (service
``KEYRING_SERVICE``; usernames ``client_id``, ``client_secret`` and the normalised address).
Access tokens live in process memory only. None of them reaches the DB, .env, the settings
registry, a log line or an error text. Every HTTP call goes through the module attribute
``_urlopen(req, timeout=...)`` so tests patch one seam. Stdlib + keyring only; no flask/torch.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Iterator, Optional
from urllib.parse import urlencode

import keyring
import keyring.errors

logger = logging.getLogger(__name__)

KEYRING_SERVICE = "Recall Google"
SCOPES = (
    "openid",
    "email",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
)
# Google answers the short `email` scope with its long form in the token reply.
_SCOPE_ALIASES = {"https://www.googleapis.com/auth/userinfo.email": "email"}
REDIRECT_PATH = "/connect/google/callback"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
STATE_TTL_SEC = 600
_EXPIRY_MARGIN_SEC = 60
_RATE_REASONS = ("rateLimitExceeded", "userRateLimitExceeded")

_urlopen = urllib.request.urlopen

_lock = threading.Lock()
_pending: dict[str, tuple[str, float]] = {}      # state -> (verifier, expires_at monotonic)
_tokens: dict[str, tuple[str, float]] = {}       # address -> (access token, expires_at monotonic)
_secrets: set[str] = set()                       # every secret value seen, for scrub()

_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)


def scrub(text: str) -> str:
    """Replace every token, code and secret this process has handled with ``***``."""
    out = _BEARER_RE.sub(r"\1***", str(text))
    for s in sorted(_secrets, key=len, reverse=True):
        if s and s in out:
            out = out.replace(s, "***")
    return out


def _remember(*values: Optional[str]) -> None:
    for v in values:
        if v and len(v) >= 6:
            _secrets.add(v)


class GoogleError(Exception):
    """A Google failure with a stable ``code``; the text never carries a token or secret."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(scrub(f"{code}: {message}" if message else code))


def _norm(address: str) -> str:
    return (address or "").strip().lower()


def redirect_uri(port: int) -> str:
    return f"http://127.0.0.1:{int(port)}{REDIRECT_PATH}"


# ---------------------------------------------------------------- client

def save_client(client_id: str, client_secret: str) -> None:
    cid = (client_id or "").strip()
    secret = (client_secret or "").strip()
    if not cid.endswith(".apps.googleusercontent.com") or not secret:
        raise ValueError("INVALID_CLIENT")
    _remember(secret)
    keyring.set_password(KEYRING_SERVICE, "client_id", cid)
    keyring.set_password(KEYRING_SERVICE, "client_secret", secret)
    logger.info("Google OAuth client saved")


def has_client() -> bool:
    return bool(keyring.get_password(KEYRING_SERVICE, "client_id")
                and keyring.get_password(KEYRING_SERVICE, "client_secret"))


def clear_client() -> None:
    for name in ("client_id", "client_secret"):
        try:
            keyring.delete_password(KEYRING_SERVICE, name)
        except keyring.errors.PasswordDeleteError:
            logger.debug("no keyring entry %s to delete", name)


def _client() -> tuple[str, str]:
    cid = keyring.get_password(KEYRING_SERVICE, "client_id")
    secret = keyring.get_password(KEYRING_SERVICE, "client_secret")
    if not cid or not secret:
        raise GoogleError("GOOGLE_NOT_CONFIGURED", "no OAuth client stored")
    _remember(secret)
    return cid, secret


# ---------------------------------------------------------------- HTTP

def _request(req: urllib.request.Request, timeout: float,
             max_bytes: Optional[int] = None) -> tuple[int, bytes]:
    """(status, body) for any HTTP status; a network failure raises GOOGLE_API_FAILED."""
    try:
        resp = _urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as exc:
        resp = exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise GoogleError("GOOGLE_API_FAILED", f"network error {type(exc).__name__}") from None
    try:
        status = int(getattr(resp, "status", None) or getattr(resp, "code", 0) or 0)
        body = resp.read() if max_bytes is None else resp.read(max_bytes + 1)
    except OSError as exc:
        raise GoogleError("GOOGLE_API_FAILED", f"read error {type(exc).__name__}") from None
    finally:
        try:
            resp.close()
        except Exception:  # noqa: BLE001 - closing a finished response is best-effort
            logger.debug("google response close failed")
    return status, body or b""


def _json(body: bytes) -> dict:
    try:
        out = json.loads(body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return {}
    return out if isinstance(out, dict) else {}


def _post_form(url: str, fields: dict, timeout: float = 30) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=urlencode(fields).encode("ascii"), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    status, body = _request(req, timeout)
    return status, _json(body)


# ---------------------------------------------------------------- authorize

def begin_auth(port: int) -> dict:
    """The Google authorize URL (PKCE S256) and its one-use ``state``."""
    cid, _ = _client()
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()
                                         ).decode("ascii").rstrip("=")
    state = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _lock:
        for k in [k for k, (_, exp) in _pending.items() if exp <= now]:
            del _pending[k]
        _pending[state] = (verifier, now + STATE_TTL_SEC)
    params = {
        "client_id": cid,
        "redirect_uri": redirect_uri(port),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return {"url": f"{AUTH_URL}?{urlencode(params)}", "state": state}


def _id_token_email(id_token: str) -> str:
    """The ``email`` claim; the token came over TLS straight from Google, no signature check."""
    try:
        payload = id_token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
        return _norm(claims.get("email") or "")
    except (IndexError, ValueError, AttributeError, TypeError):
        return ""


def finish_auth(state: str, code: str, port: int) -> dict:
    """Exchange the code, store the refresh token; ``{address, scopes}``. Never returns a token."""
    now = time.monotonic()
    with _lock:
        entry = _pending.pop(state or "", None)
    if entry is None or entry[1] <= now:
        raise GoogleError("GOOGLE_AUTH_FAILED", "unknown or expired state")
    verifier = entry[0]
    _remember(code, verifier)
    cid, secret = _client()
    status, reply = _post_form(TOKEN_URL, {
        "code": code, "client_id": cid, "client_secret": secret,
        "redirect_uri": redirect_uri(port), "grant_type": "authorization_code",
        "code_verifier": verifier,
    })
    refresh = reply.get("refresh_token") or ""
    access = reply.get("access_token") or ""
    _remember(refresh, access, reply.get("id_token"))
    if not 200 <= status < 300:
        raise GoogleError("GOOGLE_AUTH_FAILED", f"token exchange HTTP {status}")
    granted = {_SCOPE_ALIASES.get(s, s) for s in str(reply.get("scope") or "").split()}
    missing = [s for s in SCOPES if s not in granted]
    if missing:
        raise GoogleError("GOOGLE_ACCESS_DENIED", f"scopes not granted: {' '.join(missing)}")
    address = _id_token_email(reply.get("id_token") or "")
    if not refresh or not address:
        raise GoogleError("GOOGLE_AUTH_FAILED", "token reply without refresh token or e-mail")
    keyring.set_password(KEYRING_SERVICE, address, refresh)
    if access:
        with _lock:
            _tokens[address] = (access, now + float(reply.get("expires_in") or 3600))
    logger.info("Google account authorised, %d scopes", len(granted))
    return {"address": address, "scopes": sorted(granted)}


# ---------------------------------------------------------------- tokens

def has_token(address: str) -> bool:
    return bool(keyring.get_password(KEYRING_SERVICE, _norm(address)))


def drop_token(address: str) -> bool:
    """Delete the refresh token and revoke it at Google best-effort; False when none was stored."""
    addr = _norm(address)
    with _lock:
        _tokens.pop(addr, None)
    token = keyring.get_password(KEYRING_SERVICE, addr)
    if not token:
        return False
    _remember(token)
    try:
        keyring.delete_password(KEYRING_SERVICE, addr)
    except keyring.errors.PasswordDeleteError:
        logger.debug("google token already gone from the keyring")
    try:
        _post_form(REVOKE_URL, {"token": token}, timeout=10)
    except GoogleError as exc:
        logger.debug("google token revoke failed: %s", exc.code)
    return True


def _forget_access(address: str) -> None:
    with _lock:
        _tokens.pop(_norm(address), None)


def access_token(address: str) -> str:
    """A valid access token, cached per process and refreshed on expiry."""
    addr = _norm(address)
    now = time.monotonic()
    with _lock:
        cached = _tokens.get(addr)
    if cached and cached[1] - _EXPIRY_MARGIN_SEC > now:
        return cached[0]
    cid, secret = _client()
    refresh = keyring.get_password(KEYRING_SERVICE, addr)
    if not refresh:
        raise GoogleError("GOOGLE_REAUTH_REQUIRED", "no refresh token stored")
    _remember(refresh)
    status, reply = _post_form(TOKEN_URL, {
        "client_id": cid, "client_secret": secret,
        "refresh_token": refresh, "grant_type": "refresh_token",
    })
    access = reply.get("access_token") or ""
    _remember(access)
    if not 200 <= status < 300 or not access:
        if reply.get("error") == "invalid_grant":
            raise GoogleError("GOOGLE_REAUTH_REQUIRED", "refresh token revoked or expired")
        if status >= 500:
            raise GoogleError("GOOGLE_API_FAILED", f"token refresh HTTP {status}")
        raise GoogleError("GOOGLE_AUTH_FAILED", f"token refresh HTTP {status}")
    with _lock:
        _tokens[addr] = (access, now + float(reply.get("expires_in") or 3600))
    return access


# ---------------------------------------------------------------- API helpers

def _with_params(url: str, params: Optional[dict]) -> str:
    if not params:
        return url
    return f"{url}{'&' if '?' in url else '?'}{urlencode(params, doseq=True)}"


def _api_get(address: str, url: str, params: Optional[dict], timeout: float,
             max_bytes: Optional[int]) -> bytes:
    full = _with_params(url, params)
    for attempt in (0, 1):
        token = access_token(address)
        req = urllib.request.Request(full, method="GET", headers={"Authorization": f"Bearer {token}"})
        status, body = _request(req, timeout, max_bytes)
        if status == 401 and attempt == 0:
            _forget_access(address)
            continue
        if 200 <= status < 300:
            if max_bytes is not None and len(body) > max_bytes:
                raise GoogleError("GOOGLE_API_FAILED", f"body exceeds {max_bytes} bytes")
            return body
        if status == 429 or (status == 403 and any(r in body.decode("utf-8", "replace")
                                                   for r in _RATE_REASONS)):
            raise GoogleError("GOOGLE_RATE_LIMITED", f"HTTP {status}")
        raise GoogleError("GOOGLE_API_FAILED", f"HTTP {status}")
    raise GoogleError("GOOGLE_API_FAILED", "HTTP 401")  # pragma: no cover - loop always returns


def api_json(address: str, url: str, *, params: Optional[dict] = None, timeout: float = 30) -> dict:
    """Bearer GET returning the JSON object; one 401 refreshes the token and retries once."""
    return _json(_api_get(address, url, params, timeout, None))


def api_bytes(address: str, url: str, *, params: Optional[dict] = None, max_bytes: int,
              timeout: float = 60) -> bytes:
    """Bearer GET returning the raw body; a body over ``max_bytes`` raises GOOGLE_API_FAILED."""
    return _api_get(address, url, params, timeout, max_bytes)


def paged(address: str, url: str, params: Optional[dict], key: str) -> Iterator[Any]:
    """Every item under ``key`` across pages, following ``nextPageToken``."""
    p = dict(params or {})
    while True:
        reply = api_json(address, url, params=p)
        yield from reply.get(key) or []
        token = reply.get("nextPageToken")
        if not token:
            return
        p["pageToken"] = token
