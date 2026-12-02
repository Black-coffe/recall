"""Scheduled Telegram passes (tg-passes-pulse-1128): runner, journal, busy gate.

Fake pass functions and a temp DB: no Ollama, no Claude, no live recording.
"""
import sqlite3
from datetime import datetime, timedelta

import pytest

from app.db.migrations import init_database
from app.services import passes
from app.services.recording import state as rec_state


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "p.db")
    init_database(path)
    return path


@pytest.fixture(autouse=True)
def _idle(monkeypatch):
    """No recording by default; tests flip it on explicitly."""
    flag = {"on": False}
    monkeypatch.setattr(rec_state, "recording_active", lambda **k: flag["on"])
    return flag


def _runs(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    out = [dict(r) for r in conn.execute("SELECT * FROM pass_runs ORDER BY id")]
    conn.close()
    return out


def _items_pass(name, calls, items=3):
    """A fake pass that works through `items` items, checking should_stop before each."""
    def run(db_path, *, limit, should_stop):
        calls.append(name)
        done = 0
        for _ in range(min(items, limit)):
            if should_stop():
                break
            done += 1
            calls.append(f"{name}:item")
        return {"done": done}
    return passes.Pass(name, run, left=lambda db_path: 0)


def test_tick_runs_passes_in_order_and_journals_each(db):
    calls = []
    plist = [_items_pass("a", calls, 1), _items_pass("b", calls, 2), _items_pass("c", calls, 0)]
    passes.run_tick(plist, db, batch=25)
    assert [c for c in calls if ":" not in c] == ["a", "b", "c"]
    runs = _runs(db)
    assert [(r["pass"], r["status"], r["done"]) for r in runs] == [
        ("a", "ok", 1), ("b", "ok", 2), ("c", "ok", 0)]
    assert all(r["finished_at"] for r in runs)


def test_batch_bounds_each_pass(db):
    calls = []
    passes.run_tick([_items_pass("a", calls, 10)], db, batch=4)
    assert _runs(db)[0]["done"] == 4


def test_recording_starting_mid_pass_stops_it_as_busy(db, _idle):
    calls = []

    def run(db_path, *, limit, should_stop):
        calls.append("a")
        done = 0
        for _ in range(3):
            if should_stop():
                break
            done += 1
            _idle["on"] = True            # a call starts after the first item
        return {"done": done}

    plist = [passes.Pass("a", run), _items_pass("b", calls, 2)]
    passes.run_tick(plist, db, batch=25)
    runs = _runs(db)
    assert [(r["pass"], r["status"], r["done"]) for r in runs] == [("a", "busy", 1)]
    assert "b" not in calls               # the tick stops; b resumes on a later tick


def test_busy_at_tick_start_runs_nothing(db, _idle):
    _idle["on"] = True
    calls = []
    passes.run_tick([_items_pass("a", calls), _items_pass("b", calls)], db, batch=25)
    assert calls == []
    assert [(r["pass"], r["status"]) for r in _runs(db)] == [("a", "busy")]


def test_active_copilot_counts_as_busy(monkeypatch):
    from app import state

    class _Worker:
        _sessions = {"rec-1": object()}

    monkeypatch.setattr(state, "copilot_worker", _Worker(), raising=False)
    assert passes.is_busy() is True
    monkeypatch.setattr(state, "copilot_worker", None, raising=False)
    assert passes.is_busy() is False


def _insert_running(path, name, started):
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO pass_runs (pass, started_at, status, done) "
                 "VALUES (?, ?, 'running', 0)", (name, started.isoformat(timespec="seconds")))
    conn.commit()
    conn.close()


def test_fresh_running_row_blocks_a_second_start(db):
    _insert_running(db, "a", datetime.now() - timedelta(minutes=5))
    calls = []
    passes.run_tick([_items_pass("a", calls), _items_pass("b", calls, 1)], db, batch=25)
    assert "a" not in calls
    assert "b" in calls                   # another pass is not blocked by it
    runs = _runs(db)
    assert [(r["pass"], r["status"]) for r in runs] == [("a", "running"), ("b", "ok")]


