"""One load/use/release path for Recall's GPU models (RECALL_GPU_IDLE_UNLOAD_MIN, default 2 min).

Recall loads whisper, pyannote, e5 and the reranker when work needs them. Left there forever
they hold several GB of VRAM that other programs need; when the card overflows, Windows spills
VRAM into system memory and a transcription slows from ~40x to ~2x realtime (2026-12-17: a
73-min file and two Unreal Editors). So every model lives in a slot:

- ``ModelSlot`` owns one lazily loaded model (e5, the reranker, pyannote): ``with slot.use() as m``
  loads it when absent and counts the use; the sweep unloads it once nobody used it for the grace.
- ``IdleSlot`` is the use tracking alone, for an owner that keeps its models itself (whisper's
  LRU cache keeps one slot per model name).

One daemon thread sweeps every ``SWEEP_EVERY_S``: a model in use is never unloaded, nothing is
unloaded while a recording runs (the live call keeps its models), and after an unload the CUDA
caches go back to the driver and the process working set is trimmed, so the host RAM the
models touched is handed back too. The next use loads the model again.
"""
from __future__ import annotations

import contextlib
import ctypes
import gc
import logging
import os
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional

logger = logging.getLogger(__name__)

SWEEP_EVERY_S = 30.0

_unloaders: Dict[str, Callable[[float], bool]] = {}
#: name -> ``() -> list of loaded model names`` (``models_loaded`` in /api/system_stats).
_probes: Dict[str, Callable[[], List[str]]] = {}
_registry_lock = threading.Lock()
_sweeper: Optional[threading.Thread] = None


def idle_unload_seconds() -> float:
    """The idle time after which a model is unloaded; 0 = never."""
    from app.core import settings
    raw = settings.env("RECALL_GPU_IDLE_UNLOAD_MIN")
    try:
        minutes = float(raw)
    except ValueError:
        logger.warning("[gpu_idle] RECALL_GPU_IDLE_UNLOAD_MIN=%r is not a number; using 2", raw)
        minutes = 2.0
    return max(0.0, minutes * 60.0)


def _recording_active() -> bool:
    """A live call keeps its models; a probe that fails reads as "recording" (keep them)."""
    from app.services.recording.state import recording_active
    return recording_active(default=True)


class IdleSlot:
    """Use tracking of one model: unload only when unused for ``max_idle_s``."""

    def __init__(self, name: str):
        self.name = name
        self.lock = threading.Lock()
        self.in_use = 0
        self.last_used = time.monotonic()

    @contextlib.contextmanager
    def use(self):
        """Wrap every use of the model, from getting it to the end of inference."""
        with self.lock:
            self.in_use += 1
        try:
            yield
        finally:
            with self.lock:
                self.in_use -= 1
                self.last_used = time.monotonic()

    def touch(self) -> None:
        """Mark a use now (a load, a cache hit)."""
        with self.lock:
            self.last_used = time.monotonic()

    def idle_for(self, max_idle_s: float, now: Optional[float] = None) -> bool:
        """Unused and idle at least ``max_idle_s``; the caller holds ``lock``."""
        now = time.monotonic() if now is None else now
        return not self.in_use and now - self.last_used >= max_idle_s

    def unload_if_idle(self, max_idle_s: float, is_loaded: Callable[[], bool],
                       unload: Callable[[], None], *, now: Optional[float] = None) -> bool:
        """Call ``unload`` when loaded, unused and idle long enough; True when it did."""
        if max_idle_s <= 0:
            return False
        with self.lock:
            if not is_loaded() or not self.idle_for(max_idle_s, now):
                return False
            unload()
        logger.info("[gpu_idle] %s unloaded after %.1f min idle", self.name, max_idle_s / 60)
        return True


class ModelSlot:
    """One lazily loaded model: loaded on first use, counted while used, unloaded when idle.

    ``loader()`` builds the model; ``teardown(model)`` (optional) releases what dropping the
    reference does not. ``register_sweep`` puts the slot on the idle sweep."""

    def __init__(self, name: str, loader: Callable[[], Any], *,
                 teardown: Optional[Callable[[Any], None]] = None, register_sweep: bool = True):
        self.name = name
        self.idle = IdleSlot(name)
        self.model: Any = None
        self._loader = loader
        self._teardown = teardown
        self._load_lock = threading.Lock()
        if register_sweep:
            register(name, self.unload_if_idle, loaded=self.loaded_names)

    @property
    def loaded(self) -> bool:
        return self.model is not None

    def loaded_names(self) -> List[str]:
        """``[name]`` while the model is loaded, else ``[]`` (the registry's probe)."""
        return [self.name] if self.loaded else []

    def get(self) -> Any:
        """The model, loading it when absent. Inside ``use()`` the sweep cannot take it away."""
        model = self.model
        if model is not None:
            return model
        with self._load_lock:
            if self.model is None:
                self.model = self._loader()
                self.idle.touch()
            return self.model

    @contextlib.contextmanager
    def use(self) -> Iterator[Any]:
        """``with slot.use() as model``: held from load to the end of inference."""
        with self.idle.use():
            yield self.get()

    def _drop(self) -> None:
        model, self.model = self.model, None
        if model is not None and self._teardown is not None:
            try:
                self._teardown(model)
            except Exception:  # noqa: BLE001 - the reference is dropped regardless
                logger.warning("[gpu_idle] teardown of %s failed", self.name, exc_info=True)

    def unload_if_idle(self, max_idle_s: float, *, now: Optional[float] = None) -> bool:
        """The sweep's entry: unload when loaded, unused and idle for ``max_idle_s``."""
        return self.idle.unload_if_idle(max_idle_s, lambda: self.loaded, self._drop, now=now)

    def unload(self) -> None:
        """Drop the model now unless it is in use (tests, shutdown)."""
        with self.idle.lock:
            if not self.idle.in_use:
                self._drop()


