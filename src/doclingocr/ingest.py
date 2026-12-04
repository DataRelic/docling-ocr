"""Ingest pipeline: input files -> library documents -> per-page results -> exports.

    from doclingocr.library import Library
    from doclingocr.ingest import IngestOptions, ingest
    docs = ingest(Library(), ["report.pdf"], IngestOptions(pages="1-5", batch_size=4), on_event=print)

Per document: register it (copy source, choose pages), render pages lazily at 144 DPI, run the model
(one page, or `batch_size` pages per generate call), parse, save each page as soon as it finishes,
then build the exports. Re-running on an existing document resumes it: only pages that are not
`done` run (`retry_failed` includes failed pages, `force` redoes everything).

Events (`on_event(dict)`, every dict has "type" and "doc_id"):
  doc_started    {pages: [n...], total, batch_size}
  model_loading  {model_id}                    model_loaded {model_id, load_s}
  page_started   {page, index, total}          (index = 1-based position in this run)
  tokens         {counts: {page: n_tokens}}    a batch's progress, every step
                 {counts, page, i, text, special, ms[, batch]}  each generated token (batch: true for
                                               a row of a batch)
  page_finished  {page, status, truncated, error, num_tokens, seconds, num_elements}
  exports_built  {files, merge}                exports_failed {error}
  doc_finished   {status, stats}
Cancel cooperatively with a threading.Event: the current generate call stops at the next token, the
interrupted pages stay pending, and the document is marked `cancelled`.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from .engine import (
    MAX_NEW_TOKENS,
    Engine,
    GenResult,
    _cached_revision,
    default_model,
    model_alias,
    resolve_model,
    validate_prompt,
)
from .library import (
    DATA,
    IMAGE_EXT,
    PAGE_DPI,
    PDF_EXT,
    PDFIUM_LOCK,
    SCHEMA_VERSION,
    Library,
    atomic_write_bytes,
    final_status,
    make_doc_id,
    now_iso,
    page_name,
    parse_page_ranges,
    pdf_page_count,
    read_json,
    sha256_file,
    source_kind,
)
from .results import deserialize, gen_stats, generation_info, parse_info, parse_result, raw_doclang, token_columns

EventCallback = Callable[[dict[str, Any]], None]
MAX_IMAGE_SIDE = 6000
log = logging.getLogger(__name__)


class IngestError(Exception):
    pass


@dataclass
class IngestOptions:
    model: str = field(default_factory=default_model)  # "2b" | "500m" | Hub id; default: $DOCLINGOCR_MODEL or 2b
    prompt: str = "<doclang>"
    pages: str | None = None          # "1-5,9"; None = all (or the document's existing selection)
    batch_size: int = 1
    record_timeline: bool = False     # forces batch_size 1
    force: bool = False               # redo every selected page
    retry_failed: bool = False        # also rerun failed pages
    max_new_tokens: int = MAX_NEW_TOKENS
    build_exports: bool = True


# ---------------------------------------------------------------------------- inputs
def expand_inputs(paths: list[str | Path]) -> list[Path]:
    """Files as given; folders -> their PDFs/images (non-recursive, sorted)."""
    out: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            out += sorted(f for f in p.iterdir() if f.is_file() and f.suffix.lower() in PDF_EXT | IMAGE_EXT)
        elif p.is_file():
            source_kind(p)  # raises for unsupported types
            out.append(p)
        else:
            raise IngestError(f"not found: {p}")
    return out


def sample_inputs() -> list[dict[str, Any]]:
    """The 12 sample pages from scripts/fetch_samples.py as (path, id, title, origin) entries."""
    manifest = DATA / "samples" / "manifest.json"
    if not manifest.is_file():
        raise IngestError("no samples; run: uv run python scripts/fetch_samples.py")
    out = []
    for m in read_json(manifest):
        if m.get("kind", "page") != "page":
            continue
        out.append({"path": DATA / m["image"], "doc_id": m["id"], "title": m["title"],
                    "origin": {"sample": m["id"], "source_url": m.get("source_url"), "page": m.get("page"),
                               "license": m.get("license"), "attribution": m.get("attribution")}})
    return out


# ---------------------------------------------------------------------------- documents
def prepare_document(lib: Library, path: Path, opts: IngestOptions, *, doc_id: str | None = None,
                     title: str | None = None, origin: dict[str, Any] | None = None) -> dict[str, Any]:
    """Create the document (or reopen it for resume) and select/reset pages. No GPU needed."""
    model_id = resolve_model(opts.model)
    prompt = validate_prompt(opts.prompt)
    kind = source_kind(path)
    sha = sha256_file(path)
    doc_id = doc_id or make_doc_id(path.name, sha)
    page_count = pdf_page_count(path) if kind == "pdf" else 1
    if lib.exists(doc_id):
        doc = lib.get(doc_id)
        if doc["source"]["sha256"] != sha:
            raise IngestError(f"document {doc_id} exists with a different source file")
        if doc.get("schema_version") != SCHEMA_VERSION:
            raise IngestError(f"document {doc_id} has schema {doc.get('schema_version')}, expected {SCHEMA_VERSION}")
        changed = doc["model"]["id"] != model_id or doc["prompt"] != prompt
        if changed and not opts.force:
            raise IngestError(f"document {doc_id} was processed with {doc['model']['id']} / {doc['prompt']!r}; "
                              f"use --force to redo it with {model_id} / {prompt!r}")
        requested = parse_page_ranges(opts.pages, page_count) if opts.pages else None
        if changed:
            doc["model"] = {"id": model_id, "alias": model_alias(model_id), "revision": _cached_revision(model_id)}
            doc["prompt"] = prompt
            for p in doc["pages"]:  # results from another model/prompt must not be mixed in
                lib.reset_page(doc, p["n"])
        if requested is not None:
            lib.set_pages(doc, requested)
        if title:
            doc["title"] = title
        doc["record_timeline"] = bool(opts.record_timeline or doc.get("record_timeline"))
    else:
        requested = parse_page_ranges(opts.pages, page_count)
        doc = lib.create(path, doc_id=doc_id, title=title, pages=requested,
                         page_count=page_count, kind=kind, sha256=sha,
                         model={"id": model_id, "alias": model_alias(model_id), "revision": _cached_revision(model_id)},
                         prompt=prompt, record_timeline=opts.record_timeline, origin=origin)
    selected = set(requested) if requested is not None else {p["n"] for p in doc["pages"]}
    for p in doc["pages"]:
        if p["n"] in selected and (opts.force or (opts.retry_failed and p["status"] == "failed")):
            lib.reset_page(doc, p["n"])
    lib.save(doc)
    return doc


def pages_to_run(doc: dict[str, Any], opts: IngestOptions) -> list[int]:
    return [p["n"] for p in doc["pages"] if p["status"] == "pending"]


class PageSource:
    """Renders/loads page images on demand, caching them as pages/NNNN.png."""

    def __init__(self, lib: Library, doc: dict[str, Any]):
        self.lib, self.doc = lib, doc
        self.src = lib.source_path(doc)
        self._pdf = None

    def image(self, n: int) -> Image.Image:
        out = self.lib.page_image(self.doc["id"], n)
        if out.is_file():
            with Image.open(out) as im:
                return im.convert("RGB")
        if self.doc["source"]["kind"] == "pdf":
            with PDFIUM_LOCK:
                if self._pdf is None:
                    import pypdfium2 as pdfium

                    self._pdf = pdfium.PdfDocument(str(self.src))
                page = self._pdf[n - 1]
                try:
                    img = page.render(scale=PAGE_DPI / 72).to_pil().convert("RGB")
                finally:
                    page.close()
        else:
            with Image.open(self.src) as im:
                img = im.convert("RGB")
            if max(img.size) > MAX_IMAGE_SIDE:
                img.thumbnail((MAX_IMAGE_SIDE, MAX_IMAGE_SIDE))
        import io

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        atomic_write_bytes(out, buf.getvalue())
        return img

    def close(self) -> None:
        if self._pdf is not None:
            with PDFIUM_LOCK:
                self._pdf.close()
            self._pdf = None


# ---------------------------------------------------------------------------- page results
def _image_info(lib: Library, doc: dict[str, Any], n: int, img: Image.Image) -> dict[str, Any]:
    p = lib.page_image(doc["id"], n)
    return {"file": p.name, "width": img.width, "height": img.height,
            "dpi": PAGE_DPI if doc["source"]["kind"] == "pdf" else None, "sha256": sha256_file(p)}


def build_page_result(doc: dict[str, Any], n: int, gen: GenResult, image: dict[str, Any],
                      max_new_tokens: int, timeline: bool) -> tuple[dict[str, Any], dict[str, Any] | None]:
    p = parse_result(gen)
    elements = p.elements_json()
    raw = raw_doclang(gen)
    conv: dict[str, Any] = {"ok": False, "repaired": False, "error": None}
    md = html = None
    try:
        ddoc, repaired = deserialize(raw)
        md, html = ddoc.export_to_markdown(), ddoc.export_to_html()
        conv.update(ok=True, repaired=repaired)
    except Exception as e:  # noqa: BLE001 - conversion failures are recorded, never fatal
        log.debug("Conversion failed for %s page %d", doc["id"], n, exc_info=True)
        conv["error"] = f"{type(e).__name__}: {e}"[:2000]
    result = {
        "schema_version": SCHEMA_VERSION, "doc_id": doc["id"], "page": n,
        "status": "done", "error": None, "truncated": gen.stop_reason == "max_new_tokens",
        "created": now_iso(), "model": doc["model"], "prompt": doc["prompt"], "image": image, "grid": 512,
        "generation": generation_info(gen, max_new_tokens), "stats": gen_stats(gen, elements),
        "doclang": raw, "elements": elements, "parse": parse_info(p),
        "conversion": conv, "markdown": md, "html": html, "has_timeline": timeline,
    }
    trace = None
    if timeline:
        trace = {"schema_version": SCHEMA_VERSION, "doc_id": doc["id"], "page": n, "model": doc["model"],
                 "prompt": doc["prompt"], "grid": 512, "tokens": token_columns(gen, p)}
    return result, trace


def failed_page_result(doc: dict[str, Any], n: int, error: str, image: dict[str, Any] | None) -> dict[str, Any]:
    return {"schema_version": SCHEMA_VERSION, "doc_id": doc["id"], "page": n, "status": "failed",
            "error": error[:4000], "truncated": False, "created": now_iso(), "model": doc["model"],
            "prompt": doc["prompt"], "image": image, "stats": {}, "conversion": {"ok": None}}


# ---------------------------------------------------------------------------- running
def run_document(lib: Library, doc_id: str, engine: Engine, opts: IngestOptions,
                 on_event: EventCallback | None = None, cancel: threading.Event | None = None) -> dict[str, Any]:
    """Process the document's pending pages, saving each page as it finishes; then build exports."""
    emit = on_event or (lambda e: None)
    doc = lib.get(doc_id)
    if resolve_model(doc["model"]["id"]) != engine.model_id:
        raise IngestError(f"document {doc_id} uses {doc['model']['id']}, engine has {engine.model_id}")
    timeline = bool(doc.get("record_timeline"))
    bs = 1 if timeline else max(1, int(opts.batch_size))
    todo = pages_to_run(doc, opts)
    total = len(todo)
    cancelled = False
    failed = False
    source = PageSource(lib, doc)
    started = time.perf_counter()
    doc["status"] = "running"
    doc["run"] = {"started": now_iso(), "finished": None, "batch_size": bs, "pages": total, "wall_s": None,
                  "pid": os.getpid(), "host": socket.gethostname()}
    lib.save(doc)
    try:
        emit({"type": "doc_started", "doc_id": doc_id, "pages": todo, "total": total, "batch_size": bs})
        if todo and not engine.loaded:
            emit({"type": "model_loading", "doc_id": doc_id, "model_id": engine.model_id})
            engine.load()
            emit({"type": "model_loaded", "doc_id": doc_id, "model_id": engine.model_id, "load_s": engine.load_s})
        if engine.revision:
            doc["model"]["revision"] = engine.revision

        for k in range(0, total, bs):
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            chunk = todo[k:k + bs]
            imgs, infos = {}, {}
            for n in chunk:
                try:
                    imgs[n] = source.image(n)
                    infos[n] = _image_info(lib, doc, n, imgs[n])
                except Exception as e:  # noqa: BLE001 - an unreadable page fails alone
                    log.warning("Rendering failed for %s page %d", doc_id, n, exc_info=True)
                    res = failed_page_result(doc, n, f"render failed: {type(e).__name__}: {e}", None)
                    lib.write_page(doc, n, res)
                    emit(_finished_event(doc_id, n, res))
            runnable = [n for n in chunk if n in imgs]
            for j, n in enumerate(runnable):
                emit({"type": "page_started", "doc_id": doc_id, "page": n, "index": k + j + 1, "total": total})
            if not runnable:
                continue
            results = _generate(engine, doc, runnable, imgs, opts, timeline, cancel, emit)
            for n in runnable:
                gen_or_err = results[n]
                if isinstance(gen_or_err, GenResult) and gen_or_err.stop_reason == "cancelled":
                    cancelled = True        # interrupted page stays pending
                    continue
                if isinstance(gen_or_err, GenResult):
                    res, trace = build_page_result(doc, n, gen_or_err, infos[n], opts.max_new_tokens, timeline)
                else:
                    res, trace = failed_page_result(doc, n, gen_or_err, infos[n]), None
                lib.write_page(doc, n, res, trace)
                emit(_finished_event(doc_id, n, res))
            if cancelled:
                break
    except KeyboardInterrupt:
        cancelled = True
        raise
    except Exception:
        failed = True
        raise
    finally:
        try:
            source.close()
        finally:
            doc["status"] = ("failed" if failed and not doc["stats"]["pages_done"]
                             else final_status(doc["pages"], cancelled=cancelled))
            doc["run"].update(finished=now_iso(), wall_s=round(time.perf_counter() - started, 2))
            lib.save(doc)
    if opts.build_exports and doc["stats"]["pages_done"]:
        from .exports import build_exports

        try:
            info = build_exports(lib, doc_id)
            doc = lib.get(doc_id)
            emit({"type": "exports_built", "doc_id": doc_id, "files": info["files"], "merge": info["merge"]})
        except Exception as e:  # noqa: BLE001 - exports can be rebuilt later with `export`
            log.warning("Automatic export failed for %s", doc_id, exc_info=True)
            doc = lib.get(doc_id)
            doc["exports"] = {"error": f"{type(e).__name__}: {e}"}
            lib.save(doc)
            emit({"type": "exports_failed", "doc_id": doc_id, "error": doc["exports"]["error"]})
    emit({"type": "doc_finished", "doc_id": doc_id, "status": doc["status"], "stats": doc["stats"]})
    return doc


