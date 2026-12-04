/* Page visualisation: source page with type-coloured boxes <-> DocLang token stream <-> rendered
 * elements, with hover/click linking. Everything shown is a pure function of (model, playhead p):
 * p = number of tokens shown. A finished page sits at p = N; a live page appends tokens and follows
 * the edge; the Replay tab moves p along the recorded timestamps.
 *
 * model = { image: {src, width, height}, tokens: {text, special, kind, el, ms?}, elements, live? } */

import { esc } from './util.js';

const SVGNS = 'http://www.w3.org/2000/svg';
const GRID = 512;

const TYPE_GROUP = {
  text: 'text', heading: 'heading', title: 'heading', section_header: 'heading',
  table: 'table', picture: 'picture', chart: 'picture', floating_group: 'picture', molecule: 'picture',
  caption: 'caption', description: 'caption', formula: 'formula', code: 'code',
  list: 'list', list_item: 'list', page_header: 'furniture', page_footer: 'furniture', watermark: 'furniture',
  footnote: 'footnote', form: 'form', field_region: 'form', field_item: 'form', field_heading: 'form',
  form_item: 'form', form_text: 'form', form_heading: 'form', key_value: 'form', key: 'form', value: 'form',
};
export const GROUP_LABEL = {
  text: 'Text', heading: 'Heading', table: 'Table', picture: 'Picture', caption: 'Caption', formula: 'Formula',
  code: 'Code', list: 'List', furniture: 'Header / footer', footnote: 'Footnote', form: 'Form', other: 'Other',
};
const GROUP_ORDER = Object.keys(GROUP_LABEL);
export const groupOf = (t) => TYPE_GROUP[t] || 'other';
const MARK_CLASS = { b: 'm-b', i: 'm-i', u: 'm-u', s: 'm-s', sup: 'm-sup', sub: 'm-sub', hw: 'm-hw' };

export function upperBound(arr, x) { // number of entries <= x in a sorted array
  let lo = 0, hi = arr.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (arr[m] <= x) lo = m + 1; else hi = m; }
  return lo;
}
const appearTok = (e) => (e.bbox_tok != null ? e.bbox_tok : e.tok_start);
const endTok = (e) => (e.tok_end == null ? Infinity : e.tok_end);

function texHTML(src, display, complete) {
  if (complete && window.katex) {
    try { return window.katex.renderToString(src, { displayMode: display, throwOnError: false, strict: 'ignore' }); } catch (_) { /* fall through */ }
  }
  return `<span class="tex-src${display ? ' tex-block' : ''}">${esc(src)}</span>`;
}

export class PageView {
  /* refs: {scroll, wrap, img, overlay, labels, legend, tip, stream, doc, streamScroll, docScroll} */
  constructor(refs, opts = {}) {
    this.r = refs;
    this.opts = opts;
    this.model = null;
    this.els = [];
    this.p = 0;
    this.showLabels = false;
    this.caret = false;          // blinking caret on the active element (live / replay)
    this.followMode = false;     // keep the newest output in view
    this.zoom = 'width';
    this.hl = null;
    this.v = null;
    this._bind();
  }

  get N() { return this.model ? this.model.tokens.text.length : 0; }

  clear(message = '') {
    this.model = null;
    this.r.overlay.replaceChildren(); this.r.labels.replaceChildren();
    this.r.doc.replaceChildren(); this.r.stream.replaceChildren(); this.r.legend.replaceChildren();
    this.r.img.removeAttribute('src');
    if (message) this.r.doc.innerHTML = `<p class="placeholder">${esc(message)}</p>`;
  }

  setImage(image) {
    const { img, wrap } = this.r;
    this.image = image;
    if (img.getAttribute('src') !== image.src) {
      img.onload = () => {
        if (!this.image.width) { this.image.width = img.naturalWidth; this.image.height = img.naturalHeight; }
        wrap.style.aspectRatio = `${this.image.width} / ${this.image.height}`;
        this.applyZoom();
      };
      img.src = image.src;
    }
    wrap.style.aspectRatio = image.width ? `${image.width} / ${image.height}` : '';
    this.applyZoom();
  }

