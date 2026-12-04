"""Library, ingest (with a fake engine, no GPU), page ranges and exports."""

from __future__ import annotations

import csv
import io
import json
import threading
from pathlib import Path

import pytest
from PIL import Image

from doclingocr.doclang import parse_tokens
from doclingocr.engine import GenResult, GenToken
from doclingocr.exports import bbox_pixels, build_exports, copy_exports, crop_figure, table_csv, table_rows
from doclingocr.ingest import IngestError, IngestOptions, ingest
from doclingocr.library import Library, final_status, parse_page_ranges

FIX = Path(__file__).parent / "fixtures"
EOS = 100257


def fixture_tokens(name: str) -> list[tuple[str, bool]]:
    return [(t, bool(s)) for t, s in json.loads((FIX / f"{name}.json").read_text(encoding="utf-8"))["tokens"]]


class FakeEngine:
    """Stands in for Engine: returns captured token sequences, can fail or cancel on chosen calls."""

    def __init__(self, model_id="ibm-granite/granite-docling-v2-2b", pages=("code_list_page",),
                 fail_on=(), cancel_after=None, cancel_event=None, truncate=False):
        self.model_id = model_id
        self.loaded = False
        self.load_s = 0.0
        self.revision = "fake"
        self.calls: list[int] = []          # index of each generate call
        self.pages = pages
        self.fail_on = set(fail_on)
        self.cancel_after = cancel_after
        self.cancel_event = cancel_event
        self.truncate = truncate
        self.batches: list[int] = []

    def load(self):
        self.loaded = True

    def _one(self, stop_event=None) -> GenResult:
        k = len(self.calls)
        self.calls.append(k)
        if k in self.fail_on:
            raise RuntimeError(f"boom on call {k}")
        toks = fixture_tokens(self.pages[k % len(self.pages)])
        gen = GenResult(tokens=[GenToken(EOS if t == "<|end_of_text|>" else 1000 + i, t, s, float(i))
                                for i, (t, s) in enumerate(toks)], total_s=1.0, prefill_ms=10.0)
        gen.stop_reason = "max_new_tokens" if self.truncate else ("eos" if toks[-1][0] == "<|end_of_text|>" else "stopped")
        if self.cancel_after is not None and len(self.calls) >= self.cancel_after:
            self.cancel_event.set()
        return gen

    def generate(self, image, prompt, on_token=None, max_new_tokens=16384, stop_event=None):
        assert isinstance(image, Image.Image)
        gen = self._one(stop_event)
        if on_token:
            for i, t in enumerate(gen.tokens[:3]):
                on_token(i, t)
        return gen

    def generate_batch(self, images, prompt, max_new_tokens=16384, stop_event=None, on_progress=None,
                       on_row_token=None):
        self.batches.append(len(images))
        out = [self._one(stop_event) for _ in images]
        for g in out:
            g.batch_size = len(images)
        if on_row_token:
            for row, g in enumerate(out):
                for i, t in enumerate(g.tokens[:3]):
                    on_row_token(row, i, t)
        if on_progress:
            on_progress([len(g.tokens) for g in out])
        return out


@pytest.fixture()
def pdf(tmp_path: Path) -> Path:
    pages = [Image.new("RGB", (612, 792), (255, 255, 255 - 40 * i)) for i in range(4)]
    p = tmp_path / "in" / "Report One.pdf"
    p.parent.mkdir()
    pages[0].save(p, save_all=True, append_images=pages[1:], resolution=72)
    return p


@pytest.fixture()
def lib(tmp_path: Path) -> Library:
    return Library(tmp_path / "lib")


# ---------------------------------------------------------------------------- page ranges
@pytest.mark.parametrize("spec,expected", [
    (None, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]),
    ("all", list(range(1, 11))),
    ("1-5,9", [1, 2, 3, 4, 5, 9]),
    ("9, 1-2 ,2", [1, 2, 9]),
    ("8-", [8, 9, 10]),
    ("-2", [1, 2]),
    ("3", [3]),
])
def test_parse_page_ranges(spec, expected):
    assert parse_page_ranges(spec, 10) == expected


