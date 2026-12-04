/* Docling OCR web app: hash router, header status chip, global drag-and-drop. No build step.
 *
 *   #/                 Library
 *   #/ingest           Ingest (drop zone, options, queue)
 *   #/doc/<id>?page=3&tab=rendered|markdown|doclang|replay
 */

import { $, esc, copyText, fmtBytes, modelLabel, icon } from './util.js';
import * as events from './events.js';
import * as libraryScreen from './library.js';
import * as ingestScreen from './ingest.js';
import * as documentScreen from './document.js';

const view = $('#view');
let current = null;

function parseHash() {
  const raw = location.hash.replace(/^#/, '') || '/';
  const [path, query] = raw.split('?');
  const q = Object.fromEntries(new URLSearchParams(query || ''));
  const parts = path.split('/').filter(Boolean);
  if (parts[0] === 'ingest') return { name: 'ingest', params: q };
  if (parts[0] === 'doc' && parts[1]) return { name: 'doc', params: { ...q, id: decodeURIComponent(parts[1]) } };
  return { name: 'library', params: q };
}

const SCREENS = { library: libraryScreen, ingest: ingestScreen, doc: documentScreen };

function route() {
  const { name, params } = parseHash();
  if (current && current.name === name && current.update && (name !== 'doc' || current.params.id === params.id)) {
    current.params = params;
    current.update(params);
    return;
  }
  current?.unmount?.();
  view.replaceChildren();
  view.className = `view screen-${name}`;
  const inst = SCREENS[name].mount(view, params) || {};
  current = { name, params, ...inst };
  document.querySelectorAll('.nav a').forEach((a) => a.classList.toggle('on', a.dataset.route === (name === 'doc' ? 'library' : name)));
}

/* ------------------------------------------------------------------ status chip */
const chip = $('#status-chip'), pop = $('#status-pop');

function renderStatus() {
  const s = events.store.status;
  const active = events.jobs().filter(events.isActive);
  const running = active.find((j) => j.state === 'running');
  const queued = active.filter((j) => j.state === 'queued').length;
  const cnt = $('#nav-count');
  cnt.hidden = !active.length;
  cnt.textContent = active.length;
  let cls = 'idle', txt;
  if (!events.store.connected || !s) {
    cls = events.store.failed ? 'off' : 'idle';
    txt = events.store.failed ? 'Server unreachable · reconnecting…' : 'Connecting…';
  }
  else {
    const gpu = s.gpu ? s.gpu.name.replace(/^NVIDIA (GeForce )?/, '') : 'No NVIDIA GPU';
    const m = s.model;
    const model = m.loading ? `loading ${modelLabel(m.alias)}…` : m.loaded ? `${modelLabel(m.alias)} loaded` : 'model not loaded';
    const q = running ? `running${queued ? ` +${queued} queued` : ''}` : queued ? `${queued} queued` : 'idle';
    txt = `${gpu} · ${model} · ${q}`;
    cls = !s.gpu ? 'off' : running || m.loading ? 'busy' : m.loaded ? 'ready' : 'idle';
  }
  chip.className = `status-chip ${cls}`;
  chip.querySelector('.txt').textContent = txt;
  if (!pop.hidden) renderPop();
}

function renderPop() {
  const s = events.store.status;
  if (!s) { pop.innerHTML = '<p class="muted">Not connected to the server.</p>'; return; }
  const g = s.gpu;
  const vram = g ? `${fmtBytes(g.memory_used_mb * 1048576)} / ${fmtBytes(g.memory_total_mb * 1048576)} in use` : '';
  const pct = g ? Math.round(g.memory_used_mb / g.memory_total_mb * 100) : 0;
  const active = events.jobs().filter(events.isActive);
  const running = active.find((j) => j.state === 'running');
  pop.innerHTML = `
    <dl class="kv">
      <dt>GPU</dt><dd>${g ? esc(g.name) : 'No NVIDIA GPU found (nvidia-smi)'}</dd>
      ${g ? `<dt>VRAM</dt><dd>${vram}<div class="meter"><i style="width:${pct}%"></i></div></dd>` : ''}
      <dt>Model</dt><dd>${s.model.id ? `<code>${esc(s.model.id)}</code> ${s.model.loading ? '(loading)' : s.model.loaded ? '(loaded)' : '(not loaded)'}` : 'none yet; loads with the first job'}</dd>
      <dt>Queue</dt><dd>${running ? `Running <a href="#/doc/${encodeURIComponent(running.doc_id)}">${esc(running.title)}</a>` : 'Nothing running'}${active.length > 1 ? `, ${active.length - 1} queued` : ''}</dd>
      <dt>Library</dt><dd class="path"><code>${esc(s.library)}</code><button class="icon-btn sm" id="copy-lib" title="Copy path">${icon('copy')}</button></dd>
    </dl>`;
  $('#copy-lib', pop)?.addEventListener('click', (e) => { e.stopPropagation(); copyText(s.library); });
}

chip.addEventListener('click', (e) => {
  e.stopPropagation();
  pop.hidden = !pop.hidden;
  chip.setAttribute('aria-expanded', String(!pop.hidden));
  if (!pop.hidden) renderPop();
});
document.addEventListener('click', (e) => { if (!pop.hidden && !pop.contains(e.target)) { pop.hidden = true; chip.setAttribute('aria-expanded', 'false'); } });
document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !pop.hidden) pop.hidden = true; });

events.on((ev) => {
  if (['hello', 'status', 'job_queued', 'job_started', 'job_finished', 'disconnected'].includes(ev.type)) renderStatus();
});
setInterval(async () => {  // VRAM numbers drift; refresh them now and then
  if (pop.hidden) return;
  try { events.store.status = await (await fetch('/api/status')).json(); renderPop(); } catch (_) { /* offline */ }
}, 4000);

/* ------------------------------------------------------------------ global drag and drop */
const overlay = $('#drop-overlay');
let dragDepth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
window.addEventListener('dragenter', (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth++; overlay.hidden = false; });
window.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener('dragleave', (e) => { if (!hasFiles(e)) return; dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) overlay.hidden = true; });
window.addEventListener('drop', (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  overlay.hidden = true;
  const n = ingestScreen.addFiles(e.dataTransfer.files);
  if (n && parseHash().name !== 'ingest') location.hash = '#/ingest';
});

/* ------------------------------------------------------------------ boot */
window.addEventListener('hashchange', route);
events.connect();
renderStatus();
route();
// KaTeX loads deferred from the CDN; let the open screen re-render formulas once it is there.
window.addEventListener('load', () => current?.onKatex?.());
