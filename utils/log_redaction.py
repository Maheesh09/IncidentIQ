# utils/log_redaction.py
from __future__ import annotations

import logging
import re

_SECRET_PARAMETER = re.compile(r"\b((?:auth_token|code|state)=)[^&\s]+", re.IGNORECASE)


class RedactSecretParameters(logging.Filter):
    """Hide ingest tokens and GitHub codes in uvicorn's access log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _SECRET_PARAMETER.sub(r"\1[redacted]", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def redact_access_log() -> None:
    logging.getLogger("uvicorn.access").addFilter(RedactSecretParameters())