  load(model, { p = null } = {}) {
    this.model = model;
    const tk = model.tokens;
    for (const k of ['text', 'special', 'kind', 'el']) tk[k] = tk[k] || [];
    this.els = [];
    for (const e of model.elements) this.els[e.id] = e;
    this.v = { shownP: 0, boxes: new Map(), labels: new Map(), nodes: new Map(), versions: new Map(),
      starts: new Set(), active: null, tokNodes: [], lastTicks: 0 };
    this.hl = null;
    for (const e of model.elements) this.v.starts.add(e.tok_start);
    this.r.overlay.replaceChildren(); this.r.labels.replaceChildren(); this.r.doc.replaceChildren();
    if (model.image) this.setImage(model.image);
    this._buildStream();
    for (const e of model.elements) this._ensureBox(e);
    this._renderLegend();
    this.setP(p == null ? this.N : p);
  }

  /* live: {start, text, special, kind, el, ms, elements} */
  append(batch) {
    if (!this.model) return;
    const T = this.model.tokens;
    let skip = Math.max(0, T.text.length - batch.start);
    if (batch.start > T.text.length) return false;          // gap: caller refetches a snapshot
    for (const e of batch.elements || []) this._mergeElement(e);
    const frag = document.createDocumentFragment();
    for (let j = skip; j < batch.text.length; j++) {
      const i = batch.start + j;
      T.text[i] = batch.text[j]; T.special[i] = batch.special[j];
      T.kind[i] = batch.kind[j]; T.el[i] = batch.el[j];
      if (T.ms) T.ms[i] = batch.ms ? batch.ms[j] : 0;
      const n = this._tokenNode(i); n.classList.add('f');
      this.v.tokNodes[i] = n; frag.appendChild(n);
    }
    this.r.stream.appendChild(frag);
    // kinds of the last few tokens can change as an attribute closes
    for (let j = 0; j < Math.min(skip, batch.kind.length); j++) {
      const i = batch.start + j;
      if (T.kind[i] !== batch.kind[j]) { T.kind[i] = batch.kind[j]; const n = this.v.tokNodes[i]; if (n) n.className = this._tokenClass(i) + (i >= this.p ? ' f' : ''); }
    }
    return true;
  }

  /* ------------------------------------------------------------------ token stream */
  _tokenClass(i) {
    const T = this.model.tokens;
    const k = T.kind[i] || 'text';
    let c = 'k-' + k;
    if (k === 'tag' && this.v.starts.has(i)) c += ' brk';
    return c;
  }

  _tokenNode(i) {
    const T = this.model.tokens;
    const span = document.createElement('span');
    span.className = this._tokenClass(i);
    span.dataset.i = i;
    if (T.kind[i] === 'loc') {
      const m = /value="(\d+)"/.exec(T.text[i]);
      span.textContent = m ? m[1] : T.text[i];
    } else {
      span.textContent = T.text[i];
    }
    return span;
  }

  _buildStream() {
    const frag = document.createDocumentFragment();
    const N = this.N;
    this.v.tokNodes = new Array(N);
    for (let i = 0; i < N; i++) { const n = this._tokenNode(i); n.classList.add('f'); this.v.tokNodes[i] = n; frag.appendChild(n); }
    this.r.stream.replaceChildren(frag);
    this.v.shownP = 0;
  }

  _mergeElement(e) {
    const old = this.els[e.id];
    e._rev = ((old && old._rev) || 0) + 1;
    this.els[e.id] = e;
    const list = this.model.elements;
    const idx = list.findIndex((x) => x.id === e.id);
    if (idx >= 0) list[idx] = e; else list.push(e);
    this.v.starts.add(e.tok_start);
    const tn = this.v.tokNodes[e.tok_start];
    if (tn && tn.classList.contains('k-tag')) tn.classList.add('brk');
    this._ensureBox(e);
  }

