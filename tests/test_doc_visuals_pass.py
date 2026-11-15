"""One-off pass over PDF/PPTX already in the archive (doc-visuals-05, plan C8).

Offline: the real ``doc_vision.describe`` runs with its cache, but its OCR and backend call
(``doc_vision._ocr``, ``doc_vision._call``) and ``video_vision.availability`` are faked; the
embed path is faked. Files are PDF/PPTX built here.
"""
import io
import json
import os
import sqlite3

import pytest
from PIL import Image

from app.db.migrations import init_database
from app.services import doc_pictures, doc_vision, document_parser, video_vision
from app.services import document_ingest as di
from app.services import doc_visuals_pass as dvp

fitz = pytest.importorskip("fitz")
from pptx import Presentation  # noqa: E402
from pptx.util import Inches  # noqa: E402

MARK = "[зображення:"
CAPTION = "Звіт фонду за квартал"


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


def _pdf(path, colors, *, table=False):
    """Page 1: title + picture (+ table); page 2: plain text; page 3: title + another picture."""
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 60), f"Sales report {os.path.basename(str(path))}")
    p1.insert_text((72, 80), "Revenue grew in the third quarter")
    p1.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, colors[0]))
    if table:
        _ruled_table(p1, 72, 500, [["Name", "Amount"], ["Alpha", "100"], ["Beta", "200"]])
    p2 = doc.new_page()
    p2.insert_text((72, 60), "Second page with plain text only")
    p3 = doc.new_page()
    p3.insert_text((72, 60), "Costs chart")
    p3.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, colors[1]))
    doc.save(str(path))
    doc.close()
    return str(path)


def _pptx(path, color):
    prs = Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[1])
    s1.shapes.title.text = "Revenue"
    s1.placeholders[1].text = "Growth by region"
    s1.shapes.add_picture(io.BytesIO(_png(400, 300, color)), Inches(1), Inches(3), Inches(3), Inches(2))
    prs.save(str(path))
    return str(path)


def _hashes(path):
    return {p.image_hash for p in doc_pictures.extract(path)["pictures"]}


# ------------------------------------------------------------------ fixture

class Env:
    def __init__(self, db):
        self.db = db
        self.calls = []          # backend calls: (backend, image file)
        self.describe = []       # doc_vision.describe calls: {"hashes", "allow_claude", "probe"}
        self.embed_only = []
        self.enrich = []
        self.tg_embed = []
        self.local_ok = True
        self.ids = {}
        self.files = {}

    def row(self, tid):
        with sqlite3.connect(self.db) as c:
            c.row_factory = sqlite3.Row
            return dict(c.execute("SELECT * FROM transcriptions WHERE id=?", (tid,)).fetchone())

    def snapshot(self):
        with sqlite3.connect(self.db) as c:
            return (c.execute("SELECT * FROM transcriptions ORDER BY id").fetchall(),
                    c.execute("SELECT * FROM doc_picture_cache ORDER BY image_hash").fetchall())

    def cache_size(self):
        with sqlite3.connect(self.db) as c:
            return c.execute("SELECT COUNT(*) FROM doc_picture_cache").fetchone()[0]


def _insert(db, **cols):
    keys = ", ".join(cols)
    marks = ", ".join("?" * len(cols))
    with sqlite3.connect(db) as c:
        cur = c.execute(f"INSERT INTO transcriptions ({keys}) VALUES ({marks})", tuple(cols.values()))
        c.commit()
        return cur.lastrowid


