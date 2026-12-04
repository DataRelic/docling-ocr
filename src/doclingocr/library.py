"""Document library on disk: one folder per document, JSON metadata, atomic writes.

    <root>/<doc_id>/
      document.json          metadata, status, per-page summary, aggregate stats
      source/<file>          the original input file
      pages/0001.png         page image (PDF pages rendered at 144 DPI)
      pages/0001.json        page result (written when the page finishes)
      pages/0001.trace.json  token timeline, only with record_timeline
      exports/               document.md/.html/.json/.doclang, tables/*.csv, figures/*.png

Root: --library, else $DOCLINGOCR_HOME, else ./library.
Every JSON file is written to a temp file and renamed, so a killed run leaves complete files only;
pages without a page JSON are simply not done yet and are picked up by the next run.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import socket
import threading
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, Iterable

log = logging.getLogger(__name__)

SCHEMA_VERSION = 1
PAGE_DPI = 144
ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("DOCLINGOCR_DATA", ROOT / "data"))

# interrupted: was `running` in a process that no longer exists (killed); resumable like cancelled
DOC_STATUSES = ("queued", "running", "done", "partial", "failed", "cancelled", "interrupted")
PAGE_STATUSES = ("pending", "done", "failed")
PDF_EXT = {".pdf"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp", ".gif"}
SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,119}$")


# ---------------------------------------------------------------------------- small helpers
def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def default_root() -> Path:
    env = os.environ.get("DOCLINGOCR_HOME")
    return Path(env) if env else Path.cwd() / "library"


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _retry_permission_error[T](operation: Callable[[], T]) -> T:
    """Allow up to 20 attempts for Windows sharing conflicts during file replacement."""
    for _ in range(19):
        try:
            return operation()
        except PermissionError:
            time.sleep(0.05)
    return operation()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    try:
        _retry_permission_error(lambda: os.replace(tmp, path))
    except PermissionError:
        tmp.unlink(missing_ok=True)
        raise


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def write_json(path: Path, obj: Any, indent: int | None = None) -> None:
    sep = (",", ":") if indent is None else (",", ": ")
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent, separators=sep))


def read_json(path: Path) -> Any:
    return json.loads(_retry_permission_error(lambda: path.read_text(encoding="utf-8")))


def slugify(name: str, max_len: int = 40) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
    return s[:max_len].strip("-") or "doc"


def make_doc_id(filename: str, sha256: str) -> str:
    """Stable id: same file -> same document (so re-running ingest resumes it)."""
    return f"{slugify(Path(filename).stem)}-{sha256[:8]}"


def page_name(n: int) -> str:
    return f"{n:04d}"


def parse_page_ranges(spec: str | None, page_count: int) -> list[int]:
    """'1-5,9' -> [1,2,3,4,5,9] (1-based, sorted, unique). None/'' / 'all' -> every page.
    Open ranges '7-' and '-3' are allowed. Raises ValueError for anything out of range."""
    if spec is None or spec.strip().lower() in ("", "all"):
        return list(range(1, page_count + 1))
    out: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d*)\s*-\s*(\d*)", part)
        if m:
            a = int(m.group(1)) if m.group(1) else 1
            b = int(m.group(2)) if m.group(2) else page_count
        elif part.isdigit():
            a = b = int(part)
        else:
            raise ValueError(f"bad page range {part!r} (use e.g. 1-5,9)")
        if a < 1 or b > page_count or a > b:
            raise ValueError(f"page range {part!r} outside 1-{page_count}")
        out.update(range(a, b + 1))
    if not out:
        raise ValueError(f"empty page range {spec!r}")
    return sorted(out)


def source_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in PDF_EXT:
        return "pdf"
    if ext in IMAGE_EXT:
        return "image"
    raise ValueError(f"unsupported file type: {path.name} (PDF or image expected)")


# PDFium is not thread-safe: every pypdfium2 call in the process must hold this lock
# (the server renders thumbnails on request threads while the worker renders pages).
PDFIUM_LOCK = threading.RLock()


def pdf_page_count(path: Path) -> int:
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(str(path))
        try:
            return len(pdf)
        finally:
            pdf.close()


# ---------------------------------------------------------------------------- summaries
def page_summary(n: int, result: dict[str, Any] | None) -> dict[str, Any]:
    """The per-page entry kept in document.json (full result lives in pages/NNNN.json)."""
    if result is None:
        return {"n": n, "status": "pending"}
    s = result.get("stats", {})
    return {
        "n": n, "status": result["status"], "truncated": bool(result.get("truncated")),
        "error": result.get("error"), "num_tokens": s.get("num_tokens"), "seconds": s.get("total_s"),
        "num_elements": s.get("num_elements"), "conversion_ok": result.get("conversion", {}).get("ok"),
    }


def aggregate_stats(pages: list[dict[str, Any]]) -> dict[str, Any]:
    c = Counter(p["status"] for p in pages)
    done = [p for p in pages if p["status"] == "done"]
    return {
        "pages_total": len(pages),
        "pages_done": c.get("done", 0),
        "pages_failed": c.get("failed", 0),
        "pages_pending": c.get("pending", 0),
        "pages_truncated": sum(1 for p in pages if p.get("truncated")),
        "conversion_failures": sum(1 for p in done if p.get("conversion_ok") is False),
        "num_tokens": sum(p.get("num_tokens") or 0 for p in done),
        "gen_seconds": round(sum(p.get("seconds") or 0 for p in done), 2),
        "num_elements": sum(p.get("num_elements") or 0 for p in done),
    }


def final_status(pages: list[dict[str, Any]], cancelled: bool = False) -> str:
    st = aggregate_stats(pages)
    if cancelled:
        return "cancelled"
    if st["pages_total"] and st["pages_done"] == st["pages_total"]:
        return "done"
    if st["pages_done"] == 0 and st["pages_failed"] > 0 and st["pages_pending"] == 0:
        return "failed"
    if st["pages_done"] == 0 and st["pages_failed"] == 0:
        return "queued"
    return "partial"


# ---------------------------------------------------------------------------- library
class Library:
    def __init__(self, root: Path | str | None = None):
        self.root = Path(root) if root else default_root()

    # paths
    def doc_dir(self, doc_id: str) -> Path:
        if not SAFE_ID.match(doc_id):
            raise ValueError(f"bad document id {doc_id!r}")
        return self.root / doc_id

    def doc_json(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "document.json"

    def page_image(self, doc_id: str, n: int) -> Path:
        return self.doc_dir(doc_id) / "pages" / f"{page_name(n)}.png"

    def page_json(self, doc_id: str, n: int) -> Path:
        return self.doc_dir(doc_id) / "pages" / f"{page_name(n)}.json"

    def page_trace(self, doc_id: str, n: int) -> Path:
        return self.doc_dir(doc_id) / "pages" / f"{page_name(n)}.trace.json"

    def exports_dir(self, doc_id: str) -> Path:
        return self.doc_dir(doc_id) / "exports"

    def source_path(self, doc: dict[str, Any]) -> Path:
        return self.doc_dir(doc["id"]) / "source" / doc["source"]["filename"]

    # queries
    def exists(self, doc_id: str) -> bool:
        return SAFE_ID.match(doc_id) is not None and self.doc_json(doc_id).is_file()

    def ids(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(p.parent.name for p in self.root.glob("*/document.json"))

    def list(self) -> list[dict[str, Any]]:
        docs = []
        for i in self.ids():
            try:
                docs.append(self.get(i))
            except (KeyError, FileNotFoundError):  # deleted since ids() listed it
                continue
            except Exception:  # noqa: BLE001 - a broken folder must not hide the others
                log.warning("Could not read document %s in %s", i, self.root, exc_info=True)
        docs.sort(key=lambda d: d.get("created", ""))
        return docs

    def get(self, doc_id: str) -> dict[str, Any]:
        p = self.doc_json(doc_id)
        if not p.is_file():
            raise KeyError(doc_id)
        doc = read_json(p)
        if not isinstance(doc, dict):
            raise ValueError(f"expected a JSON object in {p}")
        return doc

    def resolve(self, ref: str) -> str:
        """Exact id, else a unique id prefix, else a unique (case-insensitive) title match."""
        if self.exists(ref):
            return ref
        ids = self.ids()
        hits = [i for i in ids if i.startswith(ref)]
        if len(hits) == 1:
            return hits[0]
        if not hits:
            hits = [d["id"] for d in self.list() if d.get("title", "").lower() == ref.lower()]
            if len(hits) == 1:
                return hits[0]
        if not hits:
            raise KeyError(f"no document matches {ref!r}")
        raise KeyError(f"{ref!r} is ambiguous: {', '.join(hits[:8])}")

    def read_page(self, doc_id: str, n: int) -> dict[str, Any] | None:
        p = self.page_json(doc_id, n)
        return read_json(p) if p.is_file() else None

    # mutations
    def create(self, src: Path, *, doc_id: str | None = None, title: str | None = None,
               pages: list[int], page_count: int, kind: str, sha256: str,
               model: dict[str, Any], prompt: str, record_timeline: bool,
               origin: dict[str, Any] | None = None) -> dict[str, Any]:
        doc_id = doc_id or make_doc_id(src.name, sha256)
        d = self.doc_dir(doc_id)
        (d / "source").mkdir(parents=True, exist_ok=True)
        (d / "pages").mkdir(exist_ok=True)
        dst = d / "source" / src.name
        if not dst.exists():
            tmp = dst.with_name(dst.name + ".tmp")
            shutil.copyfile(src, tmp)
            os.replace(tmp, dst)
        ts = now_iso()
        doc = {
            "schema_version": SCHEMA_VERSION,
            "id": doc_id,
            "title": title or src.stem,
            "source": {"filename": src.name, "sha256": sha256, "kind": kind,
                       "size_bytes": src.stat().st_size, "page_count": page_count,
                       "dpi": PAGE_DPI if kind == "pdf" else None, "origin": origin or {}},
            "created": ts, "updated": ts,
            "model": model, "prompt": prompt, "record_timeline": record_timeline,
            "status": "queued",
            "page_count": len(pages),
            "pages": [page_summary(n, None) for n in pages],
            "stats": {}, "run": {}, "exports": {},
        }
        self.save(doc)
        return doc

    def save(self, doc: dict[str, Any]) -> None:
        doc["updated"] = now_iso()
        doc["page_count"] = len(doc["pages"])
        doc["stats"] = aggregate_stats(doc["pages"])
        write_json(self.doc_json(doc["id"]), doc, indent=1)

    def set_pages(self, doc: dict[str, Any], pages: Iterable[int]) -> None:
        """Add pages to the document's selection (existing summaries are kept)."""
        have = {p["n"]: p for p in doc["pages"]}
        for n in pages:
            have.setdefault(n, page_summary(n, None))
        doc["pages"] = [have[k] for k in sorted(have)]

    def write_page(self, doc: dict[str, Any], n: int, result: dict[str, Any],
                   trace: dict[str, Any] | None = None) -> None:
        """Persist one page result (and timeline), then the updated document.json."""
        if trace is not None:
            write_json(self.page_trace(doc["id"], n), trace)
        write_json(self.page_json(doc["id"], n), result)
        doc["pages"] = [page_summary(n, result) if p["n"] == n else p for p in doc["pages"]]
        self.save(doc)

    def reset_page(self, doc: dict[str, Any], n: int) -> None:
        for p in (self.page_json(doc["id"], n), self.page_trace(doc["id"], n)):
            p.unlink(missing_ok=True)
        doc["pages"] = [page_summary(n, None) if p["n"] == n else p for p in doc["pages"]]

    def delete(self, doc_id: str) -> None:
        d = self.doc_dir(doc_id)
        if not (d / "document.json").is_file():
            raise KeyError(doc_id)
        shutil.rmtree(d)

    def reconcile_interrupted(self) -> list[str]:
        """Mark documents left `running` by a process that no longer exists as `interrupted`.

        A document is only touched if its run was started on this host by a process that is gone
        (or recorded no pid, as runs before this check did). Its pending pages stay pending, so
        running ingest again resumes it. Returns the ids that were changed."""
        fixed = []
        host = socket.gethostname()
        for doc in self.list():
            if doc.get("status") != "running":
                continue
            run = doc.get("run") or {}
            if run.get("host") not in (None, host):
                continue
            pid = run.get("pid")
            if pid and (pid == os.getpid() or pid_alive(pid)):
                continue
            doc["status"] = "interrupted"
            doc.setdefault("run", {})["interrupted"] = now_iso()
            self.save(doc)
            fixed.append(doc["id"])
        return fixed


def pid_alive(pid: int) -> bool:
    """True if a process with this pid may still be alive (no signal is sent)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: no such PID
        try:
            code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
            return not ok or code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True
