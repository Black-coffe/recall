"""Defect card docs/defects/brief-link-localhost.md: briefing links must open from a phone.

Usage: check_brief_links.py <pipes_cards.py | pipes.py> - loads the file as the cards module (a pipe
module is followed into the ``pipes_cards`` it renders with), sets
``RECALL_PUBLIC_URL`` (the address visible from a phone) and ``RECALL_API_URL=http://127.0.0.1:5050``,
renders a briefing with every link family (the ``/tasks`` link under the task counts, question, topic,
correction, and the Open button's ``web_app`` URL) and fails (exit 1) if any link to Recall points
anywhere but the public address.

The base is taken the way the pipe takes it: the module's ``link_base()``; a module without it behaves like the
pipe before K5-03, i.e. ``RECALL_API_URL``. Telegram links (``https://t.me/``) are not Recall and are not checked.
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


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"cards_under_check_{abs(hash(path))}", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _db(tmp: str) -> str:
    from app.db.migrations import init_database
    path = os.path.join(tmp, "links.db")
    init_database(path)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO categories (id, name, name_norm, parent_id) "
                 "VALUES (901, 'Перевірка', 'перевірка', NULL)")
    for i in range(1, 9):
        conn.execute("INSERT INTO transcriptions (id, source_type, source_name, category_id) "
                     "VALUES (?, 'recording', ?, 901)", (i, f"Зустріч {i}"))
        conn.execute("INSERT INTO action_items (id, transcription_id, task) VALUES (?, ?, ?)",
                     (100 + i, i, f"Задача {i}"))
    conn.commit()
    conn.close()
    return path


def _data() -> dict:
    tasks = [{"id": 100 + i, "task": f"Задача {i}", "transcription_id": i,
              "due_date": "2026-10-20"} for i in range(1, 8)]
    return {
        "weekly_digest": {
            "this_week": tasks, "overdue": [], "no_date": [],
            "dropped": [{"id": 108, "task": "Задача 8", "meeting_date": "2026-10-01"}],
            "stale_topics": [{"id": 5, "canonical_name": "Тема", "days_silent": 40}],
            "corrections": [{"target_type": "transcription", "target_id": 2,
                             "target_name": "Зустріч 2", "body": "насправді інакше"}],
        },
        "open_questions": {"questions": [
            {"transcription_id": 3, "question": "Коли?", "silence_h": 30,
             "link": "https://t.me/c/1/2"}]},
    }


def main(argv: list[str]) -> int:
    target = Path(argv[1]) if len(argv) > 1 else ROOT / "app" / "services" / "pipes_cards.py"
    os.environ["RECALL_PUBLIC_URL"] = PUBLIC
    os.environ["RECALL_API_URL"] = "http://127.0.0.1:5050"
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
    base = mod.link_base() if hasattr(mod, "link_base") else os.environ["RECALL_API_URL"]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        kw = {"db_path": _db(tmp), "today": date(2026, 10, 19), "words": []}
        deck = {"address": {"ok": True, "url": PUBLIC + "/tg/app"}}
        for extra in ({"deck": deck}, {}, {"base_url": base}):   # older modules lack the newer args
            try:
                text, _ = mod.render("Звід", _data(), **kw, **extra)
                break
            except TypeError:
                continue
        else:
            print(f"{target}: render() accepts none of the known argument sets")
            return 1
    button = ((deck.get("keyboard") or {}).get("inline_keyboard") or [[{}]])[0][0].get("web_app")
    hrefs = re.findall(r'href="([^"]+)"', text)
    bad = [h for h in hrefs if not h.startswith("https://t.me/") and not h.startswith(PUBLIC + "/")]
    if not hrefs:
        print(f"{target}: the briefing has no links at all")
        return 1
    for h in bad:
        print(f"{target}: link will not open from a phone - {h}")
    if button and not button.get("url", "").startswith(PUBLIC + "/"):
        print(f"{target}: the Open button will not open from a phone - {button.get('url')}")
        bad.append(button.get("url"))
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
