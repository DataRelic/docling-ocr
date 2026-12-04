/* One EventSource for the whole app. Keeps the server status and the job list current and fans
 * every event out to the active screen. A `hello` event (on every (re)connect) carries a fresh
 * snapshot; screens refetch their data when they see it. */

export const store = { status: null, jobs: new Map(), connected: false, failed: false };
const listeners = new Set();

export function on(fn) { listeners.add(fn); return () => listeners.delete(fn); }

function emit(ev) {
  for (const fn of [...listeners]) {
    try { fn(ev); } catch (e) { console.error(e); }
  }
}

function apply(ev) {
  if (ev.type === 'hello') {
    store.status = ev.status;
    store.jobs = new Map(ev.jobs.map((j) => [j.id, j]));
    store.connected = true;
    store.failed = false;
  } else if (ev.type === 'status') {
    store.status = ev.status;
  } else if (ev.job) {
    store.jobs.set(ev.job.id, ev.job);
  } else if (ev.type === 'page_started' && ev.job_id) {
    // page_started carries no job; mark the page as current until the next job_progress
    const p = store.jobs.get(ev.job_id)?.progress;
    if (p) p.current = [...new Set([...(p.current || []), ev.page])];
  }
}

export function connect() {
  const es = new EventSource('/api/events');
  es.onmessage = (m) => {
    let ev;
    try { ev = JSON.parse(m.data); } catch (_) { return; }
    apply(ev);
    emit(ev);
  };
  es.onerror = () => {
    store.connected = false;
    store.failed = true;
    emit({ type: 'disconnected' });
  };
  return es;
}

export const isActive = (j) => j && (j.state === 'queued' || j.state === 'running');

export function jobs() {
  const all = [...store.jobs.values()];
  const rank = { running: 0, queued: 1 };
  return all.sort((a, b) => (rank[a.state] ?? 2) - (rank[b.state] ?? 2)
    || (isActive(a) ? a.created - b.created : (b.finished || b.created) - (a.finished || a.created)));
}

export function queuePosition(job) {
  if (job.state !== 'queued') return null;
  const q = jobs().filter((j) => j.state === 'queued');
  return q.findIndex((j) => j.id === job.id) + 1;
}

export function jobForDoc(docId) {
  return jobs().find((j) => j.doc_id === docId && isActive(j)) || null;
}

export function upsertJob(job) { if (job) store.jobs.set(job.id, job); }
