"""Markdown descriptions of document pictures (spec doc-visuals, plan C3).

The only place of the spec that hands a document picture to a model, so the guards live here:
  * a picture is OCRed with word boxes and its secrets are painted over BEFORE any backend
    sees it (``screen_secrets.scan_all`` + ``redact``); the answer is masked again;
  * a picture whose OCR cannot run, or whose secret has no box to paint, never goes to Claude:
    without boxes the secrets on it are unknown (wiki video-timeline-and-screen-secrets);
  * Claude (``DOC_VISION_MODEL_CLAUDE``) only when the caller allows it, the setting is ``auto``
    and a key is configured; otherwise, and when the Claude call fails, the local VL model of
    ``video_vision`` (its ``keep_alive``, its lock; this module never calls ``local_llm`` itself);
  * the local model is never called while a recording is active: the probe is asked before every
    local call, a probe that raises counts as a recording, and the picture stays ``pending``;
  * each different picture (by ``image_hash``) is described once and kept, masked, in
    ``doc_picture_cache``; a pending or failed picture is not cached.

``pictures`` are any objects with ``image_hash``, ``png``, ``title`` and ``context``.
"""
from __future__ import annotations

import datetime
import io
import logging
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Iterable, Optional

from app.core import settings
from app.db.connection import get_db_connection
from app.services import pricing, screen_secrets, video_vision

logger = logging.getLogger(__name__)

_CLAUDE_THREADS = 4
_CONTEXT_CHARS = 600
_TITLE_CHARS = 120
# Upper bound of input tokens per picture: a 2000 px picture is resized by the API to about
# 1600 image tokens, plus the instruction with the title and up to 600 characters of context.
_MAX_INPUT_TOKENS = 2500
# Output cap of one picture description: a chart or table transcribed as markdown needs more
# room than a video frame's 1-3 sentences (``video_vision._MAX_TOKENS``).
_MAX_OUTPUT_TOKENS = 1024

# LLM prompt (exempt from the English rule): describe the picture in markdown, no invented text.
_PROMPT = (
    "Ти описуєш одне зображення з документа (слайд презентації або сторінку PDF). "
    "Стисло опиши у markdown, ЩО на ньому: тип (графік / діаграма / схема / таблиця / фото / "
    "скріншот / інфографіка тощо), про що воно, видимі підписи, ключові числа й висновки. "
    "НЕ вигадуй тексту, якого не видно, і не переписуй увесь текст сторінки. Без преамбул. "
    "Відповідай мовою документа.\n"
    "Заголовок слайду/сторінки: {title}\n"
    "Текст поруч: {context}"
)


def _backend_setting() -> str:
    value = (settings.env("DOC_VISION_BACKEND") or "auto").strip().lower()
    return value if value in ("auto", "local", "off") else "auto"


def _claude_model() -> str:
    return (settings.env("DOC_VISION_MODEL_CLAUDE") or "").strip() or "claude-haiku-5-5"


def _default_probe() -> bool:
    from app.services.recording import state as _rec_state
    return _rec_state.recording_active(default=True)


def _ocr(img) -> tuple[str, list]:
    """OCR with word boxes, the function video analysis uses for a frame. Raises when unavailable."""
    from app.services import document_parser
    if not document_parser.ocr_available():
        raise RuntimeError("OCR unavailable")
    from app.services import video_analysis
    return video_analysis.ocr_words(img)


def _apply_filter(text: str, text_filter: Optional[Callable[[str], str]]) -> Optional[str]:
    """The caller's filter; a filter that fails yields ``None`` so nothing unfiltered goes out."""
    if not text_filter:
        return text
    try:
        return text_filter(text)
    except Exception:
        logger.warning("[doc_vision] text_filter failed; the text is dropped", exc_info=True)
        return None


def _mask(text: str, secrets: list) -> str:
    text = text or ""
    return screen_secrets.mask_text(text, list(secrets) + screen_secrets.scan_text(text)) or ""


