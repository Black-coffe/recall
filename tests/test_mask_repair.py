"""Targeted repair of picture descriptions damaged by the old masker (mask-repair-other-1129 S1).

Offline: PDFs are built here; OCR, the backend call and backend availability of ``doc_vision``
are faked, and so is the embed step (it writes one chunk holding the record text, so the
"chunks" a search reads follow the rebuilt text).
"""
import importlib.util
import io
import json
import os
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from app.db.migrations import init_database
from app.services import doc_pictures, doc_vision, video_vision
from app.services import document_ingest as di
from app.services import mask_repair as mr
from app.services.screen_secrets import MASK

fitz = pytest.importorskip("fitz")

CAPTION = "Звіт фонду за квартал"
DAMAGED = f"Діаграма продажі{MASK} по регіонах, Me{MASK}{MASK}age board"
CLEAN = "Таблиця витрат по місяцях"
SECRET = "hunter2"


def _png(w, h, color):
    img = Image.new("RGB", (w, h), color)
    for x in range(min(w, 60)):
        img.putpixel((x, 0), (0, 0, 0))
        img.putpixel((x, 1), (255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _pdf(path, colors):
    doc = fitz.open()
    p1 = doc.new_page()
    p1.insert_text((72, 60), f"Sales report {os.path.basename(str(path))}")
    p1.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, colors[0]))
    p2 = doc.new_page()
    p2.insert_text((72, 60), "Costs chart")
    p2.insert_image(fitz.Rect(100, 150, 400, 450), stream=_png(300, 300, colors[1]))
    doc.save(str(path))
    doc.close()
    return str(path)


def _hashes(path):
    return [p.image_hash for p in doc_pictures.extract(path)["pictures"]]


def _no_recording():
    return False


class Env:
    def __init__(self, db):
        self.db = db
        self.calls = []
        self.answers = {}          # image_hash -> answer of the fake backend ("" = failure)
        self.enrich = []
        self.ids = {}
        self.files = {}
        self.pics = {}

    def row(self, tid):
        with sqlite3.connect(self.db) as c:
            c.row_factory = sqlite3.Row
            return dict(c.execute("SELECT * FROM transcriptions WHERE id=?", (tid,)).fetchone())

    def chunks(self, tid):
        with sqlite3.connect(self.db) as c:
            return [r[0] for r in c.execute(
                "SELECT text FROM chunks WHERE transcription_id=? ORDER BY chunk_index", (tid,))]

    def cache(self, h):
        with sqlite3.connect(self.db) as c:
            return c.execute("SELECT description, backend FROM doc_picture_cache WHERE image_hash=?",
                             (h,)).fetchone()

    def snapshot(self):
        with sqlite3.connect(self.db) as c:
            return (c.execute("SELECT * FROM transcriptions ORDER BY id").fetchall(),
                    c.execute("SELECT * FROM doc_picture_cache ORDER BY image_hash").fetchall(),
                    c.execute("SELECT transcription_id, chunk_index, text FROM chunks "
                              "ORDER BY transcription_id, chunk_index").fetchall())


def _insert(db, **cols):
    keys = ", ".join(cols)
    marks = ", ".join("?" * len(cols))
    with sqlite3.connect(db) as c:
        cur = c.execute(f"INSERT INTO transcriptions ({keys}) VALUES ({marks})", tuple(cols.values()))
        c.commit()
        return cur.lastrowid


def _write_chunk(db, tid):
    with sqlite3.connect(db) as c:
        text = c.execute("SELECT transcript_text FROM transcriptions WHERE id=?", (tid,)).fetchone()[0]
        c.execute("DELETE FROM chunks WHERE transcription_id=?", (tid,))
        c.execute("INSERT INTO chunks (transcription_id, chunk_index, text) VALUES (?, 0, ?)",
                  (tid, text))
        c.commit()