@pytest.mark.parametrize("spec", ["0", "11", "5-3", "a-b", "1-20", ","])
def test_parse_page_ranges_rejects(spec):
    with pytest.raises(ValueError):
        parse_page_ranges(spec, 10)


# ---------------------------------------------------------------------------- library + ingest
def test_ingest_creates_document_and_exports(lib, pdf):
    eng = FakeEngine(pages=("code_list_page", "table_page"))
    events = []
    [doc] = ingest(lib, [pdf], IngestOptions(pages="1-3"), engine=eng, on_event=events.append)
    assert doc["id"].startswith("report-one-") and doc["status"] == "done"
    assert doc["page_count"] == 3 and doc["source"]["page_count"] == 4
    assert [p["n"] for p in doc["pages"]] == [1, 2, 3]
    d = lib.doc_dir(doc["id"])
    assert (d / "source" / "Report One.pdf").is_file()
    for n in (1, 2, 3):
        assert (d / "pages" / f"{n:04d}.png").is_file()
        res = json.loads((d / "pages" / f"{n:04d}.json").read_text(encoding="utf-8"))
        assert res["status"] == "done" and res["page"] == n and res["elements"]
        assert res["image"]["width"] == 1224 and res["image"]["height"] == 1584   # 144 DPI render
        assert not (d / "pages" / f"{n:04d}.trace.json").exists()                  # timeline off by default
    types = [e["type"] for e in events]
    assert types[0] == "doc_started" and types[-1] == "doc_finished"
    assert types.count("page_started") == 3 and types.count("page_finished") == 3
    assert "exports_built" in types
    ex = d / "exports"
    for f in ("document.md", "document.html", "document.json", "document.doclang"):
        assert (ex / f).is_file(), f
    md = (ex / "document.md").read_text(encoding="utf-8")
    assert md.index("<!-- page 1 -->") < md.index("<!-- page 2 -->") < md.index("<!-- page 3 -->")
    assert "TideReader" in md
    assert (ex / "tables" / "p0002-t1.csv").is_file()                             # table_page has a table
    merged = json.loads((ex / "document.json").read_text(encoding="utf-8"))
    assert sorted(int(k) for k in merged["pages"]) == [1, 2, 3]
    assert doc["exports"]["merge"].startswith("docling-core")


def test_resume_only_runs_pending_pages(lib, pdf):
    cancel = threading.Event()
    eng = FakeEngine(cancel_after=2, cancel_event=cancel)
    [doc] = ingest(lib, [pdf], IngestOptions(), engine=eng, cancel=cancel)
    assert doc["status"] == "cancelled"
    assert [p["status"] for p in doc["pages"]] == ["done", "done", "pending", "pending"]
    eng2 = FakeEngine()
    [doc] = ingest(lib, [pdf], IngestOptions(), engine=eng2)
    assert len(eng2.calls) == 2 and doc["status"] == "done"
    eng3 = FakeEngine()
    [doc] = ingest(lib, [pdf], IngestOptions(), engine=eng3)     # nothing left to do: model not even loaded
    assert eng3.calls == [] and not eng3.loaded and doc["status"] == "done"
    eng4 = FakeEngine()
    ingest(lib, [pdf], IngestOptions(force=True), engine=eng4)
    assert len(eng4.calls) == 4


def test_failed_page_is_recorded_and_retried_on_request(lib, pdf):
    eng = FakeEngine(fail_on={1})
    [doc] = ingest(lib, [pdf], IngestOptions(), engine=eng)
    assert [p["status"] for p in doc["pages"]] == ["done", "failed", "done", "done"]
    assert doc["status"] == "partial" and "boom" in doc["pages"][1]["error"]
    res = lib.read_page(doc["id"], 2)
    assert res["status"] == "failed" and "boom" in res["error"]
    # exports still built, failed page marked in the raw DocLang
    assert "<!-- page 2: failed -->" in (lib.exports_dir(doc["id"]) / "document.doclang").read_text(encoding="utf-8")
    eng2 = FakeEngine()
    [doc] = ingest(lib, [pdf], IngestOptions(), engine=eng2)
    assert eng2.calls == [] and doc["status"] == "partial"        # failed pages are not retried by default
    [doc] = ingest(lib, [pdf], IngestOptions(retry_failed=True), engine=eng2)
    assert len(eng2.calls) == 1 and doc["status"] == "done"


