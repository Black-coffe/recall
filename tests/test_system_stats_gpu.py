"""/api/system_stats reports what Recall really holds on the GPU (gpu-idle-release-1217 S3).

torch's ``memory_allocated`` said 2.14 GB while the process held 12.8 GB: CTranslate2 (whisper)
and torch's reserved pool are outside it. The figure now comes from the Windows per-process GPU
counter, the card total from nvidia-smi, and the loaded models from the gpu_idle registry. Reading
the stats must not create or keep a CUDA context itself.
"""
from __future__ import annotations

import os
import subprocess
import types

import pytest
from flask import Flask

from app import state
from app.blueprints.system import system_bp
from app.services import gpu_idle
from app.services import system_monitor as sm

GB = 1024 ** 3


@pytest.fixture
def registry(monkeypatch):
    """An empty gpu_idle registry for the test; the process-wide one is restored after."""
    monkeypatch.setattr(gpu_idle, "_unloaders", {})
    monkeypatch.setattr(gpu_idle, "_probes", {}, raising=False)


@pytest.fixture
def client(monkeypatch, registry):
    monkeypatch.setattr(state, "system_monitor", sm.SystemMonitor(cache_s=0))
    app = Flask(__name__)
    app.register_blueprint(system_bp)
    return app.test_client()


def _fake_readers(monkeypatch, *, process=None, device=None, torch_gpu=None):
    monkeypatch.setattr(sm, "_read_process_gpu", lambda pid: process)
    monkeypatch.setattr(sm, "_read_device_gpu", lambda: device)
    monkeypatch.setattr(sm, "_read_torch_gpu", lambda: torch_gpu)


def test_stats_report_the_process_gpu_memory_not_torch_allocated(client, monkeypatch):
    _fake_readers(monkeypatch,
                  process={"dedicated": 12.8 * GB, "shared": 0.5 * GB},
                  device={"name": "Fake RTX", "used": 20.0 * GB, "total": 24.0 * GB},
                  torch_gpu={"allocated": 2.14 * GB, "reserved": 3.0 * GB})
    data = client.get("/api/system_stats").get_json()
    assert data["gpu_process_used_gb"] == pytest.approx(12.8)
    assert data["gpu_device_used_gb"] == pytest.approx(20.0)
    assert data["gpu_memory_used_gb"] == pytest.approx(12.8), "the process figure, not torch's"
    assert data["gpu_memory_total_gb"] == pytest.approx(24.0)
    assert data["gpu_memory_source"] == "process"
    assert data["gpu_name"] == "Fake RTX"
    assert data["gpu_available"] is True
    assert data["gpu_torch_allocated_gb"] == pytest.approx(2.14)


def test_torch_reserved_is_the_fallback_when_the_process_counter_is_unreadable(client, monkeypatch):
    _fake_readers(monkeypatch, process=None,
                  device={"name": "Fake RTX", "used": 20.0 * GB, "total": 24.0 * GB},
                  torch_gpu={"allocated": 1.0 * GB, "reserved": 3.0 * GB})
    data = client.get("/api/system_stats").get_json()
    assert data["gpu_memory_used_gb"] == pytest.approx(3.0)
    assert data["gpu_memory_source"] == "torch_reserved"
    assert "gpu_process_used_gb" not in data


def test_models_loaded_come_from_the_gpu_idle_registry(client, monkeypatch):
    _fake_readers(monkeypatch)
    slot = gpu_idle.ModelSlot("embeddings", lambda: object())
    gpu_idle.register("whisper", lambda s: False, loaded=lambda: ["whisper large-v3-turbo"])
    assert client.get("/api/system_stats").get_json()["models_loaded"] == ["whisper large-v3-turbo"]
    slot.get()
    assert client.get("/api/system_stats").get_json()["models_loaded"] == [
        "embeddings", "whisper large-v3-turbo"]
    slot.unload()
    assert client.get("/api/system_stats").get_json()["models_loaded"] == ["whisper large-v3-turbo"]


def test_a_failing_probe_does_not_break_the_list(registry):
    gpu_idle.register("bad", lambda s: False, loaded=lambda: 1 / 0)
    gpu_idle.register("whisper", lambda s: False, loaded=lambda: ["whisper small"])
    assert gpu_idle.loaded_models() == ["whisper small"]


class _NoContextCuda:
    """torch.cuda that fails the test when anything but the cheap probes is called."""

    def __init__(self, initialized: bool):
        self._initialized = initialized

    def is_available(self):
        return True

    def is_initialized(self):
        return self._initialized

    def memory_allocated(self, _i=0):
        assert self._initialized, "read torch stats without a CUDA context"
        return 1 * GB

    def memory_reserved(self, _i=0):
        assert self._initialized, "read torch stats without a CUDA context"
        return 2 * GB

    def get_device_name(self, _i=0):
        raise AssertionError("get_device_name can create a CUDA context")

    def get_device_properties(self, _i=0):
        raise AssertionError("get_device_properties can create a CUDA context")


def test_torch_is_read_only_when_its_cuda_context_already_exists(monkeypatch):
    monkeypatch.setattr(sm, "_HAS_TORCH", True)
    monkeypatch.setattr(sm, "torch", types.SimpleNamespace(cuda=_NoContextCuda(True)), raising=False)
    assert sm._read_torch_gpu() == {"allocated": 1 * GB, "reserved": 2 * GB}
    monkeypatch.setattr(sm, "torch", types.SimpleNamespace(cuda=_NoContextCuda(False)), raising=False)
    assert sm._read_torch_gpu() is None


def test_a_sample_never_creates_a_cuda_context(monkeypatch, registry):
    monkeypatch.setattr(sm, "_HAS_TORCH", True)
    monkeypatch.setattr(sm, "torch", types.SimpleNamespace(cuda=_NoContextCuda(False)), raising=False)
    monkeypatch.setattr(sm, "_read_process_gpu", lambda pid: {"dedicated": 0.0, "shared": 0.0})
    monkeypatch.setattr(sm, "_read_device_gpu", lambda: None)
    snap = sm.SystemMonitor(cache_s=0).get_snapshot()
    assert snap["gpu_available"] is True
    assert snap["gpu_memory_used_gb"] == 0.0
    assert "gpu_name" not in snap


def test_device_reader_parses_nvidia_smi(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 0, stdout="NVIDIA GeForce RTX 3090, 23147, 24576\n")

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    got = sm._read_device_gpu()
    assert seen["argv"][0] == "nvidia-smi"
    assert got == {"name": "NVIDIA GeForce RTX 3090", "used": 23147 * 1024 ** 2,
                   "total": 24576 * 1024 ** 2}


def test_device_reader_is_none_without_nvidia_smi(monkeypatch):
    def missing(argv, **kw):
        raise FileNotFoundError(argv[0])

    monkeypatch.setattr(sm.subprocess, "run", missing)
    assert sm._read_device_gpu() is None


@pytest.mark.skipif(os.name != "nt", reason="the GPU Process Memory counter is Windows-only")
def test_process_reader_reads_the_windows_counter_for_this_process():
    got = sm._read_process_gpu(os.getpid())
    assert got is not None, "the GPU Process Memory counter is readable on this machine"
    assert got["dedicated"] >= 0 and got["shared"] >= 0
