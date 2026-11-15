"""Document parser tests (Phase 16A).

Lightweight, no torch/GPU/live DB - they work on temporary files. Safe even
during active recording/transcription.
"""
import importlib

import pytest

from app.services import document_parser as dp


# ============================================================
# Markdown / TXT
# ============================================================

def test_parse_markdown(tmp_path):
    p = tmp_path / "note.md"
    p.write_text("# Заголовок\n\nПривіт світ. Це тест.", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert res["doc_type"] == "md"
    assert "Заголовок" in res["text"]
    assert "Привіт світ" in res["text"]
    assert res["char_count"] > 0
    assert res["parser_version"] == dp.PARSER_VERSION
    assert len(res["content_hash"]) == 64  # sha256 hex


def test_parse_txt(tmp_path):
    p = tmp_path / "note.txt"
    p.write_text("рядок один\nрядок два", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert res["doc_type"] == "txt"
    assert "рядок один" in res["text"]
    assert res["byte_size"] is not None and res["byte_size"] > 0


def test_normalize_collapses_blank_lines(tmp_path):
    p = tmp_path / "x.txt"
    p.write_text("a\n\n\n\n\nb", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert "\n\n\n" not in res["text"]


def test_filename_override_determines_type(tmp_path):
    # the physical path is .dat, but filename says .md → parsed as text
    p = tmp_path / "blob.dat"
    p.write_text("просто текст", encoding="utf-8")
    res = dp.parse_document(str(p), filename="real.md")
    assert res["doc_type"] == "md"


# ============================================================
# DOCX (python-docx is in the base deps)
# ============================================================

def test_parse_docx(tmp_path):
    docx = pytest.importorskip("docx")
    p = tmp_path / "doc.docx"
    d = docx.Document()
    d.add_heading("Розділ перший", level=1)
    d.add_paragraph("Тіло параграфа з текстом.")
    table = d.add_table(rows=2, cols=2)
    table.rows[0].cells[0].text = "Ключ"
    table.rows[0].cells[1].text = "Значення"
    table.rows[1].cells[0].text = "ціна"
    table.rows[1].cells[1].text = "100"
    d.save(str(p))

    res = dp.parse_document(str(p))
    assert res["doc_type"] == "docx"
    assert "Розділ перший" in res["text"]
    assert "Тіло параграфа" in res["text"]
    # table → markdown
    assert "| Ключ | Значення |" in res["text"]
    assert "| ціна | 100 |" in res["text"]
    assert "---" in res["text"]


# ============================================================
# Errors / edge cases
# ============================================================

def test_unsupported_extension_raises(tmp_path):
    p = tmp_path / "archive.zip"
    p.write_bytes(b"PK\x03\x04")
    with pytest.raises(dp.DocumentParseError):
        dp.parse_document(str(p))


def test_empty_text_raises(tmp_path):
    p = tmp_path / "empty.txt"
    p.write_text("   \n\n  ", encoding="utf-8")
    with pytest.raises(dp.DocumentParseError):
        dp.parse_document(str(p))


def test_is_supported():
    assert dp.is_supported("report.pdf")
    assert dp.is_supported("notes.MD")
    assert dp.is_supported("table.docx")
    assert dp.is_supported("deck.pptx")
    assert dp.is_supported("budget.xlsx")
    assert dp.is_supported("data.CSV")
    assert dp.is_supported("scan.png")
    assert dp.is_supported("photo.JPG")
    assert dp.is_supported("doc.tiff")
    assert not dp.is_supported("song.mp3")
    assert not dp.is_supported("noext")


def test_text_formats_have_no_blocks(tmp_path):
    # md/txt/docx have no structure → blocks=None (chunking falls back to the text)
    p = tmp_path / "n.md"
    p.write_text("# H\n\nтекст", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert res.get("blocks") is None


def test_content_hash_deterministic():
    h1 = dp.content_hash("однаковий текст")
    h2 = dp.content_hash("однаковий текст")
    h3 = dp.content_hash("інший текст")
    assert h1 == h2 != h3


# ============================================================
# PDF - depends on PyMuPDF being present
# ============================================================

def test_pdf_parser_behavior(tmp_path):
    """If PyMuPDF is installed - parse a generated PDF; otherwise ParserUnavailable."""
    has_fitz = importlib.util.find_spec("fitz") is not None
    p = tmp_path / "doc.pdf"
    if not has_fitz:
        p.write_bytes(b"%PDF-1.4 fake")
        with pytest.raises(dp.ParserUnavailable):
            dp.parse_document(str(p))
        return

    # ASCII text: the default base-14 fitz font has no Cyrillic glyphs
    # (insert_text would produce "dots"). Real PDFs embed fonts.
    import fitz
    doc = fitz.open()
    for txt in ("Hello from page one", "Second page content"):
        page = doc.new_page()
        page.insert_text((72, 72), txt)
    doc.save(str(p))
    doc.close()
    res = dp.parse_document(str(p))
    assert res["doc_type"] == "pdf"
    assert res["page_count"] == 2
    assert "Hello" in res["text"]
    # Phase 16B: page blocks with provenance
    blocks = res["blocks"]
    assert blocks and len(blocks) == 2
    assert [b["page"] for b in blocks] == [1, 2]
    assert "page one" in blocks[0]["text"]


def test_parse_pptx_blocks(tmp_path):
    """PPTX → slide blocks with page+section(title) + speaker notes."""
    pptx = pytest.importorskip("pptx")
    from pptx import Presentation
    p = tmp_path / "deck.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[1])  # Title and Content
    slide.shapes.title.text = "Заголовок слайда"
    slide.placeholders[1].text = "Пункт один\nПункт два"
    slide.notes_slide.notes_text_frame.text = "Нотатка доповідача"
    prs.save(str(p))

    res = dp.parse_document(str(p))
    assert res["doc_type"] == "pptx"
    assert res["page_count"] == 1
    blocks = res["blocks"]
    assert blocks and blocks[0]["page"] == 1
    assert blocks[0]["section"] == "Заголовок слайда"
    assert "Пункт один" in res["text"]
    assert "Нотатка доповідача" in res["text"]


def test_pptx_unavailable_raises(tmp_path, monkeypatch):
    """If python-pptx is not installed - ParserUnavailable (graceful)."""
    import importlib
    if importlib.util.find_spec("pptx") is not None:
        pytest.skip("python-pptx is installed - cannot check the unavailable branch")
    p = tmp_path / "deck.pptx"
    p.write_bytes(b"PK\x03\x04 fake pptx")
    with pytest.raises(dp.ParserUnavailable):
        dp.parse_document(str(p))


# ============================================================
# Tables: CSV / XLSX (Phase 16C)
# ============================================================

def test_parse_csv_blocks(tmp_path):
    p = tmp_path / "data.csv"
    p.write_text("Name,Age\nAnn,30\nBob,25\n", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert res["doc_type"] == "csv"
    assert res["page_count"] == 1
    b = res["blocks"][0]
    assert b["page"] == 1 and b["tabular"] is True
    assert b["rows"] == 3 and b["cols"] == 2
    assert "| Name | Age |" in res["text"]
    assert "| Ann | 30 |" in res["text"]


def test_parse_csv_semicolon_delimiter(tmp_path):
    p = tmp_path / "d.csv"
    p.write_text("a;b;c\n1;2;3\n4;5;6\n7;8;9\n", encoding="utf-8")
    res = dp.parse_document(str(p))
    assert "| a | b | c |" in res["text"]


def test_rows_to_markdown_escapes_pipe():
    md, nrows, ncols = dp._rows_to_markdown([["a|b", "c"], ["1", "2"]])
    assert "a\\|b" in md          # pipe escaped
    assert "| --- | --- |" in md  # header separator
    assert nrows == 2 and ncols == 2


def test_md_cell_collapses_whitespace_and_newlines():
    assert dp._md_cell("  multi\nline\ttext ") == "multi line text"
    assert dp._md_cell(None) == ""
    assert dp._md_cell(123) == "123"


def test_parse_xlsx_blocks(tmp_path):
    """XLSX → sheet blocks with section=sheet name + markdown table."""
    pytest.importorskip("openpyxl")
    from openpyxl import Workbook
    p = tmp_path / "book.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Бюджет"
    ws.append(["Категорія", "Сума"])
    ws.append(["Маркетинг", 100])
    ws.append(["Продажі", 50])
    ws2 = wb.create_sheet("Контакти")
    ws2.append(["Імʼя", "Email"])
    ws2.append(["Андрій", "a@x.com"])
    wb.save(str(p))

    res = dp.parse_document(str(p))
    assert res["doc_type"] == "xlsx"
    assert res["page_count"] == 2
    blocks = res["blocks"]
    assert [b["section"] for b in blocks] == ["Бюджет", "Контакти"]
    assert [b["page"] for b in blocks] == [1, 2]
    assert all(b["tabular"] for b in blocks)
    assert "| Категорія | Сума |" in res["text"]
    assert "| Маркетинг | 100 |" in res["text"]
    assert "Аркуш «Бюджет»" in res["text"]


def test_xlsx_unavailable_raises(tmp_path):
    import importlib
    if importlib.util.find_spec("openpyxl") is not None:
        pytest.skip("openpyxl is installed - cannot check the unavailable branch")
    p = tmp_path / "book.xlsx"
    p.write_bytes(b"PK\x03\x04 fake xlsx")
    with pytest.raises(dp.ParserUnavailable):
        dp.parse_document(str(p))


# ============================================================
# OCR: images (Phase 16D)
# ============================================================

def test_ocr_available_returns_bool():
    assert isinstance(dp.ocr_available(), bool)
    assert isinstance(dp.ocr_unavailability_reason(), str)


def test_image_without_ocr_raises(tmp_path):
    if dp.ocr_available():
        pytest.skip("OCR is available - cannot check the unavailable branch")
    p = tmp_path / "scan.png"
    p.write_bytes(b"\x89PNG\r\n\x1a\n fake")
    with pytest.raises(dp.ParserUnavailable):
        dp.parse_document(str(p))


def test_ocr_image_roundtrip(tmp_path):
    """Happy-path OCR: render text into an image and recognize it. Skipped without OCR."""
    if not dp.ocr_available():
        pytest.skip("OCR is unavailable (no pytesseract/tesseract)")
    from PIL import Image, ImageDraw
    p = tmp_path / "scan.png"
    img = Image.new("RGB", (480, 120), "white")
    ImageDraw.Draw(img).text((10, 45), "Hello OCR world", fill="black")
    img.save(str(p))
    res = dp.parse_document(str(p))
    assert res["doc_type"] == "png"
    low = res["text"].lower()
    assert "hello" in low or "ocr" in low


# ============================================================
# Tabular content: PPTX tables/charts, PDF tables (doc-visuals-01)
# ============================================================

def _pptx_deck_with_table_and_chart(path, *, grouped=False):
    """Slide 1: title + 3x3 table + bar chart (3 categories, 2 series, title).
    Slide 2: plain title + body text."""
    pytest.importorskip("pptx")
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])  # Title Only
    slide.shapes.title.text = "Budget slide"
    gf_table = slide.shapes.add_table(3, 3, Inches(0.5), Inches(1.5), Inches(4), Inches(1.5))
    cells = [["Item", "Q1", "Q2"], ["Rent", "a|b", "line1\nline2"], ["Food", "7", "8"]]
    for r, row in enumerate(cells):
        for c, val in enumerate(row):
            gf_table.table.cell(r, c).text = val
    data = CategoryChartData()
    data.categories = ["North", "South", "East"]
    data.add_series("Sales", (10, 20, 30))
    data.add_series("Costs", (2.5, 4, 6))
    gf_chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(5), Inches(1.5),
                                      Inches(4), Inches(3), data)
    gf_chart.chart.has_title = True
    gf_chart.chart.chart_title.text_frame.text = "Regional sales"
    if grouped:
        slide.shapes.add_group_shape([gf_table, gf_chart])

    slide2 = prs.slides.add_slide(prs.slide_layouts[1])
    slide2.shapes.title.text = "Plain slide"
    slide2.placeholders[1].text = "Just text here"
    prs.save(str(path))


def _assert_slide_has_table_and_chart(text):
    assert "| Item | Q1 | Q2 |" in text
    assert "| --- | --- | --- |" in text
    assert "| Rent | a\\|b | line1 line2 |" in text
    assert "| Food | 7 | 8 |" in text
    assert "Regional sales" in text
    assert "|  | Sales | Costs |" in text
    assert "| North | 10 | 2.5 |" in text
    assert "| South | 20 | 4 |" in text
    assert "| East | 30 | 6 |" in text
    assert "10.0" not in text


def test_pptx_table_and_chart_in_slide_block(tmp_path):
    p = tmp_path / "deck.pptx"
    _pptx_deck_with_table_and_chart(p)
    res = dp.parse_document(str(p))
    blocks = res["blocks"]
    assert [b["page"] for b in blocks] == [1, 2]
    assert blocks[0]["section"] == "Budget slide"
    _assert_slide_has_table_and_chart(blocks[0]["text"])
    # a slide without tables or charts parses exactly as before
    assert blocks[1]["text"] == "Plain slide\nJust text here"
    assert set(blocks[1]) == {"text", "page", "section"}


def test_pptx_table_and_chart_inside_group(tmp_path):
    p = tmp_path / "grouped.pptx"
    _pptx_deck_with_table_and_chart(p, grouped=True)
    res = dp.parse_document(str(p))
    _assert_slide_has_table_and_chart(res["blocks"][0]["text"])


def test_pptx_chart_without_categories_and_missing_values(tmp_path):
    pytest.importorskip("pptx")
    from pptx import Presentation
    from pptx.chart.data import CategoryChartData, XyChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    p = tmp_path / "xy.pptx"
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    slide.shapes.title.text = "Scatter slide"
    xy = XyChartData()
    s = xy.add_series("Points")
    s.add_data_point(1, 11)
    s.add_data_point(2, 12)
    slide.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER, Inches(1), Inches(1.5), Inches(4), Inches(3), xy)
    data = CategoryChartData()
    data.categories = ["A", "B", "C"]
    data.add_series("Gaps", (1, None, 3))
    slide.shapes.add_chart(XL_CHART_TYPE.LINE, Inches(5), Inches(1.5), Inches(4), Inches(3), data)
    prs.save(str(p))

    res = dp.parse_document(str(p))
    text = res["blocks"][0]["text"]
    assert "| Points |" in text
    assert "| 11 |" in text and "| 12 |" in text
    assert "|  | Gaps |" in text
    assert "| A | 1 |" in text
    assert "| B |  |" in text
    assert "| C | 3 |" in text


def test_pptx_unreadable_table_and_chart_are_skipped(tmp_path):
    p = tmp_path / "broken.pptx"
    _pptx_deck_with_table_and_chart(p)
    from pptx import Presentation
    prs = Presentation(str(p))
    slide = prs.slides[0]
    for shape in list(slide.shapes):
        if getattr(shape, "has_table", False):
            tbl = shape._element.graphic.graphicData[0]
            tbl.getparent().remove(tbl)  # a table frame without a:tbl
        elif getattr(shape, "has_chart", False):
            chart_ref = shape._element.graphic.graphicData[0]
            chart_ref.set(
                "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id",
                "rIdMissing")
    prs.save(str(p))

    res = dp.parse_document(str(p))
    blocks = res["blocks"]
    assert blocks[0]["text"] == "Budget slide"
    assert blocks[1]["text"] == "Plain slide\nJust text here"


def _ruled_table(page, x0, y0, rows, col_w=120, row_h=24):
    ncols = max(len(r) for r in rows)
    x1 = x0 + col_w * ncols
    y1 = y0 + row_h * len(rows)
    for r in range(len(rows) + 1):
        page.draw_line((x0, y0 + r * row_h), (x1, y0 + r * row_h))
    for c in range(ncols + 1):
        page.draw_line((x0 + c * col_w, y0), (x0 + c * col_w, y1))
    for r, row in enumerate(rows):
        for c, val in enumerate(row):
            if val:
                page.insert_text((x0 + c * col_w + 4, y0 + r * row_h + 16), val)


def test_pdf_table_appended_to_page_block(tmp_path):
    fitz = pytest.importorskip("fitz")
    p = tmp_path / "tables.pdf"
    doc = fitz.open()
    page1 = doc.new_page()
    page1.insert_text((72, 72), "Hello from page one, plain text only")
    page2 = doc.new_page()
    page2.insert_text((72, 60), "Quarterly numbers below")
    _ruled_table(page2, 72, 100, [["Name", "Amount", "Note"],
                                  ["Alpha", "100", "first"],
                                  ["Beta", "200", "second"]])
    doc.save(str(p))
    doc.close()

    with fitz.open(str(p)) as d:
        before = [dp._normalize_text(pg.get_text("text") or "") for pg in d]

    res = dp.parse_document(str(p))
    blocks = res["blocks"]
    assert blocks[0]["text"] == before[0]
    b2 = blocks[1]["text"]
    assert b2.startswith(before[1])
    assert b2.endswith("| Name | Amount | Note |\n| --- | --- | --- |\n"
                       "| Alpha | 100 | first |\n| Beta | 200 | second |")
    assert "| Alpha | 100 | first |" in res["text"]


def test_pdf_degenerate_tables_not_emitted(tmp_path):
    fitz = pytest.importorskip("fitz")
    p = tmp_path / "degenerate.pdf"
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 60), "Page with a one-row grid and an empty grid")
    _ruled_table(pg, 72, 100, [["Only", "One", "Row"]])
    _ruled_table(pg, 72, 300, [["", ""], ["", ""], ["", ""]])
    doc.save(str(p))
    doc.close()
    with fitz.open(str(p)) as d:
        before = dp._normalize_text(d[0].get_text("text") or "")

    res = dp.parse_document(str(p))
    assert res["blocks"][0]["text"] == before
    assert "---" not in res["text"]


def test_pdf_find_tables_failure_keeps_page_text(tmp_path, monkeypatch):
    fitz = pytest.importorskip("fitz")
    p = tmp_path / "boom.pdf"
    doc = fitz.open()
    pg = doc.new_page()
    pg.insert_text((72, 60), "Text survives a table finder crash")
    _ruled_table(pg, 72, 100, [["A", "B"], ["1", "2"]])
    doc.save(str(p))
    doc.close()

    def boom(self, *a, **kw):
        raise RuntimeError("table finder exploded")

    monkeypatch.setattr(fitz.Page, "find_tables", boom)
    res = dp.parse_document(str(p))
    assert "Text survives a table finder crash" in res["blocks"][0]["text"]
    assert "---" not in res["text"]
