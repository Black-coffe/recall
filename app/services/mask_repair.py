"""Targeted repair of picture descriptions damaged by the old screen-secret masker (mask-repair-other-1129).

Before ``39862638`` the screen-secret masker could turn a lone letter into the mask everywhere
in a text ("Message" -> "Me[mask][mask]age"). In documents, mail attachments and Telegram PDFs
that damage sits in picture descriptions cached already masked in ``doc_picture_cache`` and
echoed into the record text, its blocks and its chunks. Every rebuild path reuses that cache, so
a plain reparse writes the damage back. This pass:

  * selects live records whose text, blocks or chunks carry a mask glued to a letter (the
    ``scripts/list_damaged_frames.py`` rule) and whose pictures have a damaged cache row, or
    whose pictures are all cached already (a run stopped after the new descriptions were stored:
    the record is only rebuilt);
  * re-describes only those pictures with the fixed masker: Claude when the old row was Claude,
    the record's privacy still allows the cloud (``mail_enrich``, a private chat, a private
    record or direction) and every record sharing the picture allows it; the local model
    otherwise or on any doubt;
  * replaces a cache row only after a successful description (the old rows go to a JSON backup
    first), then rebuilds the record through the ``doc_visuals_pass`` write paths: documents by
    ``document_ingest.update_in_place(enrich=False)`` (no Claude card), Telegram rows with the
    caption kept and the chunks re-embedded;
  * names every damaged record it cannot repair and why (the file is gone, the damage is not in
    a picture description, e.g. the mail masker).

It refuses to start while the running app.py records and stops before the next picture or
record when a recording starts. ``--dry-run`` is the same plan stopping before any backend call
and any write; it prints the records, the backend per picture and the cost estimate.

    python -m app.services.mask_repair run --dry-run [--ids 1 2 3]
    python -m app.services.mask_repair run --yes [--ids 1 2 3] [--backup path.json]
"""
from __future__ import annotations

import argparse
import datetime
import json
import logging
import os
import re
import sys
from typing import Callable, Optional

from app.core import settings
from app.db.connection import get_db_connection
from app.services import doc_pictures, doc_vision, video_vision
from app.services import doc_visuals_pass as dvp
from app.services.screen_secrets import MASK

logger = logging.getLogger(__name__)

_IN_WORD_MASK = re.compile(r'\w' + re.escape(MASK) + '|' + re.escape(MASK) + r'\w')
_LIKE_MASK = f'%{MASK}%'
_SCREEN_SPEAKER = 'екран'        # chunks of video frames: repaired by video re-analysis


def has_in_word_mask(text) -> bool:
    """A mask touching a word character: the trace of the old in-word replacement."""
    return bool(text) and bool(_IN_WORD_MASK.search(text))


def app_recording_probe() -> bool:
    return dvp.app_recording_probe()


def _load_env() -> None:
    dvp._load_env()


# ------------------------------------------------------------------ selection

def _damaged_cache(db_path: str) -> dict:
    """{image_hash: old cache row} for every cached description with an in-word mask."""
    out = {}
    with get_db_connection(db_path) as conn:
        for r in conn.execute("SELECT image_hash, description, backend, model, created_at "
                              "FROM doc_picture_cache WHERE description LIKE ?", (_LIKE_MASK,)):
            if has_in_word_mask(r["description"]):
                out[r["image_hash"]] = dict(r)
    return out


def _blocks_damaged(structure_json) -> bool:
    """The trace in the stored blocks, read decoded: in the raw JSON a mask after a line break
    reads as ``\\n[mask]`` and the ``n`` would look like a glued letter."""
    if not structure_json:
        return False
    try:
        blocks = json.loads(structure_json)
    except (TypeError, ValueError):
        return has_in_word_mask(structure_json)
    if not isinstance(blocks, list):
        return False
    return any(isinstance(b, dict) and has_in_word_mask(str(b.get("text") or "")) for b in blocks)


