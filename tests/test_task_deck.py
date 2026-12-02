"""tg-task-miniapp-01: the daily frozen task deck (selection, privacy, cards, act, undo, seen)."""
from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta

import pytest

from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import categories as cats
from app.services import commitments, task_deck
from app.services.pipes_privacy import PrivacyError

TODAY = date(2026, 11, 2)
SEGMENTS = [
    {"start": 0, "text": "Opening remarks about the weather"},
    {"start": 5, "text": "We must prepare the budget report for the board"},
    {"start": 9, "text": "Then somebody closes the call"},
]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "Closed test")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    (tmp_path / "private.txt").write_text("secretword\n", encoding="utf-8")


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "d.db")
    init_database(path)
    with get_db_connection(path) as conn:
        private = cats.create_category(conn, "Closed test")["id"]
        work = cats.create_category(conn, "Work test")["id"]
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id, "
                     "segments, meeting_date) VALUES (1, 'recording', 'Weekly call', ?, ?, "
                     "'2026-10-20')", (work, json.dumps(SEGMENTS)))
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id, "
                     "transcript_text) VALUES (2, 'recording', 'Private call', ?, 'x')",
                     (private,))
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id, "
                     "transcript_text, tg_chat_title, meeting_date) VALUES (3, 'telegram', "
                     "'msg', ?, 'Please send the invoice today', 'Team chat', '2026-10-25')",
                     (work,))
        conn.commit()
    return path


def _add(db, iid, task, *, tid=1, status="proposed", due=None, due_raw=None, decided=None,
         importance=2):
    with get_db_connection(db) as conn:
        conn.execute(
            "INSERT INTO action_items (id, transcription_id, task, status, due_date, due, "
            "due_precision, importance, for_whom, confidence, decided_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (iid, tid, task, status, due, due_raw, "day" if due else None, importance,
             "owner", 0.9, decided))
        conn.commit()


def _seed(db, overdue=4, stuck=3, proposals=12):
    for i in range(overdue):
        _add(db, 11 + i, f"Overdue job {i}", status="open", due=f"2026-10-{1 + i:02d}")
    for i in range(stuck):
        _add(db, 21 + i, f"Stuck job {i}", status="open", decided=f"2026-10-0{1 + i}T10:00:00")
    for i in range(proposals):
        _add(db, 100 + i, f"Proposal {i}", due=f"2026-11-{10 + i:02d}" if i < 6 else None)


def _ids(deck):
    return [c["item_id"] for c in deck["cards"]]


def _events(db, item_id):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT action, source FROM action_item_events WHERE item_id = ? "
                            "ORDER BY id", (item_id,)).fetchall()


def _row(db, iid):
    with get_db_connection(db) as conn:
        return dict(conn.execute("SELECT * FROM action_items WHERE id = ?", (iid,)).fetchone())


def test_deck_picks_five_live_then_proposals_and_freezes(db):
    _seed(db)
    deck = task_deck.build_deck(db, today=TODAY)
    queue = [r["id"] for r in commitments.proposal_queue(db, limit=100)]
    assert _ids(deck) == [11, 12, 13, 14, 21] + queue[:5]
    assert [c["kind"] for c in deck["cards"]] == ["overdue"] * 4 + ["stuck"] + ["proposal"] * 5
    assert deck["total"] == 10 and deck["position"] == 0
    _add(db, 500, "Late proposal", due="2026-11-03")
    again = task_deck.build_deck(db, today=TODAY)
    assert [(c["item_id"], c["pos"]) for c in again["cards"]] == [
        (c["item_id"], c["pos"]) for c in deck["cards"]]
    nxt = task_deck.build_deck(db, today=TODAY + timedelta(days=1))
    assert nxt["day"] == "2026-11-03" and 500 in _ids(nxt)


def test_two_live_rows_leave_eight_for_proposals(db):
    _seed(db, overdue=2, stuck=0)
    deck = task_deck.build_deck(db, today=TODAY)
    assert [c["kind"] for c in deck["cards"]] == ["overdue"] * 2 + ["proposal"] * 8


