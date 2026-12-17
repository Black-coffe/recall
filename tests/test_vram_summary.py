"""`_vram_summary`: device-wide GPU memory for the transcription log line, never raising."""
from types import SimpleNamespace

import whisper_manager_new as wm


def test_parses_nvidia_smi(monkeypatch):
    monkeypatch.setattr(wm.subprocess, "run",
                        lambda *a, **k: SimpleNamespace(stdout="21297, 24576\n"))
    assert wm._vram_summary() == "20.8/24.0 GB used (free 3.2 GB)"


def test_missing_nvidia_smi_is_unknown(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError("nvidia-smi")
    monkeypatch.setattr(wm.subprocess, "run", boom)
    assert wm._vram_summary() == "unknown"