def _damaged_records(db_path: str, ids: Optional[list]) -> list[dict]:
    """Records (deleted ones too) whose text, blocks or non-frame chunks carry the trace."""
    sql = ("SELECT t.id, t.source_type, t.doc_type, t.deleted_at, t.duplicate_of, t.file_path, "
           "t.transcript_text, t.structure_json, t.original_filename, t.source_name, t.mail_enrich, "
           "t.tg_chat_title, t.tg_chat_id FROM transcriptions t "
           "WHERE t.transcript_text LIKE ? OR t.structure_json LIKE ? OR EXISTS ("
           "SELECT 1 FROM chunks c WHERE c.transcription_id = t.id AND c.text LIKE ? "
           "AND (c.speaker IS NULL OR c.speaker != ?)) ORDER BY t.id")
    wanted = {int(i) for i in ids} if ids else None
    out = []
    with get_db_connection(db_path) as conn:
        for r in conn.execute(sql, (_LIKE_MASK, _LIKE_MASK, _LIKE_MASK, _SCREEN_SPEAKER)):
            row = dict(r)
            if wanted is not None and row["id"] not in wanted:
                continue
            chunks = [c[0] for c in conn.execute(
                "SELECT text FROM chunks WHERE transcription_id = ? "
                "AND (speaker IS NULL OR speaker != ?)", (row["id"], _SCREEN_SPEAKER))]
            if (has_in_word_mask(row["transcript_text"]) or _blocks_damaged(row["structure_json"])
                    or any(has_in_word_mask(t) for t in chunks)):
                out.append(row)
    return out


def _record_allows_cloud(db_path: str, row: dict) -> bool:
    """The record's pictures may go to Claude today; any failed check answers no."""
    try:
        if not dvp._allow_claude(db_path, row):
            return False
        from app.services import document_ingest
        try:
            blocks = json.loads(row["structure_json"]) if row["structure_json"] else []
        except (TypeError, ValueError):
            blocks = []
        stored = {"text": row["transcript_text"],
                  "blocks": [b for b in blocks if isinstance(b, dict)] if isinstance(blocks, list) else []}
        chat_id = row["tg_chat_id"] if row["source_type"] == "telegram" else None
        return bool(document_ingest._pictures_claude_ok(stored, db_path=db_path, tid=row["id"],
                                                        category_id=None, chat_id=chat_id))
    except Exception:
        logger.warning("[mask-repair] tx=%s privacy not verified; pictures stay local", row["id"],
                       exc_info=True)
        return False


class _Plan:
    __slots__ = ("row", "record", "damaged", "extra", "pictures")

    def __init__(self, row, record, damaged, extra, pictures):
        self.row, self.record = row, record           # record: a doc_visuals_pass._Record
        self.damaged, self.extra, self.pictures = damaged, extra, pictures


