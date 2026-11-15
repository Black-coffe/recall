"""Server side of the Telegram cards onboarding: Tailscale address, chat discovery, restart flag.

Recall only reads ``tailscale status --json``; it never runs ``serve``/``funnel``.
"""
from __future__ import annotations

import json
import logging
import subprocess
import threading
import time

from app.core import settings as _settings
from app.utils.proc import NO_WINDOW

logger = logging.getLogger(__name__)

CANDIDATES_TTL_S = 600

_lock = threading.Lock()
_candidates: dict = {"at": 0.0, "items": []}
_restart_needed = False


def _reset() -> None:
    global _restart_needed
    with _lock:
        _candidates.update(at=0.0, items=[])
        _restart_needed = False


def mark_restart_needed() -> None:
    global _restart_needed
    _restart_needed = True


def restart_needed() -> bool:
    return _restart_needed


def _run_tailscale() -> str:
    """stdout of ``tailscale status --json``; FileNotFoundError when the binary is absent."""
    proc = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                          timeout=5, creationflags=NO_WINDOW)
    return proc.stdout or ""


def tailscale_info() -> dict:
    out = {"installed": False, "dns_name": None, "suggested_url": None}
    try:
        raw = _run_tailscale()
    except OSError:
        return out
    except Exception as e:  # noqa: BLE001 - a hung client is reported as "installed, no name"
        logger.debug("tailscale status failed: %s", type(e).__name__)
        out["installed"] = True
        return out
    out["installed"] = True
    try:
        name = str(((json.loads(raw) or {}).get("Self") or {}).get("DNSName") or "").rstrip(".")
    except (ValueError, AttributeError):
        name = ""
    if name.lower().endswith(".ts.net"):
        out["dns_name"] = name
        out["suggested_url"] = f"https://{name}"
    return out


def serve_command() -> str:
    return f"tailscale serve --bg {_settings.env_int('FLASK_PORT')}"


def steps(check: dict, *, delivered: bool = False) -> list[dict]:
    """The three steps from a ``miniapp.check_address`` result. The address only saves after
    the same probe passes, so step 3 also needs a deck that reached Telegram (``delivered``);
    until then it is red with ``no_test`` and the screen offers the test send."""
    step = check.get("step")
    reason = check.get("reason")

    def one(sid: str, n: int) -> dict:
        ok = bool(check.get("ok")) or (step is not None and step > n)
        return {"id": sid, "ok": ok, "reason": reason if step == n else None}
    out = [one("bot", 1), one("address", 2), one("check", 3)]
    if out[2]["ok"] and not delivered:
        out[2] = {"id": "check", "ok": False, "reason": "no_test"}
    return out


def deck_delivered(db_path: str | None) -> bool:
    """A ``task-proposals`` run reached Telegram: status ``ok`` and not a CLI print run
    (``manual``). An empty deck is ``skipped`` and does not count."""
    if not db_path:
        return False
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        row = conn.execute("SELECT 1 FROM pipe_runs WHERE pipe = 'task-proposals' "
                           "AND status = 'ok' AND trigger != 'manual' LIMIT 1").fetchone()
        return row is not None
    except sqlite3.Error as e:  # no history table yet: nothing was delivered
        logger.debug("pipe_runs not readable: %s", type(e).__name__)
        return False
    finally:
        conn.close()


def status(db_path: str | None = None) -> dict:
    from app.services import miniapp
    return {"steps": steps(miniapp.check_address(), delivered=deck_delivered(db_path)),
            "tailscale": tailscale_info(), "serve_command": serve_command(),
            "restart_needed": _restart_needed}


def find_chat(*, transport=None) -> list[dict]:
    from app.services import tg_bot
    items = tg_bot.start_senders(transport=transport)
    with _lock:
        _candidates.update(at=time.time(), items=items)
    return items


def is_candidate(chat_id: str) -> bool:
    with _lock:
        if time.time() - _candidates["at"] > CANDIDATES_TTL_S:
            return False
        return any(c["chat_id"] == chat_id for c in _candidates["items"])


def forget_candidates() -> None:
    with _lock:
        _candidates.update(at=0.0, items=[])


def chat_id_set() -> bool:
    return bool(_settings.env("TELEGRAM_BOT_CHAT_ID").strip())


def bot_token_set() -> bool:
    return bool(_settings.env("TELEGRAM_BOT_TOKEN").strip())
