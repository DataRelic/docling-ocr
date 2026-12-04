"""docling-ocr: local document ingest with Granite Docling V2.

    docling-ocr ingest report.pdf                     # all pages, default model (2B)
    docling-ocr ingest report.pdf --pages 1-5,9 --model 500m
    docling-ocr ingest scans/                         # every PDF/image in a folder (one document each)
    docling-ocr ingest --samples                      # the 12 sample pages as one-page documents
    docling-ocr list | show <doc> | export <doc> --out DIR | delete <doc> [--yes]
    docling-ocr bench                                 # writes docs/benchmarks.md (+ .json)
    docling-ocr serve                                 # local web app on http://127.0.0.1:8642

Repeating an ingest processes pending pages; add --retry-failed to include failed pages, or --force to redo
the selected pages.
"""

from __future__ import annotations

import argparse
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .engine import MAX_NEW_TOKENS, MODELS, default_model
from .server_logging import add_log_level


def _console() -> None:
    # Windows consoles may not encode every character the model emits; never crash on output.
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass


def _lib(args):
    from .library import Library

    return Library(args.library)


# ---------------------------------------------------------------------------- progress output
class Progress:
    """Turns ingest events into readable terminal lines."""

    def __init__(self, stream=sys.stdout):
        self.out = stream
        self.tty = stream.isatty()
        self.last_tick = 0.0
        self.doc_t0 = 0.0
        self.ticker = False

    def _line(self, s: str) -> None:
        if self.ticker:
            self.out.write("\r" + " " * 78 + "\r")
            self.ticker = False
        self.out.write(s + "\n")
        self.out.flush()

    def __call__(self, e: dict[str, Any]) -> None:
        t = e["type"]
        if t == "doc_started":
            self.doc_t0 = time.perf_counter()
            self._line(f"== {e['doc_id']}: {e['total']} page(s) to run, batch size {e['batch_size']}")
        elif t == "model_loading":
            self._line(f"   loading {e['model_id']} ...")
        elif t == "model_loaded":
            self._line(f"   model loaded in {e['load_s']:.1f}s")
        elif t == "page_started":
            self.cur = (e["index"], e["total"])
        elif t == "tokens":
            now = time.perf_counter()
            if now - self.last_tick > (0.5 if self.tty else 15):
                self.last_tick = now
                counts = ", ".join(f"p{p}:{c}" for p, c in list(e["counts"].items())[:8])
                msg = f"   ... generating {counts} tokens ({now - self.doc_t0:.0f}s)"
                if self.tty:
                    self.out.write("\r" + msg[:78].ljust(78))
                    self.out.flush()
                    self.ticker = True
                else:
                    self._line(msg)
        elif t == "page_finished":
            if e["status"] == "done":
                flags = (" TRUNCATED (hit max_new_tokens)" if e["truncated"] else "") + \
                        ("" if e.get("conversion_ok") else "  [docling-core conversion failed]")
                rate = (e["num_tokens"] / e["seconds"]) if e.get("seconds") else 0
                self._line(f"   page {e['page']:>4}  done  {e['num_tokens']:>6} tok  {e['seconds']:6.1f}s "
                           f"({rate:4.0f} tok/s)  {e['num_elements']:>3} elements{flags}")
            else:
                err = (e.get("error") or "").splitlines()[0][:100]
                self._line(f"   page {e['page']:>4}  FAILED  {err}")
        elif t == "exports_built":
            self._line(f"   exports: {len(e['files'])} files ({e['merge']})")
        elif t == "exports_failed":
            self._line(f"   exports FAILED: {e['error'][:200]}")
        elif t == "doc_finished":
            s = e["stats"]
            self._line(f"== {e['doc_id']}: {e['status']}  ({s['pages_done']}/{s['pages_total']} done, "
                       f"{s['pages_failed']} failed, {s['pages_truncated']} truncated, "
                       f"{s['pages_pending']} pending; {time.perf_counter() - self.doc_t0:.1f}s)")


# ---------------------------------------------------------------------------- commands
def cmd_ingest(args) -> int:
    from .ingest import IngestError, IngestOptions, ingest, sample_inputs

    lib = _lib(args)
    inputs: list[Any] = list(args.paths)
    if args.samples:
        inputs += sample_inputs()
    if not inputs:
        print("nothing to ingest: give file/folder paths or --samples", file=sys.stderr)
        return 2
    if (args.title or args.id) and len(inputs) != 1:
        print("--title/--id need exactly one input file", file=sys.stderr)
        return 2
    if args.title or args.id:
        inputs = [{"path": inputs[0], "title": args.title, "doc_id": args.id}]
    if args.record_timeline and args.batch_size > 1:
        print("note: --record-timeline forces batch size 1")
    opts = IngestOptions(model=args.model, prompt=args.prompt, pages=args.pages, batch_size=args.batch_size,
                         record_timeline=args.record_timeline, force=args.force, retry_failed=args.retry_failed,
                         max_new_tokens=args.max_new_tokens, build_exports=not args.no_exports)
    cancel = threading.Event()
    print(f"library: {lib.root.resolve()}")
    try:
        docs = ingest(lib, inputs, opts, on_event=Progress(), cancel=cancel)
    except IngestError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\ninterrupted: finished pages are saved; run the same command again to resume.")
        return 130
    bad = [d for d in docs if d["status"] not in ("done",)]
    return 1 if bad else 0


