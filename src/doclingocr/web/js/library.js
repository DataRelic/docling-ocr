/* Library screen: every document as a card with its first page, status and live progress. */

import { $, $$, api, esc, icon, fmtDate, plural, statusBadge, modelLabel, confirmDialog, toast, docUrl, fmtDuration } from './util.js';
import * as events from './events.js';
import { addFiles } from './ingest.js';

const ATTENTION = new Set(['partial', 'failed', 'cancelled', 'interrupted']);

export function mount(view) {
  const st = { docs: null, q: '', filter: 'all' };
  view.innerHTML = `
    <div class="page-screen lib">
      <div class="screen-head">
        <div class="titles"><h1>Library</h1><p class="sub" id="lib-sub">&nbsp;</p></div>
        <div class="head-actions">
          <label class="search">${icon('search')}<input id="lib-q" type="search" placeholder="Search documents" aria-label="Search documents"></label>
          <div class="seg" id="lib-filter" role="tablist">
            <button data-f="all" class="on">All</button><button data-f="active">In progress</button><button data-f="done">Done</button><button data-f="attention">Needs attention</button>
          </div>
          <a class="btn primary" href="#/ingest">${icon('upload')}<span>Ingest documents</span></a>
        </div>
      </div>
      <div id="lib-body" class="lib-body"></div>
    </div>`;
  const body = $('#lib-body', view);

  async function load() {
    try {
      st.docs = (await api('/api/documents')).documents;
      render();
    } catch (e) {
      body.innerHTML = `<div class="notice err">Could not load the library: ${esc(e.message)}</div>`;
    }
  }

  const effStatus = (d) => {
    const j = events.jobForDoc(d.id);
    return j ? (j.state === 'running' ? 'running' : 'queued') : d.status;
  };

  function matches(d) {
    const q = st.q.trim().toLowerCase();
    if (q && !(`${d.title} ${d.source.filename} ${d.id}`.toLowerCase().includes(q))) return false;
    const s = effStatus(d);
    if (st.filter === 'active') return s === 'running' || s === 'queued';
    if (st.filter === 'done') return s === 'done';
    if (st.filter === 'attention') return ATTENTION.has(s) || (d.stats?.pages_failed || 0) > 0;
    return true;
  }

  function render() {
    if (!st.docs) return;
    const docs = st.docs;
    const pages = docs.reduce((a, d) => a + (d.stats?.pages_done || 0), 0);
    $('#lib-sub', view).textContent = docs.length ? `${plural(docs.length, 'document')} · ${plural(pages, 'page')} converted` : 'No documents yet';
    $('.head-actions .search', view).hidden = !docs.length;
    $('#lib-filter', view).hidden = !docs.length;
    if (!docs.length) { body.replaceChildren(emptyState()); return; }
    const shown = docs.filter(matches);
    if (!shown.length) {
      body.innerHTML = `<div class="empty-small">No documents match${st.q ? ` “${esc(st.q)}”` : ''}. <button class="link" id="lib-clear">Clear filters</button></div>`;
      $('#lib-clear', body).onclick = () => { st.q = ''; $('#lib-q', view).value = ''; setFilter('all'); };
      return;
    }
    const grid = document.createElement('div');
    grid.className = 'doc-grid';
    for (const d of shown) grid.appendChild(card(d));
    body.replaceChildren(grid);
  }

  function card(d) {
    const s = d.stats || {};
    const first = d.pages[0]?.n || 1;
    const a = document.createElement('a');
    a.className = 'doc-card';
    a.href = `#/doc/${encodeURIComponent(d.id)}`;
    a.dataset.id = d.id;
    const prompt = d.prompt !== '<doclang>' ? `<span class="chip mono" title="${esc(d.prompt)}">${esc(d.prompt.replace('<doclang> ', ''))}</span>` : '';
    a.innerHTML = `
      <div class="thumb"><img loading="lazy" alt="" src="${docUrl(d.id)}/pages/${first}/thumb"></div>
      <div class="card-body">
        <div class="card-title" title="${esc(d.title)}">${esc(d.title)}</div>
        <div class="card-meta">${plural(d.page_count, 'page')}${d.source.page_count > d.page_count ? ` of ${d.source.page_count}` : ''} · ${modelLabel(d.model.alias)} · ${fmtDate(d.created)}</div>
        <div class="card-status"></div>
      </div>
      <button class="icon-btn card-del" title="Delete document" aria-label="Delete ${esc(d.title)}">${icon('trash')}</button>`;
    a.querySelector('.card-del').addEventListener('click', (e) => { e.preventDefault(); e.stopPropagation(); remove(d); });
    a.querySelector('img').addEventListener('error', (e) => { e.target.replaceWith(Object.assign(document.createElement('div'), { className: 'thumb-missing', innerHTML: icon('file') })); });
    fillStatus(a, d, prompt);
    return a;
  }

  function fillStatus(a, d, prompt = null) {
    const box = a.querySelector('.card-status');
    if (prompt == null) prompt = box.dataset.prompt || '';
    box.dataset.prompt = prompt;
    const s = d.stats || {};
    const job = events.jobForDoc(d.id);
    const status = effStatus(d);
    let html = `<div class="row">${statusBadge(status)}${prompt}${s.pages_failed ? `<span class="chip warn">${s.pages_failed} failed</span>` : ''}${s.pages_truncated ? `<span class="chip warn" title="Pages that hit the token limit">${s.pages_truncated} truncated</span>` : ''}</div>`;
    if (job) {
      const p = job.progress || {};
      const total = p.total ?? (s.pages_pending ?? d.page_count);
      const done = p.done || 0;
      const pct = total ? Math.round(done / total * 100) : 0;
      const pos = events.queuePosition(job);
      const line = job.state === 'queued' ? `Waiting · position ${pos || '?'} in queue`
        : p.phase === 'loading model' ? 'Loading model…'
          : `${done}/${total} pages${p.tok_s ? ` · ${Math.round(p.tok_s)} tok/s` : ''}${p.eta_s != null && done < total ? ` · ${fmtDuration(p.eta_s)} left` : ''}`;
      html += `<div class="progress${job.state === 'queued' ? ' waiting' : ''}"><i style="width:${pct}%"></i></div><div class="prog-txt">${esc(line)}</div>`;
    } else if (s.pages_done < s.pages_total && s.pages_total) {
      html += `<div class="progress static"><i style="width:${Math.round(s.pages_done / s.pages_total * 100)}%"></i></div><div class="prog-txt">${s.pages_done}/${s.pages_total} pages done</div>`;
    }
    box.innerHTML = html;
  }

  async function remove(d) {
    const ok = await confirmDialog({
      title: 'Delete document?',
      body: `<strong>${esc(d.title)}</strong> and all of its files (source, page results, exports) will be removed from the library folder. This cannot be undone.`,
    });
    if (!ok) return;
    try {
      await api(docUrl(d.id), { method: 'DELETE' });
      st.docs = st.docs.filter((x) => x.id !== d.id);
      render();
      toast('Document deleted');
    } catch (e) { toast(e.message, 'err'); }
  }

  function emptyState() {
    const el = document.createElement('div');
    el.className = 'empty-hero';
    el.innerHTML = `
      <label class="dropzone big">
        <input type="file" multiple accept=".pdf,application/pdf,image/*" hidden>
        <span class="dz-icon">${icon('upload')}</span>
        <span class="dz-title">Drop PDFs or images here</span>
        <span class="dz-sub">or <u>choose files</u> — they open in Ingest, where you pick the model and pages</span>
      </label>
      <ol class="how">
        <li><b>Add documents.</b> Drop files anywhere in this window.</li>
        <li><b>They run on your GPU.</b> Granite Docling converts every page; progress shows live.</li>
        <li><b>Browse and export.</b> Compare each page with its output; download Markdown, HTML, JSON, tables and figures.</li>
      </ol>`;
    const input = el.querySelector('input');
    input.addEventListener('change', () => { if (addFiles(input.files)) location.hash = '#/ingest'; });
    return el;
  }

  function setFilter(f) {
    st.filter = f;
    $$('#lib-filter button', view).forEach((b) => b.classList.toggle('on', b.dataset.f === f));
    render();
  }

  $('#lib-q', view).addEventListener('input', (e) => { st.q = e.target.value; render(); });
  $$('#lib-filter button', view).forEach((b) => b.addEventListener('click', () => setFilter(b.dataset.f)));

  let reloadTimer = 0;
  const reloadSoon = () => { clearTimeout(reloadTimer); reloadTimer = setTimeout(load, 250); };
  const off = events.on((ev) => {
    if (['hello', 'job_queued', 'job_started', 'job_finished', 'doc_updated', 'doc_deleted', 'exports_built'].includes(ev.type)) reloadSoon();
    else if (ev.type === 'job_progress' || ev.type === 'page_finished') {
      const a = view.querySelector(`.doc-card[data-id="${CSS.escape(ev.doc_id)}"]`);
      const d = st.docs?.find((x) => x.id === ev.doc_id);
      if (ev.type === 'page_finished' && d) {
        const pg = d.pages.find((p) => p.n === ev.page);
        if (pg) { pg.status = ev.status; d.stats.pages_done += ev.status === 'done' ? 1 : 0; d.stats.pages_failed += ev.status === 'failed' ? 1 : 0; d.stats.pages_pending = Math.max(0, (d.stats.pages_pending || 0) - 1); }
      }
      if (a && d) fillStatus(a, d);
    }
  });

  load();
  return { unmount() { off(); clearTimeout(reloadTimer); } };
}
