from __future__ import annotations

import contextvars
import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable


LOG_CONTEXT: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "sage_pilot_log_context", default={}
)

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Z0-9_])([A-Z0-9_]{0,64}(?:password|passwd|api[_-]?key|access[_-]?token|refresh[_-]?token|client[_-]?secret|authorization)"
    r"\s*[:=]\s*)(?:'[^']*'|\"[^\"]*\"|Bearer\s+[^\s,;]+|[^\s,;]+)"
)
_TOKEN = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{20,}|AIza[0-9A-Za-z_-]{20,})\b")
_SENSITIVE_CONFIG_KEYS = ("PASSWORD", "API_KEY", "SECRET", "TOKEN", "CREDENTIAL")
MAX_LOG_BYTES = 10 * 1024 * 1024
LOG_BACKUP_COUNT = 5


class RequestContextFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        context = LOG_CONTEXT.get()
        record.user = getattr(record, "user", context.get("user", "system"))
        record.session_id = getattr(record, "session_id", context.get("session_id", "-"))
        record.action = getattr(record, "action", context.get("action", "system"))
        record.status = getattr(record, "status", context.get("status", "-"))
        return True


class SecretRedactionFormatter(logging.Formatter):
    def __init__(self, fmt: str, datefmt: str, secrets: Iterable[str]):
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.secrets = tuple(sorted({value for value in secrets if len(value) >= 4}, key=len, reverse=True))

    def format(self, record: logging.LogRecord) -> str:
        message = super().format(record)
        message = _SECRET_ASSIGNMENT.sub(r"\1[REDACTED]", message)
        message = _TOKEN.sub("[REDACTED]", message)
        for secret in self.secrets:
            message = message.replace(secret, "[REDACTED]")
        return message


def configured_secrets(config: dict[str, str]) -> tuple[str, ...]:
    return tuple(
        value for key, value in config.items()
        if value and any(marker in key.upper() for marker in _SENSITIVE_CONFIG_KEYS)
    )


def configure_logging(
    log_directory: Path,
    *,
    debug: bool = False,
    secrets: Iterable[str] = (),
) -> RotatingFileHandler:
    directory = Path(log_directory)
    directory.mkdir(parents=True, exist_ok=True)
    log_path = (directory / "app.log").resolve()
    root = logging.getLogger()
    handler = next(
        (
            item for item in root.handlers
            if isinstance(item, RotatingFileHandler)
            and getattr(item, "_sage_pilot_log_path", None) == log_path
        ),
        None,
    )
    if handler is None:
        handler = RotatingFileHandler(
            log_path, maxBytes=MAX_LOG_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
        )
        handler._sage_pilot_log_path = log_path
        handler.addFilter(RequestContextFilter())
        root.addHandler(handler)
    handler.setLevel(logging.DEBUG if debug else logging.INFO)
    detail = " %(process)d %(threadName)s" if debug else ""
    handler.setFormatter(SecretRedactionFormatter(
        "%(asctime)s %(levelname)s" + detail
        + " user=%(user)s session_id=%(session_id)s action=%(action)s "
        + "status=%(status)s %(name)s: %(message)s",
        "%Y-%m-%dT%H:%M:%S%z",
        secrets,
    ))
    root.setLevel(logging.DEBUG if debug else logging.INFO)
    return handler
