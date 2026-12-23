# middleware/auth.py
from __future__ import annotations

import base64
import binascii
import logging
from dataclasses import dataclass

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.base import BaseHTTPMiddleware

from database import AsyncSessionLocal
from models.incident import APIKey, IngestToken, Organisation, User
from utils.auth import (
    INGEST_TOKEN_GRACE,
    INGEST_TOKEN_PREFIX,
    hash_api_key,
    hash_api_key_legacy_sha256,
)
from utils.firebase_auth import InvalidFirebaseToken, verify_id_token

from datetime import datetime, timezone
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

# Routes that don't require authentication
PUBLIC_ROUTES = {
    "/health",
    "/docs",
    "/openapi.json",
    "/redoc",
    # A redirect from GitHub, which carries no token. It saves nothing.
    "/github/callback",
}

# Route prefixes that don't require authentication
PUBLIC_PREFIXES = ()


API_KEY_PREFIX = "iqk_live_"

INACTIVE_ORGANISATION = "Organisation is inactive"


# ---------------------------------------------------------------------------
# Route policy: which kind of credential each part of the API accepts.
# Evaluated top to bottom, first match wins. A path that matches nothing is
# rejected (default deny), so a new router is closed until it is added here.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RoutePolicy:
    prefix: str
    api_key: bool        # accepts Bearer iqk_live_...
    firebase: bool       # accepts Bearer <Firebase ID token>
    org_required: bool   # caller must belong to an organisation
    ingest_token: bool = False  # accepts only ingest tokens, nothing else


ROUTE_POLICIES: tuple[RoutePolicy, ...] = (
    RoutePolicy("/incidents", api_key=True, firebase=True, org_required=True),
    RoutePolicy("/management", api_key=False, firebase=True, org_required=True),
    RoutePolicy("/me", api_key=False, firebase=True, org_required=False),
    RoutePolicy(
        "/ingest", api_key=False, firebase=False, org_required=True, ingest_token=True
    ),
    # Prometheus metrics: keeps today's behaviour (any valid API key).
    RoutePolicy("/metrics", api_key=True, firebase=False, org_required=True),
)


def _match_policy(path: str) -> RoutePolicy | None:
    """Return the first policy whose prefix matches the path, or None.

    Matches the prefix exactly or followed by "/", so "/me" does not
    accidentally match "/metrics".
    """
    for policy in ROUTE_POLICIES:
        if path == policy.prefix or path.startswith(policy.prefix + "/"):
            return policy
    return None


def _unauthorized() -> JSONResponse:
    """One identical 401 for every credential failure, so callers cannot
    tell which check failed."""
    return JSONResponse(
        status_code=401,
        content={
            "detail": "Missing credentials — include Authorization: Bearer <token>"
        },
    )


def _ingest_unauthorized() -> JSONResponse:
    """Cloud Monitoring needs the WWW-Authenticate header to send its password."""
    return JSONResponse(
        status_code=401,
        content={"detail": "A valid ingest token is required"},
        headers={"WWW-Authenticate": 'Basic realm="IncidentIQ ingest"'},
    )


def _read_ingest_token(request: Request) -> str | None:
    """Get the token from the Basic password, or from ?auth_token= instead.

    Prefer Basic: request logs contain the full URL, including the query.
    """
    scheme, _, encoded = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
        return decoded.partition(":")[2]
    if scheme:
        return None
    return request.query_params.get("auth_token")


def _forbidden(detail: str) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": detail})

# Only refresh last_used_at if the recorded value is older than this.
# Prevents a database write on every single authenticated request while
# still keeping the audit timestamp accurate to within a few minutes.
LAST_USED_REFRESH_SECONDS = 300

async def _touch_last_used(db: AsyncSession, api_key: APIKey) -> None:
    """Refresh an API key's last_used_at timestamp, throttled.

    Writes only if the existing timestamp is missing or older than
    LAST_USED_REFRESH_SECONDS. Failures are swallowed — an audit
    timestamp is never worth failing an authenticated request over.

    Args:
        db: Active database session from the middleware.
        api_key: The authenticated APIKey ORM object.
    """
    now = datetime.now(timezone.utc)

    if api_key.last_used_at is not None:
        try:
            previous = datetime.fromisoformat(api_key.last_used_at)
            # Tolerate rows written before timestamps were timezone-aware
            if previous.tzinfo is None:
                previous = previous.replace(tzinfo=timezone.utc)
            if (now - previous).total_seconds() < LAST_USED_REFRESH_SECONDS:
                return
        except ValueError:
            # Unparseable timestamp — overwrite it with a good one
            logger.warning(
                f"Unparseable last_used_at on key {api_key.key_prefix}, overwriting"
            )

    try:
        api_key.last_used_at = now.isoformat()
        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.warning(
            f"Failed to update last_used_at for key {api_key.key_prefix}: {e}"
        )


async def _touch_ingest_token(
    db: AsyncSession, token: IngestToken, now: datetime
) -> None:
    """Refresh last_used_at, with the same throttling and tolerance as API keys."""
    last_used = token.last_used_at
    if last_used and (now - last_used).total_seconds() < LAST_USED_REFRESH_SECONDS:
        return
    try:
        token.last_used_at = now
        await db.commit()
    except SQLAlchemyError:
        await db.rollback()
        logger.warning("Failed to update last_used_at for ingest token %s", token.id)