  _updateStream(p) {
    const v = this.v, nodes = v.tokNodes, old = v.shownP;
    if (p > old) for (let i = old; i < p; i++) nodes[i] && nodes[i].classList.remove('f');
    else for (let i = p; i < old; i++) nodes[i] && nodes[i].classList.add('f');
    if (old > 0 && nodes[old - 1]) nodes[old - 1].classList.remove('cur');
    if (this.caret && p > 0 && nodes[p - 1]) nodes[p - 1].classList.add('cur');
    v.shownP = p;
  }

  /* ------------------------------------------------------------------ overlay */
  _ensureBox(e) {
    const v = this.v;
    if (!e.bbox || v.boxes.has(e.id)) {
      const r = v.boxes.get(e.id);
      if (r && e.bbox) this._placeBox(r, e);
      return;
    }
    const g = groupOf(e.type);
    const r = document.createElementNS(SVGNS, 'rect');
    r.setAttribute('class', `box t-${g}` + (e.depth > 0 ? ' inner' : ''));
    r.dataset.id = e.id;
    r.style.display = 'none';
    this.r.overlay.appendChild(r);
    v.boxes.set(e.id, r);
    const l = document.createElement('div');
    l.className = `lbl t-${g}`;
    l.textContent = e.type.replace(/_/g, ' ');
    l.style.display = 'none';
    this.r.labels.appendChild(l);
    v.labels.set(e.id, l);
    this._placeBox(r, e);
  }

  _placeBox(r, e) {
    const [x0, y0, x1, y1] = e.bbox;
    const x = Math.min(x0, x1), y = Math.min(y0, y1);
    r.setAttribute('x', x); r.setAttribute('y', y);
    r.setAttribute('width', Math.max(Math.abs(x1 - x0), 0.5));
    r.setAttribute('height', Math.max(Math.abs(y1 - y0), 0.5));
    const l = this.v.labels.get(e.id);
    if (l) { l.style.left = (x / GRID * 100) + '%'; l.style.top = (y / GRID * 100) + '%'; }
  }

  _updateBoxes(p, forward) {
    for (const [id, r] of this.v.boxes) {
      const e = this.els[id];
      const vis = e.bbox_tok != null && e.bbox_tok < p;
      const was = r.style.display !== 'none';
      if (vis !== was) {
        r.style.display = vis ? '' : 'none';
        if (vis && forward) { r.classList.remove('born'); void r.getBBox; r.classList.add('born'); }
      }
      const l = this.v.labels.get(id);
      if (l) l.style.display = vis && this.showLabels ? '' : 'none';
    }
  }

  _activeElement(p) {
    if (p <= 0 || !this.caret) return null;
    const i = p - 1;
    let id = this.model.tokens.el[i];
    while (id != null && id >= 0) {
      const e = this.els[id];
      if (!e) return null;
      if (i >= endTok(e) - 1 && e.closed) return null;
      if (e.bbox && e.bbox_tok < p) return e;
      id = e.parent;
    }
    return null;
  }

  _setActive(e) {
    const v = this.v, prev = v.active;
    if (prev === (e ? e.id : null)) return;
    if (prev != null) { v.boxes.get(prev)?.classList.remove('active'); v.nodes.get(prev)?.classList.remove('active'); }
    v.active = e ? e.id : null;
    if (e) { v.boxes.get(e.id)?.classList.add('active'); v.nodes.get(e.id)?.classList.add('active'); }
  }

  /* ------------------------------------------------------------------ rendered elements */
  _parentContainer(e) {
    const v = this.v;
    if (e.parent == null || !v.nodes.has(e.parent)) return this.r.doc;
    const pn = v.nodes.get(e.parent), pe = this.els[e.parent];
    if ((pe.type === 'picture' || pe.type === 'chart') && e.type === 'text') return pn._chips;
    return pn._children;
  }

