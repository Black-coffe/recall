"""doc_vision: masked picture descriptions, Claude or local, never local during a recording
(spec doc-visuals, story 03, plan C3).

Every backend is a fake that records what it receives (the bytes of the file handed to
``video_vision.describe_frame``); OCR is a fake that reports a secret word box.
"""
from __future__ import annotations

import io
import os
import sqlite3
import threading
import time
from dataclasses import dataclass

import pytest
from PIL import Image

from app.db.migrations import init_database
from app.services import doc_vision, document_parser, screen_secrets, video_vision

SECRET = "hunter2"
TOKEN = "sk-ant-abcdefghijklmnopqrstuv"
# [x, y, w, h, word] in pixels of the picture; the value box is painted with a 4 px pad.
WORDS = [[10, 10, 40, 12, "password:"], [60, 10, 50, 12, SECRET]]
OCR_TEXT = f"password: {SECRET}"


@dataclass
class Pic:
    image_hash: str
    png: bytes
    title: str = ""
    context: str = ""


def _png(color=(255, 255, 255), size=(200, 100)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


class Backends:
    """Fake ``video_vision.describe_frame``: records backend, bytes, model, prompt per call."""

    def __init__(self, answers=None, *, claude_ok=True, local_ok=True, claude_forbidden=False):
        self.calls: list[dict] = []
        self.answers = answers or {}
        self.claude_ok = claude_ok
        self.local_ok = local_ok
        self.claude_forbidden = claude_forbidden
        self.lock = threading.Lock()
        self.active = {"claude": 0, "local": 0}
        self.peak = {"claude": 0, "local": 0}
        self.delay = 0.0

    def availability(self, backend=None):
        if backend == "claude":
            return (self.claude_ok, "fake")
        return (self.local_ok, "fake")

    def describe_frame(self, path, *, backend=None, timeout=None, model=None, prompt=None, **kw):
        if backend == "claude" and self.claude_forbidden:
            pytest.fail("Claude must not be called here")
        with open(path, "rb") as f:
            data = f.read()
        with self.lock:
            self.active[backend] += 1
            self.peak[backend] = max(self.peak[backend], self.active[backend])
            self.calls.append({"backend": backend, "bytes": data, "model": model,
                               "prompt": prompt, "path": path})
        try:
            if self.delay:
                time.sleep(self.delay)
            ans = self.answers.get(backend, f"{backend} description")
            if isinstance(ans, Exception):
                raise ans
            return ans
        finally:
            with self.lock:
                self.active[backend] -= 1

    def of(self, backend):
        return [c for c in self.calls if c["backend"] == backend]


@pytest.fixture
def db(tmp_path):
    path = str(tmp_path / "test.db")
    init_database(path)
    return path


@pytest.fixture
def env(monkeypatch):
    for name in ("DOC_VISION_BACKEND", "DOC_VISION_MODEL_CLAUDE"):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def _install(monkeypatch, backends: Backends, *, ocr=True):
    monkeypatch.setattr(video_vision, "describe_frame", backends.describe_frame)
    monkeypatch.setattr(video_vision, "availability", backends.availability)
    if ocr is True:
        monkeypatch.setattr(doc_vision, "_ocr", lambda img: (OCR_TEXT, [list(w) for w in WORDS]))
    elif ocr is False:
        def _broken(img):
            raise RuntimeError("tesseract is not installed")
        monkeypatch.setattr(doc_vision, "_ocr", _broken)


def _no_recording():
    return False


def _cache_rows(db):
    conn = sqlite3.connect(db)
    try:
        return {h: (d, b, m) for h, d, b, m in conn.execute(
            "SELECT image_hash, description, backend, model FROM doc_picture_cache")}
    finally:
        conn.close()


# ------------------------------------------------------------------ the red test: mask on the image

def test_backend_gets_painted_image_never_the_original(db, env):
    be = Backends()
    _install(env, be)
    original = _png()
    doc_vision.describe([Pic("h1", original, "Slide 1", "text")], db_path=db, allow_claude=True,
                        recording_probe=_no_recording)
    assert be.calls, "no backend was called"
    for call in be.calls:
        assert call["bytes"] != original, "the original picture bytes reached a backend"
        img = Image.open(io.BytesIO(call["bytes"])).convert("RGB")
        assert img.getpixel((80, 15)) == (0, 0, 0), "the secret box is not painted on the image"
        assert img.getpixel((180, 80)) == (255, 255, 255), "outside the box the picture must stay"
    assert be.of("claude"), "Claude was allowed and available"
    assert not any(os.path.exists(c["path"]) for c in be.calls), "a temp image was left on disk"


def test_secret_in_answer_is_masked_and_stored_masked(db, env):
    be = Backends({"claude": f"Login form, password: {SECRET} and key {TOKEN}"})
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    text = res["descriptions"]["h1"]
    assert SECRET not in text and TOKEN not in text
    assert screen_secrets.MASK in text
    stored = _cache_rows(db)["h1"]
    assert SECRET not in stored[0] and TOKEN not in stored[0] and stored[1] == "claude"


# ------------------------------------------------------------------ backend choice

def test_no_claude_mark_describes_locally_only(db, env):
    be = Backends(claude_forbidden=True)
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=False,
                              recording_probe=_no_recording)
    assert res["stats"]["local"] == 1 and res["stats"]["claude"] == 0
    assert res["descriptions"]["h1"] == "local description"
    assert _cache_rows(db)["h1"][1] == "local"


