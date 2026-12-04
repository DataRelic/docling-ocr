"""Document exports, rebuilt from the page results in the library (no GPU needed).

    exports/document.md        merged Markdown, an HTML comment `<!-- page N -->` before each page
    exports/document.html      merged HTML
    exports/document.json      merged DoclingDocument JSON (bboxes in page pixels; pages keep their numbers)
    exports/document.doclang   raw model output, pages concatenated, `<!-- page N -->` separators
    exports/tables/pNNNN-tK.csv    one CSV per table (K = 1-based table index on the page)
    exports/figures/pNNNN-fK.png   crop of each picture's box from the page image

The merged DoclingDocument is built with docling-core: each page's DocLang is deserialized on its
own and the pages are joined with `DoclingDocument.concatenate`; pages without a usable result
become empty pages so numbering stays aligned. If that fails, the fallback concatenates per-page
Markdown/HTML and writes document.json as a per-page list.
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
import shutil
from pathlib import Path
from typing import Any

from PIL import Image

from .doclang import GRID
from .library import Library, atomic_write_bytes, atomic_write_text, now_iso, page_name, write_json

log = logging.getLogger(__name__)

FORMATS = {"md": "document.md", "html": "document.html", "json": "document.json",
           "doclang": "document.doclang", "tables": "tables", "figures": "figures"}
FIGURE_TYPES = {"picture", "chart"}


# ---------------------------------------------------------------------------- tables / figures
def table_rows(el: dict[str, Any]) -> list[list[str]]:
    """Grid of cell texts; a spanning cell's text sits in its top-left slot, the rest stay empty."""
    t = el.get("table") or {}
    rows, cols = t.get("num_rows", 0), t.get("num_cols", 0)
    grid = [["" for _ in range(cols)] for _ in range(rows)]
    for c in t.get("cells", []):
        if c["row"] < rows and c["col"] < cols:
            grid[c["row"]][c["col"]] = c["text"]
    return grid


def table_csv(el: dict[str, Any]) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(table_rows(el))
    return buf.getvalue()


def bbox_pixels(bbox: list[int], width: int, height: int, grid: int = GRID) -> tuple[int, int, int, int]:
    """0-512 grid box -> pixel box (left, top, right, bottom), rounded outwards and clamped."""
    x0, y0, x1, y1 = bbox
    x0, x1 = sorted((x0, x1))
    y0, y1 = sorted((y0, y1))
    sx, sy = width / grid, height / grid
    left = max(0, math.floor(x0 * sx))
    top = max(0, math.floor(y0 * sy))
    right = min(width, math.ceil(x1 * sx))
    bottom = min(height, math.ceil(y1 * sy))
    return left, top, right, bottom


def crop_figure(img: Image.Image, bbox: list[int]) -> Image.Image | None:
    box = bbox_pixels(bbox, img.width, img.height)
    if box[2] - box[0] < 2 or box[3] - box[1] < 2:
        return None
    return img.crop(box)


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------- merged DoclingDocument
def _scale_page(d, width: int, height: int) -> None:
    """Deserialized pages live on the 512 grid; move them to page pixel coordinates."""
    from docling_core.types.doc import ContentLayer
    from docling_core.types.doc.base import Size

    old, new = Size(width=GRID, height=GRID), Size(width=width, height=height)
    for item, _ in d.iterate_items(with_groups=False, traverse_pictures=True,
                                   included_content_layers=set(ContentLayer)):
        for prov in getattr(item, "prov", None) or []:
            prov.bbox = prov.bbox.scale_to_size(old_size=old, new_size=new)
        data = getattr(item, "data", None)
        for cell in getattr(data, "table_cells", None) or []:
            if cell.bbox is not None:
                cell.bbox = cell.bbox.scale_to_size(old_size=old, new_size=new)
    for p in d.pages.values():
        p.size = new


def merge_docling(pages: list[dict[str, Any]]):
    """pages: [{n, doclang|None, width, height}] in order -> (DoclingDocument, failed page numbers)."""
    from docling_core.types.doc import ContentLayer, DoclingDocument
    from docling_core.types.doc.base import Size

    from .results import deserialize

    parts, failed = [], []
    for p in pages:
        d = None
        if p.get("doclang") is not None:
            try:
                d, _ = deserialize(p["doclang"], page_no=1)
            except Exception:  # noqa: BLE001
                failed.append(p["n"])
        if d is None:
            d = DoclingDocument(name="page")
        if 1 not in d.pages:
            d.add_page(page_no=1, size=Size(width=GRID, height=GRID))
        _scale_page(d, p["width"], p["height"])
        parts.append(d)
    merged = DoclingDocument.concatenate(parts)
    # concatenate numbers pages 1..k; give them back their source page numbers
    mapping = {i + 1: p["n"] for i, p in enumerate(pages)}
    for item, _ in merged.iterate_items(with_groups=False, traverse_pictures=True,
                                        included_content_layers=set(ContentLayer)):
        for prov in getattr(item, "prov", None) or []:
            prov.page_no = mapping.get(prov.page_no, prov.page_no)
    new_pages = {}
    for k, page in merged.pages.items():
        page.page_no = mapping.get(k, k)
        new_pages[page.page_no] = page
    merged.pages = new_pages
    return merged, failed


