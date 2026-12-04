/* Document screen: page rail | source page with boxes | output tabs (Rendered, Markdown, DocLang,
 * Replay) | Export panel. Live while the document is being processed: the rail updates per page and
 * the page being generated fills in token by token. In a batch every page of the batch is live;
 * the rail chooses which one to watch. */

import { $, $$, api, esc, icon, fmtDuration, fmtDate, plural, statusBadge, modelLabel, confirmDialog, toast, copyText, docUrl } from './util.js';
import * as events from './events.js';
import { PageView, ReplayClock } from './viewer.js';

const TABS = [['rendered', 'Rendered'], ['markdown', 'Markdown'], ['doclang', 'DocLang'], ['replay', 'Replay']];

function panelPref() {
  try { const v = localStorage.getItem('export-panel'); if (v != null) return v === '1'; } catch (_) { /* ignore */ }
  return window.innerWidth >= 1500;
}
function savePanelPref(on) { try { localStorage.setItem('export-panel', on ? '1' : '0'); } catch (_) { /* ignore */ } }

export function mount(view, params) {
  const id = params.id;
  const base = docUrl(id);
  const st = {
    doc: null, page: null, tab: params.tab || 'rendered', res: null, mode: 'none', // none | done | live | batch | pending | failed
    followLive: false, exportOpen: panelPref(), loadSeq: 0, liveAttempt: null,
  };

  view.innerHTML = `
    <div class="docv${st.exportOpen ? ' xp-open' : ''}">
      <div class="doc-head">
        <a class="back icon-btn" href="#/" title="Back to the library" aria-label="Back to the library">${icon('back')}</a>
        <div class="dh-main">
          <h1 id="dh-title">&nbsp;</h1>
          <div class="dh-meta" id="dh-meta"></div>
        </div>
        <div class="dh-job" id="dh-job"></div>
        <button class="btn" id="btn-export" aria-pressed="${st.exportOpen}">${icon('export')}<span>Export</span></button>
      </div>
      <div class="doc-body">
        <nav class="rail" id="rail" aria-label="Pages"></nav>
        <section class="pane page-pane">
          <div class="pane-bar">
            <div class="pane-title" id="pg-title">&nbsp;</div>
            <div class="bar-group">
              <label class="toggle" title="Show the type label on every box"><input type="checkbox" id="opt-labels"><span>Labels</span></label>
              <div class="zoom">
                <button class="icon-btn sm" id="zoom-out" title="Zoom out" aria-label="Zoom out">${icon('minus')}</button>
                <button class="zoom-val" id="zoom-val" title="Toggle fit width / fit page">Fit width</button>
                <button class="icon-btn sm" id="zoom-in" title="Zoom in" aria-label="Zoom in">${icon('plus')}</button>
              </div>
            </div>
          </div>
          <div class="page-scroll" id="pg-scroll">
            <div class="page-wrap" id="pg-wrap">
              <img id="pg-img" alt="" draggable="false">
              <svg id="pg-overlay" viewBox="0 0 512 512" preserveAspectRatio="none" aria-hidden="true"></svg>
              <div id="pg-labels" class="labels"></div>
            </div>
          </div>
          <div class="legend" id="pg-legend"></div>
          <div class="tip" id="pg-tip" hidden></div>
        </section>
        <section class="pane out-pane" id="out-pane" data-tab="rendered">
          <div class="pane-bar">
            <nav class="tabs" id="tabs" role="tablist">${TABS.map(([k, l]) => `<button role="tab" data-tab="${k}">${l}</button>`).join('')}</nav>
            <div class="bar-group" id="out-tools"></div>
          </div>
          <div class="out-body">
            <div class="out-msg" id="out-msg" hidden></div>
            <div class="scroll doc-scroll" id="doc-scroll"><article class="doc" id="pv-doc"></article></div>
            <div class="scroll stream-scroll" id="stream-scroll"><div class="stream" id="pv-stream"></div></div>
            <div class="scroll md-scroll" id="md-scroll"><pre class="md" id="md"></pre></div>
          </div>
          <div class="transport" id="transport">
            <div class="tp-buttons">
              <button class="icon-btn sm" id="tp-restart" title="Restart (Home)" aria-label="Restart">${icon('restart')}</button>
              <button class="icon-btn sm" id="tp-prev" title="Previous element (←)" aria-label="Previous element">${icon('prev')}</button>
              <button class="icon-btn play" id="tp-play" title="Play / pause (Space)" aria-label="Play or pause">${icon('play', 'i-play')}${icon('pause', 'i-pause')}</button>
              <button class="icon-btn sm" id="tp-next" title="Next element (→)" aria-label="Next element">${icon('next')}</button>
            </div>
            <div class="scrub"><div class="scrub-ticks" id="tp-ticks"></div><div class="scrub-fill" id="tp-fill"></div>
              <input type="range" id="tp-range" min="0" max="0" value="0" step="1" aria-label="Timeline position (tokens)"></div>
            <select id="tp-speed" class="input sm" title="Playback speed">
              <option value="1">1×</option><option value="2">2×</option><option value="4" selected>4×</option><option value="8">8×</option><option value="16">16×</option>
            </select>
            <div class="tp-stats"><span id="tp-tok">0 / 0</span><span id="tp-time">0.0 s</span><span id="tp-rate"></span></div>
          </div>
        </section>
        <aside class="export-panel" id="xp" aria-label="Export"></aside>
      </div>
    </div>`;

  const root = $('.docv', view);
  const pv = new PageView({
    scroll: $('#pg-scroll', view), wrap: $('#pg-wrap', view), img: $('#pg-img', view), overlay: $('#pg-overlay', view),
    labels: $('#pg-labels', view), legend: $('#pg-legend', view), tip: $('#pg-tip', view),
    stream: $('#pv-stream', view), doc: $('#pv-doc', view), streamScroll: $('#stream-scroll', view), docScroll: $('#doc-scroll', view),
  }, { onZoom: (t) => { $('#zoom-val', view).textContent = t; }, onRender: () => updateTransport() });
  const clock = new ReplayClock(pv, () => updateTransport());

  /* ---------------------------------------------------------------- loading */
  // `reshow`: show the selected page again from the fresh metadata (after a reconnect). Without it the
  // page is shown again only when what is on screen no longer matches the document (see staleView).
  async function loadDoc(selectPage = true, { reshow = false } = {}) {
    let doc;
    try { doc = await api(base); } catch (e) {
      const gone = e.message === 'document not found';
      // a refresh that fails for another reason keeps what is on screen; the next event retries
      if (st.doc && !gone) { toast(`Could not refresh this document: ${e.message}`, 'err'); return; }
      st.doc = null;
      showLoadError(gone ? 'This document is not in the library (it may have been deleted).' : e.message);
      return;
    }
    hideLoadError();
    st.doc = doc;
    if (doc.job) events.upsertJob(doc.job);
    renderHead();
    renderRail();
    renderExport();
    if (selectPage) {
      const want = +params.page;
      const pages = doc.pages.map((p) => p.n);
      const job = events.jobForDoc(id);
      const live = job?.state === 'running' ? (job.live_page || job.progress?.current?.[0]) : null;
      const first = pages.includes(want) ? want : live || (doc.pages.find((p) => p.status === 'done') || doc.pages[0])?.n;
      if (first) await showPage(first);
    } else if (st.page != null && (reshow || staleView())) {
      const follow = st.followLive;
      const job = events.jobForDoc(id);
      const live = job?.state === 'running' ? (job.live_page || job.progress?.current?.[0]) : null;
      // while following the run, go on to the page it is on now (it may have moved on meanwhile);
      // in a batch, stay on the watched page while it is still generating
      await showPage(follow && live && !pageRunning(st.page) ? live : st.page, { force: true });
    }
  }

  // The page on screen no longer matches the document: a result is shown for a page a re-run has
  // reset, a page is shown as waiting or generating although it has finished, or as generating
  // although no job is running it any more (the job was cancelled or failed mid-page).
  function staleView() {
    const info = pageInfo(st.page);
    if (!info) return false;
    const shown = st.mode === 'done' || st.mode === 'failed';
    if (info.status === 'pending' ? shown : !shown) return true;
    if (st.mode !== 'live' && st.mode !== 'batch') return false;
    const job = events.jobForDoc(id);
    return !(job?.state === 'running' && (job.progress?.current || []).includes(st.page));
  }

  // Instead of the screen's panes, keeping them in the page so a later successful load can show them again.
  function showLoadError(msg) {
    let n = $('#doc-err', view);
    if (!n) { n = document.createElement('div'); n.id = 'doc-err'; n.className = 'notice err center'; $('.doc-body', view).prepend(n); }
    n.innerHTML = `${esc(msg)} <a href="#/">Back to the library</a>`;
    root.classList.add('load-failed');
  }
  function hideLoadError() { $('#doc-err', view)?.remove(); root.classList.remove('load-failed'); }

  const pageInfo = (n) => st.doc?.pages.find((p) => p.n === n);

  async function showPage(n, { force = false } = {}) {
    if (!st.doc) return;
    if (st.page === n && !force) return;
    const seq = ++st.loadSeq;
    clock.pause();
    // another page: drop the previous page's boxes and text now, not when this page's data arrives
    if (st.page !== n) { pv.clear(); st.mode = 'none'; }
    st.page = n;
    st.res = null;
    updateUrl();
    markRail();
    const info = pageInfo(n);
    const job = events.jobForDoc(id);
    const running = job?.state === 'running' && (job.progress?.current || []).includes(n);
    pv.setImage({ src: `${base}/pages/${n}/image`, width: 0, height: 0 });
    renderPageTitle();
    if (info?.status === 'done' || info?.status === 'failed') {
      let res;
      try { res = await api(`${base}/pages/${n}`); } catch (e) {
        if (seq !== st.loadSeq) return;
        st.mode = 'none';
        pv.clear();
        pv.setImage({ src: `${base}/pages/${n}/image`, width: 0, height: 0 });
        showMsg(`<p>Could not load this page: ${esc(e.message)}</p>`);
        syncTabs();
        renderPageTitle();
        return;
      }
      if (seq !== st.loadSeq) return;
      st.res = res;
      st.followLive = false;
      if (res.status === 'done' && res.view) {
        st.mode = 'done';
        pv.caret = false; pv.followMode = false;
        pv.load({ image: { src: `${base}/pages/${n}/image`, width: res.image.width, height: res.image.height }, tokens: res.view.tokens, elements: res.view.elements });
        $('#md', view).textContent = res.markdown ?? '';
        hideMsg();
      } else {
        st.mode = 'failed';
        pv.clear();
        pv.setImage({ src: `${base}/pages/${n}/image`, width: res.image?.width || 0, height: res.image?.height || 0 });
        showMsg(`<div class="msg-icon err">${icon('warn')}</div><h3>This page failed</h3><pre class="err-pre">${esc((res.error || 'unknown error').split('\n').slice(0, 6).join('\n'))}</pre>
          <div class="msg-actions">${job ? '' : `<button class="btn primary" data-act="retry-page">${icon('rerun')}<span>Retry this page</span></button>`}</div>`);
      }
    } else if (running && ((job.progress?.batch_size || 1) === 1 || job.live_page === n || (job.live_pages || []).includes(n))) {
      await startLive(n, seq);
    } else if (running) {
      st.mode = 'batch';
      pv.clear();
      pv.setImage({ src: `${base}/pages/${n}/image`, width: 0, height: 0 });
      showMsg(batchMsg(job));
    } else {
      st.mode = 'pending';
      pv.clear();
      pv.setImage({ src: `${base}/pages/${n}/image`, width: 0, height: 0 });
      const queued = job ? (job.state === 'queued' ? 'This document is waiting in the queue.' : 'This page is waiting for its turn in the current run.') : 'This page has not been processed yet.';
      showMsg(`<div class="msg-icon">${icon('file')}</div><h3>Not processed yet</h3><p>${queued}</p>
        ${job ? '' : `<div class="msg-actions"><button class="btn primary" data-act="resume">${icon('ingest')}<span>Run pending pages</span></button></div>`}`);
    }
    syncTabs();
    renderPageTitle();
    renderExportPage();
  }

  async function startLive(n, seq) {
    let snap;
    try { snap = await api(`${base}/live?page=${n}`); } catch (_) { snap = { page: null }; }
    if (seq !== st.loadSeq) return;
    // leave Replay/Markdown first: leaving Replay turns the caret and following off
    if (st.tab === 'markdown' || st.tab === 'replay') { setTab('rendered', false); updateUrl(); }
    st.mode = 'live';
    st.followLive = true;
    st.liveAttempt = snap.page === n ? snap.attempt : null;
    pv.caret = true; pv.followMode = true;
    const tokens = snap.page === n ? snap.tokens : { text: [], special: [], kind: [], el: [], ms: [] };
    pv.load({ image: { src: `${base}/pages/${n}/image`, width: 0, height: 0 }, tokens, elements: snap.page === n ? snap.elements : [], live: true });
    $('#md', view).textContent = '';
    hideMsg();
  }

  function batchMsg(job) {
    const p = job.progress || {};
    const toks = p.tokens != null ? `${p.tokens.toLocaleString()} tokens so far` : '';
    return `<div class="msg-icon spin">${icon('rerun')}</div><h3>Generating in a batch of ${p.batch_size}</h3>
      <p>Pages ${esc((p.current || []).join(', '))} run together.${toks ? ` ${toks}.` : ''}</p>
      <p class="muted">The text appears here as soon as the model starts writing this page.</p>`;
  }

  function showMsg(html) {
    const m = $('#out-msg', view);
    m.innerHTML = `<div class="msg-inner">${html}</div>`;
    m.hidden = false;
    $('#out-pane', view).classList.add('has-msg');
  }
  function hideMsg() { $('#out-msg', view).hidden = true; $('#out-pane', view).classList.remove('has-msg'); }

  /* ---------------------------------------------------------------- head */
  function renderHead() {
    const d = st.doc, s = d.stats || {};
    $('#dh-title', view).textContent = d.title;
    $('#dh-title', view).title = `${d.title}\n${d.source.filename}`;
    document.title = `${d.title} · Docling OCR`;
    const job = events.jobForDoc(id);
    const status = job ? (job.state === 'running' ? 'running' : 'queued') : d.status;
    const sel = d.source.page_count > d.page_count ? ` of ${d.source.page_count}` : '';
    $('#dh-meta', view).innerHTML = [
      statusBadge(status),
      `<span>${plural(d.page_count, 'page')}${sel}</span>`,
      `<span class="chip">${modelLabel(d.model.alias)}</span>`,
      d.prompt !== '<doclang>' ? `<span class="chip mono" title="Prompt">${esc(d.prompt)}</span>` : '',
      d.record_timeline ? '<span class="chip" title="Per-token timeline recorded">Timeline</span>' : '',
      s.pages_failed ? `<span class="chip warn">${s.pages_failed} failed</span>` : '',
      s.pages_truncated ? `<span class="chip warn" title="Stopped at the token limit">${s.pages_truncated} truncated</span>` : '',
      `<span class="muted">${esc(d.source.filename)} · ${fmtDate(d.created)}</span>`,
    ].filter(Boolean).join('');
    renderJob();
  }

  function renderJob() {
    const box = $('#dh-job', view);
    const job = events.jobForDoc(id);
    if (!job) { box.innerHTML = ''; box.hidden = true; delete box.dataset.job; return; }
    box.hidden = false;
    const p = job.progress || {};
    const pct = p.total ? Math.round(p.done / p.total * 100) : 0;
    let line;
    if (job.state === 'queued') line = `Queued · position ${events.queuePosition(job) || '?'}`;
    else if (p.phase === 'loading model') line = `Loading ${modelLabel(job.model_alias)}…`;
    else if (p.phase === 'exporting') line = 'Building exports…';
    else if (p.phase === 'cancelling') line = 'Cancelling…';
    else if (p.total != null) line = `${p.done}/${p.total} pages${p.tok_s ? ` · ${Math.round(p.tok_s)} tok/s` : ''}${p.eta_s != null && p.done < p.total ? ` · ${fmtDuration(p.eta_s)} left` : ''}`;
    else line = 'Starting…';
    // Build once per job, then patch. Progress arrives ~8 times a second; rebuilding would swap the
    // Cancel button out between mousedown and mouseup, and the click would never fire.
    if (box.dataset.job !== job.id) {
      box.dataset.job = job.id;
      box.innerHTML = `<div class="dj-text"><span></span><div class="progress"><i></i></div></div>
        <button class="btn sm" id="dj-cancel">${icon('x')}<span>Cancel</span></button>`;
      const jobId = job.id;
      $('#dj-cancel', box).onclick = async () => {
        try { events.upsertJob((await api(`/api/jobs/${jobId}/cancel`, { method: 'POST' })).job); renderJob(); } catch (e) { toast(e.message, 'err'); }
      };
    }
    $('.dj-text span', box).textContent = line;
    $('.progress', box).classList.toggle('waiting', job.state === 'queued');
    $('.progress i', box).style.width = `${pct}%`;
    $('#dj-cancel', box).disabled = p.phase === 'cancelling';
  }

  /* ---------------------------------------------------------------- rail */
  function pageRunning(n) {
    const job = events.jobForDoc(id);
    return job?.state === 'running' && (job.progress?.current || []).includes(n);
  }

  function pageState(p) {
    const job = events.jobForDoc(id);
    if (p.status === 'pending' && job?.state === 'running' && (job.progress?.current || []).includes(p.n)) return 'running';
    if (p.status === 'done' && p.truncated) return 'truncated';
    return p.status;
  }

  function renderRail() {
    const rail = $('#rail', view);
    rail.replaceChildren(...st.doc.pages.map((p) => {
      const b = document.createElement('button');
      b.className = `rp st-${pageState(p)}`;
      b.dataset.n = p.n;
      b.title = `Page ${p.n} · ${pageState(p)}`;
      b.innerHTML = `<span class="rp-img"><img loading="lazy" alt="" src="${base}/pages/${p.n}/thumb"></span><span class="rp-n"><i class="sd"></i>${p.n}</span>`;
      b.addEventListener('click', () => { st.followLive = false; showPage(p.n); });
      return b;
    }));
    markRail(true);
  }

  function updateRailItem(n) {
    const b = $(`#rail .rp[data-n="${n}"]`, view), p = pageInfo(n);
    if (!b || !p) return;
    const s = pageState(p);
    b.className = `rp st-${s}${st.page === n ? ' on' : ''}`;
    b.title = `Page ${n} · ${s}`;
    if (p.status !== 'pending') { const img = b.querySelector('img'); if (img && !img.dataset.fresh) { img.dataset.fresh = '1'; img.src = `${base}/pages/${n}/thumb?t=${Date.now()}`; } }
  }

  function markRail(scroll = true) {
    $$('#rail .rp', view).forEach((b) => {
      const on = +b.dataset.n === st.page;
      b.classList.toggle('on', on);
      if (on && scroll) b.scrollIntoView({ block: 'nearest' });
    });
  }

  function renderPageTitle() {
    // no pageInfo check: a run that adds pages can start one before the refreshed document arrives
    const n = st.page;
    if (n == null || !st.doc) return;
    const r = st.res;
    const bits = [`<b>Page ${n}</b><span class="muted"> / ${st.doc.source.page_count}</span>`];
    if (st.mode === 'live') bits.push('<span class="live-dot">generating</span>');
    if (r?.status === 'done') {
      const s = r.stats || {};
      bits.push(`<span class="muted">${s.num_elements} elements · ${(s.num_tokens || 0).toLocaleString()} tokens · ${(s.total_s || 0).toFixed(1)} s</span>`);
      if (r.truncated) bits.push('<span class="chip warn" title="The model hit the token limit; the end of the page may be missing or repeated">truncated</span>');
      if (r.conversion && r.conversion.ok === false) bits.push('<span class="chip warn" title="docling-core could not convert this page; Markdown and HTML exports skip it">conversion failed</span>');
    }
    $('#pg-title', view).innerHTML = bits.join(' ');
  }

  /* ---------------------------------------------------------------- tabs */
  const hasTimeline = () => st.mode === 'done' && st.doc?.timelines?.includes(st.page) && st.res?.view?.timeline;

  function syncTabs() {
    const tl = hasTimeline();
    if (st.tab === 'replay' && !tl) st.tab = 'rendered';
    if (st.tab === 'markdown' && st.mode === 'live') st.tab = 'rendered';
    $$('#tabs button', view).forEach((b) => {
      const k = b.dataset.tab;
      b.hidden = k === 'replay' && !tl;
      b.disabled = k === 'markdown' && st.mode === 'live';
      b.classList.toggle('on', k === st.tab);
    });
    applyTab();
  }

  function applyTab() {
    const pane = $('#out-pane', view);
    pane.dataset.tab = st.tab;
    pane.classList.toggle('live', st.mode === 'live');
    root.classList.toggle('replaying', st.tab === 'replay');
    const tools = $('#out-tools', view);
    tools.innerHTML = '';
    if (st.mode === 'done' && st.tab === 'markdown') {
      tools.innerHTML = `<button class="btn sm ghost" id="copy-page-md">${icon('copy')}<span>Copy page</span></button>`;
      $('#copy-page-md', tools).onclick = (e) => copyText(st.res?.markdown || '', e.currentTarget);
    } else if (st.mode === 'done' && st.tab === 'doclang') {
      tools.innerHTML = `<button class="btn sm ghost" id="copy-page-dl">${icon('copy')}<span>Copy DocLang</span></button>`;
      $('#copy-page-dl', tools).onclick = (e) => copyText(st.res?.doclang || '', e.currentTarget);
    } else if (st.mode === 'live') {
      tools.innerHTML = `<label class="toggle" title="Keep the newest output in view"><input type="checkbox" id="opt-follow" ${pv.followMode ? 'checked' : ''}><span>Follow</span></label>`;
      $('#opt-follow', tools).onchange = (e) => { pv.followMode = e.target.checked; };
    }
    if (st.mode === 'done' && st.res?.conversion?.ok === false && st.tab === 'markdown') {
      $('#md', view).textContent = `docling-core could not convert this page:\n\n${st.res.conversion.error || ''}`;
    }
  }

  function setTab(tab, push = true) {
    if (tab === 'replay' && !hasTimeline()) return;
    const was = st.tab;
    st.tab = tab;
    if (was === 'replay' && tab !== 'replay') { clock.pause(); pv.caret = false; pv.followMode = false; pv.setP(pv.N); }
    syncTabs();
    if (tab === 'replay' && was !== 'replay') {
      pv.caret = true; pv.followMode = true;
      clock.speed = +$('#tp-speed', view).value;
      buildTicks();
      clock.seek(0);
      clock.play();
    }
    if (push) updateUrl();
  }

  /* ---------------------------------------------------------------- replay transport */
  function buildTicks() {
    const frag = document.createDocumentFragment();
    for (const t of pv.ticks()) {
      const i = document.createElement('i');
      i.className = 't-' + t.g;
      i.style.left = `calc(${t.x * 100}% - 1px)`;
      frag.appendChild(i);
    }
    $('#tp-ticks', view).replaceChildren(frag);
  }

  function updateTransport() {
    if (st.tab !== 'replay' || !pv.model) return;
    const N = pv.N, p = pv.p;
    const range = $('#tp-range', view);
    range.max = N; range.value = p;
    $('#tp-fill', view).style.width = N ? `${p / N * 100}%` : '0';
    $('#tp-tok', view).textContent = `${p.toLocaleString()} / ${N.toLocaleString()} tokens`;
    const t = p > 0 ? (pv.model.tokens.ms?.[p - 1] || 0) : 0;
    $('#tp-time', view).textContent = `${(t / 1000).toFixed(1)} / ${(clock.totalMs() / 1000).toFixed(1)} s`;
    const rate = clock.rateAt();
    $('#tp-rate', view).textContent = rate != null ? `${rate} tok/s` : '';
    root.classList.toggle('playing', clock.playing);
  }

  /* ---------------------------------------------------------------- export panel */
  function renderExport() {
    const d = st.doc, ex = d.exports || {}, xp = $('#xp', view);
    const files = ex.files || [];
    const has = (f) => files.includes(f);
    const tables = files.filter((f) => f.startsWith('tables/')), figures = files.filter((f) => f.startsWith('figures/'));
    const job = events.jobForDoc(id);
    const s = d.stats || {};
    const row = (ic, label, sub, file, extra = '') => `
      <div class="xp-row${file && !has(file) ? ' off' : ''}">
        <span class="xp-ic">${icon(ic)}</span>
        <span class="xp-l"><b>${label}</b><small>${sub}</small></span>
        <span class="xp-a">${extra}${file && has(file) ? `<a class="icon-btn sm" href="${base}/exports/${file}?download=1" title="Download ${file}" download>${icon('download')}</a>` : ''}</span>
      </div>`;
    const zipRow = (ic, label, sub, fmt, n) => `
      <div class="xp-row${n ? '' : ' off'}">
        <span class="xp-ic">${icon(ic)}</span>
        <span class="xp-l"><b>${label}</b><small>${sub}</small></span>
        <span class="xp-a">${n ? `<a class="icon-btn sm" href="${base}/exports.zip?formats=${fmt}" title="Download as .zip" download>${icon('download')}</a>` : ''}</span>
      </div>`;
    const built = files.length > 0;
    const pending = s.pages_pending || 0, failed = s.pages_failed || 0;
    const other = d.model.alias === '2b' ? '500m' : '2b';
    xp.innerHTML = `
      <div class="xp-head"><h2>Export</h2><button class="icon-btn sm" id="xp-close" title="Close" aria-label="Close export panel">${icon('x')}</button></div>
      <div class="xp-body">
        ${built ? `
        <a class="btn primary block" href="${base}/exports.zip" download>${icon('zip')}<span>Download all (.zip)</span></a>
        <button class="btn block" id="xp-copy-md">${icon('copy')}<span>Copy Markdown</span></button>
        <div class="xp-list">
          ${row('markdown', 'Markdown', 'document.md', 'document.md')}
          ${row('html', 'HTML', 'document.html', 'document.html', has('document.html') ? `<a class="icon-btn sm" href="${base}/exports/document.html" target="_blank" rel="noopener" title="Open in a new tab">${icon('next')}</a>` : '')}
          ${row('json', 'Docling JSON', 'document.json · DoclingDocument', 'document.json')}
          ${row('doclang', 'DocLang', 'document.doclang · raw model output', 'document.doclang')}
          ${zipRow('table', 'Tables', `${plural(tables.length, 'CSV file')}`, 'tables', tables.length)}
          ${zipRow('figure', 'Figures', `${plural(figures.length, 'PNG crop')}`, 'figures', figures.length)}
        </div>
        <p class="xp-note">${ex.pages_missing?.length ? `${plural(ex.pages_missing.length, 'page')} not included (not done). ` : ''}Built ${fmtDate(ex.built)}${ex.merge && ex.merge.startsWith('fallback') ? ' · per-page fallback merge' : ''}.</p>`
        : `<div class="notice">${ex.error ? `Building exports failed: ${esc(ex.error)}` : s.pages_done ? 'Exports have not been built yet.' : 'Exports appear when the first pages are done.'}</div>`}
        <div class="xp-sec">
          <h3>Folder</h3>
          <div class="path-row"><code title="${esc(d.exports_folder)}">${esc(d.exports_folder)}</code><button class="icon-btn sm" id="xp-copy-path" title="Copy path">${icon('copy')}</button></div>
        </div>
        <div class="xp-sec" id="xp-page"></div>
        <div class="xp-sec">
          <h3>Run again</h3>
          ${job ? '<p class="muted">A job for this document is queued or running.</p>' : `
          <div class="xp-actions">
            ${pending ? `<button class="btn block" data-act="resume">${icon('ingest')}<span>Run ${plural(pending, 'pending page')}</span></button>` : ''}
            ${failed ? `<button class="btn block" data-act="retry">${icon('rerun')}<span>Retry ${plural(failed, 'failed page')}</span></button>` : ''}
            <button class="btn block" data-act="rerun-page">${icon('rerun')}<span>Re-run this page</span></button>
            <button class="btn block" data-act="other-model" data-model="${other}">${icon('chip')}<span>Re-run all with ${modelLabel(other)}</span></button>
            ${s.pages_done ? `<button class="btn block ghost" data-act="rebuild">${icon('rerun')}<span>Rebuild exports</span></button>` : ''}
          </div>`}
        </div>
      </div>`;
    $('#xp-close', xp).onclick = () => toggleExport(false);
    $('#xp-copy-path', xp).onclick = (e) => copyText(d.exports_folder, e.currentTarget);
    $('#xp-copy-md', xp)?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      try { const r = await fetch(`${base}/exports/document.md`); if (!r.ok) throw new Error(r.statusText); await copyText(await r.text(), btn); } catch (err) { toast(`Could not copy: ${err.message}`, 'err'); }
    });
    renderExportPage();
  }

  function renderExportPage() {
    const box = $('#xp-page', view);
    if (!box || !st.doc || st.page == null) return;
    const n = st.page;
    const files = st.doc.exports?.files || [];
    const pre = `p${String(n).padStart(4, '0')}-`;
    const tables = files.filter((f) => f.startsWith(`tables/${pre}`)), figures = files.filter((f) => f.startsWith(`figures/${pre}`));
    const btn = $('[data-act="rerun-page"] span', view);
    if (btn) btn.textContent = `Re-run page ${n}`;
    if (!tables.length && !figures.length) { box.innerHTML = `<h3>On page ${n}</h3><p class="muted">No tables or figures${st.mode === 'done' ? '' : ' yet'}.</p>`; return; }
    box.innerHTML = `<h3>On page ${n}</h3>
      ${tables.map((f, i) => `<div class="xp-row"><span class="xp-ic">${icon('table')}</span><span class="xp-l"><b>Table ${i + 1}</b><small>${esc(f.split('/')[1])}</small></span>
        <span class="xp-a"><a class="icon-btn sm" href="${base}/exports/${f}?download=1" download title="Download CSV">${icon('download')}</a></span></div>`).join('')}
      ${figures.length ? `<div class="fig-grid">${figures.map((f, i) => `<a href="${base}/exports/${f}?download=1" download title="Download ${esc(f.split('/')[1])}"><img loading="lazy" alt="Figure ${i + 1}" src="${base}/exports/${f}"><span>Figure ${i + 1}</span></a>`).join('')}</div>` : ''}`;
  }

  function toggleExport(on = !st.exportOpen) {
    st.exportOpen = on;
    savePanelPref(on);
    root.classList.toggle('xp-open', on);
    $('#btn-export', view).setAttribute('aria-pressed', String(on));
  }

  /* ---------------------------------------------------------------- actions */
  async function run(body, what) {
    try {
      const r = await api(`${base}/run`, { json: body });
      events.upsertJob(r.job);
      toast(`${what}: queued`);
      renderHead(); renderExport();
    } catch (e) { toast(e.message, 'err'); }
  }

  async function action(act, el) {
    const d = st.doc;
    if (act === 'resume') return run({}, 'Run pending pages');
    if (act === 'retry') return run({ retry_failed: true }, 'Retry failed pages');
    if (act === 'retry-page' || act === 'rerun-page') return run({ pages: String(st.page), force: true }, `Re-run page ${st.page}`);
    if (act === 'other-model') {
      const m = el.dataset.model;
      const ok = await confirmDialog({
        title: `Re-run with ${modelLabel(m)}?`,
        body: `All ${plural(d.page_count, 'page')} of <strong>${esc(d.title)}</strong> are processed again with Granite Docling ${modelLabel(m)}. The current results and exports are replaced.`,
        ok: 'Re-run', danger: false,
      });
      if (ok) return run({ model: m, force: true }, `Re-run with ${modelLabel(m)}`);
      return;
    }
    if (act === 'rebuild') {
      try { await api(`${base}/exports`, { method: 'POST' }); toast('Exports rebuilt'); await loadDoc(false); } catch (e) { toast(e.message, 'err'); }
    }
  }

  view.addEventListener('click', (e) => {
    const b = e.target.closest('[data-act]');
    if (b && view.contains(b)) action(b.dataset.act, b);
  });

  /* ---------------------------------------------------------------- navigation */
  function updateUrl() {
    const h = `#/doc/${encodeURIComponent(id)}?page=${st.page}${st.tab !== 'rendered' ? `&tab=${st.tab}` : ''}`;
    if (location.hash !== h) history.replaceState(null, '', h);
  }

  function step(dir) {
    if (!st.doc) return;
    const ns = st.doc.pages.map((p) => p.n);
    const i = ns.indexOf(st.page);
    const j = Math.max(0, Math.min(ns.length - 1, i + dir));
    if (ns[j] !== st.page) { st.followLive = false; showPage(ns[j]); }
  }

  function onKey(e) {
    if (e.target.closest('input, select, textarea, dialog') && e.target.type !== 'range') return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const replay = st.tab === 'replay';
    if (replay && e.key === ' ') { e.preventDefault(); clock.toggle(); }
    else if (replay && e.key === 'ArrowRight') { e.preventDefault(); clock.stepNext(); }
    else if (replay && e.key === 'ArrowLeft') { e.preventDefault(); clock.stepPrev(); }
    else if (replay && e.key === 'Home') { e.preventDefault(); clock.seek(0); }
    else if (replay && e.key === 'End') { e.preventDefault(); clock.seek(pv.N); }
    else if (['ArrowRight', 'PageDown', 'j'].includes(e.key)) { e.preventDefault(); step(1); }
    else if (['ArrowLeft', 'PageUp', 'k'].includes(e.key)) { e.preventDefault(); step(-1); }
    else if (e.key === 'Home' && !replay) { e.preventDefault(); step(-1e9); }
    else if (e.key === 'End' && !replay) { e.preventDefault(); step(1e9); }
  }
  document.addEventListener('keydown', onKey);

  $$('#tabs button', view).forEach((b) => b.addEventListener('click', () => setTab(b.dataset.tab)));
  $('#btn-export', view).addEventListener('click', () => toggleExport());
  $('#opt-labels', view).addEventListener('change', (e) => pv.setLabels(e.target.checked));
  $('#zoom-in', view).addEventListener('click', () => pv.zoomBy(1.25));
  $('#zoom-out', view).addEventListener('click', () => pv.zoomBy(0.8));
  $('#zoom-val', view).addEventListener('click', () => pv.cycleFit());
  $('#tp-play', view).addEventListener('click', () => clock.toggle());
  $('#tp-next', view).addEventListener('click', () => clock.stepNext());
  $('#tp-prev', view).addEventListener('click', () => clock.stepPrev());
  $('#tp-restart', view).addEventListener('click', () => { clock.seek(0); clock.play(); });
  $('#tp-speed', view).addEventListener('change', (e) => { clock.speed = +e.target.value; });
  const range = $('#tp-range', view);
  range.addEventListener('input', () => clock.seek(+range.value));
  range.addEventListener('pointerdown', () => { if (clock.playing) { clock.pause(); range.dataset.resume = '1'; } });
  range.addEventListener('pointerup', () => { if (range.dataset.resume) { delete range.dataset.resume; clock.play(); } });
  const ro = new ResizeObserver(() => pv.applyZoom());
  ro.observe($('#pg-scroll', view));

  /* ---------------------------------------------------------------- live events */
  let reloadTimer = 0;
  let reshowPending = false;
  const reloadSoon = (selectPage = false, reshow = false) => {
    reshowPending ||= reshow;
    clearTimeout(reloadTimer);
    reloadTimer = setTimeout(() => { const r = reshowPending; reshowPending = false; loadDoc(selectPage || !st.doc, { reshow: r }); }, 200);
  };
  const off = events.on((ev) => {
    // (re)connected: events may have been missed, so refresh the document first, then the page
    if (ev.type === 'hello') { reloadSoon(false, true); return; }
    if (ev.doc_id !== id) return;
    const d = st.doc;
    switch (ev.type) {
      case 'doc_deleted':
        toast('This document was deleted'); location.hash = '#/'; break;
      case 'job_queued': case 'job_started':
        if (!d) break;
        renderHead(); d.pages.forEach((p) => updateRailItem(p.n)); renderExport();
        // a queued re-run may have reset pages (force, other model): refresh what they are
        if (ev.type === 'job_queued') reloadSoon(false);
        break;
      case 'job_progress':
        renderJob();
        if (st.mode === 'batch' && ev.job.state === 'running' && (ev.job.progress.current || []).includes(st.page)) showMsg(batchMsg(ev.job));
        else if (st.mode === 'pending' && ev.job.state === 'running' && (ev.job.progress.current || []).includes(st.page)) showPage(st.page, { force: true });
        break;
      case 'doc_started':
        if (d) {
          const sel = new Set(ev.pages);
          d.pages.forEach((p) => { if (sel.has(p.n) && p.status !== 'pending') { p.status = 'pending'; } updateRailItem(p.n); });
          if (st.page != null && staleView()) showPage(st.page, { force: true });
        }
        break;
      case 'page_started':
        if (!d) break;
        updateRailItem(ev.page);
        // follow the run from page to page while the user watches it (in a batch: stay on the page
        // being watched until it is done); otherwise only refresh the page on screen when it started
        if ((st.followLive && !((st.mode === 'live' || st.mode === 'batch') && pageRunning(st.page))) || st.page === ev.page) {
          showPage(ev.page, { force: true });
        }
        break;
      case 'page_tokens':
        // a page generated on its own inside a larger batch run, or the next page of a retry
        if (ev.page !== st.page && st.followLive && ev.start === 0 && !ev.batch) { showPage(ev.page, { force: true }); break; }
        if (st.mode === 'batch' && ev.page === st.page) { showPage(st.page, { force: true }); break; }
        if (st.mode === 'live' && ev.page === st.page) {
          if (st.liveAttempt == null && ev.start === 0) st.liveAttempt = ev.attempt;
          // another attempt at this page (a retry) starts over; a gap means missed tokens
          if (ev.attempt !== st.liveAttempt || pv.append(ev) === false) { showPage(st.page, { force: true }); break; }
          pv.setP(pv.N);
          const s = pv.model.tokens.ms;
          const n = pv.N;
          $('#pg-title .live-dot', view)?.replaceChildren(document.createTextNode(`generating · ${n.toLocaleString()} tokens${s && s[n - 1] ? ` · ${(s[n - 1] / 1000).toFixed(1)} s` : ''}`));
        }
        break;
      case 'page_finished': {
        if (!d) break;
        const p = pageInfo(ev.page);
        if (p) Object.assign(p, { status: ev.status, truncated: ev.truncated, error: ev.error, num_tokens: ev.num_tokens, seconds: ev.seconds });
        updateRailItem(ev.page);
        if (st.page === ev.page) {
          const follow = st.followLive;
          showPage(ev.page, { force: true }).then(() => { st.followLive = follow; });
        }
        break;
      }
      case 'exports_built': case 'exports_failed': case 'job_finished': case 'doc_updated':
        reloadSoon(false);
        break;
      default:
    }
  });

  loadDoc(true);

  return {
    update(p) { if (p.tab && p.tab !== st.tab) setTab(p.tab, false); if (p.page && +p.page !== st.page) showPage(+p.page); },
    onKatex() { if (pv.model) { pv.v.versions.clear(); pv.render(); } },
    unmount() { off(); clock.pause(); ro.disconnect(); clearTimeout(reloadTimer); document.removeEventListener('keydown', onKey); document.title = 'Docling OCR'; },
  };
}