def test_claude_uses_the_doc_vision_model(db, env):
    be = Backends()
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["stats"]["claude"] == 1
    assert [c["model"] for c in be.of("claude")] == ["claude-haiku-5-5"]
    assert not be.of("local")
    env.setenv("DOC_VISION_MODEL_CLAUDE", "claude-other-model")
    doc_vision.describe([Pic("h2", _png((250, 250, 250)))], db_path=db, allow_claude=True,
                        recording_probe=_no_recording)
    assert be.of("claude")[-1]["model"] == "claude-other-model", "the setting is read per call"


def test_without_a_key_the_local_backend_is_used(db, env):
    be = Backends(claude_ok=False, claude_forbidden=True)
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["stats"]["local"] == 1 and res["descriptions"]["h1"] == "local description"


@pytest.mark.parametrize("failure", [RuntimeError("api down"), ""], ids=["raises", "empty"])
def test_failed_claude_call_falls_back_to_local(db, env, failure):
    be = Backends({"claude": failure})
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert len(be.of("claude")) == 1 and len(be.of("local")) == 1
    assert res["stats"]["local"] == 1 and res["descriptions"]["h1"] == "local description"


def test_backend_off_returns_nothing_and_calls_nothing(db, env):
    env.setenv("DOC_VISION_BACKEND", "off")
    be = Backends()
    _install(env, be)

    def _no_ocr(img):
        pytest.fail("OCR must not run when off")
    env.setattr(doc_vision, "_ocr", _no_ocr)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["descriptions"] == {} and res["stats"]["off"] is True
    assert be.calls == []


def test_backend_local_never_calls_claude(db, env):
    env.setenv("DOC_VISION_BACKEND", "local")
    be = Backends(claude_forbidden=True)
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["stats"]["local"] == 1 and res["stats"]["off"] is False


# ------------------------------------------------------------------ recording guard

@pytest.mark.parametrize("probe_result", [True, "raise"], ids=["recording", "probe-raises"])
def test_recording_blocks_the_local_model(db, env, probe_result):
    be = Backends()
    _install(env, be)

    def probe():
        if probe_result == "raise":
            raise RuntimeError("no state")
        return True
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=False,
                              recording_probe=probe)
    assert be.calls == []
    assert res["stats"]["pending"] == 1 and "h1" not in res["descriptions"]
    assert "h1" not in _cache_rows(db)