def _seed_cache(db, rows):
    with sqlite3.connect(db) as c:
        c.executemany("INSERT OR REPLACE INTO doc_picture_cache (image_hash, description, backend, "
                      "model, created_at) VALUES (?, ?, ?, 'old', '2026-01-01')", rows)
        c.commit()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "t.db")
    init_database(db)
    e = Env(db)
    monkeypatch.setenv("DOC_VISION_BACKEND", "auto")
    monkeypatch.setattr(doc_vision, "_ocr", lambda img: ("", []))

    def _call(job, backend, model):
        e.calls.append((backend, job.image_hash))
        return e.answers.get(job.image_hash, f"new {backend} description {job.image_hash[:8]}")

    monkeypatch.setattr(doc_vision, "_call", _call)
    monkeypatch.setattr(video_vision, "availability", lambda backend=None: (True, "fake"))
    monkeypatch.setattr(di, "_embed_only", lambda db_path, tid: _write_chunk(db_path, tid) or "sync")
    monkeypatch.setattr(di, "submit_enrichment", lambda *a, **k: e.enrich.append(a) or "queued")
    from app.blueprints import telegram as tg
    from app.services import embeddings

    def _chunk(db_path, tid, force=False):
        _write_chunk(db_path, tid)
        return {"status": "embedded"}

    monkeypatch.setattr(embeddings, "chunk_and_embed_transcription", _chunk)
    monkeypatch.setattr(tg, "_link_entities", lambda db_path, tid: None)

    f = e.files
    f["doc_a"] = _pdf(tmp_path / "a.pdf", [(220, 20, 20), (20, 20, 220)])
    f["doc_b"] = _pdf(tmp_path / "b.pdf", [(30, 160, 30), (160, 30, 160)])
    f["tg_c"] = _pdf(tmp_path / "c.pdf", [(200, 200, 20), (20, 200, 200)])
    f["tg_p"] = _pdf(tmp_path / "p.pdf", [(120, 20, 120), (250, 120, 20)])
    f["clean"] = _pdf(tmp_path / "k.pdf", [(90, 90, 10), (10, 90, 90)])
    for k, path in f.items():
        e.pics[k] = _hashes(path)
    p = e.pics
    _seed_cache(db, [
        (p["doc_a"][0], DAMAGED, "claude"), (p["doc_a"][1], CLEAN, "local"),
        (p["doc_b"][0], DAMAGED, "claude"), (p["doc_b"][1], CLEAN, "claude"),
        (p["tg_c"][0], DAMAGED, "claude"), (p["tg_c"][1], DAMAGED, "local"),
        (p["tg_p"][0], DAMAGED, "claude"), (p["tg_p"][1], CLEAN, "local"),
        (p["clean"][0], CLEAN, "claude"), (p["clean"][1], CLEAN, "claude"),
    ])

    for key, enrich in (("doc_a", 1), ("doc_b", 0), ("clean", 1)):
        tid = _insert(db, source_type="document", source_name=f"{key}.pdf", file_path=f[key],
                      transcript_text="old", doc_type="pdf", original_filename=f"{key}.pdf",
                      title=f"Title {key}", mail_enrich=enrich, summary_json='{"summary": "kept"}')
        res = di.update_in_place(db, tid, f[key], enrich=False, visual_claude=False, force=True,
                                 recording_probe=_no_recording)
        assert res["status"] == "updated", res
        e.ids[key] = tid

    for key, chat_id, mid in (("tg_c", -100, 1), ("tg_p", 777, 2)):
        parsed = tg.parse_doc_media(f[key], db_path=db, allow_claude=False,
                                    recording_probe=_no_recording)
        text = f"{CAPTION}\n\n{parsed['text']}"
        tid = _insert(db, source_type="telegram", source_name=f"[TG] Fund: {text[:20]}",
                      file_path=f[key], transcript_text=text, doc_type="pdf",
                      structure_json=json.dumps(parsed["blocks"], ensure_ascii=False),
                      tg_chat_id=chat_id, tg_chat_title="Fund", tg_message_id=mid, title=f"Title {key}")
        _write_chunk(db, tid)
        e.ids[key] = tid

    # damage that is not in a picture description: an email (mail masker) and a gone file
    e.ids["mail"] = _insert(db, source_type="email", source_name="mail",
                            transcript_text=f"reset at https://site.example/{MASK}word/now")
    _write_chunk(db, e.ids["mail"])
    e.ids["gone"] = _insert(db, source_type="document", source_name="gone.pdf",
                            file_path=str(tmp_path / "gone.pdf"), doc_type="pdf",
                            transcript_text=f"[зображення: x]\n{DAMAGED}")
    _write_chunk(db, e.ids["gone"])
    e.calls.clear()
    return e


