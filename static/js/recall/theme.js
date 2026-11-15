/* Recall — theme boot. Loaded blocking as the first <head> script, before recall.css,
   so <html data-theme> is set before the first paint (no light flash in dark mode).
   Mode is stored per browser in localStorage["recall-theme"]: "system" | "light" | "dark".
   resolve(stored, systemDark): "dark"/"light" stored wins, anything else follows the system.
   Runs in the browser (window.RecallTheme) and under node (module.exports) for tests. */
(function () {
    'use strict';

    var KEY = 'recall-theme';
    var ORDER = ['system', 'light', 'dark'];
    var mq = null;
    try {
        mq = (typeof matchMedia === 'function') ? matchMedia('(prefers-color-scheme: dark)') : null;
    } catch (e) { mq = null; }

    function resolve(stored, systemDark) {
        if (stored === 'dark' || stored === 'light') return stored;
        return systemDark ? 'dark' : 'light';
    }

    function mode() {
        var v = null;
        try { v = localStorage.getItem(KEY); } catch (e) { v = null; }
        return (v === 'dark' || v === 'light') ? v : 'system';
    }

    function current() {
        return resolve(mode(), !!(mq && mq.matches));
    }

    function updateButton() {
        if (typeof document === 'undefined' || !document.getElementById) return;
        var btn = document.getElementById('rcThemeToggle');
        if (!btn) return;
        var m = mode();
        btn.setAttribute('aria-pressed', current() === 'dark' ? 'true' : 'false');
        btn.dataset.mode = m;
        var i18n = (typeof window !== 'undefined' && window.Recall && window.Recall.i18n) || null;
        if (i18n && i18n.t) {
            btn.title = i18n.t('core.theme.toggle') + ': ' + i18n.t('core.theme.' + m);
        }
    }

    function apply() {
        if (typeof document !== 'undefined' && document.documentElement) {
            document.documentElement.dataset.theme = current();
        }
        updateButton();
    }

    function toggle() {
        var next = ORDER[(ORDER.indexOf(mode()) + 1) % ORDER.length];
        try { localStorage.setItem(KEY, next); } catch (e) { /* private mode: theme lasts this page only */ }
        apply();
        return next;
    }

    if (mq) {
        var onChange = function () { if (mode() === 'system') apply(); };
        if (mq.addEventListener) mq.addEventListener('change', onChange);
        else if (mq.addListener) mq.addListener(onChange);
    }

    var api = { resolve: resolve, mode: mode, apply: apply, toggle: toggle, updateButton: updateButton };
    apply();
    if (typeof module !== 'undefined' && module.exports) module.exports = api;
    if (typeof window !== 'undefined') window.RecallTheme = api;
})();
