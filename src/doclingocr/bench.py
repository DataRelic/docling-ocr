"""Benchmark: 2B vs 500M, batch size 1 vs larger, on a fixed page set.

Page set: the first 12 pages of NIST AI 100-1 (rendered at 144 DPI) + the 12 sample pages.
Measured per model and batch size: pages/s and tokens/s (wall clock over the whole set),
seconds/page (median, max; for batches: time until that page's EOS), peak VRAM (torch allocator, GiB),
model load time, truncated/failed pages, docling-core conversion failures.

There is no ground truth. "Agreement" compares the 500M output with the 2B output (both at batch
size 1): normalized edit similarity of the page text and element-count differences. It measures
how close the 500M is to the 2B, not accuracy. Batched runs are compared with batch size 1 of the
same model the same way (exact token match + text similarity).
"""

from __future__ import annotations

import gc
import json
import platform
import statistics
import subprocess
import time
from pathlib import Path
from typing import Any

from PIL import Image

from .engine import MAX_NEW_TOKENS, Engine, GenResult, resolve_model
from .library import DATA, PAGE_DPI, read_json
from .results import deserialize, parse_result, raw_doclang

BENCH_DATE = "2026-12-04"
NIST_PDF = DATA / "raw" / "nist" / "NIST.AI.100-1.pdf"


# ---------------------------------------------------------------------------- text agreement
def levenshtein(a: str, b: str) -> int:
    """Edit distance, bit-parallel (Myers/Hyyrö) with Python ints: fast enough for whole pages."""
    if len(a) < len(b):
        a, b = b, a
    m = len(b)
    if m == 0:
        return len(a)
    peq: dict[str, int] = {}
    for i, c in enumerate(b):
        peq[c] = peq.get(c, 0) | (1 << i)
    mask = (1 << m) - 1
    high = 1 << (m - 1)
    pv, mv, score = mask, 0, m
    for c in a:
        eq = peq.get(c, 0)
        xv = eq | mv
        xh = ((((eq & pv) + pv) & mask) ^ pv) | eq
        ph = (mv | ~(xh | pv)) & mask
        mh = pv & xh
        if ph & high:
            score += 1
        elif mh & high:
            score -= 1
        ph = ((ph << 1) | 1) & mask
        mh = (mh << 1) & mask
        pv = (mh | ~(xv | ph)) & mask
        mv = ph & xv
    return score


def similarity(a: str, b: str) -> float:
    """1 - normalized edit distance (1.0 = identical)."""
    if not a and not b:
        return 1.0
    return 1.0 - levenshtein(a, b) / max(len(a), len(b))


def page_text(elements: list[dict[str, Any]]) -> str:
    """Reading-order text of leaf elements (tables as their cell text), whitespace-normalized."""
    parts = [e["text"] for e in elements if (not e["children"] or e["type"] == "table") and e["text"]]
    return " ".join(" ".join(parts).split())


# ---------------------------------------------------------------------------- page set
def page_set(nist_pages: int = 12) -> list[dict[str, Any]]:
    import pypdfium2 as pdfium

    pages = []
    if not NIST_PDF.is_file():
        raise SystemExit("NIST PDF missing; run: uv run python scripts/fetch_samples.py")
    pdf = pdfium.PdfDocument(str(NIST_PDF))
    try:
        for i in range(min(nist_pages, len(pdf))):
            pages.append({"id": f"nist_p{i + 1:02d}",
                          "image": pdf[i].render(scale=PAGE_DPI / 72).to_pil().convert("RGB")})
    finally:
        pdf.close()
    for m in read_json(DATA / "samples" / "manifest.json"):
        if m.get("kind", "page") == "page":
            with Image.open(DATA / m["image"]) as im:
                pages.append({"id": m["id"], "image": im.convert("RGB")})
    return pages


