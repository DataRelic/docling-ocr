"""Fetch the demo data and write data/samples/manifest.json.

- Output goes to $DOCLINGOCR_DATA (default: data/ in the checkout).
- 12 sample pages: each source file is downloaded into data/raw/ (untrusted input, kept apart
  from code) and rendered/converted to a single-page PNG in data/samples/.
- 1 multi-page demo document: NIST AI 100-1 (AI Risk Management Framework, public domain),
  kept as the PDF in data/raw/nist/; its manifest entry has "kind": "document".

Ingest them with:  uv run docling-ocr ingest --samples
                   uv run docling-ocr ingest data/raw/nist/NIST.AI.100-1.pdf

    uv run python scripts/fetch_samples.py            # fetch what is missing
    uv run python scripts/fetch_samples.py --force    # re-download and re-render everything
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import urllib.request
from pathlib import Path

import pypdfium2 as pdfium
from huggingface_hub import hf_hub_download
from PIL import Image

from doclingocr.library import DATA  # $DOCLINGOCR_DATA, else data/ in the checkout (what ingest --samples reads)

RAW = DATA / "raw"
OUT = DATA / "samples"
PDF_DPI = 144  # the model card's recommended rendering resolution
UA = "docling-ocr-demo/0.1 (sample fetcher)"  # generic client name, no personal info

ARXIV_LICENSE_NONEXCL = "arXiv.org perpetual non-exclusive license 1.0 (http://arxiv.org/licenses/nonexclusive-distrib/1.0/) - redistribution rights not granted; fetched for local evaluation only"

# kind: "hf_file" (image file in a HF repo), "hf_pdf" (PDF in a HF repo), "arxiv" (arXiv PDF)
SAMPLES: list[dict] = [
    {
        "id": "docling_report_p1",
        "title": "Docling Technical Report, page 1",
        "category": "paper / title page",
        "kind": "hf_file", "repo": "ibm-granite/granite-docling-v2-2b", "repo_type": "model",
        "path": "docling_technical_report_p1.png",
        "license": "Apache-2.0 (model repository asset); paper arXiv:2408.09869 is CC BY 4.0",
        "attribution": "Auer et al., Docling Technical Report, arXiv:2408.09869",
    },
    {
        "id": "docling_report_p2_code",
        "title": "Docling Technical Report, page 2 (code listing)",
        "category": "code listing",
        "kind": "arxiv", "arxiv": "2408.09869", "page": 2,
        "license": "CC BY 4.0 (http://creativecommons.org/licenses/by/4.0/)",
        "attribution": "Auer et al., Docling Technical Report, arXiv:2408.09869",
    },
    {
        "id": "doclaynet_p1_twocol",
        "title": "DocLayNet paper, page 1 (two-column)",
        "category": "two-column scientific paper",
        "kind": "arxiv", "arxiv": "2206.01062", "page": 1,
        "license": ARXIV_LICENSE_NONEXCL,
        "attribution": "Pfitzmann et al., DocLayNet, KDD 2022, arXiv:2206.01062",
    },
    {
        "id": "transformer_p3_figure",
        "title": "Attention Is All You Need, page 3 (architecture figure)",
        "category": "figure",
        "kind": "arxiv", "arxiv": "1706.03762", "page": 3,
        "license": ARXIV_LICENSE_NONEXCL + "; the paper's first page grants permission to reproduce tables and figures with attribution",
        "attribution": "Vaswani et al., Attention Is All You Need, arXiv:1706.03762",
    },
    {
        "id": "transformer_p9_table",
        "title": "Attention Is All You Need, page 9 (Table 3)",
        "category": "table-heavy",
        "kind": "arxiv", "arxiv": "1706.03762", "page": 9,
        "license": ARXIV_LICENSE_NONEXCL + "; the paper's first page grants permission to reproduce tables and figures with attribution",
        "attribution": "Vaswani et al., Attention Is All You Need, arXiv:1706.03762",
    },
    {
        "id": "vae_p13_formulas",
        "title": "Auto-Encoding Variational Bayes, page 13 (appendix)",
        "category": "formula-heavy",
        "kind": "arxiv", "arxiv": "1312.6114", "page": 13,
        "license": ARXIV_LICENSE_NONEXCL,
        "attribution": "Kingma & Welling, Auto-Encoding Variational Bayes, arXiv:1312.6114",
    },
    {
        "id": "cisco_annual_report_p48",
        "title": "Cisco 2025 annual report, MD&A page with summary table",
        "category": "financial report",
        "kind": "hf_pdf", "repo": "llamaindex/ParseBench-2", "repo_type": "dataset",
        "path": "financial_tables/2025-cisco-full-annual-report-2026-08-21_page48.pdf",
        "license": "Apache-2.0 (ParseBench-2 dataset card); underlying document (c) Cisco Systems, Inc.",
        "attribution": "LlamaIndex ParseBench-2, financial_tables subset",
    },
    {
        "id": "egov_survey_charts",
        "title": "UN E-Government Survey 2024, page 76 (bar charts)",
        "category": "charts",
        "kind": "hf_pdf", "repo": "llamaindex/ParseBench-2", "repo_type": "dataset",
        "path": "charts/(Web_version)_E-Government_Survey_2024_1392024_p101.pdf",
        "license": "Apache-2.0 (ParseBench-2 dataset card); underlying document (c) United Nations",
        "attribution": "LlamaIndex ParseBench-2, charts subset; UN DESA E-Government Survey 2024",
    },
    {
        "id": "form_de_gewerbeanmeldung",
        "title": "German business registration form (GewA 1), filled, synthetic",
        "category": "form / German",
        "kind": "hf_pdf", "repo": "llamaindex/ParseBench-2", "repo_type": "dataset",
        "path": "forms/filled__germany--05_GewA1_Gewerbeanmeldung_Muenster--p1__typed.pdf",
        "license": "Apache-2.0 (ParseBench-2 dataset card); synthetic filled form",
        "attribution": "LlamaIndex ParseBench-2, forms subset",
    },
    {
        "id": "handwritten_notes_en",
        "title": "Handwritten English study notes",
        "category": "handwriting",
        "kind": "hf_file", "repo": "opendatalab/OmniDocBench", "repo_type": "dataset",
        "path": "images/notes_f7f010b78016aeebd76e56d9283eb67f_113.jpg",
        "license": "No license declared on the OmniDocBench dataset card; research benchmark - local evaluation only",
        "attribution": "OmniDocBench (opendatalab), data_source=note",
    },
    {
        "id": "cn_research_report",
        "title": "Chinese securities research report page (tables)",
        "category": "financial report / Chinese",
        "kind": "hf_file", "repo": "opendatalab/OmniDocBench", "repo_type": "dataset",
        "path": "images/page-73432bc8-cd0f-4e14-b119-0a9de73ab141.png",
        "license": "No license declared on the OmniDocBench dataset card; research benchmark - local evaluation only",
        "attribution": "OmniDocBench (opendatalab), data_source=research_report, language=simplified_chinese",
    },
    {
        "id": "cn_newspaper",
        "title": "Chinese newspaper page (dense, multi-column)",
        "category": "newspaper / Chinese / dense",
        "kind": "hf_file", "repo": "opendatalab/OmniDocBench", "repo_type": "dataset",
        "path": "images/newspaper_01f020903d7bc4b3fc69f500f41eb77e_1.jpg",
        "license": "No license declared on the OmniDocBench dataset card; research benchmark - local evaluation only",
        "attribution": "OmniDocBench (opendatalab), data_source=newspaper, language=simplified_chinese",
    },
]


# Multi-page demo document (a PDF, not rendered here; the ingest pipeline renders its pages).
DOCUMENTS: list[dict] = [
    {
        "id": "nist_ai_rmf",
        "title": "NIST AI 100-1: Artificial Intelligence Risk Management Framework (AI RMF 1.0)",
        "category": "multi-page report",
        "url": "https://nvlpubs.nist.gov/nistpubs/ai/NIST.AI.100-1.pdf",
        "file": "nist/NIST.AI.100-1.pdf",
        "license": "Public domain: work of the U.S. Government (17 U.S.C. 105), NIST",
        "attribution": "National Institute of Standards and Technology, NIST AI 100-1, January 2023, https://doi.org/10.6028/NIST.AI.100-1",
    },
]


def fetch_document(d: dict, force: bool) -> dict:
    dst = RAW / d["file"]
    dst.parent.mkdir(parents=True, exist_ok=True)
    if force or not dst.exists():
        tmp = dst.with_suffix(".part")
        req = urllib.request.Request(d["url"], headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=300) as r, open(tmp, "wb") as f:
            shutil.copyfileobj(r, f)
        if tmp.read_bytes()[:5] != b"%PDF-":
            tmp.unlink()
            raise RuntimeError(f"{d['url']} did not return a PDF")
        tmp.replace(dst)
    pdf = pdfium.PdfDocument(str(dst))
    try:
        pages = len(pdf)
    finally:
        pdf.close()
    digest = hashlib.sha256(dst.read_bytes()).hexdigest()
    return {"kind": "document", "id": d["id"], "title": d["title"], "category": d["category"],
            "pdf": f"raw/{d['file']}", "pages": pages, "sha256": digest, "source_url": d["url"],
            "license": d["license"], "attribution": d["attribution"]}


def hf_url(s: dict) -> str:
    prefix = "datasets/" if s["repo_type"] == "dataset" else ""
    return f"https://huggingface.co/{prefix}{s['repo']}/blob/main/{s['path']}"


def download_raw(s: dict, force: bool) -> tuple[Path, str]:
    """Download the source file into its own directory under data/raw/; return (path, source_url)."""
    if s["kind"] == "arxiv":
        d = RAW / "arxiv"
        d.mkdir(parents=True, exist_ok=True)
        dst = d / f"{s['arxiv']}.pdf"
        url = f"https://arxiv.org/pdf/{s['arxiv']}"
        if force or not dst.exists():
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r, open(dst, "wb") as f:
                shutil.copyfileobj(r, f)
        return dst, f"https://arxiv.org/abs/{s['arxiv']}"
    d = RAW / s["repo"].replace("/", "__")
    d.mkdir(parents=True, exist_ok=True)
    p = hf_hub_download(s["repo"], s["path"], repo_type=s["repo_type"], local_dir=d, force_download=force)
    return Path(p), hf_url(s)


def render_pdf_page(pdf_path: Path, page: int) -> Image.Image:
    pdf = pdfium.PdfDocument(str(pdf_path))
    try:
        return pdf[page - 1].render(scale=PDF_DPI / 72).to_pil().convert("RGB")
    finally:
        pdf.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = []
    for s in SAMPLES:
        dst = OUT / f"{s['id']}.png"
        raw, url = download_raw(s, args.force)
        if args.force or not dst.exists():
            if s["kind"] in ("arxiv", "hf_pdf"):
                img = render_pdf_page(raw, s.get("page", 1))
            else:
                with Image.open(raw) as im:
                    img = im.convert("RGB")
            img.save(dst, optimize=True)
        with Image.open(dst) as im:
            w, h = im.size
        entry = {
            "kind": "page",
            "id": s["id"], "title": s["title"], "category": s["category"],
            "image": f"samples/{dst.name}", "width": w, "height": h,
            "source_url": url, "source_file": s.get("path") or f"{s['arxiv']}.pdf",
            "page": s.get("page", 1),
            "render": f"pypdfium2 @ {PDF_DPI} DPI" if s["kind"] in ("arxiv", "hf_pdf") else "original image, converted to PNG",
            "license": s["license"], "attribution": s["attribution"],
        }
        manifest.append(entry)
        print(f"{s['id']:28s} {w}x{h}  {dst.stat().st_size / 1e6:.2f} MB")
    for d in DOCUMENTS:
        entry = fetch_document(d, args.force)
        manifest.append(entry)
        print(f"{d['id']:28s} {entry['pages']} pages  {(RAW / d['file']).stat().st_size / 1e6:.2f} MB  (PDF, {entry['pdf']})")
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    pages = [m for m in manifest if m["kind"] == "page"]
    total = sum((OUT / f"{m['id']}.png").stat().st_size for m in pages)
    print(f"{len(pages)} samples, {total / 1e6:.1f} MB -> {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
