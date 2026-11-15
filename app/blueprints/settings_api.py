"""Settings-backed config write endpoints (REMEDIATION_PLAN Wave 3, T5.1 + T5.2).

Two things a non-technical user must be able to do from Settings without
editing ``.env`` by hand:

  1. **T5.1** — paste an Anthropic API key. Unblocks polish/enrich/
     summarize/RAG chat (everything that goes through ``app.services.text_polishing`` /
     ``app.services.rag``, both read ``os.environ["ANTHROPIC_API_KEY"]``).
  2. **T5.2** — turn the Co-pilot on/off. Replaces the old
     developer instruction "add COPILOT_ENABLED=1 to .env and restart"
     (``settings.js`` before this task).

Both are written to ``.env`` via ``python-dotenv``'s ``set_key`` — it
touches ONLY the named key (the rest of the file stays as is). This is NOT "write
an arbitrary env variable": the endpoints are hard-pinned to TWO specific names
(``ANTHROPIC_API_KEY``, ``COPILOT_ENABLED``) — there is no generic
``{key, value}`` body endpoint with which a client could overwrite anything
(``PYTHONPATH``, ``RECALL_API_KEY``, the DB path, etc.). See the risk note in
REMEDIATION_PLAN T5.1.

**ANTHROPIC_API_KEY is applied immediately, without a restart.** The Claude client in
``text_polishing._get_client()`` is built lazily from ``os.environ`` on the
first call and memoized ONLY on success (no key → RuntimeError,
``_client`` stays ``None`` → the next call tries again). So
by writing the fresh key to ``os.environ`` right after saving, the next
polish/enrich call picks it up without restarting the process.

**COPILOT_ENABLED cannot be softly applied.** ``copilot_service`` is created
ONCE at application startup from ``cfg.COPILOT_ENABLED`` (``app.py`` ~808) —
there is no runtime path to retroactively create/destroy it. So the toggle here
honestly returns ``restart_required: true`` and NEVER lies that it took effect
without a restart (REMEDIATION_PLAN T5.2 risk note).

The key is never logged and never returned back to the client (only
``configured: bool``) — see ``get_anthropic_key_status``.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from flask import Blueprint, current_app, jsonify, request

from app.core import auth, env_file
from app.core.i18n import tr, ui_lang_setting
from app.services import calendar_ics, connect_links, miniapp, miniapp_setup, settings_secrets, tg_bot


logger = logging.getLogger(__name__)
settings_bp = Blueprint('settings_api', __name__)

# sk-ant-api03-... — real keys are much longer, but we do not nail down
# the exact subformat (it may change); just "looks like an Anthropic key",
# without spaces/line breaks (so that an injection cannot append
# an extra line to .env through the value).
_KEY_RE = re.compile(r'^sk-ant-[A-Za-z0-9_\-]{8,300}$')


def _env_path() -> Path:
    """Path to .env in the project root (app.root_path — where app.py is)."""
    return Path(current_app.root_path) / '.env'


def _set_env_var(name: str, value: str) -> None:
    """Write ONE specific env variable to .env + os.environ through the locked writer.
    ``name`` always comes from a hard-pinned call below - NEVER from the request
    body, so this helper does not turn into a generic "write any env variable" primitive."""
    env_file.set_env_var(name, value, path=_env_path())


def _unset_env_var(name: str) -> None:
    env_file.unset_env_var(name, path=_env_path())


def _is_mcp() -> bool:
    return request.headers.get('X-Recall-Actor', '').strip().lower() == 'mcp'


@settings_bp.after_request
def _log_mcp_request(response):
    if _is_mcp():
        tool = ''.join(ch for ch in request.headers.get('X-Recall-Tool', '')[:64]
                       if ch.isalnum() or ch in '_-.')
        logger.info("actor=mcp tool=%s route=%s status=%s", tool, request.endpoint, response.status_code)
    return response


# ---------------------------------------------------------------- T5.1: Anthropic API key

@settings_bp.route('/api/settings/anthropic-key/status', methods=['GET'])
def anthropic_key_status():
    """Whether the key is configured. NEVER returns the key itself — only a bool."""
    from app.services import text_polishing
    return jsonify({'configured': text_polishing.is_available()})


@settings_bp.route('/api/settings/anthropic-key', methods=['POST'])
def save_anthropic_key():
    """Save ANTHROPIC_API_KEY to .env + apply immediately (without a restart).

    Body: {"api_key": "sk-ant-..."}. Validation is format only (to weed out
    obvious garbage / a paste mistake), it does not check validity against the Anthropic
    API (there is a separate /test for that).
    """
    data = request.get_json(silent=True) or {}
    raw = data.get('api_key')
    if not isinstance(raw, str):
        return jsonify({'success': False, 'error': tr('core.settings.api_key_not_string')}), 400
    try:
        payload = settings_secrets.save_anthropic_key(raw)
    except ValueError as e:
        key = str(e)
        status = 500 if key == settings_secrets.ERR_ENV_WRITE else 400
        return jsonify({'success': False, 'error': tr(key)}), status
    return jsonify({'success': True, **payload})


@settings_bp.route('/api/settings/anthropic-key/connect-link', methods=['POST'])
def anthropic_key_connect_link():
    """Issue a one-time link to the local page where the key is typed."""
    link = connect_links.issue('anthropic_key', requested_by='mcp' if _is_mcp() else 'unknown')
    return jsonify({
        'success': True,
        'connect_url': connect_links.url_for('anthropic_key', link['token'], connect_links.port_from_host(request.host)),
        'expires_in': connect_links.TTL_SECONDS,
        'already_configured': settings_secrets.anthropic_key_configured(),
    })


@settings_bp.route('/api/settings/anthropic-key', methods=['DELETE'])
def clear_anthropic_key():
    """Remove the key (e.g. the user decided not to use Claude features)."""
    try:
        _unset_env_var('ANTHROPIC_API_KEY')
    except Exception as e:
        logger.error("Failed to remove ANTHROPIC_API_KEY from .env: %s", e)
        return jsonify({'success': False, 'error': tr('core.settings.env_write_failed')}), 500
    from app.services import text_polishing
    text_polishing._client = None
    return jsonify({'success': True, 'configured': False})


@settings_bp.route('/api/settings/anthropic-key/test', methods=['POST'])
def test_anthropic_key():
    """A light test call to Claude (Haiku, a short message) —
    checks the SAVED key (from os.environ), does not accept a key in the body (so as not to
    shuttle a raw secret back and forth needlessly)."""
    api_key = os.environ.get('ANTHROPIC_API_KEY')
    if not api_key:
        return jsonify({'success': False, 'ok': False, 'error': tr('core.settings.key_not_saved')}), 400

    try:
        import anthropic
    except ImportError:
        return jsonify({'success': False, 'ok': False, 'error': tr('core.settings.anthropic_missing')}), 500

    from app.services import models as _models
    from app.services.claude_retry import call_with_retry

    try:
        client = anthropic.Anthropic(api_key=api_key)
        call_with_retry(
            lambda: client.messages.create(
                model=_models.HAIKU_4_5,
                max_tokens=8,
                messages=[{'role': 'user', 'content': 'ping'}],
            ),
            max_retries=1,
            what='settings-test-connection',
        )
        return jsonify({'success': True, 'ok': True})
    except anthropic.AuthenticationError:
        return jsonify({'success': True, 'ok': False, 'error': tr('core.settings.key_invalid')})
    except anthropic.PermissionDeniedError:
        return jsonify({'success': True, 'ok': False, 'error': tr('core.settings.key_forbidden')})
    except Exception as e:
        # Network/timeout/unexpected — we do not pull the SDK error itself out in raw
        # form (it may contain parts of the request), only a short message.
        logger.warning("test_anthropic_key: connection error: %s", e)
        return jsonify({'success': True, 'ok': False, 'error': tr('core.settings.anthropic_unreachable')})


# ---------------------------------------------------------------- T5.2: Co-pilot toggle

@settings_bp.route('/api/settings/copilot/toggle', methods=['POST'])
def toggle_copilot():
    """Write COPILOT_ENABLED to .env. Does NOT change the current runtime —
    ``copilot_service`` has already been created (or not) at process start and cannot
    be retroactively recreated; the response honestly says restart_required.
    """
    data = request.get_json(silent=True) or {}
    enabled = data.get('enabled')
    if not isinstance(enabled, bool):
        return jsonify({'success': False, 'error': tr('core.settings.enabled_not_bool')}), 400

    try:
        _set_env_var('COPILOT_ENABLED', '1' if enabled else '0')
    except Exception as e:
        logger.error("Failed to write COPILOT_ENABLED to .env: %s", e)
        return jsonify({'success': False, 'error': tr('core.settings.env_write_failed')}), 500

    from app import state
    live_now = state.copilot_service is not None
    return jsonify({
        'success': True,
        'requested_enabled': enabled,
        'live_enabled': live_now,
        'restart_required': live_now != enabled,
    })


# ---------------------------------------------------------------- UI language

@settings_bp.route('/api/settings/ui-lang', methods=['GET'])
def get_ui_lang():
    return jsonify({'success': True, 'value': ui_lang_setting()})


@settings_bp.route('/api/settings/ui-lang', methods=['POST'])
def set_ui_lang():
    """Write RECALL_UI_LANG (auto|uk|en) to .env; takes effect immediately (read from environ on every request)."""
    data = request.get_json(silent=True) or {}
    value = data.get('value')
    if value not in ('auto', 'uk', 'en'):
        return jsonify({'success': False, 'error': tr('core.settings.ui_lang_invalid')}), 400
    try:
        _set_env_var('RECALL_UI_LANG', value)
    except Exception as e:
        logger.error("Failed to write RECALL_UI_LANG to .env: %s", e)
        return jsonify({'success': False, 'error': tr('core.settings.env_write_failed')}), 500
    return jsonify({'success': True, 'value': value})


# ------------------------------------------------------------------ calendars (k6-calendar-ics)

def _calendar_err(code: str, key: str, status: int):
    return jsonify({'success': False, 'error': tr(key), 'error_code': code}), status


@settings_bp.route('/api/settings/calendars', methods=['GET'])
def list_calendars():
    """Connected ICS sources: label, host, last sync and counters. Never the address."""
    sources = calendar_ics.list_sources(current_app.config['DATABASE'])
    return jsonify({'success': True, 'sources': sources,
                    'sync_running': 'calendar_poller' in current_app.extensions})


@settings_bp.route('/api/settings/calendars/connect-link', methods=['POST'])
def calendar_connect_link():
    """Issue a one-time link to the local page where the secret ICS address is typed."""
    data = request.get_json(silent=True) or {}
    label = calendar_ics.normalize_label(data.get('label') if isinstance(data.get('label'), str) else '')
    if not label:
        return _calendar_err('BAD_REQUEST', 'settings.calendar.err.label', 400)
    link = connect_links.issue('calendar', subject=label, requested_by='mcp' if _is_mcp() else 'unknown')
    return jsonify({
        'success': True,
        'connect_url': connect_links.url_for('calendar', link['token'], connect_links.port_from_host(request.host)),
        'expires_in': connect_links.TTL_SECONDS,
        'already_configured': calendar_ics.has_source(current_app.config['DATABASE'], label),
    })


@settings_bp.route('/api/settings/calendars/<int:source_id>/sync', methods=['POST'])
def sync_calendar(source_id: int):
    """Queue a sync of one source on the poller."""
    if calendar_ics.get_source(current_app.config['DATABASE'], source_id) is None:
        return _calendar_err('NOT_FOUND', 'settings.calendar.err.notFound', 404)
    poller = current_app.extensions.get('calendar_poller')
    if poller is None:
        return _calendar_err('CALENDAR_POLLER_OFF', 'settings.calendar.err.pollerOff', 503)
    poller.trigger(source_id)
    return jsonify({'success': True, 'queued': True}), 202


@settings_bp.route('/api/settings/calendars/<int:source_id>', methods=['DELETE'])
def disconnect_calendar(source_id: int):
    """Disconnect a source: its keyring entry, its events and recording bindings go (D route)."""
    if not calendar_ics.disconnect_source(current_app.config['DATABASE'], source_id):
        return _calendar_err('NOT_FOUND', 'settings.calendar.err.notFound', 404)
    return jsonify({'success': True, 'disconnected': source_id})


# ------------------------------------------------------------------ Telegram cards onboarding

def _tg_err(code: str, key: str, status: int = 400, **extra):
    return jsonify({'success': False, 'error_code': code, 'error': tr(key), **extra}), status


def _tg_ui_only():
    if auth.classify_request()[0] != 'ui':
        return _tg_err('USE_UI', 'settings.speakers.err.use_ui', 403)
    return None


@settings_bp.route('/api/settings/telegram-cards', methods=['GET'])
def telegram_cards_status():
    return jsonify({'success': True, **miniapp_setup.status(current_app.config.get('DATABASE'))})


@settings_bp.route('/api/settings/telegram-cards/public-url', methods=['POST'])
def telegram_cards_public_url():
    """Save RECALL_PUBLIC_URL only after the address check (including the probe) passed."""
    if (denied := _tg_ui_only()):
        return denied
    url = (request.get_json(silent=True) or {}).get('url')
    if not isinstance(url, str) or not url.strip():
        return _tg_err('INVALID_ARGUMENT', 'settings.tgcards.err.url', reason='no_public_url')
    base = url.strip().rstrip('/')
    check = miniapp.check_address(public_url=base)
    if not check['ok']:
        reason = check['reason']
        return _tg_err('INVALID_ARGUMENT', f'settings.tgcards.reason.{reason}', reason=reason)
    try:
        _set_env_var('RECALL_PUBLIC_URL', base)
    except Exception as e:
        logger.error("Failed to write RECALL_PUBLIC_URL to .env: %s", type(e).__name__)
        return jsonify({'success': False, 'error': tr('core.settings.env_write_failed')}), 500
    return jsonify({'success': True, 'url': check['url']})


@settings_bp.route('/api/settings/telegram-cards/bot-link', methods=['POST'])
def telegram_cards_bot_link():
    if (denied := _tg_ui_only()):
        return denied
    link = connect_links.issue('telegram_bot', requested_by='unknown')
    return jsonify({
        'success': True,
        'connect_url': connect_links.url_for('telegram_bot', link['token'], connect_links.port_from_host(request.host)),
        'expires_in': connect_links.TTL_SECONDS,
        'already_configured': settings_secrets.bot_token_configured(),
    })


@settings_bp.route('/api/settings/telegram-cards/find-chat', methods=['POST'])
def telegram_cards_find_chat():
    """Who sent /start to the bot. Never saves; never runs while a chat id is set."""
    if (denied := _tg_ui_only()):
        return denied
    if miniapp_setup.chat_id_set():
        return jsonify({'success': True, 'already_configured': True})
    if not miniapp_setup.bot_token_set():
        return _tg_err('INVALID_ARGUMENT', 'settings.tgcards.err.noBot')
    try:
        items = miniapp_setup.find_chat()
    except tg_bot.BotError as e:
        logger.warning("find-chat: %s", str(e)[:80])
        return jsonify({'success': False, 'error': tr('settings.tgcards.err.telegram')}), 502
    return jsonify({'success': True, 'candidates': items})


@settings_bp.route('/api/settings/telegram-cards/chat', methods=['POST'])
def telegram_cards_chat():
    if (denied := _tg_ui_only()):
        return denied
    if miniapp_setup.chat_id_set():
        return jsonify({'success': True, 'already_configured': True})
    chat_id = (request.get_json(silent=True) or {}).get('chat_id')
    ok_type = isinstance(chat_id, (str, int)) and not isinstance(chat_id, bool)
    chat_id = str(chat_id).strip() if ok_type else ''
    if not chat_id or not miniapp_setup.is_candidate(chat_id):
        return _tg_err('INVALID_ARGUMENT', 'settings.tgcards.err.chat')
    try:
        _set_env_var('TELEGRAM_BOT_CHAT_ID', chat_id)
    except Exception as e:
        logger.error("Failed to write TELEGRAM_BOT_CHAT_ID to .env: %s", type(e).__name__)
        return jsonify({'success': False, 'error': tr('core.settings.env_write_failed')}), 500
    miniapp_setup.forget_candidates()
    miniapp_setup.mark_restart_needed()
    return jsonify({'success': True, 'chat_id': chat_id})


# ------------------------------------------------------------------ Google accounts (google-workspace-connect-06)

def _google_err(code: str, key: str, status: int):
    return jsonify({'success': False, 'error': tr(key), 'error_code': code}), status


def _google_account(db: str, account_id: int):
    from app.services import mail_accounts as ma
    for acc in ma.list_accounts(db):
        if acc['id'] == account_id and acc['auth_kind'] == 'google':
            return acc
    return None


@settings_bp.route('/api/settings/google/connect-link', methods=['POST'])
def google_connect_link():
    """Issue a one-time link to the local page where the OAuth client is typed (SPA only)."""
    from app.services import google_auth
    link = connect_links.issue('google', requested_by='mcp' if _is_mcp() else 'unknown')
    return jsonify({
        'success': True,
        'connect_url': connect_links.url_for('google', link['token'], connect_links.port_from_host(request.host)),
        'expires_in': connect_links.TTL_SECONDS,
        'client_configured': google_auth.has_client(),
    })


@settings_bp.route('/api/settings/google', methods=['GET'])
def list_google():
    """Google accounts with their mail, calendar and Drive state. Never a token."""
    from app.db.connection import get_db_connection
    from app.services import google_auth
    from app.services import mail_accounts as ma
    db = current_app.config['DATABASE']
    accounts = [a for a in ma.list_accounts(db) if a['auth_kind'] == 'google']
    calendars = {s['account_id']: s for s in calendar_ics.list_sources(db, check_keyring=False)
                 if s.get('kind') == calendar_ics.GOOGLE and s.get('account_id') is not None}
    with get_db_connection(db) as conn:
        labels_on = dict(conn.execute(
            "SELECT account_id, COUNT(*) FROM mail_labels WHERE enabled = 1 GROUP BY account_id").fetchall())
        files = dict(conn.execute(
            "SELECT account_id, COUNT(*) FROM drive_files GROUP BY account_id").fetchall())
    out = []
    for a in accounts:
        cal = calendars.get(a['id'])
        out.append({
            'id': a['id'], 'address': a['address'], 'configured': bool(a['configured']),
            'last_error_code': a['last_error_code'], 'labels_enabled': labels_on.get(a['id'], 0),
            'calendar': ({'source_id': cal['id'], 'enabled': bool(cal['enabled']), 'events': cal['events']}
                         if cal else None),
            'drive_enabled': bool(a['drive_enabled']), 'drive_synced_at': a['drive_synced_at'],
            'drive_files': files.get(a['id'], 0),
        })
    return jsonify({'success': True, 'client_configured': google_auth.has_client(), 'accounts': out})


@settings_bp.route('/api/settings/google/<int:account_id>', methods=['PATCH'])
def update_google(account_id: int):
    """Turn Drive on or off for one account; turning it on queues a Drive pass when the poller runs."""
    from app.services import mail_accounts as ma
    db = current_app.config['DATABASE']
    enabled = (request.get_json(silent=True) or {}).get('drive_enabled')
    if not isinstance(enabled, bool):
        return _google_err('INVALID_ARGUMENT', 'settings.google.err.driveFlag', 400)
    if _google_account(db, account_id) is None:
        return _google_err('NOT_FOUND', 'settings.google.err.notFound', 404)
    account = ma.set_drive_enabled(db, account_id, enabled)
    poller = current_app.extensions.get('drive_poller')
    queued = bool(enabled and poller is not None)
    if queued:
        poller.trigger(account_id)
    return jsonify({'success': True, 'account': account, 'queued': queued})


@settings_bp.route('/api/settings/google/<int:account_id>', methods=['DELETE'])
def disconnect_google(account_id: int):
    """Soft disconnect (D route ``google_disconnect``): token dropped and revoked, labels off,
    calendar source off, Drive off. Records, events and cursors stay."""
    from app.services import mail_accounts as ma
    db = current_app.config['DATABASE']
    if _google_account(db, account_id) is None:
        return _google_err('NOT_FOUND', 'settings.google.err.notFound', 404)
    disabled = ma.disconnect_account(db, account_id) or []
    calendar_disabled = calendar_ics.disable_google_source(db, account_id)
    return jsonify({'success': True, 'labels_disabled': len(disabled),
                    'calendar_disabled': calendar_disabled, 'records_kept': True})


# ------------------------------------------------------------------ watched folders (watched-folders-04)

# Each text is a literal key so the catalog check sees it.
_WATCH_REASON_KEYS = {
    'body': 'settings.watch.err.body',
    'path': 'settings.watch.err.path',
    'not_a_folder': 'settings.watch.err.notAFolder',
    'category': 'settings.watch.err.category',
    'enrich': 'settings.watch.err.enrich',
    'enabled': 'settings.watch.err.enabled',
    'status': 'settings.watch.err.status',
}


def _watch_err(code: str, key: str, status: int, **extra):
    return jsonify({'success': False, 'error': tr(key), 'error_code': code, **extra}), status


def watch_refusal(exc) -> tuple[int, dict]:
    """The status and body of a refused ``WatchError``; the approval gate answers with the same."""
    if exc.code == 'PATH_NOT_ALLOWED':
        return 403, {'success': False, 'error': tr('settings.watch.err.pathNotAllowed'),
                     'error_code': 'PATH_NOT_ALLOWED'}
    if exc.code == 'WATCH_FOLDER_OVERLAP':
        return 409, {'success': False, 'error': tr('settings.watch.err.overlap'),
                     'error_code': 'WATCH_FOLDER_OVERLAP', 'conflict': exc.extra.get('conflict')}
    reason = exc.extra.get('reason') or 'body'
    return 400, {'success': False, 'error': tr(_WATCH_REASON_KEYS.get(reason, 'settings.watch.err.body')),
                 'error_code': 'INVALID_ARGUMENT', 'reason': reason}


def _watch_refused(exc):
    status, body = watch_refusal(exc)
    return jsonify(body), status


def _watch_not_found():
    return _watch_err('NOT_FOUND', 'settings.watch.err.notFound', 404)


def _watch_poller():
    return current_app.extensions.get('watch_poller')


@settings_bp.route('/api/settings/watch-folders', methods=['GET'])
def list_watch_folders():
    """Watched folders with their counters, the allowed roots, the poller state and the settings."""
    from app.core import settings as app_settings
    from app.services import import_roots, watched_folders
    poller = _watch_poller()
    return jsonify({
        'success': True,
        'folders': watched_folders.list_folders(current_app.config['DATABASE']),
        'roots': import_roots.roots(),
        'poller_running': bool(poller is not None and poller.is_alive()),
        'settings': {
            'enabled': app_settings.env_bool('WATCH_ENABLED'),
            'poll_minutes': app_settings.env_int('WATCH_POLL_MINUTES'),
            'max_mb': app_settings.env_int('WATCH_MAX_MB'),
            'max_files_per_pass': app_settings.env_int('WATCH_MAX_FILES_PER_PASS'),
            'settle_seconds': app_settings.env_int('WATCH_SETTLE_SECONDS'),
        },
    })


@settings_bp.route('/api/settings/watch-folders', methods=['POST'])
def add_watch_folder():
    """Watch a folder inside ``RECALL_IMPORT_ROOTS`` (D route ``watched_folder_add``, every caller)."""
    from app.services import watched_folders
    created_by = 'ui' if auth.classify_request()[0] == 'ui' else 'mcp'
    try:
        folder = watched_folders.add_folder(current_app.config['DATABASE'], request.get_json(silent=True),
                                            created_by=created_by)
    except watched_folders.WatchError as exc:
        return _watch_refused(exc)
    poller = _watch_poller()
    if poller is not None:
        poller.trigger(folder['id'])
    return jsonify({'success': True, 'folder': folder, 'queued': poller is not None}), 201


@settings_bp.route('/api/settings/watch-folders/<int:folder_id>', methods=['PATCH'])
def update_watch_folder(folder_id: int):
    """Direction, Claude switch and pause of a folder: the owner's UI only."""
    from app.services import watched_folders
    if auth.classify_request()[0] != 'ui':
        return _watch_err('USE_UI', 'settings.watch.err.useUi', 403)
    db = current_app.config['DATABASE']
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _watch_refused(watched_folders.WatchError('INVALID_ARGUMENT', reason='body'))
    before = watched_folders.get_folder(db, folder_id)
    if before is None:
        return _watch_not_found()
    fields = {k: data[k] for k in ('category_id', 'enrich', 'enabled') if k in data}
    try:
        folder = watched_folders.update_folder(db, folder_id, **fields)
    except watched_folders.WatchError as exc:
        return _watch_refused(exc)
    if folder is None:
        return _watch_not_found()
    poller = _watch_poller()
    if folder['enabled'] and not before['enabled'] and poller is not None:
        poller.trigger(folder_id)
    return jsonify({'success': True, 'folder': folder})


