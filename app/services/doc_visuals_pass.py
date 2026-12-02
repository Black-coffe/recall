"""One-off pass: tables and picture descriptions for PDF/PPTX already in the archive (doc-visuals C8).

Walks every live, non-duplicate PDF/PPTX record (``document`` rows and Telegram document
messages), counts its pictures against the picture cache, and, after the owner's yes, rewrites
the record through the same functions ingest uses:

  * ``document`` rows: ``document_ingest.update_in_place(enrich=False, ...)`` (no Claude card, no
    summary, no tasks; chunks rebuilt by the embed-only path), with the text filter a re-read uses;
  * Telegram rows: ``telegram.parse_doc_media``, the caption kept in front of the new body, then
    re-indexed in this process as the Telegram photo OCR pass does.

``allow_claude`` is ``mail_enrich != 0`` and, for a Telegram row, a chat that is not private
(``telegram.pictures_allow_claude``). The recording state comes from the running
``app.py`` (``GET /api/recordings/active``): the pass refuses to start during a recording and
stops before the next record when one starts; the same probe guards the local vision model.

    python -m app.services.doc_visuals_pass run --dry-run [--limit N] [--kind document|telegram|all]
    python -m app.services.doc_visuals_pass run --yes

``--dry-run`` is the same ``run`` stopping before any backend call and any write. A second run
right after changes nothing: described pictures are in the cache, and an unchanged text is not
written. Pictures left pending are picked up by the next run.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import Callable, Optional

from app.core import settings
from app.db.connection import get_db_connection

logger = logging.getLogger(__name__)

_KINDS = {"document": ("document",), "telegram": ("telegram",), "all": ("document", "telegram")}
_DOC_TYPES = ("pdf", "pptx")


def app_recording_probe() -> bool:
    """True while the running app.py records. Nothing listening = no app, so no recording;
    any other failure or an unexpected answer counts as a recording."""
    import httpx
    base = (settings.env("RECALL_API_URL") or "http://127.0.0.1:5050").rstrip("/")
    try:
        resp = httpx.get(f"{base}/api/recordings/active", timeout=5.0,
                         headers={"X-Recall-Lang": "en"})
    except httpx.ConnectError:
        return False
    except Exception:
        logger.warning("[doc-visuals-pass] recording state unknown; treated as a recording",
                       exc_info=True)
        return True
    try:
        body = resp.json() if resp.status_code == 200 else None
    except Exception:
        logger.debug("[doc-visuals-pass] recording state answer is not JSON", exc_info=True)
        body = None
    if not isinstance(body, dict) or "active" not in body:
        logger.warning("[doc-visuals-pass] recording state answer %s; treated as a recording",
                       resp.status_code)
        return True
    return bool(body["active"])


def _recording(probe: Callable[[], bool]) -> bool:
    try:
        return bool(probe())
    except Exception:
        logger.warning("[doc-visuals-pass] recording probe failed; treated as a recording",
                       exc_info=True)
        return True


def _collapse(text: str) -> str:
    return " ".join((text or "").split())


def _split_caption(text: Optional[str], structure_json: Optional[str]) -> Optional[str]:
    """The caption of a Telegram document row: the text in front of the stored body.

    The body is told by the stored blocks; ``""`` = no caption, ``None`` = cannot be told."""
    try:
        blocks = json.loads(structure_json) if structure_json else None
    except (TypeError, ValueError):
        return None
    if not isinstance(blocks, list):
        return None
    body = _collapse("\n\n".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict)))
    if not body:
        return None
    text = text or ""
    if _collapse(text) == body:
        return ""
    i = text.find("\n\n")
    while i != -1:
        if _collapse(text[i:]) == body:
            return text[:i].strip()
        i = text.find("\n\n", i + 1)
    return None


def _tg_text(caption: str, parsed: dict) -> str:
    body = (parsed.get("text") or "").strip()
    return f"{caption}\n\n{body}".strip() if caption else body


def _select(db_path: str, kind: str, limit: Optional[int]) -> list[dict]:
    types = _KINDS[kind]
    sql = ("SELECT id, source_type, file_path, transcript_text, structure_json, original_filename, "
           "source_name, mail_enrich, tg_chat_title, tg_chat_id FROM transcriptions "
           "WHERE deleted_at IS NULL AND duplicate_of IS NULL "
           f"AND source_type IN ({','.join('?' * len(types))}) "
           f"AND doc_type IN ({','.join('?' * len(_DOC_TYPES))}) ORDER BY id")
    with get_db_connection(db_path) as conn:
        rows = [dict(r) for r in conn.execute(sql, (*types, *_DOC_TYPES))]
    return rows[:int(limit)] if limit else rows


def _allow_claude(db_path: str, row: dict) -> bool:
    """A record's pictures may go to Claude: no "no Claude" mark, and for a Telegram row a chat
    that is not private (tg-private-pictures-local)."""
    if row["mail_enrich"] == 0:
        return False
    if row["source_type"] == "telegram":
        from app.blueprints import telegram
        return telegram.pictures_allow_claude(db_path, row["tg_chat_id"])
    return True


class _Record:
    __slots__ = ("row", "path", "fname", "allow", "caption", "text_filter", "misses", "parsed",
                 "text")

    def __init__(self, row, path, fname, allow, caption, text_filter):
        self.row, self.path, self.fname, self.allow = row, path, fname, allow
        self.caption, self.text_filter = caption, text_filter
        self.misses: list[str] = []
        self.parsed: Optional[dict] = None
        self.text: Optional[str] = None


def _compose(db_path: str, rec: _Record, probe) -> None:
    """The record's new text through the ingest functions. Called only when every picture is
    in the cache (or descriptions are off), so no backend is reached and nothing is written."""
    from app.services import document_ingest, document_parser
    if rec.row["source_type"] == "telegram":
        from app.blueprints import telegram
        rec.parsed = telegram.parse_doc_media(rec.path, db_path=db_path, allow_claude=rec.allow,
                                              recording_probe=probe, chat_id=rec.row["tg_chat_id"],
                                              tid=rec.row["id"])
        rec.text = _tg_text(rec.caption, rec.parsed)
        return
    parsed = document_parser.parse_document(rec.path, filename=rec.fname)
    if rec.text_filter is not None:
        document_ingest._apply_filter(parsed, rec.text_filter)
    document_ingest.describe_visuals(parsed, rec.path, db_path=db_path, allow_claude=rec.allow,
                                     text_filter=rec.text_filter, recording_probe=probe,
                                     tid=rec.row["id"])
    rec.parsed, rec.text = parsed, parsed["text"]


def _plan(db_path: str, row: dict, stats: dict, seen: set, mode: str, claude_ready: bool,
          probe) -> Optional[_Record]:
    """Count one record; ``None`` = nothing to do for it."""
    from app.services import doc_pictures, doc_vision
    path = row["file_path"]
    if not path or not os.path.isfile(path):
        stats["file_missing"] += 1
        return None
    caption = None
    text_filter = None
    if row["source_type"] == "telegram":
        caption = _split_caption(row["transcript_text"], row["structure_json"])
        if caption is None:
            stats["caption_unknown"] += 1
            return None
    else:
        from app.blueprints import documents
        text_filter = documents.reparse_text_filter(db_path, row["id"])
    fname = row["original_filename"] or row["source_name"] or os.path.basename(path)
    rec = _Record(row, path, fname, _allow_claude(db_path, row), caption, text_filter)

    found = doc_pictures.extract(path, min_px=settings.env_int("DOC_VISION_MIN_PX"),
                                 max_per_doc=settings.env_int("DOC_VISION_MAX_PER_DOC"),
                                 repeat_pages=settings.env_int("DOC_VISION_REPEAT_PAGES"))
    for key in ("found", "small", "repeated", "over_budget"):
        stats[key] += int((found.get("stats") or {}).get(key) or 0)
    hashes = list(dict.fromkeys(p.image_hash for p in found.get("pictures") or []))
    hit = doc_vision.cached(db_path, hashes)
    stats["cached"] += len(hit)
    if mode != "off":
        for h in hashes:
            if h in hit:
                continue
            rec.misses.append(h)        # a miss for this record even when an earlier one counted it
            if h in seen:
                continue
            seen.add(h)
            if rec.allow and mode == "auto" and claude_ready:
                stats["to_claude"] += 1
            else:
                stats["to_local"] += 1
    if not rec.misses:
        _compose(db_path, rec, probe)
        if rec.text == row["transcript_text"]:
            return None
    stats["to_rewrite"] += 1
    return rec


def _reindex_telegram(db_path: str, tid: int) -> bool:
    """Chunks and graph in this process, as the Telegram photo OCR pass does."""
    from app.blueprints import telegram
    from app.services import embeddings
    ok = False
    try:
        res = embeddings.chunk_and_embed_transcription(db_path, tid, force=True) or {}
        ok = res.get("status") == "embedded"
        if not ok:
            logger.warning("[doc-visuals-pass] tx=%s not re-indexed: %s", tid, res)
    except Exception:
        logger.warning("[doc-visuals-pass] tx=%s not re-indexed", tid, exc_info=True)
    telegram._link_entities(db_path, tid)
    return ok


def _write(db_path: str, rec: _Record, probe) -> bool:
    """Rewrite one record; True when its text changed."""
    from app.services import document_ingest
    tid = rec.row["id"]
    if rec.row["source_type"] == "document":
        res = document_ingest.update_in_place(
            db_path, tid, rec.path, filename=rec.fname, enrich=False, visual_claude=rec.allow,
            text_filter=rec.text_filter, recording_probe=probe)
        if res["status"] not in ("updated", "unchanged"):
            raise RuntimeError(f"update_in_place returned {res['status']}")
        return res["status"] == "updated"
    if rec.parsed is None:
        from app.blueprints import telegram
        rec.parsed = telegram.parse_doc_media(rec.path, db_path=db_path, allow_claude=rec.allow,
                                              recording_probe=probe, chat_id=rec.row["tg_chat_id"],
                                              tid=rec.row["id"])
        rec.text = _tg_text(rec.caption, rec.parsed)
    if rec.text == rec.row["transcript_text"]:
        return False
    from app.blueprints import telegram
    prov = {"chat_title": rec.row["tg_chat_title"], "chat_id": rec.row["tg_chat_id"]}
    blocks = rec.parsed.get("blocks")
    with get_db_connection(db_path) as conn:
        conn.execute(
            "UPDATE transcriptions SET transcript_text = ?, source_name = ?, structure_json = ?, "
            "embedded_at = NULL WHERE id = ?",
            (rec.text, telegram._source_name(prov, rec.text, "document"),
             json.dumps(blocks, ensure_ascii=False) if blocks else None, tid))
        conn.commit()
    _reindex_telegram(db_path, tid)
    return True


def run(db_path: str, *, dry_run: bool, limit: Optional[int] = None, kind: str = "all",
        recording_probe: Optional[Callable[[], bool]] = None) -> dict:
    """Count (and, unless ``dry_run``, rewrite) the PDF/PPTX records. One code path: a dry run
    stops before any backend call and any write. Never raises for one record's failure."""
    probe = recording_probe or app_recording_probe
    if kind not in _KINDS:
        return {"error": f"unknown kind {kind!r}", "dry_run": dry_run}
    if _recording(probe):
        return {"refused": "recording", "dry_run": dry_run}
    from app.services import doc_vision, video_vision
    stats = {"documents": 0, "file_missing": 0, "caption_unknown": 0, "found": 0, "small": 0,
             "repeated": 0, "over_budget": 0, "cached": 0, "to_claude": 0, "to_local": 0,
             "est_cost_usd": 0.0, "to_rewrite": 0, "errors": 0, "dry_run": dry_run}
    rows = _select(db_path, kind, limit)
    stats["documents"] = len(rows)
    mode = doc_vision._backend_setting()
    claude_ready = mode == "auto" and bool(video_vision.availability("claude")[0])

    plans: list[_Record] = []
    seen: set = set()
    tg_present = 0
    for row in rows:
        if row["source_type"] == "telegram" and row["file_path"] and os.path.isfile(row["file_path"]):
            tg_present += 1
        try:
            rec = _plan(db_path, row, stats, seen, mode, claude_ready, probe)
        except Exception:
            stats["errors"] += 1
            logger.warning("[doc-visuals-pass] tx=%s not counted", row["id"], exc_info=True)
            continue
        if rec is not None:
            plans.append(rec)
    stats["est_cost_usd"] = doc_vision.estimate_cost(stats["to_claude"])
    if tg_present and stats["caption_unknown"] == tg_present:
        stats["error"] = ("no Telegram caption can be told from its document body; "
                          "nothing rewritten")
        return stats
    if dry_run:
        return stats

    stats.update({"described": 0, "pending": 0, "rewritten": 0})
    tallied: set = set()
    for rec in plans:
        if _recording(probe):
            stats["stopped"] = "recording"
            logger.info("[doc-visuals-pass] recording started: stopped before tx=%s", rec.row["id"])
            break
        try:
            if _write(db_path, rec, probe):
                stats["rewritten"] += 1
        except Exception:
            stats["errors"] += 1
            logger.warning("[doc-visuals-pass] tx=%s not rewritten", rec.row["id"], exc_info=True)
        mine = [h for h in rec.misses if h not in tallied]   # a shared picture is tallied once
        tallied.update(mine)
        done = doc_vision.cached(db_path, mine)
        stats["described"] += len(done)
        stats["pending"] += len(mine) - len(done)
    logger.info("[doc-visuals-pass] %s", stats)
    return stats


