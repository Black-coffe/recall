"""Idle unload of GPU models (app.services.gpu_idle): never mid-use, only after the idle time.

Offline: fake models and a fake whisper backend, no torch inference.
"""
from __future__ import annotations

import threading
import time

import pytest

from app.services import gpu_idle
from tests.test_whisper_manager import FakeBackend
from whisper_manager_new import ModernWhisperManager


# ============================================================ IdleSlot

class _Holder:
    def __init__(self):
        self.model = object()

    def loaded(self):
        return self.model is not None

    def drop(self):
        self.model = None


def test_slot_unloads_an_idle_model():
    slot, h = gpu_idle.IdleSlot("e5"), _Holder()
    assert slot.unload_if_idle(600, h.loaded, h.drop, now=slot.last_used + 601)
    assert h.model is None


def test_slot_keeps_a_recently_used_model():
    slot, h = gpu_idle.IdleSlot("e5"), _Holder()
    assert not slot.unload_if_idle(600, h.loaded, h.drop, now=slot.last_used + 30)
    assert h.model is not None


def test_slot_never_unloads_a_model_in_use():
    slot, h = gpu_idle.IdleSlot("pyannote"), _Holder()
    with slot.use():
        assert not slot.unload_if_idle(600, h.loaded, h.drop, now=time.monotonic() + 3600)
    assert h.model is not None


def test_slot_zero_idle_time_means_off():
    slot, h = gpu_idle.IdleSlot("e5"), _Holder()
    assert not slot.unload_if_idle(0, h.loaded, h.drop, now=slot.last_used + 10 ** 6)


def test_idle_minutes_come_from_the_setting(monkeypatch):
    monkeypatch.setenv("RECALL_GPU_IDLE_UNLOAD_MIN", "5")
    assert gpu_idle.idle_unload_seconds() == 300
    monkeypatch.setenv("RECALL_GPU_IDLE_UNLOAD_MIN", "0")
    assert gpu_idle.idle_unload_seconds() == 0
    assert gpu_idle.start_sweeper() is None


def test_sweep_frees_the_cuda_cache_only_after_an_unload(monkeypatch):
    freed = []
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "free_cuda_cache", lambda: freed.append(1))
    gpu_idle.register("busy", lambda s: False)
    assert gpu_idle.sweep(600) == [] and freed == []
    gpu_idle.register("idle", lambda s: True)
    assert gpu_idle.sweep(600) == ["idle"] and freed == [1]


def test_one_failing_unloader_does_not_stop_the_others(monkeypatch):
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "free_cuda_cache", lambda: None)

    def boom(_s):
        raise RuntimeError("driver")

    gpu_idle.register("broken", boom)
    gpu_idle.register("idle", lambda s: True)
    assert gpu_idle.sweep(600) == ["idle"]


# ============================================================ whisper

def test_whisper_unloads_only_idle_models():
    m = ModernWhisperManager(force_cpu=True)
    m._backend = FakeBackend()
    m.load_model("tiny")
    m.load_model("base")
    m._slot("tiny").last_used -= 3600
    assert m.unload_idle(600) == ["tiny"]
    assert list(m._models) == ["base"]


def test_whisper_never_unloads_a_model_mid_transcription(tmp_path):
    started, release = threading.Event(), threading.Event()

    def transcribe_fn(handle, audio_path, language, task, progress_callback=None):
        started.set()
        release.wait(timeout=5)
        return {"text": "ok", "segments": [], "language": language}

    m = ModernWhisperManager(force_cpu=True)
    m._backend = FakeBackend(transcribe_fn=transcribe_fn)
    m._get_duration_ffprobe = lambda p: 1.0
    audio = tmp_path / "дзвінок.wav"
    audio.write_bytes(b"\x00")
    t = threading.Thread(target=lambda: m.transcribe_with_progress(str(audio), model_name="tiny"))
    t.start()
    assert started.wait(timeout=5)
    try:
        assert m.unload_idle(600, now=time.monotonic() + 3600) == []
        assert "tiny" in m._models
    finally:
        release.set()
        t.join(timeout=5)
    # Afterwards it is idle from the end of the pass, not from the load.
    assert m.unload_idle(600) == []
    assert m.unload_idle(600, now=time.monotonic() + 601) == ["tiny"]


