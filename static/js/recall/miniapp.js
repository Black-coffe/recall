/* Telegram Mini App: today's task deck, one card at a time.
 *
 * Standalone page (not an SPA view): no SPA namespace, no UI token. Every /api/tg/* call
 * carries Telegram.WebApp.initData in X-Telegram-Init-Data; the server checks its signature.
 * All words come from the JSON block #miniapp-strings rendered by the server.
 * DOM is built with textContent only: card fields are archive data, never markup.
 */
(function () {
    'use strict';

    var S = {};
    try {
        S = JSON.parse(document.getElementById('miniapp-strings').textContent || '{}');
    } catch (e) {
        S = {};
    }
    var tg = (window.Telegram && window.Telegram.WebApp) || null;
    var lang = document.documentElement.lang || 'uk';

    var stage = document.getElementById('ma-stage');
    var actionsBar = document.getElementById('ma-actions');
    var counter = document.getElementById('ma-counter');
    var progress = document.getElementById('ma-progress');
    var sheet = document.getElementById('ma-sheet');
    var undoBar = document.getElementById('ma-undo');

    var deck = null;
    var busy = false;
    var seenSent = {};
    var undoTimer = null;
    var UNDO_MS = 6000;
    var SWIPE_PX = 90;

    // ------------------------------------------------------------ helpers

    function t(key, vars) {
        var s = S[key] != null ? String(S[key]) : key;
        if (vars) {
            Object.keys(vars).forEach(function (k) {
                s = s.split('{' + k + '}').join(String(vars[k]));
            });
        }
        return s;
    }

    function el(tag, cls, text) {
        var n = document.createElement(tag);
        if (cls) n.className = cls;
        if (text != null) n.textContent = text;
        return n;
    }

    function clear(n) {
        while (n.firstChild) n.removeChild(n.firstChild);
    }

    function haptic(kind) {
        if (!tg || !tg.HapticFeedback) return;
        try {
            if (kind === 'success' || kind === 'error' || kind === 'warning') {
                tg.HapticFeedback.notificationOccurred(kind);
            } else {
                tg.HapticFeedback.impactOccurred(kind || 'light');
            }
        } catch (e) { /* haptics are best-effort */ }
    }

    function fmtDate(iso) {
        if (!iso) return '';
        var d = new Date(String(iso).slice(0, 10) + 'T12:00:00');
        if (isNaN(d.getTime())) return String(iso);
        var opts = { day: 'numeric', month: 'short' };
        if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
        try {
            return d.toLocaleDateString(lang, opts);
        } catch (e) {
            return String(iso).slice(0, 10);
        }
    }

    function api(method, path, body) {
        var headers = { 'X-Telegram-Init-Data': tg ? (tg.initData || '') : '' };
        var init = { method: method, headers: headers, cache: 'no-store' };
        if (body !== undefined) {
            headers['Content-Type'] = 'application/json';
            init.body = JSON.stringify(body);
        }
        return fetch(path, init).then(function (r) {
            return r.json().catch(function () { return {}; }).then(function (data) {
                if (r.ok && data && data.success !== false) return data;
                var msg;
                if (r.status === 401) msg = t('err.auth');
                else if (data && data.error) msg = data.error;
                else msg = t('err.status', { status: r.status });
                var err = new Error(msg);
                err.status = r.status;
                throw err;
            });
        }, function () {
            throw new Error(t('err.network'));
        });
    }

    // ------------------------------------------------------------ rendering

    function front() {
        if (!deck) return null;
        var i = deck.position;
        return i < deck.cards.length ? deck.cards[i] : null;
    }

    function setCounter() {
        var total = deck ? deck.total : 0;
        var pos = deck ? Math.min(deck.position, total) : 0;
        counter.textContent = total ? (Math.min(pos + 1, total) + '/' + total) : '';
        if (deck && pos >= total) counter.textContent = total + '/' + total;
        progress.style.width = total ? Math.round(100 * pos / total) + '%' : '0%';
    }

    function showError(message) {
        haptic('error');
        clear(stage);
        clear(actionsBar);
        var box = el('div', 'ma-error');
        box.appendChild(el('p', 'ma-error-text', message));
        var retry = el('button', 'ma-btn ma-btn-secondary', t('retry'));
        retry.type = 'button';
        retry.addEventListener('click', load);
        box.appendChild(retry);
        stage.appendChild(box);
    }

    function toast(message) {
        // A non-fatal error over the current card: one readable line in the undo bar.
        showUndo(message, null);
        haptic('error');
    }

    function sourceLine(card) {
        var src = card.source || {};
        var parts = [];
        if (src.type === 'telegram') parts.push(t('source.telegram'));
        if (src.name) parts.push(src.name);
        if (!parts.length) parts.push(t('noSource'));
        if (src.date) parts.push(fmtDate(src.date));
        return parts.join(' · ');
    }

    function dueLine(card) {
        var due = card.due;
        if (!due || (!due.date && !due.raw)) return t('noDue');
        return t('due', { date: due.date ? fmtDate(due.date) : due.raw });
    }

    function buildCard(card) {
        var c = el('article', 'ma-card ma-kind-' + card.kind);
        var head = el('div', 'ma-card-head');
        head.appendChild(el('span', 'ma-badge ma-badge-' + card.kind, t('kind.' + card.kind)));
        if (card.category && card.category.path) {
            head.appendChild(el('span', 'ma-path', card.category.path));
        }
        c.appendChild(head);

        c.appendChild(el('h1', 'ma-task', card.task || ''));

        if (card.preview && card.preview.length) {
            var q = el('blockquote', 'ma-quote');
            card.preview.forEach(function (line) {
                q.appendChild(el('p', 'ma-quote-line', line));
            });
            c.appendChild(q);
        }

        var meta = el('div', 'ma-meta');
        meta.appendChild(el('div', 'ma-meta-source', sourceLine(card)));
        var due = el('div', 'ma-meta-due' + (card.kind === 'overdue' ? ' ma-late' : ''), dueLine(card));
        meta.appendChild(due);
        c.appendChild(meta);

        c.appendChild(el('div', 'ma-hint', t('hint.swipe')));
        attachSwipe(c, card);
        return c;
    }

    function button(label, cls, onClick) {
        var b = el('button', 'ma-btn ' + cls, label);
        b.type = 'button';
        b.addEventListener('click', function () {
            if (!busy) onClick();
        });
        return b;
    }

    function buildActions(card) {
        clear(actionsBar);
        var primary = card.kind === 'proposal' ? 'approve' : 'done';
        var negative = card.kind === 'proposal' ? 'reject' : 'cancelled';
        actionsBar.appendChild(button(t('action.' + primary), 'ma-btn-primary ma-wide', function () {
            decide(card, primary, 'right');
        }));
        // A proposal row holds three buttons: `ma-row-3` keeps them inside a 360 px phone.
        var row = el('div', 'ma-row' + (card.kind === 'proposal' ? ' ma-row-3' : ''));
        row.appendChild(button(t('action.' + negative), 'ma-btn-danger', function () {
            decide(card, negative, 'down');
        }));
        // A proposal that was already done closes as done, with no «Take» first.
        if (card.kind === 'proposal') {
            row.appendChild(button(t('action.done'), 'ma-btn-secondary', function () {
                decide(card, 'done', 'right');
            }));
        }
        row.appendChild(button(t('action.postpone'), 'ma-btn-secondary', function () {
            openPostpone(card);
        }));
        actionsBar.appendChild(row);
        actionsBar.appendChild(button(t('action.skip'), 'ma-btn-ghost ma-wide', function () {
            decide(card, 'skip', 'left');
        }));
    }

    function render() {
        setCounter();
        closePostpone();
        clear(stage);
        var card = front();
        if (!card) {
            renderSummary();
            return;
        }
        stage.appendChild(buildCard(card));
        buildActions(card);
        markSeen(card);
    }

    function renderSummary() {
        clear(actionsBar);
        var box = el('div', 'ma-summary');
        var cards = deck ? deck.cards : [];
        box.appendChild(el('h1', 'ma-summary-title', cards.length ? t('summary.title') : t('summary.empty')));

        if (cards.length) {
            var grid = el('div', 'ma-tally');
            ['approve', 'reject', 'postpone', 'done', 'cancelled', 'skip'].forEach(function (k) {
                var n = (deck.summary && deck.summary[k]) || 0;
                var cell = el('div', 'ma-tally-cell' + (n ? '' : ' ma-zero'));
                cell.appendChild(el('span', 'ma-tally-n', String(n)));
                cell.appendChild(el('span', 'ma-tally-label', t('summary.' + k)));
                grid.appendChild(cell);
            });
            box.appendChild(grid);
        }
        if (deck && deck.queued) box.appendChild(el('p', 'ma-queued', t('summary.queued', { n: deck.queued })));
        if (deck && deck.hidden) box.appendChild(el('p', 'ma-hidden', t('summary.hidden', { n: deck.hidden })));

        var decided = cards.filter(function (c) { return c.state === 'decided' || c.state === 'skipped'; });
        if (decided.length) {
            box.appendChild(el('h2', 'ma-summary-sub', t('summary.decisions')));
            var list = el('ul', 'ma-list');
            decided.forEach(function (c) {
                var li = el('li', 'ma-list-item');
                var text = el('div', 'ma-list-text');
                text.appendChild(el('span', 'ma-list-decision ma-dec-' + decisionKey(c.decision),
                    t('summary.' + decisionKey(c.decision))));
                text.appendChild(el('span', 'ma-list-task', c.task || ''));
                li.appendChild(text);
                li.appendChild(button(t('undo.button'), 'ma-btn-ghost ma-btn-small', function () {
                    undo(c.item_id);
                }));
                list.appendChild(li);
            });
            box.appendChild(list);
        }
        stage.appendChild(box);
        if (deck && deck.more > 0) {
            actionsBar.appendChild(button(t('summary.more', { n: deck.more }), 'ma-btn-primary ma-wide', loadMore));
        }
        if (cards.length) haptic('success');
    }

    function loadMore() {
        // The next batch is appended to today's deck; the view comes back at its first new card.
        if (busy) return;
        busy = true;
        hideUndo();
        api('POST', '/api/tg/deck/more').then(function (res) {
            busy = false;
            deck = res.deck;
            render();
        }, function (err) {
            busy = false;
            toast(err.message);
        });
    }

    function decisionKey(decision) {
        return String(decision || 'skip').split(':')[0];
    }

    // ------------------------------------------------------------ postpone sheet

    function openPostpone(card) {
        clear(sheet);
        sheet.appendChild(el('div', 'ma-sheet-title', t('postpone.title')));
        [1, 7, 30].forEach(function (n) {
            sheet.appendChild(button(t('postpone.' + n), 'ma-btn-secondary ma-wide', function () {
                closePostpone();
                decide(card, 'postpone:' + n, 'up');
            }));
        });
        sheet.appendChild(button(t('postpone.cancel'), 'ma-btn-ghost ma-wide', closePostpone));
        sheet.hidden = false;
        haptic('light');
    }

    function closePostpone() {
        sheet.hidden = true;
        clear(sheet);
    }

    // ------------------------------------------------------------ undo bar

    function hideUndo() {
        if (undoTimer) clearTimeout(undoTimer);
        undoTimer = null;
        undoBar.hidden = true;
        clear(undoBar);
    }

    function showUndo(message, itemId) {
        hideUndo();
        undoBar.appendChild(el('span', 'ma-undo-text', message));
        if (itemId != null) {
            undoBar.appendChild(button(t('undo.button'), 'ma-btn-link', function () {
                undo(itemId);
            }));
        }
        undoBar.hidden = false;
        undoTimer = setTimeout(hideUndo, UNDO_MS);
    }

    // ------------------------------------------------------------ server calls

    function applyResult(res) {
        if (!deck || !res) return;
        if (res.card) {
            for (var i = 0; i < deck.cards.length; i++) {
                if (deck.cards[i].item_id === res.card.item_id) deck.cards[i] = res.card;
            }
        }
        if (res.deck) {
            deck.position = res.deck.position;
            deck.total = res.deck.total;
            deck.queued = res.deck.queued;
            deck.more = res.deck.more;
            deck.summary = res.deck.summary;
        }
    }

    function flyOut(direction, done) {
        var card = stage.querySelector('.ma-card');
        if (!card) { done(); return; }
        card.classList.add('ma-out-' + direction);
        setTimeout(done, 220);
    }

    function decide(card, action, direction) {
        if (busy) return;
        busy = true;
        haptic(action === 'skip' ? 'light' : 'medium');
        api('POST', '/api/tg/deck/' + card.item_id + '/act', { action: action })
            .then(function (res) {
                flyOut(direction, function () {
                    applyResult(res);
                    busy = false;
                    render();
                    var what = action === 'skip' ? t('summary.skip') : t('summary.' + decisionKey(action));
                    showUndo(t('undo.saved', { what: what }), card.item_id);
                });
            }, function (err) {
                busy = false;
                resetCard();
                toast(err.message);
                if (err.status === 409 || err.status === 404) load();
            });
    }

    function undo(itemId) {
        if (busy) return;
        busy = true;
        hideUndo();
        api('POST', '/api/tg/deck/' + itemId + '/undo')
            .then(function (res) {
                applyResult(res);
                busy = false;
                haptic('light');
                render();
                showUndo(t('undo.reverted'), null);
            }, function (err) {
                busy = false;
                toast(err.message);
            });
    }

    function markSeen(card) {
        if (seenSent[card.item_id]) return;
        seenSent[card.item_id] = true;
        api('POST', '/api/tg/deck/' + card.item_id + '/seen').catch(function () {
            // Not fatal: the card is still decidable; the next open posts it again.
            seenSent[card.item_id] = false;
        });
    }

    function load() {
        hideUndo();
        clear(actionsBar);
        clear(stage);
        stage.appendChild(el('p', 'ma-loading', t('loading')));
        api('GET', '/api/tg/deck').then(function (res) {
            deck = res.deck;
            render();
        }, function (err) {
            showError(err.message);
        });
    }

    // ------------------------------------------------------------ swipe

    function resetCard() {
        var c = stage.querySelector('.ma-card');
        if (c) {
            c.classList.remove('ma-dragging');
            c.style.transform = '';
            c.style.opacity = '';
        }
    }

    function attachSwipe(node, card) {
        var startX = null;
        var startY = null;
        var dx = 0;
        var pointer = null;

        node.addEventListener('pointerdown', function (e) {
            if (busy || e.button > 0) return;
            startX = e.clientX;
            startY = e.clientY;
            dx = 0;
            pointer = e.pointerId;
        });
        node.addEventListener('pointermove', function (e) {
            if (startX === null || e.pointerId !== pointer) return;
            var mx = e.clientX - startX;
            var my = e.clientY - startY;
            if (!node.classList.contains('ma-dragging')) {
                if (Math.abs(mx) < 8 || Math.abs(mx) < Math.abs(my)) return;
                node.classList.add('ma-dragging');
                try { node.setPointerCapture(pointer); } catch (err) { /* older webviews */ }
            }
            dx = Math.min(mx, 40);
            node.style.transform = 'translateX(' + dx + 'px) rotate(' + (dx / 30) + 'deg)';
            node.style.opacity = String(Math.max(0.35, 1 + dx / 400));
        });
        function end() {
            if (startX === null) return;
            startX = null;
            if (dx <= -SWIPE_PX) {
                decide(card, 'skip', 'left');
            } else {
                resetCard();
            }
            dx = 0;
        }
        node.addEventListener('pointerup', end);
        node.addEventListener('pointercancel', end);
    }

    // ------------------------------------------------------------ boot

    if (tg) {
        try {
            tg.ready();
            tg.expand();
            if (tg.colorScheme) document.documentElement.setAttribute('data-scheme', tg.colorScheme);
            tg.onEvent('themeChanged', function () {
                document.documentElement.setAttribute('data-scheme', tg.colorScheme || 'light');
            });
        } catch (e) { /* outside Telegram the page still renders and shows the auth line */ }
    }
    load();
}());
