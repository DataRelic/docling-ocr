"""Logging configuration shared by both serving entry points."""

import logging

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


def add_log_level(parser):
    parser.add_argument("--log-level", type=str.upper, choices=LEVELS, default="INFO",
                        help="server log level (default INFO)")


class ConsoleFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        # Escape characters outside ASCII, including in messages and tracebacks, for legacy consoles.
        return super().format(record).encode("ascii", "backslashreplace").decode("ascii")


class AccessLevel(logging.Filter):
    """Set the level of uvicorn's response-start record before the handler filters it."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.args, tuple) or len(record.args) != 5:
            return True
        _, method, target, _, status = record.args
        if not isinstance(status, int) or status >= 400 or method not in ("GET", "HEAD"):
            return True
        path = target.partition("?")[0]
        if (path.startswith("/static/") or path in ("/api/status", "/api/jobs", "/api/documents")
                or (path.startswith("/api/documents/") and "/exports" not in path)):
            record.levelno, record.levelname = logging.DEBUG, "DEBUG"
        return True


def log_config(level: str, server_logger: str) -> dict:
    console = {"handlers": ["console"], "level": level, "propagate": False}
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "formatters": {"plain": {"()": ConsoleFormatter, "format": "%(asctime)s %(levelname)s %(name)s: %(message)s",
                                 "datefmt": "%H:%M:%S"}},
        "filters": {"access_level": {"()": AccessLevel}},
        "handlers": {"console": {"class": "logging.StreamHandler", "stream": "ext://sys.stdout",
                                 "level": level, "formatter": "plain"}},
        "loggers": {
            **{name: console for name in ("doclingocr", server_logger, "uvicorn", "uvicorn.error")},
            # Uvicorn emits response-start records at INFO. Admit them before classifying them.
            "uvicorn.access": {**console, "level": "INFO", "filters": ["access_level"]},
        },
    }
