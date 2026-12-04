import logging
import os
import subprocess
import sys

import pytest

from doclingocr.server_logging import AccessLevel

FIGURE_EXPORT = "/api/documents/id/exports/figures/p0014-f1.png"


@pytest.mark.parametrize(("method", "path", "status", "level"), [
    ("GET", FIGURE_EXPORT, 200, logging.DEBUG),
    ("GET", FIGURE_EXPORT, 304, logging.DEBUG),
    ("GET", FIGURE_EXPORT + "?download=0", 200, logging.DEBUG),
    ("GET", FIGURE_EXPORT + "?other=download%3D1", 200, logging.DEBUG),
    ("GET", FIGURE_EXPORT + "?other=1&download=1", 200, logging.INFO),
    ("GET", FIGURE_EXPORT + "?download=true", 200, logging.INFO),
    ("GET", FIGURE_EXPORT + "?download=%31", 200, logging.INFO),
    ("GET", "/api/documents/id/exports.zip?formats=figures", 200, logging.INFO),
    ("GET", "/api/documents/id/%65xports.zip", 200, logging.INFO),
    ("GET", FIGURE_EXPORT, 404, logging.INFO),
    ("GET", FIGURE_EXPORT, 500, logging.INFO),
    ("GET", "/api/documents/exports-example/pages/1/thumb", 200, logging.DEBUG),
    ("HEAD", FIGURE_EXPORT, 200, logging.INFO),
    ("POST", "/api/documents/id/exports", 200, logging.INFO),
])
def test_export_access_level(method, path, status, level):
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 0, "%s %s %s %s %s",
                               ("local", method, path, "1.1", status), None)

    assert AccessLevel().filter(record)
    assert (record.levelno, record.levelname) == (level, logging.getLevelName(level))


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_uvicorn_logging_configuration(level):
    # dictConfig is process-wide. Exercise uvicorn's configuration without replacing pytest's handlers.
    script = r"""
import logging
import sys
import uvicorn
from doclingocr.server_logging import log_config

existing = logging.getLogger("other.package")
uvicorn.Config(None, log_config=log_config(sys.argv[1], "doclingocr.serve"))
assert not existing.disabled
access = logging.getLogger("uvicorn.access")
for path, status in [("/static/style.css", 304), ("/api/documents/id/pages/1/thumb", 200),
                     ("/api/status", 500), ("/api/events", 200)]:
    access.info('%s - "%s %s HTTP/%s" %d', "local", "GET", path, "1.1", status)
logging.getLogger("uvicorn.error").info("uvicorn message")
try:
    raise RuntimeError("unencodable \U0001f600")
except RuntimeError:
    logging.getLogger("doclingocr.serve").exception("application message")
"""
    result = subprocess.run([sys.executable, "-c", script, level], capture_output=True, text=True, check=True,
                            env={**os.environ, "PYTHONIOENCODING": "cp1252"})
    assert not result.stderr
    assert result.stdout.count("application message") == 1
    assert result.stdout.count("uvicorn message") == 1
    assert result.stdout.count("GET /api/events") == 1
    assert "/api/status HTTP/1.1\" 500" in result.stdout
    assert "Traceback" in result.stdout
    assert r"RuntimeError: unencodable \U0001f600" in result.stdout
    for path in ("/static/style.css", "/api/documents/id/pages/1/thumb"):
        assert (path in result.stdout) == (level == "DEBUG")
