"""tg-task-miniapp-04: the bot delivers the task deck as a summary + Open button, or as the same
cards in chat when the Mini App address is unusable; no task text appears twice in a day."""
from __future__ import annotations

import html
import json
import re
import urllib.parse
from datetime import date, datetime, timedelta

import pytest

from app.core.i18n import server_lang, tr
from app.db.connection import get_db_connection
from app.db.migrations import init_database
from app.services import brief_actions as ba
from app.services import categories as cats
from app.services import miniapp, pipes, task_deck
from app.services.pipes import run_pipe

CHAT = "777"
TODAY = date.today()
NOW = datetime(TODAY.year, TODAY.month, TODAY.day, 9, 0)
DAY = TODAY.strftime("%Y%m%d")
URL = "https://recall.test/tg/app"
FALLBACK = {"ok": False, "url": None, "reason": "not_https", "step": 2}
OK = {"ok": True, "url": URL, "reason": None, "step": None}
REASONS = {"no_bot": 1, "group_chat": 1, "no_public_url": 2, "not_https": 2,
           "local_address": 2, "unreachable": 3}


class Fake:
    """Bot API transport: records (method, params), answers ok."""

    def __init__(self):
        self.calls = []

    def __call__(self, url, data):
        method = url.rsplit("/", 1)[-1]
        params = {k: v[0] for k, v in urllib.parse.parse_qs(data.decode()).items()} if data else {}
        self.calls.append((method, params))
        return json.dumps({"ok": True, "result": True}).encode()

    def of(self, method):
        return [p for m, p in self.calls if m == method]


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "Closed test")
    monkeypatch.setenv("RECALL_PRIVATE_WORDS_FILE", str(tmp_path / "private.txt"))
    (tmp_path / "private.txt").write_text("secretword\n", encoding="utf-8")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:token")
    monkeypatch.setenv("TELEGRAM_BOT_CHAT_ID", CHAT)
    monkeypatch.setenv("RECALL_PUBLIC_URL", "https://recall.test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(FALLBACK))
    ba._KEYBOARDS.clear()


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "d.db")
    init_database(path)
    with get_db_connection(path) as conn:
        work = cats.create_category(conn, "Work test")["id"]
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id, "
                     "transcript_text, meeting_date) VALUES (1, 'recording', 'Weekly call', ?, "
                     "'We agreed on many things', ?)", (work, (TODAY - timedelta(days=9)).isoformat()))
        conn.commit()
    return path


def _add(db, iid, task, *, status="proposed", due=None, decided=None):
    with get_db_connection(db) as conn:
        conn.execute(
            "INSERT INTO action_items (id, transcription_id, task, status, due_date, "
            "due_precision, importance, for_whom, confidence, decided_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (iid, 1, task, status, due, "day" if due else None, 2, "owner", 0.9, decided))
        conn.commit()


def _seed(db, overdue=4, stuck=2, proposals=12):
    for i in range(overdue):
        _add(db, 11 + i, f"Overdue chore {i} zeta", status="open",
             due=(TODAY - timedelta(days=3 + i)).isoformat())
    for i in range(stuck):
        _add(db, 21 + i, f"Stuck chore {i} omega", status="open",
             decided=(NOW - timedelta(days=30 + i)).isoformat(timespec="seconds"))
    for i in range(proposals):
        _add(db, 100 + i, f"Proposal chore {i} kappa")


def _pipe(name):
    return next(p for p in pipes.load_pipes() if p.name == name)


def _run(db, name, sink):
    return run_pipe(_pipe(name), db_path=db, now=NOW, buttons=True,
                    deliver=lambda t, **kw: sink.append((t, kw.get("reply_markup"))))


def _cq(data, msg_id=5, chat=CHAT, kb=None):
    return {"id": "q", "data": data, "from": {"id": 1, "username": "o"},
            "message": {"message_id": msg_id, "chat": {"id": int(chat)}, "reply_markup": kb}}


def _datas(kb):
    return [b.get("callback_data") for row in (kb or {}).get("inline_keyboard", []) for b in row]


def _seen(db):
    with get_db_connection(db) as conn:
        return {r[0] for r in conn.execute("SELECT item_id FROM task_deck WHERE seen_at IS NOT NULL")}


def _q(key, **kw):
    return tr(key, lang=server_lang(), **kw)


# ------------------------------------------------------------- the address is usable

def test_address_ok_sends_counts_and_open_button_only(db, monkeypatch):
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(OK))
    _seed(db)
    sent = []
    res = _run(db, "task-proposals", sent)
    assert res["status"] == "ok"
    text, kb = sent[0]
    assert kb == ba.open_keyboard(URL)
    assert kb["inline_keyboard"][0][0]["web_app"] == {"url": URL}
    assert not re.search(r"chore", text)
    assert _q("telegram.deck.queued", queued=8) in html.unescape(text)
    assert _seen(db) == set()
    with get_db_connection(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM action_item_events "
                            "WHERE action = 'show'").fetchone()[0] == 0