def _plan_record(db_path: str, row: dict, damaged_cache: dict):
    """A ``_Plan``, or the reason the record cannot be repaired here."""
    if row["deleted_at"]:
        return "deleted record"
    if row["duplicate_of"]:
        return f"duplicate of {row['duplicate_of']}: repair the original"
    if row["source_type"] not in ("document", "telegram") or row["doc_type"] not in dvp._DOC_TYPES:
        return (f"damage outside a PDF/PPTX picture description "
                f"(source {row['source_type']}, type {row['doc_type'] or '-'})")
    path = row["file_path"]
    if not path or not os.path.isfile(path):
        return "the original file is gone"
    caption = text_filter = None
    if row["source_type"] == "telegram":
        caption = dvp._split_caption(row["transcript_text"], row["structure_json"])
        if caption is None:
            return "the Telegram caption cannot be told from the stored body"
    else:
        from app.blueprints import documents
        text_filter = documents.reparse_text_filter(db_path, row["id"])
    try:
        found = doc_pictures.extract(path, min_px=settings.env_int("DOC_VISION_MIN_PX"),
                                     max_per_doc=settings.env_int("DOC_VISION_MAX_PER_DOC"),
                                     repeat_pages=settings.env_int("DOC_VISION_REPEAT_PAGES"))
    except Exception as exc:
        logger.warning("[mask-repair] tx=%s pictures not read", row["id"], exc_info=True)
        return f"pictures not readable ({type(exc).__name__})"
    pictures = {}
    for pic in found.get("pictures") or []:
        pictures.setdefault(pic.image_hash, pic)
    damaged = [h for h in pictures if h in damaged_cache]
    cached = doc_vision.cached(db_path, list(pictures))
    extra = [h for h in pictures if h not in cached]
    if not damaged:
        # Every picture cached and none damaged: the new descriptions are stored but the record
        # was not rebuilt (a stopped run, a failed write). Rebuild it from the cache; if the
        # damage is elsewhere, the post-write check names it.
        if not pictures:
            return "the damage is not in a picture description (the file has no pictures)"
        if extra:
            return (f"the damage is not in a cached picture description "
                    f"({len(extra)} pictures never described)")
    fname = row["original_filename"] or row["source_name"] or os.path.basename(path)
    rec = dvp._Record(row, path, fname, _record_allows_cloud(db_path, row), caption, text_filter)
    return _Plan(row, rec, damaged, extra, pictures)


def _build(db_path: str, ids: Optional[list]) -> tuple[dict, list[_Plan], dict]:
    """The report (records, backend per picture, cost, unrepairable), the plans and
    ``{image_hash: chosen backend}``. Reads only."""
    mode = doc_vision._backend_setting()
    claude_ready = mode == "auto" and bool(video_vision.availability("claude")[0])
    damaged_cache = _damaged_cache(db_path)
    plans: list[_Plan] = []
    unrepairable = []
    for row in _damaged_records(db_path, ids):
        try:
            res = _plan_record(db_path, row, damaged_cache)
        except Exception as exc:
            logger.warning("[mask-repair] tx=%s not planned", row["id"], exc_info=True)
            res = f"not planned ({type(exc).__name__})"
        if isinstance(res, str):
            unrepairable.append({"id": row["id"], "source_type": row["source_type"], "reason": res})
        else:
            plans.append(res)

    allows: dict = {}
    for p in plans:
        for h in p.damaged:
            allows.setdefault(h, []).append(p.record.allow)
    backend = {}
    for h, flags in allows.items():
        old = damaged_cache[h]["backend"]
        backend[h] = "claude" if (old == "claude" and claude_ready and all(flags)) else "local"

    extra_seen: set = set()
    extra_claude = extra_local = 0
    records = []
    for p in plans:
        mine = [h for h in p.extra if h not in extra_seen and h not in backend]
        extra_seen.update(mine)
        if p.record.allow and claude_ready:
            extra_claude += len(mine)
        else:
            extra_local += len(mine)
        records.append({"id": p.row["id"], "source_type": p.row["source_type"],
                        "pictures": [{"hash": h, "old": damaged_cache[h]["backend"],
                                      "backend": backend[h]} for h in p.damaged],
                        "new_pictures": len(mine)})
    to_claude = sum(1 for b in backend.values() if b == "claude") + extra_claude
    to_local = sum(1 for b in backend.values() if b == "local") + extra_local
    report = {"records": records, "unrepairable": unrepairable, "to_claude": to_claude,
              "to_local": to_local, "est_cost_usd": doc_vision.estimate_cost(to_claude),
              "damaged_cache_rows": len(damaged_cache),
              "damaged_cache_rows_unused": len(set(damaged_cache) - set(backend)),
              "backend_setting": mode}
    if mode == "off":
        report["error"] = "DOC_VISION_BACKEND=off: pictures cannot be described"
    return report, plans, backend


# ------------------------------------------------------------------ repair

