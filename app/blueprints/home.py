"""Home «Сьогодні» card: ``GET /api/home/day`` (spec home-today-dark, C1).

Maps HTTP onto ``day_digest.build_day``; no digest logic lives here. A privacy failure withholds
the whole card (503 ``PRIVACY_CHECK_FAILED``), as the Mini App deck does.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

from flask import Blueprint, current_app, jsonify, request

from app.core.i18n import tr
from app.services import day_digest
from app.services.privacy import PrivacyError

logger = logging.getLogger(__name__)

home_bp = Blueprint('home', __name__)


def _err(code: str, key: str, status: int):
    return jsonify({'success': False, 'error': tr(key), 'error_code': code}), status


@home_bp.route('/api/home/day', methods=['GET'])
def day():
    raw = (request.args.get('date') or '').strip()
    today = date.today()
    if raw:
        try:
            day_ = datetime.strptime(raw, '%Y-%m-%d').date()
        except ValueError:
            return _err('INVALID_ARGUMENT', 'core.home.bad_date', 400)
    else:
        day_ = today
    now = datetime.now().astimezone() if day_ == today else None
    try:
        data = day_digest.build_day(current_app.config['DATABASE'], day_, now=now)
    except PrivacyError as e:
        logger.warning("home day: privacy check failed, digest withheld (%s)", type(e).__name__)
        return _err('PRIVACY_CHECK_FAILED', 'core.home.privacy_failed', 503)
    return jsonify({'success': True, **data})
