"""Local ingest centre: a FastAPI app over the document library with one GPU worker thread.

    docling-ocr serve                       # http://127.0.0.1:8642
    docling-ocr serve --library D:/docs --port 9000 --preload

Uploads (or re-runs) become jobs in a queue; one worker thread runs them through `run_document`
with a lazily loaded model (switching between 2B and 500M unloads the other). Every ingest event
is broadcast on one Server-Sent-Events stream (`/api/events`) together with job and progress
events, so all open screens stay live. On startup, documents left `running` by a killed process are
marked `interrupted` (their pending pages resume on the next run).
"""

from __future__ import annotations

import asyncio
import io
import itertools
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

from .doclang import DocLangParser, parse_tokens, pseudo_tokens
from .engine import MODELS, TASKS, Engine, build_prompt, default_model, model_alias, resolve_model, validate_prompt
from .exports import FORMATS, build_exports
from .ingest import IngestError, IngestOptions, PageSource, prepare_document, run_document
from .library import (
    IMAGE_EXT,
    PDF_EXT,
    Library,
    atomic_write_bytes,
    final_status,
    make_doc_id,
    now_iso,
    page_name,
    read_json,
    sha256_file,
)
from .server_logging import add_log_level, log_config
from .uploads import reconcile_upload_staging, stage_upload

log = logging.getLogger(__name__)

WEB = Path(__file__).resolve().parent / "web"
MAX_UPLOAD = 1024 * 1024 * 1024          # per file
THUMB_SIZE = (320, 420)
KEEP_FINISHED_JOBS = 50
FLUSH_S = 0.12                           # token events are coalesced to at most ~8 per second


# ---------------------------------------------------------------------------- helpers
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(10)), *(f"lpt{i}" for i in range(10))}


def sanitize_filename(name: str | None, max_len: int = 100) -> str:
    """A safe single path component for an uploaded file name (never a path, never empty)."""
    name = (name or "").replace("\\", "/").split("/")[-1]
    name = _BAD_CHARS.sub("_", name).strip(" .")
    stem, dot, ext = name.rpartition(".")
    if not dot:
        stem, ext = name, ""
    ext = re.sub(r"[^A-Za-z0-9]", "", ext)[:10].lower()
    stem = stem.strip(" ._") or "upload"
    if stem.split(".")[0].lower() in _RESERVED:
        stem = "_" + stem
    stem = stem[: max(1, max_len - len(ext) - 1)].rstrip(" .") or "upload"
    return f"{stem}.{ext}" if ext else stem


def sse(obj: dict[str, Any]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False, separators=(',', ':'))}\n\n"


_GPU_CACHE: dict[str, Any] = {"t": 0.0, "v": None}


def gpu_info() -> dict[str, Any] | None:
    """GPU name and memory via nvidia-smi (cheap, does not create a CUDA context). Cached for 3 s."""
    now = time.monotonic()
    if now - _GPU_CACHE["t"] < 3:
        return _GPU_CACHE["v"]
    v = None
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total,memory.used",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=4,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        line = out.stdout.strip().splitlines()[0] if out.returncode == 0 and out.stdout.strip() else ""
        if line:
            name, total, used = [x.strip() for x in line.split(",")[:3]]
            v = {"name": name, "memory_total_mb": int(float(total)), "memory_used_mb": int(float(used))}
    except Exception:  # noqa: BLE001 - no NVIDIA driver / tool: report no GPU
        v = None
    _GPU_CACHE.update(t=now, v=v)
    return v


# ---------------------------------------------------------------------------- events
class EventHub:
    """Fan-out of event dicts from worker threads to asyncio SSE subscribers."""

    def __init__(self) -> None:
        self._subs: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}
        self._lock = threading.Lock()
        self._seq = 0

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=10000)
        with self._lock:
            self._subs[q] = asyncio.get_running_loop()
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        with self._lock:
            self._subs.pop(q, None)

    def publish(self, ev: dict[str, Any]) -> None:
        with self._lock:
            self._seq += 1
            ev = {**ev, "seq": self._seq}
            for q, loop in list(self._subs.items()):
                try:
                    loop.call_soon_threadsafe(self._put, q, ev)
                except RuntimeError:  # loop closed
                    self._subs.pop(q)

    def _put(self, q: asyncio.Queue, ev: dict[str, Any]) -> None:
        with self._lock:
            if q not in self._subs:
                return
            if q.full():
                # End the stream immediately. EventSource will reconnect and receive a fresh hello.
                self._subs.pop(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)
            else:
                q.put_nowait(ev)


# ---------------------------------------------------------------------------- jobs
class CentreStopping(RuntimeError):
    pass


