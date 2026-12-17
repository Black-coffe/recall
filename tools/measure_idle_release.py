#!/usr/bin/env python3
"""Measure what an idle unload hands back: VRAM and host RAM before load, loaded, after the sweep.

gpu-idle-release-1217 S2. Runs in ITS OWN process: it loads the models here, never talks to the
running Recall, never opens the archive DB and never starts a second app.py (that shares the DB,
the Telegram session and the port with the live one).

Usage:
    .venv/Scripts/python.exe tools/measure_idle_release.py --dry-run
    .venv/Scripts/python.exe tools/measure_idle_release.py [--models whisper,e5,reranker]
        [--whisper-model large-v3-turbo] [--settle 5] [--force]

``--dry-run`` prints the plan and which probes this machine has, loads nothing.
A real run needs a free GPU (no live Recall transcribing, no Unreal): it refuses when less than
``--min-free-gb`` of VRAM is free unless ``--force``. Figures per phase:

- ``private``: process private bytes (what the process holds in RAM and the pagefile);
- ``working set``: resident pages (what the working-set trim hands back);
- ``gpu process``: dedicated VRAM of this process (Windows ``GPU Process Memory`` counter,
  CTranslate2 and the torch reserved pool included);
- ``gpu device``: VRAM used on the card by everyone (nvidia-smi);
- ``torch reserved``: torch's caching allocator only.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

GB = 1024 ** 3
MODELS = ("whisper", "e5", "reranker", "pyannote")
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ------------------------------------------------------------------ probes

def _run(argv: list[str], timeout: float = 20.0) -> str:
    out = subprocess.run(argv, capture_output=True, text=True, timeout=timeout,
                         creationflags=_NO_WINDOW)
    return out.stdout.strip() if out.returncode == 0 else ""


def gpu_device_used_free_gb() -> tuple[float, float] | None:
    """(used, free) GB on GPU 0 by nvidia-smi; None without it."""
    if not shutil.which("nvidia-smi"):
        return None
    try:
        line = _run(["nvidia-smi", "--query-gpu=memory.used,memory.free",
                     "--format=csv,noheader,nounits", "-i", "0"])
        used, free = (float(x) for x in line.split(","))
        return used / 1024, free / 1024
    except Exception:  # noqa: BLE001 - a probe that fails prints "n/a"
        return None


def gpu_process_gb(pid: int) -> float | None:
    """Dedicated VRAM of ``pid`` from the Windows GPU Process Memory counter; None off Windows."""
    if os.name != "nt" or not shutil.which("powershell"):
        return None
    script = (f"$s = (Get-Counter '\\GPU Process Memory(pid_{pid}_*)\\Dedicated Usage' "
              "-ErrorAction SilentlyContinue).CounterSamples; "
              "if ($s) { ($s | Measure-Object -Property CookedValue -Sum).Sum } else { 0 }")
    try:
        out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script])
        return float(out) / GB if out else None
    except Exception:  # noqa: BLE001
        return None


def torch_reserved_gb() -> float | None:
    torch = sys.modules.get("torch")
    try:
        if torch is not None and torch.cuda.is_available() and torch.cuda.is_initialized():
            return torch.cuda.memory_reserved(0) / GB
    except Exception:  # noqa: BLE001
        return None
    return None


def snapshot() -> dict:
    import psutil
    proc = psutil.Process()
    mem = proc.memory_info()
    dev = gpu_device_used_free_gb()
    return {
        "private": getattr(mem, "private", mem.vms) / GB,
        "working set": mem.rss / GB,
        "gpu process": gpu_process_gb(proc.pid),
        "gpu device": dev[0] if dev else None,
        "torch reserved": torch_reserved_gb(),
    }


def _fmt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:6.2f} GB"


def print_table(rows: list[tuple[str, dict]]) -> None:
    keys = list(rows[0][1].keys())
    print(f"{'':16}" + "".join(f"{k:>18}" for k in keys))
    for phase, snap in rows:
        print(f"{phase:16}" + "".join(f"{_fmt(snap[k]):>18}" for k in keys))


# ------------------------------------------------------------------ loading

def load_models(names: list[str], whisper_model: str):
    """Load and use each model once, the way Recall does; the whisper manager (or None)."""
    manager = None
    if "whisper" in names:
        from whisper_manager_new import ModernWhisperManager
        from app.services import gpu_idle
        manager = ModernWhisperManager()
        manager.load_model(whisper_model)
        gpu_idle.register("whisper", lambda s: bool(manager.unload_idle(s)))
        print(f"  whisper {whisper_model} loaded")
    if "e5" in names:
        from app.services import embeddings
        embeddings.embed_query("memory check")
        print("  e5 loaded and used")
    if "reranker" in names:
        from app.services import reranker
        with reranker._slot.use() as model:
            model.predict([("memory check", "memory after an unload")])
        print("  reranker loaded and used")
    if "pyannote" in names:
        from app.services.diarization_service import DiarizationService
        DiarizationService.get_instance()._slot.get()
        print("  pyannote loaded")
    return manager


def sweep_now() -> list:
    """The sweep Recall runs, with a grace this tool has already waited out."""
    from app.services import gpu_idle
    time.sleep(0.05)
    return gpu_idle.sweep(0.01)


# ------------------------------------------------------------------ main

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="print the plan and probes, load nothing")
    ap.add_argument("--models", default="whisper,e5,reranker",
                    help=f"comma list from {','.join(MODELS)}")
    ap.add_argument("--whisper-model", default="large-v3-turbo")
    ap.add_argument("--settle", type=float, default=5.0,
                    help="seconds to wait after the sweep before the last reading")
    ap.add_argument("--min-free-gb", type=float, default=8.0)
    ap.add_argument("--force", action="store_true", help="run even when the GPU is not free")
    args = ap.parse_args(argv)

    names = [n.strip() for n in args.models.split(",") if n.strip()]
    unknown = [n for n in names if n not in MODELS]
    if unknown:
        print(f"unknown models: {', '.join(unknown)} (known: {', '.join(MODELS)})")
        return 2

    dev = gpu_device_used_free_gb()
    print(f"models: {', '.join(names)} (whisper: {args.whisper_model})")
    print("phases: before load -> loaded -> after sweep -> after settle "
          f"({args.settle:.0f} s)")
    print(f"probes: nvidia-smi {'yes' if dev else 'no'}, "
          f"GPU Process Memory counter {'yes' if os.name == 'nt' else 'no'}, psutil yes")
    if dev:
        print(f"gpu now: {dev[0]:.2f} GB used, {dev[1]:.2f} GB free")
    if args.dry_run:
        print("dry run: nothing loaded")
        return 0

    if dev and dev[1] < args.min_free_gb and not args.force:
        print(f"refused: {dev[1]:.2f} GB VRAM free < {args.min_free_gb} GB; the figures would mix "
              "with other programs. Free the GPU or pass --force.")
        return 3

    try:
        from dotenv import load_dotenv
        load_dotenv(os.path.join(ROOT, ".env"), override=False)
    except ImportError:
        pass

    rows = [("before load", snapshot())]
    load_models(names, args.whisper_model)
    rows.append(("loaded", snapshot()))
    unloaded = sweep_now()
    print(f"  sweep unloaded: {', '.join(unloaded) or 'nothing'}")
    rows.append(("after sweep", snapshot()))
    time.sleep(max(0.0, args.settle))
    rows.append(("after settle", snapshot()))
    print()
    print_table(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