def _finished_event(doc_id: str, n: int, res: dict[str, Any]) -> dict[str, Any]:
    s = res.get("stats") or {}
    return {"type": "page_finished", "doc_id": doc_id, "page": n, "status": res["status"],
            "truncated": res.get("truncated", False), "error": res.get("error"),
            "num_tokens": s.get("num_tokens"), "seconds": s.get("total_s"), "num_elements": s.get("num_elements"),
            "conversion_ok": (res.get("conversion") or {}).get("ok")}


def _generate(engine: Engine, doc: dict[str, Any], pages: list[int], imgs: dict[int, Image.Image],
              opts: IngestOptions, timeline: bool, cancel: threading.Event | None,
              emit: EventCallback) -> dict[int, GenResult | str]:
    """GenResult per page, or an error string. A failing batch is retried page by page."""
    doc_id, prompt = doc["id"], doc["prompt"]
    out: dict[int, GenResult | str] = {}
    if len(pages) > 1:
        def progress(counts: list[int]) -> None:
            emit({"type": "tokens", "doc_id": doc_id, "counts": dict(zip(pages, counts))})

        def row_token(row: int, i: int, tok) -> None:
            n = pages[row]
            emit({"type": "tokens", "doc_id": doc_id, "counts": {n: i + 1}, "page": n, "i": i,
                  "text": tok.text, "special": tok.special, "ms": tok.ms, "batch": True})

        try:
            gens = engine.generate_batch([imgs[n] for n in pages], prompt, max_new_tokens=opts.max_new_tokens,
                                         stop_event=cancel, on_progress=progress, on_row_token=row_token)
            return dict(zip(pages, gens))
        except KeyboardInterrupt:
            raise
        except Exception:  # noqa: BLE001 - e.g. out of memory: fall back to one page at a time
            log.warning("Batch generation failed for %s pages %s, retrying individually", doc_id, pages, exc_info=True)
            _free_cuda()
    for n in pages:
        if cancel is not None and cancel.is_set():
            out[n] = GenResult(stop_reason="cancelled")
            continue

        def on_token(i: int, tok, n=n) -> None:
            emit({"type": "tokens", "doc_id": doc_id, "counts": {n: i + 1}, "page": n, "i": i,
                  "text": tok.text, "special": tok.special, "ms": tok.ms})

        try:
            out[n] = engine.generate(imgs[n], prompt, on_token=on_token, max_new_tokens=opts.max_new_tokens,
                                     stop_event=cancel)
        except KeyboardInterrupt:
            raise
        except Exception as e:  # noqa: BLE001 - the page fails, the run continues
            log.warning("Generation failed for %s page %d", doc_id, n, exc_info=True)
            out[n] = f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}"
            _free_cuda()
    return out