  // live: attributes and location tokens can arrive after the element opens, so refresh on render
  _updateTag(e, n) {
    let label = e.type.replace(/_/g, ' ');
    if (e.attrs?.level) label += ' ' + e.attrs.level;
    if (e.attrs?.label) label += ` · ${e.attrs.label.replace(/_/g, ' ')}`;
    if (e.attrs?.layer && e.attrs.layer !== 'body') label += ` · ${e.attrs.layer}`;
    if (n._label.textContent !== label) n._label.textContent = label;
    n._nobox.hidden = !!e.bbox;
  }

  _createNode(e) {
    const g = groupOf(e.type);
    const n = document.createElement('div');
    const inPicture = e.parent != null && ['picture', 'chart'].includes(this.els[e.parent]?.type) && e.type === 'text';
    n.className = `el t-${g} k-${e.type}` + (e.attrs && e.attrs.level ? ` l${e.attrs.level}` : '') + (inPicture ? ' chip' : '');
    n.dataset.id = e.id;
    const tag = document.createElement('div');
    tag.className = 'tag';
    tag.innerHTML = '<span></span><span class="nobox">no box</span>';
    n._label = tag.firstChild;
    n._nobox = tag.lastChild;
    this._updateTag(e, n);
    n.appendChild(tag);
    const content = document.createElement('div');
    content.className = 'content';
    n.appendChild(content);
    n._content = content;
    const kids = document.createElement('div');
    kids.className = 'children';
    if (e.type === 'table') n.insertBefore(kids, content); else n.appendChild(kids);
    n._children = kids;
    if (e.type === 'picture' || e.type === 'chart') {
      const chips = document.createElement('div');
      chips.className = 'chips';
      n.appendChild(chips);
      n._chips = chips;
    }
    this._parentContainer(e).appendChild(n);
    this.v.nodes.set(e.id, n);
    return n;
  }

  _spansHTML(e, spans, p) {
    let out = '', k = 0;
    while (k < spans.length && spans[k][0] < p) {
      const marks = spans[k][2] || [];
      if (marks.includes('marker')) { k++; continue; }
      const f = marks.find((m) => m.startsWith('f#'));
      if (f) {
        let src = '';
        while (k < spans.length && spans[k][0] < p && (spans[k][2] || []).includes(f)) { src += spans[k][1]; k++; }
        const rng = e.inline_formulas && e.inline_formulas[f];
        out += texHTML(src, false, rng && rng[1] != null && rng[1] <= p);
        continue;
      }
      const sig = marks.join(',');
      let txt = '';
      while (k < spans.length && spans[k][0] < p && (spans[k][2] || []).join(',') === sig) { txt += spans[k][1]; k++; }
      const cls = marks.map((m) => MARK_CLASS[m]).filter(Boolean).join(' ');
      out += cls ? `<span class="${cls}">${esc(txt)}</span>` : esc(txt);
    }
    return out;
  }

  _tableHTML(e, p) {
    const t = e.table;
    if (!t || !t.cells.length) return '';
    const byRow = new Map();
    for (const c of t.cells) { if (!byRow.has(c.row)) byRow.set(c.row, []); byRow.get(c.row).push(c); }
    let html = '<div class="tbl-wrap"><table class="otsl"><tbody>';
    for (let r = 0; r < t.num_rows; r++) {
      const row = byRow.get(r) || [];
      const firstTok = row[0]?.tok;
      if (firstTok == null || firstTok >= p) {
        if (!row.length && (t.otsl[r] || []).length && r > 0) html += '<tr></tr>';
        continue;
      }
      html += '<tr>';
      for (const c of row.filter((c) => c.tok < p)) {
        const tag = c.header ? 'th' : 'td';
        const span = (c.rowspan > 1 ? ` rowspan="${c.rowspan}"` : '') + (c.colspan > 1 ? ` colspan="${c.colspan}"` : '');
        html += `<${tag}${span}${c.kind === 'srow' ? ' class="srow"' : ''}>${this._spansHTML(e, c.spans, p)}</${tag}>`;
      }
      html += '</tr>';
    }
    return html + '</tbody></table></div>';
  }

