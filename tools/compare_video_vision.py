#!/usr/bin/env python3
"""Haiku 4.5 vs Haiku 5.5 on screen keyframes (doc-visuals-06, plan C9).

A read-only measurement. It describes about N keyframes of analysed screen recordings with
two Claude models and writes a markdown report with the numbers and both texts side by side.
It draws no conclusion and changes nothing in the product: it calls
``video_vision.describe_frame(..., backend="claude", model=<one of the two>)`` and never writes
the DB, the settings or ``.env``.

    .venv/Scripts/python.exe tools/compare_video_vision.py --frames 20 --db whisper_history.db --out measure/video-vision.md
    .venv/Scripts/python.exe tools/compare_video_vision.py --dry-run --frames 20 --db whisper_history.db

Every image comes from ``video_timeline.render_frame`` (secrets painted over). A frame that
comes back without OCR text is skipped and never sent. The report is written only on a real run.
"""
from __future__ import annotations

import argparse
import logging
import math
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import models as _models  # noqa: E402
from app.services import pricing  # noqa: E402
from app.services import video_timeline  # noqa: E402
from app.services import video_vision  # noqa: E402

logger = logging.getLogger("compare_video_vision")

# (model id, label). The 4.5 id is the dated one: pricing has its rate, the bare alias does not.
MODELS = (
    (_models.HAIKU_4_5, "Haiku 4.5"),
    ("claude-haiku-5-5", "Haiku 5.5"),
)
FRAME_TYPES = ("slide", "screen_share")
# Dry-run estimate only: nominal thumb size of render_frame and an assumed answer length.
DRY_IMAGE = (960, 540)
DRY_OUT_TOKENS = 60
IMAGE_TOKEN_DIVISOR = 750   # Claude image tokens ≈ width * height / 750


def _hms(t: float) -> str:
    return f"{int(t // 3600):02d}:{int(t % 3600 // 60):02d}:{int(t % 60):02d}"