def test_privacy_hides_and_counts_and_queued_matches_sql(db):
    _seed(db, overdue=0, stuck=0, proposals=12)
    _add(db, 1, "Private direction job", tid=2, due="2026-10-01")
    _add(db, 2, "Talk about secretword with lawyer", due="2026-10-01")
    with get_db_connection(db) as conn:
        conn.execute("UPDATE transcriptions SET segments = ? WHERE id = 1", (json.dumps(
            [{"start": 0, "text": "Quote with secretword about Proposal 0"}]),))
        conn.commit()
    deck = task_deck.build_deck(db, today=TODAY)
    assert 1 not in _ids(deck) and 2 not in _ids(deck)
    assert deck["hidden"] >= 2
    with get_db_connection(db) as conn:
        total = conn.execute("SELECT COUNT(*) FROM action_items WHERE status = 'proposed' "
                             "AND id NOT IN (1, 2)").fetchone()[0]
    assert deck["queued"] == total - deck["total"] or deck["queued"] == total - len(
        [i for i in _ids(deck)])


def test_unreadable_stop_words_propagate(db, tmp_path, monkeypatch):
    _seed(db, 0, 0, 3)
    bad = tmp_path / "dir"
    bad.mkdir()
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(bad))
    with pytest.raises(PrivacyError):
        task_deck.build_deck(db, today=TODAY)


def test_card_fields(db):
    _add(db, 5, "Prepare the budget report", status="open", due="2026-10-10",
         due_raw="next Friday")
    _add(db, 6, "Send the invoice", tid=3, status="open", due="2026-10-11")
    _add(db, 7, "Unrelated zebra stampede", status="open", due="2026-10-12")
    deck = task_deck.build_deck(db, today=TODAY)
    c5, c6, c7 = (next(c for c in deck["cards"] if c["item_id"] == i) for i in (5, 6, 7))
    assert c5["category"]["path"] == "Work test" and c5["category"]["id"]
    assert c5["source"] == {"type": "recording", "name": "Weekly call", "date": "2026-10-20"}
    assert c5["due"] == {"date": "2026-10-10", "precision": "day", "raw": "next Friday"}
    assert c5["preview"] == ["We must prepare the budget report for the board",
                             "Then somebody closes the call"]
    assert c6["preview"] == ["Please send the invoice today"]
    assert c6["source"]["name"] == "Team chat"
    assert c7["preview"] == []
    assert task_deck.preview(db, 5) == c5["preview"]
    assert "preview" in c5 and len(c5["preview"]) <= 3


def test_act_proposal_and_live(db):
    _seed(db, overdue=1, stuck=0, proposals=4)
    deck = task_deck.build_deck(db, today=TODAY)
    p = [c["item_id"] for c in deck["cards"] if c["kind"] == "proposal"]
    task_deck.act(db, p[0], "approve", source="telegram", actor="tg:1", today=TODAY)
    assert _row(db, p[0])["status"] == "open"
    task_deck.act(db, p[1], "reject", source="telegram", actor="tg:1", today=TODAY)
    assert _row(db, p[1])["status"] == "rejected"
    res = task_deck.act(db, p[2], "postpone:7", source="telegram", actor="tg:1", today=TODAY)
    row = _row(db, p[2])
    assert row["status"] == "open" and row["due_date"] == "2026-11-09"
    assert [e["action"] for e in _events(db, p[2])] == ["approve", "postpone:7"]
    assert all(e["source"] == "telegram" for e in _events(db, p[2]))
    assert res["card"]["state"] == "decided"
    assert res["deck"]["summary"]["approve"] == 1 and res["deck"]["summary"]["postpone"] == 1
    before = len(_events(db, p[3]))
    res = task_deck.act(db, p[3], "skip", source="telegram", actor="tg:1", today=TODAY)
    assert len(_events(db, p[3])) == before and res["card"]["state"] == "skipped"
    task_deck.act(db, 11, "done", source="telegram", actor="tg:1", today=TODAY)
    assert _row(db, 11)["status"] == "done"
    with pytest.raises(ValueError):
        task_deck.act(db, p[0], "approve", source="telegram", actor="x", today=TODAY)
    with pytest.raises(LookupError):
        task_deck.act(db, 9999, "approve", source="telegram", actor="x", today=TODAY)


