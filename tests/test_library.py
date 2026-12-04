"""Regression tests for document library I/O."""

from pathlib import Path

import pytest

from doclingocr import library
from doclingocr.library import Library, atomic_write_bytes


@pytest.fixture()
def saved_document(tmp_path):
    lib = Library(tmp_path)
    doc = {"id": "report", "title": "Résumé", "pages": []}
    lib.save(doc)
    return lib, doc


def test_get_retries_when_document_is_temporarily_locked(saved_document, monkeypatch):
    lib, doc = saved_document
    path = lib.doc_json(doc["id"])
    read_text = Path.read_text
    attempts = 0
    delays = []

    def read_during_replace(self, *args, **kwargs):
        nonlocal attempts
        if self == path:
            attempts += 1
            if attempts == 1:
                raise PermissionError(13, "Permission denied", str(self))
        return read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_during_replace)
    monkeypatch.setattr(library.time, "sleep", delays.append)

    assert lib.get(doc["id"]) == doc
    assert attempts == 2
    assert delays == [0.05]


def test_get_raises_after_document_read_retry_budget(saved_document, monkeypatch):
    lib, doc = saved_document
    path = lib.doc_json(doc["id"])
    errors = []
    delays = []

    def deny_read(self, *args, **kwargs):
        assert self == path
        error = PermissionError(13, "Permission denied", str(self))
        errors.append(error)
        raise error

    monkeypatch.setattr(Path, "read_text", deny_read)
    monkeypatch.setattr(library.time, "sleep", delays.append)

    with pytest.raises(PermissionError) as exc_info:
        lib.get(doc["id"])

    assert len(errors) == 20
    assert exc_info.value is errors[-1]
    assert delays == [0.05] * 19


def test_atomic_write_cleans_up_after_replace_retry_budget(tmp_path, monkeypatch):
    path = tmp_path / "document.json"
    path.write_bytes(b"original")
    error = PermissionError(13, "Permission denied", str(path))
    delays = []

    def deny_replace(source, target):
        assert target == path
        raise error

    monkeypatch.setattr(library.os, "replace", deny_replace)
    monkeypatch.setattr(library.time, "sleep", delays.append)

    with pytest.raises(PermissionError) as exc_info:
        atomic_write_bytes(path, b"replacement")

    assert exc_info.value is error
    assert delays == [0.05] * 19
    assert path.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [path]
