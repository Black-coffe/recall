"""The daily task deck: one frozen list of at most ``DECK_SIZE`` cards per day.

Both Telegram surfaces (the Mini App and the chat fallback) read and decide from here.
The first call of a day selects overdue / stuck live tasks (at most ``LIVE_MAX``) and then
proposals in ``commitments.proposal_queue`` order, drops what the privacy layer hides and
stores the selection in ``task_deck``; every later call that day reads the stored rows.
Decisions go through ``commitments.apply_action`` / ``undo_action``; nothing here calls a
model: the source quote is found by token overlap on text.
"""
from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from typing import Optional

from app.db.connection import get_db_connection
from app.services import categories, commitments, pipes_privacy, privacy

logger = logging.getLogger(__name__)

DECK_SIZE = 10
LIVE_MAX = 5
KINDS = ("proposal", "overdue", "stuck")
POSTPONE_DAYS = (1, 7, 30)
_POSTPONES = tuple(f"postpone:{n}" for n in POSTPONE_DAYS)
ACTIONS = {
    # `done` on a proposal: the task was already done, so it closes without approve first.
    "proposal": ("approve", "reject", "done", *_POSTPONES, "skip"),
    "overdue": ("done", "cancelled", *_POSTPONES, "skip"),
    "stuck": ("done", "cancelled", *_POSTPONES, "skip"),
}
QUOTE_LINES = 3
QUOTE_CHARS = 200
_QUEUE_MAX = 10000


# ------------------------------------------------------------------ helpers

def _today(today: Optional[date]) -> date:
    return today or date.today()


def _line(text: str) -> str:
    text = " ".join((text or "").split())
    if len(text) > QUOTE_CHARS:
        text = text[:QUOTE_CHARS - 1].rstrip() + "…"
    return text


def _quote(info: Optional[dict], task: str) -> list[str]:
    """Up to ``QUOTE_LINES`` lines of the source around the task, raw (not masked)."""
    if not info:
        return []
    want = commitments._tokens(task)
    segments = []
    if info.get("segments"):
        try:
            segments = [s for s in json.loads(info["segments"]) if isinstance(s, dict)]
        except (ValueError, TypeError):
            logger.debug("task_deck: segments are not JSON, text fallback")
    if segments:
        best, best_score = -1, 0
        for i, s in enumerate(segments):
            score = len(want & commitments._tokens(s.get("text") or ""))
            if score > best_score:
                best, best_score = i, score
        if best < 0:
            return []
        idx = [best]
        if best + 1 < len(segments):
            idx.append(best + 1)
        elif best > 0:
            idx.insert(0, best - 1)
        return [l for l in (_line(segments[i].get("text") or "") for i in idx) if l]
    text = info.get("comment_body") or info.get("text") or ""
    lines = [l for l in (_line(x) for x in text.splitlines()) if l]
    if not lines:
        return []
    if info.get("source_type") != "telegram" and not info.get("comment_body") \
            and not (want & commitments._tokens(text)):
        return []
    return lines[:QUOTE_LINES]


def _source_info(conn, item_id: int) -> Optional[dict]:
    row = conn.execute(
        "SELECT t.segments, t.transcript_text AS text, t.source_type, cm.body AS comment_body "
        "FROM action_items ai LEFT JOIN transcriptions t ON t.id = ai.transcription_id "
        "LEFT JOIN comments cm ON cm.id = ai.comment_id WHERE ai.id = ?", (item_id,)).fetchone()
    return dict(row) if row else None


def preview(db_path: str, item_id: int) -> list[str]:
    """Up to 3 masked lines of the source around the task (call: the best-overlapping
    segment with a neighbour; chat: the message). No model, no embeddings."""
    with get_db_connection(db_path) as conn:
        task = conn.execute("SELECT task FROM action_items WHERE id = ?",
                            (item_id,)).fetchone()
        if task is None:
            return []
        info = _source_info(conn, item_id)
    return [pipes_privacy.mask(l) for l in _quote(info, task["task"])]


