"""The local vision model does not hold VRAM for 30 min after a batch of frames
(docs/defects/local-llm-during-recording.md)."""
from __future__ import annotations

import os

from PIL import Image

from app.services import local_llm, video_vision


def test_local_describe_passes_short_keep_alive(tmp_path, monkeypatch):
    img = tmp_path / "кадр.jpg"
    Image.new("RGB", (64, 36), (200, 200, 200)).save(img, "JPEG")
    sent = {}
    monkeypatch.setattr(local_llm, "generate",
                        lambda prompt, **kw: sent.update(kw) or {"response": "Таблиця 1С"})
    assert video_vision._describe_local(str(img), timeout=None) == "Таблиця 1С"
    assert sent["keep_alive"] == video_vision.VISION_KEEPALIVE == "60s"
    assert sent["model"] == video_vision.VISION_MODEL_LOCAL


def test_module_passes_keep_alive_check():
    import subprocess
    import sys
    r = subprocess.run([sys.executable, "scripts/check_llm_keepalive.py", "app/services/video_vision.py"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


# --- doc-visuals-03: additive model=/prompt= keywords on describe_frame ---

def _frame(tmp_path):
    img = tmp_path / "frame.png"
    Image.new("RGB", (64, 36), (200, 200, 200)).save(img, "PNG")
    return str(img)


class _FakeClaude:
    def __init__(self, sent):
        self.sent = sent
        self.messages = self

    def with_options(self, **kw):
        return self

    def create(self, **kw):
        self.sent.update(kw)

        class _Block:
            type = "text"
            text = "frame text"

        class _Msg:
            content = [_Block()]
        return _Msg()


def test_video_default_model_stays_haiku_4_5():
    from app.core import settings
    assert settings.by_name()["VIDEO_VISION_MODEL_CLAUDE"].default == "claude-haiku-4-5"
    if "VIDEO_VISION_MODEL_CLAUDE" not in os.environ:
        assert video_vision.VISION_MODEL_CLAUDE == "claude-haiku-4-5"


def test_describe_frame_without_keywords_is_unchanged(tmp_path, monkeypatch):
    from app.services import text_polishing
    path = _frame(tmp_path)
    sent_claude, sent_local = {}, {}
    monkeypatch.setattr(text_polishing, "_get_client", lambda: _FakeClaude(sent_claude))
    monkeypatch.setattr(local_llm, "generate",
                        lambda prompt, **kw: sent_local.update(kw, prompt=prompt) or {"response": "x"})
    assert video_vision.describe_frame(path, backend="claude") == "frame text"
    assert sent_claude["model"] == video_vision.VISION_MODEL_CLAUDE
    assert sent_claude["messages"][0]["content"][1]["text"] == video_vision._PROMPT
    assert video_vision.describe_frame(path, backend="local") == "x"
    assert sent_local["model"] == video_vision.VISION_MODEL_LOCAL
    assert sent_local["prompt"] == video_vision._PROMPT
    assert sent_local["keep_alive"] == video_vision.VISION_KEEPALIVE


def test_describe_frame_model_and_prompt_keywords(tmp_path, monkeypatch):
    from app.services import text_polishing
    path = _frame(tmp_path)
    sent_claude, sent_local = {}, {}
    monkeypatch.setattr(text_polishing, "_get_client", lambda: _FakeClaude(sent_claude))
    monkeypatch.setattr(local_llm, "generate",
                        lambda prompt, **kw: sent_local.update(kw, prompt=prompt) or {"response": "x"})
    video_vision.describe_frame(path, backend="claude", model="claude-haiku-5-5", prompt="Describe.")
    assert sent_claude["model"] == "claude-haiku-5-5"
    assert sent_claude["messages"][0]["content"][1]["text"] == "Describe."
    video_vision.describe_frame(path, backend="local", prompt="Describe.")
    assert sent_local["prompt"] == "Describe." and sent_local["model"] == video_vision.VISION_MODEL_LOCAL
    assert sent_local["keep_alive"] == video_vision.VISION_KEEPALIVE
