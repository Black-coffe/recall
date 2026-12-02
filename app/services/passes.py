"""Scheduled Telegram passes (tg-passes-pulse-1128).

The derived Telegram passes used to run only from the CLI and stood still for months. Here
they run inside the app process (it owns the local model lock and the recording and copilot
services) on a timer, in this order each tick:

1. ``resettle``     — provisional thread assignments redistributed by the local model;
2. ``close_idle``   — silent threads closed (no model);
3. ``triage``       — the local 7B decides whether a thread holds a commitment;
4. ``extract``      — Claude extracts tasks from the threads that do;
5. ``chat_context`` — chat profiles past their refresh threshold rebuilt by the local model.

Every run, scheduled or from the CLI, is journaled in ``pass_runs``. A ``running`` row is the
cross-process guard: younger than ``STALE_MINUTES`` it blocks a second start of that pass,
older it is closed as ``error``. Passes never start while a recording or a live copilot is
active; the check repeats before every item (thread, burst, chat), and a pass interrupted by a
call is journaled ``busy`` and resumes on a later tick. Batches stay small (``PASSES_BATCH``)
because a model call already in flight is not pre-empted, and the scheduled local calls send
``keep_alive="0"`` so the model does not stay in VRAM next to the copilot.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from typing import Any, Callable, Optional

from app.db.connection import get_db_connection

logger = logging.getLogger(__name__)

#: A ``running`` row younger than this blocks a second start; older is closed as stale.
STALE_MINUTES = 30
#: A scheduled pass stops taking new items after this long, so it finishes well before the
#: stale threshold and a long tail of slow model calls never looks like a dead run.
PASS_MAX_SECONDS = 20 * 60
#: Sent with every scheduled local model call: unload right after, leave VRAM to the copilot.
SCHEDULED_KEEP_ALIVE = "0"

STATUSES = ("ok", "skipped", "busy", "error", "running")


@dataclass(frozen=True)
class Pass:
    """One scheduled pass.

    ``run(db_path, *, limit, should_stop)`` does at most ``limit`` items, asks ``should_stop()``
    before each, and returns ``{"done": n}`` (plus ``"skipped": reason`` when it could not run,
    ``"cost_usd"`` when it paid for a model, ``"attempted"``/``"failed"``/``"last_error"`` when
    single items can fail on their own). ``left(db_path)`` counts the work still waiting."""
    name: str
    run: Callable[..., dict]
    left: Optional[Callable[[str], int]] = None


# ---------------------------------------------------------------- busy gate

def copilot_active() -> bool:
    """Whether a live copilot worker runs for at least one recording."""
    from app import state
    worker = getattr(state, "copilot_worker", None)
    if worker is None:
        return False
    sessions = getattr(worker, "_sessions", None)
    lock = getattr(worker, "_lock", None)
    if lock is not None:
        with lock:
            return bool(sessions)
    return bool(sessions)


def is_busy() -> bool:
    """A recording or a live copilot is active. A broken probe reads as busy (fail closed):
    a pass that waits costs a tick, a pass that runs during a call costs the copilot."""
    from app.services.recording import state as rec_state
    try:
        return bool(rec_state.recording_active(default=True)) or copilot_active()
    except Exception:  # noqa: BLE001 - fail closed, logged
        logger.debug("passes: busy probe failed; treating as busy", exc_info=True)
        return True


# ---------------------------------------------------------------- journal

def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _parse(value: Optional[str]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def begin_run(db_path: str, name: str, *, now: Optional[datetime] = None) -> Optional[int]:
    """Open a ``running`` row for ``name`` and return its id, or None while another run of the
    same pass is alive. A ``running`` row older than ``STALE_MINUTES`` is closed as ``error``."""
    now = now or datetime.now()
    with get_db_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")      # two processes must not both see "free"
        rows = conn.execute("SELECT id, started_at FROM pass_runs WHERE pass = ? "
                            "AND status = 'running'", (name,)).fetchall()
        for r in rows:
            started = _parse(r["started_at"])
            if started is not None and now - started < timedelta(minutes=STALE_MINUTES):
                conn.rollback()
                return None
            conn.execute("UPDATE pass_runs SET status = 'error', finished_at = ?, error = ? "
                         "WHERE id = ?",
                         (_iso(now), f"stale: no finish within {STALE_MINUTES} min", r["id"]))
        cur = conn.execute("INSERT INTO pass_runs (pass, started_at, status, done) "
                           "VALUES (?, ?, 'running', 0)", (name, _iso(now)))
        conn.commit()
        return cur.lastrowid


def finish_run(db_path: str, run_id: int, status: str, *, done: int = 0,
               left: Optional[int] = None, cost_usd: Optional[float] = None,
               error: Optional[str] = None, now: Optional[datetime] = None) -> None:
    if status not in STATUSES or status == "running":
        raise ValueError(f"not a final status: {status}")
    # cost_usd None keeps what the pass booked while running (the extract budget does that).
    with get_db_connection(db_path) as conn:
        conn.execute('UPDATE pass_runs SET status = ?, finished_at = ?, done = ?, "left" = ?, '
                     "cost_usd = COALESCE(?, cost_usd), error = ? WHERE id = ?",
                     (status, _iso(now or datetime.now()), int(done or 0), left, cost_usd,
                      (error or None) and str(error)[:500], run_id))
        conn.commit()


def record(db_path: str, name: str, status: str, *, error: Optional[str] = None,
           now: Optional[datetime] = None) -> None:
    """A finished row without a run (a tick that found a call active)."""
    stamp = _iso(now or datetime.now())
    with get_db_connection(db_path) as conn:
        conn.execute("INSERT INTO pass_runs (pass, started_at, finished_at, status, done, error) "
                     "VALUES (?, ?, ?, ?, 0, ?)", (name, stamp, stamp, status, error))
        conn.commit()


def _safe_left(p: Pass, db_path: str) -> Optional[int]:
    if p.left is None:
        return None
    try:
        return int(p.left(db_path))
    except Exception:  # noqa: BLE001 - the count is informational, the run result stands
        logger.warning("passes: %s left count failed", p.name, exc_info=True)
        return None


# ---------------------------------------------------------------- runner

def run_pass(p: Pass, db_path: str, *, batch: int, busy: Callable[[], bool] = is_busy,
             clock: Callable[[], datetime] = datetime.now,
             max_seconds: float = PASS_MAX_SECONDS) -> dict:
    """Run one pass under the journal. Returns ``{"pass", "status", "done", ...}``;
    status ``running`` means another live run held the pass and nothing was done."""
    run_id = begin_run(db_path, p.name, now=clock())
    if run_id is None:
        logger.info("passes: %s is already running elsewhere, skipped this tick", p.name)
        return {"pass": p.name, "status": "running", "done": 0}

    hit_busy = {"on": False}
    started = time.monotonic()

    def should_stop() -> bool:
        if busy():
            hit_busy["on"] = True
            return True
        return time.monotonic() - started > max_seconds

    try:
        res = p.run(db_path, limit=batch, should_stop=should_stop) or {}
    except Exception as e:  # noqa: BLE001 - journaled; the next pass still runs
        logger.warning("passes: %s failed: %s", p.name, e, exc_info=True)
        finish_run(db_path, run_id, "error", left=_safe_left(p, db_path),
                   error=f"{type(e).__name__}: {e}", now=clock())
        return {"pass": p.name, "status": "error", "done": 0, "error": str(e)}

    done = int(res.get("done") or 0)
    cost = res.get("cost_usd")
    attempted, failed = int(res.get("attempted") or 0), int(res.get("failed") or 0)
    if res.get("skipped"):
        status, error = "skipped", str(res["skipped"])
    elif attempted and failed >= attempted:
        # Every item tried failed (a 401, a missing model): not a quiet "ok, 0 done", which
        # would refresh the last ok time and keep the pulse green while nothing moves.
        status = "error"
        error = f"all {failed} items failed: {res.get('last_error') or 'unknown error'}"
    elif hit_busy["on"]:
        status, error = "busy", None
    else:
        status, error = "ok", None
    left = _safe_left(p, db_path)
    finish_run(db_path, run_id, status, done=done, left=left, cost_usd=cost, error=error,
               now=clock())
    return {"pass": p.name, "status": status, "done": done, "left": left, "error": error}


def run_tick(passes: list[Pass], db_path: str, *, batch: int,
             busy: Callable[[], bool] = is_busy,
             clock: Callable[[], datetime] = datetime.now) -> list[dict]:
    """Run the passes in order. A call active before a pass, or one that interrupts it,
    stops the tick: the rest resume on a later tick."""
    out = []
    for p in passes:
        if busy():
            record(db_path, p.name, "busy", now=clock())
            out.append({"pass": p.name, "status": "busy", "done": 0})
            break
        res = run_pass(p, db_path, batch=batch, busy=busy, clock=clock)
        out.append(res)
        if res["status"] == "busy":
            break
    return out


# ---------------------------------------------------------------- the real passes

def _local_unavailable() -> Optional[str]:
    """Reason the local model cannot be used now, or None. Without it a local pass is
    ``skipped``: resettle would otherwise degrade every burst to one thread, and the chat
    profile would refresh its timestamp with no text part."""
    from app.services import local_llm
    ok, reason = local_llm.availability(force=True)
    return None if ok else (reason or "local model unavailable")


def _run_resettle(db_path: str, *, limit: int, should_stop: Callable[[], bool]) -> dict:
    from app.services import tg_threads
    reason = _local_unavailable()
    if reason:
        return {"done": 0, "skipped": reason}
    res = tg_threads.resettle_pending(db_path, limit=limit, should_stop=should_stop,
                                      keep_alive=SCHEDULED_KEEP_ALIVE)
    return {"done": res.get("resettled", 0)}


def _left_resettle(db_path: str) -> int:
    from app.services import tg_threads
    return int(tg_threads.stats(db_path)["by_source"].get("pending", 0))


def _run_close_idle(db_path: str, *, limit: int, should_stop: Callable[[], bool]) -> dict:
    from app.services import tg_threads
    return {"done": tg_threads.close_idle_threads(db_path)}


def _left_close_idle(db_path: str) -> int:
    from app.services import tg_threads
    cutoff = (datetime.now() - timedelta(days=tg_threads.THREAD_IDLE_DAYS)).isoformat()
    with get_db_connection(db_path) as conn:
        return conn.execute("SELECT COUNT(*) FROM tg_threads WHERE status = 'open' "
                            "AND (last_date IS NULL OR last_date < ?)", (cutoff,)).fetchone()[0]


def _run_triage(db_path: str, *, limit: int, should_stop: Callable[[], bool]) -> dict:
    from app.services import tg_tasks
    res = tg_tasks.triage_all(db_path, dry_run=False, limit=limit, should_stop=should_stop,
                              keep_alive=SCHEDULED_KEEP_ALIVE)
    if res.get("skipped"):
        return {"done": 0, "skipped": res.get("reason") or "local model unavailable"}
    triaged, failed = res.get("triaged", 0), res.get("failed", 0)
    return {"done": triaged, "attempted": triaged + failed, "failed": failed,
            "last_error": res.get("last_error")}


def _left_triage(db_path: str) -> int:
    from app.services import tg_tasks
    return len(tg_tasks.triage_candidates(db_path))


# Extraction is the one scheduled pass that pays Claude. It stops for the day once today's
# journaled cost of the extract pass reaches PASSES_CLAUDE_DAILY_USD (CLI runs journal no cost,
# so only the scheduled spend counts). The cost is estimated from tokens
# (tg_tasks.call_cost_usd) and written to the live ``running`` row after every thread, so a
# pass that dies mid-way still counts what it spent. Any doubt about the budget (an unreadable
# setting, a failing spend query) reads as "over budget": the pass is journaled ``skipped``
# with reason ``budget`` and calls no one.

#: The journal reason of an extract pass held back by the daily budget.
BUDGET_REASON = "budget"
#: The journal reason of an extract pass whose every remaining candidate failed today.
BACKOFF_REASON = "backoff: every remaining thread failed today"

#: Thread id -> the day its extraction failed. A failed thread (a Claude error, an empty
#: thread, an unverifiable privacy check) keeps ``tasks_at`` NULL and would otherwise be
#: resent, and maybe paid for, on every tick; it waits for the next day instead. In memory:
#: a restart retries each such thread once more.
_extract_backoff: dict[int, date] = {}
#: Thread id -> the day the privacy filter answered ``private`` for it. Such a thread keeps
#: ``tasks_at`` NULL by design (a chat moved out of a private direction is picked up later),
#: so it is not a failure and not work left: it is out of ``left``, out of ``attempted`` and
#: out of the backoff skip, and it is checked again the next day (or after a restart).
_extract_private: dict[int, date] = {}
_backoff_lock = threading.Lock()


def _today() -> date:
    return datetime.now().date()


def _budget_usd() -> float:
    from app.core import settings as _settings
    value = _settings.env_float("PASSES_CLAUDE_DAILY_USD")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"PASSES_CLAUDE_DAILY_USD={value!r} is not a budget")
    return value


def _spent_today(db_path: str) -> float:
    """Journaled extract cost of today (local day), the live run included."""
    since = datetime.combine(_today(), dtime.min).isoformat(timespec="seconds")
    with get_db_connection(db_path) as conn:
        return float(conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM pass_runs WHERE pass = 'extract' "
            "AND started_at >= ?", (since,)).fetchone()[0])


def _today_ids(marks: dict[int, date]) -> set[int]:
    today = _today()
    with _backoff_lock:
        for tid in [t for t, d in marks.items() if d != today]:
            del marks[tid]
        return set(marks)


def _backed_off() -> set[int]:
    """Threads whose extraction failed today."""
    return _today_ids(_extract_backoff)


def _private_today() -> set[int]:
    """Threads the privacy filter kept from Claude today."""
    return _today_ids(_extract_private)


def extract_budget(db_path: str) -> dict:
    """Today's extraction budget for the pulse: ``budget_usd``, ``spent_usd``, ``exhausted``
    and ``waiting_budget`` (pending threads held back by the cap, 0 while money is left).
    A failing check reads as exhausted, the same way the pass reads it."""
    from app.services import tg_tasks
    try:
        budget, spent = _budget_usd(), _spent_today(db_path)
        exhausted = spent >= budget
    except Exception:  # noqa: BLE001 - fail closed, logged
        logger.warning("passes: extraction budget unreadable; treating as exhausted",
                       exc_info=True)
        budget, spent, exhausted = None, None, True
    waiting = (len(tg_tasks.extract_candidates(db_path,
                                               exclude=_backed_off() | _private_today()))
               if exhausted else 0)
    return {"budget_usd": budget, "spent_usd": spent, "exhausted": exhausted,
            "waiting_budget": waiting}


def _book_cost(db_path: str, cost: float) -> None:
    with get_db_connection(db_path) as conn:
        conn.execute("UPDATE pass_runs SET cost_usd = ? WHERE pass = 'extract' "
                     "AND status = 'running'", (round(cost, 6),))
        conn.commit()


def _run_extract(db_path: str, *, limit: int, should_stop: Callable[[], bool]) -> dict:
    from app.services import tg_tasks
    try:
        budget, spent = _budget_usd(), _spent_today(db_path)
    except Exception:  # noqa: BLE001 - fail closed, logged
        logger.warning("passes: extraction budget check failed; extraction held back",
                       exc_info=True)
        return {"done": 0, "skipped": BUDGET_REASON}
    if spent >= budget:
        return {"done": 0, "skipped": BUDGET_REASON}

    failed_today, private = _backed_off(), _private_today()
    exclude = failed_today | private
    if failed_today and not tg_tasks.extract_candidates(db_path, limit=1, exclude=exclude)             and tg_tasks.extract_candidates(db_path, limit=1, exclude=private):
        # Work is left but all of it failed earlier today: "skipped", never a fresh "ok".
        # Private threads are not work left, so they never make a tick look like this.
        return {"done": 0, "skipped": BACKOFF_REASON}

    run = {"cost": 0.0, "halt": False}

    def stop() -> bool:
        return run["halt"] or spent + run["cost"] >= budget or should_stop()

    def on_result(thread_id: int, res: dict) -> None:
        status = res.get("status")
        if status != "ok":
            with _backoff_lock:
                marks = _extract_private if status == "private" else _extract_backoff
                marks[thread_id] = _today()
        cost = float(res.get("cost_usd") or 0.0)
        if not cost:
            return
        run["cost"] += cost
        try:
            _book_cost(db_path, run["cost"])
        except Exception:  # noqa: BLE001 - unbooked money must not keep spending
            logger.warning("passes: extraction cost not journaled; stopping the pass",
                           exc_info=True)
            run["halt"] = True

    res = tg_tasks.extract_all(db_path, dry_run=False, limit=limit, should_stop=stop,
                               exclude=exclude, on_result=on_result)
    if res.get("skipped"):
        return {"done": 0, "skipped": res.get("reason") or "no_api_key"}
    threads, failed = res.get("threads", 0), res.get("failed", 0)
    return {"done": threads, "cost_usd": round(run["cost"], 6),
            "attempted": threads + failed, "failed": failed,
            "last_error": res.get("last_error")}


def _left_extract(db_path: str) -> int:
    """Pending commitment threads, without those the privacy filter kept from Claude today."""
    from app.services import tg_tasks
    return len(tg_tasks.extract_candidates(db_path, exclude=_private_today()))


def _run_chat_context(db_path: str, *, limit: int, should_stop: Callable[[], bool]) -> dict:
    from app.services import tg_chat_context
    reason = _local_unavailable()
    if reason:
        return {"done": 0, "skipped": reason}
    res = tg_chat_context.refresh_all(db_path, dry_run=False, limit=limit,
                                      should_stop=should_stop,
                                      keep_alive=SCHEDULED_KEEP_ALIVE)
    return {"done": res.get("refreshed", 0)}


def _left_chat_context(db_path: str) -> int:
    from app.services import tg_chat_context
    return int(tg_chat_context.refresh_all(db_path, dry_run=True)["due"])


def default_passes() -> list[Pass]:
    """The scheduled passes in tick order. Resettle goes before triage: pending rows distort
    the thread sizes triage watermarks on."""
    return [
        Pass("resettle", _run_resettle, _left_resettle),
        Pass("close_idle", _run_close_idle, _left_close_idle),
        Pass("triage", _run_triage, _left_triage),
        Pass("extract", _run_extract, _left_extract),
        Pass("chat_context", _run_chat_context, _left_chat_context),
    ]


# ---------------------------------------------------------------- CLI journal

def run_cli(db_path: str, name: str, fn: Callable[[], Any], *,
            done: Callable[[Any], int]) -> tuple[bool, Any]:
    """Run a manual CLI pass under the same journal. Returns ``(False, None)`` without running
    while a live run of the pass holds it; an exception is journaled and re-raised."""
    run_id = begin_run(db_path, name)
    if run_id is None:
        return False, None
    try:
        res = fn()
    except BaseException as e:
        finish_run(db_path, run_id, "error", error=f"{type(e).__name__}: {e}")
        raise
    status, error = "ok", None
    if isinstance(res, dict) and res.get("skipped"):
        status, error = "skipped", str(res.get("reason") or "skipped")
    finish_run(db_path, run_id, status, done=done(res), error=error)
    return True, res


# ---------------------------------------------------------------- scheduler

class PassScheduler:
    """Daemon thread: every ``tick`` seconds one ``run_tick`` over the passes."""

    def __init__(self, passes: Optional[list[Pass]] = None, *, db_path: str,
                 tick: Optional[float] = None, batch: Optional[int] = None):
        from app.core import settings as _settings
        self.passes = passes if passes is not None else default_passes()
        self.db_path = db_path
        self.tick = tick if tick is not None else _settings.env_int("PASSES_TICK_MINUTES") * 60.0
        self.batch = max(1, batch if batch is not None else _settings.env_int("PASSES_BATCH"))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def step(self) -> list[dict]:
        try:
            return run_tick(self.passes, self.db_path, batch=self.batch)
        except Exception as e:  # noqa: BLE001 - one bad tick must not kill the thread
            logger.warning("passes: tick failed: %s", e, exc_info=True)
            return []

    def _loop(self) -> None:
        while not self._stop.wait(self.tick):
            self.step()

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="passes-scheduler", daemon=True)
        self._thread.start()
        logger.info("Passes: scheduler started (every %.0f min, batch %d: %s)",
                    self.tick / 60, self.batch, ", ".join(p.name for p in self.passes))

    def stop(self) -> None:
        self._stop.set()