def _live_rows(conn, t: date) -> list[dict]:
    """Eligible live rows: overdue (nearest date first) then stuck (oldest decision first)."""
    where, params = commitments._commitments_filter(
        window="all", owner=None, category_id=None, status="open",
        include_dups=False, today=t)
    base = commitments._ITEM_SELECT.replace(
        "SELECT ", "SELECT ai.for_whom, ai.importance, ai.decided_at, ", 1)
    iso, cutoff = t.isoformat(), (t - timedelta(days=commitments.STUCK_DAYS)).isoformat()
    over = conn.execute(base + where + " AND ai.due_date < ? "
                        "ORDER BY ai.due_date, ai.id", (*params, iso)).fetchall()
    stuck = conn.execute(
        base + where + " AND (ai.due_date IS NULL OR ai.due_date >= ?) "
        "AND ai.decided_at IS NOT NULL AND substr(ai.decided_at,1,10) <= ? "
        "ORDER BY ai.decided_at, ai.id", (*params, iso, cutoff)).fetchall()
    out = []
    for kind, rows in (("overdue", over), ("stuck", stuck)):
        for r in rows:
            d = dict(r)
            d["kind"] = kind
            out.append(d)
    return out


def _visible(db_path: str, rows: list[dict]) -> tuple[list[dict], int]:
    kept, hidden = pipes_privacy.filter_data({"q": {"items": rows}}, db_path=db_path)
    return kept["q"]["items"], hidden


def _stored(conn, day: str) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM task_deck WHERE day = ? ORDER BY pos", (day,)).fetchall()]


# ------------------------------------------------------------------ build

def _pick(conn, live: list[dict], proposals: list[dict], exclude: frozenset,
          words: list[str]) -> tuple[list[tuple[int, str]], int]:
    """The batch rule over the whole queue -> ([(item_id, kind)], quote-hidden count).
    Every queued row is checked, so the hidden count does not depend on where the batch
    filled up, and ``len(chosen)`` is exactly what a press would add."""
    quote_hidden = 0
    seen: set[int] = set()

    def usable(row: dict) -> bool:
        nonlocal quote_hidden
        if row["id"] in exclude or row["id"] in seen:
            return False
        seen.add(row["id"])
        q = _quote(_source_info(conn, row["id"]), row["task"])
        if any(privacy.has_stop_word(l, words) for l in q):
            quote_hidden += 1
            return False
        return True

    chosen: list[tuple[int, str]] = []
    n_live = 0
    for row in live:
        if usable(row) and n_live < LIVE_MAX:
            chosen.append((row["id"], row["kind"]))
            n_live += 1
    fresh, back = [], []
    for row in proposals:
        if usable(row):
            (back if row.get("backlog") else fresh).append(row["id"])
    # Backlog proposals (tg-passes-pulse-1128 S4) take at most BACKLOG_SLOTS of a batch and
    # come after the fresh ones; with none, the fresh ones fill the batch.
    room = max(DECK_SIZE - len(chosen), 0)
    n_back = min(commitments.BACKLOG_SLOTS, len(back), room)
    n_fresh = min(len(fresh), room - n_back)
    chosen += [(i, "proposal") for i in fresh[:n_fresh] + back[:n_back]]
    return chosen, quote_hidden


def _select(db_path: str, t: date, exclude: frozenset = frozenset()
            ) -> list[tuple[int, str]]:
    """One batch. ``exclude`` holds the item ids already in today's deck, so a later batch
    never repeats a card of the day."""
    with get_db_connection(db_path) as conn:
        live, _ = _visible(db_path, _live_rows(conn, t))
        proposals, _ = _visible(db_path, commitments.proposal_queue(db_path, limit=_QUEUE_MAX))
        return _pick(conn, live, proposals, exclude, privacy.stop_words())[0]