def _pictures(res):
    """{record id: {image_hash: backend}} from the run's plan."""
    return {r["id"]: {pic["hash"]: pic["backend"] for pic in r["pictures"]} for r in res["records"]}


def _damage_free(text):
    return mr.has_in_word_mask(text) is False


# ------------------------------------------------------------------ dry run

def test_dry_run_selects_damaged_records_backend_per_picture_and_cost(env):
    before = env.snapshot()
    res = mr.run(env.db, dry_run=True, recording_probe=_no_recording)
    p, ids = env.pics, env.ids
    plan = _pictures(res)
    assert set(plan) == {ids["doc_a"], ids["doc_b"], ids["tg_c"], ids["tg_p"]}, \
        "only records whose cached picture description is damaged are selected"
    assert plan[ids["doc_a"]] == {p["doc_a"][0]: "claude"}, "old row claude, privacy allows"
    assert plan[ids["doc_b"]] == {p["doc_b"][0]: "local"}, "mail_enrich = 0 goes local"
    assert plan[ids["tg_c"]] == {p["tg_c"][0]: "claude", p["tg_c"][1]: "local"}, \
        "an old local row stays local"
    assert plan[ids["tg_p"]] == {p["tg_p"][0]: "local"}, "a private chat goes local"
    assert res["to_claude"] == 2 and res["to_local"] == 3
    assert res["est_cost_usd"] == doc_vision.estimate_cost(2) and res["est_cost_usd"] > 0
    left = {u["id"]: u["reason"] for u in res["unrepairable"]}
    assert set(left) == {ids["mail"], ids["gone"]}, left
    assert all(reason for reason in left.values())
    assert env.calls == [], "a dry run calls no backend"
    assert env.snapshot() == before, "a dry run writes nothing"


def test_dry_run_cli_prints_records_backend_and_cost(env, monkeypatch, capsys):
    monkeypatch.setattr(mr, "_load_env", lambda: None)
    monkeypatch.setattr(mr, "app_recording_probe", _no_recording)
    before = env.snapshot()
    assert mr.main(["run", "--dry-run", "--db", env.db]) == 0
    out = capsys.readouterr().out
    assert str(env.ids["doc_a"]) in out and "claude" in out and "local" in out
    assert "cost" in out.lower()
    assert str(env.ids["mail"]) in out, "an unrepairable record is named"
    assert env.snapshot() == before


# ------------------------------------------------------------------ real run

