"""Telegram Mini App: the deck page ``/tg/app``, its address ping and the ``/api/tg/deck`` API.

The page carries no data; the API is reached from Telegram with a signed ``initData``
header (checked by the auth gate, ``app/core/auth.py``) and maps HTTP onto
``task_deck.build_deck / extend / act / undo / mark_seen``. No decision logic lives here.
Only the page and the ping drop ``X-Frame-Options`` (Telegram Web shows the page in an
iframe); ``app.py`` skips its global header for ``PAGE_PATHS``.
"""
from __future__ import annotations

import json
import logging

from flask import Blueprint, current_app, jsonify, make_response, render_template, request

from app.core import auth
from app.core.i18n import server_lang, tr
from app.core.i18n_catalog.miniapp import MESSAGES
from app.services import miniapp, task_deck
from app.services.pipes_privacy import PrivacyError

logger = logging.getLogger(__name__)

miniapp_bp = Blueprint('miniapp', __name__)

PAGE_PATHS = ('/tg/app', '/tg/app/ping')
PAGE_CSP = ("default-src 'self'; script-src 'self' https://telegram.org; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors https://web.telegram.org")
_ALL_ACTIONS = frozenset(a for acts in task_deck.ACTIONS.values() for a in acts)


def _page_headers(resp):
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'same-origin'
    resp.headers['Content-Security-Policy'] = PAGE_CSP
    return resp


@miniapp_bp.route('/tg/app', methods=['GET'])
def page():
    lang = server_lang()
    strings = {k[len('miniapp.'):]: tr(k, lang=lang) for k in MESSAGES}
    # The JSON sits inside <script type="application/json">: escape "</" so it cannot close it.
    payload = json.dumps(strings, ensure_ascii=False).replace('</', '<\\/')
    html = render_template('miniapp.html', lang=lang, title=tr('miniapp.title', lang=lang),
                           strings_json=payload)
    return _page_headers(make_response(html, 200))


@miniapp_bp.route('/tg/app/ping', methods=['GET'])
def ping():
    return _page_headers(make_response(jsonify(recall='miniapp'), 200))


def _db() -> str:
    return current_app.config['DATABASE']


def _caller() -> tuple[str, str]:
    """(source, actor): the Telegram owner for a verified initData, else the local UI."""
    if auth.classify_request()[0] == 'telegram':
        user = miniapp.verify_from_env(request.headers.get(auth.INIT_DATA_HEADER, ''))
        return 'telegram', f"tg:{user['id']}"
    return 'web', 'ui'


def _err(code: str, key: str, status: int):
    return jsonify({'success': False, 'error': tr(key), 'error_code': code}), status


def _privacy_failed(e: Exception):
    logger.warning("miniapp: privacy check failed, deck withheld (%s)", type(e).__name__)
    return _err('PRIVACY_CHECK_FAILED', 'miniapp.err.privacy', 503)


@miniapp_bp.route('/api/tg/deck', methods=['GET'])
def deck():
    try:
        data = task_deck.build_deck(_db())
    except PrivacyError as e:
        return _privacy_failed(e)
    return jsonify({'success': True, 'deck': data})


@miniapp_bp.route('/api/tg/deck/more', methods=['POST'])
def more():
    try:
        data = task_deck.extend(_db())
    except PrivacyError as e:
        return _privacy_failed(e)
    return jsonify({'success': True, 'deck': data})


@miniapp_bp.route('/api/tg/deck/<int:item_id>/seen', methods=['POST'])
def seen(item_id: int):
    source, _actor = _caller()
    try:
        marked = task_deck.mark_seen(_db(), item_id, source=source)
    except LookupError:
        return _err('NOT_FOUND', 'miniapp.err.notFound', 404)
    return jsonify({'success': True, 'marked': marked})


@miniapp_bp.route('/api/tg/deck/<int:item_id>/act', methods=['POST'])
def act(item_id: int):
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if not isinstance(action, str) or action not in _ALL_ACTIONS:
        return _err('INVALID_ARGUMENT', 'miniapp.err.badAction', 400)
    source, actor = _caller()
    try:
        res = task_deck.act(_db(), item_id, action, source=source, actor=actor)
    except LookupError:
        return _err('NOT_FOUND', 'miniapp.err.notFound', 404)
    except ValueError:
        return _err('INVALID_TRANSITION', 'miniapp.err.transition', 409)
    except PrivacyError as e:
        return _privacy_failed(e)
    return jsonify({'success': True, **res})


@miniapp_bp.route('/api/tg/deck/<int:item_id>/undo', methods=['POST'])
def undo(item_id: int):
    source, actor = _caller()
    try:
        res = task_deck.undo(_db(), item_id, source=source, actor=actor)
    except LookupError:
        return _err('NOT_FOUND', 'miniapp.err.notFound', 404)
    except ValueError:
        return _err('UNDO_NOT_LAST', 'miniapp.err.undoNotLast', 409)
    except PrivacyError as e:
        return _privacy_failed(e)
    return jsonify({'success': True, **res})
