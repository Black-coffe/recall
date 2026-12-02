/* Recall — Home / Memory Hub. An ask box, the «Сьогодні» day card (GET /api/home/day) and recent records. */
(function () {
    'use strict';
    const R = window.Recall, U = R.util, UI = R.ui;
    const T = (k, v) => R.t(k, v);
    const FILTER_KEY = 'recall-home-filters';
    let offDoc = null;
    let curCtx = null, todayRefresh = null, recentKey = null;

    function loadFilters() {
        try {
            const f = JSON.parse(localStorage.getItem(FILTER_KEY) || '{}') || {};
            return { pin: !!f.pin, sound: !!f.sound };
        } catch (_) { return { pin: false, sound: false }; }
    }
    function saveFilters(f) {
        try { localStorage.setItem(FILTER_KEY, JSON.stringify({ pin: !!f.pin, sound: !!f.sound })); } catch (_) { /* private mode: filters just do not persist */ }
    }

    // Same URL builder as the «Останні записи» rows.
    const trHref = (id, name) => '/transcript/' + U.slug(id, name);
    const hhmm = (iso) => R.i18n.date(iso, { hour: '2-digit', minute: '2-digit', hour12: false });

    function shiftDay(ymd, delta) {
        const p = String(ymd).split('-').map(Number);
        return new Date(Date.UTC(p[0], p[1] - 1, p[2] + delta)).toISOString().slice(0, 10);
    }
    function dayTitle(ymd) {
        const p = String(ymd).split('-').map(Number);
        const d = new Date(p[0], p[1] - 1, p[2]);
        return { weekday: R.i18n.date(d, { weekday: 'long' }), date: R.i18n.date(d, { day: 'numeric', month: 'long', year: 'numeric' }) };
    }

    async function render(ctx) {
        ctx.mount.innerHTML = `
            <div class="rc-pagehead">
                <div class="rc-eyebrow">${T('library.home.eyebrow')}</div>
                <h1 class="rc-pagehead__title" style="font-size:var(--rc-t-display)">${T('library.home.title')}</h1>
                <p class="rc-pagehead__lede">${T('library.home.lede')}</p>
            </div>
            <div class="rc-ask__bar" style="margin-bottom:32px">
                <textarea id="rcHomeAsk" placeholder="${U.esc(T('library.home.askPh'))}"></textarea>
                <button class="rc-btn rc-btn--primary" id="rcHomeAskGo"><i class="fa-solid fa-paper-plane"></i></button>
            </div>
            <section class="rc-today" id="rcToday"></section>
            <div class="rc-pagehead__row" style="margin-bottom:12px">
                <h2 style="font-size:var(--rc-t-h2)">${T('library.home.recent')}</h2>
                <a class="rc-btn rc-btn--ghost rc-btn--sm" href="/library">${T('library.home.all')} <i class="fa-solid fa-arrow-right"></i></a>
            </div>
            <div class="rc-list" id="rcHomeRecent"></div>`;

        const ask = ctx.mount.querySelector('#rcHomeAsk');
        const fire = () => { const q = ask.value.trim(); R.router.navigate('/ask' + (q ? '?q=' + encodeURIComponent(q) : '')); };
        ctx.mount.querySelector('#rcHomeAskGo').addEventListener('click', fire);
        ask.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); fire(); } });

        curCtx = ctx; recentKey = null;
        initToday(ctx);
        renderRecent(ctx);
    }

    // The archive changed (shell data watch): reload both blocks in place, without skeletons.
    async function refresh() {
        const ctx = curCtx;
        if (!ctx || !ctx.isCurrent()) return;
        await Promise.all([todayRefresh ? todayRefresh() : null, renderRecent(ctx, true)]);
    }

    // — «Сьогодні» card —
    function initToday(ctx) {
        const box = ctx.mount.querySelector('#rcToday');
        const st = { date: null, data: null, filters: loadFilters(), seq: 0 };

        box.innerHTML = `
            <header class="rc-today__head">
                <button type="button" class="rc-today__icon" data-act="prev" title="${U.esc(T('core.home.prev'))}" aria-label="${U.esc(T('core.home.prev'))}"><i class="fa-solid fa-chevron-left"></i></button>
                <div class="rc-today__title"><span class="rc-today__wd"></span><span class="rc-today__date"></span></div>
                <button type="button" class="rc-today__icon" data-act="next" title="${U.esc(T('core.home.next'))}" aria-label="${U.esc(T('core.home.next'))}"><i class="fa-solid fa-chevron-right"></i></button>
                <span class="rc-today__spacer"></span>
                <button type="button" class="rc-today__icon" data-act="pin" title="${U.esc(T('core.home.pin'))}" aria-label="${U.esc(T('core.home.pin'))}"><i class="fa-solid fa-thumbtack"></i></button>
                <button type="button" class="rc-today__icon" data-act="sound" title="${U.esc(T('core.home.sound'))}" aria-label="${U.esc(T('core.home.sound'))}"><i class="fa-solid fa-volume-xmark"></i></button>
                <div class="rc-today__menuwrap">
                    <button type="button" class="rc-today__icon" data-act="menu" aria-haspopup="true" aria-expanded="false" title="${U.esc(T('core.home.menu'))}" aria-label="${U.esc(T('core.home.menu'))}"><i class="fa-solid fa-ellipsis-vertical"></i></button>
                    <div class="rc-today__menu" hidden>
                        <button type="button" class="rc-today__menuitem" data-act="refresh"><i class="fa-solid fa-rotate-right"></i> ${T('core.home.refresh')}</button>
                        <a class="rc-today__menuitem" href="/settings"><i class="fa-solid fa-calendar-days"></i> ${T('core.home.calendarSettings')}</a>
                    </div>
                </div>
            </header>
            <div class="rc-today__body"></div>`;

        const body = box.querySelector('.rc-today__body');
        const menu = box.querySelector('.rc-today__menu');
        const menuBtn = box.querySelector('[data-act="menu"]');
        const setMenu = (open) => { menu.hidden = !open; menuBtn.setAttribute('aria-expanded', open ? 'true' : 'false'); };
        const paintFilters = () => {
            ['pin', 'sound'].forEach((k) => {
                const b = box.querySelector('[data-act="' + k + '"]');
                b.classList.toggle('is-on', st.filters[k]);
                b.setAttribute('aria-pressed', st.filters[k] ? 'true' : 'false');
            });
        };
        const paintTitle = (ymd) => {
            if (!ymd) return;
            const t = dayTitle(ymd);
            box.querySelector('.rc-today__wd').textContent = t.weekday;
            box.querySelector('.rc-today__date').textContent = t.date;
        };

        async function load(date, quiet) {
            const seq = ++st.seq;
            if (date) paintTitle(date);
            if (!quiet) body.innerHTML = UI.skeletonList(3);
            try {
                const data = await R.api.homeDay(date || undefined);
                if (!ctx.isCurrent() || seq !== st.seq) return;
                if (quiet && st.data && JSON.stringify(data) === JSON.stringify(st.data)) return;
                st.date = data.date; st.data = data;
                paintTitle(data.date);
                paintBody();
            } catch (err) {
                if (!ctx.isCurrent() || seq !== st.seq) return;
                if (quiet && st.data) { console.warn('[home] day refresh failed:', err && err.message); return; }
                if (date) st.date = date;
                body.innerHTML = UI.error((err && err.message) || T('core.home.loadFail'), { retry: true });
                UI.bindErrorRetry(body, () => load(st.date));
            }
        }
        function paintBody() {
            body.innerHTML = `<div class="rc-today__grid">
                <div class="rc-today__col">${scheduleHtml(st.data, st.filters)}</div>
                <div class="rc-today__col">${telegramHtml(st.data.telegram || {}, st.filters)}${mailHtml(st.data.mail || {})}</div>
            </div>`;
        }

        box.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-act]');
            if (!btn || !box.contains(btn)) return;
            const act = btn.dataset.act;
            if (act === 'menu') { setMenu(menu.hidden); return; }
            setMenu(false);
            if (act === 'prev' || act === 'next') {
                if (!st.date) return;
                load(shiftDay(st.date, act === 'prev' ? -1 : 1));
            } else if (act === 'pin' || act === 'sound') {
                st.filters[act] = !st.filters[act];
                saveFilters(st.filters);
                paintFilters();
                if (st.data) paintBody();
            } else if (act === 'refresh') {
                load(st.date);
            }
        });
        menu.querySelector('a').addEventListener('click', () => setMenu(false));
        if (offDoc) offDoc();
        const onDoc = (e) => { if (!menu.hidden && !e.target.closest('.rc-today__menuwrap')) setMenu(false); };
        document.addEventListener('click', onDoc);
        offDoc = () => { document.removeEventListener('click', onDoc); offDoc = null; };

        paintFilters();
        todayRefresh = () => (st.date ? load(st.date, true) : null);
        load(null);
    }

    const hiddenLine = (n) => n > 0 ? `<div class="rc-today__hidden"><i class="fa-solid fa-eye-slash"></i> ${U.esc(T('core.home.hidden', { count: n }))}</div>` : '';
    const moreLine = (n) => n > 0 ? `<div class="rc-today__more">${U.esc(T('core.home.more', { count: n }))}</div>` : '';
    const emptyLine = (text, href, link) => `<div class="rc-today__empty">${U.esc(text)}${href ? ` <a href="${href}">${U.esc(link)}</a>` : ''}</div>`;

    function scheduleHtml(data, filters) {
        const cal = data.calendar || {};
        const rows = (data.timeline || []).filter((r) => !(filters.pin && r.kind === 'event' && !r.transcription_id));
        const nowMs = data.now ? Date.parse(data.now) : null;
        let nowPlaced = nowMs == null;
        const nowLine = () => `<div class="rc-today__now"><span>${U.esc(T('core.home.now', { time: hhmm(data.now) }))}</span></div>`;
        let html = '';
        rows.forEach((r) => {
            if (!nowPlaced && !(r.kind === 'event' && r.all_day) && Date.parse(r.start) > nowMs) { html += nowLine(); nowPlaced = true; }
            html += r.kind === 'event' ? eventRow(r) : recordingRow(r);
        });
        if (!nowPlaced && rows.length) html += nowLine();
        let foot = '';
        if (!cal.configured) foot = emptyLine(T('core.home.noCalendar'), '/settings', T('core.home.noCalendarLink'));
        else if (!rows.length) foot = emptyLine(T('core.home.nothing'));
        return `<h3 class="rc-today__h">${T('core.home.schedule')}</h3>
            <div class="rc-today__rows">${html}</div>${foot}${hiddenLine(cal.hidden || 0)}`;
    }

    function rowWrap(inner, tid, name) {
        if (!tid) return `<div class="rc-today__row">${inner}</div>`;
        return `<a class="rc-today__row rc-today__row--link" href="${U.esc(trHref(tid, name))}">${inner}</a>`;
    }
    function eventRow(r) {
        const time = r.all_day ? T('core.home.allDay') : hhmm(r.start) + (r.end ? '–' + hhmm(r.end) : '');
        const meta = [];
        if (r.attendees > 0) meta.push(`<span>${U.esc(T('core.home.attendees', { count: r.attendees }))}</span>`);
        if (r.transcription_id) meta.push(`<span class="rc-today__badge">${U.esc(T('core.home.hasRecord'))}</span>`);
        return rowWrap(`<span class="rc-today__time">${U.esc(time)}</span>
            <span class="rc-today__main"><span class="rc-today__name">${U.esc(r.title || '')}</span>
            ${meta.length ? `<span class="rc-today__meta">${meta.join('')}</span>` : ''}</span>`, r.transcription_id, r.title);
    }
    function recordingRow(r) {
        const title = r.title || ('#' + r.transcription_id);
        return rowWrap(`<span class="rc-today__time">${U.esc(hhmm(r.start))}</span>
            <span class="rc-today__main"><span class="rc-today__name"><i class="fa-solid fa-microphone rc-today__mic"></i> ${U.esc(title)}</span></span>`,
            r.transcription_id, title);
    }

    function telegramHtml(tg, filters) {
        let inner;
        if (!tg.configured) inner = emptyLine(T('core.home.noTelegram'), '/telegram', T('core.home.noTelegramLink'));
        else if (!tg.messages) inner = emptyLine(T('core.home.nothing'));
        else {
            const rows = (tg.top || []).filter((c) => !(filters.sound && c.enabled === false));
            inner = `<div class="rc-today__sum">${U.esc(T('core.home.messages', { count: tg.messages }))} ${U.esc(T('core.home.inChats', { count: tg.chats || 0 }))}</div>
                <div class="rc-today__rows">${rows.map((c) => `<div class="rc-today__row">
                    <span class="rc-today__main"><span class="rc-today__name">${U.esc(c.title || String(c.chat_id))}</span></span>
                    <span class="rc-today__count">${R.i18n.num(c.count || 0)}</span>
                    <span class="rc-today__time">${c.last_at ? U.esc(hhmm(c.last_at)) : ''}</span></div>`).join('')}</div>
                ${moreLine(tg.more || 0)}`;
        }
        return `<h3 class="rc-today__h">${T('core.home.telegram')}</h3>${inner}${hiddenLine(tg.hidden || 0)}`;
    }

    function mailHtml(m) {
        let inner;
        if (!m.configured) inner = emptyLine(T('core.home.noMail'), '/mail', T('core.home.noMailLink'));
        else if (!m.count) inner = emptyLine(T('core.home.nothing'));
        else {
            inner = `<div class="rc-today__sum">${U.esc(T('core.home.letters', { count: m.count }))}</div>
                <div class="rc-today__rows">${(m.items || []).map((x) => rowWrap(`
                    <span class="rc-today__main"><span class="rc-today__name">${U.esc(x.title || '')}</span>
                    <span class="rc-today__meta"><span>${U.esc(x.sender || '')}</span></span></span>`, x.transcription_id, x.title)).join('')}</div>
                ${moreLine(m.more || 0)}`;
        }
        return `<h3 class="rc-today__h rc-today__h--sub">${T('core.home.mail')}</h3>${inner}${hiddenLine(m.hidden || 0)}`;
    }

    async function renderRecent(ctx, quiet) {
        const box = ctx.mount.querySelector('#rcHomeRecent');
        if (!box) return;
        if (!quiet) box.innerHTML = UI.skeletonList(5);
        try {
            await UI.loadCategories();   // warm cache — UI.catChip(id) reads Recall.state.categories itself (C9)
            const data = await R.api.history({ per_page: 6 });
            if (!ctx.isCurrent()) return;
            const rows = data.transcriptions || [];
            // A quiet refresh repaints only when the rows or the category names behind them moved.
            const key = JSON.stringify([rows, rows.map(t => UI.catChip(t.category_id))]);
            if (quiet && key === recentKey) return;
            recentKey = key;
            if (!rows.length) {
                // T5.5: empty archive is a dead end without a direct way forward.
                const actions = [
                    { label: T('library.home.upload'), icon: 'fa-upload', href: '/upload', primary: true },
                    { label: T('library.home.record'), icon: 'fa-microphone', href: '/record' },
                ];
                box.innerHTML = UI.empty(T('library.home.empty.title'), T('library.home.empty.body'), 'fa-box-open', actions);
                return;
            }
            box.innerHTML = rows.map(t => {
                const href = trHref(t.id, t.display_name || t.source_name);
                const thumb = t.youtube_thumbnail
                    ? `<img class="rc-rec__thumb" src="${U.esc(t.youtube_thumbnail)}" alt="" loading="lazy">`
                    : `<div class="rc-rec__icon"><i class="${U.SRC_ICON[t.source_type] || 'fa-solid fa-file'}"></i></div>`;
                return `<div class="rc-rec" data-href="${U.esc(href)}">${thumb}
                    <div class="rc-rec__body"><div class="rc-rec__title">${U.esc(t.display_name || t.source_name || ('#' + t.id))}</div>
                    <div class="rc-rec__meta">${UI.srcBadge(t.source_type)}<span>${U.fmtDate(t.created_at)}</span></div></div>
                    <div class="rc-rec__aside">${UI.catChip(t.category_id)}</div></div>`;
            }).join('');
            box.querySelectorAll('.rc-rec').forEach(el => el.addEventListener('click', () => R.router.navigate(el.dataset.href)));
        } catch (err) {
            if (!ctx.isCurrent()) return;
            if (quiet && recentKey !== null) { console.warn('[home] recent refresh failed:', err && err.message); return; }
            box.innerHTML = UI.error(err.message, { retry: true });
            UI.bindErrorRetry(box, () => renderRecent(ctx));
        }
    }

    R.views.home = {
        render,
        refresh,
        destroy() { if (offDoc) offDoc(); curCtx = null; todayRefresh = null; recentKey = null; },
    };
})();