class LivePage:
    """Tokens of the page being generated one page at a time, parsed incrementally for the live view.

    `attempt` identifies one generation of the page: when a page is generated again in the same job
    (the page-by-page retry of a failed batch), the client sees a new attempt and starts over instead
    of appending the new tokens to the old ones. `batch` is true for a row of a batch (several pages
    generated together), false for a page generated on its own."""

    _attempts = itertools.count(1)

    def __init__(self, page: int, batch: bool = False):
        self.page = page
        self.batch = batch
        self.attempt = next(LivePage._attempts)
        self.parser = DocLangParser()
        self.text: list[str] = []
        self.special: list[bool] = []
        self.ms: list[float] = []
        self.sent = 0
        self.lock = threading.Lock()

    def feed(self, text: str, special: bool, ms: float | None) -> None:
        with self.lock:
            self.parser.feed(text, special)
            self.text.append(text)
            self.special.append(special)
            self.ms.append(ms or 0.0)

    def take(self) -> dict[str, Any] | None:
        with self.lock:
            n = len(self.text)
            elements = self.parser.take_dirty()
            if n == self.sent and not elements:
                return None
            s = self.sent
            out = {"page": self.page, "attempt": self.attempt, "batch": self.batch, "start": s, "text": self.text[s:n],
                   "special": self.special[s:n], "ms": self.ms[s:n], "kind": self.parser.kinds[s:n], "el": self.parser.token_el[s:n],
                   "elements": elements}
            self.sent = n
            return out

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {"page": self.page, "attempt": self.attempt, "batch": self.batch,
                    "tokens": {"text": list(self.text), "special": list(self.special), "ms": list(self.ms),
                               "kind": list(self.parser.kinds), "el": list(self.parser.token_el)},
                    "elements": self.parser.elements_json()}


class Job:
    def __init__(self, doc: dict[str, Any], opts: IngestOptions, kind: str):
        self.id = uuid.uuid4().hex[:10]
        self.doc_id = doc["id"]
        self.title = doc.get("title") or doc["id"]
        self.model = doc["model"]["id"]
        self.prompt = doc["prompt"]
        self.opts = opts
        self.kind = kind                       # ingest | rerun
        self.state = "queued"                  # queued | running | done | cancelled | failed
        self.created = time.time()
        self.started: float | None = None
        self.finished: float | None = None
        self.error: str | None = None
        self.doc_status: str | None = None
        self.cancel = threading.Event()
        self.lives: dict[int, LivePage] = {}     # pages being generated, with their tokens so far
        self._live_single: int | None = None     # the latest of them generated on its own
        self.progress: dict[str, Any] = {"phase": "queued", "total": None, "done": 0, "failed": 0,
                                         "current": [], "tokens": 0, "tok_s": None, "eta_s": None,
                                         "batch_size": 1 if opts.record_timeline else opts.batch_size}
        # bookkeeping for rates
        self._counts: dict[int, int] = {}
        self._finished_tokens = 0
        self._samples: deque[tuple[float, int]] = deque(maxlen=64)
        self._gen_t0: float | None = None
        self._last_flush = 0.0

    def public(self, position: int | None = None) -> dict[str, Any]:
        return {"id": self.id, "doc_id": self.doc_id, "title": self.title, "kind": self.kind,
                "state": self.state, "position": position, "model": self.model,
                "model_alias": model_alias(self.model), "prompt": self.prompt,
                "pages": self.opts.pages, "force": self.opts.force, "retry_failed": self.opts.retry_failed,
                "created": self.created, "started": self.started, "finished": self.finished,
                "error": self.error, "doc_status": self.doc_status, "progress": dict(self.progress),
                "live_page": self.live.page if self.live else None, "live_pages": sorted(self.lives)}

    @property
    def live(self) -> LivePage | None:
        """The live page to show by default: the page generated on its own, else the batch's first page."""
        lives = dict(self.lives)
        if self._live_single in lives:
            return lives[self._live_single]
        return lives[min(lives)] if lives else None

    @live.setter
    def live(self, value: LivePage | None) -> None:
        if value is None:
            self.lives = {}
            self._live_single = None
        else:
            self.lives[value.page] = value
            if not value.batch:
                self._live_single = value.page

    # progress maths
    def total_tokens(self) -> int:
        return self._finished_tokens + sum(self._counts.values())

    def update_rates(self) -> None:
        now = time.monotonic()
        tot = self.total_tokens()
        self._samples.append((now, tot))
        p = self.progress
        p["tokens"] = tot
        old = next((s for s in self._samples if now - s[0] <= 4.0), None)
        if old and now - old[0] > 0.3:
            p["tok_s"] = round((tot - old[1]) / (now - old[0]), 1)
        if self._gen_t0 is not None and p["done"] and p["total"]:
            per_page = (now - self._gen_t0) / p["done"]
            p["eta_s"] = round(per_page * (p["total"] - p["done"]), 1)