def test_stale_running_row_is_closed_as_error_and_pass_runs(db):
    _insert_running(db, "a", datetime.now() - timedelta(minutes=passes.STALE_MINUTES + 1))
    calls = []
    passes.run_tick([_items_pass("a", calls, 1)], db, batch=25)
    assert "a" in calls
    runs = _runs(db)
    assert runs[0]["status"] == "error" and runs[0]["finished_at"] and runs[0]["error"]
    assert (runs[1]["pass"], runs[1]["status"], runs[1]["done"]) == ("a", "ok", 1)


def test_raising_pass_records_error_and_next_pass_runs(db):
    calls = []

    def boom(db_path, *, limit, should_stop):
        raise RuntimeError("model exploded")

    passes.run_tick([passes.Pass("a", boom), _items_pass("b", calls, 1)], db, batch=25)
    runs = _runs(db)
    assert (runs[0]["pass"], runs[0]["status"]) == ("a", "error")
    assert "model exploded" in runs[0]["error"]
    assert (runs[1]["pass"], runs[1]["status"]) == ("b", "ok")


def test_skipped_pass_records_reason(db):
    def down(db_path, *, limit, should_stop):
        return {"done": 0, "skipped": "Ollama unreachable"}

    passes.run_tick([passes.Pass("a", down)], db, batch=25)
    run = _runs(db)[0]
    assert run["status"] == "skipped" and run["error"] == "Ollama unreachable"


def test_left_is_journaled(db):
    p = passes.Pass("a", lambda db_path, *, limit, should_stop: {"done": 2},
                    left=lambda db_path: 7)
    passes.run_tick([p], db, batch=25)
    assert _runs(db)[0]["left"] == 7


def test_default_passes_run_in_planned_order():
    assert [p.name for p in passes.default_passes()] == [
        "resettle", "close_idle", "triage", "extract", "chat_context"]


def test_local_passes_skip_when_ollama_is_down(db, monkeypatch):
    from app.services import local_llm
    monkeypatch.setattr(local_llm, "availability", lambda force=False: (False, "no ollama"))
    by_name = {p.name: p for p in passes.default_passes()}
    for name in ("resettle", "triage", "chat_context"):
        res = by_name[name].run(db, limit=5, should_stop=lambda: False)
        assert res.get("skipped"), name


def test_cli_run_writes_the_same_journal(db):
    from app.services import tg_threads
    assert tg_threads.main(["--db", db, "close-idle"]) == 0
    runs = _runs(db)
    assert [(r["pass"], r["status"]) for r in runs] == [("close_idle", "ok")]


def test_cli_run_refuses_while_pass_is_running(db):
    from app.services import tg_threads
    _insert_running(db, "close_idle", datetime.now() - timedelta(minutes=1))
    assert tg_threads.main(["--db", db, "close-idle"]) == 1
    assert len(_runs(db)) == 1


def _app_py():
    """app.py is shadowed by the app/ package; loaded by file, shared with test_pipes."""
    from tests.test_pipes import _app_py as load
    return load()


def test_app_import_does_not_start_pass_scheduler():
    assert "pass_scheduler" not in _app_py().app.extensions


def test_disabled_flag_logs_one_line(monkeypatch, caplog):
    import logging
    app_module = _app_py()
    monkeypatch.setenv("PASSES_ENABLED", "0")
    with caplog.at_level(logging.INFO):
        app_module._maybe_start_passes()
    lines = [r for r in caplog.records if "Passes" in r.getMessage()]
    assert len(lines) == 1 and "PASSES_ENABLED=0" in lines[0].getMessage()
    assert "pass_scheduler" not in app_module.app.extensions


