"""Logging for Batocera Control.

Defaults fit a container: structured lines on stdout, level from env, one
line per request. For a desktop/systemd install, LOG_FILE adds a size-based
rotating file. Secrets are redacted before anything is written.

Environment:
  LOG_LEVEL   debug|info|warning|error   (default: info)
  LOG_FORMAT  text|json                  (default: text; json for collectors)
  LOG_FILE    absolute path              (optional; rotates at 5 MB x 3)
"""
from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_SECRET_PATTERNS = [
    # key=value / "key": "value" where the key looks like a credential
    (re.compile(r"(?i)([\w.\-]*(?:password|passwd|token|secret|key|klicensee|authorization))"
                r"([\"']?\s*[:=]\s*[\"']?)([^\s\"',;]+)"),
     lambda m: f"{m.group(1)}{m.group(2)}***"),
    # ssh public keys in logs
    (re.compile(r"(ssh-ed25519\s+AAAA)[A-Za-z0-9+/=]+"),
     lambda m: f"{m.group(1)}***"),
    # --password value
    (re.compile(r"(?i)(--password[= ])(\S+)"),
     lambda m: f"{m.group(1)}***"),
]


def redact(text: str) -> str:
    if not text:
        return text
    out = text
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


class _RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.msg, str):
                record.msg = redact(record.msg)
            if record.args:
                record.args = tuple(
                    redact(a) if isinstance(a, str) else a for a in record.args)
        except Exception:
            pass
        return True


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        rid = request_id_var.get()
        base = (f"{self.formatTime(record, '%Y-%m-%dT%H:%M:%S%z')} "
                f"{record.levelname:<7} {record.name:<22}")
        if rid and rid != "-":
            base += f" req={rid[:8]}"
        extra = getattr(record, "fields", None)
        msg = record.getMessage()
        if extra:
            pairs = " ".join(f"{k}={v}" for k, v in extra.items())
            msg = f"{msg} {pairs}" if msg else pairs
        line = f"{base} {msg}"
        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
            "req": request_id_var.get(),
        }
        fields = getattr(record, "fields", None)
        if fields:
            payload.update({k: v for k, v in fields.items()})
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure() -> None:
    level_name = os.environ.get("LOG_LEVEL", "info").upper()
    level = getattr(logging, level_name, logging.INFO)
    fmt = os.environ.get("LOG_FORMAT", "text").lower()
    formatter = JsonFormatter() if fmt == "json" else TextFormatter()

    handler: logging.Handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handler.addFilter(_RedactFilter())

    handlers: list[logging.Handler] = [handler]
    log_file = os.environ.get("LOG_FILE")
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024,
                                           backupCount=3, encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(_RedactFilter())
        handlers.append(file_handler)

    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    for h in handlers:
        root.addHandler(h)
    root.setLevel(level)

    # uvicorn/access keep their names but write through our handlers
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "fastapi"):
        lg = logging.getLogger(name)
        lg.handlers = []
        lg.propagate = True
        lg.setLevel(level)
    logging.getLogger("uvicorn.access").disabled = True  # we log requests ourselves

    logging.getLogger("batocera").info(
        "logging ready", extra={"fields": {"level": level_name.lower(), "format": fmt,
                                           "file": bool(log_file)}})


configure()
log = logging.getLogger("batocera")
access_log = logging.getLogger("batocera.access")
audit_log = logging.getLogger("batocera.audit")


def audit(event: str, **fields) -> None:
    """Business-level record: kept in the log and readable by collectors."""
    audit_log.info(event, extra={"fields": fields})
