"""T1.2 (REMEDIATION_PLAN Wave 1): authentication gate on all /api/*.

Problem: 0 identity checks on ~90 endpoints (recording/deletion/export/
expensive Claude calls). Only /api/telegram/ingest was protected by a secret so far
(shared-secret, telegram_common.py) and MCP --transport http (RECALL_MCP_KEY).
Combined with a network bind (Wave 0: default 127.0.0.1, but the opt-in
RECALL_BIND_ALL exists) — an attack vector for password-less LAN access.

Decision: ONE centralized `before_request` gate (not a decorator on every
endpoint — there are ~90, easy to forget a new one). The key pattern is copied from the existing
Telegram shared-secret (telegram_common.control_token) — we do not pull in
flask-login/JWT for a single-user application.

Decision logic (in order of checking):
  1. OPTIONS (CORS preflight) and paths outside the allowlist are exempt — always crossed.
  2. RECALL_LOCAL_TRUSTED (default "1"/on) AND a request from localhost
     (request.remote_addr ∈ {127.0.0.1, ::1}) → let through WITHOUT a key.
     This preserves the current UX: the app works on its own machine without a password.
  3. Otherwise a valid key is needed: RECALL_API_KEY must be set in env,
     and the client must send the same key in the X-Recall-Api-Key header
     (or Authorization: Bearer <key>). The comparison is constant-time
     (hmac.compare_digest), so the comparison time does not leak.
  4. If RECALL_API_KEY is NOT set and access does not fall under local-trusted
     (not localhost, or RECALL_LOCAL_TRUSTED=0) → fail-closed: 401 for
     ANY key / its absence. Without a configured key, external
     access is denied by default.

Allowlist (no auth, the gate is not applied at all):
  - everything that does NOT start with /api/  (SPA shell '/', /<path:_path>, /static/*,
    /favicon.ico, /sw.js — they are not /api/* anyway, so the rule "gate only on
    /api/*" covers them automatically)
  - /api/health (the health check stays open for monitoring)
  - OPTIONS requests (CORS preflight, otherwise we break CORS from app.py ~231)

Proxied access (K5-04, owner 15.10.2026: "After Tailscale access is turned on, the vps-prod
server will be able to open all of Recall without a password until you yourself close its access."):
`tailscale serve` delivers a tailnet request as 127.0.0.1, so local-trusted would let in the WHOLE
tailnet. A localhost request carrying X-Forwarded-For or Tailscale-User-Login is proxied:
local-trusted does not apply to it, we let in only IPs from RECALL_PROXY_ALLOWED_IPS (the first address of
X-Forwarded-For; serve overwrites it, the client cannot forge it) or a valid key. Devices are
told apart by IP, not by Tailscale-User-Login: it is the same for all untagged nodes of the owner.

NOT gated here: /api/telegram/ingest has its OWN shared-secret mechanism
(X-Telegram-Token, telegram_common.control_token) — this gate is added
ON TOP of it, and does not replace it. In the default mode (RECALL_LOCAL_TRUSTED=1)
listener::ingest() comes from localhost → local-trusted lets it through, behaviour does not
change. If the operator turns off RECALL_LOCAL_TRUSTED (RECALL_LOCAL_TRUSTED=0)
WITHOUT updating telegram_listener.py so that it also sends X-Recall-Api-Key —
ingest will start getting 401 from THIS gate (telegram_listener.py is deliberately
outside the scope of this task — not touched). Documented as a known adjacent
problem in the T1.2 report, not fixed here.
"""
from __future__ import annotations

import hmac
import logging
import os
import secrets
from urllib.parse import urlsplit

from flask import Flask, jsonify, request

from app.core import settings

logger = logging.getLogger(__name__)

# Header modelled on telegram_common.CONTROL_TOKEN_HEADER ("X-Telegram-Token").
API_KEY_HEADER = "X-Recall-Api-Key"

_LOCALHOST_ADDRS = {"127.0.0.1", "::1"}

# /api/* paths that stay open without a key (the health check for
# monitoring — must not require authorization, otherwise external
# health checks/uptime monitors would also need authorizing). /api/ready
# (config-registry-profiles S3, does not exist yet at the time of S2) — the same class:
# no auth, like /api/health.
_EXEMPT_API_PATHS = {"/api/health", "/api/ready"}


def _local_trusted_enabled() -> bool:
    """RECALL_LOCAL_TRUSTED; the profile-dependent default lives in the registry
    (`app/core/settings.py::Setting.default_headless`, config-registry-fix-01):
    desktop — "1" (as it was, the app works on its own machine without a password);
    headless — "0" (fail-closed — headless typically listens wider than one machine,
    localhost is no longer assumed to be trusted). An explicit value of the environment
    variable always takes priority over the profile default (settings.env)."""
    return settings.env_bool("RECALL_LOCAL_TRUSTED")


def _configured_api_key() -> str | None:
    val = os.environ.get("RECALL_API_KEY", "").strip()
    return val or None


def _is_localhost(remote_addr: str | None) -> bool:
    return (remote_addr or "") in _LOCALHOST_ADDRS


_PROXY_HEADERS = ("X-Forwarded-For", "Tailscale-User-Login", "Forwarded", "X-Real-IP")

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]"}

UI_TOKEN_HEADER = "X-Recall-UI"

# Telegram Mini App: under this prefix, a verified initData header proves the owner (and only there).
INIT_DATA_HEADER = "X-Telegram-Init-Data"
MINIAPP_API_PREFIX = "/api/tg/"