# ---------------------------------------------------------------------------- build
def build_exports(lib: Library, doc_id: str) -> dict[str, Any]:
    """(Re)build <doc>/exports/ from the stored page results. Returns the export info (also in document.json)."""
    doc = lib.get(doc_id)
    out = lib.exports_dir(doc_id)
    tmp = out.with_name("exports.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)

    pages, included, missing, truncated = [], [], [], []
    doclang_parts = []
    n_tables = n_figures = 0
    for ps in doc["pages"]:
        n = ps["n"]
        res = lib.read_page(doc_id, n) if ps["status"] != "pending" else None
        if not res or res["status"] != "done":
            missing.append(n)
            doclang_parts.append(f"<!-- page {n}: {res['status'] if res else 'pending'} -->\n")
            img_path = lib.page_image(doc_id, n)
            w, h = GRID, GRID
            if img_path.is_file():
                with Image.open(img_path) as im:
                    w, h = im.size
            pages.append({"n": n, "doclang": None, "width": w, "height": h, "res": None})
            continue
        included.append(n)
        if res.get("truncated"):
            truncated.append(n)
        doclang_parts.append(f"<!-- page {n} -->\n{res['doclang']}\n")
        pages.append({"n": n, "doclang": res["doclang"], "width": res["image"]["width"],
                      "height": res["image"]["height"], "res": res})
        # tables and figures come from our own parse of the page
        tables = [e for e in res["elements"] if e["type"] == "table" and e.get("table")]
        for k, el in enumerate(tables, start=1):
            atomic_write_bytes(tmp / "tables" / f"p{page_name(n)}-t{k}.csv", table_csv(el).encode("utf-8-sig"))
            n_tables += 1
        figs = [e for e in res["elements"] if e["type"] in FIGURE_TYPES and e.get("bbox")]
        if figs:
            with Image.open(lib.page_image(doc_id, n)) as im:
                im = im.convert("RGB")
                for k, el in enumerate(figs, start=1):
                    crop = crop_figure(im, el["bbox"])
                    if crop is not None:
                        atomic_write_bytes(tmp / "figures" / f"p{page_name(n)}-f{k}.png", _png_bytes(crop))
                        n_figures += 1

    atomic_write_text(tmp / "document.doclang", "\n".join(doclang_parts))
    merge_info: dict[str, Any]
    try:
        merged, failed = merge_docling(pages)
        md = "\n\n".join(f"<!-- page {p['n']} -->\n\n" + merged.export_to_markdown(page_no=p["n"]).strip()
                         for p in pages) + "\n"
        atomic_write_text(tmp / "document.md", md)
        atomic_write_text(tmp / "document.html", merged.export_to_html())
        write_json(tmp / "document.json", merged.export_to_dict())
        merge_info = {"merge": "docling-core DoclingDocument.concatenate", "conversion_failed_pages": failed}
    except Exception as e:  # noqa: BLE001 - fall back to per-page concatenation
        log.warning("Export merge failed for %s, falling back to per-page concatenation", doc_id, exc_info=True)
        _fallback(tmp, pages)
        merge_info = {"merge": "fallback: per-page concatenation", "merge_error": f"{type(e).__name__}: {e}",
                      "conversion_failed_pages": [p["n"] for p in pages
                                                  if p["res"] and not p["res"]["conversion"].get("ok")]}

    shutil.rmtree(out, ignore_errors=True)
    tmp.rename(out)
    files = sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*") if p.is_file())
    info = {"built": now_iso(), "dir": "exports", "files": files, "pages_included": included,
            "pages_missing": missing, "truncated_pages": truncated, "tables": n_tables, "figures": n_figures,
            **merge_info}
    doc = lib.get(doc_id)
    doc["exports"] = info
    lib.save(doc)
    return info


def _fallback(tmp: Path, pages: list[dict[str, Any]]) -> None:
    md, bodies, js = [], [], []
    for p in pages:
        res = p["res"] or {}
        md.append(f"<!-- page {p['n']} -->\n\n" + (res.get("markdown") or "").strip())
        html = res.get("html") or ""
        m = re.search(r"<body[^>]*>(.*)</body>", html, re.S)
        bodies.append(f"<!-- page {p['n']} -->\n" + (m.group(1) if m else html))
        doc_json = None
        if p["doclang"] is not None:
            try:
                from .results import deserialize

                doc_json = deserialize(p["doclang"], page_no=p["n"])[0].export_to_dict()
            except Exception:  # noqa: BLE001
                pass
        js.append({"page": p["n"], "document": doc_json})
    atomic_write_text(tmp / "document.md", "\n\n".join(md) + "\n")
    atomic_write_text(tmp / "document.html", "<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"></head><body>\n"
                      + "\n<hr>\n".join(bodies) + "\n</body></html>\n")
    write_json(tmp / "document.json", {"pages": js})


def copy_exports(lib: Library, doc_id: str, dest: Path, formats: list[str] | None = None) -> list[Path]:
    """Copy (already built) exports to a user folder. formats: subset of FORMATS keys; None = all."""
    src = lib.exports_dir(doc_id)
    dest.mkdir(parents=True, exist_ok=True)
    copied = []
    for f in formats or list(FORMATS):
        name = FORMATS[f]
        s = src / name
        if s.is_dir():
            shutil.copytree(s, dest / name, dirs_exist_ok=True)
            copied.append(dest / name)
        elif s.is_file():
            shutil.copy2(s, dest / name)
            copied.append(dest / name)
    return copied
