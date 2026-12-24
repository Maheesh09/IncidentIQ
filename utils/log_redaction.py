# utils/log_redaction.py
from __future__ import annotations

import logging
import re

_AUTH_TOKEN = re.compile(r"(auth_token=)[^&\s]+", re.IGNORECASE)


class RedactAuthToken(logging.Filter):
    """Hide ?auth_token= values in uvicorn's access log lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _AUTH_TOKEN.sub(r"\1[redacted]", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


def redact_access_log() -> None:
    logging.getLogger("uvicorn.access").addFilter(RedactAuthToken())
