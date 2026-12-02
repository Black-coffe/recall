"""Brand research / large export (Phase 18).

- GET  /api/research/preview    - quick mention statistics (0 tokens, no AI)
- POST /api/research/originals   - markdown of all original fragments (no AI)
- POST /api/research/summary     - SSE: structured report (cheap model)

Logic lives in app/services/research.py (testable, without an app context).
"""
from __future__ import annotations

import logging
import re

from flask import Blueprint, Response, current_app, jsonify, request
from app.core.i18n import localize_sse, request_lang, tr

from app.services import research
from app.services.categories import parse_date, parse_filter, parse_tags


logger = logging.getLogger(__name__)
research_bp = Blueprint('research', __name__)


def _db() -> str:
    return current_app.config['DATABASE']


def _parse_axes(source) -> tuple:
    """C4: (category_id, tags, since, until) from query parameters/a JSON body.

    `source` - anything with `.get(key)` (`request.args` or parsed JSON).
    Raises `ValueError` on a bad value - callers wrap it into a 400.
    """
    return (
        parse_filter(source.get('category_id')),
        parse_tags(source.get('tags')),
        parse_date(source.get('since')),
        parse_date(source.get('until')),
    )


def _public(collected: dict) -> "dict | None":
    """privacy-whole-1128: for a non-UI reader (MCP) private records do not exist; None = the
    check failed (the caller refuses). The UI sees everything."""
    from app.core import auth
    from app.services import privacy
    if auth.classify_request()[0] == 'ui':
        return collected
    try:
        return privacy.filter_collected(_db(), collected)
    except privacy.PrivacyError:
        logger.warning("[research] privacy not verified - nothing for a non-UI caller")
        return None


def _privacy_failed():
    return jsonify({"success": False, "error": tr('knowledge.memory.err.privacy_unverified'),
                    "error_code": "PRIVACY_CHECK_FAILED"}), 503


def _filename(terms: list[str], suffix: str, display=None) -> str:
    base = display or "-".join(terms[:3]) or "research"
    base = re.sub(r"[^\w\-]+", "-", base, flags=re.UNICODE).strip("-").lower() or "research"
    return f"recall-{base}-{suffix}.md"


def _resolve_query(data) -> "tuple[str, str | None] | tuple[None, None]":
    """Extract (q, display) from the body/parameters. If there is an entity_id, resolve
    the entity into q=name+aliases and display=canonical name. Otherwise a free q.
    Returns (None, None) if nothing valid is there."""
    eid = data.get('entity_id')
    if eid is not None and str(eid).strip().isdigit():
        res = research.entity_terms(_db(), int(eid))
        if not res:
            return None, None
        name, terms = res
        return ",".join(terms), name
    q = (data.get('q') or '').strip()
    return (q or None), None


@research_bp.route('/api/research/preview', methods=['GET'])
def preview():
    """How many mentions and where (without extracting the full markdown, no AI).
    Accepts q OR entity_id (then searches by the entity's name+aliases)."""
    q, display = _resolve_query(request.args)
    if not q:
        return jsonify({"success": False, "error": tr('knowledge.research.err.query_empty')}), 400
    try:
        category_id, tags, since, until = _parse_axes(request.args)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    collected = _public(research.collect(_db(), q, category_id, display=display,
                                         tags=tags, since=since, until=until))
    if collected is None:
        return _privacy_failed()
    # Light preview list (without heavy fragments) - for the UI.
    sample = [{
        "id": r["id"], "source_type": r["source_type"], "title": r["title"],
        "date": research._fmt_date_human(r["date_display"] or r["date_sort"]),
        "who": r["who"], "mentions": r["mentions"], "title_only": r["title_only"],
    } for r in collected["records"][:50]]
    return jsonify({"success": True, "terms": collected["terms"], "display": display,
                    "stats": collected["stats"], "sample": sample,
                    "truncated": len(collected["records"]) > 50})


@research_bp.route('/api/research/originals', methods=['POST'])
def originals():
    """Full markdown of the original fragments. 0 tokens, no AI."""
    data = request.get_json(silent=True) or {}
    q, display = _resolve_query(data)
    if not q:
        return jsonify({"success": False, "error": tr('knowledge.research.err.query_empty')}), 400
    try:
        category_id, tags, since, until = _parse_axes(data)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    base_url = request.host_url  # e.g. http://localhost:5050/
    collected = _public(research.collect(_db(), q, category_id, display=display,
                                         tags=tags, since=since, until=until))
    if collected is None:
        return _privacy_failed()
    markdown = research.render_originals_md(collected, base_url)
    return jsonify({
        "success": True,
        "markdown": markdown,
        "filename": _filename(collected["terms"], "originals", display),
        "stats": collected["stats"],
    })


# Status/error texts that `summarize_stream` streams in Ukrainian.
_SUMMARY_SSE_KEYS = (
    'knowledge.research.err.query_empty',
    'knowledge.research.err.no_api_key',
    'knowledge.research.err.no_fragments',
    'knowledge.research.err.generate_failed',
    'knowledge.research.progress.analyzing',
    'knowledge.research.progress.analyzing_part',
    'knowledge.research.progress.reducing',
)


@research_bp.route('/api/research/summary', methods=['POST'])
def summary():
    """SSE: structured report on a brand (map-reduce, cheap model)."""
    data = request.get_json(silent=True) or {}
    q, display = _resolve_query(data)
    if not q:
        return jsonify({"success": False, "error": tr('knowledge.research.err.query_empty')}), 400
    try:
        category_id, tags, since, until = _parse_axes(data)
    except ValueError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    model = data.get('model')
    db_path = _db()

    lang = request_lang()

    def generate():
        try:
            yield from localize_sse(research.summarize_stream(
                db_path, q, category_id, model, display=display,
                tags=tags, since=since, until=until), lang, _SUMMARY_SSE_KEYS)
        except Exception as e:
            logger.error("[research] summary generator failed: %s", e, exc_info=True)
            yield research._sse("error", {"error": tr('knowledge.research.err.summary_failed', lang=lang)})

    return Response(generate(), mimetype='text/event-stream',
                    headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})