def _freeze(db_path: str, day: str, chosen: list[tuple[int, str]]) -> None:
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM task_deck WHERE day = ? LIMIT 1", (day,)).fetchone():
                conn.rollback()
                return
            conn.executemany(
                "INSERT INTO task_deck (day, item_id, pos, kind) VALUES (?, ?, ?, ?)",
                [(day, iid, pos, kind) for pos, (iid, kind) in enumerate(chosen)])
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _item_rows(conn, ids: list[int]) -> dict[int, dict]:
    if not ids:
        return {}
    base = commitments._ITEM_SELECT.replace(
        "SELECT ", "SELECT ai.for_whom, ai.importance, ai.decided_at, ai.comment_id, "
                   "t.category_id AS cat_id, ", 1)
    rows = conn.execute(base + "WHERE ai.id IN (%s)" % ",".join("?" * len(ids)), ids)
    return {r["id"]: dict(r) for r in rows}


def _valid_pending(kind: str, status: str) -> bool:
    return status == "proposed" if kind == "proposal" else status == "open"


def _card(conn, srow: dict, item: dict, words: list[str]) -> dict:
    state = srow["state"]
    if state == "pending" and not _valid_pending(srow["kind"], item["status"]):
        state = "elsewhere"
    cat = None
    if item.get("cat_id") is not None:
        cat = {"id": item["cat_id"], "path": categories.node_path(conn, item["cat_id"])}
    mask = pipes_privacy.mask
    precision = item.get("due_precision")
    due = None
    if item.get("due_date") or item.get("due_raw"):
        due = {"date": item.get("due_date"), "precision": precision,
               "raw": mask(item["due_raw"]) if item.get("due_raw") else None}
    name = item.get("chat") if item.get("source_type") == "telegram" and item.get("chat") \
        else item.get("meeting")
    quote = [mask(l) for l in _quote(_source_info(conn, item["id"]), item["task"])]
    return {
        "item_id": srow["item_id"], "pos": srow["pos"], "kind": srow["kind"], "state": state,
        "decision": srow["decision"], "task": mask(item["task"]),
        "category": cat,
        "source": {"type": item.get("source_type"), "name": mask(name) if name else None,
                   "date": item.get("meeting_date")},
        "due": due, "preview": quote,
        "for_whom": item.get("for_whom"), "importance": item.get("importance"),
        "actions": list(ACTIONS[srow["kind"]]) if state == "pending" else [],
    }


def _summary(stored: list[dict]) -> dict:
    out = {k: 0 for k in ("approve", "reject", "postpone", "done", "cancelled", "skip")}
    for r in stored:
        d = (r["decision"] or "").split(":")[0]
        if r["state"] in ("decided", "skipped") and d in out:
            out[d] += 1
    return out


def _view(db_path: str, day: str) -> dict:
    t = date.fromisoformat(day)
    words = privacy.stop_words()
    with get_db_connection(db_path) as conn:
        stored = _stored(conn, day)
        items = _item_rows(conn, [r["item_id"] for r in stored])
        deck_ids = {r["item_id"] for r in stored}
        visible_stored, hidden = _visible(db_path, [items[i] for i in deck_ids if i in items])
        ok_ids = {it["id"] for it in visible_stored}
        cards, kept = [], []
        for r in stored:
            item = items.get(r["item_id"])
            if item is None or item["id"] not in ok_ids:
                continue
            card = _card(conn, r, item, words)
            if any(privacy.has_stop_word(x, words) for x in card["preview"]):
                hidden += 1
                continue
            cards.append(card)
            kept.append(r)
        eligible, hid2 = _visible(db_path, _live_rows(conn, t))
        props, hid3 = _visible(db_path, commitments.proposal_queue(db_path, limit=_QUEUE_MAX))
        nxt, quote_hidden = _pick(conn, eligible, props, frozenset(deck_ids), words)
    queued = len(({it["id"] for it in eligible} | {it["id"] for it in props}) - deck_ids)
    hidden += hid2 + hid3 + quote_hidden
    return {"day": day, "cards": cards, "position": _position(cards), "total": len(cards),
            "queued": queued, "more": len(nxt), "hidden": hidden,
            "summary": _summary(kept)}


