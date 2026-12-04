"""Turn one generation into a page result: parsed elements, stats, docling-core Markdown/HTML."""

from __future__ import annotations

from collections import Counter
from typing import Any

from .doclang import GRID, DocLangParser
from .engine import GenResult

EOS_TEXT = "<|end_of_text|>"


def parse_result(gen: GenResult) -> DocLangParser:
    p = DocLangParser()
    for t in gen.tokens:
        p.feed(t.text, t.special)
    p.finish()
    return p


def raw_doclang(gen: GenResult) -> str:
    raw = "".join(t.text for t in gen.tokens)
    return raw[: -len(EOS_TEXT)] if raw.endswith(EOS_TEXT) else raw


def deserialize(doclang: str, page_no: int = 1):
    """DoclingDocument for one page; strict first, then docling-core's text repair.
    Returns (doc, repaired). Raises the strict error if both fail."""
    from docling_core.transforms.deserializer.doclang import DocLangDocDeserializer

    try:
        return DocLangDocDeserializer().deserialize_str(doclang, page_no=page_no), False
    except Exception as first:  # noqa: BLE001
        try:
            return DocLangDocDeserializer().deserialize_str(
                doclang, page_no=page_no, repair_unescaped_text=True), True
        except Exception:  # noqa: BLE001
            raise first from None


def docling_exports(doclang: str) -> dict[str, Any]:
    """Markdown + HTML via docling-core; on failure, the error instead (never raises)."""
    try:
        doc, repaired = deserialize(doclang)
        return {"ok": True, "repaired": repaired, "markdown": doc.export_to_markdown(),
                "html": doc.export_to_html()}
    except Exception as e:  # noqa: BLE001 - record any deserializer failure instead of aborting
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:2000]}


def gen_stats(gen: GenResult, elements: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(gen.tokens)
    decode_s = max(gen.total_s - gen.prefill_ms / 1000.0, 1e-9)
    return {
        "num_tokens": n,
        "total_s": round(gen.total_s, 3),
        "prefill_ms": round(gen.prefill_ms, 1),
        "tokens_per_s": round(n / gen.total_s, 2) if gen.total_s else None,
        "decode_tokens_per_s": round((n - 1) / decode_s, 2) if n > 1 else None,
        "vram_peak_gb": gen.vram_peak_gb,
        "num_elements": len(elements),
        "num_with_bbox": sum(1 for e in elements if e["bbox"]),
        "element_types": dict(Counter(e["type"] for e in elements)),
    }


def token_columns(gen: GenResult, p: DocLangParser) -> dict[str, list]:
    """Columnar token timeline; index i in every array is the i-th generated token."""
    return {
        "id": [t.id for t in gen.tokens],
        "text": [t.text for t in gen.tokens],
        "special": [t.special for t in gen.tokens],
        "ms": [t.ms for t in gen.tokens],
        "kind": p.kinds,
        "el": p.token_el,
    }


def generation_info(gen: GenResult, max_new_tokens: int) -> dict[str, Any]:
    return {"max_new_tokens": max_new_tokens, "do_sample": False, "input_tokens": gen.input_tokens,
            "image_tiles": gen.image_tiles, "stop_reason": gen.stop_reason, "route": gen.route,
            "batch_size": gen.batch_size}


def parse_info(p: DocLangParser) -> dict[str, Any]:
    return {"warnings": p.warnings, "root_attrs": p.root_attrs, "stray_loc_tokens": p.stray_locs}


__all__ = ["GRID", "parse_result", "raw_doclang", "deserialize", "docling_exports", "gen_stats",
           "token_columns", "generation_info", "parse_info"]
