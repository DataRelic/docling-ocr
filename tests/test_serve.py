"""Web server with a fake engine (no GPU): upload -> job -> document -> pages/exports -> zip -> delete,
cancelling, model switching, startup reconciliation, upload file name sanitising, event hub, live pages."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_ingest import FakeEngine

from doclingocr.engine import GenResult
from doclingocr.ingest import IngestOptions
from doclingocr.library import Library
from doclingocr.serve import EventHub, IngestCentre, Job, create_app, sanitize_filename


def pdf_bytes(n: int = 3, size: tuple[int, int] = (612, 792)) -> bytes:
    pages = [Image.new("RGB", size, (255, 255, 255 - 30 * i)) for i in range(n)]
    buf = io.BytesIO()
    pages[0].save(buf, format="PDF", save_all=True, append_images=pages[1:], resolution=72)
    return buf.getvalue()


def png_bytes(color=(255, 255, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (300, 400), color).save(buf, format="PNG")
    return buf.getvalue()


def wait_for(cond, timeout: float = 15.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v:
            return v
        time.sleep(0.02)
    raise AssertionError("timed out")


def job_state(client: TestClient, job_id: str) -> str:
    return next(j for j in client.get("/api/jobs").json()["jobs"] if j["id"] == job_id)["state"]


class SlowEngine(FakeEngine):
    """Generates until cancelled (or `release` is set), emitting a token now and then."""

    release = threading.Event()

    def generate(self, image, prompt, on_token=None, max_new_tokens=16384, stop_event=None):
        self.calls.append(len(self.calls))
        if on_token:
            on_token(0, FakeEngine._one(FakeEngine(), None).tokens[0])
        while not (stop_event is not None and stop_event.is_set()) and not self.release.is_set():
            time.sleep(0.01)
        if stop_event is not None and stop_event.is_set():
            return GenResult(stop_reason="cancelled")
        return FakeEngine._one(FakeEngine(), None)


class Factory:
    def __init__(self, cls=FakeEngine, **kw):
        self.cls, self.kw, self.made = cls, kw, []

    def __call__(self, model_id):
        e = self.cls(model_id=model_id, **self.kw)
        e.unloaded = False
        e.unload = lambda e=e: setattr(e, "unloaded", True)
        self.made.append(e)
        return e


@pytest.fixture()
def lib(tmp_path: Path) -> Library:
    return Library(tmp_path / "lib")


def make_client(lib, factory):
    app = create_app(lib, engine_factory=factory)
    return app, TestClient(app)


# ---------------------------------------------------------------------------- end to end
def test_upload_run_browse_export_delete(lib, tmp_path):
    factory = Factory(pages=("code_list_page", "table_page"))
    app, client = make_client(lib, factory)
    with client:
        r = client.post("/api/ingest", files=[("files", ("../../evil name?.pdf", pdf_bytes(3), "application/pdf"))],
                        data={"pages": "1-2", "record_timeline": "true", "model": "2b"})
        assert r.status_code == 200, r.text
        [job] = r.json()["jobs"]
        assert job["state"] in ("queued", "running")
        wait_for(lambda: job_state(client, job["id"]) == "done")

        docs = client.get("/api/documents").json()["documents"]
        assert len(docs) == 1 and docs[0]["status"] == "done" and docs[0]["page_count"] == 2
        doc_id = docs[0]["id"]
        doc = client.get(f"/api/documents/{doc_id}").json()
        assert doc["source"]["filename"] == "evil name.pdf"
        assert (lib.doc_dir(doc_id) / "source" / "evil name.pdf").is_file()
        assert [p.parent.name for p in tmp_path.rglob("evil name*")] == ["source"]   # nowhere else
        assert not any((lib.root / ".uploads").iterdir())             # staging cleaned up
        assert doc["timelines"] == [1, 2] and doc["job"] is None
        assert Path(doc["folder"]).is_dir()

        page = client.get(f"/api/documents/{doc_id}/pages/1").json()
        assert page["status"] == "done" and page["view"]["timeline"] is True
        assert page["view"]["elements"] and len(page["view"]["tokens"]["text"]) == len(page["view"]["tokens"]["kind"])
        assert client.get(f"/api/documents/{doc_id}/pages/1/trace").status_code == 200
        img = client.get(f"/api/documents/{doc_id}/pages/1/image")
        assert img.status_code == 200 and img.headers["content-type"] == "image/png"
        th = client.get(f"/api/documents/{doc_id}/pages/2/thumb")
        assert th.status_code == 200 and Image.open(io.BytesIO(th.content)).size[0] <= 320
        # a page outside the selection still renders a preview; unprocessed pages have no result
        assert client.get(f"/api/documents/{doc_id}/pages/3/thumb").status_code == 200
        assert client.get(f"/api/documents/{doc_id}/pages/3").status_code == 404
        assert client.get(f"/api/documents/{doc_id}/pages/9/image").status_code == 404

        md = client.get(f"/api/documents/{doc_id}/exports/document.md?download=1")
        assert md.status_code == 200 and "<!-- page 1 -->" in md.text
        assert "attachment" in md.headers["content-disposition"] and doc_id in md.headers["content-disposition"]
        assert client.get(f"/api/documents/{doc_id}/exports/tables/p0002-t1.csv").status_code == 200
        assert client.get(f"/api/documents/{doc_id}/exports/..%2Fdocument.json").status_code in (400, 404)
        assert client.get(f"/api/documents/{doc_id}/exports/nope.txt").status_code == 404

        z = client.get(f"/api/documents/{doc_id}/exports.zip")
        assert z.status_code == 200
        names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
        assert f"{doc_id}/document.md" in names and f"{doc_id}/tables/p0002-t1.csv" in names
        z = client.get(f"/api/documents/{doc_id}/exports.zip?formats=md")
        assert zipfile.ZipFile(io.BytesIO(z.content)).namelist() == [f"{doc_id}/document.md"]

        assert client.post(f"/api/documents/{doc_id}/exports").json()["files"]

        # re-run one page with force
        r = client.post(f"/api/documents/{doc_id}/run", json={"pages": "2", "force": True})
        assert r.status_code == 200, r.text
        wait_for(lambda: job_state(client, r.json()["job"]["id"]) == "done")
        assert len(factory.made) == 1 and len(factory.made[0].calls) == 3   # same engine, one more page

        # a different model without force is refused, with force it runs on a fresh engine
        assert client.post(f"/api/documents/{doc_id}/run", json={"model": "500m"}).status_code == 400
        r = client.post(f"/api/documents/{doc_id}/run", json={"model": "500m", "force": True})
        wait_for(lambda: job_state(client, r.json()["job"]["id"]) == "done")
        assert [e.model_id.rsplit("-", 1)[-1] for e in factory.made] == ["2b", "500m"]
        assert factory.made[0].unloaded is True
        doc = client.get(f"/api/documents/{doc_id}").json()
        assert doc["model"]["alias"] == "500m" and doc["status"] == "done"

        assert client.delete(f"/api/documents/{doc_id}").json() == {"ok": True}
        assert client.get("/api/documents").json()["documents"] == []
        assert client.get(f"/api/documents/{doc_id}").status_code == 404


def test_upload_validation(lib):
    app, client = make_client(lib, Factory())
    with client:
        r = client.post("/api/ingest", files=[("files", ("notes.txt", b"hello", "text/plain"))])
        assert r.status_code == 400 and "unsupported" in r.json()["error"]
        r = client.post("/api/ingest", files=[("files", ("x.pdf", pdf_bytes(2), "application/pdf"))],
                        data={"pages": "5-9"})
        assert r.status_code == 400 and "outside" in r.json()["error"]
        r = client.post("/api/ingest", files=[("files", ("x.png", b"not an image", "image/png"))],
                        data={"tasks": "ocr,nonsense"})
        assert r.status_code == 400
        # tasks -> exact prompt format; image inputs ignore the PDF page range
        r = client.post("/api/ingest", files=[("files", ("scan.png", png_bytes(), "image/png"))],
                        data={"tasks": "layout,ocr", "pages": "2-3"})
        assert r.status_code == 200, r.text
        assert r.json()["jobs"][0]["prompt"] == "<doclang> [<ocr>, <layout>]"
        wait_for(lambda: job_state(client, r.json()["jobs"][0]["id"]) == "done")
        st = client.get("/api/status").json()
        assert st["library"] == str(lib.root.resolve()) and st["model"]["loaded"] is True
        assert st["queue"] == {"running": None, "queued": 0}


def test_concurrent_page_renders_while_a_job_runs(lib):
    """Thumbnails rendered on request threads while the worker renders pages all come out right.
    (PDFium is not thread-safe; on real PDFs unlocked concurrent renders gave 500s and blank pages.
    These simple image PDFs rarely hit that race, so this is a smoke test, not a reproduction.)"""
    SlowEngine.release.clear()
    app, client = make_client(lib, Factory(cls=SlowEngine))
    with client:
        r = client.post("/api/ingest", files=[("files", ("many.pdf", pdf_bytes(8, (1224, 1584)), "application/pdf"))])
        job_id, doc_id = r.json()["jobs"][0]["id"], r.json()["jobs"][0]["doc_id"]
        wait_for(lambda: job_state(client, job_id) == "running")
        results: dict[int, tuple[int, bytes]] = {}

        def fetch(n):
            resp = client.get(f"/api/documents/{doc_id}/pages/{n}/thumb")
            results[n] = (resp.status_code, resp.content)

        threads = [threading.Thread(target=fetch, args=(n,)) for n in range(1, 9) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for n, (code, body) in results.items():
            assert code == 200, body[:200]
            with Image.open(io.BytesIO(body)) as im:
                blue = im.convert("RGB").getpixel((im.width // 2, im.height // 2))[2]
            assert abs(blue - (255 - 30 * (n - 1))) <= 6, (n, blue)
        client.post(f"/api/jobs/{job_id}/cancel")
        wait_for(lambda: job_state(client, job_id) == "cancelled")


def test_cancel_running_and_queued_jobs(lib):
    SlowEngine.release.clear()
    app, client = make_client(lib, Factory(cls=SlowEngine))
    with client:
        r = client.post("/api/ingest", files=[("files", ("a.pdf", pdf_bytes(3), "application/pdf")),
                                              ("files", ("b.png", png_bytes(), "image/png"))])
        j1, j2 = r.json()["jobs"]
        wait_for(lambda: job_state(client, j1["id"]) == "running")
        jobs = {j["id"]: j for j in client.get("/api/jobs").json()["jobs"]}
        assert jobs[j2["id"]]["state"] == "queued" and jobs[j2["id"]]["position"] == 1
        wait_for(lambda: client.get(f"/api/documents/{j1['doc_id']}/live").json()["page"] == 1)
        assert client.get("/api/status").json()["queue"] == {"running": j1["id"], "queued": 1}
        # a running document cannot be deleted
        assert client.delete(f"/api/documents/{j1['doc_id']}").status_code == 409

        assert client.post(f"/api/jobs/{j2['id']}/cancel").json()["job"]["state"] == "cancelled"
        assert client.get(f"/api/documents/{j2['doc_id']}").json()["status"] == "cancelled"
        client.post(f"/api/jobs/{j1['id']}/cancel")
        wait_for(lambda: job_state(client, j1["id"]) == "cancelled")
        doc = client.get(f"/api/documents/{j1['doc_id']}").json()
        assert doc["status"] == "cancelled" and [p["status"] for p in doc["pages"]] == ["pending"] * 3
        assert doc["job"] is None
        # resume it
        SlowEngine.release.set()
        r = client.post(f"/api/documents/{j1['doc_id']}/run", json={})
        wait_for(lambda: job_state(client, r.json()["job"]["id"]) == "done")
        assert client.get(f"/api/documents/{j1['doc_id']}").json()["status"] == "done"
        assert client.post("/api/jobs/nope/cancel").status_code == 404


# ---------------------------------------------------------------------------- reconciliation
def _running_doc(lib: Library, tmp_path: Path, name: str, run: dict) -> str:
    src = tmp_path / f"{name}.png"
    Image.new("RGB", (100, 100), "white").save(src)
    doc = lib.create(src, pages=[1], page_count=1, kind="image", sha256=name * 8,
                     model={"id": "ibm-granite/granite-docling-v2-2b", "alias": "2b"}, prompt="<doclang>",
                     record_timeline=False)
    doc["status"] = "running"
    doc["run"] = run
    lib.save(doc)
    return doc["id"]


def test_startup_marks_dead_running_documents_interrupted(lib, tmp_path):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        a = _running_doc(lib, tmp_path, "killed", {"started": "x", "pid": dead.pid})
        b = _running_doc(lib, tmp_path, "legacy", {"started": "x"})                 # no pid recorded
        c = _running_doc(lib, tmp_path, "other", {"started": "x", "pid": alive.pid})
        d = _running_doc(lib, tmp_path, "remote", {"started": "x", "pid": dead.pid, "host": "elsewhere"})
        app = create_app(lib, engine_factory=Factory(), start_worker=False)
        assert sorted(app.state.interrupted) == sorted([a, b])
        assert lib.get(a)["status"] == "interrupted" and lib.get(a)["run"]["interrupted"]
        assert lib.get(b)["status"] == "interrupted"
        assert lib.get(c)["status"] == "running" and lib.get(d)["status"] == "running"
        assert lib.get(a)["pages"][0]["status"] == "pending"
    finally:
        alive.kill()


# ---------------------------------------------------------------------------- live page
TOKENS = [("<text>", True), ("Hello", False), (" world", False), ("</text>", True)]


def live_centre(lib: Library, batch_size: int) -> tuple[IngestCentre, Job, list[dict]]:
    centre = IngestCentre(lib)
    published: list[dict] = []
    centre.publish = published.append
    doc = {"id": "d", "title": "d", "model": {"id": "ibm-granite/granite-docling-v2-2b"}, "prompt": "<doclang>"}
    job = Job(doc, IngestOptions(batch_size=batch_size), "ingest")
    centre._on_event(job, {"type": "doc_started", "doc_id": "d", "pages": [1, 2, 3], "total": 3,
                           "batch_size": batch_size})
    return centre, job, published


def stream_page(centre: IngestCentre, job: Job, page: int, tokens=TOKENS) -> None:
    for i, (text, special) in enumerate(tokens):
        centre._on_event(job, {"type": "tokens", "doc_id": "d", "counts": {page: i + 1}, "page": page, "i": i,
                               "text": text, "special": special, "ms": 10.0 * (i + 1)})


def page_tokens(published: list[dict], page: int) -> list[dict]:
    return [e for e in published if e["type"] == "page_tokens" and e["page"] == page]


def test_live_page_at_batch_size_one(lib):
    centre, job, published = live_centre(lib, 1)
    centre._on_event(job, {"type": "page_started", "doc_id": "d", "page": 1, "index": 1, "total": 3})
    assert job.live is not None and job.live.page == 1 and job.public()["live_page"] == 1
    stream_page(centre, job, 1)
    centre._flush(job, force=True)
    snap = job.live.snapshot()
    assert "".join(snap["tokens"]["text"]) == "<text>Hello world</text>"
    assert [e["type"] for e in snap["elements"]] == ["text"]
    sent = page_tokens(published, 1)
    assert sent and all(e["attempt"] == snap["attempt"] for e in sent)
    assert sum(len(e["text"]) for e in sent) == len(TOKENS)


def test_single_page_generation_in_a_larger_batch_gets_a_live_page(lib):
    # batch size 2, three pages: the last chunk holds one page and is generated on its own
    centre, job, published = live_centre(lib, 2)
    for n in (1, 2):
        centre._on_event(job, {"type": "page_started", "doc_id": "d", "page": n, "index": n, "total": 3})
    assert job.live is None                       # a real batch reports counts only
    centre._on_event(job, {"type": "tokens", "doc_id": "d", "counts": {1: 5, 2: 3}})
    assert job.live is None
    centre._on_event(job, {"type": "page_started", "doc_id": "d", "page": 3, "index": 3, "total": 3})
    stream_page(centre, job, 3)
    assert job.live is not None and job.live.page == 3 and job.public()["live_page"] == 3
    centre._flush(job, force=True)
    assert "".join(t for e in page_tokens(published, 3) for t in e["text"]) == "<text>Hello world</text>"


def test_batch_retried_page_by_page_starts_each_page_afresh(lib):
    centre, job, published = live_centre(lib, 2)
    # the batch failed; the retry generates page 1, then page 2, then page 1 again (a second retry)
    stream_page(centre, job, 1, TOKENS[:2])
    first = job.live.attempt
    stream_page(centre, job, 2)
    assert job.live.page == 2 and sorted(job.lives) == [1, 2]
    centre._flush(job, force=True)
    assert sum(len(e["text"]) for e in page_tokens(published, 1)) == 2
    stream_page(centre, job, 1)
    assert job.live.page == 1 and job.live.attempt != first
    # not joined to the first attempt
    assert "".join(job.live.snapshot()["tokens"]["text"]) == "<text>Hello world</text>"
    centre._flush(job, force=True)
    again = [e for e in page_tokens(published, 1) if e["attempt"] == job.live.attempt]
    assert again[0]["start"] == 0


def test_live_page_restarts_when_the_same_page_is_generated_again(lib):
    centre, job, _ = live_centre(lib, 1)
    centre._on_event(job, {"type": "page_started", "doc_id": "d", "page": 1, "index": 1, "total": 3})
    started = job.live.attempt
    stream_page(centre, job, 1, TOKENS[:2])
    assert job.live.attempt == started            # token 0 of the first attempt keeps the page_started live page
    stream_page(centre, job, 1)
    assert job.live.attempt != started and len(job.live.text) == len(TOKENS)


def stream_rows(centre: IngestCentre, job: Job, pages: list[int], tokens=TOKENS) -> None:
    """A batch: every step produces one token for every page, then the step's progress."""
    for i, (text, special) in enumerate(tokens):
        for n in pages:
            centre._on_event(job, {"type": "tokens", "doc_id": "d", "counts": {n: i + 1}, "page": n, "i": i,
                                   "text": text, "special": special, "ms": 10.0 * (i + 1), "batch": True})
        centre._on_event(job, {"type": "tokens", "doc_id": "d", "counts": {n: i + 1 for n in pages}})