def cmd_list(args) -> int:
    lib = _lib(args)
    lib.reconcile_interrupted()
    docs = lib.list()
    if not docs:
        print(f"no documents in {lib.root.resolve()}")
        return 0
    print(f"{'id':42s} {'status':9s} {'pages':>9s} {'model':6s} {'updated':19s}  title")
    for d in docs:
        s = d.get("stats", {})
        pages = f"{s.get('pages_done', 0)}/{s.get('pages_total', 0)}"
        print(f"{d['id'][:42]:42s} {d['status']:9s} {pages:>9s} {d['model'].get('alias', '?')[:6]:6s} "
              f"{d['updated']:19s}  {d['title'][:60]}")
    return 0


def cmd_show(args) -> int:
    import json

    lib = _lib(args)
    lib.reconcile_interrupted()
    try:
        doc = lib.get(lib.resolve(args.doc))
    except KeyError as e:
        print(f"error: {e.args[0]}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(doc, ensure_ascii=False, indent=1))
        return 0
    s, src, run = doc["stats"], doc["source"], doc.get("run") or {}
    print(f"{doc['title']}  [{doc['id']}]")
    print(f"  status   {doc['status']}   ({s['pages_done']}/{s['pages_total']} pages done, {s['pages_failed']} failed, "
          f"{s['pages_truncated']} truncated, {s['conversion_failures']} docling-core conversion failures)")
    print(f"  source   {src['filename']} ({src['kind']}, {src['page_count']} page(s), sha256 {src['sha256'][:12]}...)")
    print(f"  model    {doc['model']['id']} (revision {(doc['model'].get('revision') or '?')[:12]})  prompt {doc['prompt']}")
    last = f"{run['wall_s']}s" if run.get("wall_s") is not None else "-"
    print(f"  timeline {'recorded' if doc.get('record_timeline') else 'off'}   tokens {s['num_tokens']}  "
          f"generation {s['gen_seconds']}s  last run {last} (batch size {run.get('batch_size') or '-'})")
    print(f"  folder   {lib.doc_dir(doc['id']).resolve()}")
    ex = doc.get("exports") or {}
    if ex.get("files"):
        print(f"  exports  {len(ex['files'])} files, {ex.get('tables', 0)} tables, {ex.get('figures', 0)} figures "
              f"({ex.get('merge')}), built {ex.get('built')}")
    elif ex.get("error"):
        print(f"  exports  FAILED: {ex['error'][:200]}")
    print(f"\n  {'page':>5s}  {'status':8s} {'tokens':>7s} {'sec':>7s} {'elems':>6s}  notes")
    for p in doc["pages"]:
        notes = []
        if p.get("truncated"):
            notes.append("truncated")
        if p.get("conversion_ok") is False:
            notes.append("conversion failed")
        if p.get("error"):
            notes.append(p["error"].splitlines()[0][:80])
        print(f"  {p['n']:>5d}  {p['status']:8s} {p.get('num_tokens') or '':>7} {p.get('seconds') or '':>7} "
              f"{p.get('num_elements') if p.get('num_elements') is not None else '':>6}  {'; '.join(notes)}")
    return 0


def cmd_export(args) -> int:
    from .exports import FORMATS, build_exports, copy_exports

    lib = _lib(args)
    try:
        doc_id = lib.resolve(args.doc)
    except KeyError as e:
        print(f"error: {e.args[0]}", file=sys.stderr)
        return 2
    formats = [f.strip() for f in args.format.split(",")] if args.format else None
    bad = [f for f in formats or [] if f not in FORMATS]
    if bad:
        print(f"unknown format(s) {bad}; choose from {list(FORMATS)}", file=sys.stderr)
        return 2
    doc = lib.get(doc_id)
    if not doc["stats"].get("pages_done"):
        print(f"{doc_id} has no finished pages yet", file=sys.stderr)
        return 1
    info = build_exports(lib, doc_id)
    print(f"rebuilt {lib.exports_dir(doc_id).resolve()}: {len(info['files'])} files ({info['merge']}); "
          f"pages missing: {info['pages_missing'] or 'none'}")
    if args.out:
        copied = copy_exports(lib, doc_id, Path(args.out), formats)
        for p in copied:
            print(f"  -> {p.resolve()}")
    return 0


def cmd_delete(args) -> int:
    lib = _lib(args)
    try:
        doc_id = lib.resolve(args.doc)
    except KeyError as e:
        print(f"error: {e.args[0]}", file=sys.stderr)
        return 2
    doc = lib.get(doc_id)
    if not args.yes:
        ans = input(f"Delete {doc_id} ({doc['title']}) and all its files? [y/N] ").strip().lower()
        if ans not in ("y", "yes"):
            print("not deleted")
            return 1
    lib.delete(doc_id)
    print(f"deleted {doc_id}")
    return 0


def cmd_bench(args) -> int:
    from .bench import main as bench_main

    return bench_main(args)


def cmd_serve(args) -> int:
    from . import serve

    serve.run(library=args.library, host=args.host, port=args.port, preload=args.preload, log_level=args.log_level)
    return 0


# ---------------------------------------------------------------------------- parser
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--library", metavar="DIR",
                        help="library folder (default: $DOCLINGOCR_HOME or ./library)")
    ap = argparse.ArgumentParser(prog="docling-ocr", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("ingest", parents=[common], help="process PDFs/images into the library")
    p.add_argument("paths", nargs="*", help="PDF or image files, or folders")
    p.add_argument("--samples", action="store_true", help="also ingest the 12 sample pages (scripts/fetch_samples.py)")
    p.add_argument("--model", default=default_model(),
                   help=f"{' | '.join(MODELS)} or a Hub id (default: 2b or $DOCLINGOCR_MODEL)")
    p.add_argument("--prompt", default="<doclang>", help="DocLang prompt, e.g. '<doclang> [<ocr>, <layout>]'")
    p.add_argument("--pages", help="page selection for PDFs, e.g. 1-5,9 (default: all)")
    p.add_argument("--batch-size", type=int, default=1, metavar="N",
                   help="pages per generate call (default 1); higher is faster and uses more VRAM. "
                        "Output can differ from batch size 1; source-text fidelity was comparable across "
                        "batch sizes on the evaluated pages (docs/benchmarks.md)")
    p.add_argument("--record-timeline", action="store_true", help="store the per-token timeline (forces batch size 1)")
    p.add_argument("--force", action="store_true", help="redo every selected page")
    p.add_argument("--retry-failed", action="store_true", help="also rerun pages that failed")
    p.add_argument("--max-new-tokens", type=int, default=MAX_NEW_TOKENS, help=argparse.SUPPRESS)
    p.add_argument("--title", help="document title (single input only)")
    p.add_argument("--id", help="document id (single input only). Default: a lowercase slug of the filename stem "
                                "(up to 40 characters; runs of other characters become '-'), then '-' and the first "
                                "eight hex digits of the source SHA-256; a stem with no ASCII letters or digits "
                                "uses 'doc'")
    p.add_argument("--no-exports", action="store_true", help="skip building exports at the end")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("list", parents=[common], help="list documents")
    p.set_defaults(func=cmd_list)

    p = sub.add_parser("show", parents=[common], help="show one document")
    p.add_argument("doc", help="document id (or unique prefix / exact title)")
    p.add_argument("--json", action="store_true", help="print document.json")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("export", parents=[common], help="rebuild exports (no GPU) and optionally copy them")
    p.add_argument("doc")
    p.add_argument("--format", help="comma list of md,html,json,doclang,tables,figures (default: all)")
    p.add_argument("--out", metavar="DIR", help="copy the exports to this folder")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("delete", parents=[common], help="delete a document and its files")
    p.add_argument("doc")
    p.add_argument("--yes", "-y", action="store_true", help="do not ask for confirmation")
    p.set_defaults(func=cmd_delete)

    p = sub.add_parser("bench", help="benchmark 2B vs 500M on a fixed page set")
    p.add_argument("--models", default="2b,500m")
    p.add_argument("--batch-sizes", default="1,4", help="comma list; 1 is always included")
    p.add_argument("--nist-pages", type=int, default=12)
    p.add_argument("--out", default="docs/benchmarks.md")
    p.add_argument("--limit", type=int, help="only the first N pages of the set (quick check)")
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("serve", parents=[common], help="start the local web app (ingest, browse, export)")
    p.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1: this machine only)")
    p.add_argument("--port", type=int, default=8642)
    p.add_argument("--preload", action="store_true", help="load the configured model at startup (default 2b)")
    add_log_level(p)
    p.set_defaults(func=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    _console()
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