@settings_bp.route('/api/settings/watch-folders/<int:folder_id>', methods=['DELETE'])
def remove_watch_folder(folder_id: int):
    """Stop watching a folder (D route ``watched_folder_remove``); records and files stay."""
    from app.services import watched_folders
    result = watched_folders.remove_folder(current_app.config['DATABASE'], folder_id)
    if result is None:
        return _watch_not_found()
    return jsonify({'success': True, 'records_kept': result['records_kept']})


@settings_bp.route('/api/settings/watch-folders/<int:folder_id>/sync', methods=['POST'])
def sync_watch_folder(folder_id: int):
    """Queue a pass over one folder on the poller, retrying the files that failed."""
    from app.services import watched_folders
    if watched_folders.get_folder(current_app.config['DATABASE'], folder_id) is None:
        return _watch_not_found()
    poller = _watch_poller()
    if poller is None:
        return _watch_err('WATCH_POLLER_OFF', 'settings.watch.err.pollerOff', 503)
    poller.trigger(folder_id, retry_errors=True)
    return jsonify({'success': True, 'queued': True}), 202


@settings_bp.route('/api/settings/watch-folders/<int:folder_id>/files', methods=['GET'])
def list_watch_files(folder_id: int):
    """Tracked files of a folder, optionally by status."""
    from app.services import watched_folders
    db = current_app.config['DATABASE']
    if watched_folders.get_folder(db, folder_id) is None:
        return _watch_not_found()
    try:
        out = watched_folders.list_files(db, folder_id, status=request.args.get('status') or None,
                                         limit=request.args.get('limit', 50),
                                         offset=request.args.get('offset', 0))
    except watched_folders.WatchError as exc:
        return _watch_refused(exc)
    return jsonify({'success': True, **out})


@settings_bp.route('/api/settings/watch-folders/record/<int:transcription_id>', methods=['GET'])
def watch_record_state(transcription_id: int):
    """Whether a record comes from a watched folder, and whether its original is still there."""
    from app.services import watched_folders
    state = watched_folders.record_state(current_app.config['DATABASE'], transcription_id)
    if state is None:
        return jsonify({'success': True, 'watched': False})
    return jsonify({'success': True, 'watched': True, **state})