def test_batch_rows_each_get_a_live_page_flushed_together(lib):
    centre, job, published = live_centre(lib, 2)
    for n in (1, 2):
        centre._on_event(job, {"type": "page_started", "doc_id": "d", "page": n, "index": n, "total": 3})
    stream_rows(centre, job, [1, 2])
    centre._flush(job, force=True)
    assert sorted(job.lives) == [1, 2] and job.public()["live_pages"] == [1, 2]
    assert job.live.page == 1                   # the batch's first page is the default one to show
    for n in (1, 2):
        sent = page_tokens(published, n)
        assert sent and all(e["batch"] for e in sent)
        assert "".join(t for e in sent for t in e["text"]) == "<text>Hello world</text>"
    centre._on_event(job, {"type": "page_finished", "doc_id": "d", "page": 1, "status": "done", "num_tokens": 4})
    assert sorted(job.lives) == [2]
    # the batch failed after all and page 2 is retried on its own: a new attempt, shown by default
    first = job.lives[2].attempt
    stream_page(centre, job, 2)
    assert job.live.page == 2 and job.live.attempt != first and not job.live.batch
    centre._on_event(job, {"type": "doc_finished", "doc_id": "d", "status": "cancelled", "stats": {}})
    assert job.lives == {} and job.live is None


