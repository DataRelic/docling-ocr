"""Web server with a fake engine (no GPU): upload -> job -> document -> pages/exports -> zip -> delete,
cancelling, model switching, startup reconciliation, upload file name sanitising, event hub, live pages."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_ingest import FakeEngine

from doclingocr import serve, uploads
from doclingocr.engine import GenResult, model_alias
from doclingocr.ingest import IngestOptions, ingest, prepare_document
from doclingocr.library import Library
from doclingocr.serve import EventHub, IngestCentre, Job, create_app, sanitize_filename


@pytest.mark.parametrize(("level", "disable_progress"), [("INFO", True), ("WARNING", True), ("debug", False)])
def test_server_progress_bars(monkeypatch, level, disable_progress):
    import uvicorn
    from transformers.utils import logging as transformers_logging

    calls = []
    monkeypatch.setattr(transformers_logging, "disable_progress_bar", lambda: calls.append("disable"))
    monkeypatch.setattr(transformers_logging, "enable_progress_bar", lambda: calls.append("enable"))
    monkeypatch.setattr(uvicorn.Config, "configure_logging", lambda config: None)

    def run_without_listening(server):
        assert calls == (["disable"] if disable_progress else [])
        server.started = True

    monkeypatch.setattr(uvicorn.Server, "run", run_without_listening)
    serve.run(log_level=level)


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


def test_invalid_forced_model_change_preserves_results(lib):
    _, client = make_client(lib, Factory())
    with client:
        result = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")},
                             data={"model": "2b", "record_timeline": "true"})
        [job] = result.json()["jobs"]
        wait_for(lambda: job_state(client, job["id"]) == "done")
        doc_id = job["doc_id"]
        paths = [lib.page_json(doc_id, 1), lib.page_trace(doc_id, 1)]
        before = [p.read_bytes() for p in paths]
        doc = lib.get(doc_id)
        response = client.post(f"/api/documents/{doc_id}/run",
                               json={"model": "500m", "force": True, "pages": "2"})
        assert response.status_code == 400
        assert [p.read_bytes() for p in paths] == before
        assert lib.get(doc_id) == doc


class BrokenLoadEngine(FakeEngine):
    def load(self):
        raise RuntimeError("model load failed")


@pytest.mark.parametrize("server", [False, True])
def test_model_load_failure_finishes_run(lib, tmp_path, caplog, server):
    if server:
        _, client = make_client(lib, Factory(BrokenLoadEngine))
        with client:
            response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
            [job] = response.json()["jobs"]
            wait_for(lambda: job_state(client, job["id"]) == "failed")
        assert any(r.exc_info and str(r.exc_info[1]) == "model load failed" for r in caplog.records)
    else:
        path = tmp_path / "scan.png"
        path.write_bytes(png_bytes())
        with pytest.raises(RuntimeError, match="model load failed"):
            ingest(lib, [path], IngestOptions(), engine=BrokenLoadEngine())
    [doc] = lib.list()
    assert doc["status"] == "failed"
    assert doc["run"]["finished"]
    assert doc["run"]["wall_s"] is not None
    assert doc["pages"][0]["status"] == "pending"


def test_job_logs_failure_to_save_terminal_status(lib, monkeypatch, caplog):
    def factory(_):
        raise RuntimeError("engine creation failed")

    save = lib.save

    def fail_terminal_save(doc):
        if doc["status"] == "failed":
            raise OSError("disk full")
        save(doc)

    monkeypatch.setattr(lib, "save", fail_terminal_save)
    _, client = make_client(lib, factory)
    with client:
        response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
        [job] = response.json()["jobs"]
        wait_for(lambda: job_state(client, job["id"]) == "failed")
    assert [str(r.exc_info[1]) for r in caplog.records if r.exc_info] == ["engine creation failed", "disk full"]


def test_terminal_save_retry_closes_persisted_run(lib, monkeypatch):
    save = lib.save
    failed_once = False

    def fail_once(doc):
        nonlocal failed_once
        if doc["status"] == "failed" and not failed_once:
            failed_once = True
            raise OSError("temporary terminal save failure")
        save(doc)

    monkeypatch.setattr(lib, "save", fail_once)
    _, client = make_client(lib, Factory(BrokenLoadEngine))
    with client:
        response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
        [job] = response.json()["jobs"]
        wait_for(lambda: job_state(client, job["id"]) == "failed")
    doc = lib.get(job["doc_id"])
    assert failed_once and doc["status"] == "failed"
    assert doc["run"]["finished"] and doc["run"]["wall_s"] is not None


def test_stop_cancels_running_and_queued_jobs_and_rejects_uploads(lib):
    SlowEngine.release.clear()
    app, client = make_client(lib, Factory(SlowEngine))
    centre = app.state.centre
    with client:
        def upload(name):
            return client.post("/api/ingest", files={"files": (name, png_bytes(), "image/png")})

        [first] = upload("first.png").json()["jobs"]
        wait_for(lambda: job_state(client, first["id"]) == "running")
        [second] = upload("second.png").json()["jobs"]
        assert second["state"] == "queued"
        centre.stop()
        assert job_state(client, second["id"]) == "cancelled"
        assert lib.get(second["doc_id"])["status"] == "cancelled"
        assert upload("rejected.png").status_code == 503
        assert len(lib.list()) == 2
    assert job_state(client, first["id"]) == "cancelled"
    assert lib.get(first["doc_id"])["status"] == "cancelled"


def test_preload_and_model_switch_share_the_gpu_worker(lib):
    loading = threading.Event()
    release = threading.Event()
    operations = []

    class BlockingLoad(FakeEngine):
        def load(self):
            operations.append(("load", model_alias(self.model_id), threading.get_ident()))
            if model_alias(self.model_id) == "2b":
                loading.set()
                assert release.wait(10)
            super().load()

        def unload(self):
            operations.append(("unload", model_alias(self.model_id), threading.get_ident()))

    app, client = make_client(lib, BlockingLoad)
    centre = app.state.centre
    with client:
        centre.preload("2b")
        try:
            assert loading.wait(5)
            assert centre.model_status()["loading"]
            response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")},
                                   data={"model": "500m"})
            [job] = response.json()["jobs"]
            assert job["state"] == "queued"
        finally:
            release.set()
        wait_for(lambda: job_state(client, job["id"]) == "done")
        assert [(action, alias) for action, alias, _ in operations] == [
            ("load", "2b"), ("unload", "2b"), ("load", "500m"),
        ]
        assert len({ident for _, _, ident in operations}) == 1
        assert not centre.model_status()["loading"]


def test_failed_preload_leaves_worker_available(lib, caplog):
    class FailFirstLoad(FakeEngine):
        def load(self):
            if not getattr(self, "attempted", False):
                self.attempted = True
                raise RuntimeError("preload failed")
            super().load()

    app, client = make_client(lib, Factory(FailFirstLoad))
    centre = app.state.centre
    with client:
        centre.preload("2b")
        wait_for(lambda: any(r.exc_info and str(r.exc_info[1]) == "preload failed" for r in caplog.records))
        wait_for(lambda: not centre.model_status()["loading"])
        response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")},
                               data={"model": "2b"})
        [job] = response.json()["jobs"]
        wait_for(lambda: job_state(client, job["id"]) == "done")


@pytest.mark.parametrize("upload", [False, True])
def test_same_document_submissions_are_serialized(lib, monkeypatch, upload):
    app = create_app(lib, engine_factory=Factory(), start_worker=False)
    client = TestClient(app)

    def post():
        return client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})

    with client, ThreadPoolExecutor(2) as pool:
        if not upload:
            [original] = post().json()["jobs"]
            client.post(f"/api/jobs/{original['id']}/cancel").raise_for_status()

        entered = threading.Event()
        concurrent_prepare = threading.Event()
        release = threading.Event()
        prepare = serve.prepare_document

        def blocked_prepare(*args, **kwargs):
            if entered.is_set():
                concurrent_prepare.set()
            else:
                entered.set()
                assert release.wait(10)
            return prepare(*args, **kwargs)

        monkeypatch.setattr(serve, "prepare_document", blocked_prepare)

        def submit():
            return post() if upload else client.post(f"/api/documents/{original['doc_id']}/run", json={})

        first = pool.submit(submit)
        assert entered.wait(5)
        second = pool.submit(submit)
        try:
            assert not concurrent_prepare.wait(0.3)
        finally:
            release.set()
        assert first.result().status_code == 200
        assert second.result().status_code == (400 if upload else 409)
        assert sum(j["state"] == "queued" for j in app.state.centre.jobs_public()) == 1


@pytest.mark.parametrize("alias", [False, pytest.param(True, marks=pytest.mark.skipif(
    sys.platform != "win32", reason="Win32 also resolves the directory with a trailing dot"))])
def test_delete_cancels_queued_job_before_worker_can_claim_it(lib, monkeypatch, alias):
    app = create_app(lib, engine_factory=Factory(), start_worker=False)
    centre = app.state.centre
    worker_claimed = threading.Event()
    publish = centre.publish

    def observe(ev):
        if ev["type"] == "job_started":
            worker_claimed.set()
        publish(ev)

    monkeypatch.setattr(centre, "publish", observe)
    remove = centre._cancel_reserved_job

    def start_worker_then_cancel(job_id):
        centre.start()
        worker_claimed.wait(0.3)
        return remove(job_id)

    monkeypatch.setattr(centre, "_cancel_reserved_job", start_worker_then_cancel)
    with TestClient(app) as client:
        response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
        [job] = response.json()["jobs"]
        doc_id = job["doc_id"] + "." if alias else job["doc_id"]
        assert client.delete(f"/api/documents/{doc_id}").status_code == 200
        assert not worker_claimed.is_set()
        assert job_state(client, job["id"]) == "cancelled"


def test_export_rebuilds_for_same_document_are_serialized(lib, monkeypatch):
    _, client = make_client(lib, Factory())
    entered = threading.Event()
    concurrent_rebuild = threading.Event()
    release = threading.Event()
    build = serve.build_exports

    def blocked_rebuild(*args):
        if entered.is_set():
            concurrent_rebuild.set()
        else:
            entered.set()
            assert release.wait(10)
        return build(*args)

    monkeypatch.setattr(serve, "build_exports", blocked_rebuild)
    with client, ThreadPoolExecutor(2) as pool:
        response = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
        [job] = response.json()["jobs"]
        wait_for(lambda: job_state(client, job["id"]) == "done")
        url = f"/api/documents/{job['doc_id']}/exports"
        first = pool.submit(client.post, url)
        assert entered.wait(5)
        second = pool.submit(client.post, url)
        try:
            assert not concurrent_rebuild.wait(0.3)
        finally:
            release.set()
        assert first.result().status_code == second.result().status_code == 200


def test_model_switch_warns_when_unload_fails(lib, caplog):
    class BrokenUnload(FakeEngine):
        def unload(self):
            raise RuntimeError("unload failed")

    _, client = make_client(lib, BrokenUnload)
    with client:
        for model in ("2b", "500m"):
            response = client.post("/api/ingest", files={"files": (f"{model}.png", png_bytes(), "image/png")},
                                   data={"model": model})
            [job] = response.json()["jobs"]
            wait_for(lambda: job_state(client, job["id"]) == "done")
    assert any(r.levelname == "WARNING" and r.exc_info and str(r.exc_info[1]) == "unload failed"
               for r in caplog.records)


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
        abandoned_upload = _upload_stage(lib, pid=dead.pid)
        active_upload = _upload_stage(lib, pid=alive.pid)
        app = create_app(lib, engine_factory=Factory(), start_worker=False)
        assert sorted(app.state.interrupted) == sorted([a, b])
        assert lib.get(a)["status"] == "interrupted" and lib.get(a)["run"]["interrupted"]
        assert lib.get(b)["status"] == "interrupted"
        assert lib.get(c)["status"] == "running" and lib.get(d)["status"] == "running"
        assert lib.get(a)["pages"][0]["status"] == "pending"
        assert not abandoned_upload.exists() and (active_upload / "scan.pdf").is_file()
    finally:
        alive.kill()
        alive.wait()


def _upload_stage(lib, *, pid=None, host=None, data=b"partial"):
    name = uuid.uuid4().hex
    if pid is not None:
        host_key = hashlib.sha256((host or socket.gethostname()).encode()).hexdigest()
        name = f"{host_key}-{pid}-{name}"
    stage = lib.root / ".uploads" / name
    stage.mkdir(parents=True)
    if data is not None:
        (stage / "scan.pdf").write_bytes(data)
    return stage


def test_startup_removes_only_abandoned_uploads(lib, monkeypatch, caplog):
    dead_pid, live_pid = os.getpid() + 1, os.getpid() + 2
    probed = set()

    def pid_alive(pid):
        probed.add(pid)
        return pid == live_pid

    monkeypatch.setattr(uploads, "pid_alive", pid_alive)
    dead = _upload_stage(lib, pid=dead_pid)
    empty_dead = _upload_stage(lib, pid=dead_pid, data=None)
    own = _upload_stage(lib, pid=os.getpid())
    live = _upload_stage(lib, pid=live_pid)
    remote = _upload_stage(lib, pid=dead_pid, host=f"other-{socket.gethostname()}")
    fresh = _upload_stage(lib)
    old = _upload_stage(lib)
    receiving = _upload_stage(lib)
    old_time = time.time() - 3601
    for stage in (old, receiving):
        os.utime(stage, (old_time, old_time))
    os.utime(old / "scan.pdf", (old_time, old_time))
    unknown = old.with_name("other-data")
    unknown.mkdir()
    os.utime(unknown, (old_time, old_time))
    invalid_pid = _upload_stage(lib, pid=4_294_967_297)
    os.utime(invalid_pid, (old_time, old_time))

    with caplog.at_level("INFO", logger=uploads.__name__):
        create_app(lib, start_worker=False)

    assert set((lib.root / ".uploads").iterdir()) == {own, live, remote, fresh, receiving, unknown, invalid_pid}
    assert not any(stage.exists() for stage in (dead, empty_dead, old))
    assert probed == {dead_pid, live_pid}
    assert "Removed 3 abandoned upload staging folders (14 bytes)" in caplog.text


def test_startup_continues_after_staging_delete_errors(lib, monkeypatch, caplog):
    blocked, vanished, removable = [_upload_stage(lib, pid=os.getpid() + 1) for _ in range(3)]
    monkeypatch.setattr(uploads, "pid_alive", lambda _: False)
    unlink = Path.unlink

    def unlink_payload(path, *args, **kwargs):
        if path.parent == blocked:
            raise PermissionError("file in use")
        result = unlink(path, *args, **kwargs)
        if path.parent == vanished:
            vanished.rmdir()  # a second startup finished deleting it
        return result

    monkeypatch.setattr(Path, "unlink", unlink_payload)
    with caplog.at_level("INFO", logger=uploads.__name__):
        create_app(lib, start_worker=False)
    assert (blocked / "scan.pdf").read_bytes() == b"partial"
    assert not vanished.exists() and not removable.exists()
    assert str(blocked) in caplog.text and "file in use" in caplog.text
    assert "Removed 1 abandoned upload staging folder (7 bytes)" in caplog.text


@pytest.mark.parametrize("linked_root", [False, True])
def test_startup_leaves_linked_staging_directories_alone(lib, tmp_path, caplog, linked_root):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = lib.root / ".uploads"
    if linked_root:
        root.parent.mkdir()
        link = root
        stage = outside / uuid.uuid4().hex
        stage.mkdir()
    else:
        root.mkdir(parents=True)
        link = root / uuid.uuid4().hex
        stage = outside
    payload = stage / "scan.pdf"
    payload.write_bytes(b"keep me")
    old_time = time.time() - 7200
    for path in (payload, stage):
        os.utime(path, (old_time, old_time))
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], check=True, capture_output=True)
    else:
        link.symlink_to(outside, target_is_directory=True)

    create_app(lib, start_worker=False)

    assert link.is_dir()
    assert payload.read_bytes() == b"keep me"
    if linked_root:
        assert "Could not scan upload staging folder" in caplog.text


def test_another_startup_preserves_in_flight_upload(lib, monkeypatch):
    prepare = serve.prepare_document

    def prepare_after_startup(library, path, *args, **kwargs):
        # Age both timestamps so the upload can survive only by identifying its owner.
        host_key = hashlib.sha256(socket.gethostname().encode()).hexdigest()
        assert path.parent.name.startswith(f"{host_key}-{os.getpid()}-")
        old_time = time.time() - 7200
        for entry in (path, path.parent):
            os.utime(entry, (old_time, old_time))
        create_app(library, start_worker=False)
        return prepare(library, path, *args, **kwargs)

    monkeypatch.setattr(serve, "prepare_document", prepare_after_startup)
    _, client = make_client(lib, Factory())
    with client:
        result = client.post("/api/ingest", files={"files": ("scan.png", png_bytes(), "image/png")})
        assert result.status_code == 200, result.text
        assert not list((lib.root / ".uploads").iterdir())


@pytest.mark.parametrize("metadata", ["{", "[]"])
def test_library_reports_corrupt_metadata_and_keeps_other_docs(lib, tmp_path, caplog, metadata):
    valid = _running_doc(lib, tmp_path, "valid", {"started": "x"})
    path = lib.doc_json("broken")
    path.parent.mkdir()
    path.write_text(metadata, encoding="utf-8")
    app = create_app(lib, start_worker=False)
    assert app.state.interrupted == [valid]
    assert any("broken" in r.message and r.exc_info for r in caplog.records)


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


def test_sse_overflow_closes_stream_and_reconnect_gets_fresh_jobs(lib):
    from starlette.requests import Request

    app = create_app(lib, start_worker=False)
    centre = app.state.centre
    endpoint = next(route.endpoint for route in app.routes if route.path == "/api/events")
    request = Request({"type": "http", "headers": []})

    async def exercise():
        first = (await endpoint(request)).body_iterator
        assert '"jobs":[]' in await anext(first)
        for _ in range(10_001):
            centre.publish({"type": "progress"})
        job = centre.enqueue({"id": "scan", "model": {"id": "2b"}, "prompt": "<doclang>"}, IngestOptions(), "ingest")
        with pytest.raises(StopAsyncIteration):
            await anext(first)

        second = (await endpoint(request)).body_iterator
        try:
            hello = json.loads((await anext(second)).split("data: ", 1)[1])
            assert hello["type"] == "hello"
            assert [(j["id"], j["state"]) for j in hello["jobs"]] == [(job.id, "queued")]
        finally:
            await second.aclose()

    asyncio.run(exercise())


def test_enqueue_publishes_queued_before_worker_starts(lib, tmp_path, monkeypatch):
    app, client = make_client(lib, Factory())
    centre = app.state.centre
    started = threading.Event()
    events = []
    publish = centre.publish

    def observe(event):
        if event["type"] == "job_queued":
            started.wait(0.3)
        events.append(event["type"])
        if event["type"] == "job_started":
            started.set()
        publish(event)

    monkeypatch.setattr(centre, "publish", observe)
    src = tmp_path / "scan.png"
    src.write_bytes(png_bytes())
    opts = IngestOptions()
    with client:
        job = centre.enqueue(prepare_document(lib, src, opts), opts, "ingest")
        wait_for(lambda: job_state(client, job.id) == "done")
        assert events.index("job_queued") < events.index("job_started")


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
