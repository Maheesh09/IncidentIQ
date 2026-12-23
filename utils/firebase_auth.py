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


async def _refresh_keys(force: bool) -> None:
    """Fetch Google's keys when the cache has expired.

    force=True also refetches a fresh cache (Google may have rotated keys),
    but at most once per MIN_FORCED_REFRESH_SECONDS.
    """
    async with _lock:
        # Re-check inside the lock: another request may have refreshed already.
        now = time.monotonic()
        stale = now >= _expires_at
        may_force = force and now - _last_fetch > MIN_FORCED_REFRESH_SECONDS
        if stale or may_force:
            await _fetch_certs()


def _decode_with_any_key(token: str, project_id: str) -> dict:
    """Verify the signature against each cached Google key, then the claims.

    Trying every key avoids reading the unverified token header to pick one.
    Google publishes only a few keys at a time, so this stays cheap.
    """
    for key in list(_keys.values()):
        try:
            return jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=project_id,
                issuer=f"https://securetoken.google.com/{project_id}",
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "aud", "iss", "sub", "auth_time"]},
            )
        except jwt.InvalidSignatureError:
            continue
    raise InvalidFirebaseToken("signature matches no Google key")


async def _verified_claims(token: str, project_id: str) -> dict:
    if time.monotonic() >= _expires_at:
        await _refresh_keys(force=False)
    try:
        return _decode_with_any_key(token, project_id)
    except InvalidFirebaseToken:
        await _refresh_keys(force=True)
        return _decode_with_any_key(token, project_id)


async def verify_id_token(token: str) -> FirebaseIdentity:
    project_id = settings.firebase_project_id
    if not project_id:
        logger.error("FIREBASE_PROJECT_ID is not set; rejecting all Firebase tokens")
        raise InvalidFirebaseToken("not configured")
    try:
        claims = await _verified_claims(token, project_id)
        if claims["auth_time"] > time.time() + LEEWAY_SECONDS:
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