  _contentHTML(e, p, active) {
    const caret = active ? '<span class="caret"></span>' : '';
    const complete = e.closed && endTok(e) <= p || (!this.caret && p >= this.N);
    switch (e.type) {
      case 'table': return this._tableHTML(e, p) + (active && !e.table?.cells.length ? caret : '');
      case 'formula': {
        const src = e.spans.filter((s) => s[0] < p).map((s) => s[1]).join('');
        return src ? texHTML(src, true, complete) + (complete ? '' : caret) : caret;
      }
      case 'code': {
        const src = e.spans.filter((s) => s[0] < p).map((s) => s[1]).join('').replace(/^\n/, '');
        return esc(src) + caret;
      }
      case 'list_item': {
        const mk = e.spans.filter((s) => s[0] < p && (s[2] || []).includes('marker')).map((s) => s[1]).join('').trim();
        return `<span class="mk">${esc(mk)}</span><span>${this._spansHTML(e, e.spans, p)}${caret}</span>`;
      }
      default:
        return this._spansHTML(e, e.spans, p) + caret;
    }
  }

  _updateDoc(p, activeId) {
    const v = this.v, T = this.model.tokens;
    for (const e of this.model.elements) {
      const vis = e.tok_start < p;
      let n = v.nodes.get(e.id);
      if (!vis) { if (n && !n.classList.contains('gone')) n.classList.add('gone'); continue; }
      if (!n) n = this._createNode(e);
      n.classList.remove('gone');
      this._updateTag(e, n);
      const upto = Math.min(p, endTok(e)) - e.tok_start;
      const isActive = this.caret && (activeId === e.id || (activeId == null && endTok(e) > p - 1 && p - 1 >= e.tok_start && T.el[p - 1] === e.id));
      const key = `${upto}|${isActive ? 1 : 0}|${e._rev || 0}|${window.katex ? 1 : 0}|${this.caret ? 1 : 0}`;
      if (v.versions.get(e.id) !== key) { v.versions.set(e.id, key); n._content.innerHTML = this._contentHTML(e, p, isActive); }
    }
    if (!this.model.elements.length && !this.caret) {
      this.r.doc.innerHTML = '<p class="placeholder">The model returned no elements for this page.</p>';
    } else if (this.model.elements.length) {
      this.r.doc.querySelector(':scope > .placeholder')?.remove();
    }
  }

  /* ------------------------------------------------------------------ playhead */
  setP(p, { forward = null } = {}) {
    if (!this.model) return;
    p = Math.max(0, Math.min(this.N, p | 0));
    const fwd = forward ?? (p > this.p && p - this.p < 64);
    this.p = p;
    this.render(fwd);
  }

  render(forward = false) {
    if (!this.model) return;
    const p = this.p;
    this._updateStream(p);
    this._updateBoxes(p, forward);
    const act = this._activeElement(p);
    this._updateDoc(p, act ? act.id : null);
    this._setActive(act);
    this._updateLegendCounts();
    if (this.followMode) this._follow(act);
    this.opts.onRender?.(this);
  }

  _visible(el) { return el && el.offsetParent !== null; }

  _follow(act) {
    const { streamScroll, docScroll } = this.r;
    if (this._visible(streamScroll)) {
      // keep the newest token in view; the bottom of the scroller is padding, and in a short pane
      // (the live and replay split, a narrow window) scrolling to the very bottom shows only that
      const cur = this.p > 0 ? this.v.tokNodes[this.p - 1] : null;
      if (cur) {
        const r = cur.getBoundingClientRect(), pr = streamScroll.getBoundingClientRect();
        if (r.bottom > pr.bottom - 8 || r.top < pr.top) streamScroll.scrollTop += r.bottom - pr.bottom + pr.height * 0.25;
      }
    }
    if (this._visible(docScroll)) {
      const n = act ? this.v.nodes.get(act.id) : null;
      const target = n || this.r.doc.lastElementChild;
      if (target) {
        const r = target.getBoundingClientRect(), pr = docScroll.getBoundingClientRect();
        if (r.bottom > pr.bottom - 40 || r.top < pr.top) docScroll.scrollTop += r.bottom - pr.bottom + pr.height * 0.35;
      }
    }
    if (act && act.bbox) this.keepBoxInView(act, false);
  }