def _quotas(n: int, sizes: list) -> list:
    """Split n picks over the recordings as evenly as their sizes allow (water-filling)."""
    take = [0] * len(sizes)
    left = n
    while left > 0:
        open_ = [i for i, s in enumerate(sizes) if take[i] < s]
        if not open_:
            break
        share = max(1, left // len(open_))
        for i in open_:
            step = min(share, sizes[i] - take[i], left)
            take[i] += step
            left -= step
            if left == 0:
                break
    return take


def select_frames(db_path: str, n: int) -> dict:
    """Deterministic pick of up to n keyframes (slide / screen_share, not duplicates, analysed
    recordings only), spread evenly over the recordings. Read-only connection."""
    conn = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT k.id, k.transcription_id, k.ts_offset_sec, k.video_time_sec, k.frame_type, k.ocr_text "
            "FROM video_keyframes k JOIN transcriptions t ON t.id = k.transcription_id "
            "WHERE t.video_analysis_at IS NOT NULL AND t.deleted_at IS NULL "
            "AND k.frame_type IN (?, ?) AND k.duplicate_of IS NULL "
            "ORDER BY k.transcription_id, k.ts_offset_sec, k.id",
            FRAME_TYPES).fetchall()
    finally:
        conn.close()
    by_tid: dict = {}
    for r in rows:
        by_tid.setdefault(r["transcription_id"], []).append(dict(r))
    tids = sorted(by_tid)
    take = _quotas(int(n), [len(by_tid[t]) for t in tids])
    chosen = []
    for tid, count in zip(tids, take):
        cands = by_tid[tid]
        offset = float(video_timeline._track_offset(db_path, tid) or 0.0)
        for i in range(count):
            r = cands[(i * len(cands)) // count]          # evenly spaced, strictly increasing
            base = r["video_time_sec"] if r["video_time_sec"] is not None else r["ts_offset_sec"]
            chosen.append({
                "keyframe_id": r["id"],
                "transcription_id": tid,
                "frame_type": r["frame_type"],
                "ocr_in_db": bool((r["ocr_text"] or "").strip()),
                "frame_time": round(float(base) + offset, 2),   # the timeline time render_frame takes
            })
    return {"chosen": chosen, "available": len(rows)}


def _tokens_in(width: int, height: int) -> int:
    return math.ceil(width * height / IMAGE_TOKEN_DIVISOR) + math.ceil(len(video_vision._PROMPT) / 4)


def _call_cost(model: str, width: int, height: int, text: str) -> float:
    tout = math.ceil(len(text) / 4) if text else 0
    return pricing.estimate_cost(model, _tokens_in(width, height), tout)


def _dry_run(picked: dict, n: int) -> int:
    chosen = picked["chosen"]
    print(f"Chosen frames: {len(chosen)} of {picked['available']} eligible (requested {n}).")
    for f in chosen:
        print(f"  record #{f['transcription_id']} · {_hms(f['frame_time'])} · keyframe {f['keyframe_id']} "
              f"· {f['frame_type']} · OCR in DB: {'yes' if f['ocr_in_db'] else 'no'}")
    w, h = DRY_IMAGE
    for model, label in MODELS:
        per = pricing.estimate_cost(model, _tokens_in(w, h), DRY_OUT_TOKENS)
        print(f"Estimated cost {label} ({model}): ${per * len(chosen):.4f} "
              f"for {len(chosen)} frames (nominal {w}x{h}, {DRY_OUT_TOKENS} output tokens per frame)")
    print("Dry run: no frame rendered, no backend called, no report written.")
    return 0


def _describe_all(db_path: str, chosen: list, tmp: str) -> list:
    frames = []
    for f in chosen:
        rec = dict(f, skipped=None, calls={}, size=None)
        try:
            img, meta = video_timeline.render_frame(db_path, f["transcription_id"], f["frame_time"],
                                                    size="thumb")
        except Exception as exc:  # one frame must not stop the run; the report says why
            logger.warning("render failed for keyframe %s: %s", f["keyframe_id"], exc)
            rec["skipped"] = f"render failed ({type(exc).__name__})"
            frames.append(rec)
            continue
        if not (meta.get("frame_text") or "").strip():
            rec["skipped"] = "no OCR text: not sent"
            frames.append(rec)
            continue
        width, height = img.size
        rec["size"] = (width, height)
        path = Path(tmp) / f"frame-{f['keyframe_id']}.png"
        img.save(path, "PNG")                              # lossless: the describer sees the same pixels
        for model, _label in MODELS:
            t0 = time.perf_counter()
            text = (video_vision.describe_frame(str(path), backend="claude", model=model,
                                                prompt=video_vision._PROMPT) or "").strip()
            rec["calls"][model] = {
                "ok": bool(text), "text": text, "seconds": time.perf_counter() - t0,
                "cost": _call_cost(model, width, height, text),
            }
        frames.append(rec)
    return frames


def _summary_rows(frames: list) -> list:
    rows = []
    for model, label in MODELS:
        calls = [fr["calls"][model] for fr in frames if model in fr["calls"]]
        ok = [c for c in calls if c["ok"]]
        mean_s = sum(c["seconds"] for c in calls) / len(calls) if calls else 0.0
        mean_len = sum(len(c["text"]) for c in ok) / len(ok) if ok else 0.0
        cost = sum(c["cost"] for c in calls)
        rows.append((label, model, len(ok), len(calls) - len(ok), mean_s, cost, mean_len))
    return rows


def _report(picked: dict, n: int, frames: list, db_path: str) -> str:
    lines = [
        "# Video keyframes: Haiku 4.5 vs Haiku 5.5",
        "",
        f"DB: `{db_path}` · requested frames: {n} · chosen: {len(picked['chosen'])} "
        f"of {picked['available']} eligible",
    ]
    if len(picked["chosen"]) < n:
        lines.append(f"Only {picked['available']} eligible frames exist, so {len(picked['chosen'])} were used "
                     f"instead of {n}.")
    skipped = [fr for fr in frames if fr["skipped"]]
    if skipped:
        lines.append(f"Skipped frames: {len(skipped)} (not sent, or render failed).")
    lines += [
        "",
        "## Summary",
        "",
        "| Model | Frames described | Failed calls | Mean seconds per call | Estimated cost ($) | Mean description length (chars) |",
        "|---|---|---|---|---|---|",
    ]
    for label, model, ok, failed, mean_s, cost, mean_len in _summary_rows(frames):
        lines.append(f"| {label} (`{model}`) | {ok} | {failed} | {mean_s:.2f} | {cost:.4f} | {mean_len:.0f} |")
    lines += [
        "",
        "Cost is an estimate: input = image size / 750 + prompt tokens, output = description length / 4. "
        "Failed calls are counted at input cost only when the backend answered empty.",
        "",
        "## Frames",
    ]
    for fr in frames:
        lines += ["", f"### Record #{fr['transcription_id']} · {_hms(fr['frame_time'])} · "
                      f"keyframe {fr['keyframe_id']} ({fr['frame_type']})"]
        if fr["skipped"]:
            lines.append(f"Skipped: {fr['skipped']}.")
            continue
        for model, label in MODELS:
            c = fr["calls"][model]
            if c["ok"]:
                lines += ["", f"**{label}** ({c['seconds']:.2f} s): {c['text']}"]
            else:
                lines += ["", f"**{label}** ({c['seconds']:.2f} s): _failed: empty answer from the backend_"]
    return "\n".join(lines) + "\n"


def run(db_path: str, n: int, out: str | None, dry_run: bool = False) -> int:
    picked = select_frames(db_path, n)
    if dry_run:
        return _dry_run(picked, n)
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("compare_video_vision: ANTHROPIC_API_KEY is not set. Nothing was run and no report was written.",
              file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="vvcmp-") as tmp:
        frames = _describe_all(db_path, picked["chosen"], tmp)
    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(_report(picked, n, frames, db_path), encoding="utf-8")
    print(f"report written: {out_path}")
    return 0


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compare Haiku 4.5 and Haiku 5.5 on screen keyframes.")
    ap.add_argument("--frames", type=int, default=20, help="how many keyframes to pick (default 20)")
    ap.add_argument("--db", required=True, help="path to the SQLite DB (opened read-only)")
    ap.add_argument("--out", help="markdown report path (required unless --dry-run)")
    ap.add_argument("--dry-run", action="store_true", help="list the frames and the estimate, call nothing")
    args = ap.parse_args(argv)
    if not args.dry_run and not args.out:
        ap.error("--out is required unless --dry-run is given")
    return run(args.db, args.frames, args.out, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