def test_act_rejects_action_not_for_kind(db):
    _seed(db, overdue=1, stuck=0, proposals=1)
    task_deck.build_deck(db, today=TODAY)
    with pytest.raises(ValueError):
        task_deck.act(db, 11, "approve", source="telegram", actor="x", today=TODAY)
    with pytest.raises(ValueError):
        task_deck.act(db, 100, "cancelled", source="telegram", actor="x", today=TODAY)


def test_done_straight_from_a_proposal_card_and_undo(db):
    """Mini App «Done» on a proposal: the task was already done, no «Take» first."""
    _seed(db, overdue=0, stuck=0, proposals=1)
    task_deck.build_deck(db, today=TODAY)
    res = task_deck.act(db, 100, "done", source="telegram", actor="x", today=TODAY)
    assert _row(db, 100)["status"] == "done"
    assert res["card"]["state"] == "decided" and res["card"]["decision"] == "done"
    assert res["deck"]["summary"]["done"] == 1
    back = task_deck.undo(db, 100, source="telegram", actor="x", today=TODAY)
    assert _row(db, 100)["status"] == "proposed"
    assert back["card"]["state"] == "pending" and "done" in back["card"]["actions"]


def test_undo_postponed_proposal_restores_both(db):
    _add(db, 100, "Proposal x", due="2026-11-20")
    task_deck.build_deck(db, today=TODAY)
    task_deck.act(db, 100, "postpone:7", source="telegram", actor="x", today=TODAY)
    res = task_deck.undo(db, 100, source="telegram", actor="x", today=TODAY)
    row = _row(db, 100)
    assert row["status"] == "proposed" and row["due_date"] == "2026-11-20"
    assert row["decided_at"] is None
    assert res["card"]["state"] == "pending" and res["deck"]["position"] == 0
    assert [e["action"] for e in _events(db, 100)].count("undo") == 2


def test_undo_refuses_after_foreign_event_and_skip_undo(db):
    _add(db, 100, "Proposal x")
    _add(db, 101, "Proposal y")
    task_deck.build_deck(db, today=TODAY)
    task_deck.act(db, 100, "approve", source="telegram", actor="x", today=TODAY)
    commitments.apply_action(db, 100, "done", source="mcp", today=TODAY)
    with pytest.raises(ValueError):
        task_deck.undo(db, 100, source="telegram", actor="x", today=TODAY)
    assert _row(db, 100)["status"] == "done"
    res = task_deck.act(db, 101, "skip", source="telegram", actor="x", today=TODAY)
    assert res["deck"]["summary"]["skip"] == 1
    res = task_deck.undo(db, 101, source="telegram", actor="x", today=TODAY)
    assert res["card"]["state"] == "pending" and res["deck"]["summary"]["skip"] == 0