  keepBoxInView(e, center) {
    const r = this.v.boxes.get(e.id);
    if (!r) return;
    const sc = this.r.scroll, wrapRect = this.r.wrap.getBoundingClientRect(), scRect = sc.getBoundingClientRect();
    const [x0, y0, x1, y1] = e.bbox;
    const top = wrapRect.top + (Math.min(y0, y1) / GRID) * wrapRect.height;
    const bot = wrapRect.top + (Math.max(y0, y1) / GRID) * wrapRect.height;
    if (center) {
      sc.scrollTo({ top: sc.scrollTop + (top + bot) / 2 - (scRect.top + scRect.height / 2), behavior: 'smooth' });
      const left = wrapRect.left + (x0 / GRID) * wrapRect.width, right = wrapRect.left + (x1 / GRID) * wrapRect.width;
      sc.scrollLeft += (left + right) / 2 - (scRect.left + scRect.width / 2);
      this._flash(e.id);
    } else if (bot > scRect.bottom - 20 || top < scRect.top + 10) {
      sc.scrollTop += top - (scRect.top + scRect.height * 0.3);
    }
  }

  _flash(id) {
    const r = this.v.boxes.get(id);
    if (!r) return;
    r.classList.remove('flash'); void r.getBBox; r.classList.add('flash');
  }

  /* ------------------------------------------------------------------ zoom */
  applyZoom() {
    const { scroll, wrap, img } = this.r;
    if (!this.image) return;
    const W = this.image.width || img.naturalWidth || 1000;
    const H = this.image.height || img.naturalHeight || 1400;
    const availW = scroll.clientWidth - 40, availH = scroll.clientHeight - 40;
    if (availW <= 0) return;
    let w;
    if (this.zoom === 'width') w = availW;
    else if (this.zoom === 'page') w = Math.min(availW, availH * W / H);
    else w = W * this.zoom;
    wrap.style.width = Math.max(120, Math.round(w)) + 'px';
    this.opts.onZoom?.(this.zoom === 'width' ? 'Fit width' : this.zoom === 'page' ? 'Fit page' : Math.round(this.zoom * 100) + '%');
  }

  zoomBy(f) {
    const W = this.image?.width || 1000;
    const cur = this.r.wrap.getBoundingClientRect().width / W;
    this.zoom = Math.max(0.1, Math.min(4, cur * f));
    this.applyZoom();
  }

  cycleFit() { this.zoom = this.zoom === 'width' ? 'page' : 'width'; this.applyZoom(); }

  /* ------------------------------------------------------------------ legend */
  _renderLegend() {
    const counts = {};
    for (const e of this.model.elements) if (e.bbox) { const g = groupOf(e.type); counts[g] = (counts[g] || 0) + 1; }
    const lg = this.r.legend;
    lg.replaceChildren(...GROUP_ORDER.filter((g) => counts[g]).map((g) => {
      const s = document.createElement('span');
      s.className = 't-' + g; s.dataset.g = g;
      s.innerHTML = `<i></i>${GROUP_LABEL[g]} <b>0</b>`;
      return s;
    }));
    if (!lg.children.length) lg.innerHTML = `<span class="muted">${this.caret ? 'Boxes appear as the model emits location tokens.' : 'No boxes on this page (prompt without layout, or nothing detected).'}</span>`;
  }

