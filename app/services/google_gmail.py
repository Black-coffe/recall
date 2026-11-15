"""Gmail over the REST API for a google mail account (google-workspace-connect-03).

Labels, message ids by date and raw RFC 822 bytes; ``mail_sync`` hands the bytes to the
same ``_store_email`` chain the IMAP path uses. Every call goes through ``google_auth``'s
helpers, looked up at call time so tests patch one seam. Stdlib + ``google_auth`` only.
"""
from __future__ import annotations

import base64
from typing import Iterator, Optional
from urllib.parse import quote

from app.services import google_auth

API = "https://gmail.googleapis.com/gmail/v1/users/me"

_SYSTEM_IDS = {"SPAM", "TRASH", "DRAFT", "CHAT", "UNREAD", "STARRED", "IMPORTANT"}


def _is_system(label_id: str) -> bool:
    return label_id in _SYSTEM_IDS or label_id.startswith("CATEGORY_")


def list_labels(address: str) -> list[dict]:
    """Every label in the ``upsert_folders`` shape: ``{folder: <label id>, display_name, system}``."""
    reply = google_auth.api_json(address, f"{API}/labels")
    out = []
    for lb in reply.get("labels") or []:
        lid = str(lb.get("id") or "")
        if not lid:
            continue
        out.append({"folder": lid, "display_name": str(lb.get("name") or lid), "system": _is_system(lid)})
    return out


def list_message_ids(address: str, label_id: str, *, after_epoch: int,
                     before_epoch: Optional[int] = None) -> Iterator[str]:
    """Ids of the label's messages with ``after_epoch <= internalDate < before_epoch`` (seconds)."""
    q = f"after:{int(after_epoch)}"
    if before_epoch is not None:
        q += f" before:{int(before_epoch)}"
    params = {"labelIds": label_id, "q": q, "maxResults": 500}
    for m in google_auth.paged(address, f"{API}/messages", params, "messages"):
        mid = (m or {}).get("id")
        if mid:
            yield str(mid)


def fetch_raw(address: str, message_id: str) -> tuple[bytes, int]:
    """``messages.get format=raw``: the RFC 822 bytes and ``internalDate`` in ms."""
    reply = google_auth.api_json(address, f"{API}/messages/{quote(message_id, safe='')}",
                                 params={"format": "raw"})
    raw = reply.get("raw")
    try:
        data = base64.urlsafe_b64decode(str(raw) + "=" * (-len(str(raw)) % 4)) if raw else b""
        internal = int(reply.get("internalDate"))
    except (ValueError, TypeError):
        raise google_auth.GoogleError("GOOGLE_API_FAILED", "malformed message reply") from None
    if not data:
        raise google_auth.GoogleError("GOOGLE_API_FAILED", "message reply without raw body")
    return data, internal
