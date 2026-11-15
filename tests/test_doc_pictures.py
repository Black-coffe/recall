"""doc_pictures: which pictures of a PDF or PPTX are worth describing (doc-visuals C2).

Offline: the PPTX and PDF files are built in the test (python-pptx, PyMuPDF, Pillow), nothing
is described or sent anywhere.
"""
import hashlib
import io
import sys

import pytest
from PIL import Image

from app.services import doc_pictures as dpic

pptx = pytest.importorskip("pptx")
fitz = pytest.importorskip("fitz")
from pptx.util import Inches  # noqa: E402


def _png(w, h, color=(200, 30, 30)):
    img = Image.new("RGB", (w, h), color)
    # A second colour so the picture is not a flat fill.
    for x in range(min(w, 50)):
        img.putpixel((x, 0), (0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _slide(prs, title="", body=""):
    slide = prs.slides.add_slide(prs.slide_layouts[1])  # title and content
    slide.shapes.title.text = title
    slide.placeholders[1].text = body
    return slide


def _add_pic(shapes, blob):
    return shapes.add_picture(io.BytesIO(blob), Inches(1), Inches(1), Inches(2), Inches(1))


def _save(prs, tmp_path, name="deck.pptx"):
    p = tmp_path / name
    prs.save(str(p))
    return str(p)


# ============================================================
# PPTX
# ============================================================

def test_pptx_picture_carries_slide_page_title_and_context(tmp_path):
    prs = pptx.Presentation()
    _slide(prs, "Intro", "nothing here")
    long_body = "Revenue grew " + "x" * 900
    s2 = _slide(prs, "Quarterly chart", long_body)
    blob = _png(600, 400)
    _add_pic(s2.shapes, blob)
    path = _save(prs, tmp_path)

    embedded = pptx.Presentation(path).slides[1].shapes[-1].image.blob
    res = dpic.extract(path)
    assert res["stats"]["error"] is False
    pics = res["pictures"]
    assert len(pics) == 1
    p = pics[0]
    assert p.page == 2
    assert p.kind == "pptx_image"
    assert p.title == "Quarterly chart"
    assert p.context.startswith("Quarterly chart")
    assert "Revenue grew" in p.context
    assert len(p.context) <= 600
    assert p.image_hash == hashlib.sha256(embedded).hexdigest()
    im = Image.open(io.BytesIO(p.png))
    assert im.format == "PNG"
    assert max(im.size) <= 2000
    assert (p.width, p.height) == im.size
    assert res["stats"]["found"] == 1
    assert res["stats"]["selected"] == 1


def test_pptx_large_picture_is_downscaled_to_max_side(tmp_path):
    prs = pptx.Presentation()
    s = _slide(prs, "Big", "")
    _add_pic(s.shapes, _png(3000, 1200))
    res = dpic.extract(_save(prs, tmp_path))
    p = res["pictures"][0]
    im = Image.open(io.BytesIO(p.png))
    assert max(im.size) <= 2000
    assert max(im.size) >= 1990


def test_pptx_small_picture_is_skipped(tmp_path):
    prs = pptx.Presentation()
    s = _slide(prs, "Logo", "")
    _add_pic(s.shapes, _png(600, 100))
    res = dpic.extract(_save(prs, tmp_path), min_px=150)
    assert res["pictures"] == []
    assert res["stats"]["small"] == 1


def test_pptx_repeated_picture_is_skipped_everywhere(tmp_path):
    prs = pptx.Presentation()
    logo = _png(300, 300, (10, 10, 200))
    for i in range(3):
        s = _slide(prs, f"Slide {i}", "")
        _add_pic(s.shapes, logo)
    res = dpic.extract(_save(prs, tmp_path), repeat_pages=3)
    assert res["pictures"] == []
    assert res["stats"]["repeated"] == 3


def test_pptx_picture_on_fewer_slides_is_returned_per_occurrence(tmp_path):
    prs = pptx.Presentation()
    img = _png(300, 300, (10, 200, 10))
    for i in range(2):
        s = _slide(prs, f"Slide {i}", "")
        _add_pic(s.shapes, img)
    res = dpic.extract(_save(prs, tmp_path), repeat_pages=3)
    pics = res["pictures"]
    assert [p.page for p in pics] == [1, 2]
    assert len({p.image_hash for p in pics}) == 1
    assert res["stats"]["repeated"] == 0


def test_pptx_budget_keeps_first_40_different_pictures(tmp_path):
    prs = pptx.Presentation()
    blobs = []
    for slide_no in range(9):
        s = _slide(prs, f"S{slide_no}", "")
        for k in range(5):
            idx = slide_no * 5 + k
            b = _png(200, 200, (idx * 5 % 256, 100, 150))
            blobs.append(b)
            _add_pic(s.shapes, b)
    path = _save(prs, tmp_path)
    embedded = [
        sh.image.blob
        for sl in pptx.Presentation(path).slides
        for sh in sl.shapes
        if sh.shape_type == pptx.enum.shapes.MSO_SHAPE_TYPE.PICTURE
    ]
    expected = [hashlib.sha256(b).hexdigest() for b in embedded][:40]
    res = dpic.extract(path, max_per_doc=40)
    assert [p.image_hash for p in res["pictures"]] == expected
    assert res["stats"]["over_budget"] == 5
    assert res["stats"]["selected"] == 40


def test_pptx_picture_inside_group_is_found(tmp_path):
    prs = pptx.Presentation()
    s = _slide(prs, "Grouped", "")
    grp = s.shapes.add_group_shape()
    _add_pic(grp.shapes, _png(400, 400, (50, 50, 50)))
    res = dpic.extract(_save(prs, tmp_path))
    assert len(res["pictures"]) == 1
    assert res["pictures"][0].page == 1


def test_pptx_undecodable_picture_is_unreadable(tmp_path):
    prs = pptx.Presentation()
    s = _slide(prs, "Vector", "")
    pic = _add_pic(s.shapes, _png(400, 400))
    part = s.part.related_part(pic._pic.blip_rId)
    part._blob = b"\x01\x00\x00\x00" + b"\x00" * 36 + b" EMF" + b"\x00" * 20  # truncated EMF
    res = dpic.extract(_save(prs, tmp_path))
    assert res["pictures"] == []
    assert res["stats"]["unreadable"] == 1
    assert res["stats"]["error"] is False


# ============================================================
# PDF
# ============================================================

def _img_stream(w, h, color):
    return _png(w, h, color)


def _build_pdf(path):
    doc = fitz.open()
    # 1: embedded image of 300x300
    p = doc.new_page()
    p.insert_text((72, 72), "Annual report figure")
    p.insert_text((72, 100), "Body text under the title")
    p.insert_image(fitz.Rect(100, 150, 400, 450), stream=_img_stream(300, 300, (220, 20, 20)))
    # 2: vector drawing covering ~20% of the page
    p = doc.new_page()
    p.insert_text((72, 72), "Diagram page")
    r = p.rect
    p.draw_rect(fitz.Rect(72, 150, 72 + r.width * 0.5, 150 + r.height * 0.4),
                color=(0, 0, 1), fill=(0.2, 0.6, 0.9))
    # 3: text only
    p = doc.new_page()
    p.insert_text((72, 72), "Just words on this page")
    # 4: a ruled table only
    p = doc.new_page()
    p.insert_text((72, 60), "Table page")
    x0, y0, cw, ch = 72, 100, 110, 40
    for row in range(6):
        for col in range(4):
            cell = fitz.Rect(x0 + col * cw, y0 + row * ch, x0 + (col + 1) * cw, y0 + (row + 1) * ch)
            p.draw_rect(cell, color=(0, 0, 0), width=1)
            p.insert_text((cell.x0 + 5, cell.y0 + 25), f"r{row}c{col}")
    # 5-7: the same logo on three pages
    logo = _img_stream(200, 200, (20, 20, 220))
    for i in range(3):
        p = doc.new_page()
        p.insert_text((72, 72), f"Page with logo {i}")
        p.insert_image(fitz.Rect(400, 20, 500, 120), stream=logo)
    doc.save(str(path))
    doc.close()


def test_pdf_pages_with_pictures_or_drawings_are_selected(tmp_path):
    path = tmp_path / "doc.pdf"
    _build_pdf(path)
    res = dpic.extract(str(path))
    assert res["stats"]["error"] is False
    pics = res["pictures"]
    assert [p.page for p in pics] == [1, 2]
    assert all(p.kind == "pdf_page" for p in pics)
    first = pics[0]
    assert first.title == "Annual report figure"
    assert "Body text under the title" in first.context
    im = Image.open(io.BytesIO(first.png))
    assert im.format == "PNG"
    assert max(im.size) <= 2000
    assert (first.width, first.height) == im.size
    doc = fitz.open(str(path))
    zoom = (dpic.MAX_SIDE_PX - 1) / max(doc[0].rect.width, doc[0].rect.height)
    pix = doc[0].get_pixmap(matrix=fitz.Matrix(zoom, zoom))
    assert first.image_hash == hashlib.sha256(pix.samples).hexdigest()
    assert pics[1].title == "Diagram page"
    assert res["stats"]["repeated"] == 3


def test_pdf_title_is_cut_at_120_chars(tmp_path):
    doc = fitz.open()
    p = doc.new_page(width=2000, height=800)
    p.insert_text((10, 50), "T" * 200, fontsize=8)
    p.insert_image(fitz.Rect(100, 150, 400, 450), stream=_img_stream(300, 300, (1, 2, 3)))
    path = tmp_path / "t.pdf"
    doc.save(str(path))
    res = dpic.extract(str(path))
    assert res["pictures"][0].title == "T" * 120


def test_two_calls_give_same_hashes(tmp_path):
    path = tmp_path / "doc.pdf"
    _build_pdf(path)
    a = [p.image_hash for p in dpic.extract(str(path))["pictures"]]
    b = [p.image_hash for p in dpic.extract(str(path))["pictures"]]
    assert a == b and a
    prs = pptx.Presentation()
    for i in range(3):
        s = _slide(prs, f"S{i}", "")
        _add_pic(s.shapes, _png(300, 300, (i * 40, 0, 0)))
    deck = _save(prs, tmp_path)
    assert [p.image_hash for p in dpic.extract(deck)["pictures"]] == \
        [p.image_hash for p in dpic.extract(deck)["pictures"]]


# ============================================================
# Failures never raise
# ============================================================

@pytest.mark.parametrize("name", ["broken.pdf", "broken.pptx"])
def test_broken_file_gives_error(tmp_path, name):
    p = tmp_path / name
    p.write_bytes(b"this is not a document")
    res = dpic.extract(str(p))
    assert res["pictures"] == []
    assert res["stats"]["error"] is True


def test_password_protected_pdf_gives_error(tmp_path):
    doc = fitz.open()
    doc.new_page().insert_text((72, 72), "secret")
    p = tmp_path / "locked.pdf"
    doc.save(str(p), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    res = dpic.extract(str(p))
    assert res["pictures"] == []
    assert res["stats"]["error"] is True


def test_other_extension_gives_empty_result(tmp_path):
    p = tmp_path / "notes.docx"
    p.write_bytes(b"whatever")
    res = dpic.extract(str(p))
    assert res["pictures"] == []
    assert res["stats"]["error"] is False


def test_missing_path_gives_error(tmp_path):
    res = dpic.extract(str(tmp_path / "nope.pdf"))
    assert res["pictures"] == []
    assert res["stats"]["error"] is True


@pytest.mark.parametrize("module,name", [("pptx", "deck.pptx"), ("fitz", "doc.pdf")])
def test_missing_library_gives_error(tmp_path, monkeypatch, module, name):
    if name.endswith(".pptx"):
        prs = pptx.Presentation()
        _slide(prs, "x", "")
        path = _save(prs, tmp_path)
    else:
        path = tmp_path / name
        _build_pdf(path)
        path = str(path)
    monkeypatch.setitem(sys.modules, module, None)
    res = dpic.extract(path)
    assert res["pictures"] == []
    assert res["stats"]["error"] is True
