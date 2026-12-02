"""Document ingest service: one persistence path for uploads, folder import and mail attachments.

Flask-free: every function takes ``db_path`` explicitly, so it works from request handlers,
background workers and the mail sync alike.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Callable, Optional

from app import state
from app.core import settings
from app.core.i18n import tr
from app.db.connection import get_db_connection
from app.services import doc_pictures, doc_vision, document_parser, privacy, text_polishing

logger = logging.getLogger(__name__)

# ============================================================
# Table description (Phase 16C)
# ============================================================

def table_preview(md: str, max_lines: int = 30) -> str:
    """A markdown table sample (header + first rows) for a Claude description."""
    lines = (md or "").splitlines()
    out = "\n".join(lines[:max_lines])
    if len(lines) > max_lines:
        out += f"\n… (ще {len(lines) - max_lines} рядків)"
    return out


# A cell that names a secret. Long stems match inside any word form (Passwords, user_password,
# access_token, client_secret, the ru/uk plurals); short words (pass, pwd, pin, key and the uk/ru ones)
# match as a whole word anywhere in the cell, plural and joined forms included (Card PIN, SSH key,
# PIN-code, PrivateKey, AccessKey, API keys, PINs), so "Compass", "Spinning", "Keyboard",
# "Pinterest" or "Turnkey" are not taken. "Key metrics" is over-masked.
_SECRET_STEM = re.compile(r"(?i)passw|passwd|парол|token|токен|secret|секрет|credential")
_SECRET_SHORT = re.compile(
    r"(?i)(?<![^\W_])(pass(es)?|pwds?|pins?|pin[-_ ]?codes?|pincodes?|keys?|"
    r"(api|access|private|auth|secret|ssh)[-_ ]?keys?|ключ[иіа]?|"
    r"пін[-_ ]?код[иі]?|пин[-_ ]?код[ыи]?|пін|пин)(?![^\W_])")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")


def _names_secret(cell: str) -> bool:
    c = cell.strip()
    return bool(c) and bool(_SECRET_STEM.search(c) or _SECRET_SHORT.search(c))


def _mask_preview(md: str) -> str:
    """Mask secrets in a markdown sheet preview before it leaves the machine (tabular-secret-mask).

    A cell that names a secret, in any row (a header under a title row included), masks the cell
    to its right in that row (a label-value pair) and its column in every later row; then the
    whole preview passes the shared text mask (mail_parse.mask). Over-masking a label is accepted:
    only the copy sent to Claude is masked."""
    from app.services import mail_parse, screen_secrets

    lines = (md or "").split("\n")
    secret_cols: set[int] = set()
    for i, ln in enumerate(lines):
        if not ln.lstrip().startswith("|"):
            continue
        cells = _CELL_SPLIT.split(ln.strip().strip("|"))
        if all(set(c.strip()) <= set("-: ") for c in cells):
            continue
        named = {j for j, c in enumerate(cells) if _names_secret(c)}
        # no exemptions: a cell under a secret column is masked whatever it says (Password1, or a
        # second label of a label-value sheet), and every secret-naming cell masks its right neighbour
        mask_here = set(secret_cols) | {j + 1 for j in named}
        if mask_here:
            cells = [f" {screen_secrets.MASK} " if j in mask_here and c.strip() else c
                     for j, c in enumerate(cells)]
            lines[i] = "|" + "|".join(cells) + "|"
        secret_cols |= named
    return mail_parse.mask("\n".join(lines))


def describe_tabular(parsed: dict, *, db_path: str, category_id=None, chat_id=None,
                     tid=None) -> int:
    """Phase 16C: for xlsx/csv mix an NL description of each sheet (Claude) into the text
    of the block - so the table becomes semantically findable. Mutates parsed (blocks + text).
    Optional: without ANTHROPIC_API_KEY or on error - only the tables remain.
    privacy-whole-1128: nothing is sent when the record ``tid`` is private, the document goes to a
    private direction ``category_id`` or comes from a chat ``chat_id`` filed under one, or its text
    has a stop word; a failed check sends nothing either.
    Returns the number of sheets for which a description was generated."""
    blocks = parsed.get("blocks")
    if not blocks or parsed.get("doc_type") not in ("xlsx", "csv"):
        return 0
    if not text_polishing.is_available():
        return 0
    try:
        texts = [parsed.get("text")] + [b.get("text") for b in blocks] + [b.get("section") for b in blocks]
        if privacy.cloud_blocked(db_path, tid=tid, category_id=category_id, chat_id=chat_id,
                                 texts=texts):
            logger.info("describe_sheets skipped: the document is private")
            return 0
    except privacy.PrivacyError:
        logger.warning("describe_sheets skipped: privacy not verified")
        return 0
    from app.services import mail_parse
    try:
        sheets = [{
            "name": mail_parse.mask(b.get("section") or f"Аркуш {b.get('page')}"),
            "rows": b.get("rows"), "cols": b.get("cols"),
            # masked: the preview goes to Claude (tabular-secret-mask)
            "preview": _mask_preview(table_preview(b.get("text", ""))),
        } for b in blocks]
        descs = text_polishing.describe_sheets(sheets).get("descriptions") or []
    except Exception as e:
        logger.warning("describe_sheets failed (continuing with the tables): %s", e)
        return 0

    described = 0
    for b, d in zip(blocks, descs):
        d = (d or "").strip()
        if not d:
            continue
        name = b.get("section")
        head = f"[Опис таблиці «{name}»]" if name else "[Опис таблиці]"
        b["description"] = d
        b["text"] = f"{head}\n{d}\n\n{b['text']}"
        described += 1
    if described:
        parsed["text"] = "\n\n".join(b["text"] for b in blocks)
    return described


# ============================================================
# Picture descriptions (doc-visuals C6)
# ============================================================

_VISUAL_EXTS = (".pdf", ".pptx")


def _picture_label(pic, ext: str, text_filter: Optional[Callable[[str], str]] = None) -> str:
    """The slide title / first page line, through the screen-secrets text mask and the caller's
    ``text_filter`` (the masks its block passed); a title the filter drops falls back to the number."""
    title = (getattr(pic, "title", "") or "").strip()
    if title:
        title = (doc_vision._apply_filter(doc_vision._mask(title, []), text_filter) or "").strip()
    if title:
        return title
    return f"{'слайд' if ext == '.pptx' else 'сторінка'} {pic.page}"


def _pictures_claude_ok(parsed: dict, *, db_path: str, tid, category_id, chat_id) -> bool:
    """May a document's pictures (with its title and nearby text) go to Claude? No when the record
    ``tid`` is private, ``category_id`` is a private direction, the chat ``chat_id`` is filed under
    one, the text has a stop word, or the check fails (privacy-whole-1128)."""
    texts = [parsed.get("text")] + [b.get("text") for b in (parsed.get("blocks") or [])]
    try:
        if privacy.cloud_blocked(db_path, tid=tid, category_id=category_id, chat_id=chat_id,
                                 texts=texts):
            logger.info("doc pictures stay local: the document is private")
            return False
    except privacy.PrivacyError:
        logger.warning("doc pictures stay local: privacy not verified")
        return False
    return True


def describe_visuals(parsed: dict, path: str, *, db_path: str, allow_claude: bool,
                     text_filter: Optional[Callable[[str], str]] = None,
                     recording_probe: Optional[Callable[[], bool]] = None,
                     tid=None, category_id=None, chat_id=None) -> dict:
    """Describe the pictures of a PDF/PPTX and append each description to its page's block.

    Mutates ``parsed`` (blocks + text; the content hash is left as it was, so the same file
    hashes the same whether its pictures were described or left pending). Claude only when
    ``allow_claude`` and the document is not private (``tid`` / ``category_id`` / ``chat_id`` as in
    ``describe_tabular``); ``text_filter`` is handed to ``doc_vision``. Never raises.
    Returns the merged stats of ``doc_pictures.extract`` and ``doc_vision.describe``."""
    stats: dict = {}
    ext = os.path.splitext(str(path))[1].lower()
    if ext not in _VISUAL_EXTS:
        return stats
    if allow_claude:
        allow_claude = _pictures_claude_ok(parsed, db_path=db_path, tid=tid,
                                           category_id=category_id, chat_id=chat_id)
    try:
        found = doc_pictures.extract(
            path, min_px=settings.env_int("DOC_VISION_MIN_PX"),
            max_per_doc=settings.env_int("DOC_VISION_MAX_PER_DOC"),
            repeat_pages=settings.env_int("DOC_VISION_REPEAT_PAGES"))
        pictures = found.get("pictures") or []
        stats.update(found.get("stats") or {})
        if not pictures:
            return stats
        res = doc_vision.describe(pictures, db_path=db_path, allow_claude=allow_claude,
                                  text_filter=text_filter, recording_probe=recording_probe)
        stats.update(res.get("stats") or {})
        descriptions = res.get("descriptions") or {}
        # work on copies: a failure half-way leaves ``parsed`` as it was
        blocks = [dict(b) for b in (parsed.get("blocks") or [])]
        appended = 0
        for pic in pictures:
            desc = (descriptions.get(pic.image_hash) or "").strip()
            if not desc:
                continue
            addition = f"[зображення: {_picture_label(pic, ext, text_filter)}]\n{desc}"
            target = None
            for b in blocks:
                if b.get("page") == pic.page:
                    target = b
            if target is None:
                # a page without text has no block of its own: give it one, in page order
                target = {"text": "", "page": pic.page, "section": None}
                pos = next((i for i, b in enumerate(blocks)
                            if isinstance(b.get("page"), int) and b["page"] > pic.page), len(blocks))
                blocks.insert(pos, target)
            target["text"] = f"{target['text']}\n\n{addition}" if target.get("text") else addition
            appended += 1
        if appended:
            parsed["blocks"] = blocks
            parsed["text"] = "\n\n".join(b["text"] for b in blocks if b.get("text"))
            parsed["char_count"] = len(parsed["text"])
        stats["appended"] = appended
    except Exception:
        logger.warning("[ingest] picture descriptions skipped for '%s'", os.path.basename(str(path)),
                       exc_info=True)
        return stats
    logger.info("[ingest] pictures of '%s': %s", os.path.basename(str(path)), stats)
    return stats


# ============================================================
# Shared helpers (upload / reparse / import)
# ============================================================

def structure_json(parsed: dict):
    blocks = parsed.get("blocks")
    return json.dumps(blocks, ensure_ascii=False) if blocks else None


def find_duplicate(db_path: str, content_hash: str):
    """An existing document with the same content_hash (dedup, 16E). None if there is none."""
    if not content_hash:
        return None
    with get_db_connection(db_path) as conn:
        # T4.6: a soft-deleted one does not count as a duplicate - otherwise re-uploading
        # the same file after delete would be "blocked" forever by a duplicate
        # the user cannot see at all (the undo window has not expired yet).
        row = conn.execute(
            "SELECT id, source_name FROM transcriptions "
            "WHERE content_hash = ? AND source_type = 'document' AND deleted_at IS NULL "
            "ORDER BY id LIMIT 1",
            (content_hash,),
        ).fetchone()
    return dict(row) if row else None


def persist_document(db_path: str, *, source_name: str, filepath: str, parsed: dict,
                      category_id, parse_time: float,
                      title: str | None = None, description: str | None = None) -> int:
    """INSERT a document into transcriptions. Returns transcription_id.
    Shared by upload and folder-import (does not depend on the request context).
    `title`/`description` are already normalized by the caller (editable-title-description-02)."""
    parsed_at = datetime.now().isoformat(timespec='seconds')
    with get_db_connection(db_path) as conn:
        c = conn.cursor()
        c.execute(
            '''INSERT INTO transcriptions
               (source_type, source_name, file_path, transcript_text, language,
                model_used, processing_time, segments, category_id,
                doc_type, original_filename, page_count, byte_size, content_hash,
                parsed_at, parser_version, structure_json, title, description)
               VALUES ('document', ?, ?, ?, NULL, NULL, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (
                source_name, filepath, parsed["text"], parse_time, category_id,
                parsed["doc_type"], source_name, parsed.get("page_count"),
                parsed.get("byte_size"), parsed.get("content_hash"),
                parsed_at, parsed.get("parser_version"), structure_json(parsed),
                title, description,
            ),
        )
        tid = c.lastrowid
        conn.commit()
    return tid


def submit_enrichment(transcription_id: int, db_path: str, force: bool = False) -> str:
    """Queue the SAME background enrichment job as for audio (chunk+embed +
    Claude card). db_path is passed explicitly - so it works outside the request context
    too (the folder-import worker). force=True - for reparse (the text changed → re-embed)."""
    try:
        from app.services import enrichment
        if not (enrichment.any_available() and state.job_queue is not None):
            return "unavailable"
        ch = f"enrich_{transcription_id}"

        def _job(job, _tid=transcription_id, _db=db_path, _c=ch, _force=force):
            try:
                state.sse_broker.publish(_c, "enrich", {"status": "running", "transcription_id": _tid})
            except Exception:
                pass
            res = enrichment.enrich_transcription(_db, _tid, force=_force)
            try:
                state.sse_broker.publish(_c, "complete", {"status": "completed", **res})
            except Exception:
                pass
            return res

        state.job_queue.submit("enrichment", _job, meta={"transcription_id": transcription_id})
        return "queued"
    except Exception as e:
        logger.warning("Enrichment job not queued (continuing): %s", e)
        return "error"


def _apply_filter(parsed: dict, text_filter: Callable[[str], str]) -> None:
    """Run text_filter over the text and every block, then recompute the content hash."""
    parsed["text"] = text_filter(parsed["text"])
    for b in parsed.get("blocks") or []:
        b["text"] = text_filter(b.get("text", ""))
    parsed["content_hash"] = document_parser.content_hash(parsed["text"])
    parsed["char_count"] = len(parsed["text"])


def ingest_file(db_path: str, path: str, *, original_name: str, category_id=None,
                enrich: bool = True, describe_tables: bool = True,
                text_filter: Optional[Callable[[str], str]] = None,
                store: Optional[Callable[[str], str]] = None,
                visual_claude: Optional[bool] = None) -> dict:
    """Parse a file on disk and persist it as a document. Never raises for unreadable
    files or empty parses.

    ``text_filter`` (masking) runs before hashing, so the stored text and the dedup hash
    both come from the filtered text. ``store(path) -> stored_path`` is called only once
    the file is known to be new (e.g. to copy it into the documents folder); otherwise
    the document points at ``path``. Pictures of a PDF/PPTX are described whatever ``enrich``
    is; Claude for them follows ``visual_claude``, or ``enrich`` when it is None.
    Returns {"status": "created"|"duplicate"|"no_text"|"error", "transcription_id": int|None}.
    """
    try:
        parsed = document_parser.parse_document(path, filename=original_name)
    except document_parser.NoTextFound as e:
        logger.info("[ingest] no text in '%s': %s", original_name, e)
        return {"status": "no_text", "transcription_id": None}
    except document_parser.DocumentParseError as e:
        logger.info("[ingest] skipped '%s': %s", original_name, e)
        return {"status": "error", "transcription_id": None}
    except Exception as e:
        logger.warning("[ingest] parse failed for '%s': %s", original_name, e)
        return {"status": "error", "transcription_id": None}

    try:
        if text_filter is not None:
            _apply_filter(parsed, text_filter)
            if not (parsed["text"] or "").strip():
                return {"status": "no_text", "transcription_id": None}
        dup = find_duplicate(db_path, parsed.get("content_hash"))
        if dup:
            return {"status": "duplicate", "transcription_id": dup["id"]}
        stored = store(path) if store is not None else path
        if describe_tables:
            describe_tabular(parsed, db_path=db_path, category_id=category_id)
        describe_visuals(parsed, path, db_path=db_path,
                         allow_claude=visual_claude if visual_claude is not None else enrich,
                         text_filter=text_filter, category_id=category_id)
        tid = persist_document(
            db_path, source_name=original_name, filepath=stored, parsed=parsed,
            category_id=category_id, parse_time=0.0,
        )
    except Exception as e:
        logger.warning("[ingest] failed for '%s': %s", original_name, e)
        return {"status": "error", "transcription_id": None}

    try:
        state.metrics.inc("whisper_documents_total", doc_type=parsed["doc_type"])
    except Exception:
        logger.debug("documents metric not recorded", exc_info=True)
    if enrich:
        submit_enrichment(tid, db_path)
    return {"status": "created", "transcription_id": tid}


def _embed_only(db_path: str, tid: int) -> str:
    """Re-embed without Claude, the way Drive ingest does (lazy: mail_sync imports this module)."""
    from app.services import mail_sync
    return mail_sync._submit_embed(db_path, tid)


def update_in_place(db_path: str, tid: int, path: str, *, filename: Optional[str] = None,
                    enrich: bool = False, force: bool = False, describe_tables: bool = True,
                    reenrich: bool = False,
                    include_deleted: bool = False,
                    text_filter: Optional[Callable[[str], str]] = None,
                    visual_claude: Optional[bool] = None,
                    recording_probe: Optional[Callable[[], bool]] = None) -> dict:
    """Re-parse ``path`` into the existing document record ``tid`` (same id, new text).

    Rewrites text, segments, content hash and structure fields only; title, description,
    direction, tags, file path and links stay. Chunks are rebuilt by the embed path:
    ``enrich=True`` submits the Claude enrichment (``describe_tables`` runs only with it),
    ``enrich=False`` submits an embed-only job and makes no Claude call. ``reenrich=True`` forces
    the Claude card (summary, tasks) to be rebuilt from the new text, as reparse does. ``text_filter``
    (masking) runs over the parsed text before the compare and the write, as in ``ingest_file``. The file is only read.
    PDF/PPTX pictures are described before the compare (Claude per ``visual_claude``, else ``enrich``);
    such a record is ``unchanged`` only when the text with descriptions equals the stored text.
    ``recording_probe`` is handed to ``doc_vision`` (None = its default probe).
    Never raises. Returns ``{"status": "updated"|"unchanged"|"no_text"|"missing"|"error",
    "transcription_id", "enrichment", "parsed", "message", "parse_error"}``.
    """
    out = {"status": "error", "transcription_id": None, "enrichment": None,
           "parsed": None, "message": None, "parse_error": False}
    try:
        with get_db_connection(db_path) as conn:
            sql = ("SELECT id, transcript_text, content_hash, original_filename, source_name "
                   "FROM transcriptions WHERE id = ? AND source_type = 'document'")
            if not include_deleted:
                sql += " AND deleted_at IS NULL"
            row = conn.execute(sql, (tid,)).fetchone()
    except Exception as e:
        logger.warning("[ingest] update tx=%s: record not read: %s", tid, e)
        return out
    if not row:
        return {**out, "status": "missing"}
    out["transcription_id"] = tid
    fname = filename or row["original_filename"] or row["source_name"] or os.path.basename(path)

    t0 = time.time()
    try:
        parsed = document_parser.parse_document(path, filename=fname)
    except document_parser.NoTextFound as e:
        logger.info("[ingest] update tx=%s: no text in '%s': %s", tid, fname, e)
        return {**out, "status": "no_text", "message": str(e), "parse_error": True}
    except document_parser.DocumentParseError as e:
        # the parser signals "parsed, but no text" with these two messages only
        empty = {tr("svc_media.doc.err.empty"), tr("svc_media.doc.err.pdf_no_text_layer")}
        status = "no_text" if str(e) in empty else "error"
        logger.info("[ingest] update tx=%s: '%s' not parsed (%s): %s", tid, fname, status, e)
        return {**out, "status": status, "message": str(e), "parse_error": True}
    except Exception as e:
        logger.error("[ingest] update tx=%s: parse of '%s' failed: %s", tid, fname, e, exc_info=True)
        return out
    parse_time = round(time.time() - t0, 3)
    out["parsed"] = parsed

    try:
        if text_filter is not None:
            _apply_filter(parsed, text_filter)
            if not (parsed["text"] or "").strip():
                return {**out, "status": "no_text", "parse_error": True}
        visual = os.path.splitext(fname)[1].lower() in _VISUAL_EXTS
        if visual:
            describe_visuals(parsed, path, db_path=db_path,
                             allow_claude=visual_claude if visual_claude is not None else enrich,
                             text_filter=text_filter, recording_probe=recording_probe, tid=tid)
        same = (parsed["text"] == row["transcript_text"]
                or (not visual and parsed.get("content_hash")
                    and parsed.get("content_hash") == row["content_hash"]))
        if same and not force:
            return {**out, "status": "unchanged"}
        if enrich and describe_tables:
            describe_tabular(parsed, db_path=db_path, tid=tid)
        with get_db_connection(db_path) as conn:
            # embedded_at is cleared: the old chunks describe the old text
            conn.execute(
                "UPDATE transcriptions SET transcript_text = ?, segments = NULL, structure_json = ?, "
                "doc_type = ?, page_count = ?, byte_size = ?, content_hash = ?, "
                "parsed_at = ?, parser_version = ?, processing_time = ?, embedded_at = NULL "
                "WHERE id = ?",
                (
                    parsed["text"], structure_json(parsed), parsed["doc_type"],
                    parsed.get("page_count"), parsed.get("byte_size"),
                    parsed.get("content_hash"), datetime.now().isoformat(timespec='seconds'),
                    parsed.get("parser_version"), parse_time, tid,
                ),
            )
            conn.commit()
    except Exception as e:
        logger.warning("[ingest] update tx=%s failed: %s", tid, e)
        return out

    out["status"] = "updated"
    out["enrichment"] = (submit_enrichment(tid, db_path, force=force or reenrich) if enrich
                         else _embed_only(db_path, tid))
    return out
