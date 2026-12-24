# routers/me.py
"""Endpoints for the signed-in person (Firebase users only).

AuthMiddleware has already verified the Firebase token before any handler
here runs, and has put the caller's identity on request.state:
    firebase_uid, email, email_verified, user_id (None on first sign-in),
    role, organisation_id (None until they have an org).
The route policy for /me accepts Firebase tokens only and does not require
an organisation, so a brand new user can reach these endpoints.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from models.incident import Organisation, User
from models.management_schemas import (
    CreateOrganisationRequest,
    MeOrganisation,
    MeResponse,
    MeUser,
)
from routers.deps import DbSession
from utils.gcp_iam import provision_tenant_account

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/me", tags=["me"])

NO_EMAIL_RESPONSE = {400: {"description": "Sign-in method did not provide an email"}}


async def _get_or_create_user(request: Request, db: AsyncSession) -> User:
    """Return the caller's users row, creating it on their first call.

    Uses INSERT ... ON CONFLICT DO NOTHING so two requests arriving at the
    same moment (e.g. the frontend firing two calls right after sign-in)
    cannot both try to insert and crash on the unique firebase_uid.
    """
    email = request.state.email
    if not email:
        # users.email is NOT NULL; phone or anonymous sign-ins have no email
        raise HTTPException(
            status_code=400,
            detail="Your sign-in method did not provide an email address",
        )

    await db.execute(
        insert(User)
        .values(
            id=uuid.uuid4(),
            firebase_uid=request.state.firebase_uid,
            # A Core insert skips the model's @validates, so lowercase here
            email=email.strip().lower(),
        )
        .on_conflict_do_nothing(index_elements=["firebase_uid"])
    )

    result = await db.execute(
        select(User).where(User.firebase_uid == request.state.firebase_uid)
    )
    return result.scalar_one()


async def _build_response(
    request: Request, db: AsyncSession, user: User
) -> MeResponse:
    """Shape a users row (plus its organisation, if any) into MeResponse."""
    organisation = None
    if user.organisation_id is not None:
        organisation = await db.get(Organisation, user.organisation_id)

    return MeResponse(
        user=MeUser(
            id=str(user.id),
            email=user.email,
            email_verified=request.state.email_verified,
            role=user.role,
        ),
        organisation=(
            MeOrganisation(id=str(organisation.id), name=organisation.name)
            if organisation is not None
            else None
        ),
    )


@router.get("", status_code=200, responses=NO_EMAIL_RESPONSE)
async def get_me(request: Request, db: DbSession) -> MeResponse:
    """Who am I? Creates the users row the first time it is called."""
    user = await _get_or_create_user(request, db)
    return await _build_response(request, db, user)


@router.post(
    "/organisation",
    status_code=201,
    responses={
        **NO_EMAIL_RESPONSE,
        403: {"description": "Email address is not verified"},
        409: {"description": "You already belong to an organisation"},
    },
)
async def create_my_organisation(
    request: Request,
    body: CreateOrganisationRequest,
    background_tasks: BackgroundTasks,
    db: DbSession,
) -> MeResponse:
    """Create an organisation and make the caller its owner."""
    if not request.state.email_verified:
        raise HTTPException(
            status_code=403,
            detail="Verify your email address before creating an organisation",
        )

    user = await _get_or_create_user(request, db)

    # Lock this user's row until the transaction ends. If the same user
    # double-clicks "Create", the second request waits here, then sees
    # organisation_id already set and gets 409 instead of a second org.
    result = await db.execute(
        select(User).where(User.id == user.id).with_for_update()
    )
    user = result.scalar_one()

    if user.organisation_id is not None:
        raise HTTPException(
            status_code=409,
            detail="You already belong to an organisation",
        )

    organisation = Organisation(
        name=body.name,
        admin_email=user.email,
        is_active=1,
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    db.add(organisation)
    await db.flush()  # sends the INSERT so organisation.id is available

    user.organisation_id = organisation.id
    user.role = "owner"
    await db.flush()
    # get_db() commits after the handler returns: org + user update land
    # together, or neither does if anything above raised.

    logger.info(
        "User %s created organisation %s", user.firebase_uid, organisation.id
    )

    # Runs after the commit, so a Google outage cannot undo the organisation.
    background_tasks.add_task(provision_tenant_account, organisation.id)

    return await _build_response(request, db, user)
