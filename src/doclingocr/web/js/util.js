/* Small shared helpers: DOM, escaping, fetch, formatting, icons. */

export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

export function h(html) {
  const t = document.createElement('template');
  t.innerHTML = html.trim();
  return t.content.firstElementChild;
}

export async function api(url, opts = {}) {
  if (opts.json !== undefined) {
    opts = { ...opts, method: opts.method || 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(opts.json) };
    delete opts.json;
  }
  const r = await fetch(url, opts);
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || r.statusText);
  return j;
}

export const docUrl = (id) => `/api/documents/${encodeURIComponent(id)}`;

export function fmtDuration(s) {
  if (s == null || !isFinite(s)) return '–';
  s = Math.round(s);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60), r = s % 60;
  if (m < 60) return `${m}m ${String(r).padStart(2, '0')}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, '0')}m`;
}

export function fmtBytes(n) {
  if (n == null) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

export function fmtDate(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d)) return iso;
  const now = new Date();
  const diff = (now - d) / 1000;
  if (diff < 60) return 'just now';
  if (diff < 3600) return `${Math.floor(diff / 60)} min ago`;
  if (diff < 86400 && d.getDate() === now.getDate()) return `today ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`;
  return d.toLocaleDateString([], { year: d.getFullYear() === now.getFullYear() ? undefined : 'numeric', month: 'short', day: 'numeric' });
}

export const plural = (n, one, many = one + 's') => `${n} ${n === 1 ? one : many}`;

export const STATUS_LABEL = {
  queued: 'Queued', running: 'Running', done: 'Done', partial: 'Partial', failed: 'Failed',
  cancelled: 'Cancelled', interrupted: 'Interrupted',
};
export const statusBadge = (st, extra = '') => `<span class="badge st-${esc(st)}${extra}">${esc(STATUS_LABEL[st] || st)}</span>`;

export function modelLabel(alias) {
  return alias === '2b' ? '2B' : alias === '500m' ? '500M' : (alias || '?');
}

export async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (_) {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); } catch (_) { /* ignore */ }
    ta.remove();
  }
  if (btn) {
    const old = btn.innerHTML;
    btn.classList.add('copied');
    btn.innerHTML = `${icon('check')}<span>Copied</span>`;
    setTimeout(() => { btn.classList.remove('copied'); btn.innerHTML = old; }, 1400);
  }
}

let toastTimer = 0;
export function toast(msg, kind = '') {
  let t = $('#toast');
  if (!t) { t = h('<div id="toast" class="toast" role="status"></div>'); document.body.appendChild(t); }
  t.textContent = msg;
  t.className = `toast show ${kind}`;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 3800);
}

export function confirmDialog({ title, body, ok = 'Delete', danger = true }) {
  return new Promise((resolve) => {
    const d = h(`<dialog class="dialog">
      <form method="dialog">
        <h2>${esc(title)}</h2>
        <p>${body}</p>
        <div class="dialog-actions">
          <button class="btn" value="cancel">Cancel</button>
          <button class="btn ${danger ? 'danger' : 'primary'}" value="ok">${esc(ok)}</button>
        </div>
      </form></dialog>`);
    document.body.appendChild(d);
    d.addEventListener('close', () => { resolve(d.returnValue === 'ok'); d.remove(); });
    d.showModal();
    d.querySelector('button[value="cancel"]').focus();
  });
}