@pytest.mark.parametrize("reason", sorted(REASONS))
def test_fallback_sends_first_card_and_names_the_setup_step(db, monkeypatch, reason):
    monkeypatch.setattr(miniapp, "check_address",
                        lambda **kw: {"ok": False, "url": None, "reason": reason,
                                      "step": REASONS[reason]})
    _seed(db)
    sent = []
    assert _run(db, "task-proposals", sent)["status"] == "ok"
    text, kb = sent[0]
    deck = task_deck.build_deck(db, today=TODAY)
    first = deck["cards"][0]
    plain = html.unescape(text)
    assert first["task"] in plain and "1/10" in plain
    assert _q("telegram.deck.setup." + reason) in plain
    assert all(d.startswith(f"k:{DAY}:{first['item_id']}:") for d in _datas(kb))
    assert all(len(d.encode()) <= 64 for d in _datas(kb))
    assert not [d for d in _datas(kb) if d.startswith(("a:", "p:"))]
    assert _seen(db) == {first["item_id"]}


def test_failed_delivery_marks_nothing_seen(db):
    _seed(db)

    def boom(text, **kw):
        raise RuntimeError("telegram down")

    res = run_pipe(_pipe("task-proposals"), db_path=db, deliver=boom, now=NOW, buttons=True)
    assert res["status"] == "error" and _seen(db) == set()


# ------------------------------------------------------------- the chat walk

def test_fallback_walk_and_whole_day_show_no_task_twice(db):
    _seed(db)
    texts = []          # every sent and edited message text, in order
    sent = []
    for name in ("task-proposals", "weekly-digest", "dropped-commitments"):
        assert _run(db, name, sent)["status"] == "ok"
    texts += [t for t, _ in sent]
    for _, kb in sent[1:]:        # the digests carry no numbered grid and no old-style task rows
        assert not [d for d in _datas(kb) if d.startswith(("a:", "p:", "b:"))]
    kb = sent[0][1]
    f = Fake()
    with get_db_connection(db) as conn:      # "ещё N" must equal this count minus the deck
        eligible = conn.execute(
            "SELECT COUNT(*) FROM action_items WHERE status = 'proposed' OR "
            "(status = 'open' AND (due_date < ? OR decided_at IS NOT NULL))",
            (TODAY.isoformat(),)).fetchone()[0]
    deck = task_deck.build_deck(db, today=TODAY)
    ids = [c["item_id"] for c in deck["cards"]]
    assert len(ids) == 10
    for _ in range(12):
        act = next(d for d in _datas(kb) if d.split(":")[3] in ("ap", "dn"))
        ba.handle(_cq(act, kb=kb), db_path=db, transport=f)
        edit = f.of("editMessageText")[-1]
        texts.append(edit["text"])
        kb = json.loads(edit["reply_markup"])
        if not [d for d in _datas(kb) if d.split(":")[3] in ("ap", "dn")]:
            break
    summary = html.unescape(texts[-1])
    assert "chore" not in summary and "10" in summary
    assert _q("telegram.deck.queued", queued=eligible - 10) in summary
    assert _datas(kb) and all(d.endswith((":un", ":mr")) for d in _datas(kb))
    assert f"k:{DAY}:0:mr" in _datas(kb), "no more button"
    plain = [html.unescape(t) for t in texts]
    for c in deck["cards"]:
        assert sum(c["task"] in t for t in plain) == 1, c["task"]
    # The same card text never appears twice.
    cards = [t for t in plain if any(c["task"] in t for c in deck["cards"])]
    assert len(cards) == len(set(cards)) == 10
    assert deck["queued"] == eligible - 10