  _updateLegendCounts() {
    const shown = {}, total = {};
    for (const e of this.model.elements) {
      if (!e.bbox) continue;
      const g = groupOf(e.type);
      total[g] = (total[g] || 0) + 1;
      if (e.bbox_tok < this.p) shown[g] = (shown[g] || 0) + 1;
    }
    const lg = this.r.legend;
    const present = new Set([...lg.querySelectorAll('span[data-g]')].map((s) => s.dataset.g));
    if (Object.keys(total).some((g) => !present.has(g))) this._renderLegend();
    const partial = this.p < this.N;
    for (const s of lg.querySelectorAll('span[data-g]')) {
      const g = s.dataset.g;
      s.querySelector('b').textContent = partial ? `${shown[g] || 0}/${total[g] || 0}` : `${total[g] || 0}`;
      s.classList.toggle('dim', !shown[g]);
    }
  }

  /* ------------------------------------------------------------------ hover / linking */
  _boxedAncestor(e) { while (e && !e.bbox) e = e.parent == null ? null : this.els[e.parent]; return e; }

  highlight(id) {
    const v = this.v;
    if (!v || this.hl === id) return;
    if (this.hl != null) {
      v.boxes.get(this.hl)?.classList.remove('hl');
      v.nodes.get(this.hl)?.classList.remove('hl');
      const e = this.els[this.hl];
      if (e) for (let i = e.tok_start; i < Math.min(endTok(e), v.tokNodes.length); i++) v.tokNodes[i]?.classList.remove('hl');
    }
    this.hl = id;
    if (id == null) return;
    v.boxes.get(id)?.classList.add('hl');
    v.nodes.get(id)?.classList.add('hl');
    const e = this.els[id];
    if (e) for (let i = e.tok_start; i < Math.min(endTok(e), this.p); i++) v.tokNodes[i]?.classList.add('hl');
  }

  _showTip(e, x, y) {
    const tip = this.r.tip;
    if (!e) { tip.hidden = true; return; }
    const g = groupOf(e.type);
    const text = e.type === 'table' && e.table ? `${e.table.num_rows} × ${e.table.num_cols} table` : (e.text || '').slice(0, 220);
    tip.className = `tip t-${g}`;
    tip.innerHTML = `<div class="tt"><i></i>${esc(e.type.replace(/_/g, ' '))}${e.attrs?.label ? ' · ' + esc(e.attrs.label) : ''}</div>
      ${text ? `<div class="tx">${esc(text)}</div>` : ''}`;
    tip.hidden = false;
    const pr = tip.parentElement.getBoundingClientRect();
    const tw = tip.offsetWidth, th = tip.offsetHeight;
    let lx = x - pr.left + 14, ly = y - pr.top + 14;
    if (lx + tw > pr.width - 8) lx = x - pr.left - tw - 14;
    if (ly + th > pr.height - 8) ly = y - pr.top - th - 14;
    tip.style.left = Math.max(4, lx) + 'px';
    tip.style.top = Math.max(4, ly) + 'px';
  }