def test_mark_seen_once_starts_clock(db):
    _add(db, 100, "Proposal x")
    task_deck.build_deck(db, today=TODAY)
    assert task_deck.mark_seen(db, 100, source="telegram", today=TODAY) is True
    assert task_deck.mark_seen(db, 100, source="telegram", today=TODAY) is False
    assert [e["action"] for e in _events(db, 100)] == ["show"]
    assert _row(db, 100)["first_shown_at"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT seen_at FROM task_deck").fetchone()[0]


# ------------------------------------------------------------------ extend (tg-deck-more-01)

def _decide_all(db, deck):
    for c in deck["cards"]:
        if c["state"] == "pending":
            task_deck.act(db, c["item_id"], "skip", source="web", actor="ui", today=TODAY)


def test_extend_appends_next_batch_after_a_decided_deck(db):
    _seed(db, overdue=0, stuck=0, proposals=35)
    deck = task_deck.build_deck(db, today=TODAY)
    assert deck["total"] == 10 and deck["queued"] == 25 and deck["more"] == 10
    _decide_all(db, deck)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["total"] == 20 and ext["position"] == 10
    assert [c["pos"] for c in ext["cards"][10:]] == list(range(10, 20))
    assert len(set(_ids(ext))) == 20
    again = task_deck.extend(db, today=TODAY)
    assert again["total"] == 20


def test_extend_never_repeats_an_item_and_keeps_the_live_cap(db):
    _seed(db, overdue=9, stuck=3, proposals=20)
    deck = task_deck.build_deck(db, today=TODAY)
    _decide_all(db, deck)
    ext = task_deck.extend(db, today=TODAY)
    new = ext["cards"][10:]
    assert len(new) == 10
    assert sum(1 for c in new if c["kind"] != "proposal") == 5
    assert len(set(_ids(ext))) == len(_ids(ext))


def test_extend_without_a_deck_freezes_morning_first(db):
    _seed(db, overdue=0, stuck=0, proposals=4)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["total"] == 4 and ext["queued"] == 0 and ext["more"] == 0
    _decide_all(db, ext)
    assert task_deck.extend(db, today=TODAY)["total"] == 4


def test_card_decided_elsewhere_does_not_hold_the_deck(db):
    _seed(db, overdue=0, stuck=0, proposals=15)
    deck = task_deck.build_deck(db, today=TODAY)
    first, rest = deck["cards"][0], deck["cards"][1:]
    commitments.apply_action(db, first["item_id"], "approve", source="web", actor="ui",
                             today=TODAY)
    for c in rest:
        task_deck.act(db, c["item_id"], "skip", source="web", actor="ui", today=TODAY)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["cards"][0]["state"] == "elsewhere"
    assert ext["total"] == 15 and ext["more"] == 0


# ------------------------------------------------------------------ repair round 1 (tg-deck-more-03)

def _quote_hidden(db, n, start=300):
    """``n`` proposals whose source quote holds a stop word: ``_select`` never takes them."""
    with get_db_connection(db) as conn:
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, transcript_text, "
                     "tg_chat_title) VALUES (9, 'telegram', 'm', 'secretword plan', 'Chat')")
        conn.commit()
    for i in range(n):
        _add(db, start + i, f"Hidden proposal {i}", tid=9)


def test_more_counts_only_cards_a_press_can_add(db):
    _seed(db, overdue=0, stuck=0, proposals=10)
    _quote_hidden(db, 3)
    deck = task_deck.build_deck(db, today=TODAY)
    assert deck["total"] == 10 and deck["more"] == 0
    _decide_all(db, deck)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["total"] == 10 and ext["more"] == 0


def test_more_skips_quote_hidden_but_counts_the_rest(db):
    _seed(db, overdue=0, stuck=0, proposals=12)
    _quote_hidden(db, 3)
    deck = task_deck.build_deck(db, today=TODAY)
    assert deck["more"] == 2
    _decide_all(db, deck)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["total"] == 12 and ext["more"] == 0


def test_hidden_count_is_stable_across_calls(db):
    _seed(db, overdue=0, stuck=0, proposals=25)
    _quote_hidden(db, 3)
    first = task_deck.build_deck(db, today=TODAY)
    again = task_deck.build_deck(db, today=TODAY)
    assert first["hidden"] == again["hidden"] >= 3
    _decide_all(db, first)
    ext = task_deck.extend(db, today=TODAY)
    assert ext["hidden"] == first["hidden"]
    assert task_deck.build_deck(db, today=TODAY)["hidden"] == first["hidden"]


def _backlog(db, *ids):
    with get_db_connection(db) as conn:
        conn.executemany("UPDATE action_items SET backlog = 1 WHERE id = ?", [(i,) for i in ids])
        conn.commit()


def test_backlog_takes_two_slots_after_fresh_proposals(db):
    _seed(db, overdue=4, stuck=3, proposals=12)
    for i, imp in enumerate((0, 2, 1)):
        _add(db, 300 + i, f"Backlog job {i}", due="2026-08-01", importance=imp)
    _backlog(db, 300, 301, 302)
    deck = task_deck.build_deck(db, today=TODAY)
    fresh = [r["id"] for r in commitments.proposal_queue(db, limit=100, backlog=False)]
    assert _ids(deck) == [11, 12, 13, 14, 21] + fresh[:3] + [301, 302]


def test_backlog_never_fills_more_than_two_slots(db):
    _seed(db, overdue=0, stuck=0, proposals=2)
    for i in range(6):
        _add(db, 300 + i, f"Backlog job {i}")
    _backlog(db, *range(300, 306))
    deck = task_deck.build_deck(db, today=TODAY)
    assert _ids(deck) == [100, 101, 300, 301]
