# utils/pagination.py
"""Cursors for lists sorted by creation time, newest first.

A cursor names the last row of a page. Unlike a page number, it stays correct
when new rows are added while someone is reading.
"""
from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime


class InvalidCursorError(ValueError):
    """The cursor was not issued by this API."""


@dataclass(frozen=True)
class Cursor:
    created_at: datetime
    id: str

    def encode(self) -> str:
        value = f"{self.created_at.isoformat()}|{self.id}"
        return base64.urlsafe_b64encode(value.encode()).decode()

    @classmethod
    def decode(cls, value: str) -> Cursor:
        try:
            created_at, _, row_id = (
                base64.b64decode(value, altchars=b"-_", validate=True)
                .decode()
                .partition("|")
            )
            cursor = cls(datetime.fromisoformat(created_at), row_id)
        except (binascii.Error, ValueError) as exc:
            raise InvalidCursorError("Not a valid cursor") from exc
        if cursor.created_at.tzinfo is None or not row_id or "\0" in row_id:
            raise InvalidCursorError("Not a valid cursor")
        return cursor