def _tg_cols(path, caption, mid, **extra):
    parsed = document_parser.parse_document(path, filename=os.path.basename(path))
    body = parsed["text"]
    text = f"{caption}\n\n{body}" if caption else body
    cols = dict(source_type="telegram", source_name=f"[TG] Fund: {text[:20]}", file_path=path,
                transcript_text=text, doc_type=parsed["doc_type"],
                structure_json=json.dumps(parsed["blocks"], ensure_ascii=False),
                tg_chat_id=-100, tg_chat_title="Fund", tg_message_id=mid)
    cols.update(extra)
    return cols


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    init_database(db)
    e = Env(db)
    monkeypatch.setenv("DOC_VISION_BACKEND", "auto")
    monkeypatch.setattr(dvp, "_load_env", lambda: None)
    monkeypatch.setattr(doc_vision, "_ocr", lambda img: ("", []))

    def _call(job, backend, model):
        e.calls.append((backend, job.image_hash))
        return f"described by {backend} {job.image_hash[:8]}"

    monkeypatch.setattr(doc_vision, "_call", _call)
    monkeypatch.setattr(video_vision, "availability",
                        lambda backend=None: (e.local_ok if backend == "local" else True, "fake"))

    real_describe = doc_vision.describe

    def _describe(pictures, **kw):
        pictures = list(pictures)
        e.describe.append({"hashes": {p.image_hash for p in pictures},
                           "allow_claude": kw.get("allow_claude"), "probe": kw.get("recording_probe")})
        return real_describe(pictures, **kw)

    monkeypatch.setattr(doc_vision, "describe", _describe)
    monkeypatch.setattr(di, "_embed_only", lambda db_path, tid: e.embed_only.append(tid) or "sync")
    monkeypatch.setattr(di, "submit_enrichment", lambda *a, **k: e.enrich.append(a) or "queued")
    from app.services import embeddings
    from app.blueprints import telegram as tg

    def _chunk(db_path, tid, force=False):
        e.tg_embed.append((tid, force))
        return {"status": "embedded"}

    monkeypatch.setattr(embeddings, "chunk_and_embed_transcription", _chunk)
    monkeypatch.setattr(tg, "_link_entities", lambda db_path, tid: None)

    f = e.files
    f["doc_a"] = _pdf(tmp_path / "a.pdf", [(220, 20, 20), (20, 20, 220)], table=True)
    f["doc_b"] = _pptx(tmp_path / "b.pptx", (30, 160, 30))
    f["tg_c"] = _pdf(tmp_path / "c.pdf", [(200, 200, 20), (20, 200, 200)])
    f["tg_d"] = _pdf(tmp_path / "d.pdf", [(120, 20, 120), (250, 120, 20)])

    e.ids["doc_a"] = _insert(db, source_type="document", source_name="a.pdf", file_path=f["doc_a"],
                             transcript_text="Sales report old text", doc_type="pdf",
                             original_filename="a.pdf", title="Quarter report", mail_enrich=1,
                             summary_json='{"summary": "kept"}', content_hash="old")
    e.ids["doc_b"] = _insert(db, source_type="document", source_name="b.pptx", file_path=f["doc_b"],
                             transcript_text="Revenue old", doc_type="pptx",
                             original_filename="b.pptx", title="Deck", mail_enrich=0,
                             content_hash="old-b")
    e.ids["tg_c"] = _insert(db, **_tg_cols(f["tg_c"], CAPTION, 1))
    e.ids["tg_d"] = _insert(db, **_tg_cols(f["tg_d"], "", 2, mail_enrich=0))
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO action_items (transcription_id, task) VALUES (?, 'call the bank')",
                  (e.ids["doc_a"],))
        c.commit()
    return e


def _no_recording():
    return False


# ------------------------------------------------------------------ dry run

def test_dry_run_counts_and_changes_nothing(env):
    before = env.snapshot()
    res = dvp.run(env.db, dry_run=True, recording_probe=_no_recording)

    claude = _hashes(env.files["doc_a"]) | _hashes(env.files["tg_c"])
    local = _hashes(env.files["doc_b"]) | _hashes(env.files["tg_d"])
    assert res["documents"] == 4
    assert res["to_claude"] == len(claude)
    assert res["to_local"] == len(local), "mail_enrich = 0 pictures are counted local"
    assert res["est_cost_usd"] == doc_vision.estimate_cost(len(claude))
    assert res["cached"] == 0 and res["file_missing"] == 0
    assert res["to_rewrite"] == 4
    for key in ("found", "small", "repeated", "over_budget"):
        assert key in res
    assert env.calls == [], "a dry run calls no backend"
    assert env.snapshot() == before, "a dry run writes nothing (rows and cache)"
    assert env.embed_only == [] and env.enrich == [] and env.tg_embed == []


# ------------------------------------------------------------------ real run (red test)