def test_undo_in_the_chat_restores_the_card(db):
    _seed(db, overdue=0, stuck=0, proposals=3)
    sent = []
    _run(db, "task-proposals", sent)
    f = Fake()
    first = task_deck.build_deck(db, today=TODAY)["cards"][0]["item_id"]
    ba.handle(_cq(f"k:{DAY}:{first}:ap", kb=sent[0][1]), db_path=db, transport=f)
    kb = json.loads(f.of("editMessageText")[-1]["reply_markup"])
    assert f"k:{DAY}:{first}:un" in _datas(kb)
    ba.handle(_cq(f"k:{DAY}:{first}:un", kb=kb), db_path=db, transport=f)
    with get_db_connection(db) as conn:
        assert conn.execute("SELECT status FROM action_items WHERE id = ?",
                            (first,)).fetchone()[0] == "proposed"
    assert "1/3" in html.unescape(f.of("editMessageText")[-1]["text"])


def test_postpone_row_and_decision_source(db):
    _seed(db, overdue=0, stuck=0, proposals=2)
    sent = []
    _run(db, "task-proposals", sent)
    f = Fake()
    first = task_deck.build_deck(db, today=TODAY)["cards"][0]["item_id"]
    ba.handle(_cq(f"k:{DAY}:{first}:pp", kb=sent[0][1]), db_path=db, transport=f)
    row = json.loads(f.of("editMessageReplyMarkup")[-1]["reply_markup"]
                     if f.of("editMessageReplyMarkup")
                     else f.of("editMessageText")[-1]["reply_markup"])
    assert {f"k:{DAY}:{first}:{a}" for a in ("p1", "p7", "p30")} <= set(_datas(row))
    ba.handle(_cq(f"k:{DAY}:{first}:p7", kb=row), db_path=db, transport=f)
    with get_db_connection(db) as conn:
        evs = conn.execute("SELECT source FROM action_item_events WHERE item_id = ? "
                           "AND action IN ('approve', 'postpone:7')", (first,)).fetchall()
    assert len(evs) == 2 and {e["source"] for e in evs} == {"bot"}


def test_foreign_chat_and_stale_day_change_nothing(db):
    _seed(db, overdue=0, stuck=0, proposals=2)
    sent = []
    _run(db, "task-proposals", sent)
    first = task_deck.build_deck(db, today=TODAY)["cards"][0]["item_id"]
    f = Fake()
    assert ba.handle(_cq(f"k:{DAY}:{first}:ap", chat="999"), db_path=db,
                     transport=f) == ba._t("noAccess")
    stale = (TODAY - timedelta(days=1)).strftime("%Y%m%d")
    reply = ba.handle(_cq(f"k:{stale}:{first}:ap"), db_path=db, transport=f)
    assert reply and reply != ba._t("noAccess")
    assert not f.of("editMessageText")
    with get_db_connection(db) as conn:
        assert conn.execute("SELECT status FROM action_items WHERE id = ?",
                            (first,)).fetchone()[0] == "proposed"
        assert conn.execute("SELECT state FROM task_deck WHERE item_id = ?",
                            (first,)).fetchone()[0] == "pending"


def test_st_button_sends_the_current_card(db):
    _seed(db, overdue=0, stuck=0, proposals=2)
    f = Fake()
    ba.handle(_cq(f"k:{DAY}:0:st"), db_path=db, transport=f)
    card = task_deck.build_deck(db, today=TODAY)["cards"][0]
    sent = f.of("sendMessage")
    assert len(sent) == 1 and card["task"] in html.unescape(sent[0]["text"])
    assert _seen(db) == {card["item_id"]}


# ------------------------------------------------------------- digest and dropped

@pytest.mark.parametrize("ok", [True, False])
def test_digest_and_dropped_have_counts_link_and_open_button(db, monkeypatch, ok):
    monkeypatch.setattr(miniapp, "check_address", lambda **kw: dict(OK if ok else FALLBACK))
    _seed(db)
    for name in ("weekly-digest",):
        sent = []
        assert _run(db, name, sent)["status"] == "ok"
        text, kb = sent[0]
        assert "chore" not in text and "<b>1.</b>" not in text
        assert "https://recall.test/tasks" in text
        if ok:
            assert kb == ba.open_keyboard(URL)
        else:
            assert _datas(kb) == [f"k:{DAY}:0:st"]
    sent = []
    assert _run(db, "dropped-commitments", sent)["status"] == "ok"
    assert "chore" not in sent[0][0]


