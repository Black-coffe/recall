"""Picture descriptions wired into document ingest and the Telegram document path (doc-visuals-04).

Offline: ``doc_vision.describe`` is faked (no OCR, no backend); ``doc_pictures.extract`` is real
unless a test says otherwise, on PDF/PPTX files built here.
"""
import io
import json
import os
import shutil
import sqlite3

import pytest
from flask import Flask
from PIL import Image

from app.db.migrations import init_database
from app.services import doc_pictures, doc_vision
from app.services import document_ingest as di

fitz = pytest.importorskip("fitz")
from pptx import Presentation  # noqa: E402
from pptx.util import Inches  # noqa: E402

MARK = "[зображення:"


# ------------------------------------------------------------------ builders

def _png(w, h, color):
    img = Image.new("RGB", (w, h), color)
    for x in range(min(w, 60)):
        img.putpixel((x, 0), (0, 0, 0))
        img.putpixel((x, 1), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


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
            page.insert_text((x0 + c * col_w + 4, y0 + r * row_h + 16), val)


def _pdf(path, *, table=False):
    """Page 1: title + picture; page 2: plain text; page 3: title + another picture."""
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 60), "Sales report")
    p1.insert_text((72, 80), "Revenue grew in the third quarter")
    p1.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, (220, 20, 20)))
    if table:
        _ruled_table(p1, 72, 500, [["Name", "Amount"], ["Alpha", "100"], ["Beta", "200"]])
    p2 = doc.new_page()
    p2.insert_text((72, 60), "Second page with plain text only")
    p3 = doc.new_page()
    p3.insert_text((72, 60), "Costs chart")
    p3.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, (20, 20, 220)))
    doc.save(str(path))
    doc.close()
    return str(path)


def _pptx(path):
    """Slide 1 titled «Revenue», slide 2 untitled; the same picture on both."""
    blob = _png(400, 300, (30, 160, 30))
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "Revenue"
    s1.placeholders[1].text = "Growth by region"
    s1.shapes.add_picture(io.BytesIO(blob), Inches(1), Inches(3), Inches(3), Inches(2))
    s2 = prs.slides.add_slide(prs.slide_layouts[6])  # blank: no title placeholder
    tb = s2.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))
    tb.text_frame.text = "Untitled slide body"
    s2.shapes.add_picture(io.BytesIO(blob), Inches(1), Inches(3), Inches(3), Inches(2))
    prs.save(str(path))
    return str(path)


class FakeVision:
    """Stands in for ``doc_vision.describe``: records each call, describes each hash or none."""

    def __init__(self, describe=True):
        self.calls = []
        self.describe = describe

    def __call__(self, pictures, *, db_path, allow_claude, text_filter=None, recording_probe=None):
        pictures = list(pictures)
        self.calls.append({"allow_claude": allow_claude, "text_filter": text_filter,
                           "db_path": db_path, "n": len(pictures)})
        out = {}
        if self.describe:
            for p in pictures:
                out.setdefault(p.image_hash, f"chart number {len(out) + 1} with bars")
        return {"descriptions": out, "stats": {"cached": 0, "claude": 0, "local": len(out),
                                               "pending": 0, "failed": 0, "no_ocr": 0, "off": False}}


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "t.db")
    init_database(path)
    calls = {"enrich": 0, "embed": 0}

    def _enrich(*a, **k):
        calls["enrich"] += 1
        return "queued"

    def _embed(*a, **k):
        calls["embed"] += 1
        return "queued"

    monkeypatch.setattr(di, "submit_enrichment", _enrich)
    monkeypatch.setattr(di, "_embed_only", _embed)
    return path, calls


def _row(path, tid):
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        return dict(c.execute("SELECT * FROM transcriptions WHERE id=?", (tid,)).fetchone())


def _block(row, page):
    blocks = [b for b in json.loads(row["structure_json"]) if b.get("page") == page]
    return blocks[-1]["text"] if blocks else ""


# ------------------------------------------------------------------ ingest_file