const ICONS = {
  library: '<path d="M4 4.5h4v15H4zM10 4.5h4v15h-4zM16.2 5.2l3.6-1 3.4 14.4-3.6 1z" transform="scale(.9) translate(1 1)"/>',
  ingest: '<path d="M12 15V4M7.5 8.5 12 4l4.5 4.5M5 14v4.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V14"/>',
  upload: '<path d="M12 15V4M7.5 8.5 12 4l4.5 4.5M5 14v4.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V14"/>',
  download: '<path d="M12 4v11M7.5 10.5 12 15l4.5-4.5M5 19.5h14"/>',
  trash: '<path d="M5 7h14M10 7V5h4v2M7 7l1 12.5h8L17 7M10.5 10.5v6M13.5 10.5v6"/>',
  x: '<path d="M6 6l12 12M18 6 6 18"/>',
  check: '<path d="M5 12.5l4.5 4.5L19 7.5"/>',
  copy: '<rect x="8.5" y="8.5" width="11" height="11" rx="2"/><path d="M15.5 8.5V6a1.5 1.5 0 0 0-1.5-1.5H6A1.5 1.5 0 0 0 4.5 6v8A1.5 1.5 0 0 0 6 15.5h2.5"/>',
  back: '<path d="M14.5 6 8.5 12l6 6"/>',
  search: '<circle cx="11" cy="11" r="6"/><path d="M15.5 15.5 20 20"/>',
  file: '<path d="M7 3.5h7l4.5 4.5v12.5H7z"/><path d="M14 3.5V8h4.5"/>',
  pdf: '<path d="M7 3.5h7l4.5 4.5v12.5H7z"/><path d="M14 3.5V8h4.5M9.5 13h5M9.5 16.5h5"/>',
  image: '<rect x="4" y="5" width="16" height="14" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="M5 17l4.5-4 3 2.5 3-3L20 16"/>',
  table: '<rect x="4" y="5" width="16" height="14" rx="1.5"/><path d="M4 10h16M4 14.5h16M10 5v14"/>',
  figure: '<rect x="4" y="5" width="16" height="14" rx="2"/><path d="M5 17l4.5-4 3 2.5 3-3L20 16"/>',
  code: '<path d="M9 8l-4 4 4 4M15 8l4 4-4 4"/>',
  json: '<path d="M9 5c-2 0-2 1.5-2 3.5S6.5 11 5 12c1.5 1 2 1.5 2 3.5S7 19 9 19M15 5c2 0 2 1.5 2 3.5s.5 2.5 2 3.5c-1.5 1-2 1.5-2 3.5S17 19 15 19"/>',
  markdown: '<rect x="3.5" y="6" width="17" height="12" rx="2"/><path d="M7 15V9l2.5 3L12 9v6M15.5 9v5.5M13.5 12.5l2 2 2-2"/>',
  html: '<path d="M8 8l-4 4 4 4M16 8l4 4-4 4M13.5 6l-3 12"/>',
  doclang: '<path d="M8 6 4 12l4 6M16 6l4 6-4 6"/><circle cx="12" cy="12" r="1.2"/>',
  folder: '<path d="M3.5 7.5A1.5 1.5 0 0 1 5 6h4.5l2 2H19a1.5 1.5 0 0 1 1.5 1.5v8A1.5 1.5 0 0 1 19 19H5a1.5 1.5 0 0 1-1.5-1.5z"/>',
  zip: '<path d="M7 3.5h7l4.5 4.5v12.5H7z"/><path d="M11 3.5v2h1.5v2H11v2h1.5v2H11"/>',
  rerun: '<path d="M19 12a7 7 0 1 1-2.1-5"/><path d="M19 4.5V8h-3.5"/>',
  play: '<path d="M7 5l12 7-12 7z" fill="currentColor" stroke="none"/>',
  pause: '<path d="M8 5v14M16 5v14"/>',
  prev: '<path d="M14.5 6 8.5 12l6 6"/>',
  next: '<path d="M9.5 6l6 6-6 6"/>',
  restart: '<path d="M6 5v14M18 5l-9 7 9 7z"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  minus: '<path d="M5 12h14"/>',
  export: '<path d="M12 14V4M7.5 8.5 12 4l4.5 4.5M5 13v5.5A1.5 1.5 0 0 0 6.5 20h11a1.5 1.5 0 0 0 1.5-1.5V13"/>',
  panel: '<rect x="3.5" y="4.5" width="17" height="15" rx="2"/><path d="M14.5 4.5v15"/>',
  chip: '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 3v3M15 3v3M9 18v3M15 18v3M3 9h3M3 15h3M18 9h3M18 15h3"/>',
  warn: '<path d="M12 4 3 19.5h18z"/><path d="M12 10v4.5M12 17v.5"/>',
};
export const icon = (name, cls = '') => `<svg class="ic ${cls}" viewBox="0 0 24 24" aria-hidden="true">${ICONS[name] || ''}</svg>`;