def test_probe_is_asked_before_every_local_call(db, env):
    be = Backends()
    _install(env, be)
    answers = iter([False, True, False, False])
    asked = []

    def probe():
        asked.append(1)
        return next(answers)
    pics = [Pic(f"h{i}", _png((250 - i, 250, 250))) for i in range(3)]
    res = doc_vision.describe(pics, db_path=db, allow_claude=False, recording_probe=probe)
    assert len(be.of("local")) == 1, "a probe that turned true must stop the rest"
    assert res["stats"]["local"] == 1 and res["stats"]["pending"] == 2
    assert len(asked) >= 2


def test_default_probe_is_recording_active_fail_closed(db, env):
    from app.services.recording import state as rec_state
    seen = {}

    def fake_active(*, default=False):
        seen["default"] = default
        return True
    env.setattr(rec_state, "recording_active", fake_active)
    be = Backends()
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=False)
    assert seen == {"default": True}
    assert be.calls == [] and res["stats"]["pending"] == 1


def test_local_unavailable_leaves_the_picture_pending(db, env):
    be = Backends(local_ok=False)
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=False,
                              recording_probe=_no_recording)
    assert be.calls == [] and res["stats"]["pending"] == 1
    assert "h1" not in _cache_rows(db)


# ------------------------------------------------------------------ no OCR, no Claude

def test_ocr_failing_never_sends_to_claude(db, env):
    be = Backends({"local": f"A chart; token {TOKEN}"}, claude_forbidden=True)
    _install(env, be, ocr=False)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["stats"]["no_ocr"] == 1 and res["stats"]["local"] == 1
    assert TOKEN not in res["descriptions"]["h1"] and screen_secrets.MASK in res["descriptions"]["h1"]


def test_ocr_unavailable_never_sends_to_claude(db, env):
    be = Backends(claude_forbidden=True)
    _install(env, be, ocr=None)
    env.setattr(document_parser, "ocr_available", lambda: False)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                              recording_probe=_no_recording)
    assert res["stats"]["no_ocr"] == 1 and res["stats"]["local"] == 1


# ------------------------------------------------------------------ cache, text masks and filter

def test_each_hash_is_described_once_across_calls(db, env):
    be = Backends()
    _install(env, be)
    png = _png()
    first = doc_vision.describe([Pic("h1", png), Pic("h1", png)], db_path=db, allow_claude=True,
                                recording_probe=_no_recording)
    second = doc_vision.describe([Pic("h1", png)], db_path=db, allow_claude=True,
                                 recording_probe=_no_recording)
    assert len(be.calls) == 1
    assert first["stats"]["claude"] == 1 and second["stats"]["cached"] == 1
    assert second["descriptions"]["h1"] == first["descriptions"]["h1"]


def test_empty_answer_is_failed_and_not_cached(db, env):
    be = Backends({"local": "   "})
    _install(env, be)
    res = doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=False,
                              recording_probe=_no_recording)
    assert res["stats"]["failed"] == 1 and "h1" not in res["descriptions"]
    assert "h1" not in _cache_rows(db)


def test_title_and_context_reach_the_model_masked_and_filtered(db, env):
    be = Backends({"claude": "Олена presents the plan"})
    _install(env, be)

    def text_filter(text):
        return text.replace("Олена", "[name]")
    pic = Pic("h1", _png(), title=f"Олена: access token {TOKEN}",
              context=f"Олена wrote password: {SECRET} here")
    res = doc_vision.describe([pic], db_path=db, allow_claude=True, text_filter=text_filter,
                              recording_probe=_no_recording)
    prompt = be.of("claude")[0]["prompt"]
    assert TOKEN not in prompt and SECRET not in prompt and "Олена" not in prompt
    assert "[name]" in prompt
    assert res["descriptions"]["h1"] == "[name] presents the plan"
    assert _cache_rows(db)["h1"][0] == "Олена presents the plan", "the cache holds the form before text_filter"
    again = doc_vision.describe([pic], db_path=db, allow_claude=True, text_filter=text_filter,
                                recording_probe=_no_recording)
    assert again["stats"]["cached"] == 1 and again["descriptions"]["h1"] == "[name] presents the plan"


