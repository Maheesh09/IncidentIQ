# utils/secret_manager.py
"""Customer credentials, kept in Google Cloud Secret Manager.

The database stores only the name of a secret, never its value.
"""
from __future__ import annotations

import json
import logging
from functools import lru_cache

import httpx
from google.api_core.exceptions import AlreadyExists, GoogleAPICallError
from google.auth.exceptions import GoogleAuthError

from config import settings

try:
    from google.cloud import secretmanager
except ImportError:
    secretmanager = None

logger = logging.getLogger(__name__)

# Only reachable from inside Google Cloud, and only over HTTP
METADATA_PROJECT_URL = (
    "http://metadata.google.internal/computeMetadata/v1/project/project-id"  # NOSONAR
)

# Development only, see _uses_memory
_local_secrets: dict[str, dict] = {}

_metadata_project_id: str | None = None


class SecretStoreError(RuntimeError):
    """A secret could not be stored or read."""


def _uses_memory() -> bool:
    """Whether a developer works without Google Cloud.

    Never in production: secrets in memory are lost on every restart.
    """
    return settings.env == "development" and (
        secretmanager is None or not settings.gcp_project_id
    )


def check_secret_storage() -> None:
    """Refuse to start if customer credentials could not be stored safely."""
    if _uses_memory():
        logger.warning(
            "SECRETS ARE KEPT IN MEMORY and are lost on restart. "
            "Set GCP_PROJECT_ID to use Secret Manager."
        )
    elif secretmanager is None:
        raise SecretStoreError(
            "google-cloud-secret-manager is not installed. It is required unless "
            "ENV=development."
        )


@lru_cache(maxsize=1)
def _client() -> secretmanager.SecretManagerServiceAsyncClient:
    """One client for the whole process, so its connection is reused."""
    return secretmanager.SecretManagerServiceAsyncClient()


async def _project_id() -> str:
    """Return GCP_PROJECT_ID, or ask Cloud Run's metadata server once."""
    global _metadata_project_id

    if settings.gcp_project_id:
        return settings.gcp_project_id
    if _metadata_project_id is None:
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(
                    METADATA_PROJECT_URL, headers={"Metadata-Flavor": "Google"}
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise SecretStoreError(
                "Cannot determine the GCP project. Set GCP_PROJECT_ID."
            ) from exc
        _metadata_project_id = response.text
    return _metadata_project_id


async def store_secret(secret_name: str, secret_value: dict) -> str:
    """Save credentials as JSON and return the secret's name.

    A secret that already exists gets a new version.

    Raises:
        SecretStoreError: If Secret Manager is not available.
    """
    if _uses_memory():
        logger.warning("Secret %s is kept in memory only", secret_name)
        _local_secrets[secret_name] = secret_value
        return secret_name

    parent = f"projects/{await _project_id()}"
    try:
        try:
            await _client().create_secret(
                request={
                    "parent": parent,
                    "secret_id": secret_name,
                    "secret": {"replication": {"automatic": {}}},
                }
            )
        except AlreadyExists:
            logger.debug("Secret %s exists, adding a version", secret_name)

        await _client().add_secret_version(
            request={
                "parent": f"{parent}/secrets/{secret_name}",
                "payload": {"data": json.dumps(secret_value).encode()},
            }
        )
    except (GoogleAPICallError, GoogleAuthError) as exc:
        logger.exception("Failed to store secret %s", secret_name)
        raise SecretStoreError(f"Secret storage failed: {exc}") from exc

    logger.info("Secret stored: %s", secret_name)
    return secret_name


async def retrieve_secret(secret_name: str) -> dict:
    """Return the newest version of a secret.

    Raises:
        SecretStoreError: If it does not exist or cannot be read.
    """
    if _uses_memory():
        if secret_name not in _local_secrets:
            raise SecretStoreError(f"Secret '{secret_name}' is not in memory")
        return _local_secrets[secret_name]

    name = f"projects/{await _project_id()}/secrets/{secret_name}/versions/latest"
    try:
        response = await _client().access_secret_version(request={"name": name})
        return json.loads(response.payload.data)
    except (GoogleAPICallError, GoogleAuthError, ValueError) as exc:
        logger.exception("Failed to read secret %s", secret_name)
        raise SecretStoreError(f"Secret retrieval failed: {exc}") from exc
