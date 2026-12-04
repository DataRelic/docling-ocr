"""Temporary upload storage and startup recovery for the web server."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import socket
import stat
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .library import pid_alive

log = logging.getLogger(__name__)

_LEGACY_AGE = 60 * 60
_LEGACY_NAME = re.compile(r"[0-9a-f]{32}")
_OWNED_NAME = re.compile(r"([0-9a-f]{64})-([1-9][0-9]{0,9})-[0-9a-f]{32}")


def _host_key() -> str:
    # A fixed-length path component even if the hostname is long or contains punctuation.
    return hashlib.sha256(socket.gethostname().encode()).hexdigest()


def _entry_type(info: os.stat_result) -> int:
    # Windows junctions can report a directory mode even with follow_symlinks=False.
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return 0
    return stat.S_IFMT(info.st_mode)


def _check_staging_root(root: Path) -> None:
    if _entry_type(root.lstat()) != stat.S_IFDIR:
        raise OSError(f"expected an upload staging directory at {root}")


def _discard(stage: Path, payload: Path | None) -> bool:
    try:
        if payload is not None:
            payload.unlink(missing_ok=True)
        stage.rmdir()
    except FileNotFoundError:  # another startup may already have removed it
        return False
    except OSError as exc:
        log.warning("Could not remove upload staging folder %s: %s", stage, exc)
        return False
    return True


@contextmanager
def stage_upload(root: Path, filename: str) -> Iterator[Path]:
    """Create a stage with its owner recorded atomically in the directory name."""
    root.mkdir(parents=True, exist_ok=True)
    _check_staging_root(root)
    stage = root / f"{_host_key()}-{os.getpid()}-{uuid.uuid4().hex}"
    stage.mkdir()
    payload = stage / filename
    try:
        yield payload
    finally:
        _discard(stage, payload)


def reconcile_upload_staging(root: Path) -> None:
    """Remove abandoned local stages and old unowned stages from earlier versions."""
    try:
        _check_staging_root(root)
        stages = list(root.iterdir())
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("Could not scan upload staging folder %s: %s", root, exc)
        return

    host = _host_key()
    cutoff = time.time() - _LEGACY_AGE
    removed = total_bytes = 0
    for stage in stages:
        try:
            legacy = bool(_LEGACY_NAME.fullmatch(stage.name))
            if not legacy:
                owner = _OWNED_NAME.fullmatch(stage.name)
                if owner is None or owner[1] != host:
                    continue
                pid = int(owner[2])
                max_pid = 0xFFFFFFFF if os.name == "nt" else 0x7FFFFFFF
                if pid > max_pid or pid == os.getpid() or pid_alive(pid):
                    continue
            info = stage.lstat()
            if _entry_type(info) != stat.S_IFDIR or (legacy and info.st_mtime >= cutoff):
                continue

            # Each stage holds at most one regular file. Leave unexpected contents alone.
            entries = list(stage.iterdir())
            if len(entries) > 1:
                continue
            payload = entries[0] if entries else None
            size = 0
            if payload is not None:
                info = payload.lstat()
                if _entry_type(info) != stat.S_IFREG or (legacy and info.st_mtime >= cutoff):
                    continue
                size = info.st_size
            if _discard(stage, payload):
                removed += 1
                total_bytes += size
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("Could not inspect upload staging folder %s: %s", stage, exc)

    if removed:
        log.info("Removed %d abandoned upload staging folder%s (%s bytes)",
                 removed, "" if removed == 1 else "s", f"{total_bytes:,}")