def test_pdf_and_pptx_descriptions_land_in_their_blocks(db, tmp_path, monkeypatch):
    path, calls = db
    fake = FakeVision()
    monkeypatch.setattr(doc_vision, "describe", fake)

    r = di.ingest_file(path, _pdf(tmp_path / "report.pdf"), original_name="report.pdf", enrich=True)
    assert r["status"] == "created"
    row = _row(path, r["transcription_id"])
    assert "[зображення: Sales report]\nchart number 1 with bars" in _block(row, 1)
    assert "[зображення: Costs chart]\nchart number 2 with bars" in _block(row, 3)
    assert MARK not in _block(row, 2)
    assert row["transcript_text"].count(MARK) == 2
    assert calls["enrich"] == 1, "the embed path is submitted as before"
    assert fake.calls[-1]["allow_claude"] is True

    r = di.ingest_file(path, _pptx(tmp_path / "deck.pptx"), original_name="deck.pptx", enrich=True)
    assert r["status"] == "created"
    row = _row(path, r["transcription_id"])
    assert "[зображення: Revenue]\nchart number 1 with bars" in _block(row, 1)
    assert "[зображення: слайд 2]\nchart number 1 with bars" in _block(row, 2), \
        "an untitled slide is named by its number"
    assert row["transcript_text"].count(MARK) == 2, "one marker per occurrence"
    assert calls["enrich"] == 2


def test_no_claude_record_describes_pictures_locally_only(db, tmp_path, monkeypatch):
    path, calls = db
    fake = FakeVision()
    monkeypatch.setattr(doc_vision, "describe", fake)
    flt = lambda t: t.replace("Revenue", "[MASKED]")  # noqa: E731

    r = di.ingest_file(path, _pdf(tmp_path / "a.pdf"), original_name="a.pdf", enrich=False,
                       text_filter=flt)
    assert r["status"] == "created"
    assert fake.calls, "describe_visuals did not reach doc_vision.describe"
    assert fake.calls[-1]["allow_claude"] is False
    assert fake.calls[-1]["text_filter"] is flt
    assert calls["enrich"] == 0

    # documents.reparse of a record marked «без Claude» (mail_enrich = 0) from a masking channel
    from app.blueprints import documents
    from app.services import mail_parse
    tid = r["transcription_id"]
    with sqlite3.connect(path) as c:
        c.execute("UPDATE transcriptions SET mail_enrich = 0 WHERE id = ?", (tid,))
        c.execute("INSERT INTO mail_attachments (email_tid, document_tid, filename) VALUES (?, ?, 'a.pdf')",
                  (tid + 1000, tid))
        c.commit()
    fake.calls.clear()
    out = documents.reparse(path, tid)
    assert out["success"] is True
    assert fake.calls and fake.calls[-1]["allow_claude"] is False
    assert fake.calls[-1]["text_filter"] is mail_parse.mask
    assert calls["enrich"] == 0 and calls["embed"] == 1

    # pictures may go to Claude while the record itself is not enriched
    fake.calls.clear()
    r = di.ingest_file(path, _pptx(tmp_path / "b.pptx"), original_name="b.pptx", enrich=False,
                       visual_claude=True)
    assert r["status"] == "created"
    assert fake.calls[-1]["allow_claude"] is True
    assert calls["enrich"] == 0, "no enrichment job without enrich"


def test_same_file_with_or_without_descriptions_has_the_same_hash(db, tmp_path, monkeypatch):
    path, _ = db
    src = _pdf(tmp_path / "a.pdf")
    monkeypatch.setattr(doc_vision, "describe", FakeVision())
    r1 = di.ingest_file(path, src, original_name="a.pdf")
    row = _row(path, r1["transcription_id"])
    assert MARK in row["transcript_text"]
    plain = di.document_parser.parse_document(src, filename="a.pdf")
    assert row["content_hash"] == plain["content_hash"], "hash of the text before descriptions"

    copy = str(tmp_path / "copy.pdf")
    shutil.copyfile(src, copy)
    monkeypatch.setattr(doc_vision, "describe", FakeVision(describe=False))
    r2 = di.ingest_file(path, copy, original_name="copy.pdf")
    assert r2 == {"status": "duplicate", "transcription_id": r1["transcription_id"]}


