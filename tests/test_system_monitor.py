"""SystemMonitor samples on request (gpu-idle-release-1217 S2): no 1 s loop burning CPU while idle."""
from __future__ import annotations

import threading
from pathlib import Path

from app.services import system_monitor as sm


def _monitor_threads():
    return [t for t in threading.enumerate() if t.name == "SystemMonitor" and t.is_alive()]


def test_monitor_starts_no_thread_and_samples_on_request(monkeypatch):
    before = len(_monitor_threads())
    collected = []
    m = sm.SystemMonitor()
    monkeypatch.setattr(m, "_collect", lambda: collected.append(1) or {"cpu_percent": 7.0, "ts": 1.0})
    assert m.get_snapshot()["cpu_percent"] == 7.0, "the first request samples"
    assert len(_monitor_threads()) == before


def test_snapshot_is_cached_briefly(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(sm.time, "monotonic", lambda: clock[0])
    m = sm.SystemMonitor()
    collected = []
    monkeypatch.setattr(m, "_collect", lambda: collected.append(1) or {"n": len(collected)})
    assert m.get_snapshot()["n"] == 1
    clock[0] += sm.CACHE_S / 2
    assert m.get_snapshot()["n"] == 1, "a request within the cache window reuses the sample"
    clock[0] += sm.CACHE_S
    assert m.get_snapshot()["n"] == 2


def test_app_does_not_start_a_monitor_loop():
    src = (Path(__file__).resolve().parent.parent / "app.py").read_text(encoding="utf-8")
    assert "system_monitor.start(" not in src
