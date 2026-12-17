"""SystemMonitor: CPU/GPU/RAM sampled on request, cached for ``CACHE_S``.

The endpoint used to block for 100 ms on ``psutil.cpu_percent(interval=0.1)``; then a
background thread sampled every second, which kept Recall busy while it had nothing to do
(gpu-idle-release-1217). Now ``get_snapshot()`` samples when asked and reuses the sample for a
short while, so an idle Recall with no page open does no monitoring work at all.
``cpu_percent`` is the average since the previous sample.

GPU memory (gpu-idle-release-1217 S3): torch's ``memory_allocated`` said 2.14 GB while the
process held 12.8 GB, because CTranslate2 (whisper) and torch's reserved pool are outside it.
So the figures come from outside torch:

- ``gpu_process_used_gb``: dedicated VRAM of this process, Windows ``GPU Process Memory``
  counter (PDH), every allocator included; ``gpu_process_shared_gb`` is its spill into RAM;
- ``gpu_device_used_gb`` / ``gpu_memory_total_gb`` / ``gpu_name``: the whole card, nvidia-smi;
- ``gpu_memory_used_gb``: the process figure, torch reserved when the counter is unreadable
  (``gpu_memory_source`` says which); ``gpu_torch_allocated_gb`` / ``gpu_torch_reserved_gb``
  only when torch already has a CUDA context;
- ``models_loaded``: the models the gpu_idle registry holds now.

Reading never creates a CUDA context: torch is asked only when its context already exists, so
the stats do not hold VRAM after the models unload.
"""
from __future__ import annotations

import ctypes
import logging
import os
import subprocess
import threading
import time
from typing import Dict, Optional

import psutil


try:
    import torch  # for GPU stats
    _HAS_TORCH = True
except ImportError:
    _HAS_TORCH = False


logger = logging.getLogger(__name__)

#: A sample younger than this is served again (several tabs, /api/metrics and the MCP).
CACHE_S = 2.0

GB = 1024 ** 3
MIB = 1024 ** 2

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# PDH (Performance Data Helper) constants.
_PDH_FMT_LARGE = 0x00000400
_PDH_MORE_DATA = 0x800007D2
_PDH_NO_DATA = 0x800007D5


class _PdhFmtValue(ctypes.Structure):
    # PDH_FMT_COUNTERVALUE: CStatus + an 8-byte union; only the LONGLONG member is read.
    _fields_ = [("CStatus", ctypes.c_ulong), ("largeValue", ctypes.c_longlong)]


class _PdhItem(ctypes.Structure):
    # PDH_FMT_COUNTERVALUE_ITEM_W
    _fields_ = [("szName", ctypes.c_wchar_p), ("FmtValue", _PdhFmtValue)]


_pdh_dll = None


def _pdh():
    """pdh.dll with the four calls typed (a private WinDLL); None off Windows."""
    global _pdh_dll
    if os.name != "nt":
        return None
    if _pdh_dll is None:
        from ctypes import wintypes
        dll = ctypes.WinDLL("pdh")
        dll.PdhOpenQueryW.restype = ctypes.c_ulong
        dll.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        dll.PdhAddEnglishCounterW.restype = ctypes.c_ulong
        dll.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t,
                                              ctypes.POINTER(wintypes.HANDLE)]
        dll.PdhCollectQueryData.restype = ctypes.c_ulong
        dll.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        dll.PdhGetFormattedCounterArrayW.restype = ctypes.c_ulong
        dll.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                     ctypes.POINTER(wintypes.DWORD),
                                                     ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        dll.PdhCloseQuery.restype = ctypes.c_ulong
        dll.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        _pdh_dll = dll
    return _pdh_dll


def _pdh_sum(dll, counter) -> int:
    """Sum of every instance of a wildcard counter (one per GPU adapter of the process)."""
    from ctypes import wintypes
    size, count = wintypes.DWORD(0), wintypes.DWORD(0)
    status = dll.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(size),
                                              ctypes.byref(count), None)
    if status != _PDH_MORE_DATA or not size.value:
        return 0
    buf = (ctypes.c_byte * size.value)()
    status = dll.PdhGetFormattedCounterArrayW(counter, _PDH_FMT_LARGE, ctypes.byref(size),
                                              ctypes.byref(count), buf)
    if status != 0:
        raise OSError(f"PdhGetFormattedCounterArrayW: 0x{status:08X}")
    items = ctypes.cast(buf, ctypes.POINTER(_PdhItem))
    return sum(items[i].FmtValue.largeValue for i in range(count.value)
               if items[i].FmtValue.CStatus == 0)


def _read_process_gpu(pid: int) -> Optional[Dict[str, float]]:
    """``{"dedicated", "shared"}`` bytes of GPU memory held by ``pid``; None when unreadable.

    The Windows ``GPU Process Memory`` counter sees every allocation of the process (CTranslate2,
    torch's reserved pool, cuDNN workspaces), unlike torch's own figures. A process with no GPU
    memory has no instance: that reads as 0, not as unreadable."""
    try:
        dll = _pdh()
        if dll is None:
            return None
        from ctypes import wintypes
        query = wintypes.HANDLE()
        status = dll.PdhOpenQueryW(None, 0, ctypes.byref(query))
        if status != 0:
            logger.debug("PdhOpenQuery failed: 0x%08X", status)
            return None
        try:
            counters = {}
            for key, name in (("dedicated", "Dedicated Usage"), ("shared", "Shared Usage")):
                counter = wintypes.HANDLE()
                path = f"\\GPU Process Memory(pid_{int(pid)}_*)\\{name}"
                status = dll.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(counter))
                if status != 0:  # no such counter object on this machine
                    logger.debug("PdhAddEnglishCounter %s failed: 0x%08X", path, status)
                    return None
                counters[key] = counter
            status = dll.PdhCollectQueryData(query)
            if status == _PDH_NO_DATA:  # no instance: the process holds no GPU memory
                return {"dedicated": 0.0, "shared": 0.0}
            if status != 0:
                logger.debug("PdhCollectQueryData failed: 0x%08X", status)
                return None
            return {key: float(_pdh_sum(dll, c)) for key, c in counters.items()}
        finally:
            dll.PdhCloseQuery(query)
    except Exception:  # noqa: BLE001 - stats must not fail on a probe; the caller falls back
        logger.debug("GPU process counter unreadable", exc_info=True)
        return None