# ============================================================ e5 and reranker

@pytest.mark.parametrize("module_name", ["embeddings", "reranker"])
def test_module_models_unload_when_idle(monkeypatch, module_name):
    import importlib
    mod = importlib.import_module(f"app.services.{module_name}")
    slot = gpu_idle.ModelSlot(module_name, lambda: object(), register_sweep=False)
    monkeypatch.setattr(mod, "_slot", slot)
    with slot.use():
        pass
    assert not mod.unload_if_idle(600)          # just used
    slot.idle.last_used -= 601
    with slot.use():
        assert not mod.unload_if_idle(600)      # in use
    slot.idle.last_used -= 601
    assert mod.unload_if_idle(600)
    assert not slot.loaded


# ============================================================ ModelSlot

def test_model_slot_loads_on_use_and_again_after_an_unload():
    loads = []
    slot = gpu_idle.ModelSlot("e5", lambda: loads.append(1) or object(), register_sweep=False)
    assert not slot.loaded and loads == []
    with slot.use() as first:
        assert first is not None
    assert slot.unload_if_idle(120, now=time.monotonic() + 121)
    assert not slot.loaded
    with slot.use() as second:
        assert second is not None and second is not first
    assert loads == [1, 1]


def test_model_slot_teardown_failure_still_drops_the_model():
    def boom(_model):
        raise RuntimeError("driver")

    slot = gpu_idle.ModelSlot("pyannote", object, teardown=boom, register_sweep=False)
    slot.get()
    assert slot.unload_if_idle(120, now=time.monotonic() + 121)
    assert not slot.loaded


def test_diarization_pipeline_lives_in_a_slot(monkeypatch):
    from app.services.diarization_service import DiarizationService
    svc = DiarizationService(hf_token="x")
    monkeypatch.setattr(svc, "_load_pipeline", lambda: "pipeline")
    svc._slot._loader = svc._load_pipeline
    assert svc._ensure_pipeline() == "pipeline" and svc._pipeline == "pipeline"
    assert svc.unload_if_idle(120) is False
    svc._slot.idle.last_used -= 121
    assert svc.unload_if_idle(120) is True and svc._pipeline is None


# ============================================================ S1: recording, in-use guards, defaults

class _Recorder:
    """A fake recording service: ``active_session_ids`` is the probe recording_active() reads."""

    def __init__(self, ids):
        self.ids = list(ids)

    def active_session_ids(self):
        return list(self.ids)


def test_sweep_unloads_nothing_while_a_recording_runs_and_unloads_after_it(monkeypatch):
    from app import state
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "free_cuda_cache", lambda: None)
    calls = []
    gpu_idle.register("e5", lambda s: calls.append(s) or True)
    rec = _Recorder(["call-1"])
    monkeypatch.setattr(state, "recording_service", rec, raising=False)

    assert gpu_idle.sweep(120) == []
    assert calls == [], "a live call keeps its models"

    rec.ids = []
    assert gpu_idle.sweep(120) == ["e5"]


def _blocked_pass(m, tmp_path, name="tiny"):
    """Start a transcription on ``name`` that stays inside inference until released."""
    started, release = threading.Event(), threading.Event()

    def transcribe_fn(handle, audio_path, language, task, progress_callback=None):
        started.set()
        release.wait(timeout=5)
        return {"text": "ok", "segments": [], "language": language}

    m._backend = FakeBackend(transcribe_fn=transcribe_fn)
    m._get_duration_ffprobe = lambda p: 1.0
    audio = tmp_path / "дзвінок.wav"
    audio.write_bytes(b"\x00")
    t = threading.Thread(target=lambda: m.transcribe_with_progress(str(audio), model_name=name))
    t.start()
    assert started.wait(timeout=5)
    return t, release


def test_lru_eviction_skips_a_model_with_a_pass_running(tmp_path):
    m = ModernWhisperManager(force_cpu=True)
    m._cache_size = 1
    t, release = _blocked_pass(m, tmp_path, "tiny")
    try:
        m.load_model("base")
        assert "tiny" in m._models, "the running pass keeps its model"
        assert "handle:tiny" not in m._backend.unload_calls
    finally:
        release.set()
        t.join(timeout=5)
    m.load_model("small")       # nothing runs now: the cache shrinks back to its size
    assert len(m._models) == 1 and "small" in m._models