def test_update_in_place_adds_a_description_that_became_available(db, tmp_path, monkeypatch):
    path, calls = db
    src = _pdf(tmp_path / "a.pdf")
    monkeypatch.setattr(doc_vision, "describe", FakeVision(describe=False))
    tid = di.ingest_file(path, src, original_name="a.pdf", enrich=False)["transcription_id"]
    assert MARK not in _row(path, tid)["transcript_text"]

    monkeypatch.setattr(doc_vision, "describe", FakeVision())
    r = di.update_in_place(path, tid, src, enrich=False)
    assert r["status"] == "updated"
    assert MARK in _row(path, tid)["transcript_text"]
    assert calls["embed"] == 1

    r = di.update_in_place(path, tid, src, enrich=False)
    assert r["status"] == "unchanged"
    assert calls["embed"] == 1 and calls["enrich"] == 0, "an unchanged record submits nothing"


# ------------------------------------------------------------------ describe_visuals

def test_describe_visuals_reads_settings_per_call_and_skips_other_types(tmp_path, monkeypatch):
    seen = []

    def _extract(p, **kw):
        seen.append(kw)
        return {"pictures": [], "stats": {"found": 0, "error": False}}

    monkeypatch.setattr(doc_pictures, "extract", _extract)
    monkeypatch.setattr(doc_vision, "describe", FakeVision())
    parsed = {"text": "x", "doc_type": "pdf", "blocks": [{"text": "x", "page": 1, "section": None}]}
    monkeypatch.setenv("DOC_VISION_MIN_PX", "10")
    monkeypatch.setenv("DOC_VISION_MAX_PER_DOC", "2")
    monkeypatch.setenv("DOC_VISION_REPEAT_PAGES", "5")
    di.describe_visuals(parsed, str(tmp_path / "a.pdf"), db_path="unused.db", allow_claude=False)
    monkeypatch.setenv("DOC_VISION_MIN_PX", "300")
    di.describe_visuals(parsed, str(tmp_path / "a.pptx"), db_path="unused.db", allow_claude=False)
    assert seen == [{"min_px": 10, "max_per_doc": 2, "repeat_pages": 5},
                    {"min_px": 300, "max_per_doc": 2, "repeat_pages": 5}]

    for name in ("a.docx", "a.xlsx", "a.txt", "a.jpg"):
        assert isinstance(di.describe_visuals(dict(parsed), str(tmp_path / name), db_path="unused.db",
                                              allow_claude=True), dict)
    assert len(seen) == 2, "only PDF and PPTX are looked at"
    assert parsed["text"] == "x"


@pytest.mark.parametrize("where", ["extract", "describe"])
def test_failure_inside_visuals_keeps_the_ingest(db, tmp_path, monkeypatch, where):
    path, calls = db

    def _boom(*a, **k):
        raise RuntimeError("vision exploded")

    if where == "extract":
        monkeypatch.setattr(doc_pictures, "extract", _boom)
        monkeypatch.setattr(doc_vision, "describe", FakeVision())
    else:
        monkeypatch.setattr(doc_vision, "describe", _boom)
    src = _pdf(tmp_path / "a.pdf")
    r = di.ingest_file(path, src, original_name="a.pdf")
    assert r["status"] == "created"
    plain = di.document_parser.parse_document(src, filename="a.pdf")
    assert _row(path, r["transcription_id"])["transcript_text"] == plain["text"]
    assert calls["enrich"] == 1


# ------------------------------------------------------------------ Telegram

@pytest.fixture
def tg_app(tmp_path, monkeypatch):
    from app.blueprints import telegram as tg
    monkeypatch.setenv("TELEGRAM_CONTROL_TOKEN", "testtoken")
    path = str(tmp_path / "tg.db")
    init_database(path)
    media = tmp_path / "media"
    media.mkdir()
    app = Flask(__name__)
    app.config.update(DATABASE=path, TELEGRAM_CONTROL_HOST="127.0.0.1",
                      TELEGRAM_CONTROL_PORT=5599, TELEGRAM_MEDIA_DIR=str(media))
    app.register_blueprint(tg.telegram_bp)
    monkeypatch.setattr(tg, "_submit_embed_only", lambda *a, **k: "skipped")
    seen = []
    real = tg.parse_doc_media

    def _spy(p, *, db_path, **kw):
        seen.append((os.path.basename(p), db_path))
        return real(p, db_path=db_path, **kw)

    monkeypatch.setattr(tg, "parse_doc_media", _spy)
    return app, media, seen