def test_truncated_page_is_flagged(lib, pdf):
    [doc] = ingest(lib, [pdf], IngestOptions(pages="1"), engine=FakeEngine(truncate=True))
    assert doc["status"] == "done" and doc["pages"][0]["truncated"] and doc["stats"]["pages_truncated"] == 1
    assert lib.read_page(doc["id"], 1)["truncated"] is True


def test_batches_and_timeline(lib, pdf):
    eng = FakeEngine()
    events: list[dict] = []
    [doc] = ingest(lib, [pdf], IngestOptions(batch_size=3), engine=eng, on_event=events.append)
    assert eng.batches == [3] and doc["status"] == "done"            # 3 + 1 (single page goes through generate)
    # every token of a batch row is reported with its text, marked as a batch row
    rows = [e for e in events if e["type"] == "tokens" and e.get("batch")]
    assert sorted({e["page"] for e in rows}) == [1, 2, 3] and all("text" in e for e in rows)
    assert lib.read_page(doc["id"], 1)["generation"]["batch_size"] == 3
    eng = FakeEngine()
    [doc] = ingest(lib, [pdf], IngestOptions(force=True, batch_size=3, record_timeline=True), engine=eng)
    assert eng.batches == [] and doc["run"]["batch_size"] == 1      # timeline forces batch size 1
    trace = json.loads(lib.page_trace(doc["id"], 1).read_text(encoding="utf-8"))
    assert set(trace["tokens"]) == {"id", "text", "special", "ms", "kind", "el"}
    assert len(trace["tokens"]["text"]) == len(trace["tokens"]["kind"])


def test_failed_batch_warns_and_retries_each_page(lib, pdf, caplog):
    class BrokenBatch(FakeEngine):
        def generate_batch(self, *args, **kwargs):
            raise RuntimeError("batch failed")

    [doc] = ingest(lib, [pdf], IngestOptions(pages="1-2", batch_size=2), engine=BrokenBatch())
    assert doc["stats"]["pages_done"] == 2
    record = next(r for r in caplog.records if "retrying individually" in r.message)
    assert "[1, 2]" in record.message and str(record.exc_info[1]) == "batch failed"


def test_model_change_requires_force(lib, pdf):
    ingest(lib, [pdf], IngestOptions(pages="1"), engine=FakeEngine())
    with pytest.raises(IngestError):
        ingest(lib, [pdf], IngestOptions(pages="1", model="500m"),
               engine=FakeEngine(model_id="ibm-granite/granite-docling-v2-500m"))
    eng = FakeEngine(model_id="ibm-granite/granite-docling-v2-500m")
    [doc] = ingest(lib, [pdf], IngestOptions(pages="1", model="500m", force=True), engine=eng)
    assert doc["model"]["id"].endswith("500m") and len(eng.calls) == 1


def test_image_input_and_folder(lib, tmp_path):
    folder = tmp_path / "imgs"
    folder.mkdir()
    Image.new("RGB", (300, 400), "white").save(folder / "a.png")
    Image.new("RGB", (200, 100), "white").save(folder / "b.jpg")
    (folder / "notes.txt").write_text("ignored")
    docs = ingest(lib, [folder], IngestOptions(), engine=FakeEngine())
    assert len(docs) == 2 and all(d["page_count"] == 1 and d["status"] == "done" for d in docs)
    assert lib.read_page(docs[0]["id"], 1)["image"]["width"] == 300
    assert {d["id"] for d in lib.list()} == {d["id"] for d in docs}
    assert lib.resolve(docs[0]["id"][:3]) == docs[0]["id"]
    lib.delete(docs[0]["id"])
    assert len(lib.list()) == 1