  _revealInOutput(e) {
    if (this._visible(this.r.docScroll)) {
      const n = this.v.nodes.get(e.id);
      if (n) { n.scrollIntoView({ block: 'center', behavior: 'smooth' }); n.classList.remove('flash'); void n.offsetWidth; n.classList.add('flash'); }
    }
    if (this._visible(this.r.streamScroll)) this.v.tokNodes[e.tok_start]?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  _bind() {
    const { overlay, doc, stream } = this.r;
    const idOf = (ev) => ev.target.dataset?.id;
    overlay.addEventListener('mouseover', (ev) => { const id = idOf(ev); if (id != null) this.highlight(+id); });
    overlay.addEventListener('mousemove', (ev) => { const id = idOf(ev); this._showTip(id != null ? this.els[+id] : null, ev.clientX, ev.clientY); });
    overlay.addEventListener('mouseleave', () => { this.highlight(null); this._showTip(null); });
    overlay.addEventListener('click', (ev) => { const id = idOf(ev); if (id != null) this._revealInOutput(this.els[+id]); });
    doc.addEventListener('mouseover', (ev) => {
      const n = ev.target.closest('.el');
      if (!n || !this.model) return;
      const e = this._boxedAncestor(this.els[+n.dataset.id]);
      this.highlight(e ? e.id : +n.dataset.id);
    });
    doc.addEventListener('mouseleave', () => this.highlight(null));
    doc.addEventListener('click', (ev) => {
      const n = ev.target.closest('.el');
      if (!n || !this.model) return;
      ev.stopPropagation();
      const e = this._boxedAncestor(this.els[+n.dataset.id]);
      if (e) this.keepBoxInView(e, true);
    });
    stream.addEventListener('mouseover', (ev) => {
      const i = ev.target.dataset?.i;
      if (i == null || !this.model) return;
      const e = this._boxedAncestor(this.els[this.model.tokens.el[+i]]);
      this.highlight(e ? e.id : null);
    });
    stream.addEventListener('mouseleave', () => this.highlight(null));
    stream.addEventListener('click', (ev) => {
      const i = ev.target.dataset?.i;
      if (i == null || !this.model) return;
      const e = this._boxedAncestor(this.els[this.model.tokens.el[+i]]);
      if (e) this.keepBoxInView(e, true);
    });
  }

  setLabels(on) { this.showLabels = on; this.render(); }

  /* element start tokens, for stepping in the replay */
  events() { return [...new Set(this.model.elements.map(appearTok))].sort((a, b) => a - b); }

  ticks() {
    const N = this.N || 1;
    return this.model.elements.filter((e) => e.depth <= 1).map((e) => ({ x: appearTok(e) / N, g: groupOf(e.type) }));
  }
}

/* Replay clock over a PageView whose model has tokens.ms. */
export class ReplayClock {
  constructor(view, onTick) {
    this.view = view; this.onTick = onTick;
    this.playing = false; this.speed = 4; this.t = 0; this.raf = 0; this.last = 0;
  }

  get ms() { return this.view.model?.tokens.ms || []; }
  totalMs() { const ms = this.ms; return ms.length ? ms[ms.length - 1] : 0; }

  seek(p) { this.view.setP(p); this.t = p > 0 ? (this.ms[p - 1] || 0) : 0; this.onTick?.(); }

  play() {
    if (!this.view.model || !this.view.N) return;
    if (this.view.p >= this.view.N) this.seek(0);
    this.playing = true;
    this.last = performance.now();
    cancelAnimationFrame(this.raf);
    this.raf = requestAnimationFrame((n) => this._tick(n));
    this.onTick?.();
  }

  pause() { this.playing = false; cancelAnimationFrame(this.raf); this.onTick?.(); }
  toggle() { this.playing ? this.pause() : this.play(); }

  _tick(now) {
    if (!this.playing) return;
    const dt = Math.min(now - this.last, 250);
    this.last = now;
    this.t += dt * this.speed;
    const ms = this.ms, N = ms.length;
    const p = upperBound(ms, this.t);
    if (p >= N) { this.t = N ? ms[N - 1] : 0; this.view.setP(N); this.pause(); return; }
    if (p !== this.view.p) this.view.setP(p);
    this.onTick?.();
    this.raf = requestAnimationFrame((n) => this._tick(n));
  }

  stepNext() {
    this.pause();
    const ev = this.view.events().find((x) => x >= this.view.p);
    this.seek(ev != null ? ev + 1 : this.view.N);
  }

  stepPrev() {
    this.pause();
    const evs = this.view.events().filter((x) => x + 1 < this.view.p);
    this.seek(evs.length ? evs[evs.length - 1] + 1 : 0);
  }

  rateAt() {
    const ms = this.ms, p = this.view.p;
    if (p < 2) return null;
    const t = ms[p - 1];
    const k = upperBound(ms, t - 1000);
    const span = Math.max(1, Math.min(1000, t - ms[Math.max(k - 1, 0)]));
    return Math.round((p - k) / (span / 1000));
  }
}