def _free_cuda() -> None:
    try:
        import torch

        torch.cuda.empty_cache()
    except Exception:  # noqa: BLE001
        log.debug("Could not clear the CUDA cache after a generation failure", exc_info=True)


# ---------------------------------------------------------------------------- top level
def ingest(lib: Library, inputs: list[str | Path | dict[str, Any]], opts: IngestOptions, *,
           engine: Engine | None = None, on_event: EventCallback | None = None,
           cancel: threading.Event | None = None) -> list[dict[str, Any]]:
    """Register every input as a document, then run them one after another with one loaded model.

    `inputs`: paths (files or folders), or dicts {path, doc_id?, title?, origin?} (see sample_inputs)."""
    entries: list[dict[str, Any]] = []
    for item in inputs:
        if isinstance(item, dict):
            entries.append(item)
        else:
            entries += [{"path": p} for p in expand_inputs([item])]
    model_id = resolve_model(opts.model)
    if engine is not None and engine.model_id != model_id:
        raise IngestError(f"engine has {engine.model_id}, options ask for {model_id}")
    docs = [prepare_document(lib, Path(e["path"]), opts, doc_id=e.get("doc_id"), title=e.get("title"),
                             origin=e.get("origin")) for e in entries]
    engine = engine or Engine(model_id)
    out = []
    for d in docs:
        if cancel is not None and cancel.is_set():
            break
        out.append(run_document(lib, d["id"], engine, opts, on_event=on_event, cancel=cancel))
    return out


__all__ = ["IngestOptions", "IngestError", "EventCallback", "expand_inputs", "sample_inputs", "prepare_document",
           "pages_to_run", "run_document", "ingest", "page_name"]
