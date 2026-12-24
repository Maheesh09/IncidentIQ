# utils/log_uploads.py
"""Uploaded log files, kept in a bucket until the worker reads them."""
from __future__ import annotations

from urllib.parse import quote

from config import settings
from utils.google_api import call_google

STORAGE_API = "https://storage.googleapis.com"


async def save_logs(organisation_id: str, incident_id: str, logs: str) -> str:
    """Upload the logs and return the object's name in the bucket.

    Raises:
        GoogleApiError: If the upload fails.
    """
    object_name = f"{organisation_id}/{incident_id}.log"
    await call_google(
        "POST",
        f"{STORAGE_API}/upload/storage/v1/b/{settings.uploads_bucket}/o",
        params={"uploadType": "media", "name": object_name},
        headers={"Content-Type": "text/plain; charset=utf-8"},
        data=logs.encode(),
    )
    return object_name


async def load_logs(object_name: str) -> str:
    """Raises GoogleApiError if the object cannot be read."""
    response = await call_google(
        "GET",
        f"{STORAGE_API}/storage/v1/b/{settings.uploads_bucket}/o/{quote(object_name, safe='')}",
        params={"alt": "media"},
    )
    return response.content.decode()