def register(name: str, unload_if_idle: Callable[[float], bool], *,
             loaded: Optional[Callable[[], List[str]]] = None) -> None:
    """``unload_if_idle(max_idle_s) -> bool`` is called on every sweep; ``loaded()`` names the
    models this owner holds now. It is called from a stats request, so it must not wait for a
    model load."""
    with _registry_lock:
        _unloaders[name] = unload_if_idle
        if loaded is not None:
            _probes[name] = loaded
        else:
            _probes.pop(name, None)


def loaded_models() -> List[str]:
    """Every model the registered owners hold now, sorted; a failing probe is skipped."""
    with _registry_lock:
        probes = list(_probes.items())
    names: List[str] = []
    for owner, probe in probes:
        try:
            names.extend(probe())
        except Exception:  # noqa: BLE001 - one owner's probe must not hide the others
            logger.debug("[gpu_idle] loaded probe of %s failed", owner, exc_info=True)
    return sorted(names)


def free_cuda_cache() -> None:
    """Hand freed blocks of torch's caching allocator back to the driver."""
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001 - best effort: the next sweep tries again
        logger.debug("[gpu_idle] empty_cache failed", exc_info=True)


#: ``(SIZE_T)-1`` for both bounds of SetProcessWorkingSetSizeEx: drop as many pages as possible.
TRIM_ALL = ctypes.c_size_t(-1).value


def _kernel32():
    """kernel32 with the two calls typed (a private WinDLL: the shared ``windll`` stays untouched);
    None off Windows."""
    if os.name != "nt":
        return None
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.argtypes = []
    k32.SetProcessWorkingSetSizeEx.restype = wintypes.BOOL
    k32.SetProcessWorkingSetSizeEx.argtypes = [wintypes.HANDLE, ctypes.c_size_t,
                                               ctypes.c_size_t, wintypes.DWORD]
    return k32


def trim_working_set() -> bool:
    """Hand the pages of the process working set back to Windows; True when it did.

    The weights an unload freed sit in pages the process no longer needs; trimming lets
    Windows take them now instead of when memory runs short. Pages still in use fault back
    in on their next touch."""
    try:
        k32 = _kernel32()
        if k32 is None:
            return False
        if not k32.SetProcessWorkingSetSizeEx(k32.GetCurrentProcess(), TRIM_ALL, TRIM_ALL, 0):
            logger.debug("[gpu_idle] working-set trim refused (error %s)", ctypes.get_last_error())
            return False
        return True
    except Exception:  # noqa: BLE001 - best effort: the next sweep tries again
        logger.debug("[gpu_idle] working-set trim failed", exc_info=True)
        return False


def sweep(max_idle_s: Optional[float] = None) -> list:
    """Unload every idle model once; the names unloaded. Nothing while a recording runs."""
    max_idle_s = idle_unload_seconds() if max_idle_s is None else max_idle_s
    if max_idle_s <= 0:
        return []
    if _recording_active():
        return []
    with _registry_lock:
        items = list(_unloaders.items())
    done = []
    for name, fn in items:
        try:
            if fn(max_idle_s):
                done.append(name)
        except Exception:  # noqa: BLE001 - one model's failure must not stop the others
            logger.warning("[gpu_idle] unloading %s failed", name, exc_info=True)
    if done:
        free_cuda_cache()
        trim_working_set()
    return done


def start_sweeper() -> Optional[threading.Thread]:
    """Start the periodic sweep (idempotent); None when switched off."""
    global _sweeper
    if idle_unload_seconds() <= 0:
        logger.info("[gpu_idle] idle unload off (RECALL_GPU_IDLE_UNLOAD_MIN=0)")
        return None
    if _sweeper is not None and _sweeper.is_alive():
        return _sweeper

    def _loop():
        while True:
            time.sleep(SWEEP_EVERY_S)
            try:
                sweep()
            except Exception:  # noqa: BLE001 - the sweeper must outlive one bad pass
                logger.warning("[gpu_idle] sweep failed", exc_info=True)

    _sweeper = threading.Thread(target=_loop, name="gpu-idle-unload", daemon=True)
    _sweeper.start()
    logger.info("[gpu_idle] models unload after %.1f min idle", idle_unload_seconds() / 60)
    return _sweeper