# Per-boot token the shell hands to the SPA. It identifies "the UI of this boot", not a user;
# nothing enforces it yet (spec 3). Regenerated on every process start.
_UI_TOKEN = secrets.token_urlsafe(32)


def ui_token() -> str:
    return _UI_TOKEN


def _init_data_state() -> bool | None:
    """None — no initData header on a /api/tg/ request; True/False — it verifies or not.
    The value and the token are never logged, only the error code."""
    if not request.path.startswith(MINIAPP_API_PREFIX):
        return None
    presented = request.headers.get(INIT_DATA_HEADER)
    if not presented:
        return None
    from app.services import miniapp
    try:
        miniapp.verify_from_env(presented)
        return True
    except miniapp.InitDataError as e:
        logger.warning("Auth gate: initData rejected (%s)", e.code)
        return False


def classify_request() -> tuple[str, str | None]:
    """("ui", "ui_token") for the exact per-boot token; anything else (X-Recall-Actor included)
    is ("unknown", None). The actor header is never trusted."""
    if _init_data_state() is True:
        return ("telegram", "init_data")
    presented = request.headers.get(UI_TOKEN_HEADER) or ""
    if presented and hmac.compare_digest(presented, _UI_TOKEN):
        return ("ui", "ui_token")
    return ("unknown", None)


def host_name(host: str) -> str:
    host = (host or "").strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def host_ok() -> bool:
    return host_name(request.host or "") in _LOOPBACK_HOSTS


def is_direct_loopback() -> bool:
    """Loopback peer with no proxy header: a browser or tool on this very machine."""
    return _is_localhost(request.remote_addr) and _proxied_client() is None


def origin_ok() -> bool:
    """Origin of a state-changing request: absent (MCP, listener, curl), same-origin, or an
    opaque `null` that Fetch Metadata vouches for."""
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    if origin == "null":
        return request.headers.get("Sec-Fetch-Site") in ("same-origin", "none")
    return urlsplit(origin).netloc.lower() == (request.host or "").lower()


def _proxied_client() -> str | None:
    """None — the request is direct; otherwise the client IP behind a proxy ("" — the proxy did not name an IP)."""
    if not any(request.headers.get(h) for h in _PROXY_HEADERS):
        return None
    xff = (request.headers.get("X-Forwarded-For") or "").strip()
    # serve does Header.Set — exactly one address. A chain means another proxy or
    # a substituted value: the IP is unknown, from here on only the key.
    return "" if "," in xff else xff


def _proxy_allowed_ips() -> set[str]:
    raw = settings.env("RECALL_PROXY_ALLOWED_IPS") or ""
    return {ip.strip() for ip in raw.replace(";", ",").split(",") if ip.strip()}


def _extract_presented_key() -> str | None:
    """X-Recall-Api-Key takes priority; Authorization: Bearer <key> — a convenient fallback
    (e.g. for clients that already have the standard Bearer plumbing)."""
    header_key = request.headers.get(API_KEY_HEADER)
    if header_key:
        return header_key.strip()
    auth_header = request.headers.get("Authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[len("bearer "):].strip()
    return None


def _is_exempt(path: str, method: str) -> bool:
    if method == "OPTIONS":
        return True
    if not path.startswith("/api/"):
        # SPA shell ('/', deep-links), /static/*, /favicon.ico, /sw.js — all
        # of this is outside /api/* and was meant to stay accessible without a key.
        return True
    if path in _EXEMPT_API_PATHS:
        return True
    return False


def is_local_trusted() -> bool:
    """No-key trust: a direct loopback request with a loopback Host, or a proxied one from an
    allowed IP. A foreign Host on a direct request (DNS rebinding) earns no trust."""
    if not (_local_trusted_enabled() and _is_localhost(request.remote_addr)):
        return False
    client = _proxied_client()
    if client is None:
        return host_ok()
    return bool(client) and client in _proxy_allowed_ips()


def _is_authorized() -> bool:
    if is_local_trusted():
        return True

    configured = _configured_api_key()
    if not configured:
        # Fail-closed: without a configured key, external (non-local-trusted)
        # access is denied by default.
        return False

    presented = _extract_presented_key()
    if not presented:
        return False
    return hmac.compare_digest(presented, configured)


def register(app: Flask) -> None:
    """Registers the single before_request gate for the whole application."""

    if settings.profile() == "headless" and not _configured_api_key():
        logger.warning(
            "Auth gate: profile=headless without RECALL_API_KEY — non-localhost "
            "access will be rejected (fail-closed) until a key is set or "
            "RECALL_LOCAL_TRUSTED=1 is explicitly enabled."
        )

    @app.before_request
    def _recall_auth_gate():  # noqa: ANN202 — Flask hook, no return annotation
        if _is_exempt(request.path, request.method):
            return None
        if request.method != "GET" and is_direct_loopback() and not origin_ok():
            logger.warning("Auth gate: 403 foreign Origin %s %s", request.method, request.path)
            return jsonify({"success": False, "error": "origin rejected", "code": "ORIGIN_REJECTED"}), 403
        init_ok = _init_data_state()
        if init_ok is True:
            return None
        if init_ok is False:
            return jsonify({"success": False, "error": "unauthorized", "code": "TG_INIT_DATA_INVALID"}), 401
        if _is_authorized():
            return None
        logger.warning(
            "Auth gate: 401 %s %s (remote=%s)",
            request.method, request.path, request.remote_addr,
        )
        return jsonify({"success": False, "error": "unauthorized"}), 401