class IngestCentre:
    """Job queue + single GPU worker thread + event hub."""

    def __init__(self, lib: Library, engine_factory: Callable[[str], Any] = Engine):
        self.lib = lib
        self.engine_factory = engine_factory
        self.engine: Any = None
        self.engine_loading = False
        self.hub = EventHub()
        self.jobs: dict[str, Job] = {}
        self.queue: deque[str] = deque()
        self.current: Job | None = None
        self.cv = threading.Condition()
        self._reserved_docs: set[str] = set()
        self._pending_preload: str | None = None
        self._stop = False
        self._stop_complete = threading.Event()
        self._thread: threading.Thread | None = None

    # lifecycle
    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True, name="gpu-worker")
            self._thread.start()

    def stop(self) -> None:
        with self.cv:
            if self._stop:
                return
            self._stop = True
            log.info("Stopping ingest centre")
            if self.current:
                log.info("Cancellation requested for job %s during shutdown", self.current.id)
                self.current.cancel.set()
            queued = [self.jobs[job_id] for job_id in self.queue]
            self.queue.clear()
            self.cv.notify_all()
        # Ends the open event streams. Without this the server waits on them forever at shutdown:
        # uvicorn closes the listener on Ctrl+C, then waits for every connection to finish.
        log.info("Closing event streams")
        try:
            self.publish({"type": "shutdown"})
            for job in queued:
                log.info("Cancellation requested for queued job %s during shutdown", job.id)
                with self.reserve_document(job.doc_id):
                    self._cancel_unrun_job(job)
        finally:
            self._stop_complete.set()

    def join(self, timeout: float) -> None:
        """Give the running job a moment to stop at its next token and save the document."""
        deadline = time.monotonic() + timeout
        if self._stop and not self._stop_complete.wait(timeout):
            log.warning("Queue cancellation still active after %g s", timeout)
        if self._thread is not None:
            remaining = max(0, deadline - time.monotonic())
            log.info("Waiting up to %.1f s for the GPU worker", remaining)
            self._thread.join(remaining)
            if self._thread.is_alive():
                log.warning("GPU worker still active at shutdown")
            else:
                log.info("GPU worker stopped")

    # queries
    def position(self, job_id: str) -> int | None:
        try:
            return list(self.queue).index(job_id) + 1
        except ValueError:
            return None

    def job_public(self, job: Job) -> dict[str, Any]:
        return job.public(self.position(job.id))

    def jobs_public(self) -> list[dict[str, Any]]:
        with self.cv:
            jobs = list(self.jobs.values())
        order = {"running": 0, "queued": 1}
        jobs.sort(key=lambda j: (order.get(j.state, 2), self.position(j.id) or 0,
                                 -(j.finished or j.created)))
        return [self.job_public(j) for j in jobs]

    def active_job(self, doc_id: str) -> Job | None:
        with self.cv:
            for j in self.jobs.values():
                if os.path.normcase(j.doc_id) == os.path.normcase(doc_id) and j.state in ("queued", "running"):
                    return j
        return None

    def model_status(self) -> dict[str, Any]:
        e = self.engine
        mid = e.model_id if e is not None else None
        return {"id": mid, "alias": model_alias(mid) if mid else None,
                "loaded": bool(e is not None and e.loaded), "loading": self.engine_loading}

    def status(self) -> dict[str, Any]:
        with self.cv:
            queued = len(self.queue)
            running = self.current.id if self.current else None
        return {"app": "Docling OCR", "gpu": gpu_info(), "model": self.model_status(),
                "models": [{"alias": k, "id": v} for k, v in MODELS.items()], "default_model": model_alias(default_model()),
                "tasks": TASKS, "library": str(self.lib.root.resolve()),
                "queue": {"running": running, "queued": queued}}

    # mutations
    @contextmanager
    def reserve_document(self, doc_id: str):
        """Serialize request-side mutations and prevent the worker from claiming this document."""
        key = os.path.normcase(doc_id)
        with self.cv:
            self.cv.wait_for(lambda: key not in self._reserved_docs)
            self._reserved_docs.add(key)
        try:
            yield
        finally:
            with self.cv:
                self._reserved_docs.remove(key)
                self.cv.notify_all()

    def ensure_accepting(self) -> None:
        with self.cv:
            if self._stop:
                raise CentreStopping("the server is shutting down")

    def enqueue(self, doc: dict[str, Any], opts: IngestOptions, kind: str) -> Job:
        job = Job(doc, opts, kind)
        with self.cv:
            self.ensure_accepting()
            self.jobs[job.id] = job
            self.queue.append(job.id)
            self._trim()
            log.info("Job %s queued for %s (%s)", job.id, job.doc_id, job.kind)
            self.publish({"type": "job_queued", "doc_id": job.doc_id, "job": self.job_public(job)})
            self.cv.notify_all()
        return job

    def cancel(self, job_id: str) -> Job:
        with self.cv:
            doc_id = self.jobs[job_id].doc_id
        with self.reserve_document(doc_id):
            return self._cancel_reserved_job(job_id)

    def _cancel_reserved_job(self, job_id: str) -> Job:
        with self.cv:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            was_queued = job.state == "queued"
            if was_queued:
                if job_id not in self.queue:  # already being finalized
                    return job
                self.queue.remove(job_id)
            elif job.state == "running":
                job.cancel.set()
                job.progress["phase"] = "cancelling"
            if was_queued or job.state == "running":
                log.info("Cancellation requested for job %s", job.id)
        if was_queued:
            self._cancel_unrun_job(job)
        else:
            self.publish({"type": "job_progress", "doc_id": job.doc_id, "job": self.job_public(job)})
        return job

    def _cancel_unrun_job(self, job: Job) -> None:
        state = "cancelled"
        try:
            job.doc_status = self.finalize_unrun_doc(job.doc_id)
        except Exception as e:
            log.exception("Could not save cancelled document state for job %s (%s)", job.id, job.doc_id)
            job.error = f"{type(e).__name__}: {e}"[:2000]
            state = "failed"
        with self.cv:
            job.progress["phase"] = state
            job.finished = time.time()
            job.state = state
        self._log_finished(job)
        self.publish({"type": "job_finished", "doc_id": job.doc_id, "job": self.job_public(job)})
        self.publish({"type": "doc_updated", "doc_id": job.doc_id})

    def finalize_unrun_doc(self, doc_id: str) -> str | None:
        try:
            doc = self.lib.get(doc_id)
        except KeyError:
            return None
        if doc["status"] in ("queued", "running"):
            pending = any(p["status"] == "pending" for p in doc["pages"])
            doc["status"] = final_status(doc["pages"], cancelled=pending)
            self.lib.save(doc)
        return doc["status"]

    def _log_finished(self, job: Job) -> None:
        seconds = job.finished - job.started if job.started is not None else 0.0
        tokens = job.total_tokens()
        failed = job.progress["failed"]
        log.info("Job %s finished for %s: state=%s document=%s pages_done=%d pages_failed=%d "
                 "tokens=%d worker_seconds=%.2f tokens/s over worker time=%.1f",
                 job.id, job.doc_id, job.state, job.doc_status, job.progress["done"] - failed,
                 failed, tokens, seconds, tokens / seconds if seconds > 0 else 0)

    def _trim(self) -> None:
        done = sorted((j for j in self.jobs.values() if j.state not in ("queued", "running")),
                      key=lambda j: j.finished or 0)
        for j in done[: max(0, len(done) - KEEP_FINISHED_JOBS)]:
            self.jobs.pop(j.id, None)

    def publish(self, ev: dict[str, Any]) -> None:
        self.hub.publish(ev)

    def publish_status(self) -> None:
        self.publish({"type": "status", "status": self.status()})

    # worker
    def _work_ready(self) -> bool:
        return (self._stop or self._pending_preload is not None
                or bool(self.queue and os.path.normcase(self.jobs[self.queue[0]].doc_id) not in self._reserved_docs))

    def _loop(self) -> None:
        while True:
            with self.cv:
                self.cv.wait_for(self._work_ready)
                if self._stop:
                    return
                preload, self._pending_preload = self._pending_preload, None
                if preload is None:
                    job = self.jobs[self.queue.popleft()]
                    job.state, job.started = "running", time.time()
                    job.progress["phase"] = "starting"
                    self.current = job
            if preload is not None:
                self._load_preload(preload)
                continue
            log.info("Job %s started for %s", job.id, job.doc_id)
            self.publish({"type": "job_started", "doc_id": job.doc_id, "job": self.job_public(job)})
            self.publish_status()
            try:
                self._run(job)
            finally:
                with self.cv:
                    self.current = None
                    job.finished = time.time()
                    job.live = None
                self._log_finished(job)
                self.publish({"type": "job_finished", "doc_id": job.doc_id, "job": self.job_public(job)})
                self.publish({"type": "doc_updated", "doc_id": job.doc_id})
                self.publish_status()

    def _engine_for(self, model_id: str) -> Any:
        if self.engine is not None and self.engine.model_id != model_id:
            old, self.engine = self.engine, None
            try:
                old.unload()
                log.info("Model %s unloaded", old.model_id)
            except Exception:  # noqa: BLE001
                log.warning("Could not unload model %s", old.model_id, exc_info=True)
            self.publish_status()
        if self.engine is None:
            self.engine = self.engine_factory(model_id)
        return self.engine

    def preload(self, model: str | None = None) -> None:
        model_id = resolve_model(model)
        with self.cv:
            self.ensure_accepting()
            self._pending_preload = model_id
            self.cv.notify_all()

    def _load_preload(self, model_id: str) -> None:
        try:
            eng = self._engine_for(model_id)
            self.engine_loading = True
            self.publish_status()
            log.info("Loading model %s", eng.model_id)
            eng.load()
            log.info("Model %s loaded in %.2f s", eng.model_id, eng.load_s)
        except Exception:
            log.exception("Could not preload model %s", model_id)
        finally:
            self.engine_loading = False
            self.publish_status()

    def _run(self, job: Job) -> None:
        started = time.monotonic()
        try:
            doc = self.lib.get(job.doc_id)
            engine = self._engine_for(resolve_model(doc["model"]["id"]))
            doc = run_document(self.lib, job.doc_id, engine, job.opts,
                               on_event=lambda e: self._on_event(job, e), cancel=job.cancel)
            job.doc_status = doc["status"]
            job.state = "cancelled" if job.cancel.is_set() else "done"
            job.progress["phase"] = job.state
        except Exception as e:  # noqa: BLE001 - the job fails, the worker keeps going
            log.exception("Job %s failed for %s", job.id, job.doc_id)
            try:
                doc = self.lib.get(job.doc_id)
                if doc["status"] in ("running", "queued"):
                    if doc["status"] == "running" and (run := doc.get("run")) and not run.get("finished"):
                        run.update(finished=now_iso(), wall_s=round(time.monotonic() - started, 2))
                    doc["status"] = final_status(doc["pages"]) if doc["stats"].get("pages_done") else "failed"
                    self.lib.save(doc)
                job.doc_status = doc["status"]
            except Exception:  # noqa: BLE001
                log.exception("Could not save terminal document state for job %s (%s)", job.id, job.doc_id)
            job.state, job.error = "failed", f"{type(e).__name__}: {e}"[:2000]
            job.progress["phase"] = "failed"
        finally:
            self.engine_loading = False

    def _flush(self, job: Job, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - job._last_flush < FLUSH_S:
            return
        job._last_flush = now
        job.update_rates()
        for live in list(job.lives.values()):     # every page with new tokens, on the same cadence
            batch = live.take()
            if batch:
                self.publish({"type": "page_tokens", "doc_id": job.doc_id, "job_id": job.id, **batch})
        self.publish({"type": "job_progress", "doc_id": job.doc_id, "job": self.job_public(job)})

    def _on_event(self, job: Job, e: dict[str, Any]) -> None:
        t = e["type"]
        p = job.progress
        if t == "tokens":
            for k, v in e["counts"].items():
                job._counts[int(k)] = v
            if "text" in e:
                # Token text: one page generated on its own (batch size 1, a one-page chunk, the
                # page-by-page retry of a failed batch), or one row of a batch ("batch" set). Token 0
                # of a page that already has tokens starts a new attempt, so a retried page never
                # continues an earlier attempt's tokens.
                live = job.lives.get(e["page"])
                if live is None or (e["i"] == 0 and live.text):
                    live = LivePage(e["page"], batch=bool(e.get("batch")))
                    job.live = live
                live.feed(e["text"], e["special"], e.get("ms"))
            self._flush(job)
            return
        e = {**e, "job_id": job.id}
        if t == "doc_started":
            p.update(total=e["total"], done=0, batch_size=e["batch_size"], phase="generating")
            job._gen_t0 = time.monotonic()
        elif t == "model_loading":
            log.info("Loading model %s for job %s", e["model_id"], job.id)
            p["phase"] = "loading model"
            self.engine_loading = True
            self.publish_status()
        elif t == "model_loaded":
            log.info("Model %s loaded in %.2f s", e["model_id"], e["load_s"])
            p["phase"] = "generating"
            job._gen_t0 = time.monotonic()
            self.engine_loading = False
            self.publish_status()
        elif t == "page_started":
            p["current"] = sorted(set(p["current"]) | {e["page"]})
            if p["batch_size"] == 1:
                job.live = LivePage(e["page"])
        elif t == "page_finished":
            log.info("Job %s page %d finished: status=%s tokens=%s seconds=%s", job.id, e["page"], e["status"],
                     e.get("num_tokens"), e.get("seconds"))
            if e["page"] in job.lives:
                self._flush(job, force=True)
                job.lives.pop(e["page"], None)
            p["current"] = [n for n in p["current"] if n != e["page"]]
            job._counts.pop(e["page"], None)
            job._finished_tokens += e.get("num_tokens") or 0
            p["done"] += 1
            if e["status"] == "failed":
                p["failed"] += 1
            if p["total"] and p["done"] >= p["total"]:
                p["phase"] = "exporting"
        elif t == "doc_finished":
            job.live = None      # pages a cancel interrupted
        if job.cancel.is_set():     # keep showing it; the run stops at the next token
            p["phase"] = "cancelling"
        self.publish(e)
        if t in ("doc_started", "page_started", "page_finished", "model_loaded"):
            self._flush(job, force=True)


# ---------------------------------------------------------------------------- request bodies
class RunBody(BaseModel):
    model: str | None = None
    prompt: str | None = None
    tasks: list[str] | None = None
    pages: str | None = None
    force: bool = False
    retry_failed: bool = False
    batch_size: int = 1
    record_timeline: bool = False


def _prompt_from(prompt: str | None, tasks: list[str] | None) -> str | None:
    if tasks is not None:
        return build_prompt([t for t in tasks if t])
    return validate_prompt(prompt) if prompt else None


# ---------------------------------------------------------------------------- app
def create_app(library: Library | str | Path | None = None, *, engine_factory: Callable[[str], Any] = Engine,
               start_worker: bool = True) -> FastAPI:
    lib = library if isinstance(library, Library) else Library(library)
    lib.root.mkdir(parents=True, exist_ok=True)
    interrupted = lib.reconcile_interrupted()
    staging = lib.root / ".uploads"
    reconcile_upload_staging(staging)
    centre = IngestCentre(lib, engine_factory)
    if start_worker:
        centre.start()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await run_in_threadpool(centre.stop)
        await run_in_threadpool(centre.join, 10)

    app = FastAPI(title="Docling OCR", lifespan=lifespan)
    app.state.centre = centre
    app.state.lib = lib
    app.state.interrupted = interrupted
    cache = lib.root / ".cache"

    def get_doc(doc_id: str) -> dict[str, Any]:
        try:
            return lib.get(doc_id)
        except (KeyError, ValueError):
            raise HTTPException(404, "document not found") from None

    @contextmanager
    def reserve_existing_doc(doc_id: str):
        # On Windows several path spellings can open the same document. Reserve its stored ID.
        canonical_id = get_doc(doc_id)["id"]
        with centre.reserve_document(canonical_id):
            yield get_doc(canonical_id)

    def doc_payload(doc: dict[str, Any], full: bool = True) -> dict[str, Any]:
        job = centre.active_job(doc["id"])
        out = dict(doc)
        out["job"] = centre.job_public(job) if job else None
        if full:
            out["folder"] = str(lib.doc_dir(doc["id"]).resolve())
            out["exports_folder"] = str(lib.exports_dir(doc["id"]).resolve())
            out["timelines"] = [p["n"] for p in doc["pages"] if lib.page_trace(doc["id"], p["n"]).is_file()]
        return out

    def check_page(doc: dict[str, Any], n: int) -> None:
        if not 1 <= n <= doc["source"]["page_count"]:
            raise HTTPException(404, "page out of range")

    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(CentreStopping)
    async def stopping_error(_: Request, exc: CentreStopping) -> JSONResponse:
        return JSONResponse({"error": str(exc)}, status_code=503)

    # ------------------------------------------------------------------ static
    @app.get("/")
    def index_page() -> Response:
        html = (WEB / "index.html").read_text(encoding="utf-8")
        stamp = max(int(p.stat().st_mtime) for p in WEB.rglob("*") if p.is_file())
        html = html.replace("__V__", str(stamp))
        return Response(html, media_type="text/html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.middleware("http")
    async def revalidate_static(request: Request, call_next):
        # ES modules import each other without a version query; make the browser revalidate them
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    # ------------------------------------------------------------------ status + events
    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        return centre.status()

    @app.get("/api/events")
    async def api_events(request: Request) -> StreamingResponse:
        centre.ensure_accepting()

        async def stream():
            with centre.cv:
                if centre._stop:
                    return
                q = centre.hub.subscribe()
            try:
                hello = {"type": "hello", "status": await run_in_threadpool(centre.status),
                         "jobs": centre.jobs_public()}
                yield "retry: 2000\n\n" + sse(hello)
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    if ev is None or ev["type"] == "shutdown":
                        return
                    yield sse(ev)
            finally:
                centre.hub.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ------------------------------------------------------------------ documents
    @app.get("/api/documents")
    def api_documents() -> dict[str, Any]:
        docs = [doc_payload(d, full=False) for d in lib.list()]
        docs.sort(key=lambda d: d.get("created", ""), reverse=True)
        return {"documents": docs}

    @app.get("/api/documents/{doc_id}")
    def api_document(doc_id: str) -> dict[str, Any]:
        return doc_payload(get_doc(doc_id))

    @app.delete("/api/documents/{doc_id}")
    def api_delete(doc_id: str) -> dict[str, Any]:
        with reserve_existing_doc(doc_id) as doc:
            doc_id = doc["id"]
            job = centre.active_job(doc_id)
            if job is not None:
                if job.state == "running":
                    raise HTTPException(409, "this document is being processed; cancel the job first")
                centre._cancel_reserved_job(job.id)
                if job.state == "queued":  # detached by shutdown, which will finalize it
                    raise CentreStopping("the server is shutting down")
            lib.delete(doc_id)
            shutil.rmtree(cache / "thumbs" / doc_id, ignore_errors=True)
            centre.publish({"type": "doc_deleted", "doc_id": doc_id})
        return {"ok": True}

    @app.get("/api/documents/{doc_id}/pages/{n}")
    def api_page(doc_id: str, n: int) -> dict[str, Any]:
        doc = get_doc(doc_id)
        check_page(doc, n)
        res = lib.read_page(doc_id, n)
        if res is None:
            raise HTTPException(404, "page not processed yet")
        out = {k: v for k, v in res.items() if k != "elements"}
        view = None
        if res.get("status") == "done":
            tp = lib.page_trace(doc_id, n)
            if tp.is_file():
                tr = read_json(tp)
                view = {"timeline": True, "tokens": tr["tokens"], "elements": res["elements"]}
            else:  # no recorded tokens: rebuild a token view from the stored DocLang
                toks = pseudo_tokens(res.get("doclang") or "")
                p = parse_tokens(toks)
                view = {"timeline": False, "elements": p.elements_json(),
                        "tokens": {"text": [t for t, _ in toks], "special": [s for _, s in toks],
                                   "kind": p.kinds, "el": p.token_el}}
        out["view"] = view
        return out

    @app.get("/api/documents/{doc_id}/pages/{n}/trace")
    def api_trace(doc_id: str, n: int) -> Response:
        doc = get_doc(doc_id)
        check_page(doc, n)
        p = lib.page_trace(doc_id, n)
        if not p.is_file():
            raise HTTPException(404, "no timeline recorded for this page")
        return FileResponse(p, media_type="application/json")

    def ensure_image(doc: dict[str, Any], n: int) -> Path:
        p = lib.page_image(doc["id"], n)
        if not p.is_file():
            src = PageSource(lib, doc)
            try:
                src.image(n)
            except Exception as e:  # noqa: BLE001
                log.exception("Could not render page %d for %s", n, doc["id"])
                raise HTTPException(500, f"could not render page: {e}") from e
            finally:
                src.close()
        return p

    @app.get("/api/documents/{doc_id}/pages/{n}/image")
    def api_page_image(doc_id: str, n: int) -> FileResponse:
        doc = get_doc(doc_id)
        check_page(doc, n)
        return FileResponse(ensure_image(doc, n), media_type="image/png", headers={"Cache-Control": "no-cache"})

    @app.get("/api/documents/{doc_id}/pages/{n}/thumb")
    def api_page_thumb(doc_id: str, n: int) -> FileResponse:
        doc = get_doc(doc_id)
        check_page(doc, n)
        src = ensure_image(doc, n)
        dst = cache / "thumbs" / doc_id / f"{page_name(n)}.jpg"
        if not dst.is_file() or dst.stat().st_mtime < src.stat().st_mtime:
            dst.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(src) as im:
                im = im.convert("RGB")
                im.thumbnail(THUMB_SIZE)
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=84)
            atomic_write_bytes(dst, buf.getvalue())
        return FileResponse(dst, media_type="image/jpeg", headers={"Cache-Control": "no-cache"})

    @app.get("/api/documents/{doc_id}/live")
    def api_live(doc_id: str, page: int | None = None) -> dict[str, Any]:
        """Tokens so far of `page` if it is being generated, else of the default live page; `page` in
        the answer says which page it is (null: none). `live_pages` lists every page in flight."""
        get_doc(doc_id)
        job = centre.active_job(doc_id)
        if job is None:
            return {"job_id": None, "page": None, "live_pages": []}
        live = job.lives.get(page) if page is not None else None
        live = live or job.live
        pages = sorted(job.lives)
        if live is None:
            return {"job_id": job.id, "page": None, "live_pages": pages}
        return {"job_id": job.id, "live_pages": pages, **live.snapshot()}

    # ------------------------------------------------------------------ exports
    def exports_root(doc_id: str) -> Path:
        get_doc(doc_id)
        return lib.exports_dir(doc_id)

    @app.post("/api/documents/{doc_id}/exports")
    def api_rebuild_exports(doc_id: str) -> dict[str, Any]:
        with reserve_existing_doc(doc_id) as doc:
            doc_id = doc["id"]
            job = centre.active_job(doc_id)
            if job is not None and job.state == "running":
                raise HTTPException(409, "this document is being processed")
            if not doc["stats"].get("pages_done"):
                raise HTTPException(409, "no finished pages to export yet")
            try:
                info = build_exports(lib, doc_id)
            except Exception as e:  # noqa: BLE001
                log.exception("Could not rebuild exports for %s", doc_id)
                raise HTTPException(500, f"export failed: {type(e).__name__}: {e}") from e
            centre.publish({"type": "exports_built", "doc_id": doc_id, "files": info["files"], "merge": info["merge"]})
        return info

    @app.get("/api/documents/{doc_id}/exports.zip")
    def api_exports_zip(doc_id: str, formats: str | None = None) -> Response:
        root = exports_root(doc_id)
        if not root.is_dir():
            raise HTTPException(404, "no exports built yet")
        wanted = [f.strip() for f in formats.split(",")] if formats else list(FORMATS)
        bad = [f for f in wanted if f not in FORMATS]
        if bad:
            raise HTTPException(400, f"unknown format(s) {bad}")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for f in wanted:
                p = root / FORMATS[f]
                files = sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else ([p] if p.is_file() else [])
                for x in files:
                    z.write(x, f"{doc_id}/{x.relative_to(root).as_posix()}")
        return Response(buf.getvalue(), media_type="application/zip",
                        headers={"Content-Disposition": f'attachment; filename="{doc_id}-exports.zip"'})

    @app.get("/api/documents/{doc_id}/exports/{path:path}")
    def api_export_file(doc_id: str, path: str, download: bool = False) -> FileResponse:
        root = exports_root(doc_id).resolve()
        try:
            p = (root / path).resolve()
            p.relative_to(root)
        except (ValueError, OSError):
            raise HTTPException(400, "bad path") from None
        if not p.is_file():
            raise HTTPException(404, "export file not found")
        name = f"{doc_id}-{p.name}" if p.name.startswith("document.") else p.name
        media = {".md": "text/markdown; charset=utf-8", ".doclang": "text/plain; charset=utf-8",
                 ".csv": "text/csv; charset=utf-8"}.get(p.suffix.lower())
        return FileResponse(p, media_type=media, filename=name if download else None,
                            content_disposition_type="attachment" if download else "inline",
                            headers={"Cache-Control": "no-cache"})

    # ------------------------------------------------------------------ ingest / jobs
    def options(model: str | None, prompt: str | None, pages: str | None, batch_size: int, record_timeline: bool,
                force: bool = False, retry_failed: bool = False) -> IngestOptions:
        try:
            resolve_model(model)  # None/empty -> the configured default
            prompt = validate_prompt(prompt or "<doclang>")
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        if not 1 <= batch_size <= 32:
            raise HTTPException(400, "batch size must be between 1 and 32")
        return IngestOptions(model=model or default_model(), prompt=prompt, pages=(pages or None), batch_size=batch_size,
                             record_timeline=record_timeline, force=force, retry_failed=retry_failed)

    def start_job(doc: dict[str, Any], opts: IngestOptions, kind: str) -> Job:
        doc = lib.get(doc["id"])
        if doc["status"] not in ("running",) and any(p["status"] == "pending" for p in doc["pages"]):
            doc["status"] = "queued"
            lib.save(doc)
        try:
            return centre.enqueue(doc, opts, kind)
        except CentreStopping:
            centre.finalize_unrun_doc(doc["id"])
            raise

    def submit_upload(path: Path, opts: IngestOptions) -> dict[str, Any]:
        doc_id = make_doc_id(path.name, sha256_file(path))
        with centre.reserve_document(doc_id):
            centre.ensure_accepting()
            if centre.active_job(doc_id) is not None:
                raise IngestError("this file is already queued or running")
            doc = prepare_document(lib, path, opts, doc_id=doc_id, title=None if lib.exists(doc_id) else path.stem,
                                   origin={"upload": path.name})
            return centre.job_public(start_job(doc, opts, "ingest"))

    @app.post("/api/ingest")
    async def api_ingest(files: list[UploadFile] = File(...), model: str | None = Form(None),
                         prompt: str | None = Form(None), tasks: str | None = Form(None),
                         pages: str | None = Form(None), batch_size: int = Form(1),
                         record_timeline: bool = Form(False)) -> dict[str, Any]:
        centre.ensure_accepting()
        if tasks is not None:
            try:
                prompt = build_prompt([t.strip() for t in tasks.split(",") if t.strip()])
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
        opts = options(model, prompt, pages, batch_size, record_timeline)
        jobs, errors = [], []
        for up in files:
            name = sanitize_filename(up.filename)
            ext = Path(name).suffix.lower()
            if ext not in PDF_EXT | IMAGE_EXT:
                errors.append({"file": up.filename, "error": "unsupported file type (PDF or image expected)"})
                continue
            try:
                with stage_upload(staging, name) as dst:
                    size = 0
                    with open(dst, "wb") as f:
                        while chunk := await up.read(1 << 20):
                            size += len(chunk)
                            if size > MAX_UPLOAD:
                                raise IngestError("file too large (max 1 GB)")
                            f.write(chunk)
                    if size == 0:
                        raise IngestError("empty file")
                    file_opts = IngestOptions(**{**opts.__dict__, "pages": opts.pages if ext in PDF_EXT else None})
                    try:
                        jobs.append(await run_in_threadpool(submit_upload, dst, file_opts))
                    except IngestError as e:
                        msg = str(e)
                        if "use --force" in msg:
                            msg = msg.split(";")[0] + "; open it and use Re-run to change model or prompt"
                        raise IngestError(msg) from None
            except CentreStopping as e:
                if not jobs:
                    raise
                errors.append({"file": up.filename, "error": str(e)})
            except (IngestError, ValueError) as e:
                errors.append({"file": up.filename, "error": str(e)})
            except Exception as e:  # noqa: BLE001
                log.exception("Could not ingest upload %r", up.filename)
                errors.append({"file": up.filename, "error": f"could not read file: {type(e).__name__}: {e}"})
        if not jobs and errors:
            return JSONResponse({"jobs": [], "errors": errors, "error": errors[0]["error"]}, status_code=400)
        return {"jobs": jobs, "errors": errors}

    @app.post("/api/documents/{doc_id}/run")
    def api_run(doc_id: str, body: RunBody) -> dict[str, Any]:
        centre.ensure_accepting()
        with reserve_existing_doc(doc_id) as doc:
            centre.ensure_accepting()
            doc_id = doc["id"]
            if centre.active_job(doc_id) is not None:
                raise HTTPException(409, "this document already has a queued or running job")
            try:
                prompt = _prompt_from(body.prompt, body.tasks) or doc["prompt"]
            except ValueError as e:
                raise HTTPException(400, str(e)) from e
            opts = options(body.model or doc["model"]["id"], prompt, body.pages, body.batch_size,
                           body.record_timeline, force=body.force, retry_failed=body.retry_failed)
            try:
                doc = prepare_document(lib, lib.source_path(doc), opts, doc_id=doc_id)
            except (IngestError, ValueError) as e:
                msg = str(e).replace("use --force", "choose a full re-run")
                raise HTTPException(400, msg) from e
            return {"job": centre.job_public(start_job(doc, opts, "rerun"))}

    @app.get("/api/jobs")
    def api_jobs() -> dict[str, Any]:
        return {"jobs": centre.jobs_public()}

    @app.post("/api/jobs/{job_id}/cancel")
    def api_cancel(job_id: str) -> dict[str, Any]:
        try:
            job = centre.cancel(job_id)
        except KeyError:
            raise HTTPException(404, "unknown job") from None
        return {"job": centre.job_public(job)}

    return app


def run(library: str | Path | None = None, host: str = "127.0.0.1", port: int = 8642, preload: bool = False,
        log_level: str = "INFO") -> None:
    import uvicorn

    log_level = log_level.upper()
    if log_level != "DEBUG":
        from transformers.utils import logging as transformers_logging

        # Transformers also disables Hugging Face Hub download bars through this API.
        transformers_logging.disable_progress_bar()

    centre: IngestCentre | None = None

    def make_app() -> FastAPI:
        nonlocal centre
        app = create_app(library)
        centre = app.state.centre
        log.info("Serving library %s", centre.lib.root.resolve())
        log.info("Documents marked interrupted: %s", ", ".join(app.state.interrupted) or "none")
        if preload:
            centre.preload()
        return app

    class Server(uvicorn.Server):
        def handle_exit(self, sig, frame):
            # Ctrl+C: cancel the running job and end the event streams right away. The lifespan
            # shutdown would do it too, but uvicorn only gets there once every connection is closed.
            # Off the signal handler's thread, because stop() takes locks.
            if not self.should_exit and centre is not None:
                threading.Thread(target=centre.stop, daemon=True, name="stop").start()
            super().handle_exit(sig, frame)

    server = Server(uvicorn.Config(make_app, factory=True, host=host, port=port,
                                   log_config=log_config(log_level, __name__), timeout_graceful_shutdown=5))
    server.run()
    if not server.started:
        sys.exit(3)


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m doclingocr.serve")
    ap.add_argument("--library", metavar="DIR")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8642)
    ap.add_argument("--preload", action="store_true")
    add_log_level(ap)
    a = ap.parse_args()
    run(a.library, a.host, a.port, a.preload, a.log_level)


if __name__ == "__main__":
    main()