def test_live_endpoint_answers_for_the_page_asked(lib):
    app = create_app(lib, engine_factory=Factory(), start_worker=False)
    with TestClient(app) as client:
        r = client.post("/api/ingest", files=[("files", ("a.pdf", pdf_bytes(3), "application/pdf"))])
        [job_id] = [j["id"] for j in r.json()["jobs"]]
        centre: IngestCentre = app.state.centre
        job = centre.jobs[job_id]
        doc_id = job.doc_id
        assert client.get(f"/api/documents/{doc_id}/live").json()["page"] is None
        job.state = "running"
        centre._on_event(job, {"type": "doc_started", "doc_id": doc_id, "pages": [1, 2, 3], "total": 3,
                               "batch_size": 2})
        for i, (text, special) in enumerate(TOKENS[:2]):
            for n in (1, 2):
                centre._on_event(job, {"type": "tokens", "doc_id": doc_id, "counts": {n: i + 1}, "page": n, "i": i,
                                       "text": text, "special": special, "ms": 1.0, "batch": True})
        live = client.get(f"/api/documents/{doc_id}/live?page=2").json()
        assert live["page"] == 2 and live["live_pages"] == [1, 2] and live["batch"] is True
        assert live["tokens"]["text"] == ["<text>", "Hello"] and live["attempt"] == job.lives[2].attempt
        assert client.get(f"/api/documents/{doc_id}/live?page=3").json()["page"] == 1    # not in flight: default
        assert client.get(f"/api/documents/{doc_id}/live").json()["page"] == 1


