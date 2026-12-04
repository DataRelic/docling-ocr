/* Ingest screen: staged files + options -> POST /api/ingest; below/right: the job queue, live. */

import { $, $$, api, esc, icon, fmtBytes, fmtDuration, modelLabel, plural, toast, statusBadge } from './util.js';
import * as events from './events.js';

const OK_EXT = /\.(pdf|png|jpe?g|tiff?|bmp|webp|gif)$/i;
const TASKS = [
  ['ocr', 'Text', 'text content'],
  ['layout', 'Layout', 'element boxes'],
  ['table', 'Tables', 'table structure'],
  ['formula', 'Formulas', 'LaTeX'],
  ['picture', 'Pictures', 'picture regions'],
  ['code', 'Code', 'code blocks'],
  ['detailed', 'Detailed', 'picture descriptions'],
];
const ORDER = ['ocr', 'table', 'formula', 'picture', 'code', 'layout', 'detailed'];  // model card order

/* staged files survive switching screens */
const staged = [];
let rerender = null;
let seq = 0;

export function addFiles(fileList) {
  let n = 0, skipped = [];
  for (const f of fileList || []) {
    if (!OK_EXT.test(f.name)) { skipped.push(f.name); continue; }
    if (staged.some((s) => s.file.name === f.name && s.file.size === f.size)) continue;
    staged.push({ id: ++seq, file: f });
    n++;
  }
  if (skipped.length) toast(`Skipped ${plural(skipped.length, 'file')} that is not a PDF or image: ${skipped.slice(0, 3).join(', ')}`, 'err');
  rerender?.();
  return n;
}

const store = {
  get() { try { return JSON.parse(localStorage.getItem('ingest-options') || '{}'); } catch (_) { return {}; } },
  set(v) { try { localStorage.setItem('ingest-options', JSON.stringify(v)); } catch (_) { /* private mode */ } },
};

export function buildPrompt(mode, tasks) {
  if (mode !== 'tasks') return '<doclang>';
  const ts = ORDER.filter((t) => tasks.includes(t));
  return ts.length ? `<doclang> [${ts.map((t) => `<${t}>`).join(', ')}]` : '';
}

