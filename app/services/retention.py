"""Purge of expired soft-deleted records (T4.6, REMEDIATION_PLAN Wave 2).

A single DELETE (transcriptions/audio_downloads) sets `deleted_at`
(epoch seconds) instead of physical removal — an undo window for the frontend
(restore endpoints). merge_speakers (Phase 12.8) keeps a before-snapshot in
``speaker_merges`` for un-merge. Both mechanisms have a grace period —
nobody asked for soft-deleted records to hang around indefinitely; ``purge_soft_deleted``
physically removes the expired ones (file from disk + DB row / snapshot).

Called at app.py startup (the same pattern as
``recording_service.recover_orphaned()`` and ``job_queue.recover_crashed()``)
— NOT a periodic background task: a single pass on server restart is enough.
"""
from __future__ import annotations

import logging
import os
import time
from typing import Optional

from app.db.connection import get_db_connection
from app.repositories import transcriptions as tx_repo
from app.services import enrichment


logger = logging.getLogger(__name__)

_DEFAULT_GRACE_DAYS = 7
_GRACE_ENV = "RECALL_SOFTDELETE_GRACE_DAYS"


def _grace_seconds() -> float:
    try:
        days = float(os.environ.get(_GRACE_ENV, str(_DEFAULT_GRACE_DAYS)))
    except (TypeError, ValueError):
        days = _DEFAULT_GRACE_DAYS
    return max(0.0, days) * 86400.0


def _safe_remove(path: Optional[str]) -> bool:
    if not path:
        return False
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError as e:
        logger.warning("[retention] failed to delete file %s: %s", path, e)
    return False


def purge_soft_deleted(db_path: str, grace_days: Optional[float] = None) -> dict:
    """Physically remove soft-deleted records/snapshots older than the grace period.

    Returns {"grace_days", "transcriptions_purged", "audio_purged",
    "merges_purged"}.
    """
    grace_sec = (max(0.0, grace_days) * 86400.0) if grace_days is not None else _grace_seconds()
    cutoff = time.time() - grace_sec
    stats = {
        "grace_days": round(grace_sec / 86400.0, 3),
        "transcriptions_purged": 0,
        "audio_purged": 0,
        "merges_purged": 0,
    }

    try:
        with get_db_connection(db_path) as conn:
            # --- transcriptions ---
            rows = conn.execute(
                "SELECT id, file_path, source_type FROM transcriptions "
                "WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                (cutoff,),
            ).fetchall()
            # Read before the delete: the FK cascade removes the link rows (N24).
            entity_ids = enrichment.entity_ids_for_transcriptions(conn, [r["id"] for r in rows])
            for row in rows:
                # The same contract as the previous physical DELETE
                # (transcription.py): the file of youtube/file sources is deleted
                # from disk; 'recording' — the file belongs to the Audio Library (it has
                # its own soft-delete/purge track), do not touch.
                if row["source_type"] in ("youtube", "file") and row["file_path"]:
                    _safe_remove(row["file_path"])
                conn.execute(
                    "DELETE FROM transcription_speaker_map WHERE transcription_id = ?",
                    (row["id"],),
                )
                conn.execute(
                    "DELETE FROM transcript_versions WHERE transcription_id = ?",
                    (row["id"],),
                )
                tx_repo.delete_by_id(conn, row["id"])
                stats["transcriptions_purged"] += 1
            enrichment._recompute_entity_aggregates(conn, set(entity_ids))

            # --- audio_downloads ---
            arows = conn.execute(
                "SELECT id, file_path FROM audio_downloads "
                "WHERE deleted_at IS NOT NULL AND deleted_at < ?",
                (cutoff,),
            ).fetchall()
            for row in arows:
                _safe_remove(row["file_path"])
                conn.execute("DELETE FROM audio_downloads WHERE id = ?", (row["id"],))
                stats["audio_purged"] += 1

            # --- speaker_merges snapshots (undo window has expired) ---
            cur = conn.execute(
                "DELETE FROM speaker_merges WHERE merged_at < ?", (cutoff,),
            )
            stats["merges_purged"] = cur.rowcount or 0

            conn.commit()
    except Exception as e:
        logger.error("[retention] purge_soft_deleted error: %s", e, exc_info=True)
        return stats

    if stats["transcriptions_purged"] or stats["audio_purged"] or stats["merges_purged"]:
        logger.info(
            "[retention] purge (grace=%.1fd): transcriptions=%d audio=%d merges=%d",
            stats["grace_days"], stats["transcriptions_purged"],
            stats["audio_purged"], stats["merges_purged"],
        )
    return stats


def purge_finished_jobs(db_path: str, days: float = 30) -> int:
    """Delete finished ``jobs`` rows older than ``days``; returns the count."""
    import sqlite3
    import time

    from app.services.job_queue import FINISHED_STATES  # queued/running rows are never pruned

    cutoff = time.time() - days * 86400
    marks = ",".join("?" * len(FINISHED_STATES))
    try:
        with sqlite3.connect(db_path) as conn:
            cur = conn.execute(
                f"DELETE FROM jobs WHERE state IN ({marks}) "
                "AND COALESCE(finished_at, updated_at) < ?",
                (*FINISHED_STATES, cutoff),
            )
            removed = cur.rowcount
    except Exception as e:
        logger.warning("[retention] purge_finished_jobs error: %s", e)
        return 0
    if removed:
        logger.info("[retention] purged %d finished jobs older than %s days", removed, days)
    return removed


def purge_mcp_actions(db_path: str, days: float = 90) -> int:
    """Delete audit rows (``mcp_actions``) older than ``days``; returns the count."""
    from app.repositories import mcp_actions

    try:
        removed = mcp_actions.purge_older_than(db_path, days)
    except Exception as e:
        logger.warning("[retention] purge_mcp_actions error: %s", e)
        return 0
    if removed:
        logger.info("[retention] purged %d mcp_actions rows older than %s days", removed, days)
    return removed