def _exit_code(res: dict) -> int:
    if res.get("refused") or res.get("stopped"):
        return 2
    return 1 if res.get("error") else 0


def _summary(res: dict) -> str:
    if res.get("refused"):
        return "refused: a recording is active in Recall; nothing was read or written"
    return json.dumps(res, ensure_ascii=False)


def _load_env() -> None:
    """The CLI starts outside app.py, which is what loads .env (model, keys, embedding epoch)."""
    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), ".env"))
    except ImportError:
        logger.debug("python-dotenv not installed; .env not loaded")


def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m app.services.doc_visuals_pass",
                                description="Tables and picture descriptions for PDF/PPTX in the archive.")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--dry-run", action="store_true", help="only count pictures and cost")
    r.add_argument("--yes", action="store_true", help="rewrite without asking")
    r.add_argument("--limit", type=int, default=None)
    r.add_argument("--kind", choices=tuple(_KINDS), default="all")
    r.add_argument("--db", default="whisper_history.db")
    args = p.parse_args(argv)
    _load_env()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if args.dry_run or not args.yes:
        res = run(args.db, dry_run=True, limit=args.limit, kind=args.kind)
        print(_summary(res))
        if args.dry_run or _exit_code(res):
            return _exit_code(res)
        if not sys.stdin.isatty():
            print("refused: no terminal to confirm on; rerun with --yes")
            return 1
        if input("Type yes to rewrite these records: ").strip().lower() != "yes":
            print("cancelled: nothing written")
            return 1
    res = run(args.db, dry_run=False, limit=args.limit, kind=args.kind)
    print(_summary(res))
    return _exit_code(res)


if __name__ == "__main__":
    sys.exit(main())