def _position(cards: list[dict]) -> int:
    for i, c in enumerate(cards):
        if c["state"] == "pending":
            return i
    return len(cards)


def build_deck(db_path: str, *, today: Optional[date] = None) -> dict:
    """The deck of the day; the first call freezes it. ``PrivacyError`` propagates."""
    day = _today(today).isoformat()
    with get_db_connection(db_path) as conn:
        frozen = bool(_stored(conn, day))
    if not frozen:
        _freeze(db_path, day, _select(db_path, _today(today)))
    return _view(db_path, day)


def _append(db_path: str, day: str, chosen: list[tuple[int, str]], last_pos: int,
            open_ids: set[int]) -> None:
    """Insert a batch after ``last_pos``. Inside the lock: refused when another call already
    appended (the max ``pos`` moved) or a card of the day is pending again, so a double tap
    adds one batch."""
    if not chosen:
        return
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            top = conn.execute("SELECT MAX(pos) FROM task_deck WHERE day = ?",
                               (day,)).fetchone()[0]
            pending = conn.execute(
                "SELECT item_id FROM task_deck WHERE day = ? AND state = 'pending'",
                (day,)).fetchall()
            if top != last_pos or any(r["item_id"] in open_ids for r in pending):
                conn.rollback()
                return
            conn.executemany(
                "INSERT INTO task_deck (day, item_id, pos, kind) VALUES (?, ?, ?, ?)",
                [(day, iid, last_pos + 1 + n, kind) for n, (iid, kind) in enumerate(chosen)])
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def extend(db_path: str, *, today: Optional[date] = None) -> dict:
    """Append the next batch (morning rule, minus today's items) to today's deck. Appends
    nothing while a card of the day is pending; without a deck yet, freezes the morning one
    first. Returns the same view as ``build_deck``."""
    t = _today(today)
    day = t.isoformat()
    deck = build_deck(db_path, today=t)
    if any(c["state"] == "pending" for c in deck["cards"]) or not deck["more"]:
        return deck
    with get_db_connection(db_path) as conn:
        stored = _stored(conn, day)
    if not stored:
        return deck
    # Pending rows the view hides (decided elsewhere, now private) do not hold the deck.
    open_ids = {c["item_id"] for c in deck["cards"] if c["state"] != "elsewhere"}
    chosen = _select(db_path, t, frozenset(r["item_id"] for r in stored))
    _append(db_path, day, chosen, max(r["pos"] for r in stored), open_ids)
    return _view(db_path, day)


# ------------------------------------------------------------------ decisions

def _deck_state(deck: dict) -> dict:
    return {"position": deck["position"], "total": deck["total"],
            "queued": deck["queued"], "more": deck["more"], "summary": deck["summary"]}


def _result(db_path: str, day: str, item_id: int) -> dict:
    deck = _view(db_path, day)
    card = next((c for c in deck["cards"] if c["item_id"] == item_id), None)
    return {"card": card, "deck": _deck_state(deck)}


def _stored_row(db_path: str, day: str, item_id: int) -> tuple[dict, str]:
    with get_db_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM task_deck WHERE day = ? AND item_id = ?",
                           (day, item_id)).fetchone()
        if row is None:
            raise LookupError(f"item {item_id} is not in the deck of {day}")
        status = conn.execute("SELECT status FROM action_items WHERE id = ?",
                              (item_id,)).fetchone()
    return dict(row), (status["status"] if status else "")


