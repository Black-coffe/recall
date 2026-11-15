"""task-approval-05: the daily Telegram batch of task proposals (Yes / No), the expiry pass,
the Monday stuck block and the proposals counter line."""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.parse
from datetime import date, datetime, timedelta

import pytest

from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import brief_actions as ba
from app.services import categories as cats
from app.services import commitments, miniapp, pipes, pipes_cards, task_deck
from app.services.pipes import run_pipe

CHAT = "777"
NOW = datetime(2026, 10, 27, 9, 0)
TODAY = NOW.date()
ADDRESS_OK = {"ok": True, "url": "https://recall.test/tg/app", "reason": None, "step": None}
ADDRESS_BAD = {"ok": False, "url": None, "reason": "not_https", "step": 2}


class Fake:
    """Bot API transport: records (method, params), answers ok."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, data):
        method = url.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in urllib.parse.parse_qs(data.decode()).items()} if data else {}
        self.calls.append((method, params))
        return json.dumps({"ok": True, "result": True}).encode()

    def rows(self):
        p = [p for m, p in self.calls if m == "editMessageReplyMarkup"][-1]
        return json.loads(p["reply_markup"])["inline_keyboard"]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "Закрите тест")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    (tmp_path / "private.txt").write_text("таємниця\n", encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("TELEGRAM_BOT_CHAT_ID", CHAT)
    monkeypatch.setenv("RECALL_PUBLIC_URL", "https://recall.test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(ADDRESS_OK))
    ba._KEYBOARDS.clear()
    yield
    ba._KEYBOARDS.clear()


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "p.db")
    init_database(path)
    with get_db_connection(path) as conn:
        private = cats.create_category(conn, "Закрите тест")["id"]
        work = cats.create_category(conn, "Робота тест")["id"]
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id) "
                     "VALUES (1, 'recording', 'Зустріч', ?)", (work,))
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id) "
                     "VALUES (2, 'recording', 'Особисте', ?)", (private,))
        conn.commit()
    return path


def _add(db, iid, task, *, tid=1, due=None, importance=2, status="proposed",
         shown=None, for_whom="owner", decided=None):
    with get_db_connection(db) as conn:
        conn.execute(
            "INSERT INTO action_items (id, transcription_id, task, status, due_date, importance, "
            "for_whom, confidence, first_shown_at, decided_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (iid, tid, task, status, due, importance, for_whom, 0.9, shown, decided))
        conn.commit()


def _seed_queue(db, n=12):
    """`n` plain proposals (ids 100..), a private-direction one (1) and a stop-word one (2),
    both with the nearest deadline so they would take the first slots if not filtered."""
    _add(db, 1, "Приватна справа", tid=2, due="2026-10-01")
    _add(db, 2, "Обговорити таємниця з юристом", due="2026-10-01")
    for i in range(n):
        _add(db, 100 + i, f"Задача номер {i}", due=f"2026-11-{10 + i:02d}" if i < 6 else None,
             importance=3 if i % 2 else 1)


def _events(db, action):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT item_id, source FROM action_item_events WHERE action = ? "
                            "ORDER BY id", (action,)).fetchall()


def _shown(db):
    with get_db_connection(db) as conn:
        return {r[0] for r in conn.execute(
            "SELECT id FROM action_items WHERE first_shown_at IS NOT NULL")}


def _pipe():
    return next(p for p in pipes.load_pipes() if p.name == "task-proposals")


# ------------------------------------------------------------- the tool

def test_tool_expires_first_then_builds_the_deck_without_hidden(db):
    _seed_queue(db)
    _add(db, 50, "Стара пропозиція", shown=(NOW - timedelta(days=4)).isoformat())
    res = pipes.TOOLS["task_proposals"](db, NOW)
    assert [(r["item_id"], r["source"]) for r in _events(db, "expire")] == [(50, "system")]
    assert "items" not in res and res["day"] == TODAY.isoformat()
    assert res["total"] == 10 and res["kinds"] == {"proposal": 10}
    assert res["queued"] == 2 and res["hidden"] >= 2
    assert res["address"] == ADDRESS_OK
    expected = [r["id"] for r in commitments.proposal_queue(db, limit=100)
                if r["id"] not in (1, 2)][:10]
    deck = task_deck.build_deck(db, today=TODAY)
    assert [c["item_id"] for c in deck["cards"]] == expected


def test_expired_count_reaches_the_daily_message(db):
    _add(db, 7, "Свіжа пропозиція")
    _add(db, 50, "Стара пропозиція", shown=(NOW - timedelta(days=4)).isoformat())
    res = pipes.TOOLS["task_proposals"](db, NOW)
    assert res.get("expired") == 1, "the daily message lost the expired count"
    line = pipes_cards._t("proposals.expired", n=1)
    title = pipes_cards.title_for(["task_proposals"])
    for deck in ({"address": dict(ADDRESS_OK)}, {"address": dict(ADDRESS_BAD)}, None):
        text, _ = pipes_cards.render(title, {"task_proposals": res}, db_path=db, today=TODAY,
                                     deck=deck)
        assert line in text, "the daily message lost the expired count"
    quiet = dict(res, expired=0)
    text, _ = pipes_cards.render(title, {"task_proposals": quiet}, db_path=db, today=TODAY)
    assert pipes_cards._t("proposals.expired", n=0) not in text


def test_tool_without_action_items_is_not_collected(tmp_path):
    path = str(tmp_path / "empty.db")
    sqlite3.connect(path).close()
    res = pipes.TOOLS["task_proposals"](path, NOW)
    assert res["reason"] and res["total"] == 0
    assert pipes.not_collected({"task_proposals": res})


# ------------------------------------------------------------- run_pipe

def test_summary_delivery_marks_nothing_shown(db):
    _seed_queue(db)
    sent = []
    res = run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append((t, kw)), now=NOW,
                   buttons=True)
    assert res["status"] == "ok" and res["rendered_by"] == "plain"
    assert sent[0][1]["reply_markup"] == ba.open_keyboard("https://recall.test/tg/app")
    assert _shown(db) == set() and _events(db, "show") == []


def test_chat_fallback_marks_only_the_first_card_shown_after_delivery(db, monkeypatch):
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(ADDRESS_BAD))
    _seed_queue(db)
    sent = []
    res = run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append((t, kw)), now=NOW,
                   buttons=True)
    assert res["status"] == "ok"
    first = int(sent[0][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].split(":")[2])
    assert _shown(db) == {first}
    assert [r["item_id"] for r in _events(db, "show")] == [first]
    assert {r["source"] for r in _events(db, "show")} == {"bot"}
    # Same day again: the same first card, no new show event.
    run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append((t, kw)), now=NOW,
             buttons=True)
    assert len(_events(db, "show")) == 1


def test_failed_delivery_and_cli_mark_nothing(db):
    _seed_queue(db, n=3)

    def boom(text, **kw):
        if kw.get("reply_markup"):
            raise RuntimeError("telegram down")

    res = run_pipe(_pipe(), db_path=db, deliver=boom, now=NOW, buttons=True)
    assert res["status"] == "error"
    assert _shown(db) == set() and _events(db, "show") == []
    out = []
    res = run_pipe(_pipe(), db_path=db, deliver=out.append, now=NOW)
    assert res["status"] == "ok" and out
    assert _shown(db) == set() and _events(db, "show") == []


def test_skip_if_empty_and_hidden_only_is_not_skipped(db):
    sent = []
    res = run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append(t), now=NOW,
                   buttons=True)
    assert res["status"] == "skipped" and sent == []
    _add(db, 1, "Приватна справа", tid=2)
    res = run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append(t), now=NOW,
                   buttons=True)
    assert res["status"] == "ok" and "Приватна" not in sent[0]
    assert _shown(db) == set()


def test_leaked_stop_word_blocks_the_send(db, monkeypatch):
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(ADDRESS_BAD))
    _add(db, 2, "Обговорити таємниця з юристом")
    # The data filter is bypassed: the second line (the render guard) must stop it.
    monkeypatch.setattr(pipes.pipes_privacy, "filter_data", lambda data, db_path: (data, 0))
    sent = []
    res = run_pipe(_pipe(), db_path=db, deliver=lambda t, **kw: sent.append((t, kw)), now=NOW,
                   buttons=True)
    assert res["status"] == "blocked"
    assert all("таємниця" not in t and not kw for t, kw in sent)
    assert _shown(db) == set()


# ------------------------------------------------------------- render

def test_render_chat_card_masked_and_summary_counts(db):
    _add(db, 7, "Подзвонити +380 67 123 45 67 щодо $5000", due="2026-11-02", importance=3,
         for_whom="promised_to_owner")
    data = {"task_proposals": pipes.TOOLS["task_proposals"](db, NOW)}
    title = pipes_cards.title_for(["task_proposals"])
    text, leaked = pipes_cards.render(title, data, db_path=db, today=TODAY,
                                      deck={"address": dict(ADDRESS_BAD)})
    assert not leaked and "380" not in text and "5000" not in text and "•••" in text
    assert set(re.findall(r"</?([a-z]+)", text)) <= {"b", "i", "a"}
    assert "1/1" in text and "02.11" in text
    plain, _ = pipes_cards.render(title, data, db_path=db, today=TODAY)
    assert "Подзвонити" not in plain and pipes_cards._d("counts", total=1,
                                                         parts=pipes_cards._d("part.proposal", n=1)) in plain


# ------------------------------------------------------------- buttons

def _cq(data, kb, *, chat=CHAT):
    return {"id": "q", "data": data, "from": {"id": 1, "username": "o"},
            "message": {"message_id": 9, "chat": {"id": int(chat)}, "reply_markup": kb}}


def _status(db, iid):
    with get_db_connection(db) as conn:
        return conn.execute("SELECT status FROM action_items WHERE id=?", (iid,)).fetchone()[0]


def test_keyboard_yes_no_rows_and_callback_budget():
    big = 2 ** 63 - 1
    kb = ba.keyboard([5, big], proposal_ids=frozenset({5, big}))
    rows = kb["inline_keyboard"]
    assert [b["callback_data"] for b in rows[0]] == ["a:1:5:approve", "a:1:5:reject"]
    assert all(len(b["callback_data"].encode()) <= 64 for r in rows for b in r)
    plain = ba.keyboard([5])["inline_keyboard"][0]
    assert plain[0]["callback_data"] == "a:1:5:done"


@pytest.mark.parametrize("action,status", [("approve", "open"), ("reject", "rejected")])
def test_press_decides_and_undo_restores_proposed(db, action, status):
    _add(db, 7, "Підготувати бриф")
    kb = ba.keyboard([7], proposal_ids=frozenset({7}))
    f = Fake()
    ba.handle(_cq(f"a:1:7:{action}", kb), db_path=db, transport=f)
    assert _status(db, 7) == status
    with get_db_connection(db) as conn:
        ev = conn.execute("SELECT id, source FROM action_item_events WHERE item_id=7 "
                          "ORDER BY id DESC").fetchone()
    assert ev["source"] == "bot"
    row = f.rows()[0]
    assert row[0]["callback_data"] == "x" and row[1]["callback_data"] == f"u:1:{ev['id']}"
    ba.handle(_cq(f"u:1:{ev['id']}", kb), db_path=db, transport=f)
    assert _status(db, 7) == "proposed"
    assert [b["callback_data"] for b in f.rows()[0]] == ["a:1:7:approve", "a:1:7:reject"]


def test_press_from_foreign_chat_is_refused(db):
    _add(db, 7, "Підготувати бриф")
    kb = ba.keyboard([7], proposal_ids=frozenset({7}))
    assert ba.handle(_cq("a:1:7:approve", kb, chat="999"), db_path=db,
                     transport=Fake()) == ba._t("noAccess")
    assert _status(db, 7) == "proposed"


# ------------------------------------------------------------- weekly digest

def test_digest_stuck_is_a_count_line_and_stats_line_stays(db):
    _add(db, 30, "Застрягла задача", status="open",
         decided=(NOW - timedelta(days=20)).isoformat(timespec="seconds"))
    data = {"weekly_digest": pipes.TOOLS["weekly_digest"](db, NOW)}
    assert [it["id"] for it in data["weekly_digest"]["stuck"]] == [30]
    buttons = []
    text, leaked = pipes_cards.render("T", data, db_path=db, today=TODAY, buttons=buttons)
    assert not leaked
    assert f"<b>{pipes_cards._t('stuck')}</b> · 1" in text
    assert "Застрягла задача" not in text and buttons == []
    stats = pipes_cards._t("proposals.stats", shown=0, pressed=0, days=0, window=7, active=1)
    assert html_unescape(stats) in html_unescape(text)


def test_stats_line_reads_zeros_on_an_empty_archive(db):
    data = {"weekly_digest": pipes.TOOLS["weekly_digest"](db, NOW)}
    text, _ = pipes_cards.render("T", data, db_path=db, today=TODAY)
    zero = pipes_cards._t("proposals.stats", shown=0, pressed=0, days=0, window=7, active=0)
    assert html_unescape(zero) in html_unescape(text)


def html_unescape(s):
    import html
    return html.unescape(s)


# ------------------------------------------------------------- pipe file + texts

def test_pipe_file_loads():
    pipe = _pipe()
    assert pipe.schedule.expr == "0 9 * * *" and pipe.tools == ["task_proposals"]
    assert pipe.budget_usd == 0 and pipe.skip_if_empty is True


def test_new_texts_have_uk_and_en():
    from app.core.i18n_catalog.telegram import MESSAGES
    keys = [k for k in MESSAGES if k.startswith(("telegram.brief.proposals.",
                                                 "telegram.brief.stuck"))]
    keys += ["telegram.btn.yes", "telegram.btn.no", "telegram.btn.label.approve",
             "telegram.btn.label.reject"]
    assert len(keys) >= 16
    for k in keys:
        assert set(MESSAGES[k]) >= {"uk", "en"}