def _walk(db, kb, f, texts):
    """Decide every card on screen with take / done until the deck shows its end."""
    for _ in range(12):
        acts = [d for d in _datas(kb) if d.split(":")[3] in ("ap", "dn")]
        if not acts:
            return kb
        ba.handle(_cq(acts[0], kb=kb), db_path=db, transport=f)
        edit = f.of("editMessageText")[-1]
        texts.append(html.unescape(edit["text"]))
        kb = json.loads(edit["reply_markup"])
    return kb


def _labels(kb):
    return {b.get("callback_data"): b.get("text")
            for row in (kb or {}).get("inline_keyboard", []) for b in row}


def test_more_continues_the_same_message_and_shows_no_task_twice(db):
    _seed(db, overdue=0, stuck=0, proposals=25)
    sent, texts = [], []
    _run(db, "task-proposals", sent)
    f = Fake()
    texts.append(html.unescape(sent[0][0]))
    kb = _walk(db, sent[0][1], f, texts)
    more = f"k:{DAY}:0:mr"
    assert more in _datas(kb), "no more button"
    assert _labels(kb)[more] == _q("telegram.deck.btn.more", n=10)
    rows = [[b["callback_data"] for b in row] for row in kb["inline_keyboard"]]
    assert rows[0] == [more] and len(rows) == 2 and rows[1][0].endswith(":un")
    ba.handle(_cq(more, kb=kb), db_path=db, transport=f)
    edit = f.of("editMessageText")[-1]
    assert "11/20" in html.unescape(edit["text"])
    eleventh = task_deck.build_deck(db, today=TODAY)["cards"][10]["item_id"]
    assert eleventh in _seen(db)
    texts.append(html.unescape(edit["text"]))
    kb = _walk(db, json.loads(edit["reply_markup"]), f, texts)
    assert _labels(kb)[more] == _q("telegram.deck.btn.more", n=5)
    deck = task_deck.build_deck(db, today=TODAY)
    assert deck["total"] == 20 and len({c["item_id"] for c in deck["cards"]}) == 20
    cards = [t for t in texts if "/20" in t or "/10" in t]
    assert len(cards) == len(set(cards)) == 20
    for c in deck["cards"]:
        assert sum(c["task"] in t for t in cards) == 1, c["task"]


def test_more_from_a_foreign_chat_or_stale_day_changes_nothing(db):
    _seed(db, overdue=0, stuck=0, proposals=15)
    deck = task_deck.build_deck(db, today=TODAY)
    for c in deck["cards"]:
        task_deck.act(db, c["item_id"], "skip", source="bot", actor="t", today=TODAY)
    f = Fake()
    assert ba.handle(_cq(f"k:{DAY}:0:mr", chat="999"), db_path=db,
                     transport=f) == ba._t("noAccess")
    stale = (TODAY - timedelta(days=1)).strftime("%Y%m%d")
    assert ba.handle(_cq(f"k:{stale}:0:mr"), db_path=db, transport=f) == ba._d(
        "stale", day=(TODAY - timedelta(days=1)).isoformat())
    assert not f.of("editMessageText")
    assert task_deck.build_deck(db, today=TODAY)["total"] == 10


def test_more_with_an_empty_queue_answers_empty(db):
    _seed(db, overdue=0, stuck=0, proposals=3)
    sent, texts = [], []
    _run(db, "task-proposals", sent)
    f = Fake()
    kb = _walk(db, sent[0][1], f, texts)
    assert f"k:{DAY}:0:mr" not in _datas(kb)
    assert ba.handle(_cq(f"k:{DAY}:0:mr", kb=kb), db_path=db,
                     transport=f) == _q("telegram.deck.empty")
    assert task_deck.build_deck(db, today=TODAY)["total"] == 3


# ------------------------------------------------------------- texts

def test_deck_texts_have_uk_and_en():
    from app.core.i18n_catalog.telegram import MESSAGES
    keys = [k for k in MESSAGES if k.startswith("telegram.deck.")]
    assert len(keys) >= 25
    for r in REASONS:
        assert "telegram.deck.setup." + r in MESSAGES
    for k in keys:
        assert set(MESSAGES[k]) >= {"uk", "en"}
