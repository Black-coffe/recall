/* Recall — "Додати у архів · Файл". Native upload page.

   Drag-drop (or pick) an audio/video file → choose transcription options →
   POST /api/transcribe (source_type=file, background=1) with real upload progress (XHR) →
   poll the transcription job's stage → navigate to the native /transcript page. Video files
   have their audio extracted server-side. Result lands in History.

   Like the YouTube view, this deliberately avoids EventSource live-segments —
   see the recall_sse_connection_gotcha lesson. */
(function () {
    'use strict';
    const R = window.Recall, U = R.util, UI = R.ui;

    const EXT = ['mp3', 'mp4', 'mpeg', 'mpga', 'm4a', 'wav', 'webm', 'ogg', 'flac', 'avi', 'mov', 'mkv', 'wmv'];
    const VIDEO_EXT = ['mp4', 'avi', 'mov', 'mkv', 'wmv', 'webm', 'mpeg'];
    const LANGS = [
        { v: 'uk', l: 'capture.lang.uk' },
        { v: 'en', l: 'capture.lang.en' },
        { v: 'ru', l: 'capture.lang.ru' },
        { v: 'auto', l: 'capture.lang.auto' },
    ];
    const DEFAULT_MODEL = 'large-v3';

    let st = null;        // { file, opts, busy }
    let _models = null;
    // T5.6: bgJob — a background transcription of the uploaded file, started by THIS view
    // (module scope — survives render()/destroy() within the tab).
    // Guard against a duplicate: until it finishes (success or error), a repeated
    // visit to /upload shows a status badge instead of the dropzone.
    let bgJob = null;      // { label }

    async function loadModels() {
        if (_models) return _models;
        try { const d = await R.api.models(); _models = Array.isArray(d) ? d : (d.models || []); }
        catch (_) { _models = []; }
        return _models;
    }

    function bgNoticeHTML(label) {
        return `<div class="rc-note">
            <div class="rc-note__title"><i class="fa-solid fa-cloud-arrow-up"></i> ${U.esc(R.t('capture.common.bgTitle', { label }))}</div>
            <p>${R.t('capture.common.bgText')}</p>
            <div class="rc-note__actions">
                <button class="rc-btn rc-btn--primary" id="rcUpGoHistory">${R.t('capture.common.goHistory')}</button>
            </div>
        </div>`;
    }
    function wireBgNotice(root) {
        if (!root) return;
        const btn = root.querySelector('#rcUpGoHistory');
        if (btn) btn.addEventListener('click', () => R.router.navigate('/library'));
    }

    function isVideo(name) { return VIDEO_EXT.includes((name.split('.').pop() || '').toLowerCase()); }
    function extOk(name) { return EXT.includes((name.split('.').pop() || '').toLowerCase()); }

    // ---- render: dropzone --------------------------------------------------
    async function render(ctx) {
        st = { file: null, opts: null, busy: false };
        ctx.mount.innerHTML = `
            <div class="rc-pagehead">
                <div class="rc-eyebrow"><i class="fa-solid fa-arrow-up-from-bracket"></i> ${R.t('capture.up.eyebrow')}</div>
                <h1 class="rc-pagehead__title">${R.t('capture.up.title')}</h1>
                <p class="rc-pagehead__lede">${R.t('capture.up.lede')}</p>
            </div>
            <div class="rc-drop" id="rcDrop" tabindex="0" role="button" aria-label="${R.t('capture.up.dropAria')}">
                <input type="file" id="rcFile" accept="${EXT.map(e => '.' + e).join(',')},audio/*,video/*" hidden>
                <div class="rc-drop__ico"><i class="fa-solid fa-cloud-arrow-up"></i></div>
                <div class="rc-drop__title">${R.t('capture.up.dropTitle')}</div>
                <div class="rc-drop__hint rc-mono">${EXT.join(' · ')}</div>
            </div>
            <div id="rcUpBody"></div>`;

        const drop = ctx.mount.querySelector('#rcDrop');
        const input = ctx.mount.querySelector('#rcFile');
        const body = ctx.mount.querySelector('#rcUpBody');

        // T5.6: a background transcription from a previous visit is still going — we do not let
        // a second one start until it finishes.
        if (bgJob) {
            drop.hidden = true;
            // The poll loop of that job keeps filling the stage block by its element ids.
            body.innerHTML = bgNoticeHTML(bgJob.label) + runHTML(bgJob.label, bgJob.size || 0);
            wireBgNotice(body);
            if (bgJob.last) showJob(bgJob.last);
            return;
        }

        loadModels();
        drop.addEventListener('click', () => input.click());
        drop.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); } });
        input.addEventListener('change', () => { if (input.files && input.files[0]) onFile(ctx, input.files[0]); });

        drop.addEventListener('dragover', (e) => { e.preventDefault(); drop.classList.add('is-over'); });
        drop.addEventListener('dragleave', () => drop.classList.remove('is-over'));
        drop.addEventListener('drop', (e) => {
            e.preventDefault(); drop.classList.remove('is-over');
            const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
            if (f) onFile(ctx, f);
        });
    }

    // ---- a file was chosen: show card + options ---------------------------
    async function onFile(ctx, file) {
        if (!extOk(file.name)) { UI.toast(R.t('capture.up.badType'), 'error'); return; }
        st.file = file; st.busy = false;
        await renderForm(ctx);
    }

    async function renderForm(ctx) {
        await loadModels();
        const cats = await UI.loadCategories();
        if (!ctx.isCurrent()) return;
        const body = ctx.mount.querySelector('#rcUpBody');
        if (!body || !st.file) return;

        const modelOpts = (_models.length ? _models : [{ name: DEFAULT_MODEL, info: {} }]).map(m => {
            const inf = m.info || {};
            const hint = [inf.size, inf.speed].filter(Boolean).join(', ');
            return `<option value="${U.esc(m.name)}"${m.name === DEFAULT_MODEL ? ' selected' : ''}>${U.esc(m.name)}${hint ? ' — ' + U.esc(hint) : ''}</option>`;
        }).join('');
        const langOpts = LANGS.map(l => `<option value="${l.v}"${l.v === 'uk' ? ' selected' : ''}>${R.t(l.l)}</option>`).join('');
        const catOpts = UI.catOptions('', { first: 'none' });

        const vid = isVideo(st.file.name);
        body.innerHTML = `
            <div class="rc-yt">
                <div class="rc-up__file">
                    <div class="rc-up__fico"><i class="fa-solid ${vid ? 'fa-file-video' : 'fa-file-audio'}"></i></div>
                    <div class="rc-up__fmeta">
                        <div class="rc-up__fname">${U.esc(st.file.name)}</div>
                        <div class="rc-up__fsub rc-mono">${U.fmtBytes(st.file.size)}${vid ? ' · ' + R.t('capture.up.videoNote') : ''}</div>
                    </div>
                    <button class="rc-iconbtn" id="rcUpClear" title="${R.t('capture.up.remove')}"><i class="fa-solid fa-xmark"></i></button>
                </div>
                <div class="rc-yt__settings">
                    <div class="rc-field">
                        <label class="rc-field__label" for="rcUpTitle">${R.t('capture.common.titleOpt')}</label>
                        <input class="rc-input" id="rcUpTitle" autocomplete="off" maxlength="200" placeholder="${U.esc(st.file.name)}">
                    </div>
                    <div class="rc-field">
                        <label class="rc-field__label" for="rcUpDesc">${R.t('capture.common.descOpt')}</label>
                        <textarea class="rc-textarea" id="rcUpDesc" maxlength="4000" placeholder="${R.t('capture.common.descPh')}"></textarea>
                    </div>
                    <div class="rc-field">
                        <label class="rc-field__label" for="rcUpModel">${R.t('capture.common.model')}</label>
                        <select class="rc-select" id="rcUpModel">${modelOpts}</select>
                    </div>
                    <div class="rc-field">
                        <label class="rc-field__label" for="rcUpLang">${R.t('capture.common.language')}</label>
                        <select class="rc-select" id="rcUpLang">${langOpts}</select>
                    </div>
                    <div class="rc-field">
                        <label class="rc-field__label" for="rcUpCat">${R.t('capture.common.category')}</label>
                        <select class="rc-select rc-catsel" id="rcUpCat" data-cat-first="none">${catOpts}</select>
                    </div>
                    <label class="rc-check" for="rcUpDiar">
                        <input type="checkbox" id="rcUpDiar"> <span>${R.t('capture.common.diarize')}</span>
                    </label>
                </div>
                <div class="rc-yt__actions">
                    <button class="rc-btn" id="rcUpBack"><i class="fa-solid fa-arrow-left"></i> ${R.t('capture.up.another')}</button>
                    <div class="rc-yt__spacer"></div>
                    <button class="rc-btn rc-btn--primary" id="rcUpStart"><i class="fa-solid fa-wand-magic-sparkles"></i> ${R.t('capture.common.transcribeSave')}</button>
                </div>
            </div>
            <div id="rcUpRun"></div>`;

        const reset = () => { st.file = null; body.innerHTML = ''; const i = ctx.mount.querySelector('#rcFile'); if (i) i.value = ''; };
        body.querySelector('#rcUpStart').addEventListener('click', () => start(ctx));
        body.querySelector('#rcUpBack').addEventListener('click', reset);
        body.querySelector('#rcUpClear').addEventListener('click', reset);
    }

    function setFormDisabled(ctx, disabled) {
        ctx.mount.querySelectorAll('#rcUpTitle,#rcUpDesc,#rcUpModel,#rcUpLang,#rcUpCat,#rcUpDiar,#rcUpStart,#rcUpBack,#rcUpClear')
            .forEach(e => { e.disabled = disabled; });
    }

    // ---- transcribe: XHR upload, then poll the job -------------------------
    //   The upload goes with background=1: the server answers 202 {job_id} as soon as the file
    //   is saved and transcribes in a job. The page then polls GET /api/jobs/<id> and shows the
    //   real stage — loading the model (models leave the GPU after a short idle, so the first
    //   file after a pause loads it again), waiting for the GPU (whisper runs one pass at a time,
    //   so a file can wait behind a long one), transcribing with %, diarizing, saving. The work does not depend on
    //   this tab: closing it loses nothing, the record lands in History. (Before, the page held
    //   one request open for the whole transcription and showed «Uploading… 100%» throughout;
    //   in Firefox the upload-done event only came with the response.)
    const POLL_MS = 2000;
    const LOW_VRAM_GB = 2;

    function runHTML(label, size) {
        return `<div class="rc-run">
            <div class="rc-run__head"><span class="rc-run__stage" id="rcUpStage">${R.t('capture.up.uploading')}</span><span class="rc-run__pct rc-mono" id="rcUpPct">0%</span></div>
            <div class="rc-progress"><div class="rc-progress__fill" id="rcUpFill"></div></div>
            <div class="rc-run__hint rc-mono" id="rcUpHint">${U.esc(label)} · ${U.fmtBytes(size)}</div>
            <div class="rc-run__hint" id="rcUpNote"></div>
        </div>`;
    }

    // Stage text + hint for a job snapshot (pure — no DOM).
    function describeJob(job) {
        const m = (job && job.meta) || {};
        const pct = typeof m.progress === 'number' ? m.progress : null;
        let stage, hint = '';
        switch (m.stage) {
            case 'loading_model':
                stage = R.t('capture.up.stage.loadingModel');
                hint = m.loading_model ? R.t('capture.up.hint.loadingModel', { name: m.loading_model }) : '';
                break;
            case 'waiting_gpu':
                stage = R.t('capture.up.stage.waitingGpu');
                hint = m.busy_with ? R.t('capture.up.hint.gpuBusyWith', { name: m.busy_with }) : R.t('capture.up.hint.gpuBusy');
                break;
            case 'diarizing': stage = R.t('capture.up.stage.diarizing'); break;
            case 'saving': stage = R.t('capture.up.stage.saving'); break;
            case 'transcribing': stage = R.t('capture.up.stage.transcribing'); break;
            default: stage = R.t('capture.up.stage.queued');
        }
        if (typeof m.vram_free_gb === 'number' && m.vram_free_gb < LOW_VRAM_GB
                && (m.stage === 'transcribing' || m.stage === 'waiting_gpu')) {
            const low = R.t('capture.up.hint.lowVram', { gb: m.vram_free_gb.toFixed(1) });
            hint = hint ? hint + ' ' + low : low;
        }
        const waiting = m.stage === 'waiting_gpu' || m.stage === 'loading_model' || !m.stage || m.stage === 'queued';
        return { stage, hint, pct, waiting };
    }

    function showJob(job) {
        if (bgJob) bgJob.last = job;
        const d = describeJob(job);
        setStage(d.stage);
        setProgress(d.pct, d.waiting);
        const n = document.getElementById('rcUpNote');
        if (n) n.textContent = [d.hint, R.t('capture.up.canClose')].filter(Boolean).join(' ');
    }

    async function pollJob(jobId) {
        // Keeps polling after the view is left: the toast still reports the end.
        for (;;) {
            let job = null;
            try { job = await R.api.jobStatus(jobId); }
            catch (e) {
                if (e && e.status === 404) throw new Error(R.t('capture.up.jobLost'));
                // A restart or a dropped connection: try again on the next tick.
            }
            if (job) {
                if (job.state === 'completed') return job.result || {};
                if (job.state === 'failed' || job.state === 'crashed' || job.state === 'cancelled') {
                    throw new Error(job.error || R.t('capture.common.errorWord'));
                }
                showJob(job);
            }
            await new Promise(r => setTimeout(r, POLL_MS));
        }
    }

    function start(ctx) {
        if (!st || !st.file || st.busy || bgJob) return;
        const o = {
            model: (ctx.mount.querySelector('#rcUpModel') || {}).value || DEFAULT_MODEL,
            language: (ctx.mount.querySelector('#rcUpLang') || {}).value || 'uk',
            category_id: (ctx.mount.querySelector('#rcUpCat') || {}).value || '',
            diarize: !!(ctx.mount.querySelector('#rcUpDiar') || {}).checked,
            title: ((ctx.mount.querySelector('#rcUpTitle') || {}).value || '').trim(),
            description: ((ctx.mount.querySelector('#rcUpDesc') || {}).value || '').trim(),
        };
        st.opts = o; st.busy = true;
        setFormDisabled(ctx, true);

        const label = st.file.name;
        const run = ctx.mount.querySelector('#rcUpRun');
        if (run) run.innerHTML = runHTML(label, st.file.size);

        const fd = new FormData();
        fd.append('source_type', 'file');
        fd.append('background', '1');
        fd.append('audio', st.file);
        fd.append('model', o.model);
        fd.append('language', o.language);
        if (o.diarize) fd.append('diarize', 'true');
        if (o.category_id) fd.append('category_id', o.category_id);
        if (o.title) fd.append('title', o.title);
        if (o.description) fd.append('description', o.description);

        bgJob = { label, size: st.file.size };
        R.api.transcribeUpload(fd, (pct) => {
            setProgress(pct, false);
            if (pct >= 100) setStage(R.t('capture.up.saving'));
        }).then((resp) => {
            if (!resp || !resp.job_id) return resp || {};      // an older server answered in sync
            bgJob.jobId = resp.job_id;
            UI.toast(R.t('capture.up.uploaded', { label }), 'info');
            showJob({ meta: { stage: 'queued' } });
            return pollJob(resp.job_id);
        }).then((result) => {
            bgJob = null;
            UI.toast(R.t('capture.common.done', { label }), 'success');
            if (!ctx.isCurrent()) return;     // saved server-side regardless
            st.busy = false;
            const tid = result && result.transcription_id;
            const name = (result && result.source_name) || label;
            if (tid) R.router.navigate('/transcript/' + U.slug(tid, name));
            else R.router.navigate('/library');
        }).catch((err) => {
            bgJob = null;
            UI.toast(R.t('capture.common.failed', { label, error: (err && err.message) || R.t('capture.common.errorWord') }), 'error');
            if (!ctx.isCurrent()) return;
            fail(ctx, err && err.message);
        });
    }

    function setProgress(pct, indeterminate) {
        const p = document.getElementById('rcUpPct'), f = document.getElementById('rcUpFill');
        if (f) {
            f.classList.toggle('is-indeterminate', !!indeterminate);
            if (!indeterminate && typeof pct === 'number') f.style.width = Math.max(0, Math.min(100, pct)) + '%';
        }
        if (p) p.textContent = indeterminate ? '' : (typeof pct === 'number' ? Math.round(pct) + '%' : '');
    }
    function setStage(t) { const s = document.getElementById('rcUpStage'); if (s && t) s.textContent = t; }
    function setHint(t) { const h = document.getElementById('rcUpHint'); if (h) h.textContent = t || ''; }

    function fail(ctx, msg) {
        st.busy = false;
        setFormDisabled(ctx, false);
        const run = ctx.mount.querySelector('#rcUpRun');
        if (run) {
            run.innerHTML = UI.error(msg || R.t('capture.common.error'))
                + `<div class="rc-yt__retry"><button class="rc-btn" id="rcUpRetry"><i class="fa-solid fa-rotate-right"></i> ${R.t('capture.common.retry')}</button></div>`;
            const retry = run.querySelector('#rcUpRetry');
            if (retry) retry.addEventListener('click', () => start(ctx));
        }
    }

    R.views.upload = { render, destroy() { st = null; }, _describeJob: describeJob };
})();
