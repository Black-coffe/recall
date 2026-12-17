/* Recall — shell behavior: active nav, sidebar counts, burger, ⌘K trigger.
   The chrome markup lives statically in shell.html (resilient); this only
   adds behavior and live data. */
(function () {
    'use strict';
    const R = window.Recall;
    const shell = {};
    let _inited = false;

    shell.setActive = function (routeId) {
        document.querySelectorAll('.rc-nav__item[data-route]').forEach(a => {
            a.classList.toggle('is-active', a.getAttribute('data-route') === routeId);
        });
    };

    shell.init = function () {
        if (_inited) return; _inited = true;
        R.i18n.apply(document);

        // Burger (mobile)
        const burger = document.getElementById('rcBurger');
        const app = document.getElementById('rcApp');
        if (burger && app) {
            burger.addEventListener('click', () => app.classList.toggle('rc-sidebar-open'));
            // close sidebar after navigating on mobile
            document.getElementById('rcSidebar')?.addEventListener('click', (e) => {
                if (e.target.closest('a[data-route]')) app.classList.remove('rc-sidebar-open');
            });
        }

        // ⌘K trigger + shortcut
        const trigger = document.getElementById('rcCmdkTrigger');
        if (trigger) trigger.addEventListener('click', () => R.cmdk.open());
        document.addEventListener('keydown', (e) => {
            if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
                e.preventDefault(); R.cmdk.open();
            }
        });

        // Theme toggle: system -> light -> dark -> system (theme.js owns the state).
        const themeBtn = document.getElementById('rcThemeToggle');
        if (themeBtn && window.RecallTheme) {
            window.RecallTheme.updateButton();
            themeBtn.addEventListener('click', () => window.RecallTheme.toggle());
        }

        // First-run onboarding (T5.3) + its permanent re-open entry point.
        const onbTrigger = document.getElementById('rcOnbTrigger');
        if (onbTrigger && R.onboarding) onbTrigger.addEventListener('click', () => R.onboarding.open());
        if (R.onboarding) R.onboarding.maybeShowFirstRun();

        shell.loadCounts();
        shell.checkModelUpdates();
        startConnWatch();
        startCallPrompts();
        startRecBadge();
        startDataWatch();
        checkRecovered();
        initServiceWorker();
    };

    // Header notice when a newer faster-whisper is published (= maybe new models).
    // Status is filled by the app's staleness-gated startup check; we only read it.
    shell.checkModelUpdates = async function () {
        try {
            const s = await R.api.get('/api/models/update-status');
            shell.reportRequestOk();
            if (!s || !s.update_available) return;
            if (sessionStorage.getItem('rcDismissModelUpd') === String(s.latest_version)) return;
            renderUpdateBanner(s);
        } catch (err) {
            // Not shown to the user (this banner is a nice-to-have, not
            // critical) — but no longer swallowed: feed the shared
            // connection-health signal and leave a trace for debugging.
            shell.reportRequestError(err);
            console.warn('[shell] checkModelUpdates failed:', err && err.message);
        }
    };

    function safeVer(v) { return String(v == null ? '' : v).replace(/[^0-9A-Za-z.\- ]/g, ''); }
    function renderUpdateBanner(s) {
        const main = document.querySelector('.rc-main');
        const content = document.getElementById('rcContent');
        if (!main || !content || document.getElementById('rcUpdBanner')) return;
        const bar = document.createElement('div');
        bar.id = 'rcUpdBanner';
        bar.className = 'rc-updbar';
        bar.innerHTML = `<i class="fa-solid fa-circle-arrow-up"></i>
            <span>${R.t('core.shell.upd.text', { latest: safeVer(s.latest_version), installed: safeVer(s.installed_version) })}</span>
            <code class="rc-mono">${safeVer(s.upgrade_command || 'pip install -U faster-whisper')}</code>
            <a href="/settings" data-route="settings" class="rc-updbar__link">${R.t('core.shell.upd.models')}</a>
            <button class="rc-updbar__x" aria-label="${R.t('core.shell.hide')}">&times;</button>`;
        main.insertBefore(bar, content);
        bar.querySelector('.rc-updbar__x').addEventListener('click', () => {
            try { sessionStorage.setItem('rcDismissModelUpd', String(s.latest_version || '1')); } catch (_) {}
            bar.remove();
        });
    }

    shell.loadCounts = async function () {
        try {
            const s = await R.api.stats();
            R.state.stats = s;
            shell.reportRequestOk();
            const sumVals = (o) => o ? Object.values(o).reduce((a, b) => a + (b || 0), 0) : 0;
            setCount('library', s.transcriptions ? s.transcriptions.total : 0);
            setCount('entities', sumVals(s.entities_significant));
            setCount('tasks', s.action_items ? s.action_items.open : 0);
        } catch (err) {
            // Was a bare silent catch — counts stayed blank forever with no
            // way to tell "0 items" apart from "couldn't load". Now: feed
            // the connection-health signal and mark the badges as errored
            // (dash + tooltip) instead of leaving them empty.
            shell.reportRequestError(err);
            console.warn('[shell] loadCounts failed:', err && err.message);
            setCountError('library'); setCountError('entities'); setCountError('tasks');
        }
    };

    function setCount(key, n) {
        document.querySelectorAll(`[data-count="${key}"]`).forEach(el => {
            el.classList.remove('rc-nav__count--err');
            el.title = '';
            el.textContent = typeof n === 'number' ? R.i18n.num(n) : (n || '');
        });
    }
    function setCountError(key) {
        document.querySelectorAll(`[data-count="${key}"]`).forEach(el => {
            el.classList.add('rc-nav__count--err');
            el.textContent = '–'; // en dash — visually distinct from "0"
            el.title = R.t('core.shell.countFail');
        });
    }

    // ============================================================
    // Connection-health indicator (topbar #rcConn): online / degraded /
    // offline. Signal sources:
    //   - typed errors from api.js getJSON (err.isTimeout / err.isNetworkError
    //     vs a plain HTTP error with err.status) — see api.js ~50.
    //   - a lightweight periodic /api/health ping (open, no-auth endpoint).
    //   - browser online/offline events for the "offline" case specifically.
    // NOT wired into SSE/long POST flows (transcription, ask/stream, polish,
    // research) — those are not getJSON-timeout calls, so a normal
    // long-running Claude call never flips this to "degraded".
    // ============================================================
    const CONN_PING_INTERVAL_MS = 25000;
    const CONN_PING_TIMEOUT_MS = 5000;
    let connState = 'online';
    let connDegradedToastShown = false;

    function connLabel(state) {
        return state === 'offline' ? R.t('core.conn.offline') : state === 'degraded' ? R.t('core.conn.degraded') : R.t('core.conn.online');
    }
    function connTitle(state) {
        return state === 'offline' ? R.t('core.conn.offlineTitle')
            : state === 'degraded' ? R.t('core.conn.degradedTitle')
            : R.t('core.conn.onlineTitle');
    }
    function setConnState(state) {
        const el = document.getElementById('rcConn');
        const changed = state !== connState;
        const prev = connState;
        connState = state;
        if (el) {
            el.setAttribute('data-state', state);
            el.title = connTitle(state);
            const label = el.querySelector('.rc-conn__label');
            if (label) label.textContent = connLabel(state);
        }
        if (!changed) return;
        // Toast only on meaningful transitions — never spam on every ping.
        if (state !== 'online' && prev === 'online') {
            R.ui.toast(state === 'offline' ? R.t('core.conn.offlineTitle') : R.t('core.conn.degraded'), 'error');
            connDegradedToastShown = true;
        } else if (state === 'online' && connDegradedToastShown) {
            R.ui.toast(R.t('core.conn.restored'), 'success');
            connDegradedToastShown = false;
        }
    }

    // Any shell-level request using the api.js typed-error contract calls
    // this on failure instead of swallowing it — see checkModelUpdates /
    // loadCounts above and pingHealth below.
    shell.reportRequestError = function (err) {
        if (!err) return;
        if (typeof err.status === 'number') return; // real HTTP error from a reachable server — not a connectivity problem
        if (err.isTimeout || err.isNetworkError) {
            setConnState(navigator.onLine === false ? 'offline' : 'degraded');
        }
    };
    shell.reportRequestOk = function () { setConnState('online'); };

    async function pingHealth() {
        if (document.hidden) return; // don't burn requests on background tabs
        try {
            await R.api.get('/api/health', { timeoutMs: CONN_PING_TIMEOUT_MS, retries: 0 });
            shell.reportRequestOk();
        } catch (err) {
            shell.reportRequestError(err);
        }
    }

    function startConnWatch() {
        window.addEventListener('online', () => pingHealth());
        window.addEventListener('offline', () => setConnState('offline'));
        document.addEventListener('visibilitychange', () => { if (!document.hidden) pingHealth(); });
        pingHealth();
        setInterval(pingHealth, CONN_PING_INTERVAL_MS);
    }

    // ============================================================
    // K2: call prompts ("Record?" / "Stop?") as a banner in the tab.
    // The detector lives on the server (call_watch.py) and sends Windows notifications; here we only
    // show the same thing GET /api/recording/autoprompt returns, with the same
    // buttons. A button = a jump to a one-time action URL: the server performs the action and
    // returns to /record. Polling happens only while the tab is visible.
    const CALL_POLL_MS = 5000;
    const callShown = new Map();   // prompt id → element (null = closed here, do not show again)

    function startCallPrompts() {
        document.addEventListener('visibilitychange', () => { if (!document.hidden) pollCallPrompts(); });
        pollCallPrompts();
        setInterval(pollCallPrompts, CALL_POLL_MS);
    }

    async function pollCallPrompts() {
        if (document.hidden) return;
        let d = null;
        try { d = await R.api.get('/api/recording/autoprompt', { retries: 0 }); } catch (_) { return; }
        const prompts = (d && d.enabled && Array.isArray(d.prompts)) ? d.prompts : [];
        const live = new Set(prompts.map(p => p.id));
        for (const [id, el] of callShown) {
            if (!live.has(id)) { if (el) el.remove(); callShown.delete(id); }
        }
        for (const p of prompts) {
            if (!callShown.has(p.id)) callShown.set(p.id, showCallPrompt(p));
        }
    }

    function goAction(url) {
        const u = new URL(url, window.location.origin);   // same origin, however Recall was opened
        window.location.href = u.pathname + u.search;
    }

    function showCallPrompt(p) {
        const wrap = document.getElementById('rcToasts');
        if (!wrap) return null;
        const isRec = p.kind === 'record';
        const isStarted = p.kind === 'started';   // auto-record already running: Stop or Keep (hide, no request)
        const hide = () => { t.remove(); callShown.set(p.id, null); };
        const t = document.createElement('div');
        t.className = 'rc-toast rc-toast--action rc-toast--call';
        t.innerHTML = '<i class="rc-ico fa-solid ' + (isRec ? 'fa-phone' : isStarted ? 'fa-circle-dot' : 'fa-circle-stop') + '"></i><span></span>' +
            '<div class="rc-toast__actions"></div>' +
            '<button type="button" class="rc-toast__x" aria-label="' + R.t('core.close') + '">&times;</button>';
        t.querySelector('span').textContent = isRec
            ? R.t('core.call.started', { label: p.label })
            : isStarted ? R.t('core.call.recStarted')
            : R.t('core.call.ended', { label: p.label });
        if (isStarted && p.consent_reminder === true) {
            // wave4-client-calls-07: the consent line under "Recording started"; it blocks nothing.
            const c = document.createElement('div');
            c.style.cssText = 'margin-top:4px;font-size:var(--rc-t-xs)';
            c.textContent = R.t('core.call.consent');
            t.querySelector('span').appendChild(c);
        }
        const acts = t.querySelector('.rc-toast__actions');
        const add = (label, fn) => {
            const b = document.createElement('button');
            b.type = 'button'; b.className = 'rc-toast__action'; b.textContent = label;
            b.addEventListener('click', fn);
            acts.appendChild(b);
        };
        const dismiss = async () => {
            t.remove(); callShown.set(p.id, null);
            try { await R.api.post('/api/recording/autoprompt/' + encodeURIComponent(p.id) + '/dismiss', {}); }
            catch (err) { console.warn('[shell] call prompt dismiss failed:', err && err.message); }
        };
        if (isRec) {
            add(R.t('core.call.record'), () => goAction(p.actions.record));
            add(R.t('core.call.sources'), () => goAction(p.actions.sources));
            add(R.t('core.call.dismiss'), dismiss);
        } else if (isStarted) {
            add(R.t('core.call.stop'), () => goAction(p.actions.stop));
            add(R.t('core.call.keep'), hide);
        } else {
            add(R.t('core.call.stop'), () => goAction(p.actions.stop));
            add(R.t('core.call.keep'), () => goAction(p.actions.keep));
        }
        // × on "Record?" = "Not needed"; on "Stop?" it only hides the banner here
        // (auto-stop after silence stays — the server controls it).
        t.querySelector('.rc-toast__x').addEventListener('click', isRec ? dismiss : hide);
        wrap.appendChild(t);
        return t;
    }

    // ============================================================
    // REC badge (topbar #rcRecBadge) + recovered-recordings banner.
    // The badge polls GET /api/recordings/active like the call prompts (visible tab only).
    // The banner reads /api/recordings/recovered with ack=0; the endpoint clears its log
    // on read, so the ack=1 request is sent only after the banner is on screen.
    // ============================================================
    const REC_POLL_MS = 5000;
    let recCount = 0;

    function startRecBadge() {
        document.addEventListener('visibilitychange', () => { if (!document.hidden) pollRecBadge(); });
        // The router swaps the route without a poll: re-check after any click (the router
        // handles it first, the timeout runs after) and after back/forward.
        document.addEventListener('click', () => setTimeout(applyRecBadge, 0));
        window.addEventListener('popstate', applyRecBadge);
        pollRecBadge();
        setInterval(pollRecBadge, REC_POLL_MS);
    }

    async function pollRecBadge() {
        if (document.hidden) return;
        let d = null;
        try { d = await R.api.get('/api/recordings/active', { retries: 0 }); }
        catch (err) { console.debug('[shell] rec badge poll failed:', err && err.message); return; }
        recCount = (d && Array.isArray(d.sessions)) ? d.sessions.length : 0;
        applyRecBadge();
    }

    function applyRecBadge() {
        const el = document.getElementById('rcRecBadge');
        if (!el) return;
        el.hidden = window.location.pathname === '/record' || recCount === 0;
        const n = document.getElementById('rcRecCount');
        if (n) n.textContent = recCount > 1 ? R.i18n.num(recCount) : '';
    }

    async function checkRecovered() {
        let d = null;
        try { d = await R.api.get('/api/recordings/recovered?ack=0', { retries: 0 }); }
        catch (err) { console.debug('[shell] recovered check failed:', err && err.message); return; }
        const n = (d && d.count) ? d.count : 0;
        if (!n) return;
        if (!renderRecoveredBanner(n)) return;
        try { await R.api.get('/api/recordings/recovered?ack=1', { retries: 0 }); }
        catch (err) { console.warn('[shell] recovered ack failed:', err && err.message); }
    }

    function renderRecoveredBanner(n) {
        const main = document.querySelector('.rc-main');
        const content = document.getElementById('rcContent');
        if (!main || !content || document.getElementById('rcRecBanner')) return false;
        const bar = document.createElement('div');
        bar.id = 'rcRecBanner';
        bar.className = 'rc-updbar';
        bar.innerHTML = `<i class="fa-solid fa-circle-dot"></i>
            <span>${R.t('core.rec.recovered', { count: n })}</span>
            <a href="/audio" data-route="audio" class="rc-updbar__link">${R.t('core.rec.openAudio')}</a>
            <button class="rc-updbar__x" aria-label="${R.t('core.shell.hide')}">&times;</button>`;
        main.insertBefore(bar, content);
        bar.querySelector('.rc-updbar__x').addEventListener('click', () => bar.remove());
        return true;
    }

    // ============================================================
    // Archive changes reach an open page (recording-save-cache-1202 S4).
    // GET /api/data-version returns a counter that SQLite triggers bump on every archive write,
    // whatever process made it (app.py, the Telegram listener, the MCP server). On a change the
    // shared caches (categories, tags, sidebar counts) are refetched; a list screen redraws
    // itself through its view's refresh() once the owner is not typing or inside a dialog.
    // A record screen (its view exposes watchRecord()) gets a "data changed - refresh" toast
    // instead of a redraw under the owner's hands, and only when that record itself changed
    // (fingerprint from /api/data-version?record=<id>) by someone other than this tab: the
    // archive counter moves on every Telegram message, which made the toast reappear every few
    // seconds. Other screens just get the refreshed caches. Polling happens only while the tab
    // is visible, and on focus.
    // ============================================================
    const DATA_POLL_MS = 5000;
    const DATA_LIST_ROUTES = new Set(['home', 'library', 'audio', 'tasks', 'telegram']);
    let dataVersion = null;
    let dataPending = false;
    let dataPolling = false;
    let dataToast = null;      // { el, path } of the shown "data changed" toast
    let recordBase = null;     // { id, fp, at } fingerprint of the open record as the page knows it

    function startDataWatch() {
        document.addEventListener('visibilitychange', () => { if (!document.hidden) pollDataVersion(); });
        window.addEventListener('focus', () => pollDataVersion());
        pollDataVersion();
        setInterval(pollDataVersion, DATA_POLL_MS);
    }

    async function pollDataVersion() {
        if (document.hidden || dataPolling) return;
        dataPolling = true;
        try {
            dropStaleDataToast();
            const rid = watchedRecordId();
            const needBase = rid !== null && (!recordBase || recordBase.id !== rid);
            if (rid === null) recordBase = null;
            let d = null;
            try { d = await R.api.get('/api/data-version' + (needBase ? '?record=' + rid : ''), { retries: 0 }); }
            catch (err) { console.debug('[shell] data version poll failed:', err && err.message); return; }
            const v = d && typeof d.version === 'number' ? d.version : null;
            if (v === null) return;
            if (needBase) recordBase = { id: rid, fp: d.record, at: Date.now() };
            if (dataVersion === null) { dataVersion = v; return; }   // first read = the page's baseline
            if (v !== dataVersion) {
                dataVersion = v;
                await refreshSharedCaches();
                dataPending = true;
            }
            if (dataPending) await applyDataChange();
        } finally {
            dataPolling = false;
        }
    }

    async function refreshSharedCaches() {
        R.state.stats = null;
        shell.loadCounts();
        if (R.ui && R.ui.refreshCaches) await R.ui.refreshCaches();
    }

    function currentRoute() {
        const m = R.router && R.router.match(window.location.pathname);
        return m ? m.route : null;
    }

    async function applyDataChange() {
        const route = currentRoute();
        const view = route && R.views[route.view];
        if (route && DATA_LIST_ROUTES.has(route.id) && view && typeof view.refresh === 'function') {
            if (ownerIsBusy()) return;   // stays pending: the next tick tries again
            dataPending = false;
            try { await view.refresh(); }
            catch (err) { console.warn('[shell] view refresh failed:', err && err.message); }
            return;
        }
        dataPending = false;
        await checkWatchedRecord();
    }

    // The record id the open screen shows, if its view watches one (transcript page).
    function watchedRecordId() {
        const route = currentRoute();
        const view = route && R.views[route.view];
        if (!view || typeof view.watchRecord !== 'function') return null;
        const id = view.watchRecord();
        return Number.isInteger(id) ? id : null;
    }

    async function checkWatchedRecord() {
        const rid = watchedRecordId();
        if (rid === null || !recordBase || recordBase.id !== rid) return;
        let d = null;
        try { d = await R.api.get('/api/data-version?record=' + rid, { retries: 0 }); }
        catch (err) { console.debug('[shell] record fingerprint poll failed:', err && err.message); dataPending = true; return; }
        if (!d || d.record === recordBase.fp || watchedRecordId() !== rid) return;
        // A write from this tab since the baseline means the change is most likely the owner's own
        // edit on this page: take it as the new baseline without a toast.
        const ownWrite = (R.api.lastWriteAt || 0) >= recordBase.at;
        recordBase = { id: rid, fp: d.record, at: Date.now() };
        if (!ownWrite) showDataToast();
    }

    // The toast belongs to the screen it was shown on: a route change renders fresh data anyway.
    function dropStaleDataToast() {
        if (!dataToast) return;
        if (dataToast.path === window.location.pathname + window.location.search && dataToast.el.isConnected) return;
        dataToast.el.remove();
        dataToast = null;
    }

    function showDataToast() {
        dropStaleDataToast();
        if (dataToast) return;
        const wrap = document.getElementById('rcToasts');
        if (!wrap) return;
        const t = document.createElement('div');
        t.className = 'rc-toast rc-toast--action';
        t.innerHTML = '<i class="rc-ico fa-solid fa-rotate"></i><span></span>' +
            '<button type="button" class="rc-toast__action"></button>' +
            '<button type="button" class="rc-toast__x" aria-label="' + R.t('core.close') + '">&times;</button>';
        t.querySelector('span').textContent = R.t('core.shell.dataChanged');
        t.querySelector('.rc-toast__action').textContent = R.t('core.shell.dataRefresh');
        const close = () => { t.remove(); dataToast = null; };
        t.querySelector('.rc-toast__action').addEventListener('click', () => { close(); R.router.reload(); });
        t.querySelector('.rc-toast__x').addEventListener('click', close);
        wrap.appendChild(t);
        dataToast = { el: t, path: window.location.pathname + window.location.search };
    }

    // ============================================================
    // Service worker: registration + taking a new version.
    // sw.js activates a new worker on install (skipWaiting) and serves /static/* network-first,
    // so F5 always gets fresh code. When the new worker takes control of an open tab, the tab
    // reloads by itself if the owner is not in the middle of something (pageIsIdle); otherwise
    // it shows the "new version" toast and reloads on its click or once the page turns idle.
    // ============================================================
    const SW_IDLE_RETRY_MS = 5000;
    let swUpdateToastShown = false;
    let swReloadOnce = false;

    function initServiceWorker() {
        if (!('serviceWorker' in navigator)) return;
        // A tab that had no controller at load gets its very first claim from clients.claim():
        // that is not an update, so it must not reload.
        const hadController = !!navigator.serviceWorker.controller;
        navigator.serviceWorker.register('/sw.js').then((reg) => {
            // A worker left waiting by the old sw.js (it waited for a toast click): let it go.
            if (reg.waiting && hadController) reg.waiting.postMessage({ type: 'SKIP_WAITING' });
        }).catch((err) => console.warn('[shell] SW register failed:', err && err.message));

        navigator.serviceWorker.addEventListener('controllerchange', () => {
            if (!hadController || swReloadOnce) return;
            if (pageIsIdle()) { reloadForUpdate(); return; }
            promptSwUpdate();
            const timer = setInterval(() => {
                if (swReloadOnce) { clearInterval(timer); return; }
                if (pageIsIdle()) { clearInterval(timer); reloadForUpdate(); }
            }, SW_IDLE_RETRY_MS);
        });
    }

    // Idle = nothing a reload would take from the owner: no live recording and not on the
    // record screen (a save may be in flight there), no open dialog, no focused field.
    function pageIsIdle() {
        if (recCount > 0 || window.location.pathname === '/record') return false;
        if (document.querySelector('.rc-modal-ov')) return false;
        const a = document.activeElement;
        if (a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName))) return false;
        return true;
    }

    // Busy = inside a dialog or with a focused field: a list redraw would take the input away.
    function ownerIsBusy() {
        if (document.querySelector('.rc-modal-ov')) return true;
        const a = document.activeElement;
        return !!(a && (a.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)));
    }

    function reloadForUpdate() {
        if (swReloadOnce) return;
        swReloadOnce = true;
        window.location.reload();
    }

    function promptSwUpdate() {
        if (swUpdateToastShown) return;
        swUpdateToastShown = true;
        showActionToast(R.t('core.shell.newVersion'), R.t('core.shell.update'), reloadForUpdate);
    }

    // A toast with an action button that does NOT auto-dismiss (unlike
    // R.ui.toast) — reserved for things the user must consciously act on.
    function showActionToast(msg, actionLabel, onAction) {
        const wrap = document.getElementById('rcToasts');
        if (!wrap) return;
        const t = document.createElement('div');
        t.className = 'rc-toast rc-toast--action';
        t.innerHTML = '<i class="rc-ico fa-solid fa-circle-arrow-up"></i><span></span>' +
            '<button type="button" class="rc-toast__action"></button>' +
            '<button type="button" class="rc-toast__x" aria-label="' + R.t('core.close') + '">&times;</button>';
        t.querySelector('span').textContent = msg;
        t.querySelector('.rc-toast__action').textContent = actionLabel;
        wrap.appendChild(t);
        t.querySelector('.rc-toast__action').addEventListener('click', () => { onAction(); t.remove(); });
        t.querySelector('.rc-toast__x').addEventListener('click', () => t.remove());
    }

    R.shell = shell;
})();
