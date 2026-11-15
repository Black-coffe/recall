"""Offline tests for tools/compare_video_vision.py (doc-visuals-06).

The script calls the real describer only in production; here ``render_frame`` and
``describe_frame`` are fakes, and the DB is a minimal temporary SQLite file.
"""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

from PIL import Image

from app.core import settings as settings_registry
from app.services import video_timeline, video_vision

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "compare_video_vision.py"
RED_REASON = "compare_video_vision: tools/compare_video_vision.py is not written yet"


def _load():
    assert SCRIPT.is_file(), RED_REASON
    spec = importlib.util.spec_from_file_location("compare_video_vision", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_db(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE transcriptions (id INTEGER PRIMARY KEY, video_analysis_at TEXT, deleted_at REAL)")
    conn.execute("""CREATE TABLE video_keyframes (
        id INTEGER PRIMARY KEY AUTOINCREMENT, transcription_id INTEGER, ts_offset_sec REAL,
        end_sec REAL, video_time_sec REAL, ocr_text TEXT, frame_type TEXT, duplicate_of INTEGER)""")
    conn.executemany("INSERT INTO transcriptions (id, video_analysis_at, deleted_at) VALUES (?, ?, ?)",
                     [(1, "2026-10-01", None), (2, "2026-10-02", None), (3, None, None)])
    rows = [
        # tid 1: the first frame has no OCR text, so it must never be described
        (1, 10.0, 10.0, "", "slide", None),
        (1, 20.0, 20.0, "Invoice 42", "slide", None),
        (1, 30.0, 30.0, "Deploy log", "screen_share", None),
        (1, 40.0, 40.0, "Chat", "screen_share", None),
        (1, 50.0, 50.0, "Duplicate", "slide", 20),       # duplicate: not chosen
        (1, 60.0, 60.0, "Camera", "camera", None),       # wrong type: not chosen
        (2, 5.0, 5.0, "Terminal", "slide", None),
        (3, 7.0, 7.0, "Not analysed", "slide", None),    # recording not analysed: not chosen
    ]
    conn.executemany("INSERT INTO video_keyframes (transcription_id, ts_offset_sec, end_sec, video_time_sec, "
                     "ocr_text, frame_type, duplicate_of) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     [(tid, ts, ts + 5.0, vt, txt, ft, dup) for tid, ts, vt, txt, ft, dup in rows])
    conn.commit()
    conn.close()
    return str(path)


def _pin_offset(monkeypatch):
    # the recordings have no video track in this DB: the timeline offset is 0
    monkeypatch.setattr(video_timeline, "_track_offset", lambda db, tid: 0.0)


def _fake_render(calls):
    def render(db_path, tid, t, **kw):
        img = Image.new("RGB", (64, 36), (int(t) * 5 % 256, tid * 60 % 256, 90))
        text = None if (tid == 1 and t == 10.0) else f"text {tid}-{t}"
        calls.append((tid, t, img))
        return img, {"t": t, "frame_text": text}
    return render


def _fake_describe(sent, rendered, fail=None):
    def describe(image_path, **kw):
        got = Image.open(image_path).convert("RGB")
        match = [t for (_tid, t, img) in rendered if img.convert("RGB").tobytes() == got.tobytes()]
        sent.append({"path": image_path, "matched": match, "kw": kw})
        if fail and fail(match, kw):
            return ""
        return f"desc {match[0] if match else 'unknown'} {kw.get('model')}"
    return describe


def test_described_images_are_exactly_the_rendered_frames(tmp_path, monkeypatch):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    _pin_offset(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    rendered, sent = [], []
    monkeypatch.setattr(video_timeline, "render_frame", _fake_render(rendered))
    monkeypatch.setattr(video_vision, "describe_frame", _fake_describe(sent, rendered))

    out = tmp_path / "report.md"
    assert mod.main(["--frames", "4", "--db", db, "--out", str(out)]) == 0

    described = {m for c in sent for m in c["matched"]}
    # every image handed to the describer is exactly what render_frame returned
    assert sent and all(len(c["matched"]) == 1 for c in sent), "a described image is not a rendered frame"
    # the frame without OCR text is never described
    assert 10.0 not in described
    # each described frame: one call per model, the same prompt for both models
    models = {c["kw"]["model"] for c in sent}
    assert len(models) == 2
    per_frame = {}
    for c in sent:
        per_frame.setdefault(c["matched"][0], []).append(c["kw"]["model"])
    assert all(sorted(v) == sorted(models) for v in per_frame.values()), "a frame is not described once per model"
    prompts = {c["kw"]["prompt"] for c in sent}
    assert prompts == {video_vision._PROMPT}


def test_no_key_exits_with_message_and_writes_nothing(tmp_path, monkeypatch, capsys):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    out = tmp_path / "report.md"
    code = mod.main(["--frames", "4", "--db", db, "--out", str(out)])
    assert code != 0
    assert not out.exists()
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_failed_call_is_reported_and_run_continues(tmp_path, monkeypatch):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    _pin_offset(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    rendered, sent = [], []
    monkeypatch.setattr(video_timeline, "render_frame", _fake_render(rendered))
    monkeypatch.setattr(video_vision, "describe_frame", _fake_describe(
        sent, rendered, fail=lambda m, kw: kw["model"] == "claude-haiku-5-5" and m == [20.0]))
    out = tmp_path / "report.md"
    assert mod.main(["--frames", "4", "--db", db, "--out", str(out)]) == 0
    assert len(sent) >= 4                       # the other frames still went out
    assert "failed" in out.read_text(encoding="utf-8").lower()


def test_model_pins_do_not_change(tmp_path, monkeypatch):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    _pin_offset(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    rendered, sent = [], []
    monkeypatch.setattr(video_timeline, "render_frame", _fake_render(rendered))
    monkeypatch.setattr(video_vision, "describe_frame", _fake_describe(sent, rendered))
    model_before = video_vision.VISION_MODEL_CLAUDE
    registry_before = dict(settings_registry.by_name())
    assert mod.main(["--frames", "4", "--db", db, "--out", str(tmp_path / "r.md")]) == 0
    assert video_vision.VISION_MODEL_CLAUDE == model_before
    assert dict(settings_registry.by_name()) == registry_before


def test_selection_is_deterministic_and_reports_shortfall(tmp_path, monkeypatch):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    _pin_offset(monkeypatch)
    first = mod.select_frames(db, 4)
    second = mod.select_frames(db, 4)
    assert first == second
    chosen_types = {f["frame_type"] for f in first["chosen"]}
    assert chosen_types <= {"slide", "screen_share"}
    assert all(f["keyframe_id"] for f in first["chosen"])
    # only 5 eligible frames exist (duplicate, camera and unanalysed ones are excluded)
    shortfall = mod.select_frames(db, 99)
    assert shortfall["available"] == 5
    assert len(shortfall["chosen"]) == 5


def test_dry_run_calls_no_backend(tmp_path, monkeypatch, capsys):
    mod = _load()
    db = _make_db(tmp_path / "rec.db")
    _pin_offset(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")

    def boom(*a, **kw):
        raise AssertionError("dry-run must not render or call a backend")

    monkeypatch.setattr(video_timeline, "render_frame", boom)
    monkeypatch.setattr(video_vision, "describe_frame", boom)
    out = tmp_path / "report.md"
    assert mod.main(["--dry-run", "--frames", "4", "--db", db, "--out", str(out)]) == 0
    assert not out.exists()
    printed = capsys.readouterr().out
    assert "claude-haiku-5-5" in printed
    assert "claude-haiku-4-5" in printed