def test_cached_reads_only(db, env):
    be = Backends()
    _install(env, be)
    assert doc_vision.cached(db, ["h1", "h2"]) == set()
    doc_vision.describe([Pic("h1", _png())], db_path=db, allow_claude=True,
                        recording_probe=_no_recording)
    before = _cache_rows(db)
    assert doc_vision.cached(db, ["h1", "h2"]) == {"h1"}
    assert _cache_rows(db) == before and len(be.calls) == 1


def test_estimate_cost_is_an_upper_bound_through_pricing(env):
    from app.services import pricing
    assert pricing.MODEL_PRICES["claude-haiku-5-5"] == (0.10, 0.50)
    one = doc_vision.estimate_cost(1)
    assert 0 < one <= 0.001
    assert doc_vision.estimate_cost(40) == pytest.approx(40 * one, rel=1e-6)
    assert doc_vision.estimate_cost(0) == 0
    # one picture: at least a full 2000 px image and the longest answer at the doc model's price
    assert one >= pricing.estimate_cost("claude-haiku-5-5", 1600, video_vision._MAX_TOKENS)


# ------------------------------------------------------------------ robustness and concurrency

def test_describe_never_raises(tmp_path, env):
    be = Backends()
    _install(env, be)

    def bad_filter(text):
        raise ValueError("boom")
    res = doc_vision.describe([Pic("h1", b"not a png"), object()], db_path=str(tmp_path / "missing" / "x.db"),
                              allow_claude=True, text_filter=bad_filter, recording_probe=_no_recording)
    assert isinstance(res, dict) and "h1" not in res["descriptions"]
    assert all(c["bytes"] != b"not a png" for c in be.calls)
    assert doc_vision.describe(None, db_path="", allow_claude=True)["descriptions"] == {}


def test_claude_runs_on_at_most_four_threads_and_local_one_at_a_time(db, env):
    be = Backends()
    be.delay = 0.05
    _install(env, be)
    pics = [Pic(f"c{i}", _png((255 - i, 255, 255))) for i in range(8)]
    doc_vision.describe(pics, db_path=db, allow_claude=True, recording_probe=_no_recording)
    assert len(be.of("claude")) == 8 and 1 <= be.peak["claude"] <= 4
    pics = [Pic(f"l{i}", _png((255, 255 - i, 255))) for i in range(4)]
    doc_vision.describe(pics, db_path=db, allow_claude=False, recording_probe=_no_recording)
    assert len(be.of("local")) == 4 and be.peak["local"] == 1


# ------------------------------------------------------------------ repair round 1: markdown kept

MD_ANSWER = "## Revenue\n\n| Region | Q3 |\n|---|---|\n| North | 10 |\n\n- grew"


@pytest.mark.parametrize("backend", ["claude", "local"])
def test_description_keeps_markdown_lines_and_is_not_cut_at_the_frame_cap(db, env, backend):
    from app.services import local_llm, text_polishing
    sent: dict = {}

    class _Block:
        type = "text"
        text = MD_ANSWER

    class _Msg:
        content = [_Block()]

    class _Client:
        def with_options(self, **kw):
            return self

        @property
        def messages(self):
            return self

        def create(self, **kw):
            sent.update(kw)
            return _Msg()

    env.setattr(text_polishing, "_get_client", lambda: _Client())
    env.setattr(local_llm, "generate", lambda prompt, **kw: sent.update(kw) or {"response": MD_ANSWER})
    env.setattr(video_vision, "availability", lambda b=None: (True, "fake"))
    env.setattr(doc_vision, "_ocr", lambda img: ("", []))
    res = doc_vision.describe([Pic("md1", _png())], db_path=db, allow_claude=backend == "claude",
                              recording_probe=_no_recording)
    assert res["stats"][backend] == 1
    assert res["descriptions"]["md1"] == MD_ANSWER, \
        "repair round 1: a document picture description keeps its markdown lines"
    assert sent["max_tokens"] > video_vision._MAX_TOKENS, \
        "repair round 1: a document picture description is not cut at the frame cap"
