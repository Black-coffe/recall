"""A transcription that fails on a stale CUDA context tells the owner to restart Recall.

After a GPU driver update the running process keeps a dead CUDA context, and every
call fails with "CUDA failed with error unknown error" until a restart (13.12.2026).
"""
import pytest

import whisper_manager_new as wm
from app.core.i18n import tr


@pytest.mark.parametrize("raw", [
    "CUDA failed with error unknown error",        # CTranslate2 / faster-whisper
    "CUDA error: unknown error\nCUDA kernel errors might be asynchronously reported",  # torch
])
def test_stale_cuda_context_is_explained(raw):
    assert wm.explain_transcription_error(RuntimeError(raw)) == tr("svc_media.tx.err.gpu_stale")


@pytest.mark.parametrize("raw", [
    "CUDA out of memory. Tried to allocate 2.00 GiB",
    "Invalid data found when processing input",
])
def test_other_errors_pass_through(raw):
    assert wm.explain_transcription_error(RuntimeError(raw)) == raw


def test_transcribe_with_progress_returns_the_explanation(tmp_path):
    audio = tmp_path / "a.mp3"
    audio.write_bytes(b"x")
    mgr = wm.ModernWhisperManager(force_cpu=True)

    def _fail(_name):
        raise RuntimeError("CUDA failed with error unknown error")

    mgr.load_model = _fail
    res = mgr.transcribe_with_progress(str(audio), model_name="large-v3")
    assert res == {"error": tr("svc_media.tx.err.gpu_stale")}
    assert "Restart Recall" in tr("svc_media.tx.err.gpu_stale", lang="en")