def _read_device_gpu() -> Optional[Dict]:
    """``{"name", "used", "total"}`` (bytes) of GPU 0 from nvidia-smi; None without it.

    nvidia-smi, not torch: under WDDM ``torch.cuda.mem_get_info`` does not see other programs,
    and asking torch would create a CUDA context in this process."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total",
             "--format=csv,noheader,nounits", "-i", "0"],
            capture_output=True, text=True, timeout=5, creationflags=_NO_WINDOW)
        line = (out.stdout or "").strip().splitlines()[0]
        name, used, total = (part.strip() for part in line.rsplit(",", 2))
        return {"name": name, "used": int(float(used) * MIB), "total": int(float(total) * MIB)}
    except Exception:  # noqa: BLE001 - no NVIDIA driver / tool: the card figures are absent
        logger.debug("nvidia-smi unreadable", exc_info=True)
        return None


def _read_torch_gpu() -> Optional[Dict[str, int]]:
    """torch's allocated/reserved bytes, only when torch already has a CUDA context.

    ``memory_reserved`` and friends on a fresh process would initialise CUDA and pin a context
    (hundreds of MB of VRAM) just to report it, after every model has been unloaded."""
    if not _HAS_TORCH:
        return None
    try:
        if not torch.cuda.is_initialized():
            return None
        return {"allocated": int(torch.cuda.memory_allocated(0)),
                "reserved": int(torch.cuda.memory_reserved(0))}
    except Exception:  # noqa: BLE001 - stats must not fail on a probe
        logger.debug("torch GPU stats unreadable", exc_info=True)
        return None


def _cuda_available() -> bool:
    """Whether torch sees a CUDA device (no context is created by this check)."""
    if not _HAS_TORCH:
        return False
    try:
        return bool(torch.cuda.is_available())
    except Exception:  # noqa: BLE001
        logger.debug("torch.cuda.is_available failed", exc_info=True)
        return False


def _models_loaded() -> list:
    try:
        from app.services import gpu_idle
        return gpu_idle.loaded_models()
    except Exception:  # noqa: BLE001 - stats must not fail on the registry
        logger.debug("gpu_idle.loaded_models failed", exc_info=True)
        return []


class SystemMonitor:
    def __init__(self, cache_s: float = CACHE_S):
        self._cache_s = max(0.0, cache_s)
        self._lock = threading.Lock()
        self._snapshot: Optional[Dict] = None
        self._sampled_at = 0.0
        # Prime cpu_percent: the first call always returns 0.0
        psutil.cpu_percent(interval=None)

    def get_snapshot(self) -> Dict:
        """The current CPU/GPU/RAM figures; sampled now unless a fresh sample exists."""
        with self._lock:
            now = time.monotonic()
            if self._snapshot is None or now - self._sampled_at >= self._cache_s:
                self._snapshot = self._collect()
                self._sampled_at = now
            return dict(self._snapshot)

    def _collect(self) -> Dict:
        vm = psutil.virtual_memory()
        snap: Dict = {
            "cpu_percent": psutil.cpu_percent(interval=None),  # non-blocking
            "memory_percent": vm.percent,
            "memory_available_gb": vm.available / GB,
            "memory_total_gb": vm.total / GB,
            "gpu_available": False,
            "models_loaded": _models_loaded(),
            "ts": time.time(),
        }
        device = _read_device_gpu()
        process = _read_process_gpu(os.getpid())
        torch_gpu = _read_torch_gpu()
        snap["gpu_available"] = bool(device) or _cuda_available()
        if not snap["gpu_available"]:
            return snap
        if device:
            snap["gpu_name"] = device["name"]
            snap["gpu_device_used_gb"] = device["used"] / GB
            snap["gpu_memory_total_gb"] = device["total"] / GB
        if torch_gpu:
            snap["gpu_torch_allocated_gb"] = torch_gpu["allocated"] / GB
            snap["gpu_torch_reserved_gb"] = torch_gpu["reserved"] / GB
        if process is not None:
            snap["gpu_process_used_gb"] = process["dedicated"] / GB
            snap["gpu_process_shared_gb"] = process["shared"] / GB
            snap["gpu_memory_used_gb"] = snap["gpu_process_used_gb"]
            snap["gpu_memory_source"] = "process"
        else:
            # No CUDA context in torch = torch holds nothing; CTranslate2 is then unseen.
            snap["gpu_memory_used_gb"] = (torch_gpu["reserved"] / GB) if torch_gpu else 0.0
            snap["gpu_memory_source"] = "torch_reserved"
        total = snap.get("gpu_memory_total_gb")
        if total:
            snap["gpu_utilization"] = snap["gpu_memory_used_gb"] / total * 100
        return snap


# Global monitor (one per process); it runs nothing until a request asks for a snapshot.
monitor = SystemMonitor()