def test_scheduler_reads_tick_and_batch_from_settings(monkeypatch, db):
    monkeypatch.setenv("PASSES_TICK_MINUTES", "3")
    monkeypatch.setenv("PASSES_BATCH", "7")
    s = passes.PassScheduler(db_path=db)
    assert s.tick == 180 and s.batch == 7
    assert [p.name for p in s.passes] == [p.name for p in passes.default_passes()]


def test_scheduled_triage_unloads_the_model_and_stops_between_threads(db, monkeypatch, _idle):
    """The real triage pass: keep_alive "0" on every local call, busy checked per thread."""
    from app.services import local_llm
    from tests.test_tg_tasks import _seed
    for tid in (1, 2, 3):
        _seed(db, thread_id=tid, messages=[("Адам", f"надішлю договір {tid}")])
    seen = []

    def fake(*a, **k):
        seen.append(k.get("keep_alive"))
        _idle["on"] = True                # a call starts during the first thread
        return {"data": {"has_commitment": False, "evidence": ""}}

    monkeypatch.setattr(local_llm, "generate_json", fake)
    monkeypatch.setattr(local_llm, "availability", lambda *a, **k: (True, "OK"))
    triage = next(p for p in passes.default_passes() if p.name == "triage")
    res = passes.run_pass(triage, db, batch=25)
    assert seen == ["0"]
    assert (res["status"], res["done"], res["left"]) == ("busy", 1, 2)


# ---------------------------------------------------------------- S2: extraction budget

def _seed_commitment_threads(path, n):
    """n threads triaged as commitments; thread k is k days old, so 1 is the newest."""
    from tests.test_tg_tasks import _seed
    for tid in range(1, n + 1):
        _seed(path, thread_id=tid, label=f"t{tid}", messages=[("Юля", f"зроблю {tid}")])
    conn = sqlite3.connect(path)
    for tid in range(1, n + 1):
        conn.execute("UPDATE tg_threads SET triage = 'commitment', triage_msgs = msg_count, "
                     "last_date = ? WHERE id = ?",
                     ((datetime(2026, 11, 20) - timedelta(days=tid)).isoformat(), tid))
    conn.commit()
    conn.close()


def _extracted(path):
    conn = sqlite3.connect(path)
    out = [r[0] for r in conn.execute(
        "SELECT id FROM tg_threads WHERE tasks_at IS NOT NULL ORDER BY id")]
    conn.close()
    return out


def _fake_paid_claude(monkeypatch, calls, *, fail=()):
    """Every call costs $0.75 (250k input tokens of claude-sonnet-4-6 at $3/Mtok)."""
    from app.services import text_polishing

    def extract(messages, **k):
        calls.append(k.get("thread_label"))
        if k.get("thread_label") in fail:
            raise RuntimeError("bad json")
        return {"tasks": [], "model": "claude-sonnet-4-6", "input_tokens": 250_000,
                "output_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0}

    monkeypatch.setattr(text_polishing, "is_available", lambda: True)
    monkeypatch.setattr(text_polishing, "extract_chat_tasks", extract)


def _extract_pass():
    return next(p for p in passes.default_passes() if p.name == "extract")


@pytest.fixture
def _budget(monkeypatch):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "2.0")
    day = {"d": datetime.now().date()}
    monkeypatch.setattr(passes, "_today", lambda: day["d"])
    monkeypatch.setattr(passes, "_extract_backoff", {})
    monkeypatch.setattr(passes, "_extract_private", {})
    return day