def _xlsx(path):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "Budget"
    ws.append(["Item", "Cost"])
    ws.append(["Rent", 100])
    ws.append(["Food", 50])
    wb.save(str(path))
    return str(path)


def _post(app, file_path, mid):
    r = app.test_client().post(
        "/api/telegram/ingest",
        json={"kind": "document", "file_path": file_path, "chat_id": -100, "message_id": mid,
              "chat_title": "Fund"},
        headers={"X-Telegram-Token": "testtoken"})
    body = r.get_json()
    assert r.status_code == 200 and body["success"], body
    with sqlite3.connect(app.config["DATABASE"]) as c:
        return c.execute("SELECT transcript_text, model_used FROM transcriptions WHERE id=?",
                         (body["transcription_id"],)).fetchone()


def test_telegram_document_gets_tables_pictures_and_table_description(tg_app, monkeypatch):
    from app.services import text_polishing
    app, media, seen = tg_app
    monkeypatch.setattr(doc_vision, "describe", FakeVision())
    monkeypatch.setattr(text_polishing, "is_available", lambda: True)
    monkeypatch.setattr(text_polishing, "describe_sheets",
                        lambda sheets: {"descriptions": ["Monthly household costs"]})

    text, model = _post(app, _pdf(media / "deck.pdf", table=True), 1)
    assert "| Name | Amount |" in text
    assert "[зображення: Sales report]\nchart number 1 with bars" in text
    assert model is None

    text, _ = _post(app, _xlsx(media / "budget.xlsx"), 2)
    assert "Monthly household costs" in text and "| Item | Cost |" in text
    assert [s[0] for s in seen] == ["deck.pdf", "budget.xlsx"]
    assert all(s[1] == app.config["DATABASE"] for s in seen)


def test_telegram_document_without_a_key_degrades_to_plain_parse(tg_app, monkeypatch):
    from app.services import video_vision
    app, media, seen = tg_app
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(video_vision, "availability", lambda backend=None: (False, "unavailable"))

    text, model = _post(app, _pdf(media / "deck.pdf", table=True), 1)
    assert "| Name | Amount |" in text and MARK not in text
    assert model is None
    text, model = _post(app, _xlsx(media / "budget.xlsx"), 2)
    assert "| Item | Cost |" in text and "[Опис таблиці" not in text
    assert model is None
    assert len(seen) == 2


# ------------------------------------------------------------------ repair round 1: masked label

def _secret_title_pdf(path, first_line):
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 60), first_line)
    p1.insert_text((72, 80), "Quarter numbers below")
    p1.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, (10, 90, 200)))
    doc.save(str(path))
    doc.close()
    return str(path)


def test_picture_label_passes_the_masks_of_its_block(db, tmp_path, monkeypatch):
    from app.services import mail_parse
    secret = "Hunter2Secret9x"
    path, _calls = db
    monkeypatch.setattr(doc_vision, "describe", FakeVision())
    r = di.ingest_file(path, _secret_title_pdf(tmp_path / "m.pdf", f"Password: {secret}"),
                       original_name="m.pdf", enrich=False, text_filter=mail_parse.mask)
    assert r["status"] == "created", r
    row = _row(path, r["transcription_id"])
    assert row["transcript_text"].count(MARK) == 1
    assert secret not in row["transcript_text"] and secret not in (row["structure_json"] or ""), \
        "repair round 1: the picture label passes the masks of its block"


# ------------------------------------------------------------------ private chats stay local

def _post_from(app, file_path, mid, chat_id):
    r = app.test_client().post(
        "/api/telegram/ingest",
        json={"kind": "document", "file_path": file_path, "chat_id": chat_id, "message_id": mid,
              "chat_title": "Chat"},
        headers={"X-Telegram-Token": "testtoken"})
    assert r.status_code == 200 and r.get_json()["success"], r.get_json()


