"""Shared SQL filters over the `comments` table.

Stdlib-only on purpose: the stdio MCP process imports this lazily and must not
pull the heavy chain behind `app.services.comments` (embeddings, enrichment).
"""
from __future__ import annotations


def live_target_clause(alias: str = "c") -> str:
    """SQL boolean, false for a comment whose target transcription is soft-deleted or gone.

    The transcription is resolved the way the feed joins it
    (`target_type = 'transcription' AND t.id = target_id`). A comment on another
    target type stays visible; one whose transcription row no longer exists (the
    grace purge removed it) stays hidden. Nothing is written: clearing `deleted_at`
    brings the comment back by itself. `alias` is the name the query gives the
    `comments` table.
    """
    return (f"NOT ({alias}.target_type = 'transcription' AND NOT EXISTS ("
            f"SELECT 1 FROM transcriptions _lt WHERE _lt.id = {alias}.target_id "
            f"AND _lt.deleted_at IS NULL))")