def test_real_run_rewrites_document_and_telegram_rows(env, monkeypatch):
    from app.blueprints import telegram as tg
    used = {"update_in_place": [], "parse_doc_media": []}
    real_update, real_parse = di.update_in_place, tg.parse_doc_media

    def _update(db_path, tid, path, **kw):
        used["update_in_place"].append(tid)
        return real_update(db_path, tid, path, **kw)

    def _parse(path, **kw):
        used["parse_doc_media"].append(os.path.basename(path))
        return real_parse(path, **kw)

    monkeypatch.setattr(di, "update_in_place", _update)
    monkeypatch.setattr(tg, "parse_doc_media", _parse)

    a_before = env.row(env.ids["doc_a"])
    res = dvp.run(env.db, dry_run=False, recording_probe=_no_recording)
    assert res["rewritten"] == 4, res
    assert res["errors"] == 0 and res["pending"] == 0
    assert res["described"] == res["to_claude"] + res["to_local"]

    a = env.row(env.ids["doc_a"])
    blocks = json.loads(a["structure_json"])
    page1 = [b["text"] for b in blocks if b.get("page") == 1][-1]
    page3 = [b["text"] for b in blocks if b.get("page") == 3][-1]
    assert "| Name | Amount |" in page1, "the PDF table lands in its page block"
    assert MARK in page1 and MARK in page3 and "described by claude" in page1
    assert a["transcript_text"].count(MARK) == 2
    for col in ("title", "summary_json", "category_id", "file_path", "source_name"):
        assert a[col] == a_before[col], col
    assert env.enrich == [], "no enrichment job (no card, no summary, no tasks)"
    assert env.ids["doc_a"] in env.embed_only, "chunks rebuilt through the embed path"
    with sqlite3.connect(env.db) as c:
        assert c.execute("SELECT task FROM action_items WHERE transcription_id=?",
                         (env.ids["doc_a"],)).fetchall() == [("call the bank",)]

    c_row = env.row(env.ids["tg_c"])
    assert c_row["transcript_text"].startswith(CAPTION + "\n\n"), "the caption stays in front"
    assert c_row["transcript_text"].count(MARK) == 2
    assert MARK in c_row["structure_json"]
    assert (env.ids["tg_c"], True) in env.tg_embed, "re-indexed like the Telegram path"
    assert c_row["source_name"].startswith("[TG] Fund: ")
    d_row = env.row(env.ids["tg_d"])
    assert MARK in d_row["transcript_text"] and not d_row["transcript_text"].startswith(CAPTION)

    assert set(used["update_in_place"]) == {env.ids["doc_a"], env.ids["doc_b"]}
    assert set(used["parse_doc_media"]) == {"c.pdf", "d.pdf"}


def test_allow_claude_follows_mail_enrich_for_every_row(env):
    dvp.run(env.db, dry_run=False, recording_probe=_no_recording)

    def allow_for(key):
        hs = _hashes(env.files[key])
        seen = [c["allow_claude"] for c in env.describe if c["hashes"] & hs]
        assert seen, key
        return set(seen)

    assert allow_for("doc_a") == {True}, "mail_enrich = 1"
    assert allow_for("tg_c") == {True}, "mail_enrich NULL"
    assert allow_for("doc_b") == {False}, "document with mail_enrich = 0"
    assert allow_for("tg_d") == {False}, "Telegram row with mail_enrich = 0"
    local = _hashes(env.files["doc_b"]) | _hashes(env.files["tg_d"])
    assert {h for b, h in env.calls if b == "claude"}.isdisjoint(local)


# ------------------------------------------------------------------ recording

def test_recording_at_start_refuses_before_reading(env, monkeypatch, capsys):
    before = env.snapshot()
    monkeypatch.setattr(dvp, "app_recording_probe", lambda: True)
    monkeypatch.setattr(doc_pictures, "extract",
                        lambda *a, **k: pytest.fail("a refused pass must not read files"))
    code = dvp.main(["run", "--yes", "--db", env.db])
    assert code == 2
    out = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert len(out) == 1 and "recording" in out[0].lower()
    assert env.snapshot() == before


def test_recording_mid_run_stops_before_next_record(env, monkeypatch):
    rec = {"on": False}

    def probe():
        return rec["on"]

    def _embed(db_path, tid):
        env.embed_only.append(tid)
        rec["on"] = True          # a recording starts right after the first record is written
        return "sync"

    monkeypatch.setattr(di, "_embed_only", _embed)
    monkeypatch.setattr(dvp, "app_recording_probe", probe)
    code = dvp.main(["run", "--yes", "--db", env.db])
    assert code == 2
    assert MARK in env.row(env.ids["doc_a"])["transcript_text"], "what was done stays"
    for key in ("doc_b", "tg_c", "tg_d"):
        assert MARK not in env.row(env.ids[key])["transcript_text"], key
    assert env.describe and all(c["probe"] is probe for c in env.describe), \
        "doc_vision gets the pass's own probe"


def test_app_recording_probe_asks_the_running_app(monkeypatch):
    import httpx

    class Resp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            return self._body

    def refused(*a, **k):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(httpx, "get", refused)
    assert dvp.app_recording_probe() is False, "nothing listens: no app, no recording"
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(200, {"success": True, "active": True}))
    assert dvp.app_recording_probe() is True
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(200, {"success": True, "active": False}))
    assert dvp.app_recording_probe() is False
    monkeypatch.setattr(httpx, "get", lambda *a, **k: Resp(503, {"success": False}))
    assert dvp.app_recording_probe() is True, "any other answer refuses"

    def boom(*a, **k):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(httpx, "get", boom)
    assert dvp.app_recording_probe() is True


# ------------------------------------------------------------------ confirmation

def test_run_without_yes_asks_on_a_tty_and_refuses_without_one(env, monkeypatch):
    monkeypatch.setattr(dvp, "app_recording_probe", _no_recording)
    before = env.snapshot()
    monkeypatch.setattr(dvp.sys.stdin, "isatty", lambda: False, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("no prompt without a TTY"))
    assert dvp.main(["run", "--db", env.db]) != 0
    assert env.snapshot() == before

    monkeypatch.setattr(dvp.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda *a: "no")
    assert dvp.main(["run", "--db", env.db]) != 0
    assert env.snapshot() == before

    monkeypatch.setattr("builtins.input", lambda *a: "yes")
    assert dvp.main(["run", "--db", env.db]) == 0
    assert MARK in env.row(env.ids["doc_a"])["transcript_text"]


