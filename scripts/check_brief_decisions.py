"""Defect card docs/defects/telegram-actions-as-text-wall.md: owner decisions are not a text wall.

Usage: check_brief_decisions.py <pipes_cards.py> - loads the file as the cards module and renders a
Monday digest (tasks this week and overdue, the same task also stuck, dropped ones) plus the daily
task batch, with the per-item buttons the pipe asks for. Fails (exit 1) when:

- the message numbers items for a button grid: ``render`` filled ``buttons`` / ``proposals`` with item
  ids, or the text carries ``<b>N.</b>`` item numbers ("numbered button grid");
- one task appears in two sections of the brief ("repeat the same item in two sections").

Each task has a unique name, so a repeat is a count of that name in the text.
"""
from __future__ import annotations

import importlib.util
import os
import re
import sqlite3
import sys
import tempfile
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

PUBLIC = "https://home-pc.example.ts.net"
TODAY = date(2026, 10, 19)


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"cards_under_check_{abs(hash(path))}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _db(tmp: str) -> str:
    from app.db.migrations import init_database
    path = os.path.join(tmp, "decisions.db")
    init_database(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO categories (id, name, name_norm, parent_id) "
                 "VALUES (901, 'Перевірка', 'перевірка', NULL)")
    for i in range(1, 4):
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id) "
                     "VALUES (?, 'recording', ?, 901)", (i, f"Зустріч {i}"))
    for iid in range(101, 110):
        conn.execute("INSERT INTO action_items (id, transcription_id, task) VALUES (?, ?, ?)",
                     (iid, 1 + iid % 3, f"Задача-{iid}"))
    conn.commit()
    conn.close()
    return path


def _task(iid: int, due: str | None = None) -> dict:
    return {"id": iid, "task": f"Задача-{iid}", "transcription_id": 1 + iid % 3,
            "due_date": due, "owner": "Олег", "meeting": f"Зустріч {1 + iid % 3}"}


def _data() -> dict:
    return {
        "weekly_digest": {
            "overdue": [_task(101, "2026-10-10"), _task(102, "2026-10-12")],
            "this_week": [_task(103, "2026-10-21")],
            "no_date": [_task(104)],
            "stuck": [_task(101, "2026-10-10"), _task(105)],     # 101 is overdue AND stuck
            "dropped": [dict(_task(106), meeting_date="2026-10-01")],
        },
        "task_proposals": {
            "day": TODAY.isoformat(), "total": 3, "kinds": {"proposal": 3}, "queued": 0,
            "hidden": 0, "expired": 0,
            "items": [dict(_task(iid), for_whom="owner", importance=2) for iid in (107, 108, 109)],
        },
    }


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else ROOT / "app" / "services" / "pipes_cards.py"
    os.environ["RECALL_PUBLIC_URL"] = PUBLIC
    import logging
    logging.disable(logging.CRITICAL)
    mod = _load(target)
    if not hasattr(mod, "render"):
        # A pipe module (app/services/pipes.py) renders through the cards module it imports:
        # check those cards, the ones a brief from this pipe is actually built with.
        cards = getattr(mod, "pipes_cards", None)
        if cards is None or not hasattr(cards, "render"):
            print(f"{target}: neither the module nor its pipes_cards has render() - nothing to check")
            return 1
        mod = cards
    buttons: list = []
    proposals: list = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        kw = {"db_path": _db(tmp), "today": TODAY, "words": [], "base_url": PUBLIC,
              "buttons": buttons, "undo_items": [], "proposals": proposals}
        deck = {"address": {"ok": True, "url": PUBLIC + "/tg/app"}}
        for extra in ({"deck": deck}, {}):   # older modules lack the deck argument
            try:
                text, _ = mod.render("Звід", _data(), **kw, **extra)
                break
            except TypeError:
                buttons.clear()
                proposals.clear()
                continue
        else:
            print(f"{target}: render() accepts none of the known argument sets")
            return 1
    bad = False
    numbers = re.findall(r"<b>\d+\.</b>", text)
    if buttons or proposals or numbers:
        print(f"{target}: decisions as a numbered button grid - {len(buttons) + len(proposals)} item "
              f"ids for buttons, {len(numbers)} numbered lines")
        bad = True
    for iid in range(101, 110):
        n = text.count(f"Задача-{iid}")
        if n > 1:
            print(f"{target}: task Задача-{iid} repeated in {n} sections of one brief")
            bad = True
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