def test_final_status_rules():
    p = lambda *s: [{"n": i, "status": x} for i, x in enumerate(s)]  # noqa: E731
    assert final_status(p("done", "done")) == "done"
    assert final_status(p("done", "failed")) == "partial"
    assert final_status(p("failed", "failed")) == "failed"
    assert final_status(p("done", "pending")) == "partial"
    assert final_status(p("pending")) == "queued"
    assert final_status(p("done"), cancelled=True) == "cancelled"


# ---------------------------------------------------------------------------- exports
def test_table_csv_from_fixture():
    p = parse_tokens(fixture_tokens("table_page"))
    tbl = next(e for e in p.elements_json() if e["type"] == "table")
    rows = table_rows(tbl)
    assert len(rows) == 8 and all(len(r) == 8 for r in rows)
    parsed = list(csv.reader(io.StringIO(table_csv(tbl))))
    assert parsed == rows
    assert parsed[0][1] == "K" and parsed[1][0] == "base" and parsed[2][0] == "(A)"
    assert parsed[3][0] == ""                      # covered by the (A) rowspan


def test_bbox_pixels_and_crop_geometry():
    # 512 grid -> 1224x1584 page: x scales by 1224/512, y by 1584/512, rounded outwards
    assert bbox_pixels([0, 0, 512, 512], 1224, 1584) == (0, 0, 1224, 1584)
    assert bbox_pixels([100, 200, 300, 400], 1224, 1584) == (239, 618, 718, 1238)
    assert bbox_pixels([300, 400, 100, 200], 1224, 1584) == (239, 618, 718, 1238)   # swapped corners
    assert bbox_pixels([500, 500, 600, 600], 1000, 1000) == (976, 976, 1000, 1000)  # clamped
    img = Image.new("RGB", (1024, 512), "white")
    img.paste((255, 0, 0), (256, 128, 512, 256))                   # red block = grid [128,128,256,256]
    crop = crop_figure(img, [128, 128, 256, 256])
    assert crop.size == (256, 128)
    assert crop.getpixel((0, 0)) == (255, 0, 0) and crop.getpixel((255, 127)) == (255, 0, 0)
    assert crop_figure(img, [10, 10, 10, 300]) is None             # degenerate


def test_figure_crops_written(lib, pdf, tmp_path):
    [doc] = ingest(lib, [pdf], IngestOptions(pages="1"), engine=FakeEngine(pages=("twocol_picture_cdata",)))
    figs = sorted((lib.exports_dir(doc["id"]) / "figures").glob("*.png"))
    pics = [e for e in lib.read_page(doc["id"], 1)["elements"] if e["type"] == "picture" and e["bbox"]]
    assert len(figs) == len(pics) > 0 and figs[0].name == "p0001-f1.png"
    with Image.open(figs[0]) as im:
        assert im.size == (lambda b: (b[2] - b[0], b[3] - b[1]))(bbox_pixels(pics[0]["bbox"], 1224, 1584))
    # export is re-runnable without the engine and can be copied to a user folder
    info = build_exports(lib, doc["id"])
    copied = copy_exports(lib, doc["id"], tmp_path / "out", ["md", "figures"])
    assert {p.name for p in copied} == {"document.md", "figures"} and info["figures"] == len(figs)


# ---------------------------------------------------------------------------- bench helpers
def _naive_lev(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def test_levenshtein_matches_naive():
    import random

    from doclingocr.bench import levenshtein, similarity

    rnd = random.Random(7)
    for _ in range(300):
        a = "".join(rnd.choice("abc 中") for _ in range(rnd.randint(0, 40)))
        b = "".join(rnd.choice("abc 中") for _ in range(rnd.randint(0, 40)))
        assert levenshtein(a, b) == _naive_lev(a, b), (a, b)
    assert levenshtein("kitten", "sitting") == 3
    assert similarity("", "") == 1.0 and similarity("abcd", "abcd") == 1.0 and similarity("ab", "") == 0.0