# ---------------------------------------------------------------------------- runs
def run_config(engine: Engine, pages: list[dict[str, Any]], bs: int) -> dict[str, Any]:
    import torch

    torch.cuda.reset_peak_memory_stats()
    outs: list[GenResult | str] = []
    t0 = time.perf_counter()
    for k in range(0, len(pages), bs):
        chunk = pages[k:k + bs]
        try:
            if bs == 1:
                outs.append(engine.generate(chunk[0]["image"], "<doclang>"))
            else:
                outs += engine.generate_batch([p["image"] for p in chunk], "<doclang>")
        except Exception as e:  # noqa: BLE001
            outs += [f"{type(e).__name__}: {e}"] * len(chunk)
            torch.cuda.empty_cache()
        print(f"     {min(k + bs, len(pages))}/{len(pages)} pages, {time.perf_counter() - t0:.0f}s", flush=True)
    wall = time.perf_counter() - t0
    vram = round(torch.cuda.max_memory_allocated() / 2**30, 2)
    per_page = []
    for p, g in zip(pages, outs):
        if isinstance(g, str):
            per_page.append({"id": p["id"], "status": "failed", "error": g[:300]})
            continue
        parser = parse_result(g)
        els = parser.elements_json()
        raw = raw_doclang(g)
        try:
            deserialize(raw)
            conv = True
        except Exception:  # noqa: BLE001
            conv = False
        per_page.append({"id": p["id"], "status": "done", "tokens": len(g.tokens), "seconds": round(g.total_s, 2),
                         "stop_reason": g.stop_reason, "truncated": g.stop_reason == "max_new_tokens",
                         "route": g.route, "conversion_ok": conv, "num_elements": len(els),
                         "text": page_text(els), "token_ids": [t.id for t in g.tokens]})
    done = [p for p in per_page if p["status"] == "done"]
    secs = [p["seconds"] for p in done]
    tokens = sum(p["tokens"] for p in done)
    return {
        "batch_size": bs, "pages": len(pages), "wall_s": round(wall, 1),
        "pages_per_s": round(len(done) / wall, 3), "tokens_per_s": round(tokens / wall, 1),
        "s_per_page_median": round(statistics.median(secs), 2) if secs else None,
        "s_per_page_max": round(max(secs), 2) if secs else None,
        "tokens_total": tokens, "vram_peak_gb": vram,
        "truncated": sum(p["truncated"] for p in done), "failed": len(per_page) - len(done),
        "conversion_failures": sum(not p["conversion_ok"] for p in done),
        "fine_route_pages": sum(p.get("route") == "fine" for p in done),
        "per_page": per_page,
    }


def reference_speed(engine: Engine, image: Image.Image, n: int = 300) -> float:
    """Decode tok/s for a fixed 300-token single-page run: shows whether the machine's speed changed."""
    g = engine.generate(image, "<doclang>", max_new_tokens=n)
    return round((len(g.tokens) - 1) / max(g.total_s - g.prefill_ms / 1000.0, 1e-9), 1)


