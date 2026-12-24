# utils/auth.py
from __future__ import annotations

import hashlib
import secrets
import string
import hmac
from datetime import timedelta
from config import settings


# API key format: iqk_live_<40 random chars>
API_KEY_PREFIX = "iqk_live_"
API_KEY_LENGTH = 40

# Ingest token format: iqi_live_<32 random chars>. The prefix differs from API
# keys, so neither can be used in place of the other.
INGEST_TOKEN_PREFIX = "iqi_live_"
INGEST_TOKEN_LENGTH = 32

# How long a rotated ingest token keeps working, so customers can update
# their notification channel without losing alerts.
INGEST_TOKEN_GRACE = timedelta(hours=24)

DISPLAY_PREFIX_LENGTH = 12


def _generate_secret(prefix: str, length: int) -> tuple[str, str, str]:
    alphabet = string.ascii_letters + string.digits
    raw = prefix + "".join(secrets.choice(alphabet) for _ in range(length))
    return raw, hash_api_key(raw), raw[:DISPLAY_PREFIX_LENGTH]


def generate_api_key() -> tuple[str, str, str]:
    """Generate a new API key with its hash and prefix.

    The raw key is shown to the customer once and never stored.
    Only the hash is stored in the database.

    Returns:
        Tuple of (raw_key, key_hash, key_prefix).
        raw_key: The full key shown to the customer once.
        key_hash: SHA-256 hash stored in the database.
        key_prefix: First 12 chars for display in dashboard.
    """
    return _generate_secret(API_KEY_PREFIX, API_KEY_LENGTH)


def generate_ingest_token() -> tuple[str, str, str]:
    """Generate an ingest token. Returns (raw_token, token_hash, token_prefix)."""
    return _generate_secret(INGEST_TOKEN_PREFIX, INGEST_TOKEN_LENGTH)


def hash_api_key(raw_key: str) -> str:
    """Compute SHA-256 hash of a raw API key.

    Args:
        raw_key: The full API key string.

    Returns:
        Hex-encoded SHA-256 hash string.
    """
    return hmac.new(
        settings.api_key_pepper.encode("utf-8"),
        raw_key.encode("utf-8"),
        hashlib.sha256
    ).hexdigest()

def hash_api_key_legacy_sha256(raw_key: str) -> str:
    """Compute SHA-256 hash of a raw API key using legacy method.

    Args:
        raw_key: The full API key string.

    Returns:
        Hex-encoded SHA-256 hash string.
    """
    return hashlib.sha256(raw_key.encode()).hexdigest()


