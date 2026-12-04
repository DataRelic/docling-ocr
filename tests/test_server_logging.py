import os
import subprocess
import sys

import pytest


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