class AuthMiddleware(BaseHTTPMiddleware):
    """Authenticates every protected request with an API key or a Firebase token.

    - ``Bearer iqk_live_...``  -> API key path (machines, unchanged logic)
    - any other ``Bearer`` value -> Firebase ID token path (humans)

    Which path is allowed depends on ROUTE_POLICIES. Both paths set
    ``request.state.organisation_id`` the same way, so routers need no change.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path

                # 1. Public routes need no credentials
        if path in PUBLIC_ROUTES or path.startswith(PUBLIC_PREFIXES):
            return await call_next(request)

        # 2. Find the route policy (default deny)
        policy = _match_policy(path)
        if policy is None:
            return _forbidden("Forbidden")

        if policy.ingest_token:
            return await self._auth_ingest(request, call_next)

        # 3. Read the bearer token
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return _unauthorized()
        token = auth_header.removeprefix("Bearer ").strip()
        if not token:
            return _unauthorized()

        # 4. Pick the path by token shape, then check the policy allows it
        if token.startswith(API_KEY_PREFIX):
            if not policy.api_key:
                return _unauthorized()
            return await self._auth_api_key(request, call_next, token)

        if not policy.firebase:
            return _unauthorized()
        return await self._auth_firebase(request, call_next, token, policy)

    # ------------------------------------------------------------------
    # API key path (same logic as the old APIKeyMiddleware)
    # ------------------------------------------------------------------
    async def _auth_api_key(self, request: Request, call_next, raw_key: str) -> Response:
        hmac_hash = hash_api_key(raw_key)
        legacy_hash = hash_api_key_legacy_sha256(raw_key)

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(APIKey, Organisation)
                .join(Organisation, APIKey.organisation_id == Organisation.id)
                .where(
                    APIKey.key_hash.in_([hmac_hash, legacy_hash]),
                    APIKey.is_active == 1,
                    # Organisation.is_active is no longer filtered here, so an
                    # inactive org gets a 403 below instead of a 401.
                )
            )
            row = result.first()

            # Only upgrade the hash / touch last_used_at for an active org
            if row is not None and row[1].is_active == 1:
                api_key_obj = row[0]

                if api_key_obj.hash_version == 1:
                    api_key_obj.key_hash = hmac_hash
                    api_key_obj.hash_version = 2
                    logger.info(
                        f"Upgraded API key {api_key_obj.key_prefix} to HMAC-SHA-256"
                    )
                    await db.commit()

                await _touch_last_used(db, api_key_obj)

        if row is None:
            return _unauthorized()

        api_key, organisation = row
        if organisation.is_active != 1:
            return _forbidden(INACTIVE_ORGANISATION)

        request.state.auth_type = "api_key"
        request.state.organisation_id = str(organisation.id)
        request.state.organisation_name = organisation.name
        request.state.api_key_id = str(api_key.id)

        logger.info(
            f"Authenticated API key for org '{organisation.name}' "
            f"to {request.method} {request.url.path}"
        )
        return await call_next(request)

    # ------------------------------------------------------------------
    # Ingest token path (monitoring systems)
    # ------------------------------------------------------------------
    async def _auth_ingest(self, request: Request, call_next) -> Response:
        raw_token = _read_ingest_token(request)
        if not raw_token or not raw_token.startswith(INGEST_TOKEN_PREFIX):
            return _ingest_unauthorized()

        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(IngestToken, Organisation)
                .join(Organisation, IngestToken.organisation_id == Organisation.id)
                .where(
                    IngestToken.token_hash == hash_api_key(raw_token),
                    or_(
                        IngestToken.is_active,
                        IngestToken.rotated_at > now - INGEST_TOKEN_GRACE,
                    ),
                )
            )
            row = result.first()
            if row is None:
                return _ingest_unauthorized()

            token, organisation = row
            if organisation.is_active != 1:
                return _forbidden(INACTIVE_ORGANISATION)

            request.state.auth_type = "ingest"
            request.state.organisation_id = str(organisation.id)
            request.state.organisation_name = organisation.name
            await _touch_ingest_token(db, token, now)

        return await call_next(request)

    # ------------------------------------------------------------------
    # Firebase path (new)
    # ------------------------------------------------------------------
    async def _auth_firebase(
        self, request: Request, call_next, token: str, policy: RoutePolicy
    ) -> Response:
        try:
            identity = await verify_id_token(token)
        except InvalidFirebaseToken:
            # The precise reason is already logged inside firebase_auth
            return _unauthorized()

        # One query: the user plus their organisation (if any).
        # outerjoin keeps the user even when organisation_id is NULL.
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(User, Organisation)
                .outerjoin(Organisation, User.organisation_id == Organisation.id)
                .where(User.firebase_uid == identity.uid)
            )
            row = result.first()

        user, organisation = row if row is not None else (None, None)

        if organisation is not None and organisation.is_active != 1:
            return _forbidden(INACTIVE_ORGANISATION)

        if policy.org_required and organisation is None:
            return _forbidden("Create an organisation first")

        request.state.auth_type = "user"
        request.state.firebase_uid = identity.uid
        request.state.email = identity.email
        request.state.email_verified = identity.email_verified
        # user is None for a first-time sign-in; the /me handler creates the row
        request.state.user_id = str(user.id) if user else None
        request.state.role = user.role if user else None
        request.state.organisation_id = str(organisation.id) if organisation else None
        request.state.organisation_name = organisation.name if organisation else None

        logger.info(
            f"Authenticated Firebase user {identity.uid} "
            f"to {request.method} {request.url.path}"
        )
        return await call_next(request)