def _default_backup(db_path: str) -> str:
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return os.path.join(os.path.dirname(os.path.abspath(db_path)), "logs",
                        f"mask_repair-{stamp}.json")


def _write_backup(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=1)


def _describe_one(db_path: str, pic, backend: str, text_filter, probe, state: dict):
    """A new masked description of one picture, stored in the cache; ``(None, reason)`` on failure.
    Claude falls back to the local model, as ``doc_vision.describe`` does."""
    job = doc_vision._prepare(pic, text_filter, {"no_ocr": 0})
    if job is None:
        return None, "picture not readable"
    answer, used, model = "", None, None
    if backend == "claude" and job.claude_ok:
        model = doc_vision._claude_model()
        answer, used = doc_vision._call(job, "claude", model), "claude"
    if not answer:
        if dvp._recording(probe):
            return None, "recording"
        if state.get("local_ready") is None:
            state["local_ready"] = bool(video_vision.availability("local")[0])
        if not state["local_ready"]:
            return None, "local model unavailable"
        model = video_vision.VISION_MODEL_LOCAL
        answer, used = doc_vision._call(job, "local", None), "local"
    text = doc_vision._mask(answer, job.secrets).strip()
    if not text:
        return None, f"{used} returned no description"
    doc_vision._store(db_path, [(pic.image_hash, text, used, model)])
    if doc_vision._load_cache(db_path, [pic.image_hash]).get(pic.image_hash) != text:
        return None, "description not stored"
    return used, None


def run(db_path: str, *, dry_run: bool, ids: Optional[list] = None,
        recording_probe: Optional[Callable[[], bool]] = None,
        backup_path: Optional[str] = None) -> dict:
    """Plan (and, unless ``dry_run``, repair) the damaged records. One code path: a dry run stops
    before any backend call and any write. Never raises for one picture's or record's failure."""
    probe = recording_probe or app_recording_probe
    if dvp._recording(probe):
        return {"refused": "recording", "dry_run": dry_run}
    report, plans, backend = _build(db_path, ids)
    report["dry_run"] = dry_run
    if dry_run or report.get("error"):
        return report

    damaged_cache = _damaged_cache(db_path)
    order = list(backend)
    backup = backup_path or _default_backup(db_path)
    _write_backup(backup, [damaged_cache[h] for h in order if h in damaged_cache])
    report.update({"backup": backup, "described": 0, "failed": [], "rewritten": 0,
                   "unchanged": 0, "left": []})

    pic_of: dict = {}
    filter_of: dict = {}
    for p in plans:
        for h in p.damaged:
            pic_of.setdefault(h, p.pictures[h])
            if filter_of.get(h) is None and p.record.text_filter is not None:
                filter_of[h] = p.record.text_filter
    done: set = set()
    state: dict = {}
    for h in order:
        if dvp._recording(probe):
            report["stopped"] = "recording"
            break
        try:
            used, why = _describe_one(db_path, pic_of[h], backend[h], filter_of.get(h), probe, state)
        except Exception as exc:
            logger.warning("[mask-repair] picture %.12s not described", h, exc_info=True)
            used, why = None, f"error ({type(exc).__name__})"
        if why == "recording":
            report["stopped"] = "recording"
            break
        if used is None:
            report["failed"].append({"hash": h, "reason": why})
            continue
        done.add(h)
        report["described"] += 1

    for p in plans:
        tid = p.row["id"]
        if not all(h in done for h in p.damaged):
            report["left"].append({"id": tid, "reason": "a picture was not re-described"})
            continue
        if dvp._recording(probe):
            report["stopped"] = "recording"
            report["left"].append({"id": tid, "reason": "recording started"})
            continue
        try:
            if dvp._write(db_path, p.record, probe):
                report["rewritten"] += 1
            else:
                report["unchanged"] += 1
        except Exception as exc:
            logger.warning("[mask-repair] tx=%s not rewritten", tid, exc_info=True)
            report["left"].append({"id": tid, "reason": f"not rewritten ({type(exc).__name__})"})
            continue
        with get_db_connection(db_path) as conn:
            text, blocks = conn.execute("SELECT transcript_text, structure_json FROM transcriptions "
                                        "WHERE id = ?", (tid,)).fetchone()
            chunks = [c[0] for c in conn.execute(
                "SELECT text FROM chunks WHERE transcription_id = ? "
                "AND (speaker IS NULL OR speaker != ?)", (tid, _SCREEN_SPEAKER))]
        if has_in_word_mask(text) or _blocks_damaged(blocks):
            report["left"].append({"id": tid, "reason": "still damaged after the rebuild"})
        elif any(has_in_word_mask(t) for t in chunks):
            report["left"].append({"id": tid, "reason": "chunks not re-embedded"})
    logger.info("[mask-repair] described=%s failed=%s rewritten=%s left=%s", report["described"],
                len(report["failed"]), report["rewritten"], len(report["left"]))
    return report