export function mount(view) {
  const saved = store.get();
  const opt = {
    model: saved.model || events.store.status?.default_model || '', mode: saved.mode || 'full', tasks: saved.tasks || ['ocr', 'layout'],
    pages: '', batch: saved.batch || 1, timeline: !!saved.timeline,
  };
  view.innerHTML = `
    <div class="page-screen ingest">
      <div class="screen-head">
        <div class="titles"><h1>Ingest</h1><p class="sub">Documents run one at a time on the GPU. Finished pages are saved as they complete; a stopped run resumes where it left off.</p></div>
      </div>
      <div class="ingest-grid">
        <section class="col-left">
          <div class="card">
            <label class="dropzone" id="dz">
              <input type="file" id="dz-input" multiple accept=".pdf,application/pdf,image/*" hidden>
              <span class="dz-icon">${icon('upload')}</span>
              <span class="dz-title">Drop PDFs or images</span>
              <span class="dz-sub">or <u>choose files</u> · each file becomes one document</span>
            </label>
            <ul class="staged" id="staged"></ul>
          </div>
          <div class="card options">
            <h2>Options</h2>
            <div class="field">
              <div class="label">Model</div>
              <div class="seg big" id="opt-model">
                <button data-v="2b"><b>Granite Docling 2B</b><small>Best quality</small></button>
                <button data-v="500m"><b>Granite Docling 500M</b><small>Lighter · faster on simple pages</small></button>
              </div>
            </div>
            <div class="field">
              <div class="label">What to extract</div>
              <div class="seg" id="opt-mode"><button data-v="full">Full page</button><button data-v="tasks">Selected tasks</button></div>
              <div class="tasks" id="opt-tasks">${TASKS.map(([t, name, d]) => `<label class="task"><input type="checkbox" value="${t}"><span><b>${name}</b><small>${d}</small></span></label>`).join('')}</div>
              <div class="prompt-line">Prompt <code id="opt-prompt"></code></div>
            </div>
            <div class="field two">
              <label class="sub-field">
                <span class="label">Pages <small>(PDFs)</small></span>
                <input type="text" id="opt-pages" class="input" placeholder="All pages — or e.g. 1-5, 9" autocomplete="off">
              </label>
              <label class="sub-field">
                <span class="label">Batch size</span>
                <select id="opt-batch" class="input"><option value="1">1 (default)</option><option value="2">2</option><option value="4">4</option><option value="8">8</option></select>
              </label>
            </div>
            <p class="hint" id="batch-hint">Batch sizes above 1 run several pages per generate call: about 1.5–2.5× faster and more VRAM, but the output can differ slightly from batch size 1.</p>
            <label class="switch">
              <input type="checkbox" id="opt-timeline"><span class="track"></span>
              <span><b>Record replay timeline</b><small>Stores per-token timing so pages can be replayed as they were generated. Forces batch size 1.</small></span>
            </label>
            <div class="start-row">
              <button class="btn primary big" id="btn-start" disabled>${icon('ingest')}<span>Start</span></button>
              <div class="start-msg" id="start-msg"></div>
            </div>
          </div>
        </section>
        <section class="col-right">
          <div class="card queue-card">
            <div class="card-head"><h2>Queue</h2><span class="muted" id="queue-sum"></span></div>
            <div id="queue" class="queue"></div>
          </div>
        </section>
      </div>
    </div>`;

  // The configured default model comes from the server (DOCLINGOCR_MODEL); a model saved in the browser wins.
  if (!opt.model) {
    api('/api/status').then((st) => { if (!opt.model) { opt.model = st.default_model || ''; syncOptions(); } }).catch(() => {});
  }

  let picked = saved.model || '';  // only an explicit choice is remembered; otherwise the server default applies
  const save = () => store.set({ model: picked, mode: opt.mode, tasks: opt.tasks, batch: opt.batch, timeline: opt.timeline });

  function syncOptions() {
    const box = $('#opt-model', view);
    if (opt.model && !$$('button', box).some((b) => b.dataset.v === opt.model)) {  // e.g. a Hub id set via DOCLINGOCR_MODEL
      const b = document.createElement('button');
      b.dataset.v = opt.model;
      b.innerHTML = `<b>${esc(opt.model)}</b><small>Configured default</small>`;
      b.addEventListener('click', () => { opt.model = picked = b.dataset.v; save(); syncOptions(); });
      box.append(b);
    }
    $$('#opt-model button', view).forEach((b) => b.classList.toggle('on', b.dataset.v === opt.model));
    $$('#opt-mode button', view).forEach((b) => b.classList.toggle('on', b.dataset.v === opt.mode));
    $('#opt-tasks', view).classList.toggle('off', opt.mode !== 'tasks');
    $$('#opt-tasks input', view).forEach((c) => { c.checked = opt.tasks.includes(c.value); c.disabled = opt.mode !== 'tasks'; });
    const prompt = buildPrompt(opt.mode, opt.tasks);
    $('#opt-prompt', view).textContent = prompt || 'choose at least one task';
    $('#opt-prompt', view).classList.toggle('bad', !prompt);
    const batch = $('#opt-batch', view);
    batch.value = opt.timeline ? '1' : String(opt.batch);
    batch.disabled = opt.timeline;
    $('#opt-timeline', view).checked = opt.timeline;
    $('#batch-hint', view).classList.toggle('em', !opt.timeline && opt.batch > 1);
    renderStaged();
  }

  function renderStaged() {
    const ul = $('#staged', view);
    ul.replaceChildren(...staged.map((s) => {
      const li = document.createElement('li');
      const pdf = /\.pdf$/i.test(s.file.name);
      li.innerHTML = `${icon(pdf ? 'pdf' : 'image')}<span class="name" title="${esc(s.file.name)}">${esc(s.file.name)}</span>
        <span class="size">${fmtBytes(s.file.size)}</span>
        <button class="icon-btn sm" title="Remove" aria-label="Remove ${esc(s.file.name)}">${icon('x')}</button>`;
      li.querySelector('button').onclick = () => { staged.splice(staged.indexOf(s), 1); renderStaged(); };
      return li;
    }));
    const prompt = buildPrompt(opt.mode, opt.tasks);
    const btn = $('#btn-start', view);
    btn.disabled = !staged.length || !prompt || btn.dataset.busy === '1';
    btn.querySelector('span').textContent = staged.length ? `Start ${plural(staged.length, 'document')}` : 'Start';
  }

  async function start() {
    const prompt = buildPrompt(opt.mode, opt.tasks);
    if (!staged.length || !prompt) return;
    const fd = new FormData();
    for (const s of staged) fd.append('files', s.file, s.file.name);
    if (opt.model) fd.append('model', opt.model);  // empty: the server's configured default
    fd.append('prompt', prompt);
    const pages = $('#opt-pages', view).value.trim();
    if (pages) fd.append('pages', pages);
    fd.append('batch_size', opt.timeline ? '1' : String(opt.batch));
    fd.append('record_timeline', opt.timeline ? 'true' : 'false');
    const btn = $('#btn-start', view), msg = $('#start-msg', view);
    btn.dataset.busy = '1'; btn.disabled = true;
    msg.className = 'start-msg'; msg.textContent = `Uploading ${plural(staged.length, 'file')}…`;
    try {
      const r = await fetch('/api/ingest', { method: 'POST', body: fd });
      const j = await r.json().catch(() => ({}));
      if (!r.ok && !(j.errors || []).length) throw new Error(j.error || r.statusText);
      for (const job of j.jobs || []) events.upsertJob(job);
      const failed = new Set((j.errors || []).map((e) => e.file));
      for (let i = staged.length - 1; i >= 0; i--) if (!failed.has(staged[i].file.name)) staged.splice(i, 1);
      if ((j.errors || []).length) {
        msg.className = 'start-msg err';
        msg.innerHTML = j.errors.map((e) => `<div><b>${esc(e.file)}</b>: ${esc(e.error)}</div>`).join('');
      } else {
        msg.textContent = `Queued ${plural(j.jobs.length, 'document')}.`;
        $('#opt-pages', view).value = '';
      }
      renderQueue();
    } catch (e) {
      msg.className = 'start-msg err';
      msg.textContent = `Upload failed: ${e.message}`;
    } finally {
      btn.dataset.busy = '';
      renderStaged();
    }
  }

  /* ---------------------------------------------------------------- queue */
  function jobLine(j) {
    const p = j.progress || {};
    if (j.state === 'queued') return `Waiting · position ${events.queuePosition(j) || '?'}`;
    if (j.state === 'running') {
      if (p.phase === 'loading model') return `Loading ${modelLabel(j.model_alias)} onto the GPU…`;
      if (p.phase === 'exporting') return 'Building exports…';
      if (p.phase === 'cancelling') return 'Cancelling…';
      if (p.total == null) return 'Starting…';
      if (p.total === 0) return 'Nothing to do: all selected pages are done';
      const cur = (p.current || []).length ? `page ${p.current.join(', ')}` : '';
      const parts = [`${p.done}/${p.total} pages`, cur, p.tok_s ? `${Math.round(p.tok_s)} tok/s` : '', p.eta_s != null && p.done < p.total ? `${fmtDuration(p.eta_s)} left` : ''];
      return parts.filter(Boolean).join(' · ');
    }
    const secs = j.started && j.finished ? fmtDuration(j.finished - j.started) : '';
    if (j.state === 'failed') return `Failed: ${j.error || 'unknown error'}`;
    if (j.state === 'cancelled') return `Cancelled${p.done ? ` after ${plural(p.done, 'page')}` : ''}`;
    const failed = p.failed ? `, ${p.failed} failed` : '';
    return `${plural(p.done || 0, 'page')} in ${secs}${failed}${j.doc_status && j.doc_status !== 'done' ? ` · document ${j.doc_status}` : ''}`;
  }

  function jobRow(j) {
    const p = j.progress || {};
    const pct = j.state === 'done' ? 100 : p.total ? Math.round((p.done || 0) / p.total * 100) : 0;
    const active = events.isActive(j);
    const el = document.createElement('div');
    el.className = `job st-${j.state}`;
    el.dataset.id = j.id;
    const opts = [modelLabel(j.model_alias), j.prompt !== '<doclang>' ? j.prompt.replace('<doclang> ', '') : '', j.pages ? `pages ${j.pages}` : '', p.batch_size > 1 ? `batch ${p.batch_size}` : '', j.kind === 'rerun' ? (j.force ? 're-run' : j.retry_failed ? 'retry failed' : 'resume') : ''].filter(Boolean);
    el.innerHTML = `
      <div class="job-top">
        <a class="job-title" href="#/doc/${encodeURIComponent(j.doc_id)}" title="${esc(j.title)}">${esc(j.title)}</a>
        ${statusBadge(j.state === 'done' ? 'done' : j.state)}
        ${active ? `<button class="icon-btn sm job-cancel" title="Cancel" aria-label="Cancel">${icon('x')}</button>` : ''}
      </div>
      <div class="job-opts">${opts.map((o) => `<span class="chip mono">${esc(o)}</span>`).join('')}</div>
      ${active || j.state === 'done' ? `<div class="progress${j.state === 'queued' ? ' waiting' : ''}${j.state === 'done' ? ' complete' : ''}"><i style="width:${pct}%"></i></div>` : ''}
      <div class="job-line">${esc(jobLine(j))}</div>`;
    el.querySelector('.job-cancel')?.addEventListener('click', async () => {
      try { events.upsertJob((await api(`/api/jobs/${j.id}/cancel`, { method: 'POST' })).job); renderQueue(); } catch (e) { toast(e.message, 'err'); }
    });
    return el;
  }

  function renderQueue() {
    const all = events.jobs();
    const active = all.filter(events.isActive);
    const recent = all.filter((j) => !events.isActive(j)).slice(0, 12);
    const q = $('#queue', view);
    $('#queue-sum', view).textContent = active.length ? `${active.filter((j) => j.state === 'running').length} running · ${active.filter((j) => j.state === 'queued').length} waiting` : '';
    if (!all.length) {
      q.innerHTML = `<div class="queue-empty">${icon('chip')}<p>Nothing queued.</p><p class="muted">Jobs run one at a time on the GPU. The model loads with the first job (about 10–30 s).</p></div>`;
      return;
    }
    const frag = document.createDocumentFragment();
    for (const j of active) frag.appendChild(jobRow(j));
    if (recent.length) {
      const h = document.createElement('div'); h.className = 'queue-sep'; h.textContent = 'Recent'; frag.appendChild(h);
      for (const j of recent) frag.appendChild(jobRow(j));
    }
    q.replaceChildren(frag);
  }

  function updateJob(j) {
    const old = view.querySelector(`.job[data-id="${j.id}"]`);
    if (!old || !old.classList.contains(`st-${j.state}`)) { renderQueue(); return; }
    // Patch in place. Progress arrives ~8 times a second; replacing the row would swap the Cancel
    // button out between mousedown and mouseup, and the click would never fire.
    const fresh = jobRow(j);
    for (const sel of ['.job-opts', '.job-line']) {
      const a = old.querySelector(sel), b = fresh.querySelector(sel);
      if (a && b) a.replaceWith(b);
    }
    const bar = old.querySelector('.progress i'), nb = fresh.querySelector('.progress i');
    if (bar && nb) bar.style.width = nb.style.width;
  }

  /* ---------------------------------------------------------------- wiring */
  const input = $('#dz-input', view), dz = $('#dz', view);
  input.addEventListener('change', () => { addFiles(input.files); input.value = ''; });
  dz.addEventListener('dragover', (e) => { e.preventDefault(); dz.classList.add('drag'); });
  dz.addEventListener('dragleave', () => dz.classList.remove('drag'));
  dz.addEventListener('drop', () => dz.classList.remove('drag'));   // the window handler adds the files
  $$('#opt-model button', view).forEach((b) => b.addEventListener('click', () => { opt.model = picked = b.dataset.v; save(); syncOptions(); }));
  $$('#opt-mode button', view).forEach((b) => b.addEventListener('click', () => { opt.mode = b.dataset.v; save(); syncOptions(); }));
  $$('#opt-tasks input', view).forEach((c) => c.addEventListener('change', () => {
    opt.tasks = $$('#opt-tasks input', view).filter((x) => x.checked).map((x) => x.value);
    save(); syncOptions();
  }));
  $('#opt-batch', view).addEventListener('change', (e) => { opt.batch = +e.target.value; save(); syncOptions(); });
  $('#opt-timeline', view).addEventListener('change', (e) => { opt.timeline = e.target.checked; save(); syncOptions(); });
  $('#btn-start', view).addEventListener('click', start);

  const off = events.on((ev) => {
    if (ev.type === 'hello' || ev.type === 'job_queued' || ev.type === 'job_started' || ev.type === 'job_finished') renderQueue();
    else if (ev.type === 'job_progress') updateJob(ev.job);
  });
  rerender = renderStaged;
  syncOptions();
  renderQueue();
  return { unmount() { off(); rerender = null; } };
}
