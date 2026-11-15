"""Pictures of a PDF or PPTX worth a vision description (doc-visuals C2).

Opens the file locally and returns the pictures a vision model should describe, already
filtered by the budget: small pictures and pictures repeated on many slides/pages are dropped,
at most ``max_per_doc`` different pictures survive. Describes nothing, sends nothing, writes
nothing to disk; no DB, network or settings access (the three numbers arrive as arguments).

- PPTX: every embedded picture shape on a slide (group shapes are walked; picture
  placeholders count). One ``Picture`` per occurrence, hash = sha256 of the embedded bytes.
- PDF: a whole page, rendered, when it carries an embedded image of at least ``min_px`` that
  is not repeated, or vector drawings outside detected tables covering at least
  ``MIN_DRAWING_SHARE`` of the page. Hash = sha256 of the rendered pixels.

``page`` is 1-based, the value ``document_parser`` puts in that slide's/page's block.
"""
from __future__ import annotations

import hashlib
import io
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger(__name__)

MAX_SIDE_PX = 2000
MIN_DRAWING_SHARE = 0.05
TITLE_CHARS = 120
CONTEXT_CHARS = 600
# Slack around a table's bbox, in points: its border strokes sit on the edge.
_TABLE_SLACK_PT = 2.0


@dataclass
class Picture:
    page: int
    kind: str  # "pptx_image" | "pdf_page"
    image_hash: str
    png: bytes
    width: int
    height: int
    title: str
    context: str


def _empty_stats(error: bool = False) -> dict:
    return {"found": 0, "small": 0, "repeated": 0, "unreadable": 0,
            "over_budget": 0, "selected": 0, "error": error}