def test_private_chat_pictures_never_go_to_claude(tg_app, monkeypatch):
    app, media, _ = tg_app
    fake = FakeVision()
    monkeypatch.setattr(doc_vision, "describe", fake)
    with sqlite3.connect(app.config["DATABASE"]) as c:
        c.execute("INSERT INTO tg_monitored_chats (chat_id, title, chat_type, enabled) "
                  "VALUES (44573090, 'Friend', 'user', 1), (-100, 'Fund', 'group', 1)")
    _post_from(app, _pdf(media / "private.pdf"), 1, 44573090)
    _post_from(app, _pdf(media / "group.pdf"), 2, -100)
    _post_from(app, _pdf(media / "unknown_user.pdf"), 3, 777)
    assert [c["allow_claude"] for c in fake.calls] == [False, True, False]


def test_private_chat_rule_edges(tmp_path, monkeypatch):
    from app.blueprints import telegram as tg
    path = str(tmp_path / "r.db")
    init_database(path)
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO tg_monitored_chats (chat_id, title, chat_type, enabled) "
                  "VALUES (5, 'Friend', 'user', 1), (-7, 'Team', 'group', 1), "
                  "(-1001, 'News', 'channel', 1)")
    assert tg.pictures_allow_claude(path, 5) is False
    assert tg.pictures_allow_claude(path, -7) is True
    assert tg.pictures_allow_claude(path, -1001) is True
    assert tg.pictures_allow_claude(path, 42) is False, "unknown positive id is a user"
    assert tg.pictures_allow_claude(path, -42) is True
    assert tg.pictures_allow_claude(path, None) is False
    assert tg.pictures_allow_claude(str(tmp_path / "missing" / "x.db"), -7) is False, "fail closed"


def test_pass_keeps_private_chat_rows_local(tmp_path, monkeypatch):
    from app.services import doc_visuals_pass as dvp
    path = str(tmp_path / "p.db")
    init_database(path)
    pdf = _pdf(tmp_path / "p.pdf")
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO tg_monitored_chats (chat_id, title, chat_type, enabled) "
                  "VALUES (5, 'Friend', 'user', 1), (-7, 'Team', 'group', 1)")
        for chat in (5, -7):
            c.execute("INSERT INTO transcriptions (source_type, source_name, file_path, "
                      "transcript_text, doc_type, tg_chat_id, tg_chat_title, tg_message_id) "
                      "VALUES ('telegram', 'x', ?, 'body', 'pdf', ?, 'c', 1)", (pdf, chat))
    rows = {r["tg_chat_id"]: r for r in dvp._select(path, "telegram", None)}
    allow = {chat: dvp._allow_claude(path, rows[chat]) for chat in (5, -7)}
    assert allow == {5: False, -7: True}


def test_group_in_a_private_direction_keeps_pictures_local(tmp_path, monkeypatch):
    from app.blueprints import telegram as tg
    monkeypatch.setenv("RECALL_PRIVATE_CATEGORIES", "Таємне")
    path = str(tmp_path / "d.db")
    init_database(path)
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO categories (id, name, name_norm, parent_id) "
                  "VALUES (901, 'Таємне', 'таємне', NULL), (902, 'Сімʼя-x', 'сімʼя-x', 901), "
                  "(903, 'Робота-x', 'робота-x', NULL)")
        c.execute("INSERT INTO tg_monitored_chats (chat_id, title, chat_type, enabled, category_id) "
                  "VALUES (-11, 'Family', 'group', 1, 902), (-12, 'Work', 'group', 1, 903), "
                  "(-13, 'Loose', 'group', 1, NULL)")
    assert tg.pictures_allow_claude(path, -11) is False, "child of a private direction"
    assert tg.pictures_allow_claude(path, -12) is True
    assert tg.pictures_allow_claude(path, -13) is True


def test_positive_chat_id_is_private_whatever_its_type(tmp_path):
    from app.blueprints import telegram as tg
    path = str(tmp_path / "pos.db")
    init_database(path)
    with sqlite3.connect(path) as c:
        c.execute("INSERT INTO tg_monitored_chats (chat_id, title, chat_type, enabled) "
                  "VALUES (77, 'Odd', 'group', 1), (78, 'Odd2', 'chat', 1), (-79, 'Team', 'group', 1)")
    assert tg.pictures_allow_claude(path, 77) is False
    assert tg.pictures_allow_claude(path, 78) is False
    assert tg.pictures_allow_claude(path, -79) is True
