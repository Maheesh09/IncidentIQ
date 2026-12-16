# utils/firebase_auth.py
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass

import httpx
import jwt
from cryptography import x509

from config import settings

logger = logging.getLogger(__name__)

CERTS_URL = "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
LEEWAY_SECONDS = 60
MIN_FORCED_REFRESH_SECONDS = 60  # stops random-kid spam from hammering Google


class InvalidFirebaseToken(Exception):
    """Raised for any invalid token. The reason is logged, never returned."""


@dataclass(frozen=True)
class FirebaseIdentity:
    uid: str
    email: str | None
    email_verified: bool
    sign_in_provider: str | None


_keys: dict[str, object] = {}   # kid -> public key
_expires_at: float = 0.0
_last_fetch: float = 0.0
_lock = asyncio.Lock()


async def _fetch_certs() -> None:
    global _keys, _expires_at, _last_fetch
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(CERTS_URL)
        resp.raise_for_status()
    match = re.search(r"max-age=(\d+)", resp.headers.get("cache-control", ""))
    max_age = int(match.group(1)) if match else 300
    _keys = {
        kid: x509.load_pem_x509_certificate(pem.encode()).public_key()
        for kid, pem in resp.json().items()
    }
    _expires_at = time.monotonic() + max_age
    _last_fetch = time.monotonic()


async def _get_key(kid: str):
    # Fast path: cache is fresh and has the kid, no lock needed.
    if time.monotonic() < _expires_at and kid in _keys:
        return _keys[kid]
    async with _lock:
        # Re-check inside the lock: another request may have refreshed already.
        now = time.monotonic()
        stale = now >= _expires_at
        unknown = kid not in _keys
        if stale or (unknown and now - _last_fetch > MIN_FORCED_REFRESH_SECONDS):
            await _fetch_certs()
    key = _keys.get(kid)
    if key is None:
        raise InvalidFirebaseToken(f"unknown kid {kid!r}")
    return key


async def verify_id_token(token: str) -> FirebaseIdentity:
    project_id = settings.firebase_project_id
    if not project_id:
        logger.error("FIREBASE_PROJECT_ID is not set; rejecting all Firebase tokens")
        raise InvalidFirebaseToken("not configured")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256":
            raise InvalidFirebaseToken(f"bad alg {header.get('alg')!r}")
        key = await _get_key(header.get("kid", ""))
        claims = jwt.decode(
            token,
            key,
            algorithms=["RS256"],
            audience=project_id,
            issuer=f"https://securetoken.google.com/{project_id}",
            leeway=LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "aud", "iss", "sub", "auth_time"]},
        )
        now = time.time()
        if claims["auth_time"] > now + LEEWAY_SECONDS:
            raise InvalidFirebaseToken("auth_time in the future")
        sub = claims["sub"]
        if not isinstance(sub, str) or not 0 < len(sub) <= 128:
            raise InvalidFirebaseToken("bad sub")
    except InvalidFirebaseToken as exc:
        logger.warning("Firebase token rejected: %s", exc)
        raise
    except (jwt.PyJWTError, httpx.HTTPError, ValueError) as exc:
        logger.warning("Firebase token rejected: %s", exc)
        raise InvalidFirebaseToken("invalid token") from exc

    firebase = claims.get("firebase") or {}
    return FirebaseIdentity(
        uid=sub,
        email=claims.get("email"),
        email_verified=bool(claims.get("email_verified", False)),
        sign_in_provider=firebase.get("sign_in_provider"),
    )