def test_yes_replaces_rows_and_rebuilds_text_chunks_without_enrichment(env, tmp_path):
    p, ids = env.pics, env.ids
    kept = {k: env.row(ids[k]) for k in ("doc_a", "tg_c")}
    backup = str(tmp_path / "backup.json")
    res = mr.run(env.db, dry_run=False, recording_probe=_no_recording, backup_path=backup)
    assert res["rewritten"] == 4, res
    assert set(env.calls) == {("claude", p["doc_a"][0]), ("local", p["doc_b"][0]),
                              ("claude", p["tg_c"][0]), ("local", p["tg_c"][1]),
                              ("local", p["tg_p"][0])}
    assert env.cache(p["doc_a"][0])[1] == "claude" and env.cache(p["tg_p"][0])[1] == "local"
    assert env.cache(p["doc_a"][1]) == (CLEAN, "local"), "a clean row is not touched"
    for key in ("doc_a", "doc_b", "tg_c", "tg_p"):
        row = env.row(ids[key])
        for col in ("transcript_text", "structure_json"):
            assert _damage_free(row[col]), (key, col)
            assert "new " in row[col], (key, col)
        assert env.chunks(ids[key]) and all(_damage_free(t) for t in env.chunks(ids[key])), key
        assert row["title"] == f"Title {key}"
    for key, before in kept.items():
        after = env.row(ids[key])
        for col in ("title", "category_id", "summary_json", "file_path"):
            assert after[col] == before[col], (key, col)
    assert env.row(ids["tg_c"])["transcript_text"].startswith(CAPTION + "\n\n")
    assert env.enrich == [], "no enrichment job"
    saved = json.load(open(backup, encoding="utf-8"))
    assert {r["image_hash"] for r in saved} == {p["doc_a"][0], p["doc_b"][0], p["tg_c"][0],
                                                p["tg_c"][1], p["tg_p"][0]}
    assert all(r["description"] == DAMAGED for r in saved)


def test_backend_failure_leaves_old_row_and_record(env, tmp_path):
    p, ids = env.pics, env.ids
    env.answers[p["tg_c"][1]] = ""            # the local model fails on one of tg_c's pictures
    before = env.row(ids["tg_c"])
    before_chunks = env.chunks(ids["tg_c"])
    res = mr.run(env.db, dry_run=False, recording_probe=_no_recording,
                 backup_path=str(tmp_path / "b.json"))
    assert env.cache(p["tg_c"][1]) == (DAMAGED, "local"), "the failed picture keeps its old row"
    assert env.row(ids["tg_c"]) == before and env.chunks(ids["tg_c"]) == before_chunks, \
        "a record with a failed picture is left as it is"
    assert any(f["hash"] == p["tg_c"][1] for f in res["failed"]), res["failed"]
    assert res["rewritten"] == 3
    assert _damage_free(env.row(ids["doc_a"])["transcript_text"])


def test_active_recording_refuses_the_run(env, monkeypatch, tmp_path):
    before = env.snapshot()
    monkeypatch.setattr(doc_pictures, "extract",
                        lambda *a, **k: pytest.fail("a refused run must not read files"))
    res = mr.run(env.db, dry_run=False, recording_probe=lambda: True,
                 backup_path=str(tmp_path / "b.json"))
    assert res.get("refused") == "recording"
    assert env.snapshot() == before and env.calls == []
    monkeypatch.setattr(mr, "_load_env", lambda: None)
    monkeypatch.setattr(mr, "app_recording_probe", lambda: True)
    assert mr.main(["run", "--yes", "--db", env.db]) == 2


def test_real_secret_in_new_description_stays_masked(env, tmp_path):
    p, ids = env.pics, env.ids
    env.answers[p["doc_a"][0]] = f"Login form, password: {SECRET} shown"
    mr.run(env.db, dry_run=False, recording_probe=_no_recording, backup_path=str(tmp_path / "b.json"))
    desc = env.cache(p["doc_a"][0])[0]
    assert desc.startswith("Login form") and SECRET not in desc and MASK in desc
    row = env.row(ids["doc_a"])
    assert SECRET not in row["transcript_text"] and MASK in row["transcript_text"]
    assert all(SECRET not in t for t in env.chunks(ids["doc_a"]))