def act(db_path: str, item_id: int, action: str, *, source: str, actor: Optional[str],
        today: Optional[date] = None) -> dict:
    t = _today(today)
    day = t.isoformat()
    row, status = _stored_row(db_path, day, item_id)
    if row["state"] != "pending" or not _valid_pending(row["kind"], status):
        raise ValueError(f"card {item_id} is not pending")
    if action not in ACTIONS[row["kind"]]:
        raise ValueError(f"action {action} is not allowed for {row['kind']}")
    events: list[int] = []
    if action == "skip":
        state = "skipped"
    else:
        state = "decided"
        steps = [action]
        if row["kind"] == "proposal" and action in _POSTPONES:
            steps = ["approve", action]
        for step in steps:
            try:
                res = commitments.apply_action(db_path, item_id, step, source=source,
                                               actor=actor, today=t)
            except Exception:
                if events:
                    commitments.undo_action(db_path, events[-1], source=source, actor=actor)
                raise
            events.append(res["event_id"])
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE task_deck SET state = ?, decision = ?, event_ids = ?, "
                     "decided_at = ? WHERE day = ? AND item_id = ?",
                     (state, action, json.dumps(events), commitments._now_iso(), day, item_id))
        conn.commit()
    return _result(db_path, day, item_id)


def _revert_older(conn, event_id: int, own: set[int], *, source: str,
                  actor: Optional[str]) -> None:
    """Revert an older event of the card after its newer ones were undone: the journal tail
    is then only this card's own events and undos, so ``undo_action``'s last-event rule
    cannot hold any more and the same restore is written here."""
    ev = conn.execute("SELECT * FROM action_item_events WHERE id = ?", (event_id,)).fetchone()
    row = commitments._item_state(conn, ev["item_id"])
    old = json.loads(ev["payload_json"]) if ev["payload_json"] else {}
    commitments._write_event(
        conn, row, source=source, actor=actor, action="undo", status=ev["old_status"],
        due_date=ev["old_due_date"], due_precision=ev["old_due_precision"], undo_of=event_id,
        sets={k: old[k] for k in ("task", "decided_at") if k in old})


def undo(db_path: str, item_id: int, *, source: str, actor: Optional[str],
         today: Optional[date] = None) -> dict:
    day = _today(today).isoformat()
    row, _status = _stored_row(db_path, day, item_id)
    if row["state"] == "skipped":
        new_state = "pending"
    elif row["state"] == "decided":
        new_state = "pending"
        ids = json.loads(row["event_ids"] or "[]")
        with get_db_connection(db_path) as conn:
            last = conn.execute("SELECT MAX(id) FROM action_item_events WHERE item_id = ?",
                                (item_id,)).fetchone()[0]
        if not ids or last != ids[-1]:
            raise ValueError("not_last")
        for n, eid in enumerate(reversed(ids)):
            if n == 0:
                try:
                    commitments.undo_action(db_path, eid, source=source, actor=actor,
                                            only_source=source)
                except (ValueError, PermissionError) as e:
                    raise ValueError("not_last") from e
            else:
                with get_db_connection(db_path) as conn:
                    _revert_older(conn, eid, set(ids), source=source, actor=actor)
    else:
        raise ValueError(f"card {item_id} has nothing to undo")
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE task_deck SET state = ?, decision = NULL, event_ids = NULL, "
                     "decided_at = NULL WHERE day = ? AND item_id = ?",
                     (new_state, day, item_id))
        conn.commit()
    return _result(db_path, day, item_id)


def mark_seen(db_path: str, item_id: int, *, source: str,
              today: Optional[date] = None) -> bool:
    """First time a card is on screen: ``seen_at`` once; a proposal starts its 3-day clock."""
    day = _today(today).isoformat()
    row, _status = _stored_row(db_path, day, item_id)
    if row["seen_at"]:
        return False
    with get_db_connection(db_path) as conn:
        cur = conn.execute("UPDATE task_deck SET seen_at = ? WHERE day = ? AND item_id = ? "
                           "AND seen_at IS NULL", (commitments._now_iso(), day, item_id))
        conn.commit()
        if cur.rowcount == 0:
            return False
    if row["kind"] == "proposal":
        commitments.mark_shown(db_path, [item_id], source=source)
    return True