def _load_cache(db_path: str, hashes: list[str]) -> dict[str, str]:
    if not hashes:
        return {}
    out: dict[str, str] = {}
    try:
        with get_db_connection(db_path) as conn:
            for i in range(0, len(hashes), 500):
                part = hashes[i:i + 500]
                marks = ",".join("?" * len(part))
                for row in conn.execute(
                        f"SELECT image_hash, description FROM doc_picture_cache WHERE image_hash IN ({marks})",
                        part):
                    out[row[0]] = row[1]
    except Exception:
        logger.warning("[doc_vision] picture cache unreadable; describing without it", exc_info=True)
    return out


def _store(db_path: str, rows: list[tuple[str, str, str, Optional[str]]]) -> None:
    if not rows:
        return
    now = datetime.datetime.now().isoformat(timespec="seconds")
    try:
        with get_db_connection(db_path) as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO doc_picture_cache (image_hash, description, backend, model, created_at) "
                "VALUES (?, ?, ?, ?, ?)", [(h, d, b, m, now) for h, d, b, m in rows])
            conn.commit()
    except Exception:
        logger.warning("[doc_vision] %d picture descriptions not cached", len(rows), exc_info=True)


def cached(db_path: str, hashes: Iterable[str]) -> set[str]:
    """Hashes already present in the picture cache (read only, never raises)."""
    try:
        wanted = sorted({str(h) for h in (hashes or []) if h})
    except Exception:
        logger.debug("[doc_vision] cached() got hashes that are not iterable", exc_info=True)
        return set()
    return set(_load_cache(db_path, wanted))


def estimate_cost(n_pictures: int) -> float:
    """USD upper bound for ``n_pictures`` Claude descriptions at ``DOC_VISION_MODEL_CLAUDE``."""
    n = max(0, int(n_pictures or 0))
    if not n:
        return 0.0
    one = pricing.estimate_cost(_claude_model(), _MAX_INPUT_TOKENS, _MAX_OUTPUT_TOKENS)
    return round(n * one, 6)


class _Job:
    """One different picture on its way to a backend: only the redacted image is kept."""
    __slots__ = ("image_hash", "png", "prompt", "secrets", "claude_ok")

    def __init__(self, image_hash, png, prompt, secrets, claude_ok):
        self.image_hash = image_hash
        self.png = png
        self.prompt = prompt
        self.secrets = secrets
        self.claude_ok = claude_ok


def _prepare(pic, text_filter, stats) -> Optional[_Job]:
    """OCR, scan and paint the picture; build the masked prompt. ``None`` = cannot be sent at all."""
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(pic.png))
        img.load()
        img = img.convert("RGB")
    except Exception:
        logger.debug("[doc_vision] picture %.12s is not a readable image", pic.image_hash, exc_info=True)
        return None
    secrets: list = []
    claude_ok = True
    try:
        text, words = _ocr(img)
        secrets = screen_secrets.scan_all(text, words)
        boxes = [words[s.word_index][:4] for s in secrets if s.word_index is not None]
        if any(s.word_index is None for s in secrets):
            claude_ok = False           # a secret with no box to paint: stays on this machine
        img = screen_secrets.redact(img, boxes)
    except Exception:
        logger.debug("[doc_vision] OCR of picture %.12s unavailable", pic.image_hash, exc_info=True)
        stats["no_ocr"] += 1
        claude_ok = False
    buf = io.BytesIO()
    img.save(buf, "PNG")
    title = _apply_filter(_mask(str(getattr(pic, "title", "") or "")[:_TITLE_CHARS], secrets), text_filter)
    context = _apply_filter(_mask(str(getattr(pic, "context", "") or "")[:_CONTEXT_CHARS], secrets),
                            text_filter)
    prompt = _PROMPT.format(title=(title or "").strip() or "-", context=(context or "").strip() or "-")
    return _Job(pic.image_hash, buf.getvalue(), prompt, secrets, claude_ok)