# ------------------------------------------------------------------ CLI

def _exit_code(res: dict) -> int:
    if res.get("refused") or res.get("stopped"):
        return 2
    return 1 if res.get("error") else 0


def _print_plan(res: dict) -> None:
    if res.get("refused"):
        print("refused: a recording is active in Recall; nothing was read or written")
        return
    print("record  source     picture       old     new")
    for r in res["records"]:
        for pic in r["pictures"]:
            print(f"{r['id']}  {r['source_type']:<9}  {pic['hash'][:12]}  {pic['old']:<6}  "
                  f"{pic['backend']}")
        if not r["pictures"]:
            print(f"{r['id']}  {r['source_type']:<9}  rebuild from the cache (descriptions already new)")
        if r["new_pictures"]:
            print(f"{r['id']}  {r['source_type']:<9}  +{r['new_pictures']} pictures never described")
    print(f"total: {len(res['records'])} records, {res['to_claude']} pictures to Claude, "
          f"{res['to_local']} to the local model, est. cost ${res['est_cost_usd']:.4f}")
    print(f"damaged cache rows: {res['damaged_cache_rows']} "
          f"(not used by a damaged record: {res['damaged_cache_rows_unused']})")
    print(f"cannot be repaired here: {len(res['unrepairable'])}")
    for u in res["unrepairable"]:
        print(f"{u['id']}  {u['source_type']}: {u['reason']}")
    if res.get("error"):
        print(f"error: {res['error']}")


def _print_result(res: dict) -> None:
    if res.get("refused"):
        _print_plan(res)
        return
    keys = ("described", "rewritten", "unchanged", "failed", "left", "backup", "stopped", "error")
    print(json.dumps({k: res[k] for k in keys if k in res}, ensure_ascii=False))


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.services.mask_repair",
                                description="Repair picture descriptions damaged by the old masker.")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="only list records, backends and cost")
    r.add_argument("--yes", action="store_true", help="repair without asking")
    r.add_argument("--ids", type=int, nargs="+", default=None, help="limit to these records")
    r.add_argument("--backup", default=None, help="JSON file for the replaced cache rows")
    r.add_argument("--db", default="whisper_history.db")
    args = p.parse_args(argv)
    _load_env()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    res = run(args.db, dry_run=True, ids=args.ids)       # the plan and cost, also before --yes
    _print_plan(res)
    if args.dry_run or _exit_code(res):
        return _exit_code(res)
    if not args.yes:
        if not sys.stdin.isatty():
            print("refused: no terminal to confirm on; rerun with --yes")
            return 1
        if input("Type yes to repair these records: ").strip().lower() != "yes":
            print("cancelled: nothing written")
            return 1
    res = run(args.db, dry_run=False, ids=args.ids, backup_path=args.backup)
    _print_result(res)
    return _exit_code(res)


if __name__ == "__main__":
    sys.exit(main())