def test_budget_stops_extraction_newest_first_and_resets_next_day(db, monkeypatch, _budget):
    _seed_commitment_threads(db, 5)
    calls = []
    _fake_paid_claude(monkeypatch, calls)
    res = passes.run_pass(_extract_pass(), db, batch=25)
    assert (res["status"], res["done"]) == ("ok", 3)
    assert calls == ["t1", "t2", "t3"]                    # newest threads first
    assert _extracted(db) == [1, 2, 3]                    # 4 and 5 keep tasks_at NULL
    run = _runs(db)[-1]
    assert run["cost_usd"] == pytest.approx(2.25)
    b = passes.extract_budget(db)
    assert b["exhausted"] is True and b["waiting_budget"] == 2
    assert b["spent_usd"] == pytest.approx(2.25) and b["budget_usd"] == 2.0

    again = passes.run_pass(_extract_pass(), db, batch=25)   # same day: nothing more
    assert (again["status"], again["done"]) == ("skipped", 0)
    assert _runs(db)[-1]["error"] == "budget"
    assert calls == ["t1", "t2", "t3"]

    _budget["d"] += timedelta(days=1)             # the next day the budget resets
    assert passes.extract_budget(db)["waiting_budget"] == 0
    nxt = passes.run_pass(_extract_pass(), db, batch=25)
    assert (nxt["status"], nxt["done"]) == ("ok", 2)
    assert _extracted(db) == [1, 2, 3, 4, 5]


@pytest.mark.parametrize("value", ["abc", "nan", "-1"])
def test_unreadable_budget_fails_closed(db, monkeypatch, _budget, value):
    _seed_commitment_threads(db, 2)
    calls = []
    _fake_paid_claude(monkeypatch, calls)
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", value)
    passes.run_pass(_extract_pass(), db, batch=25)
    run = _runs(db)[-1]
    assert (run["status"], run["error"]) == ("skipped", "budget")
    assert calls == []
    assert passes.extract_budget(db)["exhausted"] is True


def test_failing_spend_query_fails_closed(db, monkeypatch, _budget):
    _seed_commitment_threads(db, 2)
    calls = []
    _fake_paid_claude(monkeypatch, calls)

    def broken(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(passes, "_spent_today", broken)
    passes.run_pass(_extract_pass(), db, batch=25)
    run = _runs(db)[-1]
    assert (run["status"], run["error"]) == ("skipped", "budget")
    assert calls == []


def test_cost_survives_a_pass_that_raises_after_spending(db, monkeypatch, _budget):
    from app.services import commitments
    _seed_commitment_threads(db, 2)
    calls = []
    _fake_paid_claude(monkeypatch, calls)

    def boom(*a, **k):
        raise RuntimeError("graph broke")

    monkeypatch.setattr(commitments, "link_owners", boom)
    res = passes.run_pass(_extract_pass(), db, batch=25)
    assert res["status"] == "error"
    assert _runs(db)[-1]["cost_usd"] == pytest.approx(1.5)
    assert passes.extract_budget(db)["spent_usd"] == pytest.approx(1.5)


def test_failed_thread_is_not_resent_until_the_next_day(db, monkeypatch, _budget):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "100")
    _seed_commitment_threads(db, 3)
    calls = []
    _fake_paid_claude(monkeypatch, calls, fail={"t1"})
    passes.run_pass(_extract_pass(), db, batch=1)          # t1 fails
    passes.run_pass(_extract_pass(), db, batch=1)          # t2, not t1 again
    passes.run_pass(_extract_pass(), db, batch=1)          # t3
    assert calls == ["t1", "t2", "t3"]
    assert passes.run_pass(_extract_pass(), db, batch=1)["done"] == 0
    assert calls == ["t1", "t2", "t3"]                    # same day: t1 stays backed off
    _budget["d"] += timedelta(days=1)
    passes.run_pass(_extract_pass(), db, batch=1)
    assert calls == ["t1", "t2", "t3", "t1"]


# ---------------------------------------------------------------- review round 1: all failed

def _pulse(db, now):
    from flask import Flask
    from app.blueprints import automation
    app = Flask(__name__)
    with app.app_context():
        return {p["name"]: p for p in automation._passes_section(db, now)["passes"]}


def _ticks(p, db, start, n=4):
    """n runs of one pass, 15 min apart."""
    return [passes.run_pass(p, db, batch=25,
                            clock=lambda k=k: start + timedelta(minutes=15 * k))
            for k in range(n)]