# ---------------------------------------------------------------------------- helpers
@pytest.mark.parametrize("raw,expected", [
    ("report.pdf", "report.pdf"),
    ("../../etc/passwd.pdf", "passwd.pdf"),
    ("..\\..\\Windows\\win.ini.png", "win.ini.png"),
    ("C:\\Users\\x\\scan.JPG", "scan.jpg"),
    ('a<b>:"c|d?*.pdf', "a_b_c_d.pdf"),
    ("CON.pdf", "_CON.pdf"),
    ("...", "upload"),
    ("", "upload"),
    (None, "upload"),
    (".pdf", "pdf"),
    ("Bericht über Ähnliches 报告.pdf", "Bericht über Ähnliches 报告.pdf"),
    ("x" * 300 + ".pdf", "x" * 96 + ".pdf"),
    ("name.p\x00df", "name.pdf"),
])
def test_sanitize_filename(raw, expected):
    out = sanitize_filename(raw)
    assert out == expected
    assert "/" not in out and "\\" not in out and out not in ("", ".", "..")


def test_event_hub_fans_out_across_threads():
    hub = EventHub()

    async def main():
        q1, q2 = hub.subscribe(), hub.subscribe()
        t = threading.Thread(target=lambda: [hub.publish({"type": "x", "i": i}) for i in range(3)])
        t.start()
        got = [await asyncio.wait_for(q1.get(), 2) for _ in range(3)]
        assert [g["i"] for g in got] == [0, 1, 2] and got[0]["seq"] < got[2]["seq"]
        assert (await asyncio.wait_for(q2.get(), 2))["i"] == 0
        hub.unsubscribe(q1)
        hub.publish({"type": "y"})
        assert q1.empty()
        t.join()

    asyncio.run(main())


def test_pseudo_token_view_matches_stored_elements():
    from doclingocr.doclang import parse_tokens, pseudo_tokens

    for name in ("twocol_picture_cdata", "table_page", "code_list_page"):
        toks = [(t, bool(s)) for t, s in json.loads((Path(__file__).parent / "fixtures" / f"{name}.json")
                                                    .read_text(encoding="utf-8"))["tokens"]]
        raw = "".join(t for t, _ in toks).removesuffix("<|end_of_text|>")
        a = parse_tokens(toks).elements_json()
        b = parse_tokens(pseudo_tokens(raw)).elements_json()
        assert [(e["type"], e["bbox"], e["text"], e["parent"]) for e in a] == \
               [(e["type"], e["bbox"], e["text"], e["parent"]) for e in b]