def test_after_repair_nothing_left_but_the_named_unrepairable(env, tmp_path):
    mr.run(env.db, dry_run=False, recording_probe=_no_recording, backup_path=str(tmp_path / "b.json"))
    again = mr.run(env.db, dry_run=True, recording_probe=_no_recording)
    assert again["records"] == [] and again["to_claude"] == again["to_local"] == 0
    assert {u["id"] for u in again["unrepairable"]} == {env.ids["mail"], env.ids["gone"]}

    script = Path(__file__).resolve().parent.parent / "scripts" / "list_damaged_frames.py"
    spec = importlib.util.spec_from_file_location("list_damaged_frames", script)
    listing = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(listing)
    conn = sqlite3.connect(env.db)
    try:
        assert listing.count_damaged_picture_cache(conn) == 0
        other = listing.count_other_sources(conn)
    finally:
        conn.close()
    assert other == {"chunks": 2, "transcriptions": 2}, "only the mail and the gone file are left"


def test_ids_limit_the_run(env, tmp_path):
    res = mr.run(env.db, dry_run=True, recording_probe=_no_recording, ids=[env.ids["doc_a"]])
    assert [r["id"] for r in res["records"]] == [env.ids["doc_a"]]


def test_mask_after_a_line_break_in_stored_blocks_is_not_damage(env):
    blocks = [{"text": f"password:\n{MASK}", "page": 1, "section": None}]
    tid = _insert(env.db, source_type="document", source_name="s.pdf", file_path=env.files["clean"],
                  doc_type="pdf", transcript_text=f"password:\n{MASK}",
                  structure_json=json.dumps(blocks, ensure_ascii=False))
    res = mr.run(env.db, dry_run=True, recording_probe=_no_recording)
    assert tid not in {r["id"] for r in res["records"]}
    assert tid not in {u["id"] for u in res["unrepairable"]}, \
        "a real secret masked on its own line is not damage (raw JSON reads it as \n[mask])"


# ------------------------------------------------------------------ review round 1

def test_run_stopped_between_describe_and_rewrite_resumes(env, monkeypatch, tmp_path):
    ids = env.ids
    flag = {"recording": False, "described": 0}
    real = mr._describe_one

    def _describe(*a, **k):
        out = real(*a, **k)
        flag["described"] += 1
        if flag["described"] == 5:          # a recording starts after the last description
            flag["recording"] = True
        return out

    monkeypatch.setattr(mr, "_describe_one", _describe)
    first = mr.run(env.db, dry_run=False, recording_probe=lambda: flag["recording"],
                   backup_path=str(tmp_path / "b1.json"))
    assert first.get("stopped") == "recording" and first["rewritten"] == 0, first
    flag["recording"] = False
    again = mr.run(env.db, dry_run=False, recording_probe=_no_recording,
                   backup_path=str(tmp_path / "b2.json"))
    assert again["rewritten"] == 4, again
    for key in ("doc_a", "doc_b", "tg_c", "tg_p"):
        row = env.row(ids[key])
        assert _damage_free(row["transcript_text"]) and _damage_free(row["structure_json"]), key
        assert all(_damage_free(t) for t in env.chunks(ids[key])), key


def test_failed_re_embed_is_reported_not_counted_as_repaired(env, monkeypatch, tmp_path):
    from app.services import embeddings
    monkeypatch.setattr(di, "_embed_only", lambda db_path, tid: "error")
    monkeypatch.setattr(embeddings, "chunk_and_embed_transcription",
                        lambda db_path, tid, force=False: {"status": "error"})
    res = mr.run(env.db, dry_run=False, recording_probe=_no_recording,
                 backup_path=str(tmp_path / "b.json"))
    left = {u["id"]: u["reason"] for u in res["left"]}
    for key in ("doc_a", "doc_b", "tg_c", "tg_p"):
        assert env.ids[key] in left, (key, res["left"])
        assert "chunk" in left[env.ids[key]], left


def test_yes_prints_the_plan_and_cost_before_the_result(env, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(mr, "_load_env", lambda: None)
    monkeypatch.setattr(mr, "app_recording_probe", _no_recording)
    assert mr.main(["run", "--yes", "--db", env.db, "--backup", str(tmp_path / "b.json")]) == 0
    out = capsys.readouterr().out
    assert "est. cost" in out, out
    assert out.index("est. cost") < out.index('{"described"'), out