def test_extract_with_every_thread_failing_is_an_error_and_goes_late(db, monkeypatch, _budget):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "100")
    _seed_commitment_threads(db, 4)
    calls = []
    _fake_paid_claude(monkeypatch, calls, fail={"t1", "t2", "t3", "t4"})
    start = datetime.now() - timedelta(hours=1)
    res = _ticks(_extract_pass(), db, start)
    assert res[0]["status"] == "error"
    assert "bad json" in res[0]["error"]
    assert [r["status"] for r in res[1:]] == ["skipped"] * 3      # all backed off today
    assert len(calls) == 4                                        # nobody is resent
    by = _pulse(db, start + timedelta(minutes=60))
    assert by["extract"]["late"] is True
    assert by["extract"]["last_error"] is not None
    assert by["extract"]["left"] == 4


def test_triage_with_every_thread_failing_is_an_error_and_goes_late(db, monkeypatch):
    from app.services import local_llm
    from tests.test_tg_tasks import _seed
    for tid in (1, 2, 3):
        _seed(db, thread_id=tid, messages=[("Адам", f"надішлю договір {tid}")])

    def boom(*a, **k):
        raise local_llm.LocalLLMError("model 'qwen2.5:7b' not found")

    monkeypatch.setattr(local_llm, "generate_json", boom)
    monkeypatch.setattr(local_llm, "availability", lambda *a, **k: (True, "OK"))
    triage = next(p for p in passes.default_passes() if p.name == "triage")
    start = datetime.now() - timedelta(hours=1)
    res = _ticks(triage, db, start)
    assert [r["status"] for r in res] == ["error"] * 4
    assert "not found" in _runs(db)[-1]["error"]
    by = _pulse(db, start + timedelta(minutes=60))
    assert by["triage"]["late"] is True
    assert by["triage"]["last_error"] is not None
    assert by["triage"]["left"] == 3


def test_a_partly_failing_pass_stays_ok(db, monkeypatch, _budget):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "100")
    _seed_commitment_threads(db, 2)
    _fake_paid_claude(monkeypatch, [], fail={"t1"})
    res = passes.run_pass(_extract_pass(), db, batch=25)
    assert (res["status"], res["done"]) == ("ok", 1)


# ---------------------------------------------------------------- review round 2: private threads

def _private_threads(monkeypatch, ids):
    """extract_thread answers ``private`` for the given thread ids, as the privacy filter
    does for a thread in a private direction; other threads go through the real code."""
    from app.services import tg_tasks
    real = tg_tasks.extract_thread

    def fake(db_path, thread_id, **k):
        if thread_id in ids:
            return {"thread_id": thread_id, "status": "private"}
        return real(db_path, thread_id, **k)

    monkeypatch.setattr(tg_tasks, "extract_thread", fake)


def test_a_private_thread_alone_keeps_extract_ok_and_on_time(db, monkeypatch, _budget):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "100")
    _seed_commitment_threads(db, 1)
    calls = []
    _fake_paid_claude(monkeypatch, calls)
    _private_threads(monkeypatch, {1})
    start = datetime.now() - timedelta(hours=1)
    res = _ticks(_extract_pass(), db, start)
    assert not [r for r in res if r["status"] in ("skipped", "error")], res
    assert calls == []                                    # nothing private reaches Claude
    by = _pulse(db, start + timedelta(minutes=60))
    assert by["extract"]["late"] is False
    assert by["extract"]["left"] == 0


def test_private_threads_do_not_count_as_attempted(db, monkeypatch, _budget):
    monkeypatch.setenv("PASSES_CLAUDE_DAILY_USD", "100")
    _seed_commitment_threads(db, 4)
    _fake_paid_claude(monkeypatch, [], fail={"t1", "t2", "t3"})
    _private_threads(monkeypatch, {4})
    assert passes.run_pass(_extract_pass(), db, batch=25)["status"] == "error"