def compare(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Per-page agreement of run b with reference run a."""
    rows = []
    for pa, pb in zip(a["per_page"], b["per_page"]):
        if pa["status"] != "done" or pb["status"] != "done":
            rows.append({"id": pa["id"], "similarity": None})
            continue
        rows.append({"id": pa["id"], "similarity": round(similarity(pa["text"], pb["text"]), 4),
                     "identical_tokens": pa["token_ids"] == pb["token_ids"],
                     "elements_ref": pa["num_elements"], "elements": pb["num_elements"],
                     "element_diff": pb["num_elements"] - pa["num_elements"]})
    sims = [r["similarity"] for r in rows if r["similarity"] is not None]
    diffs = [abs(r["element_diff"]) for r in rows if r["similarity"] is not None]
    return {"per_page": rows,
            "similarity_mean": round(statistics.mean(sims), 4) if sims else None,
            "similarity_median": round(statistics.median(sims), 4) if sims else None,
            "similarity_min": round(min(sims), 4) if sims else None,
            "identical_pages": sum(bool(r.get("identical_tokens")) for r in rows),
            "element_abs_diff_mean": round(statistics.mean(diffs), 2) if diffs else None,
            "element_abs_diff_max": max(diffs) if diffs else None}


# ---------------------------------------------------------------------------- environment
def environment() -> dict[str, Any]:
    import importlib.metadata as md

    import torch

    env = {"date": BENCH_DATE, "os": platform.platform(), "python": platform.python_version(),
           "cpu": platform.processor(), "torch": torch.__version__, "cuda_runtime": torch.version.cuda,
           "gpu": torch.cuda.get_device_name(0) if torch.cuda.is_available() else None}
    for pkg in ("transformers", "docling-core", "accelerate", "pillow", "pypdfium2"):
        try:
            env[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            env[pkg] = None
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=driver_version,memory.total", "--format=csv,noheader"],
                             capture_output=True, text=True, timeout=20).stdout.strip()
        env["driver"], env["gpu_memory"] = [s.strip() for s in out.split(",")[:2]]
    except Exception:  # noqa: BLE001
        pass
    return env


# ---------------------------------------------------------------------------- report
DEFAULT_MODELS = "2b,500m"   # the `bench` CLI defaults; the report's command line only mentions flags that differ
DEFAULT_NIST_PAGES = 12


def _reproduce_command(results: dict[str, Any]) -> str:
    """The `docling-ocr bench` command line that reproduces this run's configuration."""
    sizes = sorted({r["batch_size"] for m in results["models"] for r in m["runs"]})
    cmd = f"uv run docling-ocr bench --batch-sizes {','.join(str(b) for b in sizes)}"
    aliases = ",".join(m["alias"] for m in results["models"])
    if aliases != DEFAULT_MODELS:
        cmd += f" --models {aliases}"
    if results["nist_pages"] != DEFAULT_NIST_PAGES:
        cmd += f" --nist-pages {results['nist_pages']}"
    return cmd


def _md(results: dict[str, Any]) -> str:
    env = results["environment"]
    L = [f"# Benchmarks ({env['date']})", "",
         "After fetching the demo data (`uv run python scripts/fetch_samples.py`), reproduce this configuration with "
         f"`{_reproduce_command(results)}`; raw numbers in [`benchmarks.json`](benchmarks.json).", "",
         f"- Machine: {env.get('gpu')} ({env.get('gpu_memory')}), driver {env.get('driver')}, {env['os']}, "
         f"CPU {env['cpu']}",
         f"- Software: Python {env['python']}, torch {env['torch']} (CUDA {env['cuda_runtime']}), "
         f"transformers {env['transformers']}, docling-core {env['docling-core']}",
         "- Models: " + ", ".join(f"{m['alias']} `{m['model_id']}` @ `{m['revision']}`" for m in results["models"]),
         f"- Page set ({results['num_pages']} pages): first {results['nist_pages']} pages of NIST AI 100-1 rendered at "
         f"144 DPI + the 12 sample pages (`scripts/fetch_samples.py`). Prompt `<doclang>`, greedy, "
         f"`max_new_tokens={MAX_NEW_TOKENS}`, bfloat16, Transformers `generate` (no vLLM, no MTP).",
         "- pages/s and tokens/s are wall clock over the whole set; s/page is per page (for batches: time "
         "until that page's EOS, so it includes waiting for the batch's other pages). Peak VRAM (GiB) is "
         "`torch.cuda.max_memory_allocated` (the driver/process overhead adds ~0.5-1 GB). Load time is with "
         "the weights already in the Hugging Face cache.",
         "- The 500M runs its density router per page (one extra vision-encoder pass) and batches pages "
         "per route, as its model card describes.", "",
         "## Speed", "",
         "Reference decode speed (300 tokens, one page, batch size 1) measured before and after each model's "
         "runs: " + ", ".join(f"{m['alias']} {m.get('ref_tok_s_before')} -> {m.get('ref_tok_s_after')} tok/s"
                              for m in results["models"]) + ". A large change means the machine's speed changed "
         "during the run and the rows are not comparable.", "",
         "| model | batch | pages/s | tokens/s | s/page median | s/page max | peak VRAM GiB | load s | "
         "truncated | failed | docling-core failures | fine-route pages |",
         "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for m in results["models"]:
        for r in m["runs"]:
            L.append(f"| {m['alias']} | {r['batch_size']} | {r['pages_per_s']:.3f} | {r['tokens_per_s']:.0f} | "
                     f"{r['s_per_page_median']} | {r['s_per_page_max']} | {r['vram_peak_gb']} | {m['load_s']:.1f} | "
                     f"{r['truncated']} | {r['failed']} | {r['conversion_failures']} | "
                     f"{r['fine_route_pages'] if m['alias'] == '500m' else '-'} |")
    L += ["", "## Batched vs batch size 1 (same model)", "",
          "Outputs can differ from batch size 1: bfloat16 rounding differs between batch shapes and flips "
          "near-tied greedy choices, with or without padding (in float32, batched output is identical to batch "
          "size 1). Most differences are box coordinates moving by one grid unit; text differences concentrate "
          "in figures, charts and tables. Each batch size is itself reproducible. Source-text fidelity was "
          "comparable across batch sizes on the evaluated pages; details and a batch size 2 measurement are in "
          "[batching.md](batching.md).", "",
          "| model | batch | pages with identical tokens | text similarity mean | min | element-count abs diff mean | max |",
          "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for m in results["models"]:
        for c in m["batch_vs_bs1"]:
            L.append(f"| {m['alias']} | {c['batch_size']} | {c['identical_pages']}/{results['num_pages']} | "
                     f"{c['similarity_mean']} | {c['similarity_min']} | {c['element_abs_diff_mean']} | "
                     f"{c['element_abs_diff_max']} |")
    ag = results.get("agreement_500m_vs_2b")
    if ag:
        L += ["", "## Agreement of the 500M with the 2B (not accuracy)", "",
              "No ground truth is used. For each page, the 500M output (batch size 1) is compared with the 2B "
              "output (batch size 1): text similarity is 1 - normalized edit distance over the reading-order "
              "text of the parsed elements (whitespace-normalized); element diff is 500M minus 2B element count. "
              "A low value means the models disagree, not which one is right.", "",
              f"Mean similarity **{ag['similarity_mean']}**, median {ag['similarity_median']}, min "
              f"{ag['similarity_min']}; element-count abs diff mean {ag['element_abs_diff_mean']}, max "
              f"{ag['element_abs_diff_max']}.", "",
              "| page | similarity | elements 2B | elements 500M | diff |", "| --- | ---: | ---: | ---: | ---: |"]
        for r in ag["per_page"]:
            if r["similarity"] is None:
                L.append(f"| {r['id']} | n/a | | | |")
            else:
                L.append(f"| {r['id']} | {r['similarity']:.4f} | {r['elements_ref']} | {r['elements']} | "
                         f"{r['element_diff']:+d} |")
    if results.get("notes"):
        L += ["", "## Notes", ""] + [f"- {n}" for n in results["notes"]]
    return "\n".join(L) + "\n"


def _strip(run: dict[str, Any]) -> dict[str, Any]:
    return {**run, "per_page": [{k: v for k, v in p.items() if k not in ("text", "token_ids")}
                                for p in run["per_page"]]}


def main(args) -> int:
    import torch

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    sizes = sorted({1, *[int(s) for s in args.batch_sizes.split(",") if s.strip()]})
    pages = page_set(args.nist_pages)
    if args.limit:
        pages = pages[: args.limit]
    print(f"bench: {len(pages)} pages, models {models}, batch sizes {sizes}", flush=True)
    results: dict[str, Any] = {"environment": environment(), "num_pages": len(pages), "nist_pages": args.nist_pages,
                               "page_ids": [p["id"] for p in pages], "models": [], "notes": []}
    raw_runs: dict[str, dict[int, dict[str, Any]]] = {}
    ref_img = next((p["image"] for p in pages if p["id"] == "docling_report_p1"), pages[0]["image"])
    for alias in models:
        engine = Engine(resolve_model(alias))
        print(f"== {alias}: loading {engine.model_id}", flush=True)
        engine.load()
        entry = {"alias": alias, "model_id": engine.model_id, "revision": engine.revision,
                 "load_s": round(engine.load_s, 2), "runs": [], "batch_vs_bs1": []}
        raw_runs[alias] = {}
        entry["ref_tok_s_before"] = reference_speed(engine, ref_img)
        for bs in sizes:
            print(f"   batch size {bs}", flush=True)
            run = run_config(engine, pages, bs)
            raw_runs[alias][bs] = run
            print(f"   -> {run['pages_per_s']} pages/s, {run['tokens_per_s']} tok/s, VRAM {run['vram_peak_gb']} GiB, "
                  f"truncated {run['truncated']}, failed {run['failed']}", flush=True)
            entry["runs"].append(_strip(run))
            if bs != 1:
                c = compare(raw_runs[alias][1], run)
                entry["batch_vs_bs1"].append({"batch_size": bs, **c})
        entry["ref_tok_s_after"] = reference_speed(engine, ref_img)
        print(f"   reference decode speed {entry['ref_tok_s_before']} -> {entry['ref_tok_s_after']} tok/s", flush=True)
        results["models"].append(entry)
        del engine
        gc.collect()
        torch.cuda.empty_cache()
    if "2b" in raw_runs and "500m" in raw_runs:
        results["agreement_500m_vs_2b"] = compare(raw_runs["2b"][1], raw_runs["500m"][1])
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    out.write_text(_md(results), encoding="utf-8")
    print(f"wrote {out} and {out.with_suffix('.json')}")
    return 0