def test_reset_cuda_skips_a_model_with_a_pass_running(tmp_path):
    m = ModernWhisperManager(force_cpu=True)
    t, release = _blocked_pass(m, tmp_path, "tiny")
    try:
        m.load_model("base")
        m.reset_cuda()
        assert list(m._models) == ["tiny"], "only the idle model goes"
        assert m._backend.unload_calls == ["handle:base"]
    finally:
        release.set()
        t.join(timeout=5)


def test_the_cpu_fallback_model_gets_a_last_use_and_can_unload():
    import torch

    class _OomOnce(FakeBackend):
        def load(self, model_name, device):
            if not self.load_calls:
                self.load_calls.append(model_name)
                raise torch.cuda.OutOfMemoryError("CUDA out of memory")
            return super().load(model_name, device)

    m = ModernWhisperManager(force_cpu=True)
    m._backend = _OomOnce()
    assert m.load_model("tiny") == "handle:tiny"
    assert m.unload_idle(120) == [], "just loaded"
    assert m.unload_idle(120, now=time.monotonic() + 121) == ["tiny"]
    assert m._models == {}


class _Ct2Model:
    def __init__(self, fail=False):
        self.unloaded = 0
        self.fail = fail

    def unload_model(self, to_cpu=False):
        self.unloaded += 1
        if self.fail:
            raise RuntimeError("ctranslate2 refused")


class _FakeWhisperModel:
    instances: list = []

    def __init__(self, name, device=None, compute_type=None, fail=False):
        self.model = _Ct2Model(fail=fail)
        _FakeWhisperModel.instances.append(self)


@pytest.mark.parametrize("fail", [False, True], ids=["unloads", "unload_raises"])
def test_whisper_teardown_calls_unload_model_and_drops_the_handle(fail):
    from whisper_manager_new import FasterWhisperBackend
    backend = FasterWhisperBackend.__new__(FasterWhisperBackend)
    _FakeWhisperModel.instances = []
    backend._WhisperModel = lambda name, device=None, compute_type=None: _FakeWhisperModel(
        name, device, compute_type, fail=fail)
    m = ModernWhisperManager(force_cpu=True)
    m._backend = backend
    m.load_model("tiny")
    assert m.unload_idle(120, now=time.monotonic() + 121) == ["tiny"]
    assert _FakeWhisperModel.instances[0].model.unloaded == 1
    assert m._models == {} and m.current_model is None


def test_default_grace_is_two_minutes(monkeypatch):
    from app.core import settings
    monkeypatch.delenv("RECALL_GPU_IDLE_UNLOAD_MIN", raising=False)
    assert gpu_idle.idle_unload_seconds() == 120
    assert settings.env("RECALL_GPU_IDLE_UNLOAD_MIN") == "2"


# ============================================================ host RAM (S2)

class _FakeKernel32:
    def __init__(self):
        self.calls = []

    def GetCurrentProcess(self):
        return -1

    def SetProcessWorkingSetSizeEx(self, handle, lo, hi, flags):
        self.calls.append((handle, lo, hi, flags))
        return 1


def test_a_sweep_that_unloaded_something_trims_the_working_set_once(monkeypatch):
    k32 = _FakeKernel32()
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "free_cuda_cache", lambda: None)
    monkeypatch.setattr(gpu_idle, "_kernel32", lambda: k32, raising=False)
    gpu_idle.register("e5", lambda s: True)
    gpu_idle.register("reranker", lambda s: True)
    assert gpu_idle.sweep(120) == ["e5", "reranker"]
    assert len(k32.calls) == 1, "one trim per sweep, not per model"
    _h, lo, hi, _f = k32.calls[0]
    assert lo == hi == gpu_idle.TRIM_ALL


def test_a_sweep_that_unloaded_nothing_does_not_trim(monkeypatch):
    k32 = _FakeKernel32()
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "free_cuda_cache", lambda: None)
    monkeypatch.setattr(gpu_idle, "_kernel32", lambda: k32, raising=False)
    gpu_idle.register("e5", lambda s: False)
    assert gpu_idle.sweep(120) == []
    assert k32.calls == []
