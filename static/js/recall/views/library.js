/* Recall — Library / History list. A real, deep-linkable list: filters,
   search and pagination all live in the URL. Selection mode adds bulk category
   assignment (Phase 15D — seeds the k-NN auto-suggest) and bulk delete. */
(function () {
    'use strict';
    const R = window.Recall, U = R.util, UI = R.ui;
    const T = (k, v) => R.t(k, v);
    const PER_PAGE = 20;

    const SOURCES = [
        { k: '', label: T('library.lib.src.all') },
        { k: 'youtube', label: 'YouTube' },
        { k: 'recording', label: T('library.lib.src.recording') },
        { k: 'document', label: T('library.lib.src.document') },
        { k: 'file', label: T('library.lib.src.file') },
        { k: 'telegram', label: 'Telegram' },
    ];

    // Contextual facet fields — appear only under the chosen source and filter
    // in real time (from 2 characters) by metadata that is not in the FTS search
    // by text (sender, chat name, channel author).
    const FACETS = {
        telegram: [
            { key: 'tg_sender', icon: 'fa-user', ph: T('library.lib.facet.sender') },
            { key: 'tg_chat', icon: 'fa-comments', ph: T('library.lib.facet.chat') },
        ],
        youtube: [
            { key: 'yt_author', icon: 'fa-youtube fa-brands', ph: T('library.lib.facet.author') },
        ],
    };
    const FACET_KEYS = ['tg_sender', 'tg_chat', 'yt_author'];

    // C9: category/project/tag are three different axes, and the hint explains how they
    // combine (a category pulls in its projects, a tag cuts across all categories).
    const FILTER_HINT = T('library.filterHint');

    let listEl = null, cats = null, state = null;
    let selecting = false, selected = new Set(), curRows = [], lastData = null;
    let curCtx = null, lastKey = null;   // for refresh(): the mounted ctx and what is on screen
    // T5.5: cap for "select all N filtered" — beyond this a filter should be
    // narrowed first rather than firing dozens of paginated fetches.
    const SELECT_ALL_CAP = 3000;
    // Re-transcribe runs started from this tab: record id -> model. Survives row re-renders.
    let rtRunning = new Map(), rtStops = [];
    const RT_ERR = {
        NO_MEDIA: 'library.rt.err.NO_MEDIA', MODEL_NOT_INSTALLED: 'library.rt.err.MODEL_NOT_INSTALLED',
        RECORDING_ACTIVE: 'library.rt.err.RECORDING_ACTIVE', ALREADY_RUNNING: 'library.rt.err.ALREADY_RUNNING',
    };

    // An empty result with active filters — explain WHAT exactly narrows
    // the result (path / tags / period), not just "nothing found".
    function filterExplain(st, catsCache) {
        if (!st.category_id && !st.tags.length && !st.since && !st.until) return null;
        const bits = [];
        if (st.category_id && UI.catLabel) {
            const p = UI.catLabel(Number(st.category_id)).text;
            if (p) bits.push(T('library.lib.explain.in', { path: p }));
        }
        if (st.tags.length) bits.push(T('library.lib.explain.tags', { tags: st.tags.join(', ') }));
        if (st.since || st.until) bits.push(T('library.lib.explain.period', { from: st.since || '…', to: st.until || '…' }));
        if (!bits.length) return null;
        return T('library.lib.explain.none', { bits: bits.join(' ') });
    }

    async function render(ctx) {
        cats = await UI.loadCategories();
        if (UI.loadTags) await UI.loadTags();
        selecting = false; selected = new Set(); curRows = []; lastData = null;
        curCtx = ctx; lastKey = null;
        state = {
            search: ctx.query.search || '',
            source_type: ctx.query.source_type || '',
            category_id: ctx.query.category_id || '',
            tags: (ctx.query.tags || '').split(',').map(s => s.trim()).filter(Boolean),
            since: ctx.query.since || '',
            until: ctx.query.until || '',
            page: parseInt(ctx.query.page, 10) || 1,
            tg_sender: ctx.query.tg_sender || '',
            tg_chat: ctx.query.tg_chat || '',
            yt_author: ctx.query.yt_author || '',
        };

        const catOpts = UI.catOptions(state.category_id, { first: 'all' });
        const tagSel = UI.tagOptions ? UI.tagOptions(state.tags) : '<select multiple class="rc-select rc-select--sm" disabled></select>';

        ctx.mount.innerHTML = `
            <div class="rc-pagehead">
                <div class="rc-pagehead__row">
                    <div>
                        <div class="rc-eyebrow">${T('library.lib.eyebrow')}</div>
                        <h1 class="rc-pagehead__title">${T('library.lib.title')}</h1>
                    </div>
                </div>
                <p class="rc-pagehead__lede">${T('library.lib.lede')}</p>
            </div>
            <div class="rc-toolbar">
                <div class="rc-search rc-toolbar__grow">
                    <i class="rc-ico fa-solid fa-magnifying-glass"></i>
                    <input id="rcLibSearch" type="search" placeholder="${U.esc(T('library.lib.searchPh'))}" value="${U.esc(state.search)}">
                </div>
                <select class="rc-select rc-catsel" id="rcLibCat" data-cat-first="all">${catOpts}</select>
                <button class="rc-btn" id="rcLibSaveSearch" title="${U.esc(T('library.lib.saveSearchTitle'))}"><i class="fa-regular fa-bookmark"></i></button>
                <button class="rc-btn" id="rcLibSelect"><i class="fa-solid fa-list-check"></i> ${T('library.lib.select')}</button>
            </div>
            <div class="rc-filterbar" id="rcLibSources"></div>
            <div class="rc-facets" id="rcLibFacets" hidden></div>
            <div class="rc-toolbar" id="rcLibTagPeriod">
                <div id="rcLibTagsWrap">${tagSel}</div>
                <input type="date" class="rc-input rc-select--sm" id="rcLibSince" value="${U.esc(state.since)}" title="${U.esc(T('library.lib.sinceTitle'))}">
                <input type="date" class="rc-input rc-select--sm" id="rcLibUntil" value="${U.esc(state.until)}" title="${U.esc(T('library.lib.untilTitle'))}">
            </div>
            <div id="rcLibHint"></div>
            <div class="rc-savedrow" id="rcLibSaved"></div>
            <div id="rcLibPending" hidden></div>
            <div class="rc-selectbar" id="rcLibSelectBar" hidden></div>
            <div class="rc-list" id="rcLibList"></div>
            <div id="rcLibPager"></div>
            <div class="rc-bulkbar" id="rcLibBulk" hidden></div>`;

        listEl = ctx.mount.querySelector('#rcLibList');

        const sb = ctx.mount.querySelector('#rcLibSources');
        sb.innerHTML = SOURCES.map(s =>
            `<button class="rc-chip${s.k === state.source_type ? ' is-active' : ''}" data-src="${s.k}">${s.label}</button>`
        ).join('');
        sb.addEventListener('click', (e) => {
            const b = e.target.closest('.rc-chip'); if (!b) return;
            state.source_type = b.dataset.src; state.page = 1;
            // A source change resets the contextual facets (they are source-specific).
            FACET_KEYS.forEach(k => { state[k] = ''; });
            selected.clear(); // T4.5: the filter changed — the old bulk selection could have become invisible
            sb.querySelectorAll('.rc-chip').forEach(c => c.classList.toggle('is-active', c === b));
            renderFacets(ctx);
            sync(); load(ctx);
        });

        renderFacets(ctx);

        const catSel = ctx.mount.querySelector('#rcLibCat');
        catSel.value = state.category_id;
        catSel.addEventListener('change', () => { state.category_id = catSel.value; state.page = 1; selected.clear(); sync(); load(ctx); });

        const tagSelEl = ctx.mount.querySelector('#rcLibTagsWrap select');
        if (tagSelEl) { tagSelEl.setAttribute('aria-label', T('library.lib.tagsAria')); tagSelEl.title = T('library.lib.tagsTitle'); }
        if (tagSelEl) tagSelEl.addEventListener('change', () => {
            state.tags = Array.from(tagSelEl.selectedOptions).map(o => o.value).filter(Boolean);
            state.page = 1; selected.clear(); sync(); load(ctx);
        });
        const sinceEl = ctx.mount.querySelector('#rcLibSince');
        const untilEl = ctx.mount.querySelector('#rcLibUntil');
        sinceEl.addEventListener('change', () => { state.since = sinceEl.value; state.page = 1; sync(); load(ctx); });
        untilEl.addEventListener('change', () => { state.until = untilEl.value; state.page = 1; sync(); load(ctx); });

        const hintBox = ctx.mount.querySelector('#rcLibHint');
        if (hintBox && UI.hint) hintBox.appendChild(UI.hint(FILTER_HINT));

        const search = ctx.mount.querySelector('#rcLibSearch');
        search.addEventListener('input', U.debounce(() => { state.search = search.value.trim(); state.page = 1; selected.clear(); sync(); load(ctx); }, 280));

        ctx.mount.querySelector('#rcLibSelect').addEventListener('click', () => toggleSelectMode(ctx));
        ctx.mount.querySelector('#rcLibSaveSearch').addEventListener('click', () => doSaveSearch(ctx));

        loadSaved(ctx);
        load(ctx);
    }

    // ---- contextual facets (per-source live filters) -----------------------
    function renderFacets(ctx) {
        const box = ctx.mount.querySelector('#rcLibFacets');
        if (!box) return;
        const defs = FACETS[state.source_type] || [];
        if (!defs.length) { box.hidden = true; box.innerHTML = ''; return; }
        box.hidden = false;
        box.innerHTML = defs.map(f => `
            <div class="rc-facet">
                <i class="rc-facet__ic fa-solid ${f.icon}"></i>
                <input type="search" class="rc-facet__in" data-facet="${f.key}"
                       placeholder="${U.esc(f.ph)}" value="${U.esc(state[f.key] || '')}"
                       autocomplete="off" spellcheck="false">
            </div>`).join('');
        box.querySelectorAll('.rc-facet__in').forEach(inp => {
            inp.addEventListener('input', U.debounce(() => {
                state[inp.dataset.facet] = inp.value.trim();
                state.page = 1; selected.clear(); sync(); load(ctx);
            }, 240));
        });
    }

    // ---- saved searches ----------------------------------------------------
    function curQuery() {
        const q = {};
        if (state.search) q.search = state.search;
        if (state.source_type) q.source_type = state.source_type;
        if (state.category_id) q.category_id = state.category_id;
        if (state.tags.length) q.tags = state.tags.join(',');
        if (state.since) q.since = state.since;
        if (state.until) q.until = state.until;
        FACET_KEYS.forEach(k => { if (state[k]) q[k] = state[k]; });
        return q;
    }
    function queryDesc(q) {
        const parts = [];
        if (q.search) parts.push('«' + q.search + '»');
        if (q.source_type) { const s = SOURCES.find(x => x.k === q.source_type); parts.push(s ? s.label : q.source_type); }
        if (q.category_id && UI.catLabel) { const p = UI.catLabel(Number(q.category_id)).text; if (p) parts.push(p); }
        if (q.tags) parts.push('#' + q.tags);
        if (q.since || q.until) parts.push((q.since || '…') + '–' + (q.until || '…'));
        return parts.join(' · ');
    }
    async function loadSaved(ctx) {
        const box = ctx.mount.querySelector('#rcLibSaved');
        if (!box) return;
        let searches = [];
        try { const d = await R.api.savedSearches(); searches = d.searches || []; }
        catch (_) { box.innerHTML = ''; return; }
        if (!ctx.isCurrent()) return;
        if (!searches.length) { box.innerHTML = ''; return; }
        box.innerHTML = `<span class="rc-savedrow__lbl rc-mono">${T('library.lib.savedLbl')}</span>` + searches.map(s =>
            `<span class="rc-saved" data-id="${s.id}" title="${U.esc(queryDesc(s.query) || T('library.lib.allRecords'))}">
                <button class="rc-saved__go" data-go="${s.id}">${U.esc(s.name)}</button>
                <button class="rc-saved__del" data-del="${s.id}" title="${U.esc(T('library.lib.delete'))}">&times;</button>
            </span>`).join('');
        box._searches = searches;
        box.querySelectorAll('[data-go]').forEach(b => b.addEventListener('click', () => applySaved(ctx, searches.find(x => x.id === Number(b.dataset.go)))));
        box.querySelectorAll('[data-del]').forEach(b => b.addEventListener('click', async (e) => {
            e.stopPropagation();
            try { await R.api.savedSearchDelete(Number(b.dataset.del)); loadSaved(ctx); }
            catch (err) { UI.toast(err && err.message, 'error'); }
        }));
    }
    function applySaved(ctx, s) {
        if (!s) return;
        const q = s.query || {};
        state.search = q.search || '';
        state.source_type = q.source_type || '';
        state.category_id = q.category_id ? String(q.category_id) : '';
        state.tags = (q.tags || '').split(',').map(s => s.trim()).filter(Boolean);
        state.since = q.since || '';
        state.until = q.until || '';
        FACET_KEYS.forEach(k => { state[k] = q[k] || ''; });
        state.page = 1;
        selected.clear(); // T4.5: applying a saved search also changes the filter
        // reflect into controls
        const si = ctx.mount.querySelector('#rcLibSearch'); if (si) si.value = state.search;
        const cs = ctx.mount.querySelector('#rcLibCat'); if (cs) cs.value = state.category_id;
        const ts = ctx.mount.querySelector('#rcLibTagsWrap select');
        if (ts) { Array.from(ts.options).forEach(o => { o.selected = state.tags.includes(o.value); }); UI.syncTagPicker(ts); }
        const se = ctx.mount.querySelector('#rcLibSince'); if (se) se.value = state.since;
        const ue = ctx.mount.querySelector('#rcLibUntil'); if (ue) ue.value = state.until;
        ctx.mount.querySelectorAll('#rcLibSources .rc-chip').forEach(c => c.classList.toggle('is-active', c.dataset.src === state.source_type));
        renderFacets(ctx);
        sync(); load(ctx);
        R.api.savedSearchUse(s.id).catch(() => {});
    }
    async function doSaveSearch(ctx) {
        const q = curQuery();
        if (!Object.keys(q).length) { UI.toast(T('library.lib.saveFirst'), 'info'); return; }
        const name = await UI.promptModal({
            title: T('library.lib.saveModalTitle'),
            label: T('library.lib.saveModalLabel'),
            defaultValue: queryDesc(q),
            confirmLabel: T('library.lib.save'),
            required: true,
        });
        if (!name) return;
        try { await R.api.savedSearchCreate(name, q); UI.toast(T('library.lib.searchSaved'), 'success'); loadSaved(ctx); }
        catch (err) { UI.toast(err && err.message || T('library.lib.saveFail'), 'error'); }
    }

    function sync() {
        const p = new URLSearchParams();
        if (state.search) p.set('search', state.search);
        if (state.source_type) p.set('source_type', state.source_type);
        if (state.category_id) p.set('category_id', state.category_id);
        if (state.tags.length) p.set('tags', state.tags.join(','));
        if (state.since) p.set('since', state.since);
        if (state.until) p.set('until', state.until);
        FACET_KEYS.forEach(k => { if (state[k]) p.set(k, state[k]); });
        if (state.page > 1) p.set('page', state.page);
        const qs = p.toString();
        R.router.replace('/library' + (qs ? '?' + qs : ''));
    }

    // A shared set of filter parameters for load() and selectAllFiltered() —
    // one list of fields, so a new axis is not forgotten in one of the two places.
    function filterParams() {
        return {
            search: state.search || undefined,
            source_type: state.source_type || undefined,
            category_id: state.category_id || undefined,
            tags: state.tags.length ? state.tags.join(',') : undefined,
            since: state.since || undefined,
            until: state.until || undefined,
            tg_sender: state.tg_sender.length >= 2 ? state.tg_sender : undefined,
            tg_chat: state.tg_chat.length >= 2 ? state.tg_chat : undefined,
            yt_author: state.yt_author.length >= 2 ? state.yt_author : undefined,
        };
    }

    // quiet = the archive changed under the open page (refresh()): no skeleton, and the rows
    // are repainted only when the answer or the category names differ from what is shown.
    async function load(ctx, quiet) {
        if (!listEl) return;
        const pagerEl = ctx.mount.querySelector('#rcLibPager');
        if (!quiet) {
            loadPending(ctx);
            listEl.innerHTML = UI.skeletonList(7);
            pagerEl.innerHTML = '';
        }
        try {
            const data = await R.api.history(Object.assign({ page: state.page, per_page: PER_PAGE }, filterParams()));
            if (!ctx.isCurrent() || !listEl) return;
            const key = JSON.stringify([data, (R.state.categories || {}).list || []]);
            if (quiet && (key === lastKey || selecting)) return;
            lastKey = key;
            curRows = data.transcriptions || [];
            lastData = data;
            renderRows(ctx);
        } catch (err) {
            if (!ctx.isCurrent() || !listEl) return;
            if (quiet) { console.warn('[library] refresh failed:', err && err.message); return; }
            listEl.innerHTML = UI.error(err && err.message);
        }
    }

    // Saved calls that are not records yet. A call becomes a Library record only when its
    // transcript is written, which took up to 80 min on 2026-12-09: until then the owner found it
    // nowhere here and thought it lost. Shown on the unfiltered first page of All / Recording.
    const PENDING_DAYS = 3, PENDING_POLL_MS = 5000;
    let pendingTimer = null, pendingIds = new Set();
    function stopPending() {
        if (pendingTimer) { clearInterval(pendingTimer); pendingTimer = null; }
    }
    function pendingWanted() {
        return state && (state.source_type === '' || state.source_type === 'recording')
            && !state.search && state.page === 1 && !state.category_id && !state.tags.length
            && !state.since && !state.until;
    }
    async function loadPending(ctx) {
        const box = ctx.mount.querySelector('#rcLibPending');
        if (!box) return;
        const clear = () => { box.hidden = true; box.innerHTML = ''; pendingIds = new Set(); stopPending(); };
        if (!pendingWanted()) { clear(); return; }
        let rows, active;
        try {
            const [d, a] = await Promise.all([
                R.api.audioDownloads({ source_type: 'recording', transcribed: '0', per_page: 50 }),
                R.api.transcribeActive(),
            ]);
            rows = d.downloads || []; active = a.active || [];
        } catch (err) {
            console.warn('[library] pending recordings not loaded:', err && err.message);
            return;
        }
        if (!ctx.isCurrent()) { stopPending(); return; }
        if (!pendingWanted()) { clear(); return; }
        const byId = new Map(active.map(e => [Number(e.audio_download_id), e]));
        const fresh = Date.now() - PENDING_DAYS * 86400000;
        const shown = rows.filter(d => byId.has(Number(d.id))
            || Date.parse(String(d.created_at || '').replace(' ', 'T') + 'Z') >= fresh);
        const nowIds = new Set(shown.map(d => Number(d.id)));
        // One left the block: its transcript is written, so it is a Library record now.
        let done = false;
        pendingIds.forEach(id => { if (!nowIds.has(id)) done = true; });
        if (!shown.length) { clear(); if (done) load(ctx, true); return; }
        pendingIds = nowIds;
        if (done) load(ctx, true);
        box.hidden = false;
        box.innerHTML = `<div class="rc-pending">
            <div class="rc-pending__head rc-mono">${U.esc(T('library.lib.pending.title'))}</div>
            ${shown.map(d => {
                const e = byId.get(Number(d.id));
                const status = e
                    ? `<i class="fa-solid fa-spinner fa-spin"></i> ${U.esc(T({ diarizing: 'library.aud.stage.diarizing', loading_model: 'library.aud.stage.loadingModel', waiting_gpu: 'library.aud.stage.waitingGpu' }[e.stage] || 'library.aud.stage.transcribing'))}`
                    : `<i class="fa-regular fa-clock"></i> ${U.esc(T('library.aud.noTranscriptBadge'))}`;
                return `<a class="rc-pending__row" href="/audio?source_type=recording&transcribed=0">
                    <i class="fa-solid fa-microphone" aria-hidden="true"></i>
                    <span class="rc-pending__name">${U.esc(d.title || T('library.lib.pending.untitled'))}</span>
                    <span class="rc-pending__status rc-mono">${status}</span></a>`;
            }).join('')}
            <div class="rc-pending__hint">${U.esc(T('library.lib.pending.hint'))}</div></div>`;
        if (!pendingTimer) pendingTimer = setInterval(() => {
            if (!ctx.isCurrent()) { stopPending(); return; }
            loadPending(ctx);
        }, PENDING_POLL_MS);
    }

    // The archive changed (shell data watch). Selection mode is left alone: a redraw could
    // move rows from under the owner's ticks.
    async function refresh() {
        const ctx = curCtx;
        if (!ctx || !ctx.isCurrent() || !listEl || selecting) return;
        cats = R.state.categories || await UI.loadCategories();
        const catSel = ctx.mount.querySelector('#rcLibCat');
        if (catSel && document.activeElement !== catSel) {
            catSel.innerHTML = UI.catOptions(state.category_id, { first: 'all' });
            catSel.value = state.category_id;
        }
        await load(ctx, true);
    }

    function renderRows(ctx) {
        if (!listEl) return;
        listEl.classList.toggle('is-selecting', selecting);
        const pagerEl = ctx.mount.querySelector('#rcLibPager');
        renderSelectBar(ctx);
        if (!curRows.length) {
            const explain = filterExplain(state, cats);
            listEl.innerHTML = UI.empty(T('library.lib.empty.title'),
                explain ||
                (state.search || state.source_type || state.tg_sender || state.tg_chat || state.yt_author
                    ? T('library.lib.empty.change')
                    : T('library.lib.empty.archive')), 'fa-box-open');
            if (pagerEl) pagerEl.innerHTML = '';
            return;
        }
        listEl.innerHTML = curRows.map(rowHTML).join('');
        listEl.querySelectorAll('.rc-rec').forEach(el => {
            el.addEventListener('click', (e) => {
                // An external link (e.g. «відкрити у Telegram») must not also
                // open the transcript page beneath it.
                if (e.target.closest('.rc-rec__ext')) return;
                if (selecting) toggleRow(ctx, el);
                else R.router.navigate(el.dataset.href);
            });
        });
        listEl.querySelectorAll('[data-act="delete"]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const id = parseInt(btn.dataset.id, 10);
                const row = curRows.find(r => r.id === id);
                doSingleDelete(ctx, id, row && row.source_name, btn);
            });
        });
        const openMeta = async (id, autoSuggest) => {
            const row = curRows.find(r => r.id === id);
            if (!row) return;
            const res = await UI.editMetaModal({
                title: row.title || '',
                description: row.description || '',
                suggest: () => R.api.suggestMeta(id),
                autoSuggest,
                save: async (values) => {
                    const r = await R.api.updateRecord(id, values);
                    Object.assign(row, r.record || {});
                },
            });
            if (!res) return;
            renderRows(ctx);
            UI.toast(T('library.lib.savedOk'), 'success');
        };
        listEl.querySelectorAll('[data-act="edit"]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                openMeta(parseInt(btn.dataset.id, 10), false);
            });
        });
        listEl.querySelectorAll('[data-act="suggest"]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                openMeta(parseInt(btn.dataset.id, 10), true);
            });
        });
        listEl.querySelectorAll('[data-act="retranscribe"]').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                doRetranscribe(ctx, parseInt(btn.dataset.id, 10));
            });
        });
        // Comments: counters in one request AFTER the rows render. We do not block
        // the list — a card without a badge stays fully functional, and the badge
        // arrives separately (the counters are not worth delaying the whole Library).
        if (R.comments && !selecting) {
            R.comments.decorate('transcription',
                curRows.map(r => ({ id: r.id, el: listEl.querySelector(`.rc-rec[data-id="${r.id}"]`) }))
                       .filter(x => x.el),
                { slot: '.rc-rec__acts', position: 'afterbegin' });
        }
        if (pagerEl && lastData) {
            pagerEl.innerHTML = pagerHTML(lastData);
            pagerEl.querySelectorAll('[data-page]').forEach(b =>
                b.addEventListener('click', () => { state.page = parseInt(b.dataset.page, 10); sync(); load(ctx); window.scrollTo(0, 0); }));
        }
        renderBulkBar(ctx);
    }

    // We build the meta row from an array and filter out empties. Hardcoding separators
    // between <span>s is not allowed: Telegram records have neither language nor model, and
    // the row was left with dangling «· ·» (the same bug audio.js does not have).
    function meta(parts) {
        const kept = parts.filter(Boolean);
        return kept.join('<span class="sep">·</span>');
    }

    const DOC_TYPE_LABEL = {
        photo: T('library.lib.docType.photo'), video: T('library.lib.docType.video'),
        voice: T('library.lib.docType.voice'), audio: T('library.lib.docType.audio'),
        sticker: T('library.lib.docType.sticker'), document: T('library.lib.docType.document'),
    };

    // Chat name: its own field, otherwise — from the prefix «[TG] Чат: текст…» that
    // source_name is glued with at ingest.
    function tgChat(t) {
        if (t.tg_chat_title) return t.tg_chat_title;
        const m = /^\[TG\]\s*([^:]+):/.exec(t.source_name || '');
        return m ? m[1].trim() : 'Telegram';
    }

    // Three row forms for three different object types. A shared skeleton
    // (title / meta / body), a different MEANING of each slot:
    //  · telegram — the title is provenance (chat+sender), the body is read;
    //  · call/video — the title is the record name, and it is what is read;
    //  · document — the title is the file name.
    function rowParts(t) {
        const src = t.source_type;
        const dt = DOC_TYPE_LABEL[t.doc_type];
        const tasks = t.open_tasks > 0
            ? `<span class="rc-rec__sig">${T('library.lib.tasks', { count: t.open_tasks })}</span>` : '';
        // «Не збагачено» is an exception (for calls/files it is a minority), so it is
        // a signal "Claude has not parsed it yet", not a decorative badge on everything.
        // A private record (private direction or stop word) is never sent to Claude, so it
        // says why it has no card instead of looking like a failed enrichment.
        const raw = (src !== 'telegram' && !t.enriched_at)
            ? `<span class="rc-rec__warn">${T(t.private ? 'library.lib.notEnrichedPrivate' : 'library.lib.notEnriched')}</span>` : '';
        // A duplicate stays in the list (its own comments/file/tasks), but its text
        // is already represented by the original — and in search the original takes part.
        const dup = t.duplicate_of
            ? `<span class="rc-rec__warn">${T('library.lib.dup', { id: t.duplicate_of })}</span>` : '';

        if (src === 'telegram') {
            return {
                title: t.title ? U.esc(t.title) : `<span class="rc-rec__chat">${U.esc(tgChat(t))}</span>${
                    t.tg_sender ? `<span class="sep">·</span><span class="rc-rec__who">${U.esc(t.tg_sender)}</span>` : ''}`,
                titleClass: 'rc-rec__title rc-rec__title--label',
                meta: meta([UI.srcBadge(src), dt ? `<span>${dt}</span>` : '',
                            `<span>${U.fmtDate(t.created_at)}</span>`, tasks, dup]),
                bodyLead: true,      // body is the main text, not the card's tail
            };
        }
        if (src === 'document') {
            return {
                title: U.esc(t.display_name || t.original_filename || t.source_name || T('library.lib.docFallback', { id: t.id })),
                titleClass: 'rc-rec__title',
                meta: meta([UI.srcBadge(src), dt ? `<span>${dt}</span>` : '',
                            t.page_count ? `<span>${T('library.lib.pages', { count: t.page_count })}</span>` : '',
                            tasks, raw, dup, `<span>${U.fmtDate(t.created_at)}</span>`]),
            };
        }
        const dur = t.youtube_duration;
        return {
            title: U.esc(t.display_name || t.source_name || T('library.lib.recFallback', { id: t.id })),
            titleClass: 'rc-rec__title',
            meta: meta([
                UI.srcBadge(src),
                dur ? `<span class="rc-rec__sig">${U.fmtDuration(dur)}</span>` : '',
                t.speaker_count > 0 ? `<span>${T('library.lib.speakers', { count: t.speaker_count })}</span>` : '',
                tasks, raw, dup,
                t.youtube_author ? `<span>${U.esc(t.youtube_author)}</span>` : '',
                `<span>${U.fmtDate(t.created_at)}</span>`,
            ]),
        };
    }

    // Read-only tag chips of the row (without «×» — a tag can be removed only on the
    // record page). Own markup, not UI.tagChip: here the row is built as
    // an HTML string (map+join into the list), not as a live DOM node.
    function rowTags(t) {
        const tags = t.tags || [];
        if (!tags.length) return '';
        return `<div class="rc-tags" style="margin-top:6px">${tags.map(tg =>
            `<span class="rc-tag"${tg.color ? ` style="border-color:${U.esc(tg.color)}"` : ''}>${U.esc(tg.name)}</span>`
        ).join('')}</div>`;
    }

    function rowHTML(t) {
        const href = '/transcript/' + U.slug(t.id, t.display_name || t.source_name);
        const p = rowParts(t);
        const rail = t.youtube_thumbnail
            ? `<img class="rc-rec__thumb" src="${U.esc(t.youtube_thumbnail)}" alt="" loading="lazy">`
            : `<i class="rc-rec__glyph ${U.SRC_ICON[t.source_type] || 'fa-solid fa-file'}" aria-hidden="true"></i>`;
        const preview = U.esc(t.transcript_preview || '')
            .replace(/«MARK»/g, '<mark>').replace(/«\/MARK»/g, '</mark>');
        // We hide the category when a filter on it is already active — then the chip is
        // the same on all rows and carries no information.
        const cat = state && state.category_id ? '' : UI.catChip(t.category_id);
        const tgLink = !selecting && t.tg_link
            ? `<a class="rc-iconbtn rc-rec__ext" href="${U.esc(t.tg_link)}" target="_blank" rel="noopener"
                  title="${U.esc(T('library.lib.openTg'))}" aria-label="${U.esc(T('library.lib.openTg'))}"><i class="fa-solid fa-arrow-up-right-from-square"></i></a>` : '';
        const check = selecting ? `<span class="rc-rec__check"><input type="checkbox" ${selected.has(t.id) ? 'checked' : ''} tabindex="-1"></span>` : '';
        const edit = !selecting ? `<button class="rc-iconbtn rc-rec__edit" data-act="edit" data-id="${t.id}" title="${U.esc(T('library.lib.editMeta'))}" aria-label="${U.esc(T('library.lib.editMeta'))}"><i class="fa-solid fa-pen"></i></button>` : '';
        // A record without its own title — a prominent button: the local model proposes variants.
        const name = !selecting && UI.isUnnamedRecording(t)
            ? `<button class="rc-btn rc-btn--sm rc-rec__name" data-act="suggest" data-id="${t.id}" title="${U.esc(T('library.lib.suggestTitle'))}"><i class="fa-solid fa-wand-magic-sparkles"></i> ${T('library.lib.suggest')}</button>` : '';
        const del = !selecting ? `<button class="rc-iconbtn rc-rec__del" data-act="delete" data-id="${t.id}" title="${U.esc(T('library.lib.deleteRecord'))}" aria-label="${U.esc(T('library.lib.deleteRecord'))}"><i class="fa-solid fa-trash"></i></button>` : '';
        const rtModel = rtRunning.get(t.id);
        const rt = !selecting && rtModel
            ? `<span class="rc-rec__rt" data-rt="${t.id}"><i class="fa-solid fa-spinner fa-spin"></i> ${U.esc(T('library.rt.running', { model: rtModel }))}</span>`
            : (!selecting && t.has_media === true
                ? `<button class="rc-iconbtn" data-act="retranscribe" data-id="${t.id}" title="${U.esc(T('library.rt.action'))}" aria-label="${U.esc(T('library.rt.action'))}"><i class="fa-solid fa-rotate"></i></button>` : '');
        return `<div class="rc-rec${selecting ? ' is-select' : ''}${selected.has(t.id) ? ' is-checked' : ''}" data-id="${t.id}" data-href="${U.esc(href)}">
            ${check}<span class="rc-rec__rail">${rail}</span>
            <div class="rc-rec__body">
                <div class="${p.titleClass}">${p.title}</div>
                ${p.bodyLead
                    ? (preview ? `<div class="rc-rec__preview rc-rec__preview--lead">${preview}</div>` : '') + `<div class="rc-rec__meta">${p.meta}</div>`
                    : `<div class="rc-rec__meta">${p.meta}</div>` + (preview ? `<div class="rc-rec__preview">${preview}</div>` : '')}
                ${rowTags(t)}
            </div>
            <div class="rc-rec__aside">${cat}<span class="rc-rec__acts">${name}${tgLink}${rt}${edit}${del}</span><span class="rc-rec__id rc-mono">#${t.id}</span></div>
        </div>`;
    }

    // ---- selection mode ----------------------------------------------------
    function toggleSelectMode(ctx) {
        selecting = !selecting;
        if (!selecting) selected.clear();
        const btn = ctx.mount.querySelector('#rcLibSelect');
        if (btn) btn.innerHTML = selecting ? '<i class="fa-solid fa-xmark"></i> ' + T('library.lib.done') : '<i class="fa-solid fa-list-check"></i> ' + T('library.lib.select');
        renderRows(ctx);
    }

    function toggleRow(ctx, el) {
        const id = parseInt(el.dataset.id, 10);
        if (selected.has(id)) selected.delete(id); else selected.add(id);
        el.classList.toggle('is-checked', selected.has(id));
        const chk = el.querySelector('input[type="checkbox"]');
        if (chk) chk.checked = selected.has(id);
        renderBulkBar(ctx);
        renderSelectBar(ctx);
    }

    // T5.5: "select all" header — page-scope (instant, from curRows already
    // in memory) and filter-scope (paginated fetch of every matching id).
    // Always operates within the *current* filter, same as T4.5's
    // clear-on-filter-change — selecting "all N" never reaches outside what's
    // on screen/filtered right now.
    function renderSelectBar(ctx) {
        const bar = ctx.mount.querySelector('#rcLibSelectBar');
        if (!bar) return;
        if (!selecting || !curRows.length) { bar.hidden = true; bar.innerHTML = ''; return; }
        const pageIds = curRows.map(r => r.id);
        const allPageSelected = pageIds.every(id => selected.has(id));
        const total = lastData ? (lastData.total || 0) : pageIds.length;
        bar.hidden = false;
        bar.innerHTML = `
            <label><input type="checkbox" id="rcLibSelAllPage" ${allPageSelected ? 'checked' : ''}> ${T('library.lib.selAllPage', { count: pageIds.length })}</label>
            ${total > pageIds.length ? `<button class="rc-btn rc-btn--ghost rc-btn--sm" id="rcLibSelAllFiltered">${selected.size >= total ? T('library.lib.selectedAll', { total: total }) : T('library.lib.selAllFiltered', { total: total })}</button>` : ''}
            ${selected.size ? `<button class="rc-btn rc-btn--ghost rc-btn--sm" id="rcLibSelClear">${T('library.lib.selClear', { count: selected.size })}</button>` : ''}`;
        const cb = bar.querySelector('#rcLibSelAllPage');
        if (cb) cb.addEventListener('change', () => {
            if (cb.checked) pageIds.forEach(id => selected.add(id));
            else pageIds.forEach(id => selected.delete(id));
            renderRows(ctx);
        });
        const allBtn = bar.querySelector('#rcLibSelAllFiltered');
        if (allBtn) allBtn.addEventListener('click', () => selectAllFiltered(ctx));
        const clearBtn = bar.querySelector('#rcLibSelClear');
        if (clearBtn) clearBtn.addEventListener('click', () => { selected.clear(); renderRows(ctx); });
    }

    async function selectAllFiltered(ctx) {
        if (!lastData) return;
        const total = lastData.total || 0;
        if (total > SELECT_ALL_CAP) {
            UI.toast(T('library.lib.tooMany', { total: total, cap: SELECT_ALL_CAP }), 'error');
            return;
        }
        const btn = ctx.mount.querySelector('#rcLibSelAllFiltered');
        if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> ' + T('library.lib.loading'); }
        try {
            const perPage = 100;
            const pages = Math.max(1, Math.ceil(total / perPage));
            const ids = [];
            for (let p = 1; p <= pages; p++) {
                const d = await R.api.history(Object.assign({ page: p, per_page: perPage }, filterParams()));
                (d.transcriptions || []).forEach(r => ids.push(r.id));
            }
            if (!ctx.isCurrent()) return;
            ids.forEach(id => selected.add(id));
            UI.toast(T('library.lib.selectedFiltered', { count: selected.size }), 'success');
            renderRows(ctx);
        } catch (err) {
            UI.toast((err && err.message) || T('library.lib.selectAllFail'), 'error');
            if (btn) btn.disabled = false;
        }
    }

    function renderBulkBar(ctx) {
        const bar = ctx.mount.querySelector('#rcLibBulk');
        if (!bar) return;
        if (!selecting || selected.size === 0) { bar.hidden = true; bar.innerHTML = ''; return; }
        const catO = UI.catOptions('', { first: 'none' });
        bar.hidden = false;
        bar.innerHTML = `
            <span class="rc-bulkbar__n">${T('library.lib.bulk.n', { count: selected.size })}</span>
            <select class="rc-select rc-select--sm rc-catsel" id="rcBulkCat" data-cat-first="none">${catO}</select>
            <button class="rc-btn rc-btn--primary rc-btn--sm" id="rcBulkApply">${T('library.lib.bulk.apply')}</button>
            <div class="rc-yt__spacer"></div>
            <select class="rc-select rc-select--sm" id="rcBulkFmt">
                <option value="md">Markdown</option>
                <option value="txt">${T('library.lib.bulk.fmtText')}</option>
                <option value="docx">Word</option>
                <option value="json">JSON</option>
            </select>
            <button class="rc-btn rc-btn--sm" id="rcBulkExport"><i class="fa-solid fa-file-export"></i> ${T('library.lib.bulk.export')}</button>
            <button class="rc-btn rc-btn--sm" id="rcBulkDelete"><i class="fa-solid fa-trash"></i> ${T('library.lib.delete')}</button>`;
        bar.querySelector('#rcBulkApply').addEventListener('click', () => doBulkCategory(ctx));
        bar.querySelector('#rcBulkExport').addEventListener('click', () => doBulkExport(ctx));
        bar.querySelector('#rcBulkDelete').addEventListener('click', (e) => doBulkDelete(ctx, e.currentTarget));
    }

    async function doBulkExport(ctx) {
        const ids = [...selected];
        const fmt = (ctx.mount.querySelector('#rcBulkFmt') || {}).value || 'md';
        const btn = ctx.mount.querySelector('#rcBulkExport');
        if (btn) { btn.disabled = true; btn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> ' + T('library.lib.bulk.exporting'); }
        try {
            const res = await R.api.bulkExport(ids, fmt);
            if (!res.ok) { let m = 'HTTP ' + res.status; try { const j = await res.json(); if (j.error) m = j.error; } catch (_) {} throw new Error(m); }
            const blob = await res.blob();
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `recall-export-${ids.length}.${fmt}`;
            document.body.appendChild(a); a.click();
            setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
            UI.toast(T('library.lib.bulk.exported', { count: ids.length, fmt: fmt.toUpperCase() }), 'success');
        } catch (err) { UI.toast(err && err.message || T('library.lib.bulk.exportFail'), 'error'); }
        finally { if (btn) { btn.disabled = false; btn.innerHTML = '<i class="fa-solid fa-file-export"></i> ' + T('library.lib.bulk.export'); } }
    }

    async function doBulkCategory(ctx) {
        const sel = ctx.mount.querySelector('#rcBulkCat');
        const cid = sel && sel.value ? Number(sel.value) : null;
        const ids = [...selected];
        const apply = ctx.mount.querySelector('#rcBulkApply');
        if (apply) apply.disabled = true;
        try {
            const r = await R.api.post('/api/memory/transcriptions/bulk-category', { ids, category_id: cid });
            UI.toast(T(cid ? 'library.lib.bulk.catSet' : 'library.lib.bulk.catUnset', { count: r.updated }), 'success');
            selecting = false; selected.clear();
            const btn = ctx.mount.querySelector('#rcLibSelect');
            if (btn) btn.innerHTML = '<i class="fa-solid fa-list-check"></i> ' + T('library.lib.select');
            load(ctx);
        } catch (err) { UI.toast(err && err.message, 'error'); if (apply) apply.disabled = false; }
    }

    // Re-transcribe: pick an installed model, start the job, poll it until it ends.
    async function doRetranscribe(ctx, id) {
        const row = curRows.find(r => r.id === id);
        if (!row || rtRunning.has(id)) return;
        let models = [];
        try { const d = await R.api.models(); models = (Array.isArray(d) ? d : (d.models || [])).filter(m => m.downloaded === true); }
        catch (_) { models = []; }
        if (!models.length) { UI.toast(T('library.rt.noModels'), 'error'); return; }
        const def = models.some(m => m.name === row.model_used) ? row.model_used : models[0].name;
        const model = await UI.modal({
            title: T('library.rt.title'),
            icon: 'fa-rotate',
            bodyHTML: `<div class="rc-rt-pick"><label class="rc-field__label" for="rcRtModel">${T('library.rt.model')}</label>
                <select class="rc-select" id="rcRtModel">${models.map(m =>
                    `<option value="${U.esc(m.name)}"${m.name === def ? ' selected' : ''}>${U.esc(m.name)}</option>`).join('')}</select></div>`,
            actions: [
                { label: T('library.rt.cancel'), value: null },
                { label: T('library.rt.go'), primary: true, getValue: (ov) => ov.querySelector('#rcRtModel').value },
            ],
        });
        if (!model) return;
        let res;
        try { res = await R.api.retranscribe(id, { model }); }
        catch (err) {
            const code = err && err.body && err.body.error_code;
            UI.toast(RT_ERR[code] ? T(RT_ERR[code]) : T('library.rt.err.generic'), 'error');
            return;
        }
        rtRunning.set(id, model);
        UI.toast(T('library.rt.started', { model }), 'info');
        if (ctx.isCurrent()) renderRows(ctx);
        rtStops.push(R.api.pollJob(res.job_id, (job) => {
            if (job.state !== 'completed' && job.state !== 'failed') return false;
            rtRunning.delete(id);
            if (job.state === 'completed') UI.toast(T('library.rt.done'), 'success');
            else UI.toast(job.error || T('library.rt.failed'), 'error');
            if (ctx.isCurrent()) load(ctx);
            return true;
        }));
    }

    // Single deletion (soft-delete + undo-toast). Optimistically removes
    // the row from the list; if DELETE fails — puts the row back.
    async function doSingleDelete(ctx, id, title, btn) {
        let done = false;
        try {
            await UI.gated(btn, async () => { await R.api.del('/api/history/' + id); done = true; });
        } catch (err) {
            UI.toast((err && err.message) || T('library.lib.del.fail'), 'error');
            return;
        }
        if (!done) return;
        const idx = curRows.findIndex(r => r.id === id);
        if (idx >= 0) curRows.splice(idx, 1);
        selected.delete(id);
        renderRows(ctx);
        if (R.shell && R.shell.loadCounts) R.shell.loadCounts();
        UI.actionToast(T('library.lib.del.done'), T('library.lib.del.undo'), async () => {
            try {
                await R.api.post('/api/history/' + id + '/restore');
                UI.toast(T('library.lib.del.restored'), 'success');
                load(ctx);
                if (R.shell && R.shell.loadCounts) R.shell.loadCounts();
            } catch (e) { UI.toast((e && e.message) || T('library.lib.del.restoreFail'), 'error'); }
        });
    }

    async function doBulkDelete(ctx, gateBtn) {
        const ids = [...selected];
        // Owner's call: bulk delete keeps its own modal first (type-to-confirm from
        // BIG_N), then the request still goes through UI.gated and the Windows dialog.
        const BIG_N = 10; // from this count we require a conscious type-to-confirm
        const needsTypeConfirm = ids.length > BIG_N;
        const ok = await UI.modal({
            title: T('library.lib.bulkDel.title'),
            icon: 'fa-trash',
            bodyHTML: `
                <p>${T('library.lib.bulkDel.body', { count: ids.length })}</p>
                ${needsTypeConfirm ? `
                    <label class="rc-field__label" for="rcBulkDelConfirm">${T('library.lib.bulkDel.type', { count: ids.length })}</label>
                    <input class="rc-input" id="rcBulkDelConfirm" autocomplete="off" placeholder="${ids.length}">
                ` : ''}`,
            actions: [
                { label: T('library.lib.bulkDel.cancel'), value: false },
                {
                    label: T('library.lib.bulkDel.go', { count: ids.length }), value: true, primary: true, danger: true,
                    validate: (ov) => {
                        if (!needsTypeConfirm) return true;
                        const inp = ov.querySelector('#rcBulkDelConfirm');
                        return !!inp && inp.value.trim() === String(ids.length);
                    },
                },
            ],
            autofocus: needsTypeConfirm ? '#rcBulkDelConfirm' : '.rc-btn--primary',
        });
        if (!ok) return;
        try {
            const res = await UI.gated(gateBtn, () => R.api.post('/api/history/bulk_delete', { ids }).then((x) => x || {}));
            if (res === undefined) return;
            UI.toast(T('library.lib.bulkDel.done', { count: ids.length }), 'success');
            selecting = false; selected.clear();
            const btn = ctx.mount.querySelector('#rcLibSelect');
            if (btn) btn.innerHTML = '<i class="fa-solid fa-list-check"></i> ' + T('library.lib.select');
            if (R.shell && R.shell.loadCounts) R.shell.loadCounts();
            load(ctx);
        } catch (err) { UI.toast(err && err.message, 'error'); }
    }

    function pagerHTML(d) {
        const total = d.total_pages || 1, page = d.page || 1;
        if (total <= 1) return `<div class="rc-pager"><span class="rc-pager__info">${T('library.lib.pager.total', { count: d.total || 0, num: R.i18n.num(d.total || 0) })}</span></div>`;
        const prev = page > 1 ? `<button class="rc-btn rc-btn--sm" data-page="${page - 1}"><i class="fa-solid fa-chevron-left"></i></button>` : '';
        const next = page < total ? `<button class="rc-btn rc-btn--sm" data-page="${page + 1}"><i class="fa-solid fa-chevron-right"></i></button>` : '';
        return `<div class="rc-pager">${prev}<span class="rc-pager__info">${T('library.lib.pager.page', { page: R.i18n.num(page), pages: R.i18n.num(total), total: T('library.lib.pager.total', { count: d.total, num: R.i18n.num(d.total) }) })}</span>${next}</div>`;
    }

    R.views.library = { render, refresh, destroy() { stopPending(); pendingIds = new Set(); rtStops.forEach(f => f()); rtStops = []; rtRunning = new Map(); listEl = null; state = null; selecting = false; selected = new Set(); curRows = []; curCtx = null; lastKey = null; } };
})();