# ------------------------------------------------------------------ idempotency, pending

def test_second_run_changes_nothing_and_pending_is_picked_up_later(env):
    env.local_ok = False                     # Ollama off: local pictures wait
    first = dvp.run(env.db, dry_run=False, recording_probe=_no_recording)
    local = _hashes(env.files["doc_b"]) | _hashes(env.files["tg_d"])
    assert first["pending"] == len(local)
    assert MARK not in env.row(env.ids["doc_b"])["transcript_text"]

    env.local_ok = True
    second = dvp.run(env.db, dry_run=False, recording_probe=_no_recording)
    assert second["to_local"] == len(local) and second["to_claude"] == 0
    assert second["pending"] == 0
    assert MARK in env.row(env.ids["doc_b"])["transcript_text"]
    assert MARK in env.row(env.ids["tg_d"])["transcript_text"]

    before, n_calls = env.snapshot(), len(env.calls)
    embeds = (len(env.embed_only), len(env.tg_embed))
    again = dvp.run(env.db, dry_run=False, recording_probe=_no_recording)
    assert again["to_claude"] == again["to_local"] == again["to_rewrite"] == 0, again
    assert again["rewritten"] == 0
    assert env.snapshot() == before and len(env.calls) == n_calls
    assert (len(env.embed_only), len(env.tg_embed)) == embeds


# ------------------------------------------------------------------ selection

def test_selection_skips_deleted_duplicates_missing_and_counts_errors(env, tmp_path):
    db = env.db
    deleted = _insert(db, source_type="document", source_name="x.pdf", file_path=env.files["doc_a"],
                      transcript_text="old", doc_type="pdf", deleted_at="2026-01-01")
    dup = _insert(db, source_type="document", source_name="y.pdf", file_path=env.files["doc_a"],
                  transcript_text="old", doc_type="pdf", duplicate_of=env.ids["doc_a"])
    gone = _insert(db, source_type="document", source_name="gone.pdf",
                   file_path=str(tmp_path / "gone.pdf"), transcript_text="old", doc_type="pdf")
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"not a pdf at all")
    bad = _insert(db, source_type="document", source_name="broken.pdf", file_path=str(broken),
                  transcript_text="old", doc_type="pdf", original_filename="broken.pdf")

    res = dvp.run(db, dry_run=False, recording_probe=_no_recording)
    assert res["file_missing"] == 1
    assert res["errors"] == 1, "one broken file is counted"
    assert res["rewritten"] == 4, "and the rest is still rewritten"
    for tid in (deleted, dup, gone, bad):
        assert env.row(tid)["transcript_text"] == "old", tid

    assert dvp.run(db, dry_run=True, recording_probe=_no_recording, limit=1)["documents"] == 1
    tg_only = dvp.run(db, dry_run=True, recording_probe=_no_recording, kind="telegram")
    assert tg_only["documents"] == 2
    docs_only = dvp.run(db, dry_run=True, recording_probe=_no_recording, kind="document")
    assert docs_only["documents"] == 4


def test_unknown_telegram_caption_is_left_and_all_unknown_is_a_wall(env):
    with sqlite3.connect(env.db) as c:
        c.execute("UPDATE transcriptions SET transcript_text = 'something else entirely' "
                  "WHERE source_type = 'telegram'")
        c.commit()
    before = env.snapshot()
    res = dvp.run(env.db, dry_run=False, recording_probe=_no_recording)
    assert res["caption_unknown"] == 2
    assert res.get("error"), "every Telegram row unknown: a wall, not a rewrite"
    assert env.snapshot() == before


# ------------------------------------------------------------------ repair round 1: shared picture

def test_dry_run_with_a_picture_shared_by_two_records_calls_no_backend(env, tmp_path):
    import shutil
    copy = str(tmp_path / "c_copy.pdf")
    shutil.copyfile(env.files["tg_c"], copy)
    assert _hashes(copy) == _hashes(env.files["tg_c"])
    _insert(env.db, **_tg_cols(copy, "second chat", 3))
    before = env.snapshot()
    res = dvp.run(env.db, dry_run=True, recording_probe=_no_recording)
    assert env.calls == [] and env.snapshot() == before, \
        "repair round 1: a dry run with a shared picture calls no backend and writes nothing"
    assert res["to_claude"] == len(_hashes(env.files["doc_a"]) | _hashes(env.files["tg_c"])), \
        "a shared picture is counted once"
    assert res["to_rewrite"] == 5