def _call(job: _Job, backend: str, model: Optional[str]) -> str:
    """One backend call through ``video_vision`` on a temp file holding the redacted image only."""
    fd, path = tempfile.mkstemp(suffix=".png", prefix="recall_docpic_")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(job.png)
        return (video_vision.describe_frame(path, backend=backend, model=model, prompt=job.prompt,
                                            max_tokens=_MAX_OUTPUT_TOKENS, keep_lines=True) or "").strip()
    except Exception:
        logger.debug("[doc_vision] %s call for picture %.12s failed", backend, job.image_hash, exc_info=True)
        return ""
    finally:
        try:
            os.remove(path)
        except OSError:
            logger.warning("[doc_vision] temporary picture not deleted: %s", path, exc_info=True)


def _empty_result(off: bool = False) -> dict:
    return {"descriptions": {}, "stats": {"cached": 0, "claude": 0, "local": 0, "pending": 0,
                                          "failed": 0, "no_ocr": 0, "off": off}}


def describe(pictures, *, db_path: str, allow_claude: bool,
             text_filter: Optional[Callable[[str], str]] = None,
             recording_probe: Optional[Callable[[], bool]] = None) -> dict:
    """``{"descriptions": {image_hash: markdown}, "stats": {...}}`` (plan C3). Never raises."""
    try:
        return _describe(pictures, db_path=db_path, allow_claude=allow_claude,
                         text_filter=text_filter, recording_probe=recording_probe)
    except Exception:
        logger.exception("[doc_vision] describe failed; pictures left undescribed")
        return _empty_result()


def _describe(pictures, *, db_path, allow_claude, text_filter, recording_probe) -> dict:
    mode = _backend_setting()
    if mode == "off":
        return _empty_result(off=True)
    result = _empty_result()
    stats, out = result["stats"], result["descriptions"]

    first: dict[str, object] = {}
    for pic in pictures or []:
        h = getattr(pic, "image_hash", None)
        if h and isinstance(getattr(pic, "png", None), (bytes, bytearray)) and h not in first:
            first[h] = pic

    def emit(h: str, text: str) -> None:
        filtered = _apply_filter(text, text_filter)
        if filtered and filtered.strip():
            out[h] = filtered

    hits = _load_cache(db_path, list(first))
    for h, text in hits.items():
        stats["cached"] += 1
        emit(h, text)

    jobs: list[_Job] = []
    for h, pic in first.items():
        if h in hits:
            continue
        job = _prepare(pic, text_filter, stats)
        if job is None:
            stats["failed"] += 1
        else:
            jobs.append(job)

    to_cache: list[tuple[str, str, str, Optional[str]]] = []

    def finish(job: _Job, answer: str, backend: str, model: Optional[str]) -> None:
        text = _mask(answer, job.secrets).strip()
        if not text:
            stats["failed"] += 1
            return
        stats[backend] += 1
        to_cache.append((job.image_hash, text, backend, model))
        emit(job.image_hash, text)

    local_queue: list[_Job] = []
    claude_jobs = [j for j in jobs if j.claude_ok] if (allow_claude and mode == "auto") else []
    if claude_jobs and video_vision.availability("claude")[0]:
        model = _claude_model()
        with ThreadPoolExecutor(max_workers=_CLAUDE_THREADS) as pool:
            answers = list(pool.map(lambda j: _call(j, "claude", model), claude_jobs))
        for job, answer in zip(claude_jobs, answers):
            if answer:
                finish(job, answer, "claude", model)
            else:
                local_queue.append(job)
    else:
        claude_jobs = []
    sent = {id(j) for j in claude_jobs}
    local_queue = [j for j in jobs if id(j) not in sent] + local_queue

    probe = recording_probe or _default_probe
    local_ready: Optional[bool] = None
    for i, job in enumerate(local_queue):
        try:
            recording = bool(probe())
        except Exception:
            logger.debug("[doc_vision] recording probe failed; treated as a recording", exc_info=True)
            recording = True
        if recording:
            logger.info("[doc_vision] recording active: %d pictures left for later", len(local_queue) - i)
            stats["pending"] += len(local_queue) - i
            break
        if local_ready is None:
            local_ready = bool(video_vision.availability("local")[0])
        if not local_ready:
            stats["pending"] += len(local_queue) - i
            break
        finish(job, _call(job, "local", None), "local", video_vision.VISION_MODEL_LOCAL)

    _store(db_path, to_cache)
    logger.info("[doc_vision] pictures: %s", stats)
    return result
