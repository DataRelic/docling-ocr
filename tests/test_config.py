"""Configuration: DOCLINGOCR_HOME resolution, the shared DOCLINGOCR_MODEL default, benchmark report rendering.
No GPU and no torch."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from test_serve import Factory, pdf_bytes, wait_for

from doclingocr import engine
from doclingocr.bench import _md
from doclingocr.cli import build_parser
from doclingocr.library import Library
from doclingocr.serve import create_app

HUB_2B = engine.MODELS["2b"]
HUB_500M = engine.MODELS["500m"]


# ---------------------------------------------------------------------------- DOCLINGOCR_HOME
def test_library_root_resolution_order(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCLINGOCR_HOME", raising=False)
    assert Library().root == tmp_path / "library"                       # nothing set: ./library

    monkeypatch.setenv("DOCLINGOCR_HOME", str(tmp_path / "from_env"))
    assert Library().root == tmp_path / "from_env"                      # env beats the default
    assert Library(tmp_path / "explicit").root == tmp_path / "explicit"  # --library beats env


def test_old_home_variable_is_ignored(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("DOCLINGOCR_HOME", raising=False)
    monkeypatch.setenv("DOCLING_OCR_HOME", str(tmp_path / "old"))
    assert Library().root == tmp_path / "library"


# ---------------------------------------------------------------------------- DOCLINGOCR_MODEL
@pytest.mark.parametrize("value, expected", [
    (None, HUB_2B), ("", HUB_2B), ("2b", HUB_2B), ("500m", HUB_500M), ("org/custom-model", "org/custom-model"),
])
def test_default_model_from_env(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("DOCLINGOCR_MODEL", raising=False)
    else:
        monkeypatch.setenv("DOCLINGOCR_MODEL", value)
    assert engine.default_model() == expected
    assert engine.resolve_model(None) == expected
    assert engine.MODEL_ID == expected          # the old public name still works, resolved lazily


def test_cli_ingest_model_default_follows_env_and_flag_wins(monkeypatch):
    monkeypatch.delenv("DOCLINGOCR_MODEL", raising=False)
    assert build_parser().parse_args(["ingest", "x.pdf"]).model == HUB_2B
    monkeypatch.setenv("DOCLINGOCR_MODEL", "500m")
    assert build_parser().parse_args(["ingest", "x.pdf"]).model == HUB_500M
    assert build_parser().parse_args(["ingest", "x.pdf", "--model", "2b"]).model == "2b"


def test_ingest_options_default_follows_env(monkeypatch):
    from doclingocr.ingest import IngestOptions

    monkeypatch.setenv("DOCLINGOCR_MODEL", "500m")
    assert IngestOptions().model == HUB_500M


def test_api_default_model_follows_env_and_explicit_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCLINGOCR_MODEL", "500m")
    factory = Factory()
    app = create_app(Library(tmp_path / "lib"), engine_factory=factory)
    with TestClient(app) as client:
        st = client.get("/api/status").json()
        assert st["default_model"] == "500m"
        assert [m["alias"] for m in st["models"]] == ["2b", "500m"]

        files = [("files", ("a.pdf", pdf_bytes(1), "application/pdf"))]
        assert client.post("/api/ingest", files=files).status_code == 200      # no model field
        wait_for(lambda: factory.made)
        assert factory.made[0].model_id == HUB_500M

        files = [("files", ("b.pdf", pdf_bytes(2), "application/pdf"))]
        assert client.post("/api/ingest", files=files, data={"model": "2b"}).status_code == 200
        wait_for(lambda: len(factory.made) > 1)
        assert factory.made[1].model_id == HUB_2B


# ---------------------------------------------------------------------------- benchmark report
def synthetic_results(models=("2b", "500m"), sizes=(1, 4), nist_pages=12) -> dict:
    run = lambda bs: {"batch_size": bs, "pages_per_s": 0.1, "tokens_per_s": 50.0, "s_per_page_median": 1.0,  # noqa: E731
                      "s_per_page_max": 2.0, "vram_peak_gb": 5.56, "truncated": 0, "failed": 0,
                      "conversion_failures": 0, "fine_route_pages": 0}
    return {
        "environment": {"date": "2026-01-01", "gpu": "GPU", "gpu_memory": "1 MiB", "driver": "1", "os": "OS",
                        "cpu": "CPU", "python": "3.12", "torch": "2", "cuda_runtime": "13",
                        "transformers": "5", "docling-core": "2"},
        "num_pages": 24, "nist_pages": nist_pages, "notes": [],
        "models": [{"alias": a, "model_id": engine.MODELS[a], "revision": a[0] * 40, "load_s": 1.0,
                    "ref_tok_s_before": 1, "ref_tok_s_after": 1, "runs": [run(bs) for bs in sizes],
                    "batch_vs_bs1": []} for a in models],
    }


def test_md_reports_revisions_gib_and_reproduce_command():
    md = _md(synthetic_results(sizes=(1, 4, 8)))
    assert ("reproduce this configuration with `uv run docling-ocr bench --batch-sizes 1,4,8`; raw numbers in "
            "[`benchmarks.json`](benchmarks.json).") in md
    assert "--models" not in md and "--nist-pages" not in md          # defaults are not repeated
    assert f"2b `{HUB_2B}` @ `{'2' * 40}`" in md
    assert f"500m `{HUB_500M}` @ `{'5' * 40}`" in md
    assert "peak VRAM GiB" in md and "peak VRAM GB" not in md
    assert "[batching.md](batching.md)" in md


def test_md_reproduce_command_includes_non_default_flags():
    md = _md(synthetic_results(models=("500m",), sizes=(1, 2), nist_pages=5))
    assert "bench --batch-sizes 1,2 --models 500m --nist-pages 5`" in md
