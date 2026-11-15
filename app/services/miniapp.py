"""Telegram Mini App trust boundary: initData verification and the Mini App address self-check.

The phone reaches Recall over the tailnet and proves who it is with Telegram's signature:
``initData`` is HMAC-SHA-256 signed with a key derived from the bot token. Neither the
``initData`` value nor the token is ever logged or put into an error message.
"""
from __future__ import annotations

import hmac
import hashlib
import ipaddress
import json
import logging
import time
import urllib.request
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlsplit

from app.core import settings as _settings

logger = logging.getLogger(__name__)

INIT_DATA_MAX_AGE_S = 86400


class InitDataError(Exception):
    """``code`` is one of missing, malformed, bad_hash, expired, not_owner, not_configured."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def verify_init_data(init_data: str, *, bot_token: str, owner_id, now: Optional[float] = None,
                     max_age_s: int = INIT_DATA_MAX_AGE_S) -> dict:
    """Return the parsed ``user`` of a valid ``initData`` of the owner, else raise InitDataError."""
    owner = str(owner_id or "").strip()
    if not (bot_token or "").strip() or not owner:
        raise InitDataError("not_configured")
    if not init_data:
        raise InitDataError("missing")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        raise InitDataError("malformed") from None
    fields = dict(pairs)
    got_hash = fields.pop("hash", None)
    if not got_hash or "auth_date" not in fields or "user" not in fields:
        raise InitDataError("malformed")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()

    def _matches(data: dict) -> bool:
        dcs = "\n".join(f"{k}={data[k]}" for k in sorted(data))
        want = hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(want, got_hash.lower())

    ok = _matches(fields)
    if not ok and "signature" in fields:
        # Older clients / the other reading: the third-party signature is outside the string.
        ok = _matches({k: v for k, v in fields.items() if k != "signature"})
    if not ok:
        raise InitDataError("bad_hash")
    try:
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"])
        user_id = str(user["id"])
    except (ValueError, KeyError, TypeError):
        raise InitDataError("malformed") from None
    if (time.time() if now is None else now) - auth_date > max_age_s:
        raise InitDataError("expired")
    if user_id != owner:
        raise InitDataError("not_owner")
    return user


def verify_from_env(init_data: str) -> dict:
    """verify_init_data with the configured bot token and owner chat id."""
    return verify_init_data(init_data, bot_token=_settings.env("TELEGRAM_BOT_TOKEN").strip(),
                            owner_id=_settings.env("TELEGRAM_BOT_CHAT_ID").strip())


def miniapp_url(public_url: Optional[str] = None) -> Optional[str]:
    base = (_settings.env("RECALL_PUBLIC_URL") if public_url is None else public_url).strip().rstrip("/")
    return f"{base}/tg/app" if base else None


#: (url, timeout) -> (status, body). Replaced in tests.
Opener = Callable[[str, float], "tuple[int, bytes]"]


def _urllib_opener(url: str, timeout: float) -> "tuple[int, bytes]":
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 — https only, checked before
        return resp.status, resp.read(4096)


def _is_local_host(host: str) -> bool:
    host = host.strip("[]").lower()
    if not host or host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def check_address(*, public_url: Optional[str] = None, chat_id: Optional[str] = None,
                  bot_configured: Optional[bool] = None, probe: bool = True, timeout: float = 5,
                  opener: Optional[Opener] = None) -> dict:
    """Is the Mini App address usable? step 1 = bot, 2 = address, 3 = check."""
    if public_url is None:
        public_url = _settings.env("RECALL_PUBLIC_URL")
    if chat_id is None:
        chat_id = _settings.env("TELEGRAM_BOT_CHAT_ID")
    if bot_configured is None:
        from app.services import tg_bot
        bot_configured = tg_bot.is_configured()

    def fail(reason: str, step: int) -> dict:
        return {"ok": False, "url": None, "reason": reason, "step": step}

    if not bot_configured:
        return fail("no_bot", 1)
    if str(chat_id or "").strip().startswith("-"):
        return fail("group_chat", 1)
    base = (public_url or "").strip().rstrip("/")
    if not base:
        return fail("no_public_url", 2)
    parts = urlsplit(base)
    if parts.scheme != "https":
        return fail("not_https", 2)
    if _is_local_host(parts.hostname or ""):
        return fail("local_address", 2)
    url = f"{base}/tg/app"
    if probe:
        try:
            status, body = (opener or _urllib_opener)(f"{url}/ping", timeout)
            ok = status == 200 and json.loads(body.decode("utf-8")).get("recall") == "miniapp"
        except Exception as e:  # noqa: BLE001 — any probe failure means unreachable
            logger.debug("miniapp probe failed: %s", type(e).__name__)
            ok = False
        if not ok:
            return fail("unreachable", 3)
    return {"ok": True, "url": url, "reason": None, "step": None}
