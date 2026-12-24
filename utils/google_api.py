# utils/google_api.py
"""Call a Google Cloud REST API as the service account we run as."""
from __future__ import annotations

import asyncio

import google.auth
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from requests import RequestException, Response

CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
REQUEST_TIMEOUT_SECONDS = 60


class GoogleApiError(Exception):
    """Google could not be reached or refused the request."""


def _send(method: str, url: str, options: dict) -> Response:
    credentials, _ = google.auth.default(scopes=[CLOUD_PLATFORM_SCOPE])
    with AuthorizedSession(credentials) as session:
        return session.request(method, url, timeout=REQUEST_TIMEOUT_SECONDS, **options)


async def call_google(method: str, url: str, **options: object) -> Response:
    """Send one request in a worker thread, because the library is synchronous.

    Raises:
        GoogleApiError: If there is no successful response.
    """
    try:
        response = await asyncio.to_thread(_send, method, url, options)
    except (GoogleAuthError, RequestException) as exc:
        raise GoogleApiError(f"Google is not reachable: {exc}") from exc
    if not response.ok:
        raise GoogleApiError(f"HTTP {response.status_code}: {response.text[:500]}")
    return response