def _clean(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _first_line(text: str) -> str:
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()[:TITLE_CHARS]
    return ""


def _to_png(img) -> tuple[bytes, int, int]:
    """PIL image -> PNG bytes with the longer side at most MAX_SIDE_PX."""
    from PIL import Image

    if img.mode not in ("RGB", "RGBA", "L", "LA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    longer = max(img.size)
    if longer > MAX_SIDE_PX:
        scale = MAX_SIDE_PX / longer
        size = (max(1, min(MAX_SIDE_PX, int(img.width * scale))),
                max(1, min(MAX_SIDE_PX, int(img.height * scale))))
        img = img.resize(size, Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), img.width, img.height


def _budget(cands: list[dict], max_per_doc: int, stats: dict) -> list[dict]:
    """Keep the occurrences of the first ``max_per_doc`` different hashes, in document order."""
    kept_hashes: set[str] = set()
    out: list[dict] = []
    for c in cands:
        h = c["hash"]
        if h not in kept_hashes and len(kept_hashes) >= max_per_doc:
            stats["over_budget"] += 1
            continue
        kept_hashes.add(h)
        out.append(c)
    return out


# ============================================================
# PPTX
# ============================================================

def _iter_pictures(shapes, Picture_cls, Group_cls):
    for shape in shapes:
        if isinstance(shape, Group_cls):
            yield from _iter_pictures(shape.shapes, Picture_cls, Group_cls)
        elif isinstance(shape, Picture_cls):
            yield shape


def _slide_title_and_text(slide) -> tuple[str, str]:
    title = ""
    try:
        ts = slide.shapes.title
        if ts is not None and ts.has_text_frame:
            title = _first_line(ts.text_frame.text)
    except Exception:
        logger.debug("slide title not readable", exc_info=True)
    lines = []
    for shape in slide.shapes:
        if getattr(shape, "has_text_frame", False):
            txt = (shape.text_frame.text or "").strip()
            if txt:
                lines.append(txt)
    return title, _clean("\n".join(lines))[:CONTEXT_CHARS]


def _extract_pptx(path, min_px, max_per_doc, repeat_pages, stats) -> list[Picture]:
    from PIL import Image
    from pptx import Presentation
    from pptx.shapes.group import GroupShape
    from pptx.shapes.picture import Picture as PptxPicture

    prs = Presentation(path)
    cands: list[dict] = []
    for i, slide in enumerate(prs.slides):
        title, context = _slide_title_and_text(slide)
        for shape in _iter_pictures(slide.shapes, PptxPicture, GroupShape):
            stats["found"] += 1
            try:
                blob = shape.image.blob
                img = Image.open(io.BytesIO(blob))
                img.load()
            except Exception:
                # Linked (not embedded) images and formats Pillow cannot decode.
                logger.debug("pptx picture not decodable on slide %d", i + 1, exc_info=True)
                stats["unreadable"] += 1
                continue
            if min(img.size) < min_px:
                stats["small"] += 1
                continue
            cands.append({"page": i + 1, "hash": hashlib.sha256(blob).hexdigest(),
                          "img": img, "title": title, "context": context})

    pages_of: dict[str, set] = {}
    for c in cands:
        pages_of.setdefault(c["hash"], set()).add(c["page"])
    unique = []
    for c in cands:
        if len(pages_of[c["hash"]]) >= repeat_pages:
            stats["repeated"] += 1
        else:
            unique.append(c)

    out: list[Picture] = []
    for c in _budget(unique, max_per_doc, stats):
        png, w, h = _to_png(c["img"])
        out.append(Picture(page=c["page"], kind="pptx_image", image_hash=c["hash"], png=png,
                           width=w, height=h, title=c["title"], context=c["context"]))
    return out


# ============================================================
# PDF
# ============================================================

def _drawing_share(page, fitz) -> float:
    """Share of the page covered by vector drawings outside detected tables.

    Rect areas are summed (overlaps count twice); a white fill without a stroke (a page
    background) is ignored."""
    page_rect = page.rect
    page_area = abs(page_rect)
    if page_area <= 0:
        return 0.0
    try:
        drawings = page.get_drawings()
    except Exception:
        logger.debug("get_drawings failed on a PDF page", exc_info=True)
        return 0.0
    if not drawings:
        return 0.0
    tables = []
    try:
        finder = page.find_tables()
        for tab in (getattr(finder, "tables", None) or []):
            r = fitz.Rect(tab.bbox)
            tables.append(fitz.Rect(r.x0 - _TABLE_SLACK_PT, r.y0 - _TABLE_SLACK_PT,
                                    r.x1 + _TABLE_SLACK_PT, r.y1 + _TABLE_SLACK_PT))
    except Exception:
        logger.debug("find_tables failed on a PDF page", exc_info=True)
    covered = 0.0
    for d in drawings:
        rect = d.get("rect")
        if rect is None:
            continue
        fill = d.get("fill")
        if d.get("color") is None and fill is not None and all(v >= 0.99 for v in fill):
            continue
        r = fitz.Rect(rect) & page_rect
        if r.is_empty:
            continue
        if any(t.contains(r) for t in tables):
            continue
        covered += abs(r)
    return min(covered, page_area) / page_area


def _extract_pdf(path, min_px, max_per_doc, repeat_pages, stats) -> list[Picture]:
    import fitz  # PyMuPDF
    from PIL import Image

    doc = fitz.open(path)
    try:
        if doc.needs_pass:
            raise ValueError("password-protected PDF")
        # Pass 1: embedded images per page, keyed by the hash of their stored bytes.
        page_images: list[list[tuple[str, int, int]]] = []
        pages_of: dict[str, set] = {}
        for pno, page in enumerate(doc):
            seen_xrefs: set[int] = set()
            imgs = []
            for item in page.get_images(full=True):
                xref = item[0]
                if xref in seen_xrefs:
                    continue
                seen_xrefs.add(xref)
                stats["found"] += 1
                try:
                    info = doc.extract_image(xref)
                    data = info["image"]
                    w, h = int(info["width"]), int(info["height"])
                except Exception:
                    logger.debug("PDF image xref %d not extractable", xref, exc_info=True)
                    stats["unreadable"] += 1
                    continue
                key = hashlib.sha256(data).hexdigest()
                imgs.append((key, w, h))
                pages_of.setdefault(key, set()).add(pno)
            page_images.append(imgs)

        # Pass 2: which pages qualify, then render them.
        cands: list[dict] = []
        for pno, page in enumerate(doc):
            qualifies = False
            for key, w, h in page_images[pno]:
                if min(w, h) < min_px:
                    stats["small"] += 1
                elif len(pages_of[key]) >= repeat_pages:
                    stats["repeated"] += 1
                else:
                    qualifies = True
            if not qualifies and _drawing_share(page, fitz) >= MIN_DRAWING_SHARE:
                stats["found"] += 1
                qualifies = True
            if not qualifies:
                continue
            zoom = (MAX_SIDE_PX - 1) / max(page.rect.width, page.rect.height)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom))
            text = page.get_text("text") or ""
            cands.append({"page": pno + 1, "hash": hashlib.sha256(pix.samples).hexdigest(),
                          "pix": pix, "title": _first_line(text),
                          "context": _clean(text)[:CONTEXT_CHARS]})

        out: list[Picture] = []
        for c in _budget(cands, max_per_doc, stats):
            pix = c["pix"]
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            png, w, h = _to_png(img)
            out.append(Picture(page=c["page"], kind="pdf_page", image_hash=c["hash"], png=png,
                               width=w, height=h, title=c["title"], context=c["context"]))
        return out
    finally:
        doc.close()


def extract(path, *, min_px: int = 150, max_per_doc: int = 40, repeat_pages: int = 3) -> dict:
    """Pictures of ``path`` worth describing, in document order. Never raises."""
    ext = os.path.splitext(str(path))[1].lower()
    if ext not in (".pdf", ".pptx"):
        return {"pictures": [], "stats": _empty_stats()}
    stats = _empty_stats()
    try:
        fn = _extract_pdf if ext == ".pdf" else _extract_pptx
        pictures = fn(str(path), min_px, max_per_doc, repeat_pages, stats)
    except Exception:
        logger.warning("picture extraction failed for %s", os.path.basename(str(path)),
                       exc_info=True)
        return {"pictures": [], "stats": _empty_stats(error=True)}
    stats["selected"] = len(pictures)
    return {"pictures": pictures, "stats": stats}